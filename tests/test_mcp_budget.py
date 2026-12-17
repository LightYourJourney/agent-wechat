"""mcp_budget 深 module 直测：估算、统一度量、权重裁剪与形态助手。全部合成数据。"""
from __future__ import annotations

import itertools
import json

from agent_wechat import mcp_budget


def _fits_serialized(payload: dict, token_budget: int, char_budget: int) -> bool:
    text = json.dumps(mcp_budget.for_agent(payload), ensure_ascii=False, separators=(",", ":"))
    return mcp_budget.est_tokens(text) <= token_budget and len(text) <= char_budget


def test_est_tokens_is_additive_and_monotone():
    text = "中文 abc 1234567890 😀"
    assert mcp_budget.est_tokens(text) == -(-sum(
        mcp_budget.token_centi(part) for part in ("中文 ", "abc ", "1234567890 ", "😀")) // 100)
    assert mcp_budget.est_tokens("长" * 100) >= mcp_budget.est_tokens("长" * 10)


def test_fit_budget_keeps_newest_prefix_and_at_least_one():
    items = [{"content": "长" * 200} for _ in range(10)]
    assert mcp_budget.fit_budget(items, newest_first=True, token_budget=1, char_budget=1) == 1
    keep = mcp_budget.fit_budget(items, newest_first=True, token_budget=10_000, char_budget=10_000)
    assert keep == 10
    # 单条超预算也至少留 1 条
    assert mcp_budget.fit_budget([items[0]], newest_first=False,
                                 token_budget=0, char_budget=0) == 1


def test_whole_second_extends_boundary_second():
    ts = [100, 100, 99, 99, 99, 98]
    assert mcp_budget.whole_second(ts, 1) == 2
    assert mcp_budget.whole_second(ts, 3) == 5
    assert mcp_budget.whole_second(ts, 6) == 6
    assert mcp_budget.whole_second(ts, 0) == 0


def test_fit_axes_two_axes_matches_bruteforce_optimum():
    """两轴（权重 3 / 1）按最终序列化精确判定：与穷举最优逐一一致。"""
    sizes = (7, 6)
    weights = (3, 1)
    mins = (1, 0)

    def render(counts: tuple[int, ...]) -> dict:
        a, b = counts
        return {"a": ["a" * 40] * a, "b": ["b" * 12] * b,
                "omitted_a": list(range(a, sizes[0])), "omitted_b": list(range(b, sizes[1]))}

    for token_budget, char_budget in ((800, 3000), (500, 2000), (300, 1200), (150, 700)):
        got = mcp_budget.fit_axes(
            (mcp_budget.Axis(sizes[0], weights[0], mins[0]),
             mcp_budget.Axis(sizes[1], weights[1], mins[1])),
            render, token_budget=token_budget, char_budget=char_budget)
        feasible = [c for c in itertools.product(range(mins[0], sizes[0] + 1),
                                                range(mins[1], sizes[1] + 1))
                    if _fits_serialized(render(c), token_budget, char_budget)]
        assert feasible, "测试参数应至少允许最小保留"
        want = max(feasible, key=lambda c: (sum(w * v for w, v in zip(weights, c)),) + c)
        assert got == want, (token_budget, char_budget, got, want)


def test_fit_axes_three_axes_matches_bruteforce_optimum():
    """三轴（权重 3 / 2 / 1）：枚举最后一轴二分近似 + 剪枝仍与穷举最优一致。"""
    sizes = (5, 4, 6)
    weights = (3, 2, 1)
    mins = (1, 0, 0)

    def render(counts: tuple[int, ...]) -> dict:
        p, e, u = counts
        return {"parts": ["p" * 30] * p, "extras": ["e" * 16] * e, "unanswered": [f"u{i}" for i in range(u)],
                "truncated": (p, e, u) != sizes,
                "omitted_keys": [f"k{i}" for i in range(p, sizes[0])],
                "omitted_extra_keys": [f"x{i}" for i in range(e, sizes[1])],
                "omitted_unanswered": sizes[2] - u}

    for token_budget, char_budget in ((1500, 5000), (800, 3000), (500, 2000), (300, 1200), (180, 900)):
        got = mcp_budget.fit_axes(
            (mcp_budget.Axis(sizes[0], weights[0], mins[0]),
             mcp_budget.Axis(sizes[1], weights[1], mins[1]),
             mcp_budget.Axis(sizes[2], weights[2], mins[2])),
            render, token_budget=token_budget, char_budget=char_budget)
        feasible = [c for c in itertools.product(
            range(mins[0], sizes[0] + 1), range(mins[1], sizes[1] + 1),
            range(mins[2], sizes[2] + 1))
            if _fits_serialized(render(c), token_budget, char_budget)]
        assert feasible
        want = max(feasible, key=lambda c: (sum(w * v for w, v in zip(weights, c)),) + c)
        assert got == want, (token_budget, char_budget, got, want)


def test_fit_axes_tie_break_prefers_earlier_axis_and_min_keep():
    def render(counts: tuple[int, ...]) -> dict:
        return {"a": ["x" * 10] * counts[0], "b": ["x" * 10] * counts[1]}

    # 两轴单条成本相同、权重相同：预算只容得下 1 条时优先主轴（轴 0）
    got = mcp_budget.fit_axes((mcp_budget.Axis(2, 1, 0), mcp_budget.Axis(2, 1, 0)),
                              render, token_budget=14, char_budget=100)
    assert got == (1, 0)
    # 预算连最小保留都放不下：仍返回各轴 min_keep（主轴保底 1，其余 0）
    got = mcp_budget.fit_axes((mcp_budget.Axis(2, 3, 1), mcp_budget.Axis(2, 1)),
                              render, token_budget=0, char_budget=0)
    assert got == (1, 0)


def test_truncation_hint_uses_one_prefix():
    assert mcp_budget.truncation_hint("传 next_offset 续取") == "结果过大，已截断：传 next_offset 续取"


def test_for_agent_shortens_keys_and_compact_text_roundtrips():
    out = mcp_budget.compact_text(json.dumps(
        {"hits": [{"msg_key": "acct|deadbeefcafe|message_0.db|1|1700000000"}]}, ensure_ascii=False))
    assert out == '{"hits":[{"msg_key":"deadbeef:1:1700000000"}]}'
