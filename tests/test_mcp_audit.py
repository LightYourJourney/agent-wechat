"""跨入口的 MCP 检索和消歧回归。只读合成夹具。"""

import asyncio
import json
import sqlite3

import pytest

from agent_wechat import errors, mcp_budget, mcp_server, messages, reader, store, usecases, vector
from helpers import mk_row
from test_msg_key_v10 import ACCT, FRIEND, T0, wx  # noqa: F401


def _call(name, **args):
    if name != "get_task_status":              # 唯一没有 account 参数的工具；多给会被拒绝
        args = {"account": ACCT, **args}
    result = asyncio.run(mcp_server.server.call_tool(name, args))
    return json.loads(result.content[0].text)


def _index(rows):
    with store.open() as con:
        store.upsert_batch(con, rows)
        con.commit()


def test_purge_does_not_guess_a_nickname_over_another_remark(wx, monkeypatch):
    contacts = [
        dict(username=FRIEND, display="Alice Work", remark="Alice Work", kind="direct"),
        dict(username="wxid_testbob01", display="Bob", nick_name="Alice", kind="direct"),
    ]
    monkeypatch.setattr(
        reader.MessageReader, "_contacts_all_cached", lambda self: contacts
    )
    assert usecases.ChatContext(ACCT).resolve("Alice") == "wxid_testbob01"
    target = usecases.purge_chat_targets("Alice", ACCT)
    assert isinstance(target, usecases.NeedConfirm)
    assert {c.username for c in target.candidates} == {FRIEND, "wxid_testbob01"}
    assert usecases.purge_chat_targets("wxid_testbob01", ACCT)[0]["chat_id"] == "wxid_testbob01"


def test_future_vector_version_precedes_empty_check(wx, monkeypatch):
    with store.open() as con:
        con.execute(
            "INSERT OR REPLACE INTO schema_version(scope,version,applied_at) VALUES ('vector',999,0)"
        )
        con.commit()
    monkeypatch.setattr(
        vector, "_sqlite_vec", lambda: pytest.fail("unexpected extension")
    )
    with pytest.raises(errors.SchemaMigrationError):
        vector.semantic_search("会议", account=ACCT)


@pytest.mark.parametrize("tool", ["search_history", "search_messages"])
def test_display_sql_failure_preserves_indexed_hits(tool, wx, monkeypatch):
    _index([mk_row(ACCT, FRIEND, 1, "会议", ts=T0)])

    def broken(self, ids):
        raise sqlite3.OperationalError("synthetic")

    monkeypatch.setattr(reader.MessageReader, "display_names", broken)
    res = _call(tool, query="会议")
    assert res["hits"] and res["chats"] == {FRIEND: FRIEND}
    assert any(d["capability"] == "roster" for d in res["degraded"])


def test_history_charges_each_chat_name_once_and_pages_without_loss(wx, monkeypatch):
    ids = [f"{900000 + i}@chatroom" for i in range(280)]
    _index(
        [
            mk_row(ACCT, c, 1, "会议", ts=T0 + i, sender_id="wxid_testsender01")
            for i, c in enumerate(ids)
        ]
    )
    monkeypatch.setattr(
        reader.MessageReader,
        "display_names",
        lambda self, cids: {c: "会议室名字" * 5 for c in cids},
    )
    seen, args = [], {}
    for _ in range(8):
        page = _call("search_history", query="会议", limit=500, **args)
        text = json.dumps(page, ensure_ascii=False, separators=(",", ":"))
        assert mcp_budget.est_tokens(text) <= mcp_budget.OUTPUT_TOKEN_BUDGET
        assert len(text) <= mcp_budget.OUTPUT_CHAR_BUDGET
        shown = [h["chat_id"] for h in page["hits"]]
        assert set(page["chats"]) == set(shown) | set(page.get("chat_hits", {}))
        seen.extend(shown)
        if "next_before_ts" not in page:
            break
        args["before_ts"] = page["next_before_ts"]
    assert seen == ids[::-1]


def test_group_names_and_non_text_hits_keep_identity(wx):
    room = "123456@chatroom"
    kinds = [messages.TYPE_SYSTEM, messages.TYPE_REVOKE, messages.TYPE_TEXT]
    _index(
        [
            mk_row(
                ACCT,
                room,
                i + 1,
                "会议",
                ts=T0 + i,
                sender_id=f"wxid_testmember0{i}",
                sender_name="同名",
                msg_type=k,
            )
            for i, k in enumerate(kinds)
        ]
    )
    res = _call("search_history", query="会议", contact=room)
    assert [h["sender_id"] for h in res["hits"]] == ["wxid_testmember02", "wxid_testmember01", "wxid_testmember00"]
    assert [h.get("msg_type") for h in res["hits"]] == [None, kinds[1], kinds[0]]
    ctx = _call("get_message_context", contact=room, msg_key=res["hits"][0]["msg_key"])
    assert [m["sender_id"] for m in ctx["messages"]] == ["wxid_testmember00", "wxid_testmember01", "wxid_testmember02"]


def test_oversized_display_batch_is_bounded(wx, monkeypatch):
    r = reader.MessageReader(ACCT)
    ids = [f"bench_friend{i}" for i in range(1000)]
    monkeypatch.setattr(
        r, "_displays_uncached", lambda missing: {c: c for c in missing}
    )
    assert len(r.display_names(ids)) == len(ids)
    assert len(reader._contact_cache["items"]) <= reader._CONTACT_CACHE_MAX
    assert r.display_name(ids[-1]) == ids[-1]


