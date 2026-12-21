"""检索与长任务用例：关键词/统一检索、上下文、向量构建与任务查询。"""
from __future__ import annotations

import base64
import functools
import json
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from .. import account as acc_mod
from .. import errors, messages, retrieval, search, store, tasks, vector
from . import _core
from ._core import (DEGRADE_EFFECT, LIMIT_SEMANTIC, NeedConfirm,
                    _refresh_roster, to_accounts)

# 返回完整正文的工具要有上界：只夹下界时 `limit=10**8` 会在体积预算之前把全部命中的正文读进内存。
# 整秒补全那次内部查询（`1 << 31`）是有意不设限的，见 search_history。
LIMIT_HISTORY = (1, 1000)

# ---- 复合游标（ADR-0005）：同一秒 / 一整分钟超出体积预算时，在秒中间切页并续读 ----
_CURSOR_TAG = "h1."
_INT64 = (-(1 << 63), (1 << 63) - 1)
_MAX_OFFSET = 1 << 31


@dataclass(frozen=True)
class Position:
    """时间线全序键 `(ts, local_id, msg_key)`（与 `retrieval._neighbours` 同一排序）+ 这条消息
    正文**已给出的字符数**（Unicode 码点；0 = 整条都还没给）。游标语义是「下一个要给的位置（含）」。"""
    ts: int
    local_id: int
    msg_key: str
    offset: int = 0

    @property
    def key(self) -> tuple[int, int, str]:
        return (self.ts, self.local_id, self.msg_key)


def encode_cursor(pos: Position) -> str:
    raw = json.dumps([pos.ts, pos.local_id, pos.msg_key, pos.offset],
                     ensure_ascii=False, separators=(",", ":"))
    return _CURSOR_TAG + base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str, account: str) -> Position:
    """游标 → 位置。不是 `encode_cursor` 编出来的形状、账号不符、类型或值域不对、键不是键或与 `local_id`
    对不上，一律报参数错误（不抛裸异常，也不回显游标内容）。

    **不绑定** query / contact / 工具（游标里没有它们，格式也因此保持向后兼容）：把别处的游标用在别的查询上
    不报错，只是从该位置起读——游标的作用域是调用方的责任（TOOLS.md「cursor」）。"""
    try:
        if not cursor.startswith(_CURSOR_TAG):
            raise ValueError
        body = cursor[len(_CURSOR_TAG):]
        ts, local_id, msg_key, offset = json.loads(
            base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode())
        if (type(ts) is not int or not _INT64[0] <= ts < _INT64[1]
                or type(local_id) is not int or not 0 <= local_id <= _INT64[1]
                or type(offset) is not int or not 0 <= offset < _MAX_OFFSET
                or not isinstance(msg_key, str) or msg_key.split("|", 1)[0] != account):
            raise ValueError
        msg_key.encode()                         # 孤立代理字符绑不进 SQLite
        parts = messages.split_key(msg_key)      # 位置必须与它指的那条消息自洽：`local_id` 就是键里那一段
        if parts is None or parts.local_id != local_id:
            raise ValueError
    except (ValueError, TypeError, UnicodeError):    # 含 binascii.Error / JSONDecodeError
        raise errors.SearchInputError(
            "cursor 无效：请原样传上一页返回的 next_cursor（账号与其余参数都要和上一页一致）",
            hint="从第一页重新翻：不传 cursor 即可") from None
    return Position(ts, local_id, msg_key, offset)


def _one_connection(fn: Callable[..., Any]) -> Callable[..., Any]:
    """一次检索会开 3–5 次索引库（名册刷新、正文检索、派生文本、会话命中统计），每次 `store.connect`
    都重跑 DDL 自愈与迁移检查（约 1.2 ms）。包一层 `store.shared_connection()`：期间 `store.open()`
    共用一条连接，事务语义不变（见 `store.shared_connection`）。向量检索自己带扩展开连接，不在其内。"""
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with store.shared_connection():
            return fn(*args, **kwargs)
    return wrapper


