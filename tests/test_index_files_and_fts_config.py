"""索引库与排除清单的文件形态、FTS secure-delete 的连接时自愈、索引不可用时的修法提示。

- 两个库都是 WAL：`store.connect()` 里那句不带库名的 `PRAGMA journal_mode=WAL` 作用于已 ATTACH 的
  排除清单。`exclusions.db-wal` / `-shm` / `-journal` 是已知产物，`purge --all` 的计划不把它们当散落条目。
- secure-delete 不只在迁移那一刻开：任何一张 FTS 表的 `*_config` 缺了，下一次写连接补上。
- `index_unavailable` 的修法走 `purge --index`（连 `-wal` / `-shm` / `-journal` 一起删），不让人手删 index.db。

合成索引库，全在 tmp（`test_cli._isolate`）。
"""
from __future__ import annotations

import sqlite3

import pytest

from agent_wechat import purge, store

from test_cli import _isolate

FTS_TABLES = ("messages_fts", "derived_fts", "msg_aux_fts", "msg_short_fts")


@pytest.fixture()
def home(tmp_path, monkeypatch):
    return _isolate(tmp_path, monkeypatch)


def test_index_and_exclusions_are_both_wal(home):
    with store.open() as con:
        assert con.execute("PRAGMA main.journal_mode").fetchone()[0] == "wal"
        assert con.execute("PRAGMA exclusions.journal_mode").fetchone()[0] == "wal"


def test_all_plan_lists_exclusions_wal_and_shm_as_known_artifacts(home):
    wal, shm, journal = (home / "exclusions.db-wal", home / "exclusions.db-shm",
                         home / "exclusions.db-journal")
    con = store.connect()            # 连接开着：两个旁路文件在盘上（最后一条连接关闭时才收掉）
    try:
        con.execute("INSERT INTO exclusions.excluded(msg_key, account, chat_md5, excluded_at) "
                    "VALUES ('a|b|message_0.db|1|1', 'a', 'b', 0)")
        con.commit()
        assert wal.exists() and shm.exists()
        plan = purge.plan(frozenset(), all_=True)
    finally:
        con.close()
    loose = {e.path for e in plan.loose}
    assert wal not in loose and shm not in loose and journal not in loose, \
        "排除清单的 -wal / -shm / -journal 不是来历不明的散落条目"
    items = {i.artifact.path: i.artifact for i in plan.items}
    for p in (wal, shm, journal):
        assert p in items and items[p].sensitive and items[p].scope is None, items.get(p)
    assert [a.path for a in items.values() if a.unrebuildable] == [home / "exclusions.db"], \
        "「不可重建」仍只挂在基库上（计划表单列一次）"


@pytest.mark.skipif(not store.FTS_SECURE_DELETE_SUPPORTED, reason="SQLite < 3.42 不认 secure-delete")
def test_connect_restores_missing_secure_delete_on_every_fts_table(home):
    """迁移当时的 SQLite 不支持（v8 / v13 / v14 成了空迁移）、或表被删后由 ensure 建回：配置缺了，
    下一次连接补上。"""
    with store.open() as con:
        for t in FTS_TABLES:
            con.execute(f"DELETE FROM {t}_config WHERE k='secure-delete'")
    with store.open() as con:
        got = {t: [r[0] for r in con.execute(f"SELECT v FROM {t}_config WHERE k='secure-delete'")]
               for t in FTS_TABLES}
    assert got == {t: [1] for t in FTS_TABLES}


def test_connect_on_a_healthy_index_writes_nothing(home):
    """常态（配置都在）只读：每次连接不为这件事拿写锁。"""
    with store.open():
        pass
    con = store.connect()
    try:
        assert con.total_changes == 0 and not con.in_transaction
    finally:
        con.close()


def test_index_unavailable_hint_points_to_purge_index():
    """手删 index.db 会留下装着明文页的 -wal / -shm；修法与 purge 的提示一致。"""
    exc = store.index_unavailable(sqlite3.DatabaseError("file is not a database"))
    assert "agent-wechat purge --index" in (exc.hint or "")
    assert "删除 index.db" not in (exc.hint or "")
