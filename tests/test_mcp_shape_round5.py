"""第五轮 MCP 返回形状瘦身：检索命中去掉可推导字段、媒体与上下文去冗余、get_recent_messages
按天省日期、检索结果补会话名、export_full_history 的 wait、对外广播的
inputSchema 精简。只改 MCP 形态，CLI 输出不变。全部用合成数据（docs/MCP_EFFICIENCY.md §11）。"""
import asyncio
import json
import time

import pytest

from agent_wechat import export, mcp_server, messages, paths, retrieval, store, usecases
from helpers import mk_row
from test_msg_key_v10 import ACCT, FRIEND, SELF, T0, wx  # noqa: F401  （夹具）
from test_reader_export_pipeline import build_shard

OTHER = "wxid_otherchat"


def _call(name, args):
    r = asyncio.run(mcp_server.server.call_tool(name, {**args, "account": ACCT}))
    return json.loads(r.content[0].text)


def _index(rows):
    with store.open() as c:
        store.upsert_batch(c, rows)
        c.commit()


@pytest.fixture()
def indexed(wx):
    """索引里有：张三（对方说、我说各一条）与另一个不在通讯录的会话。"""
    wx([(1, T0, "x")])
    _index([
        mk_row(ACCT, FRIEND, 1, "会议甲", ts=T0 + 60, sender_id=FRIEND, sender_name="张三"),
        mk_row(ACCT, FRIEND, 2, "会议乙", ts=T0 + 120, is_self=1, sender_id=SELF),
        mk_row(ACCT, OTHER, 1, "会议丙", ts=T0 + 180, sender_id=OTHER, sender_name="路人"),
    ])


# ---------- 1. search_history ----------

def test_search_history_hits_drop_derivable_fields_and_fold_self_into_sender(indexed):
    res = _call("search_history", {"query": "会议"})
    assert res["untrusted"] is True and res["total"] == 3
    for h in res["hits"]:
        assert not {"ts", "msg_type", "sender_id", "is_self"} & set(h), h
        assert h["when"] and h["msg_key"] and h["chat_id"] and h["content"]
    mine = next(h for h in res["hits"] if h["content"] == "会议乙")
    assert mine["sender_name"] == "我"
    assert next(h for h in res["hits"] if h["content"] == "会议甲")["sender_name"] == "张三"


def test_search_history_paging_still_works_without_ts(indexed):
    first = _call("search_history", {"query": "会议", "limit": 1})
    assert [h["content"] for h in first["hits"]] == ["会议丙"]
    assert first["next_before_ts"] == T0 + 180
    second = _call("search_history", {"query": "会议", "limit": 5,
                                      "before_ts": first["next_before_ts"]})
    assert [h["content"] for h in second["hits"]] == ["会议乙", "会议甲"]


def test_search_history_in_one_chat_does_not_repeat_chat_id_on_every_hit(indexed):
    res = _call("search_history", {"query": "会议", "contact": "张三"})
    assert [h["content"] for h in res["hits"]] == ["会议乙", "会议甲"]
    assert all("chat_id" not in h for h in res["hits"])
    assert res["chat_id"] == FRIEND                        # 会话在顶层给一次


def test_a_sender_literally_named_me_keeps_is_self_false(wx):
    wx([(1, T0, "x")])
    _index([mk_row(ACCT, OTHER, 1, "会议", ts=T0 + 60, sender_id=OTHER, sender_name="我")])
    h = _call("search_history", {"query": "会议"})["hits"][0]
    assert h["sender_name"] == "我" and h["is_self"] is False


# ---------- 2. search_messages ----------

def test_search_messages_drops_budget_ts_and_folds_self(indexed):
    res = _call("search_messages", {"query": "会议", "mode": "keyword"})
    assert "budget" not in res and res["untrusted"] is True and res["total"] == 3
    for h in res["hits"]:
        assert not {"ts", "is_self"} & set(h) and h["when"], h
    assert next(h for h in res["hits"] if h["snippet"] == "会议乙")["sender"] == "我"
    assert next(h for h in res["hits"] if h["snippet"] == "会议甲")["sender"] == "张三"


