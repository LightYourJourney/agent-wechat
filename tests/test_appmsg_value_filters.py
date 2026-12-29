"""第八轮审查：appmsg 值过滤的二次回溯与 `;name:value` 凭据、Markdown `_t` 不转义 `&`、
lldb 启动不读 ~/.lldbinit 且断点命令不写死编号、sudo 下 owner uid 只在 root 时取 SUDO_UID、
msg_key 数字段超 int64 不再抛裸 OverflowError。全部合成数据。"""
import asyncio
import json
import os
import time
import zlib

import pytest

from agent_wechat import account, appmsg, bootstrap, chat_html, chat_md, mcp_server, messages, store
from test_msg_key_v10 import ACCT, FRIEND, T0, md5, wx  # noqa: F401  （夹具）


# ---------- F1：URL userinfo 正则的二次回溯 ----------

@pytest.mark.parametrize("value", [
    "://" + ":" * 200_000,                       # 修前 20 KB 就要 16 s
    "://a" + ":" * 200_000,
    "://a:" * 40_000,
])
def test_userinfo_regex_is_linear(value):
    t0 = time.perf_counter()
    appmsg._has_credential_param(value)
    assert time.perf_counter() - t0 < 1.0


@pytest.mark.parametrize("value,hit", [
    ("https://user:pw@host/x", True),
    ("https://user:@h/x", True),
    ("https://a:b:c@h/x", True),                 # 口令里可以有冒号
    ("https://h:8080?email=a@b.com", False),
    ("https://h:8080/#a@b", False),
])
def test_userinfo_still_matches_the_same_shapes(value, hit):
    assert bool(appmsg._URL_USERINFO.search(value)) is hit


# ---------- D13：紧跟 `;` / `&` 的 `name:value` 凭据 ----------

@pytest.mark.parametrize("value", [
    "a=1;Recall_sign:abcd1234;b=2",
    "pages/index?x=1&access_token:abcd1234",
    "pub=1;sessionid:XYZ",
    "a=1;sign:abcd",                             # 参数位上的整名 sign
])
def test_semicolon_name_colon_value_is_a_credential(value):
    assert appmsg._has_credential_param(value)
    assert appmsg.is_secret("weappinfo.pagepath", value)


@pytest.mark.parametrize("value", [
    "备注: token: xxx",                          # 无 ; & 前缀
    "token:abc",                                 # 行首不认
    "a token:abc",                               # 空白后不认
    "a=1;title:你好;b=2",                         # 名字不像凭据
    "a=1;sign_in:yes",                           # sign 不在尾
])
def test_colon_form_without_separator_or_with_clean_name_is_kept(value):
    assert not appmsg._has_credential_param(value)


# ---------- F12：Markdown 的 `_t` 要转义 `&` ----------

def test_md_escapes_ampersand_so_entities_are_not_decoded():
    assert chat_md._t("a &amp; b &lt;tag&gt; &copy;") == \
        "a &amp;amp; b &amp;lt;tag&amp;gt; &amp;copy;"
    assert chat_md._t("<x> & y") == "&lt;x&gt; &amp; y"
    # 用户内容走 _esc_md（内部先过 _t）：与 HTML 导出一致，渲染后是原文
    assert chat_md._esc_md("a &amp; b") == "a &amp;amp; b"


def test_md_indent_entity_is_added_after_t_and_not_double_escaped():
    out = chat_md._esc_md("    code & x")
    assert out.startswith("&#32;") and "&amp; x" in out and "&amp;#32;" not in out


def test_md_link_destination_is_not_escaped_but_text_is():
    a = appmsg.AppMsg(kind=appmsg.KIND_LINK, title="A & B", fields=(), quote=None,
                      link=appmsg.Link(url="https://mp.weixin.qq.com/s?a=1&b=2",
                                       title="A & B", des=None), file=None, transfer=None)
    lines = chat_md._appmsg_lines(a, None)
    link = next(x for x in lines if x.startswith("[A &amp; B]("))
    assert "](https://mp.weixin.qq.com/s?a=1&b=2)" in link       # 目的地原样，不二次转义


def test_md_and_html_show_the_same_text_for_entity_like_input():
    import html
    s = "a &amp; b &lt;tag&gt; &copy;"
    assert html.unescape(chat_md._esc_md(s)) == s
    assert html.unescape(chat_html._esc(s)) == s


# ---------- F2：lldb 不读 ~/.lldbinit、断点命令挂到刚设的断点 ----------

