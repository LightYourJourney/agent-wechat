"""第三轮审查：检索三路（keyword / semantic / derived）与向量脏队列的修复回归。

合成索引库 + 假 embedder / 假引擎；不读微信、不下载模型、不碰真实数据目录。
"""
from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager

import pytest

from agent_wechat import (chat_md, chatview, derived, errors, exclusions, messages,
                          retrieval, search, store, vector)

from test_derived import FakeOcr, _env as derived_env
from test_vector import FakeEmbedder

ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_friend02"
T0 = 1700000000


def _md5(chat: str) -> str:
    return hashlib.md5(chat.encode()).hexdigest()


def _row(lid: int, content: str, *, chat: str = CHAT, msg_type: int = 1):
    return messages.make_row(
        account=ACCT, chat_md5=_md5(chat), chat_id=chat,
        shard="message_0.db", local_id=lid, ts=T0 + lid, msg_type=msg_type,
        sender_id=None, sender_name=None, is_self=0, content=content, media_hint=None)


def _seed(rows):
    with store.open() as con:
        store.upsert_batch(con, rows)


def _tomb(*rows):
    """给这几行立碑，但**不删消息行**——purge 两段式在「墓碑已提交、删行未提交」时的状态。"""
    with store.open() as con:
        exclusions.add(con, [(r["msg_key"], ACCT, r["chat_md5"]) for r in rows])


def _lids(hits) -> list[int]:
    return sorted(int(h["msg_key"].split("|")[3]) for h in hits)


# ---------------------------------------------------------------- 1. FTS 只查正文列

def test_fts_query_equal_to_chat_id_fragment_does_not_hit_by_chat_id():
    """修前：`MATCH` 没限定列，`wxid_friend` 是 chat_id 的子串 → 该会话全部消息都命中，
    而正文里根本没有这个词（LIKE 路只查 content，两路答案不同）。"""
    _seed([_row(1, "今天吃饭"), _row(2, "明天开会")])
    assert search.search("wxid_friend", account=ACCT)["hits"] == []
    # 正文里真有的词照常命中
    assert _lids(search.search("今天吃饭", account=ACCT)["hits"]) == [1]


def test_fts_query_equal_to_chatroom_suffix_does_not_hit_every_group():
    _seed([_row(1, "大家好", chat="123@chatroom")])
    assert search.search("chatroom", account=ACCT)["hits"] == []


def test_keyword_mode_of_unified_search_ignores_chat_id_matches():
    """经 `retrieval.search_messages(mode="keyword")` 的同一条路径。"""
    _seed([_row(1, "今天吃饭")])
    res = retrieval.search_messages("wxid_friend", account=ACCT, mode="keyword")
    assert res["hits"] == []


# ---------------------------------------------------------------- 2. 三路都看墓碑

def test_keyword_search_skips_tombstoned_message_but_keeps_new_ones():
    """修前：purge 的删行事务未提交（或第二段失败）期间，已立碑的消息仍被检索到；
    同会话里不在墓碑中的消息（purge 之后新到的）必须照常返回，不能整会话排除。"""
    rows = [_row(1, "爬山聚会甲"), _row(2, "爬山聚会乙")]
    _seed(rows)
    _tomb(rows[0])
    assert _lids(search.search("爬山聚会", account=ACCT)["hits"]) == [2]    # FTS 路
    assert _lids(search.search("爬山", account=ACCT)["hits"]) == [2]        # LIKE 路（2 字）


def test_keyword_search_honours_legacy_four_segment_tombstone():
    """v10 之前的墓碑只有 4 段：与 `exclusions.is_excluded` 同口径，前四段相同就挡。"""
    rows = [_row(1, "爬山聚会甲"), _row(2, "爬山聚会乙")]
    _seed(rows)
    with store.open() as con:
        exclusions.add(con, [(messages.legacy_key(rows[0]["msg_key"]), ACCT, rows[0]["chat_md5"])])
    assert _lids(search.search("爬山聚会", account=ACCT)["hits"]) == [2]


def test_unified_search_hides_tombstoned_message():
    rows = [_row(1, "爬山聚会甲"), _row(2, "爬山聚会乙")]
    _seed(rows)
    _tomb(rows[0])
    res = retrieval.search_messages("爬山聚会", account=ACCT, mode="keyword")
    assert _lids(res["hits"]) == [2]


