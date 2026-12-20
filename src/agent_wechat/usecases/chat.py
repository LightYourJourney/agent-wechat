"""会话类用例：账号状态、联系人、时间线、导出、会话导出与总目录页。"""
from __future__ import annotations

import os
import pathlib
import sqlite3
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from .. import (appmsg, artifacts, chatview, errors, exclusions, export, keys, media, messages,
                migrations, moments, msgextra, private, reader, retrieval, search, store, tasks)
from .. import account as acc_mod
from .. import chat_index as index_html
from . import _core
from . import media as uc_media
from . import retrieve as uc_retrieve
from ._core import (LIMIT_RECENT, Degradation, ExportPlan,
                    NeedConfirm, RecentMessages, _display_or_id, validate_months)
from .media import LIMIT_MEDIA, MediaRefState, _decode_extra, _decode_part, _resolve_out

# ---------- 工具用例（每个工具一个函数） ----------

def index_snapshot() -> tuple[dict, list[str]]:
    """索引规模 + 自检说明（`get_account_status` 与 CLI `status` 共用的那一半）。只读、不建库。"""
    index = {"messages": 0, "chats": 0, "last_ts": None}
    schema_notes: list[str] = []
    # EA-025：**只读诊断不许建库**。`store.open()` 会 executescript(SCHEMA)——HOME 空的
    # 机器上跑一次 `status` 就凭空建出 index.db 与 exclusions.db（实测）。与
    # `purge_chat_targets` 用同一配方：库不在 ≡ 零计数。F9（T7 复审）：`open()` 的建文件
    # 副作用有**两处**（connect 建 index.db、ATTACH 建 exclusions.db），闸必须覆盖两个
    # 文件——只闸 index.db 时，「index 在而排除清单缺」的手工态仍会被补建一个空清单。
    # 排除清单的位置跟着 `path_for(DB_PATH)` 走：那正是 `store.connect` ATTACH 的目标
    # （生产上等于 `exclusions.path()`，测试里两者会分叉——闸必须与 connect 用同一个推导）。
    if store.DB_PATH.exists() and not exclusions.path_for(store.DB_PATH).exists():
        # 索引在、排除清单不在（手工删过它）：闸门覆盖**两个**文件（F9），所以这里不能
        # `store.open()`——那会把空清单建回来。但**全零计数 + 空 schema_notes 读起来就是
        # 「还没导出过」**——正是 EA-025 要消灭的那个假象（review-code 的 Spec 轴 #4）。
        # 不建库的前提不变，这一句必须带上。
        schema_notes = [
            f"排除清单不在（{exclusions.path_for(store.DB_PATH)}）而索引库在——"
            "index 计数按零呈现（只为不凭空建出那个文件）；跑一次导出会把它建回来"]
    elif (store.DB_PATH.exists()
            and exclusions.path_for(store.DB_PATH).exists()):
        try:
            # **只读连接，不走 `store.open()`**：那个会 executescript(SCHEMA) 并在旧库上
            # 跑迁移——诊断命令变成写操作，而 `status` 是故障时最先跑的那条；另一个进程
            # 正持写锁时它会等满 timeout，然后把「忙」报成「库坏了」，还附一句「删掉
            # index.db」。这里只读，版本落后只如实提示。
            with store.open_readonly() as con:
                version = migrations.version_if_table_exists(con, scope=migrations.SCOPE_MAIN)
                if 0 < version < store.SCHEMA_VERSION:
                    schema_notes.append(
                        f"索引库版本 v{version}，本程序是 v{store.SCHEMA_VERSION}——"
                        "跑一次导出或 sync 会自动升级（status 只读，不升级）")
                index = store.counts(con)
                # EA-077：触发器体是「OLD 库 + 新代码」的静默失配面——自检报出来（不改库）。
                schema_notes += store.schema_drift_notes(con)
        except (errors.AgentWeChatError, sqlite3.Error, OSError) as exc:
            # F10（T7 复审）：读不了 ≠ 空索引——把「库坏了」说成「还没导出过」正是本仓
            # 到处在消灭的形态（message_media / chat_export / message_parts / chat_index
            # 四处同立场）。计数仍按零呈现（形状不变），但这条说明必须带上。
            stale = store.is_lock_error(exc)
            schema_notes = [
                f"索引库读不出来（{errors.redact(str(exc))}）——index 计数按零呈现；"
                + ("多半是别的进程正持写锁（导出 / 构建 / 另一个 MCP server），等它结束再试"
                   if stale else errors.INDEX_REPAIR_HINT)]
    return index, schema_notes


def artifact_notes() -> list[str]:
    """导出产物的诊断说明（`get_account_status` 与 CLI `status` 共用）：默认导出根下有旧布局产物
    （ADR-0004 之后不读不改不删）时说一句。只读、只数名字；`--out` 指到别处的导出根不在此列。"""
    note = artifacts.legacy_status_notice(media.export_root(), moments.export_root())
    return [note] if note else []


# 条目尾句：两种提示（查不到 / 无法核实）共用
_DENY_TAIL = "这里要写 username（wxid_… / …@chatroom / 自定义微信号），不是展示名"


def _deny_suspects() -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    """`AGENT_WECHAT_DENY` 里不像 chat_id 的条目，分成 (查不到的, 无法核实的)，各为 [(序号, 条目)]。

    序号从 1 起、按用户写的顺序（解析规则同 `retrieval.denied_chat_ids`，那边是无序集合）。
    自定义微信号也不像 chat_id，所以要问索引：任一账号下有这个会话（真名或退化 `md5:` 形态），
    或联系人名册（`display_names.member_key`，含从没导出过消息的联系人）里有这个 username，
    就不算可疑。名册一行都没有（没有索引、名册没刷过、或库读不出来）时剩下的条目判不了，
    归「无法核实」——不下「挡不住」的结论：`get_recent_messages` 直接读微信库，合法的自定义
    微信号照样拦得住。只读，不建库。"""
    entries = [x.strip() for x in os.environ.get("AGENT_WECHAT_DENY", "").split(",") if x.strip()]
    suspects = [(i, e) for i, e in enumerate(entries, 1) if not reader.is_chat_id(e)]
    if not suspects:
        return [], []
    found: set[str] = set()
    has_roster = False
    if store.DB_PATH.exists():
        try:
            with store.open_readonly() as con:
                accts = [a for (a,) in con.execute("SELECT DISTINCT account FROM messages")]
                has_roster = con.execute("SELECT 1 FROM display_names LIMIT 1").fetchone() is not None
                for e in {e for _, e in suspects}:
                    ids = (e, messages.MD5_PREFIX + messages.chat_md5(e))
                    if (any(con.execute("SELECT 1 FROM messages WHERE account=? AND chat_id IN (?,?) "
                                        "LIMIT 1", (a, *ids)).fetchone() for a in accts)
                            or con.execute("SELECT 1 FROM display_names WHERE member_key=? LIMIT 1",
                                           (e,)).fetchone()):
                        found.add(e)
        except (errors.AgentWeChatError, sqlite3.Error, OSError):
            found, has_roster = set(), False      # 库读不出来：一律判不了（`index_snapshot` 另有说明）
    left = [(i, e) for i, e in suspects if e not in found]
    return (left, []) if has_roster else ([], left)


