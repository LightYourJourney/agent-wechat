"""`export --full` 源库删除核对（`MessageReader._source_gone`）基准。

在临时目录造一张合成 SQLite 源表（`local_id` 主键 + `create_time`），用一份合成的候选
`(local_id, ts)` 列表对比：

- **旧逐行参考**：每个候选一条 `SELECT create_time … WHERE local_id = ?`（改动前的算法）。
- **当前 `_source_gone`**：仓库里 `MessageReader._source_gone` 的实际实现。

报告两者的结果是否一致、源库查询次数与耗时。不碰真实数据目录，不发网络请求，几秒内结束。

用法（在仓库根目录）：

    .venv/bin/python scripts/bench_export_full.py            # 只报告
    .venv/bin/python scripts/bench_export_full.py --check    # 断言结果一致 + 查询次数门槛
    .venv/bin/python scripts/bench_export_full.py -n 5000 --repeat 5
"""
from __future__ import annotations

import argparse
import math
import pathlib
import sqlite3
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

# 必须在 import agent_wechat 之前：`tasks.TASKS_FILE` / `keys.CACHE_FILE` / `vector.MODEL_CACHE_DIR` 等
# 模块常量在 import 期按 AGENT_WECHAT_HOME 定值，不设就是真实 ~/.agent-wechat（下面只改得了
# `private.HOME_DIR` 与 `store.DB_PATH`）。
import atexit  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402

_AW_HOME = tempfile.mkdtemp(prefix="awbench-home-")
os.environ["AGENT_WECHAT_HOME"] = _AW_HOME
atexit.register(shutil.rmtree, _AW_HOME, ignore_errors=True)

from agent_wechat import reader  # noqa: E402

TABLE = "Msg_bench"
BASE_TS = 1_700_000_000
BATCH_LIMIT = 500          # 与 `_source_gone` 的实现分块一致，作为查询次数门槛基准


def _args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="_source_gone 批量回查基准")
    ap.add_argument("-n", type=int, default=5000, help="合成表的 local_id 行数（默认 5000）")
    ap.add_argument("--repeat", type=int, default=3, help="每种算法计时次数（取中位数）")
    ap.add_argument("--check", action="store_true",
                    help="断言结果一致且未知查询次数不超过 ceil(候选数/500)+2；失败退出码非 0")
    return ap.parse_args()


def _build_db(path: pathlib.Path, n: int) -> None:
    """建合成源表：每 97 行缺失、每 89 行 create_time 为 NULL，其余为 BASE_TS + local_id。"""
    con = sqlite3.connect(path)
    try:
        con.execute(f"CREATE TABLE {TABLE} (local_id INTEGER PRIMARY KEY, create_time INTEGER)")
        rows: list[tuple[int, int | None]] = []
        for lid in range(1, n + 1):
            if lid % 97 == 0:
                continue                    # 源表里已删除
            ct = None if lid % 89 == 0 else BASE_TS + lid
            rows.append((lid, ct))
        con.executemany(f"INSERT INTO {TABLE} (local_id, create_time) VALUES (?, ?)", rows)
        con.commit()
    finally:
        con.close()


def _candidates(n: int) -> list[tuple[int, int]]:
    """合成候选：大部分命中；部分缺失 / create_time 改写 / NULL 归一化；末尾带重复候选。"""
    out: list[tuple[int, int]] = []
    for lid in range(1, n + 1):
        if lid % 53 == 0:
            ts = BASE_TS + lid + 7          # 同号但 create_time 对不上
        elif lid % 89 == 0:
            ts = 0                          # 源表 create_time 为 NULL → 归一化成 0
        else:
            ts = BASE_TS + lid              # 命中或行缺失
        out.append((lid, ts))
    if out:
        out.append(out[0])                  # 重复候选（同块）
        out.append(out[min(BATCH_LIMIT - 1, len(out) - 1)])
    return out


class _CountingCon:
    """只代理 `execute` 并计数：`_source_gone` 只用到这个接口。"""

    __slots__ = ("_con", "queries")

    def __init__(self, con: sqlite3.Connection) -> None:
        self._con = con
        self.queries = 0

    def execute(self, sql: str, parameters: object = ()) -> sqlite3.Cursor:
        self.queries += 1
        return self._con.execute(sql, parameters)


def _ref_table_rebuilt(con: _CountingCon, table: str, local_id: int, ts: int) -> bool:
    row = con.execute(f"SELECT create_time FROM '{table}' WHERE local_id = ?",
                      (local_id,)).fetchone()
    return row is None or int(row[0] or 0) != ts


def _ref_source_gone(con: _CountingCon, table: str,
                     candidates: list[tuple[int, int]]) -> list[tuple[int, int]]:
    return [(lid, ts) for lid, ts in candidates if _ref_table_rebuilt(con, table, lid, ts)]


def _measure(db_path: pathlib.Path, candidates: list[tuple[int, int]],
             run, repeat: int) -> tuple[list[tuple[int, int]], int, float]:
    got: list[tuple[int, int]] = []
    queries = 0
    times: list[float] = []
    for _ in range(max(1, repeat)):
        con = sqlite3.connect(db_path)
        try:
            counting = _CountingCon(con)
            t0 = time.perf_counter()
            got = run(counting, iter(candidates))
            times.append(time.perf_counter() - t0)
            queries = counting.queries
        finally:
            con.close()
    return got, queries, statistics.median(times)


def main() -> int:
    args = _args()
    if args.n <= 0:
        print("n 必须为正整数", file=sys.stderr)
        return 2
    candidates = _candidates(args.n)
    mr = reader.MessageReader("bench_acct")
    with tempfile.TemporaryDirectory(prefix="bench-export-full-") as td:
        db_path = pathlib.Path(td) / "source.db"
        _build_db(db_path, args.n)

        old_gone, old_q, old_ms = _measure(
            db_path, candidates, lambda con, cands: _ref_source_gone(con, TABLE, list(cands)),
            args.repeat)
        new_gone, new_q, new_ms = _measure(
            db_path, candidates, lambda con, cands: mr._source_gone(con, TABLE, cands),
            args.repeat)

    same = old_gone == new_gone
    limit = math.ceil(len(candidates) / BATCH_LIMIT) + 2
    print(f"候选数: {len(candidates)}（合成表 {args.n} 行）")
    print(f"旧逐行参考:  查询 {old_q} 次，{old_ms * 1000:.2f} ms，标记源已删除 {len(old_gone)} 条")
    print(f"当前实现:    查询 {new_q} 次，{new_ms * 1000:.2f} ms，标记源已删除 {len(new_gone)} 条")
    print(f"结果一致: {same}；查询次数门槛: <= {limit}")

    if args.check:
        ok = True
        if not same:
            print("失败：当前实现与旧逐行参考的结果不一致", file=sys.stderr)
            ok = False
        if new_q > limit:
            print(f"失败：当前实现查询 {new_q} 次，超过门槛 {limit}", file=sys.stderr)
            ok = False
        if not ok:
            return 1
        print("检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
