"""`tasks.claim` 退出时删记录失败（注册表一时写不动）：记录不能留成 running——常驻 MCP 进程的
pid 一直活着，`_harvest` 要等 24 小时心跳过期才收割，期间挡住 `purge --chat`。终态记进
`_unsaved`，由下一次 `flush_unsaved` 补写。"""
import contextlib

import pytest

from agent_wechat import errors, tasks


@pytest.fixture(autouse=True)
def _fresh_unsaved(monkeypatch):
    monkeypatch.setattr(tasks, "_unsaved", {})


def _break_release(monkeypatch, tid):
    real = tasks._persist_locked

    def broken(changed, drop=frozenset()):
        if tid in drop:
            raise errors.HomeUnavailable("任务注册表不可用（测试注入）")
        return real(changed, drop)
    monkeypatch.setattr(tasks, "_persist_locked", broken)
    return real


@pytest.mark.parametrize("fail_body", [False, True])
def test_release_failure_is_flushed_as_ended_not_left_running(monkeypatch, fail_body):
    real = None
    with pytest.raises(RuntimeError) if fail_body else contextlib.nullcontext():
        with tasks.claim("cli_export", account="acct") as tid:
            real = _break_release(monkeypatch, tid)
            if fail_body:
                raise RuntimeError("导出失败（测试注入）")
    assert tasks.snapshot()[tid]["status"] == "running"       # 盘上一时还在
    monkeypatch.setattr(tasks, "_persist_locked", real)        # 注册表恢复可写
    tasks.flush_unsaved()
    rec = tasks.snapshot()[tid]
    assert rec["status"] == ("failed" if fail_body else "done")
    assert tid not in {t["id"] for t in tasks.running()}       # purge 的在飞闸门不再被它挡住
    assert tasks._unsaved == {}

