"""MCP 全量审查修复：翻页不漏同秒消息、同一秒超预算不打转、上下文的归属校验按 chat_md5、
AGENT_WECHAT_DENY 覆盖所有读会话内容的 MCP 工具、before_ts 值域、get_message_context 的 type、
export_moments 拒绝 out_dir 时的默认根、semantic_search 命中省略空值。全部用合成数据。"""
import asyncio
import json

import pytest

from agent_wechat import mcp_budget
from agent_wechat import cli, export, mcp_server, messages, store, vector
from helpers import flat_days, mk_row
from test_msg_key_v10 import ACCT, FRIEND, T0, md5, wx  # noqa: F401  （夹具）


def _call(name, args):
    r = asyncio.run(mcp_server.server.call_tool(name, {**args, "account": ACCT}))
    return json.loads(r.content[0].text)


def _pages(name, args, key, max_pages=8):
    """跟着 next_before_ts 一路往前翻，返回每页的结果；翻不完（原地打转）就失败。"""
    out, before = [], None
    for _ in range(max_pages):
        res = _call(name, {**args, "before_ts": before})
        assert "error" not in res, res
        if key == "messages":                # get_recent_messages 的日组：平铺后按条数断言
            res = {**res, "messages": flat_days(res["messages"])}
        out.append(res)
        if "next_before_ts" not in res:
            return out
        assert res["next_before_ts"] != before, "下一页与这一页相同：原地打转"
        before = res["next_before_ts"]
    pytest.fail(f"{max_pages} 页还没翻完：{[[m.get(key) for m in p[key]] for p in out]}")


def _index(rows):
    with store.open() as c:
        store.upsert_batch(c, rows)
        c.commit()


# ---------- 1. 条数到 limit 时也给 next_before_ts，同秒的不漏 ----------

def test_limit_cut_in_the_middle_of_a_second_does_not_lose_the_rest(wx):
    """3 条同秒 + 1 条较新、limit=2：修前第一页不给 next_before_ts，照「末段」翻页读不到同秒较早的。"""
    wx([(1, T0, "甲"), (2, T0, "乙"), (3, T0, "丙"), (4, T0 + 1, "丁")])
    pages = _pages("get_recent_messages", {"contact": "张三", "limit": 2}, "messages")
    seen = {m["content"] for p in pages for m in p["messages"]}
    assert seen == {"甲", "乙", "丙", "丁"}
    assert all(p["truncated"] is False for p in pages)      # truncated 仍只表示「因体积预算丢了」


def test_limit_pages_join_up_across_distinct_seconds(wx):
    wx([(i, T0 + i * 60, f"第{i}条") for i in range(1, 8)])
    pages = _pages("get_recent_messages", {"contact": "张三", "limit": 3}, "messages")
    assert "next_before_ts" in pages[0]
    seen = [m["content"] for p in reversed(pages) for m in p["messages"]]
    assert sorted(set(seen), key=lambda s: int(s[1:-1])) == [f"第{i}条" for i in range(1, 8)]


def test_pages_partition_the_history_exactly(wx):
    """多页翻下来每条消息恰好出现一次：同秒的边界整秒给出，页与页既不重复也不漏。"""
    wx([(1, T0, "a"), (2, T0, "b"), (3, T0, "c"),
        (4, T0 + 1, "d"), (5, T0 + 1, "e"),
        (6, T0 + 5, "f"), (7, T0 + 5, "g"), (8, T0 + 5, "h"),
        (9, T0 + 9, "i")])
    pages = _pages("get_recent_messages", {"contact": "张三", "limit": 2}, "messages")
    seen = [m["content"] for p in pages for m in p["messages"]]   # 按正文数（每条正文唯一）
    assert len(seen) == len(set(seen)) == 9
    assert set(seen) == set("abcdefghi")


# ---------- 2. 同一秒的消息多到超预算：整秒给出，不原地打转 ----------

def test_recent_over_budget_within_one_second_does_not_loop(wx, monkeypatch):
    """ADR-0005：同一秒放不下时不再整秒硬给，改在秒中间切页并给 next_cursor；跟着它翻完，
    10 条一条不重不漏、每页都在预算内（旧契约：整秒一次给出，只认 next_before_ts）。"""
    wx([(i, T0, f"{i:02d}" + "长" * 400) for i in range(1, 11)])
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 1500)
    seen, args = [], {}
    for _ in range(12):
        res = _call("get_recent_messages", {"contact": "张三", **args})
        assert "error" not in res, res
        assert mcp_budget.est_tokens(json.dumps(res, ensure_ascii=False, separators=(",", ":"))) <= 1500
        seen += [m["content"] for m in flat_days(res["messages"])]
        if "next_cursor" in res:
            assert res["over_budget"] is True and "next_before_ts" not in res
            args = {"cursor": res["next_cursor"]}
        elif "next_before_ts" in res:
            args = {"before_ts": res["next_before_ts"]}
        else:
            break
    else:
        pytest.fail("12 页还没翻完")
    assert len(seen) == len(set(seen)) == 10


