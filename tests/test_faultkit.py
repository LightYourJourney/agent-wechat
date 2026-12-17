import os, pathlib, shutil, subprocess, pytest
from agent_wechat import errors
from faultkit import Fault, install, expect_project_error, hash_tree


def test_write_text_enospc_fires_once(tmp_path, monkeypatch):
    inj = install([Fault("write_text", "ENOSPC", path=str(tmp_path / "a"), nth=1)])
    try:
        with pytest.raises(OSError) as ei:
            (tmp_path / "a").write_text("x")
        assert ei.value.errno == 28
        inj.assert_fired()
        assert not (tmp_path / "a").exists()
    finally:
        inj.undo()


def test_short_write_leaves_partial_then_raises(tmp_path, monkeypatch):
    p = tmp_path / "a"
    inj = install([Fault("write_text", "SHORT_WRITE", path=str(p))])
    try:
        with pytest.raises(OSError):
            p.write_text("abcdef")
        assert p.exists() and p.read_text() == "abc"
    finally:
        inj.undo()


def test_expect_project_error_requires_hint_and_keyword():
    def boom():
        raise errors.PrivateArtifactRefused("拒绝写进容器", hint="换目录")
    expect_project_error(boom, keyword="容器")


def test_hash_tree_changes_with_content(tmp_path):
    (tmp_path / "a").write_text("1")
    h1 = hash_tree(tmp_path)
    (tmp_path / "a").write_text("2")
    assert hash_tree(tmp_path) != h1


def test_path_matcher_ignores_other_paths(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    inj = install([Fault("write_text", "EACCES", path=str(a))])
    try:
        b.write_text("x")
        assert b.read_text() == "x"
        assert not inj.fired
        with pytest.raises(OSError) as ei:
            a.write_text("x")
        assert ei.value.errno == 13
        inj.assert_fired()
        assert not a.exists()
    finally:
        inj.undo()


def test_nth_matcher_fires_only_on_nth_call(tmp_path):
    p = tmp_path / "a"
    inj = install([Fault("write_text", "EACCES", nth=2)])
    try:
        p.write_text("one")
        assert p.read_text() == "one"
        assert not inj.fired
        with pytest.raises(OSError) as ei:
            p.write_text("two")
        assert ei.value.errno == 13
        assert p.read_text() == "one"
        inj.assert_fired()
    finally:
        inj.undo()


def test_keyword_call_forms_do_not_crash(tmp_path):
    p = tmp_path / "a"
    inj = install([Fault("write_text", "SHORT_WRITE", path=str(p))])
    try:
        with pytest.raises(OSError):
            p.write_text(data="abcdef")
        assert p.read_text() == "abc"
        inj.assert_fired()
    finally:
        inj.undo()
    inj = install([Fault("subprocess.run", "SUBPROCESS_NONZERO")])
    try:
        r = subprocess.run(args=["true"], capture_output=True, text=True)
        assert isinstance(r, subprocess.CompletedProcess) and r.returncode == 1
        inj.assert_fired()
    finally:
        inj.undo()


def test_copy2_binds_destination(tmp_path):
    src = tmp_path / "src"
    src.write_text("payload")
    ok, bound = tmp_path / "ok", tmp_path / "bound"
    inj = install([Fault("shutil.copy2", "EACCES", path=str(bound))])
    try:
        shutil.copy2(src, ok)
        assert ok.read_text() == "payload"
        assert not inj.fired
        with pytest.raises(OSError) as ei:
            shutil.copy2(src, bound)
        assert ei.value.errno == 13
        inj.assert_fired()
        assert not bound.exists()
    finally:
        inj.undo()


def test_callsite_binding_fires_only_at_that_line(tmp_path):
    """callsite 绑定：同一 API 的两个调用点，只有一个命中（矩阵逐格注入的基础）。"""
    from _callsite_probe import hit, miss
    inj = install([Fault("write_text", "EACCES",
                         callsite=("_callsite_probe.py", 5))])
    try:
        miss(tmp_path / "m")                 # 另一行：不得命中
        assert not inj.fired, "非目标调用点不得命中"
        with pytest.raises(OSError):
            hit(tmp_path / "h")              # 目标行：必须命中
        inj.assert_fired()
    finally:
        inj.undo()


def test_install_undo_leaves_no_trace():
    """装→撤之后，包内**每一个**子模块属性都必须回到装之前的值。

    守的是两类**静默失效**（本周期各踩过一次）：
    ① 模块级别名（`purge._run = subprocess.run`）没被还原 ⇒ 同一进程里后一格拿到死桩，
       故障永远打不中，矩阵把真缺陷报成「未命中」；
    ② 子模块**惰性导入**发生在注入期间 ⇒ `X = subprocess.run` 把当时的桩永久绑进模块属性，
       撤注入也拿不回来。
    """
    import importlib
    import pkgutil
    import subprocess

    import faultkit as _fk

    from agent_wechat import __name__ as pkg_name
    from agent_wechat import __path__ as pkg_path

    mods = []
    for m in pkgutil.iter_modules(pkg_path):
        mods.append(importlib.import_module(f"{pkg_name}.{m.name}"))

    def snapshot():
        out = {}
        for mod in mods:
            for attr, val in vars(mod).items():
                if callable(val) and getattr(val, "__module__", None) in (
                        "subprocess", "shutil", "os", "pathlib", "sqlite3"):
                    out[(mod.__name__, attr)] = val
        return out

    before = snapshot()
    inj = _fk.install([_fk.Fault("subprocess.run", "SUBPROCESS_START_FAIL")])
    inj.undo()
    after = snapshot()
    changed = [k for k in before if before[k] is not after.get(k)]
    assert not changed, f"撤注入后这些模块属性没还原（后一格会拿到死桩）：{changed}"
    assert subprocess.run is not None
