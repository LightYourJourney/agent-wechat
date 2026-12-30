"""向量语义检索：本地 embedding（fastembed/ONNX）+ sqlite-vec KNN。

隔离带：全部 fastembed 与 sqlite-vec 调用都收在本模块（上游 sqlite-vec 为
pre-v1，存在已知崩溃/内存泄漏 bug），便于回归测试与将来整体替换。
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import importlib.util
import json
import math
import os
import pathlib
import secrets
import sqlite3
import threading
import time
from collections.abc import Collection, Iterator
from typing import Any, Callable, Mapping, NamedTuple, Sequence

from . import appmsg, errors, exclusions, messages, migrations, private, search, store, strictfs
from .errors import SearchInputError, VectorError, VectorIndexEmpty, redact
from .scope import ReadScope, or_env


def _sqlite_vec() -> Any:
    """惰性载入 sqlite_vec：它会顺带载入 numpy，约占 MCP server 冷启动的一成，而只有
    语义检索与向量索引用得到它。"""
    import sqlite_vec
    return sqlite_vec


def _text_embedding() -> Any:
    """fastembed 的 `TextEmbedding` 类。**只许从这里载入 fastembed**：它会带出 onnxruntime，而官方包默认开着遥测
    ——一载入就在 `~/Library/Application Support/Microsoft` 下建设备标识与待发队列，再经 HTTPS 发给微软。
    这个变量要在载入之前设好才管用；设好了，标识、队列与上传线程都不会建。"""
    os.environ["ORT_DISABLE_TELEMETRY"] = "1"
    from fastembed import TextEmbedding
    return TextEmbedding


MODEL_NAME = "BAAI/bge-small-zh-v1.5"
DIM = store.VECTOR_DIM                      # 单一真值在 store；本模块只做短别名
MODEL_ID = f"fastembed:{MODEL_NAME}:{DIM}"
QUERY_INSTRUCTION = "为这个句子生成表示以用于检索相关文章："   # BGE 官方 s2p 指令，仅查询侧加
MODEL_CACHE_DIR = private.home_path("models")   # 固定目录：不用 $TMPDIR（重启即清）
BATCH = 256                                  # 一次 flush（分页 + 排序窗口）的行数
# 送进 fastembed 的**推理**批大小，与 BATCH 分开（Phase 02）。此前整组 256 条作一个推理批：
# 组内按长度排了序，却仍被 padding 到组里最长的那条，注意力张量随之膨胀——真实数据均匀抽样
# 实测 14 条/s、峰值 RSS 6.0 GB；切成 8 条一批后 86–94 条/s、0.4–0.5 GB，向量逐条余弦 ≥ 0.9999998
# （数值等价，**已有索引不需要 rebuild**）。见 docs/audit/phase-02-integration-report.md §2.3。
EMBED_BATCH = 8
COMMIT_ROWS = 5120                           # 每 ~20 批一个事务：频繁 commit 会让插入掉 ~43%
K_MAX = 4096                                 # sqlite-vec 硬上限
DIRTY_BATCH = 64                             # 一轮最多消费多少条脏行
# 同步的向量阶段消费重嵌队列的时间预算（秒）：手动构建清空队列，按小时跑的同步只花这么久，
# 剩下的留给下一轮。此前固定 4 批 × 64 = 256 条，升级后约 4.3 万条引用重嵌要约 170 轮才消化完。
DIRTY_SYNC_BUDGET_S = 60.0
MAX_DISTANCE = 2.0                           # cosine 距离的取值范围是 [0, 2]（`max_distance` 的上界）
# 调用方不传 `max_distance` 时的距离上限：更远的命中不返回。依据是真机抽样——相关查询的前 10 名落在
# 0.26–0.42，明显无关的查询 0.46–0.55。显式传 `max_distance`（0–2）覆盖它，传 2 等于不过滤。
DEFAULT_MAX_DISTANCE = 0.45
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
ANN_FORMAT = 2                               # 主文件元数据格式；改了它旧文件一律整份重建（2：加了 sha256 / gen / seq）
ANN_DELTA_FORMAT = 1                         # 增量文件元数据格式（主文件格式不变：现有主文件直接当底子用）
# 每账号的 ANN 是「主文件 + 小增量 + 墓碑」：主文件只在合并 / 整份重建时重写，平时只读 mmap；增量
# 刷新把主文件建好之后变过的行（增、删、重嵌，去重）记成墓碑，其中现存的按当前向量建一份小增量。
# 变过的行超过主文件条数的 `ANN_DELTA_MAX_FRACTION` 就合并（就地删掉墓碑、并入增量、空出的槽位清零）；
# 超过 `ANN_INCREMENTAL_MAX_FRACTION` 就整份重建——usearch 的 remove 只打删除标记，删得多了图的
# 连通性变差，不如重建。每天第一次构建也合并一次（见 `_consolidation_due`）。
ANN_DELTA_MAX_FRACTION = 0.05
ANN_INCREMENTAL_MAX_FRACTION = 0.2
# 增量刷新取新向量：这么多行以内逐条按主键点查（每条 ~0.7 ms），更多时按 IN 分块（vec0 对 IN
# 整表扫描，50 万向量每块 ~0.3 s，与块大小基本无关）——交叉点约 450 行（scripts/ann_bench.py 实测）。
ANN_POINT_LOOKUP_MAX = 500
ANN_IN_CHUNK = 10_000
# 候选被时间窗 / 墓碑 / 拒读会话 / 距离上限滤掉、一页不够时补取的耗时预算（秒）：超出就停，结果带
# `candidates_capped` 与说明。只管补取——第一轮（以及 ANN 路径上凑满 `(offset+limit)×3` 个候选的
# 那几轮）总会做完。**刻意用墙钟**：两条路径一轮的代价差一个量级（ANN 按候选数点查，精确按向量数整扫），
# 按轮数封顶没法在两边都对；翻页一致由「后取的批次只接在后面」保证（见 `semantic_search`），与预算无关。
REFETCH_BUDGET_S = 0.5
# ANN 路径每一轮的候选数从它起翻倍，**与 offset / limit 无关**：近似检索取多取少看到的候选不同，
# 只有各页走同一串批次，后一页才是前一页的延续（见 `semantic_search`）。
ANN_K_BASE = 30
# vector scope 的版本：v2 起每处写向量都要同事务记变更日志（`store.record_vector_changes`）——不记的
# 旧版本程序再写会让增量刷新出来的 ANN 缺行，所以借「版本过新即拒」挡住它们。
# v3：合并转发的子消息进向量文档，升级时把存量转发消息投进重嵌队列一次（纯数据，见
# `store.VECTOR_V3_STATEMENTS`）。代价：只认 v2 的上一版程序遇到它会拒绝向量操作（关键词检索不受影响）。
# v4：长合并转发的分段向量表 `vec_chunks`（见 `doc_texts` / `chunk_key`），升级时把存量的长转发投进重嵌
# 队列一次（`store.VECTOR_V4_STATEMENTS`）。只认 v3 的上一版程序重嵌 / 删除时不管分段，会留下过时的分段
# 向量，所以同样借「版本过新即拒」挡住它们。
VECTOR_SCOPE_VERSION = 4
_VECTOR_MIGRATIONS = (
    migrations.Migration(2, "ann_change_log", store.VECTOR_V2_STATEMENTS),
    migrations.Migration(3, "requeue_forwards", store.VECTOR_V3_STATEMENTS),
    migrations.Migration(4, "forward_chunks", store.VECTOR_V4_STATEMENTS),
)
# 哪些类型值得嵌入是**本模块的策略**（不是行的事实），故常量留在这里；
# 类型本身仍从 messages 的词汇表取，不出现裸数字。
EMBED_TYPES = (messages.TYPE_TEXT, messages.TYPE_APPMSG)   # appmsg 提示形如 "[appmsg: 标题]"


def connect() -> sqlite3.Connection:
    """store 连接 + 加载 sqlite-vec 扩展 + 建向量表（扩展不可用则 fail-fast）。

    返回裸 Connection，关闭由 build_index / semantic_search 的 try/finally 负责
    （sqlite-vec 的知识只留在本模块，不委派给 store 的连接 owner）。
    """
    return _attach_vec(store.connect())


def _attach_vec(con: sqlite3.Connection) -> sqlite3.Connection:
    """`connect()` 的后半：给一条 store 连接装扩展、建表、迁移；失败时关掉连接再抛。"""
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
        migrations.refuse_if_newer(con, scope=migrations.SCOPE_VECTOR, latest=VECTOR_SCOPE_VERSION)
        # 只读入口（MCP 只读工具 / 工作台 GET）不建表、不迁移：表缺失时由调用方按空索引处理。
        if not store.in_readonly_scope():
            # ensure：向量表每次连接都建（vec0 需要扩展在场，所以归属本模块而不是 store）。
            con.executescript(store.VECTOR_SCHEMA)
            # migrate：向量 schema 与主库**分开版本化**——没装扩展的机器上 main 迁移照常，
            # 这条只在真的加载了 sqlite-vec 时才有版本行。
            migrations.apply(con, scope=migrations.SCOPE_VECTOR, migrations=_VECTOR_MIGRATIONS)
    except errors.SchemaMigrationError:
        con.close()
        raise
    except (sqlite3.Error, OSError) as exc:
        # A 矩阵：这两步此前裸穿（磁盘满 / 权限 / 库损坏都实测到过）。core 的契约是
        # 只抛项目异常——向量库进不去就没有降级可言，必须让调用方看见原因。
        con.close()
        raise VectorError(
            f"向量索引库不可用：{redact(str(exc))}",
            hint="确认数据目录可写、且有足够空间；仍失败时：" + errors.INDEX_REPAIR_HINT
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
# 合并转发的子消息进文档文本的长度上限（字）：转发消息自己的正文只有一个标题，语义全在子消息里，
# 所以给得比引用宽；再长的部分另切成分段向量（`doc_texts`）。单一真值在 store（v4 迁移要用它）。
FORWARD_DOC_MAX = store.FORWARD_DOC_MAX
# 长合并转发的分段（vector scope v4）：主向量装不下的子消息按子消息边界切成每段 ≤ 这么多字，各嵌一个
# 向量（`vec_chunks`）。连同日期 / 发送人 / 标题约 450 字，仍在 bge-small 的 512 token 之内。
FORWARD_CHUNK_MAX = 400
# 分段向量的键：`CHUNK_KEY_BASE + msg_rowid × CHUNK_SLOTS + n`（n = 1…CHUNK_SLOTS-1）。落在 [2^62, 2^63)：
# 消息 rowid 到不了 2^62，ANN 合并补零的临时键从 2^63 起（`_SCRUB_KEY_BASE`），三段互不相交，所以分段的
# `chunk_rowid` 可以直接当 ANN 与变更日志的键。每条消息最多 CHUNK_SLOTS-1 段：辅助文本本身封顶 2 万字
# （`appmsg.AUX_TEXT_MAX`），约 100 段，远够不着。
CHUNK_KEY_BASE = 1 << 62
CHUNK_SLOTS = 1 << 10


def chunk_key(msg_rowid: int, n: int) -> int:
    """消息 `msg_rowid` 的第 n 段（n ≥ 1）分段向量的键（`vec_chunks.chunk_rowid`）。"""
    return CHUNK_KEY_BASE + msg_rowid * CHUNK_SLOTS + n


def _clip_doc(text: str, cap: int) -> str:
    return text[:cap] + ("…" if len(text) > cap else "")


def _aux_col(row: sqlite3.Row | Mapping, col: str) -> str:
    """辅助文本的一列（`quote_text` / `forward_text`，经 `_SELECT_PAGE` / `_DIRTY_ROW_SQL` 的
    LEFT JOIN 带进来）；行里没有这一列（测试直接造的 dict）时按没有算。"""
    return ((row[col] if col in row.keys() else None) or "").strip()


def doc_text(row: sqlite3.Row | messages.MessageRow, prev: str | None) -> str:
    """入库文本 = 确定性上下文前缀 + 正文。

    前缀解决「好的」「在吗」这类短消息单条 embedding 语义不可靠的问题
    （Anthropic Contextual Retrieval 方法学：失败检索率 -49%，见 spec §5）。
    回复消息（appmsg 57）在正文前拼上被引用的原文（`回复「…」：`，≤ `QUOTE_DOC_MAX` 字，第十轮）：
    它的正文往往只有「对」「好的」，被回的那句话才是语义所在。引用原文是 `get_message_parts`
    已经对外给出的那份过滤后的文字（`appmsg.aux_text`）。合并转发（appmsg 19）的正文只是一个标题，
    在它后面接上子消息文字（`转发内容「a / b」`，≤ `FORWARD_DOC_MAX` 字，第十轮 code review）：
    子消息动辄几十条，只取开头那段，其余仍可经关键词检索命中。

    被引用的不是文本时，原文是本工具合成的类型占位（`[image]`、`[链接] 标题`…）：占位头不是
    谁说的话，**不进**文档（`appmsg.strip_placeholder`，与关键词检索的辅助文本同一判据）——纯占位
    整个前缀都不拼，带标题的只留标题。与「上文」前缀跳过媒体占位是同一个立场；旧版本存下的、
    还带着占位头的引用原文也按同一口径处理，与新导出的那份得出同一份文档。
    """
    parts = [f"[{_date(row['ts'])} {_who(row)}]"]
    if prev:
        head = prev.replace("\n", " ")[:30]
        if head:
            parts.append(f"上文: {head}…")
    body = (row['content'] or '').strip()
    quoted = appmsg.strip_placeholder(_aux_col(row, "quote_text")).replace("\n", " ").strip()
    if quoted:
        body = f"回复「{_clip_doc(quoted, QUOTE_DOC_MAX)}」：{body}"
    # 子消息在辅助文本里一行一条：这里换成「 / 」分隔再截
    forwarded = " / ".join(_forward_items(row))
    if forwarded:
        body = f"{body} 转发内容「{_clip_doc(forwarded, FORWARD_DOC_MAX)}」"
    parts.append(f"| {body}")
    return " ".join(parts)


def _forward_items(row: sqlite3.Row | Mapping) -> list[str]:
    """合并转发的子消息文字（辅助文本一行一条，合成占位去掉、空行不要）；不是转发时为空。"""
    return [t for t in (appmsg.strip_placeholder(x.strip())
                        for x in _aux_col(row, "forward_text").split("\n")) if t]


def _forward_chunks(items: list[str]) -> list[str]:
    """主向量装不下的子消息，按子消息边界拼成每段 ≤ `FORWARD_CHUNK_MAX` 字（「 / 」相接）。

    主向量取的是「 / 」相接后的开头 `FORWARD_DOC_MAX` 字：整条落在那一段里的子消息跳过，被截断的那条
    从头进第一段（与主向量略有重叠，无妨）。单条就超过一段的硬切成几段，一个字不丢。拼起来不超过
    `FORWARD_DOC_MAX` 字时返回空表——「有分段」与「主向量截断了」是同一个条件。"""
    pos = i = 0
    while i < len(items) and pos + len(items[i]) <= FORWARD_DOC_MAX:
        pos += len(items[i]) + 3                  # 3 = len(" / ")
        i += 1
    chunks: list[str] = []
    cur = ""
    for t in items[i:]:
        while len(t) > FORWARD_CHUNK_MAX:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(t[:FORWARD_CHUNK_MAX])
            t = t[FORWARD_CHUNK_MAX:]
        if cur and len(cur) + 3 + len(t) > FORWARD_CHUNK_MAX:
            chunks.append(cur)
            cur = t
        else:
            cur = f"{cur} / {t}" if cur else t
    if cur:
        chunks.append(cur)
    return chunks[:CHUNK_SLOTS - 1]


def doc_texts(row: sqlite3.Row | messages.MessageRow, prev: str | None) -> list[str]:
    """一条消息的**全部**向量文档：`[doc_text(row, prev), 分段 1, 分段 2, …]`（vector scope v4）。

    只有长合并转发（子消息文字超出主向量那 `FORWARD_DOC_MAX` 字）才有分段；其余消息恒为一项，与
    `doc_text` 完全相同。分段文档是「[日期 发送人] | 标题 转发内容「这一段」」：带日期 / 发送人与标题给
    子消息补语境，**不带上文前缀**（分段只取决于本行，上一条变了不必重切）。向量的全部输入就是这张表，
    所以「是否已按当前内容嵌过」一律比整张表（`_doc_changed`、`apply_dirty` 的 `scanned_texts`）。"""
    first = doc_text(row, prev)
    chunks = _forward_chunks(_forward_items(row))
    if not chunks:
        return [first]
    head = f"[{_date(row['ts'])} {_who(row)}] | {(row['content'] or '').strip()}"
    return [first, *(f"{head} 转发内容「{c}」" for c in chunks)]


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
SEMANTIC_HINT = ("语义检索是可选安装项：在项目目录跑 `uv sync --extra semantic`；用 `uv tool install` 装的全局命令"
                 "则改跑 `uv tool install --editable '<仓库路径>[semantic]'`（两个环境各自独立，见 docs/INSTALL.md）；"
                 "不装时关键词检索照常可用")
# 限定会话的语义检索 0 命中、且该会话一个向量都没有时的提示。只给中立动作（EA-096）：
# CLI 与 MCP 的命令名不同，由读者按所在入口对应。
SEMANTIC_CHAT_EMPTY_HINT = ("该会话还没有任何已嵌入向量的消息（还没导出到本地索引、导出后还没"
                            "构建向量索引，或消息里没有可嵌入的文本）：先导出该会话，再构建"
                            "向量索引；找原话可改用关键词检索")
# 没传 `max_distance`、候选全落在默认上限之外时的提示（`semantic_search` 自己的）。
SEMANTIC_THRESHOLD_HINT = ("没有足够相近的结果（默认只返回 cosine 距离 ≤ {cutoff:g} 的命中）：传 max_distance=2"
                           "（CLI `semantic --max-distance 2`）可看全部最近的 {n} 条，相关与否按 distance 判断")
# 同一情形在 `search_messages` 里的说法：它不接 `max_distance`（融合按名次），要改道 `semantic_search`。
SEMANTIC_FUSED_THRESHOLD_HINT = ("语义一路没有足够相近的结果（只收 cosine 距离 ≤ {cutoff:g} 的命中）：要看最近的"
                                 "几条、不论远近，用 semantic_search 并传 max_distance=2")


def semantic_installed() -> bool:
    """fastembed 装没装（只查元数据，不导入——导入它要 ~1 s 且会拉起 onnxruntime）。"""
    return importlib.util.find_spec("fastembed") is not None


def _refetch_model_hint() -> str:
    """模型缓存坏了时的修法。用户自己放的语音识别模型也在这个目录里，不能让人整个删掉。"""
    return (f"删除 {MODEL_CACHE_DIR} 里除 ggml-*.bin（自己放的语音识别模型）以外的内容，"
            "联网重跑一次 vector-build 重新下载模型")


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
                TextEmbedding = _text_embedding()
            except ImportError as exc:
                # 语义检索是可选安装项（pyproject `[semantic]`）：没装就明确报「没装」，
                # 而不是让裸 ImportError 穿出去（检索侧会据此降级成只有关键词）。
                raise VectorError(SEMANTIC_MISSING, hint=SEMANTIC_HINT) from exc
            # **本模块是 `HOME_DIR/models` 的 owner，闸门就得在这里**（EA-003 的收口项）：
            # 此前它只靠 `store.open()` **间接**过关——相对 `AGENT_WECHAT_HOME` 那条确实会被
            # 拦住，但那是传递性保证：换一条不碰索引的入口（或将来把模型缓存挪到别处）就没了，
            # 而这里一 `mkdir` 就会把模型落到进程的当前工作目录。
            private.ensure_home_dirs()
            # `HOME/models` 也可能是指向容器的符号链接；模型下载会把权重写进它。
            private.refuse_container_write(MODEL_CACHE_DIR, what="模型缓存目录")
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
                            hint=_refetch_model_hint()) from exc
                    pass                       # 目录不存在或读得了 → 按「缓存缺失」回退下载
            # 显式 local_files_only=True 的调用方要求「失败即报错」，不做下载回退。
            # 兜住 fastembed 的裸 ValueError：同步的向量阶段要把它翻成「向量不可用」，
            # 而不是一个看不出是模型问题的 ValueError。
            try:
                self._model = TextEmbedding(local_files_only=self._local_only, **kwargs)
            except Exception as exc:                    # noqa: BLE001 — 第三方异常统一翻译
                raise VectorError(
                    f"嵌入模型不可用：{redact(str(exc))}",
                    hint=f"模型缓存缺失或损坏；联网环境可先跑一次 vector-build 下载模型，"
                         f"离线环境请准备 {private.home_path('models')}") from exc
        return self._model

    def warm_up(self) -> None:
        """只从本地缓存载入模型并跑一次查询嵌入（MCP server 启动后在后台预热用）。

        **绝不下载**：缓存不全就抛错——预热不该在用户没要求时发起网络请求。
        """
        with self._lock:
            if self._model is None:
                self._model = _text_embedding()(model_name=MODEL_NAME, cache_dir=str(MODEL_CACHE_DIR),
                                                local_files_only=True)
            next(iter(self._model.query_embed([query_text("预热")])))

    def embed(self, texts: list[str]) -> list[Sequence[float]]:
        with self._lock:
            try:
                return list(self._ensure().embed(texts, batch_size=EMBED_BATCH))
            except VectorError:
                raise
            except Exception as exc:                # noqa: BLE001 — onnx 推理异常统一翻译
                raise VectorError(
                    f"嵌入推理失败：{redact(str(exc))}",
                    hint="重试仍失败，多半是模型缓存坏了：" + _refetch_model_hint()
                ) from exc

    def embed_query(self, text: str) -> Sequence[float]:
        with self._lock:
            try:
                return next(iter(self._ensure().query_embed([text])))
            except VectorError:
                raise
            except Exception as exc:                # noqa: BLE001 — onnx 推理异常统一翻译
                raise VectorError(
                    f"查询嵌入失败：{redact(str(exc))}",
                    hint="重试仍失败，多半是模型缓存坏了：" + _refetch_model_hint()
                ) from exc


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
    if not semantic_installed() or not store.index_exists():
        return False
    try:
        if not any(MODEL_CACHE_DIR.iterdir()):
            return False
        with store.open_readonly() as con:
            row = con.execute("SELECT embedded FROM vector_meta WHERE model_id=?",
                              (MODEL_ID,)).fetchone()
    except (OSError, sqlite3.Error, errors.AgentWeChatError):   # 没有模型目录 / 没有 vector_meta 表 / 库读不了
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
# 辅助文本（引用原文 / 转发记录，`doc_text` 的一部分）随行带出：LEFT JOIN 走 `msg_aux_text.msg_key`
# 的唯一索引（每条消息至多一行），按 kind 分成两列；`NOT INDEXED` 只约束 messages 那一侧（仍按 rowid 区间扫）。
_AUX_JOIN = " LEFT JOIN msg_aux_text q ON q.msg_key = m.msg_key"
_AUX_COLUMNS = (f", CASE WHEN q.kind = '{appmsg.AUX_QUOTE}' THEN q.text END AS quote_text"
                f", CASE WHEN q.kind = '{appmsg.AUX_FORWARDED}' THEN q.text END AS forward_text")
_SELECT_PAGE = (
    "SELECT " + messages.column_list(
        "id", "msg_key", "account", "chat_md5", "chat_id", "ts", "local_id", "msg_type",
        "sender_id", "sender_name", "is_self", "content", "media_hint", prefix="m.")
    + _AUX_COLUMNS + " FROM messages m NOT INDEXED" + _AUX_JOIN
    + " WHERE m.account = ? AND m.id > ? ORDER BY m.id LIMIT ?")

_INSERT_VEC = ("INSERT INTO vec_messages(msg_rowid, embedding, acct_chat, account, ts, preview) "
               "VALUES (?,?,?,?,?,?)")
_INSERT_CHUNK = ("INSERT INTO vec_chunks(chunk_rowid, embedding, acct_chat, account, msg_rowid, ts) "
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
                   scanned_texts: dict[str, tuple[str, ...] | None] | None = None) -> tuple[int, int]:
    """单账号增量嵌入。返回 (embedded, skipped)。

    **嵌入在任何事务之外**：每批向量先攒在内存里（`commit_rows` 行约 10 MB），攒够了再开
    一个短写事务——复查存活、写向量、推水位线、提交，四步同一事务（崩溃后不会重复嵌入）。
    此前事务从第一次 INSERT 开到 `commit_rows` 行之后才提交，中间约 20 批 CPU 推理（按
    「68 万行 2.5–3 小时」折算每段约 70s）全程持写锁，并发的导出 / sync 等满 5s 就报
    `database is locked`。
    batch 同时是分页步长与单次嵌入的行数上限（默认取模块常量，由 build_index 注入；长转发的分段跟着
    它的主向量进同一批，一批可能略多于 batch 条文本）。
    `scanned_texts`：已含的键（重嵌队列快照）被嵌入时，把嵌入用的全部文档（`doc_texts`）填进去。
    计数（`embedded` 与 `vector_meta.embedded`）按消息，分段向量不另计；`vector_state.vectors` 按向量
    （`store.record_vector_changes` 逐个键记）。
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
    pending: list[tuple] = []          # (msg_rowid, blob, acct_chat, ts, preview, msg_key, 段号)；段号 0 = 主向量
    scanned: list[tuple[int, str]] = []   # 上次 write 之后扫过的**全部**行（含跳过的）：(id, msg_key)
    embedded = skipped = 0

    def flush() -> None:
        if not buf_rows:
            return
        # 长度排序后成批嵌入，压掉混合长度批次的 padding 浪费（spec §7；
        # 实测混长吞吐仅为等长的 1/5）。结果向量按原扫描顺序配对回去——
        # 单事务内行序无影响。
        order = sorted(range(len(buf_texts)), key=lambda i: len(buf_texts[i]))
        try:
            vecs = embedder.embed([buf_texts[i] for i in order])
        except VectorError:
            raise
        except Exception as exc:                    # noqa: BLE001 — 嵌入器（含注入的）统一翻译
            raise VectorError(
                f"嵌入推理失败：{redact(str(exc))}",
                hint="重试仍失败，多半是模型缓存坏了：" + _refetch_model_hint()
            ) from exc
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
                                      for r in pending if r[0] in alive and r[6] == 0])
        # 长转发的分段与主向量同批嵌入、同批写（flush 只在一行的全部文档都进了缓冲之后才做）
        chunks = [(chunk_key(r[0], r[6]), r[1], r[2], acct, r[0], r[3])
                  for r in pending if r[0] in alive and r[6] > 0]
        con.executemany(_INSERT_CHUNK, chunks)
        # 同一事务：记进变更日志（ANN 增量刷新用）、已有的 ANN 随之过期
        store.record_vector_changes(con, acct, store.VECTOR_ADD,
                                    sorted(alive) + sorted(c[0] for c in chunks))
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
                texts = doc_texts(row, prev)
                if scanned_texts is not None and row["msg_key"] in scanned_texts:
                    scanned_texts[row["msg_key"]] = tuple(texts)
                for n, text in enumerate(texts):
                    buf_texts.append(text)
                    buf_rows.append((row["id"], chat_key, row["ts"], (prev or "")[:80],
                                     row["msg_key"], n))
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
                batch: int = BATCH, commit_rows: int = COMMIT_ROWS,
                dirty_budget_s: float | None = None) -> dict:
    """全量/增量构建向量索引。返回**本轮**进度 {"embedded_this_run": n, "skipped_this_run": n}。

    返回键刻意带 `_this_run` 后缀：`vector_meta.embedded` 是索引内当前总行数（累计），
    而这里的计数只描述本次调用（跨账号累加）；两者语义不同，键名必须能区分。

    accounts=None 表示索引库中出现过的全部账号（水位线按账号分别记录）；显式传入
    列表则只索引列表内的账号（[] = 不索引任何账号，而非「全部」）。

    batch / commit_rows 默认取模块常量，仅供测试经接口注入（生产调用不传）。

    `dirty_budget_s`：消费重嵌队列的时间预算。None（手动构建）= 清空为止；同步传
    `DIRTY_SYNC_BUDGET_S`，用完就停（至少消费一批），剩下的留给下一轮。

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
                                   batch=batch, commit_rows=commit_rows,
                                   dirty_budget_s=dirty_budget_s)


def lock_file() -> pathlib.Path:
    """向量构建的跨进程互斥锁文件。**调用时求值**（测试会重定向 HOME_DIR）。"""
    return private.home_path("vector_build.lock")


@contextlib.contextmanager
def _build_lock() -> Iterator[None]:
    """向量构建互斥：MCP `build_vector_index`（任务 kind `vector`，不同目标可并发）、CLI
    `vector-build`（`cli_vector`）与 sync 的向量阶段（`sync`）在任务注册表里互不检查，三条入口
    都经 `build_index`，所以闸门在这里。

    不互斥的后果（实测路径）：两条增量读同一水位线、嵌同一批行，后提交方撞 `vec_messages` 主键；
    增量与 rebuild 并发时，rebuild 清表后增量把水位线推高（`_set_vector_watermark` 取 max），
    rebuild 撞键回滚——低段行永久缺向量，重跑也补不上。

    非阻塞：构建一跑几小时，排队等不如当场说清楚。
    """
    private.ensure_home_dirs()             # 闸门先于 mkdir（同 `_ensure` 对模型目录的做法）
    lock = lock_file()
    with private.file_lock(
            lock, what="向量构建锁",
            unavailable=lambda exc: VectorError(
                f"向量构建锁不可用：{lock}",
                hint=f"{exc}；请检查 AGENT_WECHAT_HOME 指向的位置是否可写"),
            busy=lambda: errors.VectorBusy(
                "向量索引正被另一条构建写入，本次未执行",
                hint="另一个向量构建正在进行（MCP build_vector_index / CLI vector-build / sync 的"
                     "向量阶段）：等它结束后再跑（不带 rebuild 会从水位线续跑）")):
        yield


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
            # 向量全没了：各账号的 token 一并作废，已有的 ANN 文件全部过期（重建末尾会重新生成）；
            # 变更日志随之作废、各账号 ANN 的「代」置空——增量的底子没了，只能整份重建
            + "\nDELETE FROM vector_state;\n"
            + "\nDELETE FROM vector_changes;\n"
            + "\nUPDATE vector_ann SET gen=NULL, seq=NULL;\n"
            + "COMMIT;")
        con.executescript(store.VECTOR_SCHEMA)
        migrations.apply(con, scope=migrations.SCOPE_VECTOR, migrations=_VECTOR_MIGRATIONS)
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
    found.update(r[0] for r in con.execute("SELECT DISTINCT account FROM vec_chunks"))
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
            con.execute("DELETE FROM vec_chunks WHERE account=?", (acct,))
            # 该账号的向量全删了：换 token、计数归零，变更日志整段作废（ANN 只能整份重建）
            store.bump_vector_state(con, acct)
            con.execute("UPDATE vector_state SET vectors=0 WHERE account=?", (acct,))
            store.reset_vector_changes(con, acct)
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
                        batch: int, commit_rows: int,
                        dirty_budget_s: float | None = None) -> dict:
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
        scanned_texts: dict[str, tuple[str, ...] | None] = dict.fromkeys(
            k for (k,) in con.execute("SELECT msg_key FROM pending_reembed"))
        embedded = skipped = 0
        dirty_touched = 0
        # 嵌入失败（`VectorError`；重嵌的失败已记账、队列保留）先记下，下面照样记向量数、刷新近似索引
        # （之前已提交的向量要进 ANN），最后再抛——此前直接中止，ANN 一直过期到嵌入恢复为止。
        # 前向扫描也在内：targets=[A, B] 时 B 嵌入出错，A 刚提交的新向量同样要进 ANN。
        embed_error: VectorError | None = None
        try:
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
            # 因前缀依赖而过时的）。手动构建清空为止；同步按 `dirty_budget_s` 限时（至少一批）。
            if targets:
                started = time.monotonic()
                while True:
                    dirty = apply_dirty(con, accounts=targets, embedder=embedder,
                                        covered_above=wm_before, scanned_texts=scanned_texts)
                    embedded += dirty["embedded"]
                    dirty_touched += sum(int(v) for v in dirty.values())
                    if dirty["embedded"] == 0 and dirty["dropped"] == 0 \
                            and dirty["deferred"] == 0:
                        break      # 队列已空（或只剩失败 / 嵌入期间又被改的，留给下一轮）
                    if dirty_budget_s is not None and time.monotonic() - started >= dirty_budget_s:
                        break
        except VectorError as exc:
            embed_error = exc
        meta = _meta(con)      # 恒非空（开头 `_ensure_meta` 写过）；None 分支只为类型收窄
        prev_skipped = meta["skipped"] if meta is not None else 0
        # 空增量（向量表没有任何写入/删除）：不跑 vec0 的整表 count(*)，沿用 vector_meta.embedded
        # 与 vector_state 维护的条数；只有 skipped 变化时才写 meta。有向量变更 / 重建 / 失败记账时
        # 保持原逻辑（整表重数，自愈漂移）。
        no_vec_writes = (embedded == 0 and skipped == 0 and dirty_touched == 0
                         and embed_error is None and meta is not None and not rebuild)
        if no_vec_writes:
            state = con.execute(
                "SELECT CASE WHEN COUNT(vectors) = COUNT(*) THEN COALESCE(SUM(vectors), 0) "
                "ELSE NULL END FROM vector_state").fetchone()[0]
            if state is not None:
                _refresh_ann(con, targets, int(state))
                return {"embedded_this_run": 0, "skipped_this_run": 0}
        total = con.execute("SELECT count(*) FROM vec_messages").fetchone()[0]
        _write_meta(con, embedded=total, skipped=prev_skipped + skipped)
        # ANN 的条数是全部向量：主向量 + 长转发的分段
        _refresh_ann(con, targets,
                     total + con.execute("SELECT count(*) FROM vec_chunks").fetchone()[0])
        if embed_error is not None:
            raise embed_error
        return {"embedded_this_run": embedded, "skipped_this_run": skipped}
    except (sqlite3.Error, OSError) as exc:
        # 增量段（建 meta、逐批写向量、推水位线）的裸 sqlite3 异常此前直接逃出 core：
        # 两条构建并发时后者拿到的是英文 `database is locked`，而 `sync._sync_vector`
        # 只接项目异常——整次同步被记成 failed 而不是 vector_unavailable。OSError（磁盘满 /
        # 权限）同理：`apply_dirty` 的失败记账段也可能抛出来。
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


def _chunk_keys(con: sqlite3.Connection, msg_rowid: int) -> list[int]:
    """这条消息现有的分段向量的键。分段恒是 1…N 连号整组写、整组删，所以按主键逐个点查到第一个缺口
    为止——不是转发的消息只花一次点查（vec0 对主键之外的条件要整表扫）。"""
    keys: list[int] = []
    for n in range(1, CHUNK_SLOTS):
        key = chunk_key(msg_rowid, n)
        if con.execute("SELECT 1 FROM vec_chunks WHERE chunk_rowid=?", (key,)).fetchone() is None:
            break
        keys.append(key)
    return keys


def _delete_vec(con: sqlite3.Connection, row: Mapping) -> None:
    """删一条消息的全部向量（主向量与长转发的分段）；真删到了才记变更日志、换该账号的 token（没向量的
    行被作废不该让 ANN 过期）。"""
    gone = [row["id"]] if con.execute("DELETE FROM vec_messages WHERE msg_rowid=?",
                                      (row["id"],)).rowcount else []
    for key in _chunk_keys(con, row["id"]):
        con.execute("DELETE FROM vec_chunks WHERE chunk_rowid=?", (key,))
        gone.append(key)
    store.record_vector_changes(con, row["account"], store.VECTOR_DEL, gone)


def _write_vec(con: sqlite3.Connection, row: Mapping, vec: Sequence[float], *,
               preview: str, chunk_vecs: Sequence[Sequence[float]] = ()) -> None:
    """一条消息的向量写入：先删后插（vec0 的 UPDATE 语义不在我们依赖的契约里）。`chunk_vecs` 是长转发的
    分段向量（`doc_texts` 第 2 项起的顺序）：旧的分段无论几段一律先删，所以段数变少不会留下过时的分段。

    `preview` 与全量构建一致——存的是**上文前缀**（`_build_account` 的 `(prev or "")[:80]`），
    不是正文。两处不一致会让调试列给出两种含义。
    """
    _delete_vec(con, row)
    acct_chat = messages.acct_chat(row["account"], row["chat_md5"])
    con.execute(_INSERT_VEC, (
        row["id"], _sqlite_vec().serialize_float32(list(vec)), acct_chat,
        row["account"], row["ts"], preview[:80]))
    keys = [chunk_key(row["id"], n) for n in range(1, len(chunk_vecs) + 1)]
    con.executemany(_INSERT_CHUNK, [
        (k, _sqlite_vec().serialize_float32(list(v)), acct_chat, row["account"], row["id"], row["ts"])
        for k, v in zip(keys, chunk_vecs)])
    store.record_vector_changes(con, row["account"], store.VECTOR_ADD, [row["id"], *keys])


def _chat_ids(con: sqlite3.Connection, row: sqlite3.Row | Mapping) -> tuple[str, ...]:
    """同一会话在索引里的全部 `chat_id` 形态，本行那一种在前。

    旧索引里同一会话（同一 `chat_md5`）的行可能分裂成真名与退化 `md5:<hex>` 两种 id（upsert 的
    自愈在那之后才有）。前向扫描在内存里按 `chat_md5` 串上文，回查（重嵌、续跑、后继）此前只按
    本行的 `chat_id` 查——上一条在另一种 id 下就取不到，前缀与全量构建不一致。

    按 `chat_id` 查才走得上 `idx_msg_chat_ts`，所以这里给出 id 清单、由调用方逐个查，而不是改按
    `chat_md5` 查（那要整段临时排序）。真名的退化形态由 md5 直接得出，不必查库（不存在时那条查询
    是一次落空的索引查找）；本行是退化 id 时真名反推不出，按 `(account, chat_md5)` 找一行真名的
    （走 `idx_msg_src`，只在会话名本就没解析出来的少见情形发生）。
    """
    cid = row["chat_id"]
    md5 = messages.chat_md5(cid)
    degraded = messages.degraded_chat_id(md5)
    if cid != degraded:
        return cid, degraded
    real = con.execute("SELECT chat_id FROM messages WHERE account=? AND chat_md5=? AND chat_id != ? "
                       "LIMIT 1", (row["account"], md5, degraded)).fetchone()
    return (cid, real[0]) if real else (cid,)


def _nearest_embeddable(con: sqlite3.Connection, row: sqlite3.Row | Mapping, *,
                        before: bool) -> sqlite3.Row | None:
    """同一会话（两种 id 形态都算，见 `_chat_ids`）里时间上紧挨着本行的那条**可嵌入**消息：
    `before` 为真取之前最近的一条，否则取之后最近的一条。

    **不设条数上限**：此前只扫 500 条，一个会话里连着几百张图片/系统消息之后的第一条文本就拿不到
    上文——前缀因此与全量构建不一致。类型在 SQL 里先筛（`EMBED_TYPES`），游标逐行取（通常第一行
    就是答案），代价只落在真正很长的不可嵌入段上；`should_embed` 仍在这里判（过短正文、无标题的
    appmsg 是内容条件，SQL 判不了）。每种 id 各取第一条，再按 (ts, local_id) 取更近的那条。"""
    op, order = ("<", "DESC") if before else (">", "ASC")
    best: sqlite3.Row | None = None
    for cid in _chat_ids(con, row):
        cand = con.execute(
            "SELECT id, msg_key, msg_type, content, ts, local_id FROM messages "
            f"WHERE account=? AND chat_id=? AND (ts {op} ? OR (ts = ? AND local_id {op} ?)) "
            f"AND msg_type IN ({','.join('?' * len(EMBED_TYPES))}) "
            f"ORDER BY ts {order}, local_id {order}",
            (row["account"], cid, row["ts"], row["ts"], row["local_id"], *EMBED_TYPES))
        for r in cand:
            if should_embed(r):
                if best is None or ((r["ts"], r["local_id"]) > (best["ts"], best["local_id"])) == before:
                    best = r
                break
    return best


def _prev_text(con: sqlite3.Connection, row: Mapping) -> str | None:
    """当前数据里，该消息之前最近一条**可嵌入**消息的正文（`doc_text` 的上文来源）。

    全量构建在内存里累积 prev；队列消费只有零散几条、续跑时各会话第一条的上文在水位线之下，
    必须回查（`_nearest_embeddable`：两种 id 形态都看、不设条数上限）。
    """
    r = _nearest_embeddable(con, row, before=True)
    return display_text(r) if r is not None else None


def _last_pos_upto(con: sqlite3.Connection, row: Mapping,
                   upto: int) -> tuple[int, int] | None:
    """同一会话里 `id <= upto`（已被前向扫描过）的消息中，时间上最晚那条的 (ts, local_id)。

    不论是否可嵌入：只用来判「新行是否落在已嵌过的消息之前」，宁可多判（多一次回查）不漏判。
    按 chat_id 逐个形态查（`_chat_ids`）、走 `idx_msg_chat_ts`，与 `_prev_text` 同口径。
    """
    found = []
    for cid in _chat_ids(con, row):
        r = con.execute(
            "SELECT ts, local_id FROM messages WHERE account=? AND chat_id=? AND id<=? "
            "ORDER BY ts DESC, local_id DESC LIMIT 1",
            (row["account"], cid, upto)).fetchone()
        if r:
            found.append((r[0], r[1]))
    return max(found) if found else None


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
    # 与 `_prev_text` 同一个查找（两种 id 形态、走 `idx_msg_chat_ts`、不设条数上限）：按 chat_md5 查是
    # 整账号扫描 + 临时排序，而本函数在写事务里调用；漏判后继 = 它的旧前缀向量永不重嵌。
    return _nearest_embeddable(con, row, before=False)


def _doc_changed(con: sqlite3.Connection, key: str,
                 embedded_texts: tuple[str, ...]) -> tuple[bool, sqlite3.Row | None]:
    """这条消息**现在**的文档（`doc_texts`：主向量 + 长转发的分段）是否已不是刚嵌入的那份（或已不再
    可嵌入）；连同重读的行返回。

    正文、发送者、时间、上一条的上文前缀、转发记录任何一项变了都算——`doc_texts` 就是向量的全部输入
    （转发记录在主向量那 200 字之后的变化只体现在分段上，所以比整张表而不只是 `doc_text`）。
    必须在写事务（`BEGIN IMMEDIATE`）里调用，这样读到的就是写之前最后一刻的状态。
    重读的行交给调用方查后继：嵌入窗口内并发导出可能把会话名从 `md5:<hex>` 修成真名
    （不进 `doc_text`，也不进队列），按嵌入前读的旧 `chat_id` 查不到后继。
    """
    cur = con.execute(_DIRTY_ROW_SQL, (key,)).fetchone()
    return (cur is None or not should_embed(cur)
            or tuple(doc_texts(cur, _prev_text(con, cur))) != embedded_texts), cur


def _queued(con: sqlite3.Connection, key: str) -> tuple[int | None, str | None]:
    """队列行的 `(changed_at, reason)`；不在队列里时两者都是 None。"""
    row = con.execute("SELECT changed_at, reason FROM pending_reembed WHERE msg_key=?",
                      (key,)).fetchone()
    return (row[0], row[1]) if row else (None, None)


# 只因**上一条**变了而进队列（`prefix`）的行，自己的正文没变——后继的上文前缀（`doc_text` 只取
# 上一条的正文）不受影响，不再级联。此前一律级联：改一条就把整段会话之后的每一条都重嵌一遍
# （每轮 4 批地推进，队列长期挂着一条）。其余原因照旧级联（保守：触发器的 ON CONFLICT 会用后来
# 的原因覆盖先前的，`sender` 可能盖住了 `content`）。
# `aux`（辅助文本：引用原文或转发记录变了）同理：后继的上文前缀只取这条的正文，不受影响。
# `quote` 是第十轮早先版本投进队列的同义原因，留着让存量照样不级联。
_NO_CASCADE_REASONS = ("prefix", "quote", store.REASON_AUX)

# 重嵌要看的一行：消费时读一次，写之前（`_doc_changed`）在写锁下再读一次，两处同一份列清单
_DIRTY_ROW_SQL = ("SELECT m.id, m.msg_key, m.account, m.chat_md5, m.chat_id, m.ts, m.local_id,"
                  " m.msg_type, m.sender_id, m.sender_name, m.is_self, m.content, m.media_hint"
                  + _AUX_COLUMNS + " FROM messages m" + _AUX_JOIN + " WHERE m.msg_key=?")


def _queued_keys(con: sqlite3.Connection, accounts: Sequence[str] | None,
                 limit: int) -> list[str]:
    """取一批待重嵌的键。失败过的（失败账本 `reembed_failures` 里有次数）排到没失败过的后面、次数少的
    在前：不然嵌入一直失败的那几条永远占着队首，后来的改写一条也轮不到。每个账号多取「已失败条数」
    那么多再排，取到的与直接按 (失败次数, 入队顺序) 排的前 `limit` 条相同。"""
    attempts = dict(con.execute("SELECT msg_key, attempts FROM reembed_failures").fetchall())
    keys: list[str] = []
    for acct in ((None,) if accounts is None else accounts):
        keys.extend(store.queued_reembed(con, acct, limit + len(attempts)))
    keys.sort(key=lambda k: attempts.get(k, 0))        # 稳定排序：同次数的保持入队顺序
    return keys[:limit]


def apply_dirty(con: sqlite3.Connection, *, accounts: Sequence[str] | None = None,
                limit: int | None = None,
                embedder: FastEmbedEmbedder | None = None,
                covered_above: Mapping[str, int] | None = None,
                scanned_texts: Mapping[str, tuple[str, ...] | None] | None = None) -> dict:
    """消费最多 `limit` 条重嵌队列，返回 `{embedded, dropped, deferred, failed, changed}`。

    判定顺序（每一支都决定「这条队列行还要不要」）：

    1. **消息不在索引里** → 队列行作废（`dropped`）。没有 rowid 可删——purge 已按
       `acct_chat` 删过向量。
    2. **在排除清单里** → 删向量、作废队列行（`dropped`）。被销毁的数据**不会**复活。
    3. **`id` 高于向量水位线** → 还没被嵌入过，下一次前向扫描会按当前正文嵌入；
       只作废队列行（`deferred`），不重复嵌入。
    4. **不再可嵌入**（类型变成图片、正文过短）→ 删向量、作废（`dropped`）。
    5. 其余：按**当前**内容重算 `doc_texts`（含回查的上文前缀；长转发另有分段），批量嵌入一次，
       逐条「先删后插」（一条消息的主向量与全部分段一起换）并在**同一事务**里完成队列行删除；
       同时把**后继消息**入队（它的前缀依赖这一条）。

    `covered_above`：调用方（`build_index`）在**前向扫描之前**记下的水位线。给了它时，
    `id` 高于该值的行算「本轮前向扫描已经按当前正文嵌过」——只作废队列行、不再嵌一次。
    不给则按当前水位线判（独立调用/测试的语义）。`scanned_texts`：同一时刻的队列快照
    `{msg_key: 前向扫描实际嵌入的 doc_texts 或 None}`；给了它时，只有扫描嵌入的文档与**当前**
    `doc_texts` 相同的行才算嵌过——扫描开始之后才进队列、或扫描读到之后又被改过（哪怕同一秒）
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
    todo: list[tuple[str, Mapping, tuple[str, ...], str]] = []     # (key, row, doc_texts, preview)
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
                              and scanned_texts[key] == tuple(doc_texts(row, _prev_text(con, row))))))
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
            todo.append((key, row, tuple(doc_texts(row, prev)), prev or ""))
    except (sqlite3.Error, OSError) as exc:
        if con.in_transaction:
            con.rollback()
        raise store.index_unavailable(exc) from exc

    if todo:
        # 嵌入（CPU 推理）在任何事务之外：上面的作废/延后是写，会隐式开着一个写事务——带着它去
        # 推理，并发的导出 / purge 就要等满 busy timeout（同 `_build_account` 的「嵌入在任何事务之外」）。
        if con.in_transaction:
            _commit(con)
        # 按文档长度排序后再送进嵌入器（同 `_build_account.flush`）：推理批内 padding 到最长那条，
        # 合并转发整批重投时长短混杂，不排序实测多花约两成 CPU。长转发的分段与主向量摊平成一串文档一起
        # 排（`flat` 记每份文档属于第几条、第几段），嵌完按位置配回各条消息。
        flat = sorted(((i, j) for i, item in enumerate(todo) for j in range(len(item[2]))),
                      key=lambda ij: len(todo[ij[0]][2][ij[1]]))
        try:
            flat_vecs = embedder.embed([todo[i][2][j] for i, j in flat])
        except Exception as exc:                       # noqa: BLE001 — 出口统一翻译
            reason = redact(str(exc))[:300]
            try:
                for key, _, _, _ in todo:
                    store.record_reembed_failure(con, key, reason)
                _commit(con)
            except (sqlite3.Error, OSError) as db_exc:
                if con.in_transaction:
                    con.rollback()
                raise store.index_unavailable(db_exc) from db_exc
            stats["failed"] = len(todo)
            raise VectorError(
                f"重嵌失败（{len(todo)} 条已记录，队列保留）：{reason}",
                hint="确认模型可加载后重跑；失败次数见 CLI `agent-wechat vector-status`"
            ) from exc
        try:
            if len(flat_vecs) != len(flat):
                for key, _, _, _ in todo:
                    store.record_reembed_failure(con, key, "嵌入返回的向量数不足")
                _commit(con)
                raise VectorError(
                    f"嵌入返回的向量数不足（{len(flat_vecs)} != {len(flat)}）：本批未写入",
                    hint="重跑一次即可（队列行还在）；反复出现请检查 embedder")
        except (sqlite3.Error, OSError) as db_exc:
            if con.in_transaction:
                con.rollback()
            raise store.index_unavailable(db_exc) from db_exc
        per: list[list[Sequence[float]]] = [[] for _ in todo]
        for (i, j), v in sorted(zip(flat, flat_vecs), key=lambda p: p[0]):
            per[i].append(v)
        vecs = per                                     # vecs[i] = 第 i 条的 [主向量, 分段 1, …]
        if flat_vecs and len(flat_vecs[0]) != store.VECTOR_DIM:
            raise VectorError(
                f"嵌入模型维度 {len(flat_vecs[0])} 与索引库的 {store.VECTOR_DIM} 不一致："
                "换模型后必须重建索引",
                hint="用 rebuild=True 重建（DDL 会按新维度建表）")
        try:
            # **写之前在写锁下复查**（与 `_build_account.write()` 同一判据）：上面那些读不在任何
            # 锁里，嵌入又要几秒——`purge --chat` 在这段窗口里删完的话，不复查就把被删会话的
            # 向量（`preview` 列是正文）写回去，此后没有任何东西会清它。按 (id, msg_key) 对判：
            # 消息没了的 id 可能已被新消息复用，所以只作废队列行、不碰那个 id 的向量。
            con.execute("BEGIN IMMEDIATE")
            alive = _alive_ids(con, [(row["id"], key) for key, row, _, _ in todo])
            live: list[tuple[tuple[str, Mapping, tuple[str, ...], str], list[Sequence[float]],
                             sqlite3.Row]] = []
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
            for (key, row, _texts, preview), v, cur in live:
                _write_vec(con, row, v[0], preview=preview, chunk_vecs=v[1:])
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
    """索引新鲜度：模型、水位线、队列深度、失败次数，以及每个账号的 ANN 状态（`ann_overview`）。
    **只读**（不建表、不加载扩展）。"""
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
    out["ann"] = ann_overview(con, account)
    return out


