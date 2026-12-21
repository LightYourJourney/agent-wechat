"""关键词检索：FTS5 trigram（≥3 字精确子串）+ 短词索引（1-2 字，v14）+ LIKE 兜底。

大小写口径按查询长度分两种（用户决定）：
- ≥3 字：trigram 的 Unicode 简单折叠（Ä/ä、Σ/σ/ς、全角 Ａ/ａ 互配；ß 不等于 ss）。FTS 用不了时的
  逐行兜底按同一口径折叠（`fts_fold` / `folded_contains`），结果与 FTS 逐条一致；
- 1–2 字：短词索引与 LIKE 都**只折叠 ASCII**（`ä` 不命中 `Ä`），两者逐条相同。

语义检索在 `vector.py`，三路融合（关键词 / 语义 / 派生文本）在 `retrieval.py`。
"""
from __future__ import annotations

import functools
import itertools
import re
import sqlite3
import string
from collections.abc import Collection

from . import errors, messages, store
from .errors import SearchInputError

# 命中行的列清单（fts / like 两条路径共用；两处 SQL 曾各抄一份）
_HIT_COLUMNS = (
    messages.column_list("id", "msg_key", "chat_id", "shard", "local_id", "ts",
                         "msg_type", "sender_id", prefix="m.")
    + f", {store.SENDER_EXPR} AS sender_name, "
    + messages.column_list("is_self", "content", "media_hint", prefix="m.")
    + f", m.{messages.SOURCE_GONE_COLUMN}")      # 出口前换成 `source_deleted`（只在为真时）

# 命中计数（`count_only`）的最小列：只够按会话数条数，不连名册、不取正文。与 `_HIT_COLUMNS`
# 是两种形态；两路函数用 `count_only` 参数在两者之间切，形态由这两个常量定义。
_COUNT_COLUMNS = "m.id, m.chat_md5, m.chat_id"

_RECENT_COLUMNS = (messages.column_list(*messages.ROW_COLUMNS, prefix="m.")
                   .replace("m.sender_name", store.SENDER_EXPR + " AS sender_name")
                   + f", m.{messages.SOURCE_GONE_COLUMN}")


def fts_phrase(q: str) -> str:
    """FTS5 字符串转义：包成双引号短语（trigram 支持子串短语匹配）。

    **公开**：`derived.search_derived` 的 FTS 支路也走它（同一个查询在两路必须给同一语义），
    所以它是全项目唯一一份转义，而不只是本模块的内部函数。
    """
    return '"' + q.replace('"', '""') + '"'


def chat_filter(con: sqlite3.Connection, account: str, chat_id: str,
                alias: str = "m") -> tuple[str, list[str]]:
    """「这个会话」的 WHERE 片段与参数：真名与退化 `md5:<hex>` 两种 `chat_id` 形态都算。

    此前关键词 / 派生 / 上下文邻居各自写 `chat_id = ?`，语义路却按 `chat_md5`——同一会话两种
    形态并存（自愈是尽力而为）时，带会话过滤的关键词只搜到与入参同形态的那一半。判据本身与
    `messages.ChatIdentity` 一致（md5 或两种 id 之一）。

    **不一律写 `chat_md5 = ? OR …`**：`chat_md5` 上没有索引，OR 一带上它就是整账号扫描
    （60 万行合成库实测 30 ms → 2.3 s）。真名入参时全部形态就是「真名 + 退化 id」两种
    （md5 由真名算出，不会有第三种名），按 `idx_msg_chat_ts` 走；退化形态只有真的存在时才带上。
    入参本身是退化 id 时真名不可反推，只能靠 `chat_md5` 找（那条路径少见：会话名本就没解析出来）。
    """
    ident = messages.ChatIdentity.of(account, chat_id)
    a = alias
    if ident.md5 != messages.md5_of(chat_id):
        return (f"({a}.chat_md5 = ? OR {a}.chat_id IN (?, ?))",
                [ident.md5, chat_id, ident.degraded_id])
    if con.execute("SELECT 1 FROM messages WHERE account=? AND chat_id=? LIMIT 1",
                   (account, ident.degraded_id)).fetchone() is None:
        return f"{a}.chat_id = ?", [chat_id]
    return f"{a}.chat_id IN (?, ?)", [chat_id, ident.degraded_id]


def not_tombstoned(alias: str = "m") -> str:
    """WHERE 片段：消息**本身**不在排除清单里（`purge --chat` 的墓碑）。

    `purge --chat` 是两段式（先单独提交墓碑、再开事务删行）：删行事务没提交的窗口里（或第二段
    失败后），消息行还在——三路检索要自己认墓碑，不能指望行已经被删。**按消息判、不按会话判**：
    `--undo` 会清掉整个会话的墓碑，而 purge 之后新到的消息照常进索引、应可检索。
    与 `exclusions.count_unblocked` 同口径（新键 + v10 之前 4 段旧键），按主键查、只作用在候选行上。
    """
    return ("NOT EXISTS (SELECT 1 FROM exclusions.excluded x WHERE x.msg_key IN "
            f"({alias}.msg_key, {messages.LEGACY_KEY_SQL.format(p=alias + '.')}))")


