"""带闸门的目录销毁：两条销毁路径拒绝同一批东西，以及 `destroy` 各函数自己的约定。

全部在 tmp_path 里；`lsof` 打桩（conftest 禁起真实外部命令）。
"""
from __future__ import annotations

import os
import pathlib

import pytest

from agent_wechat import destroy, errors, keys, private, purge, store, tasks

from helpers import mk_row

ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_friend01"


@pytest.fixture
def home(tmp_path, monkeypatch) -> pathlib.Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    monkeypatch.setattr(tasks, "TASKS_FILE", home / "tasks.json")
    monkeypatch.setattr(purge, "_run",
                        lambda *a, **kw: type("R", (), {"stdout": "", "stderr": "",
                                                        "returncode": 0})())
    return home


def _files_under(root: pathlib.Path) -> dict[str, tuple]:
    """整棵树的现状（不跟随链接）：类型、内容或指向。"""
    out: dict[str, tuple] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in (*dirnames, *filenames):
            p = pathlib.Path(dirpath) / name
            if p.is_symlink():
                out[str(p)] = ("link", os.readlink(p))
            elif p.is_dir():
                out[str(p)] = ("dir",)
            else:
                out[str(p)] = ("file", p.read_bytes())
    return out


def _db_rows() -> tuple[list, list]:
    """索引里的消息行与排除清单。"""
    with store.open() as con:
        return ([tuple(r) for r in con.execute(
                    "SELECT msg_key, content FROM messages ORDER BY msg_key")],
                [tuple(r) for r in con.execute(
                    "SELECT msg_key FROM exclusions.excluded ORDER BY msg_key")])


# ---------- 两条销毁路径拒绝同一批东西 ----------

def _escaping_link(d: pathlib.Path, outside: pathlib.Path):
    (d / "leak").symlink_to(outside / "secret.txt")
    return (d / "leak").unlink


def _link_to_nothing(d: pathlib.Path, outside: pathlib.Path):
    """目标现在不在（外置盘没插也是这样）：插回来又在了，删掉链接不等于删掉它。"""
    (d / "unplugged").symlink_to(outside / "disk" / "secret.txt")
    return (d / "unplugged").unlink


def _hard_link(d: pathlib.Path, outside: pathlib.Path):
    os.link(outside / "secret.txt", d / "second-name")
    return (d / "second-name").unlink


def _hard_linked_link(d: pathlib.Path, outside: pathlib.Path):
    """树内链接本身还有树外的第二个名字：删掉这个名字，那个名字（及它记着的路径）还在。"""
    (d / "alias").symlink_to(d / "index.html")
    os.link(d / "alias", outside / "alias-2", follow_symlinks=False)
    return (outside / "alias-2").unlink


def _sealed_subdir(d: pathlib.Path, outside: pathlib.Path):
    if os.geteuid() == 0:
        pytest.skip("root 不受 chmod 000 限制")
    sealed = d / "sealed"
    sealed.mkdir()
    sealed.chmod(0o000)

    def undo():
        sealed.chmod(0o700)
        sealed.rmdir()
    return undo


BLOCKERS = {
    # 名字: (造出来并返回撤掉它的函数, 按范围那条的文案, --chat 那条的文案)
    "escaping_link": (_escaping_link, "待删路径是符号链接", "链接指向待删目录之外"),
    "link_to_nothing": (_link_to_nothing, "待删路径是符号链接", "链接指向待删目录之外"),
    "hard_link": (_hard_link, "待删路径存在硬链接", "处硬链接"),
    "hard_linked_link": (_hard_linked_link, "待删路径存在硬链接", "处硬链接"),
    "sealed_subdir": (_sealed_subdir, "无法判定待删路径是否为符号链接",
                      "无法判定导出目录里的链接状态"),
}


