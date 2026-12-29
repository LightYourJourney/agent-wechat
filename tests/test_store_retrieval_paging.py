"""第七轮审查：store / search / retrieval / 翻页用例的修复回归。

合成索引库；不读微信、不下载模型、不碰真实数据目录（conftest 的隔离闸）。
"""
from __future__ import annotations

import contextlib
import hashlib
import sqlite3
import time
from types import SimpleNamespace

import pytest

from agent_wechat import errors, exclusions, messages, retrieval, search, store, usecases, vector
from agent_wechat.usecases import chat as uc_chat

from test_chat_export import ACCT as EXPORT_ACCT, _seed as export_seed, chat_env, con  # noqa: F401

ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_friend01"
PHONE = "138" + "00001234"   # 拼接：源码里不留完整的手机号形字面量（scan.py）
T0 = 1700000000


def _md5(chat: str) -> str:
    return hashlib.md5(chat.encode()).hexdigest()


def _row(lid: int, content: str = "x", *, chat_id: str = CHAT, ts: int | None = None):
    return messages.make_row(
        account=ACCT, chat_md5=_md5(CHAT), chat_id=chat_id,
        shard="message_0.db", local_id=lid, ts=T0 + lid if ts is None else ts, msg_type=1,
        sender_id=None, sender_name=None, is_self=0, content=content, media_hint=None)


def _seed(rows):
    with store.open() as c:
        store.upsert_batch(c, rows)


def _tomb(*rows):
    """只立碑、不删行：purge 两段式「墓碑已提交、删行未提交」的中间态。"""
    with store.open() as c:
        exclusions.add(c, [(r["msg_key"], ACCT, r["chat_md5"]) for r in rows])


def _lid(key: str) -> int:
    return int(key.split("|")[3])


# ---------------------------------------------------------------- 1. 读取点认墓碑

def test_message_page_skips_tombstoned_messages():
    rows = [_row(1), _row(2), _row(3)]
    _seed(rows)
    _tomb(rows[1])
    with store.open() as c:
        page = store.message_page(c, ACCT, CHAT)
    assert [_lid(m["msg_key"]) for m in page["messages"]] == [3, 1]


def test_messages_in_range_skips_tombstoned_messages():
    rows = [_row(1), _row(2), _row(3)]
    _seed(rows)
    _tomb(rows[0])
    got, _ = search.messages_in_range(CHAT, account=ACCT)
    assert [_lid(r["msg_key"]) for r in got] == [2, 3]


def test_chats_in_index_counts_only_live_messages():
    other = "wxid_friend02"
    rows = [_row(1), _row(2), _row(3)]
    gone = messages.make_row(
        account=ACCT, chat_md5=_md5(other), chat_id=other, shard="message_0.db",
        local_id=1, ts=T0, msg_type=1, sender_id=None, sender_name=None, is_self=0,
        content="y", media_hint=None)
    _seed([*rows, gone])
    _tomb(rows[0])
    with store.open() as c:
        exclusions.add(c, [(gone["msg_key"], ACCT, gone["chat_md5"])])
    with store.open() as c:
        got = {r["chat_id"]: r["messages"] for r in store.chats_in_index(c, ACCT)}
    assert got == {CHAT: 2}       # 全部立碑的会话不再出现


def test_chat_export_with_an_old_tombstone_is_not_misjudged_as_purged_meanwhile(con, chat_env):  # noqa: F811
    """修前：`messages_in_range` 把已立碑的行读进 keys，`_discard_if_purged_meanwhile` 随即判成
    「导出期间被 purge」并拒绝——该会话永远导不出。"""
    export_seed(con, 3)
    exclusions.add(con, [(f"{EXPORT_ACCT}|aaaa|message_0.db|1", EXPORT_ACCT, "aaaa")])
    con.commit()
    res = usecases.chat_export("wxid_testacct02", out_dir=str(chat_env), account=EXPORT_ACCT)
    html = next(f for f in res.files if f.endswith(".html"))
    text = open(html, encoding="utf-8").read()
    assert "第2条" in text and "第3条" in text and "第1条" not in text


# ---------------------------------------------------------------- 2. 媒体引用按会话两种形态取

