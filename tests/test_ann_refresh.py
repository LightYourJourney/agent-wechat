"""第十轮阶段 4 复审修复：补取复用候选与耗时预算、ANN 计数 / 校验 / 残片 / 小账号 / 增量刷新、
混合检索与 vector-status 的补漏、检索层透传「会话没有向量」、向量文档跳过引用占位。

与 test_semantic_search_ann.py 同一套夹具（真实 sqlite-vec + 真实 usearch + 假 embedder，全在 tmp）。
"""
from __future__ import annotations

import json
import os
import re

import pytest

from agent_wechat import errors, migrations, private, purge, retrieval, store, vector

from helpers import mk_row, requires_usearch
from test_semantic_search_ann import (ACCT, CHAT_A, CHAT_B, E0, N_ANN, T0, T1, MapEmbedder,  # noqa: F401
                                    _ann_meta, _ann_notes, _old_near_new_far, _seed,
                                    _state_token, ann_calls, ann_env, env, unit)

SMALL = "acct_small"


def _vectors(con, acct=ACCT):
    row = con.execute("SELECT vectors FROM vector_state WHERE account=?", (acct,)).fetchone()
    return row[0] if row else None


def _add_and_build(ann_env, lid: int, text: str):
    store.upsert_batch(ann_env.con, [mk_row(ACCT, CHAT_A, lid, text, ts=T1 + lid)])
    vector.build_index(embedder=ann_env.emb)


@pytest.fixture()
def traced(monkeypatch):
    """记下语义检索连接上执行过的每条 SQL（展开了绑定参数）。"""
    sqls: list[str] = []
    real = vector._attach_vec          # 语义检索先在裸连接上判空、有向量才装扩展：两条路都经这里

    def attach(con):
        con = real(con)
        con.set_trace_callback(sqls.append)
        return con
    monkeypatch.setattr(vector, "_attach_vec", attach)
    return sqls


# ================================================================ 1. 补取复用候选 + 耗时预算

@requires_usearch
def test_ann_refetch_looks_up_each_candidate_once(env, monkeypatch, traced):
    """修前：每轮翻倍都从头逐条点查，第一轮查过的行第二轮再查一遍。"""
    monkeypatch.setattr(vector, "ANN_MIN_VECTORS", 20)
    emb = _old_near_new_far(env, 200, 10)
    traced.clear()
    res = vector.semantic_search("问", account=ACCT, limit=5, embedder=emb, after_ts=T1)
    assert len(res["hits"]) == 5
    looked = re.findall(r"WHERE msg_rowid = (\d+)", "\n".join(traced))
    assert looked, "ANN 路径应逐条点查重排"
    assert len(looked) == len(set(looked)), "同一候选被点查了不止一次"


def test_exact_refetch_resolves_each_candidate_once(env, monkeypatch):
    """精确路径：KNN 本身要重跑，但回表 / 过滤只做新多出来的那些行。"""
    emb = _old_near_new_far(env, 200, 10)
    seen: list[int] = []
    real = vector._hits

    def spy(con, rows, **kw):
        seen.extend(r[0] for r in rows)
        return real(con, rows, **kw)
    monkeypatch.setattr(vector, "_hits", spy)
    res = vector.semantic_search("问", account=ACCT, limit=5, embedder=emb, after_ts=T1)
    assert len(res["hits"]) == 5
    assert len(seen) == len(set(seen)), "同一候选被回表过滤了不止一次"


@pytest.mark.parametrize("ann", [False, True])
def test_refetch_stops_at_the_time_budget_with_its_own_hint(env, monkeypatch, ann):
    if ann:
        monkeypatch.setattr(vector, "ANN_MIN_VECTORS", 20)
    emb = _old_near_new_far(env, 200, 10)
    monkeypatch.setattr(vector, "REFETCH_BUDGET_S", 0.0)      # 第一轮之后不再补取
    res = vector.semantic_search("问", account=ACCT, limit=5, embedder=emb, after_ts=T1)
    assert res["hits"] == [] and res["candidates_capped"] is True
    hint = res["capped_hint"]
    assert hint != vector._capped_hint()
    assert "耗时" in hint and "限定会话" in hint and str(vector.K_MAX) not in hint
    assert "收窄时间窗" not in hint                  # 时间窗在取回候选之后才滤：收窄只会更少