# ---------- KNN 查询 ----------

_SELECT_MSGS = ("SELECT " + (
    messages.column_list("id", "msg_key", "chat_id", "shard", "local_id", "ts",
                         "msg_type", "sender_id", prefix="m.")
    + f", {store.SENDER_EXPR} AS sender_name, "
    + messages.column_list("is_self", "content", "media_hint", prefix="m.")
    + f", m.{messages.SOURCE_GONE_COLUMN}")
    + f" FROM messages m {store.SENDER_JOIN} WHERE m.id IN ({{ph}})")


STALE_CAPABILITY = "semantic_stale"
_STALE_PROBE = 1000        # 数「水位线之后还没扫过的消息」最多数到这么多（只为说一句「落后了」，不求精确）


def _stale_note(con: sqlite3.Connection, account: str) -> dict | None:
    """向量索引没跟上消息库时的降级说明：水位线之后还有没扫过的消息（导出之后没再构建向量），或有内容变更
    还在重嵌队列里。语义一路只认已嵌入的向量，这些消息关键词能搜到、语义搜不到——不说的话这与「语义上不相关」
    长得一样。`unscanned` 里含将被跳过的非文本消息（水位线按扫描位置推进，扫过才算）；数到
    `_STALE_PROBE` 为止。探针读失败（库忙等）只是不出说明、返回 None。"""
    try:
        unscanned = con.execute(
            "SELECT count(*) FROM (SELECT 1 FROM messages WHERE account=? AND id>? LIMIT ?)",
            (account, _vector_watermark(con, account), _STALE_PROBE)).fetchone()[0]
        queued = store.reembed_queue_stats(con, account)["pending"]
    except sqlite3.Error:
        return None          # 只是附带的说明：探针读不出来就不出说明，别让语义检索整条路跟着不可用
    if not unscanned and not queued:
        return None
    what = []
    if unscanned:
        what.append(f"{unscanned}{'+' if unscanned >= _STALE_PROBE else ''} 条较新的消息还没有向量")
    if queued:
        what.append(f"{queued} 条消息的内容变了、向量待重新嵌入")
    return {"capability": STALE_CAPABILITY,
            "effect": "向量索引落后于消息库：" + "；".join(what)
                      + "——语义结果可能缺最近的消息（关键词一路不受影响）；"
                        "运行一次向量构建（build_vector_index）即可补齐"}


