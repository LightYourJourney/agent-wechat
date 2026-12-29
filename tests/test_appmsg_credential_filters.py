"""第七轮审查：引用块凭据外泄、Markdown 链接目的地实体解码、凭据参数的 JSON / 多重编码形态、
pgrep 限定当前用户。"""
import dataclasses
import json
import os

import pytest

from agent_wechat import account, appmsg, chat_html, chat_md

_IMG = ('<?xml version="1.0"?>\n<msg><img aeskey="AESKEY0123" '
        'cdnthumburl="3057020100044b3049AAAA" length="100" /></msg>')
_LINK = ('<msg><appmsg appid=""><title>周报链接</title><type>5</type>'
         '<url>https://mp.weixin.qq.com/s/abc</url>'
         '<appattach><aeskey>AESKEY0123</aeskey>'
         '<cdnthumburl>3057020100044b3049AAAA</cdnthumburl></appattach></appmsg></msg>')
_FILE = ('<msg><appmsg appid=""><title>报告.pdf</title><type>6</type>'
         '<appattach><fileext>pdf</fileext><fileuploadtoken>TOKEN0123</fileuploadtoken>'
         '<cdnattachurl>https://c.example/x?filekey=FK0123</cdnattachurl></appattach>'
         '</appmsg></msg>')


def _quote_xml(ref_type, content: str) -> str:
    """一条引用（57），被引用消息的类型与 content 可控；content 按 XML 文本转义嵌入。"""
    from xml.sax.saxutils import escape
    t = "" if ref_type is None else f"<type>{ref_type}</type>"
    return ('<msg><appmsg><title>看这个</title><type>57</type><refermsg>'
            f'{t}<svrid>1</svrid><displayname>张三</displayname>'
            f'<content>{escape(content)}</content></refermsg></appmsg></msg>')


def _quote(ref_type, content: str) -> appmsg.Quote:
    return appmsg.parse(_quote_xml(ref_type, content)).appmsg.quote


_SECRETS = ("AESKEY0123", "3057020100044b3049", "TOKEN0123", "FK0123", "<msg", "&lt;")


@pytest.mark.parametrize("ref_type, content, expect", [
    pytest.param(3, _IMG, "[image]", id="图片"),
    pytest.param(3, "wxid_abc123:\n" + _IMG, "[image]", id="图片 + 群前缀"),
    pytest.param(3, "", "[image]", id="图片 content 为空"),
    pytest.param(34, "6443:1:\n", "[voice]", id="语音（非 XML 的内部串）"),
    pytest.param(49, _LINK, "[链接] 周报链接", id="链接卡"),
    pytest.param(49, _FILE, "[文件] 报告.pdf", id="文件"),
    pytest.param(49, "&lt;msg&gt;&lt;appmsg&gt;", "[appmsg]", id="二次转义的 XML 解不开"),
    pytest.param(49, '<!DOCTYPE x [<!ENTITY a "b">]><msg/>', "[appmsg]", id="危险载荷"),
    pytest.param(None, _IMG, "[unknown]", id="无类型但是 XML"),
])
def test_quote_of_non_text_message_is_a_placeholder_not_inner_xml(ref_type, content, expect):
    q = _quote(ref_type, content)
    assert q.content == expect
    dumped = json.dumps(dataclasses.asdict(q), ensure_ascii=False)
    for s in _SECRETS:
        assert s not in dumped, f"{s} 漏进了引用块"


@pytest.mark.parametrize("ref_type, content", [
    pytest.param(1, "<1000，能完美 Linux", id="文本以 < 开头仍是正文"),
    pytest.param(1, "你发的 https://cdn.example/x?token=S9 打不开", id="文本里的凭据形态是用户正文"),
    pytest.param(10000, "引用内容已撤回", id="系统提示"),
    pytest.param(None, "明天开会", id="无类型的纯文本"),
])
def test_quote_of_text_keeps_user_content(ref_type, content):
    assert _quote(ref_type, content).content == content


def test_quote_placeholder_reaches_both_renderers_without_secrets():
    a = appmsg.parse(_quote_xml(49, _FILE)).appmsg
    md = "\n".join(chat_md._appmsg_lines(a, None))
    html = chat_html._quote_block(a.quote, None)
    for out in (md, html):
        assert "报告.pdf" in out
        assert "TOKEN0123" not in out and "FK0123" not in out


