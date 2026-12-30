"""第十轮：1–2 字关键词走短词索引（schema v14 的 `msg_short_fts`），不再全表 LIKE 扫描。

- 等价性：任意 1–2 个字符（CJK / 字母数字 / 标点 / emoji / 空白）的命中集合与 LIKE 路径逐条相同
  （大小写口径同 SQLite LIKE：只有 ASCII 不区分大小写；跨空白、正文首尾、内嵌 NUL 同口径）。
- 写入 / 改写 / 删除由触发器同步；`limit`、时间窗、会话、DENY、墓碑、`source_deleted`、
  辅助文本（引用原文）与现有路径同口径。
- 迁移 v13→v14 只建表、记进度；导出时分批补建（每批一个短写事务），补完前退回 LIKE 并在
  `degraded` 里说「短词索引补建中（已补 N/M）」；补完自动切换。`doctor` 看得到进度。
- purge / 墓碑：段数据里不留被删正文的词元（secure-delete），核查把它算进去。

合成索引库（`store.upsert_batch`）+ 合成加密库（导出 / purge 那几条）；不碰真实数据目录。
"""
from __future__ import annotations

import random

import pytest

from agent_wechat import (export, messages, migrations, purge, retrieval, search,
                          store, sync)
from agent_wechat.scope import ReadScope

from test_reader_export_pipeline import ACCT, FRIEND, T0, md5
from test_sync_audit import _base, _key

ACC = "acct"
CHAT = "xxx@chatroom"
OTHER = "yyy@chatroom"


def _row(i: int, content: str | None, *, chat: str = CHAT, ts: int | None = None):
    return messages.make_row(
        account=ACC, chat_md5=messages.md5_of(chat), chat_id=chat, shard="message_0.db",
        local_id=i, ts=T0 + i if ts is None else ts, msg_type=1, sender_id=None,
        sender_name=None, is_self=0, content=content, media_hint=None)


def _put(rows) -> None:
    with store.open() as con:
        store.upsert_batch(con, list(rows))


def _like_keys(q: str, account: str = ACC) -> set[str]:
    """现有 LIKE 路径的命中集合（同一条转义、同一个 ESCAPE）。"""
    esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    with store.open() as con:
        return {r[0] for r in con.execute(
            "SELECT msg_key FROM messages WHERE account = ? AND content LIKE ? ESCAPE '\\'",
            (account, f"%{esc}%"))}


def _hits(q: str, **kw) -> tuple[str, list[str], list[dict]]:
    res = search.search(q, account=kw.pop("account", ACC), limit=kw.pop("limit", 100_000), **kw)
    return res["mode"], [h["msg_key"] for h in res["hits"]], res["degraded"]


def _tokens(text: str) -> list[str]:
    """一段正文在短词索引里的词元：单字与相邻双字，各取 UTF-8 字节的十六进制（ASCII 折成小写）。"""
    t = "".join(c.lower() if c.isascii() else c for c in text)
    return ([t[i].encode().hex() for i in range(len(t))]
            + [t[i:i + 2].encode().hex() for i in range(len(t) - 1)])


def _short_blob(con) -> bytes:
    return b"".join(r[0] for r in con.execute(f"SELECT block FROM {store.SHORT_FTS}_data")
                    if isinstance(r[0], bytes))


def _assert_consistent(con) -> None:
    """短词索引与消息表一致：每行都在、结构自检通过、每条正文的每个单字 / 双字都查得回它。"""
    n = con.execute("SELECT count(*) FROM messages").fetchone()[0]
    assert con.execute(f"SELECT count(*) FROM {store.SHORT_FTS}_docsize").fetchone()[0] == n
    con.execute(f"INSERT INTO {store.SHORT_FTS}({store.SHORT_FTS}, rank) "
                "VALUES('integrity-check', 0)")
    for mid, content in con.execute("SELECT id, content FROM messages WHERE content <> ''"):
        for tok in set(_tokens(content.split("\x00", 1)[0])):
            hit = {r[0] for r in con.execute(
                f"SELECT rowid FROM {store.SHORT_FTS} WHERE {store.SHORT_FTS} MATCH ?",
                (f'"{tok}"',))}
            assert mid in hit, (content, tok)
    con.commit()


# ================================================================ A. 等价性