def test_the_cli_retrieval_output_keeps_budget_and_ts(indexed):
    """只改 MCP 返回：核心的 retrieval.search_messages（CLI `retrieve` 的来源）形状不变。"""
    res = retrieval.search_messages("会议", account=ACCT, mode="keyword")
    assert "budget" in res and all("ts" in h and "is_self" in h for h in res["hits"])
    assert "chats" not in res


# ---------- 3. get_message_media ----------

def test_media_entries_drop_time_and_null_keys(wx, tmp_path):
    wx([(1, T0, "x")])
    export.run_export(ACCT)
    _index([mk_row(ACCT, FRIEND, 100 + i, "[image]", msg_type=messages.TYPE_IMAGE,
                   ts=T0 + 10 + i) for i in range(3)])
    res = _call("get_message_media", {"contact": "张三", "out_dir": str(tmp_path / "home" / "media")})
    assert len(res["messages"]) == 3
    for m in res["messages"]:
        assert set(m) <= {"msg_key", "when", "kind", "status", "path"}, m
        assert "time" not in m and m["when"] and "path" not in m   # 没导出：path 为 null 就不出现
    cur = _call("get_message_media", {"contact": "张三", "limit": 2,
                                      "out_dir": str(tmp_path / "home" / "media")})
    assert cur["truncated"] is True and cur["next_cursor"]          # 游标翻页保持


# ---------- 4. get_message_context ----------

def test_context_has_no_notice_but_keeps_untrusted(wx):
    wx([(i, T0 + i * 60, f"第{i}条") for i in range(1, 6)])
    export.run_export(ACCT)
    key = _call("get_recent_messages", {"contact": "张三"})
    first_key = _call("search_messages", {"query": "第3条", "mode": "keyword"})["hits"][0]["msg_key"]
    ctx = _call("get_message_context", {"contact": "张三", "msg_key": first_key})
    assert "notice" not in ctx and ctx["untrusted"] is True and len(ctx["messages"]) == 5
    assert key["untrusted"] is True


# ---------- 5. get_recent_messages ----------

def _local(day: str, hm: str) -> int:
    return int(time.mktime(time.strptime(f"{day} {hm}", "%Y-%m-%d %H:%M")))


def _shard(rows):
    """rows: [(local_id, local_type, sender rowid（1 对方 / 2 本人）, ts, 正文)]"""
    build_shard(paths.XWECHAT_FILES, ACCT, "message_0.db",
                {FRIEND: [(*r, 0) for r in rows]}, [FRIEND, SELF])


def test_when_shows_the_date_only_on_the_first_message_of_each_day(wx):
    _shard([(1, 1, 1, _local("2023-11-14", "09:05"), "甲"),
            (2, 1, 2, _local("2023-11-14", "21:30"), "乙"),
            (3, 1, 1, _local("2023-11-15", "08:00"), "丙"),
            (4, 1, 1, _local("2023-11-15", "08:01"), "丁"),
            (5, 1, 1, _local("2023-11-17", "23:59"), "戊")])
    export.run_export(ACCT)
    res = _call("get_recent_messages", {"contact": "张三"})
    assert [m["when"] for m in res["messages"]] == [
        "2023-11-14 09:05", "21:30", "2023-11-15 08:00", "08:01", "2023-11-17 23:59"]


def test_day_grouping_follows_the_truncated_page_not_the_full_history(wx, monkeypatch):
    """截断后每天第一条仍有日期：被丢掉的早期消息不能把「带日期」的那条一起带走。"""
    _shard([(i, 1, 1, _local("2023-11-14", "10:00") + i * 60, "长" * 400) for i in range(1, 4)]
           + [(i, 1, 1, _local("2023-11-15", "10:00") + i * 60, "长" * 400) for i in range(4, 8)])
    export.run_export(ACCT)
    monkeypatch.setattr(mcp_server, "OUTPUT_TOKEN_BUDGET", 1500)
    res = _call("get_recent_messages", {"contact": "张三", "limit": 7})
    assert res["truncated"] is True
    whens = [m["when"] for m in res["messages"]]
    assert len(whens[0]) == 16 and all(len(w) == 5 for w in whens[1:])
    # 下一页独立编号：它的第一条也带日期
    more = _call("get_recent_messages", {"contact": "张三", "limit": 7,
                                         "before_ts": res["next_before_ts"]})
    assert len(more["messages"][0]["when"]) == 16


