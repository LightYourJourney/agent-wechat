"""索引库里的数据分类与重建能力——**全仓唯一一份**，purge 预览、错误提示、文档共用。

为什么要有它：`index.db` 里不只有「导出就能重建的索引」。事实记忆（`fact_claim` / `fact_evidence`）、
人工编辑 / 删除过的 OCR/ASR 文本（`derived_text`）、删除墓碑（`derived_tombstone`）是用户或 Agent
在本机写下的状态，微信源库里没有对应物，重新导出消息恢复不了它们；微信里已经删除的消息只剩索引里
这一份，重导同样回不来。此前 `purge --index` 的预览只说「重建 ≈2.5–3 小时（68 万向量）」，把一次
**数据销毁**描述成了一次**索引重建**。

三种行为必须分开说（`BEHAVIORS`）：索引修复（不丢任何东西）、索引重建（只重算可重建的部分）、
数据销毁（整库删除，人工记录永久丢失）。

本模块也是**人工数据的导出与恢复**（`manual export / verify / import`）的实现处：导出只读索引、
文件 0600、带计数与 sha256；恢复幂等、尊重排除清单（被 `purge --chat` 销毁的会话不会被备份带回来）。
销毁命令**不会**替用户备份，也不会偷偷留副本——备份只在用户显式运行 `manual export` 时产生。

读不出来 ≠ 没有：任何一项读取失败，计数记为 `None`（展示为「未知」），绝不塌成 0。
"""
from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import pathlib
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from . import derived, errors, exclusions, messages, private, store, strictfs, tasks

# ---------------------------------------------------------------- 分类

NONE = "none"          # 不可重建：只存在于索引里
PARTIAL = "partial"    # 只能部分重建
FULL = "full"          # 可由微信源数据 / 本机原文件重新生成


@dataclass(frozen=True)
class DataClass:
    """一类数据。`count` 是 `(SQL, 参数)`，只在要向用户展示数量的类上有；`needs_column` 是该
    SQL 依赖的 `(表, 列)`——旧库没有那一列时按 0 条算（列都没有，不可能有记录）。"""
    key: str
    label: str
    tables: tuple[str, ...]
    rebuild: str
    note: str
    count: tuple[str, tuple] | None = None
    needs_column: tuple[str, str] | None = None


_NOTED = ("SELECT count(*) FROM fact_claim WHERE coalesce(note, '') NOT IN ('', ?)",
          (store.EVIDENCE_PURGED,))

