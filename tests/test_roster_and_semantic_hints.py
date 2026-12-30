"""第十轮审查（P1a）：名册刷新撞漂移不盖时间戳、语义检索限定会话无向量时给 hint、
向量上文/后继回查不设条数上限、get_message_parts 分清「回填之后才到」、chat export 的
truncated 不再假阳性、会话导出的媒体状态分批查全、回看行数可由环境变量配置。

合成索引库 + 假 embedder；不读微信、不下载模型、不碰真实数据目录（conftest 的隔离闸）。
"""
from __future__ import annotations

import argparse
import hashlib
import pathlib
from types import SimpleNamespace

import pytest

from agent_wechat import (chat_text, cli, errors, mcp_server, messages, private, search, store,
                          usecases, vector)
from agent_wechat.usecases import _core

from test_chat_export import con  # noqa: F401  （夹具）
from test_mcp_server import LINK_XML, _backfill
from test_vector import FakeEmbedder

T0 = 1700000000
ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_friend01"
OTHER = "wxid_friend02"


def _md5(chat: str) -> str:
    return hashlib.md5(chat.encode()).hexdigest()


def _row(lid: int, content: str, *, msg_type: int = messages.TYPE_TEXT, chat_id: str = CHAT,
         acct: str = ACCT):
    return messages.make_row(
        account=acct, chat_md5=_md5(chat_id), chat_id=chat_id, shard="message_0.db",
        local_id=lid, ts=T0 + lid, msg_type=msg_type, sender_id=None, sender_name=None,
        is_self=0, content=content, media_hint=None)


# ---------------------------------------------------------------- 1. 名册刷新撞漂移

class _DriftingReader:
    """`roster()` 期间记下一条 roster 漂移（与真 reader 的 `_check` → `_record_drift` 同形）。"""

    def __init__(self, drift: bool):
        self._drift: list = []
        self._source_notes: list = []
        self._will_drift = drift
        self.calls = 0

    def roster(self):
        self.calls += 1
        if self._will_drift:
            self._drift.append(errors.SchemaDrift("roster", "contact/contact.db", "name2id"))
        return [(CHAT, CHAT, "张三")]


def test_roster_refresh_with_drift_writes_names_but_keeps_it_stale():
    """修前：漂移下的不完整名册连同新时间戳一起写进去，此后 900 秒内每次查询都走早退分支，
    降级说明不再出现。修后：名册照写（有总比没有好），但不盖时间戳——下次查询重刷、再报一次。"""
    with store.open():
        pass
    rdr = _DriftingReader(drift=True)
    ctx = SimpleNamespace(account=ACCT, reader=rdr)
    _core._refresh_roster(ctx)
    with store.open() as c:
        assert [r[0] for r in c.execute("SELECT display_name FROM display_names "
                                        "WHERE account=?", (ACCT,))] == ["张三"], "名册本身照写"
        assert store.roster_is_stale(c, ACCT, _core.ROSTER_TTL), "漂移时不该盖 refreshed_at"
    _core._refresh_roster(ctx)
    assert rdr.calls == 2, "下一次查询必须重新刷新（才会再次给出降级说明）"


def test_roster_refresh_without_drift_still_stamps():
    with store.open():
        pass
    rdr = _DriftingReader(drift=False)
    ctx = SimpleNamespace(account=ACCT, reader=rdr)
    _core._refresh_roster(ctx)
    _core._refresh_roster(ctx)
    assert rdr.calls == 1, "无漂移时 TTL 照常生效"
    with store.open() as c:
        assert not store.roster_is_stale(c, ACCT, _core.ROSTER_TTL)


def test_roster_refresh_counts_a_drift_recorded_before_this_call():
    """同一 reader 上之前已记过的 roster 漂移，`_check` 重抛时 `_record_drift` 不再追加——
    判据若只看「条数涨没涨」，第二次刷新会把时间戳盖上。"""
    with store.open():
        pass
    rdr = _DriftingReader(drift=False)
    rdr._drift.append(errors.SchemaDrift("roster", "contact/contact.db", "name2id"))
    _core._refresh_roster(SimpleNamespace(account=ACCT, reader=rdr))
    with store.open() as c:
        assert store.roster_is_stale(c, ACCT, _core.ROSTER_TTL)


# ---------------------------------------------------------------- 2. 语义检索：会话没有向量

@pytest.fixture()
def vcon():
    c = vector.connect()
    yield c
    c.close()


def test_semantic_search_on_a_chat_without_vectors_says_so(vcon):
    store.upsert_batch(vcon, [_row(1, "周末去爬山"), _row(2, "好的一起去")])
    vcon.commit()
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    res = vector.semantic_search("爬山", chat_id=OTHER, account=ACCT, embedder=FakeEmbedder())
    assert res["total"] == 0 and res["hits"] == []
    assert "hint" in res and "向量" in res["hint"], "0 命中必须与「确实没有命中」分得开"
    hit = vector.semantic_search("爬山", chat_id=CHAT, account=ACCT, embedder=FakeEmbedder())
    assert hit["total"] > 0 and "hint" not in hit


