"""终审 B（检索正确性与 MCP 契约）的回归：合成数据，假 embedder，不碰真实数据。

条目编号对应 `docs/audit/quality-10-review-b-fixes.md`。
"""
from __future__ import annotations

import asyncio
import json
import random
import sqlite3

import pytest

from agent_wechat import (errors, export, mcp_budget, mcp_server, messages, reader, store,
                          sync, usecases, vector)
from helpers import mk_row
from test_msg_key_v10 import ACCT, FRIEND, T0, md5, wx  # noqa: F401
from test_vector import FakeEmbedder, vec

BASE = T0 - T0 % 60 + 3600 * 5
AT = mcp_budget.when(BASE)


def _raw(name, args):
    r = asyncio.run(mcp_server.server.call_tool(name, {**args, "account": ACCT}))
    text = r.content[0].text
    return text, json.loads(text)


def _index(rows):
    with store.open() as c:
        store.upsert_batch(c, rows)
        c.commit()


def _row(lid, ts, text, chat=FRIEND, **kw):
    return mk_row(ACCT, chat, lid, text, ts=ts, sender_id=chat, sender_name="张三", **kw)


def _in_budget(text):
    return (len(text) <= mcp_budget.OUTPUT_CHAR_BUDGET
            and mcp_budget.est_tokens(text) <= mcp_budget.OUTPUT_TOKEN_BUDGET)


# ---------- 1. index_state: incomplete 要能被成功的导出消掉 ----------

def _mark_sync(status, stats="{}"):
    with store.open() as con:
        store.record_sync_state(con, ACCT, started_at=1, finished_at=2, status=status,
                                error="message_3.db", stats=stats)
        con.commit()


def _state():
    return usecases.index_state(ACCT).state


@pytest.mark.parametrize("status", sorted(sync.INCOMPLETE_STATUSES))
def test_p1_successful_whole_account_export_clears_incomplete(wx, status):
    wx([(1, T0 + 1, "你好世界"), (2, T0 + 2, "第二条消息")])
    assert export.run_export(ACCT).rows == 2
    _mark_sync(status)
    _, before = _raw("search_history", {"query": "根本不存在的词"})
    assert before["index_state"] == "incomplete"
    _, done = _raw("export_full_history", {"wait": 60})
    assert done["status"] == "done", done
    _, after = _raw("search_history", {"query": "根本不存在的词"})
    assert "index_state" not in after, after
    assert _state() == "imported"


def test_p1_incremental_export_cli_path_also_clears(wx):
    from agent_wechat.usecases import _core
    wx([(1, T0 + 1, "你好世界")])
    export.run_export(ACCT)
    _mark_sync(sync.FAILED)
    plan = usecases.export_plan(account=ACCT)
    assert isinstance(plan, _core.ExportPlan)
    usecases.export_now(plan, progress=lambda n: None)
    assert _state() == "imported"


def test_p1_single_chat_export_does_not_clear(wx):
    wx([(1, T0 + 1, "你好世界")])
    export.run_export(ACCT)
    _mark_sync(sync.PARTIAL)
    _, done = _raw("export_full_history", {"contact": "张三", "wait": 60})
    assert done["status"] == "done", done
    assert _state() == "incomplete"          # 只导了一个会话：别的会话缺没缺不知道


def test_p1_export_that_skips_a_shard_does_not_clear(wx, monkeypatch):
    wx([(1, T0 + 1, "你好世界")])
    export.run_export(ACCT)
    _mark_sync(sync.PARTIAL)
    orig = reader.MessageReader.iter_all

    def torn(self, **kw):
        yield from orig(self, **kw)
        self.skipped_shards = [("message_9.db", errors.SourceUnreadable("torn"))]
    monkeypatch.setattr(reader.MessageReader, "iter_all", torn)
    _, done = _raw("export_full_history", {"wait": 60})
    assert done["status"] == "done", done
    assert _state() == "incomplete"


def test_p1_clear_leaves_clean_sync_rows_alone(wx):
    wx([(1, T0 + 1, "你好世界")])
    export.run_export(ACCT)
    _mark_sync(sync.OK, stats='{"exported": 7}')
    _raw("export_full_history", {"wait": 60})
    with store.open() as con:
        st = store.load_sync_state(con, ACCT)
    assert st and st["status"] == sync.OK and st["stats"] == '{"exported": 7}'