def _add_chat_names(ctx, res: dict) -> bool:
    """MCP 用：给检索结果的顶层补 `chats` = {chat_id: 显示名}，含这批命中出现过的会话与
    `chat_hits`（`_add_chat_hits`）里列出的会话，省得 Agent 回答「是哪个群」时再调一次工具。
    被拒会话本来就不在命中里（`chat_hits` 同样在 SQL 里排除了它们），这里只看这两处，不会带出它们。

    取名是**富化**（与 `semantic_search` 同一口径）：读不了 contact.db 时名字回落成 chat_id，
    检索的数据源是本地索引，不该因为取名失败而整个失败。返回「有没有回落」，调用方在收完降级说明
    后用 `_note_roster_fallback` 补自证。"""
    cids = list(dict.fromkeys([h["chat_id"] for h in res.get("hits", []) if h.get("chat_id")]
                              + list(res.get("chat_hits", {}))))
    res["chats"], fell_back = _lookup_names(ctx, cids)
    return fell_back


def _lookup_names(ctx, cids: list[str]) -> tuple[dict[str, str], bool]:
    """批量取名，保留首命中顺序。返回值第二项指示是否需要补报名册降级。"""
    if not cids:
        return {}, False
    try:
        return ctx.reader.display_names(cids), False
    except errors.SchemaDrift:  # reader 已记下漂移，随 ctx.degradations() 输出
        return {c: c for c in cids}, False
    except (errors.AgentWeChatError, sqlite3.Error):
        return {c: c for c in cids}, True


def _add_chat_hits(res: dict, query: str, *, account: str, after_ts: int | None = None,
                   before_ts: int | None = None, deny: frozenset[str] = frozenset()) -> None:
    """MCP 用：不限会话的关键词检索，顶层补各会话的命中条数 `chat_hits`（覆盖**全部**命中、
    不止本页）与 `chats_complete`——一次调用答「哪些会话提到了 X」。口径与上限见
    `search.chat_hit_counts`；不完整（扫描触顶或会话太多）时给 `hint` 说清楚怎么继续，
    会话被截掉的个数放 `chat_hits_omitted`：不完整（`chats_complete` 为 false）时恒有这个键，
    扫描触顶、总数未知时值为 null。`hint` 追加在已有的之后，不覆盖。"""
    cnt = search.chat_hit_counts(query, account=account, after_ts=after_ts,
                                 before_ts=before_ts, exclude_chats=deny)
    res["chat_hits"], res["chats_complete"] = cnt["chat_hits"], cnt["complete"]
    if cnt["omitted_chats"] or not cnt["complete"]:
        res["chat_hits_omitted"] = cnt["omitted_chats"]
    if not cnt["complete"]:
        messages.append_hint(res, "各会话命中数不完整（统计超限或索引不完整）："
                                  "用 contact 限定会话、缩小时间窗或换更具体的检索词再查")


def trim_chat_names(res: dict) -> None:
    """只保留预算内的命中和完整统计（`chat_hits`）所引用的会话名。`chats` / `hits` / `chat_hits`
    三者的对应关系是本模块（`_add_chat_names` / `_add_chat_hits`）定的，截断后的收口也放在这里。"""
    if "chats" in res:
        shown = {h.get("chat_id") for h in res["hits"]} | set(res.get("chat_hits", ()))
        res["chats"] = {c: n for c, n in res["chats"].items() if c in shown}


def _note_roster_fallback(res: dict) -> None:
    """名字回落成 chat_id 要**自证**（同 `semantic_search`）：no-key 时 reader 在解密前就抛了，
    `ctx.degradations()` 里不会有 roster 那条。"""
    if not any(d["capability"] == "roster" for d in res["degraded"]):
        res["degraded"].append({"capability": "roster", "effect": DEGRADE_EFFECT["roster"]})


def _position_of(h: dict) -> tuple[int, int, str]:
    """命中的时间线全序键：同秒内的顺序由 `(local_id, msg_key)` 定，不依赖 SQL 的并列顺序。"""
    return (h.get("ts") or 0, h.get("local_id") or 0, h.get("msg_key") or "")


