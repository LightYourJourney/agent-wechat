"""终审 C（任务注册表韧性与小项）的回归测试。全部 tmp 目录 + 合成数据，不碰真实数据。

1. 坏注册表被非销毁登记「修好」后抹掉别的进程的在飞任务，purge fail-closed 随即放行；
2. 常驻进程里注册表读不出来时，status / running 用上次读到的旧视图照答；
3. `tasks.update` 吞掉写失败后一次性字段（skipped / degraded / processed）丢失；
4. `ChatContext(account, fresh=True)` 显式给账号时也清账号缓存；
5. 旧布局识别正则不限 32 位。
"""
from __future__ import annotations

import json
import os
import pathlib
import time

import pytest

from agent_wechat import artifacts, errors, tasks

from test_cli import _isolate

CORRUPT = b"{ not json -- somebody truncated the registry"
OTHER_PID = os.getppid()          # 另一个确实活着的进程（pytest 的父进程），不是本进程


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(tasks, "_tasks", {})
    monkeypatch.setattr(tasks, "_unsaved", {})
    monkeypatch.setattr(tasks, "_pending", {}, raising=False)
    return _isolate(tmp_path, monkeypatch)


def _other_process_task(home: pathlib.Path, tid: str = "other1") -> str:
    now = int(time.time())
    (home / "tasks.json").write_text(json.dumps({tid: {
        "id": tid, "kind": "cli_export", "status": "running", "account": "a", "rows": 0,
        "error": None, "pid": OTHER_PID, "started_at": now, "updated_at": now}}))
    return tid


def _quarantine(home: pathlib.Path) -> pathlib.Path:
    return home / "tasks.json.unreadable"


def _get(tid: str) -> dict:
    st = tasks.status(tid)
    assert isinstance(st, dict)
    return st