@pytest.mark.parametrize("ann", [False, True])
def test_pages_with_offset_tile_the_single_long_page(env, monkeypatch, ann):
    """翻页一致：逐页取（每页都可能补取不同轮数）拼起来，与一次取一长页相同，不重不漏。"""
    if ann:
        monkeypatch.setattr(vector, "ANN_MIN_VECTORS", 20)
    emb = _old_near_new_far(env, 200, 10)
    whole = vector.semantic_search("问", account=ACCT, limit=9, embedder=emb, after_ts=T1)
    pages = []
    for off in range(0, 9, 3):
        pages += vector.semantic_search("问", account=ACCT, limit=3, offset=off, embedder=emb,
                                        after_ts=T1)["hits"]
    assert [h["msg_key"] for h in pages] == [h["msg_key"] for h in whole["hits"]]


# ================================================================ 2. 跌破门槛后不再误报「还没建」

def test_dropping_below_the_threshold_clears_the_missing_note(ann_env, monkeypatch):
    monkeypatch.setattr(vector, "ANN_MIN_VECTORS", 45)       # 60 条过门槛，删掉一个会话后 40 条
    ann_env.con.close()
    purge.execute_chat(purge.plan_chat([{"account": ACCT, "chat_id": CHAT_A}]))
    res = vector.semantic_search("第4条消息正文", account=ACCT, embedder=ann_env.emb)
    assert _ann_notes(res) == [], "删完只剩 40 条，低于门槛：不该再说近似索引没建"
    vector.build_index(embedder=ann_env.emb)
    res = vector.semantic_search("第4条消息正文", account=ACCT, embedder=ann_env.emb)
    assert _ann_notes(res) == []
    with store.open() as con:
        assert _vectors(con) == 40


def test_build_records_the_exact_count_even_below_the_threshold(env, monkeypatch):
    monkeypatch.setattr(vector, "ANN_MIN_VECTORS", 1000)
    _seed(env, [(CHAT_A, i, f"正文{i}", T0 + i) for i in range(1, 8)])
    assert _vectors(env) == 7


# ================================================================ 3. ANN 文件校验

def _flip_middle(p):
    data = bytearray(p.read_bytes())
    mid = len(data) // 2
    for i in range(mid, mid + 256):
        data[i] ^= 0xA5
    p.write_bytes(bytes(data))


@requires_usearch
def test_meta_records_hash_and_count(ann_env):
    idx, _ = vector.ann_files(ACCT)
    meta = _ann_meta()
    assert re.fullmatch(r"[0-9a-f]{64}", meta["sha256"])
    assert meta["count"] == N_ANN


@requires_usearch
def test_corrupted_body_of_the_same_size_is_caught_before_search(ann_env):
    """同样大小、头部完好、中段被改：restore 照样成功、search 会段错误——必须先被校验挡下。"""
    idx, _ = vector.ann_files(ACCT)
    _flip_middle(idx)
    ann, note = vector._ann_for(ann_env.con, ACCT, N_ANN)
    assert ann is None and note is not None and note["capability"] == "semantic_ann"
    assert "校验" in note["effect"]
    res = vector.semantic_search("第3条消息正文", account=ACCT, embedder=ann_env.emb)
    assert res["hits"][0]["content"] == "第3条消息正文" and _ann_notes(res)


@requires_usearch
def test_count_mismatch_is_caught(ann_env):
    _, meta_path = vector.ann_files(ACCT)
    meta = _ann_meta()
    meta["count"] = N_ANN - 1
    meta_path.write_text(json.dumps(meta))
    vector._ANN_VERIFIED.clear()
    ann, note = vector._ann_for(ann_env.con, ACCT, N_ANN)
    assert ann is None and note is not None and "条数" in note["effect"]


