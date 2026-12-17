"""MCP 响应的篇幅预算与传输形态（深 module）。

本模块拥有两件相邻的事：

- **传输形态**：给 Agent 看的形态调整——`msg_key` / `ref_msg_key` 换短键并补本机时间 `when`
  （`for_agent`）、按天分组（`group_days`）、列表条目的字段瘦身（`slim_message` / `slim_hit` /
  `slim_contact` / `fold_self`）、最终紧凑 JSON（`compact_text`）。
- **响应篇幅预算**：估算最终结果发给 Agent 时的 token / 字符体积（`est_tokens`，按字符类别
  标定的 0.01 token 整数权重）、按预算裁剪连续前缀（`fit_budget`）、把时间页尾扩到整秒
  （`whole_second`）、按价值权重在多轴前缀之间做精确最优裁剪（`fit_axes`），以及统一的截断
  提示模板（`truncation_hint`）。

预算**判定**一律以最终要发给 Agent 的形态为准：`for_agent(payload)` 后的紧凑 JSON 序列化
长度与 `est_tokens`。工具自己的 payload 渲染、字段取舍与续取动作仍留在 `mcp_server.py`。
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Any

from . import messages

# 返回完整正文的工具（get_recent_messages / search_history / semantic_search）的体积预算。
# Claude Code 单个工具结果的上限是 25k token 与 5 万字符（超了被转存为文件）：token 按
# `est_tokens` 计、留约三成余量给估不准的文本（十六进制串实测低估约 4%）；字符另设一道，
# 纯英文会话的 token 预算折合字符数会逼近 5 万。
OUTPUT_TOKEN_BUDGET = 18_000
OUTPUT_CHAR_BUDGET = 40_000

# 按字符类别估 token 的权重：用合成文本对 Claude 实际计数标定（docs/MCP_EFFICIENCY.md §9.4）。
# 中文 1.09、英文 0.35、十六进制 0.65、链接 0.47、emoji 2.58 token/字符；数字权重取偏高，
# 让十六进制串也不至于低估太多。合成工具结果上与实际相差 ±4%。
# 以 0.01 token 为单位存整数，免得浮点累加把 220 算成 220.00000000000003 再进位。
_CENTI_DIGIT, _CENTI_ASCII, _CENTI_BMP, _CENTI_ASTRAL = 75, 40, 110, 260


def token_centi(text: str) -> int:
    """0.01 token 为单位的估分；按字符类别可加，分段求和与整段估分一致。"""
    n_ascii = len(text.encode("ascii", "ignore"))
    n_astral = len(text.encode("utf-16-le", "surrogatepass")) // 2 - len(text)
    n_digit = sum(text.count(d) for d in "0123456789")
    return (n_digit * _CENTI_DIGIT + (n_ascii - n_digit) * _CENTI_ASCII
            + n_astral * _CENTI_ASTRAL + (len(text) - n_ascii - n_astral) * _CENTI_BMP)


def est_tokens(text: str) -> int:
    """估 token：ASCII 数字 / 其余 ASCII / 其余 BMP 字符（中文等）/ BMP 以外（emoji）各一个权重。"""
    return -(-token_centi(text) // 100)


def truncation_hint(action: str) -> str:
    """统一的体积预算截断提示：固定前缀 + 可执行续取/缩小范围动作。"""
    return f"结果过大，已截断：{action}"


def when(ts: int) -> str:
    """本机时间到分钟；越界时间戳（`localtime(2**62)` 抛 OSError）返回空串，调用处据此不给 `when`。
    后处理在 `_guard` 之外，不兜住就成了 SDK 的通用工具错误。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except (OverflowError, OSError, ValueError):
        return ""