CATALOG: tuple[DataClass, ...] = (
    # ---- 不可重建：只存在于本索引（用户 / Agent 写下的状态）
    DataClass("claim_confirmed", "已确认的事实主张", ("fact_claim",), NONE,
              "用户确认过的结论，微信源库里没有对应物",
              ("SELECT count(*) FROM fact_claim WHERE status='confirmed'", ())),
    DataClass("claim_candidate", "候选事实主张（未确认）", ("fact_claim",), NONE,
              "Agent 提出的主张，重导消息不会再生成",
              ("SELECT count(*) FROM fact_claim WHERE status='candidate'", ())),
    DataClass("claim_disputed", "有争议的事实主张", ("fact_claim",), NONE,
              "含冲突关系（conflicts_with）",
              ("SELECT count(*) FROM fact_claim WHERE status='disputed'", ())),
    DataClass("claim_retracted", "已撤回的事实主张", ("fact_claim",), NONE,
              "撤回是审计痕迹，删了就查不到「曾经有过这条」",
              ("SELECT count(*) FROM fact_claim WHERE status='retracted'", ())),
    DataClass("claim_noted", "带备注的事实主张（上面各项的子集）", ("fact_claim",), NONE,
              "用户写的备注（不含 purge 自动写的 evidence_purged 标记）", _NOTED),
    DataClass("evidence", "事实证据", ("fact_evidence",), NONE,
              "主张与原始消息的挂接关系",
              ("SELECT count(*) FROM fact_evidence", ())),
    DataClass("derived_edited", "人工编辑过的 OCR/ASR 文本", ("derived_text",), NONE,
              "纠正后的文字；重新识别只会得到机器的原始结果",
              (f"SELECT count(*) FROM derived_text WHERE status='{derived.STATUS_EDITED}'", ())),
    DataClass("derived_deleted", "人工删除过的 OCR/ASR 记录", ("derived_text",), NONE,
              "正文已清空，只剩「用户删过」这个决定",
              (f"SELECT count(*) FROM derived_text WHERE status='{derived.STATUS_DELETED}'", ())),
    DataClass("derived_tombstone", "OCR/ASR 删除墓碑", ("derived_tombstone",), NONE,
              "删掉它，重扫会把用户删过的识别结果重新识别出来（复活）",
              ("SELECT count(*) FROM derived_tombstone", ())),
    # ---- 只能部分重建
    DataClass("messages_source_gone", "微信里已删除、源库已不存在的消息", ("messages",), PARTIAL,
              "只在索引里还有一份；重新导出读不到它们，连带的 msg_parts / 辅助文本 / 向量同理",
              ("SELECT count(*) FROM messages WHERE source_gone_at IS NOT NULL", ()),
              needs_column=("messages", messages.SOURCE_GONE_COLUMN)),
    DataClass("derived_auto", "机器识别的 OCR/ASR 文本", ("derived_text",), PARTIAL,
              "可重算，但要 media/ 里的原文件与本机 OCR/ASR 引擎；原文件已清理的算不回来",
              (f"SELECT count(*) FROM derived_text WHERE status='{derived.STATUS_AUTO}'", ())),
    # ---- 可重建（不展示数量，只做分类；新表必须在这里登记，见 tests/test_retention.py）
    DataClass("messages", "消息与全文索引", (
        "messages", "messages_fts", "msg_short_fts", "short_backfill"), FULL,
        "`export --full` 从微信源库重导（源库已删除的那部分见上）"),
    DataClass("payloads", "appmsg / 位置名片载荷、检索投影与媒体引用", (
        "msg_parts", "msg_extras", "msg_aux_text", "msg_aux_fts", "aux_backfill", "media_refs"), FULL,
        "`appmsg rebuild` / `extras rebuild` / `media rebuild-refs` 重扫微信库"),
    DataClass("derived_index", "OCR/ASR 检索索引", ("derived_fts",), FULL,
              "由 derived_text 触发器维护"),
    DataClass("vectors", "向量索引与近似索引元数据", (
        "vec_messages", "vec_chunks", "vector_meta", "vector_watermark", "vector_state",
        "vector_changes", "vector_ann", "pending_reembed", "reembed_failures"), FULL,
        "`vector-build` 重嵌，约 2.5–3 小时（68 万向量）；要联网下载模型或本机已缓存"),
    DataClass("bookkeeping", "同步进度与名册缓存", (
        "watermark", "audit_cursor", "sync_state", "display_names", "roster_meta",
        "fts_bulk_pending", "schema_version"), FULL,
        "下一次导出 / 同步自动重建（水位线丢失 = 重扫）"),
)

# `exclusions.db` 是另一个文件：`purge --index` 不动它，`purge --all` 连它一起删。它是本工具里
# 另一类不可重建的数据（被销毁会话的墓碑），计数走 `exclusions.count`，不在 index.db 的清单里。
EXCLUSIONS_NOTE = ("排除清单（exclusions.db）：不可重建——它没了，被 `purge --chat` 删掉的内容"
                   "下次导出会回来。`purge --index` 不动它，`purge --all` 会连它一起删。")

# 三种行为：预览、错误提示、文档都读这一张
BEHAVIORS: tuple[tuple[str, str, str], ...] = (
    ("索引修复", "export / sync（自动补齐索引结构、自愈全文索引触发器与向量进度）",
     "不丢任何数据"),
    ("索引重建", "export --full、vector-build --rebuild、appmsg rebuild、extras rebuild、"
                 "media rebuild-refs",
     "只重算可重建的部分，人工记录原样保留"),
    ("数据销毁", "purge --index / purge --all",
     "整库删除，上面「不可重建」「只能部分重建」的记录永久丢失"),
)


def classes(rebuild: str) -> tuple[DataClass, ...]:
    return tuple(c for c in CATALOG if c.rebuild == rebuild)


def counted() -> tuple[DataClass, ...]:
    """要向用户展示数量的类（不可重建在前、部分重建在后，目录里的顺序）。"""
    return tuple(c for c in CATALOG if c.count is not None)


# ---------------------------------------------------------------- 盘点（只读）

@dataclass(frozen=True)
class Inventory:
    """`index.db` 里各类人工记录的数量。`counts[key] is None` = 未知（读不出来）。"""
    present: bool                      # index.db 在不在；不在 = 没有记录可丢
    counts: Mapping[str, int | None] = field(default_factory=dict)
    error: str | None = None           # 整库读不出时的原因（此时 counts 全为 None）

    @property
    def unknown(self) -> bool:
        return any(v is None for v in self.counts.values())


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                       (name,)).fetchone() is not None


def _has_column(con: sqlite3.Connection, table: str, column: str) -> bool:
    return any(r[1] == column for r in con.execute(f'PRAGMA table_info("{table}")'))


