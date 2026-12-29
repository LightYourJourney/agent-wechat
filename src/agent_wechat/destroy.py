"""带闸门的目录销毁：删之前认出「删不干净」的条目，删的时候不跟随链接，删完确认名字不在了。

只认文件系统（**只 import 标准库**）：删哪些产物、拒绝时怎么说、索引里删哪些行，由 `purge` 决定。

两条共同的口径：
- 删名字不等于删字节：逃出删除面的符号链接、还有第二个名字的文件，都会造成「已清干净」的假象；
- 判不出来就当作「有」，宁可不删。
"""
from __future__ import annotations

import contextlib
import os
import pathlib
import shutil
import stat
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

_PURGING_INFIX = ".purging-"


def name_there(p: pathlib.Path) -> bool:
    """**这个路径名还在吗**——不跟随符号链接（悬空链接也算在），判不出来就抛。

    与 `exists()` 的分工：`exists()` 问「有没有内容」，悬空链接答「没有」，于是「说删了、
    链接还在、核查说干净」这种假象就成立了；这里问的是「这个名字还在不在」。
    与 `os.path.lexists()` 的分工：那个把 OSError 吞成 False——父目录不可搜索（EACCES）
    时它会对残留报「不在」，同样是假象。走 `Path.lstat()`（EACCES 会抛，由调用方翻成
    自己的项目异常），只有真的没有这个名字才返回 False。

    删除、核查与入口层的「删掉了没有」必须用**同一个**判据：另写一套 `exists()` 就会把悬空
    链接读成「已删除」。
    """
    try:
        p.lstat()
    except FileNotFoundError:
        return False
    return True


# ---------- 闸门：删之前找出「删不干净」的条目 ----------

@dataclass(frozen=True)
class Blockers:
    links: tuple[pathlib.Path, ...]     # 删掉之后还会在别处留下东西的符号链接（判不出来也算）；去重、保序
    hard: tuple[pathlib.Path, ...]      # 还有第二个名字的文件（判不出来也算）；去重、保序


def _escapes_roots(link: pathlib.Path, roots: Sequence[pathlib.Path]) -> bool:
    """该符号链接的目标**是否会在删掉这些根之后留下东西**，或**判不出来**——后者也返回 True。

    判据不是「目标在 home 之外」，而是「本次真正会被 rmtree 删掉的目录删完后，目标还会不会在」：
      · 本身是符号链接的根 `r` **绝不**把 `r.resolve()` 放入合法根集合 `rs`（`rmtree` 不会删除链接目标）；
      · 目标落在某个非链接删除根内 → 会随 rmtree 一并删掉 → False；
      · 目标不存在（断链）→ 删掉链接不留东西 → False；
      · 目标存在且在所有删除根之外、或解析/存在性判定出错 → 无法保证 → True（fail-closed）。
    """
    try:
        rs = [r.resolve(strict=False) for r in roots if not r.is_symlink()]
        target = link.resolve(strict=False)
    except (OSError, RuntimeError):
        return True
    try:
        if not target.exists():
            return False      # 断链：目标本就不存在，删掉链接不留任何东西
    except OSError:
        return True
    return not any(target.is_relative_to(r) for r in rs)


def _escapes_home(link: pathlib.Path, home: pathlib.Path) -> bool:
    """整棵 `home` 树版本的逃逸判定。"""
    return _escapes_roots(link, (home,))


def _raise_oserror(exc: OSError) -> None:
    raise exc


def _tree_entries(root: pathlib.Path) -> list[pathlib.Path]:
    """整树的每个条目。指向目录的符号链接也要收——os.walk 把它们放进 dirnames
    且不跟随（followlinks 默认 False），只遍历 filenames 会漏掉它们。

    根不存在时返回空列表；存在的不可读子目录由 `onerror=_raise_oserror` fail-closed 抛出
    （调用方拒绝删除），避免 `0o000` 子目录内藏匿逃逸符号链接/硬链接。
    """
    if not name_there(root):
        return []
    out: list[pathlib.Path] = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=_raise_oserror):
        for name in (*dirnames, *filenames):
            out.append(pathlib.Path(dirpath) / name)
    return out