def _check_max_distance(value: object) -> None:
    """`max_distance` 必须是 cosine 距离取值范围内的有限数；None = 用默认上限。"""
    if value is None:
        return
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not 0 <= value <= MAX_DISTANCE):
        raise SearchInputError(
            f"max_distance 无效：{value!r}",
            hint=f"max_distance 是 cosine 距离的上限，取 0–{MAX_DISTANCE:g} 之间的有限数"
                 f"（越小越严格，0 只留与查询完全同向的）；不传则用默认上限 {DEFAULT_MAX_DISTANCE:g}，"
                 f"传 {MAX_DISTANCE:g} 等于不过滤")


def _capped_hint() -> str:
    """补取到了 `K_MAX` 仍不够一页时的说明。"""
    return (f"语义检索最多只看最相近的 {K_MAX} 条候选（sqlite-vec 的 k 硬上限），其中大部分被"
            "时间窗、已销毁消息或拒读会话等条件滤掉了，结果因此不足所要的条数；限定会话（contact）"
            "或收窄时间窗能让候选落在要找的范围里，找原话可改用关键词检索")


def _budget_hint() -> str:
    """补取到了耗时预算（`REFETCH_BUDGET_S`）仍不够一页时的说明——与 `_capped_hint` 区分开：
    这里不是候选取尽了，是这一次不再接着取。"""
    return (f"候选大多被时间窗、已销毁消息或拒读会话等条件滤掉，补取候选到了单次检索的耗时上限"
            f"（约 {REFETCH_BUDGET_S:g} 秒）就停了，结果因此不足所要的条数（已给出的都是对的、顺序"
            "不变；机器忙时深页可能比空闲时短）；收窄时间窗或限定会话（contact）能让候选落在要找的"
            "范围里，找原话可改用关键词检索")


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
    # 不剔就会返回 `get_context` 已报「已销毁」的消息。按消息判（同 `readable.not_tombstoned`），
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
            **messages.group_sender(m["chat_id"], m["sender_id"]),
            "is_self": bool(m["is_self"]), "content": m["content"],
            "media_hint": m["media_hint"], "msg_key": m["msg_key"],
            "distance": distance,
            messages.SOURCE_GONE_COLUMN: m[messages.SOURCE_GONE_COLUMN]}))
    return hits