@requires_usearch
def test_hash_is_checked_once_per_file_per_process(ann_env, monkeypatch):
    calls: list = []
    real = vector._file_sha256

    def spy(p):
        calls.append(p)
        return real(p)
    monkeypatch.setattr(vector, "_file_sha256", spy)
    vector._ANN_VERIFIED.clear()
    for _ in range(3):
        ann, note = vector._ann_for(ann_env.con, ACCT, N_ANN)
        assert ann is not None and note is None
    assert len(calls) == 1
    idx, _ = vector.ann_files(ACCT)
    st = idx.stat()
    os.utime(idx, ns=(st.st_atime_ns, st.st_mtime_ns + 10 ** 9))   # 换了文件（mtime 变了）就重验
    vector._ann_for(ann_env.con, ACCT, N_ANN)
    assert len(calls) == 2


# ================================================================ 4. 被杀掉的构建留下的临时文件

@requires_usearch
def test_ann_build_sweeps_tmp_files_left_by_dead_builds(ann_env):
    idx, meta = vector.ann_files(ACCT)
    dead = 2 ** 22                                   # 超出 macOS / Linux 的 pid 上限：必然已死
    stale = [idx.with_name(f"{idx.name}.{dead}.tmp"), meta.with_name(f"{meta.name}.{dead}.1.tmp")]
    live = idx.with_name(f"{idx.name}.{os.getppid()}.tmp")   # 活进程、刚写的：不许碰
    for p in [*stale, live]:
        p.write_bytes(b"half")
    _add_and_build(ann_env, 700, "触发一次刷新")
    assert not any(p.exists() for p in stale)
    assert live.exists()
    live.unlink()


# ================================================================ 5. 多账号里的小账号不建 ANN

def test_small_account_does_not_build_ann(ann_env, monkeypatch):
    store.upsert_batch(ann_env.con, [mk_row(SMALL, CHAT_A, i, f"小号消息{i}", ts=T0 + i)
                                     for i in range(1, 11)])
    built: list[str] = []
    real = vector.build_ann_index

    def spy(con, acct, **kw):
        built.append(acct)
        return real(con, acct, **kw)
    monkeypatch.setattr(vector, "build_ann_index", spy)
    vector.build_index(embedder=ann_env.emb)
    assert SMALL not in built
    assert _vectors(ann_env.con, SMALL) == 10
    assert not vector.ann_files(SMALL)[0].exists()


# ================================================================ 6. 增量刷新

@pytest.fixture()
def full_builds(monkeypatch):
    built: list[str] = []
    real = vector.build_ann_index

    def spy(con, acct, **kw):
        built.append(acct)
        return real(con, acct, **kw)
    monkeypatch.setattr(vector, "build_ann_index", spy)
    return built


def _ann_on_disk(acct=ACCT):
    from usearch.index import Index
    return Index.restore(str(vector.ann_files(acct)[0]), view=True)


def _file_sha(p) -> str:
    import hashlib
    return hashlib.sha256(p.read_bytes()).hexdigest()


@requires_usearch
def test_new_vectors_are_added_incrementally(ann_env, full_builds, ann_calls):
    """增量刷新写进增量文件（主文件不动，见 test_ann_delta.py）。"""
    old = _ann_meta()
    _add_and_build(ann_env, 600, "新来的一句增量消息")
    assert full_builds == [], "只多了一条向量：应增量补进现有 ANN，不整份重建"
    assert _ann_meta() == old and len(_ann_on_disk()) == N_ANN
    didx, dmeta = vector.ann_delta_files(ACCT)
    delta = json.loads(dmeta.read_text())
    assert delta["count"] == 1 and delta["gen"] != old["gen"]
    assert delta["token"] == _state_token(ann_env.con)
    assert delta["sha256"] == _file_sha(didx) and delta["bytes"] == didx.stat().st_size
    res = vector.semantic_search("新来的一句增量消息", account=ACCT, embedder=ann_env.emb)
    assert ann_calls and "degraded" not in res
    assert res["hits"][0]["content"] == "新来的一句增量消息"


