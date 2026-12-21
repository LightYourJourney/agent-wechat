"""get_message_context 按时间（at）定位，以及文字消息不再带 msg_key：

- `at` 是消息 `when` 的原文（YYYY-MM-DD HH:MM，本机时间），定位那一整分钟：该分钟内该会话的
  每一条都是目标，before / after 从第一条 / 最后一条目标往外数；与 msg_key 二选一。
- get_recent_messages 与 get_message_context 的 messages 里，纯文字消息不带 msg_key，非文字消息
  保留 msg_key 与 type；上下文里的目标消息带 msg_key 与 `target: true`。
全部用合成数据，账号隔离 / AGENT_WECHAT_DENY / 墓碑三条边界与 msg_key 路径同口径。"""
import asyncio
import json

import pytest

from agent_wechat import (errors, exclusions, export, mcp_budget, mcp_server, messages, private, retrieval,
                          store, usecases)
from helpers import flat_days, mk_row
from test_msg_key_v10 import ACCT, FRIEND, SELF, T0, md5, wx  # noqa: F401  （夹具）
from test_reader_export_pipeline import build_shard

BASE = T0 - T0 % 60 + 3600 * 5           # 某一分钟的整点起始（本机时间的分钟边界）
AT = mcp_budget.when(BASE)
OTHER_ACCT = "wxid_otheracct"


def _call(name, args, account=ACCT):
    r = asyncio.run(mcp_server.server.call_tool(name, {**args, "account": account}))
    return json.loads(r.content[0].text)


def _index(rows):
    with store.open() as c:
        store.upsert_batch(c, rows)
        c.commit()


def _ctx(**args):
    return _call("get_message_context", {"contact": "张三", **args})


def _chat(texts_by_offset):
    """{相对 BASE 的秒: 正文} → 同一会话里的文字消息（local_id 按秒顺序编号）。"""
    return [mk_row(ACCT, FRIEND, i, text, ts=BASE + off, sender_id=FRIEND, sender_name="张三")
            for i, (off, text) in enumerate(sorted(texts_by_offset.items()), start=1)]


@pytest.fixture()
def minute(wx):
    """前 3 条在上一两分钟、一条独占 AT 这一分钟、后 3 条在后面。"""
    wx([(1, T0, "x")])
    _index(_chat({-180: "前三", -120: "前二", -60: "前一", 10: "目标", 70: "后一", 130: "后二",
                  190: "后三"}))


# ---------- at 定位 ----------

def test_at_locates_a_single_message_and_its_neighbours(minute):
    res = _ctx(at=AT)
    assert "error" not in res, res
    assert [m["content"] for m in res["messages"]] == ["前二", "前一", "目标", "后一", "后二"]
    assert res["untrusted"] is True and "msg_key" not in res     # 顶层没有单一 msg_key
    assert [m.get("target") for m in res["messages"]] == [None, None, True, None, None]


def test_at_target_keeps_its_msg_key_and_neighbour_text_drops_it(minute):
    msgs = _ctx(at=AT)["messages"]
    target = next(m for m in msgs if m.get("target"))
    assert target["msg_key"] and target["when"] == AT
    assert all("msg_key" not in m for m in msgs if not m.get("target"))   # 邻居里的文字消息无键
    # 目标的键交回 msg_key 路径照样能用
    again = _ctx(msg_key=target["msg_key"])
    assert [m["content"] for m in again["messages"]] == ["前二", "前一", "目标", "后一", "后二"]


def test_every_message_in_the_minute_is_a_target_and_before_after_count_outside(wx):
    wx([(1, T0, "x")])
    _index(_chat({-180: "前三", -120: "前二", -60: "前一", 5: "甲", 20: "乙", 55: "丙",
                  60: "后一", 130: "后二", 190: "后三"}))
    res = _ctx(at=AT, before=1, after=2)
    assert [m["content"] for m in res["messages"]] == ["前一", "甲", "乙", "丙", "后一", "后二"]
    assert [bool(m.get("target")) for m in res["messages"]] == [False, True, True, True, False, False]
    assert all("msg_key" in m for m in res["messages"] if m.get("target"))


def test_at_accepts_surrounding_whitespace(minute):
    assert [m["content"] for m in _ctx(at=f" {AT} ")["messages"]][2] == "目标"


def test_non_text_neighbours_keep_msg_key_and_type(wx):
    wx([(1, T0, "x")])
    _index([mk_row(ACCT, FRIEND, 1, "文字", ts=BASE - 60),
            mk_row(ACCT, FRIEND, 2, None, ts=BASE + 5, msg_type=messages.TYPE_IMAGE,
                   media_hint="[image]"),
            mk_row(ACCT, FRIEND, 3, None, ts=BASE + 90, msg_type=messages.TYPE_IMAGE,
                   media_hint="[image]")])
    msgs = _ctx(at=AT)["messages"]
    assert [("msg_key" in m, m.get("type"), bool(m.get("target"))) for m in msgs] == [
        (False, None, False), (True, "image", True), (True, "image", False)]