def test_keyword_overview_keeps_counts_and_group_identity(wx):
    room = "2222@chatroom"
    _index(
        [
            mk_row(
                ACCT,
                room,
                i + 1,
                "会议",
                ts=T0 + i,
                sender_id="wxid_testsender01",
                sender_name="同名",
                msg_type=messages.TYPE_SYSTEM,
            )
            for i in range(3)
        ]
    )
    res = _call("search_messages", query="会议", mode="keyword", limit=1)
    assert res["chat_hits"] == {room: 3} and res["chats_complete"]
    assert len(res["hits"]) == 1
    assert "sender_id" not in res["hits"][0]      # 片段阶段不外露原始发送者 id（会绕过遮盖）
    assert res["hits"][0]["msg_type"] == messages.TYPE_SYSTEM


def test_cached_name_batch_respects_source_order_and_missing_ids(wx):
    r = reader.MessageReader(ACCT)
    r._contacts_all = [
        {"username": FRIEND, "display": "甲"},
        {"username": FRIEND, "display": "乙"},
    ]
    assert r.display_names([FRIEND, "missing"]) == {FRIEND: "甲", "missing": "missing"}


def test_snippet_search_counts_metadata_and_preserves_complete_summary(wx, monkeypatch):
    rooms = [f"{i}@chatroom" for i in range(25)]
    _index(
        [
            mk_row(ACCT, room, 1, "会议" + "多" * 180, ts=T0 + i)
            for i, room in enumerate(rooms)
        ]
    )
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 2200)
    res = _call("search_messages", query="会议", mode="keyword", limit=50)
    assert res["truncated"] and 0 < res["total"] == len(res["hits"]) < 25
    assert res["chats_complete"] and set(res["chats"]) == set(res["chat_hits"]) == set(
        rooms
    )
    assert (
        mcp_budget.est_tokens(
            json.dumps(res, ensure_ascii=False, separators=(",", ":"))
        )
        <= 2200
    )


def test_custom_id_lookup_is_lazy_and_keeps_unicode_case_matching(wx, monkeypatch):
    import re
    from agent_wechat import retrieval

    _index(
        [
            mk_row(ACCT, FRIEND, 1, "会议今天开始", ts=T0),
            mk_row(ACCT, FRIEND, 2, "会议 Kelvin", ts=T0 + 1),
            mk_row(ACCT, FRIEND, 3, "会议 Kelvin", ts=T0 + 2),
        ]
    )
    seen = []

    def pattern(account):
        seen.append(account)
        return re.compile("kelvin", re.IGNORECASE)

    monkeypatch.setattr(retrieval, "custom_id_pattern", pattern)
    res = _call("search_messages", query="今天", mode="keyword")
    assert res["total"] == 1 and not seen
    res = _call("search_messages", query="会议", mode="keyword", before_ts=T0 + 2)
    assert seen == [ACCT]
    assert retrieval.MASK in res["hits"][0]["snippet"]
    res = _call("search_messages", query="会议", mode="keyword")
    assert seen == [ACCT, ACCT]
    assert all(retrieval.MASK in hit["snippet"] for hit in res["hits"][:2])


def test_full_reexport_reports_processed_separately_from_new_rows(wx):
    from agent_wechat import exclusions

    wx([(1, T0, "一"), (2, T0 + 60, "二")])
    first = _call("export_full_history", full=True, wait=30)
    assert first["status"] == "done"
    assert first["processed"] == first["rows"] == 2
    again = _call("export_full_history", full=True, wait=30)
    assert again["rows"] == 0 and again["processed"] == 2
    assert _call("get_task_status", task_id=again["task_id"])["processed"] == 2
    with store.open() as con:
        key = con.execute(
            "SELECT msg_key,account,chat_md5 FROM messages LIMIT 1"
        ).fetchone()
        exclusions.add(con, [tuple(key)])
        con.commit()
    filtered = _call("export_full_history", full=True, contact=FRIEND, wait=30)
    assert (
        filtered["processed"] == 1
        and filtered["rows"] == 0
        and filtered["skipped"] >= 1
    )
    assert "processed" not in _call("export_full_history", wait=30)


@pytest.mark.parametrize("broken", [False, True])
def test_semantic_lookup_batches_names_preserving_order_and_ann_notes(
    wx, monkeypatch, broken
):
    _index([mk_row(ACCT, FRIEND, 1, "会议", ts=T0)])
    ids = [FRIEND, "wxid_testbob01", FRIEND]
    notes = [{"capability": "semantic_ann", "effect": "回退"}]
    monkeypatch.setattr(
        vector,
        "semantic_search",
        lambda *a, **kw: {
            "total": len(ids),
            "hits": [{"chat_id": c, "distance": i / 10} for i, c in enumerate(ids)],
            "degraded": notes,
        },
    )
    calls = []

    def batch(self, missing):
        calls.append(list(missing))
        if broken:
            raise sqlite3.OperationalError("synthetic")
        return {c: c + "-name" for c in missing}

    monkeypatch.setattr(reader.MessageReader, "_displays_uncached", batch)
    res = _call("semantic_search", query="会议")
    assert calls == [[FRIEND, "wxid_testbob01"]]
    assert [h["chat_id"] for h in res["hits"]] == ids
    assert [h["display"] for h in res["hits"]] == (
        ids if broken else [c + "-name" for c in ids]
    )
    assert res["degraded"][0] == notes[0]
    assert sum(d["capability"] == "roster" for d in res["degraded"]) == int(broken)