def _open_ro(path: pathlib.Path) -> sqlite3.Connection:
    return sqlite3.connect(private.sqlite_ro_uri(path), uri=True)


def inventory(db_path: pathlib.Path | None = None, *,
              only: tuple[str, ...] | None = None) -> Inventory:
    """数各类人工记录（`only`：只数这些 key，其余不碰，省得为一个类扫整张表）。**不改库内容**（`mode=ro`）：不建库、不迁移；但 WAL 模式的库即便只读打开，sqlite 也可能在数据目录留下 `index.db-shm` / `-wal` 边车文件——所以不是「数据目录零写入」。**绝不抛**。

    三种结果各有各的含义、不许合并：文件不在 → `present=False`（没有记录可丢）；表 / 列不在 →
    该项 0（旧库没有这类数据）；任何读取失败 → 该项 `None`（未知，**不是** 0）。
    单项失败不连累别的项：能数出来的照样给，数不出来的各自标未知。
    """
    p = pathlib.Path(db_path or store.DB_PATH)
    cls = [c for c in counted() if only is None or c.key in only]
    keys = [c.key for c in cls]
    try:
        os.lstat(p)
    except FileNotFoundError:
        return Inventory(present=False, counts={k: 0 for k in keys})
    except OSError as exc:
        return Inventory(present=True, counts=dict.fromkeys(keys), error=errors.redact(str(exc)))
    try:
        con = _open_ro(p)
    except (sqlite3.Error, OSError) as exc:
        return Inventory(present=True, counts=dict.fromkeys(keys), error=errors.redact(str(exc)))
    counts: dict[str, int | None] = {}
    try:
        for c in cls:
            assert c.count is not None
            sql, params = c.count
            try:
                if not _table_exists(con, c.tables[0]) or (
                        c.needs_column and not _has_column(con, *c.needs_column)):
                    counts[c.key] = 0
                else:
                    counts[c.key] = int(con.execute(sql, params).fetchone()[0])
            except (sqlite3.Error, OSError):
                counts[c.key] = None
    finally:
        con.close()
    error = None
    if counts and all(v is None for v in counts.values()):
        error = "index.db 读不出来（损坏、被锁或权限不足）"
    return Inventory(present=True, counts=counts, error=error)


def loss_lines(inv: Inventory, *, backup_hint: bool = True) -> list[str]:
    """`purge --index` / `--all` 的风险提示正文（预览与直接执行共用）。

    永远先说这是**数据销毁**，再列会丢的人工记录种类与数量；读不出来的项印「未知」。
    """
    out = ["⚠️ 这是「数据销毁」，不是索引修复或重建：index.db 会被整个删除，其中有无法从微信重导的记录。"]
    if not inv.present:
        out.append("  index.db 不存在：没有人工记录会因此丢失。")
        return out
    if inv.error:
        out.append(f"  ❓ 读不出来 index.db（{inv.error}）——人工记录的数量未知，"
                   "**不要当作 0**；下面各项都按「未知」处理。")
    groups = ((NONE, "不可重建（只存在于索引里，重导消息恢复不了）："),
              (PARTIAL, "只能部分重建："))
    for rebuild, title in groups:
        out.append(f"  {title}")
        for c in classes(rebuild):
            if c.count is None:
                continue
            n = inv.counts.get(c.key)
            shown = "未知" if n is None else f"{n:,} 条"
            out.append(f"    {c.label}：{shown}（{c.note}）")
    if inv.unknown and not inv.error:
        out.append("  ❓ 标「未知」的项读取失败，实际可能不为 0。")
    out.append("  " + EXCLUSIONS_NOTE)
    if backup_hint:
        out.append("  销毁前要保留人工记录：先运行 `agent-wechat manual export <文件>`；"
                   "本命令不会替你备份，也不会偷偷留副本。")
    return out


SOURCE_GONE_KEY = "messages_source_gone"


def source_gone_lines(inv: Inventory) -> list[str]:
    """`purge --parts` / `--extras`（按行清派生行）的提示：微信里已删除、源库已不存在的消息
    （CATALOG 的 PARTIAL 类 `messages_source_gone`）重扫读不回来。预览与直接执行共用。

    数量是这类消息的**总数**（上限，不是「必有载荷行」的条数）；读不出来印「未知」，不当 0；
    确实为 0（或索引不存在）就没有可说的，返回空。"""
    c = next(c for c in CATALOG if c.key == SOURCE_GONE_KEY)
    n = inv.counts.get(SOURCE_GONE_KEY)
    if n == 0 or not inv.present:
        return []
    shown = "未知（读不出来，不要当作 0）" if n is None else f"{n:,} 条"
    return [f"⚠️ 索引里有「{c.label}」：{shown}。这个范围清掉的派生行平时可重扫重建，"
            "但这些消息的部分在微信源库里已不存在，清掉后重扫读不回来。"]