def test_derived_search_skips_tombstoned_message():
    rows = [_row(1, "[图片]", msg_type=messages.TYPE_IMAGE),
            _row(2, "[图片]", msg_type=messages.TYPE_IMAGE)]
    _seed(rows)
    with store.open() as con:
        for r in rows:
            con.execute(
                "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
                " engine, created_at) VALUES (?,?,?,?, 'ocr', '发票金额一百', 'fake', 1)",
                (f"{r['msg_key']}|ocr", r["msg_key"], ACCT, CHAT))
    _tomb(rows[0])
    assert _lids(derived.search_derived("发票金额", account=ACCT)["hits"]) == [2]
    assert _lids(derived.search_derived("发票", account=ACCT, limit=5)["hits"]) == [2]


@pytest.fixture()
def vcon():
    c = vector.connect()
    yield c
    c.close()


def test_semantic_search_skips_tombstoned_message(vcon):
    rows = [_row(1, "爬山聚会甲"), _row(2, "爬山聚会乙")]
    store.upsert_batch(vcon, rows)
    vcon.commit()
    fake = FakeEmbedder()
    vector.build_index(accounts=[ACCT], embedder=fake)
    exclusions.add(vcon, [(rows[0]["msg_key"], ACCT, rows[0]["chat_md5"])])
    vcon.commit()
    res = vector.semantic_search("爬山", account=ACCT, embedder=fake)
    assert _lids(res["hits"]) == [2]


def test_get_context_neighbours_skip_tombstoned_messages():
    """同一条「墓碑已写、行还在」的窗口：邻居也不能把已立碑的消息带出来。"""
    rows = [_row(1, "爬山聚会甲"), _row(2, "爬山聚会乙"), _row(3, "爬山聚会丙")]
    _seed(rows)
    _tomb(rows[0])
    res = retrieval.get_context(rows[1]["msg_key"], account=ACCT, before=2, after=2)
    assert _lids(res["messages"]) == [2, 3]


# ---------------------------------------------------------------- 3. 会话身份：真名与退化 id 并存

def _mixed_chat():
    """同一会话（同一 chat_md5）里 1、3 是真名、2 是退化 `md5:<hex>` 形态。"""
    degraded = messages.degraded_chat_id(_md5(CHAT))
    _seed([_row(1, "爬山聚会甲"), _row(2, "爬山聚会乙"), _row(3, "爬山聚会丙")])
    # `upsert_batch` 会把同一 md5 的 chat_id 自愈成真名；自愈是尽力而为，所以直接改库造出
    # 「自愈没赶上」的状态（真机上就是这样并存的）
    with store.open() as con:
        con.execute("UPDATE messages SET chat_id=? WHERE local_id=2", (degraded,))
    return degraded


def test_keyword_search_with_chat_filter_covers_both_id_forms():
    """修前：`chat_id = ?` 精确比，只搜到与入参同形态的那一半。"""
    degraded = _mixed_chat()
    for form in (CHAT, degraded):
        assert _lids(search.search("爬山聚会", chat_id=form, account=ACCT)["hits"]) == [1, 2, 3]
        assert _lids(search.search("爬山", chat_id=form, account=ACCT)["hits"]) == [1, 2, 3]


def test_derived_search_with_chat_filter_covers_both_id_forms():
    degraded = _mixed_chat()
    with store.open() as con:
        for lid, cid in ((1, CHAT), (2, degraded)):
            key = _row(lid, "x")["msg_key"]
            con.execute(
                "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
                " engine, created_at) VALUES (?,?,?,?, 'ocr', '发票金额一百', 'fake', 1)",
                (f"{key}|ocr", key, ACCT, cid))
    for form in (CHAT, degraded):
        res = derived.search_derived("发票金额", chat_id=form, account=ACCT)
        assert _lids(res["hits"]) == [1, 2]


def test_get_context_neighbours_cover_both_id_forms():
    """修前：邻居按 `chat_id = row.chat_id` 取，退化形态的那条看不到真名形态的前后文。"""
    _mixed_chat()
    res = retrieval.get_context(_row(2, "x")["msg_key"], account=ACCT, before=1, after=1)
    assert _lids(res["messages"]) == [1, 2, 3]


def test_messages_in_range_covers_both_id_forms():
    degraded = _mixed_chat()
    for form in (CHAT, degraded):
        rows, _ = search.messages_in_range(form, account=ACCT)
        assert [r["local_id"] for r in rows] == [1, 2, 3]


# ---------------------------------------------------------------- 4. apply_dirty 嵌入期间正文又被改