def test_p1_hint_names_an_action_that_clears_it(wx):
    wx([(1, T0 + 1, "你好世界")])
    export.run_export(ACCT)
    _mark_sync(sync.PARTIAL)
    _, res = _raw("search_history", {"query": "根本不存在的词"})
    assert "export_full_history" in res["hint"] and "contact" in res["hint"]
    note = usecases.index_state(ACCT).note(export="`agent-wechat export`", tasks="x")
    assert "`agent-wechat export`" in note["hint"]


def _doctor_says_incomplete():
    return any(p.startswith("上次同步不完整") for p in sync.diagnose(ACCT)["problems"])


def _sync_row():
    with store.open() as con:
        return store.load_sync_state(con, ACCT)


def test_index_state_and_doctor_agree_when_shards_were_skipped(wx):
    """向量阶段也失败时终态是 `vector_unavailable`，跳过的库只留在 stats 里。整账号导出补齐后两边都
    不再说不完整，但向量那个终态仍成立、不能删。"""
    wx([(1, T0 + 1, "你好世界")])
    export.run_export(ACCT)
    _mark_sync(sync.VECTOR_UNAVAILABLE,
               stats='{"exported": 3, "skipped_shards": ["message/message_1.db"]}')
    assert (_state(), _doctor_says_incomplete()) == ("incomplete", True)
    _, done = _raw("export_full_history", {"wait": 60})
    assert done["status"] == "done", done
    assert (_state(), _doctor_says_incomplete()) == ("imported", False)
    row = _sync_row()
    assert row["status"] == sync.VECTOR_UNAVAILABLE
    assert json.loads(row["stats"]) == {"exported": 3}


def test_incomplete_hint_says_which_part_did_not_finish(wx):
    """终态是 `vector_unavailable` 时括号里只写它，读的人会以为只是向量的事。"""
    wx([(1, T0 + 1, "你好世界")])
    export.run_export(ACCT)
    _mark_sync(sync.VECTOR_UNAVAILABLE, stats='{"skipped_shards": ["message/message_1.db"]}')
    assert usecases.index_state(ACCT).detail == "vector_unavailable，有消息库被跳过"
    _mark_sync(sync.PARTIAL, stats='{"skipped_shards": ["message/message_1.db"]}')
    assert usecases.index_state(ACCT).detail == "partial"


@pytest.mark.parametrize("status", sorted(sync.INCOMPLETE_STATUSES))
def test_index_state_and_doctor_agree_on_every_incomplete_status(wx, status):
    wx([(1, T0 + 1, "你好世界")])
    export.run_export(ACCT)
    _mark_sync(status)
    assert (_state(), _doctor_says_incomplete()) == ("incomplete", True)
    usecases.settle_sync_state(ACCT, chat_id=None)
    assert (_state(), _doctor_says_incomplete()) == ("imported", False)
    assert _sync_row() is None


@pytest.mark.parametrize("stats", ["{坏", "[1]", '"x"', "5", "null", ""])
def test_unreadable_sync_stats_count_as_nothing_skipped(wx, stats):
    wx([(1, T0 + 1, "你好世界")])
    export.run_export(ACCT)
    _mark_sync(sync.VECTOR_UNAVAILABLE, stats=stats)
    assert (_state(), _doctor_says_incomplete()) == ("imported", False)
    with store.open() as con:       # 直接调：`settle_sync_state` 会吞异常，经它看不出抛没抛
        store.clear_sync_state(con, ACCT, sync.INCOMPLETE_STATUSES)
        con.commit()
    assert _sync_row()["stats"] == stats


# ---------- 2. 距离上限 hint 里的 N 不含探测的那一条 ----------

def _semantic_env(wx, monkeypatch, n=5):
    wx([(1, T0, "x")])
    _index([_row(i, BASE + i, f"周末去爬山的安排{i}") for i in range(1, n + 1)])
    return FakeEmbedder


def test_p2_threshold_hint_counts_the_page_not_the_probe(wx, monkeypatch):
    _semantic_env(wx, monkeypatch)
    emb = FakeEmbedder(mapping={vector.query_text("完全无关"): vec(-1.0)})
    vector.build_index(accounts=[ACCT], embedder=emb)
    monkeypatch.setattr(vector, "default_embedder", lambda: emb)
    _, res = _raw("semantic_search", {"query": "完全无关", "limit": 10})
    assert res["total"] == 0
    assert "最近的 10 条" in res["hint"], res["hint"]


# ---------- 3. semantic_search 最终序列化恒在预算内 ----------

