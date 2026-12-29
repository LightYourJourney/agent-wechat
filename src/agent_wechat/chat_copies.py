"""会话副本登记表：一个会话在 `index.db` 的哪些表里有副本、各按什么认出「这个会话的行」。

计数、删除、找账号、退化名自愈、孤儿立碑、计划与报告的渲染都遍历这一张表，所以加一张带会话标识的表
只在这里登记一次（`tests/test_chat_copies.py` 对着建全的库查漏）。
这里回答「这个会话在哪些表里」；「丢了能不能重建」是 `retention.CATALOG` 的事。

依赖约束：只 import 标准库与 `messages`——`store` 与 `exclusions` 都 import 本模块。
"""
from __future__ import annotations

import dataclasses
import sqlite3
from typing import Literal

from . import messages

By = Literal["messages", "msg_key", "chat_id", "chat_md5", "acct_chat"]

_CHAT_MD5_FN = "aw_chat_md5"   # 连接上临时注册的函数名；**不进触发器与 schema**


@dataclasses.dataclass(frozen=True)
class Copy:
    table: str
    key: str                       # 计数键：计划、报告、核查共用
    label: str                     # 中文名
    note: str = ""                 # 计划里条数 > 0 时附的说明
    by: By = "msg_key"             # 按哪一列认「这个会话的行」
    rebuilt_when_fresh: bool = False   # 会话有删除后新到的消息时会被合法重建：残留按 0 算
    # 回填命令（`appmsg rebuild` / `media rebuild-refs` / `extras rebuild`）扫的是整个微信库，
    # 会给没进索引的消息写它：孤儿行也要立碑，否则下一次回填原样写回来
    backfilled: bool = False
    follows_chat_id: bool = False      # chat_id 停在退化 id 时，会话名一解析出来就一并改成真名

    def where(self, ident: messages.ChatIdentity) -> tuple[str, tuple[object, ...]]:
        """本表里属于 `ident`（账号 + 会话）的行：WHERE 片段与参数。表须以别名 `t` 引用；
        `by="chat_id"` 要求连接上先 `register()`。"""
        if self.by == "messages":
            return f"t.account=? AND {ident.messages_where}", ident.messages_args
        if self.by == "msg_key":
            # **不能用 LIKE**：account 里含 `_` 与 `%`，两个都是通配符
            p = messages.msg_key_prefix(ident.account, ident.md5)
            return "substr(t.msg_key, 1, ?) = ?", (len(p), p)
        if self.by == "chat_id":
            # 按会话 md5 比，不按字面量比：入参是退化 `md5:<hex>` 时，反推不出库里存的真名，
            # 逐字比一行都认不出——正文留在库里，而核查用同一个判据、照样报干净
            return f"t.account=? AND {_CHAT_MD5_FN}(t.chat_id)=?", (ident.account, ident.md5)
        if self.by == "chat_md5":
            return "t.account=? AND t.chat_md5=?", (ident.account, ident.md5)
        return "t.acct_chat=?", (messages.acct_chat(ident.account, ident.md5),)

    def holders(self, ident: messages.ChatIdentity) -> tuple[str, tuple[object, ...]]:
        """「哪些账号的本表里有这个会话」：一条 `SELECT account …`（不看 `ident.account`）。"""
        select = f"SELECT account FROM {self.table} WHERE "
        if self.by == "messages":
            return select + ident.messages_where, ident.messages_args[1:]
        if self.by == "msg_key":
            # 账号取第一段（账号不含 `|`），第二段逐字比 chat_md5
            second = ident.md5 + "|"
            return (f"SELECT substr(msg_key, 1, instr(msg_key, '|') - 1) AS account FROM {self.table}"
                    " WHERE substr(msg_key, instr(msg_key, '|') + 1, ?) = ?", (len(second), second))
        if self.by == "chat_id":
            return select + f"{_CHAT_MD5_FN}(chat_id)=?", (ident.md5,)
        if self.by == "chat_md5":
            return select + "chat_md5=?", (ident.md5,)
        suffix = "|" + ident.md5
        return ("SELECT DISTINCT substr(acct_chat, 1, length(acct_chat) - ?) AS account"
                f" FROM {self.table} WHERE substr(acct_chat, -?) = ?",
                (len(suffix), len(suffix), suffix))


