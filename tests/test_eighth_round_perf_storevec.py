"""第八轮性能专项：会话聚合覆盖索引与向量空增量跳过整表 count（合成数据）。"""
from __future__ import annotations

import sqlite3

import pytest

from agent_wechat import private, store, vector
from helpers import mk_row

ACCT = "wxid_t_a1b2"
CHAT = "wxid_friend01"


def vec():
    return [1.0] + [0.0] * (vector.DIM - 1)


class FakeEmbedder:
    def embed(self, texts):
        return [vec() for _ in texts]

    def embed_query(self, text):
        return vec()


def test_chats_in_index_uses_covering_index_and_matches_semantics(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    with store.open() as con:
        store.upsert_batch(con, [
            mk_row(ACCT, CHAT, 1, "甲", ts=1_700_000_001),
            mk_row(ACCT, CHAT, 2, "乙", ts=1_700_000_002),
            mk_row(ACCT, "wxid_friend02", 1, "丙", ts=1_700_000_003),
        ])
        before = store.chats_in_index(con, ACCT, limit=50)
        con.execute("DROP INDEX IF EXISTS idx_msg_chat_md5")
        after_drop = store.chats_in_index(con, ACCT, limit=50)
        assert before == after_drop
        assert {r["chat_id"]: r["messages"] for r in before} == {CHAT: 2, "wxid_friend02": 1}
        # 覆盖索引在下次 open 的 ensure 里自动重建
    with store.open() as con:
        names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert "idx_msg_chat_md5" in names
        plan = [str(tuple(r)) for r in con.execute(
            "EXPLAIN QUERY PLAN SELECT account, chat_md5, count(*), max(ts) FROM messages "
            "WHERE account = ? GROUP BY chat_md5 ORDER BY max(ts) DESC LIMIT 50", (ACCT,))]
        assert any("idx_msg_chat_md5" in p for p in plan), plan


def _trace_connect(trace: list[str]):
    real = vector.connect

    def wrapped():
        con = real()
        con.set_trace_callback(trace.append)
        return con

    return wrapped


def test_empty_incremental_vector_build_skips_full_table_count(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    monkeypatch.setattr(vector, "MODEL_CACHE_DIR", home / "models")
    with store.open() as con:
        store.upsert_batch(con, [mk_row(ACCT, CHAT, 1, "合成消息内容一二", ts=1_700_000_001),
                                 mk_row(ACCT, CHAT, 2, "合成消息内容三四", ts=1_700_000_002)])
    first = vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    assert first["embedded_this_run"] == 2

    trace: list[str] = []
    monkeypatch.setattr(vector, "connect", _trace_connect(trace))
    second = vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    assert second == {"embedded_this_run": 0, "skipped_this_run": 0}
    scans = [q for q in trace if "count(*)" in q.lower()
             and ("vec_messages" in q or "vec_chunks" in q)]
    assert scans == []
    with vector.connect() as con:
        meta = vector._meta(con)
        assert meta is not None and int(meta["embedded"]) == 2


def test_incremental_vector_build_still_updates_after_new_message(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    monkeypatch.setattr(vector, "MODEL_CACHE_DIR", home / "models")
    with store.open() as con:
        store.upsert_batch(con, [mk_row(ACCT, CHAT, 1, "第一条合成消息", ts=1_700_000_001)])
    assert vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())["embedded_this_run"] == 1
    with store.open() as con:
        store.upsert_batch(con, [mk_row(ACCT, CHAT, 2, "第二条合成消息", ts=1_700_000_002)])
    res = vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    assert res["embedded_this_run"] == 1
    with vector.connect() as con:
        meta = vector._meta(con)
        assert meta is not None and int(meta["embedded"]) == 2


def test_empty_incremental_with_skipped_messages_updates_meta(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    monkeypatch.setattr(vector, "MODEL_CACHE_DIR", home / "models")
    with store.open() as con:
        store.upsert_batch(con, [mk_row(ACCT, CHAT, 1, "可嵌入的消息内容", ts=1_700_000_001)])
    assert vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())["embedded_this_run"] == 1
    with store.open() as con:
        store.upsert_batch(con, [mk_row(ACCT, CHAT, 2, "短", ts=1_700_000_002)])
    res = vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    assert res == {"embedded_this_run": 0, "skipped_this_run": 1}
    with vector.connect() as con:
        meta = vector._meta(con)
        assert meta is not None
        assert (int(meta["embedded"]), int(meta["skipped"])) == (1, 1)
