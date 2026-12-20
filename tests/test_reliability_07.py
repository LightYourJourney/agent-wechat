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
