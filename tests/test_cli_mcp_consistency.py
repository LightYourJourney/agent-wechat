"""CLI 与 MCP 对**同一个用例**给出的结果必须说同一件事（Phase 08）。

两个入口共用 `usecases`，只在渲染层各自改形（CLI 打 JSON / 文本，MCP 瘦身并加信封）。
渲染层的分歧最容易悄悄出现：一边改了过滤、排序或消歧口径，另一边没跟上。这里在同一份
双账号合成库上各走一遍真实入口——`cli.main([...])` 与 `mcp_server.<工具>()`——只比**语义**
（命中集合、顺序、正文、候选集合、导出行数），不比各自的包装字段。

覆盖：search（`retrieve` ↔ `search_messages`、`search` ↔ `search_history`）、context、
export_plan（歧义消歧 / 未命中 / 实际导出）。WebUI 的同类一致性见 `tests/test_webui*.py`。
"""
from __future__ import annotations

import json

import pytest

from agent_wechat import cli, export, mcp_budget, mcp_server, store
from agent_wechat import messages as messages_mod
from test_e2e_synthetic_flow import (A, B, FRIEND, WANG1, WANG2, _count, _key_of, world)  # noqa: F401


def _cli(capsys, *argv) -> tuple[int, str, str]:
    """跑一条 CLI 命令，返回 (退出码, stdout, stderr)。`cli.main` 对成功路径也 `sys.exit(0)`。"""
    capsys.readouterr()
    with pytest.raises(SystemExit) as ei:
        cli.main(list(argv))
    out = capsys.readouterr()
    return ei.value.code, out.out, out.err


@pytest.fixture()
def indexed(world):  # noqa: F811
    export.run_export(A)
    export.run_export(B)
    return world


@pytest.mark.parametrize("acct", [A, B])
@pytest.mark.parametrize("query", ["预算", "你好", "不存在的词汇"])
def test_search_cli_retrieve_and_mcp_search_messages_agree(indexed, capsys, acct, query):
    code, out, _ = _cli(capsys, "retrieve", query, "--contact", FRIEND, "--account", acct,
                        "--mode", "keyword")
    assert code == 0
    cli_hits = json.loads(out)["hits"]
    mcp = mcp_server.search_messages(query, contact=FRIEND, account=acct, mode="keyword")
    assert "error" not in mcp, mcp
    # 同一批命中、同一顺序（MCP 为省 token 可能改键形，但直调函数时仍是完整 msg_key）
    assert [h["msg_key"] for h in mcp["hits"]] == [h["msg_key"] for h in cli_hits]
    assert [h["snippet"] for h in mcp["hits"]] == [h["snippet"] for h in cli_hits]
    assert not any(h["msg_key"].startswith(f"{B if acct == A else A}|") for h in cli_hits)


def test_search_history_cli_and_mcp_return_the_same_messages(indexed, capsys):
    code, out, _ = _cli(capsys, "search", "预算", "--contact", FRIEND, "--account", A, "-n", "20")
    assert code == 0
    cli_lines = [ln for ln in out.splitlines() if ln.startswith("  [")]
    mcp = mcp_server.search_history("预算", contact=FRIEND, account=A, limit=20)
    assert len(cli_lines) == len(mcp["hits"]) == 2
    for line, hit in zip(cli_lines, mcp["hits"]):
        assert hit["content"][:120] in line, "CLI 一行里的正文与 MCP 命中同一条消息"
    assert f"total={len(mcp['hits'])}" in out


@pytest.mark.parametrize("before,after", [(0, 0), (1, 1), (2, 0), (0, 3)])
def test_context_cli_and_mcp_return_the_same_window(indexed, capsys, before, after):
    key = _key_of(A, 2)
    code, out, _ = _cli(capsys, "context", key, "--contact", FRIEND, "--account", A,
                        "--before", str(before), "--after", str(after))
    assert code == 0
    cli_msgs = json.loads(out)["messages"]
    mcp = mcp_server.get_message_context(FRIEND, msg_key=key, before=before, after=after,
                                         account=A)
    assert "error" not in mcp, mcp
    # MCP 为省 token 对纯文字邻居不给 msg_key、time 换成 when、is_self 折进 sender="我"：
    # 逐条按这些已文档化的变换还原后必须与 CLI 一致
    assert [m["content"] for m in mcp["messages"]] == [m["content"] for m in cli_msgs]
    assert [m["when"] for m in mcp["messages"]] == [mcp_budget.when(m["time"]) for m in cli_msgs]
    assert [m["sender"] == "我" for m in mcp["messages"]] == [bool(m["is_self"]) for m in cli_msgs]
    targets = [m for m in mcp["messages"] if m.get("target")]
    assert [t["msg_key"] for t in targets] == [key] == [m["msg_key"] for m in cli_msgs
                                                       if m["msg_key"] == key]
    assert len(cli_msgs) == min(before, 1) + 1 + min(after, 3)   # A 里 key 前 1 条、后 3 条


