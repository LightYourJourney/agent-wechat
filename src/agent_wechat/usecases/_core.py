"""共享底座：参数归一化、结果类型、`ChatContext` 与降级收集。

`usecases` 拆包后这里是**依赖图的根**：它只依赖 core 模块，不依赖任何兄弟子模块。
兄弟之间还有一条向下的边（`chat` / `memory` / `moments` 用 `media` 里的解码与输出路径
助手），方向始终朝下，所以不会成环——`scripts/check_import_cycles.py` 每次门禁都验它。
"""
from __future__ import annotations

import base64
import functools
import json
import pathlib
import re
import sqlite3
import zlib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, ParamSpec, TypeVar

from .. import account as acc_mod
from .. import artifacts, errors, reader, store, tasks
from ..scope import ReadScope, or_env

_P = ParamSpec("_P")
_R = TypeVar("_R")


def in_flight(kind: str) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """同步执行、会写数据目录的用例：运行期间在任务表里占一条记录（`tasks.claim`）。

    与销毁（`purge`）双向互斥靠这条记录：有销毁在跑时这里拒绝入场（`TaskBusy`），本用例在跑
    时销毁的在飞闸门看得见它。回填（`appmsg rebuild` 等）与朋友圈导出此前不登记——`purge
    --all` / `--index` 删完之后，它们照样把索引库或导出物写回来。"""
    def deco(fn: Callable[_P, _R]) -> Callable[_P, _R]:
        @functools.wraps(fn)
        def inner(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            with tasks.claim(kind, account=kwargs.get("account")):
                return fn(*args, **kwargs)
        return inner
    return deco


# ---------- 翻页游标的封装 ----------

def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def seal_cursor(tag: str, payload: object) -> str:
    """游标 = 版本标签 + base64url(JSON) + `.` + 这段 JSON 字节的 crc32。

    游标要经模型原样抄回来，抄错一个字符多半仍能解出合法的内容，只是换了位置或丢一条；校验和让它
    当场报错。它只防抄错，不是签名。"""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    return f"{tag}{_b64(raw)}.{zlib.crc32(raw):08x}"


def open_cursor(tag: str, cursor: str) -> Any:
    """`seal_cursor` 的逆。标签不符、编码不是原样、校验不符都是 `ValueError`；嵌套过深是
    `RecursionError`。"""
    if not cursor.startswith(tag):
        raise ValueError("标签不符")
    body, _, check = cursor[len(tag):].rpartition(".")
    raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    # 再编一遍比对：base64 末位的填充比特改了也解出同样的字节，解码器还会跳过字母表外的字符
    if _b64(raw) != body or f"{zlib.crc32(raw):08x}" != check:
        raise ValueError("校验不符")
    return json.loads(raw.decode())


# ---------- 参数归一化 ----------

# limit 一律夹下界 1：非正值会原样进 SQL——`LIMIT -1` 在 SQLite 里表示「不限量」，
# reader.recent 再被 `pieces[-limit:]` 错位切片，于是 `-n -1` 静默丢一条消息、
# `-n 0` 返回空、search 退化成全表扫描。上界只夹文档化了区间的工具
# （TOOLS.md §3 = 1-500、§8 = 1-50）；contacts 文档只写「返回上限」无区间，故不设上界。
# search_history 另有显式上界（retrieve.LIMIT_HISTORY）：它返回完整正文，不夹会在体积预算
# 之前把全部命中读进内存。
# 「能导出什么」的清单。**贴纸在列**（2026-09-23 恢复导出后收编）：它的字节来源是
# CDN 取件，默认关（`--with-cdn`），故它是可导出 kind、但不是「默认就能导出的 kind」。
MEDIA_KINDS = ("image", "voice", "video", "sticker")

# 月份入参格式：与 media.month_of / 磁盘目录名（`%Y-%m`）逐字符同形。月份部分限定 01-12：
# `2026-13` 同样比不中任何目录，一起被拒（只放行 `\d{2}` 会漏掉它）。数字限定 ASCII：`\d`
# 接受全角数字，`２０２６-01` 过得了校验却比不中 ASCII 的目录名，静默 0 命中。
MONTH_RE = re.compile(r"[0-9]{4}-(?:0[1-9]|1[0-2])")


def norm_text(name: str, value: str | None) -> str | None:
    """可选的单值字符串入参（contact / account / chat 等）：只有 `None` 是「没给」。

    空串、全空白是**错误**，不是「没给」——否则 `export --contact ""` 会扩大成全部会话、
    `build_vector_index(account="")` 扩大成全部账号、`account=""` 悄悄落到当前登录账号。
    「显式全部」只能由各入口文档化的写法（省略参数 / `--all`）表达。返回去掉首尾空白的值。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise errors.SearchInputError(f"{name} 必须是字符串")
    v = value.strip()
    if not v:
        raise errors.SearchInputError(
            f"{name} 不能为空", hint=f"不需要时省略 {name}（不要传空串或空白）")
    return v


def need_text(name: str, value: str | None) -> str:
    """必填的单值字符串入参（会话 contact）：`None`、空串、全空白都是错误。"""
    v = norm_text(name, value)
    if v is None:
        raise errors.SearchInputError(f"{name} 必填", hint="传会话的备注、昵称或 username")
    return v


def split_csv(name: str, raw: str | None) -> list[str] | None:
    """逗号分隔的入参（MCP 的 months / keys / kinds / format 与 CLI 同名 flag 共用）。

    `None` = 没给；空串、全空白、全是逗号（拆完一项都不剩）= 错误。多余的逗号与项两侧的
    空白照旧容忍（`image,voice,` 是常见写法）。"""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise errors.SearchInputError(f"{name} 必须是逗号分隔的字符串")
    items = [p.strip() for p in raw.split(",") if p.strip()]
    if not items:
        raise errors.SearchInputError(
            f"{name} 不能为空", hint=f"不需要时省略 {name}（不要传空串或只有逗号的串）")
    return items


def validate_months(months: Sequence[str] | None) -> None:
    """格式错的月份串永远比不中磁盘目录，不拦就是静默 0 命中、exit 0（用户看到「这个月没有
    媒体」而不是「月份写错了」）：各用例共用这一句报错。空列表同样拒绝：下游 `if months`
    会把它当成「不限月份」，一个空的筛选变成了全量。"""
    if months is not None and len(months) == 0:
        raise errors.SearchInputError("months 不能是空列表", hint="不需要时省略 months")
    bad = [m for m in (months or []) if not MONTH_RE.fullmatch(m)]
    if bad:
        raise errors.SearchInputError(f"月份格式应为 YYYY-MM：{', '.join(bad)}")


# MCP 点读工具一次最多收多少个 msg_key（去重后）：结果要装进单个工具结果的篇幅预算，每个 key
# 还要单独换算一次完整键。用例本身不设限（CLI 与会话导出按批问任意多个，见 message_media）。
MAX_MEDIA_KEYS = 500
MAX_PART_KEYS = 50       # 一条合并转发就可能上万字


def check_keys_count(keys: Sequence[str], cap: int) -> None:
    if (n := len(set(keys))) > cap:
        raise errors.SearchInputError(f"keys 最多 {cap} 个（本次 {n} 个）", hint="分批查询")


LIMIT_RECENT = (1, 500)
LIMIT_SEMANTIC = (1, 50)
LIMIT_UNBOUNDED = (1, None)
# 「不封顶」的实际上限：再大就要在绑定进 SQLite 的 LIMIT 时抛裸 OverflowError（`limit=10**20`
# 此前让 MCP 报「内部错误」）。留在 int32 内，调用方再做 `limit + 1` 之类的算术也不会越界。
_UNBOUNDED_CEIL = (1 << 31) - 1


def clamp_limit(n: int, bounds: tuple[int, int | None] = LIMIT_UNBOUNDED) -> int:
    lo, hi = bounds
    return max(lo, min(n, _UNBOUNDED_CEIL if hi is None else hi))


def to_accounts(account: str | None) -> list[str] | None:
    """wire 层的单数 `account` → core 层的复数 `accounts`（None = 全部，[] = 一个都不索引）。

    两个入口的执行模型不同（CLI 的 `vector-build` 同步跑、MCP 的 `build_vector_index`
    登记长任务），但「一个字符串还是一个列表」的翻译必须是同一份——否则又是一处两写，
    正是 C2/C4 要消的那类重复。
    """
    acct = norm_text("account", account)
    return [acct] if acct else None


# ---------- 结果类型 ----------

MAX_CANDIDATES = 10          # 候选一律截前 10：避免刷屏，两个入口同一口径（截了要说，见 NeedConfirm.truncated）


@dataclass(frozen=True)
class Candidate:
    """歧义候选。显式三字段（而非 reader 的整行 dict）：它是对外契约的一部分。"""

    username: str
    display: str
    kind: str

    def to_dict(self) -> dict:
        return {"username": self.username, "display": self.display, "kind": self.kind}


@dataclass(frozen=True)
class NeedConfirm:
    """contact 命中多个联系人：不是错误，入口应让用户/agent 消歧，不要猜。"""

    candidates: list[Candidate]
    total: int = 0          # 命中总数；老的直接构造不带它（0），按未截断处理

    @property
    def truncated(self) -> bool:
        """候选被 MAX_CANDIDATES 截过：入口据此告知「共 total 个」，不静默。"""
        return self.total > len(self.candidates)


@dataclass(frozen=True)
class RecentMessages:
    chat_id: str
    display: str
    messages: list[reader.Message]
    degraded: tuple[Degradation, ...] = ()
    # 只在 whole_second 补全了一整秒时有值：更早是否还有消息（None = 没补全，按条数自己判）
    earlier: bool | None = None
    # 复合游标续读时，页内最新一条的正文已给出的字符数（否则 0）
    offset: int = 0


@dataclass(frozen=True)
class ExportPlan:
    """导出目标。同步跑还是登记长任务由入口决定（CLI 同步、MCP 后台）。"""

    account: str
    chat_id: str | None
    full: bool


class ChatContext:
    """一次用例调用内的账号 + 会话上下文。

    reader 惰性构造、实例内复用：会话解析与展示名富化共用同一份联系人缓存
    （contact.db 只解密一次），两个入口也不再各自构造 MessageReader。
    """

    def __init__(self, account: str | None = None, *, fresh: bool = False,
                 scope: ReadScope | None = None) -> None:
        # `scope`：读取范围，省略 = 按 `AGENT_WECHAT_DENY`。
        # `fresh`：会写盘 / 导出 / 重建 / 销毁的用例传 True——启动前现探一次当前账号，不信
        # 进程内缓存（同 pid 切号时缓存会滞后至 `ACCOUNT_TTL`）；只读检索沿用缓存。
        account = norm_text("account", account)
        if fresh and account is None:       # 显式给了账号就不探测当前账号，也不清别人在用的缓存
            acc_mod.invalidate()
        self.account = acc_mod.resolve_account(account)
        self.scope = or_env(scope)
        self._reader: reader.MessageReader | None = None

    @property
    def reader(self) -> reader.MessageReader:
        if self._reader is None:
            self._reader = reader.MessageReader(self.account)
        return self._reader

    def resolve(self, contact: str, *, prefer_exact: bool = True,
                named_ok: bool = False) -> str | NeedConfirm:
        """contact → 唯一 chat_id；歧义返回候选，未命中抛 ContactNotFound。读取范围在这里拒：

        点名（用户给的就是会话 id / 规范 chat_id）不许读的会话抛 `ScopeDenied`；由展示名 /
        备注 / 昵称唯一解析到的按找不到处理。不许读的候选从列表里排除、不计入 `total`，全部
        被拒时同样按找不到处理，不泄露被拒联系人的元数据（显示名 / username / 数量）。
        `named_ok=True` 只给 `export_plan`（文档承诺：点名仍可导出，只滤候选）。
        """
        contact = need_text("contact", contact)
        chat_id, cands = self.reader.resolve_one(contact, prefer_exact=prefer_exact)
        if chat_id:
            if not self.scope.allows(chat_id):
                # 只有用户显式给出的会话 id / 规范 chat_id（含自定义 username 整串相等）才算
                # 「点名拒读」，错误里回显用户输入；由展示名 / 备注 / 昵称或子串唯一解析到
                # 被拒会话时按找不到处理，不确认其存在、也不泄露规范 username。
                explicit = reader.is_chat_id(contact) or contact.lower() == chat_id.lower()
                if not explicit:
                    raise errors.ContactNotFound(f"找不到联系人「{contact}」")
                if not named_ok:
                    self.scope.ensure(chat_id, shown=contact)
            return chat_id
        cands = [c for c in cands if self.scope.allows(c["username"])]
        if not cands:
            # 文案保持中立于入口：CLI 该提示 `contacts`、MCP 该提示 `list_contacts`，
            # 后缀由各自的适配层追加——本层不产生展示文案。
            raise errors.ContactNotFound(f"找不到联系人「{contact}」")
        return NeedConfirm([Candidate(c["username"], c["display"], c["kind"])
                            for c in cands[:MAX_CANDIDATES]],
                           total=len(cands))

    def resolve_optional(self, contact: str | None, *,
                         named_ok: bool = False) -> str | None | NeedConfirm:
        """可选 contact：`None` → None（不限会话）；空串 / 全空白报错（不是「不限」）；
        否则同 resolve（歧义给候选、未命中抛错）。

        「可选 contact」的用例共用，省得同一段判断在每处重写。
        """
        contact = norm_text("contact", contact)
        return self.resolve(contact, named_ok=named_ok) if contact is not None else None

    def drift(self) -> tuple[Degradation, ...]:
        """本次调用见过的降级（`Degradation` 元组——结果类型里装的是它，转成信封归入口层）。

        没构造过 reader 说明这次调用没碰微信的库（检索走的是本地索引），没有可报的。
        """
        if self._reader is None:
            return ()
        return collect_degradations(self._reader)

    def degradations(self) -> list[dict]:
        """同 `drift`，信封形状（search/semantic 的出口，Ruling 13）。"""
        return [d.envelope() for d in self.drift()]


# 能力 → 降级后用户**少了什么**（人话）。用户不需要知道表名（spec §7）：
# `SchemaDrift` 只说「哪里漂了」，策略层才知道「那意味着什么」。
DEGRADE_EFFECT: dict[str, str] = {
    "username_pool": "部分会话的显示名无法反查（其余功能不受影响）",
    "roster": "显示名暂不可用，发送者会回落到原始帐号标识",
    "contacts": "联系人查询不可用",
    "messages": "消息读取不可用",
    # 贴纸名字是**锦上添花**的来源（spec §6.3）：少了它仍有消息 XML 里的 desc，
    # 再兜不住才回落短 ID——所以这句说的是「名字变少」，不是「功能没了」。
    "stickers": "贴纸名称少一部分，取不到名字的会回落短 ID",
    # reader 逐条兜住 zstd 坏帧（`reader._decode_row`）：只坏那几条，其余照常。
    "message_content": f"部分消息正文解压失败，以 {reader.UNDECODABLE} 占位",
    # 导出时某个消息分片解不开（`reader.iter_all` 跳过它）：说清「跳过了、其余照常、会重试」，
    # 不说「消息读取不可用」——那读起来像整个功能没了。库名由下面拼在句首。
    "message_shard": "已跳过该库，本轮其余库照常导出；下轮会重试",
}


@dataclass(frozen=True)
class Degradation:
    """一次降级：哪里漂了 + 那意味着什么。"""
    capability: str
    db: str
    table: str
    missing_columns: tuple[str, ...]
    effect: str
    drift: bool = True      # EA-095：False = 非漂移成因（未回填 / 覆盖不足），CLI 不加「结构不符」后缀

    def envelope(self) -> dict[str, str]:
        """对外信封里的形状（MCP / 任务记录 / sync 结果）：只给能力与「少了什么」，不给表名。"""
        return {"capability": self.capability, "effect": self.effect}


def legacy_degraded(out_root: pathlib.Path, account: str | None, chat_md5s=None, *,
                    index: bool = False) -> tuple[Degradation, ...]:
    """旧布局产物的提示，装成降级信封的形状（没有旧产物时为空）。"""
    note = artifacts.legacy_notice(out_root, account, chat_md5s, index=index)
    if note is None:
        return ()
    return (Degradation(capability="legacy_artifacts", db="", table="", missing_columns=(),
                        drift=False, effect=note),)


def collect_degradations(rdr: reader.MessageReader) -> tuple[Degradation, ...]:
    """从 reader 实例收集降级。`_source_notes` 用 getattr 取：测试里的 reader 桩只建模各自路径
    用到的那部分状态（真实 reader 在 `__init__` 恒有）。"""
    return degradations_of(rdr._drift, getattr(rdr, "_source_notes", ()))


def degradations_of(drift: Iterable[errors.SchemaDrift],
                    source_notes: Iterable[tuple[str, str]] = ()) -> tuple[Degradation, ...]:
    """漂移与源级降级 → `Degradation`，按 `(capability, table)` 去重（spec §7）。

    `reader._record_drift`（T4）已经用同一把键去过重，所以在**今天的** reader 上这里
    是兜底：`_drift` 的类型是 list，「进来就是去重的」不是它对外保证的东西——将来多一个
    来源（或某条直接 append 的路径）带进重复，用户就会看到几十行一模一样的提示。
    """
    seen: dict[tuple[str, str], Degradation] = {}
    for d in drift:
        key = (d.capability, d.table)
        if key not in seen:
            seen[key] = Degradation(
                capability=d.capability, db=d.db, table=d.table,
                missing_columns=d.missing_columns,
                effect=DEGRADE_EFFECT.get(d.capability, "部分功能降级"))
    # F2（T8 复审）：非漂移成因的源级降级（reader._source_notes）——`drift=False` 让
    # CLI 不加「结构不符」后缀（成因是「读不出来」而不是「结构对不上」）。
    # F7（T8 复验）：把**哪个库**烘进 effect——信封只带 {capability, effect}，不写进
    # effect 的话两个名字源都坏时 CLI/MCP 各看到两条逐字相同的说明，谁都不知道去修哪个。
    for capability, db in source_notes:
        key = (capability, db)
        if key not in seen:
            effect = DEGRADE_EFFECT.get(capability, "部分功能降级")
            if db and capability == "message_shard":
                effect = f"{db} 读不出来，{effect}"
            elif db:
                # `message_content` 的库读得出来、坏的只是其中几条正文：只点出是哪个库，
                # 不说「读不出来」（那会把用户支去查一个好好的库）。
                effect += f"（{db}）" if capability == "message_content" else f"（{db} 读不出来）"
            seen[key] = Degradation(
                capability=capability, db=db, table="", missing_columns=(),
                effect=effect, drift=False)
    return tuple(seen.values())


# 名册刷新间隔。刷新 = 解密一次 contact.db（秒级），且落在查询路径上会阻塞用户：
# 太短则频繁解密，太长则改完备注要等。900 秒是 spec §7 定的取舍。
ROSTER_TTL = 900


def _refresh_roster(ctx: ChatContext) -> None:
    """名册过期就重读一次 contact.db。**尽力而为，绝不抛。** 读的时候撞上结构漂移则名册
    照写、不记刷新时间（下次查询再刷，降级说明不会在 TTL 内静默）。

    `contact.db` 读不到（没 bootstrap、权限坏了）不该让检索也查不了——那是两条独立的
    能力（spec §7）。这里吞掉 `AgentWeChatError`：名册旧总比查不了好。

    块内的裸 `sqlite3.Error` / `OSError` 由 `store.reading()` 翻成项目异常，一并吞掉。
    为什么连 sqlite 错误一起吞：`roster()` 自己没有宽 except（spec §5：自家 bug 与库损坏
    都不该被吞成「名册为空」），于是**探测覆盖不到**的失败会原样穿到这里——`name2id` 变成
    `WITHOUT ROWID` 时 `JOIN ... ON n.rowid` 抛 `OperationalError`（`rowid` 是隐式列，
    `PRAGMA table_info` 不列它，声明覆盖不到），半拷贝的 WAL 抛 `DatabaseError`。安全网该
    落在「尽力而为」这句承诺所在的那一层。
    """
    try:
        with store.reading() as con:
            if not store.roster_is_stale(con, ctx.account, ROSTER_TTL):
                return
            rows = ctx.reader.roster()
            # 空名册不写（T2 review 的 Minor 1）：replace_roster([]) 会清空名册并盖上
            # refreshed_at，把整个 TTL 锁死成「全是 wxid」而刷新被记成成功。「读成功且
            # 真没东西」与「读出意外的空」在这里不可区分，按「空 = 这次刷新没发生」处理：
            # 下次查询再试。罕见代价（没有群/联系人的账号每次查询重读 contact.db）
            # 由 Ruling 13 接受——正确性无损，性能损失只在罕见账号上。
            if rows:
                # 撞上漂移的名册是**不完整**的：照写（有总比没有好），但不盖时间戳——盖了，
                # 此后整个 TTL 内的查询都走上面的早退分支、降级说明随之消失，而显示名确实已
                # 降级成 wxid。不盖则下一次查询重刷、再报一次。判据看 `_drift` 里**有没有**
                # roster 那条，不看条数涨没涨：同一 reader 上第二次撞同一漂移时 `_check` 重抛、
                # `_record_drift` 去重不再追加，条数不变。
                drifted = any(d.capability == "roster" for d in ctx.reader._drift)
                store.replace_roster(con, ctx.account, rows, stamp=not drifted)
    except errors.AgentWeChatError:
        pass


def _display_or_id(ctx: ChatContext, chat_id: str) -> str:
    """显示名富化：`contact` 表漂移、`contact.db` 读不出来时回落 `chat_id`——那正是查不到名字时
    的无信息版本。

    显示名是**富化**而非唯一来源（spec §6 的判据）：消息在 message 分片里、hits 在索引库里，
    都不受 `contact` 漂移或缺失影响。而 `_apply_roster` 已经为**同一个问题**把发送者降级成
    wxid 了——富化这里跟着抛，等于同一件事在一处降级、在另一处把整个命令杀掉。

    降级记在 reader 上，随既有的 `degraded` 通道出去（调用方**先**富化再收集）：
    `SchemaDrift` 由 `_check` 记进 `_drift`；`DataNotFound` / `DecryptError` 等非漂移成因记成
    source note（与 `_refresh_roster` / `username_pool` 同一口径）。`resolve` 不走这条回落：
    没有 chat_id 就没有会话可查，那条按 spec §6 就该抛。
    """
    try:
        return ctx.reader.display_name(chat_id)
    except errors.SchemaDrift:
        return chat_id
    except (errors.AgentWeChatError, sqlite3.Error):
        record = getattr(ctx.reader, "_record_source_degrade", None)
        if record is not None:
            record("roster", "contact/contact.db")
        return chat_id