def _history_page(query: str, chat_id: str | None, account: str, deny: frozenset[str],
                  lim: int, before_ts: int | None, pos: Position | None
                  ) -> tuple[dict, list[dict], bool]:
    """整秒为界的一页命中（新→旧，位置全序）。返回 `(search 的结果壳, hits, more)`。

    页尾那一秒被 `lim` 切开时整秒取全（可超过 `lim`；MCP 再按体积预算切，见 ADR-0005）；
    `more` 答「还有没有更早的命中」。`pos`（复合游标）：先取该秒位置 ≤ pos 的剩余命中，
    再接更早的秒；`before_ts` 与 `pos` 不同时给。"""
    def run(limit: int, **window: int | None) -> dict:
        return search.search(query, chat_id=chat_id, limit=limit, account=account,
                             exclude_chats=deny, **window)

    everything = _core.clamp_limit(1 << 31)        # 整秒补全那次内部查询有意不设限
    seed: list[dict] = []
    shell: dict | None = None
    upper = before_ts
    if pos is not None:
        shell = run(everything, after_ts=pos.ts, before_ts=pos.ts + 1)
        seed = [h for h in shell["hits"] if _position_of(h) <= pos.key]
        upper = pos.ts
    older: list[dict] = []
    if len(seed) <= lim:
        fetched = run(lim + 1 - len(seed), before_ts=upper)
        shell = shell or fetched
        older = fetched["hits"]
    page = sorted(seed + older, key=_position_of, reverse=True)
    more = len(page) > lim
    if more and page[lim].get("ts") == page[lim - 1].get("ts") is not None:
        t = page[lim]["ts"]                    # 页尾那一秒被 limit 切开：整秒取全
        second = ([h for h in page if h.get("ts") == t] if pos is not None and t == pos.ts
                  else run(everything, after_ts=t, before_ts=t + 1)["hits"])
        page = ([h for h in page if (h.get("ts") or 0) > t]
                + sorted(second, key=_position_of, reverse=True))
        # 补全 t 秒后重新判断是否真有 < t 的更早命中，避免末尾多吐一次虚假 next_before_ts
        more = bool(run(1, before_ts=t)["hits"])
    else:
        page = page[:lim]                      # 边界落在整秒上（或本来就取尽了）
    assert shell is not None
    return shell, page, more


@_one_connection
def search_history(query: str, contact: str | None = None, limit: int = 20,
                   account: str | None = None, before_ts: int | None = None, *,
                   cursor: str | None = None,
                   deny: frozenset[str] = frozenset(),
                   whole_second: bool = False,
                   with_chats: bool = False) -> dict | NeedConfirm:
    """hits 的 `sender_name` 来自名册（`search.py:13`），而 `_refresh_roster` 吞掉漂移——
    所以降级说明必须随结果带出去（Ruling 13），否则显示名**静默**回落成 wxid。

    `deny`：读取范围（MCP 入口传 `AGENT_WECHAT_DENY`，CLI 不传）。点名的会话被拒就报错，
    不限会话时在 SQL 里排除（limit 仍填得满）。

    `whole_second`（MCP 翻页用，同 `recent_messages`）：每一页都以整秒为界。多取一条只为看出
    页尾那一秒是否被 limit 切开——切开了就把这一秒的命中全部取回（可能超过 limit），并在
    `more` 里答「还有没有更早的」；于是下一页传「本页最早一条的秒」既不重复也不漏。命中在同一秒内
    按 `(local_id, msg_key)` 降序，顺序确定。

    `cursor`（只与 `whole_second` 一起用，优先于 `before_ts`）：复合游标（`encode_cursor`），
    从该位置（含）起往更早读；同一秒的命中多到 MCP 的体积预算放不下时用它在秒中间续读
    （ADR-0005）。命中里的 `ts` / `local_id` / `msg_key` 是 MCP 编下一个游标的依据。

    `with_chats`（MCP 用，CLI 不传）：不限会话时顶层补 `chats`（见 `_add_chat_names`）；第一页
    （`before_ts` 与 `cursor` 都为空）另补 `chat_hits` / `chats_complete`（见 `_add_chat_hits`），
    限定会话时补顶层 `chat_id`，入口据此不必在每条命中里重复它。"""
    ctx = _core.ChatContext(account)
    pos = None
    cursor = cursor or None          # 空串当作没给（模型常把没用的参数填成 ""）
    if cursor is not None:
        if not whole_second:
            raise errors.SearchInputError("cursor 只用于分页入口（MCP search_history）")
        pos = decode_cursor(cursor, ctx.account)
        before_ts = None       # 游标已含位置：以它为准，调用方沿用首页的 before_ts 也无妨
    chat_id = ctx.resolve_optional(contact, deny=deny)
    if isinstance(chat_id, NeedConfirm):
        return chat_id
    retrieval.ensure_allowed(chat_id, deny, shown=contact)
    _refresh_roster(ctx)
    lim = _core.clamp_limit(limit, LIMIT_HISTORY)
    if whole_second:
        res, hits, more = _history_page(query, chat_id, ctx.account, deny, lim, before_ts, pos)
        res["hits"], res["total"], res["more"] = hits, len(hits), more
        if pos is not None and pos.offset and hits and hits[0].get("msg_key") == pos.msg_key:
            res["offset"] = pos.offset         # 游标指向的那条正文已给出的字符数
    else:
        res = search.search(query, chat_id=chat_id, limit=lim, account=ctx.account,
                            before_ts=before_ts, exclude_chats=deny)
    fell_back = False
    if with_chats:
        if chat_id:
            res["chat_id"] = chat_id
        else:
            if before_ts is None and pos is None:
                _add_chat_hits(res, query, account=ctx.account, deny=deny)
            fell_back = _add_chat_names(ctx, res)   # 先取名、后收降级：取名漂移的说明也要带出去
    res["degraded"] = [*res.get("degraded", []), *ctx.degradations()]   # EA-013：合并 FTS 降级说明
    if fell_back:
        _note_roster_fallback(res)
    return res