def tombstone_filter(con: sqlite3.Connection, account: str, alias: str = "m") -> list[str]:
    """该账号**有墓碑**时返回 `[not_tombstoned(alias)]`，没有返回 `[]`（直接 extend 进 WHERE）。

    谓词要对每条候选行查一次排除清单：聚合/整会话这类读全行的查询会被它拖慢一个量级
    （60 万行合成库 `chats_in_index` 实测 0.95 s → 9 s），而绝大多数账号一条墓碑都没有。
    先按 `idx_excluded_chat` 探一下，没有就不加；有的话按会话预筛（见下）。探针与主查询不在同一快照：其间新提交的
    墓碑对应的行在删行事务提交前仍可能返回——等同于这次读早一步发生，不是新的不一致。
    """
    md5s = [r[0] for r in con.execute(
        "SELECT DISTINCT chat_md5 FROM exclusions.excluded WHERE account=? LIMIT ?",
        (account, _PREFILTER_MAX + 1))]
    if not md5s:
        return []
    if len(md5s) > _PREFILTER_MAX or not all(isinstance(h, str) and _MD5_RE.fullmatch(h)
                                              for h in md5s):
        return [not_tombstoned(alias)]
    # 墓碑是永久的（挡重新导出）：只要清过一个会话，逐行查就会一直拖着整个账号。先按会话
    # 预筛——不在任何被清过的会话里的行直接放行，只有那几个会话的行才查排除清单。
    # md5 已校验为 32 位小写十六进制，内联成字面量（谓词不带占位符，见上）。
    listed = ", ".join(f"'{h}'" for h in md5s)
    return [f"({alias}.chat_md5 NOT IN ({listed}) OR {not_tombstoned(alias)})"]


_PREFILTER_MAX = 500                     # 被清过的会话再多就不内联了，退回逐行查
_MD5_RE = re.compile(r"[0-9a-f]{32}")


def _is_structural(msg: str) -> bool:
    """sqlite 报的是「索引库结构不完整」（可降级），还是别的失败（要翻译/重抛）。"""
    return "no such table" in msg or "no such column" in msg


def _structural_degrade(notes: list[dict], msg: str) -> None:
    """结构不完整 → 追加降级说明；同一能力只记一条（FTS 支路记过之后 LIKE 又撞同一堵墙）。"""
    if any(n["capability"] == "search_fts" for n in notes):
        return
    notes.append({"capability": "search_fts",
                  "effect": f"索引库结构不完整（{msg}）——已退回 LIKE 兜底；"
                            "重跑一次导出会自动补齐索引结构（不要为此 purge --index："
                            "那是数据销毁，会删掉人工编辑的文本与事实记忆）"})


def _runtime_failure(msg: str) -> errors.IndexUnavailable:
    """非结构类的 sqlite 失败 = **库侧**运行时问题（写锁/损坏/内存）。

    F6（T6 复审）：此前一律塞进 `SearchInputError`（语义是入参不合法），
    「等写者结束再试 / 重建库」这条可执行动作到不了用户。
    """
    return errors.IndexUnavailable(
        f"检索失败：{errors.redact(msg)}",
        hint="索引库可能被占用或损坏：等导出/构建结束后重试；持续失败时：" + errors.INDEX_REPAIR_HINT)


_INT64_MIN, _INT64_MAX = -(1 << 63), (1 << 63) - 1


def check_ts(name: str, value: int | None) -> None:
    """时间窗入参的值域闸：超出 SQLite INTEGER（int64）的值此前在绑定时抛裸 `OverflowError`，
    穿出 core 层（MCP 报「内部错误」、web 界面直接断连接）。"""
    if value is not None and not _INT64_MIN <= int(value) <= _INT64_MAX:
        raise SearchInputError(f"{name} 超出范围（须在 64 位整数内）",
                               hint="时间窗参数是 unix 秒")


def check_text(query: str) -> None:
    """检索串能不能编码成 UTF-8。孤立的 UTF-16 代理字符（被截断的 emoji 如 `"\\ud83d"`；非 UTF-8 的
    命令行参数也会被 Python 解成 `\\udcXX`）在绑定 SQL 参数时抛裸 `UnicodeEncodeError`，穿出 core 层
    （MCP 报「内部错误」）。按入参拒。"""
    try:
        query.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise SearchInputError(
            "检索串含无法编码的字符（孤立的代理字符，常见于被截断的 emoji 或非 UTF-8 的输入）",
            hint="去掉这个字符后重试；命令行请在 UTF-8 终端里输入") from exc


def _check_and_where(query: str, account: str, after_ts: int | None,
                     before_ts: int | None, exclude_chats: Collection[str]
                     ) -> tuple[list[str], list[object]]:
    """入参闸 + 公共 WHERE 片段（账号、时间窗、DENY）与参数。`search` 与 `chat_hit_counts` 共用，
    两处的过滤口径不会漂开；墓碑与会话片段要查库，由各自在开库后追加。"""
    if not query.strip():
        # EA-073：空/全空白 query 曾退化成 LIKE '%%'（全表匹配）——在入口直接拒绝，
        # 别让一次手滑变成全表扫。
        raise SearchInputError("检索串不能为空（或全空白）")
    if "\x00" in query:
        # F6：NUL 是**入参**问题（FTS 的 MATCH 会拒它）——按入参拒，不混进「库侧失败」。
        raise SearchInputError("检索串不能包含 NUL 字符")
    check_text(query)
    check_ts("after_ts", after_ts)
    check_ts("before_ts", before_ts)
    where: list[str] = ["m.account = ?"]
    args: list[object] = [account]
    if after_ts is not None:
        where.append("m.ts >= ?")
        args.append(int(after_ts))
    if before_ts is not None:
        where.append("m.ts < ?")
        args.append(int(before_ts))
    if exclude_chats:
        where.append(f"m.chat_md5 NOT IN ({','.join('?' * len(exclude_chats))})")
        args.extend(messages.chat_md5(c) for c in exclude_chats)
    return where, args


