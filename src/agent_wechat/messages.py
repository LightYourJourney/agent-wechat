"""messages 行契约：本地 index.db 的 messages 一行——列清单、构造器、三条字符串哨兵。

与 docs/schema-4.1.13.md 的分工：那份讲**微信侧**表结构（Msg_<md5> / Name2Id /
WCDB 压缩），本模块讲**本地** messages 行。此前「一行 messages」在生产端
（reader 手写 dict）、消费端（store 的 INSERT）、四处 SELECT 列清单、两份测试夹具里
各编码一份；三条跨模块字符串约定（`md5:` 退化会话 id、`[appmsg: ...]` 媒体提示、
`[贴纸:…]` 贴纸显示串）的生产与解析也分居两处。现在它们都以本模块为唯一出处。

依赖约束：**不 import 任何项目模块**。reader 已 import store，而 store/search/vector
都 import 本模块——反向依赖会立即成环。
"""
from __future__ import annotations

import dataclasses
import hashlib
from typing import TypedDict

# ---------- 会话身份：同一会话的全部 id 形态 ----------

@dataclasses.dataclass(frozen=True)
class ChatIdentity:
    """一个会话在索引里的**全部**形态。所有按会话过滤的地方都从这里取判据。

    索引里同一个 `chat_md5` 可能同时有真名与退化 `md5:<hex>` 两种 `chat_id`（见
    `degraded_chat_id` 与 upsert 的 EA-012 注释）。逐处各写一份曾是 P0 缺陷的直接成因：
    计数、删除、写墓碑三处都漏掉退化那批，而核查继承了同一个盲区，对着残留正文报 ✅。

    **放在本模块而不是 `store`**：判据只用到 `chat_md5` / `degraded_chat_id` 这两个
    本模块自己定义的东西，不碰任何 schema；而本模块的「不 import 任何项目模块」约束
    正是它作为归属层的理由——放 `store` 里会让 `exclusions` 只能靠函数内惰性导入
    来绕过 `exclusions ↔ store` 的环，那是在回避分层问题，不是在修它。

    **不要按位置解包**：早先返回 `(where, args)` 四元组、调用方靠 `a[3]` 取退化 id，
    把第 3/4 项对调后全部测试仍绿——判据的顺序没有任何东西锁着。
    """
    account: str
    md5: str
    chat_id: str
    degraded_id: str

    @classmethod
    def of(cls, account: str, chat_id: str) -> "ChatIdentity":
        md5 = chat_md5(chat_id)
        return cls(account=account, md5=md5, chat_id=chat_id,
                   degraded_id=degraded_chat_id(md5))

    @property
    def messages_args(self) -> tuple:
        return (self.account, self.md5, self.chat_id, self.degraded_id)

    @property
    def chat_id_args(self) -> tuple:
        return (self.account, self.chat_id, self.degraded_id)

    @property
    def messages_where(self) -> str:
        return "(chat_md5=? OR chat_id IN (?, ?))"

    @property
    def chat_id_where(self) -> str:
        """**只有 `chat_id` 列**的表（`display_names` / `fact_claim`）的 WHERE 尾段。"""
        return "chat_id IN (?, ?)"


# ---------- 列清单 ----------

# messages 表的全部列，与 store.SCHEMA 的 CREATE TABLE messages 逐列同序一致
# （tests/test_messages.py 防漂移）。SELECT 清单从它派生。
COLUMNS: tuple[str, ...] = (
    "id", "msg_key", "account", "chat_md5", "chat_id", "shard", "local_id",
    "server_id", "ts", "msg_type", "sender_id", "sender_name", "is_self",
    "content", "media_hint", "exported_at",
)

# 行契约的字段：写入侧 reader 产出的 14 键。id 由库分配、exported_at 由 store 记账，
# 两者都不属于「一行 messages」本身。
ROW_COLUMNS: tuple[str, ...] = (
    "msg_key", "account", "chat_md5", "chat_id", "shard", "local_id", "server_id",
    "ts", "msg_type", "sender_id", "sender_name", "is_self", "content", "media_hint",
)


