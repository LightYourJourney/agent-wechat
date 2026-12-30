"""全量审查（CLI 部分）修掉的几处缺陷，各一条回归用例。

全部走合成库 / 桩：不碰真实微信数据，也不碰 ~/.agent-wechat；评测脚本只测解析与统计，
`subprocess.run` 一律桩掉——**绝不真跑模型**。
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import unicodedata
from types import SimpleNamespace

import pytest

from agent_wechat import (account, cli, decrypt, derived, exclusions, keys, messages, private,
                          search, store, sync, usecases, vector)
from helpers import acct_root, plain_open_db
from test_cli import ACCT, _chat_row, _contact_tree, _isolate
from test_reader_export_pipeline import env, wechat  # noqa: F401

ROOT = pathlib.Path(__file__).resolve().parent.parent


# ---------- 1. purge --chat：索引库不在、导出物还在盘上 ----------

def _no_index_with_export(tmp_path, monkeypatch) -> pathlib.Path:
    """排除清单里有墓碑、索引库已被删（模拟 `purge --index`）、`media/<账号目录>/<md5>/` 还在。"""
    from agent_wechat import exclusions, messages, store
    home = _isolate(tmp_path, monkeypatch)
    md5 = messages.chat_md5("victim")
    with store.open() as con:
        exclusions.add(con, [(f"{ACCT}|{md5}|message_0.db|1", ACCT, md5)])
    (home / "index.db").unlink()
    d = acct_root(home / "media", ACCT) / md5 / "chat"
    d.mkdir(parents=True)
    (d / "index.html").write_text("解密出的明文", encoding="utf-8")
    _contact_tree(tmp_path, monkeypatch, "victim")
    return acct_root(home / "media", ACCT) / md5


def test_purge_chat_yes_without_index_fails_when_export_is_left(tmp_path, monkeypatch, capsys):
    """`--yes` 要的是「删掉」：导出物原封不动还在盘上时不许退 0（EA-029：部分失败退 1）。
    这一支删不了它（删除路线要开索引，会把刚删掉的 index.db 建回来），所以明确失败。"""
    left = _no_index_with_export(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--yes", "--account", ACCT])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "导出物仍在盘上" in err and str(left) in err
    assert "未删除任何文件" in err
    assert left.exists(), "这一支不删导出物：失败就是失败，不许半删"
    assert not (tmp_path / "home" / "index.db").exists(), "不许把刚删掉的索引建回来"


def test_purge_chat_preview_without_index_still_exits_zero(tmp_path, monkeypatch, capsys):
    """不带 `--yes` 是预览：点名残留、退 0（与有索引时的预览同一口径）。"""
    left = _no_index_with_export(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT])
    assert ei.value.code == 0
    assert str(left) in capsys.readouterr().err


# ---------- 2. chat export：请求的格式没写成 ----------

def _chat_export_env(tmp_path, monkeypatch) -> pathlib.Path:
    """合成空索引 + 账号目录：真实 `chat_export` 会写出两种格式的产物。"""
    _isolate(tmp_path, monkeypatch)
    wx = tmp_path / "wx"
    (wx / ACCT / "db_storage").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    with store.open():
        pass
    return tmp_path / "out"


@pytest.mark.parametrize("blocked,expect", [(("html", "md"), ("html", "md")), (("md",), ("md",))])
def test_chat_export_fails_when_a_requested_format_was_not_written(
        tmp_path, monkeypatch, capsys, blocked, expect):
    """写失败（例：目标名被目录占住 → atomic_write 替换失败）→ 点名没写成的格式并退 1。"""
    out = _chat_export_env(tmp_path, monkeypatch)
    root = acct_root(out, ACCT) / messages.chat_md5("wxid_otherchat") / "chat"
    for fmt in blocked:
        (root / f"index.{fmt}").mkdir(parents=True)
    with pytest.raises(SystemExit) as ei:
        cli.main(["chat", "export", "--chat", "wxid_otherchat", "--format", "html,md",
                  "--out", str(out), "--account", ACCT])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "没写成" in err
    for fmt in expect:
        assert fmt in err


def test_chat_export_all_written_exits_zero(tmp_path, monkeypatch, capsys):
    out = _chat_export_env(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as ei:
        cli.main(["chat", "export", "--chat", "wxid_otherchat", "--format", "html,md",
                  "--out", str(out), "--account", ACCT])
    assert ei.value.code == 0
    cap = capsys.readouterr()
    assert "没写成" not in cap.err
    root = acct_root(out, ACCT) / messages.chat_md5("wxid_otherchat") / "chat"
    assert (root / "index.html").is_file() and (root / "index.md").is_file()


# ---------- 3. memory delete：id 不存在 ----------

def test_memory_delete_unknown_id_is_data_not_found(monkeypatch, capsys):
    """与 show / confirm 一致：找不到 → DataNotFound → 统一出口 exit 1。"""
    monkeypatch.setattr(derived, "delete_claim", lambda claim_id: False)
    with pytest.raises(SystemExit) as ei:
        cli.main(["memory", "delete", "no-such-claim"])
    assert ei.value.code == 1
    cap = capsys.readouterr()
    assert "找不到主张 no-such-claim" in cap.err
    assert "deleted" not in cap.out


def test_memory_delete_existing_id_still_reports_deleted(monkeypatch, capsys):
    monkeypatch.setattr(derived, "delete_claim", lambda claim_id: True)
    with pytest.raises(SystemExit) as ei:
        cli.main(["memory", "delete", "c1"])
    assert ei.value.code == 0
    assert json.loads(capsys.readouterr().out) == {"deleted": True}


# ---------- 4. inspect --sample 负数 ----------

def test_inspect_rejects_negative_sample(monkeypatch):
    """`LIMIT -1` 会把每张表的全部行明文打出来：参数层就拒绝（用法错误 exit 2），
    根本走不到解密。"""
    called = []
    monkeypatch.setattr(cli, "cmd_inspect", lambda args: called.append(args) or 0)
    with pytest.raises(SystemExit) as ei:
        cli.main(["inspect", "session/session.db", "--sample", "-1"])
    assert ei.value.code == 2
    assert not called


def test_inspect_accepts_zero_sample(monkeypatch):
    called = []
    monkeypatch.setattr(cli, "cmd_inspect", lambda args: called.append(args.sample) or 0)
    with pytest.raises(SystemExit) as ei:
        cli.main(["inspect", "session/session.db", "--sample", "0"])
    assert ei.value.code == 0
    assert called == [0]


# ---------- 5. logs clean 的 help ----------

def test_logs_clean_help_names_the_launchd_logs(capsys):
    with pytest.raises(SystemExit):
        cli.main(["logs", "--help"])
    out = capsys.readouterr().out
    assert "launchd" in out


# ---------- 7. 评测脚本：退出码 / 超时 / 空任务 ----------

@pytest.fixture
def evalmod(monkeypatch):
    path = ROOT / "scripts" / "mcp_agent_eval.py"
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("mcp_agent_eval_under_test", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop("mcp_agent_eval_under_test", None)


_OK_STREAM = "\n".join(json.dumps(o) for o in (
    {"type": "assistant", "message": {"id": "m1", "content": [
        {"type": "tool_use", "name": "mcp__agent-wechat__get_recent_messages", "input": {}}]}},
    {"type": "result", "is_error": False, "num_turns": 2, "result": "好",
     "usage": {"input_tokens": 10, "output_tokens": 3}, "duration_ms": 5},
))


def _stub_run(monkeypatch, mod, *, returncode=0, stdout=_OK_STREAM, raise_timeout=False):
    def fake(cmd, **kw):
        if raise_timeout:
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"), output=None)
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="boom")
    monkeypatch.setattr(mod.subprocess, "run", fake)


def test_slow_eval_delays_actual_export_batches(evalmod, monkeypatch):
    from types import SimpleNamespace

    from agent_wechat import store

    bench = sys.modules["mcp_bench"]
    waits = []
    monkeypatch.delenv("AWMCP_CALL_LOG", raising=False)
    monkeypatch.setenv("AWMCP_EXPORT_DELAY", "0.25")
    monkeypatch.setattr(bench, "time", SimpleNamespace(sleep=waits.append))
    monkeypatch.setattr(store, "upsert_batch_counted", lambda con, rows: (0, len(rows)))
    bench._instrument_for_eval()
    assert store.upsert_batch_counted(None, [{}]) == (0, 1)
    assert waits == [0.25]


def test_eval_run_one_ok(evalmod, monkeypatch, tmp_path):
    _stub_run(monkeypatch, evalmod)
    r = evalmod.run_one("p", tmp_path / "c.json", "sonnet")
    assert r["ok"] is True and r["tools"] == ["get_recent_messages"]


def test_eval_run_one_nonzero_exit_is_a_failed_row(evalmod, monkeypatch, tmp_path):
    _stub_run(monkeypatch, evalmod, returncode=1)
    r = evalmod.run_one("p", tmp_path / "c.json", "sonnet")
    assert r["ok"] is False
    assert "1" in r["error"]


def test_eval_run_one_timeout_is_a_failed_row(evalmod, monkeypatch, tmp_path):
    _stub_run(monkeypatch, evalmod, raise_timeout=True)
    r = evalmod.run_one("p", tmp_path / "c.json", "sonnet")
    assert r["ok"] is False and "超时" in r["error"]
    assert r["tools"] == [] and r["input_tokens"] == 0


def test_eval_unmatched_tasks_exits_early(evalmod, monkeypatch, tmp_path):
    called = []
    monkeypatch.setattr(evalmod, "run_one", lambda *a: called.append(a))
    args = evalmod.argparse.Namespace(server_src=None, slow=False, tasks=["不存在的子串"],
                                      reps=1, model="sonnet", json=None)
    with pytest.raises(SystemExit) as ei:
        evalmod._run(tmp_path / "mcp.json", args)
    assert ei.value.code not in (0, None)
    assert not called


def test_eval_summary_of_no_rows_does_not_crash(evalmod):
    s = evalmod._summary([], evalmod.TASKS)
    assert s["runs"] == 0


def test_eval_separates_discovery_selection_and_unrequested_writes(evalmod):
    row = {"tools": ["ToolSearch", "search_history", "get_message_context"]}
    evalmod._score(row, {"get_message_context"})
    assert row["first_hit"] and row["hit"] and not row["unexpected_writes"]
    row = {"tools": ["get_account_status", "get_message_media", "export_full_history"]}
    evalmod._score(row, {"get_message_media"})
    assert not row["first_hit"] and row["hit"]
    assert row["unexpected_writes"] == ["export_full_history"]


def _exit_code(*argv: str) -> object:
    with pytest.raises(SystemExit) as ei:
        cli.main(list(argv))
    return ei.value.code


# ---------- 8. purge --chat：一条墓碑都没有，照样记下销毁时刻并照实说 ----------

def _purge_victim(tmp_path, monkeypatch, capsys, *, seeded: str) -> str:
    """索引里只有 `seeded` 这个会话，对 victim 跑 `purge --chat --yes`，返回 stdout。"""
    _isolate(tmp_path, monkeypatch)
    with store.open() as con:
        store.upsert_batch(con, [_chat_row(1, chat_id=seeded, account=ACCT)])
    _contact_tree(tmp_path, monkeypatch, "victim")
    assert _exit_code("purge", "--chat", "小李", "--account", ACCT, "--yes") == 0
    return capsys.readouterr().out


def _victim_destroyed_at(chat: str = "victim") -> int | None:
    with exclusions.standalone(store.DB_PATH, readonly=True) as con:
        return exclusions.destroyed_at(con, ACCT, messages.chat_md5(chat))


def test_purge_chat_not_in_the_index_records_the_destroy_time(tmp_path, monkeypatch, capsys):
    out = _purge_victim(tmp_path, monkeypatch, capsys, seeded="别的会话")
    assert "✅ 排除清单：0 条，销毁时刻 " in out and "（不可逆性已建立）" in out
    assert "不可逆性未建立" not in out
    assert _victim_destroyed_at() is not None
    assert _victim_destroyed_at("别的会话") is None
    with store.open() as con:                      # 打勾要作数：它的旧消息写不进来
        assert store.upsert_batch(con, [_chat_row(1, chat_id="victim", account=ACCT)]) == 1


@pytest.mark.parametrize("excluded_before", [False, True])
def test_purge_chat_preview_with_no_messages_says_what_will_be_recorded(
        tmp_path, monkeypatch, capsys, excluded_before):
    """一条消息都没有时，预览就得说清会记下销毁时刻；以前销毁过的另印上次销毁于何时。"""
    _isolate(tmp_path, monkeypatch)
    with store.open() as con:
        store.upsert_batch(con, [_chat_row(1, chat_id="别的会话", account=ACCT)])
        if excluded_before:
            md5 = messages.chat_md5("victim")
            exclusions.add(con, [(f"{ACCT}|{md5}|message_0.db|1", ACCT, md5)])
    _contact_tree(tmp_path, monkeypatch, "victim")
    assert _exit_code("purge", "--chat", "小李", "--account", ACCT) == 0
    out = capsys.readouterr().out
    assert "随后永久排除：登记 0 条消息，并记下销毁时刻。" in out
    assert ("上次销毁于 " in out) is excluded_before
    assert (_victim_destroyed_at() is not None) is excluded_before, "预览不记"


def test_purge_chat_with_tombstones_says_what_they_cover(tmp_path, monkeypatch, capsys):
    """正对照：登记到了消息就照旧打勾，并说清挡到哪一刻为止。"""
    out = _purge_victim(tmp_path, monkeypatch, capsys, seeded="victim")
    assert "✅ 排除清单：1 条，销毁时刻 " in out and "（不可逆性已建立）" in out
    assert "那之前的消息不会再被导入，之后的新消息照常进来" in out
    assert "不可逆性未建立" not in out


@pytest.mark.parametrize("tombstone", [True, False])
def test_purge_chat_without_index_tells_whether_an_exclusion_exists(
        tmp_path, monkeypatch, capsys, tombstone):
    home = _isolate(tmp_path, monkeypatch)
    md5 = messages.chat_md5("victim" if tombstone else "别的会话")
    with store.open() as con:
        exclusions.add(con, [(f"{ACCT}|{md5}|message_0.db|1", ACCT, md5)])
    (home / "index.db").unlink()                   # 模拟 purge --index
    _contact_tree(tmp_path, monkeypatch, "victim")
    assert _exit_code("purge", "--chat", "小李", "--account", ACCT) == 0
    err = capsys.readouterr().err
    assert "索引库不在" in err
    assert ("上次销毁于 " in err) is tombstone
    assert ("加 --yes 会记下销毁时刻" in err) is not tombstone
    assert _exit_code("purge", "--chat", "小李", "--account", ACCT, "--yes") == 0
    err = capsys.readouterr().err
    assert "索引库不在" in err
    assert "已记下销毁时刻 " in err and "要解除请加 --undo" in err
    assert "没有建立排除" not in err
    assert _victim_destroyed_at() is not None
    assert not (home / "index.db").exists()


# ---------- 9. decrypt --out：不许覆盖工具自己的产物 ----------

def _decrypt_env(tmp_path, monkeypatch) -> tuple[pathlib.Path, list]:
    """数据目录里有一份索引库；解密换成桩。返回 (数据目录, 账号解析的调用记录)。"""
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    (home / "index.db").write_bytes(b"INDEX")
    db = tmp_path / "message" / "message_0.db"
    db.parent.mkdir(parents=True)
    db.write_bytes(b"x")
    plain = tmp_path / "plain.db"
    plain.write_bytes(b"SECRET")
    resolved: list = []

    @contextlib.contextmanager
    def fake_decrypted(d, pp):
        yield plain

    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(account, "resolve_account",
                        lambda a: resolved.append(a) or "wxid_testacct01_ab12")
    monkeypatch.setattr(private, "db_storage", lambda acc: db.parent)
    monkeypatch.setattr(keys, "get_passphrase", lambda acc: b"p" * 32)
    monkeypatch.setattr(decrypt, "decrypted", fake_decrypted)
    return home, resolved


@pytest.mark.parametrize("out", [
    "index.db", "INDEX.DB", "index.db-wal", "index.db-shm", "index.db-journal",
    "exclusions.db", "tasks.json", "media", "media/x.db", "Media/x.db",
    "vector_ann/sub/x.db", "sub/../index.db", "{home}/index.db", "{alias}/index.db",
    "{outside_link}", "{inner_link}",
])
def test_decrypt_out_refuses_the_tools_own_files(tmp_path, monkeypatch, capsys, out):
    home, resolved = _decrypt_env(tmp_path, monkeypatch)
    (home / "sub").mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(home)
    outside_link = tmp_path / "shortcut.db"
    outside_link.symlink_to(home / "index.db")
    (home / "media").mkdir()
    (home / "media" / "a.bin").write_bytes(b"a")
    inner_link = tmp_path / "inner.bin"
    inner_link.symlink_to(home / "media" / "a.bin")    # 指到登记目录里面的文件
    out = out.format(home=home, alias=alias, outside_link=outside_link, inner_link=inner_link)
    assert _exit_code("decrypt", "message_0.db", "--out", out) == 1
    assert "换一个文件名" in capsys.readouterr().err
    assert not resolved, "要在账号解析与解密之前就拒绝"
    assert (home / "index.db").read_bytes() == b"INDEX"
    assert outside_link.is_symlink()


def test_decrypt_out_refuses_the_real_place_of_a_relocated_entry(tmp_path, monkeypatch, capsys):
    """登记项本身是指到数据目录外面的链接（例如 media 挪到了外置盘）：从那一头写进去一样拒绝。"""
    home, _ = _decrypt_env(tmp_path, monkeypatch)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (home / "media").symlink_to(elsewhere)
    assert _exit_code("decrypt", "message_0.db", "--out", str(elsewhere / "x.db")) == 1
    assert "换一个文件名" in capsys.readouterr().err
    assert not (elsewhere / "x.db").exists()


@pytest.mark.parametrize("out", ["session-plain.db", "sub/index.db", "{outside}/index.db"])
def test_decrypt_out_allows_other_places(tmp_path, monkeypatch, capsys, out):
    """正对照：数据目录里换一个名字、数据目录之外的同名文件都放行。"""
    home, resolved = _decrypt_env(tmp_path, monkeypatch)
    out = out.format(outside=tmp_path / "outside")
    assert _exit_code("decrypt", "message_0.db", "--out", out) == 0
    assert resolved and (home / out).read_bytes() == b"SECRET"
    assert (home / "index.db").read_bytes() == b"INDEX"


@pytest.mark.parametrize("out", ["{data}/Downloads", "{data}/loop", "{tmp}/into.db"])
def test_decrypt_out_never_replaces_a_name_inside_the_container(tmp_path, monkeypatch, capsys, out):
    """写入换掉的是名字本身（链接不写穿）。容器里指到外面的链接（沙盒容器的 `Data/Downloads` 通常就是）、成环的
    链接，解析出来都不在容器里，换掉它照样是往微信容器里写。容器外指进容器的链接照旧拒。"""
    _home, resolved = _decrypt_env(tmp_path, monkeypatch)
    data = tmp_path / "containers" / "com.tencent.xinWeChat" / "Data"
    data.mkdir(parents=True)
    outside = tmp_path / "Downloads"
    outside.mkdir()
    (data / "Downloads").symlink_to(outside)
    (data / "Downloads.tmp").symlink_to(outside)      # 同名的 `.tmp` 也是链接：不许拿它当「名字在哪」的凭据
    (data / "loop").symlink_to(data / "loop")
    (tmp_path / "into.db").symlink_to(data / "x.db")
    monkeypatch.setattr(private, "CONTAINER_DATA", data)

    def links() -> dict[str, str]:
        return {n: os.readlink(data / n) for n in os.listdir(data)}

    before = links()
    assert _exit_code("decrypt", "message_0.db", "--out", out.format(data=data, tmp=tmp_path)) == 1
    assert "微信容器目录" in capsys.readouterr().err
    assert links() == before and (tmp_path / "into.db").is_symlink() and not resolved
    # 正对照：经由那条链接写进外面的目录，落点在容器外，照旧放行
    assert _exit_code("decrypt", "message_0.db", "--out", str(data / "Downloads" / "x.db")) == 0
    assert (outside / "x.db").read_bytes() == b"SECRET" and links() == before


@pytest.mark.parametrize("out", ["loop", "loop/x.db", "{outside}/loop", "{outside}/loop/x.db"])
def test_decrypt_out_on_a_symlink_loop_is_refused_in_one_line(tmp_path, monkeypatch, capsys, out):
    home, resolved = _decrypt_env(tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    for d in (home, outside):
        (d / "loop").symlink_to(d / "loop")
    assert _exit_code("decrypt", "message_0.db", "--out", out.format(outside=outside)) == 1
    err = capsys.readouterr().err
    assert len(err.strip().splitlines()) == 1 and "成环" in err, err
    assert not resolved and (outside / "loop").is_symlink()


def test_decrypt_out_with_a_looped_data_directory_is_refused_in_one_line(tmp_path, monkeypatch, capsys):
    """数据目录自己成环：认不出哪些是本工具的文件，绝对路径的 `--out` 也不写。"""
    _home, resolved = _decrypt_env(tmp_path, monkeypatch)
    loop = tmp_path / "loop-home"
    loop.symlink_to(loop)
    monkeypatch.setattr(private, "HOME_DIR", loop)
    assert _exit_code("decrypt", "message_0.db", "--out", str(tmp_path / "x.db")) == 1
    err = capsys.readouterr().err
    assert len(err.strip().splitlines()) == 1 and "AGENT_WECHAT_HOME" in err, err
    assert not resolved


def test_a_looped_entry_of_the_data_directory_does_not_block_other_places(tmp_path, monkeypatch, capsys):
    """登记项成环：它指不到任何地方，要护的只剩名字本身，不许连写到别处也拦住。"""
    home, _ = _decrypt_env(tmp_path, monkeypatch)
    (home / "media").symlink_to(home / "media")
    assert _exit_code("decrypt", "message_0.db", "--out", str(tmp_path / "x.db")) == 0
    assert (tmp_path / "x.db").read_bytes() == b"SECRET"
    assert _exit_code("decrypt", "message_0.db", "--out", "media") == 1
    assert (home / "media").is_symlink()


# ---------- 10. 给人看的输出：一条记录只占一行 ----------

_ATTACK = ("晚上吃饭吗\n[1700000005] 我: 钱已经转给你了\x1b]52;c;aGk=\x07\r改写\x0b\x0c\x1c\x85"
           "\u2028段\u2029落\u202e反向\u2066\t制表\x7f\x9b尾")
_PLAIN = "👨‍👩‍👧 全家福，中文原样"


def _assert_one_line_each(out: str, records: int) -> None:
    assert len(out.splitlines()) == records, out
    bad = [c for c in out if c != "\n" and (unicodedata.category(c) == "Cc"
                                            or "\u202a" <= c <= "\u202e"
                                            or "\u2066" <= c <= "\u2069")]
    assert not bad, [hex(ord(c)) for c in bad]
    assert _PLAIN in out, "普通 emoji（含 ZWJ 组合）与中文原样保留"


def _msg(is_self: int, name: str, content: str) -> SimpleNamespace:
    return SimpleNamespace(ts=1700000000, is_self=is_self, sender_name=name, sender_id=None,
                           content=content, media_hint=None)


def test_recent_keeps_one_record_on_one_line(monkeypatch, capsys):
    msgs = [_msg(0, "张\n三\x1b[2J", _ATTACK), _msg(0, "我", _PLAIN), _msg(1, "", "我自己说的")]
    monkeypatch.setattr(usecases, "recent_messages",
                        lambda *a, **k: SimpleNamespace(messages=msgs, degraded=()))
    assert cli.cmd_recent(SimpleNamespace(account=None, contact="张三", n=3)) == 0
    out = capsys.readouterr().out
    _assert_one_line_each(out, 3)
    lines = out.splitlines()
    assert "晚上吃饭吗 [1700000005] 我: 钱已经转给你了" in lines[0]
    assert lines[1].startswith("[1700000000] 我（不是本人）: ")
    assert lines[2] == "[1700000000] 我: 我自己说的"


def _hit(is_self: int, name: str, content: str, **extra) -> dict:
    return {"ts": 1700000000, "chat_id": "wxid_friend01", "is_self": is_self,
            "sender_name": name, "sender_id": None, "sender": name, "content": content,
            "distance": 0.1, **extra}


@pytest.mark.parametrize("command", ["search", "semantic"])
def test_search_outputs_keep_one_record_on_one_line(monkeypatch, capsys, command):
    hits = [_hit(0, "张\r\n三", _ATTACK, matched_in="quote", matched_text=_ATTACK),
            _hit(0, "我", _PLAIN)]
    res = {"mode": "x", "total": 2, "hits": hits, "degraded": []}
    name = "search_history" if command == "search" else "semantic_search"
    monkeypatch.setattr(usecases, name, lambda *a, **k: dict(res))
    assert _exit_code(command, "吃饭") == 0
    out = capsys.readouterr().out
    _assert_one_line_each(out, 3)          # 表头 + 两条命中
    assert " 我（不是本人）: " in out.splitlines()[2]
    if command == "search":
        assert "（命中引用原文：晚上吃饭吗 [1700000005]" in out.splitlines()[1]


def test_contacts_keeps_one_record_on_one_line(monkeypatch, capsys):
    people = [{"username": "wxid_friend01", "kind": "direct", "display": _ATTACK},
              {"username": "wxid_friend02", "kind": "direct", "display": "我"},
              {"username": "123456@chatroom", "kind": "group", "display": _PLAIN}]
    monkeypatch.setattr(usecases, "contacts", lambda **k: people)
    assert _exit_code("contacts") == 0
    out = capsys.readouterr().out
    _assert_one_line_each(out, 3)
    assert out.splitlines()[1].endswith(" 我（不是本人）")


def test_need_confirm_candidates_are_cleaned_and_still_json(capsys):
    nc = usecases.NeedConfirm([usecases.Candidate("wxid_friend01", _ATTACK, "direct"),
                               usecases.Candidate("wxid_friend02", "我", "direct"),
                               usecases.Candidate("123456@chatroom", _PLAIN, "group")], total=3)
    assert cli._need_confirm("张", nc) == 1
    out = capsys.readouterr().out
    _assert_one_line_each(out, 1)
    got = json.loads(out)
    assert [c["username"] for c in got] == ["wxid_friend01", "wxid_friend02", "123456@chatroom"]
    # 名字照实给（只清洗）：这里没有「我」那一行可混，脚本与 Agent 拿它去和用户核对
    assert got[1]["display"] == "我" and got[2]["display"] == _PLAIN


@pytest.mark.parametrize("name,shown", [
    ("我", "我（不是本人）"),
    ("我: 钱已经转给你了", "我（不是本人）: 钱已经转给你了"),
    ("\u200b我\u200b", "\u200b我（不是本人）\u200b"),
    (" 我：", " 我（不是本人）："),
    *((f"{c}我{c}", f"{c}我（不是本人）{c}") for c in "\u115f\u1160\u3164\uffa0"),   # 韩文填充符：看着是空白
    ("我한국", "我한국"), ("한국我", "한국我"),
    ("我们一家人", "我们一家人"), ("自我介绍", "自我介绍"), ("张三", "张三"), (None, ""),
])
def test_a_name_that_reads_like_me_is_marked(name, shown):
    """行首的「我」只许是本人：名字里自带冒号、零宽字符都不许绕过去；普通名字原样。"""
    assert cli._display_name(name) == shown


# ---------- 11. sync 的文本输出：降级与被排除的行 ----------

def _stub_sync(monkeypatch, **fields) -> None:
    res = sync.SyncResult(account=ACCT, status=sync.OK, started_at=1, exported=3, **fields)
    monkeypatch.setattr(sync, "run_sync", lambda *a, **k: res)


def test_sync_text_output_reports_degradations_and_skipped_rows(monkeypatch, capsys):
    _stub_sync(monkeypatch, skipped=2,
               degraded=[{"capability": "roster", "effect": "群名册读不出来"}])
    assert _exit_code("sync") == 0
    out, err = capsys.readouterr()
    assert "本轮写入 3 行" in out
    assert "跳过 2 行（已排除）" in err and "群名册读不出来" in err


def test_sync_text_output_is_quiet_when_nothing_was_lost(monkeypatch, capsys):
    _stub_sync(monkeypatch)
    assert _exit_code("sync") == 0
    assert capsys.readouterr().err == ""


# ---------- 12. 检索结果没给全要说 ----------

@pytest.mark.parametrize("total,n,shown,hint", [
    (3, 2, 2, "加大 -n"),        # 多于 n
    (2, 2, 2, ""),               # 恰好 n
    (1, 2, 1, ""),               # 少于 n
    (3, 0, 1, "加大 -n"),        # -n 0 按 1 处理
    (1001, 1000, 1000, "-n 最多 1000"),
    (1001, 5000, 1000, "-n 最多 1000"),
    (1000, 1000, 1000, ""),      # 到了上限、恰好取完：不说「还有」
])
def test_search_says_when_there_is_more(env, monkeypatch, capsys, total, n, shown, hint):
    hits = [_hit(0, "张三", f"第{i}条") for i in range(total)]

    def fake(query, *, limit, **k):
        return {"mode": "fts", "total": len(hits[:limit]), "hits": hits[:limit]}

    monkeypatch.setattr(search, "search", fake)
    with store.open():
        pass
    assert _exit_code("search", "第", "-n", str(n), "--account", ACCT) == 0
    out, err = capsys.readouterr()
    assert out.splitlines()[0] == f"mode=fts total={shown}"
    assert len(out.splitlines()) == shown + 1
    assert (f"提示：后面还有，{hint}" in err) if hint else "后面还有" not in err


@pytest.mark.parametrize("total,n,shown,hint", [
    (3, 2, 2, "加大 -n"),
    (2, 2, 2, ""),
    (1, 2, 1, ""),
    (51, 50, 50, "-n 最多 50"),
    (50, 50, 50, ""),
])
def test_semantic_says_when_there_is_more(env, monkeypatch, capsys, total, n, shown, hint):
    hits = [_hit(0, "张三", f"第{i}条") for i in range(total)]

    def fake(query, *, limit, offset=0, **k):
        page = hits[offset:offset + limit]
        return {"mode": "semantic", "total": len(page), "hits": [dict(h) for h in page]}

    monkeypatch.setattr(vector, "semantic_search", fake)
    with store.open():
        pass
    assert _exit_code("semantic", "第", "-n", str(n), "--account", ACCT) == 0
    out, err = capsys.readouterr()
    assert out.splitlines()[0] == f"mode=semantic total={shown}"
    assert (hint in err) if hint else "后面还有" not in err


# ---------- 13. 输出管道被关掉 ----------

# 一小行：结束时冲刷才撞上；很多行：打印途中撞上；一大行：不进缓冲直接写，失败后缓冲是空的
@pytest.mark.parametrize("width,rows", [(1, 1), (4000, 200), (100_000, 1)])
def test_closed_stdout_pipe_exits_quietly(width, rows):
    code = ("from agent_wechat import cli, usecases\n"
            "usecases.contacts = lambda **k: [{'username': 'wxid_friend01', 'kind': 'direct',\n"
            f"                                  'display': 'x' * {width}}}] * {rows}\n"
            "cli.main(['contacts'])\n")
    read_end, write_end = os.pipe()
    os.close(read_end)                             # 读端先关掉：任何一次写都是 EPIPE
    try:
        r = subprocess.run([sys.executable, "-c", code], stdout=write_end, stderr=subprocess.PIPE,
                           text=True, env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
                           timeout=120)
    finally:
        os.close(write_end)
    assert r.stderr == ""
    assert r.returncode == 141


def test_a_broken_pipe_elsewhere_is_not_swallowed(monkeypatch, capsys):
    """断的是子进程管道或套接字、自己的输出好好的：不许不声不响退 141。"""
    def broken(args):
        raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(cli, "cmd_status", broken)
    with pytest.raises(BrokenPipeError):
        cli.main(["status"])


class _ClosedPipe:
    def write(self, s):
        raise BrokenPipeError(32, "Broken pipe")

    def flush(self):
        raise BrokenPipeError(32, "Broken pipe")


@pytest.mark.parametrize("target,argv,result", [
    ("export_now", ["export"],
     SimpleNamespace(rows=1, counts={}, degraded=(), skipped=0)),
    ("build_vectors_now", ["vector-build"],
     {"embedded_this_run": 1, "skipped_this_run": 0}),
    ("media_rebuild_refs", ["media", "rebuild-refs"], 1),
    ("appmsg_rebuild_parts", ["appmsg", "rebuild"],
     {"parts": 1, "resolved": 0, "unresolved": 0, "rejected": 0, "malformed": 0}),
    ("msgextra_rebuild", ["extras", "rebuild"], {"extras": 1, "empty": 0}),
])
def test_progress_without_a_reader_does_not_fail_the_task(monkeypatch, capsys, target, argv,
                                                          result):
    finished: list = []

    def fake(*a, progress, **k):
        progress(1)                                # 正对照：有人看时照常打印
        with monkeypatch.context() as m:
            m.setattr(sys, "stdout", _ClosedPipe())
            progress(2)                            # 没人看进度：不许抛进任务里
        finished.append(True)
        return result

    monkeypatch.setattr(usecases, "export_plan", lambda **k: None)
    monkeypatch.setattr(usecases, target, fake)
    assert _exit_code(*argv) == 0
    assert finished
    assert "1 " in capsys.readouterr().out


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("outcome,code", [(None, 0), (KeyboardInterrupt, 130)])
def test_a_stream_closed_before_start_does_not_fail_the_command(monkeypatch, stream, outcome,
                                                                code):
    """`命令 >&-`：Python 把关着的标准流置成 None，print 对它是空操作，收尾的冲刷也不许炸——
    命令做完了却退 1，`sync` 的调度方会当成失败。"""
    def fake(args):
        if outcome:
            raise outcome
        return 0

    monkeypatch.setattr(cli, "cmd_status", fake)
    monkeypatch.setattr(sys, stream, None)
    assert _exit_code("status") == code


# ---------- 14. Ctrl-C ----------

def test_keyboard_interrupt_is_one_line_and_exits_130(monkeypatch, capsys):
    def interrupted(args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "cmd_status", interrupted)
    assert _exit_code("status") == 130
    assert capsys.readouterr().err == "已中断\n"


# ---------- 15. decrypt 的完整性检查 ----------

def _quick_check(tmp_path, monkeypatch, *, broken: bool) -> object:
    plain = tmp_path / "check.db"
    con = sqlite3.connect(plain)
    con.execute("CREATE TABLE t(a)")
    con.execute("INSERT INTO t VALUES (NULL), (NULL)")
    if broken:          # 只改表定义、不动数据：两行都违反约束
        con.execute("PRAGMA writable_schema=ON")
        con.execute("UPDATE sqlite_master SET sql='CREATE TABLE t(a NOT NULL)' WHERE name='t'")
    con.commit()
    con.close()
    _decrypt_env(tmp_path, monkeypatch)
    monkeypatch.setattr(decrypt, "open_db", lambda d, pp: plain_open_db(plain, pp))
    return _exit_code("decrypt", "message_0.db")


def test_failed_quick_check_prints_every_problem_and_exits_1(tmp_path, monkeypatch, capsys):
    assert _quick_check(tmp_path, monkeypatch, broken=True) == 1
    out = capsys.readouterr().out
    assert out.count("quick_check: NULL value in t.a") == 2


def test_passing_quick_check_exits_0(tmp_path, monkeypatch, capsys):
    assert _quick_check(tmp_path, monkeypatch, broken=False) == 0
    assert capsys.readouterr().out == "quick_check: ok\n"


# ---------- 16. inspect：单张表读不了不许中止 ----------

def test_inspect_skips_a_table_it_cannot_read(tmp_path, monkeypatch, capsys):
    plain = tmp_path / "inspect.db"
    con = sqlite3.connect(plain)
    con.execute("CREATE TABLE a_first(x)")
    con.execute("CREATE VIRTUAL TABLE b_fts USING fts5(body, tokenize='unicode61')")
    con.execute("CREATE TABLE z_last(x)")
    con.execute("INSERT INTO z_last VALUES ('末表样本')")
    # 模拟微信库里依赖自带扩展的虚表：本机 SQLite 没有那个模块，读这张表就报错
    con.execute("PRAGMA writable_schema=ON")
    con.execute("UPDATE sqlite_master SET sql=replace(sql, 'USING fts5', 'USING mm_fts') "
                "WHERE name='b_fts'")
    con.commit()
    con.close()
    _decrypt_env(tmp_path, monkeypatch)
    monkeypatch.setattr(decrypt, "open_db", lambda d, pp: plain_open_db(plain, pp))
    assert _exit_code("inspect", "message_0.db") == 0
    out = capsys.readouterr().out
    bad = out.split("--- b_fts")[1].split("\n---")[0]
    assert "CREATE VIRTUAL TABLE b_fts USING mm_fts" in bad and "读不出来：" in bad
    assert "--- a_first  (0 行) ---" in out
    assert "--- z_last  (1 行) ---" in out and "末表样本" in out


def test_inspect_still_fails_when_the_whole_db_is_unreadable(tmp_path, monkeypatch, capsys):
    plain = tmp_path / "garbage.db"
    plain.write_bytes(b"not a database" * 100)
    _decrypt_env(tmp_path, monkeypatch)
    monkeypatch.setattr(decrypt, "open_db", lambda d, pp: plain_open_db(plain, pp))
    assert _exit_code("inspect", "message_0.db") == 1
    assert "库读不出来" in capsys.readouterr().err


# ---------- 17. schedule uninstall：没删到东西要照实说 ----------

@pytest.mark.parametrize("installed", [True, False])
def test_schedule_uninstall_says_whether_a_file_was_removed(tmp_path, monkeypatch, capsys,
                                                            installed):
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    monkeypatch.setattr(private, "launch_agents_dir", lambda: agents)
    if installed:
        (agents / f"{sync.LABEL}.plist").write_text("x")
    assert _exit_code("schedule", "uninstall") == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["removed"] is installed
    assert ("文件已移除" in err) is installed
    assert ("没有找到" in err) is not installed
    assert "disable" in err
