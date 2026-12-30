"""第十轮 code review 收尾：近似索引（ANN）改为「主文件 + 小增量 + 墓碑」，合并时把被删 / 被重嵌
向量空出来的槽位清零。

主文件只在合并（或整份重建）时重写，平时只读 mmap；增量刷新只写小增量文件，不再把整份主文件
载入内存、改、存、重算 sha256。与 test_semantic_search_ann.py 同一套夹具（真实 sqlite-vec + 真实
usearch + 假 embedder，全在 tmp）。
"""
from __future__ import annotations

import bisect
import functools
import hashlib
import json
import math
import os
import random
import time

import pytest

from agent_wechat import errors, messages, purge, store, vector
from agent_wechat.scope import ReadScope

from helpers import mk_row, requires_usearch
from test_semantic_search_ann import (ACCT, CHAT_A, CHAT_B, N_ANN, T0, T1,  # noqa: F401
                                    MapEmbedder, _ann_meta, _ann_notes, _exact, _seed,
                                    _state_token, ann_calls, ann_env, env)

# 整个文件测的都是 usearch 近似索引的增量 / 墓碑 / 合并；numpy 随 [semantic] 才装，所以在用到的
# 函数里再导入——模块本身要能在基础安装里被导入（test_forward_chunks 从这里取 full_builds）。
pytestmark = requires_usearch


def _sha(p) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _delta_meta(acct=ACCT) -> dict:
    return json.loads(vector.ann_delta_files(acct)[1].read_text())


def _add(ann_env, lid: int, text: str):
    store.upsert_batch(ann_env.con, [mk_row(ACCT, CHAT_A, lid, text, ts=T1 + lid)])
    vector.build_index(embedder=ann_env.emb)


def _first_ids(con, n: int) -> list:
    return con.execute("SELECT id, account, msg_key, content FROM messages WHERE account=? "
                       "ORDER BY id LIMIT ?", (ACCT, n)).fetchall()


def _rewrite(con, key: str, text: str) -> None:
    """改写一条消息的正文（触发器投递 content 重嵌）。"""
    cols = messages.ROW_COLUMNS
    row = con.execute(f"SELECT {messages.column_list(*cols)} FROM messages WHERE msg_key=?",
                      (key,)).fetchone()
    store.upsert_batch(con, [{**dict(zip(cols, row)), "content": text}])


def _main_i8(key: int) -> bytes:
    """主文件里某个 rowid 的 int8 量化向量（usearch 存进文件的就是这 512 字节）。"""
    import numpy as np
    from usearch.index import Index
    ix = Index.restore(str(vector.ann_files(ACCT)[0]), view=True)
    v = ix.get(key)
    assert v is not None and v.dtype == np.int8
    return v.tobytes()


@pytest.fixture()
def full_builds(monkeypatch):
    built: list[str] = []
    real = vector.build_ann_index

    def spy(con, acct, **kw):
        built.append(acct)
        return real(con, acct, **kw)
    monkeypatch.setattr(vector, "build_ann_index", spy)
    return built


@pytest.fixture()
def restores(monkeypatch):
    """记下每次 `Index.restore` 的 view 参数：False = 整份读进内存。"""
    from usearch.index import Index
    seen: list[bool] = []
    real = Index.restore

    def spy(path, view=False, **kw):
        seen.append(view)
        return real(path, view=view, **kw)
    monkeypatch.setattr(Index, "restore", staticmethod(spy))
    return seen


# ================================================================ 1. 增量刷新只写增量文件

def test_incremental_refresh_writes_a_delta_and_leaves_the_main_file_untouched(ann_env, full_builds,
                                                                              ann_calls):
    idx, meta_path = vector.ann_files(ACCT)
    main_sha, main_meta = _sha(idx), _ann_meta()
    _add(ann_env, 600, "新来的一句增量消息")
    assert full_builds == []
    assert _sha(idx) == main_sha and _ann_meta() == main_meta, "主文件与它的元数据都不许动"
    didx, _ = vector.ann_delta_files(ACCT)
    d = _delta_meta()
    new_id = ann_env.con.execute("SELECT max(id) FROM messages").fetchone()[0]
    assert d["count"] == 1 and d["tombstones"] == [new_id]
    assert d["sha256"] == _sha(didx) and d["bytes"] == didx.stat().st_size
    assert d["base_gen"] == main_meta["gen"] and d["token"] == _state_token(ann_env.con)
    res = vector.semantic_search("新来的一句增量消息", account=ACCT, embedder=ann_env.emb)
    assert ann_calls and "degraded" not in res
    assert res["hits"][0]["content"] == "新来的一句增量消息"


