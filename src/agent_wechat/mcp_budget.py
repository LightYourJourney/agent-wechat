"""MCP 响应的篇幅预算与传输形态（深 module）。

本模块拥有两件相邻的事：

- **传输形态**：给 Agent 看的形态调整——`msg_key` / `ref_msg_key` 换短键并补本机时间 `when`
  （`for_agent`）、按天分组（`group_days`）、列表条目的字段瘦身（`slim_message` / `slim_hit` /
  `slim_contact` / `fold_self`）、最终紧凑 JSON（`compact_text`）。
- **响应篇幅预算**：估算最终结果发给 Agent 时的 token / 字符体积（`est_tokens`，按字符类别
  标定的 0.01 token 整数权重）、按预算裁剪连续前缀（`fit_budget`）、按价值权重在多轴前缀之间
  做精确最优裁剪（`fit_axes`），以及统一的截断提示模板（`truncation_hint`）。

预算**判定**一律以最终要发给 Agent 的形态为准：`for_agent(payload)` 后的紧凑 JSON 序列化
长度与 `est_tokens`。工具自己的 payload 渲染、字段取舍与续取动作仍留在 `mcp_server.py`。
"""
from __future__ import annotations

import functools
import itertools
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


def truncation_hint(action: str, *, existing: str | None = None) -> str:
    """统一的体积预算截断提示：固定前缀 + 可执行续取/缩小范围动作。

    `existing` 是工具原有的提示（如未回填 / 索引为空 / 会话统计提示）：统一提示排在最前，
    保证截断时 `hint` 恒以「结果过大，已截断：」开头。"""
    text = f"结果过大，已截断：{action}"
    return f"{text}；{existing}" if existing else text