def _has_another_name(p: pathlib.Path) -> bool:
    """这个路径在盘上**还有第二个名字**吗（硬链接）——判不出来也算有。

    删的是目录项：同 inode 的另一个名字不受影响，而报告与核查都会说「清干净了」。
    **目录恒不适用**：目录的 `st_nlink` 是 `2 + 子目录数`，天生 > 1（本机实测
    `~/.agent-wechat` 32,151 个**文件**的 nlink 全为 1，所以正常安装不会被误伤）。
    硬链接没有「目标」——两个名字是平的，谁也说不准另一个是不是也在删除面里，所以不像
    符号链接那样为树内的情形开例外。

    `lstat` 而不是 `stat`：符号链接要按链接**自身**的 nlink 算（链接的 nlink 通常为 1），
    目标是不是硬链接由目标那条路径自己负责。
    """
    try:
        st = p.lstat()
    except FileNotFoundError:
        return False                 # 这个名字本来就不在：没有第二个名字的问题（幂等路径）
    except OSError:
        return True                  # 判不出来就别删
    return not stat.S_ISDIR(st.st_mode) and st.st_nlink > 1


def _scan(entries: Iterable[pathlib.Path], roots: Sequence[pathlib.Path],
          links: list[pathlib.Path], hard: list[pathlib.Path]) -> None:
    """树内条目逐个判。两项互不排斥：树内链接放行的是「目标会一并删掉」，它自己有没有
    第二个名字另算。"""
    for p in entries:
        if p.is_symlink() and _escapes_roots(p, roots):
            links.append(p)
        if _has_another_name(p):
            hard.append(p)


def _blockers(links: list[pathlib.Path], hard: list[pathlib.Path]) -> Blockers:
    return Blockers(tuple(dict.fromkeys(links)), tuple(dict.fromkeys(hard)))


def blockers(dirs: Sequence[pathlib.Path], files: Sequence[pathlib.Path] = ()) -> Blockers:
    """`dirs` 整树删、`files` 逐个 unlink 时的拦路条目。两者都只给**本次真正要删的**：链接的
    目标落在别的待删目录里才放行，多给一个就等于替它作了担保。

    `files` 是链接就算（unlink 删的是链接，目标原样留存）。`dirs` 里本身是链接的那个只判它
    自己、不往下走——`os.walk` 会**跟随**根链接，列出来的全是目标的内部条目。顺序是先
    `files`、再按 `dirs` 依次。

    树里有读不了的子目录时抛 OSError（里面藏着什么无从知道），由调用方拒绝。
    """
    links: list[pathlib.Path] = []
    hard: list[pathlib.Path] = []
    for f in files:
        if f.is_symlink():
            links.append(f)
        if _has_another_name(f):
            hard.append(f)
    for d in dirs:
        if d.is_symlink():
            if _escapes_roots(d, dirs):
                links.append(d)
            continue
        _scan(_tree_entries(d), dirs, links, hard)
    return _blockers(links, hard)


def blockers_in_tree(root: pathlib.Path, *, first: Sequence[pathlib.Path] = ()) -> Blockers:
    """整棵 `root` 都要删时的拦路条目：指向树内的链接放行。`root` 本身是链接也算（排在树内
    条目之后）。

    `first` 是调用方单独点名的路径：其中指到树外的链接排在最前（报错只印第一条，先说点得出
    名字的那个），不在树里的也照查。读不了的子目录同 `blockers`，抛 OSError。
    """
    links = [p for p in first if p.is_symlink() and _escapes_home(p, root)]
    hard: list[pathlib.Path] = []
    _scan(_tree_entries(root), (root,), links, hard)
    if root.is_symlink():
        links.append(root)
    return _blockers(links, hard)


# ---------- 删 ----------

def tree_size(root: pathlib.Path) -> int:
    """整树的字节数（只读元数据）。

    os.walk 默认吞掉遍历中的 OSError——与「部分失败继续」同一语义：算不准的项不计入，
    不因为一个不可读的子目录就让整次汇报失败。
    """
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                continue
    return total


def remove(path: pathlib.Path, kind: str) -> bool:
    """删一个文件（`kind == "file"`）或一棵目录树，返回是否真的删掉了东西；删不动抛 OSError。

    入口重查存在性：调用方往往是「先出计划 → 用户确认 → 再执行」，两步之间路径可能已被删掉，
    那算**成功**（返回 False）而不是失败。

    **判据是 `name_there`，不是 `exists()`**：`exists()` 跟随符号链接，悬空链接答「没有」，
    于是一个悬空的 `media/` 会走进幂等短路——报「已删除 0 项」、退 0，而同一份输出里的核查
    说它还在。判据只有一处时，「报告说删了」与「核查说还在」不可能打架。
    """
    if not name_there(path):
        return False
    if kind == "file":
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path)
    return True


def leftovers(root: pathlib.Path) -> tuple[pathlib.Path, ...]:
    """上次整树删除中途被打断留下的同级改名目录（`<目录名>.purging-*`，见 `remove_tree`）。
    只认真实目录（符号链接不认）；父目录读不了就当没有。"""
    prefix = root.name + _PURGING_INFIX
    try:
        names = sorted(n for n in os.listdir(root.parent) if n.startswith(prefix))
    except OSError:
        return ()
    out = []
    for n in names:
        q = root.parent / n
        with contextlib.suppress(OSError):
            if stat.S_ISDIR(q.lstat().st_mode):
                out.append(q)
    return tuple(out)


