"""第八轮性能专项：检索稠密 FTS 命中短路（合成数据，不碰真实目录）。"""
from __future__ import annotations

import pytest

from agent_wechat import exclusions, private, search, store
from helpers import mk_row

ACCT = "wxid_t_a1b2"
FRIEND = "wxid_friend01"


@pytest.fixture()
def indexed(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    with store.open() as con:
        store.upsert_batch(con, [
            mk_row(ACCT, FRIEND, 1, "聊天内容一", ts=1_700_000_001),
            mk_row(ACCT, FRIEND, 2, "普通内容", ts=1_700_000_002),
            mk_row(ACCT, FRIEND, 3, "今天聊天内容", ts=1_700_000_003),
            mk_row(ACCT, FRIEND, 4, "聊天内容讨论", ts=1_700_000_004),
            mk_row(ACCT, "wxid_friend02", 1, "聊天内容通知", ts=1_700_000_005),
        ])
    return home


def _hits(query: str, **kw):
    res = search.search(query, limit=kw.pop("limit", 20), account=ACCT, **kw)
    return [(h["msg_key"], h.get("snip"), h.get("content")) for h in res["hits"]], res


def test_dense_short_circuit_matches_old_path(indexed, monkeypatch):
    # 把阈值降到很小，强制走稠密短路；与禁用阈值的老路径对比。
    monkeypatch.setattr(search, "_FTS_DENSE", 2)
    monkeypatch.setattr(search, "_FTS_DENSE_WINDOW_MIN", 10)
    monkeypatch.setattr(search, "_FTS_DENSE_WINDOW_FACTOR", 2)
    new_hits, new_res = _hits("聊天内容")
    monkeypatch.setattr(search, "_FTS_DENSE", 10**9)
    old_hits, old_res = _hits("聊天内容")
    assert new_res["mode"] == "fts"
    assert new_hits == old_hits
    assert len(new_hits) == 4
    assert all("【聊天内容】" in (snip or "") for _, snip, _ in new_hits)


def test_dense_short_circuit_with_filters_tags_and_time_window(indexed, monkeypatch):
    monkeypatch.setattr(search, "_FTS_DENSE", 2)
    monkeypatch.setattr(search, "_FTS_DENSE_WINDOW_MIN", 10)
    for kw in ({"chat_id": FRIEND},
               {"before_ts": 1_700_000_004},
               {"after_ts": 1_700_000_002, "before_ts": 1_700_000_005},
               {"limit": 2}):
        new_hits, _ = _hits("聊天内容", **kw)
        monkeypatch.setattr(search, "_FTS_DENSE", 10**9)
        old_hits, _ = _hits("聊天内容", **kw)
        monkeypatch.setattr(search, "_FTS_DENSE", 2)
        assert new_hits == old_hits, kw


def test_dense_short_circuit_sparse_or_no_match_falls_back(indexed, monkeypatch):
    monkeypatch.setattr(search, "_FTS_DENSE", 100)
    hits, res = _hits("聊天内容")
    assert res["mode"] == "fts"
    assert len(hits) == 4
    # 窗口里命中不足 limit 时回落普通查询也能得到正确结果
    monkeypatch.setattr(search, "_FTS_DENSE", 2)
    hits2, res2 = _hits("聊天内容", limit=10)
    monkeypatch.setattr(search, "_FTS_DENSE", 10**9)
    hits_old, _ = _hits("聊天内容", limit=10)
    assert hits2 == hits_old and len(hits2) == 4


def test_dense_short_circuit_respects_exclusions(indexed, monkeypatch):
    with store.open() as con:
        exclusions.add_from_messages(con, ACCT, FRIEND)
    monkeypatch.setattr(search, "_FTS_DENSE", 2)
    monkeypatch.setattr(search, "_FTS_DENSE_WINDOW_MIN", 10)
    hits, res = _hits("聊天内容")
    assert res["mode"] == "fts"
    assert len(hits) == 1 and hits[0][2] == "聊天内容通知"


def test_dense_short_circuit_unicode_case_folding(indexed, monkeypatch):
    with store.open() as con:
        store.upsert_batch(con, [
            mk_row(ACCT, FRIEND, 10, "ÄÖÜ 测试内容", ts=1_700_000_010),
            mk_row(ACCT, FRIEND, 11, "äöü 测试内容", ts=1_700_000_011),
        ])
    monkeypatch.setattr(search, "_FTS_DENSE", 2)
    monkeypatch.setattr(search, "_FTS_DENSE_WINDOW_MIN", 10)
    hits, _ = _hits("äöü")
    monkeypatch.setattr(search, "_FTS_DENSE", 10**9)
    old, _ = _hits("äöü")
    assert hits == old