def deny_notes(*, show_entries: bool = False) -> list[str]:
    """`AGENT_WECHAT_DENY` 里可疑条目的提示（`get_account_status` 与 CLI `status` 共用）。读取范围
    按 chat_id / chat_md5 判，写成展示名的条目永远对不上，静默失效。判据见 `_deny_suspects`。

    `show_entries`：CLI 在本机终端逐条**原样回显**；MCP 不传，只报序号——条目常是展示名，
    名字与「要屏蔽谁」的意图不该进模型上下文。"""
    missing, unverified = _deny_suspects()
    out: list[str] = []
    for items, why in (
            (missing, "可能写错（既不像会话 id、索引与联系人名册里也查不到）："
                      "多半是写成了展示名，那样挡不住任何会话。"),
            (unverified, "不像会话 id，而索引里还没有可用的联系人名册、无法核实："
                         "若写的是展示名，它挡不住任何会话。")):
        if not items:
            continue
        if show_entries:
            out += [f"AGENT_WECHAT_DENY 里的「{e}」{why}{_DENY_TAIL}" for _, e in items]
        else:
            nums = "、".join(str(i) for i, _ in items)
            out.append(f"AGENT_WECHAT_DENY 的第 {nums} 个条目{why}{_DENY_TAIL}")
    return out


def account_status(account: str | None = None) -> dict:
    """账号/密钥/索引规模快照。account 省略即当前登录账号。

    **显式给了 account 就校验目录**（与其它工具同一条通用约定）：此前不校验，名字打错时
    答 `key_ready: false`，把 agent 引向「重新 bootstrap」——修错了方向。
    """
    account = _core.norm_text("account", account)      # 空串不是「当前账号」
    acc_mod.invalidate()                   # 用户在核对账号：答此刻的，并刷新缓存
    st = acc_mod.status()
    acct = acc_mod.resolve_account(account) if account else st.current
    ready = bool(acct and keys.load_cached_hex(private.bare_wxid(acct)))
    index, schema_notes = index_snapshot()
    out = {"wechat_running": st.running, "current_account": st.current,
           "accounts": st.accounts, "key_ready": ready, "index": index,
           "schema_notes": schema_notes,
           "data_dir": {"path": str(private.XWECHAT_FILES), "exists": st.data_dir_exists,
                        "unrecognized": st.unrecognized}}
    if scope := deny_notes():          # 配置正常时不占篇幅
        out["scope_notes"] = scope
    if art := artifact_notes():        # 同上：没有旧布局产物时不出现这个键
        out["artifact_notes"] = art
    return out


def contacts(query: str = "", limit: int = 200,
             account: str | None = None, offset: int = 0,
             deny: Collection[str] = ()) -> list[dict]:
    """联系人模糊搜索。limit 默认 200 是 reader 的默认值：MCP 传 20，CLI 不传。
    offset：跳过前面多少条（MCP 截断后续取用；负数按 0）。

    `deny`（`AGENT_WECHAT_DENY`）：排除命中的联系人（按 `chat_md5` 判，覆盖真名 / 退化 id），
    在分页之前过滤——否则被拒联系人会占满一页、让 `next_offset` 把后面的人挤掉。
    """
    off = _core.clamp_limit(offset, (0, None))
    lim = _core.clamp_limit(limit)
    reader_ = _core.ChatContext(account).reader
    if not deny:
        rows = reader_.contacts(query=query or None, limit=off + lim)
        return rows[off:]
    denied_md5 = {messages.chat_md5(c) for c in deny}
    need = off + lim
    # 按有界窗口取而不是全量加载：被拒条目最多占 len(deny) 个，先多取这么多；不够再翻倍，
    # 直到凑齐 need 条或读到通讯录末尾。
    window = need + len(deny)
    while True:
        rows = reader_.contacts(query=query or None, limit=window)
        kept = [r for r in rows if messages.chat_md5(r["username"]) not in denied_md5]
        if len(kept) >= need or len(rows) < window:
            return kept[off:off + lim]
        window *= 2


def timeline(chat_id: str, *, account: str | None = None,
             before_ts: int | None = None, before_local_id: int | None = None,
             before_msg_key: str | None = None, limit: int = 50) -> dict:
    """工作台时间线：从**索引**分页读，不经微信库、不返回全量。"""
    acct = _core.norm_text("account", account) or acc_mod.resolve_account(None)
    if not chat_id:
        raise errors.ContactNotFound("会话不能为空")
    try:
        with store.open() as con:
            return store.message_page(con, acct, chat_id, before_ts=before_ts,
                                      before_local_id=before_local_id,
                                      before_msg_key=before_msg_key,
                                      limit=_core.clamp_limit(limit, (1, 100)))
    except sqlite3.DatabaseError as exc:      # 库损坏不许裸穿 core（MCP 会报「内部错误」）
        raise store.index_unavailable(exc) from exc


def chats(account: str | None = None, query: str = "", limit: int = 50, *,
          deny: frozenset[str] = frozenset()) -> list[dict]:
    """会话选择器：索引里出现过的会话（有界、不读微信库）。"""
    acct = _core.norm_text("account", account) or acc_mod.resolve_account(None)
    try:
        with store.open() as con:
            return store.chats_in_index(con, acct, query=query, deny=deny,
                                        limit=_core.clamp_limit(limit, (1, 100)))
    except sqlite3.DatabaseError as exc:      # 同 timeline
        raise store.index_unavailable(exc) from exc


def warm_up(account: str | None = None) -> None:
    """MCP 后台预热：把首个读微信库的调用要做的一次性工作提前做掉（真机首调约 0.6 s → 0.2 s）。
    常用库的密钥预派生（`MessageReader.prewarm_keys`）、home 目录与 Time Machine 排除检查、
    联系人表进跨调用缓存（按名字解析会话要扫它）。"""
    r = _core.ChatContext(account).reader
    r.prewarm_keys()
    private.ensure_home_dirs()
    r.contacts(limit=None)


def recent_messages(contact: str, limit: int = 50,
                    account: str | None = None,
                    before_ts: int | None = None, *,
                    deny: frozenset[str] = frozenset(),
                    whole_second: bool = False,
                    cursor: str | None = None) -> RecentMessages | NeedConfirm:
    """before_ts（unix 秒，不含）：只取它之前的消息，用来往前翻页。

    `deny`：读取范围（MCP 入口传 `AGENT_WECHAT_DENY`，CLI 不传）。
    `whole_second`（MCP 翻页用）：每一页都以**整秒**为界——最旧那一秒哪怕只差一条也整块取全
    （可能超过 limit），并在 `earlier` 里答「更早还有没有」。before_ts 只到秒，这样下一页传
    「本页最早一条的秒」既不重复也不漏（边界落在半秒时只能给「该秒 + 1」，下一页会重复一两条）。
    同一秒多到入口的体积预算放不下时，入口用复合游标在秒中间切页（ADR-0005）。

    `cursor`（只与 `whole_second` 一起用，优先于 `before_ts`）：复合游标（`retrieve.encode_cursor`），
    从该位置（含）起往更早读，位置按 `(ts, local_id, msg_key)` 全序；结果的 `offset` 是游标指向的那条
    消息正文已给出的字符数（它是本页最新一条时才有）。
    """
    search.check_ts("before_ts", before_ts)      # 超出 int64 的值绑定进 SQL 时抛裸 OverflowError
    ctx = _core.ChatContext(account)
    pos = None
    if cursor is not None:
        if not whole_second:
            raise errors.SearchInputError("cursor 只用于分页入口（MCP get_recent_messages）")
        pos = uc_retrieve.decode_cursor(cursor, ctx.account)
        before_ts = None       # 游标已含位置：以它为准，调用方沿用首页的 before_ts 也无妨
    chat_id = ctx.resolve(contact, deny=deny)
    if isinstance(chat_id, NeedConfirm):
        return chat_id
    retrieval.ensure_allowed(chat_id, deny, shown=contact)
    lim = _core.clamp_limit(limit, LIMIT_RECENT)
    earlier, offset = None, 0
    if whole_second:
        # 多取一条：只为看出页尾那一秒是不是被 limit 切开了（见 `_whole_second_page`）
        msgs = _fetch_recent(ctx, chat_id, before_ts, lim + 1, pos)
        earlier, msgs = _whole_second_page(ctx, chat_id, before_ts, msgs, lim, pos=pos)
        if pos is not None and pos.offset and msgs and msgs[-1].msg_key == pos.msg_key:
            offset = pos.offset                # 游标指向的那条正文已给出的字符数
    else:
        msgs = ctx.reader.recent(chat_id, limit=lim, before_ts=before_ts)
    return RecentMessages(chat_id=chat_id, display=_display_or_id(ctx, chat_id),
                          messages=msgs,
                          degraded=_core.collect_degradations(ctx.reader),
                          earlier=earlier, offset=offset)