@pytest.mark.parametrize("path", ["media", "chat"])
@pytest.mark.parametrize("blocker", sorted(BLOCKERS))
def test_both_purge_paths_refuse_the_same_blockers(tmp_path, home, blocker, path):
    add, media_says, chat_says = BLOCKERS[blocker]
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("树外明文")
    with store.open() as con:
        store.upsert_batch(con, [mk_row(ACCT, CHAT, 1, "一条消息")])
    d = purge.chat_export_dir(ACCT, CHAT)
    d.mkdir(parents=True)
    (d / "index.html").write_text("导出物")

    def run():
        if path == "media":
            return purge.execute(purge.plan(frozenset({"media"})))
        return purge.execute_chat(purge.plan_chat([{"account": ACCT, "chat_id": CHAT}]))

    undo = add(d, outside)
    try:
        rows = _db_rows()
        before = _files_under(d.parent.parent), _files_under(outside)
        with pytest.raises(errors.PurgeRefused) as ei:
            run()
        assert (media_says if path == "media" else chat_says) in str(ei.value)
        assert (_files_under(d.parent.parent), _files_under(outside)) == before, \
            "拒绝时一个字节都不删"
        assert _db_rows() == rows, "索引行与排除清单不许动"
    finally:
        undo()

    # 正对照：同一棵树去掉那一处就能删——否则上面的「拒绝」可能来自别的原因
    report = run()
    if path == "media":
        assert report.failed == () and not (home / "media").exists()
    else:
        assert report[0].export_removed is True and not d.exists()
        assert _db_rows()[0] == []


@pytest.mark.parametrize("path,order", [
    ("media", ["link", "hard", "task", "holder"]),
    ("chat", ["task", "link", "hard"]),                      # 按会话删不查 lsof：常驻的 MCP server 也开着索引
])
def test_each_purge_path_reports_its_blockers_in_a_fixed_order(tmp_path, home, monkeypatch, path, order):
    """几处毛病同时在时先报哪个。`lsof` 会顺着链接报出不相干的进程：它要是排到前面，用户先去停的就是那个。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("树外明文")
    with store.open() as con:
        store.upsert_batch(con, [mk_row(ACCT, CHAT, 1, "一条消息")])
    d = purge.chat_export_dir(ACCT, CHAT)
    d.mkdir(parents=True)
    (d / "index.html").write_text("导出物")
    held, busy = [4242], [{"id": "t1", "kind": "export", "status": "running"}]
    real_running = tasks.running
    monkeypatch.setattr(tasks, "running", lambda **k: [*real_running(**k), *busy])

    def holders(_p):
        assert path == "media", "按会话删不该查占用"
        return list(held)

    monkeypatch.setattr(purge, "_holders", holders)
    undo = {"link": _escaping_link(d, outside), "hard": _hard_link(d, outside),
            "task": busy.clear, "holder": held.clear}
    says = {"link": BLOCKERS["escaping_link"], "hard": BLOCKERS["hard_link"],
            "task": (None, "有长任务正在运行（export），拒绝销毁", "有长任务正在运行（export），拒绝按会话销毁"),
            "holder": (None, "被 pid 4242 持有", "")}

    def run():
        if path == "media":
            return purge.execute(purge.plan(frozenset({"media"})))
        return purge.execute_chat(purge.plan_chat([{"account": ACCT, "chat_id": CHAT}]))

    for name in order:
        with pytest.raises(errors.PurgeRefused) as ei:
            run()
        assert says[name][1 if path == "media" else 2] in str(ei.value), name
        undo[name]()
    run()                                                      # 正对照：全撤掉就能删
    assert not d.exists()


# ---------- 整个 media/ 在外置盘上 ----------

def test_no_purge_vouches_for_exports_on_an_unplugged_disk(tmp_path, home):
    """`media/` 是指到外置盘的链接、盘没插：每个会话目录看起来都「不存在」，照走就报「已删除」、立碑、退 0，
    而插回来明文还在。"""
    disk, unplugged = tmp_path / "disk", tmp_path / "unplugged"
    disk.mkdir()
    with store.open() as con:
        store.upsert_batch(con, [mk_row(ACCT, CHAT, 1, "一条消息")])
    (home / "media").symlink_to(disk, target_is_directory=True)
    d = purge.chat_export_dir(ACCT, CHAT)
    d.mkdir(parents=True)
    (d / "index.html").write_text("导出物")
    target = [{"account": ACCT, "chat_id": CHAT}]
    plan, everything = purge.plan_chat(target), purge.plan(frozenset(), all_=True)
    rows = _db_rows()

    disk.rename(unplugged)
    for attempt in (lambda: purge.plan_chat(target), lambda: purge.execute_chat(plan)):
        with pytest.raises(errors.PurgeRefused, match="导出目录现在够不着"):
            attempt()
    with pytest.raises(errors.PurgeRefused, match="待删路径是符号链接"):
        purge.execute(everything)
    assert _db_rows() == rows and (home / "media").is_symlink()

    unplugged.rename(disk)                     # 插回来：同一份计划照常删干净
    assert purge.execute_chat(plan)[0].export_removed and not d.exists()
    assert _db_rows()[0] == []


# ---------- 报错里印的第一条 ----------

def test_named_paths_are_reported_before_entries_inside_the_trees(tmp_path, home):
    """按范围：待删路径本身是逃逸链接时，它排在别的树里的条目之前。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    (home / "media").mkdir()
    (home / "media" / "leak").symlink_to(outside)
    (home / "tmp").symlink_to(outside)
    with pytest.raises(errors.PurgeRefused) as ei:
        purge.execute(purge.plan(frozenset({"media", "tmp"})))
    assert f"共 2 处，拒绝删除：{home / 'tmp'}（另有 1 处）" in str(ei.value)