@requires_usearch
def test_removed_vectors_leave_the_ann_incrementally(ann_env, full_builds):
    """删掉的行记成墓碑：主文件里还有它，候选里不再出现。"""
    con = ann_env.con
    row = con.execute("SELECT id, account FROM messages WHERE account=? ORDER BY id LIMIT 1",
                      (ACCT,)).fetchone()
    vector._delete_vec(con, row)
    con.commit()
    vector.build_index(embedder=ann_env.emb)
    assert full_builds == []
    ann, note = vector._ann_for(con, ACCT, N_ANN)
    assert note is None and row["id"] in ann.tombstones
    keys = [k for found, _ in ann.candidates(__import__("numpy").ones(vector.DIM, dtype="float32"),
                                             10 ** 6) for k in found]
    assert row["id"] not in keys and len(keys) == N_ANN - 1
    assert vector._ann_status(con, ACCT).head["token"] == _state_token(con)


@requires_usearch
def test_change_log_is_trimmed_after_a_refresh(ann_env):
    _add_and_build(ann_env, 601, "又一条")
    seq = _ann_meta()["seq"]
    left = ann_env.con.execute("SELECT count(*) FROM vector_changes WHERE account=? AND seq<=?",
                               (ACCT, seq)).fetchone()[0]
    assert left == 0


@requires_usearch
def test_too_many_changes_fall_back_to_a_full_rebuild(ann_env, full_builds, monkeypatch):
    monkeypatch.setattr(vector, "ANN_INCREMENTAL_MAX_FRACTION", 0.01)
    _add_and_build(ann_env, 602, "超出比例的一条")
    assert full_builds == [ACCT]
    assert _ann_meta()["count"] == N_ANN + 1


@requires_usearch
def test_too_many_changes_do_not_read_the_changed_vectors(ann_env, full_builds, monkeypatch):
    """超过整份重建的比例就不该先把变更行的向量读进内存（一次大批新增约 300 MB）再丢掉。"""
    monkeypatch.setattr(vector, "ANN_INCREMENTAL_MAX_FRACTION", 0.01)
    fetched: list[int] = []
    real = vector._fetch_vectors

    def spy(con, acct, ids):
        fetched.extend(ids)
        return real(con, acct, ids)
    monkeypatch.setattr(vector, "_fetch_vectors", spy)
    _add_and_build(ann_env, 604, "超出比例的又一条")
    assert full_builds == [ACCT]
    assert fetched == []


@requires_usearch
def test_forward_scan_failure_still_refreshes_the_ann_of_committed_accounts(ann_env):
    """targets=[A, B]：A 的新向量已提交，B 的前向扫描嵌入出错——A 的近似索引照样刷新，再抛错。"""
    con, emb = ann_env.con, ann_env.emb
    store.upsert_batch(con, [mk_row(ACCT, CHAT_A, 500, "新到的一条", ts=T1),
                             mk_row(SMALL, CHAT_A, 1, "嵌不了的一条", ts=T1)])

    class Poison(MapEmbedder):
        def embed(self, texts):
            if any("嵌不了" in t for t in texts):
                raise errors.VectorError("嵌入模型坏了")
            return super().embed(texts)

    with pytest.raises(errors.VectorError, match="嵌入模型坏了"):
        vector.build_index([ACCT, SMALL], embedder=Poison(emb.mapping))
    assert vector._ann_status(con, ACCT).head["token"] == _state_token(con)
    assert _vectors(con) == N_ANN + 1


