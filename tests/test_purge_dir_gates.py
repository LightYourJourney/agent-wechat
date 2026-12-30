"""第八轮审查：purge 的目录身份 / 符号链接 / 系统目录闸门、任务终态记账、翻页提示缓存、
sync 的 vector_busy。

**本文件每条用例都把数据目录指到 tmp_path**（conftest 的隔离闸 + `_redirect` / `_isolate`），
绝不碰真实 ~/.agent-wechat 或用户主目录；指向 `/private` 的那几条只跑 `plan()`（纯只读）。
"""
from __future__ import annotations

import fcntl
import json
import os
import pathlib
import time

import pytest

from agent_wechat import (cli, destroy, errors, exclusions, messages, private, purge, shard_hints,
                          store, sync, tasks, usecases)

from helpers import acct_root, mk_row
from test_cli import ACCT, _contact_tree, _isolate
from test_purge_registry import _redirect


def _wait(pred, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while not pred() and time.time() < deadline:
        time.sleep(0.02)


# ---------- F3. `--all` 删除期间数据目录被换成符号链接：不许清空链接目标 ----------

def test_purge_all_does_not_follow_a_home_swapped_for_a_symlink(tmp_path, monkeypatch):
    """安全检查之后、删除之前（中间有 lsof，窗口可达 15 s）数据目录被换成指向别处的链接。
    修前 `home.iterdir()` 跟随链接，把链接目标里的东西逐条删光。"""
    home = _redirect(tmp_path / "home", monkeypatch)
    home.mkdir()
    (home / "index.db").write_bytes(b"x")
    victim = tmp_path / "victim"
    (victim / "sub").mkdir(parents=True)
    (victim / "keep.txt").write_text("precious")
    (victim / "sub" / "deep.txt").write_text("precious")
    swapped = []

    def swap_during_lsof(path):
        if not swapped:
            swapped.append(True)
            home.rename(tmp_path / "home.moved")
            home.symlink_to(victim)
        return []

    monkeypatch.setattr(purge, "_holders", swap_during_lsof)

    rep = purge.execute(purge.plan(frozenset(), all_=True))

    assert swapped
    assert (victim / "keep.txt").read_text() == "precious"
    assert (victim / "sub" / "deep.txt").read_text() == "precious"
    assert any(p == home for p, _ in rep.failed), rep.failed
    assert not rep.home_removed


def test_remove_home_tree_still_deletes_everything_with_registry_last(tmp_path, monkeypatch):
    """改成按目录 fd 删之后，常规形态照旧：目录、文件、树内链接都删掉，注册表最后删。"""
    home = _redirect(tmp_path / "home", monkeypatch)
    (home / "media" / "x").mkdir(parents=True)
    (home / "media" / "x" / "a.jpg").write_bytes(b"x")
    (home / "index.db").write_bytes(b"x")
    (home / "inner_link").symlink_to(home / "media")
    tasks.TASKS_FILE.write_text("{}")
    tasks.lock_file().write_text("")
    order: list[str] = []
    real_unlink = os.unlink

    def spy(path, *a, **kw):
        order.append(os.path.basename(str(path)))
        return real_unlink(path, *a, **kw)

    monkeypatch.setattr(os, "unlink", spy)
    failed: list = []
    destroy.remove_tree(home, failed, last=[tasks.TASKS_FILE.name, tasks.lock_file().name])

    assert not failed, failed
    assert not os.path.lexists(home)
    assert order[-2:] == [tasks.TASKS_FILE.name, tasks.lock_file().name], order


# ---------- F4. 数据目录里的符号链接不让它变成「主目录的祖先」 ----------

def test_a_link_in_the_data_dir_does_not_make_it_a_home_ancestor(tmp_path, monkeypatch):
    me = tmp_path / "Users" / "me"
    me.mkdir(parents=True)
    monkeypatch.setattr(purge, "_user_homes", lambda: (me.resolve(),))
    data = tmp_path / "data"
    data.mkdir()
    (data / "me").symlink_to(me)            # `<home>/me -> ~`：拼出来的 `<home>/me` 就是主目录
    (data / "Users").symlink_to(tmp_path / "Users")   # 中间一级是链接的形态
    purge._check_home_is_sane(data)          # 修前：误拒「主目录的祖先」


def test_a_real_ancestor_is_still_refused(tmp_path, monkeypatch):
    me = tmp_path / "Users" / "me"
    me.mkdir(parents=True)
    monkeypatch.setattr(purge, "_user_homes", lambda: (me.resolve(),))
    with pytest.raises(errors.PurgeRefused, match="祖先"):
        purge._check_home_is_sane(tmp_path / "Users")


# ---------- D5. 具名产物的待删路径本身是系统目录 / 主目录 ----------

@pytest.mark.parametrize("raw", ["/private", "/System/Volumes/Data/private"])
def test_tmp_scope_under_a_system_parent_is_refused(raw, monkeypatch):
    """`AGENT_WECHAT_HOME=/private` 时 `--tmp` 的目标就是系统 /private/tmp。只跑 plan（只读）。"""
    if not (pathlib.Path(raw) / "tmp").is_dir():
        pytest.skip("本机没有这种拼写")
    monkeypatch.setattr(private, "HOME_DIR", pathlib.Path(raw))
    monkeypatch.setattr(destroy, "tree_size", lambda p: 0)    # 修前别去量整个系统 tmp
    with pytest.raises(errors.PurgeRefused, match="系统或共享目录"):
        purge.plan(frozenset({"tmp"}))


def test_a_scope_target_that_is_the_user_home_is_refused(tmp_path, monkeypatch):
    """待删路径（经父目录解析）恰是用户主目录：同一道闸门。用一个 HOME_DIR 之外的落点
    （index 族跟随 store.DB_PATH）。"""
    home = _redirect(tmp_path / "home", monkeypatch)
    home.mkdir()
    me = tmp_path / "me"
    me.mkdir()
    monkeypatch.setattr(store, "DB_PATH", me)
    monkeypatch.setattr(purge, "_user_homes", lambda: (me.resolve(),))
    with pytest.raises(errors.PurgeRefused, match="用户主目录"):
        purge.plan(frozenset({"index"}))


def test_ordinary_named_scopes_still_plan(tmp_path, monkeypatch):
    home = _redirect(tmp_path / "home", monkeypatch)
    (home / "tmp").mkdir(parents=True)
    plan = purge.plan(frozenset({"tmp", "media", "keys", "index", "moments"}))
    assert plan.items


# ---------- D6. 无索引的 purge --chat --yes：清痕迹后核查，有残留退 1 ----------

def _seed_no_index(tmp_path, monkeypatch) -> tuple[pathlib.Path, str]:
    home = _isolate(tmp_path, monkeypatch)
    md5 = messages.chat_md5("victim")
    with store.open() as con:
        exclusions.add(con, [(f"a|{md5}|message_0.db|1", "a", md5)])
    (home / "index.db").unlink()                   # 模拟 purge --index
    _contact_tree(tmp_path, monkeypatch)
    return home, md5


def test_purge_chat_without_index_refuses_while_a_task_is_running(
        tmp_path, monkeypatch, capsys):
    """第九轮：无索引时也走在飞任务闸门——导出正在跑就拒绝（它可能在清完之后把记录写回来）。"""
    _seed_no_index(tmp_path, monkeypatch)
    now = int(time.time())
    tasks.TASKS_FILE.write_text(json.dumps({
        "t1": {"id": "t1", "kind": "chat_export", "status": "running", "chat_id": "victim",
               "pid": os.getpid(), "started_at": now, "updated_at": now}}))

    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--yes"])

    assert ei.value.code == 1
    assert "有长任务正在运行（chat_export）" in capsys.readouterr().err
    assert "victim" in tasks.TASKS_FILE.read_text(), "被拒时一条记录都不动"


def test_purge_chat_without_index_and_clean_traces_still_exits_0(tmp_path, monkeypatch):
    _, md5 = _seed_no_index(tmp_path, monkeypatch)
    shard_hints.path().write_text(json.dumps({"version": 1, "entries": [
        ["/x/message_0.db", md5, "d", 1]]}))
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--yes"])
    assert ei.value.code == 0


def test_purge_chat_without_index_does_not_vouch_for_an_unplugged_disk(tmp_path, monkeypatch, capsys):
    """导出物放在外置盘上、盘没插：判不出还在不在，不许退 0，痕迹也先留着。"""
    home, md5 = _seed_no_index(tmp_path, monkeypatch)
    disk = tmp_path / "disk"
    (home / "media").symlink_to(disk, target_is_directory=True)
    shard_hints.path().write_text(json.dumps({"version": 1, "entries": [
        ["/x/message_0.db", md5, "d", 1]]}))

    def run(*yes: str) -> int:
        with pytest.raises(SystemExit) as ei:
            cli.main(["purge", "--chat", "小李", "--account", ACCT, *yes])
        return ei.value.code

    assert run() == 0                          # 预览不算失败，但也得说
    assert "导出目录现在够不着" in capsys.readouterr().err
    assert run("--yes") == 1
    assert "导出目录现在够不着" in capsys.readouterr().err
    assert md5 in shard_hints.path().read_text()

    disk.mkdir()                               # 接上（里面没有这个会话）：照常清痕迹、退 0
    assert run("--yes") == 0
    assert md5 not in shard_hints.path().read_text()


def test_purge_chat_names_a_listing_page_it_cannot_reach(tmp_path, monkeypatch, capsys):
    """总目录页是一条指进「进不去的目录」的链接：判不出它列没列着这个会话。点名它、不动手，不印 traceback。"""
    if os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制")
    home, md5 = _seed_no_index(tmp_path, monkeypatch)
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "page.html").write_text(md5, encoding="utf-8")
    page = acct_root(home / "media", ACCT) / "index.html"
    page.parent.mkdir(parents=True)
    page.symlink_to(locked / "page.html")
    locked.chmod(0o000)
    try:
        for yes, code in ([], 0), (["--yes"], 1):
            with pytest.raises(SystemExit) as ei:
                cli.main(["purge", "--chat", "小李", "--account", ACCT, *yes])
            err = capsys.readouterr().err
            assert ei.value.code == code and f"总目录页读不出来，未生成销毁计划：{page}" in err, err
        # 有索引时走同一个判据：说的也是这一页，不是「读取索引失败」
        with pytest.raises(errors.PurgeRefused, match="总目录页读不出来"):
            purge.index_page_listing(ACCT, ["victim"])
    finally:
        locked.chmod(0o700)
    assert purge.index_page_listing(ACCT, ["victim"]) == page       # 正对照：够得着时认得出来


