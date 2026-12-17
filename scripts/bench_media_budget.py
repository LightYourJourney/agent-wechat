"""`get_message_media` 篇幅预算基准（合成数据，不碰真实索引 / 微信目录）。

用 250 条命中状态 + 250 条未命中长键（`keys` 合法上限内的极端组合）构造接近/超出预算的
信封，统计 `get_message_media` 做预算判断时构造负载前缀（`res.head` + 序列化）的次数与耗时。
更早的逐条递减实现每一步都序列化整份负载（O(n²)，500 keys 约 248 次），上一版 0.4.0
改为二分查找（约 21 次）；当前实现按价值权重（messages 3 / unanswered 1）在多轴连续前缀间
做精确最优裁剪，两轴 Pareto 前沿扫描的判定次数 O(size0 + size1)（500 keys 约 458 次）。

用法：

    .venv/bin/python scripts/bench_media_budget.py           # 报告次数与耗时
    .venv/bin/python scripts/bench_media_budget.py --check   # 回归门槛（调用次数上限 + 结果形状）
"""
from __future__ import annotations

import argparse
import pathlib
import statistics
import sys
import tempfile
import time
from collections import Counter

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from agent_wechat import mcp_server, private, store  # noqa: E402

CHAT = "wxid_friend01"


class _State:
    def __init__(self, i: int, path: str) -> None:
        self.msg_key = f"{'a' * 24}|{i}:{1700000000 + i}"
        self.ts = 1700000000 + i
        self.kind = "image"
        self.status = "exported"
        self.path = path


class _Page:
    def __init__(self, res: "_Res", states: list[_State]) -> None:
        self._res = res
        self._states = states
        self.chat_id = res.chat_id
        self.out_dir = res.out_dir
        self.truncated = res.truncated
        self.degraded = res.degraded
        self.next_cursor = None

    @property
    def counts(self) -> dict[str, int]:
        return dict(Counter(s.kind for s in self._states))

    @property
    def by_kind(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for s in self._states:
            d = out.setdefault(s.kind, {})
            d[s.status] = d.get(s.status, 0) + 1
        return out


class _Res:
    def __init__(self, states: list[_State], unanswered: list[str]) -> None:
        self.chat_id = CHAT
        self.out_dir = "/tmp/synthetic-media-root"
        self.states = states
        self.unanswered = unanswered
        self.degraded = ()
        self.truncated = False
        self.head_calls = 0

    @property
    def counts(self) -> dict[str, int]:
        return dict(Counter(s.kind for s in self.states))

    @property
    def by_kind(self) -> dict[str, dict[str, int]]:
        return _Page(self, self.states).by_kind

    def head(self, keep: int) -> _Page:
        self.head_calls += 1
        return _Page(self, self.states[:keep])


def _payload(n_hit: int = 250, n_miss: int = 250) -> tuple[_Res, str]:
    long_path = "x" * 160
    states = [_State(i, long_path) for i in range(n_hit)]
    unanswered = [f"m{i:04d}:" + ("y" * 60) for i in range(n_miss)]
    keys = ",".join(f"k{i}" for i in range(n_hit + n_miss))
    return _Res(states, unanswered), keys


def _run_once() -> tuple[int, float, dict]:
    res, keys = _payload()
    state = {"res": res}
    def fake_message_media(contact, **kw):
        return state["res"]

    orig_media = mcp_server.usecases.message_media
    orig_check = mcp_server.usecases.check_keys_count
    mcp_server.usecases.message_media = fake_message_media
    mcp_server.usecases.check_keys_count = lambda keys, limit: None
    try:
        t0 = time.perf_counter()
        out = mcp_server.get_message_media(contact="张三", keys=keys)
        dt = time.perf_counter() - t0
    finally:
        mcp_server.usecases.message_media = orig_media
        mcp_server.usecases.check_keys_count = orig_check
    return res.head_calls, dt, out


def _args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="get_message_media 预算基准")
    ap.add_argument("--repeat", type=int, default=3, help="计时次数（默认 3）")
    ap.add_argument("--check", action="store_true",
                    help="断言输出形状合理且 序列化次数 <= 600；失败退出码非 0")
    return ap.parse_args()


def main() -> int:
    args = _args()
    calls_list: list[int] = []
    times: list[float] = []
    out: dict = {}
    with tempfile.TemporaryDirectory(prefix="bench-media-budget-") as td:
        home = pathlib.Path(td) / "home"
        home.mkdir(mode=0o700)
        private.HOME_DIR = home
        store.DB_PATH = home / "index.db"
        with store.open():
            pass                     # `@_needs_index` 需要一条空索引；全程临时目录
        for _ in range(max(1, args.repeat)):
            c, dt, out = _run_once()
            calls_list.append(c)
            times.append(dt)
    calls = min(calls_list)
    ms = statistics.median(times) * 1000
    print("合成负载：250 命中状态 + 250 未命中长键（500 keys，合法上限）")
    print(f"预算判断调用 head（序列化整份负载）次数: {calls}（上一版二分约 21 次；更早逐条递减约 248 次；前沿扫描上界 O(size0+size1)）")
    print(f"单次调用耗时中位数: {ms:.2f} ms")
    print("结果形状: "
          f"messages={len(out.get('messages', []))}, "
          f"unanswered={len(out.get('unanswered', []))}, "
          f"truncated={out.get('truncated')}, "
          f"omitted_unanswered={out.get('omitted_unanswered')}")
    if args.check:
        ok = True
        if calls > 600:
            print(f"失败：序列化 {calls} 次，超过门槛 600", file=sys.stderr)
            ok = False
        if not out.get("truncated") or "messages" not in out:
            print("失败：超预算负载应截断并保留 messages 前缀", file=sys.stderr)
            ok = False
        if len(out.get("messages", [])) < 1:
            print("失败：至少应保留一条命中", file=sys.stderr)
            ok = False
        if "unanswered" in out and len(out["unanswered"]) > 250:
            print("失败：unanswered 不应超过输入", file=sys.stderr)
            ok = False
        if not ok:
            return 1
        print("检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