def destroyed_summary(inv: Inventory) -> str | None:
    """销毁**之后**那一句：删前盘点到的人工记录现在永久没了（没有可说的就返回 None）。
    数量只能是删前那份（删完库就不在了）；读不出来的项照实说「删前未能读出」。"""
    if not inv.present:
        return None
    bits = []
    for c in counted():
        n = inv.counts.get(c.key)
        if n is None:
            bits.append(f"{c.label}（删前未能读出数量）")
        elif n and c.rebuild in (NONE, PARTIAL):
            bits.append(f"{c.label} {n:,} 条")
    if not bits:
        return None
    return ("⚠️ 已永久删除的人工记录（删前盘点，无法从微信重导；未事先 `manual export` 备份则无法恢复）："
            + "；".join(bits))


def behavior_lines() -> list[str]:
    """三种行为的区分（预览里印一次）。"""
    return [f"  {name}：{cmds} —— {effect}" for name, cmds, effect in BEHAVIORS]


# ---------------------------------------------------------------- 人工数据的导出与恢复

FORMAT = "agent-wechat-manual-data"
FORMAT_VERSION = 1
_MAX_BACKUP_BYTES = 1 << 30            # 人工数据是 KB~MB 量级；超过 1 GiB 一定不是本工具的备份

# 备份的表与列（单一来源：导出读、校验认、恢复写都用它；`tests/test_retention.py` 把它与真实
# schema 逐列对账——将来给这四张表加列而忘了更新这里，测试会红，而不是备份悄悄丢列）。
# `where`：只备份人工产生的那部分（机器识别的 `auto` 行不备份，重算即可）。
@dataclass(frozen=True)
class BackupTable:
    name: str
    columns: tuple[str, ...]
    pk: tuple[str, ...]
    not_null: tuple[str, ...]
    where: str = ""
    # 列类型（与表的列亲和性一致：TEXT 列只会是 str、INTEGER 列只会是 int、REAL 列是 int / float）：
    # 校验认它，所以通过 `load_backup` 的文件，`import_manual` 不会在类型上炸。其余列都是 str。
    ints: tuple[str, ...] = ()
    nums: tuple[str, ...] = ()
    label: str = ""                    # 给人看的名字（`manual` 子命令的计数行）：新表必须填，别在入口另记一份


BACKUP_TABLES: tuple[BackupTable, ...] = (
    BackupTable("fact_claim",
                ("claim_id", "account", "chat_id", "claim", "status", "conflicts_with", "note",
                 "created_at", "updated_at"),
                ("claim_id",), ("claim_id", "account", "claim", "status", "created_at", "updated_at"),
                ints=("created_at", "updated_at"), label="事实主张"),
    BackupTable("fact_evidence", ("claim_id", "msg_key", "role", "created_at"),
                ("claim_id", "msg_key"), ("claim_id", "msg_key", "role", "created_at"),
                ints=("created_at",), label="事实证据"),
    BackupTable("derived_text",
                ("derivation_id", "msg_key", "account", "chat_id", "kind", "text", "engine",
                 "engine_version", "source", "quality", "status", "created_at", "edited_at"),
                ("derivation_id",),
                ("derivation_id", "msg_key", "account", "chat_id", "kind", "text", "engine",
                 "status", "created_at"),
                where=f"status IN ('{derived.STATUS_EDITED}', '{derived.STATUS_DELETED}')",
                ints=("created_at", "edited_at"), nums=("quality",),
                label="人工编辑 / 删除过的 OCR/ASR 记录"),
    BackupTable("derived_tombstone", ("msg_key", "kind", "deleted_at"),
                ("msg_key", "kind"), ("msg_key", "kind", "deleted_at"), ints=("deleted_at",),
                label="OCR/ASR 删除墓碑"),
)
_BY_NAME = {t.name: t for t in BACKUP_TABLES}


@dataclass(frozen=True)
class Backup:
    """通过校验的备份内容。"""
    tables: dict[str, list[dict]]
    counts: dict[str, int]
    sha256: str
    created_at: int | None
    schema_version: int | None


@dataclass(frozen=True)
class ExportReport:
    path: pathlib.Path
    counts: dict[str, int]
    sha256: str
    size: int


