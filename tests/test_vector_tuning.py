"""第十轮 code review 收尾（向量）：重嵌队列按长度成批嵌入、语义检索的默认距离上限、
同会话真名与 `md5:` 混存时的上文前缀。

与 test_semantic_search_ann.py 同一套夹具（真实 sqlite-vec + 假 embedder，全在 tmp）。
"""
from __future__ import annotations

import argparse

import pytest

from agent_wechat import cli, messages, private, retrieval, store, usecases, vector

from helpers import mk_row
from test_semantic_search_ann import ACCT, CHAT_A, E0, T0, MapEmbedder, env, unit  # noqa: F401


class RecordingEmbedder(MapEmbedder):
    """记下每次 `embed` 收到的文本序列。"""

    def __init__(self, mapping=None):
        super().__init__(mapping)
        self.calls: list[list[str]] = []

    def embed(self, texts):
        self.calls.append(list(texts))
        return super().embed(texts)


def _stored(con, msg_id: int) -> list[float]:
    import struct
    blob = con.execute("SELECT embedding FROM vec_messages WHERE msg_rowid=?", (msg_id,)).fetchone()[0]
    return list(struct.unpack(f"{vector.DIM}f", blob))


# ================================================================ 1. 重嵌队列按长度成批嵌入

def test_reembed_queue_is_embedded_in_length_order_and_vectors_map_back(env):
    """重嵌队列（合并转发整批重投就是几百上千条长短不一的文档）此前按队列顺序原样送进嵌入器：
    8 条一个推理批，批内 padding 到最长那条，实测多花约两成 CPU。前向扫描早就按长度排了序。
    排序之后向量必须按原行配回去。"""
    texts = ["短一点", "这是一条明显长得多的消息正文，用来和短消息混在一起" * 3, "中等长度的一条消息",
             "又短", "再来一条非常非常长的消息正文内容" * 4, "一般般长的消息"]
    rows = [mk_row(ACCT, CHAT_A, i + 1, t, ts=T0 + i) for i, t in enumerate(texts)]
    store.upsert_batch(env, rows)
    emb = RecordingEmbedder()
    vector.build_index(embedder=emb)
    for r in rows:
        store.enqueue_reembed(env, r["msg_key"], reason="quote")    # 不级联，便于精确对照
    env.commit()
    emb.calls.clear()
    vector.build_index(embedder=emb)
    assert emb.calls, "应有一次重嵌"
    for call in emb.calls:
        assert [len(t) for t in call] == sorted(len(t) for t in call), "送进嵌入器前应按长度排序"
    for r in rows:
        mid = env.execute("SELECT id FROM messages WHERE msg_key=?", (r["msg_key"],)).fetchone()[0]
        want = emb._vec(r["content"])
        got = _stored(env, mid)
        assert max(abs(a - b) for a, b in zip(got, want)) < 1e-6, "向量配错了行"


# ================================================================ 2. 默认距离上限 0.45

def _seed(con, rows, mapping):
    store.upsert_batch(con, [mk_row(ACCT, chat, lid, text, ts=ts) for chat, lid, text, ts in rows])
    emb = MapEmbedder(mapping)
    vector.build_index(embedder=emb)
    return emb


def _spread(con) -> MapEmbedder:
    """与查询的 cosine 距离分别为 0.10 / 0.40 / 0.50 / 0.90 的四条（真机样本：相关的 top-10 落在
    0.26–0.42，明显无关的 0.46–0.55）。"无关"这个查询离四条都在 0.45 之外。"""
    return _seed(con, [(CHAT_A, 1, "很近", T0), (CHAT_A, 2, "还算近", T0 + 1),
                       (CHAT_A, 3, "刚过线", T0 + 2), (CHAT_A, 4, "很远", T0 + 3)],
                 {"很近": unit(0.9, 1), "还算近": unit(0.6, 2), "刚过线": unit(0.5, 3),
                  "很远": unit(0.1, 4), "问": E0, "无关": unit(0.0, 9)})


def _contents(res) -> list[str]:
    return [h["content"] for h in res["hits"]]


def test_default_threshold_is_a_named_constant():
    assert vector.DEFAULT_MAX_DISTANCE == 0.45


def test_semantic_search_drops_hits_beyond_the_default_threshold(env):
    emb = _spread(env)
    res = vector.semantic_search("问", account=ACCT, limit=10, embedder=emb)
    assert _contents(res) == ["很近", "还算近"]
    assert all(h["distance"] <= vector.DEFAULT_MAX_DISTANCE for h in res["hits"])
    assert "hint" not in res and "candidates_capped" not in res