def test_media_refs_by_chat_includes_degraded_chat_id_rows():
    degraded = messages.degraded_chat_id(_md5(CHAT))
    real, deg = _row(1, chat_id=CHAT), _row(2, chat_id=degraded)
    _seed([real, deg])
    with store.open() as c:
        # 自愈会把退化行改回真名：直接改回退化形态，模拟「两种形态并存」
        c.execute("UPDATE messages SET chat_id=? WHERE msg_key=?", (degraded, deg["msg_key"]))
        store.upsert_media_refs(c, [(real["msg_key"], "video", "fk1", None),
                                    (deg["msg_key"], "video", "fk2", None)])
    with store.open() as c:
        assert store.count_media_refs(c, ACCT, chat_ids=[CHAT], kind="video") == 2
        by_real = store.media_refs_by_chat(c, ACCT, [CHAT], kind="video")
        by_deg = store.media_refs_by_chat(c, ACCT, [degraded], kind="video")
    assert list(by_real) == [CHAT]
    assert [fk for _, _, fk in by_real[CHAT]] == ["fk1", "fk2"]
    assert list(by_deg) == [degraded]
    assert [fk for _, _, fk in by_deg[degraded]] == ["fk1", "fk2"]


# ---------------------------------------------------------------- 3. 库损坏归到「库侧失败」

class _Boom:
    """在 SQL 含 `needle` 时抛给定异常，其余照常转发。"""

    def __init__(self, conn, needle, exc):
        self._con, self._needle, self._exc = conn, needle, exc

    def execute(self, sql, *a):
        if self._needle in sql:
            raise self._exc
        return self._con.execute(sql, *a)

    def __getattr__(self, name):          # 其余（如兜底注册的折叠函数）照转给真连接
        return getattr(self._con, name)


def _patch_open(monkeypatch, needle, exc):
    orig = store.open

    @contextlib.contextmanager
    def fake(*a, **k):
        with orig(*a, **k) as c:
            yield _Boom(c, needle, exc)
    monkeypatch.setattr(store, "open", fake)


_CORRUPT = sqlite3.DatabaseError("database disk image is malformed")


@pytest.mark.parametrize("needle,query", [
    ("MATCH", "爬山聚会"),                       # FTS 主查询
    ("LIKE ?", "爬山"),                          # LIKE 兜底
    ("fts_bulk_pending", "没有这个词"),           # 批量建索引探针
    ("messages_fts_docsize", "没有这个词"),       # 失同步探针
])
def test_corrupt_index_becomes_index_unavailable(monkeypatch, needle, query):
    _seed([_row(1, "爬山聚会甲")])
    _patch_open(monkeypatch, needle, _CORRUPT)
    with pytest.raises(errors.IndexUnavailable):
        search.search(query, account=ACCT)


def test_structural_probe_failure_degrades_instead_of_raising(monkeypatch):
    _seed([_row(1, "爬山聚会甲")])
    _patch_open(monkeypatch, "fts_bulk_pending",
                sqlite3.OperationalError("no such table: fts_bulk_pending"))
    res = search.search("没有这个词", account=ACCT)
    assert res["hits"] == [] and res["mode"] == "like"
    assert [n["capability"] for n in res["degraded"]] == ["search_fts"]


# ---------------------------------------------------------------- 4. 语义路的开库失败也降级

@pytest.mark.parametrize("exc", [errors.SchemaMigrationError("库版本太新"),
                                 errors.IndexUnavailable("库打不开")])
def test_hybrid_survives_vector_connect_failures(monkeypatch, exc):
    _seed([_row(1, "爬山聚会甲")])

    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(vector, "semantic_search", boom)
    res = retrieval.search_messages("爬山聚会", account=ACCT, mode="hybrid")
    assert [_lid(h["msg_key"]) for h in res["hits"]] == [1]
    assert any(d["capability"] == "semantic" for d in res["degraded"])


# ---------------------------------------------------------------- 5. 证据片段取命中处

def test_snippet_comes_from_the_fts_hit_not_the_head():
    filler = "无关内容" * 80                      # 320 字：命中在 200 字之外
    _seed([_row(1, filler + "周末爬山聚会在西山" + filler)])
    res = retrieval.search_messages("爬山聚会", account=ACCT, mode="keyword")
    assert "爬山聚会" in res["hits"][0]["snippet"]


