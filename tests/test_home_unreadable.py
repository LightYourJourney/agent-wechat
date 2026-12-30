"""数据目录或微信目录进不去（权限）时，各入口只抛项目异常：裸 `PermissionError` 到了 CLI 是整屏
traceback，答成「索引还不存在」「库不存在」又会让人去重新导出、去怪微信。"""
from __future__ import annotations

import asyncio
import json
import os
import types

import pytest

from agent_wechat import (account, cli, errors, keys, mcp_server, moments, private, reader,
                          retention, store, sync, tasks, usecases, vector, webui)

ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_friend01"


@pytest.fixture()
def locked_home(tmp_path, monkeypatch):
    """建好索引与任务注册表的数据目录，`chmod 000`；收尾改回。微信按未运行算。"""
    if os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制")
    home = tmp_path / "home"
    wx = tmp_path / "wx"
    (wx / ACCT / "db_storage" / "message").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    monkeypatch.setattr(tasks, "TASKS_FILE", home / "tasks.json")
    monkeypatch.setattr(keys, "CACHE_FILE", home / "passphrase.json")
    monkeypatch.setattr(vector, "MODEL_CACHE_DIR", home / "models")
    monkeypatch.setattr(account, "_run", lambda *a, **k: types.SimpleNamespace(stdout=""))
    monkeypatch.delenv("AGENT_WECHAT_DENY", raising=False)
    with store.open() as con:
        con.commit()
    (home / "tasks.json").write_text("{}")
    home.chmod(0o000)
    try:
        yield home
    finally:
        home.chmod(0o700)


def _cli(argv, capsys) -> tuple[int, str, str]:
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    out, err = capsys.readouterr()
    return exc.value.code, out, err


@pytest.mark.parametrize("argv", [
    ["search", "词", "--account", ACCT],
    ["retrieve", "词", "--account", ACCT],
    ["semantic", "词", "--account", ACCT],
    ["vector-status"],
    ["vector-build", "--account", ACCT],
    ["chat", "export", "--chat", CHAT, "--account", ACCT],
    ["media", "locate", "--chat", CHAT, "--account", ACCT],
], ids=lambda a: "-".join(a[:2]))
def test_cli_answers_one_line_instead_of_a_traceback(locked_home, capsys, argv):
    code, _out, err = _cli(argv, capsys)
    assert code == 1
    assert len(err.strip().splitlines()) == 1 and "检查该目录的权限" in err, err


def test_cli_manual_export_does_not_claim_there_is_nothing(locked_home, tmp_path, capsys):
    code, _out, err = _cli(["manual", "export", str(tmp_path / "backup.json")], capsys)
    assert code == 1 and "检查该目录的权限" in err and "没有人工数据" not in err


@pytest.fixture()
def locked_dir(tmp_path):
    """旁边一个 `chmod 000` 的目录，里面放得进东西：`put(文件)` 挪进去、原处留一条指过去的链接。"""
    if os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制")
    d = tmp_path / "locked"
    (d / "sub").mkdir(parents=True)

    def put(p) -> None:
        d.chmod(0o700)
        p.rename(d / p.name)
        p.symlink_to(d / p.name)
        d.chmod(0o000)
    d.chmod(0o000)
    try:
        yield types.SimpleNamespace(path=d, put=put)
    finally:
        d.chmod(0o700)


def test_manual_export_names_a_target_directory_it_cannot_enter(locked_home, locked_dir, tmp_path,
                                                                monkeypatch, capsys):
    """按没装微信算：装了的话写入闸门会先一步说判不出来。"""
    monkeypatch.setattr(private, "CONTAINER_DATA", tmp_path / "none" / "com.tencent.xinWeChat" / "Data")
    locked_home.chmod(0o700)
    code, _out, err = _cli(["manual", "export", str(locked_dir.path / "sub" / "m.json")], capsys)
    assert code == 1 and len(err.strip().splitlines()) == 1
    assert "权限" in err and "目标目录不存在" not in err, err
    code, _out, err = _cli(["manual", "export", str(locked_home / "nope" / "m.json")], capsys)
    assert code == 1 and "目标目录不存在" in err                  # 正对照：确实没有


def test_status_does_not_call_an_unreachable_exclusion_list_missing(locked_home, locked_dir):
    """`exclusions.db` 是一条指进「进不去的目录」的链接：它在，只是读不出来。说成「不在、下次导出会重建一份空的」，
    人会以为排除记录已经没了。"""
    locked_home.chmod(0o700)
    ex = locked_home / "exclusions.db"
    locked_dir.put(ex)
    notes = usecases.index_snapshot()[1]
    assert any("排除清单读不出来" in n for n in notes) and not any("排除清单不在" in n for n in notes), notes
    ex.unlink()
    assert any("排除清单不在" in n for n in usecases.index_snapshot()[1])      # 正对照：确实没有