LIMIT_RETRIEVAL = (1, retrieval.MAX_LIMIT)
# 语义检索可翻到的范围：offset + limit ≤ 它（sqlite-vec 一次 KNN 的 k 硬上限；越界由
# `vector.semantic_search` 报错）。入口截断后给不给 next_offset 据它判（`semantic_after_truncation`）。
SEMANTIC_WINDOW = vector.K_MAX


@dataclass(frozen=True)
class SemanticPage:
    """语义检索结果被入口截短之后的翻页答复：`next_offset` 为 None = 下一页取不了（会越过
    `SEMANTIC_WINDOW`）；`hint` 是给调用方的一句下一步。"""
    next_offset: int | None
    hint: str


def semantic_after_truncation(*, offset: int, shown: int, limit: int) -> SemanticPage:
    """入口（MCP 的体积预算）只给出了前 `shown` 条时，下一页能不能接着取、提示说什么。

    下一页照**原 limit**（按 `LIMIT_SEMANTIC` 夹紧后的值，与用例取数同口径）从 `offset + shown`
    取：`offset + shown + limit` 越过窗口就会被向量层拒掉，那时不给 `next_offset`，提示换路。
    截断本身（留几条）是入口的渲染决定，这里只答截断之后的业务问题。"""
    nxt = offset + shown
    if nxt + _core.clamp_limit(limit, LIMIT_SEMANTIC) <= SEMANTIC_WINDOW:
        return SemanticPage(nxt, "结果过大，已截断：传 offset=next_offset 续读，或调小 limit")
    return SemanticPage(None, "结果过大，已截断：已到语义检索可翻页的上限，调小 limit 或用 search_history 穷举")


@_one_connection
def search_messages(query: str, *, contact: str | None = None,
                    account: str | None = None,
                    after_ts: int | None = None, before_ts: int | None = None,
                    limit: int = 20, mode: str = "hybrid",
                    with_chats: bool = False) -> dict | NeedConfirm:
    """Phase 05 统一检索（关键词 / 语义 / RRF 融合）。返回**片段 + msg_key**。

    `with_chats`（MCP 用，CLI 不传）：不限会话时顶层补 `chats`（见 `_add_chat_names`），`keyword` / `hybrid`
    另补 `chat_hits` / `chats_complete`（见 `_add_chat_hits`，按时间窗；`semantic` 没有「全部命中」的概念，
    不补）；限定会话时只补顶层 `chat_id`，入口据此不必在每条命中里重复它。"""
    ctx = _core.ChatContext(account)
    # retrieval.search_messages 自己按 AGENT_WECHAT_DENY 过滤/拒读；这里同步用来过滤歧义候选。
    denied = retrieval.denied_chat_ids()
    chat_id = ctx.resolve_optional(contact, deny=denied)
    if isinstance(chat_id, NeedConfirm):
        return chat_id
    # 显式给出被拒会话时在入口就拒，且错误只回显用户输入；也避免为注定失败的一次调用
    # 去刷新名册（会解密 contact.db 并可能写入名册缓存）。
    retrieval.ensure_allowed(chat_id, denied, shown=contact)
    _refresh_roster(ctx)
    res = retrieval.search_messages(
        query, account=ctx.account, chat_id=chat_id,
        after_ts=after_ts, before_ts=before_ts,
        limit=_core.clamp_limit(limit, LIMIT_RETRIEVAL), mode=mode)
    fell_back = False
    if with_chats:
        if chat_id:
            res["chat_id"] = chat_id        # 限定会话：只在顶层给一次（同 search_history），命中里不再重复
        else:
            if mode in ("keyword", "hybrid"):
                _add_chat_hits(res, query, account=ctx.account, after_ts=after_ts,
                               before_ts=before_ts, deny=denied)
            fell_back = _add_chat_names(ctx, res)
    res["degraded"] = [*res.get("degraded", []), *ctx.degradations()]
    if fell_back:
        _note_roster_fallback(res)
    return res


