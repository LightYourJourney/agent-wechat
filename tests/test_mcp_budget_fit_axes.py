"""`fit_axes` 的正确性：截断元数据让长度不单调（04-A）。

外部审查的反例：375 个未命中键全放得下，少放 1 个因为多出 `truncated` / `hint` / `omitted_unanswered`
反而超预算；旧算法对条数做前缀扫描 / 二分，停在 373。本文件：

1. 用**真实渲染器**（`get_message_media` / `get_message_parts` 的 `_build` / `_render`，经 spy 取出）复现；
2. 用**穷举参考实现**（枚举整个条数盒，逐点按真实序列化判定，不假设任何单调性）做差分验证，
   2 轴与 3 轴、真实渲染器与模型渲染器各一组；
3. 固定种子的随机属性：不同预算、键长、path 长度、Unicode / emoji、JSON 转义、计数位数变化、空数组、
   「刚好放下」、「少放反而更长」。

全部合成数据。
"""
from __future__ import annotations

import itertools
import json
import random
import zlib
from collections.abc import Callable
from typing import Any

import pytest

from agent_wechat import export, mcp_budget, mcp_server, messages, store
from agent_wechat.mcp_budget import Axis
from test_eighth_round_perf_media import ACCT, CHAT, TS0, _env, _seed_exported_images  # noqa: F401
from test_msg_key_v10 import ACCT as WACCT  # 微信夹具（wx）用的账号；上面的 ACCT 是媒体夹具的
from test_msg_key_v10 import FRIEND, T0, md5, wx  # noqa: F401  （夹具）

SEED = 20261220

# JSON 转义（引号 / 反斜杠 / 换行 / 控制字符）、CJK、emoji（BMP 之外）、零宽连接符、纯 ASCII
_ALPHABETS = ("abcdefghijklmnop0123456789", "中文汉字消息标题路径", "😀🎉👍🏽", 'a"b\\c\nd\te\x01',
              "é\u200dz", "0123456789")


def _text(rng: random.Random, lo: int, hi: int) -> str:
    alphabet = rng.choice(_ALPHABETS)
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(lo, hi)))


def _measure(obj) -> tuple[int, int]:
    text = json.dumps(mcp_budget.for_agent(obj), ensure_ascii=False, separators=(",", ":"))
    return len(text), mcp_budget.est_tokens(text)


def _table(axes, render):
    """整个条数盒里每一点的（字符数, 估 token）。盒子不大，一次算全，各预算共用。"""
    sizes = [max(0, a.size) for a in axes]
    mins = [min(max(0, a.min_keep), s) for a, s in zip(axes, sizes)]
    return {c: _measure(render(c))
            for c in itertools.product(*(range(m, s + 1) for m, s in zip(mins, sizes)))}


def _brute(axes, table, tb, cb):
    """穷举参考实现：整个条数盒逐点按真实序列化判定，取（价值和, 各轴条数）字典序最大者。
    不假设任何单调性；一个都放不下时按约定给各轴最小保留。"""
    best, best_key = None, None
    for c, (ln, tk) in table.items():
        if ln <= cb and tk <= tb:
            k = (sum(a.weight * v for a, v in zip(axes, c)), *c)
            if best_key is None or k > best_key:
                best, best_key = c, k
    return best if best is not None else min(table)


def _budgets_for(rng, axes, table):
    """随机预算：取若干组合的**恰好尺寸**（token 或字符其一卡死、另一个放宽），含全量（完整恰好放下）、
    最小保留，以及各自少 1 的尺寸（刚好放不下）。"""
    sizes = tuple(max(0, a.size) for a in axes)
    picks = [sizes, min(table)] + rng.sample(sorted(table), min(5, len(table)))
    for c in picks:
        ln, tk = table[c]
        yield tk, 10**9
        yield 10**9, ln
        yield tk - 1, ln
        yield tk, ln - 1
        yield tk, ln