def test_lldb_runs_without_lldbinit_and_without_hardcoded_breakpoint_id(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(bootstrap.shutil, "which", lambda _: "/usr/bin/lldb")
    monkeypatch.setattr(bootstrap.account, "wechat_pids", lambda: (4242,))

    class Stop(Exception):
        pass

    def fake_popen(argv, **kw):
        seen["argv"] = argv
        script = argv[2].split("cat ", 1)[1].split(";", 1)[0].strip("'")
        seen["path"] = script
        seen["script"] = open(script).read()
        raise Stop

    monkeypatch.setattr(bootstrap.subprocess, "Popen", fake_popen)
    with pytest.raises(Stop):
        bootstrap.capture_passphrase_lldb(timeout=1)
    assert not os.path.exists(seen["path"])        # 非 OSError 的异常也不留 lldb 脚本
    assert "lldb -x " in seen["argv"][2]
    lines = seen["script"].splitlines()
    assert "breakpoint command add" in lines
    assert not any(ln.startswith("breakpoint command add ") for ln in lines)
    # 第十轮：命中后读完内存就 continue，让后面的命中也能收集；不再命中即 detach / quit
    body = lines[lines.index("breakpoint command add") + 1:lines.index("DONE")]
    assert body[-1] == "continue" and "detach" not in body and "quit" not in body, body


# ---------- F5：只在 root 下采用 SUDO_UID ----------

def test_owner_uid_ignores_sudo_uid_when_not_root(monkeypatch):
    monkeypatch.setenv("SUDO_UID", "4242")
    monkeypatch.setattr(account.os, "geteuid", lambda: 501)
    monkeypatch.setattr(account.os, "getuid", lambda: 501)
    assert account._owner_uid() == 501


def test_owner_uid_uses_sudo_uid_under_root(monkeypatch):
    monkeypatch.setenv("SUDO_UID", "4242")
    monkeypatch.setattr(account.os, "geteuid", lambda: 0)
    monkeypatch.setattr(account.os, "getuid", lambda: 0)
    assert account._owner_uid() == 4242


# ---------- F7：msg_key 数字段超 int64 ----------

_BIG = str(2 ** 63)
_MAX = str(2 ** 63 - 1)


def test_split_keys_reject_numbers_beyond_int64():
    p = md5(FRIEND)[:8]
    assert messages.split_short_key(f"{p}:{_BIG}:1") is None
    assert messages.split_short_key(f"{p}:1:{_BIG}") is None
    assert messages.split_short_key(f"{p}:1:{'9' * 5000}") is None     # 超 int 字符串上限也不抛
    assert messages.split_short_key(f"{p}:{_MAX}:{_MAX}") == (p, 2 ** 63 - 1, 2 ** 63 - 1)
    assert messages.split_key(f"a|b|c|{_BIG}|1") is None
    assert messages.split_key(f"a|b|c|1|{_BIG}") is None
    assert messages.split_key(f"a|b|c|1|-{_BIG}") is None
    assert messages.split_key(f"a|b|c|{_MAX}|{_MAX}").local_id == 2 ** 63 - 1


def _call(name, args):
    r = asyncio.run(mcp_server.server.call_tool(name, {**args, "account": ACCT}))
    return json.loads(r.content[0].text)


def test_mcp_overflowing_keys_are_not_found_not_internal_errors(wx):
    from agent_wechat import export
    wx([(i, T0 + i * 60, f"第{i}条") for i in range(1, 4)])
    export.run_export(ACCT)
    p = md5(FRIEND)[:8]
    good = f"{p}:2:{T0 + 120}"
    full = messages.row_key(ACCT, md5(FRIEND), "message_0.db", 2, T0 + 120)
    with store.open() as c:
        store.upsert_msg_parts(c, [(full, 5, None, None, zlib.compress(b"not xml"))])
        c.commit()
    for bad in (f"{p}:{_BIG}:1", f"{p}:1:{_BIG}",
                f"{ACCT}|{md5(FRIEND)}|message_0.db|{_BIG}|1"):
        ctx = _call("get_message_context", {"contact": "张三", "msg_key": bad})
        assert "error" in ctx and "内部错误" not in ctx["error"], ctx
        parts = _call("get_message_parts", {"contact": "张三", "keys": f"{good},{bad}"})
        assert "error" not in parts, parts
        assert parts["unparsed"] == 1 and parts["unanswered"] == [bad], parts


# ---------- 载荷里的整数超 int64 ----------

@pytest.mark.parametrize("raw,want", [
    (_MAX, 2 ** 63 - 1), (_BIG, None), (str(-2 ** 63), -2 ** 63), (str(-2 ** 63 - 1), None)])
def test_payload_integers_are_bounded_to_int64(raw, want):
    a = appmsg.parse("<msg><appmsg><type>57</type><refermsg><type>1</type>"
                     f"<svrid>{raw}</svrid></refermsg></appmsg></msg>").appmsg
    assert a is not None and a.quote is not None and a.quote.svrid == want


def test_a_type_beyond_int64_is_unknown():
    """`type` 也落库（`msg_parts.appmsg_type`）。"""
    a = appmsg.parse(f"<msg><appmsg><type>{'9' * 30}</type></appmsg></msg>").appmsg
    assert a is not None and a.kind == -1


# ---------- 超长字段路径 ----------

def test_huge_tag_names_do_not_blow_up_the_field_table():
    """一个上万字的标签名套几千个叶子：逐叶拼完整路径是平方级的。"""
    tag = "t" * 15_000
    raw = (f"<msg><appmsg><type>8</type><ok>正常字段</ok><{tag}>{'<a/>' * 3000}</{tag}>"
           "</appmsg></msg>")
    t0 = time.perf_counter()
    a = appmsg.parse(raw).appmsg
    assert time.perf_counter() - t0 < 1.0
    assert a is not None and a.fields == (("ok", "正常字段"),)


def test_field_path_cap_is_200_characters():
    kept, dropped = "a" * 198, "b" * 199                       # 再加 `.c` = 200 / 201
    a = appmsg.parse(f"<msg><appmsg><type>8</type><{kept}><c>1</c></{kept}>"
                     f"<{dropped}><c>2</c></{dropped}><{'d' * 201}>3</{'d' * 201}>"
                     "</appmsg></msg>").appmsg
    assert a is not None and a.fields == ((f"{kept}.c", "1"),)