def _position_of(m: reader.Message) -> tuple[int, int, str]:
    """消息的时间线全序键（与 `retrieve.Position.key` 同一排序：同秒内按 local_id、再按完整键）。"""
    return (m.ts, m.local_id, m.msg_key)


def _fetch_recent(ctx, chat_id: str, before_ts: int | None, n: int,
                  pos: uc_retrieve.Position | None) -> list[reader.Message]:
    """最新的 n 条（时间正序）；有游标时只取位置 ≤ 游标的。游标那一秒里排在它之后的消息要先滤掉，
    它们占着读取配额，所以不够 n 条又没读尽时加倍再读。"""
    if pos is None:
        return ctx.reader.recent(chat_id, limit=n, before_ts=before_ts)
    take = n
    while True:
        got = ctx.reader.recent(chat_id, limit=take, before_ts=pos.ts + 1)
        kept = sorted((m for m in got if _position_of(m) <= pos.key), key=_position_of)
        if len(kept) >= n or len(got) < take:
            return kept[-n:]
        take *= 2


def _whole_second_page(ctx, chat_id: str, before_ts: int | None,
                       msgs: list[reader.Message],
                       lim: int, *, pos: uc_retrieve.Position | None = None
                       ) -> tuple[bool, list[reader.Message]]:
    """把取到的消息收到整秒边界上，并答「还有没有更早的」。

    `msgs` 是 `_fetch_recent(limit=lim+1)` 的结果（时间正序）。多出的那一条只用来判边界：
    它比本页最早的还早 → 边界正好落在秒上；与本页最早的同秒 → 这一秒被 limit 切开了，
    加倍再取直到这一秒取全（可能超过 limit）。两种情况下这一秒都是完整的，调用方从
    「本页最早一条的秒」之前接着读即可，页与页不重复也不漏。"""
    if len(msgs) <= lim:              # 取到的不够 limit：源头已经到头
        return False, msgs
    page = msgs[-lim:]                # 最新的 lim 条
    sec = page[0].ts                  # 本页最早一条所在的秒
    if msgs[0].ts != sec:
        return True, page             # 边界正好落在整秒上
    n = len(msgs)
    while True:                       # 边界切在同一秒：加倍再取，直到这一秒取全
        n *= 2
        msgs = _fetch_recent(ctx, chat_id, before_ts, n, pos)
        if len(msgs) < n:             # 取尽了：只留这一秒，更早的秒留给下一页
            page = [m for m in msgs if m.ts >= sec]
            return len(page) < len(msgs), page
        if msgs[0].ts != sec:
            return True, [m for m in msgs if m.ts >= sec]


def export_plan(contact: str | None = None, full: bool = False,
                account: str | None = None, *,
                deny: frozenset[str] = frozenset()) -> ExportPlan | NeedConfirm:
    """导出目标解析：歧义/未命中和其它工具同一策略（不再自成一派）。
    `deny` 只用于过滤歧义候选；`export_full_history` 本身按文档不受 DENY 约束。"""
    ctx = _core.ChatContext(account, fresh=True)
    chat_id = ctx.resolve_optional(contact, deny=deny)
    if isinstance(chat_id, NeedConfirm):
        return chat_id
    return ExportPlan(account=ctx.account, chat_id=chat_id, full=full)


def export_history(contact: str | None = None, full: bool = False,
                   account: str | None = None, *,
                   deny: frozenset[str] = frozenset()) -> dict | NeedConfirm:
    """登记导出长任务，立即返回 {task_id, status}（MCP 走这条；CLI 同步跑 export_plan）。

    任务登记归本层所有：core 模块只提供管道（export.run_export / vector.build_index），
    不带任务注册表。
    """
    plan = export_plan(contact=contact, full=full, account=account, deny=deny)
    if isinstance(plan, NeedConfirm):
        return plan

    def _run(tid: str) -> int:
        def note_reader(r: reader.MessageReader) -> None:
            # 与 CLI `export` 同一份降级：漂移记在导出用的那个 reader 上（spec §6 的
            # `username_pool`）。此前只有 CLI 接了它，MCP 任务记录里没有这一条。
            found = [d.envelope() for d in _core.collect_degradations(r)]
            if found:
                tasks.update(tid, degraded=found)

        # 计数契约的两半（spec §5.4）：返回值只数**实际入库**的行，被排除挡下的另计并以
        # `skipped` 随任务记录带回 MCP 信封（与 vector 任务同名字段——`tasks.status()`
        # 原样透出，入口不需要再翻译）。只修 `rows` 那一半的话，agent 见数少了却不知道
        # 少在哪：「导出成功」与实际发生的事不一致，正是 spec §7 要消灭的形态。
        return export.run_export(plan.account, chat_id=plan.chat_id, full=plan.full,
                                 # EA-082：`rows` 此前恒为 0——progress 没接线（S3-010）。
                                 # progress 的入参正是**已入库行数**，与终值同口径；
                                 # 终值由 tasks._run 用返回值覆盖（既有语义保留）。
                                 progress=lambda n: tasks.update(tid, rows=n),
                                 on_skipped=lambda n: tasks.update(tid, skipped=n),
                                 on_reader=note_reader,
                                 on_processed=(lambda n: tasks.update(tid, processed=n))
                                 if plan.full else None)

    # chat_id/full 一并记进任务元数据（tasks.json 已发布字段），与旧 export.start_task 一致；
    # 两者同时是**准入键**（F1，T7 复审）：缺了 full，「增量在跑时要求全量」会被静默吸收、
    # 全量根本没跑，而调用方按 done 轮询会得出错误结论。
    task_id = tasks.start("export", _run, account=plan.account, chat_id=plan.chat_id,
                          full=plan.full)
    return {"task_id": task_id, "status": "running"}


@dataclass(frozen=True)
class ChatExportResult:
    """chat_export 的成功返回（CLI 与 MCP 共用）。

    `out_dir` 是**本会话的媒体树根**（`{--out}/{账号目录}/{chat_md5}`，也就是 `view.out_dir`）——
    产物在它的 `chat/` 子目录里。刻意不回传输出**根**：那需要在这里（或入口层）重算一遍
    `chat_md5`，正是「两套路径推导」的开端，而两套推导的分歧就是产物里所有媒体引用的
    静默 404（见 `chatview.write` 的模块注释）。
    """

    chat_id: str
    out_dir: str
    files: tuple[str, ...]          # 真正落盘的产物；写失败的不在列表里
    counts: dict[str, int]          # kind → 条数
    truncated: bool
    unparsed: int
    rejected: int
    degraded: tuple[Degradation, ...] = ()
    #: 请求了却没写成的格式（磁盘满 / 权限 / 只读挂载）。`chatview.write` 吞掉单文件的写失败、
    #: 只回真正落盘的那些；「少了哪种」在这里算一次，CLI（退 1）与 MCP（error / hint）共用——
    #: 此前只有 CLI 对这笔账，MCP 在全部写失败时照样回一个 `files: []` 的成功信封。
    missing: tuple[str, ...] = ()