# ---------------------------------------------------------------------------
# 1. 真实渲染器复现（get_message_media / get_message_parts）
# ---------------------------------------------------------------------------

class _Spy:
    """取出工具交给 `fit_axes` 的轴与渲染回调（真实渲染器），其余行为不变。"""

    def __init__(self, monkeypatch):
        self.axes: tuple[Axis, ...] = ()
        self.render: Callable[[tuple[int, ...]], Any] = lambda counts: {}
        real = mcp_budget.fit_axes

        def spy(axes, render, **kw):
            self.axes, self.render = tuple(axes), render
            return real(axes, render, **kw)

        monkeypatch.setattr(mcp_budget, "fit_axes", spy)


def _long_key(cm: str, i: int) -> str:
    return f"{ACCT}|{cm}|message_0.db|{100000 + i}|{TS0 + i}"


def test_media_all_unanswered_keys_fit_when_dropping_one_would_not(tmp_path, monkeypatch):
    """外部审查的反例（约 375 个未命中键 = 约 366 个完整键 + 9 个短键）：全放得下，但少放 1 个——多出
    omitted_unanswered / hint / truncated——更长。修前返回 373 个未答，现在必须全给。

    完整键的确切条数随信封长度（如 `out_dir` 的账号目录段）漂移，所以从 366 往下找第一个
    「默认预算下全量恰好放得下、少放 1 个反而放不下」的（完整键, 短键）条数组合，而不是写死 366 + 9。"""
    _rows, _out, cm = _seed_exported_images(tmp_path, monkeypatch, 1)   # 索引非空，keys 里不含它
    short_keys = [f"{cm[:8]}:{i}:{TS0 + i}" for i in range(9)]
    spy = _Spy(monkeypatch)
    budget = (mcp_budget.OUTPUT_CHAR_BUDGET, mcp_budget.OUTPUT_TOKEN_BUDGET)

    def fits(m: tuple[int, int]) -> bool:
        return m[0] <= budget[0] and m[1] <= budget[1]

    for n_long, n_short in itertools.product(range(366, 340, -1), range(9, -1, -1)):
        keys = [_long_key(cm, i) for i in range(n_long)] + short_keys[:n_short]
        n = len(keys)
        out = mcp_server.get_message_media(contact=CHAT, keys=",".join(keys), account=ACCT)
        tk = {c: _measure(spy.render((0, c))) for c in (n - 2, n - 1, n)}
        if fits(tk[n]) and not fits(tk[n - 1]):
            break
    else:
        pytest.fail("找不到「全量放得下、少放 1 个放不下」的条数：场景构造失效")
    assert out["unanswered"] == keys and out["truncated"] is False      # 默认预算下放得下（修前给 n-2 个）
    assert tuple(a.size for a in spy.axes) == (0, n)
    # 场景成立的前提：少放 1 个比全放更长（非单调），而少放 2 个又更短
    assert tk[n - 1][0] > tk[n][0] and tk[n - 1][1] > tk[n][1]
    assert tk[n - 2][0] < tk[n - 1][0]
    # 预算卡在「全放刚好放下」：token 与字符两种口径各卡一次
    for tb, cb in ((tk[n][1], 10**9), (10**9, tk[n][0])):
        assert mcp_budget.fit_axes(spy.axes, spy.render, token_budget=tb, char_budget=cb) == (0, n)
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", tk[n][1])
    out = mcp_server.get_message_media(contact=CHAT, keys=",".join(keys), account=ACCT)
    assert len(out["unanswered"]) == n and out["truncated"] is False
    assert "omitted_unanswered" not in out
    # 再收紧 1 个 token：全放不下了，只能给部分（且部分满足预算、条数最大）
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", tk[n][1] - 1)
    out = mcp_server.get_message_media(contact=CHAT, keys=",".join(keys), account=ACCT)
    assert out["truncated"] is True and len(out["unanswered"]) < n
    assert out["omitted_unanswered"] == n - len(out["unanswered"])


