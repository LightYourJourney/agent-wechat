"""统一错误契约：core 只抛 AgentWeChatError 子类，由适配层（mcp_server / cli）翻译。

为什么不能靠 SDK 兜底：
- 即使是 `Exception`，SDK 也会统一改写成 "Error executing tool <name>" 的通用文案，
  异常自带的中文修复指引只留在服务端日志，到不了 agent。

配套的不变量（EA-027）：**core 任何模块都不抛 `SystemExit`**——它不是 `Exception`
的子类，两个适配层的兜底（`except Exception`）都接不住，逃出去会直接杀死常驻 stdio
server。这条由源码级护栏钉住（`tests/test_errors.py::test_core_never_raises_systemexit`
按语法树核对整个包，唯一一处抛出点在 CLI 的退出漏斗）；适配层**不**扩到 `except
BaseException`，否则会把 Ctrl-C 的 `KeyboardInterrupt` 一起吞成一条工具结果。

所以 core 层一律抛本模块的类型，适配层用 to_payload / to_text 翻回对外形状。
本模块只放类型与纯翻译函数，不 import MCP SDK。
"""
from __future__ import annotations

import re

# 密钥形态：32 字节密钥/passphrase 的 hex 形态恰好 64 位。md5/chat_md5 是 32 位，不受影响。
_SECRET_HEX = re.compile(r"[0-9a-fA-F]{64}")
# 折行截断后的 SQLCipher 密钥字面量残段（如 `x'a1b2c3...` ≥16 位 hex）
_TRUNCATED_KEY = re.compile(r"x'[0-9a-fA-F]{16,}['\"]?")
# URL 查询串或 fragment 中的常见鉴权凭据参数
_URL_SECRET_PARAM = re.compile(
    r"([?&#](?:token|authkey|key|pass_ticket|filekey|access_token)=)[^&\s#\"']+",
    re.IGNORECASE,
)
_MAX_LEN = 300


def redact(text: str) -> str:
    """剥掉密钥形态的连续 64 位 hex、截断的 `x'<hex>` 残段与 URL 鉴权参数，再截断长度。"""
    text = _SECRET_HEX.sub("<已脱敏>", text)
    text = _TRUNCATED_KEY.sub("x'<已脱敏>'", text)
    text = _URL_SECRET_PARAM.sub(r"\1<已脱敏>", text)
    return text if len(text) <= _MAX_LEN else text[:_MAX_LEN] + "…"


class AgentWeChatError(RuntimeError):
    """全部项目自有错误的基类。

    继承 RuntimeError：适配层一个 except 就能覆盖全部，且既有
    `pytest.raises(RuntimeError)` 断言（如 decrypt 管线）继续成立。

    hint 只在有可执行修复动作时携带；消息本身已含指引就不重复。
    """

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


class KeyNotFound(AgentWeChatError):
    """passphrase 不可用（未 bootstrap 或缓存缺失）。"""


class VectorError(AgentWeChatError):
    """向量层不可用（sqlite-vec 缺失 / 模型不一致 / 索引为空）。"""


class VectorIndexEmpty(VectorError):
    """向量索引为空（尚未构建，或 rebuild 进行中）。

    EA-096：与其它 VectorError 分开，好让两个适配层按**类型**追加入口专属的
    重建命令名（core 的 hint 只给中立动作，不点名任何入口的命令）。
    """


class VectorBusy(VectorError):
    """另一个向量构建正持有构建锁，本次未执行（不是「不可用」：等它结束再跑即可）。

    与其它 VectorError 分开，好让 sync 把它记成 `vector_busy` 而不是 `vector_unavailable`。
    """


class CaptureError(AgentWeChatError):
    """lldb 捕获 passphrase 失败。"""


class AccountNotFound(AgentWeChatError):
    """账号目录不存在，或无法确定当前登录账号。"""


class SearchInputError(AgentWeChatError):
    """检索入参不合法（缺 account、limit 非正）。"""


