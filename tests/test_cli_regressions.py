"""全量审查（CLI 部分）修掉的几处缺陷，各一条回归用例。

全部走合成库 / 桩：不碰真实微信数据，也不碰 ~/.agent-wechat；评测脚本只测解析与统计，
`subprocess.run` 一律桩掉——**绝不真跑模型**。
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import subprocess
import sys

import pytest

from agent_wechat import cli, derived, messages, private, store
from helpers import acct_root
from test_cli import ACCT, _contact_tree, _isolate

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
