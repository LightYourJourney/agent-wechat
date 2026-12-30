"""全测试套件的**真实数据隔离闸**。

为什么需要它：`store.py:20` 的 `DB_PATH = private.HOME_DIR / "index.db"` 是 **import 期绑定**，
所以 `monkeypatch.setattr(private, "HOME_DIR", …)` **拦不住它** —— 忘记 patch `store.DB_PATH`
的用例会以默认路径打开**用户真实**的 `~/.agent-wechat/index.db`，而 `store.connect()`
会执行整个 SCHEMA。本周期实测到 `test_media_export_unwritable_out_dir_is_one_line` 就是这样漏的
（它既没 patch `private.HOME_DIR`、也没 patch `store.DB_PATH`，只 patch 了
`pathlib.Path.mkdir`——所以默认路径原样生效），T3 的新 DDL 因此落进了真实库。
> 订正：此处原写「它只 patch 了 `private.HOME_DIR`」，**与事实不符**（T4b 审阅者核出）。
> 「它确实会漏」这个结论成立，但当时给的机制是错的。

**放 conftest 而不是逐条补 patch**：逐条补只修这一次，下一份忘记 patch 的用例照样漏。
用例如需自己的库，照常 `monkeypatch.setattr(store, "DB_PATH", …)` —— 它的 patch 在本夹具
之后生效，覆盖本夹具，互不冲突。

**闸两道，缺一即漏：**
- `store.DB_PATH` —— **import 期绑定**的那一份（上面说的那个洞）。
- `private.HOME_DIR` —— **调用时求值**的那些路径都读它：`exclusions.path()`、`decrypt.tmp_dir()`、
  `media.export_root()`、`moments.export_root()`，以及 `purge` 的整条计划/执行/核查。只闸 DB_PATH 的话，
  一句 `exclusions.path().unlink()` 就能删掉用户真实的排除清单（T2/T3/T7 都会碰它）。

**第三个闸（F3，2026-10-14 补）**：`tasks.TASKS_FILE` 也是 import 期绑定，此前被列在
「刻意不管」里，直到 T6 复审逮到真实事故——`tasks.start` 的守护线程越过用例 teardown
（monkeypatch 已还原真实路径）才走到 `_persist()`，把三条合成记录**整表覆写**进用户真实的
`~/.agent-wechat/tasks.json`（原记录不可找回）。两道一起上：本闸挡住「用例压根没 patch」，
起线程的用例自己 `_wait_done` 到终态（`status` 与 `_persist` 同锁 → 看见终态即已落盘）。

**第四个闸（T9 复审 F1 连带，2026-10-14 补）**：测试期**不许起真实 `tmutil`**。让写入路径统一
过 `private.ensure_home_dirs()`（F1 的修法）之后，一批原本不碰它的用例（`test_keys` 的写缓存、
`test_paths` 的建目录）会真的对**临时目录**执行 `tmutil addexclusion`——那是改系统状态，且本机
实测一次调用就是 10s 级。闸的做法是把 `private.shutil.which` 钉成「找不到 tmutil」，于是
`ensure_home_dirs` 走便宜路径（连子进程都不起）。要测 tmutil 本身的用例自己桩
`private.subprocess.run`（`test_private.py` 的两条就是），它们在本夹具之后生效、互不冲突。

**第六个闸（2026-11-30 补）**：`keys.CACHE_FILE` 与 `vector.MODEL_CACHE_DIR` 也是 import 期绑定，
此前「刻意不管」（理由是写点都在用例内自带 patch）。实测不够：`purge.known_artifacts()` 会把这
两个路径列进销毁计划——一条只 patch 了 `private.HOME_DIR` 的 `purge.plan(all_=True)` 用例，计划里
就带着**真实**的 `~/.agent-wechat/passphrase.json` 与 `models/`（核查把它们报成「未删除」，本机
门禁因此变红；换成 `--keys` 范围就是真的删掉密钥缓存）。现在默认一并指到临时目录；标了
`real` / `slow` 的真机用例除外——它们要的正是真实的密钥缓存与模型缓存。

**第七个闸（会话级环境变量，2026-12-21 补）**：上面各闸都只 patch **进程内**的模块常量，留了两个口子——
① teardown 时 monkeypatch 把常量**还原成 import 期的值**，而 import 期的值就是真实 `~/.agent-wechat`：
越过用例存活的后台线程（`tasks.start` 的守护线程跑完导出再 `store.connect()` / `_persist()`）此后写的就是
真实目录；② 用例 / 脚本起的**子进程**继承真实环境，`AGENT_WECHAT_HOME` 没设就落到默认目录。
真实 `index.db` 里混进过一条合成行（`wxid_t_a1b2` / `wxid_friend01`）正是这类越界的症状。
所以在 import agent_wechat **之前**把 `AGENT_WECHAT_HOME` 设成会话临时目录：import 期的常量、
teardown 还原值、子进程的默认值全部落在里面。`IMPORT_TIME_PATHS` 记下 import 期的值，
`tests/test_real_home_isolation.py` 钉死它们不在真实默认目录下。

**第八个闸（2026-12-29 补）**：图片密钥码（`media._kvcomm_codes`）从 `private.CONTAINER` 下的目录里列文件名，
而 `private.CONTAINER` 刻意不指到临时目录（写闸门的拒绝判据要对着真实容器路径算）。结果是凡导出图片、又没自己
搭容器目录的用例，都会去列用户真实微信容器里的 `kvcomm`（全量跑一遍实测到 4 条）。现在 `CONTAINER` 还是真实值时一律答
「一个都没有」；自己把 `CONTAINER` 指到临时目录的用例走原函数。

**第九个闸（2026-12-29 补）**：当前账号靠 `account._run` 跑 `pgrep` / `lsof` 判（`status`、`doctor`、省略 `account` 的入口、
0 命中时的索引状态都会走到），没桩的用例就在查用户机器上真开着的微信，结果还随它开没开而变。现在默认答「微信没在跑」；
要测识别本身的用例自己桩 `account._run`。

**第十个闸（2026-12-29 补）**：onnxruntime 的官方包默认开着遥测，一载入就往用户目录写设备标识与待发队列、再发给微软。
生产代码载入它之前会关掉（`vector._text_embedding`），但用例桩 `fastembed.TextEmbedding` 时是直接 import 的，绕过了那里。
所以整个测试会话都关掉。全量跑过之后进程退出时偶尔 abort（`recursive_mutex lock failed`，本机见过两次）多半也是它的上传线程：
装进来的原生库里只有它用得到 `std::recursive_mutex`。

**第十一个闸（2026-12-30 补）**：从链接的 worktree 里 `git push`，git 给钩子设 `GIT_DIR`，门禁里的 pytest 跟着继承。
`test_scan.py` 在临时目录里跑的 `git init` / `git config` / `git add` 于是全落到真仓库上：实测 `core.bare` 变成 true
（主检出从此报「must be run in a work tree」）、写进假身份与 `diff.external`、worktree 的索引被换成两个测试文件，而那些用例
照样绿。现在会话一开始就清掉所有 `GIT_` 开头的环境变量，用例里的 git 只认自己的工作目录；全局与系统的 git 配置也不读：
开着提交签名或装着全局钩子的机器上，用例里的 `git commit` 会跟着失败。

**第十二个闸（2026-12-30 补）**：读取接口没传范围就按 `AGENT_WECHAT_DENY` 限制（ADR-0007），shell 里设了它的人跑门禁，
用例会跟着红。会话一开始就清掉它；要测它的用例自己 `monkeypatch.setenv`。
"""
import atexit
import os
import pathlib
import shutil
import tempfile
import types