def test_incremental_refresh_does_not_load_the_main_index_into_memory(ann_env, full_builds, restores):
    _add(ann_env, 601, "又一条增量")
    assert full_builds == []
    assert False not in restores, "增量刷新只许以 mmap（view）打开主文件"


def test_tombstoned_main_rows_never_come_back_from_the_candidates(ann_env, full_builds):
    """删掉的与重嵌过的行，主文件里还留着旧向量：查询时按墓碑丢掉，重嵌的那条从增量里取新向量。"""
    import numpy as np
    con = ann_env.con
    gone, changed = _first_ids(con, 2)
    vector._delete_vec(con, gone)
    con.commit()
    _rewrite(con, changed["msg_key"], "重嵌之后的新正文")
    vector.build_index(embedder=ann_env.emb)
    assert full_builds == []
    # 另有被改写那条的后继（上文前缀变了）跟着重嵌，也在墓碑里
    assert {gone["id"], changed["id"]} <= set(_delta_meta()["tombstones"])
    ann, note = vector._ann_for(con, ACCT, N_ANN)
    assert note is None
    q = np.asarray(ann_env.emb.embed_query(vector.query_text(gone["content"])), dtype=np.float32)
    keys = [k for found, _ in ann.candidates(q, 10 ** 6) for k in found]
    assert gone["id"] not in keys
    assert keys.count(changed["id"]) == 1, "重嵌的那条只该从增量里出来一次"
    res = vector.semantic_search("重嵌之后的新正文", account=ACCT, embedder=ann_env.emb)
    assert res["hits"][0]["content"] == "重嵌之后的新正文" and "degraded" not in res


@pytest.mark.parametrize("damage", ["sha", "count", "base_gen"])
def test_bad_delta_falls_back_to_exact_search_then_a_full_rebuild(ann_env, full_builds, damage):
    _add(ann_env, 602, "增量里的一条")
    didx, dmeta_path = vector.ann_delta_files(ACCT)
    if damage == "sha":
        data = bytearray(didx.read_bytes())
        data[-8] ^= 0xFF
        didx.write_bytes(bytes(data))
    else:
        d = _delta_meta()
        d[damage] = 99 if damage == "count" else "别的主文件"
        dmeta_path.write_text(json.dumps(d))
    vector._ANN_VERIFIED.clear()
    res = vector.semantic_search("增量里的一条", account=ACCT, embedder=ann_env.emb)
    assert _ann_notes(res), "坏增量不许用"
    assert res["hits"][0]["content"] == "增量里的一条"
    vector.build_index(embedder=ann_env.emb)
    assert full_builds == [ACCT]
    assert not didx.exists() and not dmeta_path.exists()
    assert _ann_meta()["count"] == N_ANN + 1


def test_change_log_is_trimmed_after_a_delta_refresh(ann_env):
    _add(ann_env, 603, "裁日志")
    seq = _delta_meta()["seq"]
    left = ann_env.con.execute("SELECT count(*) FROM vector_changes WHERE account=? AND seq<=?",
                               (ACCT, seq)).fetchone()[0]
    assert left == 0


def test_successive_refreshes_accumulate_tombstones(ann_env, full_builds):
    _add(ann_env, 604, "第一轮")
    _add(ann_env, 605, "第二轮")
    assert full_builds == []
    d = _delta_meta()
    assert d["count"] == 2 and len(d["tombstones"]) == 2


# ================================================================ 2. 合并：触发条件

