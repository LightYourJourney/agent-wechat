"""打包与发布面的门禁（Phase 08）：版本一致性、`uv build`、包内容、隔离环境冒烟。

本地与 CI 同一入口：`python scripts/check_package.py`。需要 `uv`（构建与隔离环境都用它）；
联网只发生在「隔离环境里装 wheel 的运行时依赖」一步与「离线构建失败（缓存缺构建后端）时的重试」（本机有 uv 缓存时通常都不需要）。
**全程不碰 `~/.agent-wechat`、微信目录**：冒烟在临时目录里跑，`HOME` 与 `AGENT_WECHAT_HOME`
都指向临时目录，不起 WeChat / tmutil / lldb，也不启动常驻的 MCP 服务（只让它在 stdin 关闭时退出）。

步骤（任一失败即非零退出，并指明是哪一步、哪一条）：
  ① 版本一致性    pyproject.toml 的 version == `agent_wechat.__version__` == uv.lock 里本包的 version；
                  `uv lock --check`（锁文件没有落后于 pyproject 的依赖声明）
  ② 构建          `uv build`：sdist，再由 sdist 构建 wheel——能构建出 wheel 本身就证明 sdist 自足
  ③ 包内容        wheel / sdist 只含运行必需的文件：`src/agent_wechat/**/*.py` 一个不缺且与源码逐字节相同；
                  没有 tests / docs / spike / scripts / security / 本机状态目录 / 数据库 / 密钥形文件 /
                  构建机的绝对路径；入口点、元数据、LICENSE 齐全
  ④ 隔离安装冒烟  新建 venv 只装这份 wheel：`agent-wechat --help`、`agent-wechat-mcp` 在 stdin 关闭时干净退出、
                  `agent_wechat.mcp_server` 注册恰好那 15 个工具，且导入的是 site-packages 里的那份（不是源码树）

退出码：0 全部通过；1 有检查不通过；2 **这一步没跑起来**（缺 uv、构建本身失败）——与
`scripts/check_vulture.py` 同一约定，没跑起来不能被当成通过。

用法：
  python scripts/check_package.py                 # 全部步骤
  python scripts/check_package.py --dist DIR      # 不构建，检查 DIR 里现成的 wheel + sdist（仍做 ①③④）
  python scripts/check_package.py --skip-smoke    # 跳过 ④（不想联网装依赖时）
  python scripts/check_package.py --keep          # 保留临时目录（排查用，路径会打印出来）
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

try:
    import tomllib
except ImportError:           # Python < 3.11：这一步没跑起来，不是「通过」
    print("⚠️ 需要 Python ≥ 3.11（tomllib）；请用 .venv/bin/python 或 `uv run` 运行", file=sys.stderr)
    sys.exit(2)

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "agent_wechat"
PACKAGE = "agent_wechat"

# docs/TOOLS.md 的契约：恰好这 15 个工具。增删工具时要同步改这里（与 tests/test_tools_doc.py 同一事实）。
EXPECTED_TOOLS = frozenset({
    "get_account_status", "list_contacts", "get_recent_messages", "export_full_history",
    "get_task_status", "search_history", "search_messages", "semantic_search",
    "build_vector_index", "get_message_context", "get_message_media", "get_message_parts",
    "export_chat_media", "export_moments", "export_chat"})
EXPECTED_SCRIPTS = {"agent-wechat": "agent_wechat:main",
                    "agent-wechat-mcp": "agent_wechat.mcp_server:main"}
CORE_REQUIRES = ("mcp", "zstandard", "sqlite-vec", "cryptography", "pilk")

# 包里不许出现的路径成分 / 后缀（任一命中即失败）。sdist 另有「只许这些」的白名单。
FORBIDDEN_DIRS = frozenset({"tests", "spike", "docs", "scripts", "security", ".github", ".claude",
                            ".venv", ".omc", ".superpowers", ".remember", "skills", "__pycache__",
                            "graphify-out", ".codegraph", ".codex"})
FORBIDDEN_SUFFIXES = (".pyc", ".pyo", ".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".pem",
                      ".key", ".p12", ".log", ".csv")
FORBIDDEN_NAMES = frozenset({".DS_Store", ".env", ".mcp.json", "passphrase.json", "index.db",
                             "exclusions.db", "tasks.json", "config.toml"})
SDIST_TOP_FILES = frozenset({"PKG-INFO", "pyproject.toml", "README.md", "LICENSE", ".gitignore"})


class Report:
    def __init__(self) -> None:
        self.failed: list[str] = []

    def ok(self, msg: str) -> None:
        print(f"  ✅ {msg}")

    def fail(self, step: str, msg: str) -> None:
        print(f"  ❌ {msg}")
        self.failed.append(f"{step}：{msg}")


class StepError(Exception):
    """这一步没跑起来（退出码 2）。"""


# ───────────────────────── ① 版本一致性 ─────────────────────────

def project_version() -> str:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def module_version() -> str | None:
    """`__version__` 从源码里用 AST 读，不 import（import 会带起整个包，且读到的可能是已安装的另一份）。"""
    tree = ast.parse((SRC / "__init__.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__version__"
                                                 for t in node.targets)
                and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)):
            return node.value.value
    return None


def lock_version() -> str | None:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    for pkg in lock.get("package", []):
        if pkg.get("name") == "agent-wechat":
            return pkg.get("version")
    return None


def check_versions(rep: Report) -> None:
    print("① 版本一致性")
    versions = {"pyproject.toml": project_version(), "agent_wechat.__version__": module_version(),
                "uv.lock": lock_version()}
    if len(set(versions.values())) == 1 and None not in versions.values():
        rep.ok(f"三处版本一致：{versions['pyproject.toml']}")
    else:
        rep.fail("版本一致性", "三处版本不一致：" + "，".join(f"{k}={v}" for k, v in versions.items()))
    uv = shutil.which("uv")
    if uv is None:
        raise StepError("找不到 uv：无法核对锁文件（安装见 https://docs.astral.sh/uv/）")
    r = subprocess.run([uv, "lock", "--check", "--offline"], cwd=ROOT, capture_output=True, text=True)
    if r.returncode == 0:
        rep.ok("`uv lock --check`：uv.lock 与 pyproject.toml 的依赖声明一致")
    else:
        rep.fail("版本一致性", "uv.lock 落后于 pyproject.toml（`uv lock` 重新生成）："
                 + (r.stderr.strip() or r.stdout.strip())[-300:])


# ───────────────────────── ② 构建 ─────────────────────────

def build(out: pathlib.Path, rep: Report) -> None:
    print("② 构建（uv build：sdist → wheel）")
    uv = shutil.which("uv")
    if uv is None:
        raise StepError("找不到 uv")
    # 先离线构建（构建后端 hatchling 通常已在 uv 缓存里）：门禁不该无谓地外联；缓存缺失时才联网重试并明示
    cmd = [uv, "build", "--out-dir", str(out)]
    r = subprocess.run([*cmd, "--offline"], cwd=ROOT, capture_output=True, text=True)
    if r.returncode != 0:
        print("   离线构建失败（缓存里缺构建后端？），联网重试")
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    if r.returncode != 0:
        raise StepError("uv build 失败：\n" + (r.stdout + r.stderr)[-1500:])
    rep.ok("构建成功：" + "，".join(sorted(p.name for p in out.iterdir() if not p.name.startswith("."))))


# ───────────────────────── ③ 包内容 ─────────────────────────

def _expected_sources() -> dict[str, str]:
    """源码树里该进包的文件：{包内路径: sha256}。"""
    out = {}
    for p in sorted(SRC.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        out[f"{PACKAGE}/{p.relative_to(SRC).as_posix()}"] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _bad_members(names: list[str]) -> list[str]:
    bad = []
    for n in names:
        parts = [x for x in n.split("/") if x]
        base = parts[-1] if parts else n
        if (set(parts[:-1]) | ({base} if n.endswith("/") else set())) & FORBIDDEN_DIRS \
                or base in FORBIDDEN_NAMES or base.endswith(FORBIDDEN_SUFFIXES):
            bad.append(n)
    return bad


def _leaks(blobs: dict[str, bytes]) -> list[str]:
    """构建机的绝对路径（仓库根 / 当前用户主目录）不得写进包里的任何文件。"""
    needles = {str(ROOT).encode(), os.path.expanduser("~").encode()} - {b"/", b""}
    return [name for name, data in blobs.items() for n in needles if len(n) > 4 and n in data]


def _wheel_checks(wheel: pathlib.Path, version: str, rep: Report) -> None:
    with zipfile.ZipFile(wheel) as z:
        names = z.namelist()
        blobs = {n: z.read(n) for n in names}
    expected = _expected_sources()
    got_py = {n: hashlib.sha256(blobs[n]).hexdigest() for n in names if n.endswith(".py")}
    missing = sorted(set(expected) - set(got_py))
    extra_py = sorted(set(got_py) - set(expected))
    drift = sorted(n for n in expected if n in got_py and expected[n] != got_py[n])
    if not (missing or extra_py or drift):
        rep.ok(f"wheel 含 {len(expected)} 个 .py，与 src/ 逐字节一致")
    else:
        rep.fail("包内容", f"wheel 与源码树不一致：缺 {missing[:5]}，多 {extra_py[:5]}，内容不同 {drift[:5]}")
    dist_info = f"{PACKAGE}-{version}.dist-info"
    others = sorted(n for n in names if not n.endswith(".py") and not n.startswith(dist_info + "/"))
    if others:
        rep.fail("包内容", f"wheel 里有预期之外的非 .py 文件：{others[:8]}")
    else:
        rep.ok("wheel 只有 .py 与 dist-info（本包没有需要随包分发的数据文件）")
    tops = sorted({n.split("/")[0] for n in names})
    if tops == sorted([PACKAGE, dist_info]):
        rep.ok(f"wheel 顶层只有 {PACKAGE}/ 与 {dist_info}/（无 tests/ 等）")
    else:
        rep.fail("包内容", f"wheel 顶层条目异常：{tops}")
    if bad := _bad_members(names):
        rep.fail("包内容", f"wheel 含不该打包的文件：{bad[:8]}")
    if leaked := _leaks(blobs):
        rep.fail("包内容", f"wheel 里出现构建机的绝对路径：{leaked[:5]}")
    else:
        rep.ok("wheel 内没有构建机的绝对路径，也没有数据库 / 密钥 / 本机状态形文件")
    lic = f"{dist_info}/licenses/LICENSE"
    if lic in blobs and b"GNU GENERAL PUBLIC LICENSE" in blobs[lic]:
        rep.ok("LICENSE（GPL-3.0）随 wheel 分发")
    else:
        rep.fail("包内容", f"wheel 缺 {lic} 或内容不是 GPL")
    meta = blobs.get(f"{dist_info}/METADATA", b"").decode("utf-8", "replace")
    header = meta.split("\n\n", 1)[0]
    lines = header.splitlines()
    need = [f"Name: agent-wechat", f"Version: {version}", "Requires-Python: >=3.12",
            "Provides-Extra: semantic"]
    lacking = [x for x in need if x not in lines]
    requires = [ln.split(":", 1)[1].strip().split()[0].split(">")[0].split("=")[0].split("<")[0]
                for ln in lines if ln.startswith("Requires-Dist:")
                and "extra ==" not in ln]
    missing_deps = [d for d in CORE_REQUIRES if d not in requires]
    if lacking or missing_deps:
        rep.fail("包内容", f"METADATA 缺项：{lacking}，缺核心依赖 {missing_deps}")
    else:
        rep.ok("METADATA：名称 / 版本 / Python 下限 / 可选依赖 semantic / 核心依赖齐全")
    ep = blobs.get(f"{dist_info}/entry_points.txt", b"").decode()
    found = dict(ln.split(" = ", 1) for ln in ep.splitlines() if " = " in ln)
    if found == EXPECTED_SCRIPTS:
        rep.ok("入口点：" + "，".join(f"{k} → {v}" for k, v in found.items()))
    else:
        rep.fail("包内容", f"入口点不符：期望 {EXPECTED_SCRIPTS}，实际 {found}")


def _sdist_checks(sdist: pathlib.Path, version: str, rep: Report) -> None:
    prefix = f"{PACKAGE.replace('_', '_')}-{version}"
    with tarfile.open(sdist) as t:
        members = [m for m in t.getmembers() if m.isfile()]
        names = [m.name for m in members]
        blobs = {m.name: t.extractfile(m).read() for m in members}      # type: ignore[union-attr]
    rel = [n.split("/", 1)[1] if "/" in n else n for n in names]
    if not all(n.startswith(prefix + "/") for n in names):
        rep.fail("包内容", f"sdist 顶层目录不是 {prefix}/：{names[:3]}")
        return
    stray = sorted(r for r in rel if r not in SDIST_TOP_FILES and not r.startswith(f"src/{PACKAGE}/"))
    if stray:
        rep.fail("包内容", f"sdist 含白名单之外的文件（只许 {sorted(SDIST_TOP_FILES)} 与 src/{PACKAGE}/）：{stray[:8]}")
    else:
        rep.ok(f"sdist 只含最小面：{len(rel)} 个文件（元数据 + src/{PACKAGE}/）")
    src_py = {r for r in rel if r.endswith(".py")}
    want = {f"src/{p}" for p in _expected_sources()}
    if src_py == want:
        rep.ok("sdist 的 .py 集合与源码树相同")
    else:
        rep.fail("包内容", f"sdist 的 .py 与源码树不一致：缺 {sorted(want - src_py)[:5]}，多 {sorted(src_py - want)[:5]}")
    if bad := _bad_members(rel):
        rep.fail("包内容", f"sdist 含不该打包的文件：{bad[:8]}")
    if leaked := _leaks(blobs):
        rep.fail("包内容", f"sdist 里出现构建机的绝对路径：{leaked[:5]}")


def find_dists(dist: pathlib.Path, version: str) -> tuple[pathlib.Path, pathlib.Path]:
    wheels = sorted(dist.glob("*.whl"))
    sdists = sorted(dist.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise StepError(f"{dist} 里应当恰好一个 wheel 与一个 sdist，实际 {[p.name for p in wheels + sdists]}")
    return wheels[0], sdists[0]


def check_contents(dist: pathlib.Path, rep: Report) -> pathlib.Path:
    print("③ 包内容")
    version = project_version()
    wheel, sdist = find_dists(dist, version)
    if wheel.name != f"{PACKAGE}-{version}-py3-none-any.whl" or sdist.name != f"{PACKAGE}-{version}.tar.gz":
        rep.fail("包内容", f"产物文件名与版本 {version} 不符：{wheel.name}, {sdist.name}")
    _wheel_checks(wheel, version, rep)
    _sdist_checks(sdist, version, rep)
    return wheel


# ───────────────────────── ④ 隔离安装冒烟 ─────────────────────────

_PROBE = f"""
import asyncio, json, pathlib, sys
import agent_wechat, agent_wechat.mcp_server as m
where = pathlib.Path(agent_wechat.__file__).resolve()
tools = asyncio.run(m.server.list_tools())
print(json.dumps({{"file": str(where), "version": agent_wechat.__version__,
                  "tools": sorted(t.name for t in tools)}}))
