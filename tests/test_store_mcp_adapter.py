"""第八轮审查：store / search / retrieval / MCP 适配层 / 导出计数的修复回归。

合成索引库；不读微信、不下载模型、不碰真实数据目录（conftest 的隔离闸）。
"""
from __future__ import annotations

import contextlib
import hashlib
import sqlite3
from types import SimpleNamespace

import pytest

from agent_wechat import (cli, errors, exclusions, export, mcp_server, messages, private,
                          retrieval, search, store, usecases)

from test_mcp_server import LINK_XML, FILE_XML, _backfill  # noqa: F401  （夹具）

ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_friend01"
OTHER = "wxid_friend02"
PHONE = "138" + "00001234"   # 拼接：源码里不留完整的手机号形字面量（scan.py）
FW_PHONE = PHONE.translate(str.maketrans("0123456789", "０１２３４５６７８９"))   # 全角数字
WXID = "wxid_abc123def456"
CUSTOM = "custom-id_99"
T0 = 1700000000
FILLER = "无关内容" * 80


def _md5(chat: str) -> str:
    return hashlib.md5(chat.encode()).hexdigest()


def _row(lid: int, content: str = "x", *, chat_id: str = CHAT, ts: int | None = None):
    return messages.make_row(
        account=ACCT, chat_md5=_md5(chat_id), chat_id=chat_id,
        shard="message_0.db", local_id=lid, ts=T0 + lid if ts is None else ts, msg_type=1,
        sender_id=None, sender_name=None, is_self=0, content=content, media_hint=None)


def _seed(rows):
    with store.open() as c:
        store.upsert_batch(c, rows)


def _tomb(*rows, account=ACCT):
    """只立碑、不删行：purge 两段式「墓碑已提交、删行未提交」的中间态。"""
    with store.open() as c:
        exclusions.add(c, [(r["msg_key"], account, r["chat_md5"]) for r in rows])


def _lid(key: str) -> int:
    return int(key.split("|")[3])


# ---------------------------------------------------------------- D7 只给「还没导出」追加导出命令

def _guarded(exc):
    @mcp_server._guard
    def tool():
        raise exc
    return tool()


def test_guard_lock_error_gets_no_export_suffix():
    """锁冲突时提示「去跑 export_full_history」会诱导 agent 再起一个写入者。"""
    exc = store.index_unavailable(sqlite3.OperationalError("database is locked"))
    res = _guarded(exc)
    assert "export_full_history" not in res["hint"]
    assert "被锁" in res["hint"]


def test_guard_index_missing_gets_export_suffix():
    res = _guarded(errors.IndexMissing("本地索引还不存在", hint="请先运行一次导出"))
    assert res["error"] == "本地索引还不存在"
    assert res["hint"].endswith("（MCP：`export_full_history`）")


def test_needs_index_raises_index_missing_through_guard():
    assert not store.DB_PATH.exists()
    res = mcp_server.search_history(query="你好")
    assert res["error"] == "本地索引还不存在"
    assert res["hint"].endswith("（MCP：`export_full_history`）")
    assert not store.DB_PATH.exists()


@pytest.mark.parametrize("condition,suffixed", [
    ("missing", True),      # 索引还不存在：提示去跑 export
    ("corrupt", False),     # 库损坏/锁冲突：不追加导出命令（会诱导再起写入者）
])
def test_cli_appends_export_command_only_for_index_missing(monkeypatch, capsys, condition,
                                                           suffixed):
    root = store.DB_PATH.parent / "xwechat_files"
    (root / ACCT / "db_storage").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    if condition == "corrupt":
        store.DB_PATH.write_bytes(b"not a sqlite database")
    with pytest.raises(SystemExit) as ei:
        cli.main(["media", "locate", "--chat", WXID, "--account", ACCT])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert ("agent-wechat export" in err) is suffixed
    assert "export_full_history" not in err


# ---------------------------------------------------------------- D9 message_parts 认墓碑