def test_snippet_from_fts_hit_is_still_masked():
    """命中标记 `【】` 会把号码切成几段：遮盖不能因此失效。"""
    filler = "无关内容" * 80
    _seed([_row(1, filler + "电话" + PHONE + "找wxid_abc123def456" + filler)])
    for q in ("1380000", "abc123def456"):
        snip = retrieval.search_messages(q, account=ACCT, mode="keyword")["hits"][0]["snippet"]
        plain = snip.replace("【", "").replace("】", "")
        assert PHONE not in plain and "wxid_abc123def456" not in plain


def test_snippet_window_does_not_cut_an_id_at_its_left_edge():
    """命中前 40 字落在一个长微信号中间：窗口左边界要外扩到它开头，否则半截逃过遮盖。"""
    filler = "无关内容" * 80
    _seed([_row(1, filler + "找wxid_" + "a" * 45 + "说周末爬山聚会" + filler)])
    snip = retrieval.search_messages("爬山聚会", account=ACCT, mode="keyword")["hits"][0]["snippet"]
    assert "aaaa" not in snip and retrieval.MASK in snip and "爬山聚会" in snip


def test_snippet_falls_back_to_content_head_without_snip():
    _seed([_row(1, "爬山甲" + "x" * 300)])
    snip = retrieval.search_messages("爬山", account=ACCT, mode="keyword")["hits"][0]["snippet"]
    assert snip.startswith("爬山甲")       # LIKE 路没有 snip：回退正文开头


# ---------------------------------------------------------------- 6. 整秒翻页不多吐更早的秒

class _Reader:
    def __init__(self, ts):
        self._msgs = [SimpleNamespace(ts=t, local_id=i) for i, t in enumerate(ts)]

    def recent(self, chat_id, limit=50, before_ts=None):
        got = [m for m in self._msgs if before_ts is None or m.ts < before_ts]
        return got[-limit:]


def _page(ts, lim, before_ts=None):
    ctx = SimpleNamespace(reader=_Reader(ts))
    msgs = ctx.reader.recent("c", limit=lim + 1, before_ts=before_ts)
    earlier, page = uc_chat._whole_second_page(ctx, "c", before_ts, msgs, lim)
    return earlier, [m.ts for m in page]


def test_whole_second_page_does_not_return_earlier_seconds_after_exhausting():
    assert _page([5, 10, 10], 1) == (True, [10, 10])
    assert _page([5, 10, 10], 1, before_ts=10) == (False, [5])


def test_whole_second_page_exhausted_inside_the_boundary_second():
    assert _page([10, 10, 10], 1) == (False, [10, 10, 10])


def test_context_keeps_same_second_neighbours_in_other_shards(monkeypatch):
    from helpers import mk_row
    rows = [mk_row(ACCT, CHAT, 1, str(i), shard=f"message_{i}.db", ts=T0)
            for i in range(3)]
    _seed(rows[::-1])
    result = retrieval.get_context(rows[1]["msg_key"], account=ACCT)
    assert [m["content"] for m in result["messages"]] == ["0", "1", "2"]

    # 分钟目标触顶（ADR-0005）：只给前 1 个目标、不给 after 邻居，`next_anchor` 是下一个目标的完整排序键；
    # 同秒同 local_id 的跨分片目标按完整 msg_key 排序，沿 resume 逐个续取，不重不漏。
    monkeypatch.setattr(retrieval, "AT_MAX_ANCHORS", 1)
    at = time.strftime("%Y-%m-%d %H:%M", time.localtime(T0))
    seen, resume = [], None
    for _ in range(4):
        result = retrieval.get_context_at(CHAT, at, account=ACCT, after=1, resume=resume)
        seen += [m["content"] for m in result["messages"] if m.get("target")]
        assert all(m.get("target") for m in result["messages"][:1])
        if "next_anchor" not in result:
            break
        assert [m["content"] for m in result["messages"]] == seen[-1:]       # 触顶页没有 after 邻居
        resume = tuple(result["next_anchor"])
    assert seen == ["0", "1", "2"]
    assert [m["content"] for m in result["messages"]] == ["2"]


@pytest.mark.parametrize("query", ["山", "爬山", "爬山聚会"])
def test_keyword_snippet_uses_match_even_without_fts_highlight(query):
    _seed([_row(1, "无关内容" * 80 + "周末爬山聚会")])
    hit = retrieval.search_messages(query, account=ACCT, mode="keyword")["hits"][0]
    assert query in hit["snippet"]


