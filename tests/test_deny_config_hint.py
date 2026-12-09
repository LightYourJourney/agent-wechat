"""AGENT_WECHAT_DENY 写成展示名时静默失效（读取范围按 chat_id / chat_md5 判，展示名永远对不上）：
get_account_status 与 CLI `status` 对「既不像 chat_id、索引里也查不到」的条目给一条提示。
自定义微信号不像 chat_id，但索引里有这个会话时不提示。全部用合成数据。"""
import asyncio
import json

from agent_wechat import cli, export, mcp_server, store, usecases
from helpers import mk_row
from test_msg_key_v10 import ACCT, T0, wx  # noqa: F401  （夹具）


def _setup(wx, monkeypatch):
    wx([(1, T0, "x")])
    export.run_export(ACCT)
    with store.open() as c:                    # 自定义微信号的会话（不以 wxid_ 开头）
        store.upsert_batch(c, [mk_row(ACCT, "custom_id_77", 1, "hi", ts=T0)])
        c.commit()
    monkeypatch.setenv("AGENT_WECHAT_DENY", "张三, wxid_friend01, custom_id_77, 某群名")


def test_display_name_entries_get_a_hint_in_account_status(wx, monkeypatch):
    _setup(wx, monkeypatch)
    notes = usecases.deny_notes()
    assert len(notes) == 2
    assert "「张三」" in notes[0] + notes[1] and "「某群名」" in notes[0] + notes[1]
    assert all("custom_id_77" not in n and "wxid_friend01" not in n for n in notes)
    r = asyncio.run(mcp_server.server.call_tool("get_account_status", {"account": ACCT}))
    assert json.loads(r.content[0].text)["scope_notes"] == notes


def test_no_hint_when_every_entry_is_a_chat_id(wx, monkeypatch):
    _setup(wx, monkeypatch)
    monkeypatch.setenv("AGENT_WECHAT_DENY", "wxid_friend01,custom_id_77")
    assert usecases.deny_notes() == []
    r = asyncio.run(mcp_server.server.call_tool("get_account_status", {"account": ACCT}))
    assert "scope_notes" not in json.loads(r.content[0].text)


def test_cli_status_prints_the_hint(wx, monkeypatch, capsys):
    _setup(wx, monkeypatch)
    try:
        cli.main(["status"])
    except SystemExit as e:
        assert e.code == 0
    out = capsys.readouterr().out
    assert out.count("读取范围:") == 2 and "「张三」" in out
