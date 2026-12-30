"""第七轮审查：purge 与任务注册表 / 提示缓存 / 密钥残骸 / launchd 的一组修复。

**本文件每条用例都把数据目录指到 tmp_path**（`_redirect`），绝不碰真实 ~/.agent-wechat。
"""
from __future__ import annotations

import json
import os
import pathlib
import time

import pytest

from agent_wechat import (cli, errors, exclusions, keys, messages, private, purge, shard_hints,
                          store, sync, tasks, vector)

from test_cli import ACCT, _contact_tree, _isolate


def _redirect(home: pathlib.Path, monkeypatch) -> pathlib.Path:
    """purge 会碰的路径全部跟着 `home` 走（含 tasks.json：conftest 默认把它放在 home 之外）。"""
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(keys, "CACHE_FILE", home / "passphrase.json")
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    monkeypatch.setattr(tasks, "TASKS_FILE", home / "tasks.json")
    monkeypatch.setattr(vector, "MODEL_CACHE_DIR", home / "models")
    return home


def _probe_claims_while_deleting(monkeypatch) -> list[str]:
    """每删一个 `payload.bin` 之前，模拟另一个写入者 `tasks.claim("sync")`，记下放行还是拒绝。"""
    verdicts: list[str] = []
    real_unlink = os.unlink
    busy = False

    def spy(path, *a, **kw):
        nonlocal busy
        if not busy and str(path).endswith("payload.bin"):
            busy = True
            try:
                with tasks.claim("sync", account="x"):
                    verdicts.append("admitted")
            except errors.TaskBusy:
                verdicts.append("refused")
            finally:
                busy = False
        return real_unlink(path, *a, **kw)

    monkeypatch.setattr(os, "unlink", spy)
    return verdicts


# ---------- 1. purge --all：任务表最后删，删除期间的写入者一直被拒 ----------

def _seed_payload_home(home: pathlib.Path) -> None:
    home.mkdir()
    (home / "index.db").write_bytes(b"x")
    for i in range(20):
        d = home / f"d{i:02}"
        d.mkdir()
        (d / "payload.bin").write_bytes(b"x")
        (home / f"f{i:02}.payload.bin").write_bytes(b"x")


def test_purge_all_writers_after_the_rename_get_a_fresh_home(tmp_path, monkeypatch):
    """第九轮：`--all` 先把数据目录原子改名到同级 `home.purging-*` 再删。改名之后进场的写入者
    看到的是「数据目录不在」，建的是全新目录——不写进正在删的树，也不让收尾的 rmdir 失败
    （修前：删完注册表到 rmdir 之间进场的写入者让整次 purge 报「删除失败」）。"""
    home = _redirect(tmp_path / "home", monkeypatch)
    _seed_payload_home(home)
    verdicts = _probe_claims_while_deleting(monkeypatch)

    rep = purge.execute(purge.plan(frozenset(), all_=True))

    assert len(verdicts) == 40 and set(verdicts) == {"admitted"}
    assert rep.home_removed and not rep.failed, rep
    assert not list(tmp_path.glob("home.purging-*")), "改名出去的旧树必须删干净"
    # 新目录里只有写入者自己的登记，没有任何旧数据
    assert not (home / "index.db").exists()
    assert not list(home.rglob("payload.bin"))


def test_purge_all_in_place_fallback_keeps_its_registration_until_the_end(tmp_path, monkeypatch):
    """改名失败（父目录不可写等）时退回原地删：tasks.json 最后删，删除期间的写入者一直被拒。
    修前 `rmtree(HOME)` 按目录序删，tasks.json 早于其它条目被删掉之后，别的进程
    `tasks.claim` 读到空注册表就被放行，往半删的目录里写。"""
    home = _redirect(tmp_path / "home", monkeypatch)
    _seed_payload_home(home)
    real_rename = os.rename

    def no_rename(src, dst, *a, **kw):
        if pathlib.Path(src) == home:
            raise PermissionError(13, "Permission denied（桩）")
        return real_rename(src, dst, *a, **kw)

    monkeypatch.setattr(os, "rename", no_rename)
    verdicts = _probe_claims_while_deleting(monkeypatch)

    rep = purge.execute(purge.plan(frozenset(), all_=True))

    assert len(verdicts) == 40
    assert set(verdicts) == {"refused"}, f"删除期间有写入者被放行：{verdicts.count('admitted')} 次"
    assert rep.home_removed and not rep.failed, rep
    assert not home.exists()


def test_sync_refused_during_purge_leaves_no_lock_file(tmp_path, monkeypatch):
    """修前 `_sync_lock()` 先建 HOME/sync.lock、再由 `tasks.claim` 拒绝：purge 期间被拒的
    sync 在正被删的目录里留下文件。"""
    from test_sync_ops import ACCT, _env
    env = _env(tmp_path, monkeypatch)
    tasks.TASKS_FILE.write_text(json.dumps({"p": {
        "id": "p", "kind": "purge", "status": "running", "pid": os.getpid(),
        "started_at": int(time.time()), "updated_at": int(time.time())}}))

    res = sync.run_sync(ACCT)

    assert res.status == sync.CONCURRENT
    assert not (env.home / sync.LOCK_NAME).exists(), "被拒的 sync 不许在数据目录里留锁文件"