def _fake_semantic(sizes, *, degraded, next_offset=10):
    def fake(query, **kw):
        hits = [{"msg_key": f"{ACCT}|{md5(FRIEND)}|message_0.db|{i + 1}|{BASE + i}",
                 "chat_id": FRIEND, "display": "张三", "ts": BASE + i, "sender": "张三",
                 "is_self": False, "content": "字" * n, "distance": 0.3123}
                for i, n in enumerate(sizes)]
        res = {"mode": "semantic", "model": vector.MODEL_ID, "total": len(hits), "hits": hits,
               "degraded": degraded}
        if next_offset:
            res["next_offset"] = next_offset
        return res
    return fake


_STALE = {"capability": "semantic_stale",
          "effect": "向量索引落后于消息库：1000+ 条较新的消息还没有向量；12 条消息的内容变了、"
                    "向量待重新嵌入——语义结果可能缺最近的消息（关键词一路不受影响）；"
                    "运行一次向量构建（build_vector_index）即可补齐"}


def test_p2_semantic_worst_case_stays_in_budget(wx, monkeypatch):
    wx([(1, T0, "x")])
    _index([_row(1, BASE, "a")])
    for last in range(1, 3300, 11):
        monkeypatch.setattr(usecases, "semantic_search", _fake_semantic(
            [3000] * 5 + [last, 3000], degraded=[_STALE]))
        text, res = _raw("semantic_search", {"query": "q", "contact": "张三"})
        assert _in_budget(text), (last, len(text), mcp_budget.est_tokens(text))
        assert res["total"] == len(res["hits"]) >= 1


@pytest.mark.parametrize("seed", range(25))
def test_p2_semantic_random_stays_in_budget(wx, monkeypatch, seed):
    wx([(1, T0, "x")])
    _index([_row(1, BASE, "a")])
    rng = random.Random(seed)
    if seed % 2:                       # 一半用例收紧预算：单条正文自身就超预算的路径也要在预算内
        monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 1500)
        monkeypatch.setattr(mcp_budget, "OUTPUT_CHAR_BUDGET", 3000)
    sizes = [rng.choice([1, 20, 300, 2000, 3000, 9000, 40000]) for _ in range(rng.randint(1, 30))]
    degraded = rng.choice([[], [_STALE], [_STALE, {"capability": "roster", "effect": "名" * 80}]])
    monkeypatch.setattr(usecases, "semantic_search", _fake_semantic(
        sizes, degraded=degraded, next_offset=rng.choice([0, len(sizes)])))
    args = {"query": "q", "limit": len(sizes), **({"contact": "张三"} if rng.random() < .5 else {})}
    text, res = _raw("semantic_search", args)
    assert _in_budget(text), (seed, len(text), mcp_budget.est_tokens(text))
    assert res["total"] == len(res["hits"])
    assert res["truncated"] is (res["total"] < len(sizes) or "content_range" in res["hits"][0])
    if res["total"] < len(sizes):
        assert res["omitted"] == len(sizes) - res["total"] and res["hint"].startswith("结果过大，已截断：")
    rng_hit = res["hits"][0].get("content_range")
    if rng_hit:                        # 第一条被切段：给出范围，且指明怎么取全文
        assert rng_hit[0] == 0 and rng_hit[1] < rng_hit[2] == sizes[0]
        assert "get_message_context" in res["hint"]


# ---------- 4. 目标被分页时，hint 不再叫人「缩小 before/after 重试」 ----------

def test_p2_giant_target_hint_points_at_an_executable_action(wx):
    wx([(4, BASE + 1, "前文一"), (5, BASE + 3, "目标" + "字" * 60000), (7, BASE + 90, "后文")])
    export.run_export(ACCT)
    with store.open() as con:
        key = con.execute("SELECT msg_key FROM messages WHERE content LIKE '目标%'").fetchone()[0]
    text, res = _raw("get_message_context", {"contact": "张三", "msg_key": key,
                                              "before": 2, "after": 2})
    assert _in_budget(text) and res["truncated"] is True
    assert "缩小 before/after" not in res["hint"]
    assert "get_recent_messages" in res["hint"] and f"before_ts={BASE + 3}" in res["hint"]
    # 照做：前文真的拿得到
    _, recent = _raw("get_recent_messages", {"contact": "张三", "before_ts": BASE + 3})
    assert "前文一" in json.dumps(recent, ensure_ascii=False)


def test_p2_dropped_neighbours_hint_unchanged_when_target_fits(wx, monkeypatch):
    wx([(1, T0, "x")])
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 400)
    monkeypatch.setattr(mcp_budget, "OUTPUT_CHAR_BUDGET", 900)
    rows = [_row(i, BASE + i, f"消息{i}" + "字" * 120) for i in range(1, 12)]
    _index(rows)
    text, res = _raw("get_message_context", {"contact": "张三", "msg_key": rows[5]["msg_key"],
                                              "before": 5, "after": 5})
    assert _in_budget(text) and res["truncated"] is True
    assert "缩小 before/after" in res["hint"]