def test_context_of_another_accounts_key_is_refused_by_both(indexed, capsys):
    key = _key_of(A, 2)
    code, _, err = _cli(capsys, "context", key, "--contact", FRIEND, "--account", B)
    mcp = mcp_server.get_message_context(FRIEND, msg_key=key, account=B)
    assert code != 0 and err.strip(), "CLI 以非零码 + stderr 拒绝"
    assert "error" in mcp and "messages" not in mcp, "MCP 以 error 信封拒绝"


def test_export_plan_ambiguous_contact_lists_the_same_candidates(world, capsys):  # noqa: F811
    """歧义不是错误：两个入口给出同一组候选，且都不动索引。"""
    code, out, err = _cli(capsys, "export", "--contact", "小王", "--account", A)
    cli_users = {c["username"] for c in json.loads(out)}
    mcp = mcp_server.export_full_history(contact="小王", account=A)
    assert code == 1 and "无法唯一解析" in err
    assert {c["username"] for c in mcp["need_confirm"]} == cli_users == {WANG1, WANG2}
    assert not store.DB_PATH.exists(), "消歧阶段不得建索引 / 起导出"


def test_export_plan_unknown_contact_is_an_error_in_both(world, capsys):  # noqa: F811
    code, _, err = _cli(capsys, "export", "--contact", "查无此人", "--account", A)
    mcp = mcp_server.export_full_history(contact="查无此人", account=A)
    assert code != 0 and "查无此人" in err
    assert "查无此人" in mcp["error"]
    assert "list_contacts" in mcp["error"] and "list_contacts" not in err, \
        "未命中后的下一步提示是入口专属的（MCP 指向 list_contacts，CLI 指向 contacts）"


def test_export_of_one_contact_writes_the_same_rows_via_cli_and_mcp(world, capsys, monkeypatch):  # noqa: F811
    """同一合成微信、同一联系人、全量导出：两个入口各写一个独立索引，内容必须逐键相同。"""
    code, out, _ = _cli(capsys, "export", "--contact", FRIEND, "--account", A, "--full")
    assert code == 0 and "完成" in out
    with store.open() as con:
        cli_keys = {r[0] for r in con.execute("SELECT msg_key FROM messages")}
    monkeypatch.setattr(store, "DB_PATH", world.home / "index-mcp.db")
    res = mcp_server.export_full_history(contact=FRIEND, account=A, full=True, wait=60)
    assert res.get("status") == "done", res
    with store.open() as con:
        mcp_keys = {r[0] for r in con.execute("SELECT msg_key FROM messages")}
    assert cli_keys == mcp_keys and len(cli_keys) == _count(A)
    assert all(k.startswith(f"{A}|") for k in cli_keys)


# ---------- WebUI（只读工作台）与 MCP 的同一用例 ----------

def _qs(**kw) -> dict:
    return {k: [str(v)] for k, v in kw.items()}


def test_webui_search_evidence_and_media_agree_with_mcp(indexed):
    from agent_wechat import webui
    mcp = mcp_server.search_messages("预算", contact=FRIEND, account=A, mode="keyword")
    ui = webui._route("/api/search", _qs(q="预算", chat=FRIEND, account=A, mode="keyword"))
    assert [h["msg_key"] for h in ui["hits"]] == [h["msg_key"] for h in mcp["hits"]]
    key = _key_of(A, 2)
    evidence = webui._route("/api/evidence", _qs(key=key, account=A))
    ctx = mcp_server.get_message_context(FRIEND, msg_key=key, account=A)
    assert [m["content"] for m in evidence["messages"]] == [m["content"] for m in ctx["messages"]]
    img = _key_of(A, 3)
    ui_media = webui._route("/api/media", _qs(key=img, chat=FRIEND, account=A))
    mcp_media = mcp_server.get_message_media(FRIEND, keys=img, account=A)
    assert [s["status"] for s in ui_media["states"]] == [s["status"] for s in mcp_media["messages"]]


# ---------- 多账号隔离：每个只读入口按账号取，不串 ----------

A_ONLY = ("收到，周五前给你", "预算先按去年的来")      # 只在 A 的聊天里出现
B_ONLY = ("蓝鲸",)                                       # 只在 B 的聊天里出现


def _every_read_tool(acct: str) -> dict[str, dict]:
    """对同一联系人、同一账号调用全部读工具；返回 {工具名: 响应}。"""
    return {
        "search_messages": mcp_server.search_messages("预算", contact=FRIEND, account=acct,
                                                      mode="keyword"),
        "search_history": mcp_server.search_history("预算", contact=FRIEND, account=acct),
        "search_history_all": mcp_server.search_history("预", account=acct),
        "semantic_search": mcp_server.semantic_search("预算", contact=FRIEND, account=acct),
        "get_recent_messages": mcp_server.get_recent_messages(FRIEND, account=acct),
        "get_message_context": mcp_server.get_message_context(
            FRIEND, msg_key=_key_of(acct, 1), account=acct, before=5, after=5),
        "list_contacts": mcp_server.list_contacts(account=acct),
        "get_message_media": mcp_server.get_message_media(
            FRIEND, keys=_key_of(acct, 3), account=acct),
    }