class ContactNotFound(AgentWeChatError):
    """联系人名未命中任何候选。"""


class DecryptError(AgentWeChatError):
    """快照/派生/sqlcipher 解密失败。"""


class SourceUnreadable(DecryptError):
    """解密失败里**源的问题**：快照读不动，或读到撕裂的页（快照那一刻微信正在写）。

    重试 / 查权限即可，不是密钥失效——`sync` 据此报 `source_unavailable` 而不是 `key_invalid`
    （后者叫用户重新 bootstrap）。按类型分，不按文案前缀分：改措辞不该改变分类。
    """


class DependencyMissing(AgentWeChatError):
    """运行期依赖缺失（如 zstandard 未安装）。"""


class DataNotFound(AgentWeChatError):
    """要读取的库/数据文件不存在。"""


class HomeUnavailable(AgentWeChatError):
    """数据目录（`$AGENT_WECHAT_HOME` / `~/.agent-wechat`）不可用：解析不了、建不出来、读不了。

    与 DataNotFound 的区别：那个是「东西不在」，这个是「**位置本身坏了**」——符号链接环让
    `mkdir`/`read_text` 抛 ELOOP，权限不足抛 EACCES，只读挂载抛 EROFS。不翻译的话裸 OSError
    会穿透适配层：CLI 那边是一整个 traceback，MCP 那边落到 `generic_payload` 兜底，agent 只
    拿到「内部错误: FileExistsError: ...」，没有 hint。本模块开篇那条契约就是为此而立的。
    """


class SchemaDrift(AgentWeChatError):
    """微信库的结构与声明不符：表没了，或列被改名/删除。

    与 DataNotFound 的边界：那个是**文件**不存在（库没导、没解密），这个是**文件在、
    结构不对**——微信升级触发后者，环境问题触发前者。两者的降级策略也不同。

    三个字段都是降级路径的输入：`capability` 让调用方查「能力 → 降级策略」表；
    `missing_columns` 决定错误消息的写法（空 = 表不存在，非空 = 列缺了）。
    """

    def __init__(self, capability: str, db: str, table: str,
                 missing_columns: tuple[str, ...] = (), *,
                 detail: str | None = None, hint: str | None = None) -> None:
        """`detail` / `hint` 可覆盖（EA-105）：有一种形态**不是结构漂移**——库文件损坏
        （`file is not a database`）。复用本类型可以（降级策略相同），但默认文案会说
        「表不存在 / 微信升级」并把用户指向 `inspect`，对损坏的库是**错诊断**。"""
        self.capability = capability
        self.db = db
        self.table = table
        self.missing_columns = missing_columns
        if detail is None:
            detail = (f"缺少列 {', '.join(missing_columns)}" if missing_columns
                      else "表不存在")
        super().__init__(
            f"微信库结构与预期不符（{capability}）：{db} 的 {table} {detail}",
            hint=hint or f"微信升级可能改变了库结构；可用 `agent-wechat inspect {db}` 对比结构")


class SchemaMigrationError(AgentWeChatError):
    """本地索引库的 schema 迁移失败，或库的版本**高于**本程序已知的最新版。

    与 SchemaDrift 的分界：那个说的是**微信的库**与声明不符（降级后仍有别的路可走）；
    这个是**本工具自己的库**升不上去 / 太新——继续写会把未知结构改坏，所以**不降级**，
    整条命令失败并给可执行动作（重试 / 升级程序 / 从备份恢复）。
    """


class ScopeDenied(AgentWeChatError):
    """该会话在用户声明的**读取范围**之外（`AGENT_WECHAT_DENY`），或已被 `purge --chat`
    销毁而拒绝重新导出它的媒体。"""


class DerivedInputError(AgentWeChatError):
    """派生文本 / 事实记忆的入参或状态迁移不合法。"""