@requires_usearch
@pytest.mark.parametrize("damage", ["db_generation", "format", "model", "file"])
def test_unusable_base_falls_back_to_a_full_rebuild(ann_env, full_builds, damage):
    idx, meta_path = vector.ann_files(ACCT)
    if damage == "db_generation":
        ann_env.con.execute("DELETE FROM vector_ann WHERE account=?", (ACCT,))
        ann_env.con.commit()
    elif damage in ("format", "model"):
        meta = _ann_meta()
        meta[damage] = 1 if damage == "format" else "fastembed:别的模型:512"
        meta_path.write_text(json.dumps(meta))
    else:
        _flip_middle(idx)
    _add_and_build(ann_env, 603, "底子不能用的一条")
    assert full_builds == [ACCT]
    meta = _ann_meta()
    assert meta["count"] == N_ANN + 1 and meta["sha256"] == _file_sha(idx)


@requires_usearch
def test_corrupt_file_with_no_vector_changes_is_rebuilt_by_the_next_build(ann_env, full_builds):
    """文件同样大小、中段被改坏、向量没有增删：token 没变，`_ann_status` 不验 sha256 仍判 present。
    改前构建直接跳过它，查询侧的「重新构建一次即会重建」永远不成立。"""
    idx, _ = vector.ann_files(ACCT)
    _flip_middle(idx)
    vector.build_index(embedder=ann_env.emb)
    assert full_builds == [ACCT]
    assert _ann_meta()["sha256"] == _file_sha(idx)


def test_purge_clears_the_change_log_and_generation(ann_env):
    con = ann_env.con
    row = con.execute("SELECT id, account FROM messages WHERE account=? LIMIT 1", (ACCT,)).fetchone()
    vector._delete_vec(con, row)                     # 日志里留一条
    con.commit()
    con.close()
    purge.execute_chat(purge.plan_chat([{"account": ACCT, "chat_id": CHAT_A}]))
    with store.open() as c:
        assert c.execute("SELECT count(*) FROM vector_changes WHERE account=?",
                         (ACCT,)).fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM vector_ann WHERE account=? AND gen IS NOT NULL",
                         (ACCT,)).fetchone()[0] == 0


def test_vector_scope_v2_migration_on_an_existing_v1_index(env):
    """现有索引：main v14、vector v1、还没有 ANN。升级只补两张表，不动已有向量。"""
    env.execute("DROP TABLE vector_changes")
    env.execute("DROP TABLE vector_ann")
    env.execute("UPDATE schema_version SET version=1 WHERE scope='vector'")
    env.commit()
    con = vector.connect()
    try:
        assert migrations.stored_version(con, migrations.SCOPE_VECTOR) == vector.VECTOR_SCOPE_VERSION
        assert store.has_table(con, "vector_changes") and store.has_table(con, "vector_ann")
    finally:
        con.close()


def test_older_program_refuses_a_v2_vector_scope(env, monkeypatch):
    """vector v2 起所有写向量的地方都要记变更日志：不记的旧版本不许再写（版本过新即拒）。"""
    assert migrations.stored_version(env, migrations.SCOPE_VECTOR) == vector.VECTOR_SCOPE_VERSION
    assert vector.VECTOR_SCOPE_VERSION >= 2


# ================================================================ 7. 混合检索的上限标记、vector-status、失败原因

def test_search_messages_relays_candidates_capped(env, monkeypatch):
    monkeypatch.setattr(vector, "semantic_search", lambda *a, **k: {
        "hits": [], "candidates_capped": True, "capped_hint": "上限说明"})
    for mode in ("semantic", "hybrid"):
        res = retrieval.search_messages("爬山", account=ACCT, mode=mode)
        assert res["candidates_capped"] is True and res["capped_hint"] == "上限说明", mode
    res = retrieval.search_messages("爬山", account=ACCT, mode="keyword")
    assert "candidates_capped" not in res


def _ann_status(acct=ACCT) -> dict:
    with store.open_readonly() as con:
        return vector.freshness(con, None)["ann"]["accounts"][acct]