def test_cli_semantic_prints_the_hint(monkeypatch, capsys, tmp_path):
    from test_vector import FakeEmbedder, vec
    root = tmp_path / "wx"
    (root / ACCT / "db_storage").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "home")
    with store.open() as c:
        store.upsert_batch(c, [_row(1, "周末去爬山")])
        c.commit()
    vcon = vector.connect()
    try:
        vector.build_index(accounts=[ACCT], embedder=FakeEmbedder(default=vec(1.0)))
    finally:
        vcon.close()
    query_embedder = FakeEmbedder(default=vec(0.0, 1.0))
    monkeypatch.setattr(vector, "default_embedder", lambda: query_embedder)
    args = argparse.Namespace(query="q", contact=None, n=10, account=ACCT, max_distance=None)
    assert cli.cmd_semantic(args) == 0
    assert "没有足够相近" in capsys.readouterr().err


# ---------------------------------------------------------------- 3. 上文 / 后继回查无上限

def _seed_gap(c, gap: int):
    """一条文本、`gap` 条图片（不可嵌入）、再一条文本。"""
    rows = [_row(1, "最早的文本")]
    rows += [_row(i, "[图片]", msg_type=messages.TYPE_IMAGE) for i in range(2, gap + 2)]
    rows.append(_row(gap + 2, "最晚的文本"))
    store.upsert_batch(c, rows)
    c.commit()
    return gap + 2


def test_prev_text_and_successor_reach_past_500_unembeddable_rows(vcon):
    last = _seed_gap(vcon, 600)
    late = dict(account=ACCT, chat_id=CHAT, ts=T0 + last, local_id=last)
    early = dict(account=ACCT, chat_id=CHAT, ts=T0 + 1, local_id=1)
    assert vector._prev_text(vcon, late) == "最早的文本"
    assert vector._next_embed_key(vcon, early) == _row(last, "最晚的文本")["msg_key"]


def test_prev_and_next_queries_use_the_chat_ts_index(vcon):
    _seed_gap(vcon, 3)
    stmts: list[str] = []
    vcon.set_trace_callback(stmts.append)
    vector._prev_text(vcon, dict(account=ACCT, chat_id=CHAT, ts=T0 + 5, local_id=5))
    vector._next_embed_key(vcon, dict(account=ACCT, chat_id=CHAT, ts=T0 + 1, local_id=1))
    vcon.set_trace_callback(None)
    sels = [s for s in stmts if s.lstrip().upper().startswith("SELECT")]
    assert len(sels) == 4        # 真名与退化 `md5:` 两种 id 各查一次（`vector._chat_ids`）
    for s in sels:
        plan = " ".join(r[3] for r in vcon.execute("EXPLAIN QUERY PLAN " + s))
        assert "idx_msg_chat_ts" in plan, plan


def test_dirty_prev_scan_constant_is_gone():
    assert not hasattr(vector, "DIRTY_PREV_SCAN")


# ---------------------------------------------------------------- 4. get_message_parts 三种空答案

def _parts_env(monkeypatch):
    cm = messages.chat_md5("wxid_friend")

    def key(i):
        return messages.row_key(ACCT, cm, "message_0.db", i, T0 + i)

    _backfill([(None, key(1), LINK_XML)], monkeypatch, account=ACCT)
    with store.open() as c:
        store.upsert_batch(c, [
            messages.make_row(account=ACCT, chat_md5=cm, chat_id="wxid_friend",
                              shard="message_0.db", local_id=i, ts=T0 + i, msg_type=t,
                              sender_id=None, sender_name=None, is_self=0, content=body,
                              media_hint=None)
            for i, t, body in ((2, messages.TYPE_APPMSG, "[appmsg: 晚到的链接]"),
                               (3, messages.TYPE_TEXT, "普通文本"))])
        c.commit()
    return key


def test_message_parts_flags_appmsg_missing_from_msg_parts(monkeypatch):
    key = _parts_env(monkeypatch)
    res = usecases.message_parts("张三", keys=[key(1), key(2), key(3)], account=ACCT)
    assert [p.msg_key for p in res.parts] == [key(1)]
    assert res.unanswered == (key(2), key(3))
    assert res.not_backfilled == (key(2),), "是 appmsg 却不在 msg_parts 里的只有第 2 条"


