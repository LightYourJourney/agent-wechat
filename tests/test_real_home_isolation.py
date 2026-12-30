"""测试 / 合成脚本不得写进用户**真实**的默认数据目录（`~/.agent-wechat`）。

背景：真实 `index.db` 里曾混进一条合成行（account=`wxid_t_a1b2`、chat=`wxid_friend01`、
`message_0.db|1|1700000000`）。`conftest.py` 的 autouse 夹具只 patch 进程内的模块常量，而
`private.HOME_DIR` / `store.DB_PATH` / `tasks.TASKS_FILE` / `keys.CACHE_FILE` / `vector.MODEL_CACHE_DIR`
都是 **import 期**按 `AGENT_WECHAT_HOME` 或 `~/.agent-wechat` 绑定的——两个口子：

1. 夹具 teardown 时 monkeypatch 把这些常量**还原成真实默认路径**；越过用例存活的后台线程
   （`tasks.start` 的守护线程）此后再 `store.connect()` / `_persist()` 就写进真实目录。
2. 用例 / 脚本起的**子进程**继承真实环境，`AGENT_WECHAT_HOME` 没设就落到默认目录。

防线：`conftest.py` 在 import agent_wechat 之前把 `AGENT_WECHAT_HOME` 设成会话临时目录，
于是「还原值」与子进程的默认值本身就在临时目录里。这里钉死这件事，并钉死合成 bench 脚本同理。
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

import pytest

import conftest
from agent_wechat import keys, media, private, store, tasks, vector

ROOT = pathlib.Path(__file__).resolve().parent.parent
REAL_DEFAULT = pathlib.Path.home() / ".agent-wechat"
_CONSTANTS = ("private.HOME_DIR", "store.DB_PATH", "tasks.TASKS_FILE",
              "keys.CACHE_FILE", "vector.MODEL_CACHE_DIR")


def _under(path: pathlib.Path, root: pathlib.Path) -> bool:
    return pathlib.Path(os.path.abspath(path)).is_relative_to(os.path.abspath(root))


def test_session_env_points_agent_wechat_home_away_from_real_default():
    """子进程继承的环境里 AGENT_WECHAT_HOME 必须已设，且不指向（也不在）真实默认目录下。"""
    raw = os.environ.get("AGENT_WECHAT_HOME")
    assert raw, "conftest 没有设置会话级 AGENT_WECHAT_HOME：测试起的子进程会写真实 ~/.agent-wechat"
    assert not _under(pathlib.Path(raw), REAL_DEFAULT)


def test_import_time_constants_are_not_the_real_default_dir():
    """autouse 夹具 teardown 会还原成**import 期的值**；这些值本身就得在临时目录里。"""
    imported = conftest.IMPORT_TIME_PATHS
    assert set(imported) == set(_CONSTANTS)
    for name, value in imported.items():
        assert not _under(value, REAL_DEFAULT), f"{name} 的 import 期值落在真实默认目录：{value}"


def test_live_constants_in_test_process_are_not_the_real_default_dir():
    for name, value in {"private.HOME_DIR": private.HOME_DIR, "store.DB_PATH": store.DB_PATH,
                        "tasks.TASKS_FILE": tasks.TASKS_FILE, "keys.CACHE_FILE": keys.CACHE_FILE,
                        "vector.MODEL_CACHE_DIR": vector.MODEL_CACHE_DIR}.items():
        assert not _under(value, REAL_DEFAULT), f"{name} 指向真实默认目录：{value}"


def test_image_key_codes_never_list_the_real_container(monkeypatch, tmp_path):
    """没搭容器目录的用例导出图片时，不许去列用户真实微信容器里的 `kvcomm`（conftest 第八个闸）。"""
    looked: list = []
    monkeypatch.setattr(media.os.path, "isdir", lambda p: bool(looked.append(p)))
    assert media._kvcomm_codes() == [] and looked == []
    # 正对照：自己把容器指到临时目录的用例照常去找
    monkeypatch.setattr(private, "CONTAINER", tmp_path / "Documents")
    assert media._kvcomm_codes() == [] and looked


def test_child_process_defaults_are_not_the_real_default_dir():
    """不显式给环境的子进程（CLI / MCP server / scripts 的写法）算出的默认路径也在临时目录。"""
    code = ("import json; from agent_wechat import private, store, tasks, keys, vector; "
            "print(json.dumps([str(private.HOME_DIR), str(store.DB_PATH), str(tasks.TASKS_FILE), "
            "str(keys.CACHE_FILE), str(vector.MODEL_CACHE_DIR)]))")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       cwd=str(ROOT), env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    assert r.returncode == 0, r.stderr
    for p in json.loads(r.stdout.strip().splitlines()[-1]):
        assert not _under(pathlib.Path(p), REAL_DEFAULT), p


def test_stale_default_would_be_detected(tmp_path):
    """负对照：判据本身有效——真实默认目录下的路径会被判成「在里面」。"""
    assert _under(REAL_DEFAULT / "index.db", REAL_DEFAULT)
    assert not _under(tmp_path / "index.db", REAL_DEFAULT)


# ---------- 用例里的 git 只碰自己的临时仓库 ----------

def test_git_in_a_test_never_reaches_the_repository_whose_hook_runs_the_suite(tmp_path):
    """从链接的 worktree 里 `git push`，git 给钩子设 `GIT_DIR`，门禁里的 pytest 跟着继承：用例在临时目录里跑的
    `git init` / `git config` / `git add` 全改到真仓库上，用例自己照样绿（conftest 第十一个闸）。这里拿一个替身
    仓库，按钩子的环境跑一遍真的会起 git 的那些用例。"""
    repo, tree = tmp_path / "repo", tmp_path / "tree"
    repo.mkdir()

    def git(cwd: pathlib.Path, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                              cwd=cwd, check=True, capture_output=True, text=True).stdout

    git(repo, "init", "-q")
    git(repo, "commit", "-q", "--allow-empty", "-m", "x")
    git(repo, "worktree", "add", "-q", str(tree))
    git_dir = pathlib.Path(git(tree, "rev-parse", "--absolute-git-dir").strip())
    assert git_dir.parent.name == "worktrees"
    before = (repo / ".git" / "config").read_text(), git(tree, "ls-files")
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                        "tests/test_scan.py", "-k", "staged or commit_message_only"],
                       cwd=ROOT, env={**os.environ, "GIT_DIR": str(git_dir)},
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0 and " passed" in r.stdout, r.stdout[-800:] + r.stderr[-800:]
    assert (repo / ".git" / "config").read_text() == before[0]
    assert git(tree, "ls-files") == before[1]


def test_git_in_a_test_ignores_the_users_own_git_config(tmp_path):
    """全局开着提交签名、装着全局钩子的机器上，用例里的 `git commit` 会跟着失败（conftest 第十一个闸）。"""
    (tmp_path / ".gitconfig").write_text("[commit]\n\tgpgsign = true\n")

    def seen(env) -> str:
        return subprocess.run(["git", "config", "--get", "commit.gpgsign"], cwd=tmp_path, capture_output=True,
                              text=True, env={**env, "HOME": str(tmp_path)}).stdout.strip()

    assert seen(os.environ) == ""
    # 正对照：没有那道闸时读得到
    assert seen({k: v for k, v in os.environ.items() if not k.startswith("GIT_")}) == "true"


def test_the_callers_own_deny_list_does_not_reach_the_tests():
    """shell 里 `export AGENT_WECHAT_DENY=…` 的人跑门禁：读取接口没传范围就按它限制，用例会跟着红。"""
    r = subprocess.run([sys.executable, "-c", "import conftest, os; print(os.environ.get('AGENT_WECHAT_DENY'))"],
                       cwd=ROOT / "tests", env={**os.environ, "PYTHONPATH": str(ROOT / "src"),
                                                "AGENT_WECHAT_DENY": "wxid_testacct02"},
                       capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip() == "None", r.stdout + r.stderr


# ---------- 合成 bench 脚本：假 HOME 下跑完不留 ~/.agent-wechat ----------

# 小样本、不带 --check（不比墙钟，免得并行负载下抖）；参数只求把脚本跑通一遍。
_SCRIPTS = (
    ("bench_search_dense.py", ["--rows", "200", "--repeat", "1"]),
    ("bench_media_budget.py", ["--repeat", "1"]),
    ("bench_export_full.py", ["-n", "200", "--repeat", "1"]),
    ("bench_chats_index.py", ["--rows", "200", "--chats", "5", "--repeat", "1"]),
    ("bench_vector_incremental.py", ["--rows", "20", "--repeat", "1"]),
    ("mcp_bench.py", ["--chats", "2", "--per-chat", "30", "--runs", "1", "--calls-only"]),
    ("ann_bench.py", ["-n", "300", "-q", "3"]),
)

# `private.HOME_DIR`（连带 `tasks.TASKS_FILE` / `keys.CACHE_FILE` / `vector.MODEL_CACHE_DIR`）在
# `agent_wechat.private` **首次执行的那一刻**按 `AGENT_WECHAT_HOME` 定值；脚本事后改 `private.HOME_DIR`
# 改不回其它模块的常量。所以探针在 import 机制里挂一个只读的 finder，记下那一刻环境变量的值。
_PROBE = r"""
import json, os, runpy, sys
script, out = sys.argv[1], sys.argv[2]
sys.argv = [script] + sys.argv[3:]
seen = {}
class _Spy:
    @staticmethod
    def find_spec(name, path=None, target=None):
        if name == "agent_wechat.private":
            seen["env"] = os.environ.get("AGENT_WECHAT_HOME")
        return None
