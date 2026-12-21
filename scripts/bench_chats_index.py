"""会话选择器 `store.chats_in_index` 聚合基准（合成数据，不碰真实索引 / 微信目录）。

在临时索引造 N 条消息、多个会话与 display_names，比较：

- 旧路径：不建 `idx_msg_chat_md5` 覆盖索引时的 `GROUP BY chat_md5` 聚合；
- 当前实现：带覆盖索引 `messages(account, chat_md5, chat_id, ts)` 的同一查询。

断言两条路径返回结果逐条一致。`--check` 做等价性与执行计划/耗时守卫，合成小样本几秒内结束。

用法：

    .venv/bin/python scripts/bench_chats_index.py
    .venv/bin/python scripts/bench_chats_index.py --check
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

from agent_wechat import private, store  # noqa: E402
from helpers import mk_row  # noqa: E402

ACCT = "wxid_t_a1b2"


def _args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="chats_in_index 聚合基准")
    ap.add_argument("--rows", type=int, default=20_000, help="合成消息条数（默认 20000）")
    ap.add_argument("--chats", type=int, default=100, help="会话数（默认 100）")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--check", action="store_true",
                    help="断言新旧结果一致、执行计划命中覆盖索引且耗时守卫通过；失败退出码非 0")
    return ap.parse_args()


def _seed(rows: int, chats: int) -> None:
    with store.open() as con:
        batch = []
        for i in range(1, rows + 1):
            chat = f"wxid_friend{i % chats:03d}"
            batch.append(mk_row(ACCT, chat, i, f"消息内容 {i} 普通聊天", ts=1_700_000_000 + i))
            if len(batch) >= 2000:
                store.upsert_batch(con, batch)
                batch = []
        if batch:
            store.upsert_batch(con, batch)
        for c in range(chats):
            con.execute(
                "INSERT OR REPLACE INTO display_names(account, chat_id, member_key, display_name) "
                "VALUES (?,?,?,?)",
                (ACCT, f"wxid_friend{c:03d}", f"wxid_friend{c:03d}", f"好友{c}"))


def _median(con, repeat: int) -> tuple[list[dict], float]:
    out: list[dict] = []
    times: list[float] = []
    for _ in range(max(1, repeat)):
        t0 = time.perf_counter()
        out = store.chats_in_index(con, ACCT, limit=50)
        times.append(time.perf_counter() - t0)
    return out, statistics.median(times) * 1000


def main() -> int:
    args = _args()
    if args.rows <= 0 or args.chats <= 0:
        print("rows 与 chats 必须为正整数", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="bench-chats-index-") as td:
        home = pathlib.Path(td) / "home"
        home.mkdir(mode=0o700)
        private.HOME_DIR = home
        store.DB_PATH = home / "index.db"
        _seed(args.rows, args.chats)
        with store.open() as con:
            plan = [tuple(r) for r in con.execute(
                "EXPLAIN QUERY PLAN SELECT account, chat_md5, count(*) FROM messages "
                "WHERE account = ? GROUP BY chat_md5 ORDER BY max(ts) DESC LIMIT 50", (ACCT,))]
            new_rows, new_ms = _median(con, args.repeat)
            con.execute("DROP INDEX IF EXISTS idx_msg_chat_md5")
            old_rows, old_ms = _median(con, args.repeat)
            con.execute("CREATE INDEX IF NOT EXISTS idx_msg_chat_md5 "
                        "ON messages(account, chat_md5, chat_id, ts)")
    same = new_rows == old_rows
    print(f"合成库 {args.rows} 行 / {args.chats} 个会话")
    print(f"旧路径（无覆盖索引）: {old_ms:.2f} ms，返回 {len(old_rows)} 个会话")
    print(f"当前实现（覆盖索引）: {new_ms:.2f} ms，返回 {len(new_rows)} 个会话")
    print(f"结果逐条一致: {same}")
    print(f"执行计划: {plan}")
    if args.check:
        ok = True
        if not same:
            print("失败：新旧路径结果不一致", file=sys.stderr)
            ok = False
        if not any("idx_msg_chat_md5" in str(x) for x in plan):
            print("失败：聚合查询未走覆盖索引 idx_msg_chat_md5", file=sys.stderr)
            ok = False
        if new_ms > 300:
            print(f"失败：当前实现 {new_ms:.2f} ms 超过 300 ms 守卫", file=sys.stderr)
            ok = False
        if not ok:
            return 1
        print("检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
