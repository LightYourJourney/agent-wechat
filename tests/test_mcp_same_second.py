"""04-B（ADR-0005）：同一秒 / 同一分钟 / 单条消息超出体积预算时的复合游标分页。

复现：同一秒 50 条、每条约 1200 个汉字，`search_history(limit=1)` 与 `get_message_context(at=该分钟)` 过去
各返回全部 50 条（约 6.6 万字符，超过 18000 token / 4 万字符预算）。现在：每页最终序列化都在预算内；
`over_budget` + `next_cursor` 续取；不重不漏不改序；单条超长消息按码点分段，拼回逐字相同；
旧的 `before_ts` 翻页在不超预算时逐字节不变。全部合成数据。
"""
from __future__ import annotations

import asyncio
import base64
import json
import random
import string
import zlib

import pytest

from agent_wechat import errors, mcp_budget, messages, retrieval, store, usecases
from agent_wechat import mcp_server
from helpers import mk_row
from test_msg_key_v10 import ACCT, FRIEND, T0, md5, wx  # noqa: F401  （夹具）

BASE = T0 - T0 % 60 + 3600 * 5               # 某一分钟的整点起始
AT = mcp_budget.when(BASE)
BIG = "字" * 1190                            # 约 1200 汉字一条（加上编号前缀）


def _raw(name: str, args: dict) -> tuple[str, dict]:
    r = asyncio.run(mcp_server.server.call_tool(name, {**args, "account": ACCT}))
    text = r.content[0].text
    return text, json.loads(text)


def _call(name: str, args: dict) -> dict:
    return _raw(name, args)[1]


def _index(rows):
    with store.open() as c:
        store.upsert_batch(c, rows)
        c.commit()


def _row(lid: int, ts: int, text: str):
    return mk_row(ACCT, FRIEND, lid, text, ts=ts, sender_id=FRIEND, sender_name="张三")


def _short(row) -> str:
    return messages.short_key(row["msg_key"])


def _in_budget(text: str) -> bool:
    return (len(text) <= mcp_budget.OUTPUT_CHAR_BUDGET
            and mcp_budget.est_tokens(text) <= mcp_budget.OUTPUT_TOKEN_BUDGET)


# ---------------------------------------------------------------------------
# 辅助：一路翻完，并把按 content_range 切段的消息拼回原文
# ---------------------------------------------------------------------------

def _walk(name: str, args: dict, items_key: str = "hits", max_pages: int = 2000):
    """跟着 next_cursor / next_before_ts 翻完；每页都断言在预算内。返回各页结果。"""
    pages, nxt = [], {}
    for _ in range(max_pages):
        text, res = _raw(name, {**args, **nxt})
        assert "error" not in res, res
        assert _in_budget(text), (len(text), mcp_budget.est_tokens(text))
        pages.append(res)
        if "next_cursor" in res:
            assert res["truncated"] is True and "over_budget" in res or res["truncated"] is True
            nxt = {"cursor": res["next_cursor"]}
        elif name == "search_history" and "next_before_ts" in res:
            nxt = {"before_ts": res["next_before_ts"]}
        else:
            return pages
    pytest.fail(f"{max_pages} 页还没翻完")


def _assemble(pages, items_key="hits", only_target=False):
    """→ [(msg_key, 拼回的正文)]（按首次出现的顺序）；段必须首尾相接，且段与段之间不重叠。"""
    order: list[str] = []
    parts: dict[str, list[tuple[int, int, int, str]]] = {}
    for p in pages:
        for m in p[items_key]:
            if only_target and not m.get("target"):
                continue
            key = m["msg_key"]
            rng = m.get("content_range")
            seg = (rng[0], rng[1], rng[2], m["content"]) if rng else (0, len(m["content"]), len(m["content"]),
                                                                       m["content"])
            if key not in parts:
                order.append(key)
            parts.setdefault(key, []).append(seg)
    out = []
    for key in order:
        pos, text = 0, ""
        for lo, hi, total, seg in parts[key]:
            assert lo == pos, (key, lo, pos)
            assert hi - lo == len(seg)
            pos, text = hi, text + seg
        assert pos == parts[key][-1][2], (key, pos)
        out.append((key, text))
    return out


# ---------------------------------------------------------------------------
# 1. 复现：同一秒 50 条 × 约 1200 汉字
# ---------------------------------------------------------------------------

