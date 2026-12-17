"""第十轮：合并转发（appmsg 19）的内层 `<recorditem>` 解析成子消息列表。

白名单四项（发送人显示名 / 可读时间 / 子项类型 / 正文），凭据 / CDN / 文件路径 / 链接 URL
一个都不往外走；条数与正文长度设上限并计数；内层走同一个安全解析（拒 DTD / 实体），解不开
不影响外层。`get_message_parts` 出 `children`，会话导出渲染子消息，子消息正文进辅助 FTS
（`matched_in: "forwarded"`），也进向量文档（见 test_forward_vector_doc.py）。
"""
from __future__ import annotations

import dataclasses
import html
import pathlib

from agent_wechat import appmsg, mcp_server, messages, search, store, usecases

from test_chat_export import ACCT as EXPORT_ACCT, _html, chat_env, con  # noqa: F401
from test_mcp_server import _backfill
from test_reader_export_pipeline import ACCT as WX_ACCT

SECRET = "QZXFWDSECRETKEY"


def item(datatype: int, body: str = "", *, sender: str = "王五",
         time: str = "2026-11-30 10:00", title: str = "") -> str:
    """一条 `<dataitem>`，带上真机同族的敏感子元素（头像地址、CDN、密钥、路径、链接）。"""
    return (f'<dataitem datatype="{datatype}" dataid="d{datatype}">'
            + (f'<datadesc>{html.escape(body)}</datadesc>' if body else '')
            + (f'<datatitle>{html.escape(title)}</datatitle>' if title else '')
            + f'<sourcename>{sender}</sourcename><sourcetime>{time}</sourcetime>'
            f'<sourceheadurl>http://head.invalid/h?token={SECRET}</sourceheadurl>'
            f'<cdndataurl>http://cdn.invalid/x</cdndataurl><cdndatakey>{SECRET}</cdndatakey>'
            f'<fullmd5>0123456789abcdef0123456789abcdef</fullmd5>'
            f'<datapath>/Users/you/Library/x.dat</datapath>'
            f'<link>https://example.invalid/a?sign={SECRET}</link></dataitem>')


def forward_xml(items: list[str], *, inner_prefix: str = "") -> str:
    record = (inner_prefix + '<recordinfo><title>群聊的聊天记录</title><desc>摘要</desc>'
              f'<datalist count="{len(items)}">' + "".join(items) + '</datalist></recordinfo>')
    return ('<msg><appmsg><title>群聊的聊天记录</title><type>19</type><des>摘要</des>'
            f'<recorditem>{html.escape(record)}</recorditem></appmsg></msg>')


BASIC = forward_xml([item(1, "周五下午团建"), item(2), item(5, title="一篇攻略"),
                     item(8, title="名单.xlsx"), item(99, sender="赵六")])


# ================================================================ 解析

def test_children_are_parsed_with_only_the_four_whitelisted_fields():
    a = appmsg.parse(BASIC).appmsg
    assert a is not None and a.kind == 19
    assert [(c.sender, c.time, c.datatype, c.text) for c in a.children] == [
        ("王五", "2026-11-30 10:00", 1, "周五下午团建"),
        ("王五", "2026-11-30 10:00", 2, "[图片]"),
        ("王五", "2026-11-30 10:00", 5, "[链接] 一篇攻略"),
        ("王五", "2026-11-30 10:00", 8, "[文件] 名单.xlsx"),
        ("赵六", "2026-11-30 10:00", 99, "[datatype:99]"),
    ]
    assert [f.name for f in dataclasses.fields(appmsg.ForwardItem)] == \
        ["sender", "time", "datatype", "text"]
    dumped = repr(a)
    for leak in (SECRET, "cdn.invalid", "head.invalid", "/Users/you", "example.invalid",
                 "0123456789abcdef"):
        assert leak not in dumped, leak
    assert not any("recorditem" in k for k, _ in a.fields), "内层载荷仍不进字段表"
    assert ("des", "摘要") in a.fields, "同层的可读摘录照常在字段表里"