def test_message_parts_skips_tombstoned_keys(monkeypatch):
    cm = messages.chat_md5("wxid_friend")
    key = lambda i: messages.row_key(ACCT, cm, "message_0.db", i, 0)  # noqa: E731
    _backfill([(None, key(1), LINK_XML), (None, key(2), FILE_XML)], monkeypatch,
              account=ACCT)
    with store.open() as c:
        exclusions.add(c, [(key(1), ACCT, cm)])
    res = usecases.message_parts("张三", keys=[key(1), key(2)], account=ACCT)
    assert [p.msg_key for p in res.parts] == [key(2)]
    assert res.unanswered == (key(1),)


# ---------------------------------------------------------------- D11 先遮盖整条、再取命中窗口

def _snip(content: str, query: str = "爬山聚会") -> str:
    _seed([_row(1, content)])
    return retrieval.search_messages(query, account=ACCT, mode="keyword")["hits"][0]["snippet"]


def _cut_at_left_edge(token: str, keep: int) -> str:
    """让「命中前 40 字」恰好落在 token 里、左边被切掉 len(token)-keep 个字符。"""
    gap = retrieval._SNIP_LEAD - keep
    return FILLER + "找" + token + "嗯" * gap + "爬山聚会" + FILLER


@pytest.mark.parametrize("token,tail", [
    (FW_PHONE, FW_PHONE[-5:]),           # 修前：外扩只认 ASCII，全角号码被切成 5 位漏出
    (PHONE, PHONE[-5:]),
    (WXID, WXID[-5:]),
    (CUSTOM, CUSTOM[-5:]),
])
def test_snippet_window_left_edge_never_leaks(monkeypatch, token, tail):
    if token == CUSTOM:
        with store.open() as con:
            con.execute("INSERT INTO display_names VALUES (?,?,?,?)", (ACCT, CHAT, CUSTOM, "某人"))
    snip = _snip(_cut_at_left_edge(token, 5))
    assert "爬山聚会" in snip
    assert tail not in snip


def test_snippet_hit_inside_masked_segment_falls_back_to_masked_head():
    """查询词落在被遮盖的号码里：遮盖后找不到命中，退回遮盖后正文开头。"""
    snip = _snip("开头" + FILLER + "电话" + FW_PHONE + FILLER, query=FW_PHONE[:6])
    assert snip.startswith("开头")
    assert FW_PHONE[:6] not in snip and FW_PHONE[-5:] not in snip


# ---------------------------------------------------------------- D12 无墓碑时不带墓碑子查询

_TOMB_SQL = "exclusions.excluded x"


@contextlib.contextmanager
def _traced(monkeypatch):
    seen: list[str] = []
    orig = store.open

    @contextlib.contextmanager
    def fake(*a, **k):
        with orig(*a, **k) as c:
            c.set_trace_callback(seen.append)
            yield c
    monkeypatch.setattr(store, "open", fake)
    yield seen


def _run_all_readers():
    search.search("爬山聚会", account=ACCT)
    search.search("爬山", account=ACCT, chat_id=CHAT)          # LIKE 兜底
    search.messages_in_range(CHAT, account=ACCT)
    with store.open() as c:
        store.chats_in_index(c, ACCT)
        store.message_page(c, ACCT, CHAT)


def test_no_tombstone_predicate_without_tombstones(monkeypatch):
    rows = [_row(1, "爬山聚会甲"), _row(2, "爬山聚会乙")]
    _seed(rows)
    other = messages.make_row(
        account="wxid_testacct02", chat_md5=_md5(OTHER), chat_id=OTHER, shard="message_0.db",
        local_id=1, ts=T0, msg_type=1, sender_id=None, sender_name=None, is_self=0,
        content="y", media_hint=None)
    _seed([other])
    _tomb(other, account="wxid_testacct02")      # 别的账号的墓碑不该让本账号变慢
    with _traced(monkeypatch) as seen:
        _run_all_readers()
    assert seen and not any(_TOMB_SQL in s for s in seen)