def test_consolidation_when_changes_exceed_the_delta_fraction(ann_env, full_builds, monkeypatch):
    monkeypatch.setattr(vector, "ANN_DELTA_MAX_FRACTION", 0.01)
    idx, _ = vector.ann_files(ACCT)
    _add(ann_env, 606, "超过增量上限的一条")
    assert full_builds == [], "两成以内就地合并，不整份重建"
    didx, dmeta = vector.ann_delta_files(ACCT)
    assert not didx.exists() and not dmeta.exists()
    meta = _ann_meta()
    assert meta["mode"] == "consolidated" and meta["count"] == N_ANN + 1
    assert meta["sha256"] == _sha(idx) and meta["token"] == _state_token(ann_env.con)


def test_first_build_of_a_new_day_consolidates_even_without_changes(ann_env, full_builds):
    _add(ann_env, 607, "昨天的增量")
    _, meta_path = vector.ann_files(ACCT)
    meta = _ann_meta()
    meta["built_at"] = int(time.time()) - 2 * 86400               # 主文件是前天合并的
    meta_path.write_text(json.dumps(meta))
    vector.build_index(embedder=ann_env.emb)                      # 这一轮没有任何向量变化
    assert full_builds == []
    assert not vector.ann_delta_files(ACCT)[1].exists()
    assert _ann_meta()["mode"] == "consolidated" and _ann_meta()["count"] == N_ANN + 1


def test_same_day_build_without_changes_keeps_the_delta(ann_env, full_builds):
    _add(ann_env, 608, "今天的增量")
    before = _delta_meta()
    vector.build_index(embedder=ann_env.emb)
    assert _delta_meta() == before and full_builds == []


def test_too_many_changes_still_fall_back_to_a_full_rebuild(ann_env, full_builds, monkeypatch):
    monkeypatch.setattr(vector, "ANN_INCREMENTAL_MAX_FRACTION", 0.01)
    _add(ann_env, 609, "超出比例的一条")
    assert full_builds == [ACCT]
    assert _ann_meta()["mode"] == "full" and not vector.ann_delta_files(ACCT)[1].exists()


# ================================================================ 3. 合并时清零被删的槽位

def test_consolidation_scrubs_removed_vectors_from_the_main_file(ann_env, full_builds, monkeypatch):
    """usearch 的 remove 只打删除标记：槽位进空闲表、内容原样留在文件里，之后的 add 才复用。被删 /
    被重嵌消息的 int8 向量是被删内容的派生物，合并时必须写成零向量再删掉。"""
    con = ann_env.con
    gone, changed = _first_ids(con, 2)
    old_gone, old_changed = _main_i8(gone["id"]), _main_i8(changed["id"])
    vector._delete_vec(con, gone)
    con.commit()
    _rewrite(con, changed["msg_key"], "重嵌之后的正文")
    monkeypatch.setattr(vector, "ANN_DELTA_MAX_FRACTION", 0.0)    # 这一轮就合并
    vector.build_index(embedder=ann_env.emb)
    assert full_builds == [] and _ann_meta()["mode"] == "consolidated"
    data = vector.ann_files(ACCT)[0].read_bytes()
    assert old_gone not in data, "被删消息的量化向量还留在主文件里"
    assert old_changed not in data, "被重嵌消息的旧量化向量还留在主文件里"
    assert _main_i8(changed["id"]) != old_changed
    res = vector.semantic_search("重嵌之后的正文", account=ACCT, embedder=ann_env.emb)
    assert res["hits"][0]["content"] == "重嵌之后的正文" and "degraded" not in res


def test_usearch_remove_alone_leaves_the_bytes(tmp_path):
    """前提的实测：只 remove 不清零，被删向量的字节原样在保存的文件里（usearch 2.x）；清零后不在。"""
    import numpy as np
    from usearch.index import Index
    rng = np.random.default_rng(1)
    x = rng.standard_normal((300, vector.DIM)).astype(np.float32)
    ix = Index(ndim=vector.DIM, metric="cos", dtype="i8")
    ix.add(np.arange(1, 301, dtype=np.uint64), x)
    pat = ix.get(7).tobytes()
    ix.remove(7)
    ix.save(str(tmp_path / "plain"))
    assert pat in (tmp_path / "plain").read_bytes()
    assert vector._scrub_free_slots(ix) is True
    ix.save(str(tmp_path / "scrubbed"))
    assert pat not in (tmp_path / "scrubbed").read_bytes()
    assert len(ix) == 299 and 7 not in ix