def test_count_and_length_caps_are_counted():
    many = forward_xml([item(1, f"第{i}条") for i in range(appmsg._FORWARD_MAX_ITEMS + 30)]
                       + [])
    a = appmsg.parse(many).appmsg
    assert len(a.children) == appmsg._FORWARD_MAX_ITEMS and a.children_omitted == 30
    long = appmsg.parse(forward_xml([item(1, "长" * 2000), item(1, "短")])).appmsg
    assert len(long.children[0].text) == appmsg._FORWARD_TEXT_MAX
    assert long.children[0].text.endswith("…") and long.children[1].text == "短"
    assert long.children_clipped == 1 and long.children_omitted == 0


def test_dtd_or_entities_in_the_inner_xml_are_rejected_but_the_outer_still_parses():
    for evil in ('<!DOCTYPE r [<!ENTITY x "boom">]>', '<!ENTITY x "boom">'):
        res = appmsg.parse(forward_xml([item(1, "正文")], inner_prefix=evil))
        assert res.reason is None and res.appmsg.title == "群聊的聊天记录"
        assert res.appmsg.children == ()


def test_malformed_or_missing_inner_xml_yields_no_children():
    broken = ('<msg><appmsg><title>t</title><type>19</type>'
              '<recorditem>&lt;recordinfo&gt;&lt;datalist&gt;&lt;dataitem</recorditem>'
              '</appmsg></msg>')
    assert appmsg.parse(broken).appmsg.children == ()
    bare = '<msg><appmsg><title>t</title><type>19</type></appmsg></msg>'
    assert appmsg.parse(bare).appmsg.children == ()
    no_list = ('<msg><appmsg><title>t</title><type>19</type><recorditem>'
               + html.escape('<recordinfo><title>x</title></recordinfo>')
               + '</recorditem></appmsg></msg>')
    assert appmsg.parse(no_list).appmsg.children == ()


def test_oversized_inner_xml_is_not_parsed():
    huge = forward_xml([item(1, "x" * 400)] * 3000)
    assert len(huge) > appmsg._FORWARD_MAX_XML
    assert appmsg.parse(huge).appmsg.children == ()


def test_nested_chat_records_are_not_recursed():
    nested = ('<dataitem datatype="17"><datatitle>里层的聊天记录</datatitle>'
              '<sourcename>王五</sourcename><recordxml><recordinfo><datalist count="1">'
              + item(1, "里层的话") + '</datalist></recordinfo></recordxml></dataitem>')
    a = appmsg.parse(forward_xml([nested, item(1, "外层的话")])).appmsg
    assert [c.text for c in a.children] == ["[聊天记录] 里层的聊天记录", "外层的话"]


def test_titles_that_look_like_credentials_or_xml_are_dropped():
    a = appmsg.parse(forward_xml([item(5, title=f"https://x.invalid/?token={SECRET}"),
                                  item(8, title="<msg>x</msg>")])).appmsg
    assert [c.text for c in a.children] == ["[链接]", "[文件]"]


def test_only_kind_19_gets_children():
    quote_with_record = ('<msg><appmsg><title>t</title><type>57</type><refermsg><type>1</type>'
                         '<content>原话</content></refermsg><recorditem>'
                         + html.escape('<recordinfo><datalist>' + item(1, "转发")
                                       + '</datalist></recordinfo>')
                         + '</recorditem></appmsg></msg>')
    assert appmsg.parse(quote_with_record).appmsg.children == ()


def test_aux_text_of_a_forward_is_its_children_bodies():
    a = appmsg.parse(BASIC).appmsg
    kind, text = appmsg.aux_text(a)
    # 合成的类型占位（`[图片]` / `[datatype:99]`）不入索引，带标题的只留标题（第十轮审查）
    assert kind == "forwarded" and text.split("\n") == ["周五下午团建", "一篇攻略", "名单.xlsx"]
    assert SECRET not in text
    # 子消息也进向量文档（第十轮 code review）：见 test_forward_vector_doc.py


# ================================================================ 检索