def _vec_tables(con: sqlite3.Connection) -> tuple[str, ...]:
    """存向量的表：主向量，加上（有的话）长转发的分段。`vector.connect()` 的连接上分段表恒在；只读打开、
    还没升到 vector scope v4 的真实库（`scripts/ann_bench.py`）上没有它，按没有分段处理。"""
    return ("vec_messages", "vec_chunks") if store.has_table(con, "vec_chunks") else ("vec_messages",)


# 精确 KNN 最多下推这么多条拒读条件（`acct_chat != ?`），再多就取回之后过滤（见 `_exact_candidates`）
_DENY_PUSHDOWN_MAX = 8


def _exact_candidates(con: sqlite3.Connection, qvec: bytes, k: int, *, account: str,
                      chat_id: str | None,
                      scope: ReadScope) -> tuple[list[tuple[int, float]], bool]:
    """sqlite-vec 精确 KNN 的候选 (msg_rowid, 距离)，按 (距离, rowid) 升序、每条消息一次（取它最近的那个
    向量）。第二个返回值：有一张表取满了 k（加大 k 后面可能还有）。

    主向量（`vec_messages`）与长转发的分段（`vec_chunks`）各取前 k 个。分段表的前 k 名可能被一条长转发
    的几十段占满，所以两边直接合并并不是「前若干条消息」：取满了 k 的那张表，没取到的向量距离都不小于
    它的第 k 名。于是只返回距离**不超过**两张表里取满了的那几个第 k 名中最小的那个（`edge`）的消息——
    严格小于 `edge` 的那些就是全部向量里离得最近的消息、距离也是各自最近的那个，与 k 无关；恰好等于
    `edge` 的交给 `semantic_search` 的同距规则（留到下一轮整批进）。两张表都没取满时全部返回。

    读取范围（`scope`）：限定会话时不下推（入口已拒读；点名的就是被拒的则返回空）。
    全局时只看本账号确实有消息的那几个，不超过 `_DENY_PUSHDOWN_MAX` 个就每个一条 `acct_chat != ?` 下推，
    多了改成取回之后在这里滤掉（同 ANN 路径）——sqlite-vec 0.1.9 的 KNN 约束一多（实测约 14 条 `!=`
    起，且不单调）就报 `unable to use function MATCH in the requested context`。滤掉的只是候选，`edge`
    仍按取回的第 k 名算，所以留下的照样是不拒读的向量里最近的那些；不够一页由调用方加大 k 补取。"""
    where = " AND account = ?"
    args: list = [account]
    denied: set[str] = set()                            # 取回之后再滤的分区键
    if chat_id:
        # 特判 reader 的 "md5:<hex>" 退化 id（见 messages.chat_md5），
        # 否则该会话永远过滤不到任何消息（静默返回空）
        if not scope.allows(chat_id):
            return [], False
        where += " AND acct_chat = ?"
        args.append(messages.acct_chat(account, messages.chat_md5(chat_id)))
    else:
        denied = {messages.acct_chat(account, m) for m in scope.denied_md5 if con.execute(
            "SELECT 1 FROM messages WHERE account = ? AND chat_md5 = ? LIMIT 1",
            (account, m)).fetchone()}
        if len(denied) <= _DENY_PUSHDOWN_MAX:
            # 不能写成 `NOT IN`：实测 sqlite-vec 对分区键的 `NOT IN` 静默返回空集，`!=` 才对
            for p in sorted(denied):
                where += " AND acct_chat != ?"
                args.append(p)
            denied = set()
    best: dict[int, float] = {}
    edge = math.inf
    for table in _vec_tables(con):
        got = con.execute(f"SELECT msg_rowid, distance, acct_chat FROM {table} "
                          "WHERE embedding MATCH ? AND k = ?" + where, [qvec, k, *args]).fetchall()
        for mid, d, part in got:
            if d < best.get(mid, math.inf) and part not in denied:
                best[mid] = d
        if len(got) == k:
            edge = min(edge, max(r[1] for r in got))
    rows = sorted(((m, d) for m, d in best.items() if d <= edge), key=lambda r: (r[1], r[0]))
    return rows, edge != math.inf


# ---------- 近似近邻（ANN，usearch）候选层 ----------

ANN_NOTE_CAPABILITY = "semantic_ann"
_ANN_REBUILD = "重新构建一次向量索引（CLI `vector-build` / MCP `build_vector_index`）"


class AnnReason(NamedTuple):
    """ANN 不可用的原因：`head` 是出了什么事，`fix` 是怎么办。分开存，接「上次刷新失败」时只换
    后半句，不必从拼好的中文里拆。对外（降级说明、vector-status）一律用 `str()`。"""
    head: str
    fix: str

    def __str__(self) -> str:
        return f"{self.head}：{self.fix}"