def test_unverifiable_scrub_falls_back_to_a_full_rebuild(ann_env, full_builds, monkeypatch):
    monkeypatch.setattr(vector, "ANN_DELTA_MAX_FRACTION", 0.0)
    monkeypatch.setattr(vector, "_scrub_free_slots", lambda index: False)
    con = ann_env.con
    gone = _first_ids(con, 1)[0]
    vector._delete_vec(con, gone)
    con.commit()
    vector.build_index(embedder=ann_env.emb)
    assert full_builds == [ACCT] and _ann_meta()["mode"] == "full"
    assert _ann_meta()["count"] == N_ANN - 1


# ================================================================ 4. purge 与残留核查

def test_purge_chat_removes_delta_files_and_passes_the_residue_check(ann_env):
    _add(ann_env, 610, "purge 之前的增量")
    didx, dmeta = vector.ann_delta_files(ACCT)
    assert didx.exists() and dmeta.exists()
    ann_env.con.close()
    p = purge.plan_chat([{"account": ACCT, "chat_id": CHAT_A}])
    purge.execute_chat(p)
    assert not didx.exists() and not dmeta.exists()
    assert not [x for x in purge.verify_chat(p).leftover if "近似索引" in x]
    didx.write_bytes(b"stale delta")                              # 晚一步写回的增量：核查要报
    assert [x for x in purge.verify_chat(p).leftover if "近似索引" in x]


@pytest.mark.parametrize("dropped", [True, False], ids=["file_dropped", "file_stuck"])
def test_purge_chat_clears_the_old_vectors_of_a_revoked_chat(ann_env, monkeypatch, dropped):
    """会话里嵌入过的消息都撤回了：现存向量是 0，主文件里还有它们作废了的量化向量，只靠墓碑挡着。
    按「没删到向量」放过的话，要等下一次合并才清，核查却报干净。"""
    con = ann_env.con
    solo = "wxid_friend01"
    store.upsert_batch(con, [mk_row(ACCT, solo, 1, "这一句后来撤回了", ts=T1)])
    vector.drop_ann(ACCT)
    vector.build_index(embedder=ann_env.emb)
    main = vector.ann_files(ACCT)[0]
    secret = _main_i8(con.execute("SELECT id FROM messages WHERE chat_id=?", (solo,)).fetchone()[0])
    store.upsert_batch(con, [mk_row(ACCT, solo, 1, "对方撤回了一条消息", ts=T1, msg_type=10000)])
    vector.build_index(embedder=ann_env.emb)                     # 只写增量，不合并
    assert secret in main.read_bytes() and vector.ann_residue(con, ACCT) == []
    assert store.chat_row_counts(con, ACCT, solo)["vectors"] == 0
    con.close()

    p = purge.plan_chat([{"account": ACCT, "chat_id": "wxid_friend02"}])
    purge.execute_chat(p)
    assert secret in main.read_bytes(), "正对照：销毁别的会话不动这份文件"

    if not dropped:
        monkeypatch.setattr(vector, "drop_ann", lambda _acct: None)
    p = purge.plan_chat([{"account": ACCT, "chat_id": solo}])
    purge.execute_chat(p)
    left = [x for x in purge.verify_chat(p).leftover if "近似索引" in x]
    assert main.exists() is not dropped and bool(left) is not dropped, left


@pytest.mark.parametrize("how", ["locked", "unplugged"])
def test_the_residue_check_does_not_pass_a_vector_directory_it_cannot_see(ann_env, tmp_path, how):
    """`vector_ann/` 进不去，或者它是指到外置盘的链接、盘没插：文件没删掉，也列不出来。核查不许当成「没有残留」；
    看得见了再跑一次，要真的删掉。"""
    if how == "locked" and os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制")
    ann, disk, off = vector.ann_dir(), tmp_path / "disk_ann", tmp_path / "off"
    if how == "unplugged":
        ann.rename(disk)
        ann.symlink_to(disk, target_is_directory=True)
    files = vector._ann_all_files(ACCT)
    ann_env.con.close()
    target = [{"account": ACCT, "chat_id": CHAT_A}]
    p = purge.plan_chat(target)
    ann.chmod(0) if how == "locked" else disk.rename(off)
    try:
        purge.execute_chat(p)
        with pytest.raises(errors.PurgeRefused, match="核查失败，本次结果不可信") as ei:
            purge.verify_chat(p)
        assert str(ann) in str(ei.value)
    finally:
        ann.chmod(0o700) if how == "locked" else off.rename(disk)
    assert files and all(f.exists() for f in files), "正对照：文件确实还在"
    p = purge.plan_chat(target)
    purge.execute_chat(p)
    assert not [x for x in purge.verify_chat(p).leftover if "近似索引" in x]
    assert not any(f.exists() for f in files)