@store.shared_scope
def chat_export(contact: str, *, months: list[str] | None = None, limit: int = 500,
                formats: Sequence[str] = ("html", "md"), out_dir: str | None = None,
                account: str | None = None,
                deny: frozenset[str] = frozenset()) -> ChatExportResult | NeedConfirm:
    """导出会话为可读时间线（HTML / Markdown）。产物落 `{--out}/{账号目录}/{chat_md5}/chat/index.*`
    （账号目录见 `artifacts.account_namespace`：同一联系人在不同账号下互不覆盖，ADR-0004）。

    `months` 复用 `media.month_bounds` 与同一套校验：格式不符、**非升序**、**不连续**
    三者一律抛 `SearchInputError`（既不静默 0 命中，也不静默放大或清空窗口）。
    升序且连续的月份取 `[lo, hi)` 包络，逐月拼起来无缝隙（`month_bounds` 相邻月首尾相接）。
    两条例外各自的理由：非连续月份只能取包络、会把中间的月份也静默带进来；
    而反序会让窗口取反——反序两个月退化成空区间 `[feb_lo, feb_lo)`、三个月以上直接倒置
    （`after > before`），`messages_in_range` 两种情况都返回 **0 行且 `truncated=False`**，
    即一个**没有任何信号的空产物**。
    `limit` 封顶的是范围内**最近的** N 条（spec §4.4）。
    **`--out` 必须与 `media export` 用同一个根**（spec 裁定 13）：媒体是以
    `../image/…` 的相对引用指向**同级**的既有媒体树，换个根就全是死链。

    标题（`view.title`）走既有的 `_display_or_id` —— 与 `recent` / `search` 同一个来源，
    contact 表漂移时回落 `chat_id`（漂移随 degraded 出去）。

    `out_dir` 落在微信容器目录之内时**拒绝**（C-11）——在任何读取之前叫停。
    `deny`：读取范围（MCP 入口传 `AGENT_WECHAT_DENY`，CLI 不传）。
    """
    contact = _core.need_text("contact", contact)
    validate_months(months)                  # 参数错在任何解析与读取之前叫停
    if out_dir:
        private.refuse_container_out(out_dir)
    ctx = _core.ChatContext(account, fresh=True)
    chat_id = ctx.resolve(contact, deny=deny)
    if isinstance(chat_id, NeedConfirm):
        return chat_id
    retrieval.ensure_allowed(chat_id, deny, shown=contact)
    after_ts = before_ts = None
    if months:
        bounds = media.month_bounds(months)
        # **必须「升序 + 连续」**：`messages_in_range` 只有一对边界，非连续月份只能取包络——
        # `2026-08,2026-10` 会把 9 月也带进来，而 `limit` / `truncated` 还按放大后的窗口算，
        # 产物上完全看不出多导了。静默放大窗口比报错更坏（同「月份格式不符不静默 0 命中」）。
        # 兄弟命令 `media export` / `message_media` 是逐月 OR，非连续月份能被正确表达 ——
        # 那两处**不动**（同一面 flag 语义不同是刻意的：那里是筛选，这里是单一时间窗）。
        # **升序与连续是两个必要条件，缺一不可**——校验与取窗口必须用**同一份** `bounds`。
        # 不能简化成「先排序再判集合是否连续」：窗口取的是 `bounds[0][0]` 与 `bounds[-1][1]`，
        # 排序只会**掩盖反序**，而反序实测（用 fixture 里的 ts 算过）拿到的是退化/倒置的窗口
        # ——`['1970-02','1970-01']` 得到 `[feb_lo, feb_lo)`（空区间）、
        # `['1970-03','1970-01']` 得到 `after > before`——`messages_in_range` 两种情况都返回
        # **0 行且 truncated=False**，用户拿到的是一个没有任何信号的空产物。
        if any(cur[0] != prev[1] for prev, cur in zip(bounds, bounds[1:])):
            raise errors.SearchInputError(
                f"--months 必须是一段**按时间升序**的连续月份（相邻月首尾相接）："
                f"{', '.join(months)}"
                "；非连续月份只能取包络、会把中间的月份也静默带进来，而反序会得到倒置"
                "（或退化成空区间）的窗口——0 行、truncated 还报 False：两者都会静默产出空产物")
        after_ts, before_ts = bounds[0][0], bounds[-1][1]
    if not store.DB_PATH.exists():
        raise errors.IndexMissing("本地索引还不存在", hint="请先运行一次导出")
    # 读索引 → 写产物的整段在任务注册表里占一条 running 记录：`purge --chat` 的在飞闸门据此
    # 拒绝，不会在两段之间删掉会话、核查报 ✅ 之后又被这里写回正文（见 `tasks.claim`）。
    # 闸门是「先查后删」，claim 晚于闸门的那一窗由 `_discard_if_purged_meanwhile` 兜底。
    with tasks.claim("chat_export", account=ctx.account, chat_id=chat_id):
        if not store.DB_PATH.exists():
            raise errors.IndexMissing("本地索引还不存在", hint="请先运行一次导出")
        # 输出根绝对化：`--out 相对路径` 时 `view.out_dir` 是相对的，而媒体状态的路径是绝对的
        # （`message_media` 自己 resolve 过），`chat_text.media_src` 用 `os.path.relpath` 算
        # 相对引用时按 **cwd** 展开相对的那一侧 —— 产物的 `<img>` 照常渲染、打不开
        # （静默 404）。与 `message_media` 同款处理。
        out_root = _resolve_out(out_dir)
        try:
            rows, truncated = search.messages_in_range(
                chat_id, account=ctx.account, after_ts=after_ts, before_ts=before_ts,
                limit=_core.clamp_limit(limit))
            keys = [r["msg_key"] for r in rows]
            with store.open() as con:
                got = store.msg_parts_by_keys(con, keys)
                # EA-041 的位置/名片：**与 parts 同一趟、同一个 keys 集合**读出原始载荷，
                # 解析在库外做（与 parts 的分工一致：store 只管字节，解析归用例层）。
                extras_raw = store.extras_by_keys(con, keys)
        except (sqlite3.Error, OSError) as exc:
            # 裸 sqlite3/OSError 会穿透 core 层（CLI 印 traceback、MCP 落 generic_payload 兜底）。
            # 索引读不了就是什么都答不了：一个空产物只会把「库坏了」谎报成「这个会话没有消息」。
            raise errors.IndexUnavailable(
                f"本地检索库不可用：{errors.redact(str(exc))}",
                hint="索引库可能损坏；" + errors.INDEX_REPAIR_HINT
            ) from exc

        # 媒体：直接复用丙的 message_media，`states` 就是 `MediaRefState`。`_ctx=ctx` 复用刚解析
        # 好的会话（省一次 contact.db 解密），`contact` 仍按原样传（入口签名不变）。
        # message_media 的 limit 封顶 500（`LIMIT_MEDIA`，MCP 工具的契约），一次只答得了 500 个
        # key：按 500 一批把范围内的 key 全问一遍。此前只问一次，`--limit` 超过 500 时更早的
        # 那些消息在产物里没有媒体块，与「本来就没有媒体」一模一样（只靠一条降级说明兜）。
        # `limit` 跟着每批的 key 数走——keys 路径没有 SQL LIMIT，批内不会截断。
        states: dict[str, MediaRefState] = {}
        # 媒体侧的降级（如语音库读不到）要转述进产物：否则语音块整片缺失，与「本来就没有语音」
        # 一模一样。每批都可能带同一条，按值去重保序。
        media_degraded: dict[Degradation, None] = {}
        batch = LIMIT_MEDIA[1]
        voice_memo: dict = {}     # 语音本体集合整次导出只取一次（每批重开全部 media_*.db 是白付的）
        for i in range(0, len(keys), batch):
            chunk = keys[i:i + batch]
            mm = uc_media.message_media(
                contact, keys=chunk, out_dir=str(out_root), limit=len(chunk),
                _ctx=ctx, _voice_memo=voice_memo, _chat_id=chat_id)
            if isinstance(mm, NeedConfirm):            # 已解析 _chat_id，正常不会到这一支
                raise errors.ContactNotFound(f"找不到联系人「{contact}」")
            states.update((s.msg_key, s) for s in mm.states)
            media_degraded.update(dict.fromkeys(mm.degraded))

        # 会话根：chat_md5 取**行里那个**（`messages.chat_md5` 列就是 Msg_<md5> 表的 md5 部分，
        # 也是 msg_key 的第二段）；范围内没有消息时回落到 `messages.chat_md5(chat_id)`。
        # 列值要被拼进导出路径：只接受单段形态（不含分隔符 / NUL / `.`/`..`），被改坏时回落。
        raw_md5 = rows[0]["chat_md5"] if rows else None
        chat_md5 = (raw_md5 if raw_md5 and raw_md5 not in (".", "..")
                    and "/" not in raw_md5 and "\\" not in raw_md5 and "\x00" not in raw_md5
                    else messages.chat_md5(chat_id))

        # 四元组的第一、二项（`appmsg_type` / `ref_svrid`）**刻意不用**：它们是 raw_xml 的投影，
        # 存在的理由是「不必解压就能筛选 / 重解析」，而这里已经把 XML 解开了 —— 用解析结果更权威。
        parts: dict[str, appmsg.AppMsg] = {}
        refs: dict[str, str] = {}
        unparsed = rejected = 0
        for key, (_appmsg_type, _ref_svrid, ref_key, raw_xml) in got.items():
            if ref_key:
                refs[key] = ref_key       # `None` 的不进表：build 靠「在不在表里」判退化
            # 解压 + 解析是**共用的一份**（`_decode_part`，`message_parts` 用的是同一个）：
            # 两处各写一遍时，「解压失败算哪一种」这种口径迟早分叉。
            # 第三项（剔掉的不透明块数）导出侧**不消费**：本任务的消费点只有 MCP 信封
            # （`MessagePartsResult.dropped_blobs`），产物侧不新开计数（那是另一处入口的渲染决定，
            # 不是「没人读的死字段」——计数在这里照样算得出来，只是本期没人接）。
            parsed, outcome, _dropped = _decode_part(raw_xml)
            if outcome == "rejected":
                rejected += 1             # 我们主动拒绝（DTD / 实体），与「解不开」分开计数
            elif outcome == "unparsed":
                unparsed += 1
            elif parsed is not None:
                parts[key] = parsed

        # 位置/名片：**空表是常态**（老库、没跑过 `extras rebuild` 的机器），两个模板因此一行
        # 都不印——不是印「未知」。**不发降级**：这一族没有 `msg_parts` 那种「回填过没有」的
        # 可判定状态（「表是空的」与「这些消息本来就没有位置/名片」在库里分不开），公告一句
        # 「可能没回填」会在绝大多数会话上是假警（丙 R23：两者在产物里长得一样，那就别猜）。
        extras: dict[str, msgextra.Extra] = {}
        for key, (msg_type, payload) in extras_raw.items():
            x = _decode_extra(msg_type, payload)
            if x is not None:
                extras[key] = x

        degraded: list[Degradation] = []
        # 旧布局（`{out}/{chat_md5}/`，归属不明）里的媒体不会被引用：提示一次（不读、不动、不删）
        degraded.extend(_core.legacy_degraded(out_root, ctx.account, [chat_md5]))
        # 范围里「是 appmsg、msg_parts 却没有」的条数。第十轮起导出就写 msg_parts，账号级的「回填过
        # 没有」（`count_msg_parts > 0`）不再说明问题：新到的 appmsg 一导出表就非空，而升级前入库的
        # 历史照样缺——所以按**这一批行**数。缺的成因只剩「导出写它之前就入库的历史」（跑一次回填
        # 可补）与「载荷为空 / 解不开 / 被拒」（数据本身就长这样，计进 unparsed / rejected 的不在此列）。
        # 与「这些消息本来就没有可读内容」**必须印得不一样**（丙 R23）。复用 Degradation 信封。
        missing = sum(1 for r in rows
                      if r["msg_type"] == messages.TYPE_APPMSG and r["msg_key"] not in got)
        if missing:
            degraded.append(Degradation(
                capability="msg_parts", db="index.db", table="msg_parts", missing_columns=(),
                effect=f"{missing} 条 appmsg 没有 msg_parts（导出写入之前入库的历史，或载荷为空），"
                       "会显示成 `[appmsg: 标题]`；运行 `agent-wechat appmsg rebuild` 补齐",
                drift=False))

        view = chatview.build(
            chat_id, title=_display_or_id(ctx, chat_id), rows=rows, parts=parts, media=states,
            out_dir=str(artifacts.chat_dir(out_root, ctx.account, chat_md5)),
            truncated=truncated, unparsed=unparsed,
            rejected=rejected,
            # 富化（取展示名）**先**做，降级**后**收：`_display_or_id` 回落 chat_id 的那次
            # SchemaDrift 记在 `ctx.reader._drift` 上，这个顺序才让它随 degraded 出去
            # （`_display_or_id` 的注释把这条顺序写成约定）。
            degraded=tuple(dict.fromkeys(
                (*degraded, *media_degraded, *_core.collect_degradations(ctx.reader)))),
            refs=refs,
            extras=extras)
        files = chatview.write(view, formats=formats)
        _discard_if_purged_meanwhile(keys, files)
    written = {p.suffix.lstrip(".") for p in files}
    return ChatExportResult(
        chat_id=chat_id, out_dir=view.out_dir, files=tuple(str(p) for p in files),
        counts=view.counts, truncated=truncated, unparsed=unparsed, rejected=rejected,
        degraded=view.degraded,
        missing=tuple(f for f in dict.fromkeys(formats) if f not in written))