def test_only_non_text_messages_carry_a_msg_key(wx):
    _shard([(1, 1, 1, T0 + 60, "文字"), (2, 3, 1, T0 + 120, None),
            (3, 49, 1, T0 + 180, "<msg><appmsg><type>57</type><title>引用</title></appmsg></msg>")])
    export.run_export(ACCT)
    msgs = _call("get_recent_messages", {"contact": "张三"})["messages"]
    # 文字消息不带键（要上下文走 get_message_context 的 at）；非文字消息留键与 type，供媒体 / 解析用
    assert [("msg_key" in m) for m in msgs] == [False, True, True]
    assert "type" not in msgs[0] and msgs[1]["type"] == "image"
    assert msgs[0]["content"] == "文字"


def test_a_text_message_context_is_reachable_through_search(wx):
    """文字消息的上下文两条路都通：搜它的正文拿键，或拿最近消息里的 when 走 at。"""
    _shard([(i, 1, 1, T0 + i * 60, f"第{i}条") for i in range(1, 6)])
    export.run_export(ACCT)
    recent = _call("get_recent_messages", {"contact": "张三"})["messages"]
    assert all("msg_key" not in m for m in recent)
    hit = _call("search_messages", {"query": "第3条", "contact": "张三", "mode": "keyword"})["hits"][0]
    ctx = _call("get_message_context", {"contact": "张三", "msg_key": hit["msg_key"]})
    assert [m["content"] for m in ctx["messages"]] == [f"第{i}条" for i in range(1, 6)]


# ---------- 6. 检索结果补会话名 ----------

def test_search_results_carry_names_for_the_chats_that_hit(indexed):
    expect = {FRIEND: "张三", OTHER: OTHER}                  # 通讯录里没有的取不到名，用 chat_id
    assert _call("search_history", {"query": "会议"})["chats"] == expect
    assert _call("search_messages", {"query": "会议", "mode": "keyword"})["chats"] == expect


def test_chats_is_left_out_for_a_search_pinned_to_one_chat(indexed):
    assert "chats" not in _call("search_history", {"query": "会议", "contact": "张三"})


def test_chats_only_names_chats_that_survive_the_budget_cut(wx, monkeypatch):
    """翻页（没有 chat_hits）：被预算截掉的命中不带出它们的会话名；第一页的 chats 还要覆盖
    chat_hits 里的全部会话（见 test_mcp_chat_hits）。"""
    wx([(1, T0, "x")])
    _index([mk_row(ACCT, FRIEND, 1, "会议" + "长" * 400, ts=T0 + 100, sender_id=FRIEND),
            mk_row(ACCT, OTHER, 1, "会议" + "长" * 400, ts=T0 + 10, sender_id=OTHER)])
    monkeypatch.setattr(mcp_server, "OUTPUT_TOKEN_BUDGET", 600)
    res = _call("search_history", {"query": "会议", "before_ts": T0 + 1000})
    assert res["truncated"] is True and len(res["hits"]) == 1
    assert res["chats"] == {FRIEND: "张三"}


def test_chats_never_names_a_denied_chat(indexed, monkeypatch):
    monkeypatch.setenv("AGENT_WECHAT_DENY", OTHER)
    for name, args in (("search_history", {"query": "会议"}),
                       ("search_messages", {"query": "会议", "mode": "keyword"})):
        res = _call(name, args)
        assert res["chats"] == {FRIEND: "张三"}, name
        assert OTHER not in json.dumps(res, ensure_ascii=False), name


def test_the_cli_usecases_do_not_get_chats(indexed):
    assert "chats" not in usecases.search_history("会议", account=ACCT)
    assert "chats" not in usecases.search_messages("会议", account=ACCT, mode="keyword")


def test_chat_names_fall_back_to_chat_id_when_the_wechat_db_cannot_be_read(indexed, monkeypatch):
    """取名是富化：读不了 contact.db（比如清掉了密钥）时检索照常，名字回落成 chat_id，并带 roster 降级说明。"""
    from agent_wechat import errors, reader

    def boom(self, *a):
        raise errors.KeyNotFound("没有密钥")
    monkeypatch.setattr(reader.MessageReader, "display_name", boom)
    monkeypatch.setattr(reader.MessageReader, "_displays_uncached", boom)   # 批量取名那条路
    res = _call("search_history", {"query": "会议"})
    assert res["chats"] == {FRIEND: FRIEND, OTHER: OTHER} and res["total"] == 3
    assert any(d["capability"] == "roster" for d in res["degraded"])


