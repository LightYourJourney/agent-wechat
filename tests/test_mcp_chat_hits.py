"""检索结果的 `chat_hits`（各会话关键词命中数，覆盖全部命中而不止本页）与 `chats_complete`：

一次调用答「哪些会话提到了 X」。口径与 `search.search` 的关键词一路一致（正文 + 引用原文 / 转发
子消息，按消息去重，同一组账号 / DENY / 墓碑 / 时间窗过滤）；不限会话才有；search_history 只在
第一页；search_messages 只在 keyword / hybrid。两道上限（扫描条数、会话个数）触顶要说出来。
全部用合成数据，上限用 monkeypatch 调小。
"""
import asyncio
import hashlib
import json

import pytest

from agent_wechat import mcp_budget
from agent_wechat import exclusions, mcp_server, messages, retrieval, search, store, usecases
from helpers import mk_row
from test_msg_key_v10 import ACCT, FRIEND, T0, wx  # noqa: F401  （夹具）

ROOM_B = "room_b@chatroom"
ROOM_C = "room_c@chatroom"
ROOM_D = "room_d@chatroom"
CHAT_KEYS = {"chat_hits", "chats_complete"}


def _call(name, args):
    r = asyncio.run(mcp_server.server.call_tool(name, {**args, "account": ACCT}))
    return json.loads(r.content[0].text)


def _index(rows):
    with store.open() as c:
        store.upsert_batch(c, rows)
        c.commit()


def _aux(msg_key, text, kind="quote"):
    """给一条消息补辅助文本（引用原文 / 转发子消息正文）；FTS 行由触发器同步。"""
    with store.open() as c:
        c.execute("INSERT INTO msg_aux_text(msg_key, kind, text) VALUES (?,?,?)",
                  (msg_key, kind, text))
        c.commit()


def _md5(chat):
    return hashlib.md5(chat.encode()).hexdigest()


@pytest.fixture()
def spread(wx):
    """FRIEND 3 条（最新的几条）、ROOM_B 2 条、ROOM_C 1 条（最旧）都含「项目会议」。"""
    wx([(1, T0, "x")])
    _index([
        mk_row(ACCT, ROOM_C, 1, "项目会议丙", ts=T0 + 10, sender_id=ROOM_C),
        mk_row(ACCT, ROOM_B, 1, "项目会议乙1", ts=T0 + 20, sender_id=ROOM_B),
        mk_row(ACCT, ROOM_B, 2, "项目会议乙2", ts=T0 + 30, sender_id=ROOM_B),
        mk_row(ACCT, FRIEND, 1, "项目会议甲1", ts=T0 + 40, sender_id=FRIEND),
        mk_row(ACCT, FRIEND, 2, "项目会议甲2", ts=T0 + 50, sender_id=FRIEND),
        mk_row(ACCT, FRIEND, 3, "项目会议甲3", ts=T0 + 60, sender_id=FRIEND),
        mk_row(ACCT, FRIEND, 4, "完全无关的话", ts=T0 + 70, sender_id=FRIEND),
    ])
    return {FRIEND: 3, ROOM_B: 2, ROOM_C: 1}


# ---------- 1. 覆盖全部命中，而不是本页 ----------

@pytest.mark.parametrize("query", ["项目会议", "项目"])             # ≥3 字走 FTS，1–2 字走短词索引
def test_search_history_counts_all_matches_beyond_the_page(spread, query):
    res = _call("search_history", {"query": query, "limit": 2})
    assert [h["content"] for h in res["hits"]] == ["项目会议甲3", "项目会议甲2"]   # 本页只有 FRIEND
    assert res["chat_hits"] == spread and list(res["chat_hits"]) == [FRIEND, ROOM_B, ROOM_C]
    assert res["chats_complete"] is True and "chat_hits_omitted" not in res and "hint" not in res
    assert res["chats"] == {FRIEND: "张三", ROOM_B: ROOM_B, ROOM_C: ROOM_C}      # 名字也给全


def test_search_messages_counts_all_matches_beyond_the_page(spread):
    for mode in ("keyword", "hybrid"):
        res = _call("search_messages", {"query": "项目会议", "limit": 1, "mode": mode})
        assert len(res["hits"]) == 1, mode
        assert res["chat_hits"] == spread and res["chats_complete"] is True, mode
        assert res["chats"] == {FRIEND: "张三", ROOM_B: ROOM_B, ROOM_C: ROOM_C}, mode


