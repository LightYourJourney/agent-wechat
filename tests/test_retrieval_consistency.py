"""Phase 03-C：检索一致性审查——差分与属性测试（固定种子的随机循环，不依赖 hypothesis）。

不变量：
1. 关键词三条执行路径（FTS5 trigram / 短词索引 / 逐行折叠扫描）对同一个词给同一组命中、同一个顺序，
   且与 Python 端的独立判据一致；Unicode 大小写折叠逐条一致。
2. 排序有全序（`ts DESC, id DESC`）：同秒消息的名次不随 `limit` 变（top-k 是 top-K 的前缀）。
3. `fuse` 是确定的：每个 `msg_key` 一次、分数 = Σ 1/(60+名次)、并列按 (ts 新→旧, msg_key)。
4. 完整键与短键往返、跨分片同 `local_id` 的消息不串；`get_context` 的邻居是 (ts, local_id, msg_key) 全序里的连续片段。
5. 源端缺失标记在三路（含派生）都不丢；向量没跟上消息库时语义一路说话；ANN 候选的距离与精确逐位相同；
   已清理的消息在重建向量后不复活。
"""
from __future__ import annotations

import random
from types import SimpleNamespace

import pytest

from agent_wechat import exclusions, messages, retrieval, search, store, vector
from helpers import T0, mk_row, requires_usearch

ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_friend01"


def _put(rows):
    with store.open() as con:
        store.upsert_batch(con, list(rows))
        con.commit()


def _ids() -> dict[str, tuple[int, int, str]]:
    with store.open() as con:
        return {r[0]: (r[1], r[2], r[3]) for r in con.execute(
            "SELECT msg_key, ts, id, content FROM messages WHERE account=?", (ACCT,))}


# ================================================================ 1. FTS / 短词 / LIKE 一致 + 大小写折叠

# 凑齐会折叠与不折叠的各类字符：ASCII 大小写、希腊 Σσς、德语 ßẞ、土耳其 İi、全角、组合符、CJK、BMP 外
_FOLD_ALPHABET = (list("aAbBzZ1") + list("Σσς") + list("äÄöÖßẞ") + ["İ", "i", "ı", "Ａ", "ａ", "é", "É",
                  "\u0301", "你", "好", "😀", " ", "\n", "%", "_", "'", '"'])


def _random_corpus(rnd: random.Random, n: int) -> list[str | None]:
    out: list[str | None] = ["".join(rnd.choice(_FOLD_ALPHABET) for _ in range(rnd.randrange(0, 14)))
                             for _ in range(n)]
    return out + [None, "", "ÄÖß", "äöẞ", "ΣΊΣΥΦΟΣ", "σίσυφος", "ＡＢＣ", "ａｂｃ", "İstanbul", "istanbul"]


def _oracle(q: str, rows: dict[str, tuple[int, int, str]]) -> list[str]:
    """独立判据（不经 SQL）：≥3 字按 trigram 的折叠口径、1–2 字只折 ASCII；按 (ts, id) 新→旧。"""
    if len(q) >= 3:
        need = search.fts_fold(q)
        ok = [k for k, (_ts, _id, c) in rows.items() if isinstance(c, str) and need in search.fts_fold(c)]
    else:
        need = q.translate(search.ASCII_FOLD)
        ok = [k for k, (_ts, _id, c) in rows.items()
              if isinstance(c, str) and need in c.translate(search.ASCII_FOLD)]
    return sorted(ok, key=lambda k: (-(rows[k][0]), -rows[k][1]))