class DerivedBusy(AgentWeChatError):
    """另一个派生任务正在运行（非阻塞锁）。"""


class SyncInputError(AgentWeChatError):
    """同步/调度命令的入参不合法（例如 `--interval-minutes` 太小）。"""


class SyncBusy(AgentWeChatError):
    """另一个同步进程正持锁。**不是故障**：等它结束再试，或看它的终态。"""


class TaskNotFound(AgentWeChatError):
    """查询的任务 id 不在注册表里（含重启后记录仍在、但 id 写错的情形）。"""


class TaskBusy(AgentWeChatError):
    """另一个会改写同一份产物的同步任务正在运行。**不是故障**：等它结束再试。"""


class PurgeRefused(AgentWeChatError):
    """purge 的拒绝或失败。hint 承载具体原因（被占用 / 符号链接 / 权限）。

    OS 层异常（PermissionError / OSError / shutil.Error）由 purge.py 捕获后重抛为本类：
    本模块的契约是 core 只抛项目异常，适配层才做翻译。
    """


class MediaKeyError(AgentWeChatError):
    """图片密钥推导/验证失败（kvcomm 无 code、密钥不匹配、无样本可验）。

    语义是**能力级**的：图片解不了，语音/视频不受影响——调用方（export_media）
    捕获它降级，不要让它打断整次导出。
    """


class IndexUnavailable(AgentWeChatError):
    """本地检索库（`index.db`）打不开或读不了：文件损坏、半拷贝的 WAL、权限/目录问题。

    与 SchemaDrift 的区别：那个说的是**微信的库**结构与声明不符（降级后仍有别的路可走）；
    这个是**自己的索引库**根本进不去。读路径（`message_media`）没有降级可言——没有索引就
    没有消息可判，答案只可能是一个零，而那个零会把「库坏了」谎报成「这个会话没有媒体」。
    不包装的话裸 sqlite3.Error / OSError 会穿透适配层（本模块开篇的契约）：CLI 那边是一整个
    traceback，MCP 落到 generic_payload 兜底，agent 只拿到「内部错误: …」。
    """


class IndexMissing(IndexUnavailable):
    """本地检索库**不存在或为空**（还没导出过）。只有这一种成因的修法是「先跑一次导出」。

    与其它 IndexUnavailable（被锁、权限、损坏、排除清单坏）分开，好让适配层只给它追加
    入口专属的导出命令名——锁冲突时还提示「去跑导出」会诱导再起一个写入者。
    """


class PrivateArtifactRefused(AgentWeChatError):
    """私有产物的安全/策略拒绝，拒绝继续写入。

    覆盖：微信容器写闸门、MCP `out_dir` 放行范围、数据目录位置闸门、符号链接、属主不符、
    0600/0700 权限收紧失败，以及 `ensure_tree` 的同类安全拒绝。
    与 MediaOutputError / HomeUnavailable 的分界：后两者是**真写不动**的 I/O 故障（只读目录、
    磁盘满、mkdir / open 失败）；本类是**策略或安全拒绝**——目标往往完全可写，拒绝的理由是
    落点或文件形态违反只读红线 / 私有产物规则（SECURITY.md §3 的只读宣称）。message 已含被拒
    范围或产物名，hint 只给可执行动作（换一个容器之外的目录、修复属主或配置）。
    """


class ManualBackupError(AgentWeChatError):
    """人工数据备份文件（`manual export` 的产物）不可用：格式/版本不认、校验和或计数对不上、
    目标已存在或不可写。**导入前必须先校验**——校验不过就一行都不写进索引。"""


class MediaOutputError(AgentWeChatError):
    """媒体输出目录不可建或不可写（`--out` 指向只读目录、不可写 HOME、磁盘满）。

    与 HomeUnavailable 的区别：那个说的是 agent-wechat 自己的数据目录
    （`$AGENT_WECHAT_HOME`），这个是**导出目标**（`--out` 或默认的 `HOME/media`）。
    不包装的话裸 PermissionError/OSError 会穿透适配层（本模块开篇的契约）：CLI 那边
    是一整个 traceback，MCP 落到 generic_payload 兜底，agent 只拿到「内部错误: …」。
    """