@pytest.mark.parametrize("all_", [False, True])
def test_purge_index_and_all_remove_delta_files(ann_env, all_):
    _add(ann_env, 611, "增量")
    ann_env.con.close()
    p = purge.plan(frozenset() if all_ else frozenset({"index"}), all_=all_)
    purge.execute(p)
    assert not vector.ann_delta_files(ACCT)[0].exists()
    assert purge.verify(p).not_removed == ()


def test_ann_residue_keeps_a_fresh_delta_and_flags_a_stale_one(ann_env):
    _add(ann_env, 612, "增量")
    assert vector.ann_residue(ann_env.con, ACCT) == []
    vector._delete_vec(ann_env.con, _first_ids(ann_env.con, 1)[0])
    ann_env.con.commit()
    res = {p.name for p in vector.ann_residue(ann_env.con, ACCT)}
    assert {p.name for p in vector.ann_delta_files(ACCT)} <= res


# ================================================================ 5. vector-status 与残片

def test_vector_status_shows_delta_tombstones_and_last_consolidation(ann_env):
    _add(ann_env, 613, "增量")
    with store.open_readonly() as con:
        st = vector.freshness(con, None)["ann"]["accounts"][ACCT]
    assert st["state"] == "present"
    assert st["delta_vectors"] == 1 and st["tombstones"] == 1
    assert st["delta_bytes"] == vector.ann_delta_files(ACCT)[0].stat().st_size
    assert st["consolidated_at"] == _ann_meta()["built_at"]


def test_dead_delta_tmp_files_are_swept(ann_env):
    didx, dmeta = vector.ann_delta_files(ACCT)
    didx.parent.mkdir(parents=True, exist_ok=True)
    dead = 2 ** 22
    stale = [didx.with_name(f"{didx.name}.{dead}.tmp"), dmeta.with_name(f"{dmeta.name}.{dead}.1.tmp")]
    for p in stale:
        p.write_bytes(b"half")
    _add(ann_env, 614, "触发刷新")
    assert not any(p.exists() for p in stale)


def test_full_rebuild_removes_an_old_delta(ann_env, full_builds, monkeypatch):
    _add(ann_env, 615, "先有增量")
    monkeypatch.setattr(vector, "ANN_INCREMENTAL_MAX_FRACTION", 0.0)
    _add(ann_env, 616, "再整份重建")
    assert full_builds == [ACCT]
    assert not any(p.exists() for p in vector.ann_delta_files(ACCT))


# ================================================================ 6. 主文件与增量混排：各来源取到了多远
#
# 这一节要拿近似路径与精确路径逐条比对，向量得让 int8 量化不改变次序：取整数分量、模长略小于 127 的
# 4 维点——usearch 归一化后乘 127 再截断，恰好还原出这些整数，近似检索算的距离与精确距离一致。
# 图搜索本身的召回缺口（并行建图，每次不一样）也要排掉：查索引一律走暴力扫。这里钉的是两个来源怎么
# 合并，不是召回率。

_QUERY_POINT = (90, 82, 35, 3)


def _vec_of(point) -> list[float]:
    return [x / 127 for x in point] + [0.0] * (vector.DIM - len(point))


@functools.cache
def _points() -> tuple[list[float], list[tuple[int, ...]]]:
    """按到查询点的 cosine 距离升序排好的一批点（距离两两不同）。"""
    rng, r2, qn = random.Random(3), 127 * 127 - 20, math.hypot(*_QUERY_POINT)
    found: dict[float, tuple[int, ...]] = {}
    while len(found) < 20_000:
        a, b, c = (rng.randint(-127, 127) for _ in range(3))
        rest = r2 - a * a - b * b - c * c
        if rest < 0 or rest - math.isqrt(rest) ** 2 > 40:
            continue
        p = (a, b, c, math.isqrt(rest))
        dist = 1 - sum(x * y for x, y in zip(p, _QUERY_POINT)) / (math.hypot(*p) * qn)
        found.setdefault(round(dist, 5), p)
    dists = sorted(found)
    return dists, [found[d] for d in dists]