@pytest.fixture()
def dense(wx):
    """同一秒 50 条（BASE+10），前一分钟末尾 1 条、后一分钟开头 1 条，都含检索词「同秒大量」。"""
    wx([(1, T0, "x")])
    rows = [_row(100 + i, BASE + 10, f"同秒大量{i:02d}{BIG}") for i in range(50)]
    rows += [_row(1, BASE - 5, "同秒大量前一分钟"), _row(2, BASE + 70, "同秒大量后一分钟")]
    _index(rows)
    return rows


def test_search_history_limit_1_same_second_is_within_budget_and_pages_exactly(dense):
    # 最新一秒是后一分钟那条小消息；从那 50 条所在的秒起查（before_ts 不含上界）
    text, res = _raw("search_history", {"query": "同秒大量", "limit": 1, "before_ts": BASE + 11})
    assert _in_budget(text), len(text)              # 修前：约 6.6 万字符
    assert res["truncated"] is True and res["over_budget"] is True
    assert "next_cursor" in res and "next_before_ts" not in res
    assert "cursor" in res["hint"] and res["hint"].startswith("结果过大，已截断：")
    assert 1 <= len(res["hits"]) < 50

    pages = _walk("search_history", {"query": "同秒大量", "limit": 1})
    got = _assemble(pages)
    want = sorted(dense, key=lambda r: (r["ts"], r["local_id"], r["msg_key"]), reverse=True)
    assert [k for k, _ in got] == [_short(r) for r in want]            # 不重、不漏、同序（新→旧）
    assert [t for _, t in got] == [r["content"] for r in want]
    assert pages[-1]["truncated"] is False and "next_cursor" not in pages[-1]
    assert all(set(p) & {"next_cursor", "next_before_ts"} for p in pages[:-1])


def test_get_message_context_at_dense_minute_is_within_budget_and_pages_exactly(dense):
    args = {"contact": "张三", "at": AT, "before": 1, "after": 1}
    text, res = _raw("get_message_context", args)
    assert _in_budget(text), len(text)              # 修前：约 6.6 万字符、全部 50 条
    assert res["truncated"] is True and res["over_budget"] is True and "next_cursor" in res
    targets = [m for m in res["messages"] if m.get("target")]
    assert 1 <= len(targets) < 50
    assert all(m["msg_key"] for m in targets)        # 目标定位不丢
    assert res["messages"][0]["content"] == "同秒大量前一分钟"        # 第一页带 before 邻居

    pages = _walk("get_message_context", args, "messages")
    got = _assemble(pages, "messages", only_target=True)
    anchors = sorted((r for r in dense if r["ts"] == BASE + 10), key=lambda r: (r["ts"], r["local_id"], r["msg_key"]))
    assert [k for k, _ in got] == [_short(r) for r in anchors]
    assert [t for _, t in got] == [r["content"] for r in anchors]
    # 邻居：before 只在第一页、after 只在最后一页；中间页只有目标
    assert [m["content"] for m in pages[-1]["messages"] if not m.get("target")] in (["同秒大量后一分钟"], [])
    for p in pages[1:]:
        assert all(m.get("target") or m["content"] == "同秒大量后一分钟" for m in p["messages"])


def test_target_with_neighbours_keeps_the_target_when_neighbours_are_huge(wx, monkeypatch):
    """msg_key 路径：邻居再大也只舍邻居，目标不丢（沿用旧契约）。"""
    wx([(1, T0, "x")])
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 4000)
    rows = [_row(i, BASE + i, ("目标" if i == 6 else f"邻{i}") + BIG) for i in range(1, 12)]
    _index(rows)
    key = rows[5]["msg_key"]
    text, res = _raw("get_message_context", {"contact": "张三", "msg_key": key, "before": 5, "after": 5})
    assert _in_budget(text)
    targets = [m for m in res["messages"] if m.get("target")]
    assert len(targets) == 1 and targets[0]["content"].startswith("目标")
    assert res["truncated"] is True and "缩小 before/after" in res["hint"] and "over_budget" not in res


# ---------------------------------------------------------------------------
# 2. 单条超长消息：分段续读，拼回逐字相同
# ---------------------------------------------------------------------------

def _giant(n: int) -> str:
    rng = random.Random(7)
    pool = "中文消息😀🎉\"\\\n\t字abc0123 ,"
    return "".join(rng.choice(pool) for _ in range(n))