COPIES: tuple[Copy, ...] = (
    Copy("messages", "messages", "消息", "含 FTS 与短词索引（由触发器跟随）",
         by="messages", follows_chat_id=True),
    # 主向量与长转发的分段向量合计：两者都是这个会话正文的嵌入
    Copy("vec_messages", "vectors", "向量", by="acct_chat"),
    Copy("vec_chunks", "vectors", "向量", by="acct_chat"),
    Copy("msg_parts", "parts", "appmsg 部件", backfilled=True),
    Copy("msg_aux_text", "aux", "引用原文 / 转发记录检索文本", "含辅助 FTS（触发器跟随）"),
    Copy("msg_extras", "extras", "位置 / 名片载荷", backfilled=True),
    Copy("media_refs", "refs", "媒体引用", backfilled=True),
    Copy("display_names", "display_names", "群成员显示名", by="chat_id", rebuilt_when_fresh=True),
    Copy("derived_text", "derived", "OCR/ASR 派生文本", "含派生 FTS（触发器跟随）",
         follows_chat_id=True),
    Copy("fact_claim", "claims", "事实主张", by="chat_id", rebuilt_when_fresh=True,
         follows_chat_id=True),
    Copy("fact_evidence", "evidence", "事实证据"),
    Copy("derived_tombstone", "derived_tombstones", "派生删除墓碑"),
    Copy("pending_reembed", "reembed_queue", "重嵌队列", "工作清单，不含正文"),
    Copy("reembed_failures", "reembed_failures", "重嵌失败记录", "工作清单，不含正文"),
    Copy("watermark", "watermark", "导出水位线", "仅本会话；删后下次同步重扫该会话",
         by="chat_md5", rebuilt_when_fresh=True),
    Copy("audit_cursor", "audit_cursor", "回看游标", "仅本会话",
         by="chat_md5", rebuilt_when_fresh=True),
)

# (键, 中文名, 说明, SQL)。全局不变量而不是「本会话」的计数（这几张索引里没有会话列），
# 但 purge 的核查要求恒为 0：索引里有、正文表里没有的行 = 删除没跟上，被删正文的词元还在。
INVARIANTS: tuple[tuple[str, str, str, str], ...] = (
    ("derived_fts_orphans", "派生 FTS 孤儿行", "全局不变量，正常恒为 0",
     "SELECT count(*) FROM derived_fts_content c"
     " LEFT JOIN derived_text d ON d.rowid = c.id WHERE d.rowid IS NULL"),
    ("aux_fts_orphans", "辅助 FTS 孤儿行", "全局不变量，正常恒为 0",
     "SELECT count(*) FROM msg_aux_fts_content c"
     " LEFT JOIN msg_aux_text a ON a.id = c.id WHERE a.id IS NULL"),
    # 无内容表没有 `_content`，「索引里有哪些行」看 `_docsize`（每行恰好一条，正文为空也有）
    ("short_fts_orphans", "短词索引孤儿行", "全局不变量，正常恒为 0",
     "SELECT count(*) FROM msg_short_fts_docsize d"
     " LEFT JOIN messages m ON m.id = d.id WHERE m.id IS NULL"),
)

# 键 → (中文名, 说明)。顺序固定（不按字典序）：计数与 CLI 都按它，两次运行的输出可以直接 diff
LABELS: dict[str, tuple[str, str]] = (
    {c.key: (c.label, c.note) for c in COPIES}
    | {key: (label, note) for key, label, note, _ in INVARIANTS})


def _chat_md5_of(chat_id: str | None) -> str | None:
    return None if chat_id is None else messages.chat_md5(chat_id)   # NULL → NULL，不命中


def register(con: sqlite3.Connection) -> None:
    """在这条连接上临时注册 `aw_chat_md5`（同 `search.folded_contains` 的做法）。
    已经有了就不动：连接上有语句还开着时，重复注册同名函数会报错。"""
    try:
        con.execute(f"SELECT {_CHAT_MD5_FN}(NULL)").fetchone()
    except sqlite3.OperationalError:
        con.create_function(_CHAT_MD5_FN, 1, _chat_md5_of, deterministic=True)
