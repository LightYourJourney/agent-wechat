"""Phase 03-A：统一检索的候选窗口与截断语义（合成数据，不读微信、不下载模型）。

复现：101 条消息含同一关键词时，`limit=99` 报 total 99 / candidates 100 / truncated true，而
`limit=100` 报 total 100 / candidates 100 / **truncated false**（窗口 = min(limit×4, 100) = 100，
取满了却不知道窗口外还有第 101 条），与此同时 `chat_hits` 合计 101。

契约（`retrieval.search_messages` docstring）：
- `total` 实际返回条数；`candidates` 窗口内去重后已知命中数（窗口取满时只是下界，不是全库命中数）；
- `truncated` = 命中没给全（limit / 总字符预算 / 窗口外还有）；片段被截短另有 `snippet_clipped`，不置 `truncated`；
- `window_exhausted` 只在某一路窗口取满且窗口外确有命中时出现。
"""
from __future__ import annotations

import hashlib
import json

import pytest

from agent_wechat import retrieval, search, store, usecases, vector
from agent_wechat.scope import ReadScope
from helpers import T0, mk_row
from test_mcp_round8 import ACCT, _account_env, _call

CHAT = "wxid_friend01"
OTHER = "wxid_otherchat"
WORD = "ZEBRA"
SIZES = [0, 1, 19, 20, 21, 99, 100, 101, 500, 5000]
LIMITS = [1, 20, 21, 99, 100]


def _seed(rows):
    with store.open() as con:
        store.upsert_batch(con, rows)
        con.commit()


def _rows(n, *, chat=CHAT, acct=ACCT, word=WORD, ts0=T0, same_second=False, start=0):
    return [mk_row(acct, chat, start + i + 1, f"{word} 第{start + i}条",
                   ts=ts0 if same_second else ts0 + start + i) for i in range(n)]


def _window(limit):
    return min(limit * retrieval.CANDIDATE_FACTOR, retrieval.MAX_LIMIT)


def _expect_keyword(n_matches, limit):
    """N 条命中 + limit → 契约规定的各数。"""
    shown = min(n_matches, limit)
    window = _window(limit)
    return {"total": shown, "candidates": min(n_matches, window),
            "truncated": n_matches > shown, "window_exhausted": n_matches > window}


def _check(res, n_matches, limit):
    exp = _expect_keyword(n_matches, limit)
    got = {"total": res["total"], "candidates": res["candidates"], "truncated": res["truncated"],
           "window_exhausted": res.get("window_exhausted", False)}
    assert got == exp, f"N={n_matches} limit={limit}: {got} != {exp}"
    assert len(res["hits"]) == res["total"]
    assert len({h["msg_key"] for h in res["hits"]}) == res["total"], "同一 msg_key 只出现一次"
    if not res["truncated"]:
        assert res["total"] == n_matches, "没截断就必须给全"


# ---------------------------------------------------------------- 复现

def test_101_matches_limit_99_and_100_agree_that_results_are_truncated():
    _seed(_rows(101))
    r99 = retrieval.search_messages(WORD, account=ACCT, mode="keyword", limit=99)
    r100 = retrieval.search_messages(WORD, account=ACCT, mode="keyword", limit=100)
    assert (r99["total"], r99["truncated"]) == (99, True)
    assert (r100["total"], r100["truncated"]) == (100, True), "窗口取满、窗口外还有第 101 条"
    assert r100["window_exhausted"] is True
    assert r100["candidates"] == 100, "candidates 是窗口内已知数（下界），不是全库命中数"
    assert "search_history" in r100["hint"], "窗口取满要告诉调用方怎么穷举"


def test_101_matches_mcp_chat_hits_agree_with_truncated(monkeypatch):
    """同一次 MCP 调用里：`chat_hits` 数全库（101），`truncated` 不许在 limit=100 时说没截断。"""
    _account_env(monkeypatch)
    _seed(_rows(101))
    for limit in (99, 100):
        out = _call("search_messages", {"query": WORD, "account": ACCT, "mode": "keyword",
                                        "limit": limit})
        assert sum(out["chat_hits"].values()) == 101 and out["chats_complete"] is True
        assert out["total"] == limit and out["truncated"] is True


# ---------------------------------------------------------------- 条数矩阵（关键词）

@pytest.mark.parametrize("n", SIZES)
def test_keyword_matrix_unscoped(n):
    _seed(_rows(n))
    for limit in LIMITS:
        _check(retrieval.search_messages(WORD, account=ACCT, mode="keyword", limit=limit), n, limit)