# schema v12：「源库里已不在」的首次发现时间。**不在 COLUMNS 里**：它由迁移加在表尾，基础 DDL
# 不写它（理由见 store 的迁移 v12），而 COLUMNS 钉的是基础 DDL。读路径要它时显式拼进 SELECT。
SOURCE_GONE_COLUMN = "source_gone_at"
# 对外的形态：只在为真时出现（「空字段不出现」），所以没有「False」这一态要写。
SOURCE_DELETED = "source_deleted"


def is_group_chat(chat_id: str | None) -> bool:
    """会话 id 是不是群（`…@chatroom`）。判「一个会话 id」用它；`retrieval._CHATROOM_RE`
    是在**文本里**找群 id 来遮盖的子串正则，用途不同，不并到这里。"""
    return chat_id is not None and chat_id.endswith("@chatroom")


def group_sender(chat_id: str | None, sender_id: str | None) -> dict[str, str]:
    """群名片可能重名。只在有稳定发送者 ID 的群消息里补充它。"""
    return {"sender_id": sender_id} if is_group_chat(chat_id) and sender_id else {}


def append_hint(res: dict, note: str) -> str:
    """把 `note` 接在 `res` 已有的 `hint` 之后（「；」分隔），没有就直接写入；返回写入后的 hint。
    所有「在别处已写好提示的结果上再补一句」都走这里，顺序恒为先到先排。"""
    res["hint"] = f"{res['hint']}；{note}" if res.get("hint") else note
    return res["hint"]


def take_source_deleted(row: dict) -> dict:
    """把查询行里的 `source_gone_at` 换成 `source_deleted: True`；为空就去掉，不出这个键。
    内部列名与时间戳都不外露：调用方只需要知道「微信里已经删了」这一件事。"""
    if row.pop(SOURCE_GONE_COLUMN, None) is not None:
        row[SOURCE_DELETED] = True
    return row


def column_list(*names: str, prefix: str = "") -> str:
    """把列名渲染成 SELECT 清单。列名必须属于 COLUMNS——拼错即 import 期报错，
    而不是等到查询时才抛 OperationalError。"""
    unknown = [n for n in names if n not in COLUMNS]
    if unknown:
        raise ValueError(f"messages 表没有这些列: {unknown}")
    return ", ".join(f"{prefix}{n}" for n in names)


# ---------- 类型词汇表 ----------

# msg_type = local_type & 0xffffffff（掩码由 reader 在解码时完成）。
TYPE_TEXT = 1
TYPE_IMAGE = 3
TYPE_VOICE = 34
TYPE_VIDEO = 43
TYPE_STICKER = 47
TYPE_LOCATION = 48
TYPE_APPMSG = 49
TYPE_STATUS = 51
TYPE_SYSTEM = 10000
TYPE_REVOKE = 10002

# 只收录「有展示名」的类型。TYPE_APPMSG 刻意不入表：reader._type_name(49) 的兜底
# 文案 "[type49]" 已冻结在 index.db 内容与 MCP 返回里，加进来会把它变成 "[appmsg]"。
TYPE_NAMES: dict[int, str] = {
    TYPE_TEXT: "text", TYPE_IMAGE: "image", TYPE_VOICE: "voice", TYPE_VIDEO: "video",
    TYPE_STICKER: "sticker", TYPE_LOCATION: "location", TYPE_STATUS: "status",
    TYPE_SYSTEM: "system", TYPE_REVOKE: "revoke",
}


def keeps_msg_type(msg_type: int | None) -> bool:
    """系统与撤回消息没有媒体提示可推，`msg_type` 是它们唯一的类型标记，检索命中里要保留。"""
    return msg_type in (TYPE_SYSTEM, TYPE_REVOKE)