def _spread(lo: float, hi: float, n: int, taken: set) -> list[list[float]]:
    """距离大致均匀铺在 [lo, hi] 上的 `n` 个向量，由近到远；`taken` 里记已用过的点。"""
    dists, pts = _points()
    out = []
    for i in range(n):
        j = bisect.bisect_left(dists, lo + (hi - lo) * i / max(1, n - 1))
        while j in taken:
            j += 1
        taken.add(j)
        out.append(_vec_of(pts[j]))
    return out


class _Mixed:
    """主文件：`n_main` 条在默认距离上限之内的消息，「近{i}」是第 i 近的（ts 也按 i 递增，时间窗因此
    能圈出任意一段名次）。`add` 之后的消息进增量。"""

    def __init__(self, con, monkeypatch, n_main: int = 300, chats=None):
        self.con, self.taken = con, set()
        from usearch.index import Index
        real = Index.search
        monkeypatch.setattr(Index, "search",
                            lambda ix, *a, **k: real(ix, *a, **{**k, "exact": True}))
        monkeypatch.setattr(vector, "ANN_MIN_VECTORS", 40)
        # 让几十条新增 / 删除走增量而不是就地合并
        monkeypatch.setattr(vector, "ANN_DELTA_MAX_FRACTION", 1.0)
        monkeypatch.setattr(vector, "ANN_INCREMENTAL_MAX_FRACTION", 1.0)
        mapping = {"问": _vec_of(_QUERY_POINT)}
        rows = []
        for i, v in enumerate(_spread(0.02, 0.43, n_main, self.taken)):
            mapping[f"近{i}"] = v
            chat = chats(i) if chats else CHAT_A
            rows.append((chat, i + 1, f"近{i}", T0 + i))
        self.emb = _seed(con, rows, mapping)

    def add(self, tag: str, n: int, lo: float, hi: float) -> None:
        start = len(self.emb.mapping)
        rows = []
        for j, v in enumerate(_spread(lo, hi, n, self.taken)):
            self.emb.mapping[f"{tag}{j}"] = v
            rows.append(mk_row(ACCT, CHAT_A, 10_000 + start + j, f"{tag}{j}", ts=T1 + start + j))
        store.upsert_batch(self.con, rows)
        vector.build_index(embedder=self.emb)
        assert vector.ann_delta_files(ACCT)[1].exists(), "夹具前提：这一批要落在增量里"

    def search(self, **kw) -> dict:
        return vector.semantic_search("问", account=ACCT, embedder=self.emb, **kw)

    def pairs(self, **kw) -> list:
        return [(h["content"], h["distance"]) for h in self.search(**kw)["hits"]]

    def paged(self, size: int = 20, **kw) -> list:
        out: list = []
        while page := self.pairs(limit=size, offset=len(out), **kw):
            out += page
        return out


def test_unrelated_delta_rows_do_not_cut_off_main_hits(env, monkeypatch, ann_calls):
    m = _Mixed(env, monkeypatch)
    whole = _exact(monkeypatch, lambda: m.pairs(limit=400))
    assert [c for c, _ in whole] == [f"近{i}" for i in range(300)]
    # 正对照：还没有增量时与精确检索逐条相同
    assert m.pairs(limit=200) == whole[:200] and m.paged() == whole and ann_calls

    m.add("远新", 20, 0.9, 1.0)
    ann_calls.clear()
    assert m.pairs(limit=200) == whole[:200]
    assert m.paged() == whole, "翻到底要不重不漏、次序不倒"
    assert ann_calls, "确实走的是近似索引"
    # 名次在第一轮候选之外的 30 条
    window = {"after_ts": T0 + 100, "before_ts": T0 + 130}
    assert m.pairs(limit=20, **window) == whole[100:120]
    res = m.search(limit=20, **window)
    assert "degraded" not in res and "candidates_capped" not in res and "hint" not in res