@pytest.mark.parametrize("n", SIZES)
def test_keyword_matrix_scoped_to_one_contact_ignores_the_other_chat(n):
    _seed(_rows(n) + _rows(150, chat=OTHER, start=10_000))      # 另一个会话再多也不算
    for limit in (20, 99, 100):
        res = retrieval.search_messages(WORD, account=ACCT, chat_id=CHAT, mode="keyword",
                                        limit=limit)
        _check(res, n, limit)
        assert {h["chat_id"] for h in res["hits"]} <= {CHAT}


@pytest.mark.parametrize("n", [0, 1, 20, 21, 99, 100, 101, 500])
def test_keyword_matrix_time_window_counts_only_the_window(n):
    _seed(_rows(n + 40))                    # ts = T0 + 0 … T0 + n + 39
    after, before = T0 + 10, T0 + 10 + n    # [after, before) 内恰好 n 条
    for limit in (20, 99, 100):
        res = retrieval.search_messages(WORD, account=ACCT, mode="keyword", limit=limit,
                                        after_ts=after, before_ts=before)
        _check(res, n, limit)
        assert all(after <= h["ts"] < before for h in res["hits"])


# 1 个字符 / 2 个字符走短词索引；≥3 个字符走 FTS5 trigram
@pytest.mark.parametrize("word", ["Z", "ZE", "ZEBRA"])
@pytest.mark.parametrize("n", [0, 99, 100, 101])
def test_keyword_matrix_is_the_same_on_fts_short_index_and_like(word, n):
    _seed(_rows(n))
    for limit in (20, 99, 100):
        _check(retrieval.search_messages(word, account=ACCT, mode="keyword", limit=limit), n, limit)


@pytest.mark.parametrize("n", [0, 99, 100, 101, 500])
def test_keyword_matrix_with_the_fts_table_gone_degrades_but_still_counts_right(n):
    """降级（FTS 表结构不完整 → LIKE 兜底）：说一声降级，计数口径一字不变。"""
    _seed(_rows(n))
    with store.open() as con:
        con.execute("DROP TABLE messages_fts")
        con.commit()
    res = retrieval.search_messages(WORD, account=ACCT, mode="keyword", limit=100)
    if n:       # 空库时没有走到 FTS 就不会撞上结构缺失
        assert any(d["capability"] == "search_fts" for d in res["degraded"]), res["degraded"]
    _check(res, n, 100)
    _check(retrieval.search_messages(WORD, account=ACCT, mode="keyword", limit=99), n, 99)


# ---------------------------------------------------------------- 引用 / 转发文本（辅助文本一路）

def _aux_rows(n, kind="quote"):
    rows = [mk_row(ACCT, CHAT, i + 1, f"好的 {i}", ts=T0 + i, msg_type=49) for i in range(n)]
    return rows, [(r["msg_key"], kind, f"{WORD} 被引用的原文{i}") for i, r in enumerate(rows)]


@pytest.mark.parametrize("kind", ["quote", "forwarded"])
@pytest.mark.parametrize("n", [1, 99, 100, 101, 300])
def test_matches_only_in_quoted_or_forwarded_text_follow_the_same_contract(n, kind):
    rows, aux = _aux_rows(n, kind)
    _seed(rows)
    with store.open() as con:
        con.executemany(f"INSERT INTO {store.AUX_TABLE}(msg_key, kind, text) VALUES (?,?,?)", aux)
        con.commit()
    for limit in (20, 99, 100):
        res = retrieval.search_messages(WORD, account=ACCT, mode="keyword", limit=limit)
        _check(res, n, limit)
        assert {h["matched_in"] for h in res["hits"]} == {kind}


def test_body_and_aux_matches_of_the_same_message_count_once():
    rows, aux = _aux_rows(60)
    both = [mk_row(ACCT, CHAT, 1000 + i, f"{WORD} 正文{i}", ts=T0 + 1000 + i) for i in range(60)]
    _seed(rows + both)
    with store.open() as con:
        con.executemany(f"INSERT INTO {store.AUX_TABLE}(msg_key, kind, text) VALUES (?,?,?)",
                        aux + [(r["msg_key"], "quote", f"{WORD} 引用{i}") for i, r in enumerate(both)])
        con.commit()
    res = retrieval.search_messages(WORD, account=ACCT, mode="keyword", limit=100)
    _check(res, 120, 100)           # 120 条消息，不是 180 条匹配行


# ---------------------------------------------------------------- 同秒消息

