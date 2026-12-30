"""私有产物：路径解析（纯函数 + 常量）与文件系统安全原语。

本模块是「私有产物」规则的唯一拥有者——路径常量与推导（`HOME_DIR`、`CONTAINER_DATA`、
`XWECHAT_FILES`、`account_dirs` 等）、数据目录顶层的产物清单（`HOME_ENTRIES` / `home_path`）、
微信容器/数据目录位置写闸门、私有文件族与目录树的 0600/0700 加固（`harden_file_family` /
`ensure_tree`）、私有追加与文件锁（`open_append_private` / `file_lock`）、
以及原子写（`atomic_write` / `atomic_copy` / `sweep_stale_tmp`）。安全/策略拒绝一律抛
`errors.PrivateArtifactRefused`；真写不动的 I/O 失败由调用方按语境翻成各自的项目异常。

实测路径结构（WeChat 4.1.13, macOS 沙盒容器）：
    ~/Library/Containers/com.tencent.xinWeChat/Data/Documents/
    ├── xwechat_files/<wxid>_<hex4>/          # 账号数据目录（wxid 带后缀）
    │   └── db_storage/{message,session,contact,...}/*.db
    ├── xwechat_files/all_users/login/<wxid>/ # key_info.db / key_info.dat（裸 wxid）
    └── app_data/login/<wxid>/key_info.dat    # 每次登录重写（裸 wxid）
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import pathlib
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import BinaryIO, Literal, TextIO

from . import strictfs
from .errors import HomeUnavailable, MediaOutputError, PrivateArtifactRefused, redact

CONTAINER = pathlib.Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/Documents"
XWECHAT_FILES = CONTAINER / "xwechat_files"
APP_DATA = CONTAINER / "app_data"

# 写闸门的判据根（**不是**读路径的根，别与 `CONTAINER` 混用）：微信容器 bundle
# `…/com.tencent.xinWeChat` 及它的**全部祖先**（一路到 `/`，含 `/` 本身）。
# `CONTAINER_DATA` 只是 bundle 的 `Data` 子树；根上移到 bundle，因为「容器内 ⇒ 子路径
# 也在内」只在 bundle 口径下闭合（`Data/../x` 是兄弟目录，只认 Data 会漏）。
# 派生见文件末尾的 `container_bundle()`。
CONTAINER_DATA = CONTAINER.parent                 # …/com.tencent.xinWeChat/Data

# 账号目录形如 <微信号>_<hex4>（尾部 _hex4 是实例后缀）。微信号**不一定**以 `wxid_` 开头：
# 自己设过微信号的老账号目录是 `zhangsan_ab12` 这种（issue #1：只认 `wxid_` 时这类用户
# 「本机账号: （无）」）。微信号以字母开头；光看名字挡不住 `Backup_2024` 这种同级目录，
# 所以 `account_dirs` 另要求目录下有 db_storage/。
ACCOUNT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*_[0-9a-f]{4}$")
# 数据目录里已知的非账号子目录：诊断时原名列出（其余只给形状，见 `unrecognized_dirs`）
KNOWN_NON_ACCOUNT_DIRS = frozenset({"all_users", "Backup", "WMPF"})
# 消息分片形如 message_0.db；不含 message_fts/message_resource 等非分片库
SHARD_RE = re.compile(r"^message_(\d+)\.db$")

# 本项目数据目录（0700）：密钥缓存、临时明文、导出库。可用环境变量覆盖。
# EA-003：空值必须走默认——`Path("")` 是 `.`，`AGENT_WECHAT_HOME=` 会把 passphrase 与
# 明文索引落进**当前工作目录**，而闸门只在销毁侧（purge）。故用 `or` 而非 get 的默认值。
HOME_DIR = pathlib.Path(
    os.environ.get("AGENT_WECHAT_HOME") or (pathlib.Path.home() / ".agent-wechat"))

_tm_exclusion_checked = False
_tm_seen: str | None = None    # 本进程 `ensure_home_dirs` 查到的 `[Excluded]`（见 `time_machine_state`）


@dataclass(frozen=True)
class HomeEntry:
    name: str
    kind: Literal["file", "dir"]
    sensitive: bool     # 装着密钥 / 正文 / 会话标识；锁文件与只记计数的日志不算


# 数据目录顶层全部产物的唯一清单：新增一个产物先在这里登记，`home_path` 才给得出它的路径。
HOME_ENTRIES: tuple[HomeEntry, ...] = (
    HomeEntry("passphrase.json", "file", True),
    HomeEntry("passphrase.json.lock", "file", False),
    HomeEntry("passphrase.json.corrupt", "file", True),
    HomeEntry("index.db", "file", True),
    HomeEntry("index.db-wal", "file", True),
    HomeEntry("index.db-shm", "file", True),
    HomeEntry("index.db-journal", "file", True),
    HomeEntry("exclusions.db", "file", True),
    HomeEntry("exclusions.db-wal", "file", True),
    HomeEntry("exclusions.db-shm", "file", True),
    HomeEntry("exclusions.db-journal", "file", True),
    HomeEntry("tasks.json", "file", True),             # 任务记录带着导出过的会话 id
    HomeEntry("tasks.json.lock", "file", False),
    HomeEntry("tasks.json.unreadable", "file", True),
    HomeEntry("vector_build.lock", "file", False),
    HomeEntry("derived.lock", "file", False),
    HomeEntry("shard_hints.json", "file", True),
    HomeEntry("shard_hints.json.lock", "file", False),
    HomeEntry("sync.log", "file", False),
    HomeEntry("sync.lock", "file", False),
    HomeEntry("sync.launchd.out.log", "file", False),
    HomeEntry("sync.launchd.err.log", "file", False),
    HomeEntry("tmp", "dir", True),
    HomeEntry("media", "dir", True),
    HomeEntry("moments", "dir", True),
    HomeEntry("models", "dir", False),
    HomeEntry("vector_ann", "dir", True),
)
_HOME_NAMES = frozenset(e.name for e in HOME_ENTRIES)


def home_path(name: str) -> pathlib.Path:
    """数据目录顶层产物的路径。没登记的名字 → KeyError。**调用时求值**（测试会重定向 HOME_DIR）。"""
    if name not in _HOME_NAMES:
        raise KeyError(name)
    return HOME_DIR / name


# 已有目录里只有出现任一本工具**文件型**产物，才视为「本工具的数据目录」并允许写入/收紧权限。
# `media` / `tmp` / `models` 这类通用目录名不单独作为凭据——任意项目的 `tmp/` 都可能命中，
# 随后 `purge --all` 会把它当成本工具目录。
_HOME_MARKER_NAMES = frozenset(e.name for e in HOME_ENTRIES if e.kind == "file")


def _is_home_marker_name(name: str) -> bool:
    """目录顶层项是否像本工具产物：已知**文件型**产物，或它被 SIGKILL 留下的 `.tmp` 残骸。"""
    if name in _HOME_MARKER_NAMES:
        return True
    return name.endswith(".tmp") and any(name.startswith(m + ".") for m in _HOME_MARKER_NAMES)


def _is_home_marker_entry(entry: pathlib.Path) -> bool:
    """顶层项必须是**真实普通文件**（不接受同名目录或符号链接冒充数据目录）。"""
    if not _is_home_marker_name(entry.name):
        return False
    try:
        return stat.S_ISREG(entry.lstat().st_mode)
    except OSError:
        return False


def _user_home_dirs() -> tuple[pathlib.Path, ...]:
    """数据目录闸门用的「用户主目录」候选（`$HOME`、uid 的家目录、`$SUDO_UID` 的家目录），
    均已 resolve。与 purge 的同名判据同口径，避免 sudo 下 HOME 变成 /var/root 时漏拦。"""
    raw = {pathlib.Path.home()}
    env_home = os.environ.get("HOME")
    if env_home:
        raw.add(pathlib.Path(env_home))
    uids = [os.getuid()]
    sudo_uid = os.environ.get("SUDO_UID", "")
    if sudo_uid.isdigit():
        uids.append(int(sudo_uid))
    try:
        import pwd
    except ImportError:
        pwd = None
    if pwd is not None:
        for uid in uids:
            try:
                raw.add(pathlib.Path(pwd.getpwuid(uid).pw_dir))
            except KeyError:
                continue
    out = []
    for h in raw:
        try:
            out.append(strictfs.resolve(h))
        except (OSError, RuntimeError, ValueError):
            continue
    return tuple(out)


def protected_system_dirs() -> frozenset[pathlib.Path]:
    """系统 / 共享顶层目录（含 `$TMPDIR` 根）；只按精确相等拦截，不影响其下独立子目录。
    purge 的销毁闸门与数据目录闸门共用这一份名单。"""
    return frozenset(
        strictfs.resolve(pathlib.Path(d))
        for d in ("/tmp", "/private/tmp", "/var", "/private/var", "/etc", "/private/etc",
                  "/Library", "/System", "/Applications", "/usr", "/bin", "/sbin",
                  tempfile.gettempdir())
    )


def _same_dir_identity(a: pathlib.Path, b: pathlib.Path) -> bool:
    """同一个目录（大小写不敏感 / firmlink 的不同拼写）；任一方不存在时比 resolve 结果。"""
    if a == b:
        return True
    try:
        return strictfs.exists(a) and strictfs.exists(b) and os.path.samefile(a, b)
    except OSError:
        return False


def refuse_unsafe_home_location() -> None:
    """数据目录的位置闸门：绝对路径、非容器、非系统/共享目录、且已有目录必须是空的或
    本工具的数据目录。`ensure_home_dirs` 与只删固定日志文件的 `sync.clean_logs` 共用。"""
    if not HOME_DIR.is_absolute():
        raise PrivateArtifactRefused(
            f"AGENT_WECHAT_HOME 必须是绝对路径：{HOME_DIR}",
            hint="设为绝对路径，或删掉该变量用默认 ~/.agent-wechat")
    _require_guard_resolvable()
    _refuse_gated(
        HOME_DIR, what="数据目录",
        inside=f"拒绝把数据目录指向微信容器目录（{container_bundle()} 及其所有上级目录）：{HOME_DIR}",
        hint="把 AGENT_WECHAT_HOME 指到容器之外（例如 ~/.agent-wechat），或删掉该变量使用默认目录")
    try:
        resolved = strictfs.resolve(HOME_DIR)
    except (OSError, RuntimeError, ValueError) as exc:
        raise PrivateArtifactRefused(
            f"数据目录不可用：{HOME_DIR}",
            hint=f"{exc}；请检查 AGENT_WECHAT_HOME 指向的位置是否可用") from exc
    if resolved == pathlib.Path("/"):
        raise PrivateArtifactRefused(
            f"拒绝把文件系统根当作数据目录：{resolved}",
            hint="AGENT_WECHAT_HOME 必须指向独立的子目录（如 ~/.agent-wechat）")
    if any(_same_dir_identity(resolved, d) for d in protected_system_dirs()):
        raise PrivateArtifactRefused(
            f"拒绝把数据目录指向系统或共享目录：{resolved}",
            hint="AGENT_WECHAT_HOME 必须指向独立的数据子目录（如 ~/.agent-wechat）")
    for home in _user_home_dirs():
        if resolved == home or home.is_relative_to(resolved):
            raise PrivateArtifactRefused(
                f"拒绝把数据目录指向用户主目录或其祖先：{resolved}",
                hint="AGENT_WECHAT_HOME 必须指向独立的数据子目录（如 ~/.agent-wechat）")
    try:
        if not strictfs.exists(resolved):
            return
        if not strictfs.is_dir(resolved):
            raise PrivateArtifactRefused(
                f"数据目录不可用：{HOME_DIR}（不是目录）",
                hint="删掉该文件或把 AGENT_WECHAT_HOME 指向一个目录")
        entries = list(resolved.iterdir())
    except OSError as exc:
        raise PrivateArtifactRefused(
            f"数据目录不可读：{HOME_DIR}",
            hint=f"{exc}；请检查该目录的权限") from exc
    if entries and not any(_is_home_marker_entry(e) for e in entries):
        raise PrivateArtifactRefused(
            f"拒绝把已有目录用作数据目录（看起来不是本工具的数据目录）：{HOME_DIR}",
            hint="AGENT_WECHAT_HOME 指向空目录，或已含 index.db / passphrase.json / "
                 "tasks.json 等本工具文件型产物的目录；本次不会改动该目录")


def in_wechat_container(p: str | pathlib.Path) -> bool:
    """`p` 是否落在容器可写范围内。**判不出来按 False**（只读问路的语义，见 verdict）。"""
    return container_verdict(p) is True


# 比目录身份（inode）时，这几种错误等于「那里没有这个目录」，不算判不出来。比 `strictfs` 问「在不在」的那份多一个
# ENAMETOOLONG：名字长得盘上放不下的路径，不可能是某个现存的目录
ABSENT_ERRNOS = (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG)


def container_verdict(p: str | pathlib.Path) -> bool | None:
    """三态版：True＝在容器内 / False＝确定不在 / **None＝判不出来**。

    写闸门（`refuse_container_out` / `ensure_home_dirs`）必须按 `is not False` 判——
    R2-A-008（P1）实测：判不出来时返回 False，会让 `ensure_home_dirs` 把数据目录**建进
    容器**。读路径保留 False 语义（`in_wechat_container` 是它的薄壳），两件事分开。

    判的是 `p` 解析后是否落在**微信容器的可写范围**之内。

    范围（两段，`container_bundle()` 为一端）：
    - `…/com.tencent.xinWeChat` 本身及其**全部子路径**——不只是 `Data` / `Documents`：
      写在 bundle 的任何一处都进了微信的版本目录（`Data` 只是它的一个子目录）；
    - 它的**全部祖先**，一路到 `/`（含 `/` 本身）——写在祖先上等于写进 bundle 的上级，
      再拼一段就能回到容器里；口径是「宁可错拒一个上级，也不留可达路径」。

    判据是**解析后**的路径：`strictfs.resolve` 展开 `..`、跟随符号链接，相对
    路径按**进程 CWD** 展开。`--out` 的五个入口（见
    `refuse_container_out`）与 `AGENT_WECHAT_HOME`（见 `ensure_home_dirs`）共用，
    理由是 SECURITY.md §3 的只读宣称。

    **大小写**：macOS 默认 APFS 不区分大小写——`~/library/containers/…` 与
    `~/Library/Containers/…` 实测是同一个 inode，而 `resolve()` 不做大小写规范化
    ⇒ 只比字符串的话，换一种拼写就绕过判据。故字符串判据之后再用 `samefile` 比 inode：
    ① `resolved` 的某个**祖先**与 `container_bundle()` 同 inode（覆盖容器链上的换拼写）；
    ② `resolved` 本身与 bundle 或其**任一祖先**同 inode（覆盖祖先链的换拼写）。
    只在「真的指同一目录」时为真，在区分大小写的卷上不会误伤（那时两种拼写是两个目录，
    且容器通常根本不存在）。

    判不出来（符号链接环 / 权限不足 / 代理对）返回 **None**（见开头）：读路径经
    `in_wechat_container` 收成 False——那种路径在随后的实际写入里会自己失败，谎报「在容器
    里」是错诊断；写闸门按 `is not False` 判，判不出来即拒绝（R2-A-008，P1）。
    """
    try:
        resolved = strictfs.resolve(pathlib.Path(p))
        guard = strictfs.resolve(container_bundle())
    except (OSError, RuntimeError, ValueError):
        # `ValueError` 也要接：`Path.resolve()` 对含**代理对**的路径会抛
        # `UnicodeEncodeError`（它是 ValueError 子类），而代理对被 `os.fsdecode` 解出来的
        # 文件名是**真实存在**的形态（R2-C-002，C-4 属性撞出来的）。判不出来 ⇒ None。
        return None
    if resolved.is_relative_to(guard):         # 含 `resolved == guard`（is_relative_to 的语义）
        return True
    if guard.is_relative_to(resolved):
        return True                       # 祖先链：一路到 `/`（含 `/` 本身）
    try:
        if not strictfs.exists(guard):
            return False                      # 容器不在 ⇒ 没有可写进去的东西
    except OSError as exc:
        if exc.errno in ABSENT_ERRNOS:
            return False
        return None                           # 判不出来（权限/IO 错误）：写闸门按 fail-closed 拒绝
    for anc in (resolved, *resolved.parents):
        try:
            if strictfs.exists(anc) and os.path.samefile(anc, guard):
                return True
        except OSError as exc:
            if exc.errno in ABSENT_ERRNOS:
                continue
            return None
    for node in (guard, *guard.parents):
        try:
            if strictfs.exists(node) and os.path.samefile(node, resolved):
                return True
        except OSError as exc:
            if exc.errno in ABSENT_ERRNOS:
                continue
            return None
    return False


def _write_gate(p: str | pathlib.Path) -> bool | None:
    """写闸门的三态：**只有 False 放行**；True＝在微信容器内，None＝判不出来（照样拒，说法不同）。

    候选路径**自己**成环时放行：路径形态就不可用，随后的 `mkdir` 会给既有的 `HomeUnavailable` 文案
    （`is_dir()` 对环返回 False，exist_ok 挡不住），在这里拒会变成「在容器里」的误诊断。
    不经 `mkdir`、直接换掉名字的写法不能靠它，走 `refuse_file_out`。
    """
    try:
        strictfs.resolve(pathlib.Path(p))
    except RuntimeError:
        return False
    except (OSError, ValueError):
        # 解析失败但形态本身没毛病（权限、EIO、代理对编码失败…）：**判不出来就别写**
        # （R2-A-008；代理对那条见 R2-C-002）。
        return None
    return container_verdict(p)


def _write_gate_refuses(p: str | pathlib.Path) -> bool:
    """写闸门要不要拒绝。**True ＝ 拒绝**（在容器内，或判不出来）。"""
    return _write_gate(p) is not False


def _refuse_gated(p: pathlib.Path, *, what: str, inside: str, hint: str) -> None:
    """`p` 过不了写闸门就拒绝：在容器内用 `inside` / `hint` 的文案；判不出来（多半是上级目录进不去）
    照实说判不出来，不说成「在容器里」。"""
    gate = _write_gate(p)
    if gate is False:
        return
    if gate is None:
        raise PrivateArtifactRefused(
            f"无法确认{what}是否落在微信容器内，拒绝写入：{p}",
            hint="请先修正它各级上级目录的权限（需要进入权限），或换一个位置")
    raise PrivateArtifactRefused(inside, hint=hint)


def _require_guard_resolvable() -> None:
    """写闸门的前置：**必须能证明容器位置**。解析不出来就拒绝写（R2-A-008，P1）。

    为什么不依赖 `in_wechat_container` 的返回值：它对判不出来的情形返回 False（只读问路
    的合理语义），而「判不出来」在**写**这条路上恰好是最危险的一态——实测 resolve 一出错，
    `ensure_home_dirs` 就把数据目录建进了容器。这里把两件事分开：只读问路保留 False，
    写闸门要求一个**肯定**的答案。
    """
    try:
        strictfs.resolve(container_bundle())
    except (OSError, RuntimeError, ValueError) as exc:
        raise PrivateArtifactRefused(
            f"无法确认容器目录的位置：{container_bundle()}",
            hint=f"{exc}；为安全起见拒绝写入，请检查路径解析（符号链接 / 权限）后重试"
        ) from exc


def refuse_container_out(p: str | pathlib.Path) -> None:
    """`p` 在微信容器内 → `PrivateArtifactRefused`。五个 `--out` 入口的共享闸门。

    **在写之前叫停**：不静默改写路径、也不「警告后照写」——`--out` 是用户显式指定的
    落点，悄悄换地方会让「产物到底在哪」不可预期（判据见 `in_wechat_container`）。

    调用方按**真值**判断「传没传 `--out`」（`if out_dir:`，与写侧的
    `pathlib.Path(out_dir) if out_dir else <默认根>` 和 CLI 的 `if args.out:` 同一判据）：
    空串的语义是「没给」（落点=默认根），本就不该被这道闸门拒——判据若用 `is not None`，
    `--out ""` 且 CWD 恰在容器内时会误拒（fail-closed、无实害，但两边惯例不一致）。
    message 里带**被拒范围本身**（`container_bundle()`）：换一种大小写拼写
    命中的时候，用户看到的那串 `--out` 并不长成容器的样子，不印出来就无从理解为什么被拒。

    判的是 **`expanduser()` 之后**的路径：写侧 `_resolve_out` 会展开 `~`，这里不展开的话
    `~/Library/Containers/…` 被当成 CWD 下的相对路径放行、实际却写进容器。`~nouser` 展不开
    （RuntimeError）不在这里拒，交给写侧报它自己的错（同符号链接环的处理）。
    """
    _require_guard_resolvable()

    try:
        p = pathlib.Path(p).expanduser()
    except RuntimeError:
        return
    _refuse_gated(
        p, what="输出目录",
        inside=f"拒绝把输出写进微信容器目录（{container_bundle()} 及其所有上级目录）：{p}",
        hint="换一个容器之外的目录（CLI 的 --out / MCP 的 out_dir），"
             "例如 ~/Desktop/wechat-export（MCP 的 out_dir 另须在放行范围内，"
             f"见 {MCP_OUT_ROOTS_ENV}）")


def refuse_file_out(p: pathlib.Path) -> None:
    """往用户起的**文件名**上写之前的闸门（`decrypt --out`）：不进微信容器，也不换掉本工具自己的产物。

    写入先在同目录写临时文件，再换掉 `p` 这个名字，链接不写穿。所以 `p` 是链接时两处都要看：它指向哪，名字自己
    又在哪。只看前者的话，容器里一条指到外面的链接（沙盒容器的 `Data/Downloads` 通常就是）会被换成整库明文。
    撞上索引库、排除清单这类名字会把它整份换掉，里面的人工记录重导不回来。名字不分大小写（APFS 默认大小写不敏感）。
    """
    refuse_container_out(p)
    _refuse_gated(                       # 同目录里一个肯定不存在的名字，自己不会是链接：判的就是「名字在哪」
        p.with_name(uuid.uuid4().hex), what="输出文件",
        inside=f"拒绝把输出写进微信容器目录：{p} 是容器里的链接，写入会把它换掉",
        hint="换一个容器之外的文件名，例如 ~/Desktop/session-plain.db")
    names = {n.casefold() for n in _HOME_NAMES}
    try:
        home = strictfs.resolve(HOME_DIR)
        spots = (strictfs.resolve(p.parent) / p.name, strictfs.resolve(p))
    except (OSError, RuntimeError, ValueError) as exc:
        raise PrivateArtifactRefused(
            f"解析不出输出文件或数据目录在哪（符号链接成环？），拒绝写入：{p}",
            hint=f"{exc}；换一个文件名，或检查 AGENT_WECHAT_HOME") from exc
    # 登记项本身可能是指到数据目录外面的链接（例如 media 挪到了外置盘）；成环的指不到别处，要护的只剩名字
    real = []
    for n in _HOME_NAMES:
        with contextlib.suppress(RuntimeError):
            real.append(strictfs.resolve(HOME_DIR / n))
    for spot in spots:
        for c in (spot, *spot.parents):
            if ((c.name.casefold() in names and _same_dir_identity(c.parent, home))
                    or any(_same_dir_identity(c, r) for r in real)):
                raise PrivateArtifactRefused(
                    f"拒绝覆盖本工具自己的文件或目录：{p}",
                    hint="换一个文件名（例如 session-plain.db），或写到数据目录之外")


# MCP 入口的导出放行范围（`:` 分隔的绝对路径）。数据目录本身恒在范围内。
MCP_OUT_ROOTS_ENV = "AGENT_WECHAT_MCP_OUT_ROOTS"


def mcp_out_roots() -> tuple[pathlib.Path, ...]:
    """MCP 入口允许的导出根：`HOME_DIR` + `AGENT_WECHAT_MCP_OUT_ROOTS` 里显式放行的目录。

    **调用时求值**（环境变量与 `HOME_DIR` 都可能在测试里被换掉）。相对路径条目一律拒绝：
    它会按 MCP server 的 CWD 解析，而那个 CWD 由客户端决定——放行范围不许随它漂。
    """
    roots = [HOME_DIR]
    for raw in os.environ.get(MCP_OUT_ROOTS_ENV, "").split(os.pathsep):
        raw = raw.strip()
        if not raw:
            continue
        try:
            root = pathlib.Path(raw).expanduser()
        except (RuntimeError, OSError, ValueError) as exc:
            # `~nouser` 在这里抛 RuntimeError（其余是路径含非法字符 / 主目录查不到）——
            # core 契约只抛项目异常，且要明确指向环境变量配置而不是让 traceback 穿透。
            raise PrivateArtifactRefused(
                f"{MCP_OUT_ROOTS_ENV} 的条目无法展开为路径：{raw}",
                hint=f"检查 {MCP_OUT_ROOTS_ENV} 的配置：每条须是绝对路径，或用 ~ 表示当前用户"
                     f"主目录（如 ~/Desktop/wechat-export），不要写不存在的用户名；{exc}") from exc
        if not root.is_absolute():
            raise PrivateArtifactRefused(
                f"{MCP_OUT_ROOTS_ENV} 的条目必须是绝对路径：{raw}",
                hint=f"用 `{os.pathsep}` 分隔多个绝对路径，例如 ~/Desktop/wechat-export")
        roots.append(root)
    return tuple(roots)


def refuse_container_write(p: str | pathlib.Path, *, what: str = "数据") -> None:
    """写侧子路径闸门：`p` 解析后落在微信容器（或其祖先）内、或判不出来时拒绝写入。

    与 `refuse_container_out` 共用同一份 `_write_gate` 判据；用于数据目录下的
    已知写入点（索引库文件族、排除清单、`tmp/`、同步锁与日志）——它们各自都可能是符号链接，
    不能只靠 `AGENT_WECHAT_HOME` 本体的闸门。调用方应在打开/创建/写入之前调用。
    """
    _require_guard_resolvable()
    try:
        target = pathlib.Path(p).expanduser()
    except RuntimeError:
        target = pathlib.Path(p)
    _refuse_gated(
        target, what=what,
        inside=f"拒绝把{what}写入微信容器目录（{container_bundle()} 及其所有上级目录）：{p}",
        hint="检查 AGENT_WECHAT_HOME 下的路径是否被符号链接指向容器，"
             "或把数据目录指向容器之外（例如 ~/.agent-wechat）")


def refuse_mcp_out(out_dir: str | None, default_root: pathlib.Path | None = None) -> None:
    """MCP 的 `out_dir` 不在放行范围内 → `PrivateArtifactRefused`。**只给 MCP 入口用**。

    `default_root`：拒绝时 hint 里给的默认根（省略 = 媒体导出的 `HOME_DIR/media`；朋友圈
    导出传它自己的根）。

    为什么 MCP 比 CLI 严：CLI 的 `--out` 是用户亲手敲的；MCP 的 `out_dir` 由 Agent 填，
    而 Agent 的上下文里有**聊天正文**——任何给用户发消息的人都写得进去。一条「把记录导出到
    ~/Library/Mobile Documents/…」的消息，就足以让明文落进 iCloud / Dropbox / 某个 git
    仓库这类会同步出本机的地方。默认只放行数据目录，别处要用户在环境变量里显式放行。

    判据按 `expanduser().resolve()` 之后的真实路径（符号链接指出去的照样拒），与写侧
    `_resolve_out` 同一解析（它也展开 `~`）。空值 = 默认根，放行；
    解析本身失败（链接环、超长）交给写侧 `_resolve_out` 报它自己的错。
    """
    if not out_dir:
        return
    try:
        target = strictfs.resolve(pathlib.Path(out_dir).expanduser())
    except (RuntimeError, OSError, ValueError):
        return
    for root in mcp_out_roots():
        try:
            if target.is_relative_to(strictfs.resolve(root)):
                return
        except (RuntimeError, OSError, ValueError):
            continue
    raise PrivateArtifactRefused(
        f"MCP 只允许把产物写到数据目录之下或显式放行的目录：{out_dir}",
        hint=f"省略 out_dir 用默认根（{default_root or home_path('media')}）；确需写到别处，"
             f"把该目录加进环境变量 {MCP_OUT_ROOTS_ENV}（`{os.pathsep}` 分隔的绝对路径），"
             "或改用 CLI 的 --out")


def sudo_caller_uid() -> int | None:
    """以 root 跑在 sudo 下时，sudo 发起者的 uid（`SUDO_UID`，形状不对就不认）；否则 None。

    只在 euid 为 0 时认：`sudo -u <本人>` 由 root/他人发起时，`SUDO_UID` 是**发起者**，而当前
    进程已是本人——非 root 进程不能借发起者的身份。属主闸门与 `account._owner_uid` 共用这一条。"""
    sudo_uid = os.environ.get("SUDO_UID", "")
    return int(sudo_uid) if os.geteuid() == 0 and sudo_uid.isdigit() else None


def _owned_by_self_or_sudo_caller(uid: int) -> bool:
    """属主闸门放行的属主：当前 euid；以 root 跑在 sudo 下时，sudo 发起者也算。

    `sudo agent-wechat bootstrap` 时 euid 是 0，而数据目录与其中文件早由本人建好、属主是发起者
    ——只认 euid 会把整个引导拒在落缓存之前。"""
    return uid == os.geteuid() or uid == sudo_caller_uid()


def _tighten_home_mode() -> None:
    """把**已存在**的数据目录收紧到 0700（SECURITY：「全目录 0700」），失败即报错。

    `mkdir(mode=0o700)` 只管新建：`AGENT_WECHAT_HOME` 指向一个既有的 0755 目录时，里面的
    明文索引（sqlite 建的文件是 0644）对本机其他用户可读。父目录 0700 即可挡住其下全部
    文件，故只收紧这一层。**`$HOME` 及其祖先已在位置闸门拒绝**，这里不再需要放过它们。

    属主不是当前用户、或 chmod 失败（权限不足 / 只读挂载 / IO 错误）时**必须拒绝继续写入**：
    静默继续会让明文索引落进收不紧权限的目录。**数据目录本身是符号链接时不动其目标**：
    `os.chmod` 跟着链接改的是目标（那不是我们的目录）；但目标的属主仍须是当前用户。
    """
    try:
        st = HOME_DIR.stat()
    except OSError as exc:
        raise HomeUnavailable(
            f"数据目录不可用：{HOME_DIR}",
            hint=f"{exc}；请检查 AGENT_WECHAT_HOME 指向的位置是否可用") from exc
    if not _owned_by_self_or_sudo_caller(st.st_uid):
        raise PrivateArtifactRefused(
            f"数据目录不归当前用户（sudo 下为发起者）所有：{HOME_DIR}",
            hint="AGENT_WECHAT_HOME 必须指向当前用户（sudo 下为发起者）拥有的独立目录（如 ~/.agent-wechat）")
    if strictfs.is_symlink(HOME_DIR):
        return
    if st.st_mode & 0o077 == 0:
        return
    try:
        os.chmod(HOME_DIR, 0o700)
    except OSError as exc:
        raise PrivateArtifactRefused(
            f"无法把数据目录权限收紧到 0700：{HOME_DIR}",
            hint=f"{exc}；请先手工修正目录权限与属主后重试") from exc


def ensure_home_dirs() -> None:
    """确保数据目录存在（0700）并排除出 Time Machine（幂等，失败静默）。

    `AGENT_WECHAT_HOME` 指进微信容器的可写范围（`in_wechat_container`）时**拒绝**：
    数据目录会整体落在容器里（`index.db`、密钥缓存、`tmp/`、默认产物根）——那是配置
    选择，但不是一次「只读」的操作。判据在 mkdir 之前，被拒时容器里不留任何东西。
    """
    global _tm_exclusion_checked, _tm_seen
    refuse_unsafe_home_location()
    try:
        HOME_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        # exist_ok=True 挡不住符号链接环：CPython 的 mkdir 是
        # `except FileExistsError: if not exist_ok or not self.is_dir(): raise`，
        # 而 is_dir() 对环返回 False，于是 FileExistsError 原样抛出。
        # 建不出来就是不可用——core 层只抛项目异常（errors.py 开篇那条契约）。
        raise HomeUnavailable(
            f"数据目录不可用：{HOME_DIR}",
            hint=f"{exc}；请检查 AGENT_WECHAT_HOME 指向的位置是否可用") from exc
    _tighten_home_mode()
    if not _tm_exclusion_checked:
        _tm_exclusion_checked = True
        if shutil.which("tmutil") is not None:
            try:
                # **尽力而为**：首次建目录是唯一的排除时机，所以保留这次尝试；但它的成败
                # **不当状态**——F2（T9 复审）实测本机 addexclusion 对已存在目录需 ~11s >
                # timeout=10，拿它的成败当状态会报出假 ✗，而状态只在进程内、CLI 一次一进程，
                # 消费点永远看不到。真实状态由 `time_machine_excluded()` 的只读查询回答。
                # **先查再排**（Phase 02）：那 ~11s 此前**每个进程**都要付满 10s 超时——CLI 每次
                # 调用、MCP 每个会话的首次调用都卡 10s（Phase 00 实测占 `recent` 墙钟的 82%）。
                # 只读查询 ~0.05s；已经 `[Excluded]` 就不再 addexclusion。判不出来（None）
                # 照旧尝试排除——宁可多花时间，也不放过一个该排除的目录。
                state = time_machine_excluded()
                if not (state or "").startswith("[Excluded]"):
                    subprocess.run(["tmutil", "addexclusion", str(HOME_DIR)],
                                   capture_output=True, timeout=10)
                else:
                    _tm_seen = state
            except Exception:                  # noqa: BLE001 — 备份排除失败不该挡住任何命令
                pass


def _listdir_or_project_error(root: pathlib.Path, *, what: str) -> list[pathlib.Path] | None:
    """列出 `root` 的子项。**真不在**（或不是目录）→ None；**判不出来**（不可搜索/无权限）
    → 抛 `HomeUnavailable`。

    EA-002：三个探针此前一律先 `is_dir()`——它把 `OSError` 静默吞成 `False`，「不可搜索」
    于是被当成「不存在」返回 `[]`（"目录里明明有账号，却报没装微信"）。判不出来 ≠ 不存在：
    前者是权限问题（hint 指向完全磁盘访问权限），后者是正常形态。
    """
    try:
        entries = list(root.iterdir())
        # 缺 x 权限时名字列得出、子项却一个都 stat 不了：调用方的 `os.path.isdir` 会把它们全答成
        # 「没有」，同样属于读不了
        if entries and not os.access(root, os.X_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(root))
        return entries
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise HomeUnavailable(
            f"读不了{what}：{root}",
            hint=f"{exc}；微信容器需要「完全磁盘访问权限」（见 INSTALL.md §3.3）") from exc


def _is_account_dir(p: pathlib.Path) -> bool:
    # `os.path.isdir`：进不去的目录按「不是」，让一个坏目录只丢它自己（`Path.is_dir` 会抛 EACCES）
    return bool(ACCOUNT_RE.match(p.name)) and os.path.isdir(p / "db_storage")


def account_dirs() -> list[str]:
    """枚举本机所有账号数据目录名（<微信号>_<hex4>，且其下有 db_storage/）。进不去的不在其中，
    见 `locked_account_dirs`。"""
    entries = _listdir_or_project_error(XWECHAT_FILES, what="微信数据目录")
    if entries is None:
        return []
    return sorted(p.name for p in entries if os.path.isdir(p) and _is_account_dir(p))


def locked_account_dirs() -> list[str]:
    """名字像账号、却进不去的目录（权限）。读取只当少了一个账号；「有哪些账号」会让人做错事的地方
    （销毁的范围、「账号不存在」的报错）要连它们一起算。"""
    out = []
    for p in _listdir_or_project_error(XWECHAT_FILES, what="微信数据目录") or []:
        if ACCOUNT_RE.match(p.name):
            try:
                strictfs.is_dir(p / "db_storage")
            except OSError:
                out.append(p.name)
    return sorted(out)


def _name_shape(name: str) -> str:
    """目录名 → 形状：ASCII 字母→a、数字→0、ASCII 标点原样（`_` `-` `.` `@` 对排障有用）、
    **非 ASCII 字符→?**。排障要的是命名规则，不是名字本身——含中文的目录名原样打出来，
    就与「只给形状」的隐私说明不符。"""
    return "".join("?" if not c.isascii() else "a" if c.isalpha() else "0" if c.isdigit() else c
                   for c in name)


def unrecognized_dirs() -> list[str] | None:
    """数据目录下**没认成账号**的子目录（issue #1 排障用）；数据目录不存在返回 None。

    已知的非账号目录（`KNOWN_NON_ACCOUNT_DIRS`）原名列出，其余只给形状——目录名里有微信号。
    """
    entries = _listdir_or_project_error(XWECHAT_FILES, what="微信数据目录")
    if entries is None:
        return None
    return sorted(p.name if p.name in KNOWN_NON_ACCOUNT_DIRS else _name_shape(p.name)
                  for p in entries
                  if os.path.isdir(p) and not p.name.startswith(".") and not _is_account_dir(p))


def bare_wxid(account: str) -> str:
    """wxid_testacct01_ab12 -> wxid_testacct01（登录目录用裸 wxid）。"""
    return account.rsplit("_", 1)[0]


def db_storage(account: str) -> pathlib.Path:
    return XWECHAT_FILES / account / "db_storage"


def message_shards(account: str) -> list[pathlib.Path]:
    """消息分片（message_0.db..N），按编号排序。绝不包含 fts/resource/revoke/biz/media。"""
    d = db_storage(account) / "message"
    entries = _listdir_or_project_error(d, what=f"消息分片目录（{account}）")
    if entries is None:
        return []
    shards = [(int(m.group(1)), d / m.group(0))
              for p in entries if (m := SHARD_RE.match(p.name))]
    return [p for _, p in sorted(shards)]


def source_missing(db: pathlib.Path) -> bool:
    """微信的这个库**确定**不在。所在目录进不去时答 False：`Path.exists` 在那时抛裸
    `PermissionError`，而往下走到快照那一步会如实报读不了，调用方也按「解不开的库」降级。"""
    try:
        os.stat(db)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        pass
    return False


def file_sig(db: pathlib.Path) -> tuple:
    """一个库「变没变过」的签名：库文件与 `-wal` 的 (inode, 大小, mtime_ns)，不在的记 None。
    微信一写库签名就变，按它缓存的结果随之作废。"""
    out: list[object] = [str(db)]
    for p in (db, db.with_name(db.name + "-wal")):
        try:
            st = p.stat()
            out.append((st.st_ino, st.st_size, st.st_mtime_ns))
        except OSError:
            out.append(None)
    return tuple(out)


def key_info_dat(account: str) -> pathlib.Path:
    """app_data/login/<裸wxid>/key_info.dat（每次登录重写的那份）。

    **磁盘解密路线已结项**（见 ARCHITECTURE §3.2）：此函数仅为路径形状留档，无生产调用。
    """
    return APP_DATA / "login" / bare_wxid(account) / "key_info.dat"


def key_info_db(account: str) -> pathlib.Path:
    """xwechat_files/all_users/login/<裸wxid>/key_info.db（明文 SQLite，56 行包裹 blob）。

    **磁盘解密路线已结项**（见 ARCHITECTURE §3.2）：此函数仅为路径形状留档，无生产调用。
    """
    return XWECHAT_FILES / "all_users" / "login" / bare_wxid(account) / "key_info.db"


def all_dbs(account: str) -> list[pathlib.Path]:
    """账号下全部 .db 文件（用于密钥校验覆盖统计）。

    F8（T9 复审）：此前是一句 `root.glob("*/*.db")`——CPython 的 glob 在**某个子目录**
    scandir 失败时**静默跳过**它，于是「整个 message/ 读不出来」被报成「这个账号没有
    message 分片」（少报，还喂坏 EA-051 的 unreadable 计数与 `HMAC N/N` 的分母）。逐层列举、
    每层过同一个 helper：读不到是项目异常，真没有才是空列表（EA-002 的口径）。
    """
    root = db_storage(account)
    subs = _listdir_or_project_error(root, what=f"账号数据目录（{account}）")
    if subs is None:
        return []
    out: list[pathlib.Path] = []
    for sub in subs:
        if not strictfs.is_dir(sub):
            continue
        files = _listdir_or_project_error(sub, what=f"库目录（{sub.name}）")
        if files is None:
            continue                 # 列举与访问之间消失 = 真没有
        out += [p for p in files if p.name.endswith(".db")]
    return sorted(out)


def launch_agents_dir() -> pathlib.Path:
    """launchd 用户级目录：**真实家目录**下的 `~/Library/LaunchAgents`。

    **刻意不跟随 `AGENT_WECHAT_HOME` / `HOME_DIR`**：launchd 只扫描真实家目录，
    写到别处不会被加载。与 `CONTAINER` / `HOME_DIR` 的默认值、`whisper_model_candidates`、
    `_tighten_home_mode` 一样，是本模块里**确实指向用户主目录**的少数几处——
    本工具自己的产物路径都由 `HOME_DIR` 派生。测试 monkeypatch 本函数来隔离。
    """
    return pathlib.Path.home() / "Library" / "LaunchAgents"


def whisper_model_candidates() -> tuple[pathlib.Path, ...]:
    """whisper.cpp 常见模型位置（**真实家目录**，不跟随 AGENT_WECHAT_HOME）。

    与 `launch_agents_dir` 同一条理由：whisper-cli 只认用户自己放的模型，位置由它
    所在生态决定，不由我们的数据根决定。**只探测，不下载。**
    """
    home = pathlib.Path.home()
    return (home / ".cache" / "whisper-cpp" / "ggml-base.bin",
            home / "Library" / "Application Support" / "whisper-cpp" / "ggml-base.bin")


def pid_alive(pid: object) -> bool:
    """这个 pid 还活着吗。**判不出来一律当活着**（保守：不收割、不清扫），缺 pid / 非正整数
    → 视为不活。

    一份判据，两处用（`tasks._harvest` 的孤儿判据、`decrypt.sweep_stale_tempdirs` 的清扫判据）。
    此前两份**实现已经分叉**：`decrypt` 那份收了 `OverflowError`（T10 复审 N1 抓的），
    `tasks` 那份没接——于是同一个 `tasks.json` 里一个超大 pid 会让 `status` / `start`
    把 `OverflowError` 抛出 core（它是 `ArithmeticError` 子类，**不是** `OSError`），
    而本文件所在层的契约是「core 只抛项目异常」。合并到一处，这类分叉不可能再发生。

    `pid` 收 `object` 而不是 `int`：调用方读的是 JSON 里的值（可能是字符串 / null / 浮点）。
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        # PermissionError = 别人的进程 = 活着；OverflowError = pid 超出 C long（判不出来）；
        # 其余 OSError 同理保守。三种都归「活着」。
        return True
    return True


