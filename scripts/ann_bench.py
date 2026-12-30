"""近似近邻（usearch int8 HNSW）+ sqlite-vec 精确重排，对照 sqlite-vec 精确 KNN 的基准。

**不属于 pytest / 门禁**：合成 50 万向量要几分钟、精确 KNN 每条要上秒，只在调参或换版本时手动跑。

两种模式：

- **合成**（默认）：在一个临时数据目录里造 N 条（默认 50 万）512 维、按簇分布的随机向量写进
  `vec_messages`（float32，与生产同表结构），用**生产代码**建 ANN（`vector.build_ann_index`，int8 量化）、
  取候选（`vector._ann_candidates` / `vector._exact_candidates`）并比对。
- **真实**（`--real`）：`AGENT_WECHAT_HOME`（或 `--home`）下的 `index.db` 以**只读**方式打开
  （`mode=ro` URI），对 `--account` 的向量在内存里建 ANN 并测量。不写库、不写数据目录；ANN 文件大小
  量的是存到临时目录的副本，测完即删。查询向量默认取库里随机几条向量加一点噪声；给了 `--queries`
  （每行一句）且本地已有模型缓存时，改用真实模型嵌入这些句子（只读本地缓存，不联网）。

报告：ANN 文件大小、建索引耗时（含从 vec_messages 读向量）、载入耗时、查询延迟 p50 / p95（只量
「取候选 + 精确重排」，不含嵌入）、recall@10 / recall@50（ANN+重排的前 k 与精确 KNN 前 k 的交集比例）。
`--overfetch` 与 `--ef` 各给一组值，逐组合报告；`--connectivity` 给几个就建几次。

`--incremental N`（只限合成模式）：改量 ANN 的刷新代价——用生产代码（`vector._refresh_ann_account`）
先整份建一次并写文件，再经 `store.record_vector_changes`（与生产写向量同一条路）加 N 条新向量、
刷新一次（N 不超过主文件条数的 `ANN_DELTA_MAX_FRACTION` 时只写增量文件，超过则合并进主文件），
报告两次的耗时、文件大小，以及首次载入时 sha256 校验的耗时；跑完把这 N 条删掉、再刷新一次
（合成库保持 `-n` 条，下次可复用）。

用法（在仓库根目录）：

    .venv/bin/python scripts/ann_bench.py                          # 合成 50 万、100 条查询
    .venv/bin/python scripts/ann_bench.py -n 100000 -q 50          # 小规模试跑
    .venv/bin/python scripts/ann_bench.py --workdir /tmp/annbench --keep   # 留下合成库，下次复用
    .venv/bin/python scripts/ann_bench.py --workdir /tmp/annbench --keep --incremental 1000
    AGENT_WECHAT_HOME=<数据目录> .venv/bin/python scripts/ann_bench.py --real --account <账号目录名>
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import time


def _args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="ANN + 精确重排 vs 精确 KNN 基准")
    ap.add_argument("--real", action="store_true", help="在真实索引上只读测量（需 --account）")
    ap.add_argument("--home", help="真实模式的数据目录（默认取 AGENT_WECHAT_HOME）")
    ap.add_argument("--account", help="真实模式要测的账号目录名")
    ap.add_argument("--queries", help="真实模式：查询句子文件（每行一句，用本地模型嵌入）")
    ap.add_argument("-n", type=int, default=500_000, help="合成向量条数（默认 50 万）")
    ap.add_argument("-q", type=int, default=100, help="查询条数（默认 100）")
    ap.add_argument("--clusters", type=int, default=2000, help="合成：簇数")
    ap.add_argument("--noise", type=float, default=1.0,
                    help="合成：簇内噪声（相对簇心的标准差；1.0 时同簇两条的 cos 约 0.5）")
    ap.add_argument("--chats", type=int, default=300, help="合成：会话（分区）数")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--connectivity", type=int, nargs="+", help="HNSW 的 M（默认取生产值）")
    ap.add_argument("--overfetch", type=int, nargs="+", default=[1, 2, 4])
    ap.add_argument("--ef", type=int, nargs="+", default=[64, 128, 256])
    ap.add_argument("--workdir", help="合成库所在目录（默认临时目录）")
    ap.add_argument("--keep", action="store_true", help="跑完保留合成库")
    ap.add_argument("--json", help="另把结果写成 JSON 到这个路径")
    ap.add_argument("--incremental", type=int, metavar="N",
                    help="合成模式：量整份建 ANN 与增量补 N 条新向量的刷新耗时（不跑召回扫参）")
    return ap.parse_args()


ARGS = _args()
if ARGS.real:
    if ARGS.home:
        os.environ["AGENT_WECHAT_HOME"] = ARGS.home
    if not os.environ.get("AGENT_WECHAT_HOME") or not ARGS.account:
        sys.exit("真实模式需要 AGENT_WECHAT_HOME（或 --home）与 --account")
    WORK = pathlib.Path(tempfile.mkdtemp(prefix="annbench-"))   # 只放 ANN 副本
else:
    WORK = pathlib.Path(ARGS.workdir or tempfile.mkdtemp(prefix="annbench-"))
    WORK.mkdir(parents=True, exist_ok=True)
    os.environ["AGENT_WECHAT_HOME"] = str(WORK / "home")      # 合成库与真实数据目录隔开

# 环境变量先于 import：private.HOME_DIR 在 import 期定值
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
import numpy as np  # noqa: E402

from agent_wechat import messages, private, store, vector  # noqa: E402
from agent_wechat.scope import UNRESTRICTED  # noqa: E402

D = vector.DIM
SYN_ACCT = "bench_acct"


def _unit(a: np.ndarray) -> np.ndarray:
    return (a / np.linalg.norm(a, axis=-1, keepdims=True)).astype(np.float32)


def _synthetic() -> tuple[sqlite3.Connection, str, np.ndarray | None]:
    rng = np.random.default_rng(ARGS.seed)
    centroids = rng.standard_normal((ARGS.clusters, D)).astype(np.float32)

    def sample(n: int) -> np.ndarray:
        idx = rng.integers(ARGS.clusters, size=n)
        return _unit(centroids[idx] + ARGS.noise * rng.standard_normal((n, D)).astype(np.float32))

    con = vector.connect()
    have = con.execute("SELECT count(*) FROM vec_messages").fetchone()[0]
    if have != ARGS.n:
        print(f"造合成库：{ARGS.n} 条 × {D} 维，{ARGS.clusters} 簇，{ARGS.chats} 个会话 …", flush=True)
        con.executescript(store.VECTOR_DROP)
        con.executescript(store.VECTOR_SCHEMA)
        t = time.perf_counter()
        for s in range(0, ARGS.n, 10_000):
            b = min(10_000, ARGS.n - s)
            v = sample(b)
            con.executemany(
                "INSERT INTO vec_messages(msg_rowid, embedding, acct_chat, account, ts, preview) "
                "VALUES (?,?,?,?,?,?)",
                [(s + i + 1, v[i].tobytes(),
                  messages.acct_chat(SYN_ACCT, f"{(s + i) % ARGS.chats:032x}"), SYN_ACCT, s + i, "")
                 for i in range(b)])
            con.commit()
        print(f"  写入 {time.perf_counter() - t:.1f}s", flush=True)
    else:
        print(f"复用合成库：{WORK}（{have} 条）", flush=True)
    return con, SYN_ACCT, sample(ARGS.q)


def _real() -> tuple[sqlite3.Connection, str, np.ndarray | None]:
    db = store.DB_PATH
    if not db.exists():
        sys.exit(f"没有索引库：{db}")
    con = sqlite3.connect(private.sqlite_ro_uri(db), uri=True)     # 只读：任何写都会报错
    con.row_factory = sqlite3.Row
    con.enable_load_extension(True)
    vector._sqlite_vec().load(con)
    con.enable_load_extension(False)
    acct = ARGS.account
    if ARGS.queries:
        texts = [t.strip() for t in pathlib.Path(ARGS.queries).read_text("utf-8").splitlines()
                 if t.strip()][:ARGS.q]
        emb = vector.FastEmbedEmbedder(local_files_only=True)
        return con, acct, _unit(np.array([emb.embed_query(vector.query_text(t)) for t in texts],
                                         dtype=np.float32))
    return con, acct, None          # 建好 ANN 之后再从库里抽


def _sample_stored(con: sqlite3.Connection, keys: np.ndarray) -> np.ndarray:
    rng = np.random.default_rng(ARGS.seed)
    pick = [int(k) for k in rng.choice(keys, size=min(ARGS.q, len(keys)), replace=False)]
    rows = dict(con.execute(
        f"SELECT msg_rowid, embedding FROM vec_messages WHERE msg_rowid IN ({','.join('?' * len(pick))})",
        pick).fetchall())
    v = np.array([np.frombuffer(rows[k], dtype=np.float32) for k in pick if k in rows])
    return _unit(v + (0.6 / np.sqrt(D)) * rng.standard_normal(v.shape).astype(np.float32))


def _pct(xs: list[float], p: float) -> float:
    return float(np.percentile(np.array(xs) * 1000, p))


def _timed(fn) -> float:
    t = time.perf_counter()
    fn()
    return time.perf_counter() - t


def _incremental(con: sqlite3.Connection, acct: str) -> dict:
    """整份建 vs 增量补 `ARGS.incremental` 条：都走生产的 `_refresh_ann_account`。"""
    from agent_wechat import store
    n_new = ARGS.incremental
    vector.drop_ann(acct)
    con.execute("DELETE FROM vector_ann")
    con.commit()
    total = con.execute("SELECT count(*) FROM vec_messages").fetchone()[0]
    counts = vector._recount_vectors(con, [acct], total)
    full_s = _timed(lambda: vector._refresh_ann_account(con, acct, counts[acct]))
    idx, meta_path = vector.ann_files(acct)
    meta = json.loads(meta_path.read_text("utf-8"))
    assert meta["mode"] == "full", meta
    size = idx.stat().st_size
    vector._ANN_VERIFIED.clear()
    hash_s = _timed(lambda: vector._file_sha256(idx))
    base = con.execute("SELECT COALESCE(max(msg_rowid), 0) FROM vec_messages").fetchone()[0]
    rng = np.random.default_rng(ARGS.seed + 1)
    v = _unit(rng.standard_normal((n_new, D)).astype(np.float32))
    ids = list(range(base + 1, base + 1 + n_new))
    con.execute("BEGIN IMMEDIATE")
    con.executemany(
        "INSERT INTO vec_messages(msg_rowid, embedding, acct_chat, account, ts, preview) "
        "VALUES (?,?,?,?,?,?)",
        [(i, v[j].tobytes(), messages.acct_chat(acct, f"{j % ARGS.chats:032x}"), acct, i, "")
         for j, i in enumerate(ids)])
    store.record_vector_changes(con, acct, "add", ids)
    con.commit()
    inc_s = _timed(lambda: vector._refresh_ann_account(con, acct, counts[acct] + n_new))
    # 增量刷新写的是增量文件（主文件不动）；N 超过 `ANN_DELTA_MAX_FRACTION` 时是一次合并
    dmeta_path = vector.ann_delta_files(acct)[1]
    if dmeta_path.exists():
        meta = json.loads(dmeta_path.read_text("utf-8"))
        assert meta["count"] == n_new, meta
    else:
        meta = json.loads(meta_path.read_text("utf-8"))
        assert meta["mode"] == "consolidated" and meta["count"] == counts[acct] + n_new, meta
    # 收尾：删掉加的这些（同样走变更日志），合成库回到 -n 条
    con.execute("BEGIN IMMEDIATE")
    con.executemany("DELETE FROM vec_messages WHERE msg_rowid = ?", [(i,) for i in ids])
    store.record_vector_changes(con, acct, "del", ids)
    con.commit()
    del_s = _timed(lambda: vector._refresh_ann_account(con, acct, counts[acct]))
    out = {"vectors": counts[acct], "new": n_new, "file_mb": round(size / 2**20, 1),
           "full_refresh_s": round(full_s, 2), "incremental_add_s": round(inc_s, 2),
           "incremental_del_s": round(del_s, 2), "sha256_s": round(hash_s, 3)}
    print(f"{counts[acct]} 条向量，ANN 文件 {size / 2**20:.1f} MB")
    print(f"  整份建 + 写文件：{full_s:.2f}s")
    print(f"  增量补 {n_new} 条 + 写文件：{inc_s:.2f}s（再删掉这 {n_new} 条：{del_s:.2f}s）")
    print(f"  首次载入的 sha256 校验：{hash_s * 1000:.0f} ms")
    return out


def main() -> int:
    if ARGS.incremental:
        if ARGS.real:
            sys.exit("--incremental 会写库，只能在合成模式下跑")
        con, acct, _ = _synthetic()
        try:
            out = {"mode": "incremental", **_incremental(con, acct)}
        finally:
            con.close()
            if not ARGS.keep:
                shutil.rmtree(WORK, ignore_errors=True)
        if ARGS.json:
            pathlib.Path(ARGS.json).write_text(json.dumps(out, ensure_ascii=False, indent=2), "utf-8")
        return 0
    con, acct, queries = _real() if ARGS.real else _synthetic()
    out: dict = {"mode": "real" if ARGS.real else "synthetic", "dim": D, "queries": None,
                 "builds": []}
    try:
        exact: dict[int, list[list[int]]] = {}
        exact_lat: dict[int, list[float]] = {}
        for m in ARGS.connectivity or [vector.ANN_CONNECTIVITY]:
            t = time.perf_counter()
            _, ann, _ = vector.build_ann_index(con, acct, connectivity=m)
            build_s = time.perf_counter() - t
            n = len(ann)
            path = WORK / f"bench-M{m}.usearch"
            ann.save(str(path))
            size = path.stat().st_size
            del ann
            t = time.perf_counter()
            from usearch.index import Index
            view = Index.restore(str(path), view=True)
            load_ms = (time.perf_counter() - t) * 1000
            if queries is None:
                queries = _sample_stored(con, view.keys)
            if not exact:            # 精确结果与 ANN 参数无关：只算一次
                print(f"精确 KNN：{len(queries)} 条查询 × k=30/150（每条要扫全账号）…", flush=True)
                for k in (30, 150):
                    exact[k], exact_lat[k] = [], []
                    for q in queries:
                        qb = q.tobytes()
                        t = time.perf_counter()
                        rows, _ = vector._exact_candidates(con, qb, k, account=acct, chat_id=None,
                                                           scope=UNRESTRICTED)
                        exact_lat[k].append(time.perf_counter() - t)
                        exact[k].append([r[0] for r in rows])
                out["queries"] = len(queries)
                out["exact"] = {f"k{k}": {"p50_ms": _pct(exact_lat[k], 50),
                                          "p95_ms": _pct(exact_lat[k], 95)} for k in (30, 150)}
                print(f"  精确 k=30  p50 {_pct(exact_lat[30], 50):8.1f} ms  p95 {_pct(exact_lat[30], 95):8.1f} ms")
                print(f"  精确 k=150 p50 {_pct(exact_lat[150], 50):8.1f} ms  p95 {_pct(exact_lat[150], 95):8.1f} ms",
                      flush=True)
            b = {"connectivity": m, "vectors": n, "build_s": round(build_s, 1),
                 "file_mb": round(size / 2**20, 1), "load_ms": round(load_ms, 1), "sweep": []}
            print(f"\nM={m}：{n} 条，建索引（含读向量）{build_s:.1f}s，文件 {size / 2**20:.1f} MB，"
                  f"载入（mmap）{load_ms:.1f} ms")
            print("  overfetch   ef  recall@10  recall@50   k=30 p50/p95 ms   k=150 p50/p95 ms")
            for of in ARGS.overfetch:
                for ef in ARGS.ef:
                    vector.ANN_OVERFETCH = of
                    view.expansion_search = ef
                    rec: dict[int, list[float]] = {}
                    lat: dict[int, list[float]] = {}
                    for k, top in ((30, 10), (150, 50)):
                        rec[top], lat[k] = [], []
                        for qi, q in enumerate(queries):
                            t = time.perf_counter()
                            rows, _ = vector._ann_candidates(con, vector.AnnSet(view), q,
                                                             q.tobytes(), k, account=acct,
                                                             scope=UNRESTRICTED)
                            lat[k].append(time.perf_counter() - t)
                            got = {r[0] for r in rows[:top]}
                            want = set(exact[k][qi][:top])
                            rec[top].append(len(got & want) / max(1, len(want)))
                    r10, r50 = float(np.mean(rec[10])), float(np.mean(rec[50]))
                    b["sweep"].append({"overfetch": of, "ef": ef, "recall10": round(r10, 4),
                                       "recall50": round(r50, 4),
                                       "k30_p50_ms": round(_pct(lat[30], 50), 1),
                                       "k30_p95_ms": round(_pct(lat[30], 95), 1),
                                       "k150_p50_ms": round(_pct(lat[150], 50), 1),
                                       "k150_p95_ms": round(_pct(lat[150], 95), 1)})
                    print(f"  {of:9d} {ef:4d}  {r10:9.4f}  {r50:9.4f}   "
                          f"{_pct(lat[30], 50):7.1f}/{_pct(lat[30], 95):7.1f}   "
                          f"{_pct(lat[150], 50):7.1f}/{_pct(lat[150], 95):7.1f}", flush=True)
            del view
            path.unlink()
            out["builds"].append(b)
    finally:
        con.close()
        if ARGS.real or not ARGS.keep:
            shutil.rmtree(WORK, ignore_errors=True)
    if ARGS.json:
        pathlib.Path(ARGS.json).write_text(json.dumps(out, ensure_ascii=False, indent=2), "utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
