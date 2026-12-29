"""Phase 04：同步编排、健康诊断与调度文件。

合成加密树 + 假账号状态（不跑 pgrep/lsof）；时间用 `now=` 注入。所有产物在 tmp 里。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from agent_wechat import account as account_mod
from agent_wechat import errors, keys, messages, private, store, sync, tasks, vector

from test_reader_export_pipeline import ACCT, FRIEND, PW, SELF, T0, build_shard, enc_db
from test_vector import FakeEmbedder

ACCT2 = "wxid_testcontact02_cd34"          # allowlist 里的合成账号目录
SELF2 = ACCT2.rsplit("_", 1)[0]             # 裸 wxid 由目录名派生，不另写一个字面量


def _build_account(wx, acct: str, texts: tuple[str, ...]) -> None:
    ds = wx / acct / "db_storage"
    enc_db(ds / "session" / "session.db", {
        "SessionTable": ("CREATE TABLE SessionTable (username TEXT)", [(FRIEND,)])})
    enc_db(ds / "contact" / "contact.db", {
        "name2id": ("CREATE TABLE name2id (username TEXT)", [(FRIEND,)]),
        "contact": ("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
                    "nick_name TEXT, delete_flag INTEGER)",
                    [(FRIEND, None, "张三", "zc", None)]),
    })
    build_shard(wx, acct, "message_0.db",
                {FRIEND: [(i, 1, 1, T0 + i, t, 0) for i, t in enumerate(texts, 1)]},
                [FRIEND])


def _env(tmp_path, monkeypatch, texts=("甲一", "乙二")):
    root = tmp_path / "wx"
    wx, home = root / "xwechat_files", root / "home"
    home.mkdir(parents=True, mode=0o700)
    _build_account(wx, ACCT, texts)
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(keys, "CACHE_FILE", home / "passphrase.json")
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    monkeypatch.setattr(tasks, "TASKS_FILE", home / "tasks.json")
    monkeypatch.setattr(vector, "MODEL_CACHE_DIR", home / "models")
    monkeypatch.setattr(private, "launch_agents_dir", lambda: home / "LaunchAgents")
    keys.save_cached_hex(SELF, PW.encode().hex())
    fake = account_mod.AccountStatus(running=True, current=ACCT, accounts=[ACCT], pid=1)
    monkeypatch.setattr(sync.account_mod, "status", lambda: fake)
    return SimpleNamespace(wx=wx, home=home)


def _count(table: str) -> int:
    with store.open() as con:
        return con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


# ---------------------------------------------------------------- 正常路径

def test_sync_exports_records_state_and_writes_a_safe_log(tmp_path, monkeypatch):
    env = _env(tmp_path, monkeypatch)
    res = sync.run_sync(ACCT, now=1000)
    assert res.status == "ok" and res.exported == 2
    assert _count("messages") == 2

    with store.open() as con:
        st = store.load_sync_state(con, ACCT)
        assert st["status"] == "ok"
        assert st["started_at"] == st["finished_at"] == 1000

    log = (private.HOME_DIR / "sync.log").read_text()
    rec = json.loads(log.splitlines()[0])
    assert rec["exported"] == 2 and rec["account"] == ACCT
    assert "甲一" not in log, "日志不许出现消息正文"
    assert str(env.wx) not in log, "日志不许出现源库路径"


def test_sync_records_terminal_state_before_releasing_lock_and_task_record(tmp_path, monkeypatch):
    """终态写入必须在 claim 与同步锁之内，否则 purge 可乘隙删库或覆盖 sync_state。"""
    _env(tmp_path, monkeypatch)
    seen = {}
    real_record = sync._record

    def probe(res, stats=None):
        seen["running"] = [t.get("kind") for t in tasks.running()]
        lock = private.HOME_DIR / sync.LOCK_NAME
        with open(lock, "a") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen["lock"] = "free"
                fcntl.flock(f, fcntl.LOCK_UN)
            except OSError:
                seen["lock"] = "held"
        return real_record(res, stats)

    monkeypatch.setattr(sync, "_record", probe)
    res = sync.run_sync(ACCT)
    assert res.status == "ok"
    assert "sync" in seen["running"]
    assert seen["lock"] == "held"


def test_a_second_sync_with_no_new_messages_reports_no_new(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    assert sync.run_sync(ACCT).status == "ok"
    res = sync.run_sync(ACCT)
    assert res.status == "no_new" and res.exported == 0


# ---------------------------------------------------------------- 可区分的失败

def test_wechat_not_running_is_distinct_and_creates_no_index(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.account_mod, "status",
                        lambda: account_mod.AccountStatus(False, None, [], None))
    res = sync.run_sync(None)
    assert res.status == "wechat_not_running"
    assert not store.DB_PATH.exists(), "失败的前置检查不许建库"


def test_missing_key_is_distinct(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    keys.CACHE_FILE.unlink()
    res = sync.run_sync(ACCT)
    assert res.status == "key_missing"
    assert "bootstrap" in (res.detail or ""), "详情要给出可执行的引导命令"


def test_source_unavailable_is_distinct(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)

    def boom(*a, **k):
        raise errors.DataNotFound("message/message_0.db 不存在")

    monkeypatch.setattr(sync.export, "run_export", boom)
    res = sync.run_sync(ACCT)
    assert res.status == "source_unavailable"


def _disk_free(monkeypatch, free: int | None) -> None:
    """桩磁盘可用空间；None = 探测本身失败。"""
    def usage(_path):
        if free is None:
            raise OSError("statvfs failed")
        return SimpleNamespace(total=1 << 40, used=0, free=free)
    monkeypatch.setattr(shutil, "disk_usage", usage)


@pytest.mark.parametrize("free", [0, 4096])
def test_disk_low_stops_before_writing(tmp_path, monkeypatch, free):
    _env(tmp_path, monkeypatch)
    _disk_free(monkeypatch, free)
    res = sync.run_sync(ACCT)
    assert res.status == "disk_low"
    assert not store.DB_PATH.exists()
    info = sync.diagnose(ACCT)
    assert info["disk"] == {"free_bytes": free}
    assert any("磁盘可用空间低于" in p for p in info["problems"])


@pytest.mark.parametrize("probe", ["fails", "no_capacity"])
def test_unknown_free_space_lets_sync_run(tmp_path, monkeypatch, probe):
    _env(tmp_path, monkeypatch)
    if probe == "fails":
        _disk_free(monkeypatch, None)
    else:                       # 不报容量的卷（部分 FUSE / 网络盘）：总量、可用都是 0，不是满了
        monkeypatch.setattr(shutil, "disk_usage",
                            lambda _path: SimpleNamespace(total=0, used=0, free=0))
    assert sync.run_sync(ACCT).status == "ok"
    info = sync.diagnose(ACCT)
    assert info["disk"] == {"free_bytes": None}
    assert not any("磁盘" in p for p in info["problems"])


def test_a_second_sync_process_is_refused(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    private.ensure_home_dirs()
    holder = open(private.HOME_DIR / sync.LOCK_NAME, "a")
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        res = sync.run_sync(ACCT)
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        holder.close()
    assert res.status == "concurrent"
    assert not store.DB_PATH.exists()


def test_a_crash_is_recorded_and_the_lock_is_released(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    real = sync.export.run_export

    def boom(*a, **k):
        raise RuntimeError("模拟崩溃")

    monkeypatch.setattr(sync.export, "run_export", boom)
    res = sync.run_sync(ACCT)
    assert res.status == "failed" and "RuntimeError" in (res.detail or "")

    monkeypatch.setattr(sync.export, "run_export", real)
    assert sync.run_sync(ACCT).status == "ok", "锁必须已释放，下一次能正常跑"


def test_vector_failure_is_partial_not_total(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    assert sync.run_sync(ACCT).ok, "先把消息导出，索引里才有可嵌入的行"
    con = vector.connect()
    try:
        vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    finally:
        con.close()
    # 制造一条脏行：否则「没有新行要嵌」时模型根本不会被加载，测不到向量阶段失败
    with store.open() as con:
        store.upsert_batch(con, [messages.make_row(
            account=ACCT, chat_md5=hashlib.md5(FRIEND.encode()).hexdigest(),
            chat_id=FRIEND, shard="message_0.db", local_id=1, ts=T0 + 1,
            msg_type=1, sender_id=None, sender_name=None, is_self=0,
            content="改过的正文", media_hint=None)])

    res = sync.run_sync(ACCT)       # 模型缓存为空 → 向量阶段失败，消息仍同步
    assert res.status == "vector_unavailable"
    assert "error" in (res.vector or {})
    assert _count("messages") == 2, "消息阶段已完成"
    with store.open() as con:
        assert store.load_sync_state(con, ACCT)["status"] == "vector_unavailable"


def test_vector_stage_sqlite_error_is_partial_success(tmp_path, monkeypatch):
    """向量阶段读索引时的裸 sqlite 错误：消息已经同步完，只算向量不可用。此前它一路穿到
    编排层兜底，整次同步被记成 `failed`。"""
    _env(tmp_path, monkeypatch)
    hit = []

    def broken(con):
        hit.append(1)
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(sync, "_vector_ready", broken)
    res = sync.run_sync(ACCT)
    assert hit, "注入的故障必须真的打到"
    assert res.status == "vector_unavailable" and res.exported == 2, res
    assert "本地检索库不可用" in res.vector["error"]


# ---------------------------------------------------------------- 诊断

def test_doctor_is_read_only_when_there_is_no_index(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    info = sync.diagnose(ACCT)
    assert info["index"]["exists"] is False
    assert not store.DB_PATH.exists(), "只读诊断不许建库"


def test_doctor_reports_schema_fts_watermarks_and_sync_state(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    sync.run_sync(ACCT)
    info = sync.diagnose(ACCT)
    assert info["schema"]["version"] == store.SCHEMA_VERSION
    assert info["schema"]["pending"] is False
    assert info["fts"]["messages"] == info["fts"]["indexed"] == 2
    assert info["fts"]["desync"] is False and info["fts"]["triggers_ok"] is True
    assert info["watermarks"]["accounts"] == 1
    assert info["dirty"]["pending"] == 0
    assert info["sync_state"]["status"] == "ok"
    assert info["permissions"]["private"] is True


def test_doctor_reports_the_decrypt_backend(tmp_path, monkeypatch):
    """Phase 02：回退到 CLI 后端而本机没有 sqlcipher 命令 = 什么都读不了，必须进 problems。"""
    _env(tmp_path, monkeypatch)
    monkeypatch.delenv("AGENT_WECHAT_DECRYPT", raising=False)
    assert sync.diagnose(ACCT)["decrypt"]["backend"] == "inproc"

    monkeypatch.setenv("AGENT_WECHAT_DECRYPT", "cli")
    real_which = sync.shutil.which
    monkeypatch.setattr(sync.shutil, "which",
                        lambda name: None if name == "sqlcipher" else real_which(name))
    info = sync.diagnose(ACCT)
    assert info["decrypt"] == {"backend": "cli", "sqlcipher_cli": False}
    assert any("sqlcipher" in p for p in info["problems"])


def test_doctor_flags_a_built_vector_index_without_the_semantic_extra(tmp_path, monkeypatch):
    """语义检索是可选安装项：没建索引时「没装」不算问题；建过了再没装，才是能力丢了。"""
    _env(tmp_path, monkeypatch)
    sync.run_sync(ACCT, skip_vector=True)
    monkeypatch.setattr(sync.vector, "semantic_installed", lambda: False)
    info = sync.diagnose(ACCT)
    assert info["vector"]["installed"] is False
    assert not any("semantic" in p for p in info["problems"])
    with store.open() as con:
        con.execute("CREATE TABLE IF NOT EXISTS vector_meta (model_id TEXT PRIMARY KEY, dim INTEGER,"
                    " built_at INTEGER, embedded INTEGER, skipped INTEGER)")
        con.execute("INSERT INTO vector_meta VALUES (?, 512, 0, 5, 0)", (sync.vector.MODEL_ID,))
    info = sync.diagnose(ACCT)
    assert any("--extra semantic" in p for p in info["problems"])


def test_doctor_flags_an_fts_desync(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    sync.run_sync(ACCT)
    with store.open() as con:
        con.execute("INSERT INTO messages_fts(messages_fts) VALUES('delete-all')")
        con.commit()
    info = sync.diagnose(ACCT)
    assert info["fts"]["desync"] is True
    assert any("FTS" in p for p in info["problems"])


def test_multi_account_state_is_isolated(tmp_path, monkeypatch):
    env = _env(tmp_path, monkeypatch)
    _build_account(env.wx, ACCT2, ("丙三",))
    keys.save_cached_hex(SELF2, PW.encode().hex())
    assert sync.run_sync(ACCT).ok
    info = sync.diagnose(ACCT2)
    assert info["sync_state"] is None, "另一个账号不该继承同步终态"
    with store.open() as con:
        assert store.load_sync_state(con, ACCT)["status"] == "ok"
        assert store.load_sync_state(con, ACCT2) is None


# ---------------------------------------------------------------- 日志清理 / 调度

def test_logs_clean_previews_then_removes_all_three(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    sync.run_sync(ACCT)
    for name in (sync.LOG_NAME, *sync.LAUNCHD_LOGS):
        (private.HOME_DIR / name).write_text("{}")
    preview = sync.clean_logs(yes=False)
    assert preview["would_remove"] == 3
    assert sync.log_path().exists(), "预览不许删"
    assert sync.clean_logs(yes=True)["removed"] == 3
    assert not any((private.HOME_DIR / n).exists() for n in (sync.LOG_NAME, *sync.LAUNCHD_LOGS))


def test_schedule_generates_installs_and_removes_without_launchctl(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)          # LAUNCH_AGENTS 已指到 tmp
    monkeypatch.setattr(sync.shutil, "which", lambda _n: "/opt/bin/agent-wechat")
    text = sync.launchd_plist(account=ACCT, interval_minutes=60)
    assert sync.LABEL in text and "<integer>3600</integer>" in text
    assert "RunAtLoad" in text and "<false/>" in text, "默认不随登录启动"

    dest = sync.schedule_install(account=ACCT, interval_minutes=60)
    assert dest.exists() and "StartInterval" in dest.read_text()
    cmds = sync.schedule_commands(ACCT)
    assert "bootstrap" in cmds["enable"] and "bootout" in cmds["disable"]

    assert sync.schedule_uninstall() is True
    assert not dest.exists()
    assert sync.schedule_uninstall() is False


# ---------------------------------------------------------------- 复审补充

def test_key_invalid_and_source_unreadable_are_distinguished(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)

    def bad_key(*a, **k):
        raise errors.DecryptError("sqlcipher 解密失败: bad key")

    monkeypatch.setattr(sync.export, "run_export", bad_key)
    assert sync.run_sync(ACCT).status == "key_invalid"

    def bad_source(*a, **k):
        raise errors.SourceUnreadable("无法快照微信数据库（只读复制失败）：message_0.db")

    monkeypatch.setattr(sync.export, "run_export", bad_source)
    assert sync.run_sync(ACCT).status == "source_unavailable"

    # 进程内后端的「页校验失败」= 快照撕裂，重试即可：不许报成 key_invalid（叫人重新 bootstrap）
    def torn(*a, **k):
        raise errors.SourceUnreadable("读取微信库时页校验失败（页无法解密或已损坏）")

    monkeypatch.setattr(sync.export, "run_export", torn)
    assert sync.run_sync(ACCT).status == "source_unavailable"


def test_a_transient_source_error_is_retried_within_the_same_round(tmp_path, monkeypatch):
    """页校验失败 / 快照期间主库被反复改写是瞬时的：此前要等下一轮（定时同步的下一个周期）。"""
    _env(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "SOURCE_RETRY_DELAY", 0)
    calls = []

    def torn_once(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise errors.SourceUnreadable("读取微信库时页校验失败（页无法解密或已损坏）")
        k["out"].rows += 3
        return k["out"]
    monkeypatch.setattr(sync.export, "run_export", torn_once)
    res = sync.run_sync(ACCT, skip_vector=True)
    assert (res.status, res.exported, len(calls)) == ("ok", 3, 2)

    def key_bad(*a, **k):
        calls.append(1)
        raise errors.DecryptError("sqlcipher 解密失败: bad key")
    calls.clear()
    monkeypatch.setattr(sync.export, "run_export", key_bad)
    assert sync.run_sync(ACCT).status == "key_invalid" and len(calls) == 1, "密钥问题不重试"


def test_an_explicit_unknown_account_is_not_reported_as_wechat_not_running(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    res = sync.run_sync("wxid_other")
    assert res.status == "account_not_found"


def test_a_too_small_interval_is_a_project_error():
    with pytest.raises(errors.SyncInputError):
        sync.launchd_plist(interval_minutes=1)


def test_a_real_sigkill_releases_the_lock(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    private.ensure_home_dirs()
    lock = private.HOME_DIR / sync.LOCK_NAME
    code = ("import fcntl,sys,time;"
            "f=open(sys.argv[1],'a');fcntl.flock(f,fcntl.LOCK_EX);"
            "print('ready',flush=True);time.sleep(60)")
    child = subprocess.Popen([sys.executable, "-c", code, str(lock)],
                             stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "ready"
        assert sync.run_sync(ACCT).status == "concurrent"
    finally:
        child.kill()
        child.wait()
    assert sync.run_sync(ACCT).ok, "SIGKILL 后锁必须随进程释放"


def test_degradations_reach_the_result_without_paths(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)

    class _Reader:
        _drift = (errors.SchemaDrift("roster", "contact/contact.db", "chat_room"),)
        _source_notes = ()
        audit_marks: dict = {}

        def __init__(self, acct):
            pass

        def iter_all(self, **kw):
            return iter(())

    real = sync.export.run_export
    monkeypatch.setattr(sync.export, "run_export",
                        lambda acct, **kw: real(acct, _reader_factory=_Reader, **kw))
    res = sync.run_sync(ACCT)
    assert res.degraded and res.degraded[0]["capability"] == "roster"
    assert all("contact.db" not in json.dumps(d) for d in res.degraded), "降级不带路径"


def test_concurrent_run_does_not_overwrite_the_last_real_state(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    assert sync.run_sync(ACCT).ok
    private.ensure_home_dirs()
    holder = open(private.HOME_DIR / sync.LOCK_NAME, "a")
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert sync.run_sync(ACCT).status == "concurrent"
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        holder.close()
    with store.open() as con:
        assert store.load_sync_state(con, ACCT)["status"] == "ok"


def test_sync_records_a_health_snapshot(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    res = sync.run_sync(ACCT)
    assert res.health is not None
    assert res.health["schema_version"] == store.SCHEMA_VERSION
    assert res.health["fts_desync"] is False
    with store.open() as con:
        stats = json.loads(store.load_sync_state(con, ACCT)["stats"])
        assert stats["health"]["dirty_pending"] == 0


def test_an_empty_model_cache_directory_is_not_reported_ready(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    vector.MODEL_CACHE_DIR.mkdir(parents=True, exist_ok=True)     # 空目录
    assert sync.diagnose(ACCT)["vector"]["model_cache"] is False


def test_schedule_commands_point_at_an_invocable_doctor(monkeypatch):
    """`schedule_commands()["inspect"]` 印给人抄的命令，参数必须真的被 `doctor` 接受。

    此前写的是 `agent-wechat doctor --json`，而 `doctor` 压根没有 `--json`（它本来就恒输出
    JSON）——用户照着抄得到 `unrecognized arguments`、退出码 2。

    **判据不能用 `cli.main(argv + ["--help"])`**：argparse 见到 `--help` 会抢先打印帮助并
    退出 0，未知参数根本不会被检查（实测：把 `--json` 改回去，那种写法照样绿）。这里直接
    比对子命令 parser 的合法选项集。
    """
    import argparse

    from agent_wechat import cli

    captured = {}

    def fake_parse_args(self, *a, **k):
        captured["p"] = self
        raise SystemExit(0)

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", fake_parse_args)
    with pytest.raises(SystemExit):
        cli.main([])

    root = captured["p"]
    sub = next(a for a in root._actions if isinstance(a, argparse._SubParsersAction))
    doctor = sub.choices["doctor"]
    legal = {o for a in doctor._actions for o in a.option_strings}

    cmd = sync.schedule_commands()["inspect"]
    argv = cmd.split()[1:]                       # 去掉 `agent-wechat`
    assert argv[0] == "doctor", cmd
    for tok in argv[1:]:
        assert tok in legal, (
            f"`{cmd}` 里的 `{tok}` 不被 `doctor` 接受；合法选项：{sorted(legal)}")


def test_tasks_running_sees_beyond_the_ten_item_display_window(tmp_path, monkeypatch):
    """`tasks.running()` 必须看到**全部**在跑的任务，而不是展示用的最近 10 条。

    `purge --chat` 的闸门用它判「有没有长任务在飞」。此前闸门调 `tasks.status()`——那个函数
    是给展示用的，只回最近 10 条：长任务被 10 条更新的任务挤出窗口后，闸门就失明了。
    改回 `status()` 或给它加 `[:10]`，本用例变红。
    """
    # `conftest` 的 autouse `_isolate_index_db` 已把 `TASKS_FILE` 指到本用例的 tmp_path，
    # 不必再 patch；`json` / `tasks` 也已在模块顶部导入。
    f = tasks.TASKS_FILE
    # 「long」开始得最早（started_at=1）才落在展示窗口外；当本进程从那时就在跑，免得按 pid
    # 复用的孤儿被收割（见 tasks._harvest）
    monkeypatch.setattr(tasks, "_PROCESS_STARTED_AT", 0)

    # `status()` 每次都会 `_load_locked()` 重读磁盘，所以夹具必须**落到文件里**。
    recs = {f"done{i}": {"task_id": f"done{i}", "status": "succeeded", "started_at": 1000 + i}
            for i in range(11)}                       # 11 条更新的、已结束的，占满窗口
    # 运行中的记录要过 `_harvest` 两道：pid 还活着、心跳不过期（否则被收割成 failed）。
    recs["long"] = {"task_id": "long", "status": "running", "started_at": 1,
                    "pid": os.getpid(), "updated_at": int(time.time())}
    f.write_text(json.dumps(recs), encoding="utf-8")

    shown = tasks.status()
    assert len(shown) == 10 and "long" not in {t["task_id"] for t in shown}, \
        "前提：status() 的 10 条窗口确实看不到它"

    running = tasks.running()
    assert [t["task_id"] for t in running] == ["long"], \
        "running() 必须读全量，不能被展示窗口截断"


def test_doctor_counts_tasks_with_the_same_reaper_as_get_task_status(tmp_path, monkeypatch):
    """pid 还活着、但心跳超过 24h 的 running 记录：`get_task_status` 收割成 failed，
    doctor 也必须这么数——此前 doctor 自己重写了判据（只看 pid），同一条任务两边说法相反。"""
    _env(tmp_path, monkeypatch)
    stale = int(time.time()) - tasks.STALE_RUNNING_SECONDS - 60
    tasks.TASKS_FILE.write_text(json.dumps({"t": {
        "task_id": "t", "status": "running", "pid": os.getpid(),
        "started_at": stale, "updated_at": stale}}), encoding="utf-8")
    assert sync.diagnose(ACCT)["tasks"] == {"running": 0, "failed": 1}


def test_doctor_does_not_call_the_reembed_queue_a_backlog_without_a_vector_index(
        tmp_path, monkeypatch):
    """没建向量索引时，自愈 / 改写照常往 `pending_reembed` 投递，但没有消费者——那不是积压。"""
    _env(tmp_path, monkeypatch)
    sync.run_sync(ACCT)
    with store.open() as con:
        con.execute("INSERT INTO pending_reembed(msg_key, changed_at, reason) "
                    "VALUES (?, 0, 'chat_id')", (f"{ACCT}|m|message_0.db|1",))
    info = sync.diagnose(ACCT)
    assert info["dirty"]["pending"] == 1, "统计照报"
    assert not any("积压" in p for p in info["problems"]), info["problems"]


# ---------------------------------------------------------------- 被中断

def _sync_state() -> dict:
    with store.open() as con:
        return store.load_sync_state(con, ACCT)


def test_an_interrupted_sync_is_recorded_and_doctor_says_so(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    assert sync.run_sync(ACCT).ok

    def interrupted(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(sync.export, "run_export", interrupted)
    with pytest.raises(KeyboardInterrupt):
        sync.run_sync(ACCT)
    assert _sync_state()["error"] == "被中断"
    problems = sync.diagnose(ACCT)["problems"]
    assert "上次同步不完整：被中断" in problems
    assert not any("跳过" in p for p in problems)


@pytest.mark.parametrize("stats, said", [
    ({"skipped_shards": ["message/message_1.db"]}, "有消息库被跳过"),
    ({}, "原因没有记下来，重跑一次同步"),
], ids=["skipped", "unknown"])
def test_doctor_names_skipped_stores_only_when_there_are_some(tmp_path, monkeypatch, stats, said):
    _env(tmp_path, monkeypatch)
    assert sync.run_sync(ACCT).ok
    with store.open() as con:
        store.record_sync_state(con, ACCT, started_at=1, finished_at=2, status="partial",
                                error=None, stats=json.dumps(stats))
        con.commit()
    assert f"上次同步不完整：{said}" in sync.diagnose(ACCT)["problems"]


# ---------------------------------------------------------------- 账号写错

BARE = ACCT.rsplit("_", 1)[0]               # 漏了目录名后缀，最常见的写错法


def _unknown(account: str) -> list[str]:
    return [p for p in sync.diagnose(account)["problems"] if p.startswith("账号目录不存在")]


def test_doctor_reports_an_account_it_has_never_heard_of(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    assert _unknown(BARE) == [f"账号目录不存在: {BARE}（已知: {[ACCT]}）"]     # 还没有索引
    assert sync.run_sync(ACCT).ok
    assert _unknown(BARE) == [f"账号目录不存在: {BARE}（已知: {[ACCT]}）"]
    assert _unknown(ACCT) == []


def test_doctor_accepts_an_account_that_only_the_index_knows(tmp_path, monkeypatch):
    env = _env(tmp_path, monkeypatch)
    assert sync.run_sync(ACCT).ok
    (env.wx / ACCT).rename(env.wx.parent / "moved")           # 本机目录没了，索引里还有
    assert _unknown(ACCT) == []
    assert _unknown(BARE), "正对照：索引里也没有的账号照报"


def test_doctor_does_not_call_an_account_unknown_when_it_cannot_look(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    store.DB_PATH.write_bytes(b"not a database" * 100)
    assert _unknown(BARE) == []
    store.DB_PATH.unlink()

    def unreadable():
        raise errors.DataNotFound("读不了微信数据目录")

    monkeypatch.setattr(private, "account_dirs", unreadable)
    assert _unknown(BARE) == []


def test_schedule_refuses_an_unknown_account_and_writes_nothing(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    monkeypatch.setattr(sync.shutil, "which", lambda _n: "/opt/bin/agent-wechat")
    with pytest.raises(errors.AccountNotFound):
        sync.launchd_plist(account=BARE)
    with pytest.raises(errors.AccountNotFound):
        sync.schedule_install(account=BARE)
    assert not private.launch_agents_dir().exists()
    assert not (private.HOME_DIR / sync.LAUNCHD_LOGS[0]).exists()
    assert sync.schedule_install(account=ACCT).exists()      # 正对照


@pytest.mark.parametrize("minutes", [525601, 10 ** 30])
def test_an_astronomical_interval_is_a_project_error(tmp_path, monkeypatch, minutes):
    _env(tmp_path, monkeypatch)
    with pytest.raises(errors.SyncInputError):
        sync.launchd_plist(interval_minutes=minutes)
    assert "<integer>31536000</integer>" in sync.launchd_plist(interval_minutes=525600)