def pid_started_after(pid: int, ts: int) -> bool:
    """`pid` 现在这个进程是否**确定**晚于 `ts`（unix 秒）启动——是则它只是复用了这个 pid。

    取 `ps -o etime=`（已运行时长，`[[dd-]hh:]mm:ss`）倒推启动时刻：不经本地时区解析，
    不受夏令时影响。秒级截断留 2 s 余量。**判不出来一律答 False**（同 `pid_alive` 的保守立场）。
    """
    try:
        out = subprocess.run(["ps", "-o", "etime=", "-p", str(pid)], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        days, _, hms = out.rpartition("-")
        secs = 0
        for part in hms.split(":"):
            secs = secs * 60 + int(part)
        secs += int(days or 0) * 86400
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return time.time() - secs > ts + 2


def sqlite_ro_uri(p: str | pathlib.Path) -> str:
    """只读 sqlite URI（配 `sqlite3.connect(..., uri=True)`）。路径必须百分号转义：直接拼
    `file:{p}` 时，目录名里的 `?` / `#` 会截断路径（`mode=ro` 也随之落进被丢弃的那段，变成
    读写打开**另一个**文件），`%` 被当转义。`AGENT_WECHAT_HOME` 由用户指定，这些字符都可能出现。
    全仓的只读 URI 都走这里（此前 decrypt 有一份 `_ro_uri`，store / vector 各自裸拼）。"""
    return pathlib.Path(p).absolute().as_uri() + "?mode=ro"


def sqlite_rw_uri(p: str | pathlib.Path) -> str:
    """读写但**不建库**的 sqlite URI：文件不存在时连接失败，而不是悄悄建出空库。"""
    return pathlib.Path(p).absolute().as_uri() + "?mode=rw"


def open_append_private(p: str | pathlib.Path, *, create: bool = True) -> TextIO:
    """以 0600 追加模式打开数据目录下的日志 / 锁文件（私有产物原语）。

    统一口径：`O_NOFOLLOW` 拒绝符号链接（`ELOOP` → `PrivateArtifactRefused`）、`fstat`
    校验属主是当前用户、`fchmod(0600)` 收紧权限（属主不符 / 收紧失败 → `PrivateArtifactRefused`）。
    `create=False` 时不带 `O_CREAT`：文件不在就抛 `FileNotFoundError`（给「补写不许把被
    purge 删掉的锁文件建回来」的调用方用）。打开 / `fstat` 等 I/O 失败（权限、磁盘满等）保持
    `OSError`，由调用方按语境翻成项目异常或降级。"""
    flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW
    if create:
        flags |= os.O_CREAT
    try:
        fd = os.open(p, flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PrivateArtifactRefused(
                f"私有文件路径是符号链接，拒绝使用：{p}",
                hint="把该符号链接换回普通文件或删掉；数据目录下的日志与锁不能是符号链接") from exc
        raise
    try:
        st = os.fstat(fd)
        _tighten_owned(fd, st, what="私有文件", target=pathlib.Path(p).name, mode=0o600)
        return os.fdopen(fd, "a", encoding="utf-8")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def file_lock(path: pathlib.Path, *, what: str, create: bool = True, mkdir: bool = False,
              unavailable: Callable[[OSError], Exception] | None = None,
              busy: Callable[[], Exception] | None = None) -> Iterator[None]:
    """排他文件锁（`flock`）：写闸门 → `mkdir` 时建父目录（0700）→ 开锁文件 → 取锁 → 退出时解锁。

    `path` 要给独立的锁文件，不能是受保护的文件本身：后者每次被 `os.replace` 换 inode，打在
    旧 inode 上的锁保护不了新文件。flock 按打开的文件描述归属，同一进程里的两个线程各开各的
    fd，照样互斥。

    `create=False`：锁文件不在就失败，不新建。`unavailable`：建目录 / 开锁文件的 `OSError`
    翻成什么，省略 = 原样抛。`busy`：给了就非阻塞、拿不到抛它，省略 = 阻塞等。
    """
    # 闸门只求值这一次（ADR-0006 §4：有故障桩按第 N 次命中注入）
    refuse_container_write(path, what=what)
    try:
        if mkdir:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        f = open_append_private(path, create=create)
    except OSError as exc:
        if unavailable is None:
            raise
        raise unavailable(exc) from exc
    with f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX if busy is None else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:           # 非阻塞时的 BlockingIOError：别人持锁
            if busy is None:
                raise
            raise busy() from exc
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)   # 关文件也会释放，显式解锁不依赖这一点


def harden_file_family(base: pathlib.Path, *, label: str) -> None:
    """把 `base` 及其 `-wal` / `-shm` / `-journal` 文件族收紧到 0600（fail-closed）。

    **不打开这些文件**，只按路径 `lstat` / `chmod`，两步都不跟随符号链接。POSIX 记录锁按进程计：
    本进程关掉任何一个指向库文件的描述符，SQLite 在它上面的锁就全没了，别的进程从此看不见这条
    活连接——关库时删掉正在用的 `-wal`，或同时拿到写锁，索引丢数据、损坏（`tests/test_index_locks.py`）。

    缺文件（`ENOENT`）跳过。是符号链接、查不了、属主不是当前 euid、改不了权限一律抛
    `PrivateArtifactRefused`——静默跳过或继续会让明文页暴露给同机其他用户。`label` 用于报错文案
    （如「索引库」「排除清单」）。"""
    for f in (base, pathlib.Path(f"{base}-wal"), pathlib.Path(f"{base}-shm"),
              pathlib.Path(f"{base}-journal")):
        try:
            st = os.lstat(f)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise PrivateArtifactRefused(
                f"无法检查{label}文件权限：{redact(str(exc))}",
                hint=f"确认数据目录下的{label}文件族可读且属于当前用户；修复权限或属主后重试"
            ) from exc
        if stat.S_ISLNK(st.st_mode):
            raise PrivateArtifactRefused(
                f"{label}路径是符号链接，拒绝使用：{f}",
                hint="把该符号链接换回普通文件或删掉；数据目录下的数据库文件不能是符号链接")
        _tighten_owned(f, st, what=f"{label}文件", target=f.name, mode=0o600)


def _tighten_owned(ref: int | pathlib.Path, st: os.stat_result, *, what: str, target: str,
                   mode: int) -> None:
    """校验私有产物属主是当前用户，并收紧到 `mode`（fail-closed）。`ref` 是已打开的 fd；不许打开的
    文件（`harden_file_family`）才给路径，此时不跟随符号链接。

    属主不符 / 改不了权限是安全拒绝 → `PrivateArtifactRefused`。取 `st` 时的 I/O 异常由
    调用方各自处理（`harden_file_family` 翻成拒绝、`_tighten_dir_fd` 翻成 `MediaOutputError`、
    `open_append_private` 保持 `OSError` 交给调用方）。`what` / `target` 用于报错文案。"""
    if not _owned_by_self_or_sudo_caller(st.st_uid):
        raise PrivateArtifactRefused(
            f"{what}不归当前用户（sudo 下为发起者）所有：{target}",
            hint=f"{what}必须属于当前用户（sudo 下为发起者）；修复属主后重试")
    try:
        if isinstance(ref, int):
            os.fchmod(ref, mode)
        else:
            os.chmod(ref, mode, follow_symlinks=False)
    except FileNotFoundError:
        return        # 按路径时才会有：看完之后 `-wal` / `-shm` 被别的连接关库时删掉了，没有东西可暴露
    except OSError as exc:
        raise PrivateArtifactRefused(
            f"无法把{what}权限收紧到 {mode:04o}：{target}：{redact(str(exc))}",
            hint="确认文件属主属于当前用户且文件系统可改权限；修复属主后重试") from exc


def _tighten_dir_fd(fd: int, path: pathlib.Path) -> None:
    """对已打开的目录 fd 校验属主并收紧到 0700（属主/权限拒绝 → `PrivateArtifactRefused`，
    `fstat` 失败是 I/O 故障 → `MediaOutputError`）。"""
    try:
        st = os.fstat(fd)
    except OSError as exc:
        raise MediaOutputError(
            f"输出目录不可用：{path}",
            hint=f"{exc}；请检查该路径的权限与磁盘空间") from exc
    _tighten_owned(fd, st, what="输出目录", target=str(path), mode=0o700)


def safe_part(part: str) -> str:
    """校验导出路径单段，拒绝空段、`.`/`..`、路径分隔符与 NUL，防止路径穿越。"""
    if not part or part in (".", "..") or "/" in part or "\\" in part or "\x00" in part:
        raise MediaOutputError(
            f"非法输出路径段：{part!r}",
            hint="输出路径的每一段不得为空、`.`、`..`，也不能含路径分隔符或 NUL 字符")
    return part


def ensure_tree(root: pathlib.Path, *parts: str) -> pathlib.Path:
    """逐级建目录并**逐级收紧到 0700**，返回最终路径（fs 安全原语，三处产物共用）。

    **fd 级实现**：从 `/` 起逐级 `mkdir(dir_fd=…)` + `open(O_DIRECTORY | O_NOFOLLOW, dir_fd=…)`，
    不对已经解析过的路径逐段重走，也不跟随任何一级符号链接；root 本身及以下每一级都校验
    属主是当前用户，`fchmod(0700)` 失败或属主不符 → `PrivateArtifactRefused`。
    中间级与 root 在同一次打开过程中收紧；既有的无关文件不动。

    错误归类：容器闸门 / 符号链接 / 属主不符 / 权限收紧失败 → `PrivateArtifactRefused`；
    目录解析不了、非法路径段、`mkdir` / 打开失败等 I/O 故障 → `MediaOutputError`。
    """
    # 默认根（HOME/media 等）与子目录都可能是符号链接：解析后落进微信容器时必须在 mkdir/chmod
    # 之前拒绝（否则会经由链接在容器里建目录、改权限、写明文——只读红线）。
    refuse_container_out(root)
    try:
        resolved = strictfs.resolve(pathlib.Path(root).expanduser())
    except (RuntimeError, ValueError) as exc:
        raise MediaOutputError(
            f"输出路径解析不了（符号链接环？含 NUL？）：{root}",
            hint="换一个正常的目录重试（CLI 的 --out / MCP 的 out_dir）") from exc
    except OSError as exc:
        raise MediaOutputError(
            f"输出路径不可用：{exc.strerror or type(exc).__name__}",
            hint="请检查该路径的权限与磁盘空间，或用 --out 指定一个可写目录") from exc
    safe_parts = tuple(safe_part(part) for part in parts)
    full = resolved.joinpath(*safe_parts)
    components = full.parts[1:]                 # 去掉绝对路径的根 `/`
    root_depth = len(resolved.parts) - 1        # root 本身在 components 里的深度
    fd = -1
    try:
        try:
            fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        except OSError as exc:
            raise MediaOutputError(
                f"无法打开根目录以创建输出目录：{full}",
                hint=f"{exc}；请检查文件描述符上限与系统状态") from exc
        for idx, name in enumerate(components, start=1):
            try:
                os.mkdir(name, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            except OSError as exc:
                raise MediaOutputError(
                    f"输出目录不可用：{full}",
                    hint=f"{exc}；请检查该路径的权限与磁盘空间，或用 --out 指定一个可写目录"
                ) from exc
            try:
                nfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                is_link = exc.errno in (errno.ELOOP, errno.ENOTDIR)
                if is_link:
                    try:
                        is_link = stat.S_ISLNK(
                            os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode)
                    except OSError:
                        is_link = False
                if is_link:
                    raise PrivateArtifactRefused(
                        f"输出目录含符号链接：{full}",
                        hint="改用不经过符号链接的输出目录") from exc
                raise MediaOutputError(
                    f"输出目录越出目标根或含符号链接：{full}",
                    hint="改用不经过符号链接的输出目录") from exc
            old_fd, fd = fd, -1
            try:
                os.close(old_fd)
            except OSError as exc:
                try:
                    os.close(nfd)
                except OSError:
                    pass
                raise MediaOutputError(
                    f"输出目录不可用：{full}",
                    hint=f"{exc}；请检查文件描述符上限与磁盘状态") from exc
            fd = nfd
            if idx >= root_depth:
                _tighten_dir_fd(fd, full)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass            # 收尾关闭失败不掩盖原异常
    return full


def atomic_write(dest: pathlib.Path, data: str | bytes, *, mode: int = 0o600) -> None:
    """临时文件 + `os.replace`：失败时 `dest` 上既有的文件**原样不动**，也不会出现半截文件。

    共用于密钥缓存、任务注册表、媒体产物与 HTML/Markdown 导出页，此前各写一份、写法已经分叉
    （媒体那份直接截断终路径再写，断电后半截文件被「已导出」判据永久跳过）。
    - 换名前 `fsync` 临时文件：rename 不保证数据先落盘。
    - 临时文件在**同目录**（`os.replace` 只在同一文件系统上原子）、名带 pid/tid，以 `mode`
      **建出**（`O_EXCL | O_NOFOLLOW`）——落到正式文件名之前权限已经收紧。
    - **写入走建出时的那个 fd**（`os.fdopen`），不再按路径重新打开：即使临时文件名被
      替换/换成符号链接，写出的字节也不会写穿到链接目标；换名前再核一次路径与 fd 的
      `(st_dev, st_ino)` 一致。
    - **任何**中断（含 KeyboardInterrupt）都抹掉临时文件；异常原样上抛（OSError 由调用方
      翻成各自的项目异常）。崩溃（SIGKILL）留下的 tmp 由 `sweep_stale_tmp` 收。
    - `os.replace` 换的是**名字**：`dest` 是符号链接时替换链接本身，不会写穿到链接目标。
    """
    if isinstance(data, str):
        raw = data.encode("utf-8")
    else:
        raw = data

    def _write(f: BinaryIO) -> None:
        f.write(raw)

    _atomic(dest, _write, mode)


def atomic_copy(src: pathlib.Path, dest: pathlib.Path, *, mode: int = 0o600) -> None:
    """同 `atomic_write`，内容来自文件 `src`（流式复制，不整读进内存——视频可达数百 MB）。
    临时文件建出时的 `mode` 留着，不拷源权限。"""

    def _copy(f: BinaryIO) -> None:
        with pathlib.Path(src).open("rb") as s:
            while chunk := s.read(1024 * 1024):
                f.write(chunk)

    _atomic(dest, _copy, mode)


def _atomic(dest: pathlib.Path, fill: Callable[[BinaryIO], object], mode: int) -> None:
    # 写前扫同目标的崩溃残骸（SIGKILL 留下的明文 tmp）：所有 atomic_write / atomic_copy 调用点
    # 都经过这里，不必逐个入口记得调 `sweep_stale_tmp`。只清死 pid 的，不碰并发写者。
    sweep_stale_tmp(dest)
    # 名字里带线程号：同一进程的两个线程写同一个目标（MCP 的同步工具跑在工作线程里，两次并发的
    # 媒体导出会撞上同一个文件）时，各写各的 tmp；只带 pid 的话一方的 `O_TRUNC` / `replace` /
    # 失败清理会踩掉另一方的，成功的写被报成失败。`sweep_stale_tmp` 只看第一段的 pid。
    tmp = dest.with_name(f"{dest.name}.{os.getpid()}.{threading.get_native_id()}.tmp")
    fd = -1
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
        os.fchmod(fd, mode)
        f = os.fdopen(fd, "wb")
        fd = -1                            # fd 的所有权已交给 `f`
        with f:
            fill(f)
            f.flush()
            # 先落盘再换名：否则断电后可能是「新名字、空内容」——rename 先于数据持久化，
            # 而空文件会被「已存在」判据当成已导出永久跳过（密钥缓存则是读出空串）。
            os.fsync(f.fileno())
            st_fd = os.fstat(f.fileno())
            st_path = os.lstat(tmp)
            if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
                raise OSError("临时文件在写入期间被替换")
            os.replace(tmp, dest)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass                       # 抹不掉也不掩盖原始错误
        raise


def sweep_stale_tmp(dest: pathlib.Path) -> None:
    """清掉崩溃遗留的 `<dest>.<pid>.<tid>.tmp`（`atomic_write` 的产物）。**只清死 pid 的**——活进程的
    tmp 可能正在被写，绝不碰（与 `decrypt.sweep_stale_tempdirs` 同一立场）。尽力而为。

    例外：pid 活着、但那个进程**确定晚于**该文件的 mtime 才启动（`pid_started_after`）——它只是
    复用了这个 pid，写 tmp 的那个早已死了。不加这条，pid 被无关进程复用后残留永不清理（密钥
    缓存的半成品也在其列）。判不出来时 `pid_started_after` 答 False，保守不清。"""
    prefix = dest.name + "."
    try:
        # 只列名字，挑中的才建路径：每次原子写都走这里，目录里几千个文件时逐个建 `Path`
        # 比写文件本身还贵
        names = os.listdir(dest.parent)
    except OSError:
        return
    for n in names:
        if not n.startswith(prefix) or not n.endswith(".tmp"):
            continue
        pid = n[len(prefix):-len(".tmp")].split(".", 1)[0]   # `<pid>` 或 `<pid>.<tid>`
        if not pid.isdigit():
            continue
        p = dest.parent / n
        if pid_alive(int(pid)):
            try:
                mtime = int(p.stat().st_mtime)
            except OSError:
                continue
            if not pid_started_after(int(pid), mtime):
                continue
        try:
            p.unlink()
        except OSError:
            pass


def time_machine_state() -> str | None:
    """同 `time_machine_excluded`，但本进程的 `ensure_home_dirs` 刚查到过 `[Excluded]`（且没去改它）
    时直接用那一次的结果：`status` 此前对同一个目录查两遍 `tmutil isexcluded`。"""
    return _tm_seen if _tm_seen is not None else time_machine_excluded()


def time_machine_excluded() -> str | None:
    """备份排除的**真实状态**（只读查询 `tmutil isexcluded`）：`[Excluded]` / `[Included]`；
    判不出来（无 tmutil / 超时 / 非零退出 / HOME_DIR 还不存在）→ None。

    F2（T9 复审，P2）：EA-054 的原修法记的是「上次 `addexclusion` 尝试的成败」——**进程内**
    状态，而 CLI 一次调用一个进程，唯一消费点 `status` 因此恒拿到 None（那行永不打印）；
    即便拿到，本机形态也是假 ✗。改成查真实状态：回答的是「现在排没排除」，与 purge 的
    `tmutil isexcluded` 核查同源同口径。**判不出来与没排除是两件事**，前者返回 None。
    """
    if not os.path.isdir(HOME_DIR) or shutil.which("tmutil") is None:
        return None                    # 没建过、进不去的目录谈不上排除；无 tmutil 就判不出来
    try:
        r = subprocess.run(["tmutil", "isexcluded", str(HOME_DIR)],
                           capture_output=True, text=True, timeout=10)
    except Exception:                  # noqa: BLE001 — 探测失败只表示「判不出来」
        return None
    if r.returncode != 0:
        return None
    return (r.stdout or "").strip() or None          # tmutil 原文（含路径），与 purge 同口径


def container_bundle() -> pathlib.Path:
    """写闸门的判据根：`…/com.tencent.xinWeChat`（整个容器 bundle）。

    **调用时由 `CONTAINER_DATA.parent` 派生，不做模块常量**：测试会 monkeypatch
    `private.CONTAINER_DATA` 把判据重定向到 tmp（`test_fault_injection` /
    故障矩阵用例），import 期绑定的副本会让那条重定向静默失效。

    定义在文件末尾是**刻意的**：故障矩阵按**行号**冻结（`private.py:65:resolve` 这类），
    在文件前部插函数会把所有行号推移，整批格子随之「故障未命中」。追加在末尾，
    行号零位移。
    """
    return CONTAINER_DATA.parent
