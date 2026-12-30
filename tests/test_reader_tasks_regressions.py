"""第三轮审查在 reader / tasks / purge / sync / decrypt 上确认的修复，每条一个修前会红的用例。

全部用合成数据与临时目录（conftest 把 HOME / 索引库 / 任务表 / 密钥缓存 / 模型目录都指到 tmp）。
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import plistlib

import pytest

from agent_wechat import (decrypt, errors, export, keys, mcp_server, private, purge, reader,
                          shard_hints, store, sync, tasks, usecases)
from helpers import acct_root, patch_atomic_failure
from test_chat_export import ACCT as EXPORT_ACCT
from test_msg_key_v10 import ACCT, T0, wx  # noqa: F401  （夹具）
from test_reader_export_pipeline import FRIEND, md5


def _call(name, args):
    r = asyncio.run(mcp_server.server.call_tool(name, {**args, "account": ACCT}))
    return json.loads(r.content[0].text)


# ---------- 1. 首页也按时间取：编号与时间顺序不一致时翻页不漏 ----------

def test_paging_does_not_lose_messages_when_local_id_and_time_disagree(wx):
    """local_id 1–5 的时间递增，local_id 6 是补同步进来的**旧**消息（时间最早）。
    修前首页按 local_id 取到 6/4/5，续读位置被 6 拉到最早，下一页为空，1–3 永远读不到。"""
    wx([(1, T0 + 100, "一"), (2, T0 + 200, "二"), (3, T0 + 300, "三"),
        (4, T0 + 400, "四"), (5, T0 + 500, "五"), (6, T0 + 50, "补同步的旧消息")])
    seen, before = [], None
    for _ in range(6):
        res = _call("get_recent_messages", {"contact": "张三", "limit": 3, "before_ts": before})
        seen += [m["content"] for g in res["messages"] for m in g["messages"]]
        if "next_before_ts" not in res:
            break
        before = res["next_before_ts"]
    assert sorted(seen) == sorted(["一", "二", "三", "四", "五", "补同步的旧消息"])
    assert len(seen) == 6                                  # 不重复


def test_first_page_is_the_newest_by_time_not_by_local_id(wx):
    wx([(1, T0 + 100, "一"), (2, T0 + 200, "二"), (3, T0 + 300, "三"), (4, T0 + 50, "旧")])
    r = reader.MessageReader(ACCT)
    assert [m.content for m in r.recent(FRIEND, limit=2)] == ["二", "三"]


# ---------- 2. create_time 为 NULL 的行不再让导出卡死 ----------

def test_a_null_create_time_is_exported_as_zero(wx):
    """源表的 create_time 可空。修前这一行让 `messages.ts NOT NULL` 约束失败，每轮导出都卡在
    同一处；`recent` 的排序也会在 None 与 int 之间抛 TypeError。"""
    wx([(1, None, "没有时间的消息"), (2, T0 + 5, "正常")])
    assert export.run_export(ACCT).rows == 2
    with store.open() as con:
        rows = con.execute("SELECT ts, content FROM messages ORDER BY ts").fetchall()
    assert [(r[0], r[1]) for r in rows] == [(0, "没有时间的消息"), (T0 + 5, "正常")]
    got = reader.MessageReader(ACCT).recent(FRIEND, limit=10)
    assert [m.ts for m in got] == [0, T0 + 5]


# ---------- 3. 提示缓存：畸形内容当作没有缓存 ----------

@pytest.mark.parametrize("body", [
    '{"version": 1, "entries": null}',
    '{"version": 1, "entries": 5}',
    '{"version": 1, "entries": [["a\\u0000b", "m", "d", 1]]}',
    '{"version": 1, "entries": [[1, 2, 3, 4], "x", {"a": 1}]}',
    '[1, 2, 3]',
    '{"version": 2, "entries": [["/x", "m", "d", 1]]}',
])
def test_a_malformed_hints_file_is_ignored(body):
    """修前 `{"entries": null}`、路径里带 NUL 的条目会从 `recent(before_ts=…)` 裸抛出去。"""
    private.HOME_DIR.mkdir(parents=True, exist_ok=True)
    shard_hints.path().write_text(body, encoding="utf-8")
    hints = shard_hints.ShardHints()
    hints.look(pathlib.Path("/x"), "m", 1)     # 不抛
    assert hints._below == {}


def test_forget_hints_drops_only_that_chat(tmp_path):
    private.HOME_DIR.mkdir(parents=True, exist_ok=True)   # 数据目录不在时 `flush` 不存（不建目录）
    shard = tmp_path / "message_0.db"
    shard.write_bytes(b"x")
    hints = shard_hints.ShardHints()
    # 此刻还没有文件：读盘这一下先做掉，后面问到的就只是内存里的
    hints.look(shard, "a" * 32, 1)
    hints.learn(hints.look(shard, "a" * 32, 100), 100)
    hints.learn(hints.look(shard, "b" * 32, 200), 200)
    hints.flush()
    hints.forget(["a" * 32])
    assert not hints.look(shard, "a" * 32, 0).empty
    assert hints.look(shard, "b" * 32, 200).empty
    kept = json.loads(shard_hints.path().read_text())["entries"]
    assert [e[1] for e in kept] == ["b" * 32]


def test_forget_hints_rewrites_an_unreadable_file_empty_with_a_fresh_epoch():
    """第九轮：读不出来时不再删文件（删掉 = 计数归 0，记着 0 的常驻进程会把被删会话的
    未存盘条目写回来），改写成空表 + 谁都没见过的计数。"""
    private.HOME_DIR.mkdir(parents=True, exist_ok=True)
    shard_hints.path().write_text("{ not json " + "a" * 32, encoding="utf-8")
    shard_hints.ShardHints().forget(["a" * 32])
    data = json.loads(shard_hints.path().read_text())
    assert data["entries"] == [] and data["epoch"] > 10**15


def test_purge_chat_drops_the_chats_hint_entries(wx):
    wx([(1, T0 + 1, "x")])
    export.run_export(ACCT)
    shard = private.message_shards(ACCT)[0]
    other = shard_hints.ShardHints()
    other.learn(other.look(shard, md5(FRIEND), float("inf")), 5)
    other.flush()
    assert md5(FRIEND) in shard_hints.path().read_text()
    plan = purge.plan_chat([{"account": ACCT, "chat_id": FRIEND}])
    purge.execute_chat(plan)
    assert md5(FRIEND) not in shard_hints.path().read_text()


# ---------- 4. 互斥的另一半：有销毁在跑时，写入方不入场 ----------

@pytest.mark.parametrize("purge_kind", ["purge", "purge_chat"])
def test_writers_refuse_to_start_while_a_purge_is_running(purge_kind):
    """修前只有 purge 查 `running()`；purge 通过检查之后才登记的导出 / 同步照样写回产物。"""
    with tasks.claim(purge_kind):
        with pytest.raises(errors.TaskBusy, match="正在销毁"):
            with tasks.claim("media_export", chat_id="wxid_otherchat"):
                pass
        with pytest.raises(errors.TaskBusy, match="正在销毁"):
            tasks.start("export", lambda tid: 0, account="a")
        with pytest.raises(errors.TaskBusy):
            usecases.chat_index(account="acct") if (private.HOME_DIR / "media").exists() \
                else tasks.claim("chat_index").__enter__()
    # 销毁结束后照常入场
    with tasks.claim("media_export"):
        pass


def test_two_purges_do_not_block_each_other_at_registration():
    """销毁类自己不受这条约束：两个 purge 之间由各自的 `running()` 检查互斥。"""
    with tasks.claim("purge_chat"), tasks.claim("purge"):
        pass


def test_sync_reports_concurrent_and_writes_nothing_while_a_purge_runs(wx):
    """有销毁在跑：同步本轮不开始，也不把终态写进索引库（那正是 purge 在删的东西）。"""
    wx([(1, T0 + 1, "x")])
    with tasks.claim("purge"):
        res = sync.run_sync(ACCT)
    assert res.status == sync.CONCURRENT and "销毁" in (res.detail or "")
    assert not store.DB_PATH.exists(), "被拒的同步把索引库建出来了"


# ---------- 5. 定时同步带上自定义数据目录 ----------

def test_launchd_plist_carries_a_custom_home(monkeypatch, tmp_path):
    """修前 plist 不带 AGENT_WECHAT_HOME：定时任务同步进默认目录，日志却指着自定义目录。"""
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "custom-home")
    d = plistlib.loads(sync.launchd_plist().encode())
    assert d["EnvironmentVariables"] == {"AGENT_WECHAT_HOME": str(tmp_path / "custom-home")}
    assert d["StandardOutPath"].startswith(str(tmp_path / "custom-home"))


def test_launchd_plist_for_the_default_home_is_unchanged(monkeypatch, tmp_path):
    # 家目录换成临时的：生成 plist 前要过位置闸门，它会列数据目录——不许列到用户真实的那个
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / ".agent-wechat")
    assert "EnvironmentVariables" not in plistlib.loads(sync.launchd_plist().encode())


# ---------- 6. `purge --all` 只删看起来像数据目录的目录 ----------

def _home(*names: str):
    home = private.HOME_DIR
    home.mkdir(parents=True, exist_ok=True)
    for n in names:
        if n.endswith("/"):
            (home / n.rstrip("/")).mkdir()
        else:
            # tasks.json 写成合法的空注册表：内容随意的桩会被当成「读不出来」，销毁类 fail closed
            (home / n).write_text("{}" if n == "tasks.json" else "x")
    return home


def test_purge_all_refuses_a_directory_that_is_not_ours():
    """`AGENT_WECHAT_HOME` 被误设成别的真实目录：里面有内容、却没有任何本工具的文件。"""
    home = _home("thesis.docx", "photos/")
    with pytest.raises(errors.PurgeRefused, match="看起来不是数据目录"):
        purge.plan(frozenset(), all_=True)
    # 执行侧同样拒绝（plan 之后目录被换掉的情形）
    fake = purge.PurgePlan(all_=True, items=(), loose=())
    with pytest.raises(errors.PurgeRefused, match="看起来不是数据目录"):
        purge.execute(fake)
    assert (home / "thesis.docx").exists() and (home / "photos").is_dir()


@pytest.mark.parametrize("names", [
    (),                                           # 空目录：幂等
    ("tasks.json", "stray.txt"),                  # 有本工具的文件型产物
    ("index.db",),
])
def test_purge_all_accepts_our_data_directory(names, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", private.HOME_DIR / "index.db")
    monkeypatch.setattr(tasks, "TASKS_FILE", private.HOME_DIR / "tasks.json")
    monkeypatch.setattr(purge, "_run", lambda *a, **k: type(
        "R", (), {"stdout": "", "stderr": "", "returncode": 0})())
    home = _home(*names)
    p = purge.plan(frozenset(), all_=True)
    rep = purge.execute(p)
    assert not home.exists() and rep.home_removed is True


@pytest.mark.parametrize("names", [
    ("media/", "models/"),                        # 只剩通用目录型产物不再放行
    ("media/", "tmp/"),
])
def test_purge_all_refuses_generic_dirs_only(names, monkeypatch):
    home = _home(*names)
    with pytest.raises(errors.PurgeRefused, match="看起来不是数据目录"):
        purge.plan(frozenset(), all_=True)
    assert home.exists(), "拒绝时不得删除任何目录"
    with pytest.raises(errors.PurgeRefused, match="看起来不是数据目录"):
        purge.execute(purge.PurgePlan(all_=True, items=(), loose=()))


def test_named_scopes_are_not_subject_to_the_lookalike_gate(monkeypatch):
    """具名范围只删自己的产物，不需要这道闸。"""
    monkeypatch.setattr(purge, "_run", lambda *a, **k: type(
        "R", (), {"stdout": "", "stderr": "", "returncode": 0})())
    home = _home("thesis.docx", "tmp/")
    purge.execute(purge.plan(frozenset({"tmp"})))
    assert (home / "thesis.docx").exists() and not (home / "tmp").exists()


def test_a_mid_delete_oserror_is_not_retried_without_the_claim(monkeypatch):
    """修前 try 包住整个删除过程：删到一半抛 OSError，会在没有 claim 的情况下整个再跑一遍。"""
    _home("tasks.json")
    calls = []

    def boom(plan, own, **kw):
        calls.append(own)
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(purge, "_execute_locked", boom)
    with pytest.raises(errors.PurgeRefused, match="销毁中途出错"):
        purge.execute(purge.PurgePlan(all_=False, items=(), loose=()))
    assert len(calls) == 1 and calls[0] is not None


# ---------- 7. 密钥缓存的留底副本与锁文件随 `--keys` 一起删 ----------

def test_purge_keys_removes_the_corrupt_copy_and_the_lock(monkeypatch):
    """`passphrase.json.corrupt` 装着密钥：只删缓存本体会把它留在盘上。"""
    monkeypatch.setattr(purge, "_run", lambda *a, **k: type(
        "R", (), {"stdout": "", "stderr": "", "returncode": 0})())
    private.HOME_DIR.mkdir(parents=True, exist_ok=True)
    keys.CACHE_FILE.write_text("{ broken", encoding="utf-8")
    keys.save_cached_hex("wxid_otheracct", "ab" * 32)
    assert keys.corrupt_copy().exists() and keys.lock_file().exists()
    purge.execute(purge.plan(frozenset({"keys"})))
    assert not keys.CACHE_FILE.exists()
    assert not keys.corrupt_copy().exists() and not keys.lock_file().exists()


# ---------- 8. 陈旧明文目录：pid 被复用也要清 ----------

def test_stale_tempdir_of_a_reused_pid_is_swept(monkeypatch):
    """原进程被杀、pid 给了无关进程：只看死活的话这份明文永远没人清。"""
    decrypt.ensure_home_dirs()
    other = os.getpid() + 1
    d = decrypt.tmp_dir() / f"awdec-{other}-abc"
    d.mkdir()
    (d / "plain.db").write_bytes(b"secret")
    monkeypatch.setattr(private, "pid_alive", lambda pid: True)
    monkeypatch.setattr(private, "pid_started_after", lambda pid, ts: False)
    assert decrypt.sweep_stale_tempdirs() == 0 and d.exists()      # 判不出来：留着
    monkeypatch.setattr(private, "pid_started_after", lambda pid, ts: True)
    assert decrypt.sweep_stale_tempdirs() == 1 and not d.exists()


def test_own_tempdir_is_never_swept(monkeypatch):
    decrypt.ensure_home_dirs()
    d = decrypt.tmp_dir() / f"awdec-{os.getpid()}-mine"
    d.mkdir()
    monkeypatch.setattr(private, "pid_started_after", lambda pid, ts: True)
    assert decrypt.sweep_stale_tempdirs() == 0 and d.exists()


# ---------- 9. chat index：目录读不了是单行错误 ----------

def _two_exported_chats(tmp_path, monkeypatch) -> tuple[pathlib.Path, pathlib.Path]:
    """`out` 下两个会话页，返回 (out, 其中一个会话的目录)。"""
    from agent_wechat import account as acc_mod
    monkeypatch.setattr(acc_mod, "resolve_account", lambda a: a)
    out = tmp_path / "out"
    for name in ("a" * 32, "b" * 32):
        page = acct_root(out, "acct") / name / "chat" / "index.html"
        page.parent.mkdir(parents=True)
        page.write_text("会话页", encoding="utf-8")
    return out, acct_root(out, "acct") / ("a" * 32)


@pytest.mark.parametrize("which", ["account", "chat"])
@pytest.mark.parametrize("mode", [0o000, 0o600], ids=oct)
def test_chat_index_names_a_directory_it_cannot_enter(tmp_path, monkeypatch, which, mode):
    """账号目录或其中一个会话的目录进不去：报错。悄悄少列它（或答「没有已导出的会话」），人会以为没导出过。"""
    if os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制")
    out, chat = _two_exported_chats(tmp_path, monkeypatch)
    locked = chat if which == "chat" else chat.parent
    locked.chmod(mode)
    try:
        with pytest.raises(errors.MediaOutputError, match="读不了导出目录") as ei:
            usecases.chat_index(out_dir=str(out), account="acct")
        assert "权限" in ei.value.hint
    finally:
        locked.chmod(0o700)
    assert usecases.chat_index(out_dir=str(out), account="acct").chats == 2       # 正对照


def test_chat_index_lists_a_chat_whose_directory_cannot_be_listed(tmp_path, monkeypatch):
    """会话目录进得去、只是列不出名字（0300）：页面够得着就照样列。3.12 的 `glob` 会漏掉它，3.13 起不漏。"""
    out, chat = _two_exported_chats(tmp_path, monkeypatch)
    chat.chmod(0o300)
    try:
        assert usecases.chat_index(out_dir=str(out), account="acct").chats == 2
    finally:
        chat.chmod(0o700)


def test_chat_index_counts_only_real_chat_pages(tmp_path, monkeypatch):
    """只导过媒体的会话、只有外部文件的目录、名字不是会话 md5 的目录都不列；只有别的账号导出过时答没有，不报错。"""
    out, chat = _two_exported_chats(tmp_path, monkeypatch)
    (chat.parent / ("c" * 32) / "image").mkdir(parents=True)
    for rel in ("d" * 32 + "/chat/index.txt", "notes/chat/index.html"):
        p = chat.parent / rel
        p.parent.mkdir(parents=True)
        p.write_text("外部文件", encoding="utf-8")
    assert usecases.chat_index(out_dir=str(out), account="acct").chats == 2
    assert usecases.chat_index(out_dir=str(out), account="other").chats == 0


# ---------- 10. 会话导出：写失败不许是成功 ----------

def _export_env(monkeypatch, tmp_path):
    """最小的会话导出环境：合成 contact.db + 索引里一条消息（同 test_chat_export）。"""
    import test_chat_export as tce
    tce.build_chat_wx(tmp_path, monkeypatch)
    with store.open() as con:
        tce._seed(con)
    return tmp_path / "media"


def _fail_writes(monkeypatch, suffixes):
    patch_atomic_failure(
        monkeypatch,
        lambda p: any(p.name.startswith(f"index.{s}.") for s in suffixes),
        exc=lambda: OSError(28, "No space left on device"))


def test_chat_export_reports_the_formats_it_could_not_write(monkeypatch, tmp_path):
    out = _export_env(monkeypatch, tmp_path)
    _fail_writes(monkeypatch, ["md"])
    res = usecases.chat_export("wxid_testacct02", out_dir=str(out), account=EXPORT_ACCT)
    assert res.missing == ("md",) and len(res.files) == 1


def test_mcp_export_chat_is_an_error_when_nothing_was_written(monkeypatch, tmp_path):
    """修前磁盘满时 MCP 回 `files: []` 的成功信封（CLI 同一情况退 1）。"""
    out = _export_env(monkeypatch, tmp_path)
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)          # out 在数据目录之下：过 MCP 的放行
    _fail_writes(monkeypatch, ["html", "md"])
    r = asyncio.run(mcp_server.server.call_tool(
        "export_chat", {"contact": "wxid_testacct02", "out_dir": str(out),
                        "account": EXPORT_ACCT}))
    res = json.loads(r.content[0].text)
    assert "index.html" in res["error"] and "index.md" in res["error"]
    assert "磁盘空间" in res["hint"] and "files" not in res


def test_mcp_export_chat_names_a_partially_failed_format(monkeypatch, tmp_path):
    out = _export_env(monkeypatch, tmp_path)
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)
    _fail_writes(monkeypatch, ["md"])
    r = asyncio.run(mcp_server.server.call_tool(
        "export_chat", {"contact": "wxid_testacct02", "out_dir": str(out),
                        "account": EXPORT_ACCT}))
    res = json.loads(r.content[0].text)
    assert res["missing"] == ["md"] and len(res["files"]) == 1 and "index.md" in res["hint"]


# ---------- 11. CLI 的导出与向量构建也登记在飞任务 ----------

def test_cli_export_refuses_while_a_purge_is_running(wx, capsys):
    """修前 CLI `export` 不登记任务：purge 看不见它，它也不知道有 purge 在跑。"""
    from agent_wechat import cli
    wx([(1, T0 + 1, "x")])
    with tasks.claim("purge"):
        with pytest.raises(SystemExit) as ei:
            cli.main(["export", "--account", ACCT])
    assert ei.value.code == 1 and "正在销毁" in capsys.readouterr().err
    assert not store.DB_PATH.exists()


def test_purge_sees_a_running_cli_export(wx, monkeypatch):
    from agent_wechat import cli
    wx([(1, T0 + 1, "x")])
    seen = []

    def spy(*a, **k):
        seen.extend(t.get("kind") for t in tasks.running())
        return export.ExportResult()

    monkeypatch.setattr(export, "run_export", spy)
    with pytest.raises(SystemExit):
        cli.main(["export", "--account", ACCT])
    assert seen == ["cli_export"] and tasks.running() == []


# ---------- 12. 回填与朋友圈导出也登记在飞任务 ----------

@pytest.mark.parametrize("call", [
    lambda: usecases.appmsg_rebuild_parts(account="acct"),
    lambda: usecases.msgextra_rebuild(account="acct"),
    lambda: usecases.media_rebuild_refs(account="acct"),
    lambda: usecases.moments_export(account="acct"),
])
def test_rebuilds_and_moments_export_refuse_while_a_purge_is_running(call):
    """修前这几个写入方不登记：`purge --all` / `--index` 删完之后它们照样把库或导出物写回来。"""
    with tasks.claim("purge"):
        with pytest.raises(errors.TaskBusy, match="正在销毁"):
            call()
    assert not store.DB_PATH.exists()