def _seed_forward(c, key: str, xml: str) -> None:
    ck = key.split("|")[1]
    c.execute("INSERT INTO messages (msg_key, account, chat_md5, chat_id, shard, local_id, ts,"
              " msg_type, is_self, content, exported_at) VALUES (?,?,?,?,?,?,?,?,?,?,0)",
              (key, "acct", ck, "wxid_testacct02", "message_0.db", int(key.split("|")[3]),
               int(key.split("|")[4]), 49, 0, "[appmsg: 群聊的聊天记录]"))
    _, part = appmsg.to_part(key, xml)
    store.upsert_msg_parts(c, [part.row()], aux={key: part.aux})
    c.commit()


def test_forwarded_children_are_searchable_as_matched_in_forwarded(con):
    key = messages.row_key("acct", "a" * 32, "message_0.db", 1, 100)
    _seed_forward(con, key, BASIC)
    (hit,) = search.search("下午团建", account="acct")["hits"]
    assert hit["msg_key"] == key and hit["matched_in"] == "forwarded"
    assert search.search(SECRET, account="acct")["hits"] == []
    assert search.search("cdn.invalid", account="acct")["hits"] == []


# ================================================================ get_message_parts / 会话导出

def test_get_message_parts_returns_children_and_omits_empty_ones(monkeypatch):
    cm = messages.chat_md5("wxid_friend")
    fwd = messages.row_key(WX_ACCT, cm, "message_0.db", 1, 100)
    link = messages.row_key(WX_ACCT, cm, "message_0.db", 2, 101)
    _backfill([(None, fwd, BASIC),
               (None, link, '<msg><appmsg><title>t</title><type>5</type></appmsg></msg>')],
              monkeypatch)
    env = mcp_server.get_message_parts(contact="张三", keys=f"{fwd},{link}",
                                       account=WX_ACCT)
    by_key = {p["msg_key"]: p for p in env["parts"]}
    assert by_key[fwd]["children"][0] == {"sender": "王五", "time": "2026-11-30 10:00",
                                          "datatype": 1, "text": "周五下午团建"}
    assert "children_omitted" not in by_key[fwd] and "children_clipped" not in by_key[fwd]
    assert "children" not in by_key[link], "为空不出现"
    assert SECRET not in str(env)


def test_get_message_parts_reports_truncation_counts(monkeypatch):
    cm = messages.chat_md5("wxid_friend")
    key = messages.row_key(WX_ACCT, cm, "message_0.db", 1, 100)
    xml = forward_xml([item(1, "长" * 900)] + [item(1, "x")] * (appmsg._FORWARD_MAX_ITEMS + 2))
    _backfill([(None, key, xml)], monkeypatch)
    (p,) = mcp_server.get_message_parts(contact="张三", keys=key, account=WX_ACCT)["parts"]
    assert p["children_omitted"] == 3 and p["children_clipped"] == 1


def test_chat_export_renders_children_in_html_and_markdown(con, chat_env):
    key = f"{EXPORT_ACCT}|aaaa|message_0.db|1|101"
    con.execute("INSERT INTO messages (msg_key, account, chat_md5, chat_id, shard, local_id, ts,"
                " msg_type, is_self, content, exported_at) VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                (key, EXPORT_ACCT, "aaaa", "wxid_testacct02", "message_0.db", 1, 101, 49, 0,
                 "[appmsg: 群聊的聊天记录]"))
    _, part = appmsg.to_part(key, forward_xml([item(1, "周五下午团建"), item(2, sender="")]
                                              + [item(1, "y")] * appmsg._FORWARD_MAX_ITEMS))
    store.upsert_msg_parts(con, [part.row()], aux={key: part.aux})
    con.commit()
    res = usecases.chat_export("wxid_testacct02", out_dir=str(chat_env), account=EXPORT_ACCT)
    page = _html(res)
    md = pathlib.Path(next(f for f in res.files if f.endswith(".md"))).read_text(encoding="utf-8")
    for text in (page, md):
        assert "周五下午团建" in text and "王五 · 2026-11-30 10:00" in text
        assert "另有 2 条子消息超过上限未列出" in text
        for leak in (SECRET, "cdn.invalid", "/Users/you", "example.invalid"):
            assert leak not in text, leak
    assert "（未署名） · 2026-11-30 10:00" in page, "发送人为空用引用那条的占位"