def for_agent(obj: Any) -> Any:
    """返回值交给 Agent 前的两处形态调整（只动消息条目，其余原样）：

    - `msg_key` / `ref_msg_key` 换成短键（`messages.short_key`）：完整键约 80 字符、短键约 22；
      收到短键时 `store.resolve_msg_key` 换回完整键，所以交回给任何工具都能用。
    - 带 `msg_key` 的条目在 `time` / `ts` 后面补一个 `when`（本机时间，到分钟）：只有 unix 秒时
      模型要自己换算日期，评测里出现过为此去找 Bash 的情况。
    """
    if isinstance(obj, list):
        return [for_agent(x) for x in obj]
    if not isinstance(obj, dict):
        return obj
    is_msg = isinstance(obj.get("msg_key"), str)
    out: dict[str, Any] = {}
    for k, v in obj.items():
        if k in ("msg_key", "ref_msg_key") and isinstance(v, str):
            out[k] = messages.short_key(v)
            continue
        out[k] = for_agent(v)
        if (is_msg and k in ("time", "ts") and isinstance(v, int) and not isinstance(v, bool)
                and v > 0 and "when" not in obj and (w := when(v))):
            out["when"] = w
    return out


def slim_message(d: dict, *, drop_text_key: bool = False) -> dict:
    """get_recent_messages / get_message_context 的消息条目省掉可推导或为空的字段（只改 MCP
    返回形态，CLI 不变）：

    - `time` 换成 `when`（本机时间到分钟）；秒级时间在 msg_key 末段。
    - 不给 `is_self`：自己发的 `sender` 就是「我」。对方的名字恰好也叫「我」时补一个
      `is_self: false`，免得认错。
    - `type` 为 text 时省略；值为 null 的字段省略；每条的 `untrusted` 省略（结果顶层仍有）。
    - `drop_text_key`：纯文字消息再省 `msg_key`（文字消息要上下文走 `at`；非文字消息仍要键去
      取媒体 / 解析）。调用方对目标消息不传它。
    """
    out: dict[str, Any] = {}
    no_key = drop_text_key and d.get("type") == "text"
    for k, v in d.items():
        if (v is None or k in ("is_self", "untrusted") or (k == "type" and v == "text")
                or (k == "msg_key" and no_key)):
            continue
        if k == "time":
            if isinstance(v, int) and v > 0 and (w := when(v)):
                out["when"] = w
            continue
        out[k] = v
    fold_self(out, d, "sender")
    return out


def fold_self(out: dict, src: dict, name_key: str) -> None:
    """自己发的消息，发送者名（`name_key`）写成「我」，不再单给 `is_self`；对方的名字恰好也叫
    「我」时补一个 `is_self: false`，免得认错。"""
    if src.get("is_self"):
        out[name_key] = "我"
    elif src.get(name_key) == "我":
        out["is_self"] = False


def slim_hit(h: dict, name_key: str, drop: Collection[str]) -> dict:
    """检索命中的瘦身（search_history / search_messages 共用，只改 MCP 形态）：空值与 `drop` 里的键
    省略；`ts` 换成 `when`（秒级时间在 msg_key 末段）；`is_self` 并进发送者名（`fold_self`）。"""
    out: dict[str, Any] = {}
    for k, v in h.items():
        if v is None or k in drop or k == "is_self":
            continue
        if k == "ts":
            if isinstance(v, int) and v > 0 and (w := when(v)):
                out["when"] = w
            continue
        out[k] = v
    if "sender_id" in drop:
        out.update(messages.group_sender(h.get("chat_id"), h.get("sender_id")))
    if "msg_type" in drop and messages.keeps_msg_type(h.get("msg_type")):
        out["msg_type"] = h["msg_type"]
    fold_self(out, h, name_key)
    return out


def slim_contact(c: dict) -> dict:
    """list_contacts 的 contacts / need_confirm 的候选瘦身（只改 MCP 形态，CLI 不变）：值为空的键
    省略；`remark` 非空就保留（有没有备注是区分同名联系人的信息）；`nick_name` 与 `display` 相同
    时省略（没有备注时 display 就取自昵称）；`kind` 为 direct（私聊，最常见）时省略，没有 kind 即
    私聊。`username` 与 `display` 恒在（不参与过滤，display 为空串也照给）。"""
    out: dict[str, Any] = {"username": c.get("username"), "display": c.get("display")}
    for k, v in c.items():
        if k in out or v is None or v == "":
            continue
        if (k == "nick_name" and v == out["display"]) or (k == "kind" and v == "direct"):
            continue
        out[k] = v
    return out