def _rebuild(head: str, verb: str = "重建") -> AnnReason:
    return AnnReason(head, f"{_ANN_REBUILD}即会{verb}")


ANN_MISSING = _rebuild("该账号的近似索引还没建", "生成")

# ANN 文件的状态（`_ann_status`；`vector-status` 的 `ann.accounts[].state` 原样给出）
ANN_PRESENT = "present"
ANN_STALE = "stale"
ANN_ABSENT = "missing"
ANN_INVALID = "invalid"
ANN_BELOW_THRESHOLD = "below_threshold"


def usearch_installed() -> bool:
    """usearch 装没装（只查元数据，不导入）。"""
    return importlib.util.find_spec("usearch") is not None


def ann_dir() -> pathlib.Path:
    """ANN 文件目录，与 index.db 同在数据目录下。**调用时求值**（测试会重定向 HOME_DIR）。"""
    return private.home_path("vector_ann")


def ann_files(account: str) -> tuple[pathlib.Path, pathlib.Path]:
    """该账号的 (索引文件, 元数据文件)。文件名取账号名的 md5：免去对账号目录名转义。"""
    h = hashlib.md5(account.encode()).hexdigest()
    return ann_dir() / f"{h}.usearch", ann_dir() / f"{h}.json"


def ann_delta_files(account: str) -> tuple[pathlib.Path, pathlib.Path]:
    """该账号的 (增量索引文件, 增量元数据文件)：与主文件同前缀（`_ann_all_files` 一并收得到）。"""
    idx, _ = ann_files(account)
    return idx.with_name(f"{idx.stem}.delta.usearch"), idx.with_name(f"{idx.stem}.delta.json")


def _ann_all_files(account: str) -> list[pathlib.Path]:
    """该账号名下的全部 ANN 文件（主文件、增量），含写到一半被打断留下的临时文件。目录进不去、或它是断开的
    链接（外置盘没插）时抛 `OSError`：那时答「一个都没有」，销毁后的核查会当成已经删干净。"""
    idx, _ = ann_files(account)
    try:
        names = os.listdir(ann_dir())
    except (FileNotFoundError, NotADirectoryError):
        link = strictfs.broken_link(ann_dir())
        if link is None:
            return []
        raise OSError(errno.ENOENT, "近似索引目录现在够不着（断开的链接，外置盘没插？）", str(link)) from None
    return sorted(ann_dir() / n for n in names if n.startswith(f"{idx.stem}."))


def drop_ann(account: str) -> None:
    """删掉该账号的全部 ANN 文件（不在也算成功）。元数据先删：中途失败时剩下的索引文件没有
    元数据，读侧按「不存在」处理，不会被当成可用的。"""
    private.refuse_container_write(ann_dir(), what="近似索引目录")
    idx, meta = ann_files(account)
    didx, dmeta = ann_delta_files(account)
    meta.unlink(missing_ok=True)
    dmeta.unlink(missing_ok=True)
    idx.unlink(missing_ok=True)
    didx.unlink(missing_ok=True)
    for p in _ann_all_files(account):
        p.unlink(missing_ok=True)


def _state_token(con: sqlite3.Connection, account: str) -> str | None:
    if not store.has_table(con, "vector_state"):
        return None
    row = con.execute("SELECT token FROM vector_state WHERE account=?", (account,)).fetchone()
    return row[0] if row else None


def _state_vectors(con: sqlite3.Connection, account: str) -> int | None:
    """`vector_state.vectors`：该账号当前的向量数（写向量时随增减，构建末尾核对）；没数过为 None。"""
    if not store.has_table(con, "vector_state"):
        return None
    row = con.execute("SELECT vectors FROM vector_state WHERE account=?", (account,)).fetchone()
    return row[0] if row else None


def _account_has_vectors(con: sqlite3.Connection, account: str) -> bool:
    """该账号有没有向量（`vector_state`）。写向量时建行，构建末尾给每个目标账号核对出一行（一条都没有
    的记 0）。账号没有这一行：整张表空着、或它有水位线（旧版本建的向量，表是后来才有的——别的账号先
    有了行，它还没轮到构建）= 说不清，按有算（全库已判非空）；都不是 = 它一条向量都没写过。
    `vectors` 为 NULL（建了行、还没数过）同样按有算。"""
    if not store.has_table(con, "vector_state"):
        return True
    row = con.execute("SELECT vectors FROM vector_state WHERE account=?", (account,)).fetchone()
    if row is not None:
        return row[0] is None or row[0] > 0
    return (con.execute("SELECT 1 FROM vector_state LIMIT 1").fetchone() is None
            or _vector_watermark(con, account) > 0)


def _ann_row(con: sqlite3.Connection, account: str) -> sqlite3.Row | tuple | None:
    """`vector_ann` 里该账号的 (gen, seq, built_at, error, error_at)；表或行不在为 None。"""
    if not store.has_table(con, "vector_ann"):
        return None
    return con.execute("SELECT gen, seq, built_at, error, error_at FROM vector_ann WHERE account=?",
                       (account,)).fetchone()


# (路径, mtime_ns, 大小) → 该文件内容的 sha256。每个进程对同一份文件只算一次（63.5 万向量的文件
# 约 400 MB，sha256 约 0.2 s）；文件被原子替换后 mtime / 大小 / inode 都变，自然重算。
_ANN_VERIFIED: dict[tuple[str, int, int], str] = {}
_ANN_VERIFIED_LOCK = threading.Lock()


