"""第十轮 code review 收尾：长的合并转发拆成多段、每段一个向量。

转发消息的主向量照旧（前缀 + 标题 + 子消息开头 `FORWARD_DOC_MAX` 字，`doc_text`）；子消息文字超出这一段
时，其余部分按子消息边界切成约 `FORWARD_CHUNK_MAX` 字的几段，各自嵌入、存进 `vec_chunks`（自己的 rowid，
`msg_rowid` 列指回消息）。命中任何一段都回到同一条消息、只出现一次（取最近的距离）。

与 test_semantic_search_ann.py 同一套夹具（真实 sqlite-vec + 真实 usearch + 假 embedder，全在 tmp）。
"""
from __future__ import annotations

import pytest

from agent_wechat import appmsg, exclusions, messages, migrations, purge, store, vector
from agent_wechat.scope import ReadScope

from helpers import mk_row, requires_usearch
from test_ann_delta import full_builds  # noqa: F401
from test_semantic_search_ann import (ACCT, CHAT_A, CHAT_B, E0, N_ANN, T0, T1,  # noqa: F401
                                    MapEmbedder, ann_calls, ann_env, env, unit)

TITLE = "[appmsg: 群聊的聊天记录]"


def child(i: int, n: int = 60, tag: str = "子消息") -> str:
    """第 i 条子消息：开头是唯一标记，补足到 n 字。"""
    head = f"{tag}{i:02d}"
    return head + "内" * (n - len(head))


class MarkEmbedder(MapEmbedder):
    """文档文本里含某个标记就出那个标记的向量（先到先得）；否则按 MapEmbedder（「| 」之后的正文查表 /
    哈希出确定性随机向量）。"""

    def __init__(self, marks: dict, mapping: dict | None = None):
        super().__init__(mapping)
        self.marks = marks
        self.calls: list[list[str]] = []

    def embed(self, texts):
        self.calls.append(list(texts))
        out = []
        for t in texts:
            v = next((v for m, v in self.marks.items() if m in t), None)
            out.append(v if v is not None else self._vec(t.rsplit("| ", 1)[-1]))
        return out


def fwd_row(children: list[str] | None, **kw) -> dict:
    """`doc_text` / `doc_texts` 要的列（测试直接造的 dict）。"""
    return {"ts": T0, "is_self": 0, "sender_name": "张三", "sender_id": "s", "content": TITLE,
            "quote_text": None, "forward_text": "\n".join(children) if children else None, **kw}


def body(text: str) -> str:
    """分段文档里「转发内容「…」」括号里的那段。"""
    return text.split("转发内容「", 1)[1].rsplit("」", 1)[0]


def add_forward(con, chat: str, lid: int, children: list[str], *, ts: int = T0,
                title: str = TITLE) -> str:
    """写一条合并转发（appmsg 49）及它的辅助文本（子消息一行一条），返回 msg_key。"""
    row = mk_row(ACCT, chat, lid, title, ts=ts, msg_type=messages.TYPE_APPMSG)
    store.upsert_batch(con, [row])
    con.execute(f"INSERT INTO {store.AUX_TABLE}(msg_key, kind, text) VALUES (?, ?, ?)",
                (row["msg_key"], appmsg.AUX_FORWARDED, "\n".join(children)))
    con.commit()
    return row["msg_key"]


def n_chunks(con, *, chat: str | None = None) -> int:
    if chat is None:
        return con.execute("SELECT count(*) FROM vec_chunks").fetchone()[0]
    return con.execute("SELECT count(*) FROM vec_chunks WHERE acct_chat=?",
                       (messages.acct_chat(ACCT, messages.chat_md5(chat)),)).fetchone()[0]


def msg_id(con, key: str) -> int:
    return con.execute("SELECT id FROM messages WHERE msg_key=?", (key,)).fetchone()[0]


def keys_of(res) -> list[str]:
    return [h["msg_key"] for h in res["hits"]]


# ================================================================ 1. 分段文本

TWELVE = [child(i) for i in range(12)]   # 12 × 60 字，「 / 」相接共 753 字


