"""超长数字字符引用不让 `normalize` 抛（extras 回填不再整条中止）；字段表认得 XML 属性形态的凭据。

全部合成载荷 / 合成加密库，不碰真实数据目录。
"""
from __future__ import annotations

import zlib

import pytest

from agent_wechat import appmsg, msgextra, private, reader
from test_msg_key_v10 import wx  # noqa: F401  （夹具）
from test_reader_export_pipeline import ACCT, FRIEND, SELF, T0, build_shard

_LONG_DEC = "&#" + "1" * 6000 + ";"          # 超过 int() 的 4300 位上限
_LONG_HEX = "&#x" + "f" * 6000 + ";"


# ---------------------------------------------------------------- 1. 超长字符引用

@pytest.mark.parametrize("ref", [_LONG_DEC, _LONG_HEX, "&#11141120;", "&#x110000;"],
                         ids=["超长十进制", "超长十六进制", "越界十进制", "越界十六进制"])
def test_normalize_drops_an_out_of_range_or_overlong_charref_without_raising(ref):
    assert appmsg.normalize(f"<msg>{ref}</msg>") == "<msg></msg>"


def test_normalize_keeps_legal_charrefs_with_leading_zeros():
    """前导零不改变码位：`&#0000000065;` 是合法的 'A'，按位数一刀切会把它误删。"""
    s = "<msg>&#0000000065;&#x000000041;&#10;&#1114111;</msg>"
    assert appmsg.normalize(s) == s


def test_extras_feed_survives_a_location_with_an_overlong_charref(wx):  # noqa: F811
    """修前：`iter_extras_input` 在 try 外调 `normalize`，裸 ValueError 让整次 extras 回填中止，
    且每次重跑都卡在同一条上。修后：这条照常供料（引用被删），后面的行也进得来。"""
    wx([(1, T0 + 1, "占位")])            # 夹具：合成目录 + 密钥缓存；分片下面按需重建
    bad = f'<msg><location x="1" y="2" label="{_LONG_DEC}" poiname="甲"/></msg>'
    good = '<msg><location x="3" y="4" label="乙地" poiname="乙"/></msg>'
    build_shard(private.XWECHAT_FILES, ACCT, "message_0.db",
                {FRIEND: [(1, 48, 1, T0 + 1, bad, 0), (2, 48, 1, T0 + 2, good, 0)]},
                [FRIEND, SELF])
    got = list(reader.MessageReader(ACCT).iter_extras_input())
    assert [t for _k, t, _p in got] == [48, 48]
    first = msgextra.parse(48, zlib.decompress(got[0][2]).decode())
    assert first is not None and dict(first.fields)["poiname"] == "甲"


# ---------------------------------------------------------------- 2. 属性形态的凭据

def _link_with(leaf_value: str) -> str:
    from xml.sax.saxutils import escape
    return ('<msg><appmsg appid=""><title>看这个</title><type>5</type>'
            '<url>https://mp.weixin.qq.com/s/abc</url>'
            f'<thumbxml>{escape(leaf_value)}</thumbxml>'
            '<sourcedisplayname>某公众号</sourcedisplayname></appmsg></msg>')


@pytest.mark.parametrize("leaf", [
    pytest.param('<img aeskey="AK0123" cdnthumburl="3057AAAA" length="1"/>', id="aeskey-双引号"),
    pytest.param("<img length='1' cdnmidimgurl='3057BBBB'/>", id="cdnmidimgurl-单引号"),
    pytest.param('<img filekey="FK0123"/>', id="filekey"),
    pytest.param('<a\tauthkey="AU0123"/>', id="authkey-制表符分隔"),
])
def test_a_leaf_carrying_an_xml_attribute_credential_is_dropped(leaf):
    res = appmsg.parse(_link_with(leaf))
    assert res.appmsg is not None
    fields = dict(res.appmsg.fields)
    assert "thumbxml" not in fields, fields
    assert fields.get("sourcedisplayname") == "某公众号", "其它字段不受影响"


# ---------------------------------------------------------------- 3. 凭据看「name=」形态，不看子串

@pytest.mark.parametrize("leaf", [
    pytest.param('<x token="T0123" sessionid="S0123" pass_ticket="P0123" signature="G0123"/>',
                 id="通用敏感名-属性形态"),
    pytest.param("<x a='1' access_token = 'T0123'/>", id="等号两侧带空格"),
    pytest.param('&lt;img aeskey="AK0123"/&gt;', id="再转义一层的内层XML"),
])
def test_a_leaf_carrying_a_generic_attribute_credential_is_dropped(leaf):
    """修前：只认固定的几个标记子串，`token=` / `sessionid=` 这类属性形态原样进字段表。"""
    fields = dict(appmsg.parse(_link_with(leaf)).appmsg.fields)
    assert "thumbxml" not in fields, fields


def test_plain_text_that_merely_mentions_aeskey_is_kept():
    """修前：type 33 的 des 写着 "How to set AESKey in nginx" 也被整条丢（子串命中）。
    没有 `name=` 形态的普通正文要保留。"""
    raw = ('<msg><appmsg><title>小程序</title><type>33</type>'
           '<des>How to set AESKey in nginx</des></appmsg></msg>')
    fields = dict(appmsg.parse(raw).appmsg.fields)
    assert fields.get("des") == "How to set AESKey in nginx", fields


def test_forward_item_text_that_mentions_a_marker_is_kept():
    """转发子项的标题 / 发送人经 `_credential_shaped` 走同一判据：只是提到 cdnurl / aeskey
    的字不是凭据，不该被丢；真带 `name=` 形态的照丢。"""
    import html
    inner = ('<recordinfo><datalist>'
             '<dataitem datatype="5"><datatitle>cdnurl 配置说明</datatitle>'
             '<sourcename>AESKey 小组</sourcename><sourcetime>2026-01-01 10:00</sourcetime>'
             '</dataitem>'
             '<dataitem datatype="5"><datatitle>看 &lt;img aeskey="AK0123"/&gt;</datatitle>'
             '<sourcename>某人 token="T0123"</sourcename><sourcetime>2026-01-01</sourcetime>'
             '</dataitem></datalist></recordinfo>')
    raw = ('<msg><appmsg><title>聊天记录</title><type>19</type>'
           f'<recorditem>{html.escape(inner)}</recorditem></appmsg></msg>')
    kept, dropped = appmsg.parse(raw).appmsg.children
    assert kept.text == "[链接] cdnurl 配置说明" and kept.sender == "AESKey 小组"
    assert dropped.text == "[链接]" and dropped.sender is None


def test_system_quote_that_mentions_aeskey_is_given_verbatim():
    import xml.etree.ElementTree as ET
    ref = ET.fromstring("<refermsg><type>10000</type><content/></refermsg>")
    ref.find("content").text = "AESKey 是什么意思"
    assert appmsg._quote_content(ref) == "AESKey 是什么意思"