def _discard_if_purged_meanwhile(keys: list[str], files: list[pathlib.Path]) -> None:
    """读完索引、写完产物之间 `purge --chat` 删掉了这个会话：删掉本次写的产物，然后拒绝。

    产物里是读出来的正文，purge 的 rmtree 若早于这次写，核查报 ✅ 之后已删的正文又落回
    `media/<md5>/`。判据是**本次读到的 key** 现在有没有墓碑——读的时候它们还在 `messages` 里，
    所以有墓碑只可能是读之后立的；不按会话判（purge 之后新到的消息照常可导）。在最后一次写
    之后判，两种先后都不留东西（同 `media._discard_if_purged_meanwhile`）。判不了就按销毁处理。
    """
    if not keys:
        return
    try:
        with store.open() as con:
            purged = bool(exclusions.excluded_keys(con, keys, batch=store.KEYS_BATCH))
    except (sqlite3.Error, OSError, errors.AgentWeChatError):   # store.open 抛的是 IndexUnavailable
        purged = True
    if not purged:
        return
    for f in files:
        f.unlink(missing_ok=True)
    raise errors.ScopeDenied(
        "导出期间会话被 purge --chat 销毁（或排除清单读不出来），本次写出的产物已删除",
        hint="确需导出：先 `agent-wechat purge --chat <会话> --undo --yes` 解除墓碑后重导")


@dataclass(frozen=True)
class ExtraPart:
    """一条位置/名片的已解析载荷（EA-041）。形状与 `MessagePart` 平行但**不带 `AppMsg`**。"""
    msg_key: str
    extra: msgextra.Extra


@dataclass(frozen=True)
class MessagePart:
    """一条消息的 appmsg 内容：`msg_key` + **已解析**的 `AppMsg` + 回指目标。

    `appmsg` 给已解析的 `AppMsg`（不是 `msg_parts_by_keys` 的原始四元组）：原始形态
    （zlib 压缩的 XML）只该在 `store`/用例层出现，入口拿到的必须是能直接渲染的东西。
    `ref_msg_key` 是回填那一刻的**快照**，解不到为 `None`（不是空串）。
    """

    msg_key: str
    appmsg: appmsg.AppMsg
    ref_msg_key: str | None