def test_media_messages_axis_also_jumps_between_full_and_partial(tmp_path, monkeypatch):
    """messages 轴同样：留全时没有 next_cursor / truncated，少留 1 条就多出它们。"""
    rows, _out, cm = _seed_exported_images(tmp_path, monkeypatch, 6)
    spy = _Spy(monkeypatch)
    mcp_server.get_message_media(contact=CHAT, account=ACCT)
    full = _measure(spy.render((6, 0)))
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", full[1])
    out = mcp_server.get_message_media(contact=CHAT, account=ACCT)
    assert len(out["messages"]) == 6 and out["truncated"] is False
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", full[1] - 1)
    out = mcp_server.get_message_media(contact=CHAT, account=ACCT)
    assert out["truncated"] is True and len(out["messages"]) < 6 and "next_cursor" in out


def _random_media_case(rng, rows, cm):
    hit_keys = [r["msg_key"] for r in rows]
    n_hit = rng.randint(0, len(hit_keys))
    fake = []
    for i in range(rng.randint(0, 120)):
        kind = rng.random()
        if kind < 0.4:
            fake.append(_long_key(cm, rng.randint(0, 10**rng.randint(1, 6))))
        elif kind < 0.7:
            fake.append(f"{cm[:8]}:{rng.randint(1, 10**6)}:{TS0 + i}")
        else:
            fake.append(_text(rng, 1, 40).replace(",", ";").strip() or "k")
    keys = hit_keys[:n_hit] + fake
    rng.shuffle(keys)
    return keys


def test_media_two_axes_match_bruteforce_with_the_real_renderer(tmp_path, monkeypatch):
    rows, _out, cm = _seed_exported_images(tmp_path, monkeypatch, 10)
    rng = random.Random(SEED)
    spy = _Spy(monkeypatch)
    checked = 0
    for _ in range(14):
        keys = _random_media_case(rng, rows, cm)
        if not keys:
            continue
        mcp_server.get_message_media(contact=CHAT, keys=",".join(keys), account=ACCT)
        axes, render = spy.axes, spy.render
        table = _table(axes, render)
        for tb, cb in _budgets_for(rng, axes, table):
            got = mcp_budget.fit_axes(axes, render, token_budget=tb, char_budget=cb)
            assert got == _brute(axes, table, tb, cb), (len(keys), axes, tb, cb)
            checked += 1
    assert checked > 100


# ---- get_message_parts：parts / extras / unanswered 三轴 ----------------------------------

def _seed_parts(rng, wx_fixture, n_parts: int, n_extras: int):
    """n_parts 条带 appmsg 载荷（标题长度与字符集随机）、n_extras 条带位置载荷的消息；返回两组 key。"""
    wx_fixture([(1, T0, "x")])
    cm = md5(FRIEND)
    pk = [f"{WACCT}|{cm}|message_0.db|{1000 + i}|{T0 + i}" for i in range(n_parts)]
    ek = [f"{WACCT}|{cm}|message_0.db|{5000 + i}|{T0 + i}" for i in range(n_extras)]
    with store.open() as con:
        parts = []
        for k in pk:
            title = _text(rng, 0, 120).replace("<", "").replace("&", "")
            xml = f"<msg><appmsg><title>{title}</title><type>5</type></appmsg></msg>"
            parts.append((k, 5, None, None, zlib.compress(xml.encode(), 6)))
        if parts:
            store.upsert_msg_parts(con, parts)
        else:       # 让 backfilled 为真，免得附带「未回填」降级（与既有夹具同形）
            xml = "<msg><appmsg><title>t</title><type>5</type></appmsg></msg>"
            store.upsert_msg_parts(con, [(f"{WACCT}|{cm}|message_0.db|999|{T0}", 5, None, None,
                                          zlib.compress(xml.encode(), 6))])
        extras = []
        for k in ek:
            poi = _text(rng, 0, 150).replace("<", "").replace("&", "").replace('"', "")
            extras.append((k, 48, zlib.compress(f'<msg><location poiname="{poi}" /></msg>'.encode(), 6)))
        if extras:
            store.upsert_extras(con, extras)
        con.commit()
    return pk, ek