def test_single_giant_message_is_segmented_in_search_history(wx):
    wx([(1, T0, "x")])
    body = "巨长消息" + _giant(70_000)
    _index([_row(5, BASE + 3, body), _row(6, BASE + 1, "巨长消息较早")])
    pages = _walk("search_history", {"query": "巨长消息"})
    first = pages[0]
    assert first["over_budget"] is True and first["hits"][0]["content_range"][0] == 0
    assert first["hits"][0]["content_range"][2] == len(body)
    assert len(pages) >= 3
    got = _assemble(pages)
    assert got[0][1] == body and got[1][1] == "巨长消息较早"            # 逐字相同、顺序不变
    assert pages[-1]["truncated"] is False and "next_cursor" not in pages[-1]


@pytest.mark.parametrize("mode", ["msg_key", "at"])
def test_single_giant_message_is_segmented_in_context(wx, mode):
    wx([(1, T0, "x")])
    body = "目标开头" + _giant(60_000)
    rows = [_row(5, BASE + 3, body), _row(6, BASE - 30, "前文"), _row(7, BASE + 90, "后文")]
    _index(rows)
    args = ({"msg_key": rows[0]["msg_key"]} if mode == "msg_key" else {"at": AT})
    args |= {"contact": "张三", "before": 1, "after": 1}
    pages = _walk("get_message_context", args, "messages")
    assert pages[0]["over_budget"] is True
    got = _assemble(pages, "messages", only_target=True)
    assert [t for _, t in got] == [body]
    # 前文只在第一页，后文只在目标取尽的最后一页（有预算余量时）
    texts = [[m["content"] for m in p["messages"] if not m.get("target")] for p in pages]
    assert all(not t for t in texts[1:-1])
    assert "前文" not in sum(texts[1:], [])


# ---------------------------------------------------------------------------
# 3. 兼容：不超预算时 before_ts 翻页逐字节不变；超预算先退到秒边界
# ---------------------------------------------------------------------------

def test_small_same_second_group_is_still_returned_whole_with_before_ts(wx):
    """limit 切在同一秒中间、整秒放得下：照旧整秒给全，无 next_cursor / over_budget。"""
    wx([(1, T0, "x")])
    _index([_row(i, BASE + 10, f"小同秒{i}") for i in range(1, 7)] + [_row(9, BASE + 1, "小同秒更早")])
    res = _call("search_history", {"query": "小同秒", "limit": 2})
    assert len(res["hits"]) == 6 and res["truncated"] is False
    assert res["next_before_ts"] == BASE + 10
    assert "next_cursor" not in res and "over_budget" not in res
    assert [h["content"] for h in res["hits"]] == [f"小同秒{i}" for i in range(6, 0, -1)]   # 同秒内 local_id 降序


def test_budget_cut_falls_back_to_the_previous_second_boundary(wx, monkeypatch):
    """页中有 3 条小消息的新一秒 + 一个放不下的大同秒：第一页只给新的那一秒（next_before_ts 照旧可用），
    大同秒从下一页起才用游标切开。"""
    wx([(1, T0, "x")])
    rows = [_row(100 + i, BASE + 20, f"边界预算新{i}") for i in range(3)]
    rows += [_row(200 + i, BASE + 10, f"边界预算旧{i}" + BIG) for i in range(30)]
    _index(rows)
    first = _call("search_history", {"query": "边界预算"})
    assert [h["content"] for h in first["hits"]] == [f"边界预算新{i}" for i in (2, 1, 0)]
    assert first["truncated"] is True and first["next_before_ts"] == BASE + 20
    assert "next_cursor" not in first and "over_budget" not in first
    second = _call("search_history", {"query": "边界预算", "before_ts": first["next_before_ts"]})
    assert second["over_budget"] is True and "next_cursor" in second and "next_before_ts" not in second


def test_before_ts_old_flow_has_no_new_fields_when_nothing_is_cut(wx):
    wx([(1, T0, "x")])
    _index([_row(1, BASE + 1, "平常词"), _row(2, BASE + 2, "平常词")])
    res = _call("search_history", {"query": "平常词"})
    assert "over_budget" not in res and "next_cursor" not in res and res["truncated"] is False


# ---------------------------------------------------------------------------
# 4. 入参：cursor 优先于 before_ts；游标不是本工具编的、或和其它参数不符，一律参数错误
# ---------------------------------------------------------------------------

