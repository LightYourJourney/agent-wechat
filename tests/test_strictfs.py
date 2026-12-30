"""`strictfs`：判不出来就抛，不答「没有」。

`pathlib` 的答案随 Python 版本变（链接成环、上级目录进不去），销毁与容器闸门却靠「判不出来就拒绝」。
这里把答案逐格写死，哪一版 Python 跑都得一样。
"""
import ast
import os
import pathlib

import pytest

import agent_wechat
from agent_wechat import strictfs

SRC = pathlib.Path(agent_wechat.__file__).parent
ASKS = ("exists", "is_dir", "is_file", "is_symlink")


@pytest.fixture()
def tree(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制")
    (tmp_path / "dir").mkdir()
    (tmp_path / "file").write_text("x")
    (tmp_path / "to-file").symlink_to(tmp_path / "file")
    (tmp_path / "to-dir").symlink_to(tmp_path / "dir")
    (tmp_path / "dangling").symlink_to(tmp_path / "gone")
    (tmp_path / "loop").symlink_to(tmp_path / "loop2")
    (tmp_path / "loop2").symlink_to(tmp_path / "loop")
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "inside").write_text("x")
    locked.chmod(0o000)
    try:
        yield tmp_path
    finally:
        locked.chmod(0o700)


@pytest.mark.parametrize("name, yes", [
    ("file", {"exists", "is_file"}),
    ("dir", {"exists", "is_dir"}),
    ("to-file", {"exists", "is_file", "is_symlink"}),
    ("to-dir", {"exists", "is_dir", "is_symlink"}),
    ("dangling", {"is_symlink"}),
    ("loop", {"is_symlink"}),
    ("loop/x", set()),
    ("gone", set()),
    ("file/x", set()),
    ("nul\0", set()),
])
def test_it_answers_when_it_can_tell(tree, name, yes):
    assert {ask for ask in ASKS if getattr(strictfs, ask)(tree / name)} == yes


@pytest.mark.parametrize("ask", ASKS)
@pytest.mark.parametrize("name", ["locked/inside", "locked/gone", "n" * 300], ids=["locked", "locked-gone", "too-long"])
def test_it_raises_when_it_cannot_tell(tree, name, ask):
    with pytest.raises(OSError):
        getattr(strictfs, ask)(tree / name)


@pytest.mark.parametrize("name", ["loop", "loop/x"])
def test_resolve_raises_on_a_loop(tree, name):
    with pytest.raises(RuntimeError):
        strictfs.resolve(tree / name)


@pytest.mark.parametrize("name, target", [
    ("to-file", "file"), ("to-dir/../file", "file"), ("dangling", "gone"), ("gone/x", "gone/x"),
    ("locked/inside", "locked/inside"),
])
def test_resolve_follows_links_and_accepts_what_is_not_there(tree, name, target):
    assert strictfs.resolve(tree / name) == tree.resolve() / target


@pytest.mark.parametrize("module", ["destroy", "exclusions", "private", "purge", "store"])
def test_the_gates_ask_only_through_it(module):
    """闸门所在的模块不直接问 pathlib：那样写在 3.12 上全绿，换一版 Python 才放行。"""
    raw = [f"{module}.py:{node.lineno} .{node.func.attr}()"
           for node in ast.walk(ast.parse((SRC / f"{module}.py").read_text(encoding="utf-8")))
           if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
           and node.func.attr in {*ASKS, "resolve"}
           and not (isinstance(node.func.value, ast.Name) and node.func.value.id == "strictfs")]
    assert not raw
