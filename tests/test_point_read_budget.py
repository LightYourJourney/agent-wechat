"""按消息点读的三个工具（get_message_media / get_message_parts / get_message_context）的篇幅预算：
与检索类工具同一个 `fit_budget` 口径，超了截断并标 truncated；get_message_media 另有
cursor / next_cursor 续取，翻完与不截断时的全集一致。keys 条数有上限。全部用合成数据。"""
import asyncio
import json

import pytest

from agent_wechat import mcp_budget
from agent_wechat import appmsg, export, mcp_server, messages, store, usecases
from helpers import mk_row
from test_msg_key_v10 import ACCT, FRIEND, T0, wx  # noqa: F401  （夹具）


def _call(name, args):
    r = asyncio.run(mcp_server.server.call_tool(name, {**args, "account": ACCT}))
    return json.loads(r.content[0].text)


def _index(rows):
    with store.open() as c:
        store.upsert_batch(c, rows)
        c.commit()


@pytest.fixture()
def images(wx, tmp_path):
    """张三会话里 30 条图片消息（其中 6 条同秒），本机都没有本体（status 全是 gone）。"""
    wx([(1, T0, "x")])
    export.run_export(ACCT)
    _index([mk_row(ACCT, FRIEND, 100 + i, "[image]", msg_type=messages.TYPE_IMAGE,
                   ts=T0 + 10 + (i if i >= 6 else 0)) for i in range(30)])
    return {"contact": "张三", "out_dir": str(tmp_path / "home" / "media")}


def _media_pages(args):
    pages, cursor = [], None
    for _ in range(40):
        res = _call("get_message_media", {**args, **({"cursor": cursor} if cursor else {})})
        assert "error" not in res, res
        pages.append(res)
        if "next_cursor" not in res:
            return pages
        assert res["next_cursor"] != cursor, "原地打转"
        cursor = res["next_cursor"]
    pytest.fail("40 页还没翻完")


def test_media_over_budget_is_truncated_and_pages_back_to_the_full_set(images, monkeypatch):
    full = _call("get_message_media", {**images, "limit": 500})
    assert full["truncated"] is False and "next_cursor" not in full
    assert len(full["messages"]) == 30
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 300)
    first = _call("get_message_media", {**images, "limit": 500})
    n = len(first["messages"])
    assert 0 < n < 30
    assert first["truncated"] is True and "cursor" in first["hint"]
    nxt = _call("get_message_media", {**images, "limit": 500, "cursor": first["next_cursor"]})
    assert nxt["messages"][0]["msg_key"] == full["messages"][n]["msg_key"]   # 接着实际给出的最后一条
    # counts / by_kind 只算本页给出的那些
    assert sum(first["counts"].values()) == n == first["by_kind"]["image"]["gone"]
    pages = _media_pages({**images, "limit": 500})
    got = [m["msg_key"] for p in pages for m in p["messages"]]
    assert got == [m["msg_key"] for m in full["messages"]]          # 不重、不漏、同序
    assert pages[-1]["truncated"] is False


def test_media_limit_pages_join_up_exactly(images):
    """按 limit 翻页（同秒的 6 条跨页也不重不漏）；最后一页恰好取尽时不再给 next_cursor。"""
    full = _call("get_message_media", {**images, "limit": 500})
    pages = _media_pages({**images, "limit": 6})
    assert [len(p["messages"]) for p in pages] == [6] * 5
    assert [m["msg_key"] for p in pages for m in p["messages"]] == \
        [m["msg_key"] for m in full["messages"]]


def test_media_keys_path_pages_too(images):
    full = _call("get_message_media", {**images, "limit": 500})
    keys = ",".join(m["msg_key"] for m in full["messages"])
    pages = _media_pages({**images, "keys": keys, "limit": 7})
    assert [m["msg_key"] for p in pages for m in p["messages"]] == \
        [m["msg_key"] for m in full["messages"]]


def test_media_rejects_too_many_keys_and_a_bad_cursor(images):
    res = _call("get_message_media", {**images, "keys": ",".join(f"k{i}" for i in range(501))})
    assert "keys 最多 500" in res["error"]
    res = _call("get_message_media", {**images, "cursor": "x"})
    assert "cursor" in res["error"]


def _part(key, title):
    return usecases.MessagePart(key, appmsg.AppMsg(kind=5, title=title, fields=(), quote=None,
                                                   link=None, file=None, transfer=None), None)


def test_parts_over_budget_name_the_omitted_keys(wx, monkeypatch):
    wx([(1, T0, "x")])
    export.run_export(ACCT)
    keys = [f"{ACCT}|{'a' * 32}|message_0.db|{i}|{T0}" for i in range(6)]
    fake = usecases.MessagePartsResult(parts=tuple(_part(k, "长" * 600) for k in keys),
                                       unparsed=0, rejected=0, dropped_blobs=0, backfilled=True)
    monkeypatch.setattr(usecases, "message_parts", lambda *a, **k: fake)
    assert _call("get_message_parts", {"contact": "张三", "keys": "x"})["truncated"] is False
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 1500)
    res = _call("get_message_parts", {"contact": "张三", "keys": "x"})
    n = len(res["parts"])
    assert 0 < n < 6 and res["truncated"] is True
    assert res["omitted_keys"] == [messages.short_key(k) for k in keys[n:]]
    assert "keys" in res["hint"]


def test_parts_rejects_too_many_keys(wx):
    wx([(1, T0, "x")])
    export.run_export(ACCT)
    res = _call("get_message_parts", {"contact": "张三",
                                      "keys": ",".join(f"k{i}" for i in range(51))})
    assert "keys 最多 50" in res["error"]


def test_context_over_budget_drops_the_farthest_and_keeps_the_target(wx, monkeypatch):
    wx([(i, T0 + i, f"第{i}条" + "长" * 400) for i in range(1, 22)])
    export.run_export(ACCT)
    with store.open() as c:
        target = c.execute("SELECT msg_key FROM messages WHERE local_id=11").fetchone()[0]
    args = {"contact": "张三", "msg_key": target, "before": 10, "after": 10}
    full = _call("get_message_context", args)
    assert len(full["messages"]) == 21 and full["truncated"] is False
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 2500)
    res = _call("get_message_context", args)
    got = [int(m["content"][1:m["content"].index("条")]) for m in res["messages"]]
    assert res["truncated"] is True and "before/after" in res["hint"]
    assert 11 in got and len(got) < 21
    assert got == list(range(got[0], got[-1] + 1))                  # 以目标为中心连续的一段
    assert abs((11 - got[0]) - (got[-1] - 11)) <= 1


def test_cli_media_locate_offers_and_takes_the_next_cursor(images, capsys):
    import re

    from agent_wechat import cli
    base = ["media", "locate", "--chat", "张三", "--account", ACCT, "--out", images["out_dir"],
            "--limit", "6"]
    seen, cursor = 0, None
    for _ in range(5):
        with pytest.raises(SystemExit):
            cli.main([*base, *(["--cursor", cursor] if cursor else [])])
        out = capsys.readouterr().out
        seen += out.count("[gone")
        m = re.search(r"加 --cursor (\S+) 续取", out)
        cursor = m.group(1) if m else None
    assert seen == 30 and cursor is None and "--cursor" not in out