def test_long_forward_gets_extra_chunk_texts_on_child_boundaries():
    row = fwd_row(TWELVE)
    texts = vector.doc_texts(row, None)
    assert texts[0] == vector.doc_text(row, None), "主向量的文档不变"
    chunks = [body(t) for t in texts[1:]]
    # 开头 200 字装得下前三条整条（0–186 字）；第四条起按子消息边界装，每段 ≤ 400 字
    assert chunks == [" / ".join(TWELVE[3:9]), " / ".join(TWELVE[9:])]
    assert all(len(c) <= vector.FORWARD_CHUNK_MAX for c in chunks)
    for t in texts[1:]:
        assert t.startswith("[") and f"| {TITLE} 转发内容「" in t, "分段带日期 / 发送人与标题"
    # 每条子消息都整条出现在某一段里（主向量 + 分段）
    assert all(any(c in t for t in texts) for c in TWELVE)


def test_short_forward_and_plain_messages_keep_a_single_text():
    short = fwd_row(TWELVE[:3])                       # 186 字：主向量装得下
    assert vector.doc_texts(short, None) == [vector.doc_text(short, None)]
    plain = fwd_row(None, content="普通的一句话")
    assert vector.doc_texts(plain, "上一句") == [vector.doc_text(plain, "上一句")]


def test_a_child_longer_than_a_chunk_is_split_without_losing_text():
    big = "长" * 1000
    texts = vector.doc_texts(fwd_row(["开头一句", big, "结尾一句"]), None)
    chunks = [body(t) for t in texts[1:]]
    assert all(len(c) <= vector.FORWARD_CHUNK_MAX for c in chunks)
    joined = "".join(chunks)
    assert joined.count("长") == 1000 and "结尾一句" in joined


# ================================================================ 2. 构建与精确检索

def _forward_env(con, marks: dict, *, extra=()) -> tuple[MarkEmbedder, str]:
    """CHAT_A 里一条 12 子消息的转发（主向量 + 2 段）+ CHAT_B 里两条普通消息。"""
    key = add_forward(con, CHAT_A, 1, TWELVE)
    store.upsert_batch(con, [mk_row(ACCT, CHAT_B, 1, "普通消息甲", ts=T0 + 1),
                             mk_row(ACCT, CHAT_B, 2, "普通消息乙", ts=T0 + 2), *extra])
    emb = MarkEmbedder(marks, {"问": E0, "普通消息甲": unit(0.7, 2), "普通消息乙": unit(0.6, 3)})
    vector.build_index(embedder=emb)
    return emb, key


def test_build_writes_chunk_vectors_and_counts_them_apart_from_messages(env):
    _forward_env(env, {})
    assert n_chunks(env) == 2
    meta = env.execute("SELECT embedded FROM vector_meta").fetchone()[0]
    assert meta == 3, "vector_meta.embedded 仍是有向量的消息数"
    vectors = env.execute("SELECT vectors FROM vector_state WHERE account=?", (ACCT,)).fetchone()[0]
    assert vectors == 3 + 2, "vector_state.vectors 是该账号全部向量（ANN 的条数）"
    fid = env.execute("SELECT id FROM messages WHERE chat_id=?", (CHAT_A,)).fetchone()[0]
    got = sorted(r[0] for r in env.execute("SELECT chunk_rowid FROM vec_chunks"))
    assert got == [vector.chunk_key(fid, 1), vector.chunk_key(fid, 2)]
    assert all(vector.CHUNK_KEY_BASE <= k < 1 << 63 for k in got)
    assert {r[0] for r in env.execute("SELECT msg_rowid FROM vec_chunks")} == {fid}


def test_a_hit_on_a_later_chunk_returns_the_forward_once_with_the_best_distance(env):
    # 第二段（子消息 09–11）离查询最近，第一段次之，主向量是随机的远向量
    emb, key = _forward_env(env, {"子消息10": unit(0.95, 10), "子消息05": unit(0.8, 11)})
    res = vector.semantic_search("问", account=ACCT, embedder=emb, max_distance=2, limit=10)
    assert keys_of(res).count(key) == 1
    assert res["hits"][0]["msg_key"] == key
    assert res["hits"][0]["distance"] == pytest.approx(0.05, abs=1e-5)
    assert len(res["hits"]) == 3
    scoped = vector.semantic_search("问", chat_id=CHAT_A, account=ACCT, embedder=emb)
    assert keys_of(scoped) == [key]
    assert scoped["hits"][0]["distance"] == pytest.approx(0.05, abs=1e-5)


def test_chunk_hits_respect_denied_chats_and_destroyed_messages(env):
    emb, key = _forward_env(env, {"子消息10": unit(0.95, 10)})
    res = vector.semantic_search("问", account=ACCT, embedder=emb, max_distance=2,
                                 scope=ReadScope((CHAT_A,)))
    assert key not in keys_of(res) and len(res["hits"]) == 2
    exclusions.add(env, [(key, ACCT, messages.chat_md5(CHAT_A))])
    env.commit()
    res = vector.semantic_search("问", account=ACCT, embedder=emb, max_distance=2)
    assert key not in keys_of(res)