# ---------- 哨兵一：md5:<hex> 退化会话 id ----------

MD5_PREFIX = "md5:"


def md5_of(chat_id: str) -> str:
    """会话 id → Msg_<md5> 表的 md5 部分。"""
    return hashlib.md5(chat_id.encode()).hexdigest()


def degraded_chat_id(chat_md5: str) -> str:
    """生产端：会话名无法从 md5 反查时的退化 id（内容即 md5 本身）。"""
    return f"{MD5_PREFIX}{chat_md5}"


def chat_md5(chat_id: str) -> str:
    """解析端：会话 id → md5。合法退化 id 直接取小写 hex，其余按 md5(chat_id) 计算。

    两侧共用本函数，防止「生产写 md5:<hex>、解析又当普通 id 再 md5 一次」的漂移。
    """
    if chat_id.startswith(MD5_PREFIX):
        tail = chat_id[len(MD5_PREFIX):]
        if tail and all(c in "0123456789abcdefABCDEF" for c in tail):
            return tail.lower()
    return md5_of(chat_id)


# ---------- 哨兵二：[appmsg: 标题] 媒体提示 ----------

APPMSG_PREFIX = "[appmsg: "
APPMSG_NO_TITLE = "[appmsg]"


def appmsg_hint(title: str | None) -> str:
    """生产端：appmsg 的媒体提示。无标题产出 "[appmsg]"（截 60 字）。"""
    return f"{APPMSG_PREFIX}{title[:60]}]" if title else APPMSG_NO_TITLE


def has_appmsg_title(text: str) -> bool:
    """解析端：是否为**带标题**的 appmsg 提示——只有它值得嵌入。"""
    return text.startswith(APPMSG_PREFIX) and text != APPMSG_NO_TITLE


# ---------- 哨兵三：贴纸显示串 ----------
#
# 生产端与解析端**必须在同一处**（本模块自述的规矩）：写 `[贴纸:…]` 而解析按
# `[sticker]` 找的漂移，与前两条哨兵踩过的是同一个坑。

STICKER_PREFIX = "[贴纸:"
STICKER_ID_PREFIX = "[贴纸#"


def sticker_display(md5: str, name: str | None) -> str:
    """贴纸的显示串：有名 `[贴纸:滑稽]`，无名 `[贴纸#d0f46ed3]`（md5 前 8 位）。

    **短 ID 不是装饰**：实测名称覆盖率只有约 9%（XML 内嵌 6.5% + 本机 captions 2.8%），
    剩下九成靠它。它让 LLM 能分辨「同一贴纸被发了 5 次」与「5 个不同贴纸」——
    这是零成本的现成对话信号，比裸 `[sticker]` 多出一整层信息。
    取 8 位十六进制：对实测 6,123 个不同贴纸无碰撞之虞。

    **名字截到 60 字，与 `appmsg_hint` 同一口径**：名字是**载荷可控的**——
    `media._sticker_name` 的 `zh_cn` 那条支路有界（段长 ≤ 255 字节），但兜底支路会扫
    整个解码串并返回**无界**的第一段中文，而它正是「没有 `zh_cn\\x12` 标记」时走的那条。
    不截就原样进 `messages.content` → trigram FTS → MCP 信封。边界收在这里而不是解析器里：
    解析器只负责「这条载荷说什么」，能写进库的长度是本层（字符串落库前最后一站）的规矩。
    短 ID 支路不受影响（8 位十六进制）。
    """
    return (f"{STICKER_PREFIX}{name[:60]}]" if name else f"{STICKER_ID_PREFIX}{md5[:8]}]")


# ---------- 行 ----------

