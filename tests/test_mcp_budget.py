"""mcp_budget 深 module 直测：估算、统一度量、权重裁剪与形态助手。全部合成数据。"""
from __future__ import annotations

import itertools
import json

from agent_wechat import mcp_budget, messages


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
    # 已有提示排在其后，不破坏统一前缀
    assert mcp_budget.truncation_hint("动作", existing="旧提示") == "结果过大，已截断：动作；旧提示"


def test_for_agent_shortens_keys_and_compact_text_roundtrips():
    out = mcp_budget.compact_text(json.dumps(
        {"hits": [{"msg_key": "acct|deadbeefcafe|message_0.db|1|1700000000"}]}, ensure_ascii=False))
    assert out == '{"hits":[{"msg_key":"deadbeef:1:1700000000"}]}'


def test_when_formats_local_time_and_returns_empty_on_overflow():
    import time
    assert mcp_budget.when(1700000000) == time.strftime("%Y-%m-%d %H:%M", time.localtime(1700000000))
    assert mcp_budget.when(2 ** 62) == ""


def test_slim_message_drops_derivable_fields_and_folds_self():
    ts = 1700000000
    out = mcp_budget.slim_message({
        "msg_key": "acct|md5|message_0.db|1|1700000000", "time": ts, "type": "text",
        "sender": "alice", "is_self": False, "content": "hi", "untrusted": True, "extra": None,
    }, drop_text_key=True)
    assert out == {"when": mcp_budget.when(ts), "sender": "alice", "content": "hi"}
    mine = mcp_budget.slim_message({"time": ts, "type": "image", "sender": "Me",
                                    "is_self": True, "content": "[image]"})
    assert mine["sender"] == "我" and "is_self" not in mine
    # 对方昵称恰好叫「我」时补 is_self: False
    other = mcp_budget.slim_message({"time": ts, "type": "text", "sender": "我",
                                     "is_self": False, "content": "x"})
    assert other["is_self"] is False


def test_slim_hit_drops_fields_and_folds_self():
    hit = {"msg_key": "acct|md5|message_0.db|1|1700000000", "ts": 1700000000,
           "sender": "alice", "is_self": False, "snippet": "片段", "chat_id": "c",
           "sources": ["keyword"], "ranks": {"keyword": 1}, "distance": None,
           "snippet_extra": "keep"}
    out = mcp_budget.slim_hit(hit, "sender", {"sources", "ranks", "chat_id", "sender_id"})
    assert out == {"msg_key": "acct|md5|message_0.db|1|1700000000",
                   "when": mcp_budget.when(1700000000), "sender": "alice",
                   "snippet": "片段", "snippet_extra": "keep"}
    mine = mcp_budget.slim_hit({"ts": 1700000000, "sender": "x", "is_self": True}, "sender", set())
    assert mine["sender"] == "我" and "is_self" not in mine


def test_slim_contact_drops_empty_duplicate_and_direct_kind():
    row = {"username": "u_1", "display": "老李", "nick_name": "老李",
           "kind": "direct", "remark": "", "alias": None}
    assert mcp_budget.slim_contact(row) == {"username": "u_1", "display": "老李"}
    group = {"username": "1@chatroom", "display": "项目群", "kind": "group", "remark": "项目群"}
    assert mcp_budget.slim_contact(group) == {
        "username": "1@chatroom", "display": "项目群", "kind": "group", "remark": "项目群"}


def test_group_days_splits_by_date_and_keeps_timeless_message():
    grouped = mcp_budget.group_days([
        {"when": "2025-01-02 03:04", "content": "a"},
        {"when": "2025-01-02 03:05", "content": "b"},
        {"when": "2025-01-01 23:59", "content": "c"},
        {"content": "no-when"},
    ])
    assert grouped == [
        {"date": "2025-01-02", "messages": [
            {"when": "03:04", "content": "a"}, {"when": "03:05", "content": "b"}]},
        {"date": "2025-01-01", "messages": [{"when": "23:59", "content": "c"},
                                            {"content": "no-when"}]},
    ]


def test_fold_self_writes_me_and_marks_name_collision():
    out: dict = {}
    mcp_budget.fold_self(out, {"is_self": True}, "sender")
    assert out == {"sender": "我"}
    out2 = {"sender": "我"}
    mcp_budget.fold_self(out2, {"sender": "我", "is_self": False}, "sender")
    assert out2["is_self"] is False


def test_fit_axes_single_axis_binary_search():
    def render(counts: tuple[int, ...]) -> dict:
        return {"items": ["x" * 10] * counts[0]}

    got = mcp_budget.fit_axes((mcp_budget.Axis(5, 1, 1),), render,
                              token_budget=18, char_budget=100)
    assert 1 <= got[0] < 5
    assert _fits_serialized(render(got), 18, 100)
    assert not _fits_serialized(render((got[0] + 1,)), 18, 100)


def _for_agent_reference(obj):
    """`for_agent` 的朴素参考实现（逐个值递归、直接调 `messages.short_key`，没有缓存和标量快路径）。"""
    if isinstance(obj, list):
        return [_for_agent_reference(x) for x in obj]
    if not isinstance(obj, dict):
        return obj
    is_msg = isinstance(obj.get("msg_key"), str)
    out = {}
    for k, v in obj.items():
        if k in ("msg_key", "ref_msg_key") and isinstance(v, str):
            out[k] = messages.short_key(v)
            continue
        out[k] = _for_agent_reference(v)
        if (is_msg and k in ("time", "ts") and isinstance(v, int) and not isinstance(v, bool)
                and v > 0 and "when" not in obj and (w := mcp_budget.when(v))):
            out["when"] = w
    return out


def test_for_agent_fast_path_and_short_key_cache_match_the_naive_reference():
    """05-C：标量不下钻 + 短键缓存只是提速，输出与朴素实现逐字相同（含畸形键、4 段旧键、短键、元组、布尔、None）。"""
    full = messages.row_key("wxid_a", "ab" * 16, "message_0.db", 7, 1_700_000_000)
    payloads = [
        {"msg_key": full, "ts": 1_700_000_000, "x": [1, None, True, "s", (1, 2), {"msg_key": full, "ref_msg_key": full}]},
        [{"msg_key": "wxid_a|" + "cd" * 16 + "|message_0.db|3"}, {"msg_key": "not a key"}, {"msg_key": 5}],
        {"hits": [{"msg_key": full, "time": 0}, {"msg_key": full, "time": True}, {"ts": 5, "when": "x"}]},
        "scalar", 3, None, [],
    ]
    for _ in range(2):                                    # 第二轮走缓存命中
        for p in payloads:
            assert mcp_budget.for_agent(p) == _for_agent_reference(p)
    assert mcp_budget.short_key(full) == messages.short_key(full)