def _file_sha256(p: pathlib.Path) -> str:
    """流式算整份文件的 sha256（不整份读进内存）。选 sha256 而不是 blake2b：OpenSSL 在 Apple
    芯片上走硬件指令，400 MB 实测 0.18 s，blake2b 0.35 s。"""
    with open(p, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _stat_key(p: pathlib.Path) -> tuple[str, int, int]:
    st = p.stat()
    return str(p), st.st_mtime_ns, st.st_size


def _verify_ann_file(idx: pathlib.Path, info: Mapping) -> AnnReason | None:
    """索引文件的内容与元数据记的 sha256 是否一致：一致返回 None，否则返回原因。

    为什么必须验：usearch 的 `restore` 只读头部，同样大小、中段被改坏的文件照样载入成功，随后
    `search` 在 C++ 里越界访问、整个进程段错误（实测）——降级说明根本来不及给。按 (路径, mtime,
    大小) 缓存算出来的摘要，一个进程里同一份文件只读一遍。"""
    want = info.get("sha256")
    if not isinstance(want, str):
        return _rebuild("近似索引的元数据缺校验和")
    try:
        key = _stat_key(idx)
        with _ANN_VERIFIED_LOCK:
            got = _ANN_VERIFIED.get(key)
        if got is None:
            got = _file_sha256(idx)
            with _ANN_VERIFIED_LOCK:
                _ANN_VERIFIED[key] = got
    except OSError as exc:
        return _rebuild(f"近似索引文件读不了：{redact(str(exc))}")
    if got != want:
        return _rebuild("近似索引文件校验不符（内容已损坏或被改动）")
    return None


class AnnState(NamedTuple):
    """`_ann_status` 的结论。`main` / `delta` 是读得了、对得上的元数据（没有增量时 `delta` 为 None）；
    `head` 是最近写的那一份（有增量就是增量）——token、gen、seq 都看它。"""
    main: dict | None
    delta: dict | None
    state: str
    why: AnnReason | None

    @property
    def head(self) -> dict | None:
        return self.delta if self.delta is not None else self.main


def _file_size(p: pathlib.Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return -1


def _read_meta(p: pathlib.Path) -> dict | None:
    """读一份元数据；不存在为 None，读不了 / 不是 JSON 对象抛 ValueError。"""
    try:
        info = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ValueError(str(exc)) from exc
    if not isinstance(info, dict):
        raise ValueError("不是 JSON 对象")
    return info


def _ann_status(con: sqlite3.Connection, account: str) -> AnnState:
    """该账号 ANN 文件的状态：

    - `present`：主文件（与增量，若有）的模型 / 维度 / 格式与本版本一致、文件大小对得上、增量是
      建在**这一份**主文件上的（`base_gen`），最近写的那一份记的 token 等于 `vector_state` 里该账号的
      当前 token（向量每增删一次 token 就换），可以用；
    - `stale`：文件本身完好，只是写好之后向量有增删（元数据照样返回：增量刷新拿它当底子）；
    - `missing`：没有主文件的元数据；`invalid`：元数据读不了、别的模型或格式、文件大小不对、
      增量与主文件对不上。

    **不读索引本身、不验 sha256**（那要读整份文件）：用之前另由 `_verify_ann_file` 验。"""
    idx, meta_path = ann_files(account)
    didx, dmeta_path = ann_delta_files(account)
    try:
        info = _read_meta(meta_path)
    except ValueError:
        return AnnState(None, None, ANN_INVALID, _rebuild("近似索引的元数据读不了"))
    if info is None:
        return AnnState(None, None, ANN_ABSENT, ANN_MISSING)
    if info.get("format") != ANN_FORMAT or info.get("model") != MODEL_ID or info.get("dim") != DIM:
        return AnnState(None, None, ANN_INVALID, _rebuild("近似索引由别的模型或格式建成"))
    if _file_size(idx) != info.get("bytes"):
        return AnnState(None, None, ANN_INVALID, _rebuild("近似索引文件不完整"))
    try:
        delta = _read_meta(dmeta_path)
    except ValueError:
        return AnnState(None, None, ANN_INVALID, _rebuild("近似索引的增量元数据读不了"))
    if delta is not None and (
            delta.get("format") != ANN_DELTA_FORMAT or delta.get("model") != MODEL_ID
            or delta.get("dim") != DIM or delta.get("base_gen") != info.get("gen")
            or not isinstance(delta.get("tombstones"), list)
            or _file_size(didx) != delta.get("bytes")):
        return AnnState(None, None, ANN_INVALID, _rebuild("近似索引的增量部分不完整或与主文件对不上"))
    token = _state_token(con, account)
    head = delta if delta is not None else info
    if token is None or head.get("token") != token:
        return AnnState(info, delta, ANN_STALE, _rebuild("近似索引已过期（建好之后向量有增删）", "刷新"))
    return AnnState(info, delta, ANN_PRESENT, None)


def _verify_ann(st: AnnState, account: str) -> AnnReason | None:
    """主文件与增量（若有）的 sha256 都对得上返回 None，否则返回原因（`_verify_ann_file`）。"""
    if st.main is None:
        return ANN_MISSING
    bad = _verify_ann_file(ann_files(account)[0], st.main)
    if bad is None and st.delta is not None:
        bad = _verify_ann_file(ann_delta_files(account)[0], st.delta)
    return bad


def ann_residue(con: sqlite3.Connection, account: str) -> list[pathlib.Path]:
    """可能装着**已删向量**的 ANN 文件：临时残片，以及与当前向量状态对不上的索引 / 增量 / 元数据。
    `purge --chat` 的核查用它（ANN 里是 int8 量化后的向量，属于被删内容的派生物）。"""
    st = _ann_status(con, account)
    keep: set[pathlib.Path] = set()
    if st.state == ANN_PRESENT:
        keep.update(ann_files(account))
        if st.delta is not None:                       # 没有增量元数据时留下的增量文件是孤儿
            keep.update(ann_delta_files(account))
    return [p for p in _ann_all_files(account) if p not in keep]


def ann_holds_removed(con: sqlite3.Connection, account: str, chat_id: str) -> bool:
    """近似索引里是不是还有这个会话**已经作废**的向量：撤回、改写之后向量当场从 sqlite-vec 删掉，主文件里的
    那一份要等合并才清，期间只记着墓碑（消息的 rowid）。`ann_residue` 不算它——文件本身没过期。
    要在删消息行之前问：行没了，就对不上墓碑是谁的。"""
    st = _ann_status(con, account)
    if st.delta is None or not st.delta["tombstones"]:
        return False
    ident = messages.ChatIdentity.of(account, chat_id)
    return not {r[0] for r in con.execute(
        f"SELECT id FROM messages WHERE account=? AND {ident.messages_where}",
        ident.messages_args)}.isdisjoint(st.delta["tombstones"])


def _ann_note(why: str | AnnReason) -> dict:
    return {"capability": ANN_NOTE_CAPABILITY,
            "effect": f"全局语义检索没用上近似索引（{why}）；本次改走精确扫描，结果完整、只是更慢"}


def _with_last_error(con: sqlite3.Connection, account: str, why: AnnReason) -> str:
    """ANN 不可用时，若上一次刷新失败过，把失败原因（已脱敏）接在说明里——只说「还没建」会让人
    以为重跑构建就好，而它其实每次都在同一处失败。"""
    row = _ann_row(con, account)
    if row is None or not row[3]:
        return str(why)
    head = "近似索引上次构建失败" if why == ANN_MISSING else why.head + "；上次刷新失败"
    return f"{head}：{row[3]}；修好后{_ANN_REBUILD}会重试"


class AnnSet:
    """查询用的近似索引：主文件（mmap 只读）+ 增量（小，可无）+ 墓碑（主文件里已作废的 rowid：
    建好主文件之后被删或重嵌的行）。主文件里墓碑行的旧向量还在，命中一律丢掉；重嵌过的行的当前向量
    在增量里。距离之后一律回 sqlite-vec 精确重算，所以这里只决定「看哪些行」。"""

    def __init__(self, main: Any, delta: Any | None = None,
                 tombstones: Collection[int] = ()) -> None:
        self.main = main
        self.delta = delta if delta is not None and len(delta) else None
        self.tombstones = frozenset(tombstones)

    def candidates(self, query: Any, want: int) -> list[tuple[list[int], bool]]:
        """两个来源（主文件、增量）各取最多 `want` 个候选（主文件的去掉墓碑），**分开**返回，每个来源
        一项 (rowid 列表, 这个来源是否还有没取的)。分开是因为各来源取到了多远互不相干（见
        `_ann_candidates`），混成一批就说不清了。

        要的就是整个索引时改用暴力扫（`exact=True`）：图搜索不保证走到每个节点，而「取尽了」要据此
        成立。门槛之上 `want` ≤ 8192 远小于主文件条数，生产上主文件走不到这一支（增量小，常走到）。"""
        out: list[tuple[list[int], bool]] = []
        for ix, drop in ((self.main, self.tombstones), (self.delta, frozenset())):
            if ix is None:
                continue
            n = min(want, len(ix))
            keys = [] if not n else [
                k for k in (int(x) for x in ix.search(query, n, exact=n >= len(ix)).keys)
                if k not in drop]
            out.append((keys, n < len(ix)))
        return out


def _restore_view(p: pathlib.Path, info: Mapping) -> Any:
    """以 mmap 只读打开一份已验过 sha256 的索引文件，核对维度、条数，以及验完到打开之间没被换掉。

    「没被换掉」：打开前后的 (路径, mtime, 大小) 相同，且正是 `_verify_ann_file` 验过、摘要等于元数据
    记的那一份（查它按同一个键记下的摘要）。只比打开前后不够——验完到打开前之间被换掉的发现不了。"""
    before = _stat_key(p)
    from usearch.index import Index
    # expansion_search 是运行期参数、不随文件保存，载入时显式给
    ix = Index.restore(str(p), view=True, expansion_search=ANN_EXPANSION_SEARCH)
    if ix is None or ix.ndim != DIM:
        raise ValueError("不是本模型维度的索引")
    with _ANN_VERIFIED_LOCK:
        verified = _ANN_VERIFIED.get(before)
    if _stat_key(p) != before or verified is None or verified != info.get("sha256"):
        # 验完到载入之间文件被换了（另一条构建刚写完）：载入的不是验过的那份，这次不用
        raise ValueError("近似索引正在被刷新")
    if len(ix) != info.get("count"):
        raise _CountMismatch(len(ix), info.get("count"))
    return ix


class _CountMismatch(ValueError):
    def __init__(self, got: int, want: object) -> None:
        super().__init__(f"近似索引的条数（{got}）与元数据记的（{want}）对不上")


def _ann_for(con: sqlite3.Connection, account: str, embedded: int) -> tuple[Any, dict | None]:
    """全局查询该不该、能不能走 ANN：返回 (`AnnSet`, None) 或 (None, 降级说明 | None)。

    向量数取 `vector_state.vectors`（写向量时随增减、构建末尾核对，跌破门槛立刻反映出来）；
    没数过（旧版本建的、还没跑过构建）才拿全库总数当上界。门槛以下不提示任何东西。"""
    n = _state_vectors(con, account)
    if n is None:
        n = embedded
    if n < ANN_MIN_VECTORS:
        return None, None
    if not usearch_installed():
        return None, _ann_note(
            f"向量数已达 {ANN_MIN_VECTORS} 条，但没装近似索引组件 usearch：`uv sync --extra semantic`"
            f"（全局命令用 `uv tool install --editable '<仓库路径>[semantic]'`）后{_ANN_REBUILD}")
    st = _ann_status(con, account)
    if st.state != ANN_PRESENT or st.main is None:
        return None, _ann_note(_with_last_error(con, account, st.why or ANN_MISSING))
    bad = _verify_ann(st, account)
    if bad:
        return None, _ann_note(bad)
    try:
        main = _restore_view(ann_files(account)[0], st.main)
        delta = (_restore_view(ann_delta_files(account)[0], st.delta)
                 if st.delta is not None else None)
    except _CountMismatch as exc:
        return None, _ann_note(f"{exc}：{_ANN_REBUILD}即会重建")
    except Exception as exc:                            # noqa: BLE001 — 第三方异常统一降级
        return None, _ann_note(f"近似索引读取失败：{redact(str(exc))}；{_ANN_REBUILD}即会重建")
    return AnnSet(main, delta, st.delta["tombstones"] if st.delta is not None else ()), None


AnnCache = dict[int, "tuple[float, str, str, int] | None"]


def _ann_candidates(con: sqlite3.Connection, ann: AnnSet, query_vec: Sequence[float], qvec: bytes,
                    k: int, *, account: str, scope: ReadScope,
                    cache: AnnCache | None = None) -> tuple[list[tuple[int, float]], bool]:
    """ANN（主文件 + 增量，去掉墓碑，见 `AnnSet.candidates`）各取 k × `ANN_OVERFETCH` 个 rowid，回
    `vec_messages` 用 sqlite-vec 的 `vec_distance_cosine`（与 KNN 的 `distance` 同一个函数，实测逐位
    相等）精确重算距离，按账号与读取范围过滤，按 (距离, rowid) 升序返回次序已经定得下来的那些。ANN
    只决定「看哪些行」，返回的距离与精确路径完全一致；ANN 里有、表里已经没有的行自然被丢掉。

    **不变式**：一个来源还有没取的时，它没取的行离查询都不比它这一轮取到的最远那个近（近似检索下是
    近似成立）。所以只返回距离不超过 `edge`（各个未取尽来源取到的最远距离里最小的那个）的消息，更远的
    可能排在某个还没取到的行后面，留到下一轮（k 翻倍）再给。取尽的来源不限制 `edge`，都取尽了就全部
    返回。两个来源不能混着看最远距离：增量很小，它取到的最远一个几乎总是很远，拿它当「已经看到多远」
    会让主文件里没取到的近处命中再也不被取。
    - 「取到的最远距离」在账号 / 读取范围过滤**之前**算：被滤掉的行同样说明这个来源取到了多远。
    - 表里已经没有的行说明不了距离。未取尽的来源这一轮一个现存行都没取到（全是墓碑或刚被删掉的）时，
      说不出它取到了多远，`edge` 取负无穷：这一轮什么都不给，由调用方接着取。
    - 恰好等于 `edge` 的直接给，不像精确路径那样留到下一轮：这条路径的 k 序列与 offset / limit 无关，
      各页走同一串批次，等距的行分在两批里也不重不漏、距离不倒退。

    `cache`（ANN 键 → (距离, acct_chat, account, msg_rowid) 或 None）跨轮复用：补取时 k 翻倍，前一轮
    点查过的行不再查一遍（此前每轮从头查，窄时间窗的全局检索要查上万次、2–5 s）。

    长转发的分段向量也在 ANN 里（键 ≥ `CHUNK_KEY_BASE`，回 `vec_chunks` 点查），命中归到它的消息：每条
    消息只出现一次，取这一轮取到的它的向量里最近的那个。

    第二个返回值：加大 k 可能多出候选（ANN 还有没取的）。"""
    import numpy as np
    cache = {} if cache is None else cache
    sources = ann.candidates(np.asarray(query_vec, dtype=np.float32), k * ANN_OVERFETCH)
    denied = {messages.acct_chat(account, m) for m in scope.denied_md5}
    best: dict[int, float] = {}
    edge = math.inf
    for keys, unfetched in sources:
        reach = -math.inf                               # 这个来源这一轮取到的最远距离
        for key in keys:
            if key not in cache:
                # 逐条按主键取，**不能**写成 `msg_rowid IN (...)`：sqlite-vec 0.1.9 对 IN 不下推，规划成
                # 整表扫描（EXPLAIN：`INDEX 0:1`），50 万向量上取 60 行要 ~280 ms；`=` 是点查
                # （`INDEX 1:2`），每行 ~0.35 ms（scripts/ann_bench.py 实测）。
                if key >= CHUNK_KEY_BASE:
                    r = con.execute(
                        "SELECT vec_distance_cosine(embedding, ?), acct_chat, account, msg_rowid "
                        "FROM vec_chunks WHERE chunk_rowid = ?", (qvec, key)).fetchone()
                else:
                    r = con.execute(
                        "SELECT vec_distance_cosine(embedding, ?), acct_chat, account, msg_rowid "
                        "FROM vec_messages WHERE msg_rowid = ?", (qvec, key)).fetchone()
                cache[key] = (r[0], r[1], r[2], r[3]) if r is not None else None
            c = cache[key]
            if c is None:
                continue
            reach = max(reach, c[0])
            if c[2] == account and c[1] not in denied and c[0] < best.get(c[3], math.inf):
                best[c[3]] = c[0]
        if unfetched:
            edge = min(edge, reach)
    rows = sorted(((m, d) for m, d in best.items() if d <= edge), key=lambda r: (r[1], r[0]))
    return rows, any(unfetched for _, unfetched in sources)


def _recount_vectors(con: sqlite3.Connection, accounts: Sequence[str], total: int) -> dict[str, int]:
    """构建末尾核对各账号的向量数（`vector_state.vectors`），返回 {账号: 向量数}（含 `accounts`）。

    平时靠写向量时的增减维护（`store.record_vector_changes`），这里只核对：各账号之和等于两张向量表的
    总行数（`total`，构建本来就要数）且没有没数过的（NULL）就直接用；否则整表按账号重数一遍（vec0 上按
    account 过滤的 count 是整表扫描，50 万向量约 1.6 s，所以不每个账号各数一次）。此前只有刷新 ANN
    时才记、低于门槛的那一支还直接返回——跌破门槛后计数停在旧值，查询侧永远说「近似索引还没建」。"""
    known = dict(con.execute("SELECT account, vectors FROM vector_state").fetchall())
    if None not in known.values() and sum(known.values()) == total:
        # 一条向量都没有的目标账号也记一行 0：`_account_has_vectors` 据「没有行」判旧库（看水位线），
        # 消息全不可嵌入的账号水位线同样 > 0，没有这一行会被当成有向量
        for acct in set(accounts) - known.keys():
            con.execute("INSERT OR IGNORE INTO vector_state(account, token, vectors) VALUES (?, ?, 0)",
                        (acct, secrets.token_hex(8)))
        _commit(con)
        return {a: known.get(a, 0) for a in {*known, *accounts}}
    counts: dict[str, int] = {}
    for t in ("vec_messages", "vec_chunks"):                # 向量数 = 主向量 + 长转发的分段
        for a, n in con.execute(f"SELECT account, count(*) FROM {t} GROUP BY account"):
            counts[a] = counts.get(a, 0) + n
    for acct in {*known, *accounts, *counts}:
        con.execute("INSERT INTO vector_state(account, token, vectors) VALUES (?, ?, ?) "
                    "ON CONFLICT(account) DO UPDATE SET vectors = excluded.vectors",
                    (acct, secrets.token_hex(8), counts.get(acct, 0)))
    _commit(con)
    return {a: counts.get(a, 0) for a in {*known, *accounts, *counts}}


def _refresh_ann(con: sqlite3.Connection, accounts: Sequence[str], total: int) -> None:
    """构建末尾核对这些账号的向量数，并刷新它们的 ANN（vector-build、sync 的向量阶段、重嵌队列的
    消费都经这里）。

    **尽力而为**：ANN 只是候选加速层，刷新失败不让整次构建失败——失败原因（已脱敏）记进
    `vector_ann.error`，查询侧退回精确检索时在 degraded 里带出它，`vector-status` 也显示。
    """
    try:
        counts = _recount_vectors(con, accounts, total)
    except (sqlite3.Error, errors.AgentWeChatError):     # 提交失败经 `_commit` 翻成 IndexUnavailable
        if con.in_transaction:
            con.rollback()
        counts = {}
    for acct in accounts:
        try:
            n = counts.get(acct)
            _refresh_ann_account(con, acct, _state_vectors(con, acct) if n is None else n)
        except Exception as exc:                       # noqa: BLE001 — 见 docstring
            if con.in_transaction:
                con.rollback()
            with contextlib.suppress(OSError):
                for p in (ann_files(acct)[0], ann_delta_files(acct)[0]):
                    _tmp_of(p).unlink(missing_ok=True)
            with contextlib.suppress(Exception):
                _set_ann_error(con, acct, redact(str(exc))[:300] or type(exc).__name__)


def _set_ann_error(con: sqlite3.Connection, acct: str, reason: str | None) -> None:
    """记下 / 清掉该账号上次刷新 ANN 的失败原因。"""
    con.execute("INSERT INTO vector_ann(account, error, error_at) VALUES (?, ?, ?) "
                "ON CONFLICT(account) DO UPDATE SET error=excluded.error, error_at=excluded.error_at",
                (acct, reason, int(time.time()) if reason else None))
    _commit(con)


def _forget_ann(con: sqlite3.Connection, acct: str) -> None:
    """该账号不再有 ANN（低于门槛 / 增量底子作废）：删文件、清变更日志与「代」、清失败原因。"""
    drop_ann(acct)
    store.reset_vector_changes(con, acct)
    con.execute("UPDATE vector_ann SET error=NULL, error_at=NULL WHERE account=?", (acct,))
    _commit(con)


def build_ann_index(con: sqlite3.Connection, acct: str, *,
                    connectivity: int | None = None,
                    expansion_add: int | None = None) -> tuple[str | None, Any, int]:
    """在**一个读快照**里读该账号的 token、变更日志位置与全部向量，建出内存里的 ANN，返回
    (token, 索引, seq)。只读，不写任何东西（`scripts/ann_bench.py` 也用它在只读打开的真实索引上量）。

    token 与向量同一快照：读的过程中别处写了向量，token 会变，建出来的文件对不上新 token、
    读侧按过期处理——宁可多一次精确检索，不拿一份缺行的 ANN 当新鲜的。seq 取快照里变更日志的
    最大序号：它之前的变更都已反映在读到的向量里，之后提交的序号必然更大（写锁串行分配）。
    参数只供基准扫参。"""
    import numpy as np
    from usearch.index import Index
    index = Index(ndim=DIM, metric="cos", dtype="i8",
                  connectivity=connectivity or ANN_CONNECTIVITY,
                  expansion_add=expansion_add or ANN_EXPANSION_ADD,
                  expansion_search=ANN_EXPANSION_SEARCH)
    con.execute("BEGIN")
    try:
        token = _state_token(con, acct)
        seq = _log_head(con)
        # 主向量与长转发的分段：键分别是 msg_rowid 与 chunk_rowid（区间不相交，见 `chunk_key`）
        for table in _vec_tables(con):
            pk = "chunk_rowid" if table == "vec_chunks" else "msg_rowid"
            cur = con.execute(f"SELECT {pk}, embedding FROM {table} WHERE account=?", (acct,))
            while batch := cur.fetchmany(ANN_ADD_BATCH):
                index.add(np.fromiter((r[0] for r in batch), dtype=np.uint64, count=len(batch)),
                          np.frombuffer(b"".join(r[1] for r in batch),
                                        dtype=np.float32).reshape(len(batch), DIM))
    finally:
        con.commit()                                    # 只读事务：结束快照
    return token, index, seq


def _log_head(con: sqlite3.Connection) -> int:
    """变更日志当前的最大序号（没有日志表或为空时 0）。"""
    if not store.has_table(con, "vector_changes"):
        return 0
    return con.execute("SELECT COALESCE(max(seq), 0) FROM vector_changes").fetchone()[0]


def _consolidation_due(main: Mapping, now: float | None = None) -> bool:
    """主文件不是今天（本地日期）合并 / 建成的：今天的第一次构建就把增量与墓碑并回主文件。

    这是「被删 / 被重嵌消息的量化向量在主文件里最多留多久」的上界之一（另一个是变动比例，见
    `ANN_DELTA_MAX_FRACTION`）：只要每天有一次构建（`sync` 的向量阶段按小时跑），残留不过一天。"""
    built = main.get("built_at")
    if not isinstance(built, int):
        return True
    return _date(built) != _date(int(time.time() if now is None else now))


def _counts_ok(st: AnnState, acct: str) -> bool:
    """主文件与增量（若有）以 mmap 打开后的条数都等于元数据记的（`_restore_view`）。"""
    try:
        if st.main is not None:
            _restore_view(ann_files(acct)[0], st.main)
        if st.delta is not None:
            _restore_view(ann_delta_files(acct)[0], st.delta)
    except Exception:                                   # noqa: BLE001 — 读不了 / 对不上都算不对
        return False
    return st.main is not None


def _ann_base(con: sqlite3.Connection, acct: str, st: AnnState) -> tuple[int, set[int]] | None:
    """现有文件能当增量刷新 / 合并的底子时返回 (底子的日志位置 seq, 已记的墓碑)，否则 None（整份重建）。

    条件：文件完好（过期或新鲜都行）；最近写的那一份（有增量就是增量）的 gen / seq 与 `vector_ann`
    登记的一致——日志从那以后没被整段清过（purge、按账号 / 整表重建都会把 gen 置空）；主文件与增量的
    sha256 都对得上。**不载入索引**：主文件只在合并时才读进内存。"""
    head = st.head
    if st.main is None or head is None or st.state not in (ANN_STALE, ANN_PRESENT):
        return None
    row = _ann_row(con, acct)
    if row is None or row[0] is None or row[0] != head.get("gen") or row[1] != head.get("seq"):
        return None
    if _verify_ann(st, acct) or not _counts_ok(st, acct):
        # 增量的内容不复用（每次从头建），但条数对不上说明这一对文件不可信：与主文件同一口径
        return None
    tomb = st.delta["tombstones"] if st.delta is not None else []
    return int(head["seq"]), {int(x) for x in tomb}


def _fetch_vectors(con: sqlite3.Connection, acct: str, ids: list[int]) -> dict[int, bytes]:
    """这些 ANN 键里**仍属于该账号**的向量（float32 blob）：消息 rowid 回 `vec_messages`、分段的键
    （≥ `CHUNK_KEY_BASE`）回 `vec_chunks`。少量逐条点查，多了按 IN 分块（理由见 `ANN_POINT_LOOKUP_MAX`）。"""
    out: dict[int, bytes] = {}
    for table, pk, keys in (("vec_messages", "msg_rowid", [i for i in ids if i < CHUNK_KEY_BASE]),
                            ("vec_chunks", "chunk_rowid", [i for i in ids if i >= CHUNK_KEY_BASE])):
        if len(keys) <= ANN_POINT_LOOKUP_MAX:
            for i in keys:
                r = con.execute(f"SELECT embedding, account FROM {table} WHERE {pk} = ?",
                                (i,)).fetchone()
                if r is not None and r[1] == acct:
                    out[i] = r[0]
            continue
        for s in range(0, len(keys), ANN_IN_CHUNK):
            chunk = keys[s:s + ANN_IN_CHUNK]
            out.update((r[0], r[1]) for r in con.execute(
                f"SELECT {pk}, embedding, account FROM {table} "
                f"WHERE {pk} IN ({','.join('?' * len(chunk))})", chunk) if r[2] == acct)
    return out


class _Changes(NamedTuple):
    """一个读快照里读到的「主文件建好之后变过什么」。"""
    token: str | None
    seq: int                       # 快照里变更日志的最大序号
    expected: int | None           # `vector_state.vectors`：该账号此刻的向量数
    changed: list[int]             # 主文件建好之后变过的全部 rowid（旧墓碑 ∪ 新日志），升序
    fresh: int                     # 其中来自底子之后的新日志的行数（0 = 这一轮没有新变化）
    vectors: dict[int, bytes]      # `changed` 里现存行的当前向量


def _read_changes(con: sqlite3.Connection, acct: str, base_seq: int, tomb: set[int],
                  max_changed: float) -> _Changes:
    """与 `build_ann_index` 同一纪律：token、日志位置、变过的行与它们的当前向量、向量数都在**一个
    读快照**里读，彼此一致。变过的行超过 `max_changed`（调用方要整份重建）就不读向量：一次大批
    新增（如 15 万条）的向量约 300 MB，读进来也是丢掉。"""
    con.execute("BEGIN")
    try:
        token = _state_token(con, acct)
        seq = _log_head(con)
        expected = _state_vectors(con, acct)
        new = {r[0] for r in con.execute(
            "SELECT DISTINCT msg_rowid FROM vector_changes WHERE account=? AND seq>? AND seq<=?",
            (acct, base_seq, seq))}
        changed = sorted(tomb | new)
        vectors = _fetch_vectors(con, acct, changed) if len(changed) <= max_changed else {}
    finally:
        con.commit()                                    # 只读事务：结束快照
    return _Changes(token, seq, expected, changed, len(new), vectors)


# 合并时补零用的临时键：消息 rowid 到不了 2^62、分段的键在 [2^62, 2^63)（`chunk_key`），都不会撞上
_SCRUB_KEY_BASE = 1 << 63


def _scrub_free_slots(index: Any) -> bool:
    """把索引里被删向量空出来的槽位**全部**写成零向量、再删掉；核实成功返回 True。

    usearch 的 `remove` 只打删除标记：槽位进空闲表、int8 向量原样留着，`save` 照样写进文件，直到之后
    的 `add` 复用它（实测，见 tests/test_ann_delta.py）。被删 / 被重嵌消息的量化向量是被删内容
    的派生物，不能留在文件里。做法：空闲槽位数 = 槽位总数（`stats.nodes`，含已删）− 现存条数；补那么多
    条零向量（int8 量化后是全零字节）——它们只会落进空闲槽位——再删掉。核实：补完之后槽位总数没变
    （没有另开新槽）且现存条数等于槽位总数（一个空闲槽位都不剩），删完槽位总数仍不变。核实不了
    （usearch 改了复用策略之类）返回 False，调用方改整份重建。"""
    import numpy as np
    nodes = index.stats.nodes
    free = nodes - len(index)
    if free <= 0:
        return free == 0
    keys = np.arange(_SCRUB_KEY_BASE, _SCRUB_KEY_BASE + free, dtype=np.uint64)
    index.add(keys, np.zeros((free, DIM), dtype=np.float32))
    filled = index.stats.nodes == nodes and len(index) == nodes
    index.remove(keys)
    return filled and index.stats.nodes == nodes


def _consolidate(acct: str, st: AnnState, ch: _Changes) -> Any | None:
    """把增量与墓碑并回主文件：整份读进内存，删掉墓碑行、加进变过的行的当前向量、空出来的槽位清零
    （`_scrub_free_slots`）。条数对不上或清零核实不了返回 None（调用方整份重建）。"""
    import numpy as np
    from usearch.index import Index
    try:
        index = Index.restore(str(ann_files(acct)[0]), view=False,
                              expansion_search=ANN_EXPANSION_SEARCH)
    except Exception:                                   # noqa: BLE001 — 读不了就整份重建
        return None
    if index is None or index.ndim != DIM or st.main is None or len(index) != st.main.get("count"):
        return None
    keys = np.asarray(ch.changed, dtype=np.uint64)
    present = keys[np.asarray(index.contains(keys), dtype=bool)] if len(keys) else keys
    if len(present):
        index.remove(present)
    if ch.vectors:
        add = sorted(ch.vectors)
        index.add(np.asarray(add, dtype=np.uint64),
                  np.frombuffer(b"".join(ch.vectors[i] for i in add), dtype=np.float32)
                  .reshape(len(add), DIM))
    if not _scrub_free_slots(index) or ch.expected is None or len(index) != ch.expected:
        return None
    return index


def _build_delta(acct: str, st: AnnState, ch: _Changes) -> Any | None:
    """按变过的行的当前向量建一份新的增量（每次从头建：增量里从不留被删行的向量）。主文件只以 mmap
    打开来数「墓碑里有几条在主文件里」，核对 主文件条数 − 其中的墓碑 + 增量条数 = 当前向量数；
    对不上返回 None（调用方整份重建）。"""
    import numpy as np
    from usearch.index import Index
    if st.main is None:
        return None
    try:
        main = _restore_view(ann_files(acct)[0], st.main)
    except Exception:                                   # noqa: BLE001 — 读不了就整份重建
        return None
    keys = np.asarray(ch.changed, dtype=np.uint64)
    in_main = int(np.count_nonzero(main.contains(keys))) if len(keys) else 0
    if ch.expected is None or len(main) - in_main + len(ch.vectors) != ch.expected:
        return None
    delta = Index(ndim=DIM, metric="cos", dtype="i8", connectivity=ANN_CONNECTIVITY,
                  expansion_add=ANN_EXPANSION_ADD, expansion_search=ANN_EXPANSION_SEARCH)
    if ch.vectors:
        add = sorted(ch.vectors)
        delta.add(np.asarray(add, dtype=np.uint64),
                  np.frombuffer(b"".join(ch.vectors[i] for i in add), dtype=np.float32)
                  .reshape(len(add), DIM))
    return delta


def _refresh_ann_account(con: sqlite3.Connection, acct: str, n: int | None) -> None:
    """按该账号当前的向量数 `n` 决定 ANN 的去留：低于门槛删掉（不建）；文件新鲜就不动（当天还没合并
    过的增量除外）；能在现有主文件上续就写增量或合并；否则整份重建。写完在写锁下登记这一代、裁掉已并入
    的变更日志。

    增量刷新的内存只是增量本身（主文件以 mmap 打开，只用来数墓碑）；合并才把主文件整份读进内存一次。"""
    if n is None:                                       # 数不出来（库读不了）：这一轮不动它
        return
    if n < ANN_MIN_VECTORS:
        # 先数后建：多账号时小账号此前也要整份建一遍 HNSW、再因为不够门槛扔掉
        _forget_ann(con, acct)
        return
    st = _ann_status(con, acct)
    if not usearch_installed():
        # 刷新不了：只防变更日志无限长——底子已经不能增量了，就连文件带日志一起作废
        if _incremental_pending_too_many(con, acct, st):
            _forget_ann(con, acct)
        return
    # 被 SIGKILL 的构建留下的 `<md5>.usearch.<pid>.tmp` / 元数据的 atomic_write 残片：只清死 pid 的
    for p in (*ann_files(acct), *ann_delta_files(acct)):
        private.sweep_stale_tmp(p)
    if st.state == ANN_PRESENT and (_verify_ann(st, acct) or not _counts_ok(st, acct)):
        # 同样大小、内容坏了（或元数据记的条数不对）、向量没增删：token 对得上、`_ann_status` 不验
        # sha256 与条数仍判 present。不在这里验，查询侧「重新构建一次即会重建」就永远不成立。
        # 坏底子不能增量，整份重建。
        st = AnnState(None, None, ANN_INVALID, None)
    if st.state == ANN_PRESENT and st.main is not None:
        row = _ann_row(con, acct)
        if row is not None and row[3]:
            _set_ann_error(con, acct, None)             # 文件是好的：先前记的失败已不成立
        if st.delta is None or not _consolidation_due(st.main):
            return
    if _state_token(con, acct) is None:
        store.bump_vector_state(con, acct)              # 旧版本建的向量还没有 token：先发一个
        _commit(con)
    if not _refresh_on_base(con, acct, st):
        token, index, seq = build_ann_index(con, acct)
        if len(index) < ANN_MIN_VECTORS or token is None:
            _forget_ann(con, acct)
            return
        gen = secrets.token_hex(8)
        _write_ann(index, acct, token=token, count=len(index), gen=gen, seq=seq, mode="full")
        _register_ann(con, acct, token=token, gen=gen, seq=seq)


def _refresh_on_base(con: sqlite3.Connection, acct: str, st: AnnState) -> bool:
    """在现有主文件上续：变过的行不多就写增量，多了或到了当天第一次就合并。做成了返回 True；
    底子不能用、变动太多、或核对不上返回 False（调用方整份重建）。"""
    base = _ann_base(con, acct, st)
    if base is None or st.main is None:
        return False
    size = st.main.get("count") or 0
    ch = _read_changes(con, acct, *base, ANN_INCREMENTAL_MAX_FRACTION * size)
    if ch.fresh == 0 and st.state != ANN_PRESENT:
        return False                    # 过期却没有日志可补 = 有不记日志的写入，不敢信
    if len(ch.changed) > ANN_INCREMENTAL_MAX_FRACTION * size:
        return False
    gen = secrets.token_hex(8)
    if len(ch.changed) > ANN_DELTA_MAX_FRACTION * size or _consolidation_due(st.main):
        index = _consolidate(acct, st, ch)
        if index is None or ch.token is None:
            return False
        _write_ann(index, acct, token=ch.token, count=len(index), gen=gen, seq=ch.seq,
                   mode="consolidated")
    else:
        delta = _build_delta(acct, st, ch)
        if delta is None or ch.token is None:
            return False
        _write_delta(delta, acct, token=ch.token, gen=gen, seq=ch.seq,
                     base_gen=st.main["gen"], tombstones=ch.changed)
    _register_ann(con, acct, token=ch.token, gen=gen, seq=ch.seq)
    return True


def _register_ann(con: sqlite3.Connection, acct: str, *, token: str, gen: str, seq: int) -> None:
    """写完文件后登记这一代、裁掉已并入的变更日志。

    写锁下核对 token 没变再登记：写文件期间 `purge --chat` 换了 token、删了文件，而我们的改名落在
    它之后时，留下的就是一份装着已删向量的旧 ANN——对不上就删（purge 的核查同样会报它）。
    别的写向量的路径都在构建锁里，与本函数不并发；所以这里换了 token 只可能是 purge。"""
    con.execute("BEGIN IMMEDIATE")
    try:
        if _state_token(con, acct) != token:
            con.rollback()
            drop_ann(acct)
            return
        con.execute("INSERT INTO vector_ann(account, gen, seq, built_at, error, error_at) "
                    "VALUES (?, ?, ?, ?, NULL, NULL) ON CONFLICT(account) DO UPDATE SET "
                    "gen=excluded.gen, seq=excluded.seq, built_at=excluded.built_at, "
                    "error=NULL, error_at=NULL", (acct, gen, seq, int(time.time())))
        con.execute("DELETE FROM vector_changes WHERE account=? AND seq<=?", (acct, seq))
        _commit(con)
    except BaseException:
        if con.in_transaction:
            con.rollback()
        raise


def _incremental_pending_too_many(con: sqlite3.Connection, acct: str, st: AnnState) -> bool:
    """没装 usearch 时变更日志的上界：没有可增量的底子（文件缺失 / 作废 / 没登记），或积压的
    变更已超出增量上限，就该作废（反正下一次只能整份重建）。"""
    if st.state == ANN_PRESENT:
        return False
    row = _ann_row(con, acct)
    head = st.head
    if st.main is None or head is None or row is None or row[0] is None or row[0] != head.get("gen"):
        return True
    tomb = set(st.delta["tombstones"]) if st.delta is not None else set()
    new = {r[0] for r in con.execute("SELECT DISTINCT msg_rowid FROM vector_changes "
                                     "WHERE account=? AND seq>?", (acct, row[1] or 0))}
    return len(tomb | new) > ANN_INCREMENTAL_MAX_FRACTION * (st.main.get("count") or 0)


def _fsync(p: pathlib.Path) -> None:
    fd = os.open(p, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _tmp_of(p: pathlib.Path) -> pathlib.Path:
    """索引文件写到一半的临时名（同目录、带本进程 pid：`private.sweep_stale_tmp` 只清死 pid 的）。"""
    return p.with_name(f"{p.name}.{os.getpid()}.tmp")


def _save_index(index: Any, p: pathlib.Path) -> tuple[str, int]:
    """索引存到同目录的临时文件、落盘、算 sha256，返回 (sha256, 字节数)；之后由调用方改名。"""
    private.refuse_container_write(p.parent, what="近似索引目录")
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = _tmp_of(p)
    index.save(str(tmp))
    tmp.chmod(0o600)
    _fsync(tmp)
    return _file_sha256(tmp), tmp.stat().st_size


def _place(p: pathlib.Path, digest: str) -> None:
    """临时文件改名成正式文件，并记下本进程刚算过的 sha256（不必再读一遍）。"""
    os.replace(_tmp_of(p), p)
    with contextlib.suppress(OSError), _ANN_VERIFIED_LOCK:
        _ANN_VERIFIED[_stat_key(p)] = digest


def _meta_common(token: str, count: int, size: int, digest: str, gen: str, seq: int) -> dict:
    return {"model": MODEL_ID, "dim": DIM, "dtype": "i8", "connectivity": ANN_CONNECTIVITY,
            "token": token, "count": count, "bytes": size, "sha256": digest, "gen": gen,
            "seq": seq, "built_at": int(time.time())}


def _write_ann(index: Any, acct: str, *, token: str, count: int, gen: str, seq: int,
               mode: str = "full") -> None:
    """写主文件（整份重建或合并之后）。顺序是「撤旧元数据 → 删增量 → 换索引 → 放新元数据」：任何一步
    中断，读侧看到的要么是没有主文件元数据（按缺失处理），要么是一对匹配的文件；新主文件已含增量的
    内容，旧增量必须先删（它的 `base_gen` 也对不上新主文件）。元数据记 sha256 与条数（读侧首次载入时
    核对，见 `_verify_ann_file`）、token（判过期）、gen / seq（增量的底子，见 `_ann_base`）。
    `built_at` 同时是「上次合并」的时间（`_consolidation_due`）。"""
    idx, meta = ann_files(acct)
    didx, dmeta = ann_delta_files(acct)
    try:
        digest, size = _save_index(index, idx)
        meta.unlink(missing_ok=True)
        dmeta.unlink(missing_ok=True)
        didx.unlink(missing_ok=True)
        _place(idx, digest)
    finally:
        _tmp_of(idx).unlink(missing_ok=True)
    private.atomic_write(meta, json.dumps({"format": ANN_FORMAT, "mode": mode,
                                         **_meta_common(token, count, size, digest, gen, seq)}))


def _write_delta(index: Any, acct: str, *, token: str, gen: str, seq: int, base_gen: str,
                 tombstones: list[int]) -> None:
    """写增量（主文件不动）。顺序「撤旧增量元数据 → 换增量索引 → 放新增量元数据」：中断时读侧只看到
    主文件，它的 token 对不上当前状态、按过期处理（退回精确检索），不会把新旧两半拼着用。
    元数据另记 `base_gen`（建在哪一份主文件上）与墓碑（主文件建好之后变过的全部 rowid）。"""
    didx, dmeta = ann_delta_files(acct)
    try:
        digest, size = _save_index(index, didx)
        dmeta.unlink(missing_ok=True)
        _place(didx, digest)
    finally:
        _tmp_of(didx).unlink(missing_ok=True)
    private.atomic_write(dmeta, json.dumps({"format": ANN_DELTA_FORMAT, "base_gen": base_gen,
                                          "tombstones": tombstones,
                                          **_meta_common(token, len(index), size, digest, gen,
                                                         seq)}))


def ann_overview(con: sqlite3.Connection, account: str | None = None) -> dict:
    """每个账号的 ANN 状态（`vector-status` 用）。**只读**：不建表、不加载扩展、不写文件。

    `state`：`present`（可用，sha256 已核对）/ `stale`（向量变过、等下一次构建刷新）/ `missing` /
    `below_threshold`（向量数不到 `ANN_MIN_VECTORS`，不建）/ `invalid`（元数据坏、别的模型或格式、
    大小或校验和不对、增量与主文件对不上）。另给向量数、主文件大小、上次写入的时间与方式（`mode`：
    full / consolidated / delta）、上次合并（或整份建成）的时间 `consolidated_at`、增量的条数与大小和
    墓碑数（没有增量时为 0），以及上次刷新失败的原因（有才给）。"""
    out: dict = {"usearch_installed": usearch_installed(), "min_vectors": ANN_MIN_VECTORS,
                 "accounts": {}}
    if not store.has_table(con, "vector_state"):
        return out
    sql, args = "SELECT account, vectors FROM vector_state", ()
    if account:
        sql, args = sql + " WHERE account=?", (account,)
    for acct, n in con.execute(sql, args).fetchall():
        e: dict = {"vectors": n}
        if n is not None and n < ANN_MIN_VECTORS:
            e["state"] = ANN_BELOW_THRESHOLD
        else:
            st = _ann_status(con, acct)
            state, why = st.state, st.why
            if state == ANN_PRESENT:
                bad = _verify_ann(st, acct)
                if bad:
                    state, why = ANN_INVALID, bad
            e["state"] = state
            if why:
                e["reason"] = str(why)
            if st.main is not None:
                d = st.delta or {}
                e.update(bytes=st.main.get("bytes"), consolidated_at=st.main.get("built_at"),
                         built_at=(st.head or st.main).get("built_at"),
                         mode="delta" if st.delta is not None else st.main.get("mode"),
                         delta_vectors=d.get("count", 0), delta_bytes=d.get("bytes", 0),
                         tombstones=len(d.get("tombstones", [])))
        row = _ann_row(con, acct)
        if row is not None and row[3]:
            e["error"], e["error_at"] = row[3], row[4]
        out["accounts"][acct] = e
    return out


# 只读作用域（不建库、不迁移），但**不走** `store.reading()`：本函数要往连接里装扩展，`_attach_vec` 失败时
# 会关掉它——这条连接得是本函数自己的，不能借一次检索里几路共用的那条（`store.shared_connection`）。
@store.readonly_scope()
def semantic_search(query: str, chat_id: str | None = None, limit: int = 10,
                    account: str = "", embedder: FastEmbedEmbedder | None = None, *,
                    after_ts: int | None = None,
                    before_ts: int | None = None,
                    scope: ReadScope | None = None, offset: int = 0,
                    max_distance: float | None = None, page_size: int | None = None) -> dict:
    """KNN 语义检索。account 必传（多账号隔离，与 search.search 规则一致）。

    `page_size`：调用方真正要的一页条数，只用于 `SEMANTIC_THRESHOLD_HINT` 里的「最近的 N 条」；省略 = `limit`。
    调用方多取了探测「后面还有没有」的那几条放进 `limit` 时，别让探测量漏进文案。

    `offset`：跳过按距离排在前面的这么多条，用来续读下一页（同一份索引上结果确定）。
    `offset + limit` 不得超过 `K_MAX`（sqlite-vec 的 k 硬上限）：更靠后的结果取不到，明确报错。

    `max_distance`：cosine 距离上限（0–2），超过的命中丢掉；None = 用默认上限 `DEFAULT_MAX_DISTANCE`
    （传 2 才是不过滤）。默认上限把候选全丢光时返回空结果与 `hint`（`SEMANTIC_THRESHOLD_HINT`）；
    显式给的上限丢光了不提示——那是调用方自己选的。

    `scope`（读取范围，省略 = 按 `AGENT_WECHAT_DENY`）：全局精确 KNN 里本账号确实有的拒读会话
    不超过 8 个时下推（每个一条 `acct_chat != ?`；**不能写成 `NOT IN`**——实测 sqlite-vec 对分区键的
    `NOT IN` 静默返回空集），多了取回之后过滤；限定会话时不下推。见 `_exact_candidates`。

    先 KNN 取 rowid 与 distance，再单独查 messages —— 不用 JOIN+LIMIT
    （sqlite-vec issue #96：JOIN 与标准 LIMIT 子句在 KNN 下不兼容）。

    `after_ts` 含下界、`before_ts` 不含上界（Phase 05）：时间过滤在**取回候选之后**做
    （vec0 的 metadata 范围过滤不在我们依赖的契约里）。候选先取 `(offset + limit) × 3` 个；
    过滤（时间窗、墓碑、距离上限）之后不够一页、而 KNN 取满了的话，k 翻倍补取，直到够了、
    取尽了、到 `K_MAX` 或补取用满耗时预算 `REFETCH_BUDGET_S`。后两种仍不够时结果带
    `candidates_capped: true` 与 `capped_hint`（两种说明不同）。

    **补取只处理新多出来的候选**：前几轮回表、过滤过的行不再做一遍，ANN 点查过的行不再查一遍。
    结果是一串「批次」首尾相接：每一轮新出现的候选按 (距离, rowid) 排好接在已有结果之后，
    **前面的位置从不改动**——所以同一份索引上，不论 offset / limit 怎么取、补取了几轮，第 i 名
    恒是同一条；耗时预算只会让一页变短（并标 `candidates_capped`），不会让翻页重复或漏条。
    精确路径上这与整体按距离排序完全相同（与第 k 名等距的几条留到下一轮整批进，见循环里的注释）；
    ANN 路径按主文件与增量各自取到的最远距离截取（见 `_ann_candidates`），后一批里只偶尔有比前一批
    更近的（近似检索取多了才看到），它排在后面。

    **全局**查询（不限会话）且该账号向量数 ≥ `ANN_MIN_VECTORS` 时，候选改由 usearch 的 ANN
    给出、再回 sqlite-vec 精确重算距离（见 `_ann_candidates`），补取与上限规则相同；每轮候选数
    从固定的 `ANN_K_BASE` 起翻倍（与 offset / limit 无关，各页走同一串批次）。ANN 不可用
    （没装、文件缺失 / 过期 / 校验不符 / 读不了）时走精确检索，并在 `degraded` 里说明原因。
    限定会话的查询恒走精确检索（分区本来就小）。

    长合并转发另有分段向量（`vec_chunks`，见 `doc_texts`）：精确与 ANN 两条路径都把命中归到消息，**每条
    消息只出现一次**、距离取它最近的那个向量，过滤（时间窗、墓碑、拒读会话、距离上限）与翻页按消息算。
    精确路径上两张表各取前 k 名、只收不超过两边第 k 名的那段（`_exact_candidates`），上面的翻页一致照旧
    成立；ANN 路径上一条消息在前一批出现之后，后一批才取到它更近的分段时不再挪位（同上，近似检索的代价）。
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
    search.check_text(query)     # 孤立代理字符：与关键词检索同一闸，别让嵌入器抛裸编码错误
    scope = or_env(scope)
    con = store.connect()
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
        cutoff = DEFAULT_MAX_DISTANCE if max_distance is None else max_distance
        # 先在**没装扩展**的连接上判空：这几张表（vector_meta / vector_state / vector_watermark）都是
        # 普通表，而 `import sqlite_vec` 约 145 ms——没向量的账号（轻装、还没构建）不必为注定空手而归
        # 的语义一路付这笔钱。表不在 = 从没建过向量索引 = 空。
        # 顺序要紧：先判模型是否匹配，再判是否为空——不匹配的索引一律不得查询。
        # 判据必须模型无关（`_meta()` 按 MODEL_ID 过滤，异模型的行对它不可见，
        # 用它会让本分支永不可达），且必须看「是否存在任何异模型行」而非「最新一行」；
        # 该判据与错误文案由 _ensure_model_ok 独占（与 build_index 同源）。
        migrations.refuse_if_newer(con, scope=migrations.SCOPE_VECTOR, latest=VECTOR_SCOPE_VERSION)
        has_meta = store.has_table(con, "vector_meta")
        if has_meta:
            _ensure_model_ok(con)
        meta = _meta(con) if has_meta else None
        if meta is None or meta["embedded"] == 0 or not _account_has_vectors(con, account):
            raise VectorIndexEmpty("向量索引为空", hint="请先构建向量语义索引")
        con = _attach_vec(con)                  # 有向量：装扩展、核对向量库版本，照旧
        try:
            vec = list((embedder or default_embedder()).embed_query(query_text(query)))
        except VectorError:
            raise
        except Exception as exc:                    # noqa: BLE001 — 查询嵌入失败按项目异常报
            raise VectorError(
                f"查询嵌入失败：{redact(str(exc))}",
                hint="重试仍失败，多半是模型缓存坏了：" + _refetch_model_hint()
            ) from exc
        if len(vec) != store.VECTOR_DIM:
            raise VectorError(
                f"查询向量维度 {len(vec)} 与索引库的 {store.VECTOR_DIM} 不一致：换模型后必须重建索引",
                hint="用 rebuild=True 重建向量索引")
        qvec = _sqlite_vec().serialize_float32(vec)
        ann, note = (None, None) if chat_id else _ann_for(con, account, meta["embedded"])

        cache: AnnCache = {}                            # ANN 点查结果，跨轮复用

        def fetch(k: int) -> tuple[list[tuple[int, float]], bool]:
            if ann is not None:
                return _ann_candidates(con, ann, vec, qvec, k, account=account,
                                       scope=scope, cache=cache)
            return _exact_candidates(con, qvec, k, account=account, chat_id=chat_id,
                                     scope=scope)

        need = offset + limit
        initial = min(need * 3, K_MAX)                  # 不算过滤时这一页要看的候选数
        k = min(ANN_K_BASE, K_MAX) if ann is not None else initial
        seen: set[int] = set()                          # 已经进了结果序列的候选
        hits: list[dict] = []
        got_any = False
        far = False                                     # 有候选因超出距离上限被丢掉
        stop = ""                                       # 没够一页就停下的原因："k_max" / "budget"
        refetch_from: float | None = None               # 凑满 initial 个候选的那一刻：补取预算从这里算
        while True:
            rows, more = fetch(k)
            got_any = got_any or bool(rows)
            # 两条路径给出的候选都不比还没取到的远（按各来源取到的最远距离截过，见
            # `_exact_candidates` / `_ann_candidates`）：最远的一个已经超过上限，再多取也只会更远
            # ——不是「候选不够」。这一轮一个都没给（全被滤掉、或还定不下次序）不算，接着取
            beyond = bool(rows) and rows[-1][1] > cutoff
            far = far or beyond
            band = [r for r in rows if r[0] not in seen]
            if ann is None and more and k < K_MAX and band:
                # 精确 KNN 取满 k 时，与第 k 名**等距**的几条谁进谁不进由 sqlite-vec 决定（取 k 与
                # 取 2k 时可能不同）：留到下一轮整批进，结果序才与起始 k（即 offset / limit）无关
                edge = rows[-1][1]
                band = [r for r in band if r[1] != edge]
            seen.update(r[0] for r in band)
            if band:
                hits += _hits(con, band, after_ts=after_ts, before_ts=before_ts,
                              max_distance=cutoff)
            if len(hits) >= need or not more or beyond:
                break
            if k >= K_MAX:
                stop = "k_max"
                break
            if k >= initial:
                now = time.monotonic()
                refetch_from = now if refetch_from is None else refetch_from
                if now - refetch_from >= REFETCH_BUDGET_S:
                    stop = "budget"
                    break
            k = min(k * 2, K_MAX)
        page = hits[offset:offset + limit]
        out: dict = {"mode": "semantic", "model": MODEL_ID, "total": len(page), "hits": page}
        notes = [n for n in (note, _stale_note(con, account)) if n]
        if notes:
            out["degraded"] = notes
        if not got_any and chat_id:
            # 限定了会话而 KNN 一行都没取回 ⇒ 该会话的分区里**一个向量都没有**（分区非空时
            # KNN 恒返回最近的那些）。不说的话这与「确实没有命中」长得一样，用户会以为
            # 那个会话里没聊过这件事。时间窗 / 墓碑把候选全滤掉不走这里（rows 非空）。
            out["hint"] = SEMANTIC_CHAT_EMPTY_HINT
        elif not hits and far and max_distance is None:
            out["hint"] = SEMANTIC_THRESHOLD_HINT.format(cutoff=cutoff, n=page_size or limit)
        if len(hits) < need and stop:
            out["candidates_capped"] = True
            out["capped_hint"] = _capped_hint() if stop == "k_max" else _budget_hint()
        return out
    except sqlite3.Error as exc:
        if exclusions.damaged(store.DB_PATH):
            raise exclusions.unavailable(exc) from exc
        raise VectorError(
            f"语义检索读取索引失败：{redact(str(exc))}",
            hint="索引库可能被占用或损坏：等写任务结束后重试；持续失败可重建向量索引"
        ) from exc
    finally:
        con.close()
