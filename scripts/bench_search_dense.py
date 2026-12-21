"""稠密 FTS 命中检索基准（合成数据，不碰真实索引 / 微信目录）。

在临时索引造 N 条消息（每 5 条含高频词，模拟 20% 命中），比较：

- 旧路径（把 `search._FTS_DENSE` 调到极大禁用稠密短路）：普通 FTS 查询物化全部命中再排序；
- 当前实现：限量探针 + 最新消息窗口扫描 + `fts_fold` 过滤 + 按 id 回 FTS 取 snippet。

报告耗时并断言两条路径结果逐条一致。`--check` 做结果等价与耗时/规模守卫（合成小样本，
几秒内结束）。用法：

    .venv/bin/python scripts/bench_search_dense.py
    .venv/bin/python scripts/bench_search_dense.py --check
    .venv/bin/python scripts/bench_search_dense.py --rows 50000 --limit 20
"""
from __future__ import annotations

import argparse
import pathlib
import statistics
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

from agent_wechat import private, search, store  # noqa: E402
from helpers import mk_row  # noqa: E402

ACCT = "wxid_t_a1b2"
CHAT = "wxid_friend01"
HOT = "普通聊天内容"


def _args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="稠密 FTS 检索基准")
    ap.add_argument("--rows", type=int, default=20_000, help="合成消息条数（默认 20000）")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--check", action="store_true",
                    help="断言新旧路径结果一致且当前实现耗时守卫通过；失败退出码非 0")
    return ap.parse_args()


def _seed(rows: int) -> None:
    with store.open() as con:
        batch = []
        for i in range(1, rows + 1):
            content = (HOT if i % 5 == 0 else "这是一条别的话内容") + str(i)
            batch.append(mk_row(ACCT, CHAT, i, content, ts=1_700_000_000 + i))
            if len(batch) >= 2000:
                store.upsert_batch(con, batch)
                batch = []
        if batch:
            store.upsert_batch(con, batch)


def _time(fn, repeat: int) -> tuple[list[dict], float]:
    result: list[dict] = []
    times: list[float] = []
    for _ in range(max(1, repeat)):
        t0 = time.perf_counter()
        result = fn()
        times.append(time.perf_counter() - t0)
    return result, statistics.median(times) * 1000


def main() -> int:
    args = _args()
    if args.rows <= 0 or args.limit <= 0:
        print("rows 与 limit 必须为正整数", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="bench-search-dense-") as td:
        home = pathlib.Path(td) / "home"
        home.mkdir(mode=0o700)
        private.HOME_DIR = home
        store.DB_PATH = home / "index.db"
        _seed(args.rows)

        old_threshold = search._FTS_DENSE
        try:
            new, new_ms = _time(
                lambda: search.search(HOT, limit=args.limit, account=ACCT)["hits"],
                args.repeat)
            search._FTS_DENSE = 10**9          # 禁用稠密短路（旧路径）
            old, old_ms = _time(
                lambda: search.search(HOT, limit=args.limit, account=ACCT)["hits"],
                args.repeat)
        finally:
            search._FTS_DENSE = old_threshold

    same = [(h["msg_key"], h.get("snip")) for h in new] == [
        (h["msg_key"], h.get("snip")) for h in old]
    print(f"合成库 {args.rows} 行（约 20% 命中），查询「{HOT}」limit={args.limit}")
    print(f"旧路径（全量命中排序）: {old_ms:.2f} ms，命中 {len(old)} 条")
    print(f"当前实现（稠密短路）:   {new_ms:.2f} ms，命中 {len(new)} 条")
    print(f"结果逐条一致（含 snip）: {same}")
    if args.check:
        ok = True
        if not same:
            print("失败：新旧路径结果不一致", file=sys.stderr)
            ok = False
        if len(new) != min(args.limit, sum(1 for i in range(1, args.rows + 1) if i % 5 == 0)):
            print("失败：命中条数不符", file=sys.stderr)
            ok = False
        if not all("【" in (h.get("snip") or "") or len(h.get("content", "")) <= 3 for h in new):
            print("失败：高亮片段缺失", file=sys.stderr)
            ok = False
        if new_ms > 200:
            print(f"失败：当前实现 {new_ms:.2f} ms 超过 200 ms 守卫", file=sys.stderr)
            ok = False
        if not ok:
            return 1
        print("检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
