"""通用后台长任务注册表（MCP 长任务用）：登记、进度、持久化、失败不崩进程。

export 与向量索引共用；任务记录持久化到 ~/.agent-wechat/tasks.json。**每个操作都从磁盘
重读、只把本操作改动的记录合并回去**（F2，T7 复审）：注册表是多个进程共享的状态——两个
MCP server 指向同一个 HOME 是文档推荐的部署，长驻进程必须看见别的进程刚写的记录，写回时
也不许把别人的记录整表抹掉（2026-10-14 01:33 那次真实覆写事故正是这一族）。文件缺失 =
空注册表；读不动/解不开 = 注册表**仍可用**（「坏文件不能让注册表整体不可用」是模块承诺），
但看不见别人的记录：读路径只照答**本进程自己**登记的记录；写路径先把坏文件**改名留底**为
`tasks.json.unreadable`（终审 C），再只带本进程自己的记录落盘——不能直接覆写：别的进程的
在飞记录就此抹掉，销毁类的 fail-closed 随即放行。留底在时销毁类继续拒绝，直到人确认没有
任务在跑后删掉它。

`rows` 有意保留两个写入方，语义不同、概不合并：
- `update(..., rows=n)` 写的是运行中的**进度**：本轮已处理行数，单调递增
  （export = 已导出行数、vector = 已嵌入行数）；
- runner 的返回值是**终值**：跑完由 `_run` 覆盖进度值（export = 本轮导出行数、
  vector = `embedded_this_run`）。runner 返回 None 则保留进度值。

任务登记归 usecases 层所有，本模块只提供注册表本身。
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pathlib
import threading
import time
import uuid
from typing import Callable, Iterator

from . import errors, private

# 孤儿任务的失败文案：上次进程退出时还在 running，说明它已经死了。不得新增
# `interrupted` 状态值——TOOLS.md §5 已把枚举发布为 running/done/failed 三值。
ORPHAN_ERROR = "进程中断，任务未完成"
# F6（T7 复审）：pid 复用的时间兜底。`os.kill(pid, 0)` 分不清「原任务」与「复用了该 pid 的
# 无关进程」，而错误的「还活着」会把该账号的新导出全部吸收进一条永不执行的幽灵任务。
# 判据是「**最后一次进度更新**（updated_at，老记录回落 started_at）距今超过 24 小时」——
# 不能只看 started_at：真·长任务（>24h）会因此被自家判死（F-B，T7 复验）。进度上报很密
# （export 每 2 万行、向量每批一次），所以活任务的 updated_at 恒新鲜；误判也有自愈：
# 本进程的下一次 update 会把 failed 改回 running。
STALE_RUNNING_SECONDS = 24 * 3600
# 保留策略：已结束（非 running）的记录最多留 KEEP_FINISHED 条，且超过 KEEP_FINISHED_SECONDS
# 的一律清掉；running 永不删。此前注册表只增不删，每次操作都整表重读 + 整表落盘，越用越慢。
KEEP_FINISHED = 200
KEEP_FINISHED_SECONDS = 30 * 24 * 3600
# 准入键（F1，T7 复审）：同 kind、且这些区分「目标」的字段全部相同才算同一次工作。
# 此前只看 (kind, account)——要 chatB 的调用会拿到 chatA 的 task_id、`full=True` 被增量
# 任务吸收、`build_vector_index()`（全部账号）被单账号任务吸收，调用方按 done 轮询后
# 会得出**错误**的结论（「李四导出了」而实际没跑）。新增区分字段时把它加进这个元组。
_IDENTITY_KEYS = ("account", "chat_id", "full", "rebuild")

TASKS_FILE = private.HOME_DIR / "tasks.json"
# 本进程（约略的）启动时刻：本模块载入时取一次。任务都由载入了本模块的进程登记，所以
# 「pid 是本进程、却开始于此刻之前」的 running 记录只能是上一个用了同一 pid 的进程留下的孤儿。
_PROCESS_STARTED_AT = int(time.time())
_tasks: dict[str, dict] = {}       # 本操作开头从磁盘重读的视图（见 _load_locked）
_lock = threading.Lock()
# 收尾没能落盘的终态（task_id → 要盖上去的字段，见 `_run`）：载入时盖回、落盘成功后清掉；
# 读接口（`status` / `running`）会补写一次（`flush_unsaved`）
_unsaved: dict[str, dict] = {}
# 进度上报（`update`）写失败时没能落盘的字段（task_id → 字段）。`rows` 是绝对值、下一次上报会补上，
# 但 `skipped` / `degraded` / `processed` 这类一次性字段不会再报第二遍：并进这里，下一次成功的
# `update` 或 `_finish` 先写出它们、再盖上更新的值（与 `_unsaved` 不同：它**不**在落盘时覆盖
# 新值，所以不进 `_apply_unsaved`）
_pending: dict[str, dict] = {}

# 本进程里有任务走到终态就唤醒等它的人（`wait_finished`）：MCP 的 `wait` 不必一直 0.5 s 轮询，
# 318 ms 的任务也不用多等近 200 ms。只管本进程的后台线程；别的进程起的任务照旧靠轮询超时发现。
# 计数而不是单纯的 Event：等待者在「读状态」之前先取计数，读完状态到开始等待之间的完成不会丢。
_finished_cv = threading.Condition()
_finished_count = 0


def finished_count() -> int:
    """本进程已走到终态的任务次数（单调递增）；配合 `wait_finished` 使用。"""
    with _finished_cv:
        return _finished_count


def wait_finished(seen: int, timeout: float) -> None:
    """最多等 `timeout` 秒，直到 `finished_count()` 不再等于 `seen`（先取计数、再读任务状态、
    最后才等，期间有任务完成就立即返回）。到时返回不代表有任务完成：调用方要重读状态。"""
    with _finished_cv:
        _finished_cv.wait_for(lambda: _finished_count != seen, timeout)


def _announce_finished() -> None:
    global _finished_count
    with _finished_cv:
        _finished_count += 1
        _finished_cv.notify_all()


def lock_file() -> pathlib.Path:
    """跨进程互斥的锁文件（F-A）。**调用时求值**（本仓约定：路径的唯一来源是拥有它的
    模块，且测试要能把 TASKS_FILE 重定向后跟着走）。`purge --all` 会在锁文件上看到它。"""
    return TASKS_FILE.with_name(TASKS_FILE.name + ".lock")


def quarantine_file() -> pathlib.Path:
    """读不出来的注册表被改名留底的位置。**调用时求值**（同 `lock_file`）。它在时销毁类拒绝
    （见 `registry_unreadable`）；确认没有任务在跑后手工删除即解除。"""
    return TASKS_FILE.with_name(TASKS_FILE.name + ".unreadable")


def _harvest(rec: dict, now: int) -> dict:
    """载入时把「进程确实死了」或「陈旧到不可信」的 running 收割成 failed。

    EA-015：此前无条件把 running 改判 failed——另一个进程（MCP server）里正在跑的任务
    被这里一读就写死，而 `get_task_status` 会答「失败」，使用者据得出的结论是**错的**。
    F6：只看 pid 不够（pid 会被复用）。第一道是「该 pid 现在的进程**晚于任务开始**才启动」
    （`private.pid_started_after`，与 `store.fts_bulk_interrupted` 同一判据）——起任务的进程必然
    早于 `started_at` 启动，晚于它的只能是复用者；判不出来时它答 False，于是还有第二道：
    时间兜底（STALE_RUNNING_SECONDS）。本进程 pid 的记录不问 `ps`（答案恒为否），改比
    `_PROCESS_STARTED_AT`：开始于本进程启动之前的，是崩溃进程的 pid 恰被本进程复用——不收割
    的话同目标的新任务会被它吸收（返回旧 id、runner 不跑），卡 running 直到心跳过期。
    """
    if rec.get("status") != "running":
        return rec
    seen = rec.get("updated_at") or rec.get("started_at")   # 老记录没有心跳 → 回落开始时刻
    stale = isinstance(seen, int) and now - seen > STALE_RUNNING_SECONDS
    pid, started = rec.get("pid"), rec.get("started_at")
    reused = isinstance(pid, int) and isinstance(started, int) and (
        started < _PROCESS_STARTED_AT if pid == os.getpid()
        else private.pid_started_after(pid, started))
    if stale or not private.pid_alive(pid) or reused:
        return {**rec, "status": "failed", "error": ORPHAN_ERROR}
    return rec


def snapshot() -> dict[str, dict] | None:
    """读 + 解析 + 收割（**纯内存、不写盘**——`doctor` 靠这一点保持只读）。
    文件不存在 → {}（稳定空表）；读不动/解不开/根不是对象 → None。"""
    try:
        raw = json.loads(TASKS_FILE.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    now = int(time.time())
    return {tid: _harvest(rec, now) for tid, rec in raw.items() if isinstance(rec, dict)}


@contextlib.contextmanager
def _file_lock(create: bool = True) -> Iterator[None]:
    """跨进程的「读—改—写」互斥（F-A，T7 复验）。

    进程内的 `_lock` 管不住另一个进程：两个进程在**同一瞬间** start 时，两边的
    「读盘 → 合并 → `os.replace`」会交错，后写者把先写者刚落的记录吞掉（重放实测
    5 轮里 4 轮），而「id 不在重读结果里就跳过」的守卫会把这个**瞬时**丢失变成
    **永久**丢失（受害进程再也认领不回自己的记录，连自己起的任务都答「未知任务」）。

    锁打在**独立锁文件**上而不是 TASKS_FILE 本身：`os.replace` 每次都换 inode，
    打在旧 inode 上的 flock 保护不了新文件。读路径（status）不取它：`os.replace`
    的读者要么看到旧全量、要么看到新全量，加锁只会让查询等在写者后面。
    """
    lock = lock_file()
    try:
        private.refuse_container_write(lock, what="任务锁")
        if create:      # `create=False`：目录不在就失败（补写不许把 purge 掉的数据目录建回来）
            lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # `create=False` 时锁文件已不在也不新建：purge --all 删掉 tasks.json.lock 之后，
        # 锁外那次 exists() 与这里之间被删完的窗口里不许把锁文件重新建回数据目录。
        f = private.open_append_private(lock, create=create)
    except OSError as exc:
        # A 矩阵：建锁目录 / 开锁文件此前裸穿（R2-A-002/003 的同类；ENOSPC / EACCES / EINTR
        # 都实测到）。任务注册表与锁都在数据目录里——不可用就是 HomeUnavailable。
        raise errors.HomeUnavailable(
            f"任务锁不可用：{lock}",
            hint=f"{exc}；请检查 AGENT_WECHAT_HOME 指向的位置是否可写、磁盘是否有空间"
        ) from exc
    with f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _sweep_stale_tmp() -> None:
    """清掉崩溃遗留的 `tasks.json.<pid>.tmp`（R2-A-001，P3）。

    tmp 名带 pid（F5 的并发要求）：进程被 SIGKILL 时 `private.atomic_write` 的 except 跑不到，
    于是那份**完整的合并快照**会一直躺在数据目录里。它不会被读路径当成注册表，但会无限堆积
    （每次崩溃留一份）。只清死 pid 的，判据见 `private.sweep_stale_tmp`。
    """
    private.sweep_stale_tmp(TASKS_FILE)


def _load_locked() -> bool:
    """把磁盘现状读进 `_tasks`（调用方必须已持 `_lock`）。返回磁盘这次**读成功了没有**
    （文件缺失算成功 = 空表；读不动 / 解不开 = False，视图只留本进程自己的记录）。

    **每次操作都重读**（F2，T7 复审）：旧实现载入一次就早退，长驻进程永远看不见别的
    进程后来写的记录（对它答「未知任务」）。读不动时**保留本进程自己的记录**（EA-014 的立场：
    一次半截读不能被当成「已载入（空表）」缓存住，进而把空表写盘）——旧实现在这里清空
    内存表（F4），`start` 刚返回的 id 下一次调用就成「未知任务」，runner 收尾还会 KeyError；
    别的进程的记录不留（终审 C：留着就是拿旧视图照答，对方退出后也还是 running）。
    """
    global _tasks
    _sweep_stale_tmp()
    disk = snapshot()
    if disk is not None:
        _tasks = disk
    else:
        # 读不出来：上次读到的别人的记录已经不可信（那个进程可能早退出了），不能照答；只留
        # 本进程自己登记的（pid 相符）——它们的真相就在本进程里
        _tasks = {tid: r for tid, r in _tasks.items() if r.get("pid") == os.getpid()}
    _apply_unsaved(_tasks)
    return disk is not None


def _apply_unsaved(recs: dict[str, dict]) -> None:
    """把本进程没能落盘的终态（见 `_run`）盖到 `recs` 上（调用方必须已持 `_lock`）。"""
    for tid, fields in _unsaved.items():
        if tid in recs:
            recs[tid] = {**recs[tid], **fields}


def _prune(recs: dict[str, dict], now: int) -> dict[str, dict]:
    """按保留策略修剪（见 `KEEP_FINISHED`）。running 原样留着；已结束的按结束时刻
    （老记录回落 updated_at / started_at）新→旧取前 `KEEP_FINISHED` 条，再去掉过期的。"""
    def ended(rec: dict) -> int:
        v = rec.get("finished_at") or rec.get("updated_at") or rec.get("started_at") or 0
        return v if isinstance(v, int) else 0

    done = sorted((tid for tid, r in recs.items() if r.get("status") != "running"),
                  key=lambda tid: ended(recs[tid]), reverse=True)
    drop = set(done[KEEP_FINISHED:])
    drop |= {tid for tid in done if now - ended(recs[tid]) > KEEP_FINISHED_SECONDS}
    return {tid: r for tid, r in recs.items() if tid not in drop}


def _quarantine_unreadable() -> None:
    """把读不出来的注册表改名留底（调用方必须已持 `_lock` + `_file_lock`），并收紧到 0600（不跟随
    符号链接）；已有的旧留底被覆盖（同为读不出来的注册表）。改名 / 收紧失败（权限 / 属主 / 磁盘）→
    `HomeUnavailable`：宁可这次登记失败，也不退回覆写。"""
    q = quarantine_file()
    try:
        os.replace(TASKS_FILE, q)
        os.chmod(q, 0o600, follow_symlinks=False)
    except FileNotFoundError:
        pass                            # 刚被别人删掉：下面照空表写
    except OSError as exc:
        raise errors.HomeUnavailable(
            f"任务注册表读不出来、也无法改名留底：{TASKS_FILE}",
            hint=f"{exc}；请检查 AGENT_WECHAT_HOME 指向的位置是否可写，或手工删除损坏的 tasks.json"
        ) from exc


def _persist_locked(changed: dict[str, dict], drop: frozenset[str] = frozenset()) -> None:
    """把**本操作改动的记录**合并进磁盘现状后原子落盘（EA-014 + F2；调用方必须已持 `_lock`）。

    合并而非整表覆写：别的进程在我们读盘之后写下的记录必须留着——整表覆写正是那次真实
    覆写事故的机制。直接 `write_text`（O_TRUNC 后逐块写）会让并发读者读到空/半截 JSON
    （V2 两进程探针实测 957 次坏读），故写临时文件再 `os.replace`。tmp 名带 pid（F5）：
    固定名会让两个进程共用同一个临时文件，一方的 `os.replace` 撞上另一方刚搬走它的
    ENOENT 窗口。读不动时先把坏文件**改名留底**（`quarantine_file`），再只带本进程自己登记的
    记录落盘：直接覆写会把别的进程的在飞记录抹掉（终审 C），销毁类的在飞闸门随即失明。
    `drop`：本操作要**删掉**的 id（`forget` 用；合并式写回本身只会加、不会删）。
    """
    private.ensure_home_dirs()          # 收口闸：HOME 指进容器时在这里拒绝（复审补）
    disk = snapshot()
    if disk is None:
        _quarantine_unreadable()
        merged = {tid: r for tid, r in _tasks.items() if r.get("pid") == os.getpid()}
    else:
        merged = disk
    merged.update(changed)
    _apply_unsaved(merged)
    for tid in drop:
        merged.pop(tid, None)
    merged = _prune(merged, int(time.time()))
    try:
        # 读者要么看到旧全量、要么看到新全量；失败不留 tmp 残骸（见 `private.atomic_write`）
        private.atomic_write(TASKS_FILE, json.dumps(merged, ensure_ascii=False, indent=1))
        for tid in [t for t in _unsaved if t in merged or t in drop]:
            del _unsaved[tid]           # 已经写回（或本次删掉）了
    except OSError as exc:
        # 不变量 4 / core 契约：落盘失败此前裸穿（R2-A-002/003）。既有注册表内容**原样
        # 留在盘上**（tmp+replace 的语义保证），这里只把它变成项目异常。
        raise errors.HomeUnavailable(
            f"任务注册表不可用：{TASKS_FILE}",
            hint=f"{exc}；请检查 AGENT_WECHAT_HOME 指向的位置是否可写、磁盘是否有空间"
        ) from exc


# 销毁类任务的 kind。它们与**一切**写入方互斥，而且是双向的：purge 入场时查 `running()`
# （有别的任务就拒绝），别的任务入场时查这里（有 purge 在跑就拒绝）。只做前一半的话，purge
# 通过检查、开始删除之后才登记的导出 / 同步照样把产物写回去（`purge --chat` 的墓碑只挡索引行，
# 挡不住 `media/<md5>/` 里的文件；`--all` 之后 `store.open()` 还会把索引库建回来）。
PURGE_KINDS = ("purge", "purge_chat")
# 会往 `messages` 里写的任务种类：`index_state` 据此判「这个账号的索引正在建」（building）。
# 新增写 `messages` 的任务种类要加进来（`tests/test_two_axis_review_fixes.py` 逼着每个新种类表态）。
BUILD_KINDS = frozenset({"export", "cli_export", "sync"})
# 同步任务（`claim`）没有 runner 替它报进度：隔这么久自己刷一次心跳，免得超过
# STALE_RUNNING_SECONDS 的长操作（全量 OCR/ASR、超大媒体导出）被别的进程当成陈旧记录收割掉，
# purge 的在飞闸门从此看不见它。
CLAIM_HEARTBEAT_SECONDS = 600.0


def registry_unreadable() -> errors.PurgeRefused:
    """销毁类操作遇到读不出来的注册表（或它的留底还在）时的拒绝（fail closed）。

    读不出来 = 看不见别的进程登记的在飞任务（导出 / 向量构建 / 同步）：当成「没有任务」放行，
    删完那些任务照样把数据写回来。所以销毁类拒绝，而不是沿用「保留内存视图、照常落盘」的容错
    （那是给非销毁类用的：坏文件不能让注册表整体不可用）。非销毁登记遇到坏文件会把它改名留底
    （`quarantine_file`）后继续——那一刻别的进程的记录已经看不见了，所以留底在时同样拒绝，
    直到人确认没有任务在跑、删掉留底。hint 给恢复步骤。"""
    bad = [p for p in (TASKS_FILE, quarantine_file()) if p.exists()]
    files = "、".join(str(p) for p in bad) or str(TASKS_FILE)
    return errors.PurgeRefused(
        f"任务注册表读不出来（损坏或权限不足，或曾损坏而留有未处理的留底）：{files}——"
        "看不见有没有导出 / 向量构建 / 同步在跑，拒绝销毁，未做任何删除",
        hint="先确认没有任务在跑（关掉 MCP server 与终端里的 agent-wechat 进程，"
             "`pgrep -fl agent-wechat` 应当没有输出）；确认后删掉这些文件（它们只是任务进度表，缺失按空表处理）："
             f"`rm {' '.join(str(p) for p in bad) or TASKS_FILE}`，权限问题则先修权限；然后重跑同一条命令")


def _refuse_during_purge_locked(kind: str) -> None:
    """有销毁在跑就拒绝新任务入场。**必须在 `_lock` + `_file_lock` 内、`_load_locked()` 之后调**：
    与 purge 的登记在同一把跨进程锁下排队，「purge 先登记」与「本任务先登记」两种顺序各有一方
    看得见对方。销毁类自己不受这条约束（两个 purge 之间由 purge 的 `running()` 检查互斥）。"""
    if kind in PURGE_KINDS:
        return
    for rec in _tasks.values():
        if rec.get("status") == "running" and rec.get("kind") in PURGE_KINDS:
            what = "purge --chat" if rec.get("kind") == "purge_chat" else "purge"
            raise errors.TaskBusy(
                f"正在销毁数据（{what}），本次操作没有开始",
                hint="等销毁结束后重试；它删的内容本来也不该被这次操作写回来")


def _start_thread(target: Callable[[], None]) -> None:
    try:
        threading.Thread(target=target, daemon=True).start()
    except (RuntimeError, OSError) as exc:
        raise errors.TaskBusy("无法启动任务线程", hint="检查系统资源，稍后重试") from exc


def start(kind: str, runner: Callable[[str], int | None], **fields: object) -> str:
    """登记任务并在后台线程执行 runner(task_id)。runner 的返回值写 rows 终值。

    **准入控制（EA-122）**：同 kind、且 `_IDENTITY_KEYS` 里区分目标的字段全部与调用方
    一致的任务仍在跑（running、pid 活着、未陈旧）→ **返回既有 id**，不再起第二个：定时
    同步落地后「手动 + 定时」并发触发是常态，两个 export 各自全量重跑会把失败面变成英文
    裸 `database is locked`。**不同目标绝不吸收**（F1）。判据、插入与落盘在**同一把锁内**
    完成（F7）：check-then-act 分两次取锁会让并发 start 各起一条。
    """
    # F1 的同族入口（review-T9 复验条件 3）：`TASKS_FILE` 的唯一写入入口也要过 HOME 那道闸。
    # 放在**拿锁之前**：失败发生在任何状态改动之前（`_persist_locked` 的 `except OSError`
    # 回滚接不住 `HomeUnavailable`，在锁内抛会留一条 runner 永不执行的幽灵记录）。
    # 注：这仍是**逐点补闸**——收口（把绝对路径判据搬进 HOME_DIR 的取值处 + 源码护栏防新增
    # 写入者）归 T15 的门禁批，清单与理由记在 ⑤。
    private.ensure_home_dirs()
    with _lock, _file_lock():
        _load_locked()
        _refuse_during_purge_locked(kind)
        for tid, rec in _tasks.items():
            if (rec.get("status") == "running" and rec.get("kind") == kind
                    and all(rec.get(k) == fields.get(k) for k in _IDENTITY_KEYS)
                    and private.pid_alive(rec.get("pid"))):
                return tid
        task_id = uuid.uuid4().hex[:12]
        now = int(time.time())
        rec = {"id": task_id, "kind": kind, "status": "running",
               "rows": 0, "started_at": now, "updated_at": now,   # updated_at = 心跳
               "error": None, "pid": os.getpid(), **fields}
        _tasks[task_id] = rec
        try:
            _persist_locked({task_id: rec})
        except (OSError, errors.AgentWeChatError):
            # F5：落盘失败不留一条 runner 永不执行的幽灵。`_persist_locked` 现在把裸 OSError
            # 收成了 `HomeUnavailable`（Task 6 的根因收口），只捕 OSError 会让回滚失效。
            _tasks.pop(task_id, None)
            raise
    try:
        _start_thread(lambda: _run(task_id, runner))
    except errors.TaskBusy as exc:
        # 等待同一任务的其它调用可能已经拿到 id，保留可查询的失败终态。
        _record_failure(task_id, exc)
        _announce_finished()
        raise
    return task_id


@contextlib.contextmanager
def claim(kind: str, **fields: object) -> Iterator[str]:
    """**同步执行**的写盘工作在整个写盘期间占一条 running 记录（不起线程、没有 runner）。

    产出本条记录的 id：互相排斥的两个同步任务（`purge --chat` 与 `chat index`）先各自登记、
    再看 `running()`——查的时候要把自己排除掉，于是「先登记的看得到后登记的、后登记的看得到
    先登记的」，两边不可能同时进入写盘段。

    给 CLI `media export` / `chat export` 与 MCP `export_chat_media` / `export_chat` 用：它们
    在调用方的线程里跑完，不经 `start`，`purge --chat` 的「在飞任务」闸门（`running()`）此前
    看不见它们——purge 删完 `media/<md5>/` 之后，导出照样把解密图片或含正文的 HTML 写回去。
    占着这条记录，闸门不改就能覆盖它们。

    记录与 `start` 同形（pid / started_at / updated_at），所以进程崩溃后由 `_harvest` 照常收割
    成 failed（随后 `purge --chat` 的 `forget` 会清掉指名该会话的那条）。kind 必须与 `start`
    用的不同：`start` 按 kind + 目标吸收在跑的任务，同 kind 会把后台导出吸收进一条没有 runner
    的记录。**退出时（含异常）删掉这条记录**，而不是写成 done：已结束记录只留
    `KEEP_FINISHED` 条，短时间大量同步导出会把真正长任务的结果挤出去。
    删除失败（注册表写不动）不掩盖导出本身的结果：盘上那条一时还是 running，终态（done /
    failed）记进 `_unsaved`，由下一次 `flush_unsaved` 补写——不能指望收割：常驻 MCP 进程的
    pid 一直活着，要等 24 小时心跳过期，期间挡住 `purge --chat`。
    """
    private.ensure_home_dirs()             # 同 `start`：失败发生在任何状态改动之前
    task_id = uuid.uuid4().hex[:12]
    now = int(time.time())
    rec = {"id": task_id, "kind": kind, "status": "running", "rows": 0,
           "started_at": now, "updated_at": now, "error": None, "pid": os.getpid(), **fields}
    with _lock, _file_lock():
        readable = _load_locked()
        if kind in PURGE_KINDS and (not readable or quarantine_file().exists()):
            # 销毁类 fail closed：不拿内存视图覆写坏文件（那会抹掉别的进程的在飞记录），也不登记
            raise registry_unreadable()
        _refuse_during_purge_locked(kind)
        _tasks[task_id] = rec
        try:
            _persist_locked({task_id: rec})
        except (OSError, errors.AgentWeChatError):
            _tasks.pop(task_id, None)
            raise
    stop = threading.Event()

    def _beat() -> None:
        while not stop.wait(CLAIM_HEARTBEAT_SECONDS):
            with contextlib.suppress(Exception):     # 心跳失败不影响正在做的事
                update(task_id)

    ok = False
    try:
        # 心跳线程启动失败也要走 finally 注销。销毁类不刷心跳，免得重建已删的目录。
        if kind not in PURGE_KINDS:
            _start_thread(_beat)
        yield task_id
        ok = True
    finally:
        stop.set()
        try:
            with _lock:
                _tasks.pop(task_id, None)
            # `purge --all` 删空了 HOME_DIR 后再退出 claim：不要因为释放记录把刚删的目录与
            # tasks.json / tasks.json.lock 重建回来。
            if private.HOME_DIR.exists() and TASKS_FILE.exists():
                with _lock, _file_lock():
                    if private.HOME_DIR.exists() and TASKS_FILE.exists():
                        _load_locked()
                        _tasks.pop(task_id, None)
                        _persist_locked({}, frozenset({task_id}))
        except (OSError, errors.AgentWeChatError):
            now = int(time.time())
            with _lock:
                _unsaved[task_id] = {"status": "done" if ok else "failed",
                                     "error": None if ok else "同步任务异常结束",
                                     "finished_at": now, "updated_at": now}


def _error_text(exc: BaseException) -> str:
    """失败文案：项目异常带上 hint（与 CLI 同一条修复路径），脱敏。

    `str(exc)` 拿不到 `AgentWeChatError.hint`——同一个模型不一致错误，CLI 用户经
    `errors.to_text` 看得到修复路径，MCP 用户看不到，就是这里丢的。非项目异常也过
    `errors.redact`：这条 error 是作为**成功结果**返回给 agent 的，不经过 `_guard`。

    长度上限由 `errors.redact` 自己的 300 字负责（此处曾有一道 `[:_MAX_ERROR]`
    切片，但它在 redact 之后执行、恒定不生效，已删除）。
    """
    text = errors.to_text(exc) if isinstance(exc, errors.AgentWeChatError) else str(exc)
    return errors.redact(text)


def _finish(task_id: str, *, status: str, rows: int | None = None,
            error: str | None = None) -> None:
    """把终态写回注册表（**重读后按记录合并**，F2）。

    id 在重读结果里不存在时**什么都不写**：那条记录属于另一个注册表文件（测试 teardown
    把 TASKS_FILE 还原成真实路径后，残留线程会落在这里——2026-10-14 01:33 的真实覆写
    就是这条路径），或已被别的进程清理。绝不用下标/`setdefault` 把它重新造出来：
    造出来的记录会被写进**别人的**文件（F4），下标取值还会让 KeyError 逃出
    `except Exception`（同一发现的另一半）。
    """
    with _lock, _file_lock():
        _load_locked()
        rec = _tasks.get(task_id)
        if rec is None:
            _pending.pop(task_id, None)
            return
        rec.update(_pending.get(task_id, {}))        # 先补上没写出去的进度字段，再盖终态
        rec.update(status=status, finished_at=int(time.time()), updated_at=int(time.time()))
        if rows is not None:             # 终值覆盖进度值
            rec["rows"] = rows
        if status == "done":
            rec["error"] = None
        elif error is not None:
            rec["error"] = error
        _persist_locked({task_id: rec})
        _pending.pop(task_id, None)


def _stash_unsaved(task_id: str, fields: dict) -> None:
    """终态没能落盘：记进 `_unsaved`，并把还没写出去的进度字段（`_pending`）并在它下面一起补写。"""
    with _lock:
        _unsaved[task_id] = {**_pending.pop(task_id, {}), **fields}


def _record_failure(task_id: str, exc: Exception) -> None:
    error = _error_text(exc)
    try:
        _finish(task_id, status="failed", error=error)
    except Exception:
        # 注册表暂时写不动时，下次加载仍应看到终态，避免复用死 id 或阻塞销毁。
        now = int(time.time())
        _stash_unsaved(task_id, {"status": "failed", "error": error,
                                 "finished_at": now, "updated_at": now})


def _run(task_id: str, runner: Callable[[str], int | None]) -> None:
    try:
        _run_and_record(task_id, runner)
    finally:
        _announce_finished()      # 终态已落盘（或记进 _unsaved，`status` 读得到），唤醒等它的人


def _run_and_record(task_id: str, runner: Callable[[str], int | None]) -> None:
    try:
        rows = runner(task_id)
    except Exception as exc:  # 任务失败不能崩掉 MCP 进程
        _record_failure(task_id, exc)
        return
    # runner 成功与「把成功记下来」分开：此前两者在同一个 try 里，`_finish(done)` 写盘失败会落进
    # 上面的 except，任务被记成 failed、rows 丢失。记账失败照 F-C 记进 `_unsaved`（终态仍是 done）。
    try:
        _finish(task_id, status="done", rows=rows)
    except Exception:
        now = int(time.time())
        fields: dict = {"status": "done", "error": None, "finished_at": now, "updated_at": now}
        if rows is not None:             # 同 `_finish`：None 保留进度值
            fields["rows"] = rows
        _stash_unsaved(task_id, fields)


def flush_unsaved() -> None:
    """本进程有没落盘的终态（`_unsaved`）时取 `_file_lock` 补写一次：否则终态只活在本进程内存，
    别的进程读盘仍是 running（pid 活着，`_harvest` 不收），一直卡到 24 小时兜底。读接口
    （`status` / `running`）调它。写不动照旧留在 `_unsaved`、不抛（读接口不能因此失败）；
    注册表文件不在（`purge --all` 刚删完）不写——`_persist_locked` 会把数据目录建回来。
    常驻 MCP 进程在每次工具调用入口也调它（`mcp_server._Server.call_tool`）：没人查任务状态时
    终态照样能尽快落盘。"""
    if not _unsaved or not TASKS_FILE.exists():
        return
    with contextlib.suppress(OSError, errors.AgentWeChatError):
        with _lock, _file_lock(create=False):
            # 锁外那次 exists() 与这里之间 purge --all 可能刚删完：进锁后再看一次
            if not TASKS_FILE.exists():
                return
            _load_locked()
            # 记录已不在注册表里（被修剪 / forget，或属于别的注册表文件）的终态无处可盖：清掉，
            # 免得此后每次读都整表重写一遍
            for tid in [t for t in _unsaved if t not in _tasks]:
                del _unsaved[tid]
            if _unsaved:
                _persist_locked({})


def update(task_id: str, **fields: object) -> None:
    """就地更新任务字段（供 runner 上报**进度**：rows = 本轮已处理行数，单调递增）。

    未知 id 静默忽略：runner 可能在任务被清理后仍在跑（或记录属于别的注册表文件）。

    **进度上报是尽力而为**（Phase 07）：注册表写不动（`HomeUnavailable`：ENOSPC / 锁文件打不开 /
    `os.replace` 失败）时丢掉这一次上报，不让它穿过 runner。此前一次瞬时失败就会中止正在跑的
    向量构建 / 导出——数据早已逐批提交，任务却被记成 failed，轮询方据此重建（向量重建 2.5–3 小时）；
    导出末尾的 `skipped` / `processed` 上报失败还会把已全部入库的导出记成失败。进度是绝对值，
    下一次上报会补上；终态不走这里（`_finish`，写不动由 `_unsaved` 兜底补写）。
    但**一次性字段**（`skipped` / `degraded` / `processed`）不会有第二次上报：写失败的字段并进按任务
    的待补字典 `_pending`，下一次成功的 `update` 或 `_finish` 一并写出（后到的值盖先到的）。
    """
    try:
        with _lock, _file_lock():
            _load_locked()
            rec = _tasks.get(task_id)
            if rec is None:
                _pending.pop(task_id, None)
                return
            if (rec.get("status") == "failed" and rec.get("error") == ORPHAN_ERROR
                    and rec.get("pid") == os.getpid()):
                # F-B（T7 复验）：兜底误伤（真·长任务/心跳过期后又续跑）时——**本进程还在报
                # 进度**就是「它没死」的直接证据，把它改回 running。
                rec.update(status="running", error=None)
            rec.update(_pending.get(task_id, {}))    # 之前写失败的字段先补上，本次的再盖上去
            rec.update(fields, updated_at=int(time.time()))
            _persist_locked({task_id: rec})
            _pending.pop(task_id, None)
    except errors.HomeUnavailable:
        # 终审 C：这次的字段并进待补（一次性的 skipped / degraded / processed 不会再报第二遍）
        with _lock:
            _pending[task_id] = {**_pending.get(task_id, {}), **fields}


def forget(match: Callable[[dict], bool]) -> int:
    """删掉 `match` 命中的**已结束**记录，返回删掉的条数（`purge --chat` 用：记录里的 `chat_id`
    也是该会话的副本）。running 永不删（同 `_prune`）。

    注册表不存在 → 0，一个字节都不写（不为此建锁文件）；**读不出来**也什么都不写、返回 0：
    这里不能照「以内存视图为准照常写」的惯例——那等于用一张空表覆写别的进程的记录。
    残留由调用方的核查去报。
    """
    global _tasks
    if not TASKS_FILE.exists():
        return 0
    with _lock, _file_lock():
        disk = snapshot()
        if disk is None:
            return 0
        drop = frozenset(tid for tid, r in disk.items()
                         if r.get("status") != "running" and match(r))
        if drop:
            _tasks = {tid: r for tid, r in disk.items() if tid not in drop}
            _persist_locked({}, drop)
        return len(drop)


def running(*, strict: bool = False) -> list[dict]:
    """所有 `status == "running"` 的任务。

    `strict=True`（销毁类的在飞闸门用）：注册表**读不出来**就抛 `PurgeRefused`（`registry_unreadable`），
    不拿内存视图充数；缺失文件仍是稳定的空表。默认 `False`：读不出来沿用内存视图（只读诊断、
    非销毁类写入者的既有行为）。

    **不要用 `status()` 判「有没有在飞的任务」**：那个函数是给展示用的，只回**最近 10 条**
    ——长任务被 10 条更新的任务挤出窗口后就查不到了，判据随之失明。`purge --chat` 的
    「在飞任务」闸门就是因此改成调本函数。
    """
    flush_unsaved()
    with _lock:
        if strict and (not _load_locked() or quarantine_file().exists()):
            raise registry_unreadable()
        if not strict:
            _load_locked()
        return [t for t in _tasks.values() if t.get("status") == "running"]


def status(task_id: str | None = None) -> dict | list:
    """查询任务；task_id 省略则列出最近 ≤10 条。未知 id 抛 TaskNotFound；注册表读不出来（且内存里
    没有要查的）抛 HomeUnavailable——不把故障答成「空 / 未知」。

    每次调用都**重读磁盘**（F2）：两个 MCP server 共享一个 HOME 时，「A 起的任务 B 要
    答得上来」是跨进程可靠性的最低要求。core 只抛项目异常，对外形状（MCP 的
    {"error": "未知任务 X"}、CLI 的 stderr + 退出码 1）由适配层翻译。
    """
    flush_unsaved()
    with _lock:
        readable = _load_locked()
        # Phase 07：注册表**读不出来**（损坏 / 权限 / I/O 错误）而内存里又没有要查的东西时，不能答
        # 「空列表 / 未知任务」——那是把真实故障报成「没有任务」，轮询方会据此重起一个别的进程里
        # 正在跑的任务。缺失文件仍是稳定的空表（`snapshot()` 的 {}）；本进程自己登记的记录照答
        # （`_load_locked` 读失败时只留这些）。**列表**答的是「所有进程的任务」，读不出来时只剩自己
        # 那几条就是把残缺的表当成完整的答——所以列表在读不出来时一律报故障（终审 C）。
        if not readable and (_tasks.get(task_id) is None if task_id else True):
            raise errors.HomeUnavailable(
                f"任务注册表读不出来：{TASKS_FILE}",
                hint="文件损坏或权限不足（`agent-wechat doctor` 也会报）；下一次登记任务会把它改名留底为 tasks.json.unreadable "
                     "并写新表；在此之前别据此判断任务不存在")
        if task_id:
            task = _tasks.get(task_id)
            if task is None:
                raise errors.TaskNotFound(f"未知任务 {task_id}")
            return task
        # EA-081：外部写入的记录可能缺 started_at——排序不许裸 KeyError 把整条列表打挂
        # （与「坏文件不能让注册表整体不可用」同一立场：其余记录仍要答得出来）。
        # 非 int（损坏 JSON 里的字符串 / null / bool）同样归一成 0：混合类型 sorted 会抛
        # TypeError，同样把整条列表打挂。
        def _started_key(t: dict) -> int:
            v = t.get("started_at")
            return v if isinstance(v, int) and not isinstance(v, bool) else 0

        return sorted(_tasks.values(), key=_started_key, reverse=True)[:10]
