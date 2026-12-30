"""数据目录产物清单（`private.HOME_ENTRIES`）与文件锁（`private.file_lock`）。

**每条用例都把数据目录指到 tmp_path**，绝不碰真实 ~/.agent-wechat。
"""
from __future__ import annotations

import ast
import fcntl
import pathlib
import threading

import pytest

from agent_wechat import (cli, derived, errors, keys, private, purge, shard_hints, store, sync,
                          tasks, vector)

from test_cli import _isolate

# 只在清单里登记、`purge` 没有专门一行的自家文件
_AUTO_FILES = ("tasks.json.unreadable", "derived.lock", "sync.log", "sync.lock",
               "sync.launchd.out.log", "sync.launchd.err.log")
_UNKNOWN = "不属于任何已知产物"


@pytest.fixture()
def home(tmp_path, monkeypatch) -> pathlib.Path:
    """各模块的常量按生产布局全部指进同一个数据目录（conftest 默认把其中几个放在它之外）。"""
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(keys, "CACHE_FILE", home / "passphrase.json")
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    monkeypatch.setattr(tasks, "TASKS_FILE", home / "tasks.json")
    monkeypatch.setattr(vector, "MODEL_CACHE_DIR", home / "models")
    return home


# ---------- 清单 ----------

def test_every_home_entry_is_a_known_artifact(home):
    listed = [a for a in purge.known_artifacts() if a.kind != "table" and a.path.parent == home]
    names = [a.path.name for a in listed]
    assert sorted(names) == sorted(set(names)), "同一个产物列了两行"
    entries = {e.name: (e.kind, e.sensitive) for e in private.HOME_ENTRIES}
    assert len(entries) == len(private.HOME_ENTRIES), "清单里有重名"
    assert set(entries) - set(names) == set(), "清单里有、销毁清单里没有"
    assert {a.path.name: (a.kind, a.sensitive) for a in listed} == entries


def test_quarantined_task_registry_is_ours(home):
    """数据目录里只剩损坏注册表的改名留底：仍认得是自己的目录。"""
    (home / "tasks.json.unreadable").write_text("{")
    (home / "stranger.txt").write_text("x")

    private.ensure_home_dirs()
    plan = purge.plan(frozenset(), all_=True)

    assert "tasks.json.unreadable" in {i.artifact.path.name for i in plan.items if i.exists}
    assert {e.path.name for e in plan.loose} == {"stranger.txt"}


def test_generic_directory_names_alone_do_not_make_a_home(home):
    """正对照：只有 `media/`、`tmp/` 这种通用目录名、没有任何本工具文件 → 仍拒。"""
    (home / "media").mkdir()
    (home / "tmp").mkdir()
    (home / "stranger.txt").write_text("x")

    with pytest.raises(errors.PrivateArtifactRefused):
        private.ensure_home_dirs()
    with pytest.raises(errors.PurgeRefused):
        purge.plan(frozenset(), all_=True)


def test_purge_all_plan_calls_our_own_files_ours(tmp_path, monkeypatch, capsys):
    home = _isolate(tmp_path, monkeypatch)
    for name in (*_AUTO_FILES, "stranger.txt"):
        (home / name).write_text("x")

    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--all"])

    assert ei.value.code == 0
    lines = capsys.readouterr().out.splitlines()
    stranger = [ln for ln in lines if f"{home / 'stranger.txt'}  " in ln]
    assert len(stranger) == 1 and _UNKNOWN in stranger[0], "正对照：陌生文件要被点出来"
    for name in _AUTO_FILES:
        mine = [ln for ln in lines if f"{home / name}  " in ln]
        assert len(mine) == 1 and _UNKNOWN not in mine[0], (name, mine)


def test_home_path_follows_a_redirected_home(tmp_path, monkeypatch):
    for d in (tmp_path / "a", tmp_path / "b"):
        monkeypatch.setattr(private, "HOME_DIR", d)
        assert private.home_path("sync.log") == d / "sync.log"


def test_home_path_refuses_an_unregistered_name():
    with pytest.raises(KeyError):
        private.home_path("not-registered.txt")


# ---------- 谁也不自己拼 ----------

# 文件名 → (处数, 为什么可以自己拼)
_JOIN_ALLOWED = {
    "cli.py": (2, "`--out` 给的是用户的相对路径（绝对路径时 pathlib 丢弃左操作数），不是本工具的产物名"),
}


def _home_joins(tree: ast.AST) -> list[int]:
    def is_home(n: ast.expr) -> bool:
        return (isinstance(n, ast.Name) and n.id == "HOME_DIR") or (
            isinstance(n, ast.Attribute) and n.attr == "HOME_DIR")

    return [n.lineno for n in ast.walk(tree)
            if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div) and is_home(n.left)]