def test_recent_limit_full_of_one_second_does_not_loop(wx):
    """整页（limit 条）都在同一秒：那一秒的其余消息要补全，否则 before_ts=该秒+1 永远是这一页。"""
    wx([(1, T0 - 60, "更早")] + [(i, T0, f"同秒{i}") for i in range(2, 7)])
    pages = _pages("get_recent_messages", {"contact": "张三", "limit": 2}, "messages")
    seen = {m["content"] for p in pages for m in p["messages"]}
    assert seen == {f"同秒{i}" for i in range(2, 7)} | {"更早"}


def test_search_history_over_budget_within_one_second_does_not_loop(wx, monkeypatch):
    """ADR-0005：同一秒放不下时不再整秒硬给，改在秒中间切页并给 next_cursor；跟着它（秒边界仍用
    next_before_ts）翻完，11 条一条不重不漏、每页都在预算内。"""
    wx([(1, T0 - 60, "预算更早")] + [(i, T0, "预算" + "长" * 400) for i in range(2, 12)])
    export.run_export(ACCT)
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 1500)
    seen, args = [], {"query": "预算"}
    for _ in range(12):
        res = _call("search_history", args)
        assert "error" not in res, res
        assert mcp_budget.est_tokens(json.dumps(res, ensure_ascii=False, separators=(",", ":"))) <= 1500
        seen += [h["msg_key"] for h in res["hits"]]
        if "next_cursor" in res:
            assert res["over_budget"] is True and "next_before_ts" not in res
            args = {"query": "预算", "cursor": res["next_cursor"]}
        elif "next_before_ts" in res:
            args = {"query": "预算", "before_ts": res["next_before_ts"]}
        else:
            break
    else:
        pytest.fail("12 页还没翻完")
    assert len(seen) == len(set(seen)) == 11


# ---------- 3/4. 上下文的归属校验按 chat_md5；错误 hint 与入口无关 ----------

def test_context_accepts_the_real_name_when_the_index_has_a_degraded_chat_id(wx):
    wx([(1, T0, "x")])
    row = messages.make_row(account=ACCT, chat_md5=md5(FRIEND),
                            chat_id=messages.degraded_chat_id(md5(FRIEND)),
                            shard="message_0.db", local_id=7, ts=T0 + 7, msg_type=1,
                            sender_id=None, sender_name=None, is_self=0,
                            content="退化会话名", media_hint=None)
    _index([row])
    res = _call("get_message_context", {"contact": "张三", "msg_key": row["msg_key"]})
    assert "error" not in res, res
    assert [m["content"] for m in res["messages"]] == ["退化会话名"]


def test_context_mismatch_hint_does_not_suggest_omitting_contact(wx):
    wx([(1, T0, "x")])
    other = mk_row(ACCT, "wxid_otherchat", 1, "别的会话", ts=T0)
    _index([other])
    res = _call("get_message_context", {"contact": "张三", "msg_key": other["msg_key"]})
    assert res["error"] == "msg_key 不属于该联系人"
    assert "省略" not in res["hint"] and "contact" in res["hint"]


# ---------- 5. AGENT_WECHAT_DENY 覆盖所有读会话内容的 MCP 工具 ----------

POINT_READS = [
    ("get_recent_messages", {}),
    ("search_history", {"query": "会议"}),
    ("semantic_search", {"query": "会议"}),
    ("get_message_media", {}),
    ("get_message_parts", {"keys": "x"}),
    ("export_chat", {}),
    ("export_chat_media", {}),
]


@pytest.mark.parametrize("deny", [FRIEND, messages.degraded_chat_id(md5(FRIEND))])
@pytest.mark.parametrize(("name", "args"), POINT_READS)
def test_denied_chat_is_refused_by_every_point_read(wx, monkeypatch, name, args, deny):
    wx([(1, T0, "会议")])
    _index([])          # 依赖索引的读工具在索引库不存在时不进用例（mcp_server._needs_index）
    monkeypatch.setenv("AGENT_WECHAT_DENY", deny)
    # 展示名唯一解析到被拒会话：按找不到处理，不确认存在也不泄露规范 username
    res = _call(name, {"contact": "张三", **args})
    assert "找不到联系人" in res.get("error", ""), res
    assert FRIEND not in res.get("error", ""), res
    # 显式给出被拒 chat_id：仍点名拒读，且错误里只回显用户输入
    res = _call(name, {"contact": deny, **args})
    assert "不在读取范围内" in res.get("error", ""), res
    assert deny in res.get("error", ""), res


def test_search_history_pushes_the_deny_list_into_sql(wx, monkeypatch):
    """limit=1、被拒会话的命中更新：取回后再滤会答 0 条，下推进 SQL 才填得满。"""
    wx([(1, T0, "x")])
    _index([mk_row(ACCT, FRIEND, 1, "会议纪要", ts=T0 + 100),
            mk_row(ACCT, "wxid_otherchat", 1, "会议安排", ts=T0)])
    monkeypatch.setenv("AGENT_WECHAT_DENY", FRIEND)
    res = _call("search_history", {"query": "会议", "limit": 1})
    assert [h["content"] for h in res["hits"]] == ["会议安排"] and res["total"] == 1


