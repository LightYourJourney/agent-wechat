"""入参含孤立代理字符（`"\\ud800"`；JSON 里 `"\\ud800"` 合法，argv 里非 UTF-8 字节经
surrogateescape 也会变成它）：两个入口都给项目的单行报错，不落到 SDK 通用错误、「内部错误」
或 traceback，报错文案不回显原串。全部用合成数据。"""
import asyncio
import json

import pytest

from agent_wechat import cli, export, mcp_server, private
from test_msg_key_v10 import ACCT, T0, wx  # noqa: F401  （夹具）

LONE = "\ud800"


def _call(name, args):
    r = asyncio.run(mcp_server.server.call_tool(name, {**args, "account": ACCT}))
    return json.loads(r.content[0].text)


@pytest.mark.parametrize("name,args", [
    ("get_message_context", {"contact": "张三", "msg_key": "ab" + LONE}),
    # 5 段键：此前在 sqlite 绑定时抛 UnicodeEncodeError，落到「内部错误」
    ("get_message_context", {"contact": "张三", "msg_key": f"{ACCT}|x|message_0.db|1|{LONE}"}),
    ("get_message_media", {"contact": "张三", "keys": "a:1:2," + LONE}),
    ("get_message_parts", {"contact": "张" + LONE, "keys": "a:1:2"}),
    ("get_recent_messages", {"contact": LONE}),
])
def test_lone_surrogate_argument_gets_project_envelope(wx, name, args):
    wx([(1, T0, "x")])
    export.run_export(ACCT)
    res = _call(name, args)
    assert set(res) == {"error", "hint"}, res
    assert "无法编码" in res["error"]
    assert LONE not in json.dumps(res, ensure_ascii=False)


def test_lone_surrogate_inside_a_list_and_in_an_argument_name(wx):
    wx([(1, T0, "x")])
    export.run_export(ACCT)
    for args in ({"contact": "张三", "keys": ["ok", LONE]}, {LONE: "x", "contact": "张三"}):
        res = _call("get_message_parts", args)
        assert set(res) == {"error", "hint"} and "无法编码" in res["error"], res


def test_cli_undecodable_argv_is_a_one_line_error(capsys, tmp_path, monkeypatch):
    """非 UTF-8 argv 经 surrogateescape 进来：单行中文 + 退出码 1，不是 traceback。"""
    monkeypatch.setattr(private, "XWECHAT_FILES", tmp_path / "xwechat_files")  # 不碰真实目录
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "home")
    bad = b"\xff".decode("utf-8", "surrogateescape")
    with pytest.raises(SystemExit) as e:
        cli.main(["context", "a:1:2", "--contact", bad])
    assert e.value.code == 1
    err = capsys.readouterr().err
    assert "无法编码" in err and "Traceback" not in err and bad not in err