def _fts_desynced(con: sqlite3.Connection) -> bool:
    """外部内容表本身会回读 messages，只有影子表能区分空索引与正常的零命中。"""
    return (con.execute("SELECT 1 FROM messages_fts_docsize LIMIT 1").fetchone() is None
            and con.execute("SELECT 1 FROM messages LIMIT 1").fetchone() is not None)


# 稠密 FTS 命中短路阈值：限量探针数到这么多命中就改用「最新消息窗口 + FTS 过滤」。
# 普通路径把全部命中按 ts 排序，高频词代价随命中量线性涨；窗口路径只碰最近 cap 行。
_FTS_DENSE = 2000
_FTS_DENSE_WINDOW_FACTOR = 32
_FTS_DENSE_WINDOW_MIN = 2000
_FTS_DENSE_WINDOW_MAX = 20_000


def _body_route(con: sqlite3.Connection, q: str, w: str, args: list[object], limit: int,
                *, columns: str, like_columns: str, join: str, order: str, notes: list[dict],
                count_only: bool
                ) -> tuple[list[sqlite3.Row], str, bool]:
    """正文一路的选路：FTS → 短词索引 → LIKE 兜底；`search` 与 `chat_hit_counts`
    （`_body_match_rows`）共用，避免两份选路逻辑日后各自漂移。

    `columns` / `join` / `order` 由调用方给（完整命中的 `_HIT_COLUMNS` + 名册 + snippet，
    或只计数的 `_COUNT_COLUMNS`）；`count_only` 透传给 `_short_rows`。
    返回 `(rows, mode, reliable)`；`reliable=False` 表示 LIKE 兜底也结构性失败
    （计数侧据此区分「正常的零命中」与「数不可靠」）。FTS 失同步时退回逐行扫描，结果可靠。`notes` 记降级说明（计数侧传空表丢弃）。
    """
    mode = "fts"
    bulk = False
    bulk_interrupted = False
    rows: list[sqlite3.Row] = []
    failed = False
    if len(q) >= 3:
        # trigram 对 1–2 字恒不命中：短查询直接走短词索引 / LIKE，避免无谓 MATCH，也避免
        # messages_fts 结构不完整时把 mode 提前置 like 而跳过尚可用的短词索引。
        match_expr = "{content} : " + fts_phrase(q)
        try:
            # 稠密命中短路：普通 FTS 查询先物化全部命中再按 ts 排序，高频词（如 20% 消息
            # 命中）在 10 万消息库上要几百毫秒。先限量探测命中量；超过阈值时改在「最新的
            # 有限消息窗口」里做 FTS 过滤，凑够 limit 即用（窗口内已按同一 order 排序，
            # 结果是精确 top-limit）；窗口不足则回落普通 FTS 查询，输出与旧路径逐条一致。
            if order and not count_only and limit > 0:
                probe = con.execute(
                    "SELECT count(*) FROM (SELECT 1 FROM messages_fts "
                    "WHERE messages_fts MATCH ? LIMIT ?)",
                    (match_expr, _FTS_DENSE)).fetchone()[0]
                if probe >= _FTS_DENSE:
                    cap = min(max(limit * _FTS_DENSE_WINDOW_FACTOR, _FTS_DENSE_WINDOW_MIN),
                              _FTS_DENSE_WINDOW_MAX)
                    # 沿时间索引从新到旧只读有限窗口（不碰全量命中），在 Python 里按与 trigram
                    # 相同的 `fts_fold` 折叠判断子串；凑够 limit 条后再按 id 回 FTS 取 snippet
                    # （MATCH 保证高亮格式与原路径逐字节一致）。窗口装不下 limit 条时回落普通
                    # FTS 查询，保证答案与旧路径逐条相同。
                    win = con.execute(
                        f"SELECT m.id, m.content FROM messages m WHERE {w}{order} LIMIT ?",
                        [*args, cap]).fetchall()
                    needle = fts_fold(q)
                    ids: list[int] = []
                    for r in win:
                        content = r[1]
                        if isinstance(content, str) and needle in fts_fold(content):
                            ids.append(r[0])
                            if len(ids) >= limit:
                                break
                    if len(ids) >= limit or len(win) < cap:
                        if ids:
                            marks = ",".join("?" * len(ids))
                            dense_sql = (
                                f"SELECT {columns} FROM messages_fts "
                                f"JOIN messages m ON m.id = messages_fts.rowid {join} "
                                f"WHERE messages_fts MATCH ? AND m.id IN ({marks}){order} LIMIT ?")
                            rows = con.execute(dense_sql, [match_expr, *ids, limit]).fetchall()
                        else:
                            rows = []
                    # else: 窗口里命中不足 limit，走下面的普通 FTS 查询（稀疏/窗口之外命中）
            if not rows:
                # MATCH 限定到 content 列：messages_fts 还有 chat_id 列，不限定时恰好是会话 id
                # 子串的查询（某个 username 的前缀、`chatroom`）会命中该会话的全部消息——正文里
                # 并没有这个词，且与只查 content 的 LIKE 路答案不同。
                sql = (f"SELECT {columns} FROM messages_fts "
                       f"JOIN messages m ON m.id = messages_fts.rowid {join} "
                       f"WHERE messages_fts MATCH ? AND {w}{order} LIMIT ?")
                rows = con.execute(sql, [match_expr, *args, limit]).fetchall()
            # 首次导出的 FTS 批量路径进行中：全文索引要到导出结束才一次建好，此前 MATCH 恒空。
            if not rows and con.execute(
                    "SELECT 1 FROM fts_bulk_pending LIMIT 1").fetchone() is not None:
                bulk = True
                # 区分「进行中」与「进程已被杀、触发器还没修」——只读入口不写库修复，
                # 但提示必须说准（后者要重跑一次导出，不是等它自己结束）。
                bulk_interrupted = store.fts_bulk_interrupted(con) > 0
        except sqlite3.DatabaseError as exc:
            msg = str(exc)
            if _is_structural(msg):
                rows = []
                mode = "like"            # 降级要说出来：不再假报 mode=fts
                failed = True            # 计数侧不能把这种结构缺失报成「完整」
                _structural_degrade(notes, msg)
            else:
                raise _runtime_failure(msg) from exc
    if bulk:
        effect = ("首次导出被中断：全文索引尚未建好（需重跑一次导出修复），"
                  "此前逐行扫描检索（结果只含已入库的部分，较慢）"
                  if bulk_interrupted else
                  "首次导出进行中：全文索引在导出结束时一次建好，"
                  "此前逐行扫描检索（结果只含已入库的部分，较慢）")
        notes.append({"capability": "search_fts", "effect": effect})
    desynced = False
    if not rows and mode == "fts" and not bulk and len(q) >= 3:
        # F1（T6 复审）：`connect()` 的 `CREATE VIRTUAL TABLE IF NOT EXISTS` 会把**被删掉的**
        # messages_fts 静默重建为**空索引**（不回填）——此后 MATCH 恒 0 行，与「真的没搜到」
        # 逐字节相同。两个 O(1) 探针把这两种「空」分开：影子表 `messages_fts_docsize` 有行
        # ⟺ 索引里有行（直接扫 messages_fts 不行——外部内容表会去读内容表，空索引照样"有"行）。
        # 03-C：认出失同步后**不再返回空集**，与短词索引失同步同一立场——退回逐行折叠扫描（命中与
        # trigram 逐条一致，只是慢），否则 FTS 路与 LIKE / 短词路对同一个词答案不同。
        try:
            desynced = _fts_desynced(con)
        except sqlite3.DatabaseError as exc:
            if not _is_structural(str(exc)):
                raise _runtime_failure(str(exc)) from exc
            _structural_degrade(notes, str(exc))
            desynced = False
        if desynced:
            mode = "like"
            notes.append({"capability": "search_fts",
                          # 措辞**中立**：这条 effect 随 MCP 信封出门，写死 CLI 的命令名就是
                          # 让 agent 读到一个它敲不了的东西（EA-096 的裁定：core 中立 +
                          # 入口补后缀——同一批已把 4 处同类文案改成「重跑一次导出即可重建」）。
                          "effect": "FTS 索引失同步：索引里一行都没有而消息表非空——这次检索已退回逐行"
                                    "扫描（结果完整，较慢）；重跑一次全量导出即可重建"})
    short = None
    if not rows and mode == "fts" and not bulk and len(q) <= 2:
        # v14：1–2 字走短词索引（命中集合与下面的 LIKE 逐条相同）；没补完 / 失同步 / 结构不完整
        # 时返回 None，照旧 LIKE（说明已记进 notes）
        short = _short_rows(con, q, w, args, limit, notes, count_only=count_only)
        if short is not None:
            rows, mode = short, "short"
    if short is None and not rows and (mode == "like" or len(q) <= 2 or bulk):
        # trigram 无法匹配 <3 字符 → LIKE 兜底（有 chat 过滤则快，无过滤为全表扫）
        mode = "like"
        try:
            if len(q) >= 3:
                # ≥3 字本该走 FTS（这里是结构不完整 / 批量灌库中的逐行兜底）：大小写折叠与
                # trigram 一致（`fts_fold`），否则同一个词换条路命中就不同。1–2 字仍是 LIKE
                # 的「只折叠 ASCII」，与短词索引逐条相同（用户决定，见模块头）。
                match, needle = folded_contains(con, "m.content"), fts_fold(q)
            else:
                match, needle = "m.content LIKE ? ESCAPE '\\'", _like_pattern(q)
            rows = con.execute(
                f"SELECT {like_columns} FROM messages m {join} "
                f"WHERE {match} AND {w}{order} LIMIT ?", [needle, *args, limit]).fetchall()
        except sqlite3.DatabaseError as exc:
            msg = str(exc)
            if _is_structural(msg):
                rows = []
                failed = True
                _structural_degrade(notes, msg)
            else:
                raise _runtime_failure(msg) from exc
    return rows, mode, not failed


