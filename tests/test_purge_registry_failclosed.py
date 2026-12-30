"""Phase 07 遗留：任务注册表读不出来时，销毁类操作 fail closed。

复现（修前）：另一个进程（导出 / 向量构建 / 同步）登记了 running 记录，随后 tasks.json 被写坏。
`purge` 的在飞闸门读不出注册表，`except Exception: running = []` 当成「没有任务」；`tasks.claim("purge")`
还会拿内存视图把坏文件整个覆写——那条 running 记录就此不可见，purge 照删，被删的内容随后被导出写回。

修后：销毁类（`purge` / `purge_chat`）读不出注册表就拒绝，不覆写坏文件，hint 给恢复步骤；
非销毁类写入者与只读查询的行为不变。全部 tmp 目录 + 合成数据。
"""
from __future__ import annotations

import json
import os
import pathlib
import time

import pytest

from agent_wechat import cli, errors, purge, store, sync, tasks

from test_cli import ACCT, _isolate
from test_purge_dir_gates import _seed_no_index

CORRUPT = b"{ not json -- somebody truncated the registry"


@pytest.fixture
def home(tmp_path, monkeypatch):
    # 注册表的内存视图是模块级状态：清空它，才是「一个刚启动的 purge 进程」——长驻进程里残留的
    # 视图会让读不出来时碰巧还看得见旧记录，掩盖真正的失明。
    monkeypatch.setattr(tasks, "_tasks", {})
    monkeypatch.setattr(tasks, "_unsaved", {})
    return _isolate(tmp_path, monkeypatch)


def _other_process_running(home: pathlib.Path) -> None:
    """注册表里有一条别的进程登记的、仍在跑的导出（pid 活着、心跳新鲜）。"""
    now = int(time.time())
    (home / "tasks.json").write_text(json.dumps({"other1": {
        "id": "other1", "kind": "export", "status": "running", "account": "a", "rows": 0,
        "error": None, "pid": os.getpid(), "started_at": now, "updated_at": now}}))


def _corrupt(home: pathlib.Path) -> None:
    (home / "tasks.json").write_bytes(CORRUPT)


def _seed_parts() -> None:
    with store.open() as con:
        con.execute("INSERT INTO msg_parts(msg_key, appmsg_type, raw_xml) VALUES ('k1', 5, x'00')")
        con.commit()


def _parts_rows() -> int:
    with store.open() as con:
        return con.execute("SELECT count(*) FROM msg_parts").fetchone()[0]


def test_baseline_a_readable_registry_with_a_running_task_refuses(home, capsys):
    """对照：注册表读得出来时，在飞闸门本来就挡得住（没有回归这一半）。"""
    _seed_parts()
    _other_process_running(home)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--parts", "--yes"])
    assert ei.value.code == 1 and "有长任务正在运行（export）" in capsys.readouterr().err
    assert _parts_rows() == 1


def test_purge_refuses_when_the_registry_is_unreadable_and_leaves_it_alone(home, capsys):
    """修前：claim 拿内存视图覆写坏文件、闸门看到空表，purge 照删（退 0、msg_parts 清空）。"""
    _seed_parts()
    _other_process_running(home)
    _corrupt(home)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--parts", "--yes"])
    err = capsys.readouterr().err
    assert ei.value.code == 1
    assert "任务注册表读不出来" in err and "tasks.json" in err
    assert "确认" in err and "rm " in err                       # 恢复步骤：确认没任务在跑 → 删坏文件
    assert (home / "tasks.json").read_bytes() == CORRUPT, "拒绝时不许覆写坏文件"
    assert _parts_rows() == 1, "拒绝时一行都不删"


def test_purge_all_and_index_also_refuse_on_an_unreadable_registry(home, capsys):
    _seed_parts()
    for flag in ("--index", "--all"):
        _corrupt(home)
        with pytest.raises(SystemExit) as ei:
            cli.main(["purge", flag, "--yes"])
        assert ei.value.code == 1, flag
        assert "任务注册表读不出来" in capsys.readouterr().err
        assert store.DB_PATH.exists() and (home / "tasks.json").read_bytes() == CORRUPT