@dataclass(frozen=True)
class ImportReport:
    """每张表一个 Counter：inserted 新写入 / upgraded 把机器识别的 auto 行升级成人工版本 /
    identical 本来就在 / kept_existing 索引里已有不同的人工记录（保留现有，不覆盖）/
    skipped_excluded 被挡下（属于已被 purge --chat 销毁的内容，不让备份把它带回来）/
    skipped_orphan 证据的主张既不在备份里也不在索引里（不写孤儿证据）/
    retracted_for_purge 证据全被销毁的主张，按 purge 的口径落成 retracted /
    legacy_key_unresolved 4 段旧键换不成库里的键、原样写入（与上面几项重叠，不是另一类去向）。"""
    sha256: str
    tables: dict[str, Counter]


def _digest(tables: Mapping[str, list[dict]]) -> str:
    """校验和：格式名 + 版本 + 各表行（规范化 JSON：键排序、无空白）。不含 created_at，
    所以同一份数据反复导出得到同一个 sha256。"""
    body = json.dumps({"format": FORMAT, "version": FORMAT_VERSION, "tables": tables},
                      sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _read_backup_tables(con: sqlite3.Connection) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for t in BACKUP_TABLES:
        if not _table_exists(con, t.name):
            out[t.name] = []
            continue
        where = f" WHERE {t.where}" if t.where else ""
        order = ", ".join(t.pk)
        cur = con.execute(f"SELECT {', '.join(t.columns)} FROM {t.name}{where} ORDER BY {order}")
        out[t.name] = [dict(zip(t.columns, r, strict=True)) for r in cur]
    return out


def export_manual(dest: str | pathlib.Path, *,
                  db_path: pathlib.Path | None = None) -> ExportReport:
    """把人工数据写成一个本地 JSON 文件（0600，原子写；**不覆盖**已有文件）。

    只读索引（`mode=ro`，单个读事务，各表一致）。写完立刻按导入同一套校验重读一遍，
    读不回来就删掉文件并报错——不留一个看似备份、实则不可用的文件。
    """
    dest = pathlib.Path(dest).expanduser().absolute()
    private.refuse_container_write(dest, what="人工数据备份")
    if os.path.lexists(dest):
        raise errors.ManualBackupError(
            f"目标已存在，拒绝覆盖：{dest}", hint="换一个文件名，或确认不再需要后手工删除旧备份")
    try:
        if not strictfs.is_dir(dest.parent):
            raise errors.ManualBackupError(f"目标目录不存在：{dest.parent}",
                                           hint="先创建该目录，或换一个路径")
    except OSError as exc:
        raise errors.ManualBackupError(f"目标目录进不去：{dest.parent}",
                                       hint=f"{exc}；检查它与上级目录的权限，或换一个路径") from exc
    db = pathlib.Path(db_path or store.DB_PATH)
    if not (os.path.islink(db) or store.index_exists(db)):   # 进不去要如实报，不能答「没有」
        raise errors.ManualBackupError("本地索引不存在：没有人工数据可导出",
                                       hint="索引还没建过（或已被 purge --index 删除）")
    try:
        con = _open_ro(db)
        try:
            con.execute("BEGIN")
            tables = _read_backup_tables(con)
            version = con.execute("SELECT max(version) FROM schema_version").fetchone()[0] \
                if _table_exists(con, "schema_version") else None
        finally:
            con.close()
    except (sqlite3.Error, OSError) as exc:
        raise errors.IndexUnavailable(
            f"索引库读不出来，没有写出任何备份：{errors.redact(str(exc))}",
            hint="先把 index.db 连同 -wal / -shm 复制一份留底（可用 sqlite3 的 .recover 尝试抢救），"
                 "确认抢救无望再考虑 purge --index——它会永久删除无法导出的人工记录") from exc
    counts = {name: len(rows) for name, rows in tables.items()}
    sha = _digest(tables)
    doc = {"format": FORMAT, "version": FORMAT_VERSION, "created_at": int(time.time()),
           "schema_version": version, "counts": counts, "sha256": sha, "tables": tables}
    try:
        private.atomic_write(dest, json.dumps(doc, ensure_ascii=False, indent=1) + "\n", mode=0o600)
    except OSError as exc:
        raise errors.ManualBackupError(f"备份写不出去：{errors.redact(str(exc))}",
                                       hint="检查目标目录权限与磁盘空间") from exc
    try:
        back = load_backup(dest)
        if back.sha256 != sha or back.counts != counts:
            raise errors.ManualBackupError("备份写出后校验不一致", hint="请重试")
    except errors.AgentWeChatError:
        dest.unlink(missing_ok=True)
        raise
    return ExportReport(dest, counts, sha, dest.stat().st_size)


def _int64(v: object) -> bool:
    """SQLite 装得下的整数（超出的到写入时才抛 `OverflowError`）。"""
    return type(v) is int and -(1 << 63) <= v < (1 << 63)


def _column_ok(t: BackupTable, col: str, v: object) -> bool:
    """值是否符合该列的类型与值域（`None` 放行，必填与否由 `not_null` 另判；bool 不是 int）。"""
    if v is None:
        return True
    if col in t.ints:
        return _int64(v)
    if col in t.nums:
        return _int64(v) or (type(v) is float and math.isfinite(v))
    return type(v) is str


def _datable(v: object) -> int | None:
    """顶层 `created_at` 只用来给人看：转不成日期的按「未知」。"""
    if type(v) is not int:
        return None
    try:
        datetime.datetime.fromtimestamp(v)
    except (OverflowError, ValueError, OSError):
        return None
    return v


def load_backup(src: str | pathlib.Path) -> Backup:
    """读并**完整校验**备份文件：格式 / 版本 / 表与列 / 值类型 / 非空列 / 状态取值 / 计数 / sha256。
    任何一项不符 → `ManualBackupError`（导入前先调它：校验不过，一行都不写进索引）。"""
    p = pathlib.Path(src).expanduser()
    try:
        if p.stat().st_size > _MAX_BACKUP_BYTES:
            raise errors.ManualBackupError(f"文件过大，不像本工具的备份：{p}")
        raw = p.read_bytes()
    except OSError as exc:
        raise errors.ManualBackupError(f"备份读不出来：{errors.redact(str(exc))}",
                                       hint="检查路径与权限") from exc
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError) as exc:              # RecursionError：嵌套极深
        raise errors.ManualBackupError("备份不是合法的 JSON（文件损坏或被改过）",
                                       hint="换一份备份") from exc
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise errors.ManualBackupError("不是 agent-wechat 的人工数据备份（format 不符）")
    ver = doc.get("version")
    if type(ver) is not int or ver != FORMAT_VERSION:
        raise errors.ManualBackupError(
            f"备份版本 {ver!r} 本程序不认（只认 {FORMAT_VERSION}）",
            hint="用生成它的那个版本导入，或升级本程序")
    tables, counts = doc.get("tables"), doc.get("counts")
    if (not isinstance(tables, dict) or set(tables) != set(_BY_NAME)
            or not isinstance(counts, dict)):
        raise errors.ManualBackupError("备份的表集合不符（缺表或多表）")
    if set(counts) != set(_BY_NAME) or any(type(v) is not int for v in counts.values()):
        raise errors.ManualBackupError("备份的 counts 不符（只认已知的四张表，且为整数）")
    clean: dict[str, list[dict]] = {}
    for name, rows in tables.items():
        t = _BY_NAME[name]
        if not isinstance(rows, list) or counts.get(name) != len(rows):
            raise errors.ManualBackupError(f"表 {name} 的记录数与 counts 对不上")
        for row in rows:
            if (not isinstance(row, dict) or set(row) != set(t.columns)
                    or not all(_column_ok(t, c, v) for c, v in row.items())):
                raise errors.ManualBackupError(f"表 {name} 有不符合格式的记录")
            if any(row[c] is None for c in t.not_null):
                raise errors.ManualBackupError(f"表 {name} 有必填列为空的记录")
            if name == "fact_claim" and row["status"] not in derived.CLAIM_STATUSES:
                raise errors.ManualBackupError(f"表 {name} 有未知状态：{row['status']!r}")
            if name == "derived_text" and row["status"] not in derived.DERIVED_STATUSES:
                raise errors.ManualBackupError(f"表 {name} 有未知状态：{row['status']!r}")
        clean[name] = rows
    try:
        sha = _digest(clean)
    except UnicodeEncodeError as exc:                        # 孤立的代理字符（`\ud800`）
        raise errors.ManualBackupError("备份里的文本含无法编码的字符（文件损坏或被改过）",
                                       hint="换一份备份") from exc
    if doc.get("sha256") != sha:
        raise errors.ManualBackupError("sha256 校验不符：备份被改动或已损坏", hint="换一份备份")
    created, sv = doc.get("created_at"), doc.get("schema_version")
    return Backup(clean, dict(counts), sha, _datable(created), sv if type(sv) is int else None)