# 必须早于下面任何 `agent_wechat` import：`private.HOME_DIR` 等模块常量在 import 期按它定值。
# 不用 setdefault：外面带着真实数据目录的 AGENT_WECHAT_HOME 跑测试，同样不许写进去。
_SESSION_HOME = pathlib.Path(tempfile.mkdtemp(prefix="aw-test-home-")).resolve()
os.environ["AGENT_WECHAT_HOME"] = str(_SESSION_HOME)
atexit.register(shutil.rmtree, _SESSION_HOME, ignore_errors=True)
os.environ["ORT_DISABLE_TELEMETRY"] = "1"       # 见「第十个闸」；要在任何 fastembed import 之前
for _name in [n for n in os.environ if n.startswith("GIT_")]:      # 见「第十一个闸」
    del os.environ[_name]
os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
os.environ.pop("AGENT_WECHAT_DENY", None)       # 见「第十二个闸」

import pytest  # noqa: E402

from agent_wechat import (account, exclusions, keys, media, private, purge, store, tasks,  # noqa: E402
                          vector)

IMPORT_TIME_PATHS = {
    "private.HOME_DIR": private.HOME_DIR, "store.DB_PATH": store.DB_PATH,
    "tasks.TASKS_FILE": tasks.TASKS_FILE, "keys.CACHE_FILE": keys.CACHE_FILE,
    "vector.MODEL_CACHE_DIR": vector.MODEL_CACHE_DIR,
}


@pytest.fixture(autouse=True)
def _forbid_real_tmutil(monkeypatch):
    """见模块 docstring「第四个闸」：测试期不起真实 tmutil。"""
    from types import SimpleNamespace
    monkeypatch.setattr(private, "shutil", SimpleNamespace(which=lambda name: None))
    monkeypatch.setattr(private, "_tm_seen", None)     # 进程级缓存：别让一条用例的桩值漏给下一条