def test_parts_three_axes_match_bruteforce_with_the_real_renderer(wx, monkeypatch):
    rng = random.Random(SEED + 1)
    pk, ek = _seed_parts(rng, wx, 9, 9)
    spy = _Spy(monkeypatch)
    checked = 0
    for case in range(10):
        keys = (rng.sample(pk, rng.randint(0, 6)) + rng.sample(ek, rng.randint(0, 6))
                + [f"{md5(FRIEND)[:8]}:{rng.randint(1, 10**5)}:{T0 + i}"
                   for i in range(rng.choice((0, 1, 5, 12)))])
        if not keys:
            continue
        rng.shuffle(keys)
        mcp_server.get_message_parts(contact="张三", keys=",".join(keys), account=WACCT)
        axes, render = spy.axes, spy.render
        table = _table(axes, render)
        for tb, cb in _budgets_for(rng, axes, table):
            got = mcp_budget.fit_axes(axes, render, token_budget=tb, char_budget=cb)
            assert got == _brute(axes, table, tb, cb), (case, axes, tb, cb)
            checked += 1
    assert checked > 100


def test_parts_unanswered_only_full_fits_where_one_less_does_not(wx, monkeypatch):
    """parts 的 unanswered 轴同一个反例：留全时没有 omitted_unanswered / hint。"""
    wx([(1, T0, "x")])
    export.run_export(WACCT)
    cm = md5(FRIEND)
    keys = [f"{WACCT}|{cm}|message_0.db|{7000 + i}|{T0 + i}" for i in range(30)] \
        + [f"{cm[:8]}:{i}:{T0}" for i in range(20)]
    spy = _Spy(monkeypatch)
    # 50 个键上限：30 个完整键 + 20 个短键；短键排在最后，少放它们反而更长
    mcp_server.get_message_parts(contact="张三", keys=",".join(keys), account=WACCT)
    full = _measure(spy.render(tuple(a.size for a in spy.axes)))
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", full[1])
    out = mcp_server.get_message_parts(contact="张三", keys=",".join(keys), account=WACCT)
    assert out["truncated"] is False and len(out["unanswered"]) == 50


# ---------------------------------------------------------------------------
# 2. 模型渲染器（与真实渲染器同结构）上的穷举差分与随机属性
# ---------------------------------------------------------------------------

def _model(rng, sizes, kinds):
    """按真实渲染器的结构造渲染回调。`kinds[i]`：
    - "keyed"：条目含 msg_key 与随机负载，省略时在 `omitted_<i>` 里列短键（parts / extras 形态）；
    - "count"：条目是裸字符串，省略时只给计数（unanswered 形态）。
    元数据（truncated / hint / omitted_*）只在有轴没留全时出现，位数随省略数变化。"""
    items = []
    for size, kind in zip(sizes, kinds):
        col = []
        for j in range(size):
            if kind == "keyed":
                cm = "%032x" % rng.getrandbits(128)
                key = f"{ACCT}|{cm}|message_0.db|{rng.randint(1, 10**rng.randint(1, 7))}|{T0 + j}"
                col.append({"msg_key": key, "title": _text(rng, 0, 90), "fields": [[_text(rng, 0, 20), _text(rng, 0, 30)]]})
            else:
                col.append(_text(rng, 1, 110) if rng.random() < 0.6 else f"k{j}")
        items.append(col)

    def render(counts):
        body, hints = {}, []
        for i, (c, col) in enumerate(zip(counts, items)):
            body[f"a{i}"] = col[:c]
            if c < len(col):
                if kinds[i] == "keyed":
                    body[f"omitted_{i}"] = [messages.short_key(it["msg_key"]) for it in col[c:]]
                    hints.append(f"a{i} 的没有给出：缩小 keys 分批再查")
                else:
                    body[f"omitted_{i}"] = len(col) - c
                    hints.append(f"a{i} 还有 {len(col) - c} 个未列出")
        body["truncated"] = bool(hints)
        if hints:
            body["hint"] = mcp_budget.truncation_hint("；".join(hints))
        return body

    return render