def _wait_done(tid, timeout=3.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = _get(tid)
        if st["status"] != "running":
            return st
        time.sleep(0.01)
    raise AssertionError(f"任务 {tid} 未在 {timeout}s 内结束")


# ---------- 1. 非销毁登记不许把坏注册表「修好」成看不见别人的任务 ----------

def test_non_destructive_claim_keeps_purge_fail_closed_after_a_corrupt_registry(home):
    """复现（修前红）：进程 B 登记在飞任务后 tasks.json 被截断；新进程 `running(strict=True)` 正确拒绝，
    但随后一次非销毁登记（claim chat_index）把坏文件覆写成 {}，`purge_chat` 的 claim 就放行了——
    B 的记录再也找不回来，B 仍存活。修后：坏文件改名留底为 `tasks.json.unreadable`，留底在时销毁类继续拒绝。"""
    other = _other_process_task(home)
    (home / "tasks.json").write_bytes(CORRUPT)
    tasks._tasks.clear()                                  # = 新进程
    with pytest.raises(errors.PurgeRefused):
        tasks.running(strict=True)

    with tasks.claim("chat_index", account="a") as mine:   # 非销毁登记仍要成功
        assert _get(mine)["status"] == "running"

    assert _quarantine(home).read_bytes() == CORRUPT, "坏文件原样留底，不丢"
    assert oct(_quarantine(home).stat().st_mode & 0o777) == "0o600"
    with pytest.raises(errors.PurgeRefused) as ei:
        tasks.running(strict=True)
    assert "tasks.json.unreadable" in str(ei.value.hint) and "确认" in str(ei.value.hint)
    with pytest.raises(errors.PurgeRefused), tasks.claim("purge_chat"):
        pytest.fail("留底在时销毁类不许登记")
    assert other not in json.loads((home / "tasks.json").read_text()), \
        "留底里才有别人的记录；新注册表不假装知道它"
    from agent_wechat import sync
    assert any("留底" in p for p in sync.diagnose()["problems"]), "doctor 要把留底报出来"

    _quarantine(home).unlink()                            # 人确认没有任务在跑、删掉留底
    assert tasks.running(strict=True) == []
    with tasks.claim("purge_chat"):
        pass


def test_quarantine_failure_is_a_project_error_not_a_silent_overwrite(home, monkeypatch):
    """改名留底失败（磁盘 / 权限）：抛 HomeUnavailable，坏文件原样留着，不退回覆写。"""
    (home / "tasks.json").write_bytes(CORRUPT)
    tasks._tasks.clear()
    real_replace = os.replace

    def deny(src, dst):
        if str(dst).endswith(".unreadable"):
            raise OSError(13, "Permission denied")
        return real_replace(src, dst)

    monkeypatch.setattr(tasks.os, "replace", deny)
    with pytest.raises(errors.HomeUnavailable):
        tasks.start("export", lambda _t: 1, account="a")
    assert (home / "tasks.json").read_bytes() == CORRUPT


def test_own_records_survive_the_quarantine_rewrite(home):
    """本进程自己登记的记录（pid == 本进程）重写时带上：不能因为留底就把自家任务丢了。"""
    with tasks.claim("sync", account="a") as mine:
        (home / "tasks.json").write_bytes(CORRUPT)
        with tasks.claim("chat_index", account="a") as second:
            disk = json.loads((home / "tasks.json").read_text())
            assert {mine, second} <= set(disk)
    assert _quarantine(home).exists()


# ---------- 2. 读不出来时不照答别人的旧视图 ----------

def test_unreadable_registry_does_not_answer_from_a_stale_view_of_other_processes(home):
    """复现（修前红）：本进程先读到别人的 running 任务，别人退出后盘上变 {}、文件又被写坏——
    status / running 仍拿上次读到的旧视图答「B running」。修后只照答本进程自己（pid 相符）的记录。"""
    other = _other_process_task(home)
    assert _get(other)["status"] == "running"     # 先读到别人的任务（进了内存视图）
    (home / "tasks.json").write_text("{}")                # B 退出、记录没了
    with tasks.claim("sync", account="a") as mine:
        (home / "tasks.json").write_bytes(CORRUPT)        # 然后文件坏掉
        with pytest.raises(errors.HomeUnavailable):
            tasks.status(other)                           # 不是旧的 running，也不是「未知任务」
        with pytest.raises(errors.HomeUnavailable):
            tasks.status()                                # 列表同样是读不出来
        assert _get(mine)["status"] == "running"  # 自己的记录照答
        assert [t["id"] for t in tasks.running()] == [mine]
        with pytest.raises(errors.PurgeRefused):
            tasks.running(strict=True)


# ---------- 3. update 写失败不丢一次性字段 ----------

def _flaky_replace(monkeypatch):
    real = os.replace
    state = {"fail": False}

    def flaky(src, dst):
        if state["fail"]:
            raise OSError(28, "No space left on device")
        return real(src, dst)

    monkeypatch.setattr(tasks.os, "replace", flaky)
    return state


def test_a_failed_progress_write_does_not_lose_one_shot_fields(home, monkeypatch):
    """复现（修前红）：update(skipped=7, degraded=[…]) 恰好写失败，之后只剩 rows 的上报——
    skipped / degraded 永远丢了，任务以干净的 done 收尾。修后并进待补字典，下一次成功的 update 一并写出。"""
    state = _flaky_replace(monkeypatch)

    def runner(tid):
        tasks.update(tid, rows=10)
        state["fail"] = True
        tasks.update(tid, skipped=7, degraded=["ocr"])
        state["fail"] = False
        tasks.update(tid, rows=20)                         # 只报进度，不再提 skipped
        return 20

    st = _wait_done(tasks.start("export", runner, account="a"))
    assert st["status"] == "done" and st["rows"] == 20
    assert st["skipped"] == 7 and st["degraded"] == ["ocr"], st


def test_pending_fields_are_written_at_finish_and_never_clobber_newer_values(home, monkeypatch):
    """之后没有任何成功的 update：由 `_finish` 一并写出。待补里的 rows 是更早的进度，
    不许盖掉后来成功写入的值或终值。"""
    state = _flaky_replace(monkeypatch)

    def runner(tid):
        state["fail"] = True
        tasks.update(tid, rows=10, processed=4)
        state["fail"] = False
        return 33

    st = _wait_done(tasks.start("export", runner, account="a"))
    assert st["processed"] == 4 and st["rows"] == 33, st

    def runner2(tid):
        state["fail"] = True
        tasks.update(tid, rows=10)
        state["fail"] = False
        tasks.update(tid, rows=20)
        return None

    st2 = _wait_done(tasks.start("vector", runner2, account="b"))
    assert st2["rows"] == 20, st2


# ---------- 4. 显式账号不清账号缓存 ----------

def test_fresh_chat_context_only_invalidates_when_account_is_not_given(monkeypatch):
    from agent_wechat import account as acc_mod
    from agent_wechat.usecases import _core

    calls = []
    monkeypatch.setattr(acc_mod, "invalidate", lambda: calls.append(1))
    monkeypatch.setattr(acc_mod, "resolve_account", lambda a: a or "wxid_cur")

    assert _core.ChatContext("wxid_x", fresh=True).account == "wxid_x"
    assert calls == [], "显式账号不探测当前账号，也不该清掉别人在用的缓存"
    assert _core.ChatContext(None, fresh=True).account == "wxid_cur"
    assert calls == [1], "没给账号才要现探"
    _core.ChatContext(None)
    assert calls == [1]


# ---------- 5. 旧布局识别只认 32 位 hex ----------

def test_legacy_layout_detection_requires_a_32_hex_md5(tmp_path):
    real = "0123456789abcdef0123456789abcdef"
    for name in ("2024", "cafe", "photos", real[:31], real + "0"):
        (tmp_path / name).mkdir()
    (tmp_path / "deadbeef").write_text("a file, not a dir")
    assert [p.name for p in artifacts.legacy_chat_dirs(tmp_path)] == []
    assert artifacts.legacy_notice(tmp_path, None) is None

    (tmp_path / real).mkdir()
    assert [p.name for p in artifacts.legacy_chat_dirs(tmp_path)] == [real]
    notice = artifacts.legacy_notice(tmp_path, None)
    assert notice and real in notice
    assert "2024" not in notice and "cafe" not in notice and "photos" not in notice