def _restore(con: sqlite3.Connection, t: BackupTable, rows: list[dict], *,
             skip: Callable[[dict], str | None] | None = None,
             upgrade: Callable[[dict, dict], bool] | None = None) -> Counter:
    """把 `rows` 幂等地写进表 `t`。判据：主键不在 → 写入；在且逐列相同 → identical；在且不同 →
    `upgrade(现有, 备份)` 为真就覆盖（升级），否则保留现有（`kept_existing`）。"""
    stats: Counter = Counter()
    cols = ", ".join(t.columns)
    where = " AND ".join(f"{c}=?" for c in t.pk)
    sel = f"SELECT {cols} FROM {t.name} WHERE {where}"
    ins = f"INSERT INTO {t.name}({cols}) VALUES ({', '.join('?' * len(t.columns))})"
    rest = [c for c in t.columns if c not in t.pk]
    upd = f"UPDATE {t.name} SET {', '.join(f'{c}=?' for c in rest)} WHERE {where}"
    for row in rows:
        reason = skip(row) if skip else None
        if reason:
            stats[reason] += 1
            continue
        vals = tuple(row[c] for c in t.columns)
        cur = con.execute(sel, tuple(row[c] for c in t.pk)).fetchone()
        if cur is None:
            con.execute(ins, vals)
            stats["inserted"] += 1
        elif tuple(cur) == vals:
            stats["identical"] += 1
        elif upgrade and upgrade(dict(zip(t.columns, cur, strict=True)), row):
            con.execute(upd, tuple(row[c] for c in rest) + tuple(row[c] for c in t.pk))
            stats["upgraded"] += 1
        else:
            stats["kept_existing"] += 1
    return stats