def message_context(msg_key: str | None = None, *, contact: str | None = None,
                    before: int = 2, after: int = 2,
                    account: str | None = None, at: str | None = None,
                    cursor: str | None = None) -> dict | NeedConfirm:
    """Phase 05 第二阶段：按 `msg_key` 取完整原文与同会话上下文。

    也可改按 `at`（`YYYY-MM-DD HH:MM`，本机时间）定位那一分钟里该会话的每一条消息
    （`retrieval.get_context_at`，要求给 contact）；`msg_key` 与 `at` 二选一。

    `cursor`（MCP 续取用，ADR-0005）：复合游标，**必须与首次调用同一个 `msg_key` / `at`**。续读页不再给
    `before` 邻居；按 `at` 时从游标位置起取这一分钟剩下的目标（上限 `AT_MAX_ANCHORS`，还有则给顶层
    `next_anchor`）；按 `msg_key` 时游标指向这条消息正文已给出的字符数。结果顶层的 `offset` 是游标里的
    字符偏移（无游标不出现），入口据此从该条正文的那个位置继续给。"""
    msg_key, at, cursor = msg_key or None, at or None, cursor or None   # 空串当作没给（模型常把没用的参数填成 ""）
    if (msg_key is None) == (at is None):
        raise errors.SearchInputError(
            "msg_key 与 at 必须二选一" + ("（两个都给了）" if msg_key else "（两个都没给）"),
            hint="有 msg_key（search_* 或非文字消息给的）就传 msg_key；文字消息没有键，"
                 "传 at=它的 when（带完整日期，YYYY-MM-DD HH:MM）")
    if contact is not None and not contact.strip():
        raise errors.SearchInputError(
            "contact 不能为空",
            hint="按 msg_key 查时 contact 用来校验归属；按 at 查时用来限定会话")
    if not store.DB_PATH.exists():
        raise errors.IndexMissing("本地索引还不存在", hint="请先运行一次导出")
    ctx = _core.ChatContext(account)
    pos = decode_cursor(cursor, ctx.account) if cursor is not None else None
    # retrieval.get_context / get_context_at 自己按 AGENT_WECHAT_DENY 拒读；候选同步过滤。
    chat_id = (ctx.resolve(contact, deny=retrieval.denied_chat_ids())
               if contact is not None else None)
    if isinstance(chat_id, NeedConfirm):
        return chat_id
    if isinstance(chat_id, str):
        # 显式给出被拒会话时在入口就拒，且错误只回显用户输入（不把 row 的规范/退化 id 写出去）
        retrieval.ensure_allowed(chat_id, retrieval.denied_chat_ids(), shown=contact)
    if at is not None:
        if not chat_id:
            raise errors.SearchInputError("按 at 定位必须给 contact",
                                          hint="at 只在一个会话里找：传 contact")
        res = retrieval.get_context_at(chat_id, at, account=ctx.account, before=before,
                                       after=after, resume=pos.key if pos else None)
        first = next((m for m in res["messages"] if m.get("target")), None)
        if pos is not None and first is not None and first["msg_key"] == pos.msg_key:
            res["offset"] = pos.offset        # 偏移只属于游标指的那条（同 search_history / recent_messages）
        return res
    assert msg_key is not None
    try:
        res = retrieval.get_context(msg_key, account=ctx.account,
                                    before=0 if pos else before, after=after)
    except errors.ScopeDenied:
        if chat_id is not None:
            # contact 已在上面的 ensure_allowed 过关，这里被拒的只可能是 msg_key 所属的
            # **另一个**被拒会话——按「不属于该联系人」答，不泄露它的规范 chat_id。
            raise errors.DataNotFound(
                "msg_key 不属于该联系人",
                hint="核对 contact 是否就是该 msg_key 所属的会话") from None
        raise errors.ScopeDenied(
            "该消息所属会话不在读取范围内（AGENT_WECHAT_DENY）",
            hint="从 AGENT_WECHAT_DENY 里去掉它，或改用其它会话") from None
    # 按 chat_md5 比：索引里的会话名可能退化成 `md5:<hex>`，而 contact 解析出的是真名
    if chat_id and messages.chat_md5(res["chat_id"]) != messages.chat_md5(chat_id):
        raise errors.DataNotFound(
            "msg_key 不属于该联系人",
            hint="核对 contact 是否就是该 msg_key 所属的会话")
    if pos is not None:
        if pos.msg_key != res["msg_key"]:
            raise errors.SearchInputError(
                "cursor 不属于这条 msg_key", hint="续取要带首次调用的同一个 msg_key，cursor 原样用上一页的 next_cursor")
        res["offset"] = pos.offset
    return res


