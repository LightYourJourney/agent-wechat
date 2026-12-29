"""第八轮全量审查（阶段 A 安全缺陷修复）的回归用例。

覆盖：只读入口的位置闸门、launchd Umask 与日志 0600、索引/排除清单权限收紧 fail-closed、
扫描器只跳过仓库根 uv.lock 且扫描文件路径、spike 临时目录清理。
全部合成数据；形状字面量一律拼接，避免本文件自身被扫描器命中。"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import plistlib
import sqlite3
import sys
import tempfile
from types import SimpleNamespace

import pytest

from agent_wechat import errors, exclusions, private, store, sync

SEC_ACCT = "wxid_testacct01_ab12"
SEC_CHAT = "wxid_friend01"
ROOT = pathlib.Path(__file__).resolve().parent.parent
SPIKE = ROOT / "spike"


def _load_script(path: pathlib.Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _mode(p: pathlib.Path) -> int:
    return p.stat().st_mode & 0o777


# ================================================================ 1. 只读入口位置闸门

def test_readonly_connect_refuses_unsafe_home_without_mkdir_or_chmod(
        tmp_path, monkeypatch):
    with store.open():
        pass
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    shared.chmod(0o755)
    db = shared / "index.db"
    con = store.connect(db)                  # 在共享目录里造出真实 index.db
    con.close()
    monkeypatch.setattr(private, "HOME_DIR", shared)
    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(private, "protected_system_dirs",
                        lambda: frozenset({shared.resolve()}))
    monkeypatch.setattr(private, "ensure_home_dirs",
                        lambda: (_ for _ in ()).throw(
                            AssertionError("只读入口不得建目录或收紧权限")))
    with store.readonly_scope():
        with pytest.raises(errors.PrivateArtifactRefused, match="系统或共享目录"):
            store.connect()
    assert _mode(shared) == 0o755, "只读入口不得改目录权限"
    assert db.exists()


def test_readonly_connect_does_not_create_a_missing_home(tmp_path, monkeypatch):
    with store.open():
        pass
    ghost = tmp_path / "ghost-home"
    assert not ghost.exists()
    monkeypatch.setattr(private, "HOME_DIR", ghost)
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    with store.readonly_scope():
        con = store.connect()
        try:
            assert con.execute("SELECT 1").fetchone()[0] == 1
        finally:
            con.close()
    assert not ghost.exists(), "只读分支绝不能 mkdir"


# ================================================================ 2. launchd Umask 与日志

def _launchd_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    (home / "passphrase.json").write_text("{}", encoding="utf-8")
    agents = tmp_path / "LaunchAgents"
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(private, "launch_agents_dir", lambda: agents)
    return home, agents


def test_launchd_plist_sets_private_umask(tmp_path, monkeypatch):
    _launchd_env(tmp_path, monkeypatch)
    parsed = plistlib.loads(sync.launchd_plist().encode("utf-8"))
    assert parsed["Umask"] == 0o077


def test_schedule_install_precreates_and_tightens_launchd_logs(tmp_path, monkeypatch):
    home, agents = _launchd_env(tmp_path, monkeypatch)
    out_log = home / sync.LAUNCHD_LOGS[0]
    out_log.write_text("old\n", encoding="utf-8")
    out_log.chmod(0o644)
    dest = sync.schedule_install()
    assert _mode(out_log) == 0o600
    assert out_log.read_text(encoding="utf-8") == "old\n", "预建不得截断已有日志"
    err_log = home / sync.LAUNCHD_LOGS[1]
    assert err_log.exists() and _mode(err_log) == 0o600
    assert dest.exists() and _mode(dest) == 0o600


def test_schedule_install_refuses_symlinked_launchd_log(tmp_path, monkeypatch):
    home, agents = _launchd_env(tmp_path, monkeypatch)
    victim = tmp_path / "victim.log"
    victim.write_text("keep", encoding="utf-8")
    victim.chmod(0o644)
    (home / sync.LAUNCHD_LOGS[0]).symlink_to(victim)
    with pytest.raises(errors.PrivateArtifactRefused):
        sync.schedule_install()
    assert victim.read_text(encoding="utf-8") == "keep"
    assert _mode(victim) == 0o644, "不跟随符号链接改目标权限"
    assert not agents.exists(), "准备日志失败不应留下 LaunchAgents 目录"


def test_schedule_install_fchmod_failure_is_home_unavailable(tmp_path, monkeypatch):
    _home, agents = _launchd_env(tmp_path, monkeypatch)

    def boom(_fd, _mode):
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(private.os, "fchmod", boom)
    with pytest.raises(errors.PrivateArtifactRefused):
        sync.schedule_install()
    assert not agents.exists()


# ================================================================ 3. 权限收紧 fail-closed

def test_harden_db_perms_tightens_whole_family_and_skips_missing(tmp_path):
    db = tmp_path / "index.db"
    family = (db, pathlib.Path(f"{db}-wal"), pathlib.Path(f"{db}-shm"),
              pathlib.Path(f"{db}-journal"))
    for p in family:
        p.write_bytes(b"x")
        p.chmod(0o644)
    private.harden_file_family(db, label="索引库")
    private.harden_file_family(tmp_path / "missing.db", label="索引库")
    assert [_mode(p) for p in family] == [0o600] * 4


def _chmod_refuses(monkeypatch, name: str) -> None:
    """只让 `name` 这个文件改不了权限：数据目录自己的收紧照常。"""
    real = private.os.chmod

    def chmod(path, mode, **kw):
        if pathlib.Path(path).name == name:
            raise OSError(1, "Operation not permitted")
        real(path, mode, **kw)

    monkeypatch.setattr(private.os, "chmod", chmod)


def test_harden_db_perms_chmod_failure_raises_index_unavailable(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    db.write_bytes(b"x")
    _chmod_refuses(monkeypatch, "index.db")
    with pytest.raises(errors.PrivateArtifactRefused) as ei:
        private.harden_file_family(db, label="索引库")
    assert "0600" in str(ei.value) and ei.value.hint


def test_harden_db_perms_owner_mismatch_raises_index_unavailable(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    db.write_bytes(b"x")
    real_uid = os.geteuid()
    monkeypatch.setattr(private.os, "geteuid", lambda: real_uid + 1)
    with pytest.raises(errors.PrivateArtifactRefused, match="不归当前用户"):
        private.harden_file_family(db, label="索引库")


def test_connect_surfaces_harden_failure_as_index_unavailable(tmp_path, monkeypatch):
    with store.open():
        pass
    _chmod_refuses(monkeypatch, "index.db")
    with pytest.raises(errors.PrivateArtifactRefused, match="索引库文件权限收紧到 0600"):
        store.connect()


def _exclusions_db(tmp_path, monkeypatch) -> tuple[pathlib.Path, pathlib.Path]:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    with store.open() as con:
        exclusions.add(con, [("acct|md5|message_0.db|1", "acct", "md5")])
        con.commit()
    return home, home / "exclusions.db"


def test_standalone_write_tightens_perms_but_readonly_does_not(tmp_path, monkeypatch):
    _home, p = _exclusions_db(tmp_path, monkeypatch)
    p.chmod(0o644)
    with exclusions.standalone(store.DB_PATH, readonly=True) as con:
        assert exclusions.count(con) == 1
    assert _mode(p) == 0o644, "只读分支不改权限"
    with exclusions.standalone(store.DB_PATH) as con:
        assert exclusions.remove_chat(con, "acct", "md5") == 1
        con.commit()
    assert _mode(p) == 0o600


def test_standalone_write_harden_failure_raises_index_unavailable(tmp_path, monkeypatch):
    _home, p = _exclusions_db(tmp_path, monkeypatch)
    p.chmod(0o644)
    _chmod_refuses(monkeypatch, "exclusions.db")
    with pytest.raises(errors.PrivateArtifactRefused, match="收紧到 0600"):
        with exclusions.standalone(store.DB_PATH):
            pass


# ================================================================ 4. 扫描器：uv.lock 与路径形状

def test_scan_only_skips_repo_root_uv_lock(tmp_path, monkeypatch):
    scan = _load_script(ROOT / "security" / "scan.py", "scan_eighth_round")
    fake_phone = "138" + "00138000"
    (tmp_path / "uv.lock").write_text(f'hash "{fake_phone}"\n', encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "uv.lock").write_text(f'hash "{fake_phone}"\n', encoding="utf-8")
    (tmp_path / "real.py").write_text("ok\n", encoding="utf-8")
    monkeypatch.setattr(scan, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(scan, "_tracked_files",
                        lambda: ["uv.lock", "sub/uv.lock", "real.py"])
    monkeypatch.setattr(scan, "ALLOWLIST_PATH", tmp_path / "allowlist.txt")
    hits = scan.scan_repo()
    rels = {rel for rel, _n, shape, _v in hits if shape == "phone"}
    assert "uv.lock" not in rels, "仓库根的生成锁整份跳过"
    assert "sub/uv.lock" in rels, "子目录同名文件不是生成锁，必须照扫"


def test_staged_only_skips_repo_root_uv_lock(tmp_path, monkeypatch):
    scan = _load_script(ROOT / "security" / "scan.py", "scan_eighth_round")
    fake_phone = "138" + "00138000"
    (tmp_path / "uv.lock").write_text("x\n", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "uv.lock").write_text("y\n", encoding="utf-8")
    monkeypatch.setattr(scan, "REPO_ROOT", tmp_path)
    diff = (
        "diff --git a/uv.lock b/uv.lock\n--- a/uv.lock\n+++ b/uv.lock\n"
        f"@@ -1,0 +2 @@\n+hash \"{fake_phone}\"\n"
        "diff --git a/sub/uv.lock b/sub/uv.lock\n--- a/sub/uv.lock\n+++ b/sub/uv.lock\n"
        f"@@ -1,0 +2 @@\n+hash \"{fake_phone}\"\n"
    )
    rows = scan.staged_added_lines(diff)
    assert not any(rel == "uv.lock" for rel, _n, _t in rows)
    assert any(rel == "sub/uv.lock" for rel, _n, _t in rows)


def test_scan_repo_reports_shape_in_relative_path(tmp_path, monkeypatch):
    scan = _load_script(ROOT / "security" / "scan.py", "scan_eighth_round")
    leak = "wxid_" + "pathleak123"
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / leak).write_text("clean\n", encoding="utf-8")
    rel = f"nested/{leak}"
    monkeypatch.setattr(scan, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(scan, "_tracked_files", lambda: [rel])
    monkeypatch.setattr(scan, "ALLOWLIST_PATH", tmp_path / "allowlist.txt")
    hits = scan.scan_repo()
    assert any(r == rel and n == 0 and shape == "wxid"
               for r, n, shape, _v in hits), hits


def test_scan_path_shape_honours_path_exempt(tmp_path, monkeypatch):
    scan = _load_script(ROOT / "security" / "scan.py", "scan_eighth_round")
    (tmp_path / "nested" / "Users").mkdir(parents=True)
    rel = "nested/Users/" + "somebody"
    (tmp_path / rel).write_text("ok\n", encoding="utf-8")
    monkeypatch.setattr(scan, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(scan, "_tracked_files", lambda: [rel])
    monkeypatch.setattr(scan, "ALLOWLIST_PATH", tmp_path / "allowlist.txt")
    assert any(r == rel and shape == "path" for r, _n, shape, _v in scan.scan_repo())
    monkeypatch.setattr(scan, "PATH_EXEMPT_FILES", frozenset({rel}))
    assert [h for h in scan.scan_repo() if h[2] == "path"] == []


def test_staged_reports_shape_in_new_side_path(tmp_path, monkeypatch, capsys):
    scan = _load_script(ROOT / "security" / "scan.py", "scan_eighth_round")
    leak = "wxid_" + "stagedpath123"
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / leak).write_text("ok\n", encoding="utf-8")
    monkeypatch.setattr(scan, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(scan, "ALLOWLIST_PATH", tmp_path / "allowlist.txt")
    diff = (
        f"diff --git a/sub/{leak} b/sub/{leak}\n"
        "new file mode 100644\n--- /dev/null\n"
        f"+++ b/sub/{leak}\n@@ -0,0 +1 @@\n+ok\n"
    )
    monkeypatch.setattr(scan, "_git", lambda *a: diff)
    rc = scan.main(["--staged"])
    out = capsys.readouterr().out
    assert rc == scan.EXIT_HITS
    assert "sub/" in out and ":0" in out


# ================================================================ 5. spike 临时目录清理

def test_acceptance_work_dir_is_private_tempdir_and_cleanup_works():
    acc = _load_script(SPIKE / "phase03" / "acceptance.py", "acceptance_eighth_round")
    work = acc.make_work_dir()
    try:
        assert work.is_dir()
        assert _mode(work) == 0o700
        assert work.resolve().is_relative_to(pathlib.Path(tempfile.gettempdir()).resolve())
        (work / "secret.db").write_bytes(b"x")
    finally:
        acc.cleanup_work_dir(work)
    assert not work.exists()


def test_acceptance_main_cleans_work_dir_on_exception(tmp_path, monkeypatch):
    acc = _load_script(SPIKE / "phase03" / "acceptance.py", "acceptance_eighth_round")
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    monkeypatch.setattr(acc, "make_work_dir", lambda: work)
    monkeypatch.setattr(acc.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("合成故障")))
    monkeypatch.setattr(sys, "argv", [
        "acceptance.py", "--base-python", "py", "--cur-python", "py", "--account", SEC_ACCT])
    with pytest.raises(RuntimeError, match="合成故障"):
        acc.main()
    assert not work.exists(), "异常路径必须在 finally 清理工作目录"
    assert acc.WORK is None


def test_acceptance_main_cleans_work_dir_on_normal_exit(tmp_path, monkeypatch):
    acc = _load_script(SPIKE / "phase03" / "acceptance.py", "acceptance_eighth_round")
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    monkeypatch.setattr(acc, "make_work_dir", lambda: work)
    monkeypatch.setattr(acc, "HERE", tmp_path)
    calls = []

    def fake_run(cmd, **_kw):
        calls.append(cmd)
        return SimpleNamespace(stdout="/tmp/frozen-src\n", returncode=0)

    monkeypatch.setattr(acc.subprocess, "run", fake_run)
    monkeypatch.setattr(sys, "argv", [
        "acceptance.py", "--base-python", "py", "--cur-python", "py",
        "--account", SEC_ACCT, "--only", "none"])
    acc.main()
    assert len(calls) == 2
    assert not work.exists(), "正常路径也要清理工作目录"
    assert (tmp_path / "results" / "acceptance.json").exists()
    assert acc.WORK is None


def _track_mkdtemp(monkeypatch, module) -> list[pathlib.Path]:
    created: list[pathlib.Path] = []
    real = tempfile.mkdtemp

    def tracking(*a, **k):
        p = real(*a, **k)
        created.append(pathlib.Path(p))
        return p

    monkeypatch.setattr(module.tempfile, "mkdtemp", tracking)
    return created


def test_probe_keyinfo_load_blobs_cleans_tempdir_on_success_and_error(
        tmp_path, monkeypatch):
    pk = _load_script(SPIKE / "probe_keyinfo.py", "probe_keyinfo_eighth_round")
    created = _track_mkdtemp(monkeypatch, pk)
    kdb = tmp_path / "key_info.db"
    con = sqlite3.connect(kdb)
    con.execute("CREATE TABLE LoginKeyInfoTable (user_name_md5 TEXT, key_info_data BLOB)")
    con.execute("INSERT INTO LoginKeyInfoTable VALUES (?, ?)", ("u", b"blob"))
    con.commit()
    con.close()
    monkeypatch.setattr(pk, "KDB", kdb)
    rows = pk.load_blobs()
    assert rows == [(1, "u", b"blob")]
    assert created and not created[-1].exists()

    bad = tmp_path / "bad.db"
    con = sqlite3.connect(bad)
    con.execute("CREATE TABLE other (x)")
    con.commit()
    con.close()
    monkeypatch.setattr(pk, "KDB", bad)
    created.clear()
    with pytest.raises(sqlite3.OperationalError):
        pk.load_blobs()
    assert created and not created[-1].exists(), "异常时也要清掉 key_info.db 副本"


def test_probe_keyinfo_main_cleans_snapshot_dir_on_error(tmp_path, monkeypatch):
    pk = _load_script(SPIKE / "probe_keyinfo.py", "probe_keyinfo_eighth_round")
    created = _track_mkdtemp(monkeypatch, pk)
    monkeypatch.setattr(pk, "load_blobs", lambda: [])
    monkeypatch.setattr(pk, "TARGET_DBS", [])
    with pytest.raises(IndexError):
        pk.main()
    assert created and not created[-1].exists(), "异常时也要清掉目标库快照目录"


# ============================================================ 阶段 A：正确性缺陷

import errno
import json
from types import SimpleNamespace

import pytest
import sqlite_vec

from agent_wechat import (bootstrap, errors, keys, messages, private, purge, store, tasks,
                          usecases, vector)
from agent_wechat.usecases import memory
from helpers import acct_root, mk_row
from test_reader_export_pipeline import (ACCT, FRIEND, PW, T0, build_shard, enc_db,
                                         env, wechat)  # noqa: F401


# ================================================================ 1. contact.db 缺失时的回落

@pytest.mark.usefixtures("env")
def test_recent_and_chat_export_survive_missing_contact_db(tmp_path, monkeypatch):
    """显式 wxid：contact.db 缺失不该杀掉 recent / chat export（名册与显示名都是富化）。"""
    root = tmp_path / "no-contact"
    build_shard(root, ACCT, "message_0.db",
                {FRIEND: [(1, 1, 1, T0 + 1, "你好", 0)]}, [FRIEND])
    monkeypatch.setattr(private, "XWECHAT_FILES", root)

    res = usecases.recent_messages(FRIEND, limit=5, account=ACCT)
    assert [m.content for m in res.messages] == ["你好"]
    assert res.display == FRIEND
    assert any(d.capability == "roster" for d in res.degraded)

    with store.open() as con:
        store.upsert_batch(con, [mk_row(ACCT, FRIEND, 1, "你好", ts=T0 + 1)])
    out = tmp_path / "out"
    exported = usecases.chat_export(FRIEND, out_dir=str(out), account=ACCT)
    assert exported.chat_id == FRIEND and exported.files


# ================================================================ 2. 孤儿向量账号的销毁目标解析

def _isolated_index(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    wx = tmp_path / "xwechat_files"
    enc_db(wx / ACCT / "db_storage" / "contact" / "contact.db", {
        "name2id": ("CREATE TABLE name2id (username TEXT)", [(FRIEND,)]),
        "contact": ("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
                    "nick_name TEXT, delete_flag INTEGER)",
                    [(FRIEND, None, "小李", None, None)]),
        "chat_room": ("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, "
                      "owner TEXT, ext_buffer BLOB)", [])})
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    keys.save_cached_hex(private.bare_wxid(ACCT), PW.encode().hex())
    return home


def _insert_vector_orphan():
    con = vector.connect()
    try:
        con.execute(
            "INSERT INTO vec_messages(msg_rowid, embedding, acct_chat, account, ts, preview) "
            "VALUES (?,?,?,?,?,NULL)",
            (999, sqlite_vec.serialize_float32([0.1] * store.VECTOR_DIM),
             messages.acct_chat(ACCT, messages.chat_md5(FRIEND)), ACCT, T0))
        con.commit()
    finally:
        con.close()


def test_purge_chat_targets_finds_a_vector_only_orphan(tmp_path, monkeypatch):
    """只在 vec_messages 里有副本的账号也要被目标解析找到；计划计数、核查不误报。"""
    _isolated_index(tmp_path, monkeypatch)
    _insert_vector_orphan()

    targets = memory.purge_chat_targets("小李", account=ACCT)
    assert [(t["account"], t["chat_id"]) for t in targets] == [(ACCT, FRIEND)]

    plan = purge.plan_chat(targets)
    assert plan.entries[0].counts["vectors"] == 1
    purge.execute_chat(plan)
    assert not purge.verify_chat(plan).leftover


def test_purge_chat_targets_refuses_when_vec_tables_exist_but_extension_fails(
        tmp_path, monkeypatch):
    """向量表在、扩展加载失败：不许静默跳过向量这一支，要给可执行 hint。"""
    _isolated_index(tmp_path, monkeypatch)
    _insert_vector_orphan()
    monkeypatch.setattr(vector, "load", lambda con: False)

    with pytest.raises(errors.PurgeRefused) as ei:
        memory.purge_chat_targets("小李", account=ACCT)
    assert "sqlite-vec" in (ei.value.hint or "")


# ================================================================ 3. bootstrap mkstemp OSError

def test_capture_mkstemp_oserror_becomes_capture_error(monkeypatch):
    monkeypatch.setattr(bootstrap, "shutil", SimpleNamespace(which=lambda name: "/usr/bin/lldb"))
    monkeypatch.setattr(bootstrap.account, "wechat_pids", lambda: (4242,))

    def boom(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(bootstrap.tempfile, "mkstemp", boom)
    with pytest.raises(errors.CaptureError) as ei:
        bootstrap.capture_passphrase_lldb(timeout=1)
    assert "临时" in (ei.value.hint or "")


# ================================================================ 4. MCP out roots 展开失败

def test_mcp_out_roots_unexpandable_tilde_is_out_dir_refused(monkeypatch):
    monkeypatch.setenv(private.MCP_OUT_ROOTS_ENV, "~nosuchuser_aw_eighth_round")
    with pytest.raises(errors.PrivateArtifactRefused) as ei:
        private.mcp_out_roots()
    assert private.MCP_OUT_ROOTS_ENV in (ei.value.hint or "")


# ================================================================ 5. tasks.status 排序键类型归一化

def test_status_sort_tolerates_non_int_started_at(tmp_path, monkeypatch):
    monkeypatch.setattr(tasks, "TASKS_FILE", tmp_path / "tasks.json")
    (tmp_path / "tasks.json").write_text(json.dumps({
        "ok": {"id": "ok", "kind": "export", "status": "done", "started_at": 1_700_000_000},
        "str": {"id": "str", "kind": "export", "status": "done", "started_at": "昨天"},
        "bool": {"id": "bool", "kind": "export", "status": "done", "started_at": True},
    }), encoding="utf-8")
    listed = tasks.status()
    assert listed[0]["id"] == "ok"
    assert {t["id"] for t in listed} == {"ok", "str", "bool"}


# ================================================================ 6. 只读销毁路径遇旧 schema

def _stale_index(tmp_path, monkeypatch):
    home = _isolated_index(tmp_path, monkeypatch)
    with store.open() as con:
        store.upsert_batch(con, [mk_row(ACCT, FRIEND, 1, "旧消息", ts=T0)])
        con.execute("UPDATE schema_version SET version=13 WHERE scope='main'")
        con.commit()
    return home


def test_plan_chat_and_verify_chat_refuse_an_old_schema_with_actionable_hint(
        tmp_path, monkeypatch):
    _stale_index(tmp_path, monkeypatch)
    args = [{"account": ACCT, "chat_id": FRIEND}]

    with pytest.raises(errors.PurgeRefused) as ei:
        purge.plan_chat(args)
    assert "schema 较旧" in str(ei.value)
    assert "export --full" in (ei.value.hint or "")

    # 先按当前 schema 生成计划，再降级版本：verify 的只读核查同样明确拒绝。
    with store.open() as con:
        con.execute("UPDATE schema_version SET version=14 WHERE scope='main'")
        con.commit()
    plan = purge.plan_chat(args)
    with store.open() as con:
        con.execute("UPDATE schema_version SET version=13 WHERE scope='main'")
        con.commit()
    with pytest.raises(errors.PurgeRefused) as ei:
        purge.verify_chat(plan)
    assert "schema 较旧" in str(ei.value)
    assert "export --full" in (ei.value.hint or "")


def test_purge_chat_targets_refuses_an_old_schema_with_actionable_hint(tmp_path, monkeypatch):
    _stale_index(tmp_path, monkeypatch)
    with pytest.raises(errors.PurgeRefused) as ei:
        memory.purge_chat_targets("小李", account=ACCT)
    assert "schema 较旧" in str(ei.value)
    assert "export --full" in (ei.value.hint or "")
    # 只读路径：没有迁移、没有把版本写回。
    from agent_wechat import migrations
    with store.open_readonly() as con:
        assert migrations.version_if_table_exists(
            con, scope=migrations.SCOPE_MAIN) == 13