def test_purge_chat_without_index_refuses_on_an_unreadable_registry(tmp_path, monkeypatch, capsys):
    """原 `test_purge_chat_without_index_replaces_an_unreadable_registry` 钉的是旧设计（claim 把坏注册表
    换成新表、退 0）；那正是失明的机制，改为拒绝。无索引路径同样经 claim + 在飞闸门。"""
    home, _ = _seed_no_index(tmp_path, monkeypatch)
    _corrupt(home)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--yes"])
    assert ei.value.code == 1 and "任务注册表读不出来" in capsys.readouterr().err
    assert (home / "tasks.json").read_bytes() == CORRUPT


def test_destructive_claims_and_gates_refuse_directly(home):
    _corrupt(home)
    for kind in tasks.PURGE_KINDS:
        with pytest.raises(errors.PurgeRefused, match="任务注册表读不出来"), tasks.claim(kind):
            pytest.fail("不该登记进去")
    with pytest.raises(errors.PurgeRefused, match="任务注册表读不出来"):
        purge._refuse_if_running("whatever")
    with pytest.raises(errors.PurgeRefused):
        tasks.running(strict=True)
    assert (home / "tasks.json").read_bytes() == CORRUPT


def test_unreadable_by_permission_is_the_same_refusal(home):
    _other_process_running(home)
    (home / "tasks.json").chmod(0)
    try:
        with pytest.raises(errors.PurgeRefused, match="任务注册表读不出来"):
            tasks.running(strict=True)
    finally:
        (home / "tasks.json").chmod(0o600)


@pytest.mark.parametrize("target", ["tasks.json", "gone"], ids=["locked", "dangling"])
def test_a_quarantine_that_is_a_dead_link_still_refuses(home, tmp_path, capsys, target):
    """注册表本来是条链接时，改名留底改的是链接。它指向的地方进不去、甚至已经不在，留底也还在：照样拒绝，
    并说清删哪个文件。"""
    if os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制")
    _seed_parts()
    disk = tmp_path / "disk"
    disk.mkdir()
    (disk / "tasks.json").write_bytes(CORRUPT)
    kept = home / "tasks.json.unreadable"
    kept.symlink_to(disk / target)
    disk.chmod(0o000)
    try:
        with pytest.raises(SystemExit) as ei:
            cli.main(["purge", "--parts", "--yes"])
        err = capsys.readouterr().err
        assert ei.value.code == 1 and "任务注册表读不出来" in err and f"rm {kept}" in err, err
        assert _parts_rows() == 1
        assert any("改名留底" in p for p in sync.diagnose()["problems"]), "doctor 与闸门同一个判据"
    finally:
        disk.chmod(0o700)
    kept.unlink()                                                    # 正对照：确认过、删掉留底就放行
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--parts", "--yes"])
    assert ei.value.code == 0 and _parts_rows() == 0


def test_missing_registry_is_an_empty_one_not_a_refusal(home):
    """没有 tasks.json = 还没登记过任何任务：照常放行（全新机器上的第一次 purge）。"""
    assert not (home / "tasks.json").exists()
    assert tasks.running(strict=True) == []
    with tasks.claim("purge") as own:
        assert tasks.running(strict=True)[0]["id"] == own


def test_non_destructive_behaviour_on_a_corrupt_registry(home):
    """只读 / 写盘类不 fail closed：`running()` 照旧不抛，`status()` 照旧报故障，非销毁登记照旧成功。

    终审 C 改了一处契约：旧版 claim 直接把坏文件「修好」（覆写成只含自己的新表），那一刻别的进程的在飞
    记录就永久抹掉了，随后销毁类的闸门放行。现在非销毁登记先把坏文件**改名留底**为
    `tasks.json.unreadable` 再写新表——登记仍成功（Phase 07 D1：进度写失败不把已提交任务记失败），
    但留底在时 `running(strict=True)` 与销毁类 claim 继续拒绝，直到人确认没有任务在跑后删掉留底。"""
    _corrupt(home)
    assert tasks.running() == []
    with pytest.raises(errors.HomeUnavailable):
        tasks.status()
    with tasks.claim("sync", account="a") as tid:
        assert tid in json.loads((home / "tasks.json").read_text())      # 新表可用
    assert (home / "tasks.json.unreadable").read_bytes() == CORRUPT      # 坏文件原样留底，不是被抹掉
    assert tasks.status() == []
    with pytest.raises(errors.PurgeRefused, match="tasks.json.unreadable"):
        tasks.running(strict=True)
    with pytest.raises(errors.PurgeRefused), tasks.claim("purge"):
        pytest.fail("留底在时销毁类不许登记")
    (home / "tasks.json.unreadable").unlink()                            # 人确认后删掉留底
    assert tasks.running(strict=True) == []
