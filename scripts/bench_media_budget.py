"""`get_message_media` 篇幅预算基准（合成索引与合成导出文件，不碰真实数据 / 微信目录）。

用 250 条已导出媒体消息 + 250 条未命中长键（`keys` 合法上限内的极端组合）构造接近/超出
预算的信封，走**真实** `usecases.message_media` 与 `mcp_server.get_message_media`，用
`cProfile` 统计预算判断时调用 `MessageMediaResult.head`（每次重算 counts/by_kind + 序列化
整份负载）的次数与耗时。
更早的逐条递减实现每一步都序列化整份负载（O(n²)，500 keys 约 248 次），上一版 0.4.0
改为二分查找（约 21 次）；当前实现按价值权重（messages 3 / unanswered 1）在多轴连续前缀间
做精确最优裁剪：先判全量，再按「留全 / 没留全」形态分区域扫描前沿，判定次数 O(size0 + size1)
（500 keys：0.6.1 约 457 次，04-A 起约 426 次）。门槛仍是 600，没有调高。

用法：

    .venv/bin/python scripts/bench_media_budget.py           # 报告次数与耗时
    .venv/bin/python scripts/bench_media_budget.py --check   # 回归门槛（调用次数上限 + 结果形状）
"""
from __future__ import annotations

import argparse
import cProfile
import pathlib
import pstats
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

from agent_wechat import artifacts, mcp_server, media, messages, private, store  # noqa: E402

ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_friend01"
TS0 = 1700000000
N_HIT = 250
N_MISS = 250
HEAD_FUNC = "head"
HEAD_FILE_SUFFIX = "usecases/media.py"


def _prepare(root: pathlib.Path) -> str:
    """建一条会话的 250 条已导出图片消息 + 250 条未命中的合法 keys；返回逗号分隔的 keys。"""
    home = root / "home"
    home.mkdir(mode=0o700)
    (home / "passphrase.json").write_text("{}", encoding="utf-8")
    wx = root / "xwechat_files"
    (wx / ACCT / "db_storage").mkdir(parents=True)
    private.HOME_DIR = home
    private.XWECHAT_FILES = wx
    store.DB_PATH = home / "index.db"
    out_root = home / "media"
    cm = messages.chat_md5(CHAT)
    rows, refs, keys = [], [], []
    for i in range(N_HIT):
        ts = TS0 + i * 60
        file_key = f"{i + 1:032x}"
        row = messages.make_row(
            account=ACCT, chat_md5=cm, chat_id=CHAT, shard="message_0.db",
            local_id=i + 1, ts=ts, msg_type=messages.TYPE_IMAGE, sender_id=CHAT,
            sender_name=None, is_self=0, content=None, media_hint=None)
        rows.append(row)
        refs.append((row["msg_key"], "image", file_key, None))
        # 导出产物按账号分目录（ADR-0004）：写在账号根下才算「已导出」
        p = media.out_path(artifacts.account_root(out_root, ACCT), cm, "image", media.month_of(ts),
                           file_key, "jpg")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
        keys.append(row["msg_key"])
    for i in range(N_MISS):
        keys.append(f"{ACCT}|{cm}|message_0.db|{100000 + i}|{TS0 + i}")
    with store.open() as con:
        store.upsert_batch(con, rows)
        store.upsert_media_refs(con, refs)
        con.commit()
    return ",".join(keys)


def _head_calls(profile: cProfile.Profile) -> int:
    stats = pstats.Stats(profile).stats
    return sum(v[1] for k, v in stats.items()
               if k[2] == HEAD_FUNC and k[0].endswith(HEAD_FILE_SUFFIX))


def _run_once(keys: str) -> tuple[int, float, dict]:
    prog = cProfile.Profile()
    prog.enable()
    try:
        out = mcp_server.get_message_media(contact=CHAT, keys=keys, account=ACCT)
    finally:
        prog.disable()
    t0 = time.perf_counter()
    mcp_server.get_message_media(contact=CHAT, keys=keys, account=ACCT)
    dt = time.perf_counter() - t0
    return _head_calls(prog), dt, out


def _args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="get_message_media 预算基准")
    ap.add_argument("--repeat", type=int, default=3, help="计时次数（默认 3）")
    ap.add_argument("--check", action="store_true",
                    help="断言输出形状合理且 head 调用次数 <= 600；失败退出码非 0")
    return ap.parse_args()


def main() -> int:
    args = _args()
    calls_list: list[int] = []
    times: list[float] = []
    out: dict = {}
    with tempfile.TemporaryDirectory(prefix="bench-media-budget-") as td:
        keys = _prepare(pathlib.Path(td))
        for _ in range(max(1, args.repeat)):
            c, dt, out = _run_once(keys)
            calls_list.append(c)
            times.append(dt)
    calls = min(calls_list)
    ms = statistics.median(times) * 1000
    print(f"合成负载：{N_HIT} 命中状态 + {N_MISS} 未命中长键（{N_HIT + N_MISS} keys，合法上限）")
    print(f"预算判断调用 head（重算信封 + 序列化整份负载）次数: {calls}"
          "（上一版二分约 21 次；更早逐条递减约 248 次；前沿扫描上界 O(size0+size1)）")
    print(f"单次调用耗时中位数: {ms:.2f} ms")
    print("结果形状: "
          f"messages={len(out.get('messages', []))}, "
          f"unanswered={len(out.get('unanswered', []))}, "
          f"truncated={out.get('truncated')}, "
          f"omitted_unanswered={out.get('omitted_unanswered')}")
    if args.check:
        ok = True
        if calls > 600:
            print(f"失败：head 调用 {calls} 次，超过门槛 600", file=sys.stderr)
            ok = False
        if not out.get("truncated") or "messages" not in out:
            print("失败：超预算负载应截断并保留 messages 前缀", file=sys.stderr)
            ok = False
        if len(out.get("messages", [])) < 1:
            print("失败：至少应保留一条命中", file=sys.stderr)
            ok = False
        if "unanswered" in out and len(out["unanswered"]) > N_MISS:
            print("失败：unanswered 不应超过输入", file=sys.stderr)
            ok = False
        if not ok:
            return 1
        print("检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
