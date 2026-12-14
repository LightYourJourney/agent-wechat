"""MCP 第七轮：联系人 / 候选瘦身、get_task_status 只发文本块、名字解析的预计算小写索引、
检索共用一条库连接、任务完成即唤醒等待者。全部用合成数据（docs/MCP_EFFICIENCY.md §15）。"""
import asyncio
import json
import threading
import time

import pytest

from agent_wechat import export, mcp_server, reader, store, tasks, usecases
from test_msg_key_v10 import ACCT, wx  # noqa: F401  （夹具）
from test_reader_export_pipeline import T0


def _call_raw(name, args):
    return asyncio.run(mcp_server.server.call_tool(name, args))


def _call(name, args):
    return json.loads(_call_raw(name, args).content[0].text)


# ---------- 1. list_contacts / need_confirm 瘦身 ----------

def test_slim_contact_drops_nulls_duplicates_and_direct_kind():
    row = {"username": "u_1", "display": "老李", "remark": "老李", "nick_name": "Leo",
           "alias": None, "kind": "direct"}
    assert mcp_server._slim_contact(row) == {"username": "u_1", "display": "老李", "nick_name": "Leo"}
    # 昵称就是展示名（没有备注）：昵称省略；备注为空串也省略
    row = {"username": "u_2", "display": "Leo", "remark": "", "nick_name": "Leo",
           "alias": "leo_a", "kind": "direct"}
    assert mcp_server._slim_contact(row) == {"username": "u_2", "display": "Leo", "alias": "leo_a"}
    # 群与公众号保留 kind；备注与展示名不同时照给
    row = {"username": "1@chatroom", "display": "项目群", "remark": "项目", "nick_name": None,
           "alias": None, "kind": "group"}
    assert mcp_server._slim_contact(row) == {"username": "1@chatroom", "display": "项目群",
                                             "remark": "项目", "kind": "group"}
    assert mcp_server._slim_contact(
        {"username": "gh_x", "display": "号", "kind": "official"})["kind"] == "official"


def test_list_contacts_output_is_slim_but_cli_usecase_is_unchanged(monkeypatch):
    class _Reader:
        def contacts(self, query=None, limit=200):
            return [{"username": "user_a", "display": "同事1", "remark": "同事1",
                     "nick_name": "nick1", "alias": None, "kind": "direct"},
                    {"username": "7@chatroom", "display": "群7", "remark": "群7",
                     "nick_name": None, "alias": None, "kind": "group"}][:limit]

    monkeypatch.setattr(usecases, "ChatContext",
                        lambda acct=None: type("C", (), {"reader": _Reader()})())
    res = _call("list_contacts", {})
    assert res["contacts"] == [{"username": "user_a", "display": "同事1", "nick_name": "nick1"},
                               {"username": "7@chatroom", "display": "群7", "kind": "group"}]
    full = usecases.contacts()                       # CLI 走的用例：键与 kind 一个不少
    assert set(full[0]) == {"username", "display", "remark", "nick_name", "alias", "kind"}


def test_need_confirm_candidates_omit_direct_kind():
    nc = usecases.NeedConfirm([usecases.Candidate("u_a", "张三", "direct"),
                               usecases.Candidate("9@chatroom", "张三群", "group")])
    assert mcp_server._need_confirm(nc) == {"need_confirm": [
        {"username": "u_a", "display": "张三"},
        {"username": "9@chatroom", "display": "张三群", "kind": "group"}]}


# ---------- 2. get_task_status 只发文本块 ----------

def test_get_task_status_has_no_output_schema_or_structured_content(monkeypatch):
    tool = next(t for t in asyncio.run(mcp_server.server.list_tools())
                if t.name == "get_task_status")
    assert tool.output_schema is None
    rec = {"id": "t1", "kind": "export", "status": "done", "rows": 3}
    monkeypatch.setattr(usecases, "task_status", lambda task_id=None: rec)
    res = _call_raw("get_task_status", {"task_id": "t1"})
    assert res.structured_content is None and json.loads(res.content[0].text) == rec
    monkeypatch.setattr(usecases, "task_status", lambda task_id=None: [rec, {**rec, "id": "t2"}])
    res = _call_raw("get_task_status", {})
    assert res.structured_content is None
    assert [json.loads(c.text)["id"] for c in res.content] == ["t1", "t2"]   # 列表仍按条目逐个给


def test_get_task_status_with_no_tasks_still_returns_one_text_block(monkeypatch):
    monkeypatch.setattr(usecases, "task_status", lambda task_id=None: [])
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
    # 本实例确实走了预计算索引（空查询词除外：走逐字段的老路径）
    assert (r._name_blobs is not None) == bool(name)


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
    assert ("name_blobs",) not in reader._contact_cache["items"]


def test_replaced_contacts_list_is_not_matched_against_stale_blobs(monkeypatch):
    r = _reader_with(monkeypatch, ROWS)
    r.resolve_chat("老李")
    r._contacts_all = [{"username": "only_one", "display": "唯一", "remark": None,
                        "nick_name": None, "alias": None, "kind": "direct"}]
    assert [c["username"] for c in r.resolve_chat("唯一")] == ["only_one"]
    assert r.resolve_chat("老李") == []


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
    state = {"status": "running"}
    monkeypatch.setattr(usecases, "task_status", lambda task_id=None: dict(state))

    def finish():
        time.sleep(0.2)
        state["status"] = "done"
        tasks._announce_finished()

    threading.Thread(target=finish, daemon=True).start()
    t = time.monotonic()
    res = mcp_server._await_task("t1", 20)
    assert res["status"] == "done" and time.monotonic() - t < 5


def test_await_task_does_not_lose_a_finish_between_the_status_read_and_the_wait(monkeypatch):
    monkeypatch.setattr(mcp_server, "TASK_POLL_INTERVAL", 30)
    reads = []

    def status(task_id=None):
        reads.append(1)
        if len(reads) == 1:                    # 第一次读完状态（仍在跑）、开始等之前，任务恰好结束
            tasks._announce_finished()
            return {"status": "running"}
        return {"status": "done"}

    monkeypatch.setattr(usecases, "task_status", status)
    t = time.monotonic()
    assert mcp_server._await_task("t1", 20)["status"] == "done" and time.monotonic() - t < 5


def test_await_task_falls_back_to_polling_for_other_processes(monkeypatch):
    monkeypatch.setattr(mcp_server, "TASK_POLL_INTERVAL", 0.05)
    t0 = time.monotonic()
    monkeypatch.setattr(usecases, "task_status", lambda task_id=None: {
        "status": "done" if time.monotonic() - t0 > 0.3 else "running"})   # 没有任何通知
    assert mcp_server._await_task("t1", 20)["status"] == "done"


def test_real_background_task_announces_its_finish(wx):
    wx([(i, T0 + i * 60, f"第{i}条") for i in range(1, 10)])
    before = tasks.finished_count()
    tid = _call("export_full_history", {"account": ACCT})["task_id"]
    res = _call("get_task_status", {"task_id": tid, "wait": 30})
    assert res["status"] == "done" and tasks.finished_count() > before
