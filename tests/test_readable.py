"""「可读消息」的 WHERE（账号 / 会话 / 时间窗 / 读取范围 / 墓碑）。合成索引库。"""
from __future__ import annotations

import pytest

from agent_wechat import exclusions, messages, readable, search, store
from agent_wechat.scope import UNRESTRICTED, ReadScope

ACCT = "wxid_testacct01_ab12"
OTHER_ACCT = "wxid_testcontact02_cd34"
CHAT = "wxid_friend02"
OTHER_CHAT = "123456@chatroom"
T0 = 1700000000
DEGRADED = messages.degraded_chat_id(messages.chat_md5(CHAT))


def _row(lid: int, content: str = "合成正文", *, account: str = ACCT, chat: str = CHAT,
         shard: str = "message_0.db", ts: int | None = None):
    return messages.make_row(
        account=account, chat_md5=messages.chat_md5(chat), chat_id=chat, shard=shard,
        local_id=lid, ts=T0 + lid if ts is None else ts, msg_type=1,
        sender_id=None, sender_name=None, is_self=0, content=content, media_hint=None)


def _seed(rows):
    with store.open() as con:
        store.upsert_batch(con, rows)


def _degrade(*rows):
    """把这几行的 `chat_id` 改成退化形态：`upsert_batch` 会自愈成真名，直接改库才造得出两种并存。"""
    with store.open() as con:
        con.executemany("UPDATE messages SET chat_id=? WHERE msg_key=?",
                        [(DEGRADED, r["msg_key"]) for r in rows])


def _tomb(*rows):
    """立碑但不删行：`purge --chat` 两段式在「墓碑已提交、删行未提交」时的状态。"""
    with store.open() as con:
        exclusions.add(con, [(r["msg_key"], r["account"], r["chat_md5"]) for r in rows])


def _keys(rows) -> set[str]:
    return {r["msg_key"] for r in rows}


def _selected(account: str = ACCT, **kw) -> set[str]:
    kw.setdefault("scope", UNRESTRICTED)
    with store.open() as con:
        cond, args = readable.where(con, account, **kw)
        return {r[0] for r in con.execute(f"SELECT m.msg_key FROM messages m WHERE {cond}", args)}


@pytest.mark.parametrize("both_forms", [False, True])
@pytest.mark.parametrize("asked", [CHAT, DEGRADED])
def test_chat_filter_matches_by_chat_md5(asked, both_forms):
    """两种入参、两种存法：都等于「按 `chat_md5` 判」，别的会话与别的账号一条不混。"""
    mine = [_row(1), _row(2)]
    _seed(mine + [_row(3, chat=OTHER_CHAT), _row(4, account=OTHER_ACCT)])
    if both_forms:
        _degrade(mine[1])
    assert _selected(chat_id=asked) == _keys(mine)


def test_tombstoned_rows_are_dropped_and_no_tombstone_means_no_condition():
    rows = [_row(1), _row(2), _row(3, chat=OTHER_CHAT)]
    _seed(rows)
    with store.open() as con:
        assert readable.tombstones(con, ACCT) == ""
    assert _selected() == _keys(rows)
    _tomb(rows[0])
    assert _selected() == _keys(rows[1:])
    assert _selected(chat_id=CHAT) == _keys(rows[1:2])
    with store.open() as con:       # `of_chat` 只认会话：已立碑的行照样在
        cond, args = readable.of_chat(con, ACCT, CHAT)
        got = {r[0] for r in con.execute(f"SELECT m.msg_key FROM messages m WHERE {cond}", args)}
    assert got == _keys(rows[:2])


def test_too_many_purged_chats_fall_back_to_the_row_predicate(monkeypatch):
    rows = [_row(1), _row(2), _row(3, chat=OTHER_CHAT), _row(4, chat=OTHER_CHAT)]
    _seed(rows)
    _tomb(rows[0], rows[2])
    with store.open() as con:
        assert readable.tombstones(con, ACCT) != readable.not_tombstoned()     # 正对照：会话预筛
    prefiltered = _selected()
    monkeypatch.setattr(readable, "_PREFILTER_MAX", 1)
    with store.open() as con:
        assert readable.tombstones(con, ACCT) == readable.not_tombstoned()
    assert _selected() == prefiltered == _keys([rows[1], rows[3]])


def test_aliases_splice_into_real_queries_with_placeholders_in_order():
    """会话 + 时间窗 + 读取范围同时给，占位符错位就选错行；两种别名写法都要能直接执行。"""
    rows = [_row(i) for i in range(1, 6)]
    _seed(rows + [_row(3, chat=OTHER_CHAT)])
    _degrade(rows[2])
    _tomb(rows[1])
    with store.open() as con:
        con.executemany(
            "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
            " engine, created_at) VALUES (?,?,?,?, 'ocr', '合成', 'fake', 1)",
            [(f"{r['msg_key']}|ocr", r["msg_key"], ACCT, CHAT) for r in rows])
        kw = {"scope": ReadScope((OTHER_CHAT,)), "chat_id": CHAT,
              "after_ts": T0 + 2, "before_ts": T0 + 5}
        bare = readable.where(con, ACCT, alias="messages", **kw)
        got = {r[0] for r in con.execute(f"SELECT msg_key FROM messages WHERE {bare.sql}", bare.args)}
        assert got == _keys(rows[2:4])

        joined = readable.where(con, ACCT, account_col="d.account", **kw)
        assert joined.sql.startswith("d.account = ?") and "m.account = ?" not in joined.sql
        got = {r[0] for r in con.execute(
            "SELECT m.msg_key FROM derived_text d JOIN messages m ON m.msg_key = d.msg_key"
            f" WHERE {joined.sql}", joined.args)}
        assert got == _keys(rows[2:4])


def test_read_scope_excludes_both_id_forms():
    rows = [_row(1), _row(2), _row(3, chat=OTHER_CHAT)]
    _seed(rows)
    _degrade(rows[1])
    assert _selected(scope=UNRESTRICTED) == _keys(rows)
    assert _selected(scope=ReadScope((CHAT,))) == _keys(rows[2:])


@pytest.mark.parametrize("inserted", [("message_1.db", "message_0.db"),
                                      ("message_0.db", "message_1.db")])
def test_messages_in_range_breaks_ties_by_msg_key(inserted):
    """两个分片同一秒、同 `local_id`：谁算「最近」由 `msg_key` 定，不随插入顺序与 `limit` 变。"""
    _seed([_row(7, shard=shard, ts=T0) for shard in inserted])
    top2, truncated = search.messages_in_range(CHAT, account=ACCT, limit=2)
    assert [r["shard"] for r in top2] == ["message_0.db", "message_1.db"] and not truncated
    top1, truncated = search.messages_in_range(CHAT, account=ACCT, limit=1)
    assert [r["msg_key"] for r in top1] == [top2[-1]["msg_key"]] and truncated