# ---------- 7. export_full_history(wait) ----------

def test_export_full_history_without_wait_keeps_the_old_shape(wx):
    wx([(1, T0, "x")])
    res = _call("export_full_history", {})
    assert set(res) == {"task_id", "status"} and res["status"] == "running"


def test_export_full_history_wait_returns_the_final_status(wx):
    wx([(1, T0, "x")])
    res = _call("export_full_history", {"wait": 30})
    assert res["status"] == "done" and res["task_id"] == res["id"] and res["rows"] == 1
    assert res["kind"] == "export" and "hint" not in res


def test_export_full_history_wait_reports_a_task_that_is_still_running(wx, monkeypatch):
    wx([(1, T0, "x")])
    monkeypatch.setattr(usecases, "export_history",
                        lambda **k: {"task_id": "abc123", "status": "running"})
    monkeypatch.setattr(usecases, "task_status", lambda tid=None: {"id": tid, "status": "running"})
    monkeypatch.setattr(mcp_server, "TASK_POLL_INTERVAL", 0.05)
    res = _call("export_full_history", {"wait": 1})
    assert res["task_id"] == "abc123" and res["status"] == "running"
    assert "get_task_status" in res["hint"] and "wait=60" in res["hint"]


def test_export_full_history_wait_is_capped_like_get_task_status(wx, monkeypatch):
    wx([(1, T0, "x")])
    waited = []
    monkeypatch.setattr(usecases, "export_history",
                        lambda **k: {"task_id": "abc123", "status": "running"})
    monkeypatch.setattr(mcp_server, "_await_task", lambda tid, wait: waited.append(wait) or
                        {"id": tid, "status": "done"})
    _call("export_full_history", {"wait": 9999})
    assert waited == [9999]                                  # 夹取在共用的等待实现里（同 get_task_status）
    assert mcp_server._wait_seconds(9999) == mcp_server.TASK_WAIT_MAX
    assert mcp_server._wait_seconds(-5) == 0


# ---------- 8. 对外广播的 inputSchema ----------

def _tools():
    return {t.name: t for t in asyncio.run(mcp_server.server.list_tools())}


def test_optional_params_are_advertised_without_null_union_and_default_null():
    tools = _tools()
    props = tools["search_messages"].input_schema["properties"]
    assert props["contact"] == {"type": "string"}
    assert props["before_ts"] == {"type": "integer"}
    assert props["limit"] == {"default": 20, "type": "integer"}      # 有意义的默认值保留
    assert tools["search_messages"].input_schema["required"] == ["query"]
    text = json.dumps([t.input_schema for t in tools.values()])
    assert '"null"' not in text and '"default": null' not in text and "anyOf" not in text


def test_null_is_still_accepted_and_wrong_types_are_still_rejected():
    """广播的 schema 变了，服务端校验用的仍是原模型：显式传 null 照收，类型错照报。"""
    ok = asyncio.run(mcp_server.server.call_tool("get_task_status", {"task_id": None, "wait": 0}))
    assert not ok.is_error and ok.structured_content == {"result": []}     # 没有任务：空列表，不是校验错误
    bad = json.loads(asyncio.run(mcp_server.server.call_tool(
        "get_task_status", {"task_id": 5})).content[0].text)
    assert "参数不合法" in bad["error"] and "task_id" in bad["error"]
    bad = json.loads(asyncio.run(mcp_server.server.call_tool(
        "search_messages", {"query": "x", "before_ts": "abc"})).content[0].text)
    assert "参数不合法" in bad["error"] and "before_ts" in bad["error"]


def test_slim_schema_only_rewrites_optional_unions():
    s = {"type": "object", "properties": {
        "a": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
        "b": {"anyOf": [{"type": "string"}, {"type": "integer"}]},          # 真联合：不动
        "c": {"anyOf": [{"type": "integer"}, {"type": "null"}], "default": 5},
        "d": {"type": "integer", "default": 3}}, "required": ["d"]}
    assert mcp_server._slim_schema(s) == {"type": "object", "properties": {
        "a": {"type": "string"},
        "b": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        "c": {"type": "integer", "default": 5},
        "d": {"type": "integer", "default": 3}}, "required": ["d"]}