def group_days(msgs: list[dict]) -> list[dict]:
    """按天分组：`[{"date": "YYYY-MM-DD", "messages": [{"when": "HH:MM", …}, …]}, …]`，保持时间正序。
    组内每条的 `when` 只剩「HH:MM」，Agent 用 `date + " " + when` 拼出 `get_message_context` 的 `at`
    ——不再靠「每天第一条带日期」去猜后面几条是哪天。要在体积预算截断**之后**调（截断丢的是最早
    的消息，组边界以 Agent 真正看到的为准）；跨页各自独立分组。没有 `when` 的条目（时间戳越界）
    并进前一组；排在最前面时放进一个没有 `date` 的组。"""
    out: list[dict] = []
    for m in msgs:
        w = m.get("when")
        if w:
            m = {**m, "when": w[11:]}
            if not out or out[-1].get("date") != w[:10]:
                out.append({"date": w[:10], "messages": []})
        elif not out:
            out.append({"messages": []})
        out[-1]["messages"].append(m)
    return out


def compact_text(text: str) -> str:
    """把 SDK 默认的 `indent=2` JSON 改成紧凑形态，并做 `for_agent` 的形态调整。
    不是 JSON 的原样返回。"""
    try:
        data = json.loads(text)
    except ValueError:
        return text
    return json.dumps(for_agent(data), ensure_ascii=False, separators=(",", ":"))


def _budgets(token_budget: int | None, char_budget: int | None) -> tuple[int, int]:
    return (OUTPUT_TOKEN_BUDGET if token_budget is None else token_budget,
            OUTPUT_CHAR_BUDGET if char_budget is None else char_budget)


def _serialized_agent_json(obj: Any) -> str:
    """最终发给 Agent 的 JSON 形态（紧凑、经过 `for_agent`）。预算判定只看这一份。"""
    return json.dumps(for_agent(obj), ensure_ascii=False, separators=(",", ":"))


def fit_budget(items: list[dict], *, newest_first: bool,
               envelope: dict | None = None,
               token_budget: int | None = None,
               char_budget: int | None = None) -> int:
    """从最该留的一头（最新 / 排名最前）起累计条目体积，token 或字符超出预算就停，返回能留下
    的条数；至少留一条（单条本身超预算也照给，宁可大也不给空结果）。按 Agent 实际收到的形态估。"""
    tb, cb = _budgets(token_budget, char_budget)
    names = (envelope or {}).get("chats", {})
    charged = set((envelope or {}).get("chat_hits", {}))
    tokens = chars = 0
    if envelope:
        # 统计表里的会话即使没有本页命中也要列名。其余名字随首条命中计费。
        fixed = {k: v for k, v in envelope.items() if k not in ("hits", "chats")}
        fixed["hits"] = []
        if names:
            fixed["chats"] = {c: names[c] for c in charged if c in names}
        text = json.dumps(fixed, ensure_ascii=False, separators=(",", ":"))
        tokens, chars = est_tokens(text), len(text)
    for n, it in enumerate(items if newest_first else reversed(items)):
        text = _serialized_agent_json(it)
        cid = it.get("chat_id")
        if cid in names and cid not in charged:
            charged.add(cid)
            text += json.dumps({cid: names[cid]}, ensure_ascii=False, separators=(",", ":"))
        tokens, chars = tokens + est_tokens(text) + 1, chars + len(text) + 1
        if (tokens > tb or chars > cb) and n > 0:
            return n
    return len(items)


def whole_second(ts_newest_first: Sequence[int | None], keep: int) -> int:
    """把 keep 扩到整秒边界：留下的最后一条所在的那一秒整块留下（超预算也给）。

    每一页都以整秒为界，下一页传 `before_ts=本页最早一条的秒`（不含上界）就既不重复也不漏。
    keep 之前已由用例保证「本页最旧那一秒是完整的」，这里只处理体积预算把边界切在半秒上的
    情况——不扩的话，同一秒剩下的消息只能靠「该秒 + 1」续读，下一页会重复一两条。"""
    ts = ts_newest_first
    if 0 < keep < len(ts) and ts[keep - 1] == ts[keep]:
        sec = ts[keep - 1]
        while keep < len(ts) and ts[keep] == sec:
            keep += 1
    return keep


@dataclass(frozen=True)
class Axis:
    """预算裁剪的一个前缀轴：最多 `size` 条、每条价值 `weight`、至少保留 `min_keep` 条。"""

    size: int
    weight: int
    min_keep: int = 0