# ---------- 2. 引用原文 / 转发子消息：算，且不重复算 ----------

@pytest.mark.parametrize("query", ["项目会议", "项目"])
def test_aux_only_matches_count_and_body_plus_aux_counts_once(spread, query):
    only_aux = mk_row(ACCT, ROOM_D, 1, "[appmsg: 引用]", ts=T0 + 5, sender_id=ROOM_D)
    both = mk_row(ACCT, ROOM_B, 3, "项目会议乙3", ts=T0 + 25, sender_id=ROOM_B)
    _index([only_aux, both])
    _aux(only_aux["msg_key"], "上次的项目会议纪要", "quote")
    _aux(both["msg_key"], "项目会议转发记录", "forwarded")
    expect = {FRIEND: 3, ROOM_B: 3, ROOM_C: 1, ROOM_D: 1}             # `both` 正文与辅助都命中，只算 1 次
    for name, args in (("search_history", {}), ("search_messages", {"mode": "keyword"})):
        res = _call(name, {"query": query, **args})
        assert res["chat_hits"] == expect, name
        assert list(res["chat_hits"].values()) == sorted(expect.values(), reverse=True), name
        assert ROOM_D in res["chats"], name


# ---------- 3. 与检索同一组过滤 ----------

def test_a_denied_chat_never_appears_in_chat_hits_or_chats(spread, monkeypatch):
    monkeypatch.setenv("AGENT_WECHAT_DENY", ROOM_B)
    for name, args in (("search_history", {"query": "项目会议"}),
                       ("search_messages", {"query": "项目会议", "mode": "keyword"}),
                       ("search_messages", {"query": "项目会议", "mode": "hybrid"})):
        res = _call(name, args)
        assert res["chat_hits"] == {FRIEND: 3, ROOM_C: 1}, name
        assert ROOM_B not in json.dumps(res, ensure_ascii=False), name


def test_tombstoned_messages_are_not_counted(spread):
    with store.open() as con:
        keys = con.execute("SELECT msg_key, chat_md5 FROM messages WHERE chat_id=? "
                           "ORDER BY ts", (ROOM_B,)).fetchall()
        exclusions.add(con, [(keys[0][0], ACCT, keys[0][1])])
        con.commit()
    for name, args in (("search_history", {"query": "项目会议"}),
                       ("search_messages", {"query": "项目会议", "mode": "keyword"})):
        assert _call(name, args)["chat_hits"] == {FRIEND: 3, ROOM_B: 1, ROOM_C: 1}, name


def test_another_account_is_not_counted(spread):
    _index([mk_row(ACCT + "_2", ROOM_D, 1, "项目会议丁", ts=T0 + 15, sender_id=ROOM_D)])
    for name, args in (("search_history", {"query": "项目会议"}),
                       ("search_messages", {"query": "项目会议", "mode": "keyword"})):
        res = _call(name, args)
        assert res["chat_hits"] == spread and ROOM_D not in json.dumps(res), name


# ---------- 4. 什么时候不给 ----------

def test_a_search_pinned_to_one_chat_has_no_chat_hits(spread):
    for name, args in (("search_history", {"query": "项目会议", "contact": "张三"}),
                       ("search_messages", {"query": "项目会议", "contact": "张三"})):
        assert not CHAT_KEYS & set(_call(name, args)), name


def test_search_history_gives_chat_hits_on_the_first_page_only(spread):
    first = _call("search_history", {"query": "项目会议", "limit": 2})
    assert CHAT_KEYS <= set(first)
    more = _call("search_history", {"query": "项目会议", "limit": 2,
                                    "before_ts": first["next_before_ts"]})
    assert more["total"] == 2 and not CHAT_KEYS & set(more)
    assert set(more["chats"]) == {h["chat_id"] for h in more["hits"]}      # 没有 chat_hits：只给本页的


def test_semantic_mode_has_no_chat_hits(spread):
    res = _call("search_messages", {"query": "项目会议", "mode": "semantic"})
    assert not CHAT_KEYS & set(res)


def test_search_messages_counts_follow_the_time_window(spread):
    res = _call("search_messages", {"query": "项目会议", "mode": "keyword",
                                    "after_ts": T0 + 20, "before_ts": T0 + 50})
    assert res["chat_hits"] == {ROOM_B: 2, FRIEND: 1}          # after 含下界、before 不含上界
    assert res["chats_complete"] is True