# 刻意凑齐 LIKE 的各个边角：ASCII 大小写、非 ASCII 的「大小写」（LIKE 不折）、全角、组合附加符、
# LIKE 的元字符、各种空白、BMP 外字符（Python 里是一个码点、UTF-16 里是代理对）、内嵌 NUL。
ALPHABET = (list("你好世界的了吗") + list("aAbBzZ09") + list("%_\\'\"")
            + [" ", "\n", "\t", "\u3000", "😀", "👍", "é", "É", "\u0301", "Ａ", "ａ", "Σ", "σ",
               "İ", "i", "\x00"])


def test_random_one_and_two_char_queries_hit_exactly_what_like_hits():
    rnd = random.Random(20261202)
    contents = ["".join(rnd.choice(ALPHABET) for _ in range(rnd.randrange(0, 14)))
                for _ in range(400)]
    contents += [None, "", "你", "好你", "a b", "AB", "ab\nc"]
    _put(_row(i, c) for i, c in enumerate(contents, 1))
    queries = {c for c in ALPHABET if c.strip()}
    queries |= {rnd.choice(ALPHABET) + rnd.choice(ALPHABET) for _ in range(400)}
    for c in contents[:200]:
        if c and len(c) >= 2:
            j = rnd.randrange(len(c) - 1)
            queries.add(c[j:j + 2])
    checked = 0
    for q in sorted(queries):
        q = q.strip()
        if not q or "\x00" in q or len(q) > 2:
            continue
        mode, keys, _ = _hits(q)
        assert mode == "short", q
        assert set(keys) == _like_keys(q), repr(q)
        checked += 1
    assert checked > 300


def test_ascii_case_folds_but_other_scripts_do_not():
    _put([_row(1, "Hello"), _row(2, "ÄBC"), _row(3, "ＡＢ全角"), _row(4, "Σοφία")])
    for q in ("he", "HE", "hE", "LL", "äb", "ÄB", "ａｂ", "ＡＢ", "σο", "Σο", "a"):
        mode, keys, _ = _hits(q)
        assert mode == "short" and set(keys) == _like_keys(q), q
    assert set(_hits("he")[1]) == {messages.row_key(ACC, messages.md5_of(CHAT), "message_0.db",
                                                    1, T0 + 1)}
    assert _hits("äb")[1] == [], "LIKE 只折 ASCII：ä 与 Ä 不算同一个字"


def test_two_char_query_does_not_bridge_whitespace_and_respects_text_edges():
    _put([_row(1, "你 好"), _row(2, "你\n好"), _row(3, "你好"), _row(4, "好你"),
          _row(5, "x你好"), _row(6, "你好y")])
    assert set(_hits("你好")[1]) == _like_keys("你好") and len(_like_keys("你好")) == 3
    assert set(_hits("好你")[1]) == _like_keys("好你") and len(_like_keys("好你")) == 1
    for q in ("你", "好", "x你", "好y", "y", "x"):
        assert set(_hits(q)[1]) == _like_keys(q), q


def test_non_bmp_characters_count_as_one_character():
    _put([_row(1, "测😀试"), _row(2, "😀👍"), _row(3, "👍"), _row(4, "测试")])
    for q in ("😀", "👍", "测😀", "😀试", "😀👍", "测试"):
        mode, keys, _ = _hits(q)
        assert mode == "short" and set(keys) == _like_keys(q), q
    assert len(_hits("😀")[1]) == 2


def test_like_metacharacters_are_literal():
    _put([_row(1, "100%"), _row(2, "a_b"), _row(3, "C:\\x"), _row(4, "abc")])
    for q in ("%", "_", "\\", "0%", "a_", "\\x"):
        assert set(_hits(q)[1]) == _like_keys(q) and _like_keys(q), q


# ================================================================ A. 写入 / 改写 / 删除同步

def test_insert_update_delete_keep_the_short_index_in_sync():
    _put([_row(1, "旧的正文"), _row(2, "别的话")])
    key1 = _row(1, "")["msg_key"]
    assert _hits("旧的")[1] == [key1]
    _put([_row(1, "新的内容")])                              # 同一 msg_key 的正文被改写
    assert _hits("旧的")[1] == [] and _hits("新的")[1] == [key1]
    assert _hits("旧")[1] == [] and _hits("内")[1] == [key1]
    with store.open() as con:
        _assert_consistent(con)
        con.execute("PRAGMA secure_delete=ON")
        con.execute("BEGIN IMMEDIATE")
        store.delete_chat(con, account=ACC, chat_id=CHAT)
        con.commit()
        assert con.execute(f"SELECT count(*) FROM {store.SHORT_FTS}_docsize").fetchone()[0] == 0
    assert _hits("新的")[1] == [] and _hits("话")[1] == []