def test_apply_dirty_keeps_queue_row_when_content_changes_during_embedding(vcon):
    """修前：写事务里只按 (id, msg_key) 复查存活就写向量并出队——嵌入期间正文又被改，
    旧正文的向量被写入、新的重嵌请求被出队吞掉，向量永远停在旧文本上。"""
    c = vcon
    store.upsert_batch(c, [_row(1, "第一版正文")])
    c.commit()
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(c, [_row(1, "第二版正文")])
    c.commit()
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 1

    class EditMidway(FakeEmbedder):
        def embed(self, texts):
            out = super().embed(texts)
            store.upsert_batch(c, [_row(1, "第三版正文")])   # 无锁嵌入的几秒里，正文又被改
            c.commit()
            return out

    stats = vector.apply_dirty(c, accounts=[ACCT], embedder=EditMidway())
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 1, "新的重嵌请求被吞掉了"
    assert stats["changed"] == 1 and stats["embedded"] == 0, stats

    nxt = FakeEmbedder()
    stats = vector.apply_dirty(c, accounts=[ACCT], embedder=nxt)
    assert stats["embedded"] == 1
    assert any("第三版正文" in t for batch in nxt.calls for t in batch)
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 0


# ---------------------------------------------------------------- 5. vector._date 越界时间戳

@pytest.mark.parametrize("ts", [10 ** 30, -10 ** 30, 2 ** 63, 253402300800 * 10 ** 6])
def test_vector_date_survives_out_of_range_timestamps(ts):
    """修前：`time.localtime` 对越界值抛裸 OSError/OverflowError/ValueError，
    前向构建每次都在同一条上中断。"""
    assert vector._date(ts) == ""
    row = _row(1, "正文")
    row["ts"] = ts
    assert vector.doc_text(row, None).endswith("| 正文")


# ---------------------------------------------------------------- 6. derived._insert 未生效的原因

def _ingest_with_midway(tmp_path, monkeypatch, midway):
    derived_env(tmp_path, monkeypatch)

    class Ocr(FakeOcr):
        def extract(self, path):
            midway()
            return super().extract(path)

    return derived.ingest(ACCT, "wxid_friend01", kinds=("ocr",), ocr=Ocr("新识别文字"))


def _img_key() -> str:
    return messages.row_key(ACCT, _md5("wxid_friend01"), "message_0.db", 1, T0 + 1)


def test_ingest_reports_edited_when_user_edit_lands_during_recognition(tmp_path, monkeypatch):
    """修前：upsert 因「用户已编辑」而 rowcount==0 也一律记成 `excluded`（「识别期间被销毁」）。"""
    def midway():
        with store.open() as con:
            con.execute(
                "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
                " engine, created_at, status) VALUES (?,?,?,?, 'ocr', '用户改过', 'fake', 1,"
                " 'edited')", (f"{_img_key()}|ocr", _img_key(), ACCT, "wxid_friend01"))

    res = _ingest_with_midway(tmp_path, monkeypatch, midway)
    assert res["skipped"] == {"edited": 1}, res


def test_ingest_reports_deleted_when_user_delete_lands_during_recognition(tmp_path, monkeypatch):
    def midway():
        with store.open() as con:
            con.execute("INSERT INTO derived_tombstone(msg_key, kind, deleted_at)"
                        " VALUES (?, 'ocr', 1)", (_img_key(),))

    res = _ingest_with_midway(tmp_path, monkeypatch, midway)
    assert res["skipped"] == {"deleted": 1}, res


def test_ingest_still_reports_excluded_when_purged_during_recognition(tmp_path, monkeypatch):
    def midway():
        with store.open() as con:
            exclusions.add(con, [(_img_key(), ACCT, _md5("wxid_friend01"))])

    res = _ingest_with_midway(tmp_path, monkeypatch, midway)
    assert res["skipped"] == {"excluded": 1}, res


# ---------------------------------------------------------------- 7. 派生检索不吞库侧错误

class _FtsBroken:
    """代理连接：碰到派生 FTS 的查询就报 `msg`，其余照常。
    （`store.connect` 每次都会把被删的 derived_fts 重建成空表，所以不能靠 DROP 造结构性错误。）"""

    def __init__(self, con, msg):
        self._con, self._msg = con, msg

    def execute(self, sql, *a):
        if "derived_fts" in sql:
            raise sqlite3.OperationalError(self._msg)
        return self._con.execute(sql, *a)

    def __getattr__(self, name):          # 其余（如兜底注册的折叠函数）照转给真连接
        return getattr(self._con, name)


