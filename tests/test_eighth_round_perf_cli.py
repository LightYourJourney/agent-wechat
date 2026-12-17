"""第八轮性能专项：CLI 冷启动惰性导入（子进程合成探针，不碰真实数据）。"""
from __future__ import annotations

import subprocess
import sys

HEAVY = ("sqlcipher3", "agent_wechat.decrypt", "agent_wechat.retrieval",
         "agent_wechat.vector", "agent_wechat.usecases", "agent_wechat.media")


def test_cli_import_does_not_load_heavy_modules():
    code = (
        "import sys, agent_wechat.cli\n"
        "print(','.join(m for m in %r if m in sys.modules))\n" % (HEAVY,))
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       timeout=30)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == ""


def test_cli_retrieval_modes_constant_and_reexport():
    from agent_wechat import cli, retrieval, retrieval_modes
    assert cli.RETRIEVAL_MODES == retrieval.MODES == retrieval_modes.MODES
    assert retrieval.MODES == ("keyword", "semantic", "hybrid")


def test_cli_help_still_works_without_wechat():
    code = "from agent_wechat.cli import main; main(['--help'])"
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       timeout=30)
    assert r.returncode == 0
    assert "retrieve" in r.stdout