def test_semantic_search_pushes_the_deny_list_into_knn(wx, monkeypatch):
    wx([(1, T0, "x")])
    _index([])
    seen = {}
    monkeypatch.setattr(vector, "semantic_search",
                        lambda *a, **k: seen.update(k) or {"hits": [], "total": 0})
    monkeypatch.setenv("AGENT_WECHAT_DENY", FRIEND)
    _call("semantic_search", {"query": "会议"})
    assert seen["scope"].entries == (FRIEND,)


def test_the_cli_path_is_not_scoped_by_the_deny_list(wx, monkeypatch, capsys):
    """usecases 默认按读取范围限制；CLI 显式声明不限，recent / search 照旧。"""
    wx([(1, T0, "会议")])
    export.run_export(ACCT)
    monkeypatch.setenv("AGENT_WECHAT_DENY", FRIEND)

    def run(*argv) -> str:
        with pytest.raises(SystemExit) as ei:
            cli.main([*argv, "--account", ACCT])
        assert ei.value.code == 0
        return capsys.readouterr().out

    assert run("recent", "张三").rstrip().endswith(": 会议")
    assert "total=1\n" in run("search", "会议")


# ---------- 6. semantic_search 的命中也省略空值 ----------

def test_semantic_hits_omit_null_fields(wx, monkeypatch):
    from test_vector import FakeEmbedder, vec
    with store.open() as c:
        store.upsert_batch(c, [mk_row(ACCT, FRIEND, 1, "正文", ts=T0, sender_id=FRIEND)])
        c.commit()
    con = vector.connect()
    try:
        vector.build_index(accounts=[ACCT], embedder=FakeEmbedder(default=vec(1.0)))
    finally:
        con.close()
    monkeypatch.setattr(vector, "default_embedder", lambda: FakeEmbedder(default=vec(1.0)))
    hit = _call("semantic_search", {"query": "正文"})["hits"][0]
    assert "media_hint" not in hit and hit["content"] == "正文"


# ---------- 7. get_recent_messages 的 before_ts 值域 ----------

def test_recent_before_ts_out_of_int64_is_an_input_error(wx):
    wx([(1, T0, "x")])
    res = _call("get_recent_messages", {"contact": "张三", "before_ts": 2 ** 63})
    assert "超出范围" in res["error"] and "内部错误" not in res["error"]


# ---------- 8. get_message_context 的非文本条目带 type ----------

def test_context_entries_carry_type_for_non_text(wx):
    wx([(1, T0, "x")])
    text = mk_row(ACCT, FRIEND, 1, "文字", ts=T0)
    image = mk_row(ACCT, FRIEND, 2, None, ts=T0 + 1, msg_type=messages.TYPE_IMAGE,
                   media_hint="[image]")
    _index([text, image])
    res = _call("get_message_context", {"contact": "张三", "msg_key": text["msg_key"]})
    assert [m.get("type") for m in res["messages"]] == [None, "image"]


# ---------- 9. export_moments 拒绝 out_dir 时给的是朋友圈的默认根 ----------

def test_export_moments_refusal_names_the_moments_root(wx, tmp_path):
    res = _call("export_moments", {"out_dir": str(tmp_path / "elsewhere")})
    assert "moments" in res["hint"] and "media" not in res["hint"]


# ---------- 10. search_messages 的 truncated 两种含义 ----------

def test_search_messages_describes_both_meanings_of_truncated():
    tools = {t.name: t.description for t in asyncio.run(mcp_server.server.list_tools())}
    assert "多于 limit" in tools["search_messages"]


# ---------- search_history：条数到 limit 时也给续搜位置（与 get_recent_messages 同口径） ----------

def test_search_history_at_limit_pages_without_losing_the_same_second(wx):
    from agent_wechat import export
    from test_msg_key_v10 import ACCT
    from test_reader_export_pipeline import T0
    wx([(1, T0 + 10, "续搜"), (2, T0 + 10, "续搜"), (3, T0 + 10, "续搜"), (4, T0 + 99, "续搜")])
    export.run_export(ACCT)
    seen, before = [], None
    for _ in range(6):
        res = _call("search_history", {"query": "续搜", "account": ACCT, "limit": 2, "before_ts": before})
        seen += [h["msg_key"] for h in res["hits"]]
        if "next_before_ts" not in res:
            break
        before = res["next_before_ts"]
    assert len(set(seen)) == 4                                   # 同秒那 3 条一条不漏


def test_search_history_full_page_in_one_second_does_not_loop(wx):
    from agent_wechat import export
    from test_msg_key_v10 import ACCT
    from test_reader_export_pipeline import T0
    wx([(i, T0 + 10, "同秒") for i in range(1, 5)])
    export.run_export(ACCT)
    res = _call("search_history", {"query": "同秒", "account": ACCT, "limit": 2})
    # 整秒给全；该秒之前已没有更早命中，故不再给虚假的 next_before_ts（避免 Agent 多翻一次空页）
    assert len(res["hits"]) == 4 and "next_before_ts" not in res