def search(query: str, chat_id: str | None = None, limit: int = 20,
           account: str | None = None, *,
           after_ts: int | None = None, before_ts: int | None = None,
           exclude_chats: Collection[str] = ()) -> dict:
    """返回 {"hits": [...], "mode": "fts"|"short"|"like", "total": n, "degraded": [...]}。

    `short`（v14）：1–2 字查询走短词索引，命中集合与 `like` 逐条相同（见 `store.SHORT_FTS_DDL`）；
    索引没补完、失同步或结构不完整时照旧 `like`，原因记进 `degraded`（`search_short`）。

    **两路关键词**（第十轮）：正文（`messages_fts` / LIKE）与辅助文本（`msg_aux_fts`：引用原文、
    合并转发的子消息正文，schema v13）。两路共用同一组 WHERE（账号、会话、时间窗、DENY、墓碑），
    按 `msg_key` 去重——**与正文同时命中按正文算**；只在辅助文本里命中的 hit 多两个键：
    `matched_in`（`quote` / `forwarded`）与 `matched_text`（命中的那段辅助文本全文，给片段遮盖用：
    先遮整段再切，见 `retrieval._hit_snippet`）。合并后按时间从新到旧取前 `limit` 条。`mode` 只描述
    正文那一路。

    account 必传：检索严格限定该账号的数据（多账号索引隔离）。
    时间窗：`after_ts` 含下界、`before_ts` 不含上界（与 `messages_in_range` /
    `media.month_bounds` 同口径）——这是 Phase 05 给统一检索加的参数，默认不限。
    `exclude_chats`：在 SQL 里排除的会话（`AGENT_WECHAT_DENY`），按它们的 `chat_md5` 判。
    必须在取数时排除而不是取回后再滤：先按 `LIMIT` 取再滤，被拒会话的命中会占满候选、
    把放行会话挤出去。**判 md5 而不是 chat_id**：同一会话在索引里可能同时是真名与退化 id
    `md5:<hex>` 两种 `chat_id`，而两者共享同一个 `chat_md5`——比 md5 一个谓词就覆盖两种形态。
    """
    if not account:
        raise SearchInputError("search 需要显式 account（多账号索引隔离）")
    where, args = _check_and_where(query, account, after_ts, before_ts, exclude_chats)

    notes: list[dict] = []
    with store.open() as con:
        try:   # 墓碑探针与会话片段都要查一次库：同样可能撞上损坏
            where.extend(tombstone_filter(con, account))      # 无参数片段，位置不影响 args
            if chat_id:
                # 参数顺序要与片段在 WHERE 里的位置一致：会话片段紧跟 account 之后
                chat_sql, chat_args = chat_filter(con, account, chat_id)
                where.insert(1, chat_sql)
                args[1:1] = chat_args
        except sqlite3.DatabaseError as exc:
            raise _runtime_failure(str(exc)) from exc
        w = " AND ".join(where)
        # 完整命中路径带 snippet 与发送者名册；计数路径只取最小列（见 `_body_match_rows`）。
        rows, mode, _reliable = _body_route(
            con, query.strip(), w, args, limit,
            columns=f"{_HIT_COLUMNS}, snippet(messages_fts, 0, '【', '】', '…', 12) AS snip",
            like_columns=f"{_HIT_COLUMNS}, NULL AS snip",
            join=store.SENDER_JOIN, order=" ORDER BY m.ts DESC, m.id DESC", notes=notes,
            count_only=False)
        aux_rows = _aux_rows(con, query.strip(), w, args, limit, notes)

    hits = [messages.take_source_deleted(dict(r)) for r in rows]
    if aux_rows:
        seen = {h["msg_key"] for h in hits}
        for r in aux_rows:
            if r["msg_key"] in seen:
                continue
            h = messages.take_source_deleted(dict(r))
            if h.get("snip") is None and h.get("matched_text"):
                # 1–2 字走 LIKE，没有 FTS 的 `snippet()`：照同一形状在辅助文本里截一段。否则 MCP 去掉
                # `matched_text` 之后，这条命中只剩一份不含查询词的 `content`，看不出命中在哪
                h["snip"] = _like_snippet(h["matched_text"], query.strip())
            hits.append(h)
        # 与两路 SQL 同一个全序（`ts DESC, id DESC`）：同一秒的消息不论走哪一路命中，名次都由 id 定，
        # 不随 limit 变——否则同秒边界上 top-5 不是 top-10 的前缀（先给正文一路再补辅助文本会排错）。
        hits = sorted(hits, key=lambda h: (-int(h.get("ts") or 0), -int(h.get("id") or 0)))[:limit]
    return {"hits": hits, "mode": mode, "total": len(hits), "degraded": notes}