def test_chat_id_heal_alone_does_not_rewrite_the_short_index():
    """只改会话名（退化名自愈）不动正文：触发器不该为它删一次插一次。"""
    _put([_row(1, "原样正文")])
    with store.open() as con:
        before = con.execute(f"SELECT count(*) FROM {store.SHORT_FTS}_data").fetchone()[0]
        con.execute("UPDATE messages SET chat_id = 'zzz@chatroom'")
        con.commit()
        assert con.execute(f"SELECT count(*) FROM {store.SHORT_FTS}_data").fetchone()[0] == before
        _assert_consistent(con)


# ================================================================ A. 与现有路径同口径的过滤

def _seed_filters() -> dict[int, str]:
    rows = [_row(i, f"第{i}条有猫", chat=CHAT if i % 2 else OTHER) for i in range(1, 11)]
    _put(rows)
    return {i: r["msg_key"] for i, r in enumerate(rows, 1)}


def test_limit_window_chat_deny_tombstone_and_source_deleted_match_the_like_path():
    k = _seed_filters()
    newest_first = [k[i] for i in range(10, 0, -1)]
    assert _hits("猫") == ("short", newest_first, [])
    assert _hits("猫", limit=3)[1] == newest_first[:3]
    assert _hits("猫", after_ts=T0 + 4, before_ts=T0 + 8)[1] == [k[7], k[6], k[5], k[4]]
    assert _hits("猫", chat_id=CHAT)[1] == [k[i] for i in (9, 7, 5, 3, 1)]
    assert _hits("猫", scope=ReadScope((OTHER,)))[1] == [k[i] for i in (9, 7, 5, 3, 1)]
    with store.open() as con:
        con.execute("INSERT INTO exclusions.excluded(msg_key, account, chat_md5, excluded_at) "
                    "VALUES (?,?,?,0)", (k[9], ACC, messages.md5_of(CHAT)))
        con.execute("UPDATE messages SET source_gone_at = 1 WHERE msg_key = ?", (k[7],))
        con.commit()
    res = search.search("有猫", account=ACC, chat_id=CHAT, limit=2)
    assert res["mode"] == "short"
    assert [h["msg_key"] for h in res["hits"]] == [k[7], k[5]], "墓碑行不出现"
    assert res["hits"][0][messages.SOURCE_DELETED] is True
    assert messages.SOURCE_DELETED not in res["hits"][1]
    assert res["hits"][0]["snip"] is None, "与 LIKE 路径一样不给高亮片段"


@pytest.mark.parametrize("few, dense", [(10**9, 10**9 + 1), (10, 10**9), (1, 2)],
                         ids=["索引驱动", "IN 集合", "逐行从新到旧"])
def test_every_execution_plan_returns_the_newest_page_like_the_like_path(monkeypatch, few, dense):
    """按命中量挑的三种执行方式（`search._SHORT_FEW` / `_SHORT_DENSE`）：同一批数据、同一组过滤，
    答案都与 LIKE 路径逐条相同、按时间从新到旧取前 limit 条（同一秒里 id 大的在前）。"""
    monkeypatch.setattr(search, "_SHORT_FEW", few)
    monkeypatch.setattr(search, "_SHORT_DENSE", dense)
    _put(_row(i, "的" if i % 3 else "了", chat=CHAT if i % 5 else OTHER,
              ts=T0 + (i * 7919) % 400) for i in range(1, 601))
    with store.open() as con:
        want = [r[0] for r in con.execute(
            "SELECT msg_key FROM messages WHERE content LIKE '%的%' ORDER BY ts DESC, id DESC")]
        chat_md5 = messages.md5_of(OTHER)
        in_chat = [r[0] for r in con.execute(
            "SELECT msg_key FROM messages WHERE content LIKE '%的%' AND chat_md5 = ? "
            "AND ts >= ? AND ts < ? ORDER BY ts DESC, id DESC", (chat_md5, T0 + 50, T0 + 300))]
    assert _hits("的", limit=25) == ("short", want[:25], [])
    assert _hits("的", chat_id=OTHER, after_ts=T0 + 50, before_ts=T0 + 300) == ("short", in_chat, [])


def test_hybrid_keyword_leg_uses_the_short_index():
    _seed_filters()
    res = retrieval.search_messages("猫", account=ACC, mode="keyword")
    assert len(res["hits"]) == 10


# ================================================================ B. 迁移 v13 → v14 与存量补建