def test_mcp_parts_gives_degraded_and_hint_for_late_appmsg(monkeypatch):
    key = _parts_env(monkeypatch)
    late = mcp_server.get_message_parts(contact="张三", keys=key(2), account=ACCT)
    assert late["parts"] == [] and late["unanswered"] == [key(2)]
    assert [d["capability"] for d in late["degraded"]] == ["msg_parts"]
    assert "appmsg rebuild" in late["hint"]
    text = mcp_server.get_message_parts(contact="张三", keys=key(3), account=ACCT)
    assert text["degraded"] == [] and "hint" not in text, "不是 appmsg 的不该提示重跑回填"


def test_mcp_parts_late_appmsg_signal_ignores_tombstoned(monkeypatch):
    """已立碑的消息不答，也不得借「回填之后才到」的提示泄露它是 appmsg。"""
    from agent_wechat import exclusions
    key = _parts_env(monkeypatch)
    with store.open() as c:
        exclusions.add(c, [(key(2), ACCT, messages.chat_md5("wxid_friend"))])
    res = mcp_server.get_message_parts(contact="张三", keys=key(2), account=ACCT)
    assert res["degraded"] == [] and "hint" not in res


# ---------------------------------------------------------------- 5. chat export 的 truncated

def _seed_range(c, n: int):
    c.executemany(
        "INSERT INTO messages (msg_key, account, chat_md5, chat_id, shard, local_id,"
        " ts, msg_type, is_self, content, exported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [(f"acct|aaa|message_0.db|{i}", "acct", "aaa", "wxid_testacct02", "message_0.db",
          i, 1000 + i, 1, 0, f"m{i}", 0) for i in range(1, n + 1)])
    c.commit()


def test_messages_in_range_exactly_limit_is_not_truncated(con):  # noqa: F811
    _seed_range(con, 3)
    rows, truncated = search.messages_in_range("wxid_testacct02", account="acct", limit=3)
    assert [r["content"] for r in rows] == ["m1", "m2", "m3"]
    assert truncated is False, "范围内恰好 limit 条：一条都没丢，不是截断"


def test_messages_in_range_one_more_than_limit_is_truncated(con):  # noqa: F811
    _seed_range(con, 4)
    rows, truncated = search.messages_in_range("wxid_testacct02", account="acct", limit=3)
    assert [r["content"] for r in rows] == ["m2", "m3", "m4"], "仍是最近的 limit 条、时间正序"
    assert truncated is True


def test_messages_in_range_unlimited_is_not_truncated(con):  # noqa: F811
    _seed_range(con, 4)
    rows, truncated = search.messages_in_range("wxid_testacct02", account="acct", limit=-1)
    assert len(rows) == 4 and truncated is False


# ---------------------------------------------------------------- 6. 会话导出的媒体状态查全

def test_chat_export_answers_media_state_for_more_than_500_messages(con, monkeypatch, tmp_path):  # noqa: F811
    n = 1201
    cm = _md5("wxid_testacct02")       # message_media 按真 md5 筛，不能用占位 md5
    con.executemany(
        "INSERT INTO messages (msg_key, account, chat_md5, chat_id, shard, local_id,"
        " ts, msg_type, is_self, content, exported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [(messages.row_key(ACCT, cm, "message_0.db", i, 100 + i), ACCT, cm,
          "wxid_testacct02", "message_0.db", i, 100 + i, messages.TYPE_IMAGE, 0, "[图片]", 0)
         for i in range(1, n + 1)])
    con.commit()
    root = tmp_path / "wx"
    (root / ACCT / "db_storage").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    res = usecases.chat_export("wxid_testacct02", limit=n, out_dir=str(tmp_path / "media"),
                               account=ACCT)
    assert res.truncated is False
    assert not any(d.capability == "msg_media" for d in res.degraded)
    html = pathlib.Path(next(f for f in res.files if f.endswith(".html"))).read_text(
        encoding="utf-8")
    assert html.count(chat_text.GONE) == n, "每条图片消息都要有媒体块，不能只答最近 500 条"


# ---------------------------------------------------------------- 7. 回看行数可配置

def test_audit_rows_defaults_to_100(monkeypatch):
    monkeypatch.delenv(store.AUDIT_ROWS_ENV, raising=False)
    assert store.audit_rows() == 100


def test_audit_rows_reads_the_env_at_use_time(monkeypatch):
    monkeypatch.setenv(store.AUDIT_ROWS_ENV, " 250 ")
    assert store.audit_rows() == 250


@pytest.mark.parametrize("bad", ["0", "-5", "abc", "1.5", "", "10001"])
def test_audit_rows_rejects_invalid_values(monkeypatch, bad):
    monkeypatch.setenv(store.AUDIT_ROWS_ENV, bad)
    if bad == "":
        assert store.audit_rows() == 100, "空串等于没设"
        return
    with pytest.raises(errors.SyncInputError) as ei:
        store.audit_rows()
    assert store.AUDIT_ROWS_ENV in str(ei.value)