def when(ts: int) -> str:
    """本机时间到分钟；越界时间戳（`localtime(2**62)` 抛 OSError）返回空串，调用处据此不给 `when`。
    后处理在 `_guard` 之外，不兜住就成了 SDK 的通用工具错误。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except (OverflowError, OSError, ValueError):
        return ""


# 短键是键串的纯函数，而预算判定会把同一批消息反复渲染（`fit_axes` 每次判定一次完整响应、每条都过
# `for_agent`）：profiling（500 keys 的 get_message_media）里 `short_key` 占约三成时间，缓存后消失。
# 有界（最近用到的 8192 个，约 1 MB），不会随会话长度增长。
short_key = functools.lru_cache(maxsize=8192)(messages.short_key)


def for_agent(obj: Any) -> Any:
    """返回值交给 Agent 前的两处形态调整（只动消息条目，其余原样）：

    - `msg_key` / `ref_msg_key` 换成短键（`messages.short_key`）：完整键约 80 字符、短键约 22；
      收到短键时 `store.resolve_msg_key` 换回完整键，所以交回给任何工具都能用。
    - 带 `msg_key` 的条目在 `time` / `ts` 后面补一个 `when`（本机时间，到分钟）：只有 unix 秒时
      模型要自己换算日期，评测里出现过为此去找 Bash 的情况。
    """
    # 标量（字符串 / 数字 / None）不下钻：预算判定每次整份渲染都要走这里，逐个标量调一次函数
    # 是 profiling 里 `for_agent` 的主要开销（500 keys 的 get_message_media 一次约 70 万次调用）。
    if isinstance(obj, list):
        return [for_agent(x) if isinstance(x, (dict, list)) else x for x in obj]
    if not isinstance(obj, dict):
        return obj
    is_msg = isinstance(obj.get("msg_key"), str)
    out: dict[str, Any] = {}
    for k, v in obj.items():
        if k in ("msg_key", "ref_msg_key") and isinstance(v, str):
            out[k] = short_key(v)
            continue
        out[k] = for_agent(v) if isinstance(v, (dict, list)) else v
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


def body_len(item: dict) -> int:
    """条目 `content` 的码点数；没有字符串正文返回 0（分段续读的「总长」口径）。"""
    text = item.get("content")
    return len(text) if isinstance(text, str) else 0


def clip_content(item: dict, start: int, end: int | None = None) -> dict:
    """条目的 `content` 取 `[start:end]`（Unicode 码点），并在后面补 `content_range: [起, 止, 总]`；
    整条原样给出（`start == 0` 且取到末尾）或没有字符串正文时返回原对象。各段首尾相接即原文。"""
    text = item.get("content")
    if not isinstance(text, str):
        return item
    start = min(start, len(text))
    stop = len(text) if end is None else min(end, len(text))
    if start == 0 and stop == len(text):
        return item
    out: dict[str, Any] = {}
    for k, v in item.items():
        out[k] = text[start:stop] if k == "content" else v
        if k == "content":
            out["content_range"] = [start, stop, len(text)]
    return out


def cut_first_body(seg_len: int, start: int, build_cut: Callable[[int], Any]) -> int:
    """起点那条正文自己放不下时的按码点切分：返回最大的截止码点 `seg_end`（`start < seg_end`），
    使 `build_cut(seg_end)`——该条只给 `[start, seg_end)` 一段的**完整响应**——放得下（再紧也至少多给 1 个码点）。
    `seg_len` 是正文总码点数，`start` 是已给出的字符数（游标续读）；调用方先判「放不下且 `seg_len - start > 1`」。"""
    (take,) = fit_axes((Axis(seg_len - start, 1, 1),), lambda c: build_cut(start + c[0]))
    return start + take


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


def within_budget(obj: Any, *, token_budget: int | None = None,
                  char_budget: int | None = None) -> bool:
    """整份响应（`for_agent` + 紧凑 JSON，即最终发给 Agent 的形态）是否在预算内——`fit_axes` 的判据。"""
    tb, cb = _budgets(token_budget, char_budget)
    text = _serialized_agent_json(obj)
    return len(text) <= cb and est_tokens(text) <= tb


def fit_budget(items: list[dict], *, newest_first: bool,
               envelope: dict | None = None,
               token_budget: int | None = None,
               char_budget: int | None = None) -> int:
    """从最该留的一头（最新 / 排名最前）起累计条目体积，token 或字符超出预算就停，返回能留下
    的条数；至少留一条（单条本身超预算也照给，宁可大也不给空结果）。按 Agent 实际收到的形态估。

    口径：**偏保守、不偏小**——每条按「自己的紧凑 JSON 的估 token 向上取整 + 1 个逗号」累加，
    取整和逗号让它比整份序列化多算约 1–2 token / 条（不超预算是保证，恰好用满不是）；`envelope`
    给全顶层字段（含截断时才有的 hint / next_* ）才算得准——没给的字段不在账里，调用方要留够余量
    或改走 `fit_axes`（按整份响应判定）。"""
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


@dataclass(frozen=True)
class Axis:
    """预算裁剪的一个前缀轴：最多 `size` 条、每条价值 `weight`（正整数）、至少保留 `min_keep` 条。"""

    size: int
    weight: int
    min_keep: int = 0

    def __post_init__(self) -> None:
        if self.weight < 1:
            raise ValueError("Axis.weight 必须是正整数（最优解的剪枝与并列判定依赖它）")


def _last_true(lo: int, hi: int, pred: Callable[[int], bool]) -> int:
    """`pred` 在 `[lo, hi]` 上单调（真…真假…假）且 `pred(lo)` 为真时，返回最大的真点。
    从 `lo` 起倍增探测再二分：答案离 `lo` 越近判定越少（扫描前沿时相邻两步的答案相差很小）。"""
    step, good = 1, lo
    while good < hi:
        probe = min(good + step, hi)
        if pred(probe):
            good, step = probe, step * 2
        else:
            hi = probe - 1
            break
    while good < hi:
        mid = (good + hi + 1) // 2
        if pred(mid):
            good = mid
        else:
            hi = mid - 1
    return good


def fit_axes(axes: Sequence[Axis], render: Callable[[tuple[int, ...]], Any], *,
             token_budget: int | None = None,
             char_budget: int | None = None) -> tuple[int, ...]:
    """在多轴连续前缀之间按价值权重做**精确最优**裁剪，返回各轴保留条数。

    `render(counts)` 必须返回该组保留条数下的完整响应对象；本函数用最终发给 Agent 的形态
    （`for_agent` + 紧凑 JSON）做唯一判据，绝不估算近似尺寸。目标函数：各轴 `weight × 条数`
    之和最大；并列时按轴顺序依次优先保留更多前缀（主内容轴 > 辅助轴 > 未答键）。
    `min_keep` 全部保留（主内容轴至少 1 条）；预算再紧也返回这组最小保留。

    **可行性不随条数全局单调**：只要某轴没留全，响应里就多出 `truncated` / `hint` /
    `omitted_*` / `next_cursor` 这些元数据；它们可能比少放的那几条还长（375 个未命中键全放得下，
    少放 1 个反而超预算）。所以不能直接对条数做二分。算法分三步：

    1. 先判**全量**（各轴留全）：放得下就是最优——权重全正，任何别的组合得分都更低。
    2. 否则每个轴只有两种形态：留全（`c = size`）或没留全（`min_keep ≤ c < size`）。按形态
       把搜索空间划成至多 `2^轴数` 个**区域**；区域内元数据的结构固定，只剩计数的位数与
       omitted 列表的长度随条数变化。
    3. 区域内可行性对各轴条数单调（少留一条只会更短）——前提是 `render` 满足：**多省略一条
       新增的元数据不长于那一条自己的序列化**（省略键 / 计数位数都远短于被省的条目；真实渲染器
       `get_message_media` / `get_message_parts` 在 `tests/test_mcp_budget.py` 里用随机数据与
       穷举参考实现逐一核对）。区域内用扫描前沿找最优，区域间按上界排序并剪枝。

    判定次数：全量 1 次 + 每个区域 O(各轴长度之和) 级（2 轴前沿扫描 O(size0 + size1)，
    3 轴枚举首轴再扫后两轴 O(size0 × (size1 + size2))，上界剪枝再减）；每次判定一次完整序列化。
    判定结果按条数向量缓存，内存只多存布尔值。
    """
    if not axes:
        return ()
    tb, cb = _budgets(token_budget, char_budget)
    sizes = tuple(max(0, a.size) for a in axes)
    weights = tuple(a.weight for a in axes)
    mins = tuple(min(max(0, a.min_keep), s) for a, s in zip(axes, sizes))
    n = len(axes)
    cache: dict[tuple[int, ...], bool] = {}

    def fits(counts: tuple[int, ...]) -> bool:
        ok = cache.get(counts)
        if ok is None:
            ok = cache[counts] = within_budget(render(counts), token_budget=tb, char_budget=cb)
        return ok

    def key(counts: tuple[int, ...]) -> tuple[int, ...]:
        return (sum(w * c for w, c in zip(weights, counts)), *counts)

    if fits(sizes):
        return sizes

    # 每个轴的形态：留全（c == size），或没留全（mins ≤ c ≤ size-1，仅当 mins < size）。
    modes = [[(s, s)] + ([(m, s - 1)] if m < s else []) for m, s in zip(mins, sizes)]
    regions = [(tuple(lo for lo, _ in combo), tuple(hi for _, hi in combo))
               for combo in itertools.product(*modes)]
    regions = [r for r in regions if r[1] != sizes]            # 全量已判过（不可行）
    regions.sort(key=lambda r: key(r[1]), reverse=True)

    best: tuple[int, ...] | None = None
    best_key: tuple[int, ...] | None = None

    def consider(cand: tuple[int, ...]) -> None:
        nonlocal best, best_key
        k = key(cand)
        if (best_key is None or k > best_key) and fits(cand):
            best, best_key = cand, k

    def dominated(upper: tuple[int, ...]) -> bool:
        """`upper` 逐轴不小于子空间里的每个候选；权重全正 ⇒ 它的 key 也不小于它们的 key。"""
        return best_key is not None and key(upper) <= best_key

    def search_box(lo: tuple[int, ...], hi: tuple[int, ...]) -> None:
        """区域 `[lo, hi]`（逐轴闭区间）里找最优；调用前已确认 `fits(lo)`，区域内单调。"""
        if n == 1:
            consider((_last_true(lo[0], hi[0], lambda c: fits((c,))),))
            return

        def descend(i: int, prefix: tuple[int, ...]) -> None:
            if i == n - 2:                       # 最后两轴：沿可行前沿扫描
                lo_a, lo_b, hi_b = lo[i], lo[i + 1], hi[i + 1]
                if not fits(prefix + (lo_a, lo_b)):
                    return
                a = _last_true(lo_a, hi[i], lambda c: fits(prefix + (c, lo_b)))
                b = lo_b
                while a >= lo_a:
                    if dominated(prefix + (a, hi_b)):
                        break
                    # 前沿随 a 减小单调不降：从上一步的 b 起接着往上找
                    b = _last_true(b, hi_b, lambda c, a=a: fits(prefix + (a, c)))
                    consider(prefix + (a, b))
                    a -= 1
                return
            for c in range(hi[i], lo[i] - 1, -1):
                if dominated(prefix + (c,) + hi[i + 1:]):
                    break
                if fits(prefix + (c,) + lo[i + 1:]):
                    descend(i + 1, prefix + (c,))

        descend(0, ())

    for lo, hi in regions:
        if dominated(hi) or not fits(lo):
            continue
        search_box(lo, hi)
    return best if best is not None else mins
