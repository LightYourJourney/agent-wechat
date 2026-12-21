"""向量索引空增量构建基准（合成数据，不碰真实数据目录）。

先构建一次空索引 / 少量消息索引，再跑一次「没有新消息、没有脏队列」的 `build_index`，统计：

- 是否还对 `vec_messages` / `vec_chunks` 执行整表 `SELECT count(*)`（vec0 上为 O(表行数)）；
- 耗时与返回值、`vector_meta.embedded` 是否正确。

旧实现每次（含空增量）都整表 count；当前实现在空增量时沿用 `vector_meta.embedded` 与
`vector_state` 维护值并跳过无意义提交。`--check` 断言 0 次整表 count 且结果不变；
需要 sqlite-vec 扩展（缺失时明确跳过，退出码 0）。

用法：

    .venv/bin/python scripts/bench_vector_incremental.py
    .venv/bin/python scripts/bench_vector_incremental.py --check
"""
from __future__ import annotations

import argparse
import pathlib
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

# 必须在 import agent_wechat 之前：`tasks.TASKS_FILE` / `keys.CACHE_FILE` / `vector.MODEL_CACHE_DIR` 等
# 模块常量在 import 期按 AGENT_WECHAT_HOME 定值，不设就是真实 ~/.agent-wechat（下面只改得了
# `private.HOME_DIR` 与 `store.DB_PATH`）。
import atexit  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402

_AW_HOME = tempfile.mkdtemp(prefix="awbench-home-")
os.environ["AGENT_WECHAT_HOME"] = _AW_HOME
atexit.register(shutil.rmtree, _AW_HOME, ignore_errors=True)

from agent_wechat import private, store, vector  # noqa: E402
from helpers import mk_row  # noqa: E402

ACCT = "wxid_t_a1b2"
CHAT = "wxid_friend01"


class FakeEmbedder:
    def embed(self, texts):
        return [[1.0] + [0.0] * (vector.DIM - 1) for _ in texts]

    def embed_query(self, text):
        return [1.0] + [0.0] * (vector.DIM - 1)


def _args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="向量索引空增量基准")
    ap.add_argument("--rows", type=int, default=200, help="合成消息条数（默认 200）")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--check", action="store_true",
                    help="断言空增量不跑整表 count 且元数据正确；失败退出码非 0")
    return ap.parse_args()


def _count_full_scans(trace: list[str]) -> int:
    return sum(1 for q in trace if "count(*)" in q.lower()
               and ("vec_messages" in q or "vec_chunks" in q))


def main() -> int:
    args = _args()
    if args.rows <= 0:
        print("rows 必须为正整数", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="bench-vector-inc-") as td:
        home = pathlib.Path(td) / "home"
        home.mkdir(mode=0o700)
        private.HOME_DIR = home
        store.DB_PATH = home / "index.db"
        vector.MODEL_CACHE_DIR = home / "models"
        with store.open() as con:
            store.upsert_batch(con, [
                mk_row(ACCT, CHAT, i, f"用于向量构建的合成消息内容 {i}", ts=1_700_000_000 + i)
                for i in range(1, args.rows + 1)])
        try:
            first = vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
        except Exception as exc:  # noqa: BLE001
            if "sqlite-vec" in str(exc) or "enable_load_extension" in str(exc):
                print(f"跳过：sqlite-vec 扩展不可用（{exc}）")
                return 0
            raise

        trace: list[str] = []
        real_connect = vector.connect

        def traced_connect():
            con = real_connect()
            con.set_trace_callback(trace.append)
            return con

        vector.connect = traced_connect
        times: list[float] = []
        try:
            for _ in range(max(1, args.repeat)):
                trace.clear()
                t0 = time.perf_counter()
                second = vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
                times.append(time.perf_counter() - t0)
        finally:
            vector.connect = real_connect
        scans = _count_full_scans(trace)
        with vector.connect() as con:
            meta = vector._meta(con)
            embedded = int(meta["embedded"]) if meta is not None else None
        import statistics
        med = statistics.median(times) * 1000
        print(f"首次构建嵌入 {first['embedded_this_run']} 条；空增量返回 {second}")
        print(f"空增量 vec0 整表 count 次数: {scans}（旧实现每次 2 次）")
        print(f"空增量耗时中位数: {med:.2f} ms；vector_meta.embedded={embedded}")
        if args.check:
            ok = True
            if second != {"embedded_this_run": 0, "skipped_this_run": 0}:
                print("失败：空增量返回值异常", file=sys.stderr)
                ok = False
            if scans != 0:
                print(f"失败：空增量仍执行了 {scans} 次整表 count", file=sys.stderr)
                ok = False
            if embedded != first["embedded_this_run"]:
                print("失败：vector_meta.embedded 与首次构建结果不一致", file=sys.stderr)
                ok = False
            if not ok:
                return 1
            print("检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