def fit_axes(axes: Sequence[Axis], render: Callable[[tuple[int, ...]], Any], *,
             token_budget: int | None = None,
             char_budget: int | None = None) -> tuple[int, ...]:
    """在多轴连续前缀之间按价值权重做**精确最优**裁剪，返回各轴保留条数。

    `render(counts)` 必须返回该组保留条数下的完整响应对象；本函数用最终发给 Agent 的形态
    （`for_agent` + 紧凑 JSON）做唯一判据，绝不估算近似尺寸。目标函数：各轴 `weight × 条数`
    之和最大；并列时按轴顺序依次优先保留更多前缀（主内容轴 > 辅助轴 > 未答键）。
    `min_keep` 全部保留（主内容轴至少 1 条）；预算再紧也返回这组最小保留。
    可行性随各轴条数单调（少留只会更短）——两个调用方都满足这一前提。
    """
    if not axes:
        return ()
    tb, cb = _budgets(token_budget, char_budget)
    sizes = tuple(max(0, a.size) for a in axes)
    weights = tuple(a.weight for a in axes)
    mins = tuple(min(max(0, a.min_keep), s) for a, s in zip(axes, sizes))
    cache: dict[tuple[int, ...], bool] = {}

    def fits(counts: tuple[int, ...]) -> bool:
        ok = cache.get(counts)
        if ok is None:
            text = _serialized_agent_json(render(counts))
            ok = est_tokens(text) <= tb and len(text) <= cb
            cache[counts] = ok
        return ok

    def score(counts: tuple[int, ...]) -> int:
        return sum(w * c for w, c in zip(weights, counts))

    def key(counts: tuple[int, ...]) -> tuple[int, ...]:
        return (score(counts), *counts)

    if not fits(mins):
        return mins

    n = len(axes)
    if n == 1:
        lo, hi = mins[0], sizes[0]
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if fits((mid,)):
                lo = mid
            else:
                hi = mid - 1
        return (lo,)

    if n == 2:
        # Pareto 前沿扫描：k0 从可行最大前缀递减，k1 随 k0 减小单调不减；每步只做一次
        # 可行性判定，总判定次数 O(size0 + size1)。
        m0, m1 = mins
        s0, s1 = sizes
        lo, hi = m0, s0
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if fits((mid, m1)):
                lo = mid
            else:
                hi = mid - 1
        k0, k1 = lo, m1
        best: tuple[int, ...] | None = None
        while k0 >= m0:
            if fits((k0, k1)):
                while k1 < s1 and fits((k0, k1 + 1)):
                    k1 += 1
                cand = (k0, k1)
                if best is None or key(cand) > key(best):
                    best = cand
            k0 -= 1
        return best if best is not None else mins

    # 3+ 轴：前 n-1 轴枚举 + 最后一轴二分，带权重上界剪枝与贪心初始解。两处调用方最多 3 轴。
    suffix_max = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix_max[i] = suffix_max[i + 1] + weights[i] * sizes[i]
    greedy = list(mins)
    for i in range(n):
        lo, hi = greedy[i], sizes[i]
        while lo < hi:
            mid = (lo + hi + 1) // 2
            cand = tuple(greedy[:i]) + (mid,) + tuple(greedy[i + 1:])
            if fits(cand):
                lo = mid
            else:
                hi = mid - 1
        greedy[i] = lo
    best = tuple(greedy)
    best_key = key(best)
    suffix_mins = [mins[i + 1:] for i in range(n)]

    def search(idx: int, prefix: tuple[int, ...], partial: int) -> None:
        nonlocal best, best_key
        if idx == n - 1:
            lo, hi = mins[idx], sizes[idx]
            if not fits(prefix + (lo,)):
                return
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if fits(prefix + (mid,)):
                    lo = mid
                else:
                    hi = mid - 1
            cand = prefix + (lo,)
            k = key(cand)
            if k > best_key:
                best, best_key = cand, k
            return
        w = weights[idx]
        for c in range(sizes[idx], mins[idx] - 1, -1):
            partial_c = partial + w * c
            if partial_c + suffix_max[idx + 1] < best_key[0]:
                break
            if not fits(prefix + (c,) + suffix_mins[idx]):
                continue
            search(idx + 1, prefix + (c,), partial_c)

    search(0, (), 0)
    return best
