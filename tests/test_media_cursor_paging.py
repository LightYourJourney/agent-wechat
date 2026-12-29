"""get_message_media / `media locate` 的游标翻页：两页之间索引里增删了媒体消息，续取也不重不漏。

此前按 offset 翻页（最新在前）：两页之间写进 k 条更新的媒体消息，第二页会重复 k 条；删掉 k 条
会漏 k 条。现在 next_cursor 编码本页最后一条的排序键 `(ts, msg_key)`（与 SQL 的
`ORDER BY ts DESC, msg_key DESC` 一致），续取只要「排在它后面的」。全部用合成数据。
"""
import asyncio
import base64
import json
import string
import zlib

import pytest

from agent_wechat import errors, export, mcp_server, messages, store, usecases
from agent_wechat.usecases import media as uc_media
from helpers import mk_row
from test_msg_key_v10 import ACCT, FRIEND, T0, wx  # noqa: F401  （夹具）


def _call(name, args):
    r = asyncio.run(mcp_server.server.call_tool(name, {**args, "account": ACCT}))
    return json.loads(r.content[0].text)


def _index(rows):
    with store.open() as c:
        store.upsert_batch(c, rows)
        c.commit()


def _img(lid, ts):
    return mk_row(ACCT, FRIEND, lid, "[image]", msg_type=messages.TYPE_IMAGE, ts=ts)


@pytest.fixture()
def images(wx, tmp_path):
    """张三会话里 20 条图片消息（其中 6 条同秒）。"""
    wx([(1, T0, "x")])
    export.run_export(ACCT)
    _index([_img(100 + i, T0 + 10 + (i if i >= 6 else 0)) for i in range(20)])
    return {"contact": "张三", "out_dir": str(tmp_path / "home" / "media")}


def _keys(res):
    return [m["msg_key"] for m in res["messages"]]


def test_a_newer_media_message_between_pages_is_not_repeated(images):
    full = _keys(_call("get_message_media", {**images, "limit": 500}))
    first = _call("get_message_media", {**images, "limit": 5})
    assert _keys(first) == full[:5] and first["truncated"] is True
    _index([_img(900, T0 + 10_000)])                                  # 比第一页都新
    second = _call("get_message_media", {**images, "limit": 5, "cursor": first["next_cursor"]})
    assert _keys(second) == full[5:10], "两页之间新写入的消息让第二页重复了"


def test_a_deleted_media_message_between_pages_is_not_skipped(images):
    full = _keys(_call("get_message_media", {**images, "limit": 500}))
    first = _call("get_message_media", {**images, "limit": 5})
    with store.open() as c:
        c.execute("DELETE FROM messages WHERE local_id = ? AND msg_type = ?",
                  (119, messages.TYPE_IMAGE))                         # 第一页里最新的那条
        c.commit()
    second = _call("get_message_media", {**images, "limit": 5, "cursor": first["next_cursor"]})
    assert _keys(second) == full[5:10], "两页之间删掉的消息让第二页漏了"


def test_same_second_messages_split_across_pages_join_up(images):
    """同秒的 6 条跨页：排序键是 (ts, msg_key) 全序，按 4 条一页翻完与一次答完逐条一致。"""
    full = _keys(_call("get_message_media", {**images, "limit": 500}))
    got, cursor = [], None
    for _ in range(10):
        res = _call("get_message_media", {**images, "limit": 4,
                                          **({"cursor": cursor} if cursor else {})})
        got += _keys(res)
        cursor = res.get("next_cursor")
        if cursor is None:
            break
    assert got == full


def test_usecase_cursor_follows_the_budget_cut(images):
    """入口按篇幅预算截断（`head`）后，next_cursor 指向实际返回的最后一条。"""
    res = usecases.message_media("张三", account=ACCT, limit=500)
    cut = res.head(3)
    nxt = usecases.message_media("张三", account=ACCT, limit=500, cursor=cut.next_cursor)
    assert [s.msg_key for s in nxt.states] == [s.msg_key for s in res.states[3:]]


def _b64(raw: bytes) -> str:
    """带对得上的校验和：下面每一条要因各自的内容被拒，而不是只因校验不符。"""
    body = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return f"m2.{body}.{zlib.crc32(raw):08x}"


BAD_CURSORS = [
    "garbage", "m2.!!!", "m2.\ud83d", _b64(b"\xff\xfe"), _b64(b"not json"),
    _b64(b"{}"), _b64(b'[1, "a", 3]'), _b64(b'["1", "a"]'), _b64(b'[true, "a"]'),
    _b64(b'[1, 2]'), _b64(json.dumps([1 << 63, "a"]).encode()),
    _b64(b'[1, "\\ud83d"]'), _b64(b"[" * 100_000 + b"]" * 100_000),
]


def test_a_tampered_cursor_is_an_input_error(images):
    for bad in BAD_CURSORS:
        with pytest.raises(errors.SearchInputError, match="cursor"):
            usecases.message_media("张三", account=ACCT, cursor=bad)
        res = _call("get_message_media", {**images, "cursor": bad})
        assert "cursor" in res.get("error", ""), (bad, res)


def test_a_cursor_with_any_single_character_miscopied_is_rejected(images):
    cur = usecases.message_media("张三", account=ACCT, limit=5).next_cursor
    assert cur and usecases.message_media("张三", account=ACCT, cursor=cur)      # 原样的收下
    accepted = []
    for i, old in enumerate(cur):
        for new in (string.ascii_letters + string.digits + "-_.").replace(old, ""):
            try:
                uc_media._decode_cursor(cur[:i] + new + cur[i + 1:], "")
            except errors.SearchInputError:
                continue
            accepted.append((i, old, new))
    assert accepted == []


def test_an_empty_cursor_is_no_cursor(images):
    """空串当作没给（模型常把没用的参数填成 ""，终审 B；与检索类工具同口径）。"""
    assert (usecases.message_media("张三", account=ACCT, cursor="")
            == usecases.message_media("张三", account=ACCT))


@pytest.mark.parametrize("legacy", [False, True])
def test_media_hides_pending_purge_before_pagination_and_key_lookup(images, legacy):
    from agent_wechat import exclusions

    row = _img(119, T0 + 29)
    key = row["msg_key"]
    with store.open() as con:
        exclusions.add(con, [(messages.legacy_key(key) if legacy else key, ACCT, row["chat_md5"])])
    first = _call("get_message_media", {**images, "limit": 1})
    assert _keys(first) == [messages.short_key(_img(118, T0 + 28)["msg_key"])]
    assert first["truncated"] and first["next_cursor"]
    short = messages.short_key(key)
    by_key = _call("get_message_media", {**images, "keys": short})
    assert by_key["messages"] == [] and by_key["unanswered"] == [short]