@dataclass(frozen=True)
class MessagePartsResult:
    """`message_parts` 的结果。

    `unparsed` / `rejected` 的**口径与 `chat_export` 逐字同源**（共用 `_decode_part`）：
    解压失败与 XML 解不开合计 `unparsed`，命中危险载荷守卫计 `rejected`，**两者分开**
    （spec §5：『我们主动拒绝』与『解不开』是两件事）。

    `dropped_blobs` 是**第三个**计数，与上两个**不许并**：它数的是**解析成功**的载荷里被
    形状规则剔掉的长 Base64 块（`appmsg._is_opaque_blob`）。并进 `unparsed` 会让「载荷里
    有个大 blob」看起来像「这条消息读不出来」——两者的严重程度与可操作性都不同。**它与
    `unparsed` / `rejected` 同为 0 时才是「字段表就是全部」**。

    `backfilled` 是「这个账号回填过没有」这个**事实**，由 `count_msg_parts` 回答
    （不 join `messages`）。入口靠它把「没回填」与「这些消息本来就没有可读内容」分开——
    两种「空答案」不许长得一样（丙 R23）。据它与 `not_backfilled` 该报什么降级、给什么下一步，
    由 `degraded` / `hint` 两个派生属性答（第十轮收尾：此前在 MCP 入口里拼，判据跟着文案走了）。

    **刻意没有 `chat_id` 字段**（对照 `MessageMediaResult.chat_id` 有真消费者）：本工具的
    信封按 spec 不含 `chat_id`、CLI 侧也没有命令消费它，加了就是没人读的死字段（审阅 F73）。
    （`dropped_blobs` 与它不同：MCP 信封读它，故不是死字段。）
    """

    parts: tuple[MessagePart, ...]
    unparsed: int
    rejected: int
    dropped_blobs: int
    backfilled: bool
    #: EA-041：位置（48）/ 名片（42）的结构化载荷，按 `keys` 保序。**与 `parts` 分开一个
    #: 字段**——它们的形状不同（没有 quote/link/file/transfer），并进 `parts` 会让每个消费者
    #: 都要判「这个 AppMsg 到底是不是 appmsg」。空表是常态（没跑过 `extras rebuild`）。
    #: `extras` 这一族**没有 `backfilled` 那样的账号级状态**：表空与「这些消息本来就没有
    #: 位置/名片」在库里分不开，故不设对应的降级位（与 `chat_export` 那边同一决定）。
    extras: tuple["ExtraPart", ...] = ()
    #: 调用方给的 key 里**没有任何答案**的那些（原样、去重保序）：不属于该会话、不是 appmsg /
    #: 位置 / 名片、或回填之后才到。「哪些没答」要说出来，不能让调用方自己拿输入去比对才发现
    #: 少了。计入 unparsed / rejected 的不算没答。
    unanswered: tuple[str, ...] = ()
    #: `unanswered` 里**索引说它是 appmsg**、msg_parts 却没有的那些（原样、保序）：第十轮起导出就写
    #: msg_parts，缺的是「导出写它之前就入库的历史」（跑 `appmsg rebuild` 可补）或载荷为空 / 解不开。
    #: 其余没答的就是「不是 appmsg / 不属于该会话 / 没导出」——此前这几种在信封里逐字节相同
    #: （`backfilled` 是账号级的）。
    not_backfilled: tuple[str, ...] = ()

    @property
    def degraded(self) -> tuple[dict[str, str], ...]:
        """缺了什么（结构化记录，信封的 `degraded`）；可操作的那一句在 `hint`，不重复说。

        capability 与 `chat_export` 的同一条降级同名，但 effect 不同——那边讲产物里会看到什么
        （`[appmsg: 标题]`），本工具没有产物。"""
        if not self.backfilled:
            return ({"capability": "msg_parts",
                     "effect": "msg_parts 还是空的（没回填过、导出也还没写进任何 appmsg）："
                               "引用 / 链接 / 文件 / 转账一律取不到内容"},)
        if self.not_backfilled:
            # 一条都没有时上面那条已覆盖全部 appmsg，不再叠这一条
            return ({"capability": "msg_parts",
                     "effect": f"unanswered 里有 {len(self.not_backfilled)} 条 appmsg 没有内容（导出写 "
                               "msg_parts 之前入库的历史，或载荷为空 / 解不开），取不到；"
                               "其余没答的不是 appmsg、不属于该会话或还没导出"},)
        return ()

    @property
    def hint(self) -> str | None:
        """下一步（`appmsg rebuild` 只有 CLI 命令，故两个入口都点名 CLI）。没回填但已有答案
        （只答了位置 / 名片）时不给：答案本身说明了能取到什么。"""
        if not self.backfilled:
            return None if (self.parts or self.extras) else "请先运行 CLI：agent-wechat appmsg rebuild"
        if self.not_backfilled:
            return ("请跑一次 CLI：agent-wechat appmsg rebuild（幂等）补齐历史；"
                    "之后仍没有的是载荷为空或解不开的 appmsg")
        return None