# ---------------------------------------------------------------- 夏令时：按 at 定位

# America/New_York 2025-11-02 的 01:00–01:59 走了两遍；下面是两遍的 01:30:00
FIRST_0130, SECOND_0130 = 1762061400, 1762065000


@pytest.fixture()
def new_york():
    with pytest.MonkeyPatch.context() as m:
        m.setenv("TZ", "America/New_York")
        time.tzset()
        yield
    time.tzset()


def _at(at: str, **kw):
    return retrieval.get_context_at(CHAT, at, account=ACCT, **kw)


def _targets(res) -> list[str]:
    return [m["content"] for m in res["messages"] if m.get("target")]


def test_at_covers_both_passes_of_the_repeated_hour(new_york):
    _seed([_row(1, "第一遍", ts=FIRST_0130 + 5), _row(2, "中间", ts=FIRST_0130 + 900),
           _row(3, "第二遍", ts=SECOND_0130 + 5)])
    res = _at("2025-11-02 01:30")
    assert _targets(res) == ["第一遍", "第二遍"]
    assert [m["content"] for m in res["messages"]] == ["第一遍", "第二遍"]     # 中间的没有列
    assert "夏令时" in res["hint"] and "两次" in res["hint"]


def test_at_finds_a_message_only_in_the_second_pass(new_york):
    _seed([_row(1, "第二遍", ts=SECOND_0130 + 5)])
    res = _at("2025-11-02 01:30")
    assert _targets(res) == ["第二遍"] and "hint" not in res


def test_at_on_an_ordinary_day_has_one_window_and_no_hint(new_york):
    start = int(time.mktime(time.strptime("2025-11-03 01:30", "%Y-%m-%d %H:%M")))
    _seed([_row(1, "当分钟", ts=start + 5), _row(2, "一小时后", ts=start + 3605)])
    res = _at("2025-11-03 01:30")
    assert _targets(res) == ["当分钟"] and "hint" not in res


def test_at_resume_may_point_into_either_pass(new_york, monkeypatch):
    rows = [_row(1, "第一遍", ts=FIRST_0130 + 5), _row(2, "第二遍", ts=SECOND_0130 + 5)]
    _seed(rows)
    monkeypatch.setattr(retrieval, "AT_MAX_ANCHORS", 1)
    head = _at("2025-11-02 01:30")
    assert _targets(head) == ["第一遍"] and "两次" in head["hint"]
    rest = _at("2025-11-02 01:30", resume=tuple(head["next_anchor"]))
    assert _targets(rest) == ["第二遍"] and "两次" in rest["hint"]
    for outside in (FIRST_0130 + 900, SECOND_0130 + 60):
        with pytest.raises(errors.SearchInputError, match="cursor 不属于这个 at"):
            _at("2025-11-02 01:30", resume=(outside, 1, rows[0]["msg_key"]))


@pytest.mark.parametrize("zone", ["Asia/Kathmandu", "Asia/Dubai", "UTC", "Asia/Shanghai"])
def test_at_works_in_zones_that_never_had_daylight_saving(zone):
    """时区资料里从没有过夏令时的地方，`mktime` 对「按夏令时算」直接抛错：不能因此答成格式不对。"""
    with pytest.MonkeyPatch.context() as m:
        m.setenv("TZ", zone)
        time.tzset()
        try:
            start = int(time.mktime(time.strptime("2025-11-03 01:30", "%Y-%m-%d %H:%M")))
            assert retrieval.parse_at("2025-11-03 01:30") == [start]
        finally:
            m.undo()
            time.tzset()


def test_at_in_the_skipped_spring_hour_reads_the_shifted_minute(new_york):
    """2026-03-08 的 02:30 钟面不存在：按 `mktime` 归一化后的时刻（03:30）找，不报格式错。"""
    shifted = int(time.mktime(time.strptime("2026-03-08 03:30", "%Y-%m-%d %H:%M")))
    _seed([_row(1, "三点半", ts=shifted + 5)])
    res = _at("2026-03-08 02:30")
    assert _targets(res) == ["三点半"] and "hint" not in res