def _break_derived_fts(monkeypatch, msg):
    real_open = store.open

    @contextmanager
    def fake_open(*a, **kw):
        with real_open(*a, **kw) as con:
            yield _FtsBroken(con, msg)

    monkeypatch.setattr(store, "open", fake_open)


def test_search_derived_does_not_treat_locked_database_as_missing_fts(monkeypatch):
    """修前：任何 OperationalError 都当「FTS 不可用」静默退到 LIKE。"""
    _seed([_row(1, "[图片]", msg_type=messages.TYPE_IMAGE)])
    _break_derived_fts(monkeypatch, "database is locked")
    with pytest.raises(errors.IndexUnavailable):
        derived.search_derived("发票金额", account=ACCT)


def test_search_derived_still_falls_back_to_like_on_structural_error(monkeypatch):
    _seed([_row(1, "[图片]", msg_type=messages.TYPE_IMAGE)])
    with store.open() as con:
        key = _row(1, "x")["msg_key"]
        con.execute(
            "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
            " engine, created_at) VALUES (?,?,?,?, 'ocr', '发票金额一百', 'fake', 1)",
            (f"{key}|ocr", key, ACCT, CHAT))
    _break_derived_fts(monkeypatch, "no such table: derived_fts")   # 结构不完整
    assert _lids(derived.search_derived("发票金额", account=ACCT)["hits"]) == [1]


def test_hybrid_search_degrades_when_derived_route_is_unavailable(monkeypatch):
    """修前：hybrid 只接 `DerivedInputError`，派生路抛 IndexUnavailable 让整次检索失败。"""
    _seed([_row(1, "爬山聚会甲")])

    def boom(*a, **kw):
        raise errors.IndexUnavailable("本地检索库不可用：database is locked")

    monkeypatch.setattr(derived, "search_derived", boom)
    res = retrieval.search_messages("爬山聚会", account=ACCT, mode="hybrid")
    assert _lids(res["hits"]) == [1]
    assert any(d["capability"] == "derived" for d in res["degraded"]), res["degraded"]


# ---------------------------------------------------------------- 8. Markdown H1 单行槽位

def test_markdown_h1_title_with_newline_stays_on_one_line():
    """修前：H1 用 `_esc_md`（不折叠换行），标题的第二行落到标题之外成了独立段落。"""
    view = chatview.build("c", title="甲\n乙", rows=[], parts={}, media={}, out_dir="/tmp",
                          truncated=False, unparsed=0, rejected=0, degraded=())
    out = chat_md.render(view)
    assert out.splitlines()[0] == "# 会话：甲 乙", out.splitlines()[:3]


# ---------------------------------------------------------------- LIKE 兜底也跑不了时要直说

def _raw_sql(*statements: str) -> None:
    con = sqlite3.connect(store.DB_PATH)
    for s in statements:
        con.execute(s)
    con.commit()
    con.close()


@pytest.mark.parametrize("query", ["周末爬山", "爬山"], ids=["fts", "short"])
def test_search_on_a_structure_too_old_to_scan_says_the_body_was_not_searched(query):
    """v11 的库（`messages` 没有 `source_gone_at`）在只读入口里检索：LIKE 兜底同样撞缺列，
    返回 0 条时不能说「已退回 LIKE 兜底」——那等于说搜过了、没有。"""
    _seed([_row(1, "周末爬山吗")])
    _raw_sql("DROP INDEX idx_msg_src", "ALTER TABLE messages DROP COLUMN source_gone_at")
    res = search.search(query, account=ACCT)
    assert res["total"] == 0
    effects = [n["effect"] for n in res["degraded"]
               if n["capability"] in ("search_fts", "search_short")]
    assert len(effects) == 1
    assert "没有搜消息正文" in effects[0] and "0 命中不代表没有" in effects[0]
    assert "已退回" not in effects[0]
    assert "重跑一次导出" in effects[0] and "不要为此 purge --index" in effects[0]


def test_search_that_can_still_scan_keeps_saying_it_fell_back():
    _seed([_row(1, "周末爬山吗")])
    _raw_sql("DROP TABLE messages_fts")
    res = search.search("周末爬山", account=ACCT)
    assert res["total"] == 1 and res["mode"] == "like"
    assert any("已退回 LIKE 兜底" in n["effect"] for n in res["degraded"])
