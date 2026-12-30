"""「可读消息」（`messages` 表）的 WHERE 条件：账号、会话、时间窗、读取范围、墓碑，只在这里拼。

关键词与派生文本检索、整会话读取、分页、上下文都从这里取：各处自拼时口径会漂（只认一种会话 id
形态、忘了墓碑）。语义检索查的是向量表、`derived list` 查的是派生文本表，按各自的列滤同样几项。
只依赖 `messages` / `scope`，`store` 与检索各路都能顶层 import。
"""
from __future__ import annotations

import re
import sqlite3
from typing import NamedTuple

from . import messages
from .scope import ReadScope


class Where(NamedTuple):
    sql: str                       # 以 AND 连好的片段，不含 WHERE
    args: tuple[object, ...]       # 与片段里的占位符同序


def where(con: sqlite3.Connection, account: str, *, scope: ReadScope,
          chat_id: str | None = None, after_ts: int | None = None, before_ts: int | None = None,
          alias: str = "m", account_col: str | None = None) -> Where:
    """这个账号下「可读」的消息。片段顺序固定：账号 → 会话 → 时间窗 → 读取范围 → 墓碑。

    `scope` 必填：忘传不该等于不限。已经拒过读的单会话读取传 `UNRESTRICTED`。
    `chat_id=None` 才是不限会话。时间窗 `after_ts` 含下界、`before_ts` 不含上界（值域由各入口
    用 `search.check_ts` 把关）。`alias` 是 messages 的别名；`account_col` 只换账号条件所在的列，
    给账号列在别的表上的联表查询用，其余条件仍判消息行。
    """
    parts = [f"{account_col or alias + '.account'} = ?"]
    args: list[object] = [account]
    if chat_id is not None:
        chat = of_chat(con, account, chat_id, alias)
        parts.append(chat.sql)
        args.extend(chat.args)
    if after_ts is not None:
        parts.append(f"{alias}.ts >= ?")
        args.append(int(after_ts))
    if before_ts is not None:
        parts.append(f"{alias}.ts < ?")
        args.append(int(before_ts))
    clause, denied = scope.sql(f"{alias}.chat_md5")
    if clause:
        parts.append(clause)
        args.extend(denied)
    tomb = tombstones(con, account, alias)
    if tomb:
        parts.append(tomb)
    return Where(" AND ".join(parts), tuple(args))


def of_chat(con: sqlite3.Connection, account: str, chat_id: str, alias: str = "m") -> Where:
    """「这个会话」的片段与参数：真名与退化 `md5:<hex>` 两种 `chat_id` 形态都算。**不管墓碑。**

    两种形态会并存（自愈是尽力而为），只按入参那一种过滤就只拿到半个会话。判据本身与
    `messages.ChatIdentity` 一致（md5 或两种 id 之一）。

    **不一律写 `chat_id IN (?, ?)` 或 `chat_md5 = ?`**：按 `(ts, local_id, msg_key)` 取某会话
    最近 50 条（60 万行、单会话 10 万条的合成库实测），`chat_id = ?` 0.1 ms（走 `idx_msg_chat_ts`，本就按时间序，凑够 LIMIT
    就停）；`chat_id IN (?, ?)` 90 ms、`chat_md5 = ?` 111 ms（都要把整个会话取出来再排序）。
    真名入参时全部形态就是「真名 + 退化 id」两种（md5 由真名算出，不会有第三种名），退化形态
    只有真的存在时才带上。入参本身是退化 id 时真名不可反推，只能靠 `chat_md5` 找（那条路径
    少见：会话名本就没解析出来）。
    """
    ident = messages.ChatIdentity.of(account, chat_id)
    a = alias
    if ident.md5 != messages.md5_of(chat_id):
        return Where(f"({a}.chat_md5 = ? OR {a}.chat_id IN (?, ?))",
                     (ident.md5, chat_id, ident.degraded_id))
    if con.execute("SELECT 1 FROM messages WHERE account=? AND chat_id=? LIMIT 1",
                   (account, ident.degraded_id)).fetchone() is None:
        return Where(f"{a}.chat_id = ?", (chat_id,))
    return Where(f"{a}.chat_id IN (?, ?)", (chat_id, ident.degraded_id))


