"""全文索引与正文表失同步（库损坏后用 `.recover` 抢救、表丢了又被 `connect()` 建回空表）：
下一趟导出按行数核账并重建。合成加密库 / 合成索引库。
"""
from __future__ import annotations

import pytest

from agent_wechat import export, search, store
from test_reader_export_pipeline import ACCT, FRIEND, T0, build_shard
from test_sync_audit import SHARD, _base, _rows


def _sql(*statements: str) -> None:
    with store.open() as con:
        for s in statements:
            con.execute(s)


def _found(query: str) -> tuple[int, str, list]:
    res = search.search(query, account=ACCT)
    return res["total"], res["mode"], res["degraded"]


@pytest.mark.parametrize("damage", [
    "DROP TABLE messages_fts",
    "DELETE FROM messages_fts_docsize WHERE id > 1",       # 抢救回来的库缺了一截
], ids=["table_lost", "docsize_partial"])
def test_export_rebuilds_the_message_index(tmp_path, monkeypatch, damage):
    _base(tmp_path, monkeypatch, _rows(3))
    export.run_export(ACCT)
    _sql(damage)
    export.run_export(ACCT)                                 # 源里没有新消息
    assert _found("版正文") == (3, "fts", [])
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM messages_fts_docsize").fetchone()[0] == 3


def test_a_revoke_after_the_index_was_lost_does_not_fail_the_export(tmp_path, monkeypatch):
    wx_root, _ = _base(tmp_path, monkeypatch, _rows(3))
    export.run_export(ACCT)
    _sql("DROP TABLE messages_fts")
    rows = _rows(3)
    rows[1] = (2, 10000, 1, T0 + 2, "对方撤回了一条消息", 0)
    build_shard(wx_root, ACCT, SHARD, {FRIEND: rows}, [FRIEND])
    export.run_export(ACCT)
    assert _found("撤回了")[:2] == (1, "fts")
    assert _found("版正文")[:2] == (2, "fts")


def test_a_chat_limited_export_repairs_too(tmp_path, monkeypatch):
    _base(tmp_path, monkeypatch, _rows(3))
    export.run_export(ACCT)
    _sql("DROP TABLE messages_fts")
    export.run_export(ACCT, chat_id=FRIEND)
    assert _found("版正文") == (3, "fts", [])


def _seed_side_texts() -> None:
    _sql("INSERT INTO msg_aux_text(msg_key, kind, text) VALUES ('k-aux', 'quote', '引用原文内容')",
         "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text, engine,"
         " status, created_at) VALUES ('k-d|ocr', 'k-d', 'wxid_testacct01', 'wxid_friend01',"
         " 'ocr', '识别出的文字', 'e', 'auto', 1)")


def _side_hits() -> tuple[int, int]:
    with store.open() as con:
        return tuple(con.execute(f"SELECT count(*) FROM {t} WHERE {t} MATCH ?", (q,)).fetchone()[0]
                     for t, q in (("msg_aux_fts", "引用原文"), ("derived_fts", "识别出的")))


def test_export_refills_the_aux_and_derived_indexes(tmp_path, monkeypatch):
    _base(tmp_path, monkeypatch, _rows(1))
    export.run_export(ACCT)
    _seed_side_texts()
    assert _side_hits() == (1, 1)
    _sql("DROP TABLE msg_aux_fts", "DROP TABLE derived_fts")
    assert _side_hits() == (0, 0)                          # connect() 只建回空表
    export.run_export(ACCT)
    assert _side_hits() == (1, 1)
    with store.open() as con:
        if store.FTS_SECURE_DELETE_SUPPORTED:
            for t in ("msg_aux_fts", "derived_fts"):
                assert con.execute(f"SELECT v FROM {t}_config WHERE k='secure-delete'"
                                   ).fetchone()[0] == 1, t
        # 触发器仍在跟随新表
        con.execute("UPDATE derived_text SET text='改过的识别结果' WHERE derivation_id='k-d|ocr'")
        assert con.execute("SELECT count(*) FROM derived_fts WHERE derived_fts MATCH '改过的识别'"
                           ).fetchone()[0] == 1


def _repair_statements(con) -> list[str]:
    seen: list[str] = []
    con.set_trace_callback(seen.append)
    try:
        store.repair_text_indexes(con)
    finally:
        con.set_trace_callback(None)
    return seen


def test_matching_counts_write_nothing(tmp_path, monkeypatch):
    _base(tmp_path, monkeypatch, _rows(3))
    export.run_export(ACCT)
    _seed_side_texts()

    def writes(statements: list[str]) -> list[str]:
        return [s for s in statements if s.split()[0].upper() in ("INSERT", "DELETE", "UPDATE",
                                                                  "DROP", "CREATE")]

    with store.open() as con:
        before = con.total_changes
        assert writes(_repair_statements(con)) == []
        assert con.total_changes == before
    _sql("DROP TABLE messages_fts")
    with store.open() as con:                              # 正对照：失同步时确实发 rebuild
        assert any("'rebuild'" in s for s in _repair_statements(con))


def test_a_bulk_load_in_progress_is_left_alone(tmp_path, monkeypatch):
    """首次导出灌库中全文索引本来就是空的，别的导出不去重建它。"""
    _base(tmp_path, monkeypatch, _rows(3))
    export.run_export(ACCT)
    _sql("DROP TABLE messages_fts")
    monkeypatch.setattr(store, "_bulk_active", 1)
    with store.open() as con:
        import os
        import time
        con.execute("INSERT INTO fts_bulk_pending(pid, started_at) VALUES (?, ?)",
                    (os.getpid(), int(time.time())))
        con.commit()
        assert not any("'rebuild'" in s for s in _repair_statements(con))
