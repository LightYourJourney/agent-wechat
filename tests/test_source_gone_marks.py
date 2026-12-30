"""第十轮：源库里已经没有的消息「标记，不删」（`messages.source_gone_at`，schema v12）。

判据（与 `reader.iter_all` / ARCHITECTURE.md 同一口径）：只在**确实读过的那段 local_id 区间**
里、对**打开成功的分片里存在的那张会话表**逐条核对——索引里有、源表里按 `(local_id,
create_time)` 找不到的才标；分片读不了 / 不在 / 会话表不在一律不标；之后又在源里读到同一
msg_key 就清掉。

全部用合成加密库（`build_shard` / `enc_db`），不碰真实数据目录。
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sqlite3
import time

import pytest

from agent_wechat import (chat_html, chat_md, cli, errors, export, mcp_server, messages,
                          migrations, reader, retrieval, search, store, usecases, vector, webui)
from test_chat_export import ACCT as EXPORT_ACCT, _html, chat_env, con  # noqa: F401
from test_msg_key_v10 import wx  # noqa: F401  （夹具）
from test_reader_export_pipeline import ACCT, FRIEND, T0, build_shard, md5
from test_sync_audit import SHARD, _base, _key, _rows
from test_vector import FakeEmbedder

GONE_LABEL = "微信里已删除"


def _marks(con, shard: str = SHARD) -> set[int]:
    """该分片里被标成「源已删除」的 local_id。"""
    return {r[0] for r in con.execute(
        "SELECT local_id FROM messages WHERE shard=? AND source_gone_at IS NOT NULL", (shard,))}


def _without(rows: list[tuple], *drop: int) -> list[tuple]:
    return [r for r in rows if r[0] not in drop]


# ---------------------------------------------------------------- 回看区间内删除 → 标记

def test_a_row_deleted_inside_the_audited_window_is_marked(tmp_path, monkeypatch):
    wx_root, _ = _base(tmp_path, monkeypatch, _rows(6))
    assert export.run_export(ACCT, audit_rows=10).rows == 6
    build_shard(wx_root, ACCT, SHARD, {FRIEND: _without(_rows(6), 3)}, [FRIEND])
    before = int(time.time())
    assert export.run_export(ACCT, audit_rows=10).rows == 0
    with store.open() as con:
        assert _marks(con) == {3}
        first = con.execute("SELECT source_gone_at FROM messages WHERE msg_key=?",
                            (_key(3),)).fetchone()[0]
        assert first >= before
        assert con.execute("SELECT count(*) FROM messages").fetchone()[0] == 6, "标记，不删"
    # 记的是**首次发现**的时间：之后的轮次不刷新它
    monkeypatch.setattr(time, "time", lambda: before + 10_000)
    export.run_export(ACCT, audit_rows=10)
    with store.open() as con:
        assert con.execute("SELECT source_gone_at FROM messages WHERE msg_key=?",
                           (_key(3),)).fetchone()[0] == first


def test_rows_outside_the_audited_window_are_not_marked(tmp_path, monkeypatch):
    """回看每轮只读一段：删在段外的行这一轮不标，等游标走到那一段才标。"""
    wx_root, _ = _base(tmp_path, monkeypatch, _rows(6))
    assert export.run_export(ACCT, audit_rows=2).rows == 6          # 游标 → 2
    build_shard(wx_root, ACCT, SHARD, {FRIEND: _without(_rows(6), 1, 5)}, [FRIEND])

    export.run_export(ACCT, audit_rows=2)                      # 读 3、4：区间 (2, 4]
    with store.open() as con:
        assert _marks(con) == set(), "1 与 5 都不在这一轮读过的区间里"
    export.run_export(ACCT, audit_rows=2)                      # 读到表尾（只剩 6）：区间 (4, ∞)
    with store.open() as con:
        assert _marks(con) == {5}
    export.run_export(ACCT, audit_rows=2)                      # 绕回：读 2、3，区间 (0, 3]
    with store.open() as con:
        assert _marks(con) == {1, 5}


def test_an_untouched_history_is_never_marked(tmp_path, monkeypatch):
    _base(tmp_path, monkeypatch, _rows(5))
    for _ in range(4):
        export.run_export(ACCT, audit_rows=2)
    export.run_export(ACCT, full=True)
    with store.open() as con:
        assert _marks(con) == set()


# ---------------------------------------------------------------- 读不全就不标

OTHER = "wxid_testacct02"


def test_unreadable_missing_or_tableless_shards_mark_nothing(tmp_path, monkeypatch):
    """坏库（解密失败被跳过）、分片文件不在、分片在但该会话表不在：都分不清「被删」还是
    「读不到 / 搬走了」，一律不标；好分片里的删除照标。"""
    wx_root, _ = _base(tmp_path, monkeypatch, _rows(2))
    build_shard(wx_root, ACCT, "message_1.db",
                {FRIEND: [(1, 1, 1, T0 - 1, "分片一", 0)]}, [FRIEND])
    assert export.run_export(ACCT, audit_rows=10).rows == 3
    build_shard(wx_root, ACCT, SHARD, {FRIEND: _without(_rows(2), 1)}, [FRIEND])
    bad = wx_root / ACCT / "db_storage" / "message" / "message_1.db"

    # ① 坏库：被跳过并记降级
    for suf in ("", "-wal", "-shm"):
        pathlib.Path(str(bad) + suf).unlink(missing_ok=True)
    bad.write_bytes(b"not a database")
    res = export.run_export(ACCT, audit_rows=10)
    assert [rel for rel, _ in res.skipped_shards] == ["message/message_1.db"]
    with store.open() as con:
        assert _marks(con) == {1}, "好分片里的删除照标"
        assert _marks(con, "message_1.db") == set()

    # ② 分片文件不在了（缓存淘汰 / 搬迁）
    bad.unlink()
    export.run_export(ACCT, audit_rows=10)
    export.run_export(ACCT, audit_rows=10, full=True)
    with store.open() as con:
        assert _marks(con, "message_1.db") == set()

    # ③ 分片在、但这个会话的表不在了
    build_shard(wx_root, ACCT, "message_1.db", {OTHER: [(1, 1, 1, T0 - 5, "别的会话", 0)]},
                [OTHER])
    export.run_export(ACCT, audit_rows=10)
    export.run_export(ACCT, audit_rows=10, full=True)
    with store.open() as con:
        assert _marks(con, "message_1.db") == set()


def test_a_shard_that_fails_midway_discards_its_marks(tmp_path, monkeypatch):
    """同一分片里前一张表已核对出删除、后一张表读到一半失败：这个分片本轮的标记整批不落
    （宁漏不错），恢复后下一轮照常标上。"""
    other = "wxid_friend02"
    assert md5(other) > md5(FRIEND), "要一个表名排在 FRIEND 之后的会话（sqlite_master 按名字序）"
    other_rows = [(1, 1, 1, T0 + 50, "另一会话", 0)]
    wx_root, _ = _base(tmp_path, monkeypatch, _rows(3))
    build_shard(wx_root, ACCT, SHARD, {FRIEND: _rows(3), other: other_rows}, [FRIEND])
    build_shard(wx_root, ACCT, "message_1.db",
                {FRIEND: [(1, 1, 1, T0 - 1, "分片一", 0)]}, [FRIEND])
    assert export.run_export(ACCT, audit_rows=10).rows == 5
    build_shard(wx_root, ACCT, SHARD, {FRIEND: _without(_rows(3), 2), other: other_rows},
                [FRIEND])

    real = reader.MessageReader._source_gone
    probed: list[str] = []

    def flaky(self, con, table, candidates):
        probed.append(table)
        if table == f"Msg_{md5(other)}":
            raise errors.SourceUnreadable("模拟读到一半页校验失败")
        return real(self, con, table, candidates)

    monkeypatch.setattr(reader.MessageReader, "_source_gone", flaky)
    export.run_export(ACCT, audit_rows=10)
    assert f"Msg_{md5(FRIEND)}" in probed, "FRIEND 那张表确实先核对过（否则本用例是空转）"
    with store.open() as con:
        assert _marks(con) == set()

    monkeypatch.setattr(reader.MessageReader, "_source_gone", real)
    export.run_export(ACCT, audit_rows=10)
    with store.open() as con:
        assert _marks(con) == {2}


# ---------------------------------------------------------------- 重新出现 → 清标记

def test_a_row_that_reappears_in_the_source_is_unmarked(tmp_path, monkeypatch):
    wx_root, _ = _base(tmp_path, monkeypatch, _rows(3))
    export.run_export(ACCT, audit_rows=10)
    build_shard(wx_root, ACCT, SHARD, {FRIEND: _without(_rows(3), 2)}, [FRIEND])
    export.run_export(ACCT, audit_rows=10)
    with store.open() as con:
        assert _marks(con) == {2}
    build_shard(wx_root, ACCT, SHARD, {FRIEND: _rows(3)}, [FRIEND])
    export.run_export(ACCT, audit_rows=10)
    with store.open() as con:
        assert _marks(con) == set()
        assert con.execute("SELECT count(*) FROM pending_reembed").fetchone()[0] == 0, \
            "清标记不是内容改写，不该投递重嵌"


# ---------------------------------------------------------------- full / 表重建

def test_full_export_marks_rows_gone_from_the_whole_table(tmp_path, monkeypatch):
    """`--full` 的前向扫描逐表从 0 读到表尾：区间外的限制不再适用，整表核对。"""
    wx_root, _ = _base(tmp_path, monkeypatch, _rows(5))
    export.run_export(ACCT, audit_rows=1)
    build_shard(wx_root, ACCT, SHARD, {FRIEND: _without(_rows(5), 2, 4)}, [FRIEND])
    export.run_export(ACCT, full=True, chat_id=FRIEND)          # 单会话 full
    with store.open() as con:
        assert _marks(con) == {2, 4}

    build_shard(wx_root, ACCT, SHARD, {FRIEND: _rows(5)}, [FRIEND])
    export.run_export(ACCT, full=True)                          # 账号级 full：重读到即清
    with store.open() as con:
        assert _marks(con) == set()


def test_a_recreated_table_marks_the_old_generation_only(tmp_path, monkeypatch):
    """微信删表重建（local_id 从 1 重来）：旧一代的键确实不在源里了——标上；新一代不标。"""
    wx_root, _ = _base(tmp_path, monkeypatch, _rows(3))
    export.run_export(ACCT)
    build_shard(wx_root, ACCT, SHARD,
                {FRIEND: [(1, 1, 1, T0 + 101, "二代一", 0), (2, 1, 1, T0 + 102, "二代二", 0)]},
                [FRIEND])
    assert export.run_export(ACCT).rows == 2
    with store.open() as con:
        got = {(r[0], r[1]) for r in con.execute(
            "SELECT ts, source_gone_at IS NOT NULL FROM messages")}
    assert got == {(T0 + 1, 1), (T0 + 2, 1), (T0 + 3, 1), (T0 + 101, 0), (T0 + 102, 0)}


# ---------------------------------------------------------------- full 清掉水位线之后，表尾之外照样核对

@pytest.mark.parametrize(("keep", "gone"), [(3, {4, 5, 6}), (0, {1, 2, 3, 4, 5, 6})],
                         ids=["newest_three", "emptied"])
def test_full_export_marks_rows_deleted_past_the_new_table_tail(tmp_path, monkeypatch, keep, gone):
    """删掉的是最新几条（或整段清空）：它们的编号大于快照表尾，`full` 又清掉了水位线。"""
    wx_root, _ = _base(tmp_path, monkeypatch, _rows(6))
    assert export.run_export(ACCT).rows == 6
    build_shard(wx_root, ACCT, SHARD, {FRIEND: _rows(6)[:keep]}, [FRIEND])
    export.run_export(ACCT, full=True)
    with store.open() as con:
        assert _marks(con) == gone


def test_a_rebuild_whose_first_read_fails_midway_is_marked_by_the_next_round(tmp_path, monkeypatch):
    """识别出表重建时水位线当场清掉并提交，标记要等分片读完才落库：读到一半失败，下一轮看到的是
    没有水位线的会话，旧一代里编号大于新表尾的行也得补标。"""
    wx_root, _ = _base(tmp_path, monkeypatch, _rows(5))
    assert export.run_export(ACCT).rows == 5
    build_shard(wx_root, ACCT, SHARD,
                {FRIEND: [(1, 1, 1, T0 + 101, "二代一", 0), (2, 1, 1, T0 + 102, "二代二", 0)]},
                [FRIEND])
    real = reader.MessageReader._batched
    torn = {"fired": False}

    def failing(self, *a, **kw):
        torn["fired"] = True
        raise errors.SourceUnreadable("模拟读到一半页校验失败")
        yield                                                    # pragma: no cover

    monkeypatch.setattr(reader.MessageReader, "_batched", failing)
    with pytest.raises(errors.SourceUnreadable):                 # 唯一的分片失败：整趟报错
        export.run_export(ACCT)
    assert torn["fired"]
    with store.open() as con:
        assert _marks(con) == set(), "失败的分片整批不落"

    monkeypatch.setattr(reader.MessageReader, "_batched", real)
    export.run_export(ACCT)
    with store.open() as con:
        got = {(r[0], r[1]) for r in con.execute(
            "SELECT ts, source_gone_at IS NOT NULL FROM messages")}
    assert got == {(T0 + i, 1) for i in range(1, 6)} | {(T0 + 101, 0), (T0 + 102, 0)}


# ---------------------------------------------------------------- 迁移

def test_v12_adds_the_column_and_leaves_old_rows_null(tmp_path, monkeypatch):
    from helpers import mk_row
    db = tmp_path / "index.db"
    monkeypatch.setattr(store, "DB_PATH", db)
    con = store.connect(db)
    store.upsert_batch(con, [mk_row(ACCT, FRIEND, 1, "升级前的消息", ts=T0 + 1)])
    con.close()
    # 改回 v11 的样子：没有这一列、没有这个索引、版本 11
    raw = sqlite3.connect(db)
    raw.execute("DROP INDEX idx_msg_src")
    raw.execute("ALTER TABLE messages DROP COLUMN source_gone_at")
    raw.execute("UPDATE schema_version SET version = 11 WHERE scope = 'main'")
    raw.commit()
    raw.close()

    con = store.connect(db)
    try:
        assert migrations.stored_version(con, migrations.SCOPE_MAIN) == store.SCHEMA_VERSION == 14
        cols = [r[1] for r in con.execute("PRAGMA table_info(messages)")]
        assert cols[-1] == "source_gone_at"
        assert [tuple(r) for r in con.execute("SELECT source_gone_at FROM messages")] == [(None,)]
        assert con.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_msg_src'"
                           ).fetchone() is not None
    finally:
        con.close()


# ---------------------------------------------------------------- 读路径上的标注

def _mcp(name: str, args: dict) -> dict:
    r = asyncio.run(mcp_server.server.call_tool(name, {**args, "account": ACCT}))
    return json.loads(r.content[0].text)


@pytest.fixture()
def gone(wx):  # noqa: F811
    """三条「爬山」消息，第 2 条随后在微信里被删（经回看标记）。返回被删那条的完整键。"""
    rows = [(i, T0 + i * 60, f"周末爬山第{i}条") for i in (1, 2, 3)]
    wx(rows)
    export.run_export(ACCT)
    wx([r for r in rows if r[0] != 2])
    export.run_export(ACCT)
    key = messages.row_key(ACCT, md5(FRIEND), SHARD, 2, T0 + 120)
    with store.open() as c:
        assert c.execute("SELECT source_gone_at IS NOT NULL FROM messages WHERE msg_key=?",
                         (key,)).fetchone()[0] == 1
    return key


def test_core_read_paths_flag_only_the_deleted_message(gone):
    hits = search.search("爬山", account=ACCT)["hits"]
    assert {h["msg_key"]: h.get("source_deleted") for h in hits} == {
        messages.row_key(ACCT, md5(FRIEND), SHARD, i, T0 + i * 60): (True if i == 2 else None)
        for i in (1, 2, 3)}
    assert all("source_gone_at" not in h for h in hits), "内部列名不外露"

    for mode in ("keyword", "hybrid"):
        res = retrieval.search_messages("爬山", account=ACCT, mode=mode)
        flagged = {h["msg_key"] for h in res["hits"] if h.get("source_deleted") is True}
        assert flagged == {gone}, mode
        assert all("source_deleted" not in h for h in res["hits"] if h["msg_key"] != gone)

    ctx = retrieval.get_context(gone, account=ACCT, before=2, after=2)
    assert [m.get("source_deleted") for m in ctx["messages"]] == [None, True, None]

    rows, _ = search.messages_in_range(FRIEND, account=ACCT)
    assert [r.get("source_deleted") for r in rows] == [None, True, None]

    page = usecases.timeline(FRIEND, account=ACCT)
    assert [m.get("source_deleted") for m in page["messages"]] == [None, True, None]


def test_mcp_tools_carry_source_deleted_only_when_true(gone):
    short = messages.short_key(gone)

    hist = _mcp("search_history", {"query": "爬山"})["hits"]
    assert [h["msg_key"] for h in hist if h.get("source_deleted") is True] == [short]
    assert sum("source_deleted" in h for h in hist) == 1, "为假的不出这个键"

    for mode in ("keyword", "hybrid"):
        hits = _mcp("search_messages", {"query": "爬山", "mode": mode})["hits"]
        assert [h["msg_key"] for h in hits if "source_deleted" in h] == [short], mode
        assert all(h.get("source_deleted", True) is True for h in hits)

    ctx = _mcp("get_message_context", {"contact": "张三", "msg_key": short})
    assert [m.get("source_deleted") for m in ctx["messages"]] == [None, True, None]
    assert ctx["messages"][1]["source_deleted"] is True

    # 近况读的是微信本身（实时），里面的消息都在源里：永远不带这个键
    recent = _mcp("get_recent_messages", {"contact": "张三"})
    assert recent["messages"] and all("source_deleted" not in m for m in recent["messages"])


def test_cli_search_marks_the_line_of_a_deleted_message(gone, capsys):
    with pytest.raises(SystemExit) as ei:
        cli.main(["search", "爬山", "--account", ACCT])
    assert ei.value.code == 0
    lines = [ln for ln in capsys.readouterr().out.splitlines() if "爬山" in ln]
    assert len(lines) == 3
    assert [ln.endswith(f"（{GONE_LABEL}）") for ln in lines] == \
        ["第2条" in ln for ln in lines]

    with pytest.raises(SystemExit):
        cli.main(["context", gone, "--account", ACCT])
    out = json.loads(capsys.readouterr().out)
    assert [m.get("source_deleted") for m in out["messages"]] == [None, True, None]


def test_semantic_hits_carry_the_flag(tmp_path, monkeypatch):
    from helpers import mk_row
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    vcon = vector.connect()
    try:
        rows = [mk_row("acct", "chatA", i, f"周末去爬山第{i}次", ts=1757462400 + i)
                for i in (1, 2)]
        store.upsert_batch(vcon, rows)
        vector.build_index(embedder=FakeEmbedder())
        store.mark_source_gone(vcon, "acct", "message_0.db", rows[1]["chat_md5"],
                               [(2, 1757462402)])
    finally:
        vcon.close()
    hits = vector.semantic_search("爬山", account="acct", limit=5, embedder=FakeEmbedder())["hits"]
    assert {h["msg_key"]: h.get("source_deleted") for h in hits} == {
        rows[0]["msg_key"]: None, rows[1]["msg_key"]: True}


def test_chat_export_products_label_the_deleted_message(con, chat_env):  # noqa: F811
    con.executemany(
        "INSERT INTO messages (msg_key, account, chat_md5, chat_id, shard, local_id,"
        " ts, msg_type, is_self, content, exported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [(f"{EXPORT_ACCT}|aaaa|message_0.db|{i}|{100 + i}", EXPORT_ACCT, "aaaa",
          "wxid_testacct02", "message_0.db", i, 100 + i, 1, 0, f"第{i}条", 0) for i in (1, 2)])
    con.execute("UPDATE messages SET source_gone_at = 1 WHERE local_id = 2")
    con.commit()
    res = usecases.chat_export("wxid_testacct02", out_dir=str(chat_env), account=EXPORT_ACCT)
    html = _html(res)
    assert html.count(GONE_LABEL) == 1
    assert html.index("第1条") < html.index("第2条")
    block2 = html[html.rindex('<div class="msg', 0, html.index("第2条")):html.index("第2条")]
    assert GONE_LABEL in block2, "标注落在被删的那一条上"
    md = pathlib.Path(next(f for f in res.files if f.endswith(".md"))).read_text(encoding="utf-8")
    heads = [ln for ln in md.splitlines() if ln.startswith("## ")]
    assert [GONE_LABEL in h for h in heads] == [False, True]


def test_renderers_keep_unflagged_messages_unlabelled():
    """模板层：`source_deleted` 默认为假，未标记的消息产物里一个字都不多。"""
    from agent_wechat import chatview
    m = chatview.ViewMsg(msg_key="k", ts=100, sender="甲", is_self=False, kind="text",
                         text="正文", appmsg=None, media=None, anchor="a", ref_anchor=None,
                         extra=None)
    assert m.source_deleted is False
    assert GONE_LABEL not in chat_html._msg_block(m, "..", "/tmp")
    assert all(GONE_LABEL not in ln for ln in chat_md._message_lines(m, "..", "/tmp"))


def test_web_ui_renders_the_label_from_the_flag():
    js = webui._APP_JS
    assert "source_deleted" in js and GONE_LABEL in js
    # 检索结果、证据、时间线三处都要标
    assert js.count("deletedNote(") == 3      # 三处调用（定义写作 `deletedNote = (m) =>`）