def test_explicit_max_distance_overrides_the_default(env):
    emb = _spread(env)
    assert _contents(vector.semantic_search("问", account=ACCT, embedder=emb, max_distance=2)) == \
        ["很近", "还算近", "刚过线", "很远"]
    assert _contents(vector.semantic_search("问", account=ACCT, embedder=emb, max_distance=0.2)) == \
        ["很近"]


def test_all_candidates_beyond_the_default_give_an_empty_result_with_a_hint(env):
    emb = _spread(env)
    res = vector.semantic_search("无关", account=ACCT, limit=7, embedder=emb)
    assert res["hits"] == [] and res["total"] == 0
    assert "max_distance=2" in res["hint"] and "7" in res["hint"]
    assert "candidates_capped" not in res
    # 显式给了上限而全被丢掉：调用方自己选的，不再提示
    res = vector.semantic_search("无关", account=ACCT, embedder=emb, max_distance=0.3)
    assert res["hits"] == [] and "hint" not in res


def test_chat_without_vectors_keeps_its_own_hint(env):
    emb = _spread(env)
    res = vector.semantic_search("无关", account=ACCT, chat_id="beta@chatroom", embedder=emb)
    assert res["hint"] == vector.SEMANTIC_CHAT_EMPTY_HINT


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_search_messages_semantic_leg_uses_the_default_threshold(env, monkeypatch,
                                                                 mode):
    """融合按名次（RRF）、不接 `max_distance`：语义一路同样只收默认上限以内的命中，否则无关的
    「最近邻」照样拿到 1/(k+1) 的分数挤进结果。"""
    emb = _spread(env)
    monkeypatch.setattr(vector, "default_embedder", lambda: emb)
    res = retrieval.search_messages("问", account=ACCT, mode=mode)
    got = " ".join(h["snippet"] for h in res["hits"])
    assert "很近" in got and "很远" not in got and "刚过线" not in got
    res = retrieval.search_messages("无关", account=ACCT, mode=mode)
    assert res["hits"] == []
    assert "max_distance=2" in res["hint"] and "semantic_search" in res["hint"]


def test_search_messages_drops_the_threshold_hint_when_keyword_hits_exist(env, monkeypatch):
    emb = _spread(env)
    monkeypatch.setattr(vector, "default_embedder", lambda: emb)
    # 「远」只有关键词命中（「很远」）；查询向量是随机的，离四条都远，语义一路全被上限丢掉
    res = retrieval.search_messages("远", account=ACCT, mode="hybrid")
    assert [h["snippet"] for h in res["hits"]] == ["很远"] and "hint" not in res


def test_cli_semantic_prints_the_threshold_hint_without_the_export_advice(
        env, tmp_path, monkeypatch, capsys):
    acct = "wxid_testacct01_ab12"
    wx = tmp_path / "wx"
    (wx / acct / "db_storage").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    store.upsert_batch(env, [mk_row(acct, chat, lid, text, ts=ts) for chat, lid, text, ts in
                             [(CHAT_A, 1, "很近", T0), (CHAT_A, 2, "还算近", T0 + 1),
                              (CHAT_A, 3, "刚过线", T0 + 2), (CHAT_A, 4, "很远", T0 + 3)]])
    emb = MapEmbedder({"很近": unit(0.9, 1), "还算近": unit(0.6, 2),
                       "刚过线": unit(0.5, 3), "很远": unit(0.1, 4),
                       "问": E0, "无关": unit(0.0, 9)})
    vector.build_index(accounts=[acct], embedder=emb)
    monkeypatch.setattr(vector, "default_embedder", lambda: emb)
    args = argparse.Namespace(query="无关", contact=None, n=10, account=acct, max_distance=None)
    assert cli.cmd_semantic(args) == 0
    err = capsys.readouterr().err
    assert "max-distance 2" in err and "export" not in err


# ================================================================ 3. 同会话真名与 md5: 混存时的上文前缀

MD5_A = messages.md5_of(CHAT_A)


def _mixed_row(lid: int, text: str, ts: int, *, degraded: bool):
    """同一个会话（同一 chat_md5）的一行：真名或退化 id `md5:<hex>`。"""
    return messages.make_row(account=ACCT, chat_md5=MD5_A,
                             chat_id=messages.degraded_chat_id(MD5_A) if degraded else CHAT_A,
                             shard="message_0.db", local_id=lid, ts=ts, msg_type=messages.TYPE_TEXT,
                             sender_id=None, sender_name=None, is_self=0, content=text,
                             media_hint=None)


