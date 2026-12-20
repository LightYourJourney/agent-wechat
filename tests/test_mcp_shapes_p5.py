"""Phase 05-B：返回值里重复 / 可推导的字段只给一次，Agent 仍能读懂。全部合成数据。

- `search_messages` 限定 contact：chat_id 只在顶层（同 `search_history`），命中里不再逐条重复，也没有 `chats`；
  不限 contact 时形态不变。
- `semantic_search` 命中：`ts` 换成 `when`、`is_self` 并进 `sender`（同 `search_*`）；限定 contact 时
  chat_id / display 只在顶层。
- `get_recent_messages` 私聊：对方的 `sender` 就是顶层 `display`，省略；自己仍是「我」；群聊每条都保留。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from agent_wechat import reader, store, usecases, vector
from helpers import mk_row
from test_msg_key_v10 import ACCT, FRIEND, T0, wx  # noqa: F401  （夹具）

OTHER = "wxid_otherchat"


def _call(name, **args):
    from agent_wechat import mcp_server
    r = asyncio.run(mcp_server.server.call_tool(name, {"account": ACCT, **args}))
    return json.loads(r.content[0].text)


def _index(rows):
    with store.open() as con:
        store.upsert_batch(con, rows)
        con.commit()


def test_search_messages_scoped_gives_chat_id_once_and_no_chats_map(wx):
    wx([(1, T0, "x")])
    _index([mk_row(ACCT, FRIEND, i, f"会议第{i}次", ts=T0 + i, sender_id=FRIEND, sender_name="张三")
            for i in range(1, 4)]
           + [mk_row(ACCT, OTHER, 9, "会议另一个会话", ts=T0 + 9, sender_id=OTHER, sender_name="李四")])
    scoped = _call("search_messages", query="会议", mode="keyword", contact="张三")
    assert scoped["chat_id"] == FRIEND and scoped["total"] == 3
    assert all("chat_id" not in h for h in scoped["hits"])
    assert "chats" not in scoped and "chat_hits" not in scoped
    whole = _call("search_messages", query="会议", mode="keyword")
    assert whole["total"] == 4 and all(h["chat_id"] in (FRIEND, OTHER) for h in whole["hits"])
    assert set(whole["chats"]) == {FRIEND, OTHER} and "chat_id" not in whole


def test_semantic_search_hits_are_slimmed_and_scoped_chat_is_hoisted(wx, monkeypatch):
    wx([(1, T0, "x")])
    _index([])
    hit = {"msg_key": f"{ACCT}|m|message_0.db|7|{T0}", "chat_id": FRIEND, "ts": T0, "sender": "张三",
           "is_self": False, "content": "周末爬山", "distance": 0.2, "media_hint": None}
    mine = {**hit, "msg_key": f"{ACCT}|m|message_0.db|8|{T0 + 1}", "ts": T0 + 1, "sender": "x",
            "is_self": True, "content": "好啊"}
    monkeypatch.setattr(vector, "semantic_search",
                        lambda *a, **k: {"mode": "semantic", "total": 2, "hits": [hit, mine],
                                         "degraded": []})
    res = _call("semantic_search", query="爬山", contact="张三")
    assert res["chat_id"] == FRIEND and res["display"] == "张三"
    first, second = res["hits"]
    assert set(first) == {"msg_key", "when", "sender", "content", "distance"}   # 无 ts / is_self / chat_id / display / null
    assert second["sender"] == "我" and "is_self" not in second
    # 不限会话：每条各带自己的 chat_id 与 display
    res = _call("semantic_search", query="爬山")
    assert "chat_id" not in res and all({"chat_id", "display"} <= set(h) for h in res["hits"])


def _recent(monkeypatch, chat_id, display, rows):
    msgs = [reader.Message(chat_id=chat_id, shard="message_0.db", local_id=i + 1, ts=T0 + i,
                           msg_type=1, type_name="text", sender_id=sid, sender_name=name,
                           is_self=me, content=text, media_hint=None,
                           msg_key=f"{ACCT}|m|message_0.db|{i + 1}|{T0 + i}")
            for i, (sid, name, me, text) in enumerate(rows)]
    monkeypatch.setattr(usecases, "recent_messages", lambda *a, **k: usecases.RecentMessages(
        chat_id=chat_id, display=display, messages=msgs))


def test_recent_private_chat_drops_the_counterpart_sender_but_keeps_mine(wx, monkeypatch):
    wx([(1, T0, "x")])
    _recent(monkeypatch, FRIEND, "张三", [(FRIEND, "张三", False, "你好"), (None, None, True, "嗯"),
                                          (FRIEND, "张三", False, "在吗")])
    res = _call("get_recent_messages", contact="张三")
    msgs = [m for g in res["messages"] for m in g["messages"]]
    assert [m.get("sender") for m in msgs] == [None, "我", None] and res["display"] == "张三"


def test_recent_group_chat_keeps_every_sender(wx, monkeypatch):
    wx([(1, T0, "x")])
    _recent(monkeypatch, "123@chatroom", "产品群",
            [("wxid_a", "产品群", False, "同名成员"), ("wxid_b", "小李", False, "大家好")])
    msgs = [m for g in _call("get_recent_messages", contact="产品群")["messages"]
            for m in g["messages"]]
    assert [m["sender"] for m in msgs] == ["产品群", "小李"]      # 群成员恰好与群同名也不会被当成「对方」省掉