# ---------- 5. at 路径游标偏移要核对消息 ----------

def test_p2_at_cursor_offset_applies_only_to_the_message_it_points_at(wx):
    wx([(1, T0, "x")])
    rows = [_row(5, BASE + 3, "第一条" + "甲" * 50), _row(6, BASE + 4, "第二条" + "乙" * 50)]
    _index(rows)
    ghost = messages.row_key(ACCT, md5(FRIEND), "message_0.db", 4, BASE + 3)    # 索引里没有这个键
    cur = usecases.encode_cursor(usecases.Position(BASE + 3, 4, ghost, 20))
    _, res = _raw("get_message_context", {"contact": "张三", "at": AT, "cursor": cur})
    targets = [m for m in res["messages"] if m.get("target")]
    assert [m["content"][:3] for m in targets] == ["第一条", "第二条"]
    assert all("content_range" not in m for m in targets), targets
    assert res["truncated"] is False


# ---------- 6. cursor="" 当没给 ----------

@pytest.mark.parametrize("name,args", [
    ("get_recent_messages", {"contact": "张三"}),
    ("search_history", {"query": "hello"}),
    ("get_message_context", {"contact": "张三", "at": AT}),
    ("get_message_media", {"contact": "张三"}),          # 同类：媒体翻页游标
])
def test_p2_empty_cursor_is_no_cursor(wx, name, args):
    wx([(1, T0, "x")])
    _index([_row(1, BASE, "hello world")])
    _, plain = _raw(name, args)
    _, blank = _raw(name, {**args, "cursor": ""})
    assert "error" not in blank, blank
    assert blank == plain


# ---------- 7. 工具描述与实际形态一致 ----------

def test_p2_semantic_search_description_matches_hit_shape():
    desc = next(t.description for t in asyncio.run(mcp_server.server.list_tools())
                if t.name == "semantic_search") or ""
    assert "hits 含" in desc
    hits_part, top_part = desc.split("hits 含", 1)[1].split("。", 1)[0].split("限定 contact", 1)
    assert "display" not in hits_part and "ts" not in hits_part     # 命中里没有这两个键
    for field in ("when", "sender", "content", "msg_key", "distance"):
        assert field in hits_part
    assert "chat_id" in top_part and "display" in top_part and "顶层" in top_part


# ---------- 存疑：游标篡改与文档一致；_stale_note 探针失败 ----------

def test_cursor_with_position_not_matching_its_key_is_invalid(wx):
    wx([(1, T0, "x")])
    _index([_row(1, BASE, "hello world")])
    real = _row(1, BASE, "x")["msg_key"]
    forged = usecases.encode_cursor(usecases.Position(BASE, 0, real, 0))   # local_id 与键对不上
    _, res = _raw("search_history", {"query": "hello", "cursor": forged})
    assert "cursor 无效" in res["error"]
    unkeyed = usecases.encode_cursor(usecases.Position(BASE, 1, f"{ACCT}|nonsense", 0))
    _, res = _raw("search_history", {"query": "hello", "cursor": unkeyed})
    assert "cursor 无效" in res["error"]


def test_valid_cursor_roundtrip_still_accepted(wx):
    wx([(1, T0, "x")])
    _index([_row(1, BASE, "hello world")])
    real = _row(1, BASE, "x")["msg_key"]
    ok = usecases.encode_cursor(usecases.Position(BASE, 1, real, 0))
    _, res = _raw("search_history", {"query": "hello", "cursor": ok})
    assert "error" not in res and res["total"] == 1


def test_stale_probe_failure_only_drops_the_note(wx, monkeypatch):
    wx([(1, T0, "x")])
    _index([_row(i, BASE + i, f"周末去爬山的安排{i}") for i in range(1, 4)])
    emb = FakeEmbedder()
    vector.build_index(accounts=[ACCT], embedder=emb)
    monkeypatch.setattr(vector, "default_embedder", lambda: emb)
    _, ok = _raw("semantic_search", {"query": "爬山"})
    assert ok["total"] == 3

    def boom(con, account):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(store, "reembed_queue_stats", boom)
    _, res = _raw("semantic_search", {"query": "爬山"})
    assert "error" not in res, res
    assert res["total"] == 3
    assert not any(d.get("capability") == vector.STALE_CAPABILITY for d in res.get("degraded", []))