def test_all_reports_artifact_paths_before_stray_entries(tmp_path, home, monkeypatch):
    """`--all`：已知产物本身是逃逸链接时排在整树扫描到的其它条目之前（即使遍历顺序靠后）。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "k").write_text("{}")
    (home / "index.db").write_bytes(b"x")
    (home / "aaa").symlink_to(outside)
    (home / "zsub").mkdir()
    nested = home / "zsub" / "passphrase.json"
    nested.symlink_to(outside / "k")
    monkeypatch.setattr(keys, "CACHE_FILE", nested)
    with pytest.raises(errors.PurgeRefused) as ei:
        purge.execute(purge.plan(frozenset(), all_=True))
    assert f"共 2 处，拒绝删除：{nested}（另有 1 处）" in str(ei.value)


def test_purge_all_deletes_the_task_registry_and_its_lock_last(home, monkeypatch):
    """删除期间的在飞记录要一直在：名字排在注册表之后的条目也得先删。"""
    (home / "index.db").write_bytes(b"x")
    (home / "zzz.bin").write_bytes(b"x")
    deleted: list[str] = []
    real_unlink = os.unlink

    def spy(p, *a, **kw):
        if "dir_fd" in kw:
            deleted.append(str(p))
        return real_unlink(p, *a, **kw)

    monkeypatch.setattr(os, "unlink", spy)
    report = purge.execute(purge.plan(frozenset(), all_=True))
    assert report.home_removed and not report.failed, report
    assert "zzz.bin" in deleted
    assert deleted[-2:] == [tasks.TASKS_FILE.name, tasks.lock_file().name], deleted


# ---------- blockers ----------

def test_blockers_lets_a_link_into_another_doomed_dir_through(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (b / "f").write_text("x")
    (a / "to-b").symlink_to(b / "f")
    assert destroy.blockers([a, b]) == destroy.Blockers((), ())
    assert destroy.blockers([a]).links == (a / "to-b",), "b 不在删除面里时，同一条链接就是逃逸"


def test_blockers_reports_a_link_that_leaves_the_tree(tmp_path):
    d, outside = tmp_path / "d", tmp_path / "outside"
    d.mkdir()
    outside.write_text("x")
    (d / "out").symlink_to(outside)
    assert destroy.blockers([d]) == destroy.Blockers((d / "out",), ())


def test_blockers_judges_a_dangling_link_by_where_it_points(tmp_path):
    """指到树内的：树看得见，确实没有那样东西。指到树外的：看不见，不等于没有。"""
    d = tmp_path / "d"
    d.mkdir()
    (d / "inside").symlink_to(d / "nowhere")
    assert destroy.blockers([d]) == destroy.Blockers((), ())
    (d / "outside").symlink_to(tmp_path / "nowhere")
    assert destroy.blockers([d]) == destroy.Blockers((d / "outside",), ())


def test_blockers_counts_a_link_whose_target_cannot_be_probed(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root 不受 chmod 000 限制")
    d, sealed = tmp_path / "d", tmp_path / "sealed"
    d.mkdir()
    sealed.mkdir()
    (d / "blind").symlink_to(sealed / "x")
    sealed.chmod(0o000)
    try:
        assert destroy.blockers([d]).links == (d / "blind",)
    finally:
        sealed.chmod(0o700)


def test_blockers_counts_a_file_it_cannot_stat_as_hard_linked(tmp_path, monkeypatch):
    f = tmp_path / "f"
    f.write_text("x")
    real = pathlib.Path.lstat
    calls = []

    def lstat(self):
        if self == f:
            calls.append(self)
            if len(calls) > 1:          # 第一次是判「是不是链接」，之后是数名字
                raise PermissionError(13, "denied（桩）")
        return real(self)

    monkeypatch.setattr(pathlib.Path, "lstat", lstat)
    assert destroy.blockers([], [f]).hard == (f,)


def test_blockers_judges_a_linked_dir_by_itself_without_walking_it(tmp_path):
    outside, other = tmp_path / "outside", tmp_path / "other"
    outside.mkdir()
    other.mkdir()
    (tmp_path / "secret").write_text("x")
    (outside / "inner-leak").symlink_to(tmp_path / "secret")
    os.link(tmp_path / "secret", outside / "inner-hard")
    d = tmp_path / "d"
    d.symlink_to(outside)
    assert destroy.blockers([d]) == destroy.Blockers((d,), ())
    into = tmp_path / "into"
    into.symlink_to(other)
    assert destroy.blockers([into, other]) == destroy.Blockers((), ())


def test_blockers_refuses_every_link_among_the_named_files(tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    (d / "f").write_text("x")
    inward, dangling = tmp_path / "inward", tmp_path / "dangling"
    inward.symlink_to(d / "f")
    dangling.symlink_to(tmp_path / "nowhere")
    assert destroy.blockers([d], [inward, dangling]).links == (inward, dangling)


def test_blockers_counts_second_names_but_never_directories(tmp_path):
    d = tmp_path / "d"
    (d / "sub" / "subsub").mkdir(parents=True)
    named = tmp_path / "named"
    named.write_text("x")
    os.link(named, d / "sub" / "again")
    got = destroy.blockers([d], [named, named])
    assert got.hard == (named, d / "sub" / "again"), "去重保序，且目录的 st_nlink > 1 不算"


def test_blockers_in_tree_lets_inward_links_through_and_reports_a_linked_root_last(tmp_path):
    real = tmp_path / "real"
    (real / "sub").mkdir(parents=True)
    (real / "sub" / "f").write_text("x")
    (real / "inward").symlink_to(real / "sub")
    assert destroy.blockers_in_tree(real) == destroy.Blockers((), ())

    link = tmp_path / "link"
    link.symlink_to(real)
    (tmp_path / "secret").write_text("x")
    (real / "leak").symlink_to(tmp_path / "secret")
    got = destroy.blockers_in_tree(link)
    # 根是链接时没有哪个删除根能接住树内链接的目标，根自己排在树内条目之后
    assert set(got.links[:-1]) == {link / "inward", link / "leak"} and got.links[-1] == link


# ---------- remove_tree / remove_leftover / leftovers ----------

class _Stop(BaseException):
    """模拟删到一半被打断（不走任何 `except OSError`）。"""


def test_remove_tree_deletes_the_named_entries_last(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    for name in ("0-registry", "a.bin", "z.bin"):    # 按名字排序时注册表本该最先删
        (root / name).write_bytes(b"x")
    real_unlink = os.unlink
    done: list[str] = []

    def stop_after_two(p, *a, **kw):
        if len(done) == 2:
            raise _Stop
        real_unlink(p, *a, **kw)
        done.append(str(p))

    with monkeypatch.context() as m, pytest.raises(_Stop):      # 桩只在这一步生效：pytest 收尾也要用 unlink
        m.setattr(os, "unlink", stop_after_two)
        destroy.remove_tree(root, [], last=["0-registry"])
    (moved,) = destroy.leftovers(root)
    assert done == ["a.bin", "z.bin"]
    assert [p.name for p in moved.iterdir()] == ["0-registry"]


def test_remove_tree_falls_back_to_deleting_in_place(tmp_path, monkeypatch):
    root = tmp_path / "data"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "f").write_bytes(b"x")
    called = []

    def no_rename(src, dst, *a, **kw):
        called.append(src)
        raise PermissionError(13, "Permission denied（桩）")

    monkeypatch.setattr(os, "rename", no_rename)
    failed: list = []
    assert destroy.remove_tree(root, failed) == root
    assert called == [root] and not failed and not root.exists()


def test_remove_tree_deletes_nothing_when_the_dir_was_swapped(tmp_path, monkeypatch):
    root, victim = tmp_path / "data", tmp_path / "victim"
    for d in (root, victim):
        d.mkdir()
        (d / "keep").write_text(d.name)
    real_rename = os.rename
    swapped = []

    def swap_then_rename(src, dst, *a, **kw):
        if not swapped:                      # 打开 fd 之后、改名之前，目录被换掉
            swapped.append(True)
            real_rename(root, tmp_path / "original")
            real_rename(victim, root)
        return real_rename(src, dst, *a, **kw)

    monkeypatch.setattr(os, "rename", swap_then_rename)
    failed: list = []
    assert destroy.remove_tree(root, failed) == root
    assert swapped and [p for p, _ in failed] == [root] and "被替换" in failed[0][1]
    assert (root / "keep").read_text() == "victim"
    assert (tmp_path / "original" / "keep").read_text() == "data"


@pytest.mark.parametrize("delete", [destroy.remove_tree, destroy.remove_leftover])
def test_tree_removal_does_not_follow_a_linked_root(tmp_path, delete):
    real = tmp_path / "real"
    real.mkdir()
    (real / "keep").write_text("x")
    link = tmp_path / "data"
    link.symlink_to(real)
    failed: list = []
    delete(link, failed)
    assert [p for p, _ in failed] == [link]
    assert link.is_symlink() and (real / "keep").read_text() == "x"


def test_remove_tree_does_not_follow_a_linked_root_when_it_cannot_rename(tmp_path, monkeypatch):
    """改名失败时退回原地删，那条路上没有改名后的身份核对：链接只能在打开时就挡住，
    否则清空的是链接目标。"""
    real = tmp_path / "real"
    real.mkdir()
    (real / "keep").write_text("x")
    link = tmp_path / "data"
    link.symlink_to(real)
    monkeypatch.setattr(os, "rename",
                        lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, "denied（桩）")))
    failed: list = []
    destroy.remove_tree(link, failed)
    assert [p for p, _ in failed] == [link]
    assert link.is_symlink() and (real / "keep").read_text() == "x"


def test_remove_leftover_deletes_without_renaming(tmp_path, monkeypatch):
    root = tmp_path / "data.purging-1-2"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "f").write_bytes(b"x")
    monkeypatch.setattr(os, "rename",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该改名")))
    failed: list = []
    destroy.remove_leftover(root, failed)
    assert not failed and not root.exists()


def test_leftovers_only_lists_real_renamed_siblings(tmp_path):
    home = tmp_path / "data"
    (tmp_path / "data.purging-1-2").mkdir()
    (tmp_path / "data.purging-3-4").symlink_to(tmp_path / "data.purging-1-2")
    (tmp_path / "data.purging-5-6").write_text("x")
    (tmp_path / "other.purging-1-2").mkdir()
    assert destroy.leftovers(home) == (tmp_path / "data.purging-1-2",)


# ---------- remove ----------

def test_remove_deletes_a_file_or_a_tree_and_is_idempotent(tmp_path):
    f, d = tmp_path / "f", tmp_path / "d"
    f.write_bytes(b"x")
    (d / "sub").mkdir(parents=True)
    assert destroy.remove(f, "file") is True and not f.exists()
    assert destroy.remove(d, "dir") is True and not d.exists()
    assert destroy.remove(f, "file") is False and destroy.remove(d, "dir") is False


def test_remove_never_deletes_through_a_link(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep").write_text("x")
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(OSError):
        destroy.remove(link, "dir")
    assert link.is_symlink() and (target / "keep").exists()
    assert destroy.remove(link, "file") is True
    assert not os.path.lexists(link) and (target / "keep").exists()


def test_remove_does_not_count_a_dangling_dir_link_as_gone(tmp_path):
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "nowhere")
    with pytest.raises(OSError):                 # 名字还在：不许当「本来就不在」
        destroy.remove(link, "dir")
    assert destroy.name_there(link)
    assert destroy.remove(link, "file") is True and not destroy.name_there(link)