# ---------- 外置盘没插：数据目录或账号目录自己是断开的链接 ----------

VICTIM = "wxid_target"
_CHAT = ("--chat", VICTIM, "--account", ACCT)


def _purge(capsys, *argv: str) -> tuple[int, str, str]:
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", *argv])
    got = capsys.readouterr()
    return ei.value.code, got.out, got.err


@pytest.fixture(params=["itself", "parent"])
def disk_home(request, tmp_path, monkeypatch):
    """数据目录放在外置盘上：它自己、或它的上级是指过去的链接。里面有索引、导出物，也销毁过一次。
    交回拔盘 / 插回的开关。"""
    base = tmp_path / "ext"
    home = _isolate(base, monkeypatch)
    link, disk = (home if request.param == "itself" else base), tmp_path / "disk"
    link.rename(disk)
    link.symlink_to(disk, target_is_directory=True)
    _contact_tree(tmp_path, monkeypatch, VICTIM)
    with store.open() as con:
        store.upsert_batch(con, [mk_row(ACCT, VICTIM, 1, "绝密正文")])
        exclusions.mark_chat(con, ACCT, messages.chat_md5(VICTIM))
        con.commit()
    page = purge.chat_export_dir(ACCT, VICTIM) / "index.html"
    page.parent.mkdir(parents=True)
    page.write_text("导出的明文", encoding="utf-8")

    def plug(there: bool) -> None:
        disk.rename(tmp_path / "off") if not there else (tmp_path / "off").rename(disk)

    return plug