@pytest.mark.parametrize("n", [21, 101, 500])
def test_same_second_messages_page_deterministically_and_prefix_consistent(n):
    _seed(_rows(n, same_second=True))
    full = retrieval.search_messages(WORD, account=ACCT, mode="keyword", limit=100)
    order = [h["msg_key"] for h in full["hits"]]
    assert len(order) == min(n, 100)
    for limit in (1, 5, 20, 21, 99):
        part = retrieval.search_messages(WORD, account=ACCT, mode="keyword", limit=limit)
        assert [h["msg_key"] for h in part["hits"]] == order[:min(n, limit)], (
            "同秒时 top-limit 必须是更大 limit 结果的前缀（排序有全序，不随 limit 变）")
    again = retrieval.search_messages(WORD, account=ACCT, mode="keyword", limit=100)
    assert [h["msg_key"] for h in again["hits"]] == order
    _check(full, n, 100)


# ---------------------------------------------------------------- 多账号

def test_two_accounts_are_counted_separately():
    other = "wxid_testacct02"
    _seed(_rows(101) + _rows(40, acct=other))
    mine = retrieval.search_messages(WORD, account=ACCT, mode="keyword", limit=100)
    theirs = retrieval.search_messages(WORD, account=other, mode="keyword", limit=100)
    _check(mine, 101, 100)
    _check(theirs, 40, 100)
    assert all(h["msg_key"].startswith(ACCT) for h in mine["hits"])
    assert all(h["msg_key"].startswith(other) for h in theirs["hits"])


# ---------------------------------------------------------------- 三路融合 / 去重 / 语义降级

class _SameVector:
    """所有文档与查询同一个向量：语义一路把每条消息都当最近邻（距离 0），顺序由 rowid 决定。"""

    def embed(self, texts):
        return [[1.0] + [0.0] * (vector.DIM - 1) for _ in texts]

    def embed_query(self, text):
        return [1.0] + [0.0] * (vector.DIM - 1)


def _build_vector(monkeypatch):
    emb = _SameVector()
    monkeypatch.setattr(vector, "default_embedder", lambda: emb)
    vector.build_index(accounts=[ACCT], embedder=emb)


def test_hybrid_dedupes_a_message_found_by_both_routes(monkeypatch):
    _seed(_rows(101))
    _build_vector(monkeypatch)
    for limit in (20, 99, 100):
        res = retrieval.search_messages(WORD, account=ACCT, mode="hybrid", limit=limit)
        keys = [h["msg_key"] for h in res["hits"]]
        assert len(set(keys)) == len(keys) == res["total"] == limit
        assert limit <= res["candidates"] <= 101, "两路各一份也只数一条消息，不翻倍"
        assert res["truncated"] is True and res["window_exhausted"] is True


def test_semantic_only_mode_also_reports_the_window_edge(monkeypatch):
    _seed(_rows(101))
    _build_vector(monkeypatch)
    res = retrieval.search_messages(WORD, account=ACCT, mode="semantic", limit=100)
    # 语义一路窗口取满：如实给 window_exhausted，但不计入 truncated（按相似度排名的近邻没有「全部」，
    # 见 `test_retrieval_semantic_truncated`；Phase 05-B 把 Phase 03 的「语义也置 truncated」改了）
    assert res["total"] == 100 and res["truncated"] is False and res["window_exhausted"] is True
    res = retrieval.search_messages(WORD, account=ACCT, mode="semantic", limit=100,
                                    chat_id=OTHER)
    assert res["total"] == 0 and res["truncated"] is False and "window_exhausted" not in res


def test_hybrid_without_a_vector_index_degrades_and_keeps_keyword_counts():
    _seed(_rows(101))
    for limit in (99, 100):
        res = retrieval.search_messages(WORD, account=ACCT, mode="hybrid", limit=limit)
        assert any(d["capability"] == "semantic" for d in res["degraded"])
        assert (res["total"], res["truncated"]) == (limit, True)
    sem = retrieval.search_messages(WORD, account=ACCT, mode="semantic", limit=20)
    assert (sem["total"], sem["candidates"], sem["truncated"]) == (0, 0, False)
    assert sem["degraded"], "没有向量索引：说降级，不假装「确实没有命中」"


# ---------------------------------------------------------------- 片段被截 ≠ 命中被截

def test_clipped_snippets_do_not_claim_that_results_are_missing():
    _seed([mk_row(ACCT, CHAT, i + 1, f"{WORD} " + "长" * 400, ts=T0 + i) for i in range(5)])
    res = retrieval.search_messages(WORD, account=ACCT, mode="keyword", limit=20)
    assert res["total"] == 5 and res["snippet_clipped"] is True
    assert res["truncated"] is False and "window_exhausted" not in res