def semantic_search(query: str, contact: str | None = None, limit: int = 10,
                    account: str | None = None, offset: int = 0, *,
                    deny: frozenset[str] = frozenset(),
                    max_distance: float | None = None) -> dict | NeedConfirm:
    """同 search_history：hits 的 `display` 也由名册富化（Ruling 13）；`deny` 同 search_history
    （不限会话时下推进 KNN）。`offset + limit` 的上限与 `max_distance` 的校验在
    `vector.semantic_search`（与 sqlite-vec 的 k 上限同处）。"""
    ctx = _core.ChatContext(account)
    chat_id = ctx.resolve_optional(contact, deny=deny)
    if isinstance(chat_id, NeedConfirm):
        return chat_id
    retrieval.ensure_allowed(chat_id, deny, shown=contact)
    _refresh_roster(ctx)
    lim = _core.clamp_limit(limit, LIMIT_SEMANTIC)
    # 多取 1 条探「后面还有没有」（页取满了才需要；`offset + limit` 已到向量层上限时探不了，也翻不了页）。
    # 探到了就给 `next_offset`：与 search_history 的 `next_before_ts` 同一立场——有下一页才给。
    probe = 1 if offset + lim < SEMANTIC_WINDOW else 0
    res = vector.semantic_search(query, chat_id=chat_id, limit=lim + probe,
                                 account=ctx.account, offset=offset, exclude_chats=deny,
                                 max_distance=max_distance, page_size=lim)
    hits = res.get("hits", [])
    if len(hits) > lim:
        hits = res["hits"] = hits[:lim]
        res["total"] = lim
        res["next_offset"] = offset + lim
    # 同一页可能命中几十个不同会话，复用关键词检索的批量取名和离线回退。
    names, fell_back = _lookup_names(ctx, list(dict.fromkeys(h["chat_id"] for h in hits)))
    for h in hits:
        h["display"] = names[h["chat_id"]]
    # 向量层自己的降级（ANN 没用上的原因）在前，名册的在后
    res["degraded"] = [*res.get("degraded", []), *ctx.degradations()]
    if fell_back:
        _note_roster_fallback(res)
    return res


def start_vector_build(accounts: list[str] | None, rebuild: bool) -> str:
    """登记向量索引长任务。accounts=None 表示全部账号（core 复数语义）。

    进度口径：`rows` = 本轮已嵌入行数（vector.build_index 的 progress 回调），
    结束时补 `skipped`（本轮按规则跳过的行数）并用返回值覆盖 `rows` 为终值。
    """
    def _run(tid: str) -> int:
        res = vector.build_index(accounts=accounts, rebuild=rebuild,
                                 progress=lambda n: tasks.update(tid, rows=n))
        tasks.update(tid, skipped=res["skipped_this_run"])
        return res["embedded_this_run"]

    # 任务元数据沿用单数 account 字段（tasks.json 已发布格式）：单账号写该账号、
    # 全部账号写 None。多账号列表不是 wire 层能产生的形态（本层只翻译出这两种）。
    single_account = accounts[0] if accounts and len(accounts) == 1 else None
    return tasks.start("vector", _run, account=single_account, rebuild=rebuild)