# 短词索引的三种执行方式，按命中量挑（先数一遍命中，数到 `_SHORT_DENSE` 为止，2 万条约 2 ms）。
# 20 万行合成库实测（不限会话，limit 20）：
# - 少（< `_SHORT_FEW`）：索引驱动，逐条回表再按时间排。罕见字 / 不存在的词 0.2–5 ms。
# - 中：时间索引驱动、索引命中做成 IN 集合。代价随命中量涨（6 万命中约 10 ms）。
# - 多（≥ `_SHORT_DENSE`）：直接按时间从新到旧逐行 LIKE、凑够 limit 就停——这么常见的字前几十行里
#   就有，约 0.1–1 ms；IN 集合要先把十几万命中全取一遍（11 万命中约 75 ms）。答案与索引逐条相同
#   （索引本来就与 LIKE 等价），只是这时逐行判断比查索引便宜。最坏情形（命中全在很久以前）退回整表
#   扫描，即 v14 之前的代价。
_SHORT_FEW = 2000
_SHORT_DENSE = 20000


# 只折叠 ASCII 大小写（不碰 CJK / 全角）；公开名：retrieval 的片段定位也用它。
ASCII_FOLD = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)

_FOLD_FN = "aw_fts_fold"        # 查询连接上临时注册的函数名；**不进触发器与 schema**（见 folded_contains）