# ---------- 2. 数据目录是符号链接时，具名范围也要登记 purge ----------

def test_named_scope_on_a_symlinked_home_still_registers(tmp_path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "home"
    link.symlink_to(real)
    _redirect(link, monkeypatch)
    (link / "passphrase.json").write_text("{}")     # 数据目录文件型标记（新闸门）
    (link / "media").mkdir()
    (link / "media" / "payload.bin").write_bytes(b"x")
    verdicts = _probe_claims_while_deleting(monkeypatch)

    rep = purge.execute(purge.plan(frozenset({"media"})))

    assert verdicts == ["refused"], "数据目录是符号链接时 purge --media 没有登记，写入者被放行"
    assert not rep.failed and not (real / "media").exists()


def test_all_on_a_symlinked_home_is_still_refused(tmp_path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir()
    (real / "index.db").write_bytes(b"x")
    link = tmp_path / "home"
    link.symlink_to(real)
    _redirect(link, monkeypatch)
    with pytest.raises(errors.PurgeRefused, match="符号链接"):
        purge.execute(purge.plan(frozenset(), all_=True))
    assert (real / "index.db").exists()
    assert not (real / "tasks.json").exists() or not tasks.running()


# ---------- 3. 主目录 / 系统目录按目录身份比，不按字符串比 ----------

def _case_insensitive(p: pathlib.Path) -> bool:
    return p.with_name(p.name.upper()).exists()


def test_home_in_another_spelling_is_refused(tmp_path, monkeypatch):
    me = tmp_path / "Home"
    me.mkdir()
    if not _case_insensitive(me):
        pytest.skip("文件系统区分大小写")
    monkeypatch.setattr(purge, "_user_homes", lambda: (me.resolve(),))
    with pytest.raises(errors.PurgeRefused, match="用户主目录"):
        purge._check_home_is_sane(tmp_path / "HOME")


def test_ancestor_of_home_in_another_spelling_is_refused(tmp_path, monkeypatch):
    me = tmp_path / "Parent" / "me"
    me.mkdir(parents=True)
    if not _case_insensitive(me.parent):
        pytest.skip("文件系统区分大小写")
    monkeypatch.setattr(purge, "_user_homes", lambda: (me.resolve(),))
    with pytest.raises(errors.PurgeRefused, match="祖先"):
        purge._check_home_is_sane(tmp_path / "PARENT")


@pytest.mark.parametrize("raw", ["/PRIVATE/TMP", "/System/Volumes/Data/private/tmp",
                                 "/System/Volumes/Data/Users"])
def test_system_dirs_and_home_ancestors_by_identity(raw):
    """只做判定（`_check_home_is_sane` 不删任何东西）；这些拼写在本机上指的是同一个目录。"""
    p = pathlib.Path(raw)
    if not p.exists() or p.resolve() in (pathlib.Path("/private/tmp"),):
        pytest.skip("本机没有这种拼写 / 它已被字符串判据覆盖")
    with pytest.raises(errors.PurgeRefused):
        purge._check_home_is_sane(p)


def test_an_independent_or_missing_dir_still_passes(tmp_path):
    purge._check_home_is_sane(tmp_path / "data")             # 不存在
    (tmp_path / "data2").mkdir()
    purge._check_home_is_sane(tmp_path / "data2")


# ---------- 4. launchd plist 不接受相对数据目录 ----------

def test_launchd_plist_refuses_a_relative_home(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(private, "HOME_DIR", pathlib.Path("rel/home"))
    monkeypatch.setattr(private, "launch_agents_dir", lambda: tmp_path / "LaunchAgents")
    with pytest.raises(errors.PrivateArtifactRefused, match="绝对路径"):
        sync.launchd_plist()
    for sub in ("print", "install"):
        with pytest.raises(SystemExit) as ei:
            cli.main(["schedule", sub])
        assert ei.value.code == 1
    assert "绝对路径" in capsys.readouterr().err
    assert not (tmp_path / "LaunchAgents").exists() or not any(
        (tmp_path / "LaunchAgents").iterdir())


# ---------- 5. purge --chat 无索引、无导出物时也清任务记录与翻页提示 ----------

def test_purge_chat_without_index_or_exports_still_forgets_traces(tmp_path, monkeypatch, capsys):
    home = _isolate(tmp_path, monkeypatch)
    md5 = messages.chat_md5("victim")
    with store.open() as con:
        exclusions.add(con, [(f"a|{md5}|message_0.db|1", "a", md5)])
    (home / "index.db").unlink()                   # 模拟 purge --index
    now = int(time.time())
    tasks.TASKS_FILE.write_text(json.dumps({
        "t1": {"id": "t1", "kind": "chat_export", "status": "done", "chat_id": "victim",
               "started_at": now, "finished_at": now},
        "t2": {"id": "t2", "kind": "chat_export", "status": "done", "chat_id": "keeper",
               "started_at": now, "finished_at": now}}))
    shard_hints.path().write_text(json.dumps({"version": 1, "entries": [
        ["/x/message_0.db", md5, "d", 1], ["/x/message_0.db", "b" * 32, "d", 1]]}))
    _contact_tree(tmp_path, monkeypatch)

    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--yes"])

    assert ei.value.code == 0
    assert set(json.loads(tasks.TASKS_FILE.read_text())) == {"t2"}
    kept = json.loads(shard_hints.path().read_text())["entries"]
    assert [e[1] for e in kept] == ["b" * 32]
    assert not (home / "index.db").exists(), "清痕迹不许把索引建回来"


# ---------- 6. 密钥缓存的崩溃残骸 ----------

def test_purge_keys_covers_crash_leftover_tmp_copies(tmp_path, monkeypatch):
    home = _redirect(tmp_path / "home", monkeypatch)
    home.mkdir()
    keys.CACHE_FILE.write_text("{}")
    leftovers = [home / "passphrase.json.999999999.7.tmp",
                 home / "passphrase.json.corrupt.999999999.7.tmp"]
    for p in leftovers:
        p.write_text('{"accounts": {"x": {"passphrase_hex": "secret"}}}')

    plan = purge.plan(frozenset({"keys"}))
    assert set(leftovers) <= {i.artifact.path for i in plan.items}
    rep = purge.execute(plan)

    assert not rep.failed
    assert not any(p.exists() for p in leftovers)
    assert not purge.verify(plan).not_removed


def test_saving_the_key_cache_sweeps_a_dead_corrupt_tmp(tmp_path, monkeypatch):
    home = _redirect(tmp_path / "home", monkeypatch)
    home.mkdir()
    stale = home / "passphrase.json.corrupt.999999999.7.tmp"
    stale.write_text("secret")
    keys.save_cached_hex("wxid_x", "ab" * 32)
    assert not stale.exists()


# ---------- 7. 终态两次都没落盘：本进程不再把它当 running ----------

def test_a_task_whose_finish_never_persisted_is_not_running_here(tmp_path, monkeypatch):
    _redirect(tmp_path / "home", monkeypatch)
    real_finish = tasks._finish

    def broken(*a, **kw):
        raise errors.HomeUnavailable("任务注册表不可用（桩：ENOSPC）")

    monkeypatch.setattr(tasks, "_finish", broken)
    tid = tasks.start("export", lambda _t: 3, account="acct", chat_id=None, full=False)
    deadline = time.time() + 5
    while tasks.status(tid)["status"] == "running" and time.time() < deadline:
        time.sleep(0.02)

    # 第八轮（F6）：runner 成功、只是终态没写进盘——终态是 done（rows 保留），不再记成 failed
    assert tasks.status(tid)["status"] == "done"
    assert all(t["id"] != tid for t in tasks.running())
    monkeypatch.setattr(tasks, "_finish", real_finish)
    tid2 = tasks.start("export", lambda _t: 1, account="acct", chat_id=None, full=False)
    assert tid2 != tid, "同参数导出复用了死 task_id"
    deadline = time.time() + 5
    while tasks.status(tid2)["status"] == "running" and time.time() < deadline:
        time.sleep(0.02)
    # 环境恢复后的下一次落盘把它写回去：别的进程（purge）也看得到
    assert tasks.snapshot()[tid]["status"] == "done"


# ---------- 8. 常驻进程不把别的进程剔掉的提示写回去 ----------

def test_save_hints_does_not_resurrect_entries_forgotten_elsewhere(tmp_path, monkeypatch):
    monkeypatch.setattr(shard_hints, "_HINTS_SAVE_SECONDS", 0.0)
    shard = tmp_path / "message_0.db"
    shard.write_bytes(b"x")
    victim, keeper = "a" * 32, "b" * 32
    private.HOME_DIR.mkdir(parents=True)      # 第八轮：数据目录不在时 `flush` 不存（不建目录）
    resident = shard_hints.ShardHints()
    resident.learn(resident.look(shard, victim, float("inf")), 100)
    resident.flush()
    # 另一个进程（CLI 的 purge --chat）只改了文件，本进程内存表里还留着 victim
    data = json.loads(shard_hints.path().read_text())
    data["entries"] = [e for e in data["entries"] if e[1] != victim]
    shard_hints.path().write_text(json.dumps(data))

    resident.learn(resident.look(shard, keeper, float("inf")), 200)
    resident.flush()

    kept = [e[1] for e in json.loads(shard_hints.path().read_text())["entries"]]
    assert kept == [keeper], kept