@pytest.mark.parametrize("acct,foreign", [(A, B_ONLY), (B, A_ONLY)])
def test_no_read_tool_leaks_the_other_accounts_messages(indexed, acct, foreign):
    for name, res in _every_read_tool(acct).items():
        text = json.dumps(res, ensure_ascii=False)
        for token in foreign:
            assert token not in text, f"{name}（account={acct}）泄漏了另一账号的内容：{token}"


def test_every_read_tool_actually_returns_data_for_its_own_account(indexed):
    """上一条的「不含对方内容」若因工具全返回空而恒真就没意义：这里要求关键工具真有本账号的内容。"""
    a, b = _every_read_tool(A), _every_read_tool(B)
    assert "预算先按去年的来" in json.dumps(a["search_history"], ensure_ascii=False)
    assert "预算先按去年的来" in json.dumps(a["get_recent_messages"], ensure_ascii=False)
    assert "蓝鲸" in json.dumps(b["get_recent_messages"], ensure_ascii=False)
    assert "蓝鲸" in json.dumps(b["get_message_context"], ensure_ascii=False)
    assert "小王" in json.dumps(a["list_contacts"], ensure_ascii=False)
    assert "小王" not in json.dumps(b["list_contacts"], ensure_ascii=False)


# ---------- MCP 最终响应契约（经 `server.call_tool`，即 agent 真正收到的那一份） ----------

def _final(name: str, **args):
    import asyncio
    res = asyncio.run(mcp_server.server.call_tool(name, args))
    assert getattr(res, "structuredContent", None) is None, f"{name}：只发文本块，不带 structuredContent"
    assert len(res.content) == 1 and res.content[0].type == "text", f"{name}：恰好一个文本块"
    text = res.content[0].text
    return text, json.loads(text)


_READ_CALLS = [
    ("get_account_status", {}),
    ("list_contacts", {"query": "张"}),
    ("get_recent_messages", {"contact": FRIEND}),
    ("search_history", {"query": "预算", "contact": FRIEND}),
    ("search_messages", {"query": "预算", "contact": FRIEND, "mode": "keyword"}),
    ("semantic_search", {"query": "预算", "contact": FRIEND}),
    ("get_task_status", {}),
]


@pytest.mark.parametrize("name,args", _READ_CALLS, ids=[c[0] for c in _READ_CALLS])
def test_final_response_is_compact_json_within_budget(indexed, name, args):
    text, payload = _final(name, account=A, **args) if name != "get_task_status" else _final(name)
    assert json.dumps(payload, ensure_ascii=False, separators=(",", ":")) == text, \
        f"{name}：最终文本必须是紧凑 JSON（不带缩进与多余空白）"
    assert len(text) <= mcp_budget.OUTPUT_CHAR_BUDGET
    if name != "get_account_status":                  # 唯独它按文档给出数据目录（排障用）
        assert str(indexed.root) not in text and str(indexed.home) not in text, \
            f"{name}：响应里不得出现本机绝对路径"


def test_every_error_is_the_same_two_key_envelope(indexed):
    cases = [("search_messages", {"query": "预算", "limit": "x"}),                       # 参数校验
             ("search_messages", {"query": "预算", "contact": "查无此人", "account": A}),   # 未命中
             ("get_message_context", {"contact": FRIEND, "msg_key": "no-such-key", "account": A}),
             ("search_history", {"query": "预算", "account": "wxid_does_not_exist_0000"})]       # 账号不存在
    for name, args in cases:
        _, payload = _final(name, **args)
        assert set(payload) <= {"error", "hint"} and isinstance(payload.get("error"), str) \
            and payload["error"], (name, payload)


def test_a_key_handed_out_by_search_is_accepted_back_by_context_and_media(indexed):
    """最终响应里给出的是**短键**；agent 原样回传必须能取到同一条消息（契约的两端）。"""
    _, found = _final("search_messages", query="预算先按去年", contact=FRIEND, account=A,
                      mode="keyword")
    short = found["hits"][0]["msg_key"]
    assert messages_mod.split_short_key(short) is not None, short
    _, ctx = _final("get_message_context", contact=FRIEND, msg_key=short, account=A, before=1,
                    after=1)
    target = next(m for m in ctx["messages"] if m.get("target"))
    assert target["content"] == "预算先按去年的来"
    assert [m["content"] for m in ctx["messages"]][0] == "你好，下周的项目预算怎么安排"
    _, rec = _final("get_recent_messages", contact=FRIEND, account=A)
    image = next(m for day in rec["messages"] for m in day["messages"] if m.get("type") == "image")
    _, media_res = _final("get_message_media", contact=FRIEND, keys=image["msg_key"], account=A)
    assert [s["status"] for s in media_res["messages"]] == ["exportable"]