def test_msg_key_path_marks_the_target_and_drops_text_keys_elsewhere(minute):
    with store.open() as c:
        key = c.execute("SELECT msg_key FROM messages WHERE content='目标'").fetchone()[0]
    res = _ctx(msg_key=key)
    assert res["msg_key"] == messages.short_key(key)
    flags = [(m["content"], "msg_key" in m, bool(m.get("target"))) for m in res["messages"]]
    assert flags == [("前二", False, False), ("前一", False, False), ("目标", True, True),
                     ("后一", False, False), ("后二", False, False)]


# ---------- 错误 ----------

def test_no_message_in_the_minute_is_data_not_found_with_a_hint(minute):
    res = _ctx(at=mcp_budget.when(BASE + 3600))
    assert "没有消息" in res["error"]
    assert "export_full_history" in res["hint"] and "分钟" in res["hint"]


@pytest.mark.parametrize("bad", ["2024/01/01 10:00", "2024-01-01", "2024-1-1 9:5",
                                 "2024-13-01 10:00", "2024-01-01 25:00", "昨天 10:00",
                                 "2024-01-01 10:00:30"])
def test_bad_at_format_is_an_input_error_with_the_format(minute, bad):
    res = _ctx(at=bad)
    assert "at 格式不对" in res["error"] and "YYYY-MM-DD HH:MM" in res["hint"]


def test_msg_key_and_at_are_mutually_exclusive(minute):
    both = _ctx(msg_key="abc:1:1", at=AT)
    assert "二选一" in both["error"] and "两个都给了" in both["error"] and both["hint"]
    neither = _ctx()
    assert "二选一" in neither["error"] and "两个都没给" in neither["error"] and neither["hint"]
    assert "二选一" in _ctx(msg_key="", at="")["error"]          # 空串当作没给


def test_the_core_requires_a_contact_for_at(minute):
    with pytest.raises(errors.SearchInputError):
        usecases.message_context(at=AT, account=ACCT)


# ---------- 读取边界：墓碑 / DENY / 账号隔离 ----------

def test_a_tombstoned_message_is_not_returned_by_at(wx):
    wx([(1, T0, "x")])
    rows = _chat({-60: "前一", 10: "目标", 20: "已销毁", 70: "后一"})
    _index(rows)
    with store.open() as c:
        exclusions.add(c, [(next(r["msg_key"] for r in rows if r["content"] == "已销毁"),
                            ACCT, md5(FRIEND))])
        c.commit()
    res = _ctx(at=AT)
    contents = [m["content"] for m in res["messages"]]
    assert "已销毁" not in contents and contents == ["前一", "目标", "后一"]
    assert [m["content"] for m in res["messages"] if m.get("target")] == ["目标"]


def test_a_minute_with_only_tombstoned_messages_is_not_found(wx):
    wx([(1, T0, "x")])
    rows = _chat({10: "已销毁"})
    _index(rows)
    with store.open() as c:
        exclusions.add(c, [(rows[0]["msg_key"], ACCT, md5(FRIEND))])
        c.commit()
    assert "没有消息" in _ctx(at=AT)["error"]


@pytest.mark.parametrize("deny", [FRIEND, messages.degraded_chat_id(md5(FRIEND))])
def test_a_denied_chat_is_refused_by_at(minute, monkeypatch, deny):
    monkeypatch.setenv("AGENT_WECHAT_DENY", deny)
    # 展示名唯一命中的是「张三」，被拒后按找不到处理，不泄露规范 username
    res = _ctx(at=AT)
    assert "找不到联系人" in res.get("error", "") and FRIEND not in res.get("error", "")
    # 显式输入被拒 chat_id 仍按读取范围拒读
    res = _call("get_message_context", {"contact": deny, "at": AT})
    assert "不在读取范围内" in res.get("error", ""), res


def test_another_accounts_messages_are_not_visible(wx):
    wx([(1, T0, "x")])
    _index(_chat({-60: "前一", 10: "我的", 70: "后一"})
           + [mk_row(OTHER_ACCT, FRIEND, 1, "别人的", ts=BASE + 12),
              mk_row(OTHER_ACCT, FRIEND, 2, "别人的邻居", ts=BASE + 80)])
    res = _ctx(at=AT)
    assert [m["content"] for m in res["messages"]] == ["前一", "我的", "后一"]
    # 只有别的账号在那一分钟有消息：本账号看不到
    _index([mk_row(OTHER_ACCT, FRIEND, 3, "仅别人", ts=BASE + 7200)])
    assert "没有消息" in _ctx(at=mcp_budget.when(BASE + 7200))["error"]