def not_tombstoned(alias: str = "m") -> str:
    """WHERE 片段：消息**本身**不在排除清单里（`purge --chat` 的墓碑）。

    `purge --chat` 是两段式（先单独提交墓碑、再开事务删行）：删行事务没提交的窗口里（或第二段
    失败后），消息行还在——三路检索要自己认墓碑，不能指望行已经被删。**按消息判、不按会话判**：
    `--undo` 会清掉整个会话的墓碑，而 purge 之后新到的消息照常进索引、应可检索。
    与 `exclusions.count_unblocked` 同口径（新键 + v10 之前 4 段旧键），按主键查、只作用在候选行上。
    """
    return ("NOT EXISTS (SELECT 1 FROM exclusions.excluded x WHERE x.msg_key IN "
            f"({alias}.msg_key, {messages.LEGACY_KEY_SQL.format(p=alias + '.')}))")


def not_revoked(alias: str = "m") -> str:
    """WHERE 片段：消息没被撤回（微信把那一行就地改成系统消息）。从旁表 JOIN 到 `messages` 取内容时用：
    撤回改的只是消息行，旁表里的原文、识别文字要靠这一条才不给出来。"""
    return f"{alias}.msg_type NOT IN ({messages.SYSTEM_TYPES_SQL})"


def source_not_revoked(table: str) -> str:
    """同 `not_revoked`，给不 JOIN `messages` 的旁表查询用。`messages` 里没有这一行的照给
    （只跑过回填命令的索引就是这样）。"""
    return (f"NOT EXISTS (SELECT 1 FROM messages m WHERE m.msg_key = {table}.msg_key "
            f"AND m.msg_type IN ({messages.SYSTEM_TYPES_SQL}))")


def tombstones(con: sqlite3.Connection, account: str, alias: str = "m") -> str:
    """该账号**有墓碑**时返回一条不带占位符的条件（不带前导 `AND`），没有返回 `""`。

    谓词要对每条候选行查一次排除清单：聚合/整会话这类读全行的查询会被它拖慢一个量级
    （60 万行合成库 `chats_in_index` 实测 0.95 s → 9 s），而绝大多数账号一条墓碑都没有。
    先按 `idx_excluded_chat` 探一下，没有就不加；有的话按会话预筛（见下）。探针与主查询不在同一快照：其间新提交的
    墓碑对应的行在删行事务提交前仍可能返回——等同于这次读早一步发生，不是新的不一致。
    """
    md5s = [r[0] for r in con.execute(
        "SELECT DISTINCT chat_md5 FROM exclusions.excluded WHERE account=? LIMIT ?",
        (account, _PREFILTER_MAX + 1))]
    if not md5s:
        return ""
    if len(md5s) > _PREFILTER_MAX or not all(isinstance(h, str) and _MD5_RE.fullmatch(h)
                                             for h in md5s):
        return not_tombstoned(alias)
    # 墓碑是永久的（挡重新导出）：只要清过一个会话，逐行查就会一直拖着整个账号。先按会话
    # 预筛——不在任何被清过的会话里的行直接放行，只有那几个会话的行才查排除清单。
    # md5 已校验为 32 位小写十六进制，内联成字面量（谓词不带占位符，见上）。
    listed = ", ".join(f"'{h}'" for h in md5s)
    return f"({alias}.chat_md5 NOT IN ({listed}) OR {not_tombstoned(alias)})"


_PREFILTER_MAX = 500                     # 被清过的会话再多就不内联了，退回逐行查
_MD5_RE = re.compile(r"[0-9a-f]{32}")