def test_the_cli_usecases_do_not_get_chat_hits(spread):
    assert not CHAT_KEYS & set(usecases.search_history("项目会议", account=ACCT))
    assert not CHAT_KEYS & set(usecases.search_messages("项目会议", account=ACCT, mode="keyword"))
    assert not CHAT_KEYS & set(retrieval.search_messages("项目会议", account=ACCT, mode="keyword"))


# ---------- 5. 上限：触顶要说出来 ----------

def test_too_many_chats_is_reported_not_silently_cut(spread, monkeypatch):
    monkeypatch.setattr(search, "CHAT_HITS_MAX_CHATS", 2)
    for name, args in (("search_history", {"query": "项目会议"}),
                       ("search_messages", {"query": "项目会议", "mode": "keyword"})):
        res = _call(name, args)
        assert res["chat_hits"] == {FRIEND: 3, ROOM_B: 2}, name
        assert res["chats_complete"] is False and res["chat_hits_omitted"] == 1, name
        assert "不完整" in res["hint"] and "contact" in res["hint"], name
        assert set(res["chats"]) >= {FRIEND, ROOM_B}, name


def test_too_many_matches_is_reported_and_omitted_count_is_null(spread, monkeypatch):
    monkeypatch.setattr(search, "CHAT_HITS_MAX_ROWS", 4)            # 一共 6 条命中，只扫 4 条
    res = _call("search_history", {"query": "项目会议"})
    assert res["chats_complete"] is False and "不完整" in res["hint"]
    assert sum(res["chat_hits"].values()) == 4
    # 没扫完，会话总数未知：键恒在（chats_complete 为 false 时），值为 null
    assert "chat_hits_omitted" in res and res["chat_hits_omitted"] is None


def test_exactly_at_the_row_cap_is_still_complete(spread, monkeypatch):
    monkeypatch.setattr(search, "CHAT_HITS_MAX_ROWS", 6)
    monkeypatch.setattr(search, "CHAT_HITS_MAX_CHATS", 3)
    res = _call("search_history", {"query": "项目会议"})
    assert res["chat_hits"] == spread and res["chats_complete"] is True and "hint" not in res
    assert "chat_hits_omitted" not in res


def test_the_partial_hint_survives_a_budget_truncation_hint(wx, monkeypatch):
    # 800：放得下一条命中（连同信封），放不下两条——预算再小，第一条正文自己会被切段（ADR-0005）
    wx([(1, T0, "x")])
    _index([mk_row(ACCT, FRIEND, 1, "会议" + "长" * 400, ts=T0 + 100, sender_id=FRIEND),
            mk_row(ACCT, ROOM_B, 1, "会议" + "长" * 400, ts=T0 + 10, sender_id=ROOM_B)])
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 800)
    monkeypatch.setattr(search, "CHAT_HITS_MAX_CHATS", 1)
    res = _call("search_history", {"query": "会议"})
    assert res["truncated"] is True and "next_before_ts" in res
    assert "before_ts=next_before_ts" in res["hint"] and "不完整" in res["hint"]
    # 统一截断提示恒在最前（以「结果过大，已截断：」开头），原有 chat_hits 提示排在其后
    assert res["hint"].startswith("结果过大，已截断：")
    assert res["hint"].index("before_ts=next_before_ts") < res["hint"].index("不完整")


def test_the_budget_cut_still_names_every_chat_in_chat_hits(wx, monkeypatch):
    """命中被体积预算截掉了，但会话在 chat_hits 里——名字不能丢；翻页（无 chat_hits）仍只带本页的。"""
    wx([(1, T0, "x")])
    _index([mk_row(ACCT, FRIEND, 1, "会议" + "长" * 400, ts=T0 + 100, sender_id=FRIEND),
            mk_row(ACCT, ROOM_B, 1, "会议" + "长" * 400, ts=T0 + 10, sender_id=ROOM_B)])
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 800)
    res = _call("search_history", {"query": "会议"})
    assert res["truncated"] is True and len(res["hits"]) == 1
    assert res["chat_hits"] == {FRIEND: 1, ROOM_B: 1} and res["chats"] == {FRIEND: "张三", ROOM_B: ROOM_B}
    nxt = _call("search_history", {"query": "会议", "before_ts": T0 + 1000})
    assert nxt["truncated"] is True and nxt["chats"] == {FRIEND: "张三"}


