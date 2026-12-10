"""AGENT_WECHAT_DENY 写成展示名时静默失效（读取范围按 chat_id / chat_md5 判，展示名永远对不上）：
get_account_status 与 CLI `status` 对「既不像 chat_id、索引与联系人名册里也查不到」的条目给一条提示。
自定义微信号不像 chat_id，但索引或名册里有它时不提示；没有名册可查时只说「无法核实」。
MCP 只报条目序号（条目可能是展示名，名字与屏蔽意图不该进模型上下文）；CLI 在本机终端原样回显。
全部用合成数据。"""
import asyncio
import json

from agent_wechat import cli, export, mcp_server, store, usecases
from helpers import mk_row
from test_msg_key_v10 import ACCT, T0, wx  # noqa: F401  （夹具）

DENY = "张三, wxid_friend01, custom_id_77, 某群名, custom_roster_88"


def _setup(wx, monkeypatch, *, roster=True):
    wx([(1, T0, "x")])
    export.run_export(ACCT)
    with store.open() as c:                    # 自定义微信号的会话（不以 wxid_ 开头）
        store.upsert_batch(c, [mk_row(ACCT, "custom_id_77", 1, "hi", ts=T0)])
        if roster:                             # 名册里有、但从没导出过消息的自定义微信号
            store.replace_roster(c, ACCT, [("custom_roster_88", "custom_roster_88", "某人")])
        c.commit()
    monkeypatch.setenv("AGENT_WECHAT_DENY", DENY)


def _status_text() -> str:
    r = asyncio.run(mcp_server.server.call_tool("get_account_status", {"account": ACCT}))
    return r.content[0].text


def test_mcp_reports_positions_not_entries(wx, monkeypatch):
    _setup(wx, monkeypatch)
    text = _status_text()
    notes = json.loads(text)["scope_notes"]
    assert len(notes) == 1 and "第 1、4 个条目" in notes[0] and "可能写错" in notes[0]
    for entry in ("张三", "某群名", "custom_id_77", "custom_roster_88"):
        assert entry not in text, f"条目「{entry}」不许回显进模型上下文"
    assert usecases.deny_notes() == notes


def test_custom_id_in_roster_or_index_is_not_flagged(wx, monkeypatch):
    _setup(wx, monkeypatch)
    notes = usecases.deny_notes(show_entries=True)
    assert len(notes) == 2
    joined = "".join(notes)
    assert "「张三」" in joined and "「某群名」" in joined
    assert all(x not in joined for x in ("custom_id_77", "custom_roster_88", "wxid_friend01"))


def test_without_roster_the_hint_does_not_claim_it_blocks_nothing(wx, monkeypatch):
    """索引在、名册没刷过：custom_roster_88 是合法的自定义微信号，但查不到——只能说「无法核实」。"""
    _setup(wx, monkeypatch, roster=False)
    notes = usecases.deny_notes()
    assert len(notes) == 1 and "第 1、4、5 个条目" in notes[0]
    assert "无法核实" in notes[0] and "可能写错" not in notes[0]


def test_without_index_the_hint_does_not_claim_it_blocks_nothing(wx, monkeypatch):
    monkeypatch.setenv("AGENT_WECHAT_DENY", DENY)
    assert not store.DB_PATH.exists()
    notes = usecases.deny_notes()
    assert len(notes) == 1 and "第 1、3、4、5 个条目" in notes[0]
    assert "无法核实" in notes[0] and "可能写错" not in notes[0]
    assert not store.DB_PATH.exists(), "只读诊断不许建库"


def test_no_hint_when_every_entry_is_a_chat_id(wx, monkeypatch):
    _setup(wx, monkeypatch)
    monkeypatch.setenv("AGENT_WECHAT_DENY", "wxid_friend01,custom_id_77,custom_roster_88")
    assert usecases.deny_notes() == []
    assert "scope_notes" not in json.loads(_status_text())


def test_cli_status_prints_the_entries(wx, monkeypatch, capsys):
    _setup(wx, monkeypatch)
    try:
        cli.main(["status"])
    except SystemExit as e:
        assert e.code == 0
    out = capsys.readouterr().out
    assert out.count("读取范围:") == 2 and "「张三」" in out and "「某群名」" in out