def test_cursor_argument_errors(dense):
    first = _call("search_history", {"query": "同秒大量", "limit": 1, "before_ts": BASE + 11})
    cur = first["next_cursor"]
    # 游标已含位置：同时沿用首页的 before_ts 也无妨（以 cursor 为准），结果与只传 cursor 逐字相同
    both = _raw("search_history", {"query": "同秒大量", "limit": 1, "cursor": cur, "before_ts": BASE + 11})
    assert both[0] == _raw("search_history", {"query": "同秒大量", "limit": 1, "cursor": cur})[0]
    for bad in ("x", "h2.", "h2.!!!", "m2.abc", "h2." + "A" * 9):
        res = _call("search_history", {"query": "同秒大量", "cursor": bad})
        assert "cursor" in res["error"], bad
    # 别的账号编的游标
    other = usecases.encode_cursor(usecases.Position(BASE, 1, "wxid_other|aa|message_0.db|1|1"))
    assert "cursor" in _call("search_history", {"query": "同秒大量", "cursor": other})["error"]
    # context：游标位置不在这一分钟里 / 不属于这条 msg_key
    ctx_first = _call("get_message_context", {"contact": "张三", "at": AT})
    # local_id 取键里那一段：位置与键对不上的游标现在在解码时就报 `cursor 无效`（终审 B），到不了「不属于」这一步
    wrong_minute = usecases.encode_cursor(usecases.Position(
        BASE + 600, messages.split_key(dense[0]["msg_key"]).local_id, dense[0]["msg_key"]))
    res = _call("get_message_context", {"contact": "张三", "at": AT, "cursor": wrong_minute})
    assert "不属于" in res["error"]
    res = _call("get_message_context", {"contact": "张三", "msg_key": dense[3]["msg_key"],
                                        "cursor": ctx_first["next_cursor"]})
    assert "不属于" in res["error"]
    res = _call("get_message_context", {"contact": "张三", "at": AT, "cursor": "nonsense"})
    assert "cursor" in res["error"]


def test_cursor_codec_roundtrip_and_validation():
    pos = usecases.Position(BASE, 7, f"{ACCT}|{md5(FRIEND)}|message_0.db|7|{BASE}", 12)
    assert usecases.retrieve.decode_cursor(usecases.encode_cursor(pos), ACCT) == pos
    with pytest.raises(errors.SearchInputError):
        usecases.retrieve.decode_cursor(usecases.encode_cursor(pos), "wxid_other")
    # 后几个带着对得上的校验和：各自要因形状（不是对象、类型不对、嵌套过深）被拒
    for bad in ("", "h2.", "x" * 40, _sealed(b"{}"), _sealed(b"[1,2,3,4]"),
                _sealed(b"[" * 100_000 + b"]" * 100_000)):
        with pytest.raises(errors.SearchInputError):
            usecases.retrieve.decode_cursor(bad, ACCT)


def _sealed(raw: bytes) -> str:
    body = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return f"h2.{body}.{zlib.crc32(raw):08x}"


def test_a_cursor_with_any_single_character_miscopied_is_rejected():
    """游标要经模型原样抄回来：抄错一位多半仍解得出合法内容，读起来却换了位置或丢一条。"""
    alphabet = string.ascii_letters + string.digits + "-_."
    for offset in (0, 1, 12):               # 末尾几位的编码情形随内容长度变
        pos = usecases.Position(BASE, 7, f"{ACCT}|{md5(FRIEND)}|message_0.db|7|{BASE}", offset)
        for p in (pos, usecases.Position(BASE, 7, pos.msg_key, offset + 100)):
            cur = usecases.encode_cursor(p)
            assert usecases.retrieve.decode_cursor(cur, ACCT) == p          # 原样的收下
            accepted = []
            for i, old in enumerate(cur):
                for new in alphabet.replace(old, ""):
                    try:
                        usecases.retrieve.decode_cursor(cur[:i] + new + cur[i + 1:], ACCT)
                    except errors.SearchInputError:
                        continue
                    accepted.append((i, old, new))
            assert accepted == []


def test_deny_list_still_applies_on_cursor_pages(dense, monkeypatch):
    first = _call("search_history", {"query": "同秒大量", "limit": 1, "before_ts": BASE + 11})
    monkeypatch.setenv("AGENT_WECHAT_DENY", FRIEND)
    res = _call("search_history", {"query": "同秒大量", "cursor": first["next_cursor"]})
    assert res["hits"] == [] and res["total"] == 0 and "error" not in res


# ---------------------------------------------------------------------------
# 5. 固定种子随机：任意同秒聚集 / 消息长度 / 预算 / limit，逐页翻完都不重不漏不改序、每页在预算内
# ---------------------------------------------------------------------------