def _crowded(con) -> tuple[MarkEmbedder, list[str]]:
    """转发 A 有 20 段、距离 0.01–0.20，把分段表的前 k 名占满；转发 B 只有一段离得近（0.155）；
    普通消息散在 0.12–0.40。返回 embedder 与按「每条消息最近的那一个向量」排好的期望顺序。"""
    a_children = [child(i, 380, "甲段") for i in range(20)]
    b_children = [child(i, 380, "乙段") for i in range(2)]
    ka = add_forward(con, CHAT_A, 1, a_children, title="[appmsg: 转发甲]")
    kb = add_forward(con, CHAT_A, 2, b_children, ts=T0 + 1, title="[appmsg: 转发乙]")
    marks = {f"甲段{i:02d}": unit(1 - 0.01 * (i + 1), 10 + i) for i in range(20)}
    marks["乙段01"] = unit(1 - 0.155, 40)
    dists = {ka: 0.01, kb: 0.155}
    rows, mapping = [], {"问": E0}
    for j, d in enumerate([0.12, 0.13, 0.14, 0.15, 0.16, 0.17, 0.18, 0.2, 0.25, 0.3, 0.35, 0.4]):
        text = f"普通消息{j:02d}"
        r = mk_row(ACCT, CHAT_B, 10 + j, text, ts=T0 + 10 + j)
        rows.append(r)
        mapping[text] = unit(1 - d, 60 + j)
        dists[r["msg_key"]] = d
    store.upsert_batch(con, rows)
    emb = MarkEmbedder(marks, mapping)
    vector.build_index(embedder=emb)
    return emb, sorted(dists, key=dists.get)


def test_paging_stays_consistent_when_one_forward_crowds_the_chunk_candidates(env):
    """修前（两张表各取前 k 名直接合并）：B 的那一段排在分段表第 21 名、第一轮取不到，而普通消息
    0.16–0.18 已经进了结果——B 后来只能接在它们后面，顺序错、各页拼起来也与一次取完不同。"""
    emb, want = _crowded(env)
    one = keys_of(vector.semantic_search("问", account=ACCT, embedder=emb, limit=50,
                                         max_distance=0.5))
    assert one == want
    paged: list[str] = []
    for off in range(0, len(want), 3):
        paged += keys_of(vector.semantic_search("问", account=ACCT, embedder=emb, limit=3,
                                                offset=off, max_distance=0.5))
    assert paged == want


# ================================================================ 3. 重嵌、删除、整表 / 按账号重建

def _log(con) -> list[tuple[int, str]]:
    return [tuple(r) for r in con.execute("SELECT msg_rowid, op FROM vector_changes ORDER BY seq")]


def test_aux_change_replaces_every_chunk_vector_of_that_message(env):
    emb, key = _forward_env(env, {"子消息10": unit(0.95, 10), "新子消息": unit(0.9, 20)})
    fid = msg_id(env, key)
    old = [vector.chunk_key(fid, 1), vector.chunk_key(fid, 2)]
    env.execute("DELETE FROM vector_changes")
    new_children = TWELVE[:3] + [child(i, 60, "新子消息") for i in range(5)]   # 只剩一段
    env.execute(f"UPDATE {store.AUX_TABLE} SET text=? WHERE msg_key=?", ("\n".join(new_children), key))
    store.enqueue_reembed(env, key, reason=store.REASON_AUX)
    env.commit()
    stats = vector.apply_dirty(env, accounts=[ACCT], embedder=emb)
    assert stats["embedded"] == 1
    assert [r[0] for r in env.execute("SELECT chunk_rowid FROM vec_chunks")] == [old[0]]
    log = _log(env)
    assert {(k, store.VECTOR_DEL) for k in [fid, *old]} <= set(log)
    assert {(fid, store.VECTOR_ADD), (old[0], store.VECTOR_ADD)} <= set(log)
    vectors = env.execute("SELECT vectors FROM vector_state WHERE account=?", (ACCT,)).fetchone()[0]
    assert vectors == 3 + 1
    res = vector.semantic_search("问", account=ACCT, embedder=emb, max_distance=2)
    assert res["hits"][0]["msg_key"] == key
    assert res["hits"][0]["distance"] == pytest.approx(0.1, abs=1e-5), "旧的第二段不许再命中"
    # 转发记录变短到主向量装得下：分段全删
    env.execute("DELETE FROM vector_changes")
    env.execute(f"UPDATE {store.AUX_TABLE} SET text=? WHERE msg_key=?", (TWELVE[0], key))
    store.enqueue_reembed(env, key, reason=store.REASON_AUX)
    env.commit()
    vector.apply_dirty(env, accounts=[ACCT], embedder=emb)
    assert n_chunks(env) == 0
    assert (old[0], store.VECTOR_DEL) in _log(env)
    assert env.execute("SELECT vectors FROM vector_state WHERE account=?", (ACCT,)).fetchone()[0] == 3


