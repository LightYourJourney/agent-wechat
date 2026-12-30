"""嵌入运行时 onnxruntime 的官方包默认开着遥测：一载入就在用户的 `~/Library/Application Support` 下建设备标识与
待发队列，再经 HTTPS 发给微软。SECURITY 承诺嵌入与检索不联网，所以载入它之前必须先关掉。

两条都在一次性的 HOME 里、断网的沙箱里跑：遥测真的起来了也发不出去。
"""
import importlib.util
import os
import pathlib
import re
import subprocess
import sys

import pytest

import agent_wechat

SANDBOX = "/usr/bin/sandbox-exec"
SRC = pathlib.Path(agent_wechat.__file__).parents[1]

_needs_runtime = pytest.mark.skipif(
    importlib.util.find_spec("onnxruntime") is None or not os.access(SANDBOX, os.X_OK),
    reason="需要可选安装项 [semantic]（onnxruntime）与断网用的 sandbox-exec")

_LISTING = """
import os, pathlib, time
time.sleep(0.5)
home = pathlib.Path(os.environ["HOME"])
print(sorted(p.name for p in home.rglob("*") if p.is_file()))
"""


def _files_left_in_home(tmp_path: pathlib.Path, code: str) -> str:
    home = tmp_path / "userhome"
    home.mkdir()
    # 环境从零给：onnxruntime 认得出 CI 的环境变量；PATH 里没有 tmutil，不去改系统状态
    env = {"HOME": str(home), "PATH": str(tmp_path / "nobin"), "PYTHONPATH": str(SRC),
           "AGENT_WECHAT_HOME": str(tmp_path / "aw")}
    r = subprocess.run(
        [SANDBOX, "-p", "(version 1)(allow default)(deny network*)", sys.executable, "-c",
         code + _LISTING],
        env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]
    return r.stdout.strip().splitlines()[-1]


def test_only_one_place_loads_the_runtime():
    """关遥测要赶在载入之前，所以载入只许有一处（`vector._text_embedding`）。"""
    loads = re.compile(r"\s*(from|import)\s+(fastembed|onnxruntime)\b")
    hits = [f"{p.name}:{n}" for p in sorted((SRC / "agent_wechat").rglob("*.py"))
            for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if loads.match(line)]
    assert len(hits) == 1 and hits[0].startswith("vector.py:"), hits


@_needs_runtime
def test_loading_the_embedder_starts_no_telemetry(tmp_path):
    out = _files_left_in_home(tmp_path, """
from agent_wechat import errors, vector
try:
    vector.FastEmbedEmbedder(local_files_only=True).embed(["预热"])
except errors.VectorError:
    pass                      # 临时目录里没有模型：载入运行时之后才失败
import sys
assert "onnxruntime" in sys.modules
""")
    assert out == "[]", f"载入嵌入运行时在用户目录里留下了：{out}"


@_needs_runtime
def test_the_runtime_does_start_telemetry_by_default(tmp_path):
    """正对照：不关就真的会建。哪天它不建了或换了地方，这条先红，上面那条才不会变成空转。"""
    assert "deviceid" in _files_left_in_home(tmp_path, "import onnxruntime\n")
