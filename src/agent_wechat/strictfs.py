"""对路径的提问：判不出来就抛，不答「没有」。**只用标准库**。

`pathlib` 的答案随 Python 版本变：
- 链接成环：`resolve()` 在 3.12 抛 `RuntimeError`，3.13 起原样交回没解开的路径；
- 上级目录进不去：`exists()`、`is_symlink()` 这一族到 3.13 抛 `PermissionError`，3.14 起答 False。

所以全包不直接问 `Path.exists()` / `is_*()`：判不出来要停下、要照实说的（销毁与写入闸门，「不在」会让人做错事的
提示）从这里问，进不去也算没有的（找产物、找可选的命令与模型）用 `os.path` 那一族，各版答得一样。
"""
from __future__ import annotations

import errno
import pathlib
import stat

# 名字或途中的目录不在、链接成环：确实打不开，算「没有」；其余错误是判不出来
_ABSENT = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)


def resolve(p: pathlib.Path) -> pathlib.Path:
    """`Path.resolve()`；不存在的路径照常解析，链接成环抛 `RuntimeError`。"""
    out = p.resolve()
    try:
        out.stat()
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RuntimeError(f"Symlink loop from {str(out)!r}") from exc
    return out


def _mode(p: pathlib.Path, *, follow: bool = True) -> int:
    """`st_mode`；没有这个路径 → 0。"""
    try:
        return (p.stat() if follow else p.lstat()).st_mode
    except OSError as exc:
        if exc.errno not in _ABSENT:
            raise
    except ValueError:            # 含 NUL 或编不出来的字符：盘上不会有
        pass
    return 0


def exists(p: pathlib.Path) -> bool:
    """跟随链接；悬空链接算没有（问「这个名字还在不在」用 `destroy.name_there`）。"""
    return _mode(p) != 0


def is_dir(p: pathlib.Path) -> bool:
    return stat.S_ISDIR(_mode(p))


def is_file(p: pathlib.Path) -> bool:
    return stat.S_ISREG(_mode(p))


def is_symlink(p: pathlib.Path) -> bool:
    return stat.S_ISLNK(_mode(p, follow=False))


def broken_link(p: pathlib.Path) -> pathlib.Path | None:
    """`p` 或它的某级上级是断开的链接（外置盘没插、目标挪走了）→ 交回那条链接，否则 None。
    这时 `p` 和它下面的东西看起来都「不存在」，盘插回来又全在：要说「没有 / 已清空」之前先问这一句。"""
    for node in (p, *p.parents):
        if is_symlink(node):
            return None if exists(node) else node
        if exists(node):
            return None
    return None
