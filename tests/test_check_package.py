"""`scripts/check_package.py` 的测试：门禁自己要能红。

打包门禁若只在「一切正常」时验过，它能不能挡住真问题就没人知道（`test_vulture_gate.py` 记着同类教训）。
这里**不构建、不联网**：用源码树现拼一份合规的 wheel / sdist（只是 zip / tar，不含构建后端），
先确认合规版通过，再逐项破坏——多一个 tests/ 文件、少一个模块、模块内容被改、混进数据库、
写进构建机的绝对路径、入口点写错、版本不一致——每一项都必须被点名。
真正的 `uv build` + 隔离环境冒烟由 CI 的 `package` job 与本地 `python scripts/check_package.py` 跑。
"""
from __future__ import annotations

import importlib.util
import io
import pathlib
import tarfile
import zipfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
GATE = ROOT / "scripts" / "check_package.py"


@pytest.fixture(scope="module")
def gate():
    spec = importlib.util.spec_from_file_location("check_package_under_test", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _metadata(gate, version: str) -> str:
    deps = "".join(f"Requires-Dist: {d}>=1\n" for d in gate.CORE_REQUIRES)
    return (f"Metadata-Version: 2.5\nName: agent-wechat\nVersion: {version}\n"
            f"Requires-Python: >=3.12\nProvides-Extra: semantic\n{deps}"
            "Requires-Dist: fastembed>=0.9 ; extra == 'semantic'\n\nREADME\n")


def _entry_points(gate) -> str:
    return "[console_scripts]\n" + "".join(f"{k} = {v}\n" for k, v in gate.EXPECTED_SCRIPTS.items())


def _build_wheel(gate, dest: pathlib.Path, *, version: str, mutate=None) -> pathlib.Path:
    files: dict[str, bytes] = {
        f"agent_wechat/{p.relative_to(gate.SRC).as_posix()}": p.read_bytes()
        for p in gate.SRC.rglob("*.py") if "__pycache__" not in p.parts}
    di = f"agent_wechat-{version}.dist-info"
    files[f"{di}/METADATA"] = _metadata(gate, version).encode()
    files[f"{di}/entry_points.txt"] = _entry_points(gate).encode()
    files[f"{di}/licenses/LICENSE"] = (ROOT / "LICENSE").read_bytes()
    files[f"{di}/WHEEL"] = b"Wheel-Version: 1.0\n"
    files[f"{di}/RECORD"] = b""
    if mutate:
        mutate(files)
    path = dest / f"agent_wechat-{version}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return path


def _build_sdist(gate, dest: pathlib.Path, *, version: str, mutate=None) -> pathlib.Path:
    top = f"agent_wechat-{version}"
    files: dict[str, bytes] = {f"{top}/{n}": (ROOT / n).read_bytes()
                               for n in ("pyproject.toml", "README.md", "LICENSE")}
    files[f"{top}/PKG-INFO"] = _metadata(gate, version).encode()
    files[f"{top}/.gitignore"] = b"dist/\n"
    for p in gate.SRC.rglob("*.py"):
        if "__pycache__" not in p.parts:
            files[f"{top}/src/agent_wechat/{p.relative_to(gate.SRC).as_posix()}"] = p.read_bytes()
    if mutate:
        mutate(files)
    path = dest / f"{top}.tar.gz"
    with tarfile.open(path, "w:gz") as t:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return path


def _run_contents(gate, tmp_path, *, wheel_mutate=None, sdist_mutate=None, version=None):
    version = version or gate.project_version()
    dist = tmp_path / "dist"
    dist.mkdir(exist_ok=True)
    _build_wheel(gate, dist, version=version, mutate=wheel_mutate)
    _build_sdist(gate, dist, version=version, mutate=sdist_mutate)
    rep = gate.Report()
    gate.check_contents(dist, rep)
    return rep


def test_a_wellformed_wheel_and_sdist_pass(gate, tmp_path):
    rep = _run_contents(gate, tmp_path)
    assert rep.failed == [], rep.failed


def _di(v: str) -> str:
    return f"agent_wechat-{v}.dist-info"


@pytest.mark.parametrize("label,mutate,needle", [
    ("tests/ 混进 wheel", lambda f, v: f.update({"tests/test_x.py": b"x = 1\n"}), "tests"),
    ("少一个模块", lambda f, v: f.pop("agent_wechat/store.py"), "store.py"),
    ("模块内容与源码树不同", lambda f, v: f.update({"agent_wechat/store.py": b"# tampered\n"}), "内容不同"),
    ("多一个模块", lambda f, v: f.update({"agent_wechat/extra.py": b"x = 1\n"}), "extra.py"),
    ("混进数据库", lambda f, v: f.update({"agent_wechat/index.db": b"SQLite format 3\0"}), "index.db"),
    ("混进密钥缓存", lambda f, v: f.update({"agent_wechat/passphrase.json": b"{}"}), "passphrase.json"),
    ("混进 pyc", lambda f, v: f.update({"agent_wechat/__pycache__/x.cpython-312.pyc": b"\0"}), "pyc"),
    ("写进构建机的绝对路径", lambda f, v: f.update({"agent_wechat/store.py":
                                                 f["agent_wechat/store.py"] + b"\n# " + str(ROOT).encode()}),
     "绝对路径"),
    ("入口点写错", lambda f, v: f.update({f"{_di(v)}/entry_points.txt":
                                          b"[console_scripts]\nagent-wechat = wrong:main\n"}), "入口点"),
    ("缺 LICENSE", lambda f, v: f.pop(f"{_di(v)}/licenses/LICENSE"), "LICENSE"),
    ("缺核心依赖", lambda f, v: f.update({f"{_di(v)}/METADATA": _metadata_without_pilk(v)}), "pilk"),
])
def test_each_wheel_defect_is_named(gate, tmp_path, label, mutate, needle):
    version = gate.project_version()
    rep = _run_contents(gate, tmp_path, wheel_mutate=lambda f: mutate(f, version))
    assert rep.failed, f"{label}：门禁没有报错"
    assert any(needle in line for line in rep.failed), (label, rep.failed)


def _metadata_without_pilk(v: str) -> bytes:
    return (f"Metadata-Version: 2.5\nName: agent-wechat\nVersion: {v}\nRequires-Python: >=3.12\n"
            "Provides-Extra: semantic\nRequires-Dist: mcp>=1\n\n").encode()


@pytest.mark.parametrize("label,mutate,needle", [
    ("docs/ 混进 sdist", lambda f, t: f.update({f"{t}/docs/CHANGELOG.md": b"x"}), "docs"),
    ("tests/ 混进 sdist", lambda f, t: f.update({f"{t}/tests/conftest.py": b"x"}), "tests"),
    ("本机 MCP 配置混进 sdist", lambda f, t: f.update({f"{t}/.mcp.json": b"{}"}), ".mcp.json"),
    ("sdist 少一个模块", lambda f, t: f.pop(f"{t}/src/agent_wechat/store.py"), "store.py"),
])
def test_each_sdist_defect_is_named(gate, tmp_path, label, mutate, needle):
    top = f"agent_wechat-{gate.project_version()}"
    rep = _run_contents(gate, tmp_path, sdist_mutate=lambda f: mutate(f, top))
    assert rep.failed, f"{label}：门禁没有报错"
    assert any(needle in line for line in rep.failed), (label, rep.failed)


def test_a_wheel_built_for_another_version_is_reported(gate, tmp_path):
    rep = _run_contents(gate, tmp_path, version="9.9.9")
    assert any("版本" in line or "文件名" in line for line in rep.failed), rep.failed


def test_two_wheels_in_dist_is_a_step_error_not_a_pass(gate, tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    _build_wheel(gate, dist, version="0.0.1")
    _build_wheel(gate, dist, version="0.0.2")
    _build_sdist(gate, dist, version="0.0.1")
    with pytest.raises(gate.StepError):
        gate.check_contents(dist, gate.Report())


def test_version_check_names_the_disagreeing_source(gate, monkeypatch):
    monkeypatch.setattr(gate, "lock_version", lambda: "0.0.0")
    rep = gate.Report()
    gate.check_versions(rep)
    assert any("uv.lock=0.0.0" in line for line in rep.failed), rep.failed


def test_the_three_version_sources_agree_in_the_repo(gate):
    assert gate.project_version() == gate.module_version() == gate.lock_version()


def test_expected_tools_match_the_registered_ones(gate):
    """脚本里写死的 15 个工具名与源码里真正注册的一致——否则冒烟那一步会因为这里漂了而红 / 绿。"""
    import asyncio

    from agent_wechat import mcp_server
    registered = {t.name for t in asyncio.run(mcp_server.server.list_tools())}
    assert registered == set(gate.EXPECTED_TOOLS)