def _downgrade_to_v13(con) -> None:
    for t in store.SHORT_TRIGGER_NAMES:
        con.execute(f"DROP TRIGGER IF EXISTS {t}")
    for t in (store.SHORT_FTS, "short_backfill"):
        con.execute(f"DROP TABLE IF EXISTS {t}")
    con.execute(f"UPDATE {migrations.VERSION_TABLE} SET version = 13 WHERE scope = ?",
                (migrations.SCOPE_MAIN,))
    con.commit()


def _seed_v13(n: int) -> list[str]:
    rows = [_row(i, f"第{i}句旧话") for i in range(1, n + 1)]
    _put(rows)
    with store.open() as con:
        _downgrade_to_v13(con)
    return [r["msg_key"] for r in rows]


def test_migration_v14_creates_the_index_and_queues_a_backfill():
    keys = _seed_v13(5)
    with store.open() as con:                       # 重连 → 迁移 v14
        assert migrations.stored_version(con, migrations.SCOPE_MAIN) == store.SCHEMA_VERSION == 14
        assert store.short_index_progress(con) == {"ready": False, "indexed": 0, "total": 5}
        assert con.execute(f"SELECT count(*) FROM {store.SHORT_FTS}_docsize").fetchone()[0] == 0, \
            "迁移本身不逐行切词（不长时间持写锁）"
        if store.FTS_SECURE_DELETE_SUPPORTED:
            assert con.execute(f"SELECT v FROM {store.SHORT_FTS}_config WHERE k='secure-delete'"
                               ).fetchone()[0] == 1
    mode, hits, notes = _hits("旧话")
    assert mode == "like" and set(hits) == set(keys), "补完前退回 LIKE，结果不缺"
    assert [n["capability"] for n in notes] == ["search_short"]
    assert "短词索引补建中（已补 0/5）" in notes[0]["effect"]


def test_backfill_commits_page_by_page_reports_progress_and_switches_over():
    keys = _seed_v13(5)
    with store.open() as con:
        assert store.short_backfill_step(con, 2) == 2
        assert store.short_index_progress(con) == {"ready": False, "indexed": 2, "total": 5}
    assert "已补 2/5" in _hits("旧话")[2][0]["effect"]
    with store.open() as con:
        assert export.backfill_short(con, batch=2) == 3
        assert store.short_index_progress(con) == {"ready": True, "indexed": 5, "total": 5}
        assert export.backfill_short(con) == 0, "补完一次就不再扫"
        _assert_consistent(con)
    assert _hits("旧话") == ("short", keys[::-1], [])


def test_writes_during_the_backfill_neither_double_index_nor_corrupt():
    """补建窗口里的行由补建负责、窗口外的行由触发器负责：两边都动过的行不重复、不写坏。"""
    keys = _seed_v13(6)
    with store.open() as con:
        store.short_backfill_step(con, 2)            # 1–2 已补，3–6 待补
    _put([_row(7, "新来的话"), _row(4, "第4句改过"), _row(2, "第2句改过")])
    with store.open() as con:
        con.execute("PRAGMA secure_delete=ON")
        con.execute("DELETE FROM messages WHERE msg_key IN (?, ?)", (keys[0], keys[4]))
        con.commit()
        export.backfill_short(con, batch=2)
        assert store.short_index_progress(con)["ready"] is True
        _assert_consistent(con)
    for q in ("改过", "旧话", "新来", "4句", "第"):
        assert set(_hits(q)[1]) == _like_keys(q), q


def test_export_runs_the_short_backfill(tmp_path, monkeypatch):
    _base(tmp_path, monkeypatch, [(1, 1, 1, T0 + 1, "导出前的旧话", 0)])
    export.run_export(ACCT)
    with store.open() as con:
        con.execute("UPDATE short_backfill SET lo = 0")          # 模拟 v14 之前的存量
        con.execute(f"INSERT INTO {store.SHORT_FTS}({store.SHORT_FTS}) VALUES('delete-all')")
        con.commit()
    assert search.search("旧话", account=ACCT)["mode"] == "like"
    export.run_export(ACCT)
    with store.open() as con:
        assert store.short_index_progress(con)["ready"] is True
        _assert_consistent(con)
    assert search.search("旧话", account=ACCT)["mode"] == "short"


def test_first_export_ends_with_a_ready_short_index(tmp_path, monkeypatch):
    _base(tmp_path, monkeypatch, [(i, 1, 1, T0 + i, f"第{i}条首导", 0) for i in range(1, 6)])
    assert export.run_export(ACCT).rows == 5
    with store.open() as con:
        assert store.short_index_progress(con) == {"ready": True, "indexed": 5, "total": 5}
        _assert_consistent(con)
    assert search.search("首导", account=ACCT)["mode"] == "short"