def message_parts(contact: str, *, keys: Sequence[str], account: str | None = None,
                  deny: frozenset[str] = frozenset()) -> MessagePartsResult | NeedConfirm:
    """消息 → appmsg 结构化内容（spec §4.5 的 `get_message_parts`）。

    `keys` 只答**属于该会话**的：`msg_key = account|chat_md5|shard|local_id|create_time`，第二段对不上
    的一律静默略过——与 `message_media` 的 keys 路径**同一条约定**（那里的注释：`chat_md5`
    一滤不能少，否则别的会话的内容会被冠上本次解析出的 `chat_id` 报出去）。`msg_parts` 里
    没有的 key 也不出现在结果里。返回顺序按 `keys`（去重后、保序）。

    **判据**：`parts` 为空**不等于**「这个会话没有 appmsg」——`backfilled=False` 时全部
    appmsg 都取不到，入口必须把这两件事分开说（丙 R23）。

    索引库读不了抛 `errors.IndexUnavailable`（不是空结果）：一个空 `parts` 只会把「库坏了」
    谎报成「这些消息没有可读内容」——与 `message_media` 同款翻译。
    """
    contact = _core.need_text("contact", contact)
    if not store.DB_PATH.exists():
        raise errors.IndexMissing("本地索引还不存在", hint="请先运行一次导出")
    ctx = _core.ChatContext(account)
    chat_id = ctx.resolve(contact, deny=deny)
    if isinstance(chat_id, NeedConfirm):
        return chat_id
    retrieval.ensure_allowed(chat_id, deny, shown=contact)   # 读取范围（MCP 入口传入，CLI 不传）
    prefix = messages.msg_key_prefix(ctx.account, messages.chat_md5(chat_id))
    # 去重保序在**这里**做（与 `message_media` 的 `list(dict.fromkeys(keys))` 同位置）：
    # 入口只管把逗号串拆成 list，归属过滤与去重是入口策略。
    # 再判一次索引库在不在：上面那次检查之后还要解析账号与会话（读 contact.db 快照，秒级），
    # 这期间 `purge --index` 可能删掉索引；不判的话这里的 `store.open()` 会把空库建回来。
    if not store.DB_PATH.exists():
        raise errors.IndexMissing("本地索引还不存在", hint="请先运行一次导出")
    try:
        with store.open() as con:
            # MCP 短键与 v10 前的 4 段旧键先换成完整键（`store.resolve_msg_key`），再按会话前缀
            # 过滤、去重保序——短键不带前缀，先过滤会把它们全滤掉
            given = list(dict.fromkeys(keys))
            full_of = store.resolve_msg_key_map(con, ctx.account, given)
            wanted = [k for k in dict.fromkeys(full_of.values()) if k.startswith(prefix)]
            # 已立碑的消息不答（`purge --chat` 的承诺，同 get_context）：滤掉后自然归进 unanswered
            tombs = exclusions.excluded_keys(con, wanted, batch=store.KEYS_BATCH)
            wanted = [k for k in wanted if k not in tombs]
            got = store.msg_parts_by_keys(con, wanted)
            # EA-041：与 parts 同一趟、同一个 wanted 集合读出原始载荷，解析在库外做。
            extras_raw = store.extras_by_keys(con, wanted)
            # 「回填过没有」只能由表的状态回答（`count_msg_parts` 不 join messages）：
            # join 出来的条数会把「未回填」与「本来就没有可读内容」混成一种（丙 R23）。
            # 存成**布尔**（不是条数）：入口要的是「回填过没有」这一个判断，条数没人用，
            # 而一个叫 `backfilled` 的 int 字段读起来像布尔、用起来像计数（两边都骗）。
            backfilled = store.count_msg_parts(con, ctx.account) > 0
            # 「缺内容的 appmsg」与「本来就不是 appmsg」按**这条消息在索引里的类型**分：是 appmsg
            # 却不在 msg_parts 里，就是导出写 msg_parts 之前入库的历史（或载荷为空），跑回填可补。
            # 只问 `wanted` 里没答出的那些——它已按会话前缀与墓碑滤过，DENY 在入口就拒了，
            # 不会借这个信号泄露别的会话或已销毁消息的类型。
            missing = [k for k in wanted if k not in got]
            late: set[str] = set()
            for i in range(0, len(missing), store.KEYS_BATCH):
                chunk = missing[i:i + store.KEYS_BATCH]
                late.update(k for (k,) in con.execute(
                    f"SELECT msg_key FROM messages WHERE msg_key IN ({','.join('?' * len(chunk))}) "
                    "AND msg_type = ?", (*chunk, messages.TYPE_APPMSG)))
    except (sqlite3.Error, OSError) as exc:
        raise errors.IndexUnavailable(
            f"本地检索库不可用：{errors.redact(str(exc))}",
            hint="索引库可能损坏；" + errors.INDEX_REPAIR_HINT
        ) from exc
    out: list[MessagePart] = []
    unparsed = rejected = dropped_blobs = 0
    answered: set[str] = set()
    for key in wanted:
        row = got.get(key)
        if row is None:               # 是 appmsg 的已记进 `late`；其余是非 appmsg 或没导出
            continue
        answered.add(key)
        parsed, outcome, blobs = _decode_part(row[3])
        # **无条件累加**：`rejected` / `unparsed` 两条路径的第三项恒为 0（`_decode_part` 的
        # 早退），所以不必按 outcome 分支——分了反而是把「计数口径」和「成功与否」绑在一起。
        dropped_blobs += blobs
        if outcome == "rejected":
            rejected += 1
        elif outcome == "unparsed":
            unparsed += 1
        elif parsed is not None:
            out.append(MessagePart(key, parsed, row[2]))   # 四元组的第三项是 ref_msg_key
    # 位置/名片：**按 `wanted` 保序**（与 `parts` 同一个序），解析失败的静默略过
    # （「解不开」与「没有」在这一族不可分，理由见 `_decode_extra`）。
    extras = tuple(ExtraPart(key, x) for key in wanted
                   if (row2 := extras_raw.get(key)) is not None
                   and (x := _decode_extra(row2[0], row2[1])) is not None)
    answered |= {e.msg_key for e in extras}
    return MessagePartsResult(parts=tuple(out), unparsed=unparsed, rejected=rejected,
                              dropped_blobs=dropped_blobs, backfilled=backfilled,
                              extras=extras,
                              unanswered=tuple(k for k in given if full_of[k] not in answered),
                              not_backfilled=tuple(k for k in given if full_of[k] in late))


@dataclass(frozen=True)
class ChatIndexResult:
    """chat_index 的返回（当前只有 CLI 入口消费）。

    `file is None` = **一个文件都没写**：`{--out}` 下一个已导出的会话都没有。这不是错误
    （用户还没导过），但**也不写一张空壳页面**——「共 0 个会话」的页面与「索引页坏了」
    在用户眼里一模一样，空产物比没有产物更难分辨。

    `degraded` **今天没有生产者，恒为 `()`**：本用例没有任何降级来源（不构造 reader，索引
    读不了是抛 `IndexUnavailable` 而不是降级；「索引里查不到某个会话」是逐行呈现）。保留它是
    因为它是四个结果 dataclass 的**统一信封形状**——CLI/MCP 对所有结果一视同仁地读它。
    """

    out_dir: str
    file: str | None
    chats: int
    degraded: tuple[Degradation, ...] = ()


def chat_index(out_dir: str | None = None, account: str | None = None) -> ChatIndexResult:
    """把 `{--out}/{账号目录}` 下**该账号所有已导出的会话**列成一页 `{--out}/{账号目录}/index.html`。

    总目录页**按账号**生成（ADR-0004）：`--account`（缺省当前账号）只列自己目录下的会话，
    另一个账号的同名会话不会混进来，也不会被覆盖。旧布局（`{--out}/index.html` 与
    `{--out}/{chat_md5}/`）归属不明，不读取、不改写、不删除，只在 `degraded` 里提示。

    枚举 `{out}/{ns}/*/chat/index.html`（T9 的落盘布局，`chat_md5` 就是那个目录名），
    会话名与条数**一次查库**取回（`GROUP BY chat_md5`；逐会话一条 SQL 在真机 772 个
    会话上是 772 次往返）。索引里查不到的会话（导出之后重建过索引 / `purge --index`）
    回落成 `messages.degraded_chat_id` 的 `md5:{chat_md5}` 形态——**不自造第三种写法**，
    那个函数存在的理由就是生产端与解析端共用一种形态。

    **没有任何账号目录时先返回、不解析账号**：没有产物就没有要查的名字，`chat index` 在
    「还没导出过任何会话」时必须是零依赖可用的（不碰微信目录、不碰索引库）。

    会话名**只用索引库里的 `chat_id`**，不取展示名：`reader._contacts_all_cached()` 是
    `contacts(limit=5000)` 的 5000 行窗口，窗口外的会话会静默回落裸 id（真机 772 个会话
    只有 18% 在窗口内）——那条已 park，别在这里顺手接上。

    `out_dir` 落在微信容器目录之内时**拒绝**（C-11）——在任何读取之前叫停。

    **与 `purge` 互斥**（输出根落在 `HOME_DIR` 内且已存在时——默认导出根，或落在数据目录内的
    自定义 `--out`）：`purge --chat` / `--media` / `--all` 会删总目录页与 `media/<md5>/`，而本命令是
    「先枚举目录、再写页」——两者交错时，枚举发生在删除之前、写页发生在删除之后，被删的会话就那样
    留在索引页上（死链 + 条数）。互斥用任务注册表：`tasks.claim` 在有销毁在跑时拒绝登记；销毁那边
    登记后查 `running()`，看见本命令的记录也拒绝——两种先后顺序各有一方看得见对方。不在 purge 删除面
    里的自定义 `--out`（以及导出根还不存在时）不占记录、保持零依赖。
    """
    if out_dir:
        private.refuse_container_out(out_dir)
    # 与 `chat_export` 同款绝对化：`--out` 给相对路径时，`out_dir`/`file` 才是能直接打开、
    # 也能与 `chat export` 对齐的路径。
    out_root = _resolve_out(out_dir)
    try:
        home_root = private.HOME_DIR.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        # 符号链接环 / 权限 / 超长路径：判不出导出根是否在 HOME 的销毁面里就 fail-closed，
        # 不让裸 RuntimeError / OSError 穿出 core（CLI 会印 traceback、MCP 报内部错误）。
        raise errors.HomeUnavailable(
            f"数据目录无法解析，无法确认导出目录是否在销毁范围内：{private.HOME_DIR}",
            hint=f"{exc}；请检查 AGENT_WECHAT_HOME 是否为符号链接环或不可读") from exc
    if not out_root.is_relative_to(home_root) or not out_root.exists():
        # 不在 purge 的删除面（HOME_DIR）里，或导出根都还没有：没有要互斥的写盘，保持零依赖。
        return _write_index(out_root, account)
    # 登记本身就是互斥：有销毁（`purge` 任一形态）在跑时 `tasks.claim` 抛 `TaskBusy`；本命令
    # 登记之后才开始的销毁则在它自己的 `running()` 检查里看见这条记录而拒绝。自定义 --out
    # 若落在 HOME_DIR / media 之下同样属于删除面，必须一视同仁登记。
    with tasks.claim("chat_index"):
        return _write_index(out_root, account)