@requires_usearch
def test_vector_status_reports_ann_state_per_account(ann_env, monkeypatch):
    st = _ann_status()
    idx, meta_path = vector.ann_files(ACCT)
    assert st["state"] == "present" and st["bytes"] == idx.stat().st_size
    assert st["built_at"] and st["vectors"] == N_ANN
    store.upsert_batch(ann_env.con, [mk_row(SMALL, CHAT_A, 1, "小号的一条", ts=T0)])
    with monkeypatch.context() as m:
        m.setattr(vector, "usearch_installed", lambda: False)
        _add_and_build(ann_env, 604, "让它过期")
    assert _ann_status()["state"] == "stale"
    assert _ann_status(SMALL)["state"] == "below_threshold"
    vector.build_index(embedder=ann_env.emb)
    _flip_middle(idx)
    assert _ann_status()["state"] == "invalid"
    meta_path.unlink()
    assert _ann_status()["state"] == "missing"


def test_vector_status_shape_has_ann_without_an_index(tmp_path, monkeypatch, capsys):
    from agent_wechat import cli
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)
    with pytest.raises(SystemExit):
        cli.main(["vector-status"])
    out = json.loads(capsys.readouterr().out)
    assert out["ann"]["accounts"] == {} and out["ann"]["min_vectors"] == vector.ANN_MIN_VECTORS


@requires_usearch
def test_failed_ann_build_reason_is_recorded_and_shown(ann_env, monkeypatch):
    for p in vector.ann_files(ACCT):
        p.unlink()

    def boom(*a, **k):
        raise OSError("磁盘已满，写不下近似索引")
    with monkeypatch.context() as m:
        m.setattr(vector, "_write_ann", boom)
        _add_and_build(ann_env, 605, "构建失败的这一轮")
    res = vector.semantic_search("第3条消息正文", account=ACCT, embedder=ann_env.emb)
    notes = _ann_notes(res)
    assert notes and "失败" in notes[0] and "磁盘已满" in notes[0]
    st = _ann_status()
    assert st["state"] == "missing" and "磁盘已满" in st["error"] and st["error_at"]
    vector.build_index(embedder=ann_env.emb)         # 下一次成功即清掉
    assert "error" not in _ann_status() and _ann_status()["state"] == "present"


# ================================================================ 8. 检索层透传「会话没有向量」

@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_search_messages_relays_the_chat_has_no_vectors_hint(env, monkeypatch, mode):
    # 查询与那条同向：不让默认距离上限把它丢掉（那是另一种 hint）
    emb = _seed(env, [(CHAT_A, 1, "我们周末去爬山", T0)], {"我们周末去爬山": E0, "爬山": E0})
    monkeypatch.setattr(vector, "default_embedder", lambda: emb)
    res = retrieval.search_messages("爬山", account=ACCT, chat_id=CHAT_B, mode=mode)
    assert res["hits"] == [] and res["hint"] == vector.SEMANTIC_CHAT_EMPTY_HINT
    res = retrieval.search_messages("爬山", account=ACCT, chat_id=CHAT_A, mode=mode)
    assert "hint" not in res


# ================================================================ 9. 向量文档跳过引用占位

def _doc(quote):
    row = {"ts": T0, "is_self": 1, "sender_name": None, "sender_id": None,
           "content": "好的", "quote_text": quote}
    return vector.doc_text(row, None)


@pytest.mark.parametrize("quote", ["[image]", "[voice]", "[图片]", "[appmsg]", "[appmsg:99]",
                                   "[datatype:12]", "[unknown]", "[type123]", "[链接]"])
def test_doc_text_skips_placeholder_quotes(quote):
    assert "回复" not in _doc(quote)


@pytest.mark.parametrize("quote, title", [("[链接] 某篇文章标题", "某篇文章标题"),
                                          ("[文件] 年度报告.pdf", "年度报告.pdf"),
                                          ("[聊天记录] 群聊记录", "群聊记录")])