@pytest.mark.parametrize("kinds", [("keyed", "count"), ("count", "count"), ("keyed", "keyed", "count"),
                                   ("keyed", "keyed", "keyed")])
def test_model_renderer_matches_bruteforce(kinds):
    rng = random.Random(SEED + zlib.crc32("".join(kinds).encode()))
    cases = 0
    for case in range(12):
        if len(kinds) == 2:
            sizes = (rng.choice((0, 1, 2, 5, 9)), rng.choice((0, 1, 8, 12, 100, 105)))
        else:
            sizes = (rng.choice((0, 1, 3, 6)), rng.choice((0, 1, 4)), rng.choice((0, 1, 7, 22, 102)))
        weights = (3, 2, 1) if len(kinds) == 3 else (3, 1)
        mins = (min(1, sizes[0]),) + (0,) * (len(kinds) - 1)
        axes = [Axis(s, w, m) for s, w, m in zip(sizes, weights, mins)]
        render = _model(rng, sizes, kinds)
        table = _table(axes, render)
        for tb, cb in _budgets_for(rng, axes, table):
            got = mcp_budget.fit_axes(axes, render, token_budget=tb, char_budget=cb)
            assert got == _brute(axes, table, tb, cb), (kinds, sizes, tb, cb)
            cases += 1
    assert cases > 150


def test_nonmonotone_full_vs_partial_is_found_on_a_tiny_model():
    """最小构造：单轴 5 条，每条 2 字符；留全 30 字符，少留 1 条多出 hint 反而更长。"""
    items = ["ab"] * 5

    def render(counts):
        body = {"x": items[:counts[0]], "truncated": counts[0] < 5}
        if counts[0] < 5:
            body["hint"] = "结果过大，已截断：" + "很长的提示" * 4
        return body

    full = _measure(render((5,)))
    assert _measure(render((4,)))[0] > full[0]
    assert mcp_budget.fit_axes([Axis(5, 1)], render, char_budget=full[0], token_budget=10**6) == (5,)
    assert mcp_budget.fit_axes([Axis(5, 1)], render, char_budget=full[0] - 1, token_budget=10**6) == (0,)


def test_nothing_fits_returns_min_keep_and_empty_axes_are_ok():
    render = _model(random.Random(1), (3, 0), ("keyed", "count"))
    axes = [Axis(3, 3, 1), Axis(0, 1)]
    assert mcp_budget.fit_axes(axes, render, token_budget=0, char_budget=0) == (1, 0)
    assert mcp_budget.fit_axes([Axis(0, 3), Axis(0, 1)], lambda c: {"x": []}) == (0, 0)
    assert mcp_budget.fit_axes([], lambda c: {}) == ()


def test_axis_weight_must_be_positive():
    with pytest.raises(ValueError):
        Axis(3, 0)


def test_tie_break_is_deterministic_and_prefers_earlier_axes():
    """权重相同：价值和并列时按轴序优先保留前面的轴；同参数重复调用结果相同。
    每个数组的首条不带逗号（12 字符），其后每条 13 字符：多 13 字符放得下 (2,0,0)，只多 12 字符
    只放得下分散的 (1,1,0)——两者价值和都是 2。"""
    def render(counts):
        return {"a": ["x" * 10] * counts[0], "b": ["x" * 10] * counts[1], "c": ["x" * 10] * counts[2]}

    axes = [Axis(3, 1), Axis(3, 1), Axis(3, 1)]
    one = _measure(render((1, 0, 0)))[0]
    for _ in range(3):
        assert mcp_budget.fit_axes(axes, render, token_budget=10**6, char_budget=one + 13) == (2, 0, 0)
    assert mcp_budget.fit_axes(axes, render, token_budget=10**6, char_budget=one + 12) == (1, 1, 0)


