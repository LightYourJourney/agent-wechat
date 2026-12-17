"""MCP 第七轮：联系人 / 候选瘦身、get_task_status 只发文本块、名字解析的预计算小写索引、
检索共用一条库连接、任务完成即唤醒等待者。全部用合成数据（docs/MCP_EFFICIENCY.md §15）。"""
import asyncio
import json
import sqlite3
import threading
import time

import pytest

from agent_wechat import (errors, export, keys, mcp_budget, mcp_server, private, reader, store,
                          tasks, usecases)
from test_msg_key_v10 import ACCT, wx  # noqa: F401  （夹具）
from test_reader_export_pipeline import FRIEND, PW, T0, enc_db


def _call_raw(name, args):
    return asyncio.run(mcp_server.server.call_tool(name, args))


def _call(name, args):
    return json.loads(_call_raw(name, args).content[0].text)


def _seed_contacts(monkeypatch, contacts):
    """合成加密 contact.db/name2id（contacts: [(username, remark, nick_name)]）。"""
    root = store.DB_PATH.parent / "xwechat_files"
    (root / ACCT / "db_storage").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(private, "CONTAINER", root.parent)
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    keys.save_cached_hex(private.bare_wxid(ACCT), PW.encode().hex())
    enc_db(root / ACCT / "db_storage" / "contact" / "contact.db", {
        "name2id": ("CREATE TABLE name2id (username TEXT)",
                    [(u,) for u, _r, _n in contacts]),
        "contact": ("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
                    "nick_name TEXT, delete_flag INTEGER)",
                    [(u, None, r, n, None) for u, r, n in contacts]),
        "chat_room": ("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, "
                      "owner TEXT, ext_buffer BLOB)", []),
    })
    return root