def _uses_fcntl(tree: ast.AST) -> bool:
    return any((isinstance(n, ast.Import) and any(a.name == "fcntl" for a in n.names))
               or (isinstance(n, ast.ImportFrom) and n.module == "fcntl")
               for n in ast.walk(tree))


def _sources() -> dict[str, ast.Module]:
    src = pathlib.Path(private.__file__).parent
    return {str(p.relative_to(src)): ast.parse(p.read_text(encoding="utf-8"))
            for p in sorted(src.rglob("*.py"))}


def test_the_scanners_see_what_they_look_for():
    tree = ast.parse("import fcntl\na = private.HOME_DIR / 'x'\nb = f\"{HOME_DIR / 'y'}\"\n"
                     "c = home / 'z'\n")
    assert _home_joins(tree) == [2, 3] and _uses_fcntl(tree)


def test_no_module_builds_home_paths_itself():
    found = {name: len(hits) for name, tree in _sources().items()
             if name != "private.py" and (hits := _home_joins(tree))}
    assert found == {name: n for name, (n, _why) in _JOIN_ALLOWED.items()}


def test_only_private_takes_file_locks():
    assert [name for name, tree in _sources().items() if _uses_fcntl(tree)] == ["private.py"]


# ---------- file_lock ----------

class _Busy(Exception):
    pass


class _Unavailable(Exception):
    pass


def _take_without_waiting(path: pathlib.Path) -> str:
    """另一个线程、另开 fd 非阻塞地取一次锁。"""
    got: list[str] = []

    def run() -> None:
        try:
            with private.file_lock(path, what="测试锁", busy=_Busy):
                got.append("entered")
        except _Busy:
            got.append("busy")

    t = threading.Thread(target=run)
    t.start()
    t.join(5)
    return got[0]


def test_file_lock_busy_refuses_a_second_holder(tmp_path):
    lock = tmp_path / "x.lock"
    with private.file_lock(lock, what="测试锁"):
        assert _take_without_waiting(lock) == "busy"
    assert _take_without_waiting(lock) == "entered"


def test_file_lock_without_busy_waits_for_release(tmp_path):
    lock = tmp_path / "x.lock"
    started, entered = threading.Event(), threading.Event()

    def run() -> None:
        started.set()
        with private.file_lock(lock, what="测试锁"):
            entered.set()

    with private.file_lock(lock, what="测试锁"):
        t = threading.Thread(target=run)
        t.start()
        assert started.wait(5)
        assert not entered.wait(0.3)
    assert entered.wait(5)
    t.join(5)


def test_file_lock_releases_when_the_block_raises(tmp_path):
    """块里的错误原样抛出：`unavailable` / `busy` 只管开锁与取锁。"""
    lock = tmp_path / "x.lock"
    with pytest.raises(OSError, match="块内"):
        with private.file_lock(lock, what="测试锁", unavailable=lambda _e: _Unavailable(),
                               busy=_Busy):
            raise OSError("块内")
    assert _take_without_waiting(lock) == "entered"


def test_file_lock_create_false_never_creates_the_file(tmp_path):
    lock = tmp_path / "x.lock"
    with pytest.raises(FileNotFoundError):
        with private.file_lock(lock, what="测试锁", create=False):
            pass
    assert not lock.exists()
    with private.file_lock(lock, what="测试锁"):      # 正对照：允许建就建在这里
        pass
    assert lock.stat().st_mode & 0o777 == 0o600


def test_file_lock_only_makes_the_directory_when_asked(tmp_path):
    lock = tmp_path / "d" / "x.lock"
    with pytest.raises(FileNotFoundError):
        with private.file_lock(lock, what="测试锁"):
            pass
    assert not lock.parent.exists()
    with private.file_lock(lock, what="测试锁", mkdir=True):
        assert lock.parent.stat().st_mode & 0o777 == 0o700


def test_file_lock_translates_open_and_mkdir_errors(tmp_path):
    (tmp_path / "plain").write_text("x")
    for lock, mkdir in ((tmp_path / "plain" / "x.lock", True), (tmp_path, False)):
        with pytest.raises(_Unavailable) as e:
            with private.file_lock(lock, what="测试锁", mkdir=mkdir,
                                   unavailable=lambda _e: _Unavailable()):
                pass
        assert isinstance(e.value.__cause__, OSError)


def test_file_lock_refuses_a_symlink(tmp_path):
    target = tmp_path / "target"
    target.write_text("keep")
    link = tmp_path / "x.lock"
    link.symlink_to(target)
    with pytest.raises(errors.PrivateArtifactRefused):
        with private.file_lock(link, what="测试锁", unavailable=lambda _e: _Unavailable()):
            pass
    assert target.read_text() == "keep"