def ensure_indexed_account(account: str) -> None:
    """向量构建的显式账号校验：看**本地索引里有没有该账号的消息**（向量构建只读索引）。

    不看微信账号目录（`account.resolve_account`）：换机只拷了索引、或微信已退出该账号时，
    索引里的消息照样能嵌；反过来目录在、索引里一条都没有，构建什么都不嵌。MCP
    `build_vector_index` 与 CLI `vector-build --account` 共用这一份。只读，不建库。
    """
    if not store.DB_PATH.exists():
        raise errors.IndexMissing("本地索引还不存在", hint="先导出聊天记录，再构建向量索引")
    try:
        with store.open_readonly() as con:
            found = con.execute("SELECT 1 FROM messages WHERE account=? LIMIT 1",
                                (account,)).fetchone()
    except sqlite3.Error as exc:
        raise store.index_unavailable(exc) from exc
    if not found:
        raise errors.AccountNotFound(
            f"索引里没有账号 {account} 的消息",
            hint="核对账号目录名（形如 wxid_xxx_abcd）；该账号还没导出过就先导出；"
                 "省略账号即索引全部账号")


def build_vector_index(account: str | None = None, rebuild: bool = False) -> dict:
    """注意 account 语义与其它工具相反：省略表示索引**全部**账号（见 TOOLS.md §7）。

    翻译边界：wire 层的 `account`（单数，None = 全部）经 `to_accounts` 翻成 core 的
    `accounts`（复数列表，None = 全部，[] = 一个都不索引）。wire 语义一字不动。

    调用同模块的 `start_vector_build`：任务登记是本体，入口只负责参数翻译与校验。
    """
    account = _core.norm_text("account", account)      # 空串不是「全部账号」
    if account:
        # 显式账号先校验（与其它工具一致：不存在就报错）——否则 `account="typo"` 会登记一条
        # 什么都不嵌的任务正常结束，调用方以为建好了。
        ensure_indexed_account(account)
    elif not store.DB_PATH.exists():
        # 省略账号同样不能静默登记一条建空库的任务（文档承诺「索引还不存在时报错」）。
        raise errors.IndexMissing("本地索引还不存在", hint="先导出聊天记录，再构建向量索引")
    return {"task_id": start_vector_build(to_accounts(account), rebuild),
            "status": "running"}


def task_status(task_id: str | None = None) -> dict | list:
    return tasks.status(task_id)


# ---------- 按账号判索引状态 ----------

NO_INDEX = "no_index"                      # 索引库文件不存在
UNAVAILABLE = "unavailable"                # 存在但读不出来（损坏 / 迁移失败 / 被占用）
ACCOUNT_NOT_IMPORTED = "account_not_imported"   # 索引可读，但这个账号一条记录都没有
BUILDING = "building"                      # 这个账号的导出 / 同步正在进行
INCOMPLETE = "incomplete"                  # 最近一次同步没完整完成
IMPORTED = "imported"                      # 该账号已有记录（0 命中就是真的没有匹配）

# 会往 `messages` 里写的任务种类（见 `tasks.claim` / `tasks.start` 的调用点）
_BUILD_KINDS = frozenset({"export", "cli_export", "sync"})


@dataclass(frozen=True)
class IndexState:
    state: str
    account: str | None = None
    detail: str = ""                       # unavailable 的成因 / incomplete 的同步状态
    task_id: str | None = None             # building 时在跑的任务
    other_accounts: int = 0                # account_not_imported 时索引里另有几个账号有记录

    def note(self, *, export: str, tasks: str) -> dict:
        """0 命中时附在信封里的 `index_state` + `hint`；`imported`（真没有匹配）回空 dict。

        `export` / `tasks` 是入口各自的命令名（MCP 的工具名、CLI 的子命令）：文案是入口专属的，
        用例只给状态，文案里的命令名由入口填（同 `IndexMissing` 的入口后缀约定）。"""
        who = f"账号 {self.account}" if self.account else "本地索引"
        if self.state == NO_INDEX:
            hint = f"本地索引还不存在：请先运行 {export}"
        elif self.state == UNAVAILABLE:
            hint = (f"本地索引读不出来（{self.detail}）：这次的 0 命中不代表没有记录，"
                    "请先修复索引库再重试")
        elif self.state == BUILDING:
            hint = (f"{who}的导出 / 同步正在进行（任务 {self.task_id}，用 {tasks} 查进度）："
                    "还没导完，0 命中可能只是还没导入到，完成后重试")
        elif self.state == ACCOUNT_NOT_IMPORTED:
            others = (f"（索引里另有 {self.other_accounts} 个账号有记录）"
                      if self.other_accounts else "（索引里一条消息都没有）")
            hint = (f"{who}在本地索引里还没有导入记录{others}：请先运行 {export}，"
                    "这次的 0 命中不代表没有这类消息")
        elif self.state == INCOMPLETE:
            hint = (f"{who}最近一次同步没有完整完成（{self.detail}）：索引可能缺少部分消息，"
                    f"0 命中不一定代表没有；运行 {export}（不限定 contact / 会话）补齐，"
                    "成功后这条提示即消失（仍有读不了的消息库时会保留，见 doctor）")
        else:
            return {}
        return {"index_state": self.state, "hint": hint}