def test_a_claim_released_while_the_home_is_unreachable_is_settled_later(locked_home, monkeypatch):
    """收尾那一刻数据目录恰好进不去：记录删不掉，记着下次补。当成「文件不在」就会一直留着一条 running——常驻进程的
    pid 活着，`purge` 要被它挡满 24 小时。"""
    monkeypatch.setattr(tasks, "_unsaved", {})
    locked_home.chmod(0o700)
    with tasks.claim("chat_export", chat_id=CHAT) as tid:
        locked_home.chmod(0o000)
    locked_home.chmod(0o700)
    assert tasks.snapshot()[tid]["status"] == "running"            # 盘上那条还没人动过
    assert tasks.running() == [] and tasks.snapshot()[tid]["status"] == "done"


def test_cli_sync_reports_a_failed_status(locked_home, capsys):
    code, out, err = _cli(["sync", "--account", ACCT], capsys)
    assert code == 1 and out.startswith("failed") and "数据目录不可读" in err


@pytest.mark.parametrize("argv", [["doctor", "--account", ACCT], ["doctor"]],
                         ids=["with-account", "no-account"])
def test_doctor_records_a_problem(locked_home, capsys, argv):
    code, out, _err = _cli(argv, capsys)
    info = json.loads(out)
    assert code == 0
    assert "数据目录不存在或不可读" in info["problems"]
    assert info["index"]["exists"] is None
    assert info["key"]["cached"] is None and any(p.startswith("密钥缓存读不了") for p in info["problems"])


@pytest.mark.parametrize("call", [
    store.require_index,
    usecases.index_snapshot,
    lambda: usecases.index_state(ACCT),
    lambda: usecases.purge_chat_targets(CHAT, ACCT),
    lambda: usecases.chat._index_account(None),
    lambda: usecases.chat._deny_suspects(),
    vector.warm_up_if_ready,
], ids=["require_index", "index_snapshot", "index_state", "purge_targets", "index_account",
        "deny_suspects", "warm_up"])
def test_core_entries_raise_only_project_errors(locked_home, monkeypatch, call):
    monkeypatch.setenv("AGENT_WECHAT_DENY", "张三")          # deny 自检只在有可疑条目时才读索引
    monkeypatch.setattr(vector, "semantic_installed", lambda: True)
    with pytest.raises(errors.AgentWeChatError):
        call()


def test_export_manual_raises_home_unavailable(locked_home, tmp_path):
    with pytest.raises(errors.HomeUnavailable):
        retention.export_manual(tmp_path / "backup.json")


def test_sync_does_not_raise(locked_home):
    res = sync.run_sync(ACCT)
    assert res.status == "failed" and "数据目录不可读" in res.detail


def test_webui_status_and_delete_answer(locked_home):
    status = webui._status()
    assert status["index_exists"] is None and "检查该目录的权限" in status["problem"]
    with pytest.raises(errors.HomeUnavailable):
        webui._route("/api/chats", {"account": [ACCT]})


def test_index_exists_when_the_home_is_readable(locked_home):
    """正对照：同一个目录收回权限后答得出在与不在。"""
    locked_home.chmod(0o700)
    assert store.index_exists() is True
    assert store.index_exists(locked_home / "nope.db") is False
    assert "problem" not in webui._status()


@pytest.mark.parametrize("name, args", [
    ("get_task_status", {}),
    ("search_messages", {"query": "词", "account": ACCT}),
    ("get_account_status", {}),
])
def test_mcp_calls_get_an_envelope_while_a_task_state_is_unsaved(locked_home, monkeypatch,
                                                                 name, args):
    """补写终态发生在每次调用的入口：它抛出来就穿过了信封。"""
    unsaved = {"t1": {"status": "done", "error": None}}
    monkeypatch.setattr(tasks, "_unsaved", unsaved)
    tasks.flush_unsaved()
    res = asyncio.run(mcp_server.server.call_tool(name, args))
    payload = json.loads(res.content[0].text)
    assert "error" in payload and "内部错误" not in payload["error"], payload
    assert unsaved, "写不进去的终态要留着下次再补"


# ---------- 数据目录的上级目录进不去 ----------

@pytest.fixture(params=[False, True], ids=["no-wechat", "wechat-installed"])
def locked_parent(request, locked_home, tmp_path, monkeypatch):
    """数据目录本身没问题，是它的**上级**进不去（例如指到了别人的目录下面）。装没装微信各跑一遍：
    容器在的时候，位置闸门会先一步判不出来。"""
    locked_home.chmod(0o700)
    outer = tmp_path / "outer"
    outer.mkdir()
    home = outer / "home"
    locked_home.rename(home)
    bundle = tmp_path / "containers" / "com.tencent.xinWeChat"
    if request.param:
        (bundle / "Data").mkdir(parents=True)
    monkeypatch.setattr(private, "CONTAINER_DATA", bundle / "Data")
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    monkeypatch.setattr(tasks, "TASKS_FILE", home / "tasks.json")
    monkeypatch.setattr(keys, "CACHE_FILE", home / "passphrase.json")
    monkeypatch.setattr(vector, "MODEL_CACHE_DIR", home / "models")
    outer.chmod(0o000)
    try:
        yield home
    finally:
        outer.chmod(0o700)
        home.rename(locked_home)