def test_file_lock_asks_the_write_gate_exactly_once(tmp_path, monkeypatch):
    real = private.refuse_container_write
    asked: list[tuple[pathlib.Path, str]] = []

    def gate(p, *, what):
        asked.append((p, what))
        real(p, what=what)

    monkeypatch.setattr(private, "refuse_container_write", gate)
    lock = tmp_path / "d" / "x.lock"
    with private.file_lock(lock, what="测试锁", mkdir=True, busy=_Busy):
        pass
    assert asked == [(lock, "测试锁")]


def test_file_lock_asks_the_gate_before_touching_disk(tmp_path, monkeypatch):
    def gate(p, *, what):
        raise errors.PrivateArtifactRefused("拒绝")

    monkeypatch.setattr(private, "refuse_container_write", gate)
    lock = tmp_path / "d" / "x.lock"
    with pytest.raises(errors.PrivateArtifactRefused):
        with private.file_lock(lock, what="测试锁", mkdir=True):
            pass
    assert not lock.parent.exists()


# ---------- 六把锁各自的错误与等法 ----------

_SYNC_BUSY = ("另一个同步正在运行",
              "等它结束后重试；终态可用 `agent-wechat doctor --account <账号>` 查看")
_DERIVED_BUSY = ("另一个派生任务正在运行", "等它结束再试")
_VECTOR_BUSY = ("向量索引正被另一条构建写入，本次未执行",
                "另一个向量构建正在进行（MCP build_vector_index / CLI vector-build / sync 的"
                "向量阶段）：等它结束后再跑（不带 rebuild 会从水位线续跑）")


def _seed_marker(home: pathlib.Path) -> None:
    """只放锁文件的目录过不了数据目录闸门（`ensure_home_dirs`）：先放一个认得出的产物。"""
    (home / "tasks.json").write_text("{}")


@pytest.mark.parametrize("name, lock, exc_type, message, hint", [
    ("sync.lock", lambda: sync._sync_lock(), errors.HomeUnavailable,
     "无法建立同步锁：{exc}", "检查 AGENT_WECHAT_HOME 的权限与磁盘空间"),
    ("derived.lock", lambda: derived._lock(), errors.HomeUnavailable,
     "无法建立派生锁：{exc}", "检查 AGENT_WECHAT_HOME 的权限"),
    ("vector_build.lock", lambda: vector._build_lock(), errors.VectorError,
     "向量构建锁不可用：{lock}", "{exc}；请检查 AGENT_WECHAT_HOME 指向的位置是否可写"),
    ("tasks.json.lock", lambda: tasks._file_lock(), errors.HomeUnavailable,
     "任务锁不可用：{lock}",
     "{exc}；请检查 AGENT_WECHAT_HOME 指向的位置是否可写、磁盘是否有空间"),
])
def test_an_unopenable_lock_says_what_it_always_said(home, name, lock, exc_type, message, hint):
    (home / name).mkdir()                        # 锁路径是目录 → 打开必失败
    _seed_marker(home)
    with pytest.raises(exc_type) as e:
        with lock():
            pass
    cause = e.value.__cause__
    assert isinstance(cause, IsADirectoryError)
    assert type(e.value) is exc_type
    assert str(e.value) == message.format(exc=cause, lock=home / name)
    assert e.value.hint == hint.format(exc=cause, lock=home / name)


@pytest.mark.parametrize("name, lock", [
    ("passphrase.json.lock", lambda: keys._cache_lock(keys.lock_file())),
    ("shard_hints.json.lock", lambda: shard_hints._file_lock()),
])
def test_cache_locks_let_the_os_error_through(home, name, lock):
    (home / name).mkdir()
    with pytest.raises(IsADirectoryError):
        with lock():
            pass


@pytest.mark.parametrize("name, lock, exc_type, said", [
    ("sync.lock", lambda: sync._sync_lock(), errors.SyncBusy, _SYNC_BUSY),
    ("derived.lock", lambda: derived._lock(), errors.DerivedBusy, _DERIVED_BUSY),
    ("vector_build.lock", lambda: vector._build_lock(), errors.VectorBusy, _VECTOR_BUSY),
])
def test_a_held_job_lock_is_reported_not_waited_for(home, name, lock, exc_type, said):
    _seed_marker(home)
    with open(home / name, "a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with pytest.raises(exc_type) as e:
            with lock():
                pass
    assert (str(e.value), e.value.hint) == said


@pytest.mark.parametrize("name, lock", [
    ("passphrase.json.lock", lambda: keys._cache_lock(keys.lock_file())),
    ("tasks.json.lock", lambda: tasks._file_lock()),
    ("shard_hints.json.lock", lambda: shard_hints._file_lock()),
])
def test_read_modify_write_locks_wait_their_turn(home, name, lock):
    entered = threading.Event()

    def run() -> None:
        with lock():
            entered.set()

    with open(home / name, "a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        t = threading.Thread(target=run)
        t.start()
        assert not entered.wait(0.3)
        fcntl.flock(holder, fcntl.LOCK_UN)
    assert entered.wait(5)
    t.join(5)