def _wait_task(task_id, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st = tasks.status(task_id)
        if st["status"] != "running":
            return st
        time.sleep(0.01)
    return tasks.status(task_id)


# ---------- 1. list_contacts / need_confirm 瘦身 ----------

def test_slim_contact_drops_nulls_duplicates_and_direct_kind():
    row = {"username": "u_1", "display": "老李", "remark": "老李", "nick_name": "Leo",
           "alias": None, "kind": "direct"}
    assert mcp_budget.slim_contact(row) == {"username": "u_1", "display": "老李", "remark": "老李",
                                             "nick_name": "Leo"}      # 备注非空就保留，哪怕与 display 相同
    # 昵称就是展示名（没有备注）：昵称省略；备注为空串也省略
    row = {"username": "u_2", "display": "Leo", "remark": "", "nick_name": "Leo",
           "alias": "leo_a", "kind": "direct"}
    assert mcp_budget.slim_contact(row) == {"username": "u_2", "display": "Leo", "alias": "leo_a"}
    # 备注与昵称都等于展示名：备注留、昵称省（昵称是可推导的那个）
    row = {"username": "u_3", "display": "同名", "remark": "同名", "nick_name": "同名",
           "alias": None, "kind": "direct"}
    assert mcp_budget.slim_contact(row) == {"username": "u_3", "display": "同名", "remark": "同名"}
    # username / display 恒在：display 为空串也不被过滤
    assert mcp_budget.slim_contact({"username": "u_4", "display": "", "remark": ""}) == {
        "username": "u_4", "display": ""}
    # 群与公众号保留 kind；备注与展示名不同时照给
    row = {"username": "1@chatroom", "display": "项目群", "remark": "项目", "nick_name": None,
           "alias": None, "kind": "group"}
    assert mcp_budget.slim_contact(row) == {"username": "1@chatroom", "display": "项目群",
                                             "remark": "项目", "kind": "group"}
    assert mcp_budget.slim_contact(
        {"username": "gh_x", "display": "号", "kind": "official"})["kind"] == "official"


def test_list_contacts_output_is_slim_but_cli_usecase_is_unchanged(monkeypatch):
    _seed_contacts(monkeypatch, [("user_a", "同事1", "nick1"), ("7@chatroom", "群7", None)])
    res = _call("list_contacts", {"account": ACCT})
    assert res["contacts"] == [{"username": "user_a", "display": "同事1", "remark": "同事1",
                                "nick_name": "nick1"},
                               {"username": "7@chatroom", "display": "群7", "remark": "群7",
                                "kind": "group"}]
    full = usecases.contacts(account=ACCT)          # CLI 走的用例：键与 kind 一个不少
    assert set(full[0]) == {"username", "display", "remark", "nick_name", "alias", "kind"}


def test_need_confirm_candidates_omit_direct_kind():
    nc = usecases.NeedConfirm([usecases.Candidate("u_a", "张三", "direct"),
                               usecases.Candidate("9@chatroom", "张三群", "group")])
    assert mcp_server._need_confirm(nc) == {"need_confirm": [
        {"username": "u_a", "display": "张三"},
        {"username": "9@chatroom", "display": "张三群", "kind": "group"}],
        "untrusted": True}


# ---------- 2. get_task_status 只发文本块 ----------

def test_get_task_status_has_no_output_schema_or_structured_content(monkeypatch):
    tool = next(t for t in asyncio.run(mcp_server.server.list_tools())
                if t.name == "get_task_status")
    assert tool.output_schema is None
    t1 = tasks.start("export", lambda _tid: 3, account=ACCT, chat_id=None, full=False)
    _wait_task(t1)
    rec = tasks.status(t1)
    res = _call_raw("get_task_status", {"task_id": t1})
    assert res.structured_content is None and json.loads(res.content[0].text) == rec
    t2 = tasks.start("export", lambda _tid: 5, account=ACCT, chat_id="chat2", full=False)
    _wait_task(t2)
    res = _call_raw("get_task_status", {})
    assert res.structured_content is None
    assert [json.loads(c.text)["id"] for c in res.content] == [
        r["id"] for r in tasks.status()]          # 列表仍按条目逐个给


def test_get_task_status_with_no_tasks_still_returns_one_text_block(monkeypatch):
    res = _call_raw("get_task_status", {})
    assert [c.text for c in res.content] == ["[]"] and res.structured_content is None


def test_every_tool_returns_a_text_block_and_none_advertises_an_output_schema(wx):
    assert all(t.output_schema is None for t in asyncio.run(mcp_server.server.list_tools()))
    for name, args in [("get_account_status", {}), ("list_contacts", {"query": "不存在xyz"}),
                       ("get_recent_messages", {"contact": 1}),          # 参数校验错误
                       ("search_history", {"query": "x\ud800"}),         # 不可编码的入参
                       ("get_task_status", {"task_id": "不存在"})]:
        res = _call_raw(name, args)
        assert len(res.content) == 1 and res.structured_content is None, name


# ---------- 3. 名字解析：预计算小写索引 ----------

ROWS = [
    {"username": "user_a", "display": "老李", "remark": "老李", "nick_name": "Leo",
     "alias": "LeoLi", "kind": "direct"},
    {"username": "user_b", "display": "老李二号", "remark": "老李二号", "nick_name": None,
     "alias": None, "kind": "direct"},
    {"username": "1@chatroom", "display": "Project Group", "remark": None, "nick_name": "Project Group",
     "alias": None, "kind": "group"},
    {"username": "gh_news", "display": "ÀÉÎ 新闻", "remark": None, "nick_name": "ÀÉÎ 新闻",
     "alias": None, "kind": "official"},
    {"username": "User_C", "display": "User_C", "remark": None, "nick_name": None,
     "alias": None, "kind": "direct"},
]


def _naive(rows, name):
    q = name.lower()
    return [c for c in rows
            if any((v := c.get(f)) and q in v.lower() for f in reader.MessageReader._NAME_FIELDS)]


def _reader_with(monkeypatch, rows):
    r = reader.MessageReader(ACCT)
    monkeypatch.setattr(r, "contacts", lambda query=None, limit=None: [dict(c) for c in rows])
    return r


@pytest.mark.parametrize("name", ["老李", "leo", "LEOLI", "group", "PROJECT", "user_", "user_c",
                                  "àéî", "新闻", "chatroom", "gh_", "二号", "不存在", " ", "a", ""])
def test_resolve_chat_matches_the_naive_scan_with_same_order(monkeypatch, name):
    r = _reader_with(monkeypatch, ROWS)
    assert r.resolve_chat(name) == _naive(ROWS, name)
    # 确实走了预计算索引（空查询词除外：走逐字段的老路径）
    assert (("name_index",) in reader._contact_cache["items"]) == bool(name)


def test_resolve_chat_nul_in_query_never_crosses_fields(monkeypatch):
    r = _reader_with(monkeypatch, ROWS)
    assert r.resolve_chat("老李\x00leo") == _naive(ROWS, "老李\x00leo") == []


def test_resolve_one_keeps_exact_and_deny_style_disambiguation(monkeypatch):
    r = _reader_with(monkeypatch, ROWS)
    assert r.resolve_one("老李") == ("user_a", [])                 # 整串相等压过子串「老李二号」
    cid, cands = r.resolve_one("老李", prefer_exact=False)
    assert cid is None and [c["username"] for c in cands] == ["user_a", "user_b"]
    assert r.resolve_one("user_c", prefer_exact=False)[0] == "User_C"     # 返回库里的规范写法


def test_name_blobs_are_shared_across_readers_until_the_signature_changes(monkeypatch):
    built = []
    orig = reader.MessageReader._blobs_of.__func__

    def spy(cls, rows):
        built.append(len(rows))
        return orig(cls, rows)

    monkeypatch.setattr(reader.MessageReader, "_blobs_of", classmethod(spy))
    for _ in range(3):                                # 三次工具调用 = 三个新 reader
        assert [c["username"] for c in _reader_with(monkeypatch, ROWS).resolve_chat("老李")] == [
            "user_a", "user_b"]
    assert built == [len(ROWS)]                       # 只建一次
    # contact.db 签名变了：缓存整份作废，下一个 reader 重建
    monkeypatch.setattr(reader, "_file_sig", lambda db: ("changed",))
    _reader_with(monkeypatch, ROWS).resolve_chat("老李")
    assert built == [len(ROWS)] * 2


def test_name_blobs_are_not_shared_when_the_read_was_degraded(monkeypatch):
    r = _reader_with(monkeypatch, ROWS)
    r._drift.append(object())                          # 本实例记过漂移
    r.resolve_chat("老李")
    assert ("name_index",) not in reader._contact_cache["items"]


def test_name_index_never_pairs_rows_read_under_an_older_signature(monkeypatch):
    """回归：contact.db 在 reader 加载通讯录之后变了，行数不变但顺序/名字变了（改昵称会让行重排）。
    名字索引与它所属的行必须同一条目、同一次读取，不能拿旧签名下读到的行去配新签名下的索引。"""
    def row(u, name):
        return {"username": u, "display": name, "remark": name, "nick_name": None,
                "alias": None, "kind": "direct"}

    version = {"rows": [row("u_a", "甲"), row("u_b", "乙"), row("u_c", "丙")]}
    sig = {"v": ("s1",)}
    monkeypatch.setattr(reader, "_file_sig", lambda db: sig["v"])

    def make():
        r = reader.MessageReader(ACCT)
        monkeypatch.setattr(r, "contacts", lambda query=None, limit=None: [dict(c) for c in version["rows"]])
        return r

    early = make()
    early._contacts_all_cached()                      # 在 s1 下加载了通讯录
    version["rows"] = [row("u_c", "丙"), row("u_a", "丁"), row("u_b", "甲")]   # 行数不变，重排并改名
    sig["v"] = ("s2",)
    early.resolve_chat("丁")                          # 旧 reader 在新签名下触发建索引
    fresh = make()
    assert [c["username"] for c in fresh.resolve_chat("丁")] == ["u_a"]
    assert [c["username"] for c in fresh.resolve_chat("甲")] == ["u_b"]
    assert fresh.resolve_chat("乙") == []


def test_resolve_chat_returns_copies_so_callers_cannot_poison_the_index(monkeypatch):
    r = _reader_with(monkeypatch, ROWS)
    r.resolve_chat("老李")[0]["display"] = "被改了"
    assert reader.MessageReader(ACCT).resolve_chat("老李")[0]["display"] == "老李"


# ---------- 4. 一次检索一条库连接 ----------

def _count_connects(monkeypatch):
    calls = []
    orig = store.connect
    monkeypatch.setattr(store, "connect", lambda *a, **k: calls.append(1) or orig(*a, **k))
    return calls


def test_search_history_opens_the_index_once(wx, monkeypatch):
    wx([(i, T0 + i * 60, f"会议{i}") for i in range(1, 6)])
    export.run_export(ACCT)
    calls = _count_connects(monkeypatch)
    res = _call("search_history", {"query": "会议", "account": ACCT})
    assert len(res["hits"]) == 5 and "chat_hits" in res and len(calls) == 1


def test_search_messages_keyword_opens_the_index_once(wx, monkeypatch):
    wx([(i, T0 + i * 60, f"会议{i}") for i in range(1, 6)])
    export.run_export(ACCT)
    calls = _count_connects(monkeypatch)
    res = _call("search_messages", {"query": "会议", "mode": "keyword", "limit": 1,
                                    "account": ACCT})
    assert res["total"] == 1 and "chat_hits" in res and len(calls) == 1


def test_shared_connection_keeps_per_block_commit_and_rollback(tmp_path):
    db = tmp_path / "shared.db"
    with store.shared_connection():
        with store.open(db) as c1:
            c1.execute("INSERT INTO roster_meta(account, refreshed_at) VALUES ('keep', 1)")
        with pytest.raises(RuntimeError):
            with store.open(db) as c2:
                assert c2 is c1                         # 同一条连接
                c2.execute("INSERT INTO roster_meta(account, refreshed_at) VALUES ('lost', 2)")
                raise RuntimeError("boom")
        with store.open(db) as c3:                      # 异常块的写入已回滚，前一块的已提交
            assert [r[0] for r in c3.execute("SELECT account FROM roster_meta")] == ["keep"]
            with store.open(db) as nested:              # 外层块未退出：嵌套的另开独立连接
                assert nested is not c3
    with pytest.raises(Exception):
        c1.execute("SELECT 1")                          # 会话结束统一关闭
    with store.open(db) as c4:
        assert c4 is not c1


class _FlakyCon:
    """包一条真连接：commit（可选还有 rollback）按需失败，其余转发。"""

    def __init__(self, con, *, fail_rollback=False):
        self._con, self._fail_rollback, self.fail_commit = con, fail_rollback, True

    def commit(self):
        if self.fail_commit:
            raise sqlite3.OperationalError("disk I/O error")
        self._con.commit()

    def rollback(self):
        if self._fail_rollback:
            raise sqlite3.OperationalError("rollback failed")
        self._con.rollback()

    def __getattr__(self, name):
        return getattr(self._con, name)


def _flaky_connect(monkeypatch, **kw):
    made = []
    orig = store.connect
    monkeypatch.setattr(store, "connect", lambda *a, **k: made.append(_FlakyCon(orig(*a, **k), **kw)) or made[-1])
    return made


def test_shared_connection_rolls_back_a_pending_write_when_commit_fails(tmp_path, monkeypatch):
    db = tmp_path / "shared.db"
    real_connect = store.connect
    made = _flaky_connect(monkeypatch)
    with store.shared_connection():
        with pytest.raises(errors.AgentWeChatError):      # 调用方（_refresh_roster）会吞掉它
            with store.open(db) as c1:
                c1.execute("INSERT INTO roster_meta(account, refreshed_at) VALUES ('leak', 1)")
        made[0].fail_commit = False
        with store.open(db) as c2:                        # 下一块：同一条连接，且看不到上一块的写入
            assert c2 is made[0]
            assert not c2.in_transaction
            assert list(c2.execute("SELECT account FROM roster_meta")) == []
    monkeypatch.setattr(store, "connect", real_connect)
    with store.open(db) as c3:                            # 会话结束后也没把它带进库里
        assert list(c3.execute("SELECT account FROM roster_meta")) == []


def test_shared_connection_drops_the_connection_when_rollback_also_fails(tmp_path, monkeypatch):
    db = tmp_path / "shared.db"
    made = _flaky_connect(monkeypatch, fail_rollback=True)
    with store.shared_connection():
        with pytest.raises(errors.AgentWeChatError):
            with store.open(db) as c1:
                c1.execute("INSERT INTO roster_meta(account, refreshed_at) VALUES ('leak', 1)")
        with pytest.raises(sqlite3.ProgrammingError):     # 坏连接已关闭
            made[0].execute("SELECT 1")
        with store.open(db) as c2:                        # 槽里已摘掉：后面的块重新打开
            assert c2 is not made[0]
            made[-1].fail_commit = False
            assert list(c2.execute("SELECT account FROM roster_meta")) == []


def test_shared_connection_is_per_thread_and_per_database(tmp_path):
    seen = {}
    with store.shared_connection():
        with store.open(tmp_path / "a.db") as a:
            pass
        with store.open(tmp_path / "b.db") as b:
            assert b is not a                           # 不同库不共用

        def other():
            with store.open(tmp_path / "a.db") as c:
                seen["c"] = c

        t = threading.Thread(target=other)
        t.start()
        t.join()
        assert seen["c"] is not a                       # 别的线程看不到本线程的会话


# ---------- 5. 任务完成即唤醒 ----------

def test_await_task_wakes_when_the_task_finishes_not_on_the_next_poll(monkeypatch):
    monkeypatch.setattr(mcp_server, "TASK_POLL_INTERVAL", 30)    # 轮询间隔极长：只能靠唤醒
    tid = tasks.start("noop", lambda _tid: (time.sleep(0.2), 0)[1])
    t = time.monotonic()
    res = mcp_server._await_task(tid, 20)
    assert res["status"] == "done" and time.monotonic() - t < 5


def test_await_task_does_not_lose_a_finish_between_the_status_read_and_the_wait(monkeypatch):
    """先取计数、再等：计数与释放之间完成的任务不会丢唤醒（真实任务登记表）。"""
    monkeypatch.setattr(mcp_server, "TASK_POLL_INTERVAL", 30)
    release = threading.Event()
    tid = tasks.start("noop", lambda _tid: (release.wait(10), 0)[1])
    seen = tasks.finished_count()
    release.set()
    t = time.monotonic()
    tasks.wait_finished(seen, 20)
    assert time.monotonic() - t < 5
    assert mcp_server._await_task(tid, 20)["status"] == "done"


def test_await_task_falls_back_to_polling_for_other_processes(monkeypatch):
    """别的进程写的终态没有本进程通知：按 TASK_POLL_INTERVAL 轮询到 done。"""
    monkeypatch.setattr(mcp_server, "TASK_POLL_INTERVAL", 0.05)
    with tasks.claim("otherproc") as tid:
        def finish():
            time.sleep(0.3)
            recs = json.loads(tasks.TASKS_FILE.read_text())
            recs[tid].update(status="done", finished_at=int(time.time()),
                             updated_at=int(time.time()))
            tasks.TASKS_FILE.write_text(json.dumps(recs))
        threading.Thread(target=finish, daemon=True).start()
        t = time.monotonic()
        res = mcp_server._await_task(tid, 20)
        assert res["status"] == "done" and 0.2 < time.monotonic() - t < 5


def test_real_background_task_announces_its_finish(wx):
    wx([(i, T0 + i * 60, f"第{i}条") for i in range(1, 10)])
    before = tasks.finished_count()
    tid = _call("export_full_history", {"account": ACCT})["task_id"]
    res = _call("get_task_status", {"task_id": tid, "wait": 30})
    assert res["status"] == "done" and tasks.finished_count() > before