# 「索引库读不出来 / 疑似损坏」时给的修法，**全仓唯一一份**（store / search / vector / usecases 共用）。
# 不许再写成「`purge --index` 清掉重建」那样的一句话：`purge --index` 是**数据销毁**，
# 会把 index.db 里无法从微信重导的人工记录（事实记忆、人工编辑 / 删除过的 OCR/ASR 文本、
# 删除墓碑，见 retention.py）一起永久删掉；而「读不出来」恰恰最容易被当成「删了重来」的理由。
# 正确顺序是：先备份人工数据（读不出来就如实说读不出来），再决定要不要销毁，之后恢复。
INDEX_REPAIR_HINT = (
    "先别删索引：`agent-wechat purge --index` 是数据销毁而不是修复，会连同人工编辑的 OCR/ASR 文本、"
    "事实记忆等无法从微信重导的记录一起永久删除。先用 CLI 的 `agent-wechat manual export <文件>` "
    "备份这些人工数据（读不出来会如实说明）；确认要重建索引再 purge --index（预览会列出将丢失的记录），"
    "重跑一次导出后用 `agent-wechat manual import <文件>` 恢复")


def to_payload(exc: AgentWeChatError) -> dict:
    """异常 → MCP 工具错误信封。形状与旧手写的 {"error"[, "hint"]} 逐字节一致。"""
    payload = {"error": redact(str(exc))}
    if exc.hint:
        payload["hint"] = redact(exc.hint)
    return payload


def to_text(exc: AgentWeChatError) -> str:
    """异常 → 单行 CLI 文本（沿用 cmd_semantic 旧的「error（hint）」格式）。"""
    return f"{redact(str(exc))}（{redact(exc.hint)}）" if exc.hint else redact(str(exc))


def _encodable(s: str) -> bool:
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def refuse_unencodable(values: dict) -> None:
    """入参里有 UTF-8 编不出来的字符串（孤立的 UTF-16 代理：MCP 的 JSON 可以写 `"\\ud800"`，
    argv 里的非 UTF-8 字节经 surrogateescape 也变成它）就抛 `SearchInputError`。

    两个入口在进用例之前各调一次：放过去的话它在 sqlite 绑定处抛 `UnicodeEncodeError`
    （「内部错误」），或在 MCP 信封序列化时抛（agent 只收到 SDK 的通用错误）。列表 / 对象里的
    字符串与参数名一并查。报错只点参数名、**不回显原串**（原串本身就编不出来）。"""
    def bad(v: object) -> bool:
        if isinstance(v, str):
            return not _encodable(v)
        if isinstance(v, (list, tuple)):
            return any(bad(x) for x in v)
        if isinstance(v, dict):
            return any(bad(k) or bad(x) for k, x in v.items())
        return False

    for k, v in values.items():
        if bad(k) or bad(v):
            name = k if isinstance(k, str) and _encodable(k) else "（参数名）"
            raise SearchInputError(
                f"参数 {name} 含无法编码的字符（孤立的 UTF-16 代理，或不是 UTF-8 的字节）",
                hint="改用合法的 UTF-8 文本重试")


def generic_payload(exc: BaseException) -> dict:
    """非项目异常（fastembed/sqlite3 等）的兜底信封。

    文案必须进信封：`_guard` 之后 SDK 再也看不到这个异常，若这里不带出类型与说明，
    它就连服务端日志也没有了，成为唯一不可观测的失败路径。
    """
    return {"error": redact(f"内部错误: {type(exc).__name__}: {exc}")}


class SnsMediaError(AgentWeChatError):
    """朋友圈媒体下载/解密失败。消息不得含 token/key（两者都是鉴权材料）。"""