def test_distances_never_go_backwards_across_batches(env, monkeypatch, ann_calls):
    m = _Mixed(env, monkeypatch)
    m.add("远新", 20, 0.9, 1.0)
    exact = _exact(monkeypatch, lambda: m.pairs(limit=400, max_distance=2))
    got = m.pairs(limit=100, max_distance=2)
    dists = [d for _, d in got]
    assert ann_calls and dists == sorted(dists) and got == exact[:100]
    assert m.paged(max_distance=2) == exact and len(exact) == 320


def test_near_delta_rows_are_merged_in_distance_order(env, monkeypatch, ann_calls):
    m = _Mixed(env, monkeypatch)
    m.add("近新", 20, 0.03, 0.42)
    exact = _exact(monkeypatch, lambda: m.pairs(limit=400))
    assert len(exact) == 320 and any(c.startswith("近新") for c, _ in exact[100:200]), "夹具前提：交错"
    assert m.pairs(limit=200) == exact[:200] and m.paged() == exact and ann_calls


def test_a_partly_fetched_delta_bounds_the_batch_too(env, monkeypatch, ann_calls):
    """增量比一轮要取的还多、又整体比主文件近：增量里还没取到的那些，要排在主文件的远处命中前面。"""
    m = _Mixed(env, monkeypatch)
    m.add("近新", 100, 0.02, 0.08)
    exact = _exact(monkeypatch, lambda: m.pairs(limit=500))
    names = [c for c, _ in exact]
    assert len(exact) == 400 and names.index("近新60") < names.index("近59"), (
        "夹具前提：增量第一轮取不到的行，比主文件第一轮取到的最远那个还近")
    assert m.pairs(limit=100) == exact[:100] and m.paged() == exact and ann_calls


@pytest.mark.parametrize("how", ["墓碑", "只从表里删"])
def test_a_source_whose_fetched_rows_are_all_gone_does_not_end_the_search(env, monkeypatch,
                                                                         ann_calls, how):
    """主文件这一轮取到的全是已删的行时，说不出它取到了多远：增量里更远的那些还不能给，要接着取。"""
    m = _Mixed(env, monkeypatch)
    m.add("远新", 20, 0.9, 1.0)
    marks = ",".join("?" * 70)
    nearest = env.execute(f"SELECT id, account FROM messages WHERE content IN ({marks})",
                          [f"近{i}" for i in range(70)]).fetchall()
    if how == "墓碑":
        for row in nearest:
            vector._delete_vec(env, row)
        env.commit()
        vector.build_index(embedder=m.emb)
        assert len(_delta_meta()["tombstones"]) == 90
    else:
        # 查询拿到索引之后行才被删的情形：索引还认为自己是新鲜的
        env.executemany("DELETE FROM vec_messages WHERE msg_rowid=?", [(r["id"],) for r in nearest])
        env.commit()
    exact = _exact(monkeypatch, lambda: m.pairs(limit=400, max_distance=2))
    assert [c for c, _ in exact[:2]] == ["近70", "近71"]
    ann_calls.clear()
    assert m.pairs(limit=20, max_distance=2) == exact[:20]
    assert len(ann_calls) > 1
    assert m.paged(max_distance=2) == exact


def test_rows_filtered_out_still_say_how_far_their_source_reached(env, monkeypatch):
    """被拒读滤掉的行一样说明主文件取到了多远：增量里比它近的当轮就给，比它远的留着。"""
    m = _Mixed(env, monkeypatch, chats=lambda i: CHAT_B if i < 60 else CHAT_A)
    m.add("近新", 3, 0.03, 0.05)
    m.add("远新", 20, 0.9, 1.0)
    ann, note = vector._ann_for(env, ACCT, 323)
    assert note is None
    qvec = vector._sqlite_vec().serialize_float32(_vec_of(_QUERY_POINT))
    rows, more = vector._ann_candidates(env, ann, _vec_of(_QUERY_POINT), qvec, 30, account=ACCT,
                                        scope=ReadScope((CHAT_B,)))
    names = [env.execute("SELECT content FROM messages WHERE id=?", (r,)).fetchone()[0]
             for r, _ in rows]
    assert names == ["近新0", "近新1", "近新2"] and more is True