sys.meta_path.insert(0, _Spy)
try:
    runpy.run_path(script, run_name="__main__")
except SystemExit:
    pass
json.dump(seen, open(out, "w"))
"""


@pytest.mark.parametrize("script,args", _SCRIPTS, ids=[s for s, _ in _SCRIPTS])
def test_bench_script_does_not_touch_real_default_dir(script, args, tmp_path):
    if script == "ann_bench.py":
        pytest.importorskip("numpy", reason="要 [semantic] 的依赖；基础安装里没有")
    fake_home = tmp_path / "fakehome"
    fake_home.mkdir()
    out = tmp_path / "probe.json"
    env = {k: v for k, v in os.environ.items() if k != "AGENT_WECHAT_HOME"}
    env["HOME"] = str(fake_home)
    stub = tmp_path / "bin" / "tmutil"       # conftest 的闸管不到子进程：别让脚本真去改备份排除
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\nexit 1\n")
    stub.chmod(0o755)
    env["PATH"] = f"{stub.parent}:{env['PATH']}"
    env["PYTHONPATH"] = str(ROOT / "src")
    r = subprocess.run([sys.executable, "-c", _PROBE, str(ROOT / "scripts" / script), str(out), *args],
                       capture_output=True, text=True, cwd=str(ROOT), env=env, timeout=300)
    assert r.returncode == 0, r.stdout[-800:] + r.stderr[-800:]
    assert not (fake_home / ".agent-wechat").exists(), \
        f"{script} 在假 HOME 下写出了 ~/.agent-wechat：{sorted(p.name for p in (fake_home / '.agent-wechat').iterdir())}"
    env_at_import = json.loads(out.read_text()).get("env")
    assert env_at_import, f"{script} 在 import agent_wechat.private 时 AGENT_WECHAT_HOME 还没设：模块常量会落到默认目录"
    assert not _under(pathlib.Path(env_at_import), fake_home / ".agent-wechat")