@pytest.fixture(autouse=True)
def _forbid_real_external_commands(monkeypatch):
    """**第五个闸**（Phase 00 基线实测补）：测试期不许起任何真实外部命令。

    上一个闸只钉 `private.shutil`，而 `purge._tmutil` / `purge._holders` 走的是本模块自己的
    模块级别名 `purge._run = subprocess.run`——那条路绕过了它。实测 故障矩阵用例
    的 purge 格真的执行了 `tmutil isexcluded` / `tmutil listlocalsnapshots`（进程路径里带
    `test_cell_purge__purge_py_*`），与「测试期不许起真实 tmutil」的明文承诺相反，也让
    测试依赖 macOS 系统状态。

    要测外部命令**本身**的用例自己 `monkeypatch.setattr(purge, "_run", …)`：它的 patch
    在本夹具之后生效、覆盖本夹具；本夹具只在「没人桩」时把失败做成响亮的。
    """
    def _refuse(*args, **kwargs):
        raise AssertionError(
            "测试期不得起真实外部命令（purge._run）；要测外部命令请显式桩 purge._run")
    monkeypatch.setattr(purge, "_run", _refuse)


@pytest.fixture(autouse=True)
def _reset_process_caches(monkeypatch):
    """进程级缓存（当前账号判定、contact.db 的联系人/名册、分片里「没有更早消息」的记录）
    别让一条用例的结果漏给下一条。"""
    from agent_wechat import reader, shard_hints
    monkeypatch.setattr(account, "_pid_cache", None)
    monkeypatch.setattr(account, "_account_cache", None)
    monkeypatch.setattr(reader, "_contact_cache", {"sig": None, "items": {}})
    monkeypatch.setattr(shard_hints, "SHARED", shard_hints.ShardHints())


@pytest.fixture(autouse=True)
def _no_refetch_wall_clock(monkeypatch):
    """语义检索补取候选有 0.5 秒的墙钟预算，机器一忙，「该补够一页」的用例就会假红。
    要测预算本身的用例自己把它设成 0。"""
    monkeypatch.setattr(vector, "REFETCH_BUDGET_S", float("inf"))


@pytest.fixture(autouse=True)
def _isolate_index_db(tmp_path, monkeypatch, request):
    """每条用例一个自己的 HOME_DIR 与 index.db —— 谁也不可能写到用户真实的那个。"""
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "home")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(tasks, "TASKS_FILE", tmp_path / "tasks.json")
    if not any(request.node.get_closest_marker(m) for m in ("real", "slow")):
        # 第六个闸：销毁计划（`purge.known_artifacts`）会列出这两个路径，必须跟着走
        monkeypatch.setattr(keys, "CACHE_FILE", tmp_path / "home" / "passphrase.json")
        monkeypatch.setattr(vector, "MODEL_CACHE_DIR", tmp_path / "home" / "models")
        # 微信账号目录根默认指向一个不存在的临时路径：合成测试里**没有**显式搭账号目录的用例，
        # 账号枚举 / 当前账号解析就看到「没有账号」，而不是去列真实微信容器（真实账号目录名不该
        # 出现在任何测试输出里）。要账号目录的用例照旧自己 `monkeypatch.setattr(private, "XWECHAT_FILES", …)`。
        # `private.CONTAINER` 不动：写闸门的拒绝判据就是要对着真实容器路径算。
        monkeypatch.setattr(private, "XWECHAT_FILES", tmp_path / "xwechat_files_isolated")
        # 第九个闸：`pgrep` 没找到就是退 1、没有输出
        monkeypatch.setattr(account, "_run", lambda *a, **k: types.SimpleNamespace(returncode=1, stdout=""))
        # 第八个闸
        real, codes = private.CONTAINER, media._kvcomm_codes
        monkeypatch.setattr(media, "_kvcomm_codes",
                            lambda: [] if private.CONTAINER == real else codes())
        # 只查这两个常量本身：在这里调 `purge.known_artifacts()` 会让**每条**用例都执行到
        # decrypt / media / moments 的代码行，映射探针（tests/test_b_mapping.py）的负对照
        # 就永远报「命中」了。清单里每一项的落点由 tests/test_purge.py 的红线夹具逐条查。
        assert keys.CACHE_FILE.is_relative_to(tmp_path), "密钥缓存会落到真实 ~/.agent-wechat"
        assert vector.MODEL_CACHE_DIR.is_relative_to(tmp_path), "模型目录会落到真实 ~/.agent-wechat"
    # 断言查的是**结果**，不是「patch 了哪些常量」——漏掉一条的那一刻就要当场红
    assert exclusions.path().is_relative_to(tmp_path), "排除清单会落到真实 ~/.agent-wechat"
    assert store.DB_PATH.is_relative_to(tmp_path), "索引库会落到真实 ~/.agent-wechat"
    assert tasks.TASKS_FILE.is_relative_to(tmp_path), "任务注册表会落到真实 ~/.agent-wechat"