def test_delete_vec_drops_the_chunks_too_and_logs_them(env):
    _, key = _forward_env(env, {})
    fid = msg_id(env, key)
    env.execute("DELETE FROM vector_changes")
    row = env.execute("SELECT id, account FROM messages WHERE id=?", (fid,)).fetchone()
    vector._delete_vec(env, row)
    env.commit()
    assert n_chunks(env) == 0
    assert sorted(_log(env)) == sorted([(fid, store.VECTOR_DEL),
                                        (vector.chunk_key(fid, 1), store.VECTOR_DEL),
                                        (vector.chunk_key(fid, 2), store.VECTOR_DEL)])


def test_full_and_per_account_rebuilds_clear_the_chunks(env):
    _, key = _forward_env(env, {})
    other = mk_row("acct_other", CHAT_A, 1, TITLE, msg_type=messages.TYPE_APPMSG)
    store.upsert_batch(env, [other])
    env.execute(f"INSERT INTO {store.AUX_TABLE}(msg_key, kind, text) VALUES (?, ?, ?)",
                (other["msg_key"], appmsg.AUX_FORWARDED, "\n".join(TWELVE)))
    env.commit()
    emb = MarkEmbedder({})
    vector.build_index(embedder=emb)
    assert n_chunks(env) == 4
    vector.build_index(accounts=[ACCT], rebuild=True, embedder=emb)      # 按账号：撞键即说明没清
    con = vector.connect()
    try:
        assert n_chunks(con) == 4
        per = dict(con.execute("SELECT account, vectors FROM vector_state").fetchall())
        assert per == {ACCT: 5, "acct_other": 3}
    finally:
        con.close()
    vector.build_index(rebuild=True, embedder=emb)                      # 整表
    con = vector.connect()
    try:
        assert n_chunks(con) == 4
    finally:
        con.close()


# ================================================================ 4. purge

def test_purge_chat_removes_chunk_vectors_and_counts_orphans(env):
    _, key = _forward_env(env, {})
    fid = msg_id(env, key)
    acct_chat = messages.acct_chat(ACCT, messages.chat_md5(CHAT_A))
    counts = store.chat_row_counts(env, ACCT, CHAT_A)
    assert counts["vectors"] == 1 + 2, "核查 / 计划里的向量数含分段"
    # 消息行已经不在、分段还在的孤儿：仍算残留，也能据它找到账号
    env.execute("INSERT INTO vec_chunks(chunk_rowid, embedding, acct_chat, account, msg_rowid, ts) "
                "SELECT ?, embedding, acct_chat, account, ?, ts FROM vec_chunks WHERE chunk_rowid=?",
                (vector.chunk_key(fid + 1000, 1), fid + 1000, vector.chunk_key(fid, 1)))
    store.bump_vector_state(env, ACCT, 1)            # 手工插的孤儿也记进向量数（同生产写入）
    env.commit()
    assert store.chat_row_counts(env, ACCT, CHAT_A, only_excluded=True)["vectors"] == 1
    assert ACCT in store.accounts_holding_chat(env, CHAT_A)
    env.close()
    p = purge.plan_chat([{"account": ACCT, "chat_id": CHAT_A}])
    assert p.entries[0].counts["vectors"] == 4
    purge.execute_chat(p)
    assert not purge.verify_chat(p).leftover
    con = vector.connect()
    try:
        assert n_chunks(con, chat=CHAT_A) == 0
        assert con.execute("SELECT count(*) FROM vec_chunks WHERE acct_chat=?",
                           (acct_chat,)).fetchone()[0] == 0
        assert con.execute("SELECT vectors FROM vector_state WHERE account=?",
                           (ACCT,)).fetchone()[0] == 2
    finally:
        con.close()


# ================================================================ 5. ANN

