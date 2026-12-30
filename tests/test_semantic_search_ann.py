"""第十轮阶段 4：语义检索的 `max_distance`、深翻页 / 窄时间窗的补取与 4096 候选上限、
usearch 近似近邻（ANN）候选层 + sqlite-vec 精确重排。

真实 sqlite-vec + 真实 usearch + 假 embedder（按正文查表 / 按正文哈希出确定性向量），全部在
tmp 里；不下载模型、不碰真实用户库。ANN 门槛用 monkeypatch 调低，用例保持在毫秒级。
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import pathlib
import random
import re
from types import SimpleNamespace

import pytest

from agent_wechat import mcp_budget
from agent_wechat import (cli, errors, exclusions, mcp_server, messages, private, purge,
                          retrieval, store, tasks, usecases, vector)
from agent_wechat.scope import UNRESTRICTED, ReadScope

from helpers import mk_row, requires_usearch

ACCT = "acct_main"
CHAT_A = "alpha@chatroom"
CHAT_B = "beta@chatroom"
CHAT_C = "filehelper"
T0 = 1_757_462_400
T1 = T0 + 100_000


def unit(c: float, j: int) -> list[float]:
    """与查询向量 e0 的 cosine 相似度恰为 `c` 的单位向量（余量放在第 j 维，j ≥ 1）。
    cosine 距离 = 1 - c；不同的 j 让等距的几条彼此可区分。"""
    v = [0.0] * vector.DIM
    v[0] = c
    v[j] = math.sqrt(max(0.0, 1.0 - c * c))
    return v


E0 = unit(1.0, 1)


class MapEmbedder:
    """按正文查表出向量（文档文本末段是「| 正文」）；表里没有的按正文哈希出确定性随机向量。
    查询侧先剥掉 BGE 指令前缀再查同一张表。"""

    def __init__(self, mapping: dict | None = None):
        self.mapping = mapping or {}

    def _vec(self, content: str) -> list[float]:
        if content in self.mapping:
            return self.mapping[content]
        rng = random.Random(hashlib.md5(content.encode()).hexdigest())
        return [rng.gauss(0.0, 1.0) for _ in range(vector.DIM)]

    def embed(self, texts):
        return [self._vec(t.rsplit("| ", 1)[-1]) for t in texts]

    def embed_query(self, text):
        return self._vec(text.removeprefix(vector.QUERY_INSTRUCTION))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)
    monkeypatch.setattr(tasks, "TASKS_FILE", tmp_path / "tasks.json")
    con = vector.connect()
    yield con
    con.close()


def _seed(con, rows: list[tuple[str, int, str, int]], mapping: dict | None = None,
          acct: str = ACCT) -> MapEmbedder:
    """rows: (chat, local_id, 正文, ts)。写入消息并构建向量索引，返回同一个 embedder。"""
    store.upsert_batch(con, [mk_row(acct, chat, lid, text, ts=ts) for chat, lid, text, ts in rows])
    emb = MapEmbedder(mapping)
    vector.build_index(embedder=emb)
    return emb


def _contents(res) -> list[str]:
    return [h["content"] for h in res["hits"]]


# ================================================================ 1. max_distance

def _three(con) -> MapEmbedder:
    return _seed(con, [(CHAT_A, 1, "很近的一句", T0), (CHAT_A, 2, "中等的一句", T0 + 1),
                       (CHAT_A, 3, "很远的一句", T0 + 2)],
                 {"很近的一句": unit(0.9, 1), "中等的一句": unit(0.6, 2),
                  "很远的一句": unit(0.1, 3), "问": E0})


def test_max_distance_drops_hits_beyond_the_threshold(env):
    emb = _three(env)
    full = vector.semantic_search("问", account=ACCT, limit=10, embedder=emb, max_distance=2)
    assert _contents(full) == ["很近的一句", "中等的一句", "很远的一句"]
    res = vector.semantic_search("问", account=ACCT, limit=10, embedder=emb, max_distance=0.5)
    assert _contents(res) == ["很近的一句", "中等的一句"]
    assert all(h["distance"] <= 0.5 for h in res["hits"]) and res["total"] == 2
    none = vector.semantic_search("问", account=ACCT, limit=10, embedder=emb, max_distance=0)
    assert none["hits"] == [] and none["total"] == 0
    assert "candidates_capped" not in none          # 被阈值截住不是「候选不够」


@pytest.mark.parametrize("bad", [-0.01, 2.01, float("nan"), float("inf"), "0.5", True])
def test_max_distance_must_be_a_finite_cosine_distance(env, bad):
    emb = _three(env)
    with pytest.raises(errors.SearchInputError) as ei:
        vector.semantic_search("问", account=ACCT, embedder=emb, max_distance=bad)
    assert "max_distance" in str(ei.value)
    assert ei.value.hint and "0" in ei.value.hint and "2" in ei.value.hint


@pytest.mark.parametrize("ok", [0, 2, 0.35])
def test_max_distance_accepts_the_whole_cosine_range(env, ok):
    emb = _three(env)
    vector.semantic_search("问", account=ACCT, embedder=emb, max_distance=ok)


# ================================================================ 2. 补取与 4096 上限

def _old_near_new_far(con, n_old: int, n_new: int) -> MapEmbedder:
    """`n_old` 条旧消息离查询很近，`n_new` 条新消息（ts ≥ T1）离得远：时间窗只放新消息时，
    最近的那批候选全被滤掉。"""
    rows, mapping = [], {"问": E0}
    for i in range(n_old):
        rows.append((CHAT_A, i + 1, f"旧消息{i}", T0 + i))
        mapping[f"旧消息{i}"] = unit(0.95, 1 + i)
    for j in range(n_new):
        rows.append((CHAT_A, 1000 + j, f"新消息{j}", T1 + j))
        # 距离 0.4：比旧消息远，又在默认距离上限（0.45）之内
        mapping[f"新消息{j}"] = unit(0.6, 1 + n_old + j)
    return _seed(con, rows, mapping)


def test_time_window_refetches_until_the_page_is_full(env):
    """修前：k = (0+5)×3 = 15，最近的 15 条全是旧消息 → 时间窗滤空 → 0 命中（静默）。"""
    emb = _old_near_new_far(env, 50, 10)
    res = vector.semantic_search("问", account=ACCT, limit=5, embedder=emb, after_ts=T1)
    assert len(res["hits"]) == 5 and all(h["ts"] >= T1 for h in res["hits"])
    assert "candidates_capped" not in res


def test_offset_plus_limit_beyond_the_sqlite_vec_cap_is_rejected(env):
    emb = _three(env)
    with pytest.raises(errors.SearchInputError) as ei:
        vector.semantic_search("问", account=ACCT, limit=10, offset=vector.K_MAX - 5,
                               embedder=emb)
    assert str(vector.K_MAX) in str(ei.value) + (ei.value.hint or "")
    assert "sqlite-vec" in (ei.value.hint or "") and "时间窗" not in (ei.value.hint or "")
    # 恰好到上限可以
    vector.semantic_search("问", account=ACCT, limit=10, offset=vector.K_MAX - 10, embedder=emb)


def test_cap_reached_with_filtered_short_page_says_so(env, monkeypatch):
    monkeypatch.setattr(vector, "K_MAX", 8)
    emb = _old_near_new_far(env, 20, 3)
    res = vector.semantic_search("问", account=ACCT, limit=2, embedder=emb, after_ts=T1)
    assert res["hits"] == []
    assert res["candidates_capped"] is True
    hint = res["capped_hint"]
    assert "8" in hint and "限定会话" in hint and "关键词检索" in hint
    assert "收窄时间窗" not in hint                  # 时间窗在取回候选之后才滤：收窄只会更少


def test_not_capped_when_the_index_ran_out(env, monkeypatch):
    monkeypatch.setattr(vector, "K_MAX", 8)
    emb = _old_near_new_far(env, 3, 0)               # 只有 3 条：KNN 取不满 k，就是没有更多了
    res = vector.semantic_search("问", account=ACCT, limit=2, embedder=emb, after_ts=T1)
    assert res["hits"] == [] and "candidates_capped" not in res


def test_not_capped_when_max_distance_cut_the_tail(env, monkeypatch):
    monkeypatch.setattr(vector, "K_MAX", 8)
    emb = _old_near_new_far(env, 20, 3)
    res = vector.semantic_search("问", account=ACCT, limit=2, embedder=emb, after_ts=T1,
                                 max_distance=0.01)
    assert res["hits"] == [] and "candidates_capped" not in res


# ================================================================ 3. 入口透传

@pytest.fixture()
def captured(monkeypatch, tmp_path):
    """桩掉 vector.semantic_search，记下用例层传下去的参数。"""
    from agent_wechat import account, reader
    seen: dict = {}

    class _Reader:
        def __init__(self, acct):
            self._drift = []

        def resolve_one(self, contact, *, prefer_exact=True):
            return ("x", [])

        def roster(self):
            return []

        def display_name(self, chat_id):
            return chat_id

    monkeypatch.setattr(account, "resolve_account", lambda a: ACCT)
    monkeypatch.setattr(reader, "MessageReader", _Reader)
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "home")
    store.DB_PATH.touch()

    def fake(query, **kw):
        seen.update(kw)
        return {"mode": "semantic", "model": vector.MODEL_ID, "total": 0, "hits": [],
                "degraded": [{"capability": "semantic_ann", "effect": "近似索引说明"}]}
    monkeypatch.setattr(vector, "semantic_search", fake)
    return seen


def test_usecase_passes_max_distance_and_keeps_vector_degradations(captured):
    res = usecases.semantic_search("爬山", account=ACCT, max_distance=0.4)
    assert captured["max_distance"] == 0.4
    assert {"capability": "semantic_ann", "effect": "近似索引说明"} in res["degraded"]


def test_mcp_tool_passes_max_distance(captured):
    res = mcp_server.semantic_search(query="爬山", max_distance=0.3, account=ACCT)
    assert "error" not in res, res
    assert captured["max_distance"] == 0.3


def test_cli_semantic_has_max_distance_flag(captured, capsys):
    with pytest.raises(SystemExit) as ei:
        cli.main(["semantic", "爬山", "--max-distance", "0.25", "--account", ACCT])
    assert ei.value.code == 0
    assert captured["max_distance"] == 0.25


def test_hybrid_semantic_leg_relays_vector_degradations(monkeypatch):
    note = {"capability": "semantic_ann", "effect": "近似索引说明"}
    monkeypatch.setattr(vector, "semantic_search",
                        lambda *a, **k: {"hits": [], "degraded": [note]})
    hits, notes, _ = retrieval._semantic("q", account=ACCT, chat_id=None, limit=5,
                                         after_ts=None, before_ts=None, scope=UNRESTRICTED)
    assert hits == [] and notes == [note]


def test_mcp_next_offset_respects_the_candidate_window(env, tmp_path, monkeypatch):
    """截断时给的 next_offset 照做必须不越过 offset + limit ≤ K_MAX。"""
    import sqlite_vec
    acct = "wxid_testacct01_ab12"
    wx = tmp_path / "wx"
    (wx / acct / "db_storage").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    cm = messages.chat_md5(CHAT_A)
    # 4096 条等距向量：首尾各 10 条正文超长（触发预算截断），按 rowid 排序
    store.upsert_batch(env, [
        mk_row(acct, CHAT_A, i, ("长" * 400 if i <= 10 or i >= 4087 else "x"), ts=T0 + i)
        for i in range(1, 4097)])
    env.commit()
    ids = [r[0] for r in env.execute(
        "SELECT id FROM messages WHERE account=? ORDER BY id", (acct,))]
    blob = sqlite_vec.serialize_float32([1.0] + [0.0] * (vector.DIM - 1))
    env.executemany(
        "INSERT INTO vec_messages(msg_rowid, embedding, acct_chat, account, ts, preview)"
        " VALUES (?,?,?,?,?,?)",
        [(rid, blob, messages.acct_chat(acct, cm), acct, T0 + i, "")
         for i, rid in enumerate(ids, 1)])
    env.execute("INSERT INTO vector_meta(model_id, dim, built_at, embedded, skipped)"
                " VALUES (?,?,?,?,0)", (vector.MODEL_ID, vector.DIM, 0, len(ids)))
    env.execute("INSERT INTO vector_state(account, token, vectors) VALUES (?,?,?)",
                (acct, "tok", len(ids)))
    env.commit()

    class _Emb:
        def embed_query(self, _text):
            return [1.0] + [0.0] * (vector.DIM - 1)

    monkeypatch.setattr(vector, "default_embedder", lambda: _Emb())
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 1500)
    near = mcp_server.semantic_search(query="q", offset=vector.K_MAX - 10, account=acct)
    assert near["truncated"] is True and "next_offset" not in near
    low = mcp_server.semantic_search(query="q", offset=0, account=acct)
    assert low["next_offset"] == low["total"]


# ================================================================ 4. ANN（usearch）

N_ANN = 60


@pytest.fixture()
def ann_env(env, monkeypatch):
    """门槛调到 40：60 条消息（三个会话）就会建 ANN。"""
    monkeypatch.setattr(vector, "ANN_MIN_VECTORS", 40)
    rows = [((CHAT_A, CHAT_B, CHAT_C)[i % 3], i + 1, f"第{i}条消息正文", T0 + i)
            for i in range(N_ANN)]
    emb = _seed(env, rows)
    return SimpleNamespace(con=env, emb=emb)


def _state_token(con, acct=ACCT):
    row = con.execute("SELECT token FROM vector_state WHERE account=?", (acct,)).fetchone()
    return row[0] if row else None


def _ann_meta(acct=ACCT) -> dict:
    return json.loads(vector.ann_files(acct)[1].read_text())


@pytest.fixture()
def ann_calls(monkeypatch):
    calls: list = []
    real = vector._ann_candidates

    def spy(*a, **k):
        calls.append(1)
        return real(*a, **k)
    monkeypatch.setattr(vector, "_ann_candidates", spy)
    return calls


def _exact(monkeypatch, fn):
    """同一查询走精确路径（门槛抬到够不着）。"""
    with monkeypatch.context() as m:
        m.setattr(vector, "ANN_MIN_VECTORS", 10 ** 9)
        return fn()


@requires_usearch
def test_build_writes_ann_with_the_current_state(ann_env):
    idx, meta_path = vector.ann_files(ACCT)
    assert idx.is_file() and meta_path.is_file()
    assert idx.parent == vector.ann_dir() and idx.parent.parent == private.HOME_DIR
    meta = _ann_meta()
    assert meta["model"] == vector.MODEL_ID and meta["count"] == N_ANN
    assert meta["token"] == _state_token(ann_env.con) and meta["token"]
    assert meta["bytes"] == idx.stat().st_size
    assert [p.name for p in vector.ann_dir().iterdir() if "tmp" in p.name] == []


def test_no_ann_below_the_threshold(env, monkeypatch):
    monkeypatch.setattr(vector, "ANN_MIN_VECTORS", 1000)
    emb = _seed(env, [(CHAT_A, i, f"正文{i}", T0 + i) for i in range(1, 11)])
    assert not vector.ann_files(ACCT)[0].exists()
    res = vector.semantic_search("正文3", account=ACCT, embedder=emb)
    assert "degraded" not in res


@requires_usearch
def test_ann_global_query_returns_exact_distances(ann_env, ann_calls, monkeypatch):
    def q():
        return vector.semantic_search("第7条消息正文", account=ACCT, limit=10,
                                      embedder=ann_env.emb)
    ann = q()
    assert ann_calls, "全局查询、向量数过门槛、ANN 新鲜：应走 ANN"
    assert "degraded" not in ann
    n = len(ann_calls)
    exact = _exact(monkeypatch, q)
    assert len(ann_calls) == n
    assert [(h["msg_key"], h["distance"]) for h in ann["hits"]] == \
        [(h["msg_key"], h["distance"]) for h in exact["hits"]]
    assert ann["hits"][0]["content"] == "第7条消息正文" and ann["hits"][0]["distance"] < 1e-5


@requires_usearch
def test_ann_deep_page_matches_exact(ann_env, ann_calls, monkeypatch):
    def q():
        return vector.semantic_search("第9条消息正文", account=ACCT, limit=7, offset=21,
                                      embedder=ann_env.emb)
    ann = q()
    assert ann_calls
    assert [h["msg_key"] for h in ann["hits"]] == [h["msg_key"] for h in _exact(monkeypatch, q)["hits"]]


def test_chat_scoped_query_stays_exact(ann_env, ann_calls):
    res = vector.semantic_search("第7条消息正文", chat_id=CHAT_B, account=ACCT,
                                 embedder=ann_env.emb)
    assert ann_calls == [] and {h["chat_id"] for h in res["hits"]} == {CHAT_B}
    assert "degraded" not in res


@requires_usearch
def test_ann_honours_deny_list_and_tombstones(ann_env, ann_calls):
    con = ann_env.con
    # 第 3 条在 CHAT_A（i % 3 == 0），第 4 条在被拒读的 CHAT_B
    res = vector.semantic_search("第3条消息正文", account=ACCT, limit=50,
                                 scope=ReadScope((CHAT_B,)), embedder=ann_env.emb)
    assert ann_calls and res["hits"]
    assert CHAT_B not in {h["chat_id"] for h in res["hits"]}
    assert "第4条消息正文" not in _contents(res)
    top = res["hits"][0]
    assert top["content"] == "第3条消息正文"
    exclusions.add(con, [(top["msg_key"], ACCT, messages.chat_md5(top["chat_id"]))])
    con.commit()
    again = vector.semantic_search("第3条消息正文", account=ACCT, limit=50,
                                   scope=ReadScope((CHAT_B,)), embedder=ann_env.emb)
    assert top["msg_key"] not in {h["msg_key"] for h in again["hits"]}


@requires_usearch
def test_ann_refetch_and_cap_follow_the_exact_rules(env, monkeypatch, ann_calls):
    monkeypatch.setattr(vector, "ANN_MIN_VECTORS", 20)
    emb = _old_near_new_far(env, 50, 10)
    res = vector.semantic_search("问", account=ACCT, limit=5, embedder=emb, after_ts=T1)
    assert ann_calls and len(res["hits"]) == 5 and all(h["ts"] >= T1 for h in res["hits"])
    monkeypatch.setattr(vector, "K_MAX", 8)
    capped = vector.semantic_search("问", account=ACCT, limit=2, embedder=emb, after_ts=T1)
    assert capped["hits"] == [] and capped["candidates_capped"] is True


def _ann_notes(res) -> list[str]:
    return [d["effect"] for d in res.get("degraded", []) if d["capability"] == "semantic_ann"]


@requires_usearch
def test_stale_ann_after_new_vectors_falls_back_with_a_note(ann_env, ann_calls, monkeypatch):
    con, emb = ann_env.con, ann_env.emb
    before = _state_token(con)
    store.upsert_batch(con, [mk_row(ACCT, CHAT_A, 500, "新到的一条", ts=T1)])
    with monkeypatch.context() as m:                 # 这一轮不刷新 ANN：留下一份过期文件
        m.setattr(vector, "usearch_installed", lambda: False)
        vector.build_index(embedder=emb)
    assert _state_token(con) != before, "新写入向量必须换 token"
    res = vector.semantic_search("新到的一条", account=ACCT, embedder=emb)
    assert ann_calls == []
    notes = _ann_notes(res)
    assert notes and "过期" in notes[0] and "vector-build" in notes[0]
    assert res["hits"][0]["content"] == "新到的一条"      # 精确路径照常给对结果
    vector.build_index(embedder=emb)                 # 下一次构建把它刷新
    fresh = vector.semantic_search("新到的一条", account=ACCT, embedder=emb)
    assert ann_calls and "degraded" not in fresh
    # 刷新写的是增量：token 记在最近写的那一份（增量）上
    assert vector._ann_status(con, ACCT).head["token"] == _state_token(con)


def test_reembed_and_drop_change_the_state(ann_env):
    con = ann_env.con
    t0 = _state_token(con)
    row = con.execute("SELECT id, account FROM messages WHERE account=? LIMIT 1",
                      (ACCT,)).fetchone()
    vector._delete_vec(con, row)
    con.commit()
    assert _state_token(con) != t0
    t1 = _state_token(con)
    vector._delete_vec(con, row)                     # 已经没有向量：不该换 token
    con.commit()
    assert _state_token(con) == t1


@requires_usearch
def test_missing_ann_falls_back_with_a_note(ann_env, ann_calls):
    for p in vector.ann_files(ACCT):
        p.unlink()
    res = vector.semantic_search("第3条消息正文", account=ACCT, embedder=ann_env.emb)
    assert ann_calls == [] and res["hits"][0]["content"] == "第3条消息正文"
    notes = _ann_notes(res)
    assert notes and "vector-build" in notes[0]


@requires_usearch
def test_corrupt_ann_falls_back_with_a_note(ann_env, ann_calls):
    idx, _ = vector.ann_files(ACCT)
    idx.write_bytes(os.urandom(idx.stat().st_size))  # 大小不变：由 sha256 校验发现（复审修复后先于载入）
    res = vector.semantic_search("第3条消息正文", account=ACCT, embedder=ann_env.emb)
    assert ann_calls == [] and res["hits"][0]["content"] == "第3条消息正文"
    notes = _ann_notes(res)
    assert notes and "校验" in notes[0]


@requires_usearch
def test_truncated_or_garbled_meta_falls_back(ann_env, ann_calls):
    idx, meta_path = vector.ann_files(ACCT)
    with open(idx, "ab") as f:
        f.write(b"\0")
    res = vector.semantic_search("第3条消息正文", account=ACCT, embedder=ann_env.emb)
    assert ann_calls == [] and _ann_notes(res)
    meta_path.write_text("{不是 json")
    res = vector.semantic_search("第3条消息正文", account=ACCT, embedder=ann_env.emb)
    assert ann_calls == [] and _ann_notes(res)


@requires_usearch
def test_ann_from_another_model_is_stale(ann_env, ann_calls):
    _, meta_path = vector.ann_files(ACCT)
    meta = _ann_meta()
    meta["model"] = "fastembed:另一个模型:512"
    meta_path.write_text(json.dumps(meta))
    res = vector.semantic_search("第3条消息正文", account=ACCT, embedder=ann_env.emb)
    assert ann_calls == []
    notes = _ann_notes(res)
    assert notes and "模型" in notes[0]


def test_usearch_missing_notes_only_above_the_threshold(ann_env, monkeypatch):
    monkeypatch.setattr(vector, "usearch_installed", lambda: False)
    res = vector.semantic_search("第3条消息正文", account=ACCT, embedder=ann_env.emb)
    notes = _ann_notes(res)
    # 提示改为两个环境的真实装法（项目没发布到 PyPI，`pip install agent-wechat[semantic]` 装不到）
    assert notes and "--extra semantic" in notes[0] and "uv tool install" in notes[0]
    assert "pip install" not in notes[0]
    monkeypatch.setattr(vector, "ANN_MIN_VECTORS", 10 ** 9)
    res = vector.semantic_search("第3条消息正文", account=ACCT, embedder=ann_env.emb)
    assert "degraded" not in res


def test_build_drops_ann_once_below_the_threshold(ann_env, monkeypatch):
    monkeypatch.setattr(vector, "ANN_MIN_VECTORS", 10 ** 9)
    store.upsert_batch(ann_env.con, [mk_row(ACCT, CHAT_A, 900, "再来一条", ts=T1)])
    vector.build_index(embedder=ann_env.emb)
    assert not any(p.exists() for p in vector.ann_files(ACCT))


@requires_usearch
def test_full_rebuild_rebuilds_ann_with_a_new_state(ann_env):
    old = _ann_meta()["token"]
    vector.build_index(rebuild=True, embedder=ann_env.emb)
    meta = _ann_meta()
    assert meta["token"] != old and meta["token"] == _state_token(ann_env.con)
    assert meta["count"] == N_ANN


# ================================================================ 5. purge

@requires_usearch
def test_purge_chat_removes_the_ann_and_verify_catches_a_stale_copy(ann_env):
    idx, meta_path = vector.ann_files(ACCT)
    saved = (idx.read_bytes(), meta_path.read_text())
    token = _state_token(ann_env.con)
    ann_env.con.close()
    p = purge.plan_chat([{"account": ACCT, "chat_id": CHAT_A}])
    purge.execute_chat(p)
    assert not idx.exists() and not meta_path.exists()
    with store.open() as con:
        assert _state_token(con) not in (None, token)
    assert not [x for x in purge.verify_chat(p).leftover if "近似索引" in x]
    # 一份清除之前的 ANN 又出现了（比如并发构建晚一步写回）：核查必须报出来
    idx.write_bytes(saved[0])
    meta_path.write_text(saved[1])
    assert [x for x in purge.verify_chat(p).leftover if "近似索引" in x]


def test_purge_index_scope_covers_the_ann_dir(ann_env):
    ann_env.con.close()
    arts = [a for a in purge.known_artifacts() if a.path == vector.ann_dir()]
    assert len(arts) == 1 and arts[0].scope == "index" and arts[0].kind == "dir"
    assert arts[0].sensitive
    p = purge.plan(frozenset({"index"}))
    assert vector.ann_dir() in {i.artifact.path for i in p.items}
    purge.execute(p)
    assert not vector.ann_dir().exists()
    assert purge.verify(p).not_removed == ()


# ================================================================ 6. 写向量的地方都换 token、记变更日志

_WRITE_NAMES = ("_INSERT_VEC", "_INSERT_CHUNK", "VECTOR_DROP")
_DELETE_SQL = ("DELETE FROM vec_messages", "DELETE FROM vec_chunks")   # 主向量与长转发的分段（v4）
_STATE_TABLE = re.compile(r"(?<![A-Za-z0-9_])vector_state(?![A-Za-z0-9_])")
_LOG_TABLE = re.compile(r"(?<![A-Za-z0-9_])vector_changes(?![A-Za-z0-9_])")
# `record_vector_changes` 记日志的同时换 token（store 里它调 bump_vector_state）
_STATE_CALLS = ("bump_vector_state", "record_vector_changes")
_LOG_CALLS = ("record_vector_changes", "reset_vector_changes")


def _code_tokens(fn: ast.AST) -> list[str]:
    """函数体里**代码**用到的名字与字符串字面量（不含 docstring、不含嵌套函数——它们单独算）。"""
    out: list[str] = []
    body = list(getattr(fn, "body", []))
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]                              # docstring
    stack: list[ast.AST] = body
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(n, ast.Name):
            out.append(n.id)
        elif isinstance(n, ast.Attribute):
            out.append(n.attr)
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):
            out.append(n.value)
        stack.extend(ast.iter_child_nodes(n))
    return out


def test_every_vec_messages_writer_bumps_the_vector_state():
    """静态守卫：src 里每个会写 `vec_messages` / `vec_chunks` 的函数都必须同时动 `vector_state`
    （换 token 或清表）——漏一处，ANN 就会在向量变了之后仍被当成新鲜的；**并且**动变更日志
    `vector_changes`（逐行记、或整段作废）——漏一处，增量刷新出来的 ANN 就会缺行或多行。"""
    src = pathlib.Path(vector.__file__).parent
    writers, missing, no_log = [], [], []
    for f in sorted(src.rglob("*.py")):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            toks = _code_tokens(node)
            if any(t in _WRITE_NAMES or any(d in t for d in _DELETE_SQL) for t in toks):
                writers.append(f"{f.name}:{node.name}")
                if not any(t in _STATE_CALLS or _STATE_TABLE.search(t) for t in toks):
                    missing.append(f"{f.name}:{node.name}")
                if not any(t in _LOG_CALLS or _LOG_TABLE.search(t) for t in toks):
                    no_log.append(f"{f.name}:{node.name}")
    assert len(writers) >= 6, writers
    assert missing == [], missing
    assert no_log == [], no_log


# ================================================================ 拒读会话很多时的精确检索

N_MANY = 50


def _many_chats(con) -> MapEmbedder:
    """50 个会话各一条，第 i 个会话的那条离查询第 i 近（距离两两不同）。"""
    rows = [(f"c{i:02d}@chatroom", 1, f"会话{i}的一句", T0 + i) for i in range(N_MANY)]
    mapping = {f"会话{i}的一句": unit(0.99 - 0.015 * i, i + 1) for i in range(N_MANY)}
    mapping["问"] = E0
    return _seed(con, rows, mapping)


def _keyed(hits) -> list[tuple[str, float]]:
    return [(h["msg_key"], h["distance"]) for h in hits]


def _same_as_filtering_afterwards(emb, denied, **kw):
    """带拒读清单的结果 = 不带时取全量、去掉那些会话后的同一页（几种 offset / limit 都比）。"""
    full = vector.semantic_search("问", account=ACCT, limit=N_MANY, embedder=emb,
                                  max_distance=2, **kw)["hits"]
    md5s = {messages.chat_md5(c) for c in denied}
    want = [h for h in full if messages.chat_md5(h["chat_id"]) not in md5s]
    for limit, offset in ((5, 0), (10, 3), (N_MANY, 0)):
        res = vector.semantic_search("问", account=ACCT, limit=limit, offset=offset, embedder=emb,
                                     scope=ReadScope(tuple(denied)), max_distance=2, **kw)
        assert _keyed(res["hits"]) == _keyed(want[offset:offset + limit]), (limit, offset)
    return want


@pytest.mark.parametrize("n_denied", [0, 3, 8, 9, 14, 20, 30, 40])
def test_exact_search_with_many_denied_chats_matches_filtering_afterwards(env, n_denied):
    """sqlite-vec 0.1.9 的 KNN 约束一多（约 14 条 `acct_chat != ?` 起，且不单调）就报
    `unable to use function MATCH in the requested context`。拒读的恰是最近的那几个会话：逼出补取。"""
    emb = _many_chats(env)
    want = _same_as_filtering_afterwards(emb, [f"c{i:02d}@chatroom" for i in range(n_denied)])
    assert len(want) == N_MANY - n_denied


def test_denied_chats_absent_from_the_account_cost_nothing(env):
    """拒读清单里大半是本账号没有的会话（别的账号的、早删光的）：只下推本账号真有的那几个。"""
    emb = _many_chats(env)
    denied = [f"gone{i}@chatroom" for i in range(40)] + ["c00@chatroom", "c01@chatroom"]
    assert len(_same_as_filtering_afterwards(emb, denied)) == N_MANY - 2


def test_chat_scoped_search_ignores_a_long_deny_list(env):
    """限定会话时入口已核过它不在拒读清单里，拒读条件不必（也不能大量）下推。"""
    emb = _many_chats(env)
    denied = [f"c{i:02d}@chatroom" for i in range(40)]
    base = vector.semantic_search("问", chat_id="c45@chatroom", account=ACCT, embedder=emb,
                                  max_distance=2)
    res = vector.semantic_search("问", chat_id="c45@chatroom", account=ACCT, embedder=emb,
                                 max_distance=2, scope=ReadScope(tuple(denied)))
    assert res["hits"] and _keyed(res["hits"]) == _keyed(base["hits"])
    # 直接调 core、点名的会话本身被拒：仍然什么都不给
    gone = vector.semantic_search("问", chat_id="c03@chatroom", account=ACCT, embedder=emb,
                                  max_distance=2, scope=ReadScope(tuple(denied)))
    assert gone["hits"] == []


@requires_usearch
def test_global_search_without_ann_and_many_denied_chats(env, monkeypatch, ann_calls):
    """够 ANN 门槛、但近似索引缺失时回落精确扫描：同样不能因拒读清单长而报错。"""
    monkeypatch.setattr(vector, "ANN_MIN_VECTORS", 40)
    emb = _many_chats(env)
    for p in vector.ann_files(ACCT):
        p.unlink()
    denied = [f"c{i:02d}@chatroom" for i in range(20)]
    res = vector.semantic_search("问", account=ACCT, limit=5, embedder=emb, max_distance=2,
                                 scope=ReadScope(tuple(denied)))
    assert ann_calls == [] and _ann_notes(res)
    assert [h["chat_id"] for h in res["hits"]] == [f"c{i:02d}@chatroom" for i in range(20, 25)]


# ================================================================ 按账号判断索引是否为空

def test_account_without_vectors_says_the_index_is_empty(env):
    """全库有向量（别的账号的），当前账号一条都没有：报空索引，而不是安静地返回空结果。"""
    emb = _seed(env, [(CHAT_A, 1, "别的账号的一句", T0)], acct="acct_other")
    with pytest.raises(errors.VectorIndexEmpty):
        vector.semantic_search("别的账号的一句", account=ACCT, embedder=emb)
    with pytest.raises(errors.VectorIndexEmpty):
        vector.semantic_search("别的账号的一句", chat_id=CHAT_A, account=ACCT, embedder=emb)
    assert vector.semantic_search("别的账号的一句", account="acct_other", embedder=emb)["hits"]


def test_account_whose_messages_are_all_unembeddable_says_the_index_is_empty(env):
    """当前账号有消息、构建也跑过，但没有一条可嵌入（全是图片）：同样报空索引。"""
    store.upsert_batch(env, [mk_row(ACCT, CHAT_A, i, "[image]", msg_type=3, ts=T0 + i)
                             for i in range(1, 4)])
    emb = _seed(env, [(CHAT_A, 1, "别的账号的一句", T0)], acct="acct_other")
    with pytest.raises(errors.VectorIndexEmpty):
        vector.semantic_search("别的账号的一句", account=ACCT, embedder=emb)


def test_legacy_account_without_a_state_row_is_not_reported_empty(env):
    """向量建于有 `vector_state` 之前（整张表空），之后别的账号先有了行（对它 purge --chat、构建被打断）：
    没有行的旧账号仍有向量，不能报「请先构建」。"""
    emb = _seed(env, [(CHAT_A, 1, "旧账号的一句", T0)])
    _seed(env, [(CHAT_A, 1, "别的账号的一句", T0)], acct="acct_other")
    env.execute("DELETE FROM vector_state")
    store.bump_vector_state(env, "acct_other")
    env.commit()
    res = vector.semantic_search("旧账号的一句", account=ACCT, embedder=emb)
    assert _contents(res)[0] == "旧账号的一句"


# ================================================================ 验完 sha256 到打开之间被换掉

@requires_usearch
def test_ann_swapped_between_verify_and_open_is_not_used(ann_env, ann_calls, monkeypatch, tmp_path):
    from usearch.index import Index
    import numpy as np
    idx, _ = vector.ann_files(ACCT)
    n = len(Index.restore(str(idx), view=True))
    other = Index(ndim=vector.DIM, metric="cos", dtype="i8")
    rng = np.random.default_rng(0)
    other.add(np.arange(1, n + 1, dtype=np.uint64),
              rng.standard_normal((n, vector.DIM)).astype(np.float32))
    swap = tmp_path / "other.usearch"
    other.save(str(swap))                             # 条数相同、内容不同、没验过的文件
    real = vector._verify_ann

    def verify_then_swap(st, account):
        bad = real(st, account)
        os.replace(swap, idx)
        return bad
    monkeypatch.setattr(vector, "_verify_ann", verify_then_swap)
    res = vector.semantic_search("第3条消息正文", account=ACCT, embedder=ann_env.emb)
    assert ann_calls == [], "载入的不是验过的那份，不能用"
    assert _ann_notes(res) and res["hits"][0]["content"] == "第3条消息正文"


# ================================================================ 重嵌失败也刷新近似索引

@requires_usearch
def test_reembed_failure_still_refreshes_the_ann(ann_env):
    con, emb = ann_env.con, ann_env.emb
    store.upsert_batch(con, [mk_row(ACCT, CHAT_A, 500, "新到的一条", ts=T1)])   # 前向扫描
    store.upsert_batch(con, [mk_row(ACCT, CHAT_A, 1, "改后嵌不了的正文", ts=T0)])  # 进重嵌队列

    class Poison(MapEmbedder):
        def embed(self, texts):
            if any("嵌不了" in t for t in texts):
                raise RuntimeError("这条嵌不了")
            return super().embed(texts)

    with pytest.raises(errors.VectorError, match="重嵌失败"):
        vector.build_index(embedder=Poison(emb.mapping))
    # 前向扫描写进去的新向量照样进了近似索引，向量数也记上了
    assert vector._ann_status(con, ACCT).head["token"] == _state_token(con)
    total = con.execute("SELECT count(*) FROM vec_messages").fetchone()[0]
    assert vector._meta(con)["embedded"] == total == N_ANN + 1
    assert store.reembed_queue_stats(con, ACCT)["failed"] == 1
