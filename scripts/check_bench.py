"""性能基准回归门槛的统一入口（`scripts/check.sh` 第 ⑥ 步）。

每个优化各有独立的合成基准脚本；本脚本按小样本 `--check` 模式依次运行它们，任一失败即
非零退出。全程临时目录 + 合成数据，不碰 `~/.agent-wechat`、微信目录或网络；单次合计几秒级。
"""
from __future__ import annotations

import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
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
        print(f"· {script}", flush=True)
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / script), *extra],
                           cwd=str(ROOT), capture_output=True, text=True)
        for line in r.stdout.splitlines():
            print("  " + line)
        if r.returncode != 0:
            failed.append(script)
            if r.stderr.strip():
                print("  " + r.stderr.strip().replace("\n", "\n  "), file=sys.stderr)
    if failed:
        print("性能门槛失败: " + ", ".join(failed), file=sys.stderr)
        return 1
    print("性能门槛全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
