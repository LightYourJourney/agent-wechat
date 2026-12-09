"""`purge --parts` 连带清掉辅助文本派生的向量。

引用原文与合并转发的子消息正文（`msg_aux_text`）进了向量：长转发的分段向量（`vec_chunks`）整段由它
嵌出，主向量文档也含引用原文 / 转发开头。删 parts 时分段向量一并删，受影响的消息投进重嵌队列（主向量
下次构建按删后的文本重算），别的消息不动。

与 test_forward_chunks.py 同一套夹具（真实 sqlite-vec + 假 embedder，全在 tmp）。
"""
from __future__ import annotations

import pytest

from agent_wechat import appmsg, purge, store, vector

from helpers import mk_row
from test_cli import _isolate
from test_forward_chunks import _forward_env, n_chunks
from test_semantic_search_ann import ACCT, CHAT_B


@pytest.fixture()
def venv(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    con = vector.connect()
    yield con
    con.close()


def _queue(con) -> dict[str, str]:
    return dict(con.execute("SELECT msg_key, reason FROM pending_reembed").fetchall())


def test_purge_parts_drops_chunk_vectors_and_queues_affected_messages(venv):
    emb, fwd_key = _forward_env(venv, {})
    # 一条带引用原文的消息（只有主向量、没有分段）
    quote = mk_row(ACCT, CHAT_B, 3, "[appmsg: 好的]", ts=1_700_000_100)
    store.upsert_batch(venv, [quote])
    venv.execute(f"INSERT INTO {store.AUX_TABLE}(msg_key, kind, text) VALUES (?, ?, ?)",
                 (quote["msg_key"], appmsg.AUX_QUOTE, "被引用的那句话"))
    venv.commit()
    vector.build_index(embedder=emb)
    assert n_chunks(venv) == 2
    venv.execute("DELETE FROM pending_reembed")
    venv.commit()
    n_main = venv.execute("SELECT count(*) FROM vec_messages").fetchone()[0]
    token = venv.execute("SELECT token FROM vector_state WHERE account=?", (ACCT,)).fetchone()[0]

    rep = purge.execute(purge.plan(frozenset({"parts"})))
    assert not rep.failed, rep.failed

    con = vector.connect()
    try:
        assert n_chunks(con) == 0, "分段向量整段由转发子消息嵌出，随 parts 一起删"
        assert con.execute(f"SELECT count(*) FROM {store.AUX_TABLE}").fetchone()[0] == 0
        assert _queue(con) == {fwd_key: store.REASON_AUX, quote["msg_key"]: store.REASON_AUX}, \
            "有辅助文本的消息进重嵌队列；普通消息不进"
        assert con.execute("SELECT count(*) FROM vec_messages").fetchone()[0] == n_main, \
            "主向量留到重嵌时按删后的文本重算"
        state = con.execute("SELECT token, vectors FROM vector_state WHERE account=?",
                            (ACCT,)).fetchone()
        assert state[0] != token and state[1] == n_main, "ANN 失效、向量数扣掉分段"
        assert con.execute("SELECT count(*) FROM vector_changes WHERE account=?",
                           (ACCT,)).fetchone()[0] == 0, "变更日志整段作废（同 delete_chat）"
    finally:
        con.close()

    # 下一次构建消费队列：主向量按不含引用 / 转发的文本重嵌，分段不再长回来
    emb.calls.clear()
    vector.build_index(embedder=emb)
    con = vector.connect()
    try:
        assert _queue(con) == {} and n_chunks(con) == 0
        texts = [t for batch in emb.calls for t in batch]
        assert texts and not any("子消息" in t or "被引用的那句话" in t for t in texts), texts
    finally:
        con.close()