@functools.cache
def _fts_fold_table() -> dict[int, str]:
    """trigram 分词器（case_sensitive 0）的逐码位折叠表：`{码位: 折叠后的字符}`，只含会变的。

    **向链接的 SQLite 现问**，不手抄：它做的是 Unicode「简单折叠」，但码表停在较老的 Unicode 版本
    （Python 的 `lower` / `casefold` 都对不上：词尾 ς → σ、ẞ → ß、ß 不展开、İ 不动、新版才有大小写的
    文字不动）。候选是 Python 认为有大小写的码位（都在前两个平面）加上 U+FFFE / U+FFFF（SQLite 读
    UTF-8 时换成 U+FFFD）——FTS 会折叠的码位不出这个集合（`test_search_casefold` 逐码位核对）。
    每个进程首次用到时建一次（约 60 ms，几乎全花在枚举候选上）。
    """
    cps = [i for i in range(1, 0x20000) if not 0xD800 <= i <= 0xDFFF
           and (chr(i).lower() != chr(i) or chr(i).casefold() != chr(i))] + [0xFFFE, 0xFFFF]
    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE VIRTUAL TABLE t USING fts5(c, tokenize='trigram')")
        con.execute("CREATE VIRTUAL TABLE v USING fts5vocab(t, 'instance')")
        con.executemany("INSERT INTO t(rowid, c) VALUES (?, ?)", [(i, chr(i) * 3) for i in cps])
        return {doc: term[0] for term, doc in con.execute("SELECT term, doc FROM v")
                if term[0] != chr(doc)}
    finally:
        con.close()


def fts_fold(text: str) -> str:
    """按 trigram FTS 的口径折叠大小写（逐码位、长度不变）。≥3 字的逐行兜底用它代替 LIKE 的
    「只折叠 ASCII」，与 FTS 命中逐条一致。"""
    return text.translate(_fts_fold_table())


def _fold_sql(text: str | None) -> str | None:
    return fts_fold(text) if isinstance(text, str) else text      # NULL 原样（不命中，同 LIKE）


def folded_contains(con: sqlite3.Connection, column: str) -> str:
    """≥3 字逐行兜底的 WHERE 片段：`column` 按 FTS 口径折叠后含查询串（参数 `fts_fold(查询)`）。

    函数只注册在**这条查询连接**上（deterministic），不进触发器、索引表达式或 schema：没有它的
    连接（sqlite3 命令行、旧版本程序）照样能写这个库。用 `instr` 而不是 LIKE：两边都已折叠，
    再让 LIKE 折一遍 ASCII 是多余的，也省掉通配符转义。`derived.search_derived` 的兜底同样走它。
    """
    con.create_function(_FOLD_FN, 1, _fold_sql, deterministic=True)
    return f"instr({_FOLD_FN}({column}), ?) > 0"


_LIKE_SNIP_CONTEXT = 10         # 命中处前后各留的字数（与 FTS 片段的 12 个词元大致同长）


def _like_snippet(text: str, q: str) -> str | None:
    """LIKE 命中的片段：`…前文【命中】后文…`，形状同 FTS 的 `snippet(…, '【', '】', '…', …)`。
    大小写口径同 LIKE（只折叠 ASCII；逐字映射，下标不错位）。找不到时 None（LIKE 在 NUL 处截断
    比较，理论上会有这种差异）。"""
    i = text.translate(ASCII_FOLD).find(q.translate(ASCII_FOLD))
    if i < 0:
        return None
    j = i + len(q)
    lo, hi = max(0, i - _LIKE_SNIP_CONTEXT), min(len(text), j + _LIKE_SNIP_CONTEXT)
    return (("…" if lo else "") + text[lo:i] + "【" + text[i:j] + "】" + text[j:hi]
            + ("…" if hi < len(text) else ""))


def _like_pattern(q: str) -> str:
    """`%q%`，`\\` / `%` / `_` 按字面量（配 `ESCAPE '\\'`）。"""
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _short_rows(con: sqlite3.Connection, q: str, w: str, args: list[object], limit: int,
                notes: list[dict], *, count_only: bool = False) -> list[sqlite3.Row] | None:
    """1–2 字查询走短词索引（v14，`store.SHORT_FTS`）；用不了时返回 None 并把原因记进 `notes`。

    WHERE 片段与 LIKE 路**是同一个**（`w` / `args`）：账号、会话、时间窗、DENY、墓碑一处判。
    排序 `ts DESC, id DESC`：LIKE 路走 `(account, ts)` 索引倒序扫，同一秒里恰是 id 从大到小。
    没有高亮片段（无内容表不存正文，`snippet()` 用不了），与 LIKE 路一样给 NULL。
    `count_only`（`chat_hit_counts` 用）：只取 `_COUNT_COLUMNS`，不连名册、不排序。
    """
    f = store.SHORT_FTS
    cols = _COUNT_COLUMNS if count_only else f"{_HIT_COLUMNS}, NULL AS snip"
    sj = "" if count_only else f" {store.SENDER_JOIN}"
    order = "" if count_only else " ORDER BY m.ts DESC, m.id DESC"
    try:
        if not store.short_index_ready(con):
            p = store.short_index_progress(con)
            notes.append({"capability": "search_short",
                          "effect": f"短词索引补建中（已补 {p['indexed']}/{p['total']}）——"
                                    "这次 1–2 字检索逐行扫描（结果完整，较慢）；"
                                    "之后的导出 / 同步会接着补"})
            return None
        match = '"' + con.execute(store.SHORT_QUERY_TOKEN, (q,)).fetchone()[0] + '"'
        n = con.execute(f"SELECT count(*) FROM (SELECT 1 FROM {f} WHERE {f} MATCH ? LIMIT ?)",
                        (match, _SHORT_DENSE)).fetchone()[0]
        if n < _SHORT_FEW:       # CROSS JOIN 钉住连接顺序：先取索引命中，再按 rowid 回表
            src = (f"FROM {f} CROSS JOIN messages m ON m.id = {f}.rowid{sj} "
                   f"WHERE {f} MATCH ?")
        elif n < _SHORT_DENSE:
            src = (f"FROM messages m{sj} "
                   f"WHERE m.id IN (SELECT rowid FROM {f} WHERE {f} MATCH ?)")
        else:
            src = f"FROM messages m{sj} WHERE m.content LIKE ? ESCAPE '\\'"
            match = _like_pattern(q)
        rows = con.execute(f"SELECT {cols} {src} AND {w}{order} LIMIT ?",
                           [match, *args, limit]).fetchall()
        if not rows and store.short_index_empty_but_messages_not(con):
            notes.append({"capability": "search_short",
                          "effect": "短词索引失同步：索引里一行都没有而消息表非空——这次 1–2 字"
                                    "检索已退回逐行扫描；重跑一次导出即可重建"})
            return None
        return rows
    except sqlite3.DatabaseError as exc:
        msg = str(exc)
        if not _is_structural(msg):
            raise _runtime_failure(msg) from exc
        notes.append({"capability": "search_short",
                      "effect": f"索引库结构不完整（短词索引：{msg}）——这次 1–2 字检索已退回"
                                "逐行扫描；重跑一次导出即可重建"})
        return None