def _queries(rnd: random.Random, contents: list[str | None], n: int) -> list[str]:
    qs: set[str] = set()
    for _ in range(n):
        c = rnd.choice([c for c in contents if c and len(c) >= 1])
        ln = rnd.choice([1, 2, 3, 3, 4, 5])
        i = rnd.randrange(0, max(1, len(c) - ln + 1))
        sub = c[i:i + ln]
        if rnd.random() < 0.5:                      # 换个大小写写法：折叠要认
            sub = sub.swapcase() if rnd.random() < 0.5 else sub.upper() if rnd.random() < 0.5 else sub.lower()
        qs.add(sub)
    qs |= {"".join(rnd.choice(_FOLD_ALPHABET) for _ in range(rnd.choice([1, 2, 3, 4]))) for _ in range(n // 3)}
    return sorted(q.strip() for q in qs if q.strip())


@pytest.mark.parametrize("break_indexes", [False, True], ids=["fts+short", "scan-fallback"])
def test_all_keyword_paths_agree_with_the_independent_oracle(break_indexes):
    """健康索引（FTS / 短词）与索引失同步后的逐行扫描，对同一个词给同一组、同一顺序的命中。"""
    rnd = random.Random(20261220)
    contents = _random_corpus(rnd, 350)
    # ts 故意大量并列：顺序全靠 id 定
    _put(mk_row(ACCT, CHAT, i + 1, c, ts=T0 + rnd.randrange(0, 40)) for i, c in enumerate(contents))
    rows = _ids()
    if break_indexes:
        with store.open() as con:
            con.execute("DROP TABLE messages_fts")
            con.execute(f"DROP TABLE {store.SHORT_FTS}")
            con.commit()
    modes: set[str] = set()
    checked = 0
    for q in _queries(rnd, contents, 450):
        if "\x00" in q:
            continue
        res = search.search(q, account=ACCT, limit=10_000)
        modes.add(res["mode"])
        want = _oracle(q, rows)
        assert [h["msg_key"] for h in res["hits"]] == want, (repr(q), res["mode"])
        checked += 1
    assert checked > 300
    assert modes == ({"like"} if break_indexes else {"fts", "short"}), modes


def test_unicode_case_folding_is_per_codepoint_and_length_preserving():
    """trigram 折叠逐码位（词尾 ς 与 σ 同字、ẞ 折成 ß、ß 不展开成 ss、İ 不动）；1–2 字只折 ASCII。"""
    _put([mk_row(ACCT, CHAT, 1, "ΣΊΣΥΦΟΣ"), mk_row(ACCT, CHAT, 2, "Straße"),
          mk_row(ACCT, CHAT, 3, "STRASSE"), mk_row(ACCT, CHAT, 4, "İSTANBUL"),
          mk_row(ACCT, CHAT, 5, "ＡＢＣ全角"), mk_row(ACCT, CHAT, 6, "Äb"), mk_row(ACCT, CHAT, 7, "äb")])
    cases = {"σίσυφος": {1}, "ΣΊΣΥΦΟΣ": {1}, "strasse": {3}, "STRAßE": {2}, "straẞe": {2},
             "ａｂｃ": {5}, "istanbul": set(), "İstanbul": {4}, "äb": {7}, "Äb": {6}, "AB": set()}
    lid = {k: v[1] for k, v in _ids().items()}                  # msg_key → id（插入序即 local_id）
    for q, want in cases.items():
        got = {lid[h["msg_key"]] for h in search.search(q, account=ACCT)["hits"]}
        assert got == want, (q, got)


# ================================================================ 2. 同秒确定性排序

def test_every_limit_returns_a_prefix_of_the_full_ordering_even_when_all_ts_tie():
    rnd = random.Random(7)
    corpus = ["甲乙丙丁 编号%d" % i for i in range(60)] + ["戊己 编号%d" % i for i in range(30)]
    rows = [mk_row(ACCT, CHAT, i + 1, c, ts=T0 + (i % 3 == 0)) for i, c in enumerate(corpus)]     # 两个 ts
    _put(rows)
    # 同一批消息的引用文本也含查询词：正文一路与辅助文本一路按同一全序合并
    with store.open() as con:
        con.executemany(f"INSERT INTO {store.AUX_TABLE}(msg_key, kind, text) VALUES (?,?,?)",
                        [(r["msg_key"], "quote", "甲乙丙丁 引用") for r in rows[90 - 20:] if rnd.random() < 2])
        con.commit()
    for q in ("甲乙丙", "甲乙", "编号", "号1"):
        full = [h["msg_key"] for h in search.search(q, account=ACCT, limit=500)["hits"]]
        assert len(full) == len(set(full))
        for limit in (1, 2, 5, 7, 20, 31, 59):
            got = [h["msg_key"] for h in search.search(q, account=ACCT, limit=limit)["hits"]]
            assert got == full[:limit], (q, limit)


def test_the_dense_hit_shortcut_keeps_the_same_total_order_on_tied_seconds(monkeypatch):
    """命中 ≥2000 条走「最新窗口 + FTS 过滤」的短路（`search._FTS_DENSE`）：与普通路径同一个全序。"""
    rnd = random.Random(5)
    rows = [mk_row(ACCT, CHAT, i + 1, f"稠密命中词 第{i}条", ts=T0 + rnd.randrange(0, 6))
            for i in range(2300)]
    _put(rows)
    want = _oracle("稠密命中词", _ids())
    seen = []
    real = search.fts_fold
    monkeypatch.setattr(search, "fts_fold", lambda t: seen.append(1) or real(t))
    for limit in (1, 7, 20, 99):
        got = [h["msg_key"] for h in search.search("稠密命中词", account=ACCT, limit=limit)["hits"]]
        assert got == want[:limit], limit
    assert seen, "没走稠密短路的话这条用例什么也没比"


def test_semantic_ties_are_ordered_by_rowid_not_by_chance(monkeypatch):
    class Same:
        def embed(self, texts):
            return [[1.0] + [0.0] * (vector.DIM - 1) for _ in texts]

        def embed_query(self, text):
            return [1.0] + [0.0] * (vector.DIM - 1)

    _put(mk_row(ACCT, CHAT, i + 1, f"相同向量的消息{i}", ts=T0) for i in range(40))
    vector.build_index(accounts=[ACCT], embedder=Same())
    monkeypatch.setattr(vector, "default_embedder", lambda: Same())
    first = [h["msg_key"] for h in retrieval.search_messages("任意", account=ACCT, mode="semantic",
                                                             limit=25)["hits"]]
    assert first == [h["msg_key"] for h in retrieval.search_messages(
        "任意", account=ACCT, mode="semantic", limit=25)["hits"]]
    for limit in (1, 5, 10):
        got = [h["msg_key"] for h in retrieval.search_messages("任意", account=ACCT, mode="semantic",
                                                               limit=limit)["hits"]]
        assert got == first[:limit]


# ================================================================ 3. 融合 / 去重稳定

def _hit(key, ts, **extra):
    return {"msg_key": key, "chat_id": CHAT, "ts": ts, "sender": "x", "content": key, **extra}


def test_fuse_is_deterministic_and_scores_follow_rrf():
    rnd = random.Random(99)
    pool = [f"k{i:03d}" for i in range(50)]
    ts_of = {k: T0 + rnd.randrange(0, 5) for k in pool}                  # 大量同秒
    for _ in range(60):
        lists = [[_hit(k, ts_of[k]) for k in rnd.sample(pool, rnd.randrange(0, 30))] for _ in range(3)]
        out1, total1 = retrieval.fuse(*lists, limit=15)
        out2, total2 = retrieval.fuse(*lists, limit=15)
        assert [e["hit"]["msg_key"] for e in out1] == [e["hit"]["msg_key"] for e in out2]
        keys = {h["msg_key"] for lst in lists for h in lst}
        assert total1 == total2 == len(keys)
        assert len(out1) == min(15, len(keys))
        names = ("keyword", "semantic", "derived")
        want = {}
        for name, lst in zip(names, lists):
            for rank, h in enumerate(lst, 1):
                want[h["msg_key"]] = want.get(h["msg_key"], 0.0) + 1.0 / (retrieval.RRF_K + rank)
        order = [(-e["score"], -e["hit"]["ts"], e["hit"]["msg_key"]) for e in out1]
        assert order == sorted(order), "并列时按 ts 新→旧、再按 msg_key"
        for e in out1:
            assert e["score"] == pytest.approx(want[e["hit"]["msg_key"]])
            assert len(e["sources"]) == len(set(e["sources"])) == len(e["ranks"])


def test_a_duplicate_inside_one_route_does_not_double_count_the_message():
    """同一路里同一条消息出现两次（长转发多段向量曾经的形态）：按最后一次名次记，不翻倍成两条。"""
    out, total = retrieval.fuse([_hit("a", T0)], [_hit("a", T0, distance=0.1), _hit("b", T0)], [], limit=10)
    assert total == 2 and [e["hit"]["msg_key"] for e in out] == ["a", "b"]
    assert out[0]["sources"] == ["keyword", "semantic"] and out[0]["hit"]["distance"] == 0.1


# ================================================================ 4. 完整键 / 短键 / 跨分片

def _sharded_chat(rnd: random.Random):
    """同一会话两个分片：local_id 各自从 1 起，ts 交错且大量并列。"""
    rows = []
    for shard in ("message_0.db", "message_1.db"):
        for lid in range(1, 16):
            rows.append(mk_row(ACCT, CHAT, lid, f"分片{shard[8]}第{lid}条 同词", shard=shard,
                               ts=T0 + rnd.randrange(0, 12) + 100 * (shard == "message_1.db" and lid > 10)))
    return rows


def test_keys_round_trip_and_get_context_is_a_contiguous_slice_across_shards():
    rnd = random.Random(31)
    rows = _sharded_chat(rnd)
    # 跨分片同 (local_id, ts) 会让短键歧义，那是单独的用例；这里让它们错开
    seen: set[tuple[int, int]] = set()
    for r in rows:
        while (r["local_id"], r["ts"]) in seen:
            r["ts"] += 1
        seen.add((r["local_id"], r["ts"]))
        r["msg_key"] = messages.row_key(ACCT, r["chat_md5"], r["shard"], r["local_id"], r["ts"])
    _put(rows)
    with store.open() as con:
        order = [r[0] for r in con.execute(
            "SELECT msg_key FROM messages WHERE account=? ORDER BY ts, local_id, msg_key", (ACCT,))]
        for key in order:
            assert store.resolve_msg_key(con, ACCT, messages.short_key(key)) == key
    assert len(order) == 30
    for before, after in ((0, 0), (1, 1), (2, 2), (3, 0), (0, 4)):
        for i, key in enumerate(order):
            for form in (key, messages.short_key(key)):
                ctx = retrieval.get_context(form, account=ACCT, before=before, after=after)
                got = [m["msg_key"] for m in ctx["messages"]]
                assert got == order[max(0, i - before):i + after + 1], (form, before, after)
    hits = search.search("同词", account=ACCT, limit=100)["hits"]
    assert sorted(h["msg_key"] for h in hits) == sorted(order)
    assert [h["msg_key"] for h in hits] == sorted(
        order, key=lambda k: (-_ids()[k][0], -_ids()[k][1]))


def test_two_shards_with_the_same_local_id_and_second_never_get_mixed_up():
    """完整键区分；短键歧义时**报错而不是猜**（不会把 A 的上下文当成 B 的）。"""
    a = mk_row(ACCT, CHAT, 7, "分片零 同秒", shard="message_0.db", ts=T0)
    b = mk_row(ACCT, CHAT, 7, "分片一 同秒", shard="message_1.db", ts=T0)
    _put([a, b])
    for row, other in ((a, b), (b, a)):
        ctx = retrieval.get_context(row["msg_key"], account=ACCT, before=1, after=1)
        target = [m for m in ctx["messages"] if m["msg_key"] == row["msg_key"]]
        assert len(target) == 1 and target[0]["content"] == row["content"]
        assert [m["msg_key"] for m in ctx["messages"]].count(other["msg_key"]) == 1, "同秒的另一条是邻居，不是目标"
    from agent_wechat import errors
    with pytest.raises(errors.SearchInputError):
        retrieval.get_context(messages.short_key(a["msg_key"]), account=ACCT)


# ================================================================ 5. 源端缺失标记、派生一路

def test_source_deleted_survives_on_every_route_including_derived():
    row = mk_row(ACCT, CHAT, 1, "[图片]", msg_type=messages.TYPE_IMAGE)
    live = mk_row(ACCT, CHAT, 2, "[图片]", msg_type=messages.TYPE_IMAGE)
    _put([row, live])
    with store.open() as con:
        for r in (row, live):
            con.execute(
                "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text, engine,"
                " created_at) VALUES (?,?,?,?, 'ocr', '识别出的文字', 'fake', 1)",
                (f"{r['msg_key']}|ocr", r["msg_key"], ACCT, CHAT))
        con.execute("UPDATE messages SET source_gone_at = 5 WHERE msg_key = ?", (row["msg_key"],))
        con.commit()
    res = retrieval.search_messages("识别出的", account=ACCT, mode="hybrid")
    flagged = {h["msg_key"]: h.get("source_deleted") for h in res["hits"]}
    assert flagged == {row["msg_key"]: True, live["msg_key"]: None}


# ================================================================ 6. 向量没跟上消息库

class _Topic:
    def embed(self, texts):
        return [[1.0] + [0.0] * (vector.DIM - 1) for _ in texts]

    def embed_query(self, text):
        return [1.0] + [0.0] * (vector.DIM - 1)


def test_semantic_leg_says_so_when_the_vector_index_is_behind_the_message_store(monkeypatch):
    emb = _Topic()
    monkeypatch.setattr(vector, "default_embedder", lambda: emb)
    _put(mk_row(ACCT, CHAT, i + 1, f"已嵌入的消息{i}", ts=T0 + i) for i in range(5))
    vector.build_index(accounts=[ACCT], embedder=emb)
    fresh = retrieval.search_messages("消息", account=ACCT, mode="semantic")
    assert not [d for d in fresh["degraded"] if d["capability"] == vector.STALE_CAPABILITY]

    _put(mk_row(ACCT, CHAT, 100 + i, f"导出之后才到的消息{i}", ts=T0 + 100 + i) for i in range(3))
    for mode in ("semantic", "hybrid"):
        res = retrieval.search_messages("消息", account=ACCT, mode=mode)
        notes = [d for d in res["degraded"] if d["capability"] == vector.STALE_CAPABILITY]
        assert len(notes) == 1 and "3 条较新的消息还没有向量" in notes[0]["effect"], res["degraded"]
    kw = retrieval.search_messages("导出之后才到", account=ACCT, mode="keyword")
    assert len(kw["hits"]) == 3, "关键词一路照样搜得到新消息"

    vector.build_index(accounts=[ACCT], embedder=emb)
    caught_up = retrieval.search_messages("消息", account=ACCT, mode="semantic")
    assert not [d for d in caught_up["degraded"] if d["capability"] == vector.STALE_CAPABILITY]


def test_content_changes_waiting_in_the_reembed_queue_are_reported_too(monkeypatch):
    emb = _Topic()
    monkeypatch.setattr(vector, "default_embedder", lambda: emb)
    rows = [mk_row(ACCT, CHAT, i + 1, f"已嵌入的消息{i}", ts=T0 + i) for i in range(5)]
    _put(rows)
    vector.build_index(accounts=[ACCT], embedder=emb)
    with store.open() as con:
        con.execute("INSERT INTO pending_reembed(msg_key, changed_at, reason) VALUES (?, 1, 'content')",
                    (rows[0]["msg_key"],))
        con.commit()
    res = retrieval.search_messages("消息", account=ACCT, mode="semantic")
    note = next(d for d in res["degraded"] if d["capability"] == vector.STALE_CAPABILITY)
    assert "1 条消息的内容变了" in note["effect"]


# ================================================================ 7. ANN 与精确检索

@requires_usearch
def test_ann_candidates_are_reranked_with_exact_distances_and_recall_is_high(tmp_path, monkeypatch):
    from test_semantic_search_ann import MapEmbedder
    monkeypatch.setattr(vector, "ANN_MIN_VECTORS", 40)
    rows = [mk_row(ACCT, f"chat_{i % 4}@chatroom", i + 1, f"随机向量消息{i}", ts=T0 + i) for i in range(240)]
    _put(rows)
    emb = MapEmbedder()
    vector.build_index(accounts=[ACCT], embedder=emb)
    queries = [f"随机向量消息{i}" for i in range(0, 240, 12)]
    recalls = []
    used = []
    real = vector._ann_candidates
    monkeypatch.setattr(vector, "_ann_candidates", lambda *a, **k: used.append(1) or real(*a, **k))
    for q in queries:
        ann = vector.semantic_search(q, account=ACCT, limit=10, embedder=emb, max_distance=2)
        assert not [d for d in ann.get("degraded", []) if d["capability"] == "semantic_ann"], "应当真的走了 ANN"
        with monkeypatch.context() as m:
            m.setattr(vector, "ANN_MIN_VECTORS", 10 ** 9)
            exact = vector.semantic_search(q, account=ACCT, limit=10, embedder=emb, max_distance=2)
        dist = {h["msg_key"]: h["distance"] for h in exact["hits"]}
        ds = [h["distance"] for h in ann["hits"]]
        assert ds == sorted(ds), "ANN 结果按精确距离升序"
        for h in ann["hits"]:                              # 重排用的是 sqlite-vec 的精确距离：同一条逐位相同
            if h["msg_key"] in dist:
                assert h["distance"] == dist[h["msg_key"]]
        recalls.append(len({h["msg_key"] for h in ann["hits"]} & set(dist)) / max(1, len(dist)))
    assert used, "没走 ANN 的话这条用例什么也没比"
    assert sum(recalls) / len(recalls) >= 0.9, recalls      # 近似检索允许漏掉个别近邻，但不该系统性地漏


# ================================================================ 8. 已清理消息：重建后不复活

def test_purged_messages_stay_gone_on_every_route_through_rebuilds(monkeypatch):
    emb = _Topic()
    monkeypatch.setattr(vector, "default_embedder", lambda: emb)
    gone = [mk_row(ACCT, "wxid_friend02", i + 1, f"要被清理的旧话题{i}", ts=T0 + i) for i in range(4)]
    kept = [mk_row(ACCT, CHAT, i + 1, f"留下的旧话题{i}", ts=T0 + i) for i in range(4)]
    _put(gone + kept)
    with store.open() as con:
        for r in gone:                                      # 一条派生文本，验证第三路也挡
            con.execute(
                "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text, engine,"
                " created_at) VALUES (?,?,?,?, 'ocr', '旧话题截图', 'fake', 1)",
                (f"{r['msg_key']}|ocr", r["msg_key"], ACCT, "wxid_friend02"))
        con.commit()
    vector.build_index(accounts=[ACCT], embedder=emb)
    gone_keys = {r["msg_key"] for r in gone}

    def searched(mode):
        return {h["msg_key"] for q in ("旧话题", "话题截图") for h in
                retrieval.search_messages(q, account=ACCT, mode=mode, limit=100)["hits"]}

    assert gone_keys <= searched("hybrid")
    # 销毁时刻落在既有消息与 `fresh` 之间
    monkeypatch.setattr(exclusions, "time", SimpleNamespace(time=lambda: T0 + 500))
    # 阶段一：墓碑已提交、删行事务还没提交——三路检索都要自己认墓碑
    with store.open() as con:
        exclusions.add_from_messages(con, ACCT, "wxid_friend02")
        con.commit()
    for mode in ("keyword", "semantic", "hybrid"):
        assert not gone_keys & searched(mode), mode
    # 阶段二：删行 + 重建向量 + 重新导出同一批行：墓碑挡住，不复活
    con = vector.connect()                  # 删向量表要加载了 sqlite-vec 的连接（purge 同）
    try:
        store.begin_immediate(con)
        store.delete_chat(con, account=ACCT, chat_id="wxid_friend02")
        con.commit()
    finally:
        con.close()
    vector.build_index(accounts=[ACCT], rebuild=True, embedder=emb)
    with store.open() as con:
        assert store.upsert_batch(con, gone) == len(gone), "被排除而跳过的行数 = 整批"
        con.commit()
    vector.build_index(accounts=[ACCT], rebuild=True, embedder=emb)
    for mode in ("keyword", "semantic", "hybrid"):
        assert not gone_keys & searched(mode), mode
    assert {r["msg_key"] for r in kept} <= searched("hybrid"), "没被清理的会话照常"
    # 清理之后新到的消息不在墓碑里：照常可检索
    fresh = mk_row(ACCT, "wxid_friend02", 99, "清理之后的新旧话题", ts=T0 + 1000)
    _put([fresh])
    assert fresh["msg_key"] in searched("keyword")