"""


def smoke(wheel: pathlib.Path, work: pathlib.Path, rep: Report) -> None:
    import json
    print("④ 隔离环境安装冒烟")
    uv = shutil.which("uv")
    if uv is None:
        raise StepError("找不到 uv")
    venv = work / "smoke-venv"
    py = f"{sys.version_info.major}.{sys.version_info.minor}"
    for argv in ([uv, "venv", "--python", py, str(venv)],
                 [uv, "pip", "install", "--python", str(venv / "bin" / "python"), str(wheel)]):
        r = subprocess.run(argv, capture_output=True, text=True)
        if r.returncode != 0:
            raise StepError(f"{' '.join(argv[:3])} 失败：\n" + (r.stdout + r.stderr)[-1500:])
    rep.ok("新建 venv 并只装这份 wheel（依赖按它的 Requires-Dist 解析）")
    home = work / "home"
    home.mkdir(mode=0o700, exist_ok=True)
    fake_user_home = work / "user-home"
    fake_user_home.mkdir(exist_ok=True)
    env = {"PATH": f"{venv / 'bin'}{os.pathsep}/usr/bin{os.pathsep}/bin", "HOME": str(fake_user_home),
           "AGENT_WECHAT_HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1", "LANG": "C.UTF-8"}
    cwd = work                                   # 不在仓库里跑：免得 sys.path 的 cwd 项把源码树当成已安装的包

    r = subprocess.run([str(venv / "bin" / "agent-wechat"), "--help"], cwd=cwd, env=env,
                       capture_output=True, text=True, timeout=120)
    if r.returncode == 0 and "usage: agent-wechat" in r.stdout and "retrieve" in r.stdout:
        rep.ok("`agent-wechat --help` 退出 0，列出子命令")
    else:
        rep.fail("冒烟", f"`agent-wechat --help` 异常（rc={r.returncode}）：{(r.stderr or r.stdout)[-300:]}")

    r = subprocess.run([str(venv / "bin" / "python"), "-I", "-c", _PROBE], cwd=cwd, env=env,
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        rep.fail("冒烟", f"导入 agent_wechat.mcp_server 失败：{(r.stderr or r.stdout)[-400:]}")
    else:
        info = json.loads(r.stdout.strip().splitlines()[-1])
        if venv.resolve() in pathlib.Path(info["file"]).parents:
            rep.ok("导入的是隔离环境 site-packages 里的那份，不是源码树")
        else:
            rep.fail("冒烟", f"导入的不是已安装的那份：{info['file']}")
        if info["version"] == project_version():
            rep.ok(f"已安装包的 __version__ = {info['version']}")
        else:
            rep.fail("冒烟", f"已安装包的 __version__ {info['version']} ≠ pyproject {project_version()}")
        got = frozenset(info["tools"])
        if got == EXPECTED_TOOLS:
            rep.ok(f"MCP 注册 {len(got)} 个工具，与 docs/TOOLS.md 契约一致")
        else:
            rep.fail("冒烟", f"MCP 工具集不符：缺 {sorted(EXPECTED_TOOLS - got)}，多 {sorted(got - EXPECTED_TOOLS)}")

    # stdin 一关闭 stdio 服务就该干净退出：既验证入口点可用，又不留下常驻进程
    r = subprocess.run([str(venv / "bin" / "agent-wechat-mcp")], cwd=cwd, env=env,
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    if r.returncode == 0:
        rep.ok("`agent-wechat-mcp` 在 stdin 关闭时干净退出（rc=0）")
    else:
        rep.fail("冒烟", f"`agent-wechat-mcp` 退出码 {r.returncode}：{r.stderr[-300:]}")
    if not (home / "index.db").exists():
        rep.ok("冒烟没有在数据目录里建出索引库（只读入口不产生副作用）")
    else:
        rep.fail("冒烟", "冒烟意外创建了 index.db")


# ───────────────────────── 入口 ─────────────────────────

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--dist", type=pathlib.Path, help="检查现成的 dist 目录，不构建")
    ap.add_argument("--skip-smoke", action="store_true", help="跳过隔离环境安装冒烟")
    ap.add_argument("--keep", action="store_true", help="保留临时目录")
    args = ap.parse_args(argv)

    rep = Report()
    work = pathlib.Path(tempfile.mkdtemp(prefix="aw-package-check-"))
    try:
        check_versions(rep)
        dist = args.dist
        if dist is None:
            dist = work / "dist"
            build(dist, rep)
        wheel = check_contents(dist, rep)
        if args.skip_smoke:
            print("④ 隔离环境安装冒烟：已按 --skip-smoke 跳过")
        else:
            smoke(wheel, work, rep)
    except StepError as exc:
        print(f"\n⚠️ 这一步没跑起来（不是「通过」）：{exc}", file=sys.stderr)
        return 2
    finally:
        if args.keep:
            print(f"临时目录保留在 {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)
    if rep.failed:
        print("\n❌ 打包检查未通过：", file=sys.stderr)
        for line in rep.failed:
            print(f"   - {line}", file=sys.stderr)
        return 1
    print("\n✅ 打包检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
