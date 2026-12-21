"""Phase 05-B：有向量索引时语义一路的「窗口外还有」不再让 `truncated` 恒真（Phase 03 遗留）。

语义检索是按相似度排名的近邻，窗口外永远还有更远的——「没取全」对它没有意义：Agent 看到
`truncated: true` 会去缩范围 / 翻页，而 `search_messages` 本来就不分页。精确匹配的两路（关键词、OCR/ASR 派生文本）
漏了命中才算没取全。`window_exhausted`（某路窗口取满）与 `candidates_capped` 照旧如实给出，诚实性不变。
全部合成数据，假嵌入器（所有文档与查询同一向量，语义一路把每条消息都当距离 0 的近邻）。
"""
from __future__ import annotations

import pytest

from agent_wechat import retrieval, store, vector
from helpers import T0, mk_row
from test_retrieval_window import ACCT, CHAT, WORD, _rows, _seed, _SameVector


@pytest.fixture()
def vectors(monkeypatch):
    emb = _SameVector()
    monkeypatch.setattr(vector, "default_embedder", lambda: emb)

    def build():
        vector.build_index(accounts=[ACCT], embedder=emb)
    return build


def _plain(n, start=1000):
    """不含检索词的消息：只有语义一路（假嵌入器下全是近邻）能找到它们。"""
    return [mk_row(ACCT, CHAT, start + i, f"无关闲聊{i}", ts=T0 + start + i) for i in range(n)]


def test_hybrid_semantic_tail_alone_is_not_truncated(vectors):
    """关键词只命中 5 条（全在结果里），语义一路窗口取满：不是「没取全」。"""
    _seed(_rows(5) + _plain(120))
    vectors()
    res = retrieval.search_messages(WORD, account=ACCT, mode="hybrid", limit=20)
    assert res["total"] == 20
    assert res["truncated"] is False
    assert res["window_exhausted"] is True              # 事实照旧如实给出
    assert "hint" not in res or "search_history" not in res["hint"]   # 不教它去穷举关键词


def test_semantic_only_top_k_is_not_truncated(vectors):
    _seed(_rows(101))
    vectors()
    for limit in (20, 100):
        res = retrieval.search_messages(WORD, account=ACCT, mode="semantic", limit=limit)
        assert res["total"] == limit and res["truncated"] is False
        assert res["window_exhausted"] is (limit == 100 or limit * 4 < 101)


def test_keyword_hits_left_out_are_still_truncated_in_hybrid(vectors):
    _seed(_rows(30) + _plain(50))
    vectors()
    res = retrieval.search_messages(WORD, account=ACCT, mode="hybrid", limit=20)
    # 30 条关键词命中，只给 20 条（融合后可能混入语义的，但关键词命中确有没给出的）
    shown = {h["msg_key"] for h in res["hits"]}
    with store.open() as con:
        kw = {r[0] for r in con.execute("SELECT msg_key FROM messages WHERE content LIKE ?",
                                        (f"{WORD}%",))}
    assert not kw <= shown
    assert res["truncated"] is True


def test_keyword_window_edge_still_truncates_in_hybrid(vectors):
    _seed(_rows(101))
    vectors()
    res = retrieval.search_messages(WORD, account=ACCT, mode="hybrid", limit=100)
    assert res["truncated"] is True and res["window_exhausted"] is True


def test_total_char_budget_cut_is_still_truncated_with_vectors(vectors, monkeypatch):
    monkeypatch.setattr(retrieval, "TOTAL_CHARS", 120)
    _seed(_plain(30))
    vectors()
    res = retrieval.search_messages(WORD, account=ACCT, mode="semantic", limit=30)
    assert res["total"] < 30 and res["truncated"] is True