# ---------- chat_md：链接目的地里的 HTML 实体 ----------

def _md_link(url: str) -> str:
    a = appmsg.AppMsg(kind=appmsg.KIND_LINK, title="t", fields=(), quote=None,
                      link=appmsg.Link(url=url, title="点我", des=None), file=None, transfer=None)
    return "\n".join(chat_md._appmsg_lines(a, None))


@pytest.mark.parametrize("url", [
    "https://evil.example&sol;@mp.weixin.qq.com/s/abc",
    "https://evil.example&#47;@mp.weixin.qq.com/s/abc",
    "https://evil.example&#x2F;@mp.weixin.qq.com/s/abc",
])
def test_md_link_with_entity_in_destination_is_not_clickable(url):
    """CommonMark 会解码目的地里的实体：`&sol;` 渲染后是 `/`，真实主机变成 evil.example，
    而徽章印的是 mp.weixin.qq.com。含实体形态的 URL 退成纯文本。"""
    out = _md_link(url)
    assert "](" not in out
    assert "mp.weixin.qq.com" in out, "退成纯文本后 URL 仍要看得见"


def test_md_link_with_plain_query_string_stays_clickable():
    url = "https://mp.weixin.qq.com/s?__biz=MzA&mid=1&idx=2&sn=ab;x=1"
    assert f"[点我]({url})" in _md_link(url)


# ---------- 凭据参数：JSON 形态 ----------

@pytest.mark.parametrize("value", [
    '{"access_token":"abc"}',
    '{"recall_sign": "abc"}',
    '{"sign" : "abc"}',
    '{\\"session_id\\":\\"abc\\"}',
])
def test_json_shaped_credential_is_caught(value):
    assert appmsg._has_credential_param(value)


@pytest.mark.parametrize("value", [
    '{"title":"abc"}',
    '{"has_key": true}',
    '{"designer":"x"}',
])
def test_json_shaped_plain_names_are_not_caught(value):
    assert not appmsg._has_credential_param(value)


def test_json_credential_field_is_dropped_from_fields():
    a = appmsg.parse('<msg><appmsg><title>t</title><type>33</type>'
                     '<extinfo>{"recall_sign":"SIGN0123","x":"1"}</extinfo>'
                     '</appmsg></msg>').appmsg
    assert not any("SIGN0123" in v for _, v in a.fields)


# ---------- 凭据参数：多重百分号编码 ----------

@pytest.mark.parametrize("value", [
    "https://a.example/?u=https%253A%252F%252Fb.com%252F%253Ftoken%253Dabc",   # 两重
    "https://a.example/?u=https%25253A%25252F%25252Fb.com%25252F%25253Ftoken%25253Dabc",  # 三重
])
def test_multiply_encoded_credential_is_caught(value):
    assert appmsg._has_credential_param(value)


def test_multiply_encoded_plain_url_is_not_caught():
    assert not appmsg._has_credential_param(
        "https://a.example/?u=https%253A%252F%252Fb.com%252F%253Fpage%253D2")


# ---------- wechat_pids：只认当前用户的微信 ----------

def _capture(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return type("R", (), {"stdout": "1234\n"})()

    monkeypatch.setattr(account, "_run", fake_run)
    return seen


def test_wechat_pids_is_scoped_to_current_uid(monkeypatch):
    monkeypatch.delenv("SUDO_UID", raising=False)
    seen = _capture(monkeypatch)
    assert account.wechat_pids() == (1234,)
    assert seen["argv"] == ["pgrep", "-x", "-u", str(os.getuid()), "WeChat"]


def test_wechat_pids_under_sudo_uses_the_invoking_user(monkeypatch):
    monkeypatch.setenv("SUDO_UID", "501")
    monkeypatch.setattr(account.os, "geteuid", lambda: 0)     # sudo 提权到 root 才认 SUDO_UID
    seen = _capture(monkeypatch)
    account.wechat_pids()
    assert seen["argv"] == ["pgrep", "-x", "-u", "501", "WeChat"]


def test_wechat_pids_ignores_a_malformed_sudo_uid(monkeypatch):
    monkeypatch.setenv("SUDO_UID", "root;x")
    seen = _capture(monkeypatch)
    account.wechat_pids()
    assert seen["argv"] == ["pgrep", "-x", "-u", str(os.getuid()), "WeChat"]
