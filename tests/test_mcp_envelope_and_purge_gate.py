"""第九轮修复的回归测试：MCP 参数校验信封与终态补写、无索引 purge --chat 闸门、sudo 引导提示、
schedule install 顺序、翻页提示计数、purge --all 先改名再删、引用原文判定。"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import types

import pytest

from agent_wechat import (appmsg, bootstrap, cli, errors, keys, private, purge, shard_hints, store,
                          strictfs, sync, tasks, vector, webui)


def _redirect(home: pathlib.Path, monkeypatch) -> pathlib.Path:
    """purge 会碰的路径全部跟着 `home` 走。"""
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(keys, "CACHE_FILE", home / "passphrase.json")
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    monkeypatch.setattr(tasks, "TASKS_FILE", home / "tasks.json")
    monkeypatch.setattr(vector, "MODEL_CACHE_DIR", home / "models")
    return home


# ---------- MCP：参数校验错误走 {error, hint}；调用入口补写任务终态 ----------

def _call(name: str, args: dict):
    from agent_wechat import mcp_server
    return asyncio.run(mcp_server.server.call_tool(name, args))


def test_mcp_validation_errors_use_the_project_envelope():
    res = _call("get_recent_messages", {"contact": 1, "limit": "x"})
    payload = json.loads(res.content[0].text)
    assert payload == {"error": "参数不合法：contact：应为字符串；limit：应为整数",
                       "hint": "按工具 inputSchema 修正参数后重试"}
    assert res.structured_content is None          # 文本块已含全部信息，不再双发


def test_mcp_missing_required_argument_is_named():
    payload = json.loads(_call("get_recent_messages", {}).content[0].text)
    assert payload["error"] == "参数不合法：contact：缺少必填参数"


@pytest.mark.parametrize("name, args, bad", [
    ("export_full_history", {"chat": "张三"}, "chat"),
    ("build_vector_index", {"acount": "x", "rebuild": True}, "acount"),
])
def test_mcp_unknown_argument_is_refused_before_the_use_case(monkeypatch, name, args, bad):
    """参数名写错被静默丢掉时，范围随之扩大：导出变成全部会话、重建变成全部账号。"""
    calls = _spy_wide_usecases(monkeypatch)
    payload = json.loads(_call(name, args).content[0].text)
    assert payload["error"] == f"参数不合法：{bad}：不认识的参数"
    assert "account" in payload["hint"]
    assert calls == []


def test_mcp_every_unknown_argument_is_listed_and_known_ones_reach_the_use_case(monkeypatch):
    calls = _spy_wide_usecases(monkeypatch)
    payload = json.loads(_call("build_vector_index", {"acount": "x", "force": True}).content[0].text)
    assert payload["error"] == "参数不合法：acount：不认识的参数；force：不认识的参数"
    assert payload["hint"].endswith("rebuild、account")
    assert calls == []
    _call("build_vector_index", {"account": "x", "rebuild": True})          # 正对照
    _call("export_full_history", {"contact": "张三"})
    assert [c[0] for c in calls] == ["build_vector_index", "export_history"]


def _spy_wide_usecases(monkeypatch) -> list:
    from agent_wechat import usecases
    calls: list = []
    for name in ("build_vector_index", "export_history"):
        monkeypatch.setattr(usecases, name,
                            lambda *a, _n=name, **k: (calls.append((_n, a, k)), {})[1])
    return calls


def test_mcp_unknown_tool_still_raises():
    from mcp.server.mcpserver.exceptions import ToolError
    with pytest.raises(ToolError):
        _call("no_such_tool", {})


def test_mcp_call_flushes_unsaved_task_states(monkeypatch):
    calls = []
    monkeypatch.setattr(tasks, "flush_unsaved", lambda: calls.append(1))
    _call("get_recent_messages", {})                  # 校验失败、根本进不了工具函数也补写
    assert calls == [1]


# ---------- 无索引的 purge --chat：在飞任务闸门 ----------

SOMEONE = {"account": "wxid_testacct01_ab12", "chat_id": "someone"}


def test_purge_without_index_does_nothing_without_a_home(tmp_path, monkeypatch):
    home = _redirect(tmp_path / "home", monkeypatch)
    purge.destroy_chat_without_index([SOMEONE])
    assert not home.exists(), "数据目录不在时不许把它建出来"


def test_purge_without_index_refuses_while_a_writer_runs(tmp_path, monkeypatch):
    home = _redirect(tmp_path / "home", monkeypatch)
    home.mkdir()
    with tasks.claim("sync", account="x"):
        with pytest.raises(errors.PurgeRefused, match="有长任务正在运行"):
            purge.destroy_chat_without_index([SOMEONE])


# ---------- bootstrap：打印密钥绝对路径，sudo 下不在调用者 home 时提醒 ----------

def _verified() -> bootstrap.BootstrapProgress:
    return bootstrap.BootstrapProgress("verified", ok_libs=3, total_libs=3)


def test_bootstrap_warns_when_the_cache_is_outside_the_sudo_callers_home(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(keys, "CACHE_FILE", pathlib.Path("/var/root/.agent-wechat/passphrase.json"))
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_USER", "someone")
    monkeypatch.setattr(cli.pwd, "getpwnam",
                        lambda _u: types.SimpleNamespace(pw_dir=str(tmp_path / "someone")))
    cli._render_bootstrap(_verified())
    out = capsys.readouterr().out
    assert "/var/root/.agent-wechat/passphrase.json" in out
    assert "sudo 不会传递你 shell 里的 AGENT_WECHAT_HOME" in out


def test_bootstrap_does_not_warn_inside_the_callers_home(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(keys, "CACHE_FILE", tmp_path / "someone" / ".agent-wechat" / "p.json")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_USER", "someone")
    monkeypatch.setattr(cli.pwd, "getpwnam",
                        lambda _u: types.SimpleNamespace(pw_dir=str(tmp_path / "someone")))
    cli._render_bootstrap(_verified())
    assert "⚠️" not in capsys.readouterr().out


def test_bootstrap_prints_an_absolute_path_for_a_relative_home(monkeypatch, capsys):
    monkeypatch.setattr(keys, "CACHE_FILE", pathlib.Path("rel/passphrase.json"))
    monkeypatch.delenv("SUDO_USER", raising=False)
    cli._render_bootstrap(_verified())
    assert str(pathlib.Path.cwd() / "rel" / "passphrase.json") in capsys.readouterr().out


# ---------- schedule install：先校验再建目录；/api/status 不再带废字段 ----------

def test_schedule_install_refusal_leaves_no_launch_agents_dir(tmp_path, monkeypatch):
    la = tmp_path / "Library" / "LaunchAgents"
    monkeypatch.setattr(private, "launch_agents_dir", lambda: la)
    monkeypatch.setattr(private, "HOME_DIR", pathlib.Path("relative-home"))
    with pytest.raises(errors.PrivateArtifactRefused, match="绝对路径"):
        sync.schedule_install()
    assert not la.exists() and not la.parent.exists()


def test_status_has_no_csrf_field(monkeypatch):
    monkeypatch.setattr(webui.account_mod, "status",
                        lambda: types.SimpleNamespace(running=False, current=None))
    assert "csrf_required_for_post" not in webui._status()


# ---------- 翻页提示：计数不归零 ----------

_SHARD = pathlib.Path("/x/message_0.db")      # 不存在的分片：签名稳定，读盘时不会被读回来


def _learn(hints, md5: str, below: float) -> None:
    """记一条提示（`before=inf`：看最近消息那种，没有时间上界）。"""
    hints.learn(hints.look(_SHARD, md5, float("inf")), below)


def test_forget_on_a_missing_file_writes_a_fresh_epoch():
    """文件不在时也落一个新计数：否则「不在」= 0，与常驻进程记着的初始 0 相等。"""
    private.HOME_DIR.mkdir(parents=True)
    shard_hints.ShardHints().forget(["a" * 32])
    data = json.loads(shard_hints.path().read_text())
    assert data["entries"] == [] and data["epoch"] > 10**15


def test_unsaved_entries_of_a_purged_chat_are_not_written_back_when_no_file_existed():
    private.HOME_DIR.mkdir(parents=True)
    victim = "b" * 32
    resident = shard_hints.ShardHints()
    _learn(resident, victim, 5)          # 常驻进程学到、还没存盘（从没见过文件：记的计数是 0）
    shard_hints.ShardHints().forget([victim])         # 另一个进程 purge --chat
    resident.flush()
    assert victim not in shard_hints.path().read_text()
    assert not resident.look(_SHARD, victim, 0).empty


def test_save_hints_on_a_malformed_file_drops_unsaved_and_resets():
    private.HOME_DIR.mkdir(parents=True)
    shard_hints.path().write_text("{ broken")
    hints = shard_hints.ShardHints()
    _learn(hints, "c" * 32, 5)
    hints.flush()
    data = json.loads(shard_hints.path().read_text())
    assert data["entries"] == [] and data["epoch"] > 10**15
    assert not hints.look(_SHARD, "c" * 32, 0).empty


# ---------- purge --all：先改名再删；遗留目录 ----------

def test_purge_all_renames_aside_before_deleting(tmp_path, monkeypatch):
    home = _redirect(tmp_path / "home", monkeypatch)
    home.mkdir()
    (home / "index.db").write_bytes(b"x")
    seen = []
    real_scandir = os.scandir

    def spy(path=".", *a, **kw):
        if isinstance(path, int):
            seen.append(sorted(p.name for p in tmp_path.iterdir()))
        return real_scandir(path, *a, **kw)

    monkeypatch.setattr(os, "scandir", spy)
    rep = purge.execute(purge.plan(frozenset(), all_=True))
    assert seen and "home" not in seen[0] and any(n.startswith("home.purging-") for n in seen[0])
    assert rep.home_removed and not rep.failed
    assert sorted(p.name for p in tmp_path.iterdir()) == []


def test_purge_all_renames_back_when_the_directory_was_swapped(tmp_path, monkeypatch):
    home = _redirect(tmp_path / "home", monkeypatch)
    home.mkdir()
    (home / "index.db").write_bytes(b"x")
    monkeypatch.setattr(os, "fstat",
                        lambda fd: types.SimpleNamespace(st_dev=-1, st_ino=-1,
                                                         st_uid=os.geteuid()))
    rep = purge.execute(purge.plan(frozenset(), all_=True))
    assert any("被替换" in why for _, why in rep.failed)
    assert (home / "index.db").exists(), "身份不符时一个字节都不删"
    assert not list(tmp_path.glob("home.purging-*")), "改名出去的要改回来"


def test_purge_all_clears_an_interrupted_leftover(tmp_path, monkeypatch, capsys):
    home = _redirect(tmp_path / "home", monkeypatch)
    home.mkdir()
    (home / "index.db").write_bytes(b"x")
    left = tmp_path / "home.purging-1-2"
    (left / "media").mkdir(parents=True)
    (left / "tasks.json").write_text("{}")
    p = purge.plan(frozenset(), all_=True)
    assert p.leftovers == (left,)
    cli._render_plan(p, None, None)
    assert "上次 --all 中途被打断留下的改名目录" in capsys.readouterr().out
    rep = purge.execute(p)
    assert left in rep.removed and not left.exists()
    assert not purge.verify(p).not_removed


def test_purge_all_keeps_a_leftover_that_does_not_look_like_ours(tmp_path, monkeypatch):
    home = _redirect(tmp_path / "home", monkeypatch)
    home.mkdir()
    (home / "index.db").write_bytes(b"x")
    left = tmp_path / "home.purging-9"
    left.mkdir()
    (left / "thesis.docx").write_bytes(b"precious")
    rep = purge.execute(purge.plan(frozenset(), all_=True))
    assert (left / "thesis.docx").exists()
    assert any(p == left and "不是本工具的数据目录" in why for p, why in rep.failed)


def test_a_symlink_named_like_a_leftover_is_ignored(tmp_path, monkeypatch):
    home = _redirect(tmp_path / "home", monkeypatch)
    home.mkdir()
    target = tmp_path / "elsewhere"
    target.mkdir()
    (tmp_path / "home.purging-7").symlink_to(target)
    assert purge.plan(frozenset(), all_=True).leftovers == ()


def test_verify_reports_an_undeleted_leftover(tmp_path, monkeypatch):
    home = _redirect(tmp_path / "home", monkeypatch)
    home.mkdir()
    p = purge.plan(frozenset(), all_=True)
    left = tmp_path / "home.purging-5"
    left.mkdir()
    assert left in purge.verify(p).not_removed


# ---------- 引用原文判定 ----------

@pytest.mark.parametrize("raw", [
    "﻿<msg><img/></msg>",
    "​&lt;msg&gt;",
    "&#60;msg&#62;",
    "&#x3C;msg&#x3E;",
    "看这个 <msg><img aeskey=\"k\"/></msg>",
    "前缀 cdnthumburl=http://x",
])
def test_quote_of_a_system_or_untyped_message_hides_xml_and_credentials(raw):
    import xml.etree.ElementTree as ET
    ref = ET.fromstring("<refermsg><type>10000</type><content/></refermsg>")
    ref.find("content").text = raw
    assert appmsg._quote_content(ref) != raw


def test_plain_system_text_is_still_given_verbatim():
    import xml.etree.ElementTree as ET
    ref = ET.fromstring("<refermsg><type>10000</type><content>引用内容已撤回</content></refermsg>")
    assert appmsg._quote_content(ref) == "引用内容已撤回"


# ---------- 回归审查：存储 / 检索 ----------

def _tomb_db(tmp_path):
    import sqlite3
    con = sqlite3.connect(":memory:")
    con.execute(f"ATTACH '{tmp_path / 'ex.db'}' AS exclusions")
    con.execute("CREATE TABLE exclusions.excluded (msg_key TEXT PRIMARY KEY, account TEXT, "
                "chat_md5 TEXT, excluded_at INTEGER)")
    return con


def test_tombstone_filter_prefilters_by_chat(tmp_path):
    from agent_wechat import readable
    con = _tomb_db(tmp_path)
    assert readable.tombstones(con, "acct") == ""
    md5 = "0" * 31 + "a"
    con.execute("INSERT INTO exclusions.excluded VALUES ('k', 'acct', ?, 0)", (md5,))
    cond = readable.tombstones(con, "acct")
    assert cond.startswith(f"(m.chat_md5 NOT IN ('{md5}') OR NOT EXISTS")


def test_tombstone_filter_falls_back_for_odd_md5s(tmp_path):
    from agent_wechat import readable
    con = _tomb_db(tmp_path)
    con.execute("INSERT INTO exclusions.excluded VALUES ('k', 'acct', 'x'' OR 1=1 --', 0)")
    assert readable.tombstones(con, "acct") == readable.not_tombstoned("m")


def test_derived_search_translates_a_broken_exclusions_probe(monkeypatch):
    import sqlite3

    from agent_wechat import derived, readable
    private.HOME_DIR.mkdir(parents=True)
    with store.open():
        pass
    hit = []

    def boom(*_a, **_kw):
        hit.append(True)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(readable, "tombstones", boom)
    with pytest.raises(errors.IndexUnavailable):
        derived.search_derived("hello", account="acct")
    assert hit


def test_an_index_without_tables_is_index_missing():
    import sqlite3
    exc = store.index_unavailable(sqlite3.OperationalError("no such table: messages"))
    assert isinstance(exc, errors.IndexMissing)
    other = store.index_unavailable(sqlite3.OperationalError("no such table: media_refs"))
    assert not isinstance(other, errors.IndexMissing)


def test_msg_keys_with_huge_leading_zero_runs_do_not_raise():
    from agent_wechat import messages
    assert messages.split_short_key("abcdef01:" + "0" * 5000 + ":1") == ("abcdef01", 0, 1)
    k = messages.split_key("a|b|c|" + "0" * 5000 + "7|-" + "0" * 5000 + "5")
    assert k is not None and k.local_id == 7 and k.create_time == -5


# ---------- 回归审查：web UI 前端 ----------

def test_frontend_takes_the_token_on_hashchange_and_tolerates_storage_errors():
    js = webui._APP_JS
    assert "addEventListener('hashchange'" in js
    assert "try { token = sessionStorage.getItem('aw_token'); } catch" in js
    # 畸形 fragment：只取合法前缀，且不论取没取到都抹掉地址栏
    assert "/^#token=([A-Za-z0-9_-]+)/" in js and "([A-Za-z0-9_-]+)$/" not in js


# ---------- 回归审查：翻页提示 / 任务补写 / 系统目录判定 ----------

def test_hints_are_not_written_into_the_wechat_container(monkeypatch):
    private.HOME_DIR.mkdir(parents=True)
    monkeypatch.setattr(private, "_write_gate_refuses", lambda _p: True)
    hints = shard_hints.ShardHints()
    _learn(hints, "d" * 32, 5)
    hints.flush()
    hints.forget(["d" * 32])
    assert not shard_hints.path().exists() and not shard_hints.lock_path().exists()


def test_flush_unsaved_does_not_recreate_a_purged_home(tmp_path, monkeypatch):
    home = _redirect(tmp_path / "home", monkeypatch)
    home.mkdir()
    tasks.TASKS_FILE.write_text("{}")
    monkeypatch.setitem(tasks._unsaved, "t1", {"status": "done"})
    real_exists = strictfs.exists
    calls = {"n": 0}

    def racy_exists(p):
        # 锁外那次看到还在，随即 purge --all 删掉整个目录
        if p == tasks.TASKS_FILE and calls["n"] == 0:
            calls["n"] += 1
            import shutil
            shutil.rmtree(home)
            return True
        return real_exists(p)

    monkeypatch.setattr(strictfs, "exists", racy_exists)
    tasks.flush_unsaved()
    assert calls["n"] == 1 and not home.exists(), "补写不许把 purge 掉的数据目录建回来"


def test_a_symlink_to_a_system_dir_is_not_reported_as_the_system_dir(tmp_path):
    link = tmp_path / "tmp"
    link.symlink_to("/tmp")
    assert not purge._same_dir(link, pathlib.Path("/tmp"))
    assert purge._same_dir(pathlib.Path("/private/tmp"), pathlib.Path("/tmp"))