def _index_account(account: str | None) -> str | None:
    """`chat index` 为哪个账号生成总目录页。

    显式 `--account` 照常经 `_core.ChatContext`（`resolve_account`）校验目录存在；省略时先按
    当前登录账号解析；微信未运行（`AccountNotFound`）时回落到**索引里已有的账号**——只有
    唯一一个就直接用，一个都没有返回 None，多个账号无法代替用户选择，报账号错误并列出候选。
    这样在没有微信运行态的环境里重建索引页也能成功。索引库不在时**不打开它**（不建库）。"""
    try:
        return _core.ChatContext(account, fresh=True).account
    except errors.AccountNotFound:
        if account is not None:
            raise
    if not store.DB_PATH.exists():
        return None
    try:
        with store.readonly_scope(), store.open() as con:
            accts = [r[0] for r in con.execute(
                "SELECT DISTINCT account FROM messages ORDER BY account")]
    except (sqlite3.Error, OSError) as exc:
        raise _index_unavailable(exc) from exc
    if len(accts) <= 1:
        return accts[0] if accts else None
    raise errors.AccountNotFound(
        f"微信未运行，索引里有 {len(accts)} 个账号，无法确定当前账号",
        hint="用 --account 显式指定：" + "、".join(accts))


def _index_unavailable(exc: BaseException) -> errors.IndexUnavailable:
    return errors.IndexUnavailable(
        f"本地检索库不可用：{errors.redact(str(exc))}",
        hint="索引库可能损坏；" + errors.INDEX_REPAIR_HINT)


def _write_index(out_root: pathlib.Path, account: str | None) -> ChatIndexResult:
    """`chat_index` 的读—渲染—写三段（互斥已由调用方处理）。"""
    # 没有任何账号目录 = 没有要列的东西：不解析账号、不碰索引库（零依赖）。旧布局只提示。
    try:
        has_ns = any(artifacts.is_namespace_dir(p.name) and p.is_dir() for p in out_root.iterdir())
    except FileNotFoundError:
        has_ns = False
    except OSError as exc:
        raise errors.MediaOutputError(
            f"读不了导出目录：{out_root}",
            hint=f"{exc}；检查该目录及其子目录的权限后重试") from exc
    if not has_ns:
        return ChatIndexResult(out_dir=str(out_root), file=None, chats=0,
                               degraded=_core.legacy_degraded(out_root, account, index=True))
    acct = _index_account(account)
    if acct is None:
        raise errors.AccountNotFound(
            "导出目录里有账号目录，但微信未运行、索引里也没有账号，无法确定要为哪个账号生成总目录页",
            hint="用 --account 显式指定账号")
    legacy_degraded = _core.legacy_degraded(out_root, acct, index=True)
    acct_root = artifacts.account_root(out_root, acct)
    # EA-035：枚举 `index.*` 后按 `{chat_md5}` **归并**——此前只枚举 `index.html`，
    # 于是用 `--format md` 导出的会话**永远不出现在索引页上**（`has_md` 只覆盖反方向）。
    # 排序让页面顺序不依赖文件系统。
    found: dict[str, set[str]] = {}
    try:
        # `glob` 是惰性的，OSError（子目录没权限、符号链接环）在**迭代时**才抛：物化要在 try 里，
        # 否则它从 for 循环裸穿出 core（CLI 印 traceback）。
        candidates = sorted(acct_root.glob("*/chat/index.*"))
    except OSError as exc:
        raise errors.MediaOutputError(
            f"读不了导出目录：{acct_root}",
            hint=f"{exc}；检查该目录及其子目录的权限后重试") from exc
    for p in candidates:
        # 白名单：只认**真的两种产物名**（复审 #3）——`index.txt` / `index.md.bak` 这类
        # 外部文件会让条目带一条**必死链**，而 `has_md` 存在的全部意义就是「不印死链」。
        if p.name in ("index.html", "index.md") and index_html.is_chat_dir(p.parent.parent.name):
            found.setdefault(p.parent.parent.name, set()).add(p.name)
    if not found:
        return ChatIndexResult(out_dir=str(acct_root), file=None, chats=0, degraded=legacy_degraded)
    rows: list[tuple] = []
    # 索引库不存在时**不打开**（`store.open()` 会把空 index.db / exclusions.db 建出来）：
    # 按「索引里查不到」回落成 md5 形态——`purge --index` 之后重建索引页不该因此失败。
    # 索引库存在时在只读作用域里打开它（不建库、不迁移）。
    if store.DB_PATH.exists():
        try:
            with store.readonly_scope(), store.open() as con:
                # 两阶段销毁中已立碑但尚未删行的消息不计入条数（与其它读路径同口径）。
                tfilter = search.tombstone_filter(con, acct, alias="messages")
                extra = (" AND " + " AND ".join(tfilter)) if tfilter else ""
                # 只为磁盘上实际存在的会话查名字与条数：把 chat_md5 分批发进 IN，避免对
                # 全账号 messages 做无谓的 GROUP BY（只导出少量会话时尤其明显）。
                md5s = sorted(found)
                for i in range(0, len(md5s), store.KEYS_BATCH):
                    chunk = md5s[i:i + store.KEYS_BATCH]
                    rows += con.execute(
                        "SELECT chat_md5,"
                        f" COALESCE(MAX(CASE WHEN chat_id NOT LIKE '{messages.MD5_PREFIX}%'"
                        " THEN chat_id END), MAX(chat_id)) AS chat_id,"
                        " count(*) AS n FROM messages WHERE account=?"
                        f" AND chat_md5 IN ({','.join('?' * len(chunk))})"
                        f"{extra} GROUP BY chat_md5",
                        (acct, *chunk)).fetchall()
        except (sqlite3.Error, OSError) as exc:
            # 与 chat_export 同一口径：索引读不了就什么都答不了，且裸异常不得逃出 core 层。
            # 退回「没有已导出的会话」是**谎报**——产物明明在，用户会以为导出白做了。
            raise _index_unavailable(exc) from exc
    indexed = {r[0]: r for r in rows}
    entries = []
    for chat_md5, names in sorted(found.items()):   # {out}/{ns}/{chat_md5}/chat/index.*
        row = indexed.get(chat_md5)
        entries.append(index_html.ChatIndexEntry(
            chat_md5=chat_md5,
            chat_id=row[1] if row else "",
            label=row[1] if row else messages.degraded_chat_id(chat_md5),
            messages=row[2] if row else None,  # 查不到时**未知**：`None`，不是 0 条
            has_md="index.md" in names,
            has_html="index.html" in names))
    target = private.ensure_tree(acct_root) / "index.html"
    try:
        private.atomic_write(target, index_html.render(entries).encode("utf-8"))  # 不留半截页
    except OSError as exc:
        # 单个产物写失败**不吞**（与 `chatview.write` 的多产物取舍不同）：这里只有一个文件，
        # 吞掉就是「退出码 0、什么都没有」，而索引页正是用户唯一的入口（同 moments_export）。
        raise errors.MediaOutputError(f"写产物失败：{target}") from exc
    try:
        target.chmod(0o600)                   # 尽力而为：权限没收紧不该让产物作废
    except OSError:
        pass
    return ChatIndexResult(out_dir=str(acct_root), file=str(target), chats=len(entries),
                           degraded=legacy_degraded)
