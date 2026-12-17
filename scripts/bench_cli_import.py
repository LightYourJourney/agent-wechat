"""CLI 冷启动导入基准：`import agent_wechat.cli` 的耗时与重模块加载情况。

旧实现顶层 import `decrypt`（sqlcipher3）与 `retrieval`（media/cryptography/appmsg/vector），
约 128ms CPU；现在只在具体命令里惰性加载。`--check` 断言重模块不进入 `sys.modules`
（确定性门禁）并给出耗时守卫。不碰真实数据目录，几秒内结束。

用法：

    .venv/bin/python scripts/bench_cli_import.py
    .venv/bin/python scripts/bench_cli_import.py --check
"""
from __future__ import annotations

import argparse
import json
import pathlib
import statistics
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
HEAVY = ("sqlcipher3", "agent_wechat.decrypt", "agent_wechat.retrieval",
         "agent_wechat.vector", "agent_wechat.usecases", "agent_wechat.media")
PROBE = (
    "import sys, time\n"
    "t0 = time.perf_counter()\n"
    "import agent_wechat.cli\n"
    "dt = (time.perf_counter() - t0) * 1000\n"
    "mods = sorted(m for m in sys.modules if not m.startswith('_'))\n"
    "print('BENCH:' + repr({'ms': dt, 'heavy': [m for m in %r if m in sys.modules]}))\n"
)


def _args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="CLI 导入冷启动基准")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--check", action="store_true",
                    help="断言重模块未加载且导入耗时 <= 120ms；失败退出码非 0")
    return ap.parse_args()


def _one() -> tuple[float, list[str]]:
    r = subprocess.run([sys.executable, "-c", PROBE % (HEAVY,)],
                       capture_output=True, text=True, timeout=30, cwd=str(ROOT))
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip()[:300])
    line = next(ln for ln in r.stdout.splitlines() if ln.startswith("BENCH:"))
    data = json.loads(line[len("BENCH:"):].replace("'", '"'))
    return float(data["ms"]), list(data["heavy"])


def main() -> int:
    args = _args()
    samples: list[float] = []
    heavy: list[str] = []
    for _ in range(max(1, args.repeat)):
        ms, heavy = _one()
        samples.append(ms)
    med = statistics.median(samples)
    print(f"`import agent_wechat.cli` 耗时中位数: {med:.1f} ms（旧实现约 128 ms CPU）")
    print(f"冷启动已加载的重模块: {heavy or '（无）'}")
    if args.check:
        ok = True
        if heavy:
            print(f"失败：CLI 顶层仍加载重模块 {heavy}", file=sys.stderr)
            ok = False
        if med > 120:
            print(f"失败：导入耗时 {med:.1f} ms 超过 120 ms 守卫", file=sys.stderr)
            ok = False
        if not ok:
            return 1
        print("检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