@pytest.mark.parametrize("argv", [
    ("--index",), ("--index", "--media", "--keys", "--yes"), ("--all", "--yes"), ("--excluded",),
    _CHAT, (*_CHAT, "--yes"), (*_CHAT, "--all-accounts", "--yes"), (*_CHAT, "--undo", "--yes"),
], ids=" ".join)
def test_an_unplugged_data_directory_is_never_called_clean(disk_home, capsys, argv):
    """盘没插时里面的东西看起来都「不存在」：照走会报「已清空」「没有被销毁过」「0 条」，插回来全都在。"""
    disk_home(False)
    code, out, err = _purge(capsys, *argv)
    assert code == 1 and "数据目录现在够不着" in err, (code, out, err)
    assert "✅" not in out and "0 条" not in out
    disk_home(True)                                  # 正对照：插回来，同样的东西认得出来
    code, out, _ = _purge(capsys, "--excluded")
    assert code == 0 and "1 个会话" in out
    code, out, _ = _purge(capsys, "--index", "--yes")
    assert code == 0 and "已删除 0 项" not in out and not store.DB_PATH.exists()


@pytest.mark.parametrize("whose", ["own", "former"])
@pytest.mark.parametrize("index", [True, False], ids=["index", "no_index"])
def test_an_unplugged_account_directory_stops_the_purge(tmp_path, monkeypatch, capsys, index, whose):
    """`media/<账号目录>/` 自己是断开的链接：判不出里面有没有这个会话，不许说「不可逆性已建立」。"""
    home = _isolate(tmp_path, monkeypatch)
    _contact_tree(tmp_path, monkeypatch, VICTIM)
    if index:
        with store.open() as con:
            store.upsert_batch(con, [mk_row(ACCT, VICTIM, 1, "绝密正文")])
    link = acct_root(home / "media", ACCT if whose == "own" else "wxid_other2222_ab12")
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path / "disk", target_is_directory=True)
    argv = (*_CHAT, "--all-accounts", "--yes") if whose == "former" else (*_CHAT, "--yes")

    code, out, err = _purge(capsys, *argv)
    assert code == 1 and str(link) in err, (code, out, err)
    assert "✅" not in out and "已记下销毁时刻" not in err
    if not index:
        assert "先接上再重试" in err and "先重跑 export" not in err, err
    with exclusions.standalone(store.DB_PATH, readonly=True) as con:
        assert exclusions.destroyed_at(con, ACCT, messages.chat_md5(VICTIM)) is None

    link.unlink()                                    # 正对照：链接去掉，同一条命令照常建立排除
    code, out, err = _purge(capsys, *argv)
    assert code == 0 and ("✅" in out if index else "已记下销毁时刻" in err), (code, out, err)


