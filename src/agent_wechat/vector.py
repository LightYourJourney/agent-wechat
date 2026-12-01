"""向量语义检索：本地 embedding（fastembed/ONNX）+ sqlite-vec KNN。

隔离带：全部 fastembed 与 sqlite-vec 调用都收在本模块（上游 sqlite-vec 为
pre-v1，存在已知崩溃/内存泄漏 bug），便于回归测试与将来整体替换。
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import importlib.util
import json
import math
import os
import pathlib
import sqlite3
import threading
import time
from collections.abc import Collection, Iterator
from typing import Any, Callable, Mapping, Sequence

from . import errors, exclusions, messages, migrations, paths, store
from .errors import SearchInputError, VectorError, VectorIndexEmpty, redact


def _sqlite_vec() -> Any:
    """惰性载入 sqlite_vec：它会顺带载入 numpy，约占 MCP server 冷启动的一成，而只有
    语义检索与向量索引用得到它。"""
    import sqlite_vec
    return sqlite_vec

MODEL_NAME = "BAAI/bge-small-zh-v1.5"
DIM = store.VECTOR_DIM                      # 单一真值在 store；本模块只做短别名
MODEL_ID = f"fastembed:{MODEL_NAME}:{DIM}"
QUERY_INSTRUCTION = "为这个句子生成表示以用于检索相关文章："   # BGE 官方 s2p 指令，仅查询侧加
MODEL_CACHE_DIR = paths.HOME_DIR / "models"   # 固定目录：不用 $TMPDIR（重启即清）
BATCH = 256                                  # 一次 flush（分页 + 排序窗口）的行数
# 送进 fastembed 的**推理**批大小，与 BATCH 分开（Phase 02）。此前整组 256 条作一个推理批：
# 组内按长度排了序，却仍被 padding 到组里最长的那条，注意力张量随之膨胀——真实数据均匀抽样
# 实测 14 条/s、峰值 RSS 6.0 GB；切成 8 条一批后 86–94 条/s、0.4–0.5 GB，向量逐条余弦 ≥ 0.9999998
# （数值等价，**已有索引不需要 rebuild**）。见 docs/audit/phase-02-integration-report.md §2.3。
EMBED_BATCH = 8
COMMIT_ROWS = 5120                           # 每 ~20 批一个事务：频繁 commit 会让插入掉 ~43%
K_MAX = 4096                                 # sqlite-vec 硬上限
DIRTY_BATCH = 64                             # 一轮最多消费多少条脏行
MAX_DISTANCE = 2.0                           # cosine 距离的取值范围是 [0, 2]（`max_distance` 的上界）
# 全局语义检索的近似近邻（ANN）候选层：usearch 的 int8 HNSW，每账号一个文件（`ann_files`）。
# 只负责「看哪些行」，距离一律回 sqlite-vec 精确重算。参数的依据见 scripts/ann_bench.py 的实测。
ANN_MIN_VECTORS = 50_000                     # 账号向量数达到它才建 / 用 ANN（以下精确 KNN 够快）
# ANN 取 k × 2 个候选（k 本身已是 limit 的 3 倍），精确重排后留前 k 个。50 万条合成向量上
# M=16 / ef=128 时取 1 倍已经 recall@10 = 1.000，取 2 倍给真实分布留余量（每多一倍约多 5 ms）。
ANN_OVERFETCH = 2
ANN_CONNECTIVITY = 16                        # HNSW 每个节点的边数（M）
ANN_EXPANSION_ADD = 128                      # 建图时的候选宽度（efConstruction）
ANN_EXPANSION_SEARCH = 256                   # 查询时的候选宽度（ef；取回条数更多时按取回条数）。真机 63.5 万向量：128 时 recall@10 0.93、256 时 0.985，延迟相当
ANN_ADD_BATCH = 10_000                       # 建 ANN 时一次从 vec_messages 读、往索引里加的行数
ANN_FORMAT = 1                               # ANN 元数据格式；改了它旧文件一律按过期处理
# 哪些类型值得嵌入是**本模块的策略**（不是行的事实），故常量留在这里；
# 类型本身仍从 messages 的词汇表取，不出现裸数字。
EMBED_TYPES = (messages.TYPE_TEXT, messages.TYPE_APPMSG)   # appmsg 提示形如 "[appmsg: 标题]"


def connect() -> sqlite3.Connection:
    """store 连接 + 加载 sqlite-vec 扩展 + 建向量表（扩展不可用则 fail-fast）。

    返回裸 Connection，关闭由 build_index / semantic_search 的 try/finally 负责
    （sqlite-vec 的知识只留在本模块，不委派给 store 的连接 owner）。
    """
    con = store.connect()
    try:
        con.enable_load_extension(True)
        _sqlite_vec().load(con)
    except Exception as e:
        con.close()
        raise VectorError(
            "无法加载 sqlite-vec 扩展（需要解释器支持 enable_load_extension）："
            f"{e}. uv 管理的 Python 3.12 已验证可用；换 python.org/conda 发行版需重新验证。"
        ) from e
    con.enable_load_extension(False)
    try:
        con.execute("SELECT vec_version()").fetchone()  # 探活：真正验证扩展可用
        # 先判版本、再写（与 store.connect 同一条纪律）：版本过新的库在任何 ensure 之前停。
        migrations.refuse_if_newer(con, scope=migrations.SCOPE_VECTOR, latest=1)
        # ensure：向量表每次连接都建（vec0 需要扩展在场，所以归属本模块而不是 store）。
        con.executescript(store.VECTOR_SCHEMA)
        # migrate：向量 schema 与主库**分开版本化**——没装扩展的机器上 main 迁移照常，
        # 这条只在真的加载了 sqlite-vec 时才有版本行。
        migrations.apply(con, scope=migrations.SCOPE_VECTOR, migrations=())
    except errors.SchemaMigrationError:
        con.close()
        raise
    except (sqlite3.Error, OSError) as exc:
        # A 矩阵：这两步此前裸穿（磁盘满 / 权限 / 库损坏都实测到过）。core 的契约是
        # 只抛项目异常——向量库进不去就没有降级可言，必须让调用方看见原因。
        con.close()
        raise VectorError(
            f"向量索引库不可用：{redact(str(exc))}",
            hint="确认数据目录可写、且有足够空间；仍失败可删除 index.db 后重建向量索引"
        ) from exc
    return con


def load(con: sqlite3.Connection) -> bool:
    """尽力把 sqlite-vec 装进一条**别人开的**连接。装上了 True，装不上 False，**不抛**。

    与 connect() 的分工：那个是 owner（开连接、建表、装不上就 fail-fast），本函数只做
    「把扩展注册到这条连接上」这一件事。存在的理由是 purge：`store.connect()` 从不加载扩展，
    而 purge 的 plan/execute/verify 要碰 `vec_messages`（装了索引的机器上，第一条
    `chat_row_counts` 就会被 `store._vec_exec` 翻成 PurgeRefused）。

    **best-effort 是刻意的**：轻装安装上根本没有向量表，扩展装不装无关紧要
    （`store.has_table` 自会跳过那几处）；装了索引而扩展真坏掉时，仍由 `store._vec_exec`
    响亮抛 PurgeRefused——那才是该报错的地方，本函数抢着报只会把「表在、扩展不在」变成
    「所有安装一律崩」。`enable_load_extension` 用完立刻关回去（finally），
    不让这条连接一直带着「可加载任意动态库」的权限。
    """
    try:
        con.enable_load_extension(True)
        try:
            _sqlite_vec().load(con)
        finally:
            con.enable_load_extension(False)
        return True
    except Exception:
        return False


def should_embed(row: sqlite3.Row | messages.MessageRow) -> bool:
    """文本与带标题的 appmsg 才入向量；纯媒体占位与过短消息跳过（spec §5）。"""
    if row["msg_type"] not in EMBED_TYPES:
        return False
    content = (row["content"] or "").strip()
    if len(content) < 2:
        return False
    if row["msg_type"] == messages.TYPE_APPMSG:
        return messages.has_appmsg_title(content)
    return True


def display_text(row: sqlite3.Row | messages.MessageRow) -> str:
    """一行消息的展示文本（正文；`should_embed` 已保证入选行 content 非空）。"""
    return (row["content"] or "").strip()


def _who(row: sqlite3.Row | messages.MessageRow) -> str:
    if row["is_self"]:
        return "我"
    return row["sender_name"] or row["sender_id"] or "?"


def _date(ts: int) -> str:
    """越界时间戳（脏数据 / 对手可控字段）不可表示 → 空串，不抛。

    `time.localtime` 对越界值抛裸 `OverflowError` / `OSError` / `ValueError`：前向构建会
    每次都在同一条上中断。与 `chat_text.when` 同立场：不可表示的时间就印空，不编日期。
    """
    try:
        return time.strftime("%Y-%m-%d", time.localtime(ts))
    except (OverflowError, OSError, ValueError):
        return ""


# 引用原文进文档文本的长度上限（字）：回复的语义主要在被回的那句话上，但整段长文会盖过
# 回复本身（bge-small 只看前 512 token）。与「上文」前缀的 30 字同一思路，给得稍宽。
QUOTE_DOC_MAX = 60


def _quoted(row: sqlite3.Row | Mapping) -> str | None:
    """这条消息引用的原文（`msg_aux_text` 里 kind=quote 的那段，经 `_SELECT_PAGE` /
    `_DIRTY_ROW_SQL` 的 LEFT JOIN 带进来）。行里没有这一列（测试直接造的 dict）时按没有算。"""
    return row["quote_text"] if "quote_text" in row.keys() else None


def doc_text(row: sqlite3.Row | messages.MessageRow, prev: str | None) -> str:
    """入库文本 = 确定性上下文前缀 + 正文。

    前缀解决「好的」「在吗」这类短消息单条 embedding 语义不可靠的问题
    （Anthropic Contextual Retrieval 方法学：失败检索率 -49%，见 spec §5）。
    回复消息（appmsg 57）在正文前拼上被引用的原文（`回复「…」：`，≤ `QUOTE_DOC_MAX` 字，第十轮）：
    它的正文往往只有「对」「好的」，被回的那句话才是语义所在。引用原文是 `get_message_parts`
    已经对外给出的那份过滤后的文字（`appmsg.aux_text`）。合并转发的子消息**不进**：动辄几十条，
    文档会长到把这条消息自己的语义冲没（它们只进关键词检索）。
    """
    parts = [f"[{_date(row['ts'])} {_who(row)}]"]
    if prev:
        head = prev.replace("\n", " ")[:30]
        if head:
            parts.append(f"上文: {head}…")
    body = (row['content'] or '').strip()
    quoted = (_quoted(row) or "").replace("\n", " ").strip()
    if quoted:
        clip = quoted[:QUOTE_DOC_MAX] + ("…" if len(quoted) > QUOTE_DOC_MAX else "")
        body = f"回复「{clip}」：{body}"
    parts.append(f"| {body}")
    return " ".join(parts)


def query_text(q: str) -> str:
    """查询侧加 BGE 官方 s2p 指令（文档侧不加；两侧策略固定，见 spec §5）。"""
    return QUERY_INSTRUCTION + q.strip()


def cache_dir_blocks_loading() -> bool:
    """模型缓存目录**存在但读不了**（权限 / 只读卷 / 坏挂载）——这种态不该回退下载。

    为什么需要它（EA-060，复审 F1 实测）：真 fastembed 把「缺缓存」与「缓存坏了」在内部压成
    同一个 `ValueError`，异常类型里没有可分辨的信息；唯一还看得到的是**目录本身**。

    目录不存在 → `False`（真缺失，回退下载是对的）；存在但列举失败 → `True`。
    """
    try:
        os.listdir(MODEL_CACHE_DIR)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


SEMANTIC_MISSING = "未安装语义检索组件（fastembed）"
SEMANTIC_HINT = ("语义检索是可选安装项：在项目目录跑 `uv sync --extra semantic`"
                 "（或 `pip install 'agent-wechat[semantic]'`）；不装时关键词检索照常可用")
# 限定会话的语义检索 0 命中、且该会话一个向量都没有时的提示。只给中立动作（EA-096）：
# CLI 与 MCP 的命令名不同，由读者按所在入口对应。
SEMANTIC_CHAT_EMPTY_HINT = ("该会话还没有任何已嵌入向量的消息（还没导出到本地索引、导出后还没"
                            "构建向量索引，或消息里没有可嵌入的文本）：先导出该会话，再构建"
                            "向量索引；找原话可改用关键词检索")


def semantic_installed() -> bool:
    """fastembed 装没装（只查元数据，不导入——导入它要 ~1 s 且会拉起 onnxruntime）。"""
    return importlib.util.find_spec("fastembed") is not None


class FastEmbedEmbedder:
    """fastembed 懒加载封装：模型只在首次使用时载入（首次会下载 ~95MB 公共资产）。

    加锁：MCP 里建索引跑在后台线程、查询跑在主线程，共享一个实例。
    """

    def __init__(self, local_files_only: bool = False) -> None:
        self._local_only = local_files_only
        self._model = None
        self._lock = threading.Lock()

    def _ensure(self) -> Any:
        if self._model is None:
            try:
                from fastembed import TextEmbedding
            except ImportError as exc:
                # 语义检索是可选安装项（pyproject `[semantic]`）：没装就明确报「没装」，
                # 而不是让裸 ImportError 穿出去（检索侧会据此降级成只有关键词）。
                raise VectorError(SEMANTIC_MISSING, hint=SEMANTIC_HINT) from exc
            # **本模块是 `HOME_DIR/models` 的 owner，闸门就得在这里**（EA-003 的收口项）：
            # 此前它只靠 `store.open()` **间接**过关——相对 `AGENT_WECHAT_HOME` 那条确实会被
            # 拦住，但那是传递性保证：换一条不碰索引的入口（或将来把模型缓存挪到别处）就没了，
            # 而这里一 `mkdir` 就会把模型落到进程的当前工作目录。
            paths.ensure_home_dirs()
            try:
                MODEL_CACHE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
            except OSError as exc:
                raise VectorError(
                    f"模型缓存目录不可用：{MODEL_CACHE_DIR}",
                    hint=f"{exc}；请检查 AGENT_WECHAT_HOME 指向的位置是否可写") from exc
            kwargs: dict[str, Any] = dict(model_name=MODEL_NAME, cache_dir=str(MODEL_CACHE_DIR))
            if not self._local_only:
                try:
                    # 默认先纯离线加载：模型已在本地时绝不发起网络请求（Global Constraint #4：
                    # 运行期不得发起任何网络请求）。只有首次（缓存缺失）才允许下载。
                    self._model = TextEmbedding(local_files_only=True, **kwargs)
                    return self._model
                except Exception as exc:                # noqa: BLE001 — 第三方异常统一翻译
                    # EA-060（复审 F1 定稿）：**异常类型分辨不出「缺失」与「损坏」**——
                    # 真 fastembed 在 `model_management.download_model` 里两级
                    # `except Exception` 把「缺缓存 / 权限错 / 半份快照 / 坏文件」**统一压成
                    # 同一个 `ValueError`**（实测五类形态里四类如此），所以「按异常类型收窄」
                    # 在生产路径上等价于原来的宽接。判据换成**自己看缓存目录**：
                    if cache_dir_blocks_loading():
                        raise VectorError(
                            f"模型缓存目录读不了：{MODEL_CACHE_DIR}",
                            hint="这不是「缓存缺失」——先修权限/挂载，再重跑；"
                                 "回退下载会在同一个不可读目录上以更晦涩的错误失败",
                        ) from exc
                    if not isinstance(exc, (ValueError, FileNotFoundError)):
                        # 缺缓存在 fastembed 里只会是这两类；别的（onnx 文件截断时 onnxruntime 抛
                        # InvalidProtobuf，不是 ValueError）是**缓存在、但坏了**：回退下载不会覆盖
                        # 坏文件，此前原样穿出、CLI 打 traceback。
                        raise VectorError(
                            f"嵌入模型加载失败（模型缓存可能已损坏）：{redact(str(exc))}",
                            hint=f"删除 {MODEL_CACHE_DIR} 后重跑一次 vector-build（联网）重新下载模型",
                        ) from exc
                    pass                       # 目录不存在或读得了 → 按「缓存缺失」回退下载
            # 显式 local_files_only=True 的调用方要求「失败即报错」，不做下载回退。
            # 兜住 fastembed 的裸 ValueError：同步的向量阶段要把它翻成「向量不可用」，
            # 而不是一个看不出是模型问题的 ValueError。
            try:
                self._model = TextEmbedding(local_files_only=self._local_only, **kwargs)
            except Exception as exc:                    # noqa: BLE001 — 第三方异常统一翻译
                raise VectorError(
                    f"嵌入模型不可用：{exc}",
                    hint=f"模型缓存缺失或损坏；联网环境可先跑一次 vector-build 下载模型，"
                         f"离线环境请准备 {paths.HOME_DIR / 'models'}") from exc
        return self._model

    def warm_up(self) -> None:
        """只从本地缓存载入模型并跑一次查询嵌入（MCP server 启动后在后台预热用）。

        **绝不下载**：缓存不全就抛错——预热不该在用户没要求时发起网络请求。
        """
        with self._lock:
            if self._model is None:
                from fastembed import TextEmbedding
                self._model = TextEmbedding(model_name=MODEL_NAME, cache_dir=str(MODEL_CACHE_DIR),
                                            local_files_only=True)
            next(iter(self._model.query_embed([query_text("预热")])))

    def embed(self, texts: list[str]) -> list[Sequence[float]]:
        with self._lock:
            return list(self._ensure().embed(texts, batch_size=EMBED_BATCH))

    def embed_query(self, text: str) -> Sequence[float]:
        with self._lock:
            return next(iter(self._ensure().query_embed([text])))


_default_embedder: FastEmbedEmbedder | None = None
_default_lock = threading.Lock()


def default_embedder() -> FastEmbedEmbedder:
    """模块级单例：MCP 常驻进程里避免每次查询重载模型。

    建实例要加锁：MCP SDK 把同步工具放进线程池执行，两个并发的首次调用会各建一个实例、
    各载一份模型（实例内的 `_lock` 只管得住同一个实例）。
    """
    global _default_embedder
    with _default_lock:
        if _default_embedder is None:
            _default_embedder = FastEmbedEmbedder()
        return _default_embedder


def warm_up_if_ready() -> bool:
    """装了 fastembed、已有向量索引、模型已在本地时，预先载好默认嵌入器的模型：首次语义 /
    混合检索省掉约 4 s 的载入。条件不满足返回 False；载入失败照常抛（调用方决定吞不吞）。"""
    if not semantic_installed() or not store.DB_PATH.exists():
        return False
    try:
        if not any(MODEL_CACHE_DIR.iterdir()):
            return False
        con = sqlite3.connect(paths.sqlite_ro_uri(store.DB_PATH), uri=True)
        try:
            row = con.execute("SELECT embedded FROM vector_meta WHERE model_id=?",
                              (MODEL_ID,)).fetchone()
        finally:
            con.close()
    except (OSError, sqlite3.Error):        # 没有模型目录 / 没有 vector_meta 表 / 库读不了
        return False
    if not (row and int(row[0]) > 0):
        return False
    default_embedder().warm_up()
    return True


# ---------- meta / 向量水位线（vector_watermark） ----------

def _meta(con: sqlite3.Connection) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM vector_meta WHERE model_id = ?", (MODEL_ID,)).fetchone()


def _foreign_model(con: sqlite3.Connection) -> str | None:
    """索引里是否存在**别的模型**构建的 meta 行；有则返回那个 model_id，否则 None。

    这是「模型不匹配」的唯一判据，刻意**不看「最新一行」**：`built_at` 只有秒级
    分辨率，多行状态下顺序不确定（取哪行是碰运气）；而且只要存在异模型行，
    就既不允许查询、也不允许继续构建——否则新模型的向量会被追加进旧模型的向量表。
    """
    row = con.execute("SELECT model_id FROM vector_meta WHERE model_id != ? LIMIT 1",
                      (MODEL_ID,)).fetchone()
    return row[0] if row else None


def _ensure_model_ok(con: sqlite3.Connection) -> None:
    """索引里存在别的模型构建的 meta 行时拒绝继续。

    构建（build_index）与查询（semantic_search）的换模型守卫是**同一条件、同一文案**：
    判据只有 `_foreign_model` 一份，错误构造也只此一处，避免两处文案漂移。
    文案含「不一致」与 `rebuild`，且 hint 给出两条修复路径（与 TOOLS.md 的语义检索一节一致）。
    """
    foreign = _foreign_model(con)
    if foreign:
        raise VectorError(
            f"索引由 {foreign} 构建，与当前模型 {MODEL_ID} 不一致：请改用 rebuild=True 重建",
            hint="运行 vector-build --rebuild 或 build_vector_index(rebuild=True)")


def _ensure_meta(con: sqlite3.Connection) -> None:
    con.execute("INSERT OR IGNORE INTO vector_meta(model_id, dim, built_at, embedded, skipped) "
                "VALUES (?,?,?,0,0)", (MODEL_ID, DIM, int(time.time())))
    try:
        con.commit()
    except (sqlite3.Error, OSError) as exc:
        raise store.index_unavailable(exc) from exc


def _write_meta(con: sqlite3.Connection, *, embedded: int, skipped: int) -> None:
    con.execute("UPDATE vector_meta SET embedded=?, skipped=?, built_at=? WHERE model_id=?",
                (embedded, skipped, int(time.time()), MODEL_ID))
    try:
        con.commit()
    except (sqlite3.Error, OSError) as exc:
        raise store.index_unavailable(exc) from exc


def _vector_watermark(con: sqlite3.Connection, account: str) -> int:
    row = con.execute("SELECT last_rowid FROM vector_watermark WHERE model_id=? AND account=?",
                      (MODEL_ID, account)).fetchone()
    return row[0] if row else 0


def _set_vector_watermark(con: sqlite3.Connection, account: str, rowid: int) -> None:
    # 写入值封顶在**该账号**的 `max(messages.id)`：扫描期间 `purge --chat` 删掉了最高的那几行
    # 时，扫到的 last_id 会高过库里现存的最大 id，而 messages.id 不是 AUTOINCREMENT——新消息
    # 复用这段 id、全部落在水位线之下，从此静默不被嵌入。必须按账号而不是全局：全局 max
    # 可能是别的账号的行，那个账号之后被销毁时 `store.delete_chat` 只回压它自己的水位线，
    # 本账号就停在一段会被复用的 id 上。扫描谓词按账号过滤，封顶到本账号 max 不会重嵌任何行。
    con.execute(
        """INSERT INTO vector_watermark(model_id, account, last_rowid, updated_at)
           VALUES (?,?, min(?, (SELECT COALESCE(max(id), 0) FROM messages WHERE account=?)), ?)
           ON CONFLICT(model_id, account) DO UPDATE SET
             last_rowid = max(last_rowid, excluded.last_rowid),
             updated_at = excluded.updated_at""",
        (MODEL_ID, account, rowid, account, int(time.time())))


# **一页一条完整查询**（keyset 分页），不是一个贯穿整轮的游标：活跃的读语句会把连接钉在
# 它开始时的快照上，此后别的连接（导出 / sync）只要提交过一次，本连接的写事务就拿不到锁
# （SQLITE_BUSY_SNAPSHOT，报 `database is locked`，且不等 busy timeout）——写入时对
# messages 的存活复查也会读到那个旧快照。`NOT INDEXED` 让它走 rowid 区间扫描、按 id 序
# 取满 LIMIT 即停；不加时规划器选 idx_msg_ts 再整段临时排序，每页都要 O(账号行数)。
# 引用原文（`doc_text` 的一部分）随行带出：LEFT JOIN 走 `msg_aux_text.msg_key` 的唯一索引，
# `NOT INDEXED` 只约束 messages 那一侧（仍按 rowid 区间扫）。
_QUOTE_JOIN = (" LEFT JOIN msg_aux_text q ON q.msg_key = m.msg_key AND q.kind = 'quote'")
_SELECT_PAGE = (
    "SELECT " + messages.column_list(
        "id", "msg_key", "account", "chat_md5", "chat_id", "ts", "local_id", "msg_type",
        "sender_id", "sender_name", "is_self", "content", "media_hint", prefix="m.")
    + ", q.text AS quote_text FROM messages m NOT INDEXED" + _QUOTE_JOIN
    + " WHERE m.account = ? AND m.id > ? ORDER BY m.id LIMIT ?")

_INSERT_VEC = ("INSERT INTO vec_messages(msg_rowid, embedding, acct_chat, account, ts, preview) "
               "VALUES (?,?,?,?,?,?)")


def _alive_ids(con: sqlite3.Connection, pairs: list[tuple[int, str]]) -> set[int]:
    """`pairs` 里 (id, msg_key) **仍在 messages 里**的那些 id。分块查，避开变量数上限。"""
    alive: set[int] = set()
    want = dict(pairs)
    ids = list(want)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        alive.update(r[0] for r in con.execute(
            f"SELECT id, msg_key FROM messages WHERE id IN ({','.join('?' * len(chunk))})",
            chunk) if want.get(r[0]) == r[1])
    return alive


def _build_account(con: sqlite3.Connection, acct: str, embedder: FastEmbedEmbedder,
                   progress: Callable[[int], None] | None, *,
                   batch: int, commit_rows: int,
                   scanned_texts: dict[str, str | None] | None = None) -> tuple[int, int]:
    """单账号增量嵌入。返回 (embedded, skipped)。

    **嵌入在任何事务之外**：每批向量先攒在内存里（`commit_rows` 行约 10 MB），攒够了再开
    一个短写事务——复查存活、写向量、推水位线、提交，四步同一事务（崩溃后不会重复嵌入）。
    此前事务从第一次 INSERT 开到 `commit_rows` 行之后才提交，中间约 20 批 CPU 推理（按
    「68 万行 2.5–3 小时」折算每段约 70s）全程持写锁，并发的导出 / sync 等满 5s 就报
    `database is locked`。
    batch 同时是分页步长与单次嵌入的行数上限（默认取模块常量，由 build_index 注入）。
    `scanned_texts`：已含的键（重嵌队列快照）被嵌入时，把嵌入用的 `doc_text` 填进去。
    """
    last_id = _vector_watermark(con, acct)
    # 续跑（水位线 > 0）时，每个会话本轮第一条的上文在水位线之下、不在内存里：回查一次，
    # 否则增量嵌入的那一条永远不带前缀，与全量重建的向量不一致。首次构建不查（之前没有东西）。
    resumed = last_id > 0
    wm0 = last_id
    prev_by_chat: dict[str, str | None] = {}
    # 乱序入库（较早的消息后入库、id 更大）：按 id 推进的 `prev_by_chat` 会给它错的上文，而它在时间上
    # 的后继早已按旧上文嵌过。每会话记本轮已见（续跑时含水位线以下）的最大 (ts, local_id)，新行落在
    # 它之前就是乱序——只是一次元组比较；水位线以下的最大值每会话只回查一次。
    top_by_chat: dict[str, tuple[int, int]] = {}
    late_succ: list[str] = []          # 乱序行在时间上的后继（已嵌过的）：write 时以 prefix 投进重嵌队列
    buf_texts: list[str] = []
    buf_rows: list[tuple] = []
    pending: list[tuple] = []          # (msg_rowid, blob, acct_chat, ts, preview, msg_key)
    scanned: list[tuple[int, str]] = []   # 上次 write 之后扫过的**全部**行（含跳过的）：(id, msg_key)
    embedded = skipped = 0

    def flush() -> None:
        if not buf_rows:
            return
        # 长度排序后成批嵌入，压掉混合长度批次的 padding 浪费（spec §7；
        # 实测混长吞吐仅为等长的 1/5）。结果向量按原扫描顺序配对回去——
        # 单事务内行序无影响。
        order = sorted(range(len(buf_texts)), key=lambda i: len(buf_texts[i]))
        vecs = embedder.embed([buf_texts[i] for i in order])
        # EA-123：**维度自检**并在这里——嵌入模型与 `store.VECTOR_DIM`（DDL 用它建 vec0 表）
        # 是两个必须同步的常量，此前没有任何校验：换模型时失败面是循环中途的裸
        # `sqlite3.OperationalError`（vec0 表 512 维、插 768 维的行），且已经嵌了几批。
        # 放在 flush（所有路径的必经点、且在本批落盘**之前**）⇒ 第一批落盘前就抛
        # 项目异常。条目原本建议「起手单嵌一条常量串」——**不采纳**：那会给每个 batch 多出
        # 一次嵌入调用，污染所有按调用计数/顺序的假 embedder（实测 5 条既有用例同时红）。
        if vecs and len(vecs[0]) != store.VECTOR_DIM:
            raise VectorError(
                f"嵌入模型维度 {len(vecs[0])} 与索引库的 {store.VECTOR_DIM} 不一致："
                "换模型后必须重建索引",
                hint="换回建索引时的模型，或用 rebuild=True 重建（DDL 会按新维度建表）",
            )
        if len(vecs) != len(order):
            # EA-059：`zip(order, vecs)` 会**静默截断**——少返的向量对应的行不进索引，而
            # 账目照记（账目漂移 + 那些消息永远搜不到）。真实 fastembed 恒等长，这条防的是
            # 嵌入层被换/出错的形态。抛出即整轮终止（水位线停在上一次 commit 处，重跑可续）。
            # 文案（复审 F3）：**重跑**才是对的修法——抛在这里时水位线还没推进，不带 rebuild
            # 重跑会从上次提交处续跑；rebuild 会把已经嵌好的部分全部作废（2.5–3 小时）。
            raise VectorError(
                f"嵌入返回的向量数不足（{len(vecs)} != {len(order)}）：索引不完整。"
                "重跑一次即可从上次提交处续跑（不带 rebuild）；反复出现再用 rebuild 重建")
        # serialize_float32 注解成 List，实际只做 `pack(*v)`：numpy 数组照收
        pending.extend((buf_rows[i][0], _sqlite_vec().serialize_float32(v),  # pyright: ignore[reportArgumentType]
                        *buf_rows[i][1:]) for i, v in zip(order, vecs))
        buf_texts.clear()
        buf_rows.clear()

    def write(upto: int) -> None:
        nonlocal embedded
        con.execute("BEGIN IMMEDIATE")
        # **写入时复查消息还在**（同一个写事务）：本函数不登记任务，`purge --chat` 的闸门
        # 看不见它——嵌入期间被销毁的会话，其向量（preview 列是真正文）否则会被写回来。
        # 按 (id, msg_key) 对：messages.id 不是 AUTOINCREMENT，被删的 id 会被新消息复用。
        # 一次查完本段扫过的全部行（pending ⊆ scanned，同一对 (id, msg_key)）
        seen_alive = _alive_ids(con, scanned)
        alive = {r[0] for r in pending if r[0] in seen_alive}
        con.executemany(_INSERT_VEC, [(r[0], r[1], r[2], acct, r[3], r[4])
                                      for r in pending if r[0] in alive])
        if alive:
            store.bump_vector_state(con, acct)      # 同一事务：已有的 ANN 随之过期
        # 扫过之后被删、id 又被新消息**复用**的行：水位线马上要推过这些 id，前向扫描再也看不见
        # 那条新消息（典型：嵌入期间 `purge --chat` 删掉了最高的 id，随后的导出复用了它们——
        # 封顶只看 max(id)，而复用之后 max(id) 又回来了）。投进重嵌队列，由 `apply_dirty` 按
        # 当前内容嵌（先删后插，不撞主键）。
        dead = [i for i, _ in scanned if i not in seen_alive]
        for i in range(0, len(dead), 500):
            chunk = dead[i:i + 500]
            for (key,) in con.execute(
                    f"SELECT msg_key FROM messages WHERE id IN ({','.join('?' * len(chunk))})",
                    chunk).fetchall():
                store.enqueue_reembed(con, key, reason="reused")
        scanned.clear()
        for key in late_succ:
            store.enqueue_reembed(con, key, reason="prefix")
        late_succ.clear()
        _set_vector_watermark(con, acct, upto)
        # 总行数与向量同一笔提交：`vector_meta.embedded` 此前只在整轮结束时写，首次构建中途
        # 被打断就一直是 0——`sync` 据此判「没建过索引」、从此跳过向量阶段，`doctor` 也只报「未建」，
        # 而那几小时已经嵌好的向量与水位线都在库里。
        con.execute("UPDATE vector_meta SET embedded = embedded + ? WHERE model_id = ?",
                    (len(alive), MODEL_ID))
        try:
            con.commit()
        except (sqlite3.Error, OSError) as exc:
            raise store.index_unavailable(exc) from exc
        embedded += len(alive)
        pending.clear()
        if progress:
            progress(embedded)

    while True:
        page = con.execute(_SELECT_PAGE, (acct, last_id, batch)).fetchall()
        if not page:
            break
        for row in page:
            last_id = row["id"]
            scanned.append((row["id"], row["msg_key"]))
            chat_key = messages.acct_chat(row["account"], row["chat_md5"])
            if should_embed(row):
                pos = (row["ts"], row["local_id"])
                top = top_by_chat.get(chat_key)
                if top is None and resumed:
                    top = _last_pos_upto(con, row, wm0)
                if top is not None and pos < top:
                    # 乱序行：上文按时间回查（与 `apply_dirty` 同口径），不动 `prev_by_chat`（它是
                    # 按时间排在最后那条的正文，留给后面的顺序行）；后继若已嵌过（id 更小）就投递
                    # 重嵌——id 更大的后继本轮稍后才扫到，那时库里已有本行，上文自然是对的。
                    top_by_chat[chat_key] = top
                    prev = _prev_text(con, row)
                    nxt = _next_embed_row(con, row)
                    if nxt is not None and nxt["id"] < row["id"]:
                        late_succ.append(nxt["msg_key"])
                else:
                    top_by_chat[chat_key] = pos
                    if resumed and chat_key not in prev_by_chat:
                        prev_by_chat[chat_key] = _prev_text(con, row)
                    prev = prev_by_chat.get(chat_key)
                    # 只有「有意义的消息」才作为后一条的上文：否则媒体占位（[image] 之类）
                    # 会污染前缀，让所有短消息都带上「上文: [image]…」的噪声
                    prev_by_chat[chat_key] = display_text(row)
                buf_texts.append(doc_text(row, prev))
                if scanned_texts is not None and row["msg_key"] in scanned_texts:
                    scanned_texts[row["msg_key"]] = buf_texts[-1]
                buf_rows.append((row["id"], chat_key, row["ts"], (prev or "")[:80],
                                 row["msg_key"]))
                if len(buf_rows) >= batch:
                    flush()
                    if len(pending) >= commit_rows:
                        write(last_id)       # 此刻 ≤ last_id 的行不是在 pending 里就是已跳过
            else:
                skipped += 1
    flush()
    write(last_id)
    return embedded, skipped


def build_index(accounts: Sequence[str] | None = None, rebuild: bool = False,
                embedder: FastEmbedEmbedder | None = None,
                progress: Callable[[int], None] | None = None, *,
                batch: int = BATCH, commit_rows: int = COMMIT_ROWS) -> dict:
    """全量/增量构建向量索引。返回**本轮**进度 {"embedded_this_run": n, "skipped_this_run": n}。

    返回键刻意带 `_this_run` 后缀：`vector_meta.embedded` 是索引内当前总行数（累计），
    而这里的计数只描述本次调用（跨账号累加）；两者语义不同，键名必须能区分。

    accounts=None 表示索引库中出现过的全部账号（水位线按账号分别记录）；显式传入
    列表则只索引列表内的账号（[] = 不索引任何账号，而非「全部」）。

    batch / commit_rows 默认取模块常量，仅供测试经接口注入（生产调用不传）。

    `rebuild=True` 会清空索引**并重置本模型的水位线**（EA-043：重置是显式的一步，
    不靠 `VECTOR_DROP` 顺手做）——中断后重跑同一条 rebuild 命令要从头；续跑走不带 rebuild 的那条。
    显式给了 `accounts` 时只清**这些账号**的向量、水位线与重嵌队列，别的账号的索引原样保留；
    这些账号已覆盖向量侧出现过的全部账号时与不带 `accounts` 的 rebuild 相同（整表重建）。

    同一数据目录上**同一时刻只许一条构建**（`_build_lock`，跨进程）：已有一条在跑就立刻抛
    `VectorBusy`（`VectorError` 的子类），不等待。
    """
    embedder = embedder or default_embedder()
    if isinstance(embedder, FastEmbedEmbedder) and not semantic_installed():
        # 先于 rebuild 的清表：没装组件时 `--rebuild` 会先把现有索引删光、再在第一次嵌入时失败
        raise VectorError(SEMANTIC_MISSING, hint=SEMANTIC_HINT)
    with _build_lock():
        return _build_index_locked(accounts, rebuild, embedder, progress,
                                   batch=batch, commit_rows=commit_rows)


def lock_file() -> pathlib.Path:
    """向量构建的跨进程互斥锁文件。**调用时求值**（测试会重定向 HOME_DIR）。"""
    return paths.HOME_DIR / "vector_build.lock"


@contextlib.contextmanager
def _build_lock() -> Iterator[None]:
    """向量构建互斥：MCP `build_vector_index`（任务 kind `vector`，不同目标可并发）、CLI
    `vector-build`（`cli_vector`）与 sync 的向量阶段（`sync`）在任务注册表里互不检查，三条入口
    都经 `build_index`，所以闸门在这里。

    不互斥的后果（实测路径）：两条增量读同一水位线、嵌同一批行，后提交方撞 `vec_messages` 主键；
    增量与 rebuild 并发时，rebuild 清表后增量把水位线推高（`_set_vector_watermark` 取 max），
    rebuild 撞键回滚——低段行永久缺向量，重跑也补不上。

    `flock` 打在独立锁文件上（同 `tasks._file_lock` 的理由），非阻塞：构建一跑几小时，排队等
    不如当场说清楚。flock 按打开的文件描述归属，同一进程里的两个线程也互斥。
    """
    paths.ensure_home_dirs()             # 闸门先于 mkdir（同 `_ensure` 对模型目录的做法）
    lock = lock_file()
    try:
        f = open(lock, "a")
    except OSError as exc:
        raise VectorError(f"向量构建锁不可用：{lock}",
                          hint=f"{exc}；请检查 AGENT_WECHAT_HOME 指向的位置是否可写") from exc
    with f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:           # BlockingIOError：别人持锁
            raise errors.VectorBusy(
                "向量索引正被另一条构建写入，本次未执行",
                hint="另一个向量构建正在进行（MCP build_vector_index / CLI vector-build / sync 的"
                     "向量阶段）：等它结束后再跑（不带 rebuild 会从水位线续跑）") from exc
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _drop_all(con: sqlite3.Connection) -> None:
    """整表重建的清理：DROP 向量表、清全部水位线 / 重嵌队列 / 失败账本 / vector 版本行，一笔事务。"""
    # EA-043：进度指针由这里**显式**重置（`VECTOR_DROP` 不再顺手删它，见那里的注释）；
    # 只重置**本模型**的（水位线按 `(model_id, account)` 查，别的模型的留着无害）。
    # 复审 F2：清表与重置进度**必须同一笔事务**——否则「数据表已空、指针还停在旧
    # 进度」这一态可被 SIGKILL 命中并持久化，用户按新文档「不带 rebuild 重跑」会得到
    # 永远 0 进展的空索引。**实测**（本机 sqlite3）：`executescript` 逐条提交、
    # **不原子**（脚本中段出错时前面的 DROP 已落库；「放进同一个脚本」并不能解决），
    # 只有显式 `BEGIN; … COMMIT;` 才是一笔。`MODEL_ID` 是模块常量
    # （`fastembed:<模型>:<维度>`，无引号）⇒ 拼进脚本无注入面。
    try:
        con.executescript(
            "BEGIN;\n"
            + store.VECTOR_DROP
            + f"\nDELETE FROM vector_watermark WHERE model_id='{MODEL_ID}';\n"
            # 整表重建删除了整张 vec_messages，同步清掉可能遗留的其他旧模型水位线行
            + "\nDELETE FROM vector_watermark;\n"
            # 整表重建 = 回到未初始化态：版本行必须一起清掉，否则下一次
            # `apply` 会认为 vector scope 已就绪、将来的迁移被跳过。
            + f"\nDELETE FROM {migrations.VERSION_TABLE}"
              f" WHERE scope='{migrations.SCOPE_VECTOR}';\n"
            # 整表重建 = 所有消息都按当前内容重嵌一遍；旧队列与失败账本
            # 随之作废（留着只会让下一轮重复嵌入）。
            + "\nDELETE FROM pending_reembed;"
              "\nDELETE FROM reembed_failures;\n"
            # 向量全没了：各账号的 token 一并作废，已有的 ANN 文件全部过期（重建末尾会重新生成）
            + "\nDELETE FROM vector_state;\n"
            + "COMMIT;")
        con.executescript(store.VECTOR_SCHEMA)
        migrations.apply(con, scope=migrations.SCOPE_VECTOR, migrations=())
        con.commit()
    except (sqlite3.Error, OSError) as exc:
        # 重建段是 DROP + 建表 + 提交三连：任一失败都必须以项目异常浮出，
        # 否则 CLI 直接 traceback（A 矩阵在 393/398/399 三处都实测到裸异常）。
        raise VectorError(
            f"重建向量索引失败：{redact(str(exc))}",
            hint="确认数据目录可写、磁盘有空间，且没有别的向量构建在跑"
        ) from exc


def _accounts_in_vector_state(con: sqlite3.Connection) -> set[str]:
    """向量侧（向量行、水位线、重嵌队列、失败账本）出现过的全部账号。

    「按账号重建是否其实覆盖了全部账号」的判据：四处都要看——只看 `vec_messages` 会漏掉只有
    水位线（消息全不可嵌入）或只有队列行的账号，整表 DROP 会把它们一起清掉。
    """
    found = {r[0] for r in con.execute("SELECT DISTINCT account FROM vec_messages")}
    found.update(r[0] for r in con.execute("SELECT DISTINCT account FROM vector_watermark"))
    for table in ("pending_reembed", "reembed_failures"):
        found.update(r[0] for r in con.execute(
            f"SELECT DISTINCT substr(msg_key, 1, instr(msg_key, '|') - 1) FROM {table}"))
    return found


def _reset_accounts(con: sqlite3.Connection, accounts: Sequence[str]) -> None:
    """按账号重建的清理：只删这些账号的向量（`vec_messages.account` 元数据列）、本模型水位线与
    重嵌队列/失败账本，一笔事务。此前一律整库 DROP，之后只重嵌指定账号——别的账号的语义检索
    静默返回 0 条。

    索引里有别的模型的 meta 行时拒绝：换模型只能整库重建（维度可能都不同），按账号清会让
    别的账号留着旧模型的向量。

    目标账号已覆盖向量侧出现过的**全部**账号时改走整表重建（`_drop_all`）：按账号 DELETE
    在一个写事务里逐行删，大账号要持写锁 6–12 分钟，而结果与 DROP 相同。

    同一事务里重算 `vector_meta`：`embedded` 按表里剩下的行数（同 `store.delete_chat`），否则
    重建中途失败后 meta 仍是旧数，语义检索返回 total 0 而不是「索引为空」；`skipped` 是自上次
    整表重建以来的累计，扣掉这些账号此前被跳过的行（水位线以下的消息数 − 现有向量数），
    否则重嵌时会再计一遍。
    """
    foreign = _foreign_model(con)
    if foreign:
        raise VectorError(
            f"索引由 {foreign} 构建，与当前模型 {MODEL_ID} 不一致：换模型只能整库重建",
            hint="不指定账号重跑：vector-build --rebuild 或 build_vector_index(rebuild=True)")
    try:
        if _accounts_in_vector_state(con) <= set(accounts):
            _drop_all(con)
            return
        con.execute("BEGIN IMMEDIATE")
        was_skipped = 0
        for acct in accounts:
            p = f"{acct}|"
            seen = con.execute("SELECT count(*) FROM messages WHERE account=? AND id<=?",
                               (acct, _vector_watermark(con, acct))).fetchone()[0]
            was_skipped += max(0, seen - con.execute(
                "SELECT count(*) FROM vec_messages WHERE account=?", (acct,)).fetchone()[0])
            con.execute("DELETE FROM vec_messages WHERE account=?", (acct,))
            store.bump_vector_state(con, acct)
            con.execute("DELETE FROM vector_watermark WHERE model_id=? AND account=?",
                        (MODEL_ID, acct))
            con.execute("DELETE FROM pending_reembed WHERE substr(msg_key, 1, ?) = ?", (len(p), p))
            con.execute("DELETE FROM reembed_failures WHERE substr(msg_key, 1, ?) = ?",
                        (len(p), p))
        con.execute("UPDATE vector_meta SET embedded=(SELECT count(*) FROM vec_messages),"
                    " skipped=max(0, skipped - ?) WHERE model_id=?", (was_skipped, MODEL_ID))
        con.commit()
    except (sqlite3.Error, OSError) as exc:
        if con.in_transaction:
            con.rollback()
        raise VectorError(
            f"重建向量索引失败：{redact(str(exc))}",
            hint="确认数据目录可写、磁盘有空间，且没有别的向量构建在跑") from exc


def _build_index_locked(accounts: Sequence[str] | None, rebuild: bool,
                        embedder: FastEmbedEmbedder,
                        progress: Callable[[int], None] | None, *,
                        batch: int, commit_rows: int) -> dict:
    """`build_index` 的本体（已持构建锁）。"""
    con = connect()
    try:
        if rebuild and accounts is not None:
            _reset_accounts(con, accounts)
        elif rebuild:
            _drop_all(con)
        # 换模型必须重建。不重建的两种真实失败形态（实测）：
        #   1) 模型常量变了 → 新模型的水位线从 0 起 → 重嵌 → 撞 vec_messages 主键（裸 OperationalError）
        #   2) 只改了 meta 行 → 水位线仍在 → 静默返回 {"embedded_this_run": 0}，索引停摆
        # 二者都不是「静默混用向量」，但都必须由用户显式 rebuild 才能继续。
        _ensure_model_ok(con)
        _ensure_meta(con)
        targets = (list(accounts) if accounts is not None else
                   [r[0] for r in con.execute("SELECT DISTINCT account FROM messages")])
        # 前向扫描之前的水位线：drain 用它判断「这一轮刚被前向嵌过」，避免重复嵌入。
        wm_before = {acct: _vector_watermark(con, acct) for acct in targets}
        # 同一时刻的队列快照：前向扫描把这些行**实际嵌入的 `doc_text`** 记下来（见 apply_dirty 的
        # `scanned_texts`），drain 据此判「本轮已按当前正文嵌过」。此前比的是 `changed_at`——它只到秒，
        # 扫描期间同一秒内的第二次改写 `changed_at` 不变，被误判成已嵌过，向量停在旧正文上。
        # 只记快照里的键（内存有界）；扫描开始之后才进队列的行不记，照常重嵌。
        scanned_texts: dict[str, str | None] = dict.fromkeys(
            k for (k,) in con.execute("SELECT msg_key FROM pending_reembed"))
        embedded = skipped = 0
        for acct in targets:
            # 进度带偏移：_build_account 的计数是每账号局部的（各自从 0 起），直接
            # 透传会让多账号构建时 rows 在切换账号处从大跳回小。TOOLS.md 把 rows 定
            # 为「本轮已嵌入行数」，所以补上前序账号的累计，保证本轮内单调递增。
            base = embedded
            e, s = _build_account(con, acct, embedder,
                                  (lambda n: progress(base + n)) if progress else None,
                                  batch=batch, commit_rows=commit_rows,
                                  scanned_texts=scanned_texts)
            embedded += e
            skipped += s
        # 消费 Phase 02 投递的脏队列：历史改写只重嵌**改动的那几条**（外加后继一条
        # 因前缀依赖而过时的）。有界：一轮最多 4 批，剩下的留给下一次构建。
        if targets:
            for _ in range(4):
                dirty = apply_dirty(con, accounts=targets, embedder=embedder,
                                    covered_above=wm_before, scanned_texts=scanned_texts)
                embedded += dirty["embedded"]
                if dirty["embedded"] == 0 and dirty["dropped"] == 0 \
                        and dirty["deferred"] == 0:
                    break          # 队列已空（或只剩失败，留给下一轮/诊断）
        meta = _meta(con)       # 恒非空（开头 `_ensure_meta` 写过）；None 分支只为类型收窄
        prev_skipped = meta["skipped"] if meta is not None else 0
        total = con.execute("SELECT count(*) FROM vec_messages").fetchone()[0]
        _write_meta(con, embedded=total, skipped=prev_skipped + skipped)
        _refresh_ann(con, targets, total)
        return {"embedded_this_run": embedded, "skipped_this_run": skipped}
    except sqlite3.Error as exc:
        # 增量段（建 meta、逐批写向量、推水位线）的裸 sqlite3 异常此前直接逃出 core：
        # 两条构建并发时后者拿到的是英文 `database is locked`，而 `sync._sync_vector`
        # 只接项目异常——整次同步被记成 failed 而不是 vector_unavailable。
        raise VectorError(
            f"向量索引写入失败：{redact(str(exc))}",
            hint="多半是另一条向量构建或同步正持有写锁——等它结束后重跑（不带 rebuild 会从"
                 "水位线续跑）；若没有别的任务在跑，确认数据目录可写、磁盘有空间") from exc
    finally:
        con.close()


# ---------- 脏队列消费（Phase 03） ----------

def _commit(con: sqlite3.Connection) -> None:
    """apply_dirty 的唯一提交出口：提交失败也要翻成项目异常（与 store 的出口同口径）。"""
    try:
        con.commit()
    except (sqlite3.Error, OSError) as exc:
        if con.in_transaction:
            con.rollback()
        raise store.index_unavailable(exc) from exc


def _is_excluded(con: sqlite3.Connection, msg_key: str) -> bool:
    """该消息是否已被 `purge --chat` 立碑（实现收口在 `exclusions.is_excluded`）。"""
    return exclusions.is_excluded(con, msg_key)


def _delete_vec(con: sqlite3.Connection, row: Mapping) -> None:
    """删一行向量；真删到了才换该账号的 token（没向量的行被作废不该让 ANN 过期）。"""
    if con.execute("DELETE FROM vec_messages WHERE msg_rowid=?", (row["id"],)).rowcount:
        store.bump_vector_state(con, row["account"])


def _write_vec(con: sqlite3.Connection, row: Mapping, vec: Sequence[float], *,
               preview: str) -> None:
    """单行向量写入：先删后插（vec0 的 UPDATE 语义不在我们依赖的契约里）。

    `preview` 与全量构建一致——存的是**上文前缀**（`_build_account` 的 `(prev or "")[:80]`），
    不是正文。两处不一致会让调试列给出两种含义。
    """
    _delete_vec(con, row)
    con.execute(_INSERT_VEC, (
        row["id"], _sqlite_vec().serialize_float32(list(vec)),
        messages.acct_chat(row["account"], row["chat_md5"]),
        row["account"], row["ts"], preview[:80]))
    store.bump_vector_state(con, row["account"])


def _prev_text(con: sqlite3.Connection, row: Mapping) -> str | None:
    """当前数据里，该消息之前最近一条**可嵌入**消息的正文（`doc_text` 的上文来源）。

    全量构建在内存里累积 prev；队列消费只有零散几条，必须回查。**不设条数上限**：此前只回扫
    500 条，一个会话里连着几百张图片/系统消息之后的第一条文本就拿不到上文——前缀因此与全量
    构建不一致。类型在 SQL 里先筛（`EMBED_TYPES`），游标逐行取，代价只落在真正很长的不可嵌入
    段上；`should_embed` 仍在这里判（过短正文、无标题的 appmsg 是内容条件，SQL 判不了）。
    """
    # 按 chat_id 查走 `idx_msg_chat_ts`（chat_md5 上没有索引，按它查是整账号扫描——前向扫描续跑时
    # 每个会话都要查一次）。同一会话的退化名 `md5:` 与真名并存时只看本行那一种：取不到就是没前缀。
    cand = con.execute(
        "SELECT msg_type, content, ts, local_id FROM messages "
        "WHERE account=? AND chat_id=? AND (ts < ? OR (ts = ? AND local_id < ?)) "
        f"AND msg_type IN ({','.join('?' * len(EMBED_TYPES))}) "
        "ORDER BY ts DESC, local_id DESC",
        (row["account"], row["chat_id"], row["ts"], row["ts"], row["local_id"], *EMBED_TYPES))
    for r in cand:                       # 逐行取：通常第一行就是答案，不必整段 fetchall
        if should_embed(r):
            return display_text(r)
    return None


def _last_pos_upto(con: sqlite3.Connection, row: Mapping,
                   upto: int) -> tuple[int, int] | None:
    """同一会话里 `id <= upto`（已被前向扫描过）的消息中，时间上最晚那条的 (ts, local_id)。

    不论是否可嵌入：只用来判「新行是否落在已嵌过的消息之前」，宁可多判（多一次回查）不漏判。
    按 chat_id 查走 `idx_msg_chat_ts`，与 `_prev_text` 同口径。
    """
    r = con.execute(
        "SELECT ts, local_id FROM messages WHERE account=? AND chat_id=? AND id<=? "
        "ORDER BY ts DESC, local_id DESC LIMIT 1",
        (row["account"], row["chat_id"], upto)).fetchone()
    return (r[0], r[1]) if r else None


def _next_embed_key(con: sqlite3.Connection, row: sqlite3.Row | Mapping) -> str | None:
    """同一会话里**紧随其后**的第一条可嵌入消息。

    它的 `doc_text` 前缀来自这一条——所以本条被改写时，下一条的向量也过时了。
    级联只在消费时做一次（由下一条自己的队列行继续推进），不做递归。
    """
    nxt = _next_embed_row(con, row)
    return nxt["msg_key"] if nxt is not None else None


def _next_embed_row(con: sqlite3.Connection,
                    row: sqlite3.Row | Mapping) -> sqlite3.Row | None:
    """`_next_embed_key` 的行版本（带 `id`：前向扫描要据此判后继是否已嵌过）。"""
    # 按 chat_id 查走 `idx_msg_chat_ts`，与 `_prev_text` 同口径（退化名 `md5:` 与真名并存时只看本行
    # 那一种）：按 chat_md5 查是整账号扫描 + 临时排序，而本函数在写事务里调用，一轮几十次就长时间持锁。
    # 不设条数上限、类型先在 SQL 里筛，理由同 `_prev_text`（漏判后继 = 它的旧前缀向量永不重嵌）。
    cand = con.execute(
        "SELECT id, msg_key, msg_type, content, ts, local_id FROM messages "
        "WHERE account=? AND chat_id=? AND (ts > ? OR (ts = ? AND local_id > ?)) "
        f"AND msg_type IN ({','.join('?' * len(EMBED_TYPES))}) "
        "ORDER BY ts, local_id",
        (row["account"], row["chat_id"], row["ts"], row["ts"], row["local_id"], *EMBED_TYPES))
    for r in cand:                       # 逐行取（同 `_prev_text`）：通常第一行就是答案
        if should_embed(r):
            return r
    return None


def _doc_changed(con: sqlite3.Connection, key: str,
                 embedded_text: str) -> tuple[bool, sqlite3.Row | None]:
    """这条消息**现在**的 `doc_text` 是否已不是刚嵌入的那份（或已不再可嵌入）；连同重读的行返回。

    正文、发送者、时间、上一条的上文前缀任何一项变了都算——`doc_text` 就是向量的全部输入。
    必须在写事务（`BEGIN IMMEDIATE`）里调用，这样读到的就是写之前最后一刻的状态。
    重读的行交给调用方查后继：嵌入窗口内并发导出可能把会话名从 `md5:<hex>` 修成真名
    （不进 `doc_text`，也不进队列），按嵌入前读的旧 `chat_id` 查不到后继。
    """
    cur = con.execute(_DIRTY_ROW_SQL, (key,)).fetchone()
    return (cur is None or not should_embed(cur)
            or doc_text(cur, _prev_text(con, cur)) != embedded_text), cur


def _queued(con: sqlite3.Connection, key: str) -> tuple[int | None, str | None]:
    """队列行的 `(changed_at, reason)`；不在队列里时两者都是 None。"""
    row = con.execute("SELECT changed_at, reason FROM pending_reembed WHERE msg_key=?",
                      (key,)).fetchone()
    return (row[0], row[1]) if row else (None, None)


# 只因**上一条**变了而进队列（`prefix`）的行，自己的正文没变——后继的上文前缀（`doc_text` 只取
# 上一条的正文）不受影响，不再级联。此前一律级联：改一条就把整段会话之后的每一条都重嵌一遍
# （每轮 4 批地推进，队列长期挂着一条）。其余原因照旧级联（保守：触发器的 ON CONFLICT 会用后来
# 的原因覆盖先前的，`sender` 可能盖住了 `content`）。
# `quote`（第十轮）同理：变的是这条自己引用的原文，后继的上文前缀只取它的正文，不受影响。
_NO_CASCADE_REASONS = ("prefix", "quote")

# 重嵌要看的一行：消费时读一次，写之前（`_doc_changed`）在写锁下再读一次，两处同一份列清单
_DIRTY_ROW_SQL = ("SELECT m.id, m.msg_key, m.account, m.chat_md5, m.chat_id, m.ts, m.local_id,"
                  " m.msg_type, m.sender_id, m.sender_name, m.is_self, m.content, m.media_hint,"
                  " q.text AS quote_text FROM messages m" + _QUOTE_JOIN + " WHERE m.msg_key=?")


def _queued_keys(con: sqlite3.Connection, accounts: Sequence[str] | None,
                 limit: int) -> list[str]:
    if accounts is None:
        return store.queued_reembed(con, None, limit)
    keys: list[str] = []
    for acct in accounts:
        keys.extend(store.queued_reembed(con, acct, limit))
    return keys[:limit]


def apply_dirty(con: sqlite3.Connection, *, accounts: Sequence[str] | None = None,
                limit: int | None = None,
                embedder: FastEmbedEmbedder | None = None,
                covered_above: Mapping[str, int] | None = None,
                scanned_texts: Mapping[str, str | None] | None = None) -> dict:
    """消费最多 `limit` 条重嵌队列，返回 `{embedded, dropped, deferred, failed, changed}`。

    判定顺序（每一支都决定「这条队列行还要不要」）：

    1. **消息不在索引里** → 队列行作废（`dropped`）。没有 rowid 可删——purge 已按
       `acct_chat` 删过向量。
    2. **在排除清单里** → 删向量、作废队列行（`dropped`）。被销毁的数据**不会**复活。
    3. **`id` 高于向量水位线** → 还没被嵌入过，下一次前向扫描会按当前正文嵌入；
       只作废队列行（`deferred`），不重复嵌入。
    4. **不再可嵌入**（类型变成图片、正文过短）→ 删向量、作废（`dropped`）。
    5. 其余：按**当前**内容重算 `doc_text`（含回查的上文前缀），批量嵌入一次，
       逐条「先删后插」并在**同一事务**里完成队列行删除；同时把**后继消息**入队
       （它的前缀依赖这一条）。

    `covered_above`：调用方（`build_index`）在**前向扫描之前**记下的水位线。给了它时，
    `id` 高于该值的行算「本轮前向扫描已经按当前正文嵌过」——只作废队列行、不再嵌一次。
    不给则按当前水位线判（独立调用/测试的语义）。`scanned_texts`：同一时刻的队列快照
    `{msg_key: 前向扫描实际嵌入的 doc_text 或 None}`；给了它时，只有扫描嵌入的文本与**当前**
    `doc_text` 相同的行才算嵌过——扫描开始之后才进队列、或扫描读到之后又被改过（哪怕同一秒）
    的行照常重嵌。

    **嵌入期间又被改**（`changed`）：嵌入在锁外要几秒，写之前在写锁下按当前数据重算一遍
    `doc_text`，与嵌入时的快照不一致就**不写、不出队**——此前只按 (id, msg_key) 复查存活，
    旧正文的向量会被写入、新的重嵌请求（触发器更新了队列行）被一并出队吞掉，向量永远停在旧文本上。
    留在队列里，下一轮按当前内容重嵌。

    嵌入失败时：整批记失败账本、保留队列行、提交失败记录，然后抛 `VectorError`——
    下一次运行会重试同一批，直到收敛。**不静默吞掉**。
    """
    limit = DIRTY_BATCH if limit is None else limit
    embedder = embedder or default_embedder()
    stats = {"embedded": 0, "dropped": 0, "deferred": 0, "failed": 0, "changed": 0}
    todo: list[tuple[str, Mapping, str, str]] = []     # (key, row, text, preview)
    reasons: dict[str, str | None] = {}

    try:
        keys = _queued_keys(con, accounts, limit)
    except (sqlite3.Error, OSError) as exc:
        raise store.index_unavailable(exc) from exc

    try:
        for key in keys:
            row = con.execute(_DIRTY_ROW_SQL, (key,)).fetchone()
            if row is None or _is_excluded(con, key):
                if row is not None:
                    _delete_vec(con, row)
                store.dequeue_reembed(con, key)
                stats["dropped"] += 1
                continue
            # 「这一行的向量是否已经按当前正文写过」：
            # ① 高于**当前**水位线 = 还没嵌过，下一次前向扫描按当前正文嵌；
            # ② 高于**前向之前**的水位线 = 本轮前向扫描刚嵌过——但只有扫描嵌入的文本就是当前
            #    `doc_text` 时才算：扫描途中进队列（或又被改了一次）的行，扫描读到的可能是旧正文，此前
            #    在这里被一并作废，那个向量就永远停在旧正文上（并发导出 + 向量构建即可触发）。比文本
            #    而不比 `changed_at`：后者只到秒，同一秒内的第二次改写看不出来。
            cur_wm = _vector_watermark(con, row["account"])
            _, reasons[key] = _queued(con, key)
            fresh = (covered_above is not None and row["account"] in covered_above
                     and row["id"] > covered_above[row["account"]]
                     and (scanned_texts is None
                          or (scanned_texts.get(key) is not None and should_embed(row)
                              and scanned_texts[key] == doc_text(row, _prev_text(con, row)))))
            if row["id"] > cur_wm or fresh:
                store.dequeue_reembed(con, key)
                stats["deferred"] += 1
                continue
            if not should_embed(row):
                _delete_vec(con, row)
                store.dequeue_reembed(con, key)
                # 消息变为不可嵌入（如撤回）时同样级联通知后继消息重算上文前缀，避免后继 preview 残留被撤回原文
                if reasons.get(key) not in _NO_CASCADE_REASONS:
                    nxt = _next_embed_key(con, row)
                    if nxt:
                        store.enqueue_reembed(con, nxt, reason="prefix")
                stats["dropped"] += 1
                continue
            prev = _prev_text(con, row)
            todo.append((key, row, doc_text(row, prev), prev or ""))
    except (sqlite3.Error, OSError) as exc:
        if con.in_transaction:
            con.rollback()
        raise store.index_unavailable(exc) from exc

    if todo:
        # 嵌入（CPU 推理）在任何事务之外：上面的作废/延后是写，会隐式开着一个写事务——带着它去
        # 推理，并发的导出 / purge 就要等满 busy timeout（同 `_build_account` 的「嵌入在任何事务之外」）。
        if con.in_transaction:
            _commit(con)
        try:
            vecs = embedder.embed([t for _, _, t, _ in todo])
        except Exception as exc:                       # noqa: BLE001 — 出口统一翻译
            reason = redact(str(exc))[:300]
            for key, _, _, _ in todo:
                store.record_reembed_failure(con, key, reason)
            _commit(con)
            stats["failed"] = len(todo)
            raise VectorError(
                f"重嵌失败（{len(todo)} 条已记录，队列保留）：{reason}",
                hint="确认模型可加载后重跑；失败次数见 CLI `agent-wechat vector-status`"
            ) from exc
        if len(vecs) != len(todo):
            for key, _, _, _ in todo:
                store.record_reembed_failure(con, key, "嵌入返回的向量数不足")
            _commit(con)
            raise VectorError(
                f"嵌入返回的向量数不足（{len(vecs)} != {len(todo)}）：本批未写入",
                hint="重跑一次即可（队列行还在）；反复出现请检查 embedder")
        if vecs and len(vecs[0]) != store.VECTOR_DIM:
            raise VectorError(
                f"嵌入模型维度 {len(vecs[0])} 与索引库的 {store.VECTOR_DIM} 不一致："
                "换模型后必须重建索引",
                hint="用 rebuild=True 重建（DDL 会按新维度建表）")
        try:
            # **写之前在写锁下复查**（与 `_build_account.write()` 同一判据）：上面那些读不在任何
            # 锁里，嵌入又要几秒——`purge --chat` 在这段窗口里删完的话，不复查就把被删会话的
            # 向量（`preview` 列是正文）写回去，此后没有任何东西会清它。按 (id, msg_key) 对判：
            # 消息没了的 id 可能已被新消息复用，所以只作废队列行、不碰那个 id 的向量。
            con.execute("BEGIN IMMEDIATE")
            alive = _alive_ids(con, [(row["id"], key) for key, row, _, _ in todo])
            live: list[tuple[tuple[str, Mapping, str, str], Sequence[float], sqlite3.Row]] = []
            for item, v in zip(todo, vecs):
                key, row = item[0], item[1]
                if row["id"] not in alive or _is_excluded(con, key):
                    if row["id"] in alive:
                        _delete_vec(con, row)
                    store.dequeue_reembed(con, key)
                    stats["dropped"] += 1
                    continue
                changed, cur = _doc_changed(con, key, item[2])
                if changed or cur is None:
                    stats["changed"] += 1          # 队列行原样保留：下一轮重嵌
                else:
                    live.append((item, v, cur))
            for (key, row, _text, preview), v, cur in live:
                _write_vec(con, row, v, preview=preview)
                store.dequeue_reembed(con, key)
                nxt = (_next_embed_key(con, cur)       # 按写锁下重读的行查（见 `_doc_changed`）
                       if reasons.get(key) not in _NO_CASCADE_REASONS else None)
                if nxt:
                    # 原因与触发器写的那几种并列：`prefix` = 自己的正文没变、
                    # 是前一条变了导致上文前缀过时。
                    store.enqueue_reembed(con, nxt, reason="prefix")
            _commit(con)
        except (sqlite3.Error, OSError) as exc:
            if con.in_transaction:
                con.rollback()
            raise store.index_unavailable(exc) from exc
        except BaseException:
            # 非 sqlite 的意外（将来某处抛 RuntimeError…）同样不许留半截事务。
            if con.in_transaction:
                con.rollback()
            raise
        stats["embedded"] = len(live)
    else:
        # 只有作废/延后时也要提交（dequeue 是写）
        _commit(con)
    return stats


def freshness(con: sqlite3.Connection, account: str | None = None) -> dict:
    """索引新鲜度：模型、水位线、队列深度、失败次数。**只读**（不建表、不加载扩展）。"""
    out: dict = {"model": MODEL_ID, "embedded": 0, "skipped": 0,
                 "watermark": {}, **store.reembed_queue_stats(con, account)}
    if store.has_table(con, "vector_meta"):
        row = con.execute(
            "SELECT embedded, skipped FROM vector_meta WHERE model_id=?",
            (MODEL_ID,)).fetchone()
        if row:
            out["embedded"], out["skipped"] = int(row[0]), int(row[1])
    if store.has_table(con, "vector_watermark"):
        sql = "SELECT account, last_rowid FROM vector_watermark WHERE model_id=?"
        args: tuple = (MODEL_ID,)
        if account:
            sql += " AND account=?"
            args = (MODEL_ID, account)
        out["watermark"] = dict(con.execute(sql, args).fetchall())
    return out


# ---------- KNN 查询 ----------

_SELECT_MSGS = ("SELECT " + (
    messages.column_list("id", "msg_key", "chat_id", "shard", "local_id", "ts",
                         "msg_type", "sender_id", prefix="m.")
    + f", {store._SENDER_EXPR} AS sender_name, "
    + messages.column_list("is_self", "content", "media_hint", prefix="m.")
    + f", m.{messages.SOURCE_GONE_COLUMN}")
    + f" FROM messages m {store._SENDER_JOIN} WHERE m.id IN ({{ph}})")


def _check_max_distance(value: object) -> None:
    """`max_distance` 必须是 cosine 距离取值范围内的有限数；None = 不过滤。"""
    if value is None:
        return
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not 0 <= value <= MAX_DISTANCE):
        raise SearchInputError(
            f"max_distance 无效：{value!r}",
            hint=f"max_distance 是 cosine 距离的上限，取 0–{MAX_DISTANCE:g} 之间的有限数"
                 "（越小越严格，0 只留与查询完全同向的）；不传则不按距离过滤")


def _capped_hint() -> str:
    return (f"语义检索最多只看最相近的 {K_MAX} 条候选（sqlite-vec 的 k 硬上限），其中大部分被"
            "时间窗、已销毁消息或拒读会话等条件滤掉了，结果因此不足所要的条数；限定会话（contact）"
            "或收窄时间窗能让候选落在要找的范围里，找原话可改用关键词检索")


def _hits(con: sqlite3.Connection, rows: list[tuple[int, float]], *,
          after_ts: int | None, before_ts: int | None,
          max_distance: float | None) -> list[dict]:
    """候选 (msg_rowid, distance)（按距离升序）→ 命中：回表取正文，剔掉已立碑的、时间窗外的、
    距离超过 `max_distance` 的。顺序沿用候选的距离序。"""
    ids = [r[0] for r in rows]
    msgs: dict = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        msgs.update((m["id"], m) for m in con.execute(
            _SELECT_MSGS.format(ph=",".join("?" * len(chunk))), chunk))
    # 回表后剔掉已立碑的消息：purge 的删行事务未提交（或第二段失败）期间行还在、向量还在，
    # 不剔就会返回 `get_context` 已报「已销毁」的消息。按消息判（同 `search.not_tombstoned`），
    # 不按会话——purge 之后新到的消息照常可检索。被剔掉的空位由调用方加大 k 补取。
    tombstoned = exclusions.excluded_keys(con, [m["msg_key"] for m in msgs.values()])
    hits = []
    for rowid, distance in rows:
        m = msgs.get(rowid)
        if m is None or m["msg_key"] in tombstoned:
            continue
        if max_distance is not None and distance > max_distance:
            continue
        if after_ts is not None and m["ts"] < after_ts:
            continue
        if before_ts is not None and m["ts"] >= before_ts:
            continue
        hits.append(messages.take_source_deleted({
            "chat_id": m["chat_id"], "ts": m["ts"],
            "sender": m["sender_name"] or m["sender_id"] or "?",
            "is_self": bool(m["is_self"]), "content": m["content"],
            "media_hint": m["media_hint"], "msg_key": m["msg_key"],
            "distance": distance,
            messages.SOURCE_GONE_COLUMN: m[messages.SOURCE_GONE_COLUMN]}))
    return hits


def _exact_candidates(con: sqlite3.Connection, qvec: bytes, k: int, *, account: str,
                      chat_id: str | None,
                      exclude_chats: Collection[str]) -> tuple[list[tuple[int, float]], bool]:
    """sqlite-vec 精确 KNN 的前 k 个候选。第二个返回值：取满了 k（后面可能还有）。"""
    sql = ("SELECT msg_rowid, distance FROM vec_messages "
           "WHERE embedding MATCH ? AND k = ? AND account = ?")
    args: list = [qvec, k, account]
    if chat_id:
        # 特判 reader 的 "md5:<hex>" 退化 id（见 messages.chat_md5），
        # 否则该会话永远过滤不到任何消息（静默返回空）
        sql += " AND acct_chat = ?"
        args.append(messages.acct_chat(account, messages.chat_md5(chat_id)))
    for denied in exclude_chats:
        sql += " AND acct_chat != ?"
        args.append(messages.acct_chat(account, messages.chat_md5(denied)))
    rows = [(r[0], r[1]) for r in con.execute(sql, args)]
    return rows, len(rows) == k


# ---------- 近似近邻（ANN，usearch）候选层 ----------

ANN_NOTE_CAPABILITY = "semantic_ann"
_ANN_REBUILD = "重新构建一次向量索引（CLI `vector-build` / MCP `build_vector_index`）"
ANN_MISSING = f"该账号的近似索引还没建：{_ANN_REBUILD}即会生成"


def usearch_installed() -> bool:
    """usearch 装没装（只查元数据，不导入）。"""
    return importlib.util.find_spec("usearch") is not None


def ann_dir() -> pathlib.Path:
    """ANN 文件目录，与 index.db 同在数据目录下。**调用时求值**（测试会重定向 HOME_DIR）。"""
    return paths.HOME_DIR / "vector_ann"


def ann_files(account: str) -> tuple[pathlib.Path, pathlib.Path]:
    """该账号的 (索引文件, 元数据文件)。文件名取账号名的 md5：免去对账号目录名转义。"""
    h = hashlib.md5(account.encode()).hexdigest()
    return ann_dir() / f"{h}.usearch", ann_dir() / f"{h}.json"


def _ann_all_files(account: str) -> list[pathlib.Path]:
    """该账号名下的全部 ANN 文件，含写到一半被打断留下的临时文件。"""
    idx, _ = ann_files(account)
    return sorted(ann_dir().glob(f"{idx.stem}.*"))


def drop_ann(account: str) -> None:
    """删掉该账号的全部 ANN 文件（不在也算成功）。元数据先删：中途失败时剩下的索引文件没有
    元数据，读侧按「不存在」处理，不会被当成可用的。"""
    idx, meta = ann_files(account)
    meta.unlink(missing_ok=True)
    idx.unlink(missing_ok=True)
    for p in _ann_all_files(account):
        p.unlink(missing_ok=True)


def _state_token(con: sqlite3.Connection, account: str) -> str | None:
    if not store.has_table(con, "vector_state"):
        return None
    row = con.execute("SELECT token FROM vector_state WHERE account=?", (account,)).fetchone()
    return row[0] if row else None


def _ann_status(con: sqlite3.Connection, account: str) -> tuple[dict | None, str]:
    """(元数据, "") = ANN 文件与当前向量状态一致、可用；(None, 原因) = 不能用。不加载索引本身。

    判据：元数据里的模型 / 维度 / 格式与本版本一致，记下的 token 等于 `vector_state` 里该账号的
    当前 token（向量每增删一次 token 就换，见 `store.bump_vector_state`），索引文件大小与元数据
    记的一致（写到一半 / 被截断）。"""
    idx, meta_path = ann_files(account)
    try:
        info = json.loads(meta_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, ANN_MISSING
    except (OSError, ValueError):
        return None, f"近似索引的元数据读不了：{_ANN_REBUILD}即会重建"
    if (not isinstance(info, dict) or info.get("format") != ANN_FORMAT
            or info.get("model") != MODEL_ID or info.get("dim") != DIM):
        return None, f"近似索引由别的模型或格式建成：{_ANN_REBUILD}即会重建"
    token = _state_token(con, account)
    if token is None or info.get("token") != token:
        return None, f"近似索引已过期（建好之后向量有增删）：{_ANN_REBUILD}即会刷新"
    try:
        size = idx.stat().st_size
    except OSError:
        size = -1
    if size != info.get("bytes"):
        return None, f"近似索引文件不完整：{_ANN_REBUILD}即会重建"
    return info, ""


def ann_residue(con: sqlite3.Connection, account: str) -> list[pathlib.Path]:
    """可能装着**已删向量**的 ANN 文件：临时残片，以及与当前向量状态对不上的索引 / 元数据。
    `purge --chat` 的核查用它（ANN 里是 int8 量化后的向量，属于被删内容的派生物）。"""
    fresh = _ann_status(con, account)[0] is not None
    keep = set(ann_files(account)) if fresh else set()
    return [p for p in _ann_all_files(account) if p not in keep]


def _ann_note(why: str) -> dict:
    return {"capability": ANN_NOTE_CAPABILITY,
            "effect": f"全局语义检索没用上近似索引（{why}）；本次改走精确扫描，结果不变、只是更慢"}


def _ann_for(con: sqlite3.Connection, account: str, embedded: int) -> tuple[Any, dict | None]:
    """全局查询该不该、能不能走 ANN：返回 (已加载的索引, None) 或 (None, 降级说明 | None)。

    向量数取上次刷新 ANN 时数到的（`vector_state.vectors`）；没数过就拿全库总数当上界
    （多账号时小账号可能因此多得一条「还没建」的说明，跑一次构建后即按实数判断）。"""
    row = (con.execute("SELECT vectors FROM vector_state WHERE account=?", (account,)).fetchone()
           if store.has_table(con, "vector_state") else None)
    n = row[0] if row and row[0] is not None else embedded
    if n < ANN_MIN_VECTORS:
        return None, None
    if not usearch_installed():
        return None, _ann_note(
            f"向量数已达 {ANN_MIN_VECTORS} 条，但没装近似索引组件 usearch：`uv sync --extra semantic`"
            f"（或 `pip install 'agent-wechat[semantic]'`）后{_ANN_REBUILD}")
    info, why = _ann_status(con, account)
    if info is None:
        return None, _ann_note(why)
    try:
        from usearch.index import Index
        # expansion_search 是运行期参数、不随文件保存，载入时显式给
        ann = Index.restore(str(ann_files(account)[0]), view=True,
                            expansion_search=ANN_EXPANSION_SEARCH)
        if ann is None or ann.ndim != DIM:
            raise ValueError("不是本模型维度的索引")
    except Exception as exc:                            # noqa: BLE001 — 第三方异常统一降级
        return None, _ann_note(f"近似索引读取失败：{redact(str(exc))}；{_ANN_REBUILD}即会重建")
    return ann, None


def _ann_candidates(con: sqlite3.Connection, ann: Any, query_vec: Sequence[float], qvec: bytes,
                    k: int, *, account: str,
                    exclude_chats: Collection[str]) -> tuple[list[tuple[int, float]], bool]:
    """ANN 取 k × `ANN_OVERFETCH` 个 rowid，回 `vec_messages` 用 sqlite-vec 的
    `vec_distance_cosine`（与 KNN 的 `distance` 同一个函数，实测逐位相等）精确重算距离，
    按账号与拒读会话过滤后取前 k 个。ANN 只决定「看哪些行」，返回的距离与精确路径完全一致；
    ANN 里有、表里已经没有的行（理论上被 token 挡住了，这里再兜一层）自然被丢掉。

    第二个返回值：加大 k 可能多出候选（ANN 还有没取的，或重排后截掉了一些）。"""
    import numpy as np
    want = min(k * ANN_OVERFETCH, len(ann))
    # 要的就是整个索引时改用暴力扫（`exact=True`）：图搜索不保证走到每个节点，而下面的「取尽了」
    # 要据此成立。门槛之上 k × ANN_OVERFETCH ≤ 8192 远小于向量数，生产上走不到这一支。
    keys = [int(x) for x in ann.search(np.asarray(query_vec, dtype=np.float32), want,
                                       exact=want >= len(ann)).keys]
    denied = {messages.acct_chat(account, messages.chat_md5(c)) for c in exclude_chats}
    rows: list[tuple[int, float]] = []
    # 逐条按主键取，**不能**写成 `msg_rowid IN (...)`：sqlite-vec 0.1.9 对 IN 不下推，规划成整表
    # 扫描（EXPLAIN：`INDEX 0:1`），50 万向量上取 60 行要 ~280 ms；`=` 是点查（`INDEX 1:2`），
    # 每行 ~0.35 ms（scripts/ann_bench.py 实测）。
    for key in keys:
        r = con.execute("SELECT vec_distance_cosine(embedding, ?), acct_chat, account "
                        "FROM vec_messages WHERE msg_rowid = ?", (qvec, key)).fetchone()
        if r is not None and r[2] == account and r[1] not in denied:
            rows.append((key, r[0]))
    rows.sort(key=lambda r: (r[1], r[0]))
    return rows[:k], want < len(ann) or len(rows) > k


def _refresh_ann(con: sqlite3.Connection, accounts: Sequence[str], total: int) -> None:
    """构建末尾刷新这些账号的 ANN（vector-build、sync 的向量阶段、重嵌队列的消费都经这里）。

    **尽力而为**：ANN 只是候选加速层，刷新失败不让整次构建失败——查询侧发现它缺失 / 过期会退回
    精确检索并在 degraded 里说明。usearch 没装就什么都不做（查询侧按向量数决定要不要提示安装）。
    """
    if not usearch_installed():
        return
    for acct in accounts:
        try:
            _refresh_ann_account(con, acct, total)
        except Exception:                              # noqa: BLE001 — 见 docstring
            if con.in_transaction:
                con.rollback()
            with contextlib.suppress(OSError):
                for p in _ann_all_files(acct):
                    if p.suffix == ".tmp":
                        p.unlink(missing_ok=True)


def build_ann_index(con: sqlite3.Connection, acct: str, *,
                    connectivity: int | None = None,
                    expansion_add: int | None = None) -> tuple[str | None, Any]:
    """在**一个读快照**里读该账号的 token 与全部向量，建出内存里的 ANN。只读，不写任何东西
    （`scripts/ann_bench.py` 也用它在只读打开的真实索引上量）。

    token 与向量同一快照：读的过程中别处写了向量，token 会变，建出来的文件对不上新 token、
    读侧按过期处理——宁可多一次精确检索，不拿一份缺行的 ANN 当新鲜的。参数只供基准扫参。"""
    import numpy as np
    from usearch.index import Index
    index = Index(ndim=DIM, metric="cos", dtype="i8",
                  connectivity=connectivity or ANN_CONNECTIVITY,
                  expansion_add=expansion_add or ANN_EXPANSION_ADD,
                  expansion_search=ANN_EXPANSION_SEARCH)
    con.execute("BEGIN")
    try:
        token = _state_token(con, acct)
        cur = con.execute("SELECT msg_rowid, embedding FROM vec_messages WHERE account=?", (acct,))
        while batch := cur.fetchmany(ANN_ADD_BATCH):
            index.add(np.fromiter((r[0] for r in batch), dtype=np.uint64, count=len(batch)),
                      np.frombuffer(b"".join(r[1] for r in batch),
                                    dtype=np.float32).reshape(len(batch), DIM))
    finally:
        con.commit()                                    # 只读事务：结束快照
    return token, index


def _refresh_ann_account(con: sqlite3.Connection, acct: str, total: int) -> None:
    if total < ANN_MIN_VECTORS:                         # 全库都不到门槛，这个账号更不到
        drop_ann(acct)
        return
    if _ann_status(con, acct)[0] is not None:           # 自上次建好以来向量没变
        return
    if _state_token(con, acct) is None:
        store.bump_vector_state(con, acct)              # 旧版本建的向量还没有 token：先发一个
        _commit(con)
    token, index = build_ann_index(con, acct)
    n = len(index)
    con.execute("UPDATE vector_state SET vectors=? WHERE account=? AND token=?", (n, acct, token))
    _commit(con)
    if n < ANN_MIN_VECTORS or token is None:
        drop_ann(acct)
        return
    _write_ann(index, acct, token=token, count=n)
    # 写完再核一次：写文件期间 `purge --chat` 换了 token 并删了文件、而我们的改名落在它之后时，
    # 留下的就是一份装着已删向量的旧 ANN。对不上就删（purge 的核查同样会报它）。
    if _state_token(con, acct) != token:
        drop_ann(acct)


def _fsync(p: pathlib.Path) -> None:
    fd = os.open(p, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_ann(index: Any, acct: str, *, token: str, count: int) -> None:
    """原子写：索引先存到同目录的临时文件、落盘后改名，元数据走 `paths.atomic_write`。顺序是
    「撤旧元数据 → 换索引 → 放新元数据」：任何一步中断，读侧看到的要么是没有元数据（按缺失
    处理），要么是一对匹配的文件。"""
    idx, meta = ann_files(acct)
    idx.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = idx.with_name(f"{idx.name}.{os.getpid()}.tmp")
    try:
        index.save(str(tmp))
        tmp.chmod(0o600)
        _fsync(tmp)
        size = tmp.stat().st_size
        meta.unlink(missing_ok=True)
        os.replace(tmp, idx)
    finally:
        tmp.unlink(missing_ok=True)
    paths.atomic_write(meta, json.dumps({
        "format": ANN_FORMAT, "model": MODEL_ID, "dim": DIM, "dtype": "i8",
        "connectivity": ANN_CONNECTIVITY, "token": token, "count": count,
        "bytes": size, "built_at": int(time.time())}))


def semantic_search(query: str, chat_id: str | None = None, limit: int = 10,
                    account: str = "", embedder: FastEmbedEmbedder | None = None, *,
                    after_ts: int | None = None,
                    before_ts: int | None = None,
                    exclude_chats: Collection[str] = (), offset: int = 0,
                    max_distance: float | None = None) -> dict:
    """KNN 语义检索。account 必传（多账号隔离，与 search.search 规则一致）。

    `offset`：跳过按距离排在前面的这么多条，用来续读下一页（同一份索引上结果确定）。
    `offset + limit` 不得超过 `K_MAX`（sqlite-vec 的 k 硬上限）：更靠后的结果取不到，明确报错。

    `max_distance`：cosine 距离上限（0–2），超过的命中丢掉；None = 不按距离过滤。

    `exclude_chats`（`AGENT_WECHAT_DENY`）下推进 KNN：每个会话一条 `acct_chat != ?`。
    **不能写成 `NOT IN`**——实测 sqlite-vec 对分区键的 `NOT IN` 静默返回空集，`!=` 才对。

    先 KNN 取 rowid 与 distance，再单独查 messages —— 不用 JOIN+LIMIT
    （sqlite-vec issue #96：JOIN 与标准 LIMIT 子句在 KNN 下不兼容）。

    `after_ts` 含下界、`before_ts` 不含上界（Phase 05）：时间过滤在**取回候选之后**做
    （vec0 的 metadata 范围过滤不在我们依赖的契约里）。候选先取 `(offset + limit) × 3` 个；
    过滤（时间窗、墓碑、距离上限）之后不够一页、而 KNN 取满了的话，k 翻倍重取，直到够了、
    取尽了或到 `K_MAX`。到了上限仍不够时结果带 `candidates_capped: true` 与 `capped_hint`。

    **全局**查询（不限会话）且该账号向量数 ≥ `ANN_MIN_VECTORS` 时，候选改由 usearch 的 ANN
    给出、再回 sqlite-vec 精确重算距离（见 `_ann_candidates`），补取与上限规则相同。ANN 不可用
    （没装、文件缺失 / 过期 / 读不了）时走精确检索，并在 `degraded` 里说明原因。限定会话的查询
    恒走精确检索（分区本来就小）。
    """
    if not account:
        raise SearchInputError(
            "semantic_search 需要显式 account（多账号索引隔离）",
            hint="传入目标账号目录名；MCP/CLI 层会先解析当前登录账号")
    # EA-073 的同源判据：`search` / `search_messages` 都拒空串，唯独这里没有——空的 query
    # 经 `query_text` 只剩 BGE 指令前缀，照样进 KNN，于是**有索引时**返回 k 条「最近邻」
    # 噪声、`total > 0`，用户以为搜到了东西。无索引时才碰巧返回空。
    if not query.strip():
        raise SearchInputError("检索串不能为空（或全空白）")
    con = connect()
    try:
        if limit < 1:
            raise SearchInputError("limit 必须为正整数", hint="limit 应为 ≥1 的整数")
        if offset < 0:
            raise SearchInputError("offset 不能为负", hint="offset 应为 ≥0 的整数")
        if offset + limit > K_MAX:
            raise SearchInputError(
                f"offset + limit 最大 {K_MAX}（本次 {offset + limit}）",
                hint=f"语义检索一次最多从 sqlite-vec 取 {K_MAX} 个最相近的候选（它的 k 硬上限），"
                     "更靠后的结果取不到；要看更多请限定会话或时间窗，要穷举原话请用关键词检索")
        _check_max_distance(max_distance)
        # 顺序要紧：先判模型是否匹配，再判是否为空——不匹配的索引一律不得查询。
        # 判据必须模型无关（`_meta()` 按 MODEL_ID 过滤，异模型的行对它不可见，
        # 用它会让本分支永不可达），且必须看「是否存在任何异模型行」而非「最新一行」；
        # 该判据与错误文案由 _ensure_model_ok 独占（与 build_index 同源）。
        _ensure_model_ok(con)
        meta = _meta(con)
        if meta is None or meta["embedded"] == 0:
            raise VectorIndexEmpty("向量索引为空", hint="请先构建向量语义索引")
        vec = list((embedder or default_embedder()).embed_query(query_text(query)))
        if len(vec) != store.VECTOR_DIM:
            raise VectorError(
                f"查询向量维度 {len(vec)} 与索引库的 {store.VECTOR_DIM} 不一致：换模型后必须重建索引",
                hint="用 rebuild=True 重建向量索引")
        qvec = _sqlite_vec().serialize_float32(vec)
        ann, note = (None, None) if chat_id else _ann_for(con, account, meta["embedded"])

        def fetch(k: int) -> tuple[list[tuple[int, float]], bool]:
            if ann is not None:
                return _ann_candidates(con, ann, vec, qvec, k, account=account,
                                       exclude_chats=exclude_chats)
            return _exact_candidates(con, qvec, k, account=account, chat_id=chat_id,
                                     exclude_chats=exclude_chats)

        need = offset + limit
        k = min(need * 3, K_MAX)                        # 多取候选，过滤后再截断
        while True:
            rows, more = fetch(k)
            hits = _hits(con, rows, after_ts=after_ts, before_ts=before_ts,
                         max_distance=max_distance) if rows else []
            # 候选按距离升序：最远的一个已经超过上限，再多取也只会更远——不是「候选不够」
            beyond = bool(rows) and max_distance is not None and rows[-1][1] > max_distance
            if len(hits) >= need or not more or beyond or k >= K_MAX:
                break
            k = min(k * 2, K_MAX)
        page = hits[offset:offset + limit]
        out: dict = {"mode": "semantic", "model": MODEL_ID, "total": len(page), "hits": page}
        if note:
            out["degraded"] = [note]
        if not rows and chat_id:
            # 限定了会话而 KNN 一行都没取回 ⇒ 该会话的分区里**一个向量都没有**（分区非空时
            # KNN 恒返回最近的那些）。不说的话这与「确实没有命中」长得一样，用户会以为
            # 那个会话里没聊过这件事。时间窗 / 墓碑把候选全滤掉不走这里（rows 非空）。
            out["hint"] = SEMANTIC_CHAT_EMPTY_HINT
        if len(hits) < need and more and not beyond:    # 循环只会因到了 K_MAX 停在这里
            out["candidates_capped"] = True
            out["capped_hint"] = _capped_hint()
        return out
    except sqlite3.Error as exc:
        raise VectorError(
            f"语义检索读取索引失败：{redact(str(exc))}",
            hint="索引库可能被占用或损坏：等写任务结束后重试；持续失败可重建向量索引"
        ) from exc
    finally:
        con.close()
