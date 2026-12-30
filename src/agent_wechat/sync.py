"""一次同步的编排与只读健康诊断（Phase 04）。

**同步是 CLI 专属的运维路径**（与 `purge` 同类，不进 MCP）：它把
「环境检查 → 消息增量同步（含历史回看）→ 向量脏队列 → 健康快照」串成一次可重复执行
的动作。并发用**全局文件锁**（非阻塞）：所有账号共用同一个 `index.db`，让两个账号并行
写库既没有收益又制造锁竞争，所以同一时刻只允许一个同步。

**日志只记计数**：`sync.log` 是 JSONL，每行
`{ts, account, status, exported, skipped, vector, duration_ms}`（有分片被跳过时另带
`skipped_shards`：库的相对路径）——**不写消息正文、密钥、媒体路径**。
清理用 CLI `agent-wechat logs clean --yes`（连 launchd 的 out/err 一起）。

**调度只写文件**：`schedule install` 生成 launchd plist 并落在真实家目录的
`~/Library/LaunchAgents/`，**从不调用 launchctl**；启用/停用命令打印给用户自己执行。
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import pathlib
import plistlib
import shutil
import sqlite3
import sys
import time
from collections.abc import Iterator, Mapping
from typing import Any

from . import account as account_mod
from . import (decrypt, errors, exclusions, export, keys, migrations, private, store, strictfs, tasks,
               vector)

MIN_FREE_BYTES = 200 * 1024 * 1024        # 同步前至少留 200 MB
MAX_INTERVAL_MINUTES = 525600             # 一年：再大多半是写错了单位，天文数字还会让 plist 序列化溢出
LOCK_NAME = "sync.lock"
LOG_NAME = "sync.log"
LAUNCHD_LOGS = ("sync.launchd.out.log", "sync.launchd.err.log")
LABEL = "com.agent-wechat.sync"

# 状态词汇表：**单一来源**（CLI/文档/测试都引用这些常量，避免字符串各写一遍）。
OK = "ok"
NO_NEW = "no_new"
WECHAT_NOT_RUNNING = "wechat_not_running"
ACCOUNT_NOT_FOUND = "account_not_found"
KEY_MISSING = "key_missing"
KEY_INVALID = "key_invalid"
SOURCE_UNAVAILABLE = "source_unavailable"
INDEX_UNAVAILABLE = "index_unavailable"
VECTOR_UNAVAILABLE = "vector_unavailable"
# 另一个向量构建正持有构建锁：消息已同步、本轮跳过向量，**不算失败**（下一轮会补上）
VECTOR_BUSY = "vector_busy"
# 有消息分片读不了、被跳过（其余照常同步）：**算成功**（退出码 0），但终态、日志与 doctor 都点名
# 是哪个库——此前记成 ok / no_new，只有那一次的 JSON 里提一句，持续坏着的库从此无声无息
PARTIAL = "partial"
DISK_LOW = "disk_low"
DISK_ERROR = "disk_error"
CONCURRENT = "concurrent"
FAILED = "failed"
_OK_STATUSES = frozenset({OK, NO_NEW, VECTOR_BUSY, PARTIAL})
# 最近一次同步没把活干完的终态（`partial` 跳过了分片，其余没做完就停了）：判「干没干完」用
# `is_incomplete`；成功的整账号导出（`usecases.settle_sync_state`）据此清掉终态行
INCOMPLETE_STATUSES = frozenset({PARTIAL, FAILED, KEY_MISSING, KEY_INVALID, SOURCE_UNAVAILABLE,
                                 INDEX_UNAVAILABLE, DISK_LOW, DISK_ERROR})


def is_incomplete(state: Mapping[str, Any] | None) -> bool:
    """最近一次同步（`store.load_sync_state` 的那一行）是否没干完。doctor 与 `index_state` 共用。

    只看终态不够：向量阶段也失败时状态被 `vector_unavailable` 盖掉，跳过的库只留在 stats 里。
    stats 是 JSON 文本，坏了 / 不是对象按「没有跳过」。"""
    if not state:
        return False
    return state.get("status") in INCOMPLETE_STATUSES or _has_skipped_shards(state)


def _has_skipped_shards(state: Mapping[str, Any]) -> bool:
    try:
        return bool((json.loads(state.get("stats") or "{}") or {}).get("skipped_shards"))
    except (ValueError, TypeError, AttributeError):
        return False


@dataclasses.dataclass
class SyncResult:
    account: str
    status: str
    started_at: int
    finished_at: int = 0
    exported: int = 0
    skipped: int = 0
    vector: dict | None = None
    health: dict | None = None
    degraded: list = dataclasses.field(default_factory=list)
    skipped_shards: list = dataclasses.field(default_factory=list)   # 被跳过的分片（相对路径）
    detail: str | None = None
    hint: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in _OK_STATUSES

    def to_dict(self) -> dict:
        out = {"account": self.account, "status": self.status,
               "started_at": self.started_at, "finished_at": self.finished_at,
               "exported": self.exported, "skipped": self.skipped, "ok": self.ok}
        if self.vector is not None:
            out["vector"] = self.vector
        if self.health is not None:
            out["health"] = self.health
        if self.degraded:
            out["degraded"] = self.degraded
        if self.skipped_shards:
            out["skipped_shards"] = self.skipped_shards
        if self.detail:
            out["detail"] = self.detail
        if self.hint:
            out["hint"] = self.hint
        return out


class _Abort(Exception):
    """内部分流：带状态与指引，由 `run_sync` 统一收成 SyncResult。"""

    def __init__(self, status: str, detail: str, hint: str | None = None) -> None:
        super().__init__(detail)
        self.status, self.detail, self.hint = status, detail, hint


@contextlib.contextmanager
def _sync_lock() -> Iterator[None]:
    """**全局**非阻塞排他锁。被占用时抛 `SyncBusy`（不是故障，是并发）。"""
    private.ensure_home_dirs()
    with private.file_lock(
            private.home_path(LOCK_NAME), what="同步锁",
            unavailable=lambda exc: errors.HomeUnavailable(
                f"无法建立同步锁：{exc}",
                hint="检查 AGENT_WECHAT_HOME 的权限与磁盘空间"),
            busy=lambda: errors.SyncBusy(
                "另一个同步正在运行",
                hint="等它结束后重试；终态可用 `agent-wechat doctor --account <账号>` 查看")):
        yield


def _vector_ready(con: sqlite3.Connection) -> bool:
    """向量索引是否已存在（存在才有「处理脏队列」这一步；不存在不算故障）。"""
    if not store.has_table(con, "vector_meta"):
        return False
    row = con.execute("SELECT embedded FROM vector_meta WHERE model_id=?",
                      (vector.MODEL_ID,)).fetchone()
    return bool(row and int(row[0]) > 0)


def _model_cache_ready() -> bool:
    """模型缓存里**真的有东西**（空目录不算可用）。

    `FastEmbedEmbedder._ensure()` 在失败路径上也会建目录，所以「目录存在」不能回答
    「模型可用」——这里看目录里有没有条目。
    """
    try:
        return any(vector.MODEL_CACHE_DIR.iterdir())
    except OSError:
        return False


def _unknown_account(account: str) -> str | None:
    """账号既不在本机账号目录里、也不在索引里 → 问题文案；两边有一边读不出来就不下结论。"""
    try:
        known = set(private.account_dirs())
        if account in known:
            return None
        if store.index_exists():
            with store.open_readonly() as con:
                known |= {a for (a,) in con.execute("SELECT DISTINCT account FROM messages")}
    except (errors.AgentWeChatError, sqlite3.Error, OSError):
        return None
    if account in known:
        return None
    return f"账号目录不存在: {account}（已知: {sorted(known)}）"


def _append_log(rec: dict) -> None:
    """JSONL 一行，只含计数与状态。文件 0600（含账号标识，不含内容）。"""
    path = private.home_path(LOG_NAME)
    try:
        # `sync.log` 若被换成指向容器的符号链接，追加会写进只读的微信目录——写前拒绝，当作写不进去。
        private.refuse_container_write(path, what="同步日志")
        with private.open_append_private(path) as f:
            f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
    except (OSError, errors.AgentWeChatError):
        pass          # 日志写不进去不该让同步失败


def _record(result: SyncResult, stats: dict | None = None) -> None:
    """把终态写进 `sync_state`。

    - **索引库不存在时不建库**（只读诊断同一条规矩）；
    - `concurrent` 不写：那次运行没做任何事，不该覆盖该账号上一次真实终态。
    """
    if result.status == CONCURRENT or not result.account:
        return
    try:
        if not store.index_exists():
            return
        with store.open() as con:
            store.record_sync_state(
                con, result.account, started_at=result.started_at,
                finished_at=result.finished_at, status=result.status,
                error=result.detail,
                stats=json.dumps(stats or {}, ensure_ascii=False, sort_keys=True))
            con.commit()
    except (sqlite3.Error, OSError, errors.AgentWeChatError):
        pass


def diagnose(account: str | None = None, *, last_sync: dict | None = None) -> dict:
    """只读健康诊断。**不建库、不加载扩展、不联网。**

    `last_sync` 只有 `run_sync` 传：它取快照时本轮终态还没落库，库里那一行是上一轮的。"""
    out: dict = {
        "account": account,
        "wechat": None,
        "key": {"cached": None},
        "index": {"exists": None},
        "schema": {"latest": store.SCHEMA_VERSION, "version": None, "pending": None},
        "fts": {"messages": None, "indexed": None, "triggers_ok": None, "desync": None,
                "bulk_pending": None, "short": None},
        "watermarks": {"rows": None, "accounts": None},
        "audit": {"cursors": None},
        "dirty": {"pending": None, "failed": None, "max_attempts": None,
                  "by_reason": {}},
        "vector": {"indexed": False, "model": vector.MODEL_ID, "embedded": 0,
                   "model_matches": None, "model_cache": _model_cache_ready(),
                   "installed": vector.semantic_installed()},
        "tasks": {"running": 0, "failed": 0},
        "sync_state": None,
        "permissions": {"home_mode": None, "private": None},
        "disk": {"free_bytes": None},
        "source": {"container": None, "accounts": None, "shards": None},
        "problems": [],
    }
    current: str | None = None
    try:                    # 微信目录进不去时 `status()` 也抛：记成问题，本地这一侧照常诊断
        st = account_mod.status()
        current = st.current
        out["wechat"] = {"running": st.running, "current": current,
                         "accounts": len(st.accounts)}
        out["source"]["accounts"] = len(private.account_dirs())
        if account:
            out["source"]["shards"] = len(private.message_shards(account))
    except errors.AgentWeChatError as exc:
        out["problems"].append(f"源目录读不了：{exc}")
    out["source"]["container"] = os.path.exists(private.XWECHAT_FILES)    # 进不去算没有，上面已记过问题
    if account and (unknown := _unknown_account(account)):
        out["problems"].append(unknown)
    # 看**该账号**有没有缓存的密钥：缓存文件在、里面却没有这个账号（或文件损坏）时，导出照样要先
    # bootstrap。没给 --account 就按当前登录账号判（与其它子命令「省略即当前登录账号」同口径）；
    # 连登录账号都判不出时才退回只看文件在不在——没有账号可比对，只能说「有没有缓存」。
    who = account or current
    try:
        out["key"]["cached"] = (keys.load_cached_hex(private.bare_wxid(who)) is not None
                                if who else keys.CACHE_FILE.exists())
    except (OSError, errors.AgentWeChatError) as exc:
        out["problems"].append(f"密钥缓存读不了：{exc}")
    # 解密后端（Phase 02）：进程内是默认；回退到 CLI 时没有 sqlcipher 命令就什么都读不了
    backend = decrypt.backend()
    out["decrypt"] = {"backend": backend, "sqlcipher_cli": shutil.which("sqlcipher") is not None}
    if backend == "cli" and not out["decrypt"]["sqlcipher_cli"]:
        out["problems"].append("解密回退到了 sqlcipher CLI，但找不到 sqlcipher 命令"
                               "（`uv sync` 装回 sqlcipher3-wheels，或 brew install sqlcipher）")

    try:
        out["index"]["exists"] = store.index_exists()     # 数据目录进不去时抛，落到下面那句
        stat = os.stat(private.HOME_DIR)
        mode = stat.st_mode & 0o777
        out["permissions"] = {"home_mode": oct(mode), "private": mode & 0o077 == 0}
        if not out["permissions"]["private"]:
            out["problems"].append("数据目录权限不是 0700（其它用户可读）")
    except (OSError, errors.HomeUnavailable):
        out["problems"].append("数据目录不存在或不可读")

    free = store.free_bytes()
    out["disk"] = {"free_bytes": free}
    if free is not None and free < MIN_FREE_BYTES:
        out["problems"].append(f"磁盘可用空间低于 {MIN_FREE_BYTES // (1024 * 1024)} MB")

    # 走 `tasks.snapshot()`（读 + 解析 + 收割，**纯内存、无写入**），不走 `tasks.status()`：
    # 后者会顺手清扫陈旧 `.tmp`（写操作），而 doctor 承诺只读。此前这里自己重写了一份
    # 收割判据、漏了 24h 陈旧兜底——同一条任务 doctor 报 running、get_task_status 报 failed。
    recs = tasks.snapshot()
    if recs is None:
        out["problems"].append("任务注册表读不出来")
    else:
        out["tasks"] = {
            "running": sum(1 for r in recs.values() if r.get("status") == "running"),
            "failed": sum(1 for r in recs.values() if r.get("status") == "failed"),
        }
    # 进不去时 `exists()` 抛裸异常；那一情形上面已经记过问题
    quarantined = False
    with contextlib.suppress(OSError):
        quarantined = tasks.quarantine_file().exists()
    if quarantined:
        out["problems"].append(
            f"任务注册表曾损坏、已改名留底：{tasks.quarantine_file()}（确认没有任务在跑后删除它；"
            "它在时 purge 拒绝执行）")

    if os.path.exists(exclusions.path_for(store.DB_PATH)):      # 进不去算没有，同上
        try:
            with exclusions.standalone(store.DB_PATH, readonly=True) as con:
                exclusions.count(con)
        except (errors.AgentWeChatError, sqlite3.Error, OSError) as exc:
            out["problems"].append(f"排除清单读不出来：{errors.redact(str(exc.__cause__ or exc))}")

    if not out["index"]["exists"]:
        return out

    try:
        with store.open_readonly() as con:
            def has(name: str) -> bool:
                return con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (name,)).fetchone() is not None

            out["index"]["exists"] = True
            try:
                v = migrations.version_if_table_exists(con, migrations.SCOPE_MAIN)
            except sqlite3.Error:
                v = None
            if v:
                out["schema"].update(version=v, pending=v < store.SCHEMA_VERSION)
                if v > store.SCHEMA_VERSION:
                    out["problems"].append("索引库版本高于本程序（需升级程序或恢复备份）")
            if has("messages"):
                out["fts"]["messages"] = con.execute(
                    "SELECT count(*) FROM messages").fetchone()[0]
            # 首次导出的 FTS 批量路径：进行中时 FTS 为空、触发器拆着，都是预期态而不是问题
            bulk_live = False
            if has("fts_bulk_pending"):
                out["fts"]["bulk_pending"] = con.execute(
                    "SELECT count(*) FROM fts_bulk_pending").fetchone()[0]
                interrupted = store.fts_bulk_interrupted(con)
                bulk_live = bool(out["fts"]["bulk_pending"]) and not interrupted
                if interrupted:
                    # 只读诊断不修：下一次以读写方式打开索引（导出 / 同步，检索不算）时自动补建
                    out["problems"].append("首次导出的 FTS 批量重建被中断"
                                           "（下次导出或同步时自动补建，约每 10 万条 1 秒）")
            if has("messages_fts_docsize") and out["fts"]["messages"] is not None:
                out["fts"]["indexed"] = con.execute(
                    "SELECT count(*) FROM messages_fts_docsize").fetchone()[0]
                out["fts"]["desync"] = (out["fts"]["indexed"] != out["fts"]["messages"])
                if out["fts"]["desync"] and not bulk_live:
                    out["problems"].append("FTS 索引与消息表行数不一致（重跑一次导出即可重建）")
            # v14 短词索引（1–2 字查询）的补建进度：没补完是预期态（导出 / 同步时分批补），只报进度；
            # 补完了行数还对不上才是问题（下次导出开始时核账、自动重建）
            if has(f"{store.SHORT_FTS}_docsize") and has("short_backfill") and has("messages"):
                out["fts"]["short"] = store.short_index_progress(con)
                if out["fts"]["short"]["ready"] and (out["fts"]["short"]["indexed"]
                                                     != out["fts"]["short"]["total"]):
                    out["problems"].append("短词索引与消息表行数不一致（下次导出时自动重建）")
            names = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'")}
            # 短词索引的触发器批量灌库时也不拆（见 `store.fts_bulk_begin`），恒在
            required = ({"msg_reembed_au", *store.SHORT_TRIGGER_NAMES}
                        | (set() if bulk_live else set(store.FTS_TRIGGER_NAMES)))
            out["fts"]["triggers_ok"] = required <= names
            if not out["fts"]["triggers_ok"]:
                out["problems"].append("FTS/重嵌触发器缺失")
            if has("watermark"):
                row = con.execute(
                    "SELECT count(*), count(DISTINCT account) FROM watermark").fetchone()
                out["watermarks"] = {"rows": row[0], "accounts": row[1]}
            if has("audit_cursor"):
                out["audit"]["cursors"] = con.execute(
                    "SELECT count(*) FROM audit_cursor").fetchone()[0]
            out["dirty"] = store.reembed_queue_stats(con, account)
            # 没建过向量索引时队列由触发器照常投递、却没有消费者（sync 跳过向量阶段）——
            # 那不是积压，是「还没开这个功能」：报成 problem 会让 doctor 永远不干净。
            if (out["dirty"].get("pending") or 0) > 0 and _vector_ready(con):
                out["problems"].append(
                    f"重嵌队列有 {out['dirty']['pending']} 条积压（跑一次 vector-build 或 sync）")
            if (out["dirty"].get("failed") or 0) > 0:
                out["problems"].append(
                    f"{out['dirty']['failed']} 条重嵌失败（跑一次 vector-build，报错里有原因）")
            if has("vector_meta"):
                row = con.execute(
                    "SELECT embedded FROM vector_meta WHERE model_id=?",
                    (vector.MODEL_ID,)).fetchone()
                foreign = con.execute(
                    "SELECT 1 FROM vector_meta WHERE model_id!=? LIMIT 1",
                    (vector.MODEL_ID,)).fetchone()
                out["vector"].update(indexed=bool(row and int(row[0]) > 0),
                                     embedded=int(row[0]) if row else 0,
                                     model_matches=foreign is None)
                if foreign is not None:
                    out["problems"].append("向量索引由其它模型构建（需 rebuild）")
                if out["vector"]["indexed"] and not out["vector"]["installed"]:
                    # 没建过索引时「没装」只是没开这个功能，不算问题；建过了才是能力丢了
                    out["problems"].append(f"向量索引已建，但{vector.SEMANTIC_MISSING}"
                                           "（`uv sync --extra semantic`）")
            if has("sync_state") and account:
                out["sync_state"] = last_sync or store.load_sync_state(con, account)
                last = out["sync_state"] or {}
                if is_incomplete(last):
                    why = last.get("error") or ("有消息库被跳过" if _has_skipped_shards(last)
                                                else "原因没有记下来，重跑一次同步")
                    out["problems"].append(f"上次同步不完整：{why}")
    except (errors.AgentWeChatError, sqlite3.Error, OSError) as exc:
        out["problems"].append(f"索引库读取出错：{exc}")
    return out


SOURCE_RETRIES = 1          # 源侧瞬时失败（`SourceUnreadable`）在同一轮内的重试次数
SOURCE_RETRY_DELAY = 1.0    # 秒：给微信一点时间写完


def _decrypt_status(exc: errors.DecryptError) -> str:
    """解密失败再分一层：**快照读不动**与**页校验失败**（快照那一刻微信正在写，重试即可）
    是源的问题，**解不开**才像密钥的问题——后者才该叫用户重新 bootstrap。"""
    return SOURCE_UNAVAILABLE if isinstance(exc, errors.SourceUnreadable) else KEY_INVALID


def _health_summary(info: dict) -> dict:
    """同步终态里保留的**计数摘要**（不带路径、不带错误正文）。"""
    return {
        "schema_version": info["schema"]["version"],
        "schema_pending": info["schema"]["pending"],
        "fts_desync": info["fts"]["desync"],
        "dirty_pending": info["dirty"]["pending"],
        "vector_indexed": info["vector"]["indexed"],
        "problems": len(info["problems"]),
    }


def _sync_vector(acct: str) -> dict:
    """向量阶段：没建过索引就跳过；建过则用**只读模型缓存**跑增量（不发网络请求）。"""
    try:
        with store.open() as con:
            ready = _vector_ready(con)
        if not ready:
            return {"skipped": True, "reason": "index_not_built"}
        res = vector.build_index(
            accounts=[acct],
            embedder=vector.FastEmbedEmbedder(local_files_only=True),
            dirty_budget_s=vector.DIRTY_SYNC_BUDGET_S)    # 重嵌队列限时消费，剩下的下一轮
        return {"embedded": res["embedded_this_run"],
                "skipped_rows": res["skipped_this_run"]}
    except errors.VectorBusy as exc:
        # 别的进程正在构建向量（持构建锁）：不是「不可用」，本轮跳过、记成 vector_busy
        return {"skipped": True, "reason": VECTOR_BUSY, "detail": str(exc)}
    except errors.AgentWeChatError as exc:
        # 索引库打不开 / 迁移失败 / 模型不可用：都算**向量阶段**失败——消息已经同步完了，
        # 归类成 vector_unavailable（部分成功），而不是把整次同步说成失败。
        return {"error": str(exc)}
    except (sqlite3.Error, OSError) as exc:      # 读 `vector_meta` 那一句的裸错误，同上
        return {"error": str(store.index_unavailable(exc))}


def run_sync(account: str | None = None, *, full: bool = False,
             skip_vector: bool = False, now: int | None = None) -> SyncResult:
    """执行一次同步。任何可区分的前置/阶段失败都折成 `status`，不抛给调用方。"""
    started = int(now if now is not None else time.time())
    res = SyncResult(account=account or "", status=FAILED, started_at=started)
    stats: dict = {}
    record = True
    stack = contextlib.ExitStack()

    try:
        account_mod.invalidate()                # 写库前现探：不信缓存里的旧账号
        st = account_mod.status()
        if account is None and not st.running:
            raise _Abort(WECHAT_NOT_RUNNING,
                         "微信未运行，无法确定当前登录账号",
                         "打开并登录微信，或用 --account 显式指定本机已有账号")
        try:
            acct = account_mod.resolve_account(account)
        except errors.AccountNotFound as exc:
            raise _Abort(ACCOUNT_NOT_FOUND if account else WECHAT_NOT_RUNNING,
                         str(exc), "用 --account 指定本机已有账号，或先登录微信") from exc
        res.account = acct

        # 先登记、后拿同步锁：`_sync_lock()` 会在数据目录里建 sync.lock，放在前面的话 purge 期间
        # 被 `tasks.claim` 拒绝的 sync 也会在正被删的目录里留下这个文件。反过来的代价只是：撞上
        # 另一个同步时，本次在注册表里短暂占一条 running（拿锁失败即随 claim 退出删掉）。
        stack.enter_context(tasks.claim("sync", account=acct))
        stack.enter_context(_sync_lock())
        free = store.free_bytes()
        if free is not None and free < MIN_FREE_BYTES:
            raise _Abort(DISK_LOW,
                         f"磁盘可用空间不足（{free // (1024 * 1024)} MB"
                         f" < {MIN_FREE_BYTES // (1024 * 1024)} MB）",
                         "清理磁盘后重试；同步会在写库前停止")
        try:
            keys.get_passphrase(acct)
        except errors.KeyNotFound as exc:
            raise _Abort(KEY_MISSING, str(exc),
                         "先完成一次性引导（见 INSTALL.md §5）") from exc

        from . import usecases                 # 函数内导入：core 不静态依赖入口层

        try:
            # 源侧的瞬时失败（页校验不过、快照期间主库被反复改写：微信正在写）本轮内再试一次，
            # 不等下一轮。导出幂等、已提交的批次不重做。单个分片解不开时导出**跳过该库**照常返回
            # （`reader._skip_bad`），只有全部分片都失败才抛，所以要看两处：整体抛出的
            # `SourceUnreadable`，以及成功返回、但有分片因它被跳过。后者重试用**增量**：`full`
            # 那一趟已把整段历史读完、被跳过的库水位线已清零，再全量重扫一遍只会白读其余分片、
            # 重复计跳过数。被跳过的库若是「解不开」（`DecryptError` 本体）不重试——再试也一样。
            #
            # 计数按各次尝试**累加**：失败的那次可能已提交了部分分片，重试时水位线已前进、只读到
            # 剩下的行——只记最后一次会把「导进了 N 行」报成 no_new / exported=0。行数口径是
            # 「真正新插入的行」，`full` 重扫时这些行已在库里、不会再数一遍；跳过数会：被排除的行
            # 重扫时再挡一遍，所以「`full` 失败且还要再试」的那一次不加。
            run_full = full
            try:
                for attempt in range(1 + SOURCE_RETRIES):
                    out = export.ExportResult()
                    retrying = False                     # 这次失败了、接下来还要再试
                    try:
                        export.run_export(acct, full=run_full, out=out)
                    except errors.SourceUnreadable:
                        if attempt == SOURCE_RETRIES:
                            raise
                        retrying = True
                    finally:
                        res.exported += out.rows
                        if not (retrying and run_full):
                            res.skipped += out.skipped
                    if not retrying:
                        torn = any(isinstance(exc, errors.SourceUnreadable)
                                   for _rel, exc in out.skipped_shards)
                        if not torn or attempt == SOURCE_RETRIES:
                            break
                        run_full = False
                    time.sleep(SOURCE_RETRY_DELAY)
            finally:
                stats.update(exported=res.exported, skipped=res.skipped)
            # 降级与跳过的库只报最后一次成功的尝试：重试补上了的不算
            res.degraded = [d.envelope()
                            for d in usecases.degradations_of(out.drift, out.source_notes)]
            # 仍被跳过的库：本轮记 `partial`，并落进终态与日志
            res.skipped_shards = [rel for rel, _exc in out.skipped_shards]
            if res.skipped_shards:
                stats["skipped_shards"] = res.skipped_shards
        except errors.KeyNotFound as exc:
            raise _Abort(KEY_MISSING, str(exc), "重新引导") from exc
        except errors.DecryptError as exc:
            raise _Abort(_decrypt_status(exc), str(exc),
                         "若是密钥失效：重新 bootstrap 后重试；若是源不可读：检查完全磁盘访问"
                         "权限与容器路径；若是页校验失败：微信正在写（本轮已重试过一次），下一轮会再试") from exc
        except errors.DataNotFound as exc:
            raise _Abort(SOURCE_UNAVAILABLE, str(exc),
                         "确认微信数据目录存在、且具备完全磁盘访问权限") from exc
        except errors.SchemaMigrationError as exc:
            raise _Abort(INDEX_UNAVAILABLE, str(exc), exc.hint) from exc
        except errors.IndexUnavailable as exc:
            raise _Abort(INDEX_UNAVAILABLE, str(exc), exc.hint) from exc
        except errors.HomeUnavailable as exc:
            raise _Abort(DISK_ERROR, str(exc), exc.hint) from exc

        if not skip_vector:
            res.vector = _sync_vector(acct)
        else:
            res.vector = {"skipped": True, "reason": "skip_vector"}
        stats["vector"] = {k: res.vector[k] for k in
                           ("embedded", "skipped_rows", "skipped")
                           if k in res.vector}

        res.status = (NO_NEW if res.exported == 0 and res.skipped == 0
                      and (res.vector or {}).get("embedded", 0) == 0
                      else OK)
        if res.skipped_shards:
            # 排在向量两态之前：`vector_unavailable` 更重（退出码 1）会盖掉状态，但跳过的库
            # 仍拼进 detail、留在 stats / 日志里；`vector_busy` 是瞬态，不盖 `partial`
            res.status = PARTIAL
            res.detail = (f"跳过了 {len(res.skipped_shards)} 个读不了的消息库："
                          f"{'、'.join(res.skipped_shards)}（其余照常同步，这些库的新消息本轮没进索引）")
            res.hint = ("页校验失败多是微信正在写，下一轮会再试；每轮都出现就看 doctor，"
                        "若是「解不开」检查该库是否损坏，或重新 bootstrap")
        if (res.vector or {}).get("error"):
            res.status = VECTOR_UNAVAILABLE
            res.detail = "；".join(x for x in (res.vector["error"], res.detail) if x)
            res.hint = "消息已同步；向量索引失败见 doctor 的 vector/dirty 段"
        elif res.status != PARTIAL and (res.vector or {}).get("reason") == VECTOR_BUSY:
            res.status = VECTOR_BUSY
            res.detail = res.vector.get("detail")
            res.hint = "消息已同步；另一个向量构建正在进行，本轮跳过向量，下一轮会补上"

        # 任务书 §2 的最后一步：健康快照（与 doctor 同源，只保留计数摘要）。排在定终态之后
        res.health = _health_summary(diagnose(acct, last_sync={
            "status": res.status, "error": res.detail, "stats": json.dumps(stats)}))
        stats["health"] = res.health

    except _Abort as exc:
        res.status, res.detail, res.hint = exc.status, exc.detail, exc.hint
    except errors.SyncBusy as exc:
        res.status, res.detail, res.hint = CONCURRENT, str(exc), exc.hint
    except errors.TaskBusy as exc:
        # 有销毁（purge）在跑：本轮不开始，也**不落终态**——终态写在索引库里，`purge --all`
        # / `--index` 正在删的就是它，写一笔会把刚删的库建回来。
        res.status, res.detail, res.hint = CONCURRENT, str(exc), exc.hint
        record = False
    except KeyboardInterrupt:
        # 终态照常落盘（下面的 finally），但要记下为什么没干完：不然 doctor 只能猜。
        # 终态已定、中断在最后的健康快照里时保留原说明
        res.detail = res.detail or "被中断"
        raise
    except errors.AccountNotFound as exc:
        res.status, res.detail = ACCOUNT_NOT_FOUND, str(exc)
    except errors.AgentWeChatError as exc:
        res.status, res.detail, res.hint = FAILED, str(exc), exc.hint
    except OSError as exc:
        res.status, res.detail = DISK_ERROR, errors.redact(f"{type(exc).__name__}: {exc}")
    except Exception as exc:                 # noqa: BLE001 — 编排层兜底：未预期异常也要落终态
        res.status, res.detail = FAILED, errors.redact(f"{type(exc).__name__}: {exc}")
    finally:
        res.finished_at = int(now if now is not None else time.time())
        try:
            if res.account and record:
                _record(res, stats)
                _append_log({"ts": res.finished_at, "account": res.account,
                             "status": res.status, "exported": res.exported,
                             "skipped": res.skipped,
                             "vector": stats.get("vector", {}),
                             "duration_ms": max(0, (res.finished_at - res.started_at) * 1000)}
                            | ({"skipped_shards": res.skipped_shards} if res.skipped_shards else {}))
        finally:
            # 终态写进索引库也在 claim 与同步锁之内：否则 purge --all / --index 可能在两步之间
            # 删掉库、或覆盖掉这里刚写的 sync_state；放锁前落盘也顺带堵住写回已删目录的竞态。
            stack.close()
    return res


# ---------- 日志清理 ----------

def log_path() -> pathlib.Path:
    return private.home_path(LOG_NAME)


def clean_logs(*, yes: bool) -> dict:
    """删除同步日志与 launchd 的 out/err 日志。不加 `--yes` 只回报将要删什么。

    launchd 的两个日志装的是 `sync --json` 的信封（含 detail/hint），一并算作同步日志。
    与 `ensure_home_dirs` 共用数据目录位置闸门（相对路径 / 容器 / 系统或共享目录 / 非本工具目录拒绝）。
    """
    private.refuse_unsafe_home_location()
    paths_ = [log_path(), *(private.home_path(n) for n in LAUNCHD_LOGS)]
    try:
        existing = [p for p in paths_ if strictfs.exists(p)]
        size = sum(p.stat().st_size for p in existing)
        if not yes:
            return {"would_remove": len(existing), "bytes": size,
                    "files": [p.name for p in existing]}
        for p in existing:
            p.unlink()
        return {"removed": len(existing), "bytes": size,
                "files": [p.name for p in existing]}
    except OSError as exc:
        raise errors.HomeUnavailable(
            f"日志清理失败：{exc}",
            hint="检查 AGENT_WECHAT_HOME 的权限") from exc


# ---------- launchd（只生成/安装文件，从不调用 launchctl） ----------

def _program() -> str:
    found = shutil.which("agent-wechat")
    if found:
        return str(pathlib.Path(found).resolve())
    return str(pathlib.Path(sys.executable).with_name("agent-wechat"))


def launchd_plist(*, account: str | None = None,
                  interval_minutes: int = 360) -> str:
    """用户级 LaunchAgent 的 plist 文本。`RunAtLoad=false`：登录时不自动跑。"""
    if interval_minutes < 5:
        raise errors.SyncInputError(
            f"interval_minutes 至少 5 分钟（收到 {interval_minutes}）",
            hint="用 --interval-minutes 给一个 ≥5 的值（默认 360）")
    if interval_minutes > MAX_INTERVAL_MINUTES:
        raise errors.SyncInputError(
            f"interval_minutes 至多 {MAX_INTERVAL_MINUTES} 分钟（一年）",
            hint="用 --interval-minutes 给一个更小的值（默认 360）")
    if account is not None:        # 装进定时任务后才发现账号写错，每一轮都会失败且没人看见
        account_mod.resolve_account(account)
    # 数据目录的位置闸门与 `ensure_home_dirs` / `logs clean` 同一份：填进 plist 的
    # StandardOutPath / StandardErrorPath 由 launchd 在进程启动前自行打开，绕得过 Python
    # 侧任何写闸门——HOME 在容器 / 系统目录 / 相对路径时必须在生成 plist 之前拒绝。
    private.refuse_unsafe_home_location()
    for name in LAUNCHD_LOGS:
        private.refuse_container_write(private.home_path(name), what="launchd 日志")
    args = [_program(), "sync", "--json"]
    if account:
        args += ["--account", account]
    payload: dict[str, object] = {
        "Label": LABEL,
        "ProgramArguments": args,
        "StartInterval": int(interval_minutes) * 60,
        "RunAtLoad": False,
        # launchd 在 Python 之外创建 StandardOutPath / StandardErrorPath；不写 Umask 时按默认
        # 0644 落盘，日志里的账号/错误信封会对同机其他用户可读。
        "Umask": 0o077,
        "StandardOutPath": str(private.home_path(LAUNCHD_LOGS[0])),
        "StandardErrorPath": str(private.home_path(LAUNCHD_LOGS[1])),
    }
    # 自定义数据目录要带进定时任务：launchd 起的进程没有当前 shell 的环境变量，不写的话它会
    # 同步进默认的 `~/.agent-wechat`，而上面两个日志路径却指着自定义目录——安装时看着一切正常，
    # 实际同步到了另一个地方。只在数据目录不是默认值时写（默认安装的 plist 保持原样）。
    if private.HOME_DIR != pathlib.Path.home() / ".agent-wechat":
        payload["EnvironmentVariables"] = {"AGENT_WECHAT_HOME": str(private.HOME_DIR)}
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False).decode("utf-8")


def schedule_install(*, account: str | None = None,
                     interval_minutes: int = 360) -> pathlib.Path:
    """写 plist 到真实家目录的 `~/Library/LaunchAgents/`。**不加载**（默认不启用）。"""
    dest = private.launch_agents_dir() / f"{LABEL}.plist"
    # 先生成内容（相对路径等校验在这里报错），再建目录：拒绝时不留下空的 LaunchAgents 目录
    body = launchd_plist(account=account, interval_minutes=interval_minutes)
    # LaunchAgents 目录本身可能是符号链接（指向微信容器时不许把 plist 写进去）。
    private.refuse_container_write(private.launch_agents_dir(), what="LaunchAgents 目录")
    # 先把两个日志以 0600 建好/收紧：launchd 启动进程时只会打开已存在的文件沿用权限，
    # 否则会按自身默认（0644）创建。放在建目录/写 plist 之前，准备失败不留半截安装。
    # 容器写闸已由上面的 launchd_plist() 对这两个日志路径做过；这里只预建/收紧 0600。
    for name in LAUNCHD_LOGS:
        log = private.home_path(name)
        try:
            with private.open_append_private(log):
                pass
        except OSError as exc:
            raise errors.HomeUnavailable(
                f"无法准备 launchd 日志：{exc}",
                hint="检查数据目录下 sync.launchd.out.log / sync.launchd.err.log 的权限与属主，"
                     "或删掉后重试") from exc
    try:
        private.launch_agents_dir().mkdir(parents=True, exist_ok=True)
        private.atomic_write(dest, body, mode=0o600)
    except OSError as exc:
        raise errors.HomeUnavailable(
            f"无法写入 LaunchAgent：{exc}",
            hint="检查 ~/Library/LaunchAgents 的权限") from exc
    return dest


def schedule_uninstall() -> bool:
    dest = private.launch_agents_dir() / f"{LABEL}.plist"
    # 卸载只删名字，但父目录若是指向容器的符号链接，unlink 仍会删到容器里的同名文件。
    private.refuse_container_write(private.launch_agents_dir(), what="LaunchAgents 目录")
    try:
        if strictfs.is_symlink(dest) or strictfs.exists(dest):
            dest.unlink()
            return True
    except OSError as exc:
        raise errors.HomeUnavailable(
            f"无法移除 LaunchAgent：{exc}",
            hint="检查 ~/Library/LaunchAgents 的权限") from exc
    return False


def schedule_commands(account: str | None = None) -> dict:
    """启用/停用/查看的具体命令（打印给人执行，程序自己不跑）。"""
    dest = private.launch_agents_dir() / f"{LABEL}.plist"
    uid = os.getuid()
    return {
        "plist": str(dest),
        "enable": f"launchctl bootstrap gui/{uid} {dest}",
        "kickstart": f"launchctl kickstart -k gui/{uid}/{LABEL}",
        "disable": f"launchctl bootout gui/{uid}/{LABEL}",
        # `doctor` 本来就恒输出 JSON，没有 `--json` 这个参数——印一个不存在的参数，
        # 用户照着抄会得到 `unrecognized arguments`（退出码 2）。
        "inspect": "agent-wechat doctor",
    }