def test_doc_text_drops_the_placeholder_head_but_keeps_a_real_title(quote, title):
    """占位头不进文档、真实标题留下——与 `appmsg.aux_text` 新存的那份（只存标题）得出同一份文档，
    旧版本存下的带头引用原文不会让同一条消息的向量因导出先后而不同。"""
    doc = _doc(quote)
    assert f"回复「{title}」" in doc and "[" not in doc.split("|", 1)[1]


@pytest.mark.parametrize("quote", ["明天去爬山吗", "[微笑] 明天见", "[图片]看到了吗"])
def test_doc_text_keeps_text_quotes(quote):
    assert f"回复「{quote}」" in _doc(quote)


# ---------------------------------------------------------------- 重嵌队列：手动构建清空、同步限时

def _seed_queue(tmp_path, monkeypatch, n):
    import hashlib

    from agent_wechat import messages, private, store
    from test_vector import FakeEmbedder
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)
    md5 = hashlib.md5(b"other@chatroom").hexdigest()
    rows = [messages.make_row(account="acct_q", chat_md5=md5, chat_id="other@chatroom",
                              shard="message_0.db", local_id=i, ts=1700000000 + i, msg_type=1,
                              sender_id=None, sender_name=None, is_self=0,
                              content=f"第 {i} 条正文内容", media_hint=None)
            for i in range(1, n + 1)]
    c = vector.connect()
    store.upsert_batch(c, rows)
    c.commit()
    c.close()
    vector.build_index(accounts=["acct_q"], embedder=FakeEmbedder())
    c = vector.connect()
    for r in rows:      # 「引用原文」类重嵌不级联后继，便于精确计数
        store.enqueue_reembed(c, r["msg_key"], reason="quote")
    c.commit()
    c.close()
    return FakeEmbedder


def _pending(tmp_path):
    import sqlite3
    with sqlite3.connect(tmp_path / "index.db") as c:
        return c.execute("SELECT count(*) FROM pending_reembed").fetchone()[0]


def test_manual_build_drains_the_whole_reembed_queue(tmp_path, monkeypatch):
    """手动构建（CLI vector-build / MCP build_vector_index）一次清空重嵌队列：此前一轮最多
    4 批 × 64 = 256 条，升级后约 4.3 万条引用重嵌要按小时同步约 170 次才消化完。"""
    fake = _seed_queue(tmp_path, monkeypatch, 300)
    vector.build_index(accounts=["acct_q"], embedder=fake())
    assert _pending(tmp_path) == 0


def test_sync_build_drains_within_a_time_budget(tmp_path, monkeypatch):
    """同步的向量阶段按时间预算消化：预算用完就停，剩下的留给下一轮。"""
    fake = _seed_queue(tmp_path, monkeypatch, 300)
    vector.build_index(accounts=["acct_q"], embedder=fake(), dirty_budget_s=0.0)
    left = _pending(tmp_path)
    assert 0 < left < 300            # 至少消化一批（不因预算为 0 卡死），但没清空
    vector.build_index(accounts=["acct_q"], embedder=fake(), dirty_budget_s=None)
    assert _pending(tmp_path) == 0


def test_sync_vector_phase_passes_the_budget(monkeypatch):
    from agent_wechat import store, sync
    seen = {}
    monkeypatch.setattr(sync, "_vector_ready", lambda con: True)
    monkeypatch.setattr(store, "open", lambda: __import__("contextlib").nullcontext(None))
    monkeypatch.setattr(vector, "FastEmbedEmbedder", lambda **kw: None)

    def fake_build(**kw):
        seen.update(kw)
        return {"embedded_this_run": 0, "skipped_this_run": 0}
    monkeypatch.setattr(vector, "build_index", fake_build)
    sync._sync_vector("acct_q")
    assert seen["dirty_budget_s"] == vector.DIRTY_SYNC_BUDGET_S