def acct_chat(account: str, chat_md5: str) -> str:
    """vec0 分区键 `"{account}|{chat_md5}"`。构建与查询两侧共用，防格式漂移。

    它同时是 `msg_key` 的**第一段**——`row_key` 写的就是 `{account}|{chat_md5}|…`——所以
    写路径（嵌向量）、检索路径（按会话过滤）、删除与核查谓词（`acct_chat=?` 与
    `substr(msg_key,1,?)`）三处**必须同源**：各写一遍格式，某天改了一处而没改另一处，
    「删了却查不出来 / 查了却删不掉」就是静默发生的。
    """
    return f"{account}|{chat_md5}"


def msg_key_prefix(account: str, chat_md5: str) -> str:
    """会话级 `msg_key` 前缀 `"{account}|{chat_md5}|"`：前两段（即分区键）+ 分隔符。

    写路径（嵌向量）、归属过滤（`usecases.message_parts` 按它筛 keys）、删除与核查谓词
    （`store.chat_row_counts` / `store.delete_chat` / `exclusions.count_chat` /
    `exclusions.remove_chat` 的 `substr(msg_key, 1, ?) = ?`）**必须同源**：各拼一遍格式，
    某天改了一处而没改另一处，「预览说 N 条、实际删掉 M 条」「核查说 N 行、实际删掉 M 行」
    这种各说各话就是**静默**成立的。第一段由 `acct_chat` 派生不另拼——vec0 分区键与
    `msg_key` 的第一段本来就是同一个值，多拼一次就是多一份来源。

    喂 `substr(msg_key, 1, ?) = ?` 的调用方就地打包 `(len(p), p)`：`(长度, 值)` 是那条
    SQL 的形状，不是这里的格式，允许各写各的。
    """
    return acct_chat(account, chat_md5) + "|"


def row_key(account: str, chat_md5: str, shard: str, local_id: int,
            create_time: int | None) -> str:
    """去重主键 `account|chat_md5|shard|local_id|create_time`。

    前四段缺一不可（local_id 在会话内、分片内均会重复）。第五段（schema v10）防的是**表重建**：
    微信删掉再建 `Msg_<md5>` 时 local_id 从 1 重来，只有四段的话新消息会撞上旧消息的键、
    覆盖它的索引行。create_time 对同一条消息不变，两代表里同 local_id 的消息几乎不可能同秒。
    """
    return f"{account}|{chat_md5}|{shard}|{local_id}|{int(create_time or 0)}"


def legacy_key(msg_key: str) -> str:
    """前四段（v10 之前的键形态）。4 段键原样返回。

    用在两处：exclusions.db 里 v10 之前写下的墓碑只有 4 段、对应的消息已删、补不出第五段，
    判据按它**前缀挡**（宁可多挡）；调用方手里的旧键按它在库里找唯一的新键。
    """
    parts = msg_key.split("|")
    return "|".join(parts[:4]) if len(parts) == 5 else msg_key


# SQL 里由 messages 的列拼出旧键（与 `legacy_key` 同形）：排除判据对 4 段墓碑用它比对
LEGACY_KEY_SQL = "{p}account||'|'||{p}chat_md5||'|'||{p}shard||'|'||{p}local_id"


@dataclasses.dataclass(frozen=True)
class KeyParts:
    account: str
    chat_md5: str
    shard: str
    local_id: int
    create_time: int | None        # 旧 4 段键为 None


# 数字段的上界：SQLite INTEGER 是 int64。超出时绑定参数抛裸 OverflowError（MCP「内部错误」、
# 批量里一个畸形键拖垮整批），判成「不是键」走调用方的「找不到」分支。
_INT64_MAX = 2 ** 63 - 1


def _is_ascii_uint(s: str) -> bool:
    # 先按去前导零后的位数挡：超长数字串 `int()` 会撞 Python 的字符串转整数位数上限（ValueError）
    return (bool(s) and s.isascii() and s.isdecimal()
            and len(s.lstrip("0")) <= 19 and _uint(s) <= _INT64_MAX)


def _uint(s: str) -> int:
    """已过 `_is_ascii_uint` 的数字串转 int：先去前导零——`int()` 的位数上限按**整串**长度算，
    `'0' * 5000` 照样 ValueError。"""
    return int(s.lstrip("0") or "0")