@pytest.mark.parametrize("held", [False, True], ids=["gone", "still_there"])
def test_without_index_a_plugged_in_account_link_is_looked_through(tmp_path, monkeypatch, capsys, held):
    """索引库不在时这条命令不删导出物，只看还在不在。账号目录链到外置盘、盘插着就看得清：没有就照常记下销毁时刻，
    有就说还在。"""
    home = _isolate(tmp_path, monkeypatch)
    _contact_tree(tmp_path, monkeypatch, VICTIM)
    link, disk = acct_root(home / "media", ACCT), tmp_path / "disk"
    disk.mkdir()
    link.parent.mkdir(parents=True)
    link.symlink_to(disk, target_is_directory=True)
    d = purge.chat_export_dir(ACCT, VICTIM)
    if held:
        d.mkdir()
    code, out, err = _purge(capsys, *_CHAT, "--yes")
    assert code == (1 if held else 0), (code, out, err)
    assert (f"该会话的导出物仍在盘上：{d}" in err) is held and ("已记下销毁时刻" in err) is not held, err


def test_the_plan_shows_an_export_directory_that_is_a_broken_link(tmp_path, monkeypatch, capsys):
    """会话目录自己是断开的链接：执行时会拒绝，计划表就不能印「不存在」。"""
    home = _isolate(tmp_path, monkeypatch)
    _contact_tree(tmp_path, monkeypatch, VICTIM)
    with store.open() as con:
        store.upsert_batch(con, [mk_row(ACCT, VICTIM, 1, "绝密正文")])
    d = purge.chat_export_dir(ACCT, VICTIM)
    assert d.is_relative_to(home)
    assert "（不存在）" in _purge(capsys, *_CHAT)[1]      # 正对照：真没有时照旧印
    d.parent.mkdir(parents=True)
    d.symlink_to(tmp_path / "gone" / "chat")
    code, out, _ = _purge(capsys, *_CHAT)
    assert code == 0 and str(d) in out and "（不存在）" not in out
    assert _purge(capsys, *_CHAT, "--yes")[0] == 1