def remove_tree(root: pathlib.Path, failed: list[tuple[pathlib.Path, str]], *,
                last: Sequence[str] = ()) -> pathlib.Path:
    """整树删除：**先把目录原子改名为同级的 `<名>.purging-<pid>-<ns>`，再删**。`last` 里的
    顶层名字最后删。返回最后要删的那棵树的根（改名成功时是改名后的目录，否则是 `root`），
    供调用方核对。

    改名之后再进场的写入者看到目录不在，建的是一个全新的目录——不会写进正在删的树，也不会
    让收尾的 rmdir 失败。改名失败（父目录不可写等）时退回原地删。中途被打断留下的改名目录
    由 `leftovers` 找出、`remove_leftover` 清掉。

    **按目录 fd 删，不按路径删**：调用方的安全检查到这里之间有时间窗，这期间目录被换成符号
    链接时，逐条路径删会跟随链接、清空链接目标。`O_NOFOLLOW` 打开拿到 fd 之后，改名再核对
    改名出去的正是这个 fd 指的目录（不是就改回去、一个字节都不删），列条目与删除都相对这个
    fd（`dir_fd=`）；打开就遇到链接（ELOOP）时记进 `failed`，一个字节都不删。
    部分失败不中止（同 `rmtree` 的 onexc 语义），逐条记进 `failed`。
    """
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        failed.append((root, str(exc)))
        return root
    try:
        moved = _rename_aside(root, fd, failed)
        if moved is None:
            return root
        _clear_dir_fd(fd, moved, failed, last)
    finally:
        os.close(fd)
    try:
        moved.rmdir()      # rmdir 不跟随末级链接（是链接时 ENOTDIR），照实进 failed
    except OSError as exc:
        failed.append((moved, str(exc)))
    return moved


def _rename_aside(home: pathlib.Path, fd: int,
                  failed: list[tuple[pathlib.Path, str]]) -> pathlib.Path | None:
    """把 `home` 改名到同级临时名并核对身份。返回要删的树根；身份不符 → 改回去并返回 None。"""
    tmp = home.with_name(f"{home.name}{_PURGING_INFIX}{os.getpid()}-{time.time_ns()}")
    try:
        os.rename(home, tmp)
    except OSError:
        return home                       # 退回原地删
    try:
        st, fst = os.lstat(tmp), os.fstat(fd)
        same = (st.st_dev, st.st_ino) == (fst.st_dev, fst.st_ino)
    except OSError:
        same = False
    if same:
        return tmp
    # 改名改走的不是刚才打开并检查过的那个目录（期间被替换了）：改回去，一个字节都不删
    with contextlib.suppress(OSError):
        os.rename(tmp, home)
    failed.append((home, "数据目录在检查与删除之间被替换，未删除"))
    return None


def _clear_dir_fd(fd: int, root: pathlib.Path, failed: list[tuple[pathlib.Path, str]],
                  last: Sequence[str]) -> None:
    """删掉 fd 所指目录里的全部条目（相对 fd，不跟随链接）；`last` 里的名字最后删。"""
    def onexc(_fn: object, p: str | os.PathLike, exc: BaseException) -> None:
        q = pathlib.Path(p)
        failed.append((q if q.is_absolute() else root / q, str(exc)))

    try:
        with os.scandir(fd) as it:
            names = sorted(e.name for e in it)
    except OSError as exc:
        failed.append((root, str(exc)))
        return
    for name in [n for n in names if n not in last] + [n for n in last if n in names]:
        try:
            if stat.S_ISDIR(os.lstat(name, dir_fd=fd).st_mode):
                shutil.rmtree(name, dir_fd=fd, onexc=onexc)
            else:
                os.unlink(name, dir_fd=fd)       # 文件与符号链接：只删名字，不跟随
        except OSError as exc:
            onexc(None, name, exc)


def remove_leftover(root: pathlib.Path, failed: list[tuple[pathlib.Path, str]], *,
                    last: Sequence[str] = ()) -> None:
    """不改名的整树删除（清上次遗留的改名目录用）：O_NOFOLLOW 打开、按 fd 清空、再 rmdir。"""
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        failed.append((root, str(exc)))
        return
    try:
        _clear_dir_fd(fd, root, failed, last)
    finally:
        os.close(fd)
    try:
        root.rmdir()
    except OSError as exc:
        failed.append((root, str(exc)))