# ---------- 6. 会话归并与兜底路径 ----------

def test_the_real_and_degraded_chat_ids_of_one_chat_are_merged(wx):
    wx([(1, T0, "x")])
    degraded = messages.degraded_chat_id(_md5(FRIEND))
    _index([mk_row(ACCT, FRIEND, 1, "项目会议甲", ts=T0 + 10, sender_id=FRIEND),
            messages.make_row(account=ACCT, chat_md5=_md5(FRIEND), chat_id=degraded,
                              shard="message_0.db", local_id=2, ts=T0 + 20, msg_type=1,
                              sender_id=FRIEND, sender_name=None, is_self=0,
                              content="项目会议甲2", media_hint=None)])
    assert search.chat_hit_counts("项目会议", account=ACCT)["chat_hits"] == {FRIEND: 2}
    only = messages.degraded_chat_id(_md5(ROOM_B))                  # 只有退化形态：键就是退化 id
    _index([messages.make_row(account=ACCT, chat_md5=_md5(ROOM_B), chat_id=only,
                              shard="message_0.db", local_id=3, ts=T0 + 30, msg_type=1,
                              sender_id=None, sender_name=None, is_self=0,
                              content="项目会议乙", media_hint=None)])
    assert search.chat_hit_counts("项目会议", account=ACCT)["chat_hits"] == {FRIEND: 2, only: 1}


@pytest.mark.parametrize("query", ["项目会议", "项目"])
def test_the_like_fallback_counts_the_same_while_the_fts_is_still_being_built(wx, query):
    """首次导出的 FTS 批量路径进行中：MATCH 恒空，`search` 改走 LIKE——计数同样改走，答案不变。"""
    wx([(1, T0, "x")])
    with store.open() as con, store.fts_bulk(con):
        store.upsert_batch(con, [
            mk_row(ACCT, ROOM_B, 1, "项目会议乙", ts=T0 + 10, sender_id=ROOM_B),
            mk_row(ACCT, ROOM_B, 2, "项目会议乙2", ts=T0 + 20, sender_id=ROOM_B),
            mk_row(ACCT, ROOM_C, 1, "项目会议丙", ts=T0 + 30, sender_id=ROOM_C),
            mk_row(ACCT, ROOM_C, 2, "无关", ts=T0 + 40, sender_id=ROOM_C)])
        assert search.search(query, account=ACCT)["mode"] == "like"
        assert search.chat_hit_counts(query, account=ACCT)["chat_hits"] == {ROOM_B: 2, ROOM_C: 1}


def test_chat_hit_counts_validates_its_input_like_search(spread):
    from agent_wechat import errors
    with pytest.raises(errors.SearchInputError):
        search.chat_hit_counts("  ", account=ACCT)
    with pytest.raises(errors.SearchInputError):
        search.chat_hit_counts("项目", account="")
    with pytest.raises(errors.SearchInputError):
        search.chat_hit_counts("项目", account=ACCT, after_ts=1 << 70)


def test_body_and_aux_share_one_distinct_message_budget(spread, monkeypatch):
    row = mk_row(ACCT, ROOM_D, 1, "引用", ts=T0 + 80)
    _index([row])
    _aux(row["msg_key"], "项目会议")
    monkeypatch.setattr(search, "CHAT_HITS_MAX_ROWS", 6)
    result = _call("search_history", {"query": "项目会议"})
    assert result["chats_complete"] is False
    assert sum(result["chat_hits"].values()) == 6
    assert result["chat_hits_omitted"] is None                 # 扫描触顶：总数未知


def test_body_and_aux_overlap_at_row_cap_counts_once(spread, monkeypatch):
    with store.open() as con:
        key = con.execute("SELECT msg_key FROM messages WHERE content='项目会议甲1'").fetchone()[0]
    _aux(key, "项目会议")
    monkeypatch.setattr(search, "CHAT_HITS_MAX_ROWS", 6)
    result = _call("search_history", {"query": "项目会议"})
    assert result["chats_complete"] is True
    assert result["chat_hits"] == spread


def test_desynced_fts_does_not_promise_complete_chat_counts(spread):
    with store.open() as con:
        con.execute("DROP TABLE messages_fts")
    result = _call("search_history", {"query": "项目会议"})
    assert result["degraded"]
    assert result["chats_complete"] is False and "不完整" in result["hint"]