class _Destroyed:
    """「这条人工记录属于已被 `purge --chat` 销毁的内容吗」——`import_manual` 的**唯一判据**，按时间判：

    - 键本身有墓碑（含 4 段旧墓碑）→ 已销毁；
    - 否则该会话销毁过，且键的 create_time 不晚于它的销毁时刻（`exclusions.destroyed_at`）→ 已销毁。
      这一支覆盖「备份之后消息在微信里删了、重导回不来、于是没有墓碑」的键（单按键判会让它复活）；
      4 段旧键没有 create_time，按已销毁处理；
    - 会话在销毁**之后**才到的消息（create_time 晚于销毁时刻）及其上的人工数据，不受影响——「之后的
      新消息照常进索引」，在它们上面建的主张 / 人工 OCR 是合法数据，恢复时不能连坐（按整个会话判会误杀）；
    - 主张按 `created_at` 同样与销毁时刻比。

    一次导入是一个写事务、且与 `purge` 互斥，墓碑在其间不变，所以每个会话的销毁时刻只查一次。"""

    def __init__(self, con: sqlite3.Connection) -> None:
        self._con = con
        self._cutoff: dict[tuple[str, str], int | None] = {}

    def _last(self, account: str, chat_md5: str) -> int | None:
        k = (account, chat_md5)
        if k not in self._cutoff:
            self._cutoff[k] = exclusions.destroyed_at(self._con, account, chat_md5)
        return self._cutoff[k]

    def key(self, msg_key: str) -> bool:
        if exclusions.is_excluded(self._con, msg_key):
            return True
        kp = messages.split_key(msg_key)
        if kp is None:
            return False
        last = self._last(kp.account, kp.chat_md5)
        return last is not None and (kp.create_time is None or kp.create_time <= last)

    def claim(self, account: str, chat_id: str | None, created_at: int) -> bool:
        if not chat_id:
            return False
        last = self._last(account, messages.chat_md5(chat_id))
        return last is not None and created_at <= last


def _legacy_key_account(msg_key: str) -> str | None:
    """4 段旧键（schema v10 之前导出的备份里的形态，没有 create_time）里的账号；不是旧键为 None。"""
    kp = messages.split_key(msg_key)
    return kp.account if kp is not None and kp.create_time is None else None


def _current_key_row(con: sqlite3.Connection, row: dict, dead: _Destroyed) -> dict:
    """备份行里的 4 段旧键换成库里的 5 段键（`derived_text` 的主键内嵌着它，一起换）。原样返回的情形：

    - 会话销毁过（`dead` 按旧键本身判）：会话表重建后编号从头数起，换到的可能是销毁之后的新消息，
      换完再判就把销毁过的内容挂到它上面放行了；
    - 找不到对应消息，或对应不止一条；
    - 对应的那条比这条记录还新：会话表重建过，那是同编号的另一条消息。
    """
    key = row["msg_key"]
    account = _legacy_key_account(key)
    if account is None or dead.key(key):
        return row
    try:
        new = store.resolve_msg_key(con, account, key)
    except errors.SearchInputError:
        return row
    kp = messages.split_key(new)
    made = row["created_at"] if "created_at" in row else row["deleted_at"]
    if kp is None or kp.create_time is None or kp.create_time > made:
        return row
    row = dict(row, msg_key=new)
    if "derivation_id" in row:
        row["derivation_id"] = f"{new}|{row['kind']}"
    return row


