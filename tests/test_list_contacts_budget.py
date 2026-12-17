"""MCP list_contacts 的篇幅预算与翻页：limit 不设上界，但结果要装进单个工具结果——超出时截断、
标 truncated，并给 next_offset 续取（与其它点读工具同一口径）。全部用合成联系人。"""
import asyncio
import json

from agent_wechat import mcp_budget, mcp_server, usecases

N = 3000


class _Reader:
    def contacts(self, query=None, limit=200):
        rows = [{"username": f"user_{i:05d}", "display": f"联系人{i}", "remark": None,
                 "nick_name": f"nick{i}", "alias": None, "kind": "direct"} for i in range(N)]
        return rows if limit is None else rows[:limit]


def _fake(monkeypatch):
    monkeypatch.setattr(usecases, "ChatContext",
                        lambda acct=None: type("C", (), {"reader": _Reader()})())


def _call(**args) -> tuple[dict, str]:
    r = asyncio.run(mcp_server.server.call_tool("list_contacts", args))
    return json.loads(r.content[0].text), r.content[0].text


def test_huge_limit_is_cut_to_the_budget_and_pages_on(monkeypatch):
    _fake(monkeypatch)
    res, text = _call(limit=N)
    assert len(text) <= mcp_budget.OUTPUT_CHAR_BUDGET + 200
    got = res["contacts"]
    assert res["truncated"] is True and 0 < len(got) < N
    assert res["next_offset"] == len(got) and "query" in res["hint"]
    nxt, _ = _call(limit=N, offset=res["next_offset"])
    assert nxt["contacts"][0]["username"] == f"user_{len(got):05d}", "续取不重不漏"


def test_small_page_is_not_truncated_but_says_where_to_continue(monkeypatch):
    _fake(monkeypatch)
    res, _ = _call(limit=5, offset=10)
    assert [c["username"] for c in res["contacts"]] == [f"user_{i:05d}" for i in range(10, 15)]
    assert res["truncated"] is False and res["next_offset"] == 15 and "hint" not in res


def test_last_page_has_no_next_offset(monkeypatch):
    _fake(monkeypatch)
    res, _ = _call(limit=50, offset=N - 3)
    assert len(res["contacts"]) == 3 and res["truncated"] is False and "next_offset" not in res


def test_usecase_offset_for_cli(monkeypatch):
    _fake(monkeypatch)
    assert [c["username"] for c in usecases.contacts(limit=2, offset=4)] == ["user_00004",
                                                                             "user_00005"]
    assert usecases.contacts(limit=2, offset=-3)[0]["username"] == "user_00000"