@pytest.mark.parametrize("apply", [False, True], ids=["preview", "yes"])
def test_purge_chat_without_index_refuses_a_bad_data_directory(tmp_path, monkeypatch, apply):
    """索引库不在也过数据目录那道闸：相对路径会按当前工作目录解析，预览与执行都要拒绝。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(private, "HOME_DIR", pathlib.Path("data"))
    monkeypatch.setattr(store, "DB_PATH", pathlib.Path("data") / "index.db")
    target = {"account": ACCT, "chat_id": VICTIM, "other_accounts": ()}
    with pytest.raises(errors.PurgeRefused, match="拒绝在相对路径上执行销毁"):
        usecases.purge_chat_without_index([target], apply=apply)
    assert not (tmp_path / "data").exists()


# ---------- D4 / F6. 任务终态的记账 ----------

def test_a_finish_that_failed_to_persist_keeps_done_and_rows(monkeypatch):
    """修前 runner 成功、`_finish(done)` 写盘失败会落进 except，被记成 failed、rows 丢失。"""
    def broken(*a, **kw):
        raise errors.HomeUnavailable("任务注册表不可用（桩：ENOSPC）")

    monkeypatch.setattr(tasks, "_finish", broken)
    tid = tasks.start("export", lambda _t: 7, account="acct", chat_id=None, full=False)
    _wait(lambda: tid in tasks._unsaved)
    assert tasks._unsaved.get(tid, {}).get("status") == "done"
    rec = tasks.status(tid)
    assert rec["status"] == "done" and rec["rows"] == 7 and rec["error"] is None


def test_status_flushes_unsaved_terminal_states_for_other_processes(monkeypatch):
    """修前终态只活在出事进程的内存里，别的进程读盘仍是 running（卡到 24 小时兜底）。"""
    real_finish = tasks._finish

    def broken(*a, **kw):
        raise errors.HomeUnavailable("任务注册表不可用（桩：ENOSPC）")

    monkeypatch.setattr(tasks, "_finish", broken)
    tid = tasks.start("export", lambda _t: 3, account="acct", chat_id=None, full=False)
    _wait(lambda: tid in tasks._unsaved)
    monkeypatch.setattr(tasks, "_finish", real_finish)
    assert tasks.snapshot()[tid]["status"] == "running"      # 别的进程此刻看到的

    tasks.status()                                            # 本进程任一读接口

    disk = tasks.snapshot()[tid]
    assert disk["status"] == "done" and disk["rows"] == 3
    assert tid not in tasks._unsaved


def test_running_flushes_too_and_a_failed_flush_does_not_raise(monkeypatch):
    def broken(*a, **kw):
        raise errors.HomeUnavailable("任务注册表不可用（桩：ENOSPC）")

    monkeypatch.setattr(tasks, "_finish", broken)
    tid = tasks.start("export", lambda _t: 1, account="acct", chat_id=None, full=False)
    _wait(lambda: tid in tasks._unsaved)

    def no_write(*a, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(private, "atomic_write", no_write)
    assert all(t["id"] != tid for t in tasks.running())       # 不抛，内存视图已是终态
    assert tasks.status(tid)["status"] == "done"
    assert tid in tasks._unsaved, "写不动时留在 _unsaved 等下一次"
    monkeypatch.undo()


def test_a_failing_runner_is_still_failed(monkeypatch):
    def boom(_t):
        raise RuntimeError("runner 自己失败")

    tid = tasks.start("export", boom, account="acct", chat_id=None, full=False)
    _wait(lambda: tasks.status(tid)["status"] != "running")
    rec = tasks.status(tid)
    assert rec["status"] == "failed" and "runner 自己失败" in rec["error"]


# ---------- D3. 翻页提示缓存：purge 计数、目录不在不存、文件锁 ----------

def _shard(tmp_path: pathlib.Path) -> pathlib.Path:
    shard = tmp_path / "message_0.db"
    shard.write_bytes(b"x")
    return shard


def _learn(hints, shard, md5: str, below: float) -> None:
    """记一条提示（`before=inf`：看最近消息那种，没有时间上界）。"""
    hints.learn(hints.look(shard, md5, float("inf")), below)


def _on_disk() -> list[str]:
    return [e[1] for e in json.loads(shard_hints.path().read_text())["entries"]]


def test_save_hints_drops_unsaved_entries_after_a_purge_elsewhere(tmp_path, monkeypatch):
    """常驻进程在 purge --chat（另一进程）之后才把被删会话的提示学进内存：修前照样写回。"""
    monkeypatch.setattr(shard_hints, "_HINTS_SAVE_SECONDS", 0.0)
    private.HOME_DIR.mkdir(parents=True)
    shard = _shard(tmp_path)
    victim, keeper = "a" * 32, "b" * 32
    resident = shard_hints.ShardHints()
    _learn(resident, shard, keeper, 100)
    resident.flush()
    # 另一个进程的 purge --chat：只改文件（剔条目 + epoch 递增），本进程内存不知情
    shard_hints.ShardHints().forget([victim])

    _learn(resident, shard, victim, 200)                    # 本进程旧内存表里的未存盘条目
    resident.flush()

    kept = _on_disk()
    assert victim not in kept, kept
    assert not resident.look(shard, victim, 0).empty

    # 之后学到的照常存（已与文件的 epoch 对齐）
    _learn(resident, shard, "c" * 32, 300)
    resident.flush()
    assert "c" * 32 in _on_disk()


def test_an_old_hints_file_without_epoch_still_works(tmp_path):
    private.HOME_DIR.mkdir(parents=True)
    shard = _shard(tmp_path)
    digest = shard_hints._sig_digest(private.file_sig(shard))
    shard_hints.path().write_text(json.dumps({"version": 1, "entries": [
        [str(shard), "a" * 32, digest, 100]]}))
    hints = shard_hints.ShardHints()
    assert hints.look(shard, "a" * 32, 100).empty
    assert not hints.look(shard, "a" * 32, 101).empty
    _learn(hints, shard, "b" * 32, 200)
    hints.flush()
    assert sorted(_on_disk()) == ["a" * 32, "b" * 32]


def test_forget_hints_bumps_the_epoch_without_discarding_its_own_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(shard_hints, "_HINTS_SAVE_SECONDS", 0.0)
    private.HOME_DIR.mkdir(parents=True)
    shard = _shard(tmp_path)
    hints = shard_hints.ShardHints()
    _learn(hints, shard, "a" * 32, 100)
    hints.flush()
    before = json.loads(shard_hints.path().read_text()).get("epoch", 0)
    hints.forget(["a" * 32])
    assert json.loads(shard_hints.path().read_text())["epoch"] == before + 1

    _learn(hints, shard, "b" * 32, 200)
    hints.flush()
    assert _on_disk() == ["b" * 32]


def test_save_hints_does_not_recreate_a_missing_data_dir(tmp_path):
    """purge --all 删掉数据目录之后，常驻进程的下一次保存不许把它建回来（连锁文件也不建）。"""
    assert not private.HOME_DIR.exists()
    hints = shard_hints.ShardHints()
    _learn(hints, _shard(tmp_path), "a" * 32, 100)
    hints.flush()
    hints.forget(["b" * 32])
    assert not private.HOME_DIR.exists()


@pytest.mark.parametrize("op", ["save", "forget"])
def test_hints_read_modify_write_holds_the_file_lock(tmp_path, monkeypatch, op):
    monkeypatch.setattr(shard_hints, "_HINTS_SAVE_SECONDS", 0.0)
    private.HOME_DIR.mkdir(parents=True)
    shard = _shard(tmp_path)
    hints = shard_hints.ShardHints()
    _learn(hints, shard, "a" * 32, 100)
    if op == "forget":
        hints.flush()
    held: list[bool] = []
    real = private.atomic_write

    def spy(dest, *a, **kw):
        if pathlib.Path(dest) == shard_hints.path():
            with open(shard_hints.lock_path(), "a") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(other, fcntl.LOCK_UN)
                    held.append(False)
                except BlockingIOError:
                    held.append(True)
        return real(dest, *a, **kw)

    monkeypatch.setattr(private, "atomic_write", spy)
    _learn(hints, shard, "b" * 32, 200)
    if op == "save":
        hints.flush()
    else:
        hints.forget(["a" * 32])
    assert held == [True], held


def test_the_hints_lock_file_is_a_known_artifact(tmp_path, monkeypatch):
    _redirect(tmp_path / "home", monkeypatch)
    assert shard_hints.lock_path() in {a.path for a in purge.known_artifacts()}
    assert shard_hints.lock_path().parent == private.HOME_DIR


# ---------- D17. 向量构建正忙：vector_busy，不算 sync 失败 ----------

def test_a_busy_vector_build_is_vector_busy_not_unavailable(tmp_path, monkeypatch):
    from test_sync_ops import ACCT, _env
    _env(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "_vector_ready", lambda con: True)

    def busy(**kw):
        raise errors.VectorBusy("另一个向量构建正在进行", hint="等它结束")

    monkeypatch.setattr(sync.vector, "build_index", busy)
    res = sync.run_sync(ACCT)

    assert res.status == sync.VECTOR_BUSY == "vector_busy"
    assert res.ok, "消息已同步、本轮只是跳过向量：不算失败"
    assert res.exported == 2
    with store.open() as con:
        assert store.load_sync_state(con, ACCT)["status"] == "vector_busy"

    with pytest.raises(SystemExit) as ei:
        cli.main(["sync", "--account", ACCT])
    assert ei.value.code == 0