def _aux_rows(con: sqlite3.Connection, q: str, w: str, args: list[object], limit: int,
              notes: list[dict], *, count_only: bool = False) -> list[sqlite3.Row]:
    """辅助文本那一路：引用原文 / 合并转发子消息正文（`msg_aux_text`，v13）。

    WHERE 片段与正文那一路**是同一个**（`w` / `args`，别名 `m` 指向 messages）：墓碑、DENY、
    会话、时间窗一处判、两路同口径——辅助文本只是「这条消息的另一段可检索文字」，命中的仍是
    那条消息。≥3 字走 trigram FTS（与 `messages_fts` 同分词器），1–2 字走 LIKE：这张表只有引用 /
    合并转发那一小部分消息（量级是正文的百分之几），整表扫一遍是毫秒级，不值得再建一份短词索引
    （还要多一套触发器与补建）。
    结构不完整（极老的库、表被手工删）时降级、不报错；其余库侧失败与正文那一路同样翻成项目异常。
    `count_only`（`chat_hit_counts` 用）：只取 `_COUNT_COLUMNS`，不连名册、不排序。
    """
    # CROSS JOIN 钉住连接顺序：先过辅助文本、再按 msg_key 回表。写成普通 JOIN 时 1–2 字（LIKE）
    # 那一支会被规划成「按时间索引扫整张 messages、逐行回查辅助表」（为了省掉排序），等于整表
    # 扫描——20 万行合成库实测每次 150–200 ms，比正文那一路还慢。
    base = (f"SELECT {_COUNT_COLUMNS} FROM {{src}} "
            f"CROSS JOIN messages m ON m.msg_key = a.msg_key WHERE {{match}} AND {w} LIMIT ?"
            if count_only else
            f"SELECT {_HIT_COLUMNS}, {{snip}} AS snip, a.kind AS matched_in, "
            f"a.text AS matched_text FROM {{src}} "
            f"CROSS JOIN messages m ON m.msg_key = a.msg_key {store.SENDER_JOIN} "
            f"WHERE {{match}} AND {w} ORDER BY m.ts DESC, m.id DESC LIMIT ?")
    if len(q) >= 3:
        sql = base.format(
            snip="snippet(msg_aux_fts, 0, '【', '】', '…', 12)",
            src=f"msg_aux_fts JOIN {store.AUX_TABLE} a ON a.id = msg_aux_fts.rowid",
            match="msg_aux_fts MATCH ?")
        params = [fts_phrase(q), *args, limit]
    else:
        like = _like_pattern(q)
        sql = base.format(snip="NULL", src=f"{store.AUX_TABLE} a",
                          match="a.text LIKE ? ESCAPE '\\'")
        params = [like, *args, limit]
    try:
        return con.execute(sql, params).fetchall()
    except sqlite3.DatabaseError as exc:
        msg = str(exc)
        if not _is_structural(msg):
            raise _runtime_failure(msg) from exc
        notes.append({"capability": "search_aux",
                      "effect": f"引用原文 / 转发记录的检索表不完整（{msg}）——这部分没有搜；"
                                "重跑一次导出即可重建"})
        return []


# 「各会话命中数」（`chat_hit_counts`）的两道上限：最多扫这么多条命中、最多报这么多个会话。
# 模块常量而不是默认值写死：测试把它们调小来触发「不完整」。
CHAT_HITS_MAX_ROWS = 5000
CHAT_HITS_MAX_CHATS = 50


def _body_match_rows(con: sqlite3.Connection, q: str, w: str, args: list[object],
                     limit: int) -> list[sqlite3.Row] | None:
    """正文那一路的命中（只取 `_COUNT_COLUMNS`），与 `search` 共用 `_body_route` 的选路：
    ≥3 字走 `messages_fts`（MATCH 限定 content 列）；1–2 字走短词索引；FTS 无结果而首次导出的
    批量路径还没建完索引（`fts_bulk_pending`）、索引结构不完整、短词索引用不了时，退回逐行
    LIKE / 折叠兜底。无法可靠计数时返回 None，区别于正常的零命中。"""
    rows, _mode, reliable = _body_route(
        con, q, w, args, limit, columns=_COUNT_COLUMNS, like_columns=_COUNT_COLUMNS,
        join="", order="", notes=[], count_only=True)
    return rows if reliable else None