@requires_usearch
def test_ann_carries_chunk_keys_and_finds_the_forward_once(ann_env, ann_calls):
    con = ann_env.con
    key = add_forward(con, CHAT_A, 700, TWELVE, ts=T1)
    emb = MarkEmbedder({"子消息10": unit(0.97, 10)}, {"问": E0})
    vector.build_index(embedder=emb)
    fid = msg_id(con, key)
    chunks = [vector.chunk_key(fid, 1), vector.chunk_key(fid, 2)]
    vectors = con.execute("SELECT vectors FROM vector_state WHERE account=?", (ACCT,)).fetchone()[0]
    assert vectors == N_ANN + 1 + 2
    st = vector._ann_status(con, ACCT)
    assert st.state == vector.ANN_PRESENT
    assert set(chunks) <= set(st.delta["tombstones"]), "增量刷新：分段的键也进墓碑 / 增量"
    res = vector.semantic_search("问", account=ACCT, embedder=emb, max_distance=2, limit=20)
    assert ann_calls and "degraded" not in res
    assert keys_of(res).count(key) == 1 and res["hits"][0]["msg_key"] == key
    assert res["hits"][0]["distance"] == pytest.approx(0.03, abs=1e-5)
    # 整份重建：条数 = 全部向量，分段的键在里面
    token, index, _ = vector.build_ann_index(con, ACCT)
    assert len(index) == vectors
    assert all(index.contains(k) for k in chunks)


@requires_usearch
def test_ann_consolidation_keeps_chunk_vectors_consistent(ann_env, full_builds, monkeypatch):
    """合并要从 `vec_chunks` 取分段的当前向量：取不到的话条数对不上、退回整份重建。"""
    con = ann_env.con
    monkeypatch.setattr(vector, "_consolidation_due", lambda main, now=None: True)
    key = add_forward(con, CHAT_A, 701, TWELVE, ts=T1)
    emb = MarkEmbedder({"子消息10": unit(0.97, 10)}, {"问": E0})
    vector.build_index(embedder=emb)
    st = vector._ann_status(con, ACCT)
    assert full_builds == [] and st.state == vector.ANN_PRESENT and st.delta is None
    assert st.main["count"] == N_ANN + 3 and st.main["mode"] == "consolidated"
    row = con.execute("SELECT id, account FROM messages WHERE msg_key=?", (key,)).fetchone()
    vector._delete_vec(con, row)                     # 主向量与两段一起删
    con.commit()
    vector.build_index(embedder=emb)
    st = vector._ann_status(con, ACCT)
    assert full_builds == [] and st.state == vector.ANN_PRESENT
    assert st.main["count"] == N_ANN and st.main["mode"] == "consolidated"


# ================================================================ 6. vector scope v4

def test_vector_scope_v4_requeues_only_long_forwards(env):
    long_key = add_forward(env, CHAT_A, 1, TWELVE)
    short_key = add_forward(env, CHAT_A, 2, TWELVE[:2], ts=T0 + 1)
    env.execute("DELETE FROM pending_reembed")
    env.execute("UPDATE schema_version SET version=3 WHERE scope='vector'")
    env.commit()
    con = vector.connect()
    try:
        assert migrations.stored_version(con, migrations.SCOPE_VECTOR) == vector.VECTOR_SCOPE_VERSION == 4
        queued = dict(con.execute("SELECT msg_key, reason FROM pending_reembed").fetchall())
    finally:
        con.close()
    assert queued == {long_key: store.REASON_AUX}
    assert short_key not in queued


def test_vector_scope_v4_counts_the_separators_when_picking_long_forwards(env):
    """辅助文本一行一条（换行 1 字），进文档时换成「 / 」（3 字）：原文 174 字、拼起来 222 字的转发也有
    分段。修前按原文长度挑（> 200），真机 963 条转发里漏掉 39 条。"""
    many = [f"短句{i:02d}内容" for i in range(25)]          # 25 × 6 字
    assert len("\n".join(many)) <= vector.FORWARD_DOC_MAX < len(" / ".join(many))
    assert len(vector.doc_texts(fwd_row(many), None)) > 1
    key = add_forward(env, CHAT_A, 1, many)
    env.execute("DELETE FROM pending_reembed")
    env.execute("UPDATE schema_version SET version=3 WHERE scope='vector'")
    env.commit()
    vector.connect().close()
    queued = dict(env.execute("SELECT msg_key, reason FROM pending_reembed").fetchall())
    assert queued == {key: store.REASON_AUX}
