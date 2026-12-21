"""get_recent_messages 的体积预算（Phase 05 遗留缺陷，承接 ADR-0005）：

① 同一秒的消息过去整块放行（`whole_second`），同秒超预算时没有 `next_cursor` 可续——与 search_history /
   get_message_context 的复合游标契约不一致；
② `fit_budget` 漏算按天分组的外壳：每天 1 条短消息、limit=500 时真实序列化 41,583 字符 / 20,660 估 token，
   超过自己 40,000 / 18,000 的预算。

现在整份响应（含按天分组的外壳、next_* / hint / content_range）按最终序列化判定。全部合成数据。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from agent_wechat import mcp_budget, mcp_server, usecases
from helpers import flat_days
from test_msg_key_v10 import ACCT, T0, wx  # noqa: F401  （夹具）

BIG = "字" * 1190
DAY = 86400


def _raw(args: dict) -> tuple[str, dict]:
    r = asyncio.run(mcp_server.server.call_tool(
        "get_recent_messages", {"contact": "张三", **args, "account": ACCT}))
    text = r.content[0].text
    return text, json.loads(text)


def _in_budget(text: str) -> bool:
    return (len(text) <= mcp_budget.OUTPUT_CHAR_BUDGET
            and mcp_budget.est_tokens(text) <= mcp_budget.OUTPUT_TOKEN_BUDGET)


def _walk(args: dict, max_pages: int = 3000) -> list[dict]:
    """跟着 next_cursor（优先）/ next_before_ts 一路往前翻完；每页都断言最终序列化在预算内。"""
    pages, nxt = [], {}
    for _ in range(max_pages):
        text, res = _raw({**args, **nxt})
        assert "error" not in res, res
        assert _in_budget(text), (len(text), mcp_budget.est_tokens(text))
        pages.append(res)
        if "next_cursor" in res:
            assert res["truncated"] is True
            nxt = {"cursor": res["next_cursor"]}
        elif "next_before_ts" in res:
            nxt = {"before_ts": res["next_before_ts"]}
        else:
            return pages
    pytest.fail(f"{max_pages} 页还没翻完")


def _oldest_first(pages: list[dict]) -> list[str]:
    """各页（新→旧）倒过来、页内本来就是时间正序 → 整体时间正序的正文列表（跨页同一条的分段先拼回）。"""
    out: list[str] = []
    for p in reversed(pages):
        out += [m["content"] for m in flat_days(p["messages"])]
    return out


def test_one_short_message_per_day_limit_500_is_within_budget_and_pages_exactly(wx):
    """复现 ②：每天一组的外壳 `{"date":…,"messages":[…]}` 此前不入账，500 条的响应超自己的预算。"""
    wx([(i, T0 - 600 * DAY + i * DAY, f"d{i:03d}字字字字字字字字") for i in range(1, 501)])
    text, res = _raw({"limit": 500})
    assert _in_budget(text), (len(text), mcp_budget.est_tokens(text))
    assert res["truncated"] is True and "next_before_ts" in res and "next_cursor" not in res
    pages = _walk({"limit": 500})
    assert _oldest_first(pages) == [f"d{i:03d}字字字字字字字字" for i in range(1, 501)]


def test_same_second_over_budget_pages_by_cursor_without_loss_or_repeat(wx):
    """复现 ①：同一秒 50 条 × 约 1200 汉字，limit=5，过去整秒（约 6 万字符）一次给出。"""
    wx([(1, T0 - 60, "更早")] + [(i, T0, f"{i:02d}{BIG}") for i in range(2, 52)])
    text, first = _raw({"limit": 5})
    assert _in_budget(text)
    assert first["over_budget"] is True and first["truncated"] is True
    assert "next_cursor" in first and "next_before_ts" not in first
    assert "cursor" in first["hint"] and "before_ts" in first["hint"]
    pages = _walk({"limit": 5})
    assert len(pages) > 3
    seen = _oldest_first(pages)
    assert seen[0] == "更早" and [s[:2] for s in seen[1:]] == [f"{i:02d}" for i in range(2, 52)]
    assert all(s == f"{i:02d}{BIG}" for i, s in zip(range(2, 52), seen[1:]))


def test_cursor_wins_over_before_ts(wx):
    wx([(1, T0 - 60, "更早")] + [(i, T0, f"{i:02d}{BIG}") for i in range(2, 22)])
    _, first = _raw({})
    cur = first["next_cursor"]
    # 沿用首页的 before_ts 也无妨：游标已含位置
    _, a = _raw({"cursor": cur})
    _, b = _raw({"cursor": cur, "before_ts": T0 - 30})
    assert a == b


def test_before_ts_flow_is_unchanged_when_the_second_fits(wx):
    """同秒不超预算：仍只给 next_before_ts，没有 next_cursor / over_budget。"""
    wx([(1, T0 - 60, "更早"), (2, T0, "同秒甲"), (3, T0, "同秒乙"), (4, T0 + 1, "最新")])
    _, res = _raw({"limit": 2})
    assert "next_cursor" not in res and "over_budget" not in res
    assert [m["content"] for m in flat_days(res["messages"])] == ["同秒甲", "同秒乙", "最新"]
    assert res["next_before_ts"] == T0 and res["truncated"] is False


def test_a_single_huge_message_is_split_by_content_range_and_reassembles(wx):
    long = "".join(chr(0x4E00 + i % 5000) for i in range(70_000))
    wx([(1, T0 - 60, "更早"), (2, T0, long)])
    pages = _walk({"limit": 3})
    segs = [(m["content_range"], m["content"]) for p in pages for m in flat_days(p["messages"])
            if "content_range" in m]
    assert len(segs) >= 2
    pos, text = 0, ""
    for (lo, hi, total), seg in segs:
        assert lo == pos and hi - lo == len(seg) and total == len(long)
        pos, text = hi, text + seg
    assert pos == len(long) and text == long
    assert "更早" in _oldest_first(pages)


def test_invalid_cursor_is_a_parameter_error(wx):
    wx([(1, T0, "甲")])
    _, res = _raw({"cursor": "not-a-cursor"})
    assert "cursor 无效" in res["error"]


def test_cursor_is_only_for_the_paging_entry(wx):
    """CLI 走的是不带 whole_second 的用例：cursor 只给 MCP。"""
    wx([(1, T0, "甲")])
    from agent_wechat import errors
    with pytest.raises(errors.SearchInputError):
        usecases.recent_messages("张三", account=ACCT, cursor="h1.x")


def test_envelope_overhead_of_day_groups_is_charged(wx, monkeypatch):
    """预算很小时每一页也不超（按天分组外壳、next_before_ts、hint 全在账里），且翻得完。"""
    wx([(i, T0 - 100 * DAY + i * DAY, f"d{i:03d}") for i in range(1, 61)])
    monkeypatch.setattr(mcp_budget, "OUTPUT_CHAR_BUDGET", 900)
    pages = _walk({"limit": 60})
    assert len(pages) > 3
    assert _oldest_first(pages) == [f"d{i:03d}" for i in range(1, 61)]


@pytest.mark.parametrize("seed", range(6))
def test_random_same_second_clusters_page_without_loss_repeat_or_reorder(wx, monkeypatch, seed):
    """随机同秒聚集 + 随机长度 + 随机预算 / limit：跟着游标逐页翻完，拼回的序列与基准逐条一致，
    每页最终序列化都在预算内。"""
    import random
    rnd = random.Random(seed)
    rows, lid, ts, expect = [], 0, T0 - 40 * DAY, []
    for _ in range(rnd.randint(6, 14)):
        ts += rnd.choice((1, 60, DAY))
        for _ in range(rnd.choice((1, 1, 2, 5, 12))):
            lid += 1
            body = f"{lid:03d}" + "字" * rnd.choice((0, 5, 80, 400))
            rows.append((lid, ts, body))
            expect.append(body)
    wx(rows)
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", rnd.choice((700, 1500, 3000)))
    pages = _walk({"limit": rnd.choice((1, 3, 7, 50))})
    out: list[str] = []                               # 新 → 旧；分段只发生在页内最新一条，后段在后一页
    for p in pages:
        for m in reversed(flat_days(p["messages"])):
            if "content_range" in m and m["content_range"][0] > 0:
                out[-1] += m["content"]
            else:
                out.append(m["content"])
    assert out == expect[::-1]
