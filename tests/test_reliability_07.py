"""Phase 07：SQLite、任务与资源管理的可靠性回归。

每条用例都走 conftest 的临时数据目录与合成数据（`test_retention` 的夹具），不碰真实 ~/.agent-wechat。
"""
from __future__ import annotations

import pytest
from test_retention import CHAT, _export, _fresh_home, _seed, home  # noqa: F401

from agent_wechat import errors, purge, retention, store, tasks

# ---------- 人工数据导入与销毁的双向互斥（Phase 01-A 新增的 manual_import 登记） ----------


def test_import_refused_by_purge_with_task_busy_and_writes_nothing(home, tmp_path, monkeypatch):
    """销毁在跑时导入必须以 `TaskBusy` 拒绝（不是随便一个错误），且一行都不写进索引。"""
    _seed()
    backup = _export(tmp_path)
    _fresh_home(tmp_path, monkeypatch)
    for kind in tasks.PURGE_KINDS:
        with tasks.claim(kind), pytest.raises(errors.TaskBusy, match="正在销毁数据"):
            retention.import_manual(backup)
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM fact_claim").fetchone()[0] == 0
    # 销毁结束后同一份备份照常导入（拒绝不留残余状态）
    assert retention.import_manual(backup).tables["fact_claim"]["inserted"] == 4


def test_purge_refused_while_an_import_is_in_flight(home, tmp_path, monkeypatch):
    """反方向：导入写事务进行中，`purge`（整库 / 按会话两种）看得见 `manual_import` 在飞记录并拒绝，
    销毁与恢复不会交错；导入本身不受影响。"""
    _seed()
    backup = _export(tmp_path)
    _fresh_home(tmp_path, monkeypatch)
    seen: dict[str, object] = {}
    real = retention._restore

    def spy(con, t, rows, **kw):
        if "chat" not in seen:      # 只在第一张表恢复时探一次
            seen["kinds"] = sorted(r["kind"] for r in tasks.running())
            with pytest.raises(errors.PurgeRefused, match="manual_import"):
                purge.execute(purge.plan(frozenset(), all_=True))
            plan = purge.plan_chat([{"account": "a", "chat_id": CHAT}])
            with pytest.raises(errors.PurgeRefused, match="manual_import"):
                purge.execute_chat(plan)
            seen["chat"] = True
        return real(con, t, rows, **kw)

    monkeypatch.setattr(retention, "_restore", spy)
    rep = retention.import_manual(backup)
    assert seen["kinds"] == ["manual_import"]
    assert rep.tables["fact_claim"]["inserted"] == 4
    assert tasks.running() == [], "导入结束后在飞记录必须释放"


def test_import_failure_releases_the_in_flight_record(home, tmp_path, monkeypatch):
    """导入失败（整体回滚）后在飞记录同样释放：否则常驻进程里它会一直挡住销毁。"""
    _seed()
    backup = _export(tmp_path)
    _fresh_home(tmp_path, monkeypatch)

    def boom(con, t, rows, **kw):
        raise OSError("disk I/O error")

    monkeypatch.setattr(retention, "_restore", boom)
    with pytest.raises(errors.IndexUnavailable):
        retention.import_manual(backup)
    assert tasks.running() == []


# ---------- 进度上报写不进注册表，不许把已经做完 / 正在做的活记成失败 ----------

def _wait_done(tid, timeout=3.0):
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = tasks.status(tid)
        if st["status"] != "running":
            return st
        time.sleep(0.01)
    raise AssertionError(f"任务 {tid} 未在 {timeout}s 内结束")