def split_key(msg_key: str) -> KeyParts | None:
    """拆键；段数不是 4/5 或数字段不可解析（含超出 int64）→ None（调用方各自报错）。

    local_id 与 create_time 用 ASCII 十进制判而不是直接 `int()`：后者也收 ` 1` / `1_0` / `+1`，
    那不是本工具写得出来的键（create_time 允许带前导 `-` 兼容异常负时间戳）。
    """
    parts = msg_key.split("|")
    if len(parts) not in (4, 5) or not all(parts[:3]) or not _is_ascii_uint(parts[3]):
        return None
    if len(parts) == 5:
        raw_ct = parts[4][1:] if parts[4].startswith("-") else parts[4]
        if not _is_ascii_uint(raw_ct):
            return None
        ct: int | None = -_uint(raw_ct) if parts[4].startswith("-") else _uint(raw_ct)
    else:
        ct = None
    return KeyParts(parts[0], parts[1], parts[2], _uint(parts[3]), ct)


# MCP 输出用的短键 `<chat_md5 前 8 位>:<local_id>:<create_time>`（约 22 字符；完整键约 80）。
# account 由调用方的 account 参数补出；shard 靠 create_time 区分（同一会话的不同分片按时间分区，
# 同 local_id 又同一秒的两条消息实际上不会出现）。只用于**对外显示与回传**：存储、墓碑、
# CLI 与导出产物都用完整键；收到短键时由 `store.resolve_msg_key` 换回完整键。
SHORT_KEY_PREFIX_LEN = 8


def short_key(msg_key: str) -> str:
    """完整 5 段键 → 短键；不是 5 段键（旧 4 段、已是短键、畸形）原样返回。"""
    kp = split_key(msg_key)
    if (kp is None or kp.create_time is None or kp.create_time < 0
            or split_short_key(f"{kp.chat_md5[:SHORT_KEY_PREFIX_LEN]}:0:0") is None):
        return msg_key
    return f"{kp.chat_md5[:SHORT_KEY_PREFIX_LEN]}:{kp.local_id}:{kp.create_time}"


def split_short_key(key: str) -> tuple[str, int, int] | None:
    """短键 → `(chat_md5 前缀, local_id, create_time)`；不是短键形态（含数字段超出 int64）返回 None。"""
    parts = key.split(":")
    if (len(parts) != 3 or len(parts[0]) != SHORT_KEY_PREFIX_LEN
            or any(c not in "0123456789abcdef" for c in parts[0])
            or not _is_ascii_uint(parts[1]) or not _is_ascii_uint(parts[2])):
        return None
    return parts[0], _uint(parts[1]), _uint(parts[2])


class MessageRow(TypedDict):
    """messages 表一行（写入侧形状；运行时就是普通 dict）。"""

    msg_key: str
    account: str
    chat_md5: str
    chat_id: str
    shard: str
    local_id: int
    server_id: int | None
    ts: int
    msg_type: int
    sender_id: str | None
    sender_name: str | None
    is_self: int
    content: str | None
    media_hint: str | None


def make_row(*, account: str, chat_md5: str, chat_id: str, shard: str, local_id: int,
             ts: int, msg_type: int, sender_id: str | None, sender_name: str | None,
             is_self: int, content: str | None, media_hint: str | None,
             server_id: int | None = None) -> MessageRow:
    """构造一行 messages：键集合恒等于 COLUMNS，msg_key 由 row_key 派生。"""
    return MessageRow(
        msg_key=row_key(account, chat_md5, shard, local_id, ts),
        account=account, chat_md5=chat_md5, chat_id=chat_id, shard=shard,
        local_id=local_id, server_id=server_id, ts=ts, msg_type=msg_type,
        sender_id=sender_id, sender_name=sender_name, is_self=is_self,
        content=content, media_hint=media_hint)
