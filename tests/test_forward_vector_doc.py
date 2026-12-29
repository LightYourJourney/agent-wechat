"""第十轮 code review：合并转发的子消息也进向量文档（此前只有引用原文进）。

- 文档文本：转发消息的正文后接子消息文字（`转发内容「a / b」`，≤ `FORWARD_DOC_MAX` 字）；
- 取行的两条 SQL 都带出 `forward_text`（与 `quote_text` 同一个 LEFT JOIN，按 kind 分列）；
- 辅助文本（引用原文或转发记录）真的变了就投递重嵌，原因 `aux`，不级联后继；
- vector scope v3：升级时把存量转发消息投进重嵌队列一次（它们的向量是按旧文档嵌的）。
"""
from __future__ import annotations

import pytest

from agent_wechat import appmsg, export, migrations, store, vector

from test_reader_export_pipeline import ACCT, T0
from test_forward_parse import forward_xml, item
from test_quote_aux_index import _rows as _quote_rows
from test_sync_audit import _base, _key

FWD = forward_xml([item(1, "周五下午团建"), item(2), item(5, title="一篇攻略")])
FWD_ID = 7


@pytest.fixture()
def env(tmp_path, monkeypatch):
    rows = _quote_rows()[:2] + [(FWD_ID, 49, 1, T0 + FWD_ID, FWD, 0)]
    wx, home = _base(tmp_path, monkeypatch, rows)
    assert export.run_export(ACCT).rows == 3
    return wx, home


def _queue() -> dict[str, str]:
    with store.open() as con:
        return dict(con.execute("SELECT msg_key, reason FROM pending_reembed").fetchall())


def test_both_row_queries_carry_the_forward_text(env):
    with store.open() as con:
        row = con.execute(vector._DIRTY_ROW_SQL, (_key(FWD_ID),)).fetchone()
        page = {r["msg_key"]: r for r in con.execute(vector._SELECT_PAGE, (ACCT, 0, 100))}
    assert row["forward_text"] == "周五下午团建\n一篇攻略" and row["quote_text"] is None
    assert page[_key(FWD_ID)]["forward_text"] == "周五下午团建\n一篇攻略"
    assert page[_key(2)]["quote_text"] == "明天下午三点开会" and page[_key(2)]["forward_text"] is None


def test_doc_text_appends_the_forwarded_children_and_caps_them(env):
    with store.open() as con:
        row = con.execute(vector._DIRTY_ROW_SQL, (_key(FWD_ID),)).fetchone()
    text = vector.doc_text(row, None)
    assert text.endswith("转发内容「周五下午团建 / 一篇攻略」")
    long = dict(row) | {"forward_text": "长" * 1000}
    clipped = vector.doc_text(long, None)
    assert "长" * vector.FORWARD_DOC_MAX + "…」" in clipped
    assert "长" * (vector.FORWARD_DOC_MAX + 1) not in clipped
    assert "转发内容" not in vector.doc_text(dict(row) | {"forward_text": None}, None)


def test_changed_forward_text_is_queued_with_reason_aux(env):
    with store.open() as con:
        con.execute("DELETE FROM pending_reembed")
        con.commit()
    _, part = appmsg.to_part(_key(FWD_ID), forward_xml([item(1, "改成周六团建")]))
    with store.open() as con:
        store.upsert_msg_parts(con, [part.row()], aux={_key(FWD_ID): part.aux})
        con.commit()
    assert _queue() == {_key(FWD_ID): "aux"}
    assert "aux" in vector._NO_CASCADE_REASONS


def test_vector_scope_v3_queues_existing_forwards_once(env):
    con = vector.connect()
    try:
        con.execute("DELETE FROM pending_reembed")
        con.execute("UPDATE schema_version SET version=2 WHERE scope='vector'")
        con.commit()
    finally:
        con.close()
    con = vector.connect()
    try:
        assert migrations.stored_version(con, migrations.SCOPE_VECTOR) == vector.VECTOR_SCOPE_VERSION
    finally:
        con.close()
    assert _queue() == {_key(FWD_ID): "aux"}, "只投转发；引用在第十轮升级时已经投过"
    with store.open() as c:
        c.execute("DELETE FROM pending_reembed")
        c.commit()
    vector.connect().close()
    assert _queue() == {}, "已是最新版：不再重投"