@pytest.mark.parametrize("argv", [
    ["status"],
    ["schedule", "print"],
    ["moments", "export", "--account", ACCT],
    ["purge", "--all"],
    ["purge", "--index", "--yes"],
    ["purge", "--excluded"],
    ["purge", "--chat", CHAT, "--account", ACCT],
], ids=lambda a: "-".join(x.strip("-") for x in a[:2]))
def test_a_locked_parent_is_named_as_a_permission_problem(locked_parent, capsys, argv):
    code, _out, err = _cli(argv, capsys)
    assert code == 1
    assert len(err.strip().splitlines()) == 1 and ("权限" in err or "Permission denied" in err), err
    assert "拒绝把数据目录指向微信容器目录" not in err, "是进不去，不是指错了地方"


def test_a_locked_parent_leaves_the_probes_without_an_answer(locked_parent):
    assert keys.leftover_tmp_files() == []
    assert private.time_machine_excluded() is None


@pytest.mark.parametrize("gate", [
    lambda p: private.refuse_container_out(p),
    lambda p: private.refuse_container_write(p, what="索引库"),
], ids=["out", "write"])
def test_write_gates_say_they_cannot_tell(locked_parent, gate, request):
    """判不出来照样拒，但不能说成「在微信容器里」。没装微信时没有东西可写进去，放行。"""
    if "no-wechat" in request.node.name:
        gate(locked_parent / "x")
        return
    with pytest.raises(errors.PrivateArtifactRefused, match="无法确认") as ei:
        gate(locked_parent / "x")
    assert "权限" in ei.value.hint


# ---------- 微信那一侧的目录进不去 ----------

@pytest.fixture()
def locked_source(tmp_path, monkeypatch):
    """`db_storage` 里的库都在，返回一个「把某个目录 `chmod 000`」的函数；收尾改回。"""
    if os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制")
    wx = tmp_path / "outer" / "xwechat_files"
    for rel in ("session/session.db", "sns/sns.db", "message/message_0.db"):
        db = wx / ACCT / "db_storage" / rel
        db.parent.mkdir(parents=True, exist_ok=True)
        db.write_bytes(b"x" * 4096)
    home = tmp_path / "aw-home"
    home.mkdir(mode=0o700)
    (home / "tasks.json").write_text("{}")
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    monkeypatch.setattr(tasks, "TASKS_FILE", home / "tasks.json")
    monkeypatch.setattr(account, "_run", lambda *a, **k: types.SimpleNamespace(stdout=""))
    monkeypatch.setattr(keys, "get_passphrase", lambda acct: b"p" * 32)
    locked: list = []

    def lock(rel: str):
        d = (wx / ACCT / "db_storage" / rel) if rel else wx.parent
        d.chmod(0o000)
        locked.append(d)
    try:
        yield lock
    finally:
        for d in locked:
            d.chmod(0o700)


def test_a_locked_name_source_is_skipped_with_a_note(locked_source):
    """会话库所在目录进不去：名字少一个来源，其余照常，并留一条降级——不是整条读取崩掉。"""
    locked_source("session")
    rd = reader.MessageReader(ACCT)
    assert "filehelper" in rd.username_pool()
    assert ("username_pool", "session/session.db") in rd._source_notes
    assert ("username_pool", "contact/contact.db") not in rd._source_notes    # 确实没有的库不算降级


def test_moments_name_the_permission_not_a_missing_database(locked_source):
    locked_source("sns")
    with pytest.raises(errors.SourceUnreadable) as ei:
        list(moments.iter_posts(ACCT))
    assert "完全磁盘访问权限" in ei.value.hint


@pytest.mark.parametrize("command", ["inspect", "decrypt"])
def test_cli_names_the_permission_not_a_missing_database(locked_source, capsys, command):
    locked_source("session")
    for db in ("session/session.db", "session/nope.db"):        # 进不去时答不出在不在
        code, _out, err = _cli([command, db, "--account", ACCT], capsys)
        assert code == 1 and "完全磁盘访问权限" in err and "库不存在" not in err
        assert "Traceback" not in err
    code, _out, err = _cli([command, "sns/nope.db", "--account", ACCT], capsys)
    assert code == 1 and "库不存在" in err                       # 正对照：进得去、确实没有


def test_doctor_survives_a_locked_wechat_directory(locked_source, capsys):
    locked_source("")
    code, out, err = _cli(["doctor", "--account", ACCT], capsys)
    assert code == 0, err
    info = json.loads(out)
    assert info["source"]["container"] is False
    assert any("读不了微信数据目录" in p for p in info["problems"])