def _insert_mixed(con, rows) -> None:
    """写入后把退化的那几行直接改回 `md5:<hex>`：upsert 会当场自愈（`store._heal_degraded_chat_ids`），
    混存只出现在自愈之前留下来的旧索引里，这里照那个状态造。"""
    store.upsert_batch(con, rows)
    for r in rows:
        con.execute("UPDATE messages SET chat_id=? WHERE msg_key=?", (r["chat_id"], r["msg_key"]))
    con.commit()
    ids = {c for (c,) in con.execute("SELECT DISTINCT chat_id FROM messages WHERE chat_md5=?",
                                     (MD5_A,))}
    assert len(ids) == len({r["chat_id"] for r in rows})


def _doc_of(emb: RecordingEmbedder, body: str) -> str:
    docs = [t for call in emb.calls for t in call if t.endswith(f"| {body}")]
    assert docs, f"没嵌入过「{body}」"
    return docs[-1]


@pytest.mark.parametrize("prev_degraded", [True, False])
def test_reembed_prefix_reaches_across_real_and_degraded_ids(env, prev_degraded):
    """旧索引里同一会话的行分裂成真名与 `md5:<hex>` 两种 chat_id。重嵌（队列消费）回查上文此前只看
    本行那一种 id：上一条在另一种 id 下就没有前缀，与全量构建（按 chat_md5 串上文）不一致。"""
    older = _mixed_row(1, "上一条在另一种id下", T0, degraded=prev_degraded)
    newer = _mixed_row(2, "这一条要带上文", T0 + 10, degraded=not prev_degraded)
    _insert_mixed(env, [older, newer])
    emb = RecordingEmbedder()
    vector.build_index(embedder=emb)
    assert "上文: 上一条在另一种id下" in _doc_of(emb, "这一条要带上文"), "全量构建本就按 chat_md5 串上文"
    store.enqueue_reembed(env, newer["msg_key"], reason="content")
    env.commit()
    emb.calls.clear()
    vector.build_index(embedder=emb)
    assert "上文: 上一条在另一种id下" in _doc_of(emb, "这一条要带上文")


def test_resumed_scan_prefix_reaches_across_ids(env):
    """续跑（水位线 > 0）时各会话本轮第一条回查水位线前的上文，同样要跨两种 id。"""
    below = _mixed_row(1, "水位线下面那条", T0, degraded=True)
    _insert_mixed(env, [below])
    emb = RecordingEmbedder()
    vector.build_index(embedder=emb)
    _insert_mixed(env, [_mixed_row(2, "续跑新来的一条", T0 + 10, degraded=False)])
    env.execute("UPDATE messages SET chat_id=? WHERE msg_key=?", (below["chat_id"], below["msg_key"]))
    env.commit()
    vector.build_index(embedder=emb)
    assert "上文: 水位线下面那条" in _doc_of(emb, "续跑新来的一条")


def test_rewrite_cascades_to_the_successor_under_the_other_id(env):
    """改写一条之后，它在时间上的后继（前缀取自它）要进重嵌队列——后继在另一种 id 下也一样。"""
    older = _mixed_row(1, "原来的正文", T0, degraded=False)
    newer = _mixed_row(2, "后继那条", T0 + 10, degraded=True)
    _insert_mixed(env, [older, newer])
    emb = RecordingEmbedder()
    vector.build_index(embedder=emb)
    store.upsert_batch(env, [{**older, "content": "改过的正文"}])     # 触发器投递 content 重嵌
    # 本批是真名：upsert 的自愈会把后继也改成真名——改回去，留住混存
    env.execute("UPDATE messages SET chat_id=? WHERE msg_key=?", (newer["chat_id"], newer["msg_key"]))
    env.commit()
    emb.calls.clear()
    vector.build_index(embedder=emb)
    assert "上文: 改过的正文" in _doc_of(emb, "后继那条")


def test_unmixed_index_prefix_unchanged(env):
    """没有混存的索引：行为不变（真名会话里照常取上一条）。"""
    rows = [mk_row(ACCT, CHAT_A, 1, "第一句", ts=T0), mk_row(ACCT, CHAT_A, 2, "第二句", ts=T0 + 1)]
    store.upsert_batch(env, rows)
    emb = RecordingEmbedder()
    vector.build_index(embedder=emb)
    store.enqueue_reembed(env, rows[1]["msg_key"], reason="content")
    env.commit()
    emb.calls.clear()
    vector.build_index(embedder=emb)
    assert "上文: 第一句" in _doc_of(emb, "第二句")