def test_a_short_index_emptied_behind_our_back_falls_back_and_heals():
    keys = [r["msg_key"] for r in [_row(1, "甲乙"), _row(2, "乙丙")]]
    _put([_row(1, "甲乙"), _row(2, "乙丙")])
    with store.open() as con:
        con.execute(f"DROP TABLE {store.SHORT_FTS}")
        con.commit()
    with store.open():                                  # 可写打开时 ensure 把表建回来（空的）
        pass
    mode, hits, notes = _hits("乙")
    assert mode == "like" and set(hits) == set(keys)
    assert notes and notes[0]["capability"] == "search_short" and "失同步" in notes[0]["effect"]
    with store.open() as con:
        export.backfill_short(con)
        _assert_consistent(con)
    assert _hits("乙")[0] == "short"


def test_doctor_reports_short_index_progress():
    _seed_v13(3)
    with store.open() as con:
        store.short_backfill_step(con, 1)
    info = sync.diagnose()
    assert info["fts"]["short"] == {"ready": False, "indexed": 1, "total": 3}
    with store.open() as con:
        export.backfill_short(con)
    assert sync.diagnose()["fts"]["short"] == {"ready": True, "indexed": 3, "total": 3}


# ================================================================ B. 辅助文本与删除 / 隐私

def test_short_query_also_reaches_quote_text_via_like(tmp_path, monkeypatch):
    from test_quote_aux_index import quote_xml
    _base(tmp_path, monkeypatch, [(1, 1, 1, T0 + 1, "前情", 0),
                                  (2, 49, 1, T0 + 2, quote_xml("好的", "明天开会"), 0)])
    export.run_export(ACCT)
    res = search.search("开会", account=ACCT)
    assert res["mode"] == "short"
    assert [(h["msg_key"], h.get("matched_in")) for h in res["hits"]] == [(_key(2), "quote")]


SECRET = "龘靐齉齾"


@pytest.mark.skipif(not store.FTS_SECURE_DELETE_SUPPORTED, reason="SQLite < 3.42 没有 FTS5 secure-delete")
def test_purge_chat_leaves_no_short_tokens_in_segment_data(tmp_path, monkeypatch):
    _base(tmp_path, monkeypatch, [(1, 1, 1, T0 + 1, SECRET, 0), (2, 1, 1, T0 + 2, "普通", 0)])
    export.run_export(ACCT)
    with store.open() as con:
        assert [t for t in _tokens(SECRET) if t.encode() in _short_blob(con)], "前提：删之前段数据里有"
        assert store.chat_row_counts(con, ACCT, FRIEND)["short_fts_orphans"] == 0
    plan = purge.plan_chat([{"account": ACCT, "chat_id": FRIEND}])
    purge.execute_chat(plan)
    with store.open() as con:
        assert [t for t in _tokens(SECRET) if t.encode() in _short_blob(con)] == []
        assert con.execute(f"SELECT count(*) FROM {store.SHORT_FTS}_docsize").fetchone()[0] == 0
        assert store.chat_row_counts(con, ACCT, FRIEND)["short_fts_orphans"] == 0
    assert purge.verify_chat(plan).leftover == ()
    assert search.search("龘", account=ACCT)["hits"] == []


def test_orphan_short_rows_show_up_in_the_purge_verification(tmp_path, monkeypatch):
    """触发器失效（被手工删）后删掉的行留在短词索引里：核查必须看得见，不许报干净。"""
    _base(tmp_path, monkeypatch, [(1, 1, 1, T0 + 1, SECRET, 0)])
    export.run_export(ACCT)
    with store.open() as con:
        con.execute("DROP TRIGGER msg_short_ad")
        con.execute("DELETE FROM messages")
        con.commit()
        assert store.chat_row_counts(con, ACCT, FRIEND)["short_fts_orphans"] == 1


def test_tombstoned_rows_are_not_returned_by_the_short_path(tmp_path, monkeypatch):
    _base(tmp_path, monkeypatch, [(1, 1, 1, T0 + 1, "秘密", 0), (2, 1, 1, T0 + 2, "秘方", 0)])
    export.run_export(ACCT)
    with store.open() as con:
        con.execute("INSERT INTO exclusions.excluded(msg_key, account, chat_md5, excluded_at) "
                    "VALUES (?,?,?,0)", (_key(1), ACCT, md5(FRIEND)))
        con.commit()
    res = search.search("秘", account=ACCT)
    assert res["mode"] == "short" and [h["msg_key"] for h in res["hits"]] == [_key(2)]
