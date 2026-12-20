"""性能基准回归门槛的统一入口（`scripts/check.sh` 第 ⑥ 步）。

每个优化各有独立的合成基准脚本；本脚本按小样本 `--check` 模式依次运行它们，任一失败即
非零退出。全程临时目录 + 合成数据，不碰 `~/.agent-wechat`、微信目录或网络；单次合计几秒级。

**两类门槛，性质不同（Phase 08）**——失败时先看是哪一类：

- **确定性门槛**：只依赖算法与数据形状，与机器快慢、负载无关；红了就是回归，不要「重跑看看」。
  结果逐条等价、调用 / 查询次数上限、执行计划是否命中索引、重模块是否进 `sys.modules`、整表 count 次数。
- **墙钟门槛**：把耗时与一个绝对毫秒数比。数值是按空闲机器上的实测留了几倍余量定的，
  **会受并行负载影响**（多个代理同时跑测试时实测过被放大数倍）。红了先在空闲机器上单独重跑
  该脚本确认；复现才是回归。**不得靠调高数值来放行**——要改就先说明实测依据。

`CASES` 的第三项把每个脚本的门槛归类（`WALL_CLOCK` 里是它的绝对耗时上限，与各脚本里的数值一致）。
"""
from __future__ import annotations

import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
# 带墙钟门槛的脚本 → 该门槛（与脚本内的数值逐字一致，只为输出与失败提示；改门槛请改脚本本身）。
# 不在表里的脚本只有确定性门槛。
WALL_CLOCK = {
    "bench_search_dense.py": "当前实现 ≤ 200 ms",
    "bench_chats_index.py": "当前实现 ≤ 300 ms",
    "bench_cli_import.py": "导入 ≤ 120 ms",
}
CASES = (
    ("bench_search_dense.py", ["--check", "--rows", "8000", "--repeat", "1"]),
    ("bench_media_budget.py", ["--check", "--repeat", "1"]),
    ("bench_export_full.py", ["--check", "-n", "2000", "--repeat", "1"]),
    ("bench_chats_index.py", ["--check", "--rows", "5000", "--chats", "50", "--repeat", "1"]),
    ("bench_vector_incremental.py", ["--check", "--rows", "100", "--repeat", "1"]),
    ("bench_cli_import.py", ["--check", "--repeat", "1"]),
)


def main() -> int:
    failed: list[str] = []
    for script, extra in CASES:
        kind = "确定性 + 墙钟（" + WALL_CLOCK[script] + "，受负载影响）" if script in WALL_CLOCK else "确定性"
        print(f"· {script}  [{kind}]", flush=True)
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / script), *extra],
                           cwd=str(ROOT), capture_output=True, text=True)
        for line in r.stdout.splitlines():
            print("  " + line)
        if r.returncode != 0:
            failed.append(script)
            if script in WALL_CLOCK:
                print(f"  （该脚本含墙钟门槛 {WALL_CLOCK[script]}：先确认失败的是哪一条——"
                      "若是耗时，请在空闲机器上单独重跑；若是结果 / 次数 / 计划，则是真回归）", file=sys.stderr)
            if r.stderr.strip():
                print("  " + r.stderr.strip().replace("\n", "\n  "), file=sys.stderr)
    if failed:
        print("性能门槛失败: " + ", ".join(failed), file=sys.stderr)
        return 1
    print("性能门槛全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