def import_manual(src: str | pathlib.Path, *,
                  db_path: pathlib.Path | None = None) -> ImportReport:
    """把备份恢复进索引（索引不存在就按当前 schema 建一个新的）。**幂等**：再导一次全是 identical。

    原则：
    - 先完整校验备份（`load_backup`），校验不过一行都不写；
    - **不覆盖**索引里已有的人工记录（保留较新的现状）；唯一的升级是把机器识别的 `auto` OCR/ASR
      行换成备份里的人工版本；
    - **尊重排除清单**：被 `purge --chat` 销毁的内容，其证据 / 派生文本 / 墓碑 / 主张一律不恢复
      （销毁的承诺是「下次导出也回不来」，备份不能成为后门）；证据全部被销毁的主张按 purge 的口径落成
      `retracted`。「已销毁」按时间判（`_Destroyed`）：销毁之后新建的人工数据照常恢复；
    - 旧备份里的 4 段键先换成库里的键（`_current_key_row`），否则恢复出来的记录对不上任何消息；
      会话销毁过的不换，按已销毁处理；
    - 证据的 `claim_id` 既不在备份里、也不在索引里（孤儿）→ 不写，计 `skipped_orphan`；
    - 整个恢复在一个写事务里，任何一步失败整体回滚。
    登记在飞任务 `manual_import`：与 `purge` 双向互斥，销毁进行中不会把记录写回来。
    """
    back = load_backup(src)
    out: dict[str, Counter] = {}
    try:
        with tasks.claim("manual_import"), store.open(db_path) as con:
            store.begin_immediate(con)
            dead = _Destroyed(con)
            keyed = {name: [_current_key_row(con, r, dead) for r in back.tables[name]]
                     for name in ("fact_evidence", "derived_text", "derived_tombstone")}
            ev_by_claim: dict[str, list[str]] = {}
            for e in keyed["fact_evidence"]:
                ev_by_claim.setdefault(e["claim_id"], []).append(e["msg_key"])
            skipped_claims: set[str] = set()
            stats: Counter = Counter()
            prepared: list[dict] = []
            for row in back.tables["fact_claim"]:
                if dead.claim(row["account"], row["chat_id"], row["created_at"]):
                    skipped_claims.add(row["claim_id"])
                    stats["skipped_excluded"] += 1
                    continue
                evs = set(ev_by_claim.get(row["claim_id"], ()))
                if (evs and row["status"] != store.CLAIM_RETRACTED
                        and all(dead.key(k) for k in evs)):
                    # 证据全被销毁：主张不得继续成立（与 `store.delete_chat` 同口径，保留审计痕迹）
                    row = dict(row, status=store.CLAIM_RETRACTED,
                               note=row["note"] or store.EVIDENCE_PURGED)
                    stats["retracted_for_purge"] += 1
                prepared.append(row)
            stats += _restore(con, _BY_NAME["fact_claim"], prepared)
            out["fact_claim"] = stats

            def key_skip(row: dict) -> str | None:
                return "skipped_excluded" if dead.key(row["msg_key"]) else None

            backup_claims = {r["claim_id"] for r in back.tables["fact_claim"]}

            def evidence_skip(row: dict) -> str | None:
                if row["claim_id"] in skipped_claims:
                    return "skipped_excluded"
                if (reason := key_skip(row)) is not None:
                    return reason
                if row["claim_id"] not in backup_claims and con.execute(
                        "SELECT 1 FROM fact_claim WHERE claim_id=?", (row["claim_id"],)
                ).fetchone() is None:
                    return "skipped_orphan"      # 主张既不在备份里、也不在索引里：不写孤儿证据
                return None

            def restore(name: str, skip: Callable[[dict], str | None], **kw) -> None:
                out[name] = _restore(con, _BY_NAME[name], keyed[name], skip=skip, **kw)
                if n := sum(1 for r in keyed[name]
                            if _legacy_key_account(r["msg_key"]) is not None and not skip(r)):
                    out[name]["legacy_key_unresolved"] = n

            restore("fact_evidence", evidence_skip)
            restore("derived_text", key_skip,
                    upgrade=lambda cur, new: cur["status"] == derived.STATUS_AUTO)
            restore("derived_tombstone", key_skip)
    except sqlite3.IntegrityError as exc:
        raise errors.ManualBackupError(
            f"备份里有违反索引约束的记录，已整体回滚：{errors.redact(str(exc))}",
            hint="备份可能被改过；换一份备份") from exc
    except (sqlite3.Error, OSError) as exc:
        raise store.index_unavailable(exc) from exc
    return ImportReport(back.sha256, out)