def chat_hit_counts(query: str, *, account: str | None, after_ts: int | None = None,
                    before_ts: int | None = None, exclude_chats: Collection[str] = (),
                    max_rows: int | None = None, max_chats: int | None = None) -> dict:
    """关键词命中**按会话**的条数，回答「哪些会话提到了 X」：不限会话、不受翻页与 `limit` 影响。

    命中口径与 `search` 完全一致——正文一路（`_body_match_rows`）加辅助文本一路（`_aux_rows`，
    引用原文 / 合并转发子消息），同一组 WHERE（账号、时间窗、DENY、墓碑，见 `_check_and_where`），
    按消息去重：正文与辅助文本同时命中的消息只算一次。

    会话按 `chat_md5` 归并（同一会话的真名与退化 `md5:<hex>` 两种 `chat_id` 合成一个），
    键用真名（两种都有时），否则用索引里有的那一种。
    上限（模块常量 `CHAT_HITS_MAX_ROWS` / `CHAT_HITS_MAX_CHATS`）：最多统计 `max_rows` 条不同消息、
    最多列 `max_chats` 个会话；任何一道触顶都 `complete=False`，**不静默截断**。

    返回 `{"chat_hits": {chat_id: n}（命中数从多到少）, "complete": bool,
    "omitted_chats": 没列出的会话数（只在扫描完整时才是准数，扫描触顶时为 None）}`。
    """
    max_rows = CHAT_HITS_MAX_ROWS if max_rows is None else max_rows
    max_chats = CHAT_HITS_MAX_CHATS if max_chats is None else max_chats
    if not account:
        raise SearchInputError("search 需要显式 account（多账号索引隔离）")
    where, args = _check_and_where(query, account, after_ts, before_ts, exclude_chats)
    q = query.strip()
    with store.open() as con:
        try:
            where.extend(tombstone_filter(con, account))
        except sqlite3.DatabaseError as exc:
            raise _runtime_failure(str(exc)) from exc
        w = " AND ".join(where)
        body = _body_match_rows(con, q, w, args, max_rows + 1)
        # 两张表里同一条消息各自最多出现一次。正文已经超限时不再扫描辅助表；
        # 否则两路各取上限加一，合并去重后才能确定是否真的超限。
        notes: list[dict] = []
        aux = ([] if body and len(body) > max_rows else
               _aux_rows(con, q, w, args, max_rows + 1, notes, count_only=True))
    scanned_all = body is not None and not notes
    seen: dict[int, tuple[str, str]] = {}
    for r in itertools.chain(body or (), aux):
        if r[0] in seen:
            continue
        if len(seen) >= max_rows:
            scanned_all = False
            break
        seen[r[0]] = (r[1], r[2])
    counts: dict[str, int] = {}
    ident: dict[str, str] = {}
    for md5, cid in seen.values():
        counts[md5] = counts.get(md5, 0) + 1
        if md5 not in ident or ident[md5].startswith(messages.MD5_PREFIX):
            ident[md5] = cid                           # 真名优先于退化 id
    ranked = sorted(((ident[m], n) for m, n in counts.items()), key=lambda t: (-t[1], t[0]))
    omitted = max(0, len(ranked) - max_chats)
    return {"chat_hits": dict(ranked[:max_chats]),
            "complete": scanned_all and not omitted,
            "omitted_chats": omitted if scanned_all else None}


def messages_in_range(chat_id: str, *, account: str,
                      after_ts: int | None = None, before_ts: int | None = None,
                      limit: int = 500) -> tuple[list[dict], bool]:
    """范围内**最近的** limit 条（时间正序返回），以及 truncated。

    `truncated` = 范围内**确实**还有更早的没进来：SQL 多取一条，取回超过 `limit` 才算。
    此前按 `len(rows) == limit` 判，范围内**恰好** `limit` 条时也报截断（假阳性，一条都没丢），
    产物顶部于是印「被 limit 截断」，用户去调大 limit 重跑却什么也没多出来。
    取的是最近的一端，不是最早的一端，
    取向写反会让产物看起来「从很久以前开始」，而用户以为自己拿到了最近的消息（spec §4.4）。
    `after_ts` 含下界、`before_ts` 不含上界（与 `search` / `media.month_bounds` 的 [lo, hi) 一致）。
    已立碑的消息不返回（同三路检索）：读进来的话，`chat_export` 写完后按这批 key 查墓碑，
    会把旧墓碑误判成「导出期间被 purge」而作废产物——该会话永远导不出。

    本函数**不做区间校验**：调用方负责限幅（`usecases.clamp_limit`）。
    负的 `limit` 沿用 SQLite `LIMIT` 的语义：**不限量**（不是「一条都不要」），`truncated` 恒为
    `False`——那是「真的都进来了」；调用方仍该先限幅，不该依赖这一点。
    """
    where: list[str] = ["m.account = ?"]
    args: list[object] = [account]
    if after_ts is not None:
        where.append("m.ts >= ?")
        args.append(after_ts)
    if before_ts is not None:
        where.append("m.ts < ?")
        args.append(before_ts)
    if not store.DB_PATH.exists():
        raise errors.IndexMissing("本地索引还不存在", hint="请先运行一次导出")
    with store.open() as con:
        where.extend(tombstone_filter(con, account))
        chat_sql, chat_args = chat_filter(con, account, chat_id)
        where.insert(1, chat_sql)
        args[1:1] = chat_args
        rows = con.execute(
            f"SELECT {_RECENT_COLUMNS} FROM messages m {store.SENDER_JOIN} "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY m.ts DESC, m.local_id DESC LIMIT ?",
            (*args, limit + 1 if limit >= 0 else -1)).fetchall()   # 多取一条，只为判截断
    truncated = 0 <= limit < len(rows)
    return [messages.take_source_deleted(dict(r))
            for r in reversed(rows[:limit] if truncated else rows)], truncated  # 时间正序