def test_at_only_searches_the_given_chat(wx):
    wx([(1, T0, "x")])
    _index(_chat({10: "张三的"}) + [mk_row(ACCT, "wxid_otherchat", 1, "别的会话", ts=BASE + 11)])
    assert [m["content"] for m in _ctx(at=AT)["messages"]] == ["张三的"]


def test_at_finds_rows_stored_under_the_degraded_chat_id(wx):
    wx([(1, T0, "x")])
    row = messages.make_row(account=ACCT, chat_md5=md5(FRIEND),
                            chat_id=messages.degraded_chat_id(md5(FRIEND)),
                            shard="message_0.db", local_id=7, ts=BASE + 7, msg_type=1,
                            sender_id=None, sender_name=None, is_self=0,
                            content="退化会话名", media_hint=None)
    _index([row])
    assert [m["content"] for m in _ctx(at=AT)["messages"]] == ["退化会话名"]


# ---------- 篇幅：目标必留，同分钟太多如实标 truncated ----------

def test_budget_trimming_keeps_every_anchor(wx, monkeypatch):
    wx([(1, T0, "x")])
    pad = "长" * 300
    _index(_chat({-300: pad, -240: pad, -180: pad, -120: pad, -60: pad,
                  5: "目标甲", 25: "目标乙", 45: "目标丙",
                  70: pad, 130: pad, 190: pad, 250: pad, 310: pad}))
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 400)
    res = _ctx(at=AT, before=5, after=5)
    assert res["truncated"] is True and "缩小 before/after" in res["hint"]
    targets = [m["content"] for m in res["messages"] if m.get("target")]
    assert targets == ["目标甲", "目标乙", "目标丙"]
    assert len(res["messages"]) < 13


def test_more_targets_than_the_cap_is_flagged_not_silent(wx, monkeypatch):
    """ADR-0005：目标多于上限时只给前 3 个、不给 after 邻居（它们本来也是后面的目标），
    next_cursor（与同一个 at 一起传）续取剩下的——不再把后面的目标静默当成 after 邻居。"""
    wx([(1, T0, "x")])
    _index(_chat({off: f"第{off}秒" for off in (1, 2, 3, 4, 5)} | {70: "后一"}))
    monkeypatch.setattr(retrieval, "AT_MAX_ANCHORS", 3)
    res = _ctx(at=AT, before=0, after=5)
    assert res["truncated"] is True and "多于 3 条" in res["hint"] and "over_budget" not in res
    assert [m["content"] for m in res["messages"]] == [f"第{o}秒" for o in (1, 2, 3)]
    assert all(m.get("target") for m in res["messages"])
    nxt = _ctx(at=AT, before=0, after=5, cursor=res["next_cursor"])
    assert [m["content"] for m in nxt["messages"]] == ["第4秒", "第5秒", "后一"]
    assert [bool(m.get("target")) for m in nxt["messages"]] == [True, True, False]
    assert nxt["truncated"] is False and "next_cursor" not in nxt


# ---------- get_recent_messages：文字无键，非文字保留 ----------

def test_recent_text_has_no_msg_key_but_non_text_keeps_key_and_type(wx):
    # (local_id, type, sender rowid, create_time, 正文, ...)：sender 2 = 本人，type 3 = 图片
    build_shard(private.XWECHAT_FILES, ACCT, "message_0.db",
                {FRIEND: [(1, 1, 1, BASE + 1, "文字", 0), (2, 3, 1, BASE + 2, None, 0),
                          (3, 1, 2, BASE + 3, "我说", 0)]}, [FRIEND, SELF])
    export.run_export(ACCT)
    msgs = flat_days(_call("get_recent_messages", {"contact": "张三"})["messages"])
    # 私聊里对方的名字就是顶层 display：每条重复它只是多花上下文，对方的消息省略 sender（Phase 05-B）
    assert list(msgs[0]) == ["when", "content"]
    assert set(msgs[1]) == {"msg_key", "type", "when", "content"} and msgs[1]["type"] == "image"
    assert "msg_key" not in msgs[2] and msgs[2]["sender"] == "我"


def test_the_when_from_recent_messages_feeds_at(wx):
    """闭环：最近消息按天分组，组的 date + 空格 + 条目的 when 就是 at。"""
    wx([(1, BASE + 10, "目标")])
    export.run_export(ACCT)
    group = _call("get_recent_messages", {"contact": "张三"})["messages"][0]
    msg = group["messages"][0]
    assert len(group["date"]) == 10 and len(msg["when"]) == 5 and "msg_key" not in msg
    ctx = _ctx(at=f"{group['date']} {msg['when']}")
    assert [m["content"] for m in ctx["messages"] if m.get("target")] == ["目标"]


def test_the_instructions_point_text_messages_at_at():
    text = mcp_server._INSTRUCTIONS
    assert "at=" in text and "文字消息没有键" in text and "组的 date" in text