def test_a_transient_registry_write_failure_in_progress_does_not_fail_the_task(
        tmp_path, monkeypatch):
    """复现（修前红）：向量构建 / 导出的 runner 在循环里调 `tasks.update(rows=…)` 报进度。
    注册表某一次写失败（ENOSPC / 锁文件打不开）此前会让 `HomeUnavailable` 穿过 runner，
    **已经提交的向量 / 行数据原样留在库里，任务却被记成 failed**——轮询方据此以为要重建
    （向量重建要 2.5–3 小时）。进度只是告知，上报失败丢掉这一次即可；终态仍由 `_finish` 记账。"""
    import os
    monkeypatch.setattr(tasks, "TASKS_FILE", tmp_path / "tasks.json")
    real_replace = os.replace
    state = {"fail": False}

    def flaky(src, dst):
        if state["fail"]:
            raise OSError(28, "No space left on device")
        return real_replace(src, dst)

    monkeypatch.setattr(tasks.os, "replace", flaky)
    reported = []

    def runner(tid):
        state["fail"] = True
        tasks.update(tid, rows=10)                 # 瞬时写失败：不许抛
        state["fail"] = False
        tasks.update(tid, rows=20)                 # 恢复后照常上报
        reported.append(True)
        state["fail"] = True
        tasks.update(tid, skipped=3)               # 收尾前的最后一次上报也失败
        state["fail"] = False
        return 25

    tid = tasks.start("vector", runner, account="a")
    st = _wait_done(tid)
    assert reported, "runner 被进度上报的失败打断了"
    assert st["status"] == "done" and st["error"] is None, st
    assert st["rows"] == 25                        # 终值覆盖进度


# ---------- 人工数据导入 / 导出的故障注入：不虚假成功、不留半截、可重试且幂等 ----------

def test_import_commit_failure_is_not_reported_as_success_and_retry_is_idempotent(
        home, tmp_path, monkeypatch):
    """退出提交失败（磁盘 I/O 错误）：导入必须以项目异常失败、索引里一行都不留、在飞记录释放；
    故障排除后同一份备份重试得到与首次完全一致的结果（inserted 计数不变）。"""
    import sqlite3

    _seed()
    backup = _export(tmp_path)
    _fresh_home(tmp_path, monkeypatch)
    with store.open():                      # 先建好新库（建库 / 迁移自己的提交不在注入范围内）
        pass
    state = {"fail": True}

    class FailingCommit(sqlite3.Connection):
        def commit(self):
            if state["fail"]:
                raise sqlite3.OperationalError("disk I/O error")
            return super().commit()

    real_connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect",
                        lambda *a, **kw: real_connect(*a, **{**kw, "factory": FailingCommit}))
    with pytest.raises(errors.IndexUnavailable):
        retention.import_manual(backup)
    state["fail"] = False
    assert tasks.running() == []
    with store.open() as con:
        for t in ("fact_claim", "fact_evidence", "derived_text", "derived_tombstone"):
            assert con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] == 0, t
    rep = retention.import_manual(backup)
    assert rep.tables["fact_claim"]["inserted"] == 4
    again = retention.import_manual(backup)
    assert again.tables["fact_claim"]["identical"] == 4 and "inserted" not in again.tables["fact_claim"]


def test_export_write_failure_leaves_no_file_and_no_tmp(home, tmp_path, monkeypatch):
    """备份写盘中途失败（写了一半 ENOSPC）：抛 `ManualBackupError`，目标路径与 tmp 都不留，
    重试成功——不留一个看似备份、实则残缺的文件。"""
    import errno

    from helpers import patch_atomic_failure

    _seed()
    dest = tmp_path / "backup.json"
    patch_atomic_failure(monkeypatch, lambda p: p.name.startswith("backup.json"),
                         exc=OSError(errno.ENOSPC, "No space left on device"), partial=True)
    with pytest.raises(errors.ManualBackupError):
        retention.export_manual(dest)
    assert not dest.exists() and not list(tmp_path.glob("backup.json*"))
    monkeypatch.undo()
    # monkeypatch.undo 也撤销了 conftest 的隔离 patch：重新来一遍夹具的路径指向
    h = tmp_path / "home"
    from agent_wechat import private
    monkeypatch.setattr(private, "HOME_DIR", h)
    monkeypatch.setattr(store, "DB_PATH", h / "index.db")
    monkeypatch.setattr(tasks, "TASKS_FILE", h / "tasks.json")
    assert retention.export_manual(dest).counts["fact_claim"] == 4


# ---------- 注册表读不出来 ≠ 没有任务 ----------