# ---------------------------------------------------------------------------
# 3. 时间与内存：判定次数的上界
# ---------------------------------------------------------------------------

def _counting(render):
    seen: list[tuple[int, ...]] = []

    def wrapped(counts):
        seen.append(counts)
        return render(counts)

    return wrapped, seen


def test_render_calls_stay_linear_for_two_axes():
    rng = random.Random(SEED)
    sizes = (250, 250)
    render, seen = _counting(_model(rng, sizes, ("keyed", "count")))
    axes = [Axis(250, 3, 1), Axis(250, 1)]
    tk, ln = _measure(render((60, 150)))
    seen.clear()
    mcp_budget.fit_axes(axes, render, token_budget=tk, char_budget=ln)
    assert len(seen) == len(set(seen)), "同一组条数不应重复渲染"
    assert len(seen) <= 400


def test_render_calls_for_three_axes_at_the_documented_maximum():
    """parts 的上限是 50 个 key：每轴 50 的极端组合，判定次数远小于枚举（50³）。"""
    rng = random.Random(SEED)
    render, seen = _counting(_model(rng, (50, 50, 50), ("keyed", "keyed", "count")))
    axes = [Axis(50, 3, 1), Axis(50, 2), Axis(50, 1)]
    tk, ln = _measure(render((20, 25, 30)))
    seen.clear()
    mcp_budget.fit_axes(axes, render, token_budget=tk, char_budget=ln)
    assert len(seen) == len(set(seen))
    assert len(seen) <= 3000


# ---------------------------------------------------------------------------
# 4. fit_budget 的口径：按它的结论截断后，真实序列化不超预算（偏保守，绝不偏小）
# ---------------------------------------------------------------------------

def test_fit_budget_is_conservative_against_the_real_serialization():
    rng = random.Random(SEED + 99)
    checked = 0
    for case in range(60):
        n = rng.choice((0, 1, 2, 7, 40, 120))
        cids = [f"wxid_{rng.getrandbits(40):010x}" if i % 3 else f"{i}@chatroom" for i in range(rng.randint(1, 6))]
        names = {c: _text(rng, 1, 12) for c in cids}
        items = [{"msg_key": f"{ACCT}|{'%032x' % rng.getrandbits(128)}|message_0.db|{i + 1}|{T0 + i}",
                  "ts": T0 + i, "chat_id": rng.choice(cids), "content": _text(rng, 0, 160),
                  "snip": _text(rng, 0, 30)} for i in range(n)]
        envelope = {"mode": "fts", "total": n, "degraded": [], "hits": [], "chats": dict(names),
                    "chat_hits": {cids[0]: 3}, "chats_complete": True, "untrusted": True,
                    "truncated": True, "hint": "结果过大，已截断：x", "next_before_ts": T0}
        for tb, cb in ((3000, 10**9), (10**9, 6000), (1200, 3000), (9000, 18000)):
            keep = mcp_budget.fit_budget(items, newest_first=True, envelope=envelope,
                                         token_budget=tb, char_budget=cb)
            if keep < 2:
                continue
            shown = {it["chat_id"] for it in items[:keep]} | set(envelope["chat_hits"])
            real = {**envelope, "hits": items[:keep],
                    "chats": {c: v for c, v in names.items() if c in shown}}
            ln, tk = _measure(real)
            assert ln <= cb and tk <= tb, (case, keep, ln, tk, tb, cb)
            checked += 1
    assert checked > 50
