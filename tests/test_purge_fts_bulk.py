"""`purge --chat` / `purge --parts` 删大批行时 FTS 的抹零路径。

FTS5 的 `secure-delete` 逐行把被删词元从段里抹掉，删几万行时极慢、全程持写锁。待删行数超过
`store.FTS_BULK_PURGE_ROWS` 时改走「关 secure-delete → 删 → `PRAGMA secure_delete=ON` 下 optimize →
恢复 secure-delete」，同一事务。两条路径都要做到：删后（checkpoint 之后）库文件与 -wal 的**字节**
里扫不到被删会话的正文、trigram 与短词词元；secure-delete 配置无论成功还是中途失败都回到开着。

合成库全在 tmp（同 test_cli._isolate）；大路径把阈值在测试里调小。

灌库走 `store.open()`，连接默认开着 `PRAGMA secure_delete=FAST`（`store.connect()`）：不开时，写入
期间的页重排会在**活页的未分配区**留下旧单元的副本（实测本数据形态下 `messages_fts_data` 一页里留
一个 trigram），那是删除之前就有的、逐行抹零碰不到它。`test_write_connections_default_to_fast_secure_delete`
守住这项默认。
"""
from __future__ import annotations

import pathlib
import sqlite3
import zlib

import pytest

from agent_wechat import appmsg, errors, private, purge, store

from helpers import mk_row
from test_cli import _isolate

pytestmark = pytest.mark.skipif(not store.FTS_SECURE_DELETE_SUPPORTED,
                                reason="SQLite < 3.42 没有 FTS5 secure-delete")

ACCT = "wxid_testacct01"
KEEP = "keep@chatroom"
GONE = "gone@chatroom"
SECRET = "龘靐齉齾"          # 只在被删会话里出现的字
QUOTE = f"引用{SECRET}原文"
N_GONE = 60
N_KEEP = 900
ALL_ON = {t: [1] for t in store.SECURE_DELETE_FTS}


def _secret(i: int) -> str:
    return f"{SECRET}{i}鱻"


def _needles() -> set[bytes]:
    """被删会话留下来就算泄露的字节：正文、含那几个字的 trigram、短词索引的双字词元（UTF-8 十六进制）。"""
    out = {SECRET.encode(), QUOTE.encode()}
    for t in [_secret(i) for i in range(N_GONE)] + [QUOTE]:
        out |= {t[i:i + 3].encode() for i in range(len(t) - 2) if any(c in SECRET for c in t[i:i + 3])}
    out |= {SECRET[i:i + 2].encode().hex().encode() for i in range(len(SECRET) - 1)}
    return out


def _file_bytes() -> bytes:
    with store.open() as con:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return b"".join(p.read_bytes() for p in sorted(pathlib.Path(store.DB_PATH).parent.glob("index.db*")))


def _secure_delete_config() -> dict[str, list[int]]:
    con = sqlite3.connect(private.sqlite_ro_uri(pathlib.Path(store.DB_PATH)), uri=True)
    try:
        return {t: [r[0] for r in con.execute(f"SELECT v FROM {t}_config WHERE k='secure-delete'")]
                for t in store.SECURE_DELETE_FTS}
    finally:
        con.close()