def test_unreadable_registry_is_an_error_not_an_empty_list_or_unknown_task(tmp_path, monkeypatch):
    """复现（修前红）：另一个进程登记的任务，本进程读 tasks.json 失败（损坏 / 权限）时，
    `status()` 答 `[]`、`status(id)` 答「未知任务」——真实故障被报成「没有这个任务」。
    内存里已有的记录（本进程自己登记的）照常回答；缺失文件仍是稳定的空表。"""
    import json
    import os

    path = tmp_path / "tasks.json"
    monkeypatch.setattr(tasks, "TASKS_FILE", path)
    assert tasks.status() == []                                   # 文件不存在 = 空表
    with pytest.raises(errors.TaskNotFound):
        tasks.status("nope00000000")                              # 读得出来、确实没有 = 未知任务
    mine = tasks.start("vector", lambda _t: 1, account="a")
    _wait_done(mine)
    other = {"id": "o" * 12, "kind": "export", "status": "running", "pid": os.getpid(),
             "started_at": 1, "updated_at": 1, "rows": 0, "error": None}
    path.write_text(json.dumps({other["id"]: other}))
    tasks._tasks.clear()                                          # 本进程内存里没有它
    os.chmod(path, 0)                                             # 别的进程写的、本进程读不了
    try:
        with pytest.raises(errors.HomeUnavailable, match="任务注册表读不出来"):
            tasks.status(other["id"])
        with pytest.raises(errors.HomeUnavailable):
            tasks.status()
    finally:
        os.chmod(path, 0o600)
    assert tasks.status(other["id"])["status"] != "done"          # 权限恢复后照常答


# ---------- 导出入口的读侧 sqlite 故障：只抛项目异常，不留半截状态，重跑收敛 ----------

@pytest.mark.parametrize("loader", ["load_export_watermarks", "load_export_anchors",
                                    "load_audit_cursors"])
def test_export_start_up_reads_raise_project_errors_not_raw_sqlite(home, monkeypatch, loader):
    """复现（修前红，语句级注入扫描发现）：`run_export` 起手读水位线 / 锚点 / 回看游标时遇到磁盘 I/O
    错误（库页损坏、WAL 恢复失败），裸 `sqlite3.OperationalError` 穿出 core——CLI 打 traceback，
    MCP 任务记「OperationalError: disk I/O error」。其余 185 个语句注入点都已收口成项目异常。"""
    import sqlite3

    from agent_wechat import export

    class R:
        audit_marks: dict = {}
        skipped_shards = [("message/message_9.db", errors.SourceUnreadable("桩"))]

        def iter_all(self, **kw):
            yield [], [], []

    def boom(*a, **kw):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(store, loader, boom)
    out = export.ExportResult()
    with pytest.raises(errors.IndexUnavailable):
        export.run_export("wxid_a", _reader_factory=lambda a: R(), audit_rows=100, out=out)
    assert [rel for rel, _ in out.skipped_shards] == ["message/message_9.db"], "失败时也要写进调用方那份结果"
    assert (out.rows, out.skipped) == (0, 0)
    monkeypatch.undo()
    # monkeypatch.undo 把 conftest 的隔离 patch 也撤了——重新指回临时目录后，同一份导出重跑成功
    from agent_wechat import private
    h = home
    monkeypatch.setattr(private, "HOME_DIR", h)
    monkeypatch.setattr(store, "DB_PATH", h / "index.db")
    monkeypatch.setattr(tasks, "TASKS_FILE", h / "tasks.json")
    assert export.run_export("wxid_a", _reader_factory=lambda a: R(), audit_rows=100).rows == 0


def test_custom_id_mask_fails_closed_when_roster_unreadable(monkeypatch):
    """名册读不出来时不能静默只遮本账号自己的号——别人的自定义微信号会原样进片段（隐私偏放行）。
    遮盖依据读不到就响亮失败，让检索整体报「索引不可用」。"""
    import contextlib
    import sqlite3

    import pytest

    from agent_wechat import errors, retrieval, store

    @contextlib.contextmanager
    def broken():
        raise sqlite3.OperationalError("disk I/O error")
        yield  # pragma: no cover

    monkeypatch.setattr(store, "open_readonly", broken)
    with pytest.raises(errors.IndexUnavailable):
        retrieval.custom_id_pattern("wxid_testacct01_ab12")