def test_total_char_budget_dropping_hits_is_truncated(monkeypatch):
    monkeypatch.setattr(retrieval, "TOTAL_CHARS", 120)
    _seed(_rows(30))
    res = retrieval.search_messages(WORD, account=ACCT, mode="keyword", limit=30)
    assert res["total"] < 30 and res["truncated"] is True
    assert "window_exhausted" not in res        # 窗口（100）没满：是预算挡掉的，不是窗口


# ---------------------------------------------------------------- 属性：固定种子的随机循环

def test_random_corpora_never_report_complete_when_matches_were_left_out():
    import random
    rng = random.Random(20261220)
    for _ in range(25):
        n = rng.choice([0, 1, 2, 5, 19, 20, 21, 25, 26, 80, 99, 100, 101, 130])
        limit = rng.choice([1, 2, 5, 20, 25, 26, 99, 100])
        same = rng.random() < 0.3
        with store.open() as con:
            con.execute("DELETE FROM messages")
            con.commit()
        _seed(_rows(n, same_second=same))
        res = retrieval.search_messages(WORD, account=ACCT, mode="keyword", limit=limit)
        _check(res, n, limit)
        # 不变量：没标截断 ⇒ 给全；标了窗口耗尽 ⇒ 全库命中确实多于窗口
        assert (not res["truncated"]) <= (res["total"] == n)
        assert res.get("window_exhausted", False) == (n > _window(limit))


# ---------------------------------------------------------------- 用例层 / CLI 形态

def test_usecase_and_cli_shape_carry_the_new_keys_only_when_true(monkeypatch):
    _account_env(monkeypatch)
    _seed(_rows(3))
    res = usecases.search_messages(WORD, account=ACCT, mode="keyword", limit=20)
    assert res["truncated"] is False
    assert not {"window_exhausted", "snippet_clipped"} & set(res)
    json.dumps(res)


def test_denied_chat_matches_are_neither_counted_nor_make_the_window_exhausted(monkeypatch):
    _seed(_rows(150, chat=OTHER) + _rows(5))
    monkeypatch.setenv("AGENT_WECHAT_DENY", OTHER)
    res = retrieval.search_messages(WORD, account=ACCT, mode="keyword", limit=20)
    _check(res, 5, 20)
    assert hashlib.md5(OTHER.encode()).hexdigest() not in json.dumps(res)
    assert search.chat_hit_counts(WORD, account=ACCT,
                                  scope=ReadScope((OTHER,)))["chat_hits"] == {CHAT: 5}


# ---------------------------------------------------------------- 语义检索的「有没有下一页」

def _semantic_page(offset, limit):
    return _call("semantic_search", {"query": WORD, "account": ACCT, "offset": offset,
                                     "limit": limit, "max_distance": 2})


@pytest.mark.parametrize("n,pages", [(1, [(0, 1, None)]),
                                     (10, [(0, 10, None)]),          # 恰好一页：探不到下一条
                                     (11, [(0, 10, 10), (10, 1, None)]),
                                     (25, [(0, 10, 10), (10, 10, 20), (20, 5, None)])])
def test_semantic_search_gives_next_offset_exactly_when_a_next_page_exists(monkeypatch, n, pages):
    _account_env(monkeypatch)
    _seed(_rows(n))
    _build_vector(monkeypatch)
    for offset, total, nxt in pages:
        out = _semantic_page(offset, 10)
        assert out["total"] == total and out["truncated"] is False
        assert out.get("next_offset") == nxt, (n, offset, out.get("next_offset"))
    seen, off = [], 0
    while off is not None:
        out = _semantic_page(off, 10)
        seen += [h["msg_key"] for h in out["hits"]]
        off = out.get("next_offset")
    assert len(seen) == len(set(seen)) == n, "照 next_offset 翻页不重不漏"


def test_semantic_search_next_offset_is_withheld_at_the_vector_window_edge(monkeypatch):
    """`offset + limit` 已到 4096 时探不了、也翻不了：不给 `next_offset`（不诱导调用方撞上限报错）。"""
    _account_env(monkeypatch)
    _seed(_rows(30))
    _build_vector(monkeypatch)
    monkeypatch.setattr(usecases.retrieve, "SEMANTIC_WINDOW", 20)
    assert _semantic_page(0, 10)["next_offset"] == 10
    assert "next_offset" not in _semantic_page(10, 10)


def test_semantic_search_budget_truncation_still_points_at_the_first_unseen_hit(monkeypatch):
    from agent_wechat import mcp_budget
    _account_env(monkeypatch)
    _seed(_rows(25))
    _build_vector(monkeypatch)
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 150)
    out = _semantic_page(0, 10)
    assert out["truncated"] is True and 0 < out["total"] < 10
    assert out["next_offset"] == out["total"], "预算只留了前 total 条：续读位置不是整页末尾"