_ALPHABETS = ("中文汉字消息", "😀🎉👍🏽", 'ab"c\\d\ne\t', "abcdefgh0123456789", "é\u200dz")


def _rand_text(rng: random.Random, tag: str) -> str:
    n = rng.choice((0, 3, 20, 120, 600, 1500, 1500, 3500))
    alphabet = rng.choice(_ALPHABETS)
    return tag + "".join(rng.choice(alphabet) for _ in range(n))


def test_random_same_second_clusters_page_exactly_in_both_tools(wx, monkeypatch):
    wx([(1, T0, "x")])
    rng = random.Random(20261220)
    lid = 10
    scenarios, everything = [], []
    seen_pages: list[dict] = []
    for sc in range(8):
        minute = BASE + 7200 * (sc + 1)
        tag = f"场景{sc}号"
        rows = []
        for sec in sorted(rng.sample(range(0, 60), rng.randint(1, 3))):
            for _ in range(rng.choice((1, 2, 9, 25))):
                lid += 1
                rows.append(_row(lid, minute + sec, _rand_text(rng, tag)))
        # 前后各一条邻居（相邻分钟）
        lid += 1
        pre = _row(lid, minute - 30, tag + "前邻")
        lid += 1
        post = _row(lid, minute + 90, tag + "后邻")
        _index(rows + [pre, post])
        everything.extend(rows + [pre, post])
        scenarios.append((tag, minute, rows, pre, post))

    for tag, minute, rows, pre, post in scenarios:
        monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", rng.choice((2500, 6000, 18000)))
        key = lambda r: (r["ts"], r["local_id"], r["msg_key"])          # noqa: E731
        # search_history：新→旧
        limit = rng.choice((1, 3, 10, 40))
        pages = _walk("search_history", {"query": tag, "limit": limit})
        seen_pages += pages
        got = _assemble(pages)
        want = sorted(rows + [pre, post], key=key, reverse=True)
        assert [k for k, _ in got] == [_short(r) for r in want], (tag, limit)
        assert [t for _, t in got] == [r["content"] for r in want]
            # get_message_context(at)：目标 = 这一分钟，旧→新
        before, after = rng.choice(((0, 0), (1, 1), (3, 2), (10, 10)))
        args = {"contact": "张三", "at": mcp_budget.when(minute), "before": before, "after": after}
        cpages = _walk("get_message_context", args, "messages")
        seen_pages += cpages
        cgot = _assemble(cpages, "messages", only_target=True)
        anchors = sorted(rows, key=key)
        assert [k for k, _ in cgot] == [_short(r) for r in anchors], (tag, before, after)
        assert [t for _, t in cgot] == [r["content"] for r in anchors]
        # 邻居：第一页的前文是紧邻第一个目标之前的消息里时间上最近的几条（舍的是最远的）
        first_anchor = anchors[0]
        truth_pre = [r["content"] for r in sorted(everything, key=key) if key(r) < key(first_anchor)][-before:] \
            if before else []
        pre_shown = [m["content"] for m in cpages[0]["messages"]
                     if not m.get("target") and m["when"] < mcp_budget.when(minute)]
        assert pre_shown == (truth_pre[len(truth_pre) - len(pre_shown):] if pre_shown else [])


    # 不是空转：随机数据里确实出现了秒中间切页、正文分段、秒边界翻页与整页放得下
    assert any("next_cursor" in p for p in seen_pages)
    assert any("content_range" in (h if "content" in h else {}) for p in seen_pages
               for h in p.get("hits", p.get("messages", [])))
    assert any("next_before_ts" in p for p in seen_pages) and any(not p["truncated"] for p in seen_pages)


# ---------------------------------------------------------------------------
# 6. 复杂度：一页最多渲染 O(秒内命中) 次的上界（不随翻页次数增长）
# ---------------------------------------------------------------------------

def test_one_page_render_count_is_bounded(dense, monkeypatch):
    calls = []
    real = mcp_budget.within_budget

    def counting(obj, **kw):
        calls.append(1)
        return real(obj, **kw)

    monkeypatch.setattr(mcp_budget, "within_budget", counting)
    _call("search_history", {"query": "同秒大量", "limit": 1, "before_ts": BASE + 11})
    assert len(calls) <= 40, len(calls)          # 50 条整秒：二分级，不是逐条
    calls.clear()
    _call("get_message_context", {"contact": "张三", "at": AT, "before": 10, "after": 10})
    assert len(calls) <= 120, len(calls)