def test_tombstone_predicate_present_and_effective_with_tombstones(monkeypatch):
    rows = [_row(1, "爬山聚会甲"), _row(2, "爬山聚会乙")]
    _seed(rows)
    _tomb(rows[0])
    with _traced(monkeypatch) as seen:
        hits = search.search("爬山聚会", account=ACCT)["hits"]
        like = search.search("爬山", account=ACCT, chat_id=CHAT)["hits"]
        got, _ = search.messages_in_range(CHAT, account=ACCT)
        with store.open() as c:
            chats = store.chats_in_index(c, ACCT)
            page = store.message_page(c, ACCT, CHAT)
    assert [_lid(h["msg_key"]) for h in hits] == [2]
    assert [_lid(h["msg_key"]) for h in like] == [2]
    assert [_lid(r["msg_key"]) for r in got] == [2]
    assert [c["messages"] for c in chats] == [1]
    assert [_lid(m["msg_key"]) for m in page["messages"]] == [2]
    assert sum(_TOMB_SQL in s for s in seen) >= 5


# ---------------------------------------------------------------- D15 导出数只计真正新插入的行

class _Reader:
    def __init__(self, rows):
        self._rows = rows
        self.audit_marks = {}

    def iter_all(self, **kw):
        yield list(self._rows), [], []


def _export(rows) -> int:
    return export.run_export(ACCT, audit_rows=0, _reader_factory=lambda _a: _Reader(rows)).rows


def test_rescanned_old_rows_are_not_counted_as_exported():
    """微信里删掉最新一条 → 表重建判据触发整会话重扫：旧行原样再来一遍，不该算进导出数。"""
    old = [_row(i, f"第{i}条") for i in range(1, 4)]
    assert _export(old) == 3
    assert _export(old[:2]) == 0                    # 重扫：全是已有行
    assert _export([*old[:2], _row(9, "新的")]) == 1


def test_incremental_count_unchanged_and_excludes_tombstoned(monkeypatch):
    old = [_row(i, f"第{i}条") for i in range(1, 3)]
    assert _export(old) == 2
    new = [_row(3, "三"), _row(4, "四")]
    # 销毁时刻定在被立碑那条上：晚它一秒的那条是销毁之后的新消息
    monkeypatch.setattr(exclusions, "time", SimpleNamespace(time=lambda: T0 + 3))
    _tomb(new[0])
    assert _export(new) == 1


# ---------------------------------------------------------------- F9 库损坏翻成项目异常

class _Boom:
    def __init__(self, con, needle, exc):
        self._con, self._needle, self._exc = con, needle, exc

    def __getattr__(self, name):
        return getattr(self._con, name)

    def execute(self, sql, *a):
        if self._needle in sql:
            raise self._exc
        return self._con.execute(sql, *a)


def _patch_open(monkeypatch, needle):
    orig = store.open
    exc = sqlite3.DatabaseError("database disk image is malformed")

    @contextlib.contextmanager
    def fake(*a, **k):
        with orig(*a, **k) as c:
            yield _Boom(c, needle, exc)
    monkeypatch.setattr(store, "open", fake)


@pytest.mark.parametrize("needle", [
    "WHERE m.msg_key=?", "(m.ts, m.local_id, m.msg_key) <", "(m.ts, m.local_id, m.msg_key) >",
])
def test_get_context_corruption_becomes_index_unavailable(monkeypatch, needle):
    rows = [_row(1), _row(2)]
    _seed(rows)
    _patch_open(monkeypatch, needle)
    with pytest.raises(errors.IndexUnavailable):
        retrieval.get_context(rows[1]["msg_key"], account=ACCT)


def test_timeline_and_chats_corruption_become_index_unavailable(monkeypatch):
    _seed([_row(1)])
    _patch_open(monkeypatch, "FROM messages m")
    with pytest.raises(errors.IndexUnavailable):
        usecases.timeline(CHAT, account=ACCT)
    with pytest.raises(errors.IndexUnavailable):
        usecases.chats(account=ACCT)