def _seed(tmp_path, monkeypatch) -> None:
    """先灌一批保留会话（库页先分裂开），再交错写两个会话；被删会话另带一条引用原文（辅助 FTS）。"""
    _isolate(tmp_path, monkeypatch)
    with store.open() as con:
        lid = 0

        def keep():
            nonlocal lid
            lid += 1
            return mk_row(ACCT, KEEP, lid, f"保留会话的第{lid}条普通消息", ts=1_700_000_000 + lid)

        for _ in range(N_KEEP // 300):
            store.upsert_batch(con, [keep() for _ in range(300)])
            con.commit()
        for b in range(N_GONE // 20):
            rows = []
            for j in range(20):
                lid += 1
                rows += [mk_row(ACCT, GONE, lid, _secret(b * 20 + j), ts=1_700_000_000 + lid), keep()]
            store.upsert_batch(con, rows)
            con.commit()
        gone_key = con.execute("SELECT msg_key FROM messages WHERE chat_id=? ORDER BY id LIMIT 1",
                               (GONE,)).fetchone()[0]
        con.execute(f"INSERT INTO {store.PARTS_TABLE}(msg_key, appmsg_type, raw_xml) VALUES (?, 57, ?)",
                    (gone_key, zlib.compress(b"<appmsg/>")))
        con.execute(f"INSERT INTO {store.AUX_TABLE}(msg_key, kind, text) VALUES (?, ?, ?)",
                    (gone_key, appmsg.AUX_QUOTE, QUOTE))
        con.commit()


def _gone_plan() -> purge.ChatPlan:
    return purge.plan_chat([{"account": ACCT, "chat_id": GONE}])


@pytest.mark.parametrize("bulk", [False, True], ids=["per-row", "bulk"])
def test_purge_chat_leaves_no_bytes_of_the_deleted_chat_on_disk(bulk, tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch)
    if bulk:
        monkeypatch.setattr(store, "FTS_BULK_PURGE_ROWS", 10)
    before = _file_bytes()
    present = {n for n in _needles() if n in before}
    assert {SECRET.encode(), QUOTE.encode()} <= present and len(present) > 10, "前提：删之前文件里有"
    plan = _gone_plan()
    purge.execute_chat(plan)
    assert purge.verify_chat(plan).leftover == ()
    after = _file_bytes()
    assert sorted(n.decode() for n in present if n in after) == []
    assert _secure_delete_config() == ALL_ON
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM messages WHERE chat_id=?", (KEEP,)).fetchone()[0] \
            == N_KEEP + N_GONE
        hits = con.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH '保留会话'"
                           ).fetchone()[0]
        assert hits == N_KEEP + N_GONE, "optimize 之后保留会话照样搜得到"


def _traced_delete(con) -> list[str]:
    seen: list[str] = []
    con.set_trace_callback(seen.append)
    try:
        con.execute("BEGIN IMMEDIATE")
        store.delete_chat(con, account=ACCT, chat_id=GONE)
        con.commit()
    finally:
        con.set_trace_callback(None)
    return seen


def test_delete_chat_switches_to_optimize_only_above_the_threshold(tmp_path, monkeypatch):
    """阈值之上：四张 FTS 各关一次、optimize 一次、开回一次；之下：一条都不发（逐行抹零）。"""
    _seed(tmp_path, monkeypatch)
    assert store.FTS_BULK_PURGE_ROWS > N_GONE + 1
    with store.open() as con:
        con.execute("PRAGMA secure_delete=ON")
        small = _traced_delete(con)
    assert not [s for s in small if "optimize" in s or "'secure-delete'" in s]

    _seed(tmp_path / "again", monkeypatch)
    monkeypatch.setattr(store, "FTS_BULK_PURGE_ROWS", 10)
    with store.open() as con:
        con.execute("PRAGMA secure_delete=ON")
        big = _traced_delete(con)
    for t in store.SECURE_DELETE_FTS:
        assert [s for s in big if s.startswith(f"INSERT INTO {t}({t}")] == [
            f"INSERT INTO {t}({t}, rank) VALUES('secure-delete', 0)",
            f"INSERT INTO {t}({t}) VALUES('optimize')",
            f"INSERT INTO {t}({t}, rank) VALUES('secure-delete', 1)"], t
    assert _secure_delete_config() == ALL_ON


def _fail_after_delete(monkeypatch) -> None:
    real = store._delete_chat_rows

    def boom(*a, **kw):
        real(*a, **kw)
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(store, "_delete_chat_rows", boom)


def test_bulk_delete_failure_rolls_back_and_keeps_secure_delete_on(tmp_path, monkeypatch):
    """purge 路径：删到一半出错 → 整个事务回滚，行都在、配置开着；之后重跑照常删干净。"""
    _seed(tmp_path, monkeypatch)
    monkeypatch.setattr(store, "FTS_BULK_PURGE_ROWS", 10)
    with monkeypatch.context() as m:
        _fail_after_delete(m)
        with pytest.raises(errors.PurgeRefused):
            purge.execute_chat(_gone_plan())
    assert _secure_delete_config() == ALL_ON
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM messages WHERE chat_id=?", (GONE,)).fetchone()[0] \
            == N_GONE
    plan = _gone_plan()
    purge.execute_chat(plan)
    assert purge.verify_chat(plan).leftover == ()


def test_bulk_delete_restores_secure_delete_even_if_the_caller_commits_after_an_error(
        tmp_path, monkeypatch):
    """调用方吞掉异常照样提交：块内抛错时配置已经开回，「关着」不会落进库。"""
    _seed(tmp_path, monkeypatch)
    monkeypatch.setattr(store, "FTS_BULK_PURGE_ROWS", 10)
    _fail_after_delete(monkeypatch)
    with store.open() as con:
        con.execute("PRAGMA secure_delete=ON")
        con.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError):
            store.delete_chat(con, account=ACCT, chat_id=GONE)
        con.commit()
    assert _secure_delete_config() == ALL_ON


def test_purge_parts_takes_the_bulk_path_above_the_threshold(tmp_path, monkeypatch):
    """`--parts` 整表删辅助文本：行数过阈值时同样关 → 删 → optimize → 开回，文件里不留引用原文。"""
    _seed(tmp_path, monkeypatch)
    monkeypatch.setattr(store, "FTS_BULK_PURGE_ROWS", 0)
    calls: list[tuple[tuple[str, ...], int]] = []
    real = store.fts_bulk_delete

    def spy(con, tables, rows):
        calls.append((tuple(tables), rows))
        return real(con, tables, rows)
    monkeypatch.setattr(store, "fts_bulk_delete", spy)
    needles = (QUOTE.encode(), "用龘靐".encode(), "齾原文".encode())
    assert all(n in _file_bytes() for n in needles), "前提：删之前文件里有"
    plan = purge.plan(frozenset({"parts"}))
    rep = purge.execute(plan)
    assert not rep.failed, rep.failed
    assert purge.verify(plan).rows_left == ()
    assert (("msg_aux_fts",), 1) in calls
    after = _file_bytes()
    assert [n.decode() for n in needles if n in after] == []
    assert _secure_delete_config() == ALL_ON


def test_write_connections_default_to_fast_secure_delete(tmp_path, monkeypatch):
    """写连接默认 secure_delete=FAST（2）：页重排不在活页未分配区留旧单元副本。"""
    _isolate(tmp_path, monkeypatch)
    with store.open() as con:
        assert con.execute("PRAGMA secure_delete").fetchone()[0] == 2