def settle_sync_state(account: str, *, chat_id: str | None, skipped_shards: Sequence[Any] = ()) -> None:
    """一次**成功**的导出收尾：该账号的同步终态若是「没干完」（`sync.INCOMPLETE_STATUSES`），清掉它。

    `sync_state` 只由 `sync` 写，它的 `partial` / 失败终态没有别的消除途径——不清的话，手动导出补齐了、
    `index_state` 仍答 `incomplete`，hint 叫人重跑导出也永远消不掉。只有**整账号**的导出才算数
    （限定会话的导出没读别的会话）、且本轮没有消息库被跳过（`skipped_shards` 为空；被跳过的库仍缺消息）。
    只删「没干完」的那一行：`ok` / `no_new` / `vector_*` 等终态原样保留；`sync` 自己的记账不受影响
    （它在导出之后照常写自己的终态，覆盖这里）。清不掉（库忙 / 读写出错）不让导出失败——
    最坏是提示多留一轮。"""
    if chat_id is not None or skipped_shards:
        return
    from .. import sync      # 惰性：同 `index_state`
    try:
        with store.open() as con:
            store.clear_sync_state(con, account, sync.INCOMPLETE_STATUSES)
            con.commit()
    except (sqlite3.Error, OSError, errors.AgentWeChatError):
        pass


def index_state(account: str | None = None) -> IndexState:
    """这个账号的索引处于什么状态：只读，不建库、不迁移。

    取代只看整张 `messages` 有没有数据的旧 `index_ready()`——A、B 已导入、C 没导入时，
    它对 C 也答「有数据」，于是查 C 的 0 命中与「C 里确实没有匹配」无从区分。

    判定顺序：索引文件不在 → `no_index`；读不出来 → `unavailable`；该账号有导出 / 同步在跑
    → `building`；该账号一条记录都没有 → `account_not_imported`；最近一次同步没完整完成
    → `incomplete`；其余 `imported`。`account` 省略 = 当前登录账号；判不出就按「任一账号」判。
    """
    acct = _core.norm_text("account", account)
    if acct is None:
        try:
            acct = acc_mod.resolve_account(None)
        except errors.AccountNotFound:
            acct = None
    if not store.DB_PATH.exists():
        return IndexState(NO_INDEX, acct)
    from .. import sync      # 惰性：只为同步终态的状态词（单一来源在 sync），别让每个用例使用者都载入它
    sync_status: str | None = None
    try:
        with store.open_readonly() as con:
            where, args = ("WHERE account=?", (acct,)) if acct else ("", ())
            has = con.execute(
                f"SELECT EXISTS(SELECT 1 FROM messages {where})", args).fetchone()[0] == 1
            others = 0
            if not has:
                others = con.execute(
                    "SELECT count(*) FROM (SELECT DISTINCT account FROM messages)").fetchone()[0]
            elif acct and store.has_table(con, "sync_state"):
                sync_status = (store.load_sync_state(con, acct) or {}).get("status")
    except (sqlite3.Error, errors.AgentWeChatError) as exc:
        return IndexState(UNAVAILABLE, acct, detail=errors.redact(str(exc)))
    for t in tasks.running():
        if t.get("kind") in _BUILD_KINDS and t.get("account") in (None, "", acct):
            return IndexState(BUILDING, acct, task_id=t.get("id"))
    if not has:
        return IndexState(ACCOUNT_NOT_IMPORTED, acct, other_accounts=others)
    if sync_status in sync.INCOMPLETE_STATUSES:
        return IndexState(INCOMPLETE, acct, detail=str(sync_status))
    return IndexState(IMPORTED, acct)
