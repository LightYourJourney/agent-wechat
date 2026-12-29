"""数据销毁：清单 → 计划 → 执行 → 核查。只做 CLI，不进 MCP。

两条不可违反的约定：
- 数据目录里有哪些产物、叫什么名字，唯一来源是 `private.HOME_ENTRIES`（ADR-0001）；会被测试
  重定向的路径从**拥有它的模块**的常量取（keys.CACHE_FILE / store.db_paths() / decrypt.tmp_dir() /
  vector.MODEL_CACHE_DIR / tasks.TASKS_FILE / store.exclusions_db_paths() / media.export_root()）。
  本模块**不得**自己拼 "passphrase.json" 这类字面量——那是不随拥有者演进的第二份来源。
- 引用其它模块的常量一律走 `from . import keys` + `keys.CACHE_FILE`，
  绝不 `from .keys import CACHE_FILE`：后者在导入时绑定值，测试 monkeypatch 会失效。
"""
from __future__ import annotations

import contextlib
import errno
import glob
import os
import pathlib
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace

from . import artifacts as layout
from . import (bootstrap, decrypt, errors, exclusions, keys, media, messages, migrations, moments,
               private, retention, shard_hints, store, tasks, vector)

_run = subprocess.run          # 模块级替换点（同 account._run）：测试注入桩


@dataclass(frozen=True)
class Artifact:
    """一个可被销毁的路径。每条一个对象，path 是单数——计划表逐行渲染与它一一对应。

    **没有人类可读的 label 字段，不要加回来**：它此前只服务于 `--all` 的 loose 行
    （「已知产物：向量模型缓存」），而那些行现在都进了 items 段，靠 scope + sensitive +
    rebuild 三列说话。最后一个读者消失之后，label 就成了没人核对、会静默漂移的第二份来源
    ——正是本模块开篇禁止的那件事，而它恰好是 media/ 与 moments/ 漏掉的那次事故的成因。

    `unrebuildable` 与上面那条告诫**同源、不冲突**：「删了就不可重建」这条事实的**结构化
    形式**在这里（出处即本表），`rebuild` 那段自由文本只管展示代价。判据不与文本重叠——
    计划表该不该为一项单列「不可重建：…」读的是这个布尔；拿 `rebuild` 的措辞或路径比对当
    判据，等于让渲染层自己给自己出题，文案改一个词就静默失效。第二件不可重建的产物出现时，
    它在这里标 True 即可，入口层不必再认一遍。
    """
    scope: str | None   # 具名范围的开关名；None = 有拥有者但没有开关，只随 --all 一起删
    path: pathlib.Path
    kind: str           # "file" | "dir" | "table"：决定 unlink / rmtree / 按行删，不靠调用方猜
    sensitive: bool
    rebuild: str        # 重建代价，写进计划表（**只负责展示**；判据见 unrebuildable）
    unrebuildable: bool = False   # 删了就回不来的产物；计划表据它单列一句（spec §4.1③）
    # kind == "table" 时：`path` 是表所在的库文件，这里是表名。删的是**行**，库文件留着
    # （它是 `--index` 的产物）；`--all` 删整个文件，不为它单列（见 `plan`）。
    table: str | None = None


def _holders(path: pathlib.Path) -> list[int]:
    """持有该文件的进程 pid 列表。

    为什么是这个机制而不是查 tasks 注册表：注册表只覆盖**本工具登记过的**任务，而这里
    要防的是「文件仍被打开」本身——非本工具进程（或已被收割成 failed 的记录）也持有它。
    持有句柄检测跨进程，且直接对应真正要防的那件事：unlink 一个仍被打开的文件会
    「成功但空间不释放」。（T7 修轮注：注册表的读路径此前对长驻进程永远看不到活任务，
    F2 已修；本处机制不因此改变，理由换成上面这条。）

    已知限制（本轮明确不修）：`lsof <目录>` 列出的是**持有该目录本身**的进程，不是「开着
    目录里某个文件」的进程——实测同一个进程，`lsof -n -P d/open.db` 找得到，`lsof -n -P d`
    却返回 exit 1、无输出。于是 `purge --tmp` 探测不到正在 decrypt 的任务（它持有
    `tmp/awdec-*/` 里的快照，CLI 后端下还有 `plain.db`），照样会删掉那个目录。要覆盖得换 `lsof +D`：它逐个文件递归，
    在 --all 那种整树规模上代价不可接受。
    """
    if not path.exists():
        return []
    try:
        r = _run(["lsof", "-n", "-P", str(path)],
                 capture_output=True, text=True, timeout=15)
    except Exception:
        return []          # lsof 缺失/超时：不因探测失败而阻断销毁
    pids = []
    for line in (r.stdout or "").splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            pids.append(int(parts[1]))
    return sorted(set(pids))


def known_artifacts() -> tuple[Artifact, ...]:
    """**全部已知产物**的清单。**调用时求值**——测试靠 monkeypatch 重定向路径。

    与 artifacts() 的分工是「有没有 CLI 开关」：这里含 scope=None 的那几条，它们只随
    `--all` 一起删，但计划表照样要印出敏感度与重建代价。

    数据目录里有什么由 `private.HOME_ENTRIES` 说了算；这里只给要单独交代的项（有开关、有重建
    代价、路径会被测试重定向）写一行，其余按清单补在末尾、随 `--all` 删——漏写一行不会让
    自家文件变成计划表里「来历不明」的条目。
    """
    out = [Artifact("keys", keys.CACHE_FILE, "file", True,
                    "重建需 sudo + 在微信内退出登录再重新登录"),
           # 损坏缓存的留底副本**装着密钥**（`keys.save_cached_hex` 在覆盖坏文件前留的），
           # 与缓存同级敏感、同一个开关删；锁文件是空的，跟着一起收。
           Artifact("keys", keys.corrupt_copy(), "file", True, "无"),
           Artifact("keys", keys.lock_file(), "file", False, "无")]
    # 写缓存 / 留底副本时被 SIGKILL 留下的 tmp 半成品，同样装着全部账号的密钥（只在盘上有时才列）
    out += [Artifact("keys", p, "file", True, "无") for p in keys.leftover_tmp_files()]
    # 重建代价只说**可重建**的那部分；人工记录（事实记忆、编辑过的 OCR/ASR 文本等）不在其中，
    # 它们的数量由 `plan().manual` 盘点、`retention.loss_lines` 列出——这里写成「重建」会把一次
    # 数据销毁说成一次索引重建（外部审查指出的缺陷）。
    out += [Artifact("index", p, "file", True,
                     "重导约 1.5–2 分钟 + 向量重嵌约 2.5–3 小时；**人工记录不可重建**（见下）")
            for p in store.db_paths()]
    # 全局语义检索的近似近邻索引（每账号一个文件）：装的是 int8 量化后的向量，与 index.db 里的
    # 向量同级敏感、随 `--index` 一起删；index.db 没了它也就没了意义（token 对不上）。
    out += [Artifact("index", vector.ann_dir(), "dir", True, "随下一次向量构建自动重建")]
    # 两张旁路载荷表：住在 index.db 里，此前没有具名范围，只能 `--index`（连 68 万向量一起重建）
    # 或 `--all` 连带删。按行删，库文件不动。删掉之后由各自的回填命令写回来；parts 另外会被
    # 之后的导出逐步写回（第十轮起导出写新到与回看到的 appmsg）。表名的唯一出处是 store 的常量。
    # · parts：appmsg 的原始 XML（引用 / 链接 / 文件 / 转账的完整载荷）
    # · extras：位置（48）/ 名片（42）的规范化 XML（坐标、地址、名片里的微信号）
    # · parts 的检索投影（v13，引用原文 / 转发子消息正文）：随 parts 一个开关。排在 parts 之前，
    #   让它的删除与核查各有一行（删 parts 时触发器也会连带删它，这一行就是那条连带的核查）
    out += [Artifact("parts", store.DB_PATH, "table", True,
                     "随 msg_parts 重建（导出 / `appmsg rebuild`）", table=store.AUX_TABLE),
            Artifact("parts", store.DB_PATH, "table", True,
                     "重跑 `appmsg rebuild`（重扫微信库）", table=store.PARTS_TABLE),
            Artifact("extras", store.DB_PATH, "table", True,
                     "重跑 `extras rebuild`（重扫微信库）", table=store.EXTRAS_TABLE)]
    # 本表的顺序即计划表的行序，也即 CLI 那句「必须指定至少一个范围：…」里的开关序
    # （cli.py 从这张表演绎名单），三处同源，改这一处就够。
    out += [
        Artifact("media", media.export_root(), "dir", True,
                 "从本机重新导出（历史媒体可能已缺失；贴纸需显式 --with-cdn 且联网）"),
        Artifact("moments", moments.export_root(), "dir", True,
                 "从本机重新导出（默认离线，--with-media 才联网）"),
        Artifact("tmp", decrypt.tmp_dir(), "dir", True, "无"),
        Artifact(None, vector.MODEL_CACHE_DIR, "dir", False, "重新下载"),
        # 任务记录带着导出过的会话 id（`purge --chat` 会剔掉指名该会话的那些）
        Artifact(None, tasks.TASKS_FILE, "file", True, "无"),
        # 跨进程锁文件（0 字节）：路径跟着 `tasks.TASKS_FILE` 走
        Artifact(None, tasks.lock_file(), "file", False, "无"),
        # 向量构建的跨进程互斥锁（0 字节）
        Artifact(None, vector.lock_file(), "file", False, "无"),
        # 翻页提示缓存：存着分片路径与会话 md5（与 `media/<md5>/` 的目录名同级敏感）。
        # `purge --chat` 只剔该会话的条目（`ShardHints.forget`），整个文件随 `--all` 删。
        Artifact(None, shard_hints.path(), "file", True, "无"),
        # 翻页提示缓存读-改-写的跨进程锁（0 字节），同 tasks.lock_file 那条
        Artifact(None, shard_hints.lock_path(), "file", False, "无"),
    ]
    # 删了就不可重建的独立文件：它没了，被删的内容下次导出就全回来了（spec §4.1③）。
    # `index.db` 里另有不可重建的人工记录，那一笔由 `retention.inventory` 数、计划表单独列。
    # 它也是 WAL（`store.exclusions_db_paths`）：`-wal` / `-shm` / `-journal` 列为已知产物
    # （`--all` 不把它们当来历不明的散落条目），同级敏感（`-wal` 里可能有还没 checkpoint 的
    # 墓碑）；「不可重建」这一句仍只挂在基库上——计划表据它单列一次，文件族是同一份清单。
    ex_db, *ex_side = store.exclusions_db_paths()
    out += [Artifact(None, ex_db, "file", True,
                     "不可重建：它没了，被删内容下次导出会回来", unrebuildable=True)]
    out += [Artifact(None, p, "file", True, "排除清单的 WAL 伴生文件，随它一起删")
            for p in ex_side]
    # 表产物与库文件同路径，不算「这个文件有一行」
    listed = {a.path for a in out if a.kind != "table"}
    out += [Artifact(None, p, e.kind, e.sensitive, "无")
            for e in private.HOME_ENTRIES
            if (p := private.home_path(e.name)) not in listed]
    return tuple(out)


def artifacts() -> tuple[Artifact, ...]:
    """**具名范围**的清单：有 CLI 开关、能被单独选中的那些（`--keys` / `--index` / `--parts` /
    `--extras` / `--media` / `--moments` / `--tmp`）。名单与顺序都由 known_artifacts() 决定，
    CLI 的那句「必须指定至少一个范围：…」也从这里演绎，不另写一份。"""
    return tuple(a for a in known_artifacts() if a.scope is not None)


@dataclass(frozen=True)
class PlanItem:
    artifact: Artifact
    exists: bool
    size: int          # 字节；不存在时为 0
    is_symlink: bool
    rows: int | None = None   # 仅 kind == "table"：当前行数（库文件不在时为 0）


@dataclass(frozen=True)
class LooseEntry:
    """`--all` 时 HOME_DIR 顶层的散落条目。**带体积**，因为计划表要逐条印出来——
    spec §3 的 `--all` 样例表里 `models/` 有 95 MB、`tasks.json` 有 2 B，只有路径的
    loose 印不出那一列。"""
    path: pathlib.Path
    size: int


@dataclass(frozen=True)
class PurgePlan:
    all_: bool
    items: tuple[PlanItem, ...]        # 具名产物（--all 时亦为「已知产物」部分）
    loose: tuple[LooseEntry, ...]      # 仅 --all：HOME_DIR 顶层不属于任何具名产物的条目
    # 仅 --all：上次 `--all` 中途被打断留下的同级改名目录（`<数据目录名>.purging-*`），一并删
    leftovers: tuple[pathlib.Path, ...] = ()
    # 仅 `--index` / `--all`：index.db 里不可重建 / 只能部分重建的人工记录盘点（只读；读不出来的项
    # 为 None = 未知）。预览与直接执行用的是**同一份**计划，所以两条路径看到的风险提示一致。
    manual: retention.Inventory | None = None
    # 仅 `--parts` / `--extras`（且不删整库时）：「微信里已删除、源库已不存在」的消息数
    # （retention.CATALOG 的 PARTIAL 类）。这两个范围清掉的派生行重扫读不回来这部分。
    gone: retention.Inventory | None = None


def _table_rows(a: Artifact) -> int | None:
    """表产物当前的行数；库文件不在 → None。**只读打开**（`mode=ro`）：plan / verify 都不许
    把库建出来，也不许跑迁移（`store.open()` 两样都做）。表还没建（旧库）算 0 行。
    读不了（损坏 / 权限 / 被锁）原样抛 `sqlite3.Error` / `OSError`，由调用方翻成 PurgeRefused。"""
    if not name_there(a.path):
        return None
    con = sqlite3.connect(private.sqlite_ro_uri(a.path), uri=True)
    try:
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                       (a.table,)).fetchone() is None:
            return 0
        return int(con.execute(f'SELECT count(*) FROM "{a.table}"').fetchone()[0])
    finally:
        con.close()


def _purge_table(a: Artifact, failed: list[tuple[pathlib.Path, str]],
                 ann_affected: set[str]) -> bool:
    """按行删一个表产物，返回是否删掉了行。库文件不在就什么都不做——**不许**经 `store.open()`
    把刚被 `--index` 删掉（或从没建过）的库连 schema 建回来。

    `secure_delete` 与随后的 checkpoint 同 `purge --chat`（`_execute_chat_locked`）：被删行所在的
    页当场清零、`-wal` 里的旧帧尽力截断；另一个进程持着库时 checkpoint 会失败，忽略。辅助文本多时
    辅助 FTS 不逐行抹零、删完整表 optimize（`store.fts_bulk_delete`，同一事务）。

    `parts` 范围的两张表另有连带（`store.drop_aux_vectors`，与删行同一事务、在删之前）：辅助文本
    派生的分段向量删掉、受影响的消息进重嵌队列；受影响账号（删到分段，或仅主向量含引用 / 转发文本）
    的 ANN 文件随后删掉（同 `--chat`），删不掉的记进 `failed`（行已删掉、照样算删了；核查另由
    `verify` 的 ANN 残留一项报出）。两张表各调一次：第二次通常是空操作，只兜住两步之间新写进来的
    辅助文本。"""
    if not name_there(a.path):
        return False
    parts = a.scope == "parts"
    with _open_index() as con:                       # 加载 sqlite-vec：parts 要碰 vec_chunks
        con.execute("PRAGMA secure_delete=ON")       # 必须在 DELETE 之前
        con.execute("BEGIN IMMEDIATE")
        store.require_fts_secure_delete(con)
        ann_accts = store.drop_aux_vectors(con) if parts else []
        # 两张表删哪张都带走全部辅助文本（`msg_parts` 由触发器连带）
        aux = con.execute(f"SELECT count(*) FROM {store.AUX_TABLE}").fetchone()[0] if parts else 0
        with store.fts_bulk_delete(con, ("msg_aux_fts",), aux):
            n = con.execute(f'DELETE FROM "{a.table}"').rowcount
        con.commit()
        with contextlib.suppress(sqlite3.Error):
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    ann_affected.update(ann_accts)                   # 核查只查本次受影响的账号，不误报别的账号的旧残留
    for acct in ann_accts:                           # int8 向量里有转发子消息的嵌入：删不掉不能静默
        try:
            vector.drop_ann(acct)
        except OSError as exc:
            failed.append((pathlib.Path(exc.filename) if exc.filename else vector.ann_dir(),
                           f"近似索引没删掉（{acct}）：{exc}"))
    return n > 0 or bool(ann_accts)


def _item(a: Artifact) -> PlanItem:
    if a.kind == "table":
        try:
            n = _table_rows(a)
        except (sqlite3.Error, OSError) as exc:
            raise errors.PurgeRefused(
                f"读取索引失败，未生成销毁计划：{a.path}（{exc}）",
                hint="确认 index.db 可读、未损坏；" + errors.INDEX_REPAIR_HINT
            ) from exc
        return PlanItem(a, n is not None, 0, False, rows=n or 0)
    try:
        st = a.path.lstat()            # lstat 而非 stat：符号链接本身也要能看出来
    except (FileNotFoundError, NotADirectoryError):
        return PlanItem(a, False, 0, False)      # 真的不存在
    except OSError as exc:
        # 权限之类的失败不等于「不存在」——把它当不存在会让 dry-run 对着活文件印「（不存在）」，
        # 而这个命令的全部价值就在于让用户在动手前看清将发生什么。
        raise errors.PurgeRefused(f"无法读取待删路径：{a.path}",
                                  hint=f"{exc}；请先修正权限再重试") from exc
    is_link = a.path.is_symlink()
    # 目录量整树。此前目录一律由渲染器印「—」来回避这件事（inode 大小与整树体积差几个数量级），
    # 代价是**最大的一项看不到体积**——media/ 有 10 GB，印成「—」等于让用户在据以说 --yes 的
    # 那张表上看不见自己要删掉多少东西。而 execute 汇总行用的正是 _tree_size，两个数字本来就
    # 该是同一个（T4 已在 freed 上修过这个错，这是它最后一块残留）。
    # `not is_link` 的理由同 _loose_entry：跟随链接会把**目标**的整树算进来，而删除时 unlink
    # 的只是链接本身，目标是留存的。
    if a.kind == "dir" and not is_link:
        return PlanItem(a, True, _tree_size(a.path), False)
    return PlanItem(a, True, st.st_size, is_link)


def _loose_entry(p: pathlib.Path) -> LooseEntry:
    """散落条目的体积。**目录量整树**：`lstat().st_size` 是 inode 自身大小（几十到几百字节），
    会让 models/ 这种几百 MB 的目录印成「96 B」——T4 已在 freed 上修过同一个错误，
    这是它在计划表里的形态。量不出来就报 0：比报一个假数字好。

    `is_dir() and not is_symlink()` 而不是直接 `is_dir()`：前者跟随符号链接，指向目录的链接
    会被当成目录量整树，而 --all 下它只会被 rmtree 当作普通条目 unlink，目标留在盘上。
    """
    try:
        if p.is_dir() and not p.is_symlink():
            return LooseEntry(p, _tree_size(p))
        return LooseEntry(p, p.lstat().st_size)
    except OSError:
        return LooseEntry(p, 0)


def _home_of_uid(uid: int) -> pathlib.Path | None:
    """passwd 里该 uid 的家目录；查不到（容器里的临时 uid、非 POSIX）返回 None。"""
    try:
        import pwd
    except ImportError:
        return None
    try:
        return pathlib.Path(pwd.getpwuid(uid).pw_dir)
    except KeyError:
        return None


def _user_homes() -> tuple[pathlib.Path, ...]:
    """「这个人的主目录」的全部候选，**每个都已 resolve**。

    为什么要一组而不是一个：判据来自 `pathlib.Path.home()`（即 `$HOME`），于是换过 `HOME`
    的 shell 里这套判据跟着变——本项目为 bootstrap 文档化了 `sudo`，而 `sudo` 下
    `HOME=/var/root`，此时 `/Users/<你>` 能过闸，「少打 /.agent-wechat」的手滑拦不住。
    `SUDO_UID` 是 sudo 给出的**发起者** uid，拿它查 passwd 才还原得出那个人。

    为什么要 resolve：调用方拿 `home.resolve()` 的**产物**来比，而 `Path.home()` 是未解析的。
    macOS 上 `/tmp → /private/tmp` 恒成立，只解析一边会让两条判据**永远为假**——
    `_escapes_home` 里同一个错误已经修过（那里注释明写「两边都要解析过才能比」）。
    """
    raw = {pathlib.Path.home()}
    uids = [os.getuid()]
    sudo_uid = os.environ.get("SUDO_UID", "")
    if sudo_uid.isdigit():
        uids.append(int(sudo_uid))
    for uid in uids:
        h = _home_of_uid(uid)
        if h is not None:
            raw.add(h)
    out = []
    for h in raw:
        try:
            out.append(h.resolve(strict=False))
        except (OSError, RuntimeError):
            continue        # 单个候选解析不出来就跳过它，不让一个坏候选拖垮整道闸门
    return tuple(out)


_ABSENT_ERRNOS = (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG)


def _same_dir(a: pathlib.Path, b: pathlib.Path) -> bool:
    """待判路径 `a` 是不是**就是**目录 `b`（比 st_dev + st_ino）。任一方不存在 → False
    （不存在的路径不可能是某个现存目录）；判不出来（权限 / IO）→ 原样抛 OSError，调用方拒绝。

    `a` 用 `lstat`（**不跟随末级**）：`HOME/tmp -> /tmp` 这种链接本身不是 /tmp，留给符号链接
    闸门按「待删路径是符号链接」报；`samefile` 会跟随它、报成「拒绝销毁系统目录」。"""
    try:
        sa, sb = os.lstat(a), os.stat(b)
        return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)
    except OSError as exc:
        if exc.errno in _ABSENT_ERRNOS:
            return False
        raise


def _contains_by_identity(root: pathlib.Path, target: pathlib.Path) -> bool:
    """按目录身份判 `root` 是不是 `target` 的祖先：`target` 的某个祖先 `anc` 之下那段相对路径
    接到 `root` 后面，指的就是 `target` 本身。覆盖 `/users`（大小写）与
    `/System/Volumes/Data/Users`（firmlink）这类字符串上不是祖先、实际是祖先的拼写。

    拼出来的路径**逐级 lstat**，中途任何一级是符号链接就不算：`samefile` 会跟随链接，数据目录里
    一条 `<home>/me -> ~` 就让拼出的 `<home>/me` 与主目录「同一个」，误拒「主目录的祖先」。
    `root` 由调用方 resolve 过（自身不含链接），firmlink 与大小写变体都不是链接，照常比得上。"""
    return any(not _crosses_symlink(root, root / target.relative_to(anc))
               and _same_dir(root / target.relative_to(anc), target)
               for anc in target.parents)


def _crosses_symlink(root: pathlib.Path, path: pathlib.Path) -> bool:
    """`root` 之下到 `path` 的每一级里有没有符号链接。某一级不存在 → True（拼出的路径不可能是
    现存目录，按「不是同一目录」处理）；判不出来（权限 / IO）→ 原样抛 OSError，调用方拒绝。"""
    p = root
    for part in path.relative_to(root).parts:
        p = p / part
        try:
            if stat.S_ISLNK(os.lstat(p).st_mode):
                return True
        except OSError as exc:
            if exc.errno in _ABSENT_ERRNOS:
                return True
            raise
    return False


def _refuse_protected(resolved: pathlib.Path, homes: Sequence[pathlib.Path],
                      note: str = "") -> None:
    """`resolved`（已解析）是用户主目录、其祖先、系统或共享目录 → PurgeRefused；判不出来同样拒绝。
    数据目录本身（`_check_home_is_sane`）与每个具名产物的待删路径（`plan`）共用这一道判据；
    `note` 点明待删路径是哪个范围的目标（数据目录本身时为空）。"""
    # 常见系统/共享顶层目录（含 $TMPDIR 根）：只按精确相等拦截，不影响其下独立子目录（如测试夹具）。
    # 名单与数据目录闸门共用 `private.protected_system_dirs()`。
    sys_dirs = private.protected_system_dirs()
    # 「相等 / 祖先」除了比字符串还要比**目录身份**（同 `private.container_verdict`）：大小写不敏感
    # 的 APFS 上 `/users/<你>`、`/TMP`，以及 firmlink 的 `/System/Volumes/Data/Users/<你>`、
    # `/System/Volumes/Data/private/tmp`，与 `resolve()` 的产物字符串不等、却是同一个目录——
    # 只比字符串时这些拼写全部过闸（sudo 下连容器兜底也不在），实测删掉了主目录里的文件。
    try:
        for h in homes:
            if resolved == h or _same_dir(resolved, h):
                raise errors.PurgeRefused(f"拒绝销毁用户主目录：{resolved}{note}",
                                          hint="AGENT_WECHAT_HOME 指向了不该被销毁的目录")
            if h.is_relative_to(resolved) or _contains_by_identity(resolved, h):
                raise errors.PurgeRefused(f"拒绝销毁用户主目录的祖先：{resolved}{note}",
                                          hint="AGENT_WECHAT_HOME 指向了不该被销毁的目录")
        is_sys = resolved in sys_dirs or any(_same_dir(resolved, d) for d in sys_dirs)
    except OSError as exc:
        # 判不出来就不删（同符号链接环那一支）
        raise errors.PurgeRefused(
            f"目录不可读，无法确认它是不是用户主目录（或其祖先）、系统目录，拒绝执行销毁：{resolved}{note}",
            hint=f"{exc}；请先修正权限（需要读 + 进入权限），再重试") from exc
    if is_sys:
        raise errors.PurgeRefused(f"拒绝销毁系统或共享目录：{resolved}{note}",
                                  hint="AGENT_WECHAT_HOME 必须指向独立的数据子目录（如 ~/.agent-wechat）")


def _check_target_is_sane(a: Artifact, homes: Sequence[pathlib.Path]) -> None:
    """具名产物的待删路径本身也过 `_refuse_protected`：数据目录过了闸，不等于它下面的目标也安全
    ——`AGENT_WECHAT_HOME=/private`（`/private` 不在系统目录名单里）时 `--tmp` 要删的就是系统的
    `/private/tmp`。只解析**父目录**、不跟随末级：末级是符号链接的情形由 execute 的链接闸门管
    （它删的是链接本身，或按逃逸拒绝），这里跟随反而会把「链接指向 ~」误说成「目标是主目录」。"""
    note = f"（{'--' + a.scope if a.scope else '--all'} 的待删路径）"
    # 先 lstat（同 `_item` 的口径与文案）：不存在的路径删不到任何东西，不必判；父目录不可读时
    # 报「无法读取待删路径」，别让下面的身份比对把病因说成「判不出是不是主目录」。
    try:
        a.path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return
    except OSError as exc:
        raise errors.PurgeRefused(f"无法读取待删路径：{a.path}",
                                  hint=f"{exc}；请先修正权限再重试") from exc
    try:
        resolved = a.path.parent.resolve(strict=False) / a.path.name
    except (OSError, RuntimeError) as exc:
        raise errors.PurgeRefused(f"无法解析待删路径，拒绝执行销毁：{a.path}{note}",
                                  hint=f"{exc}；请检查该路径是否为符号链接环") from exc
    _refuse_protected(resolved, homes, note)


def _check_home_is_sane(home: pathlib.Path) -> None:
    """拒绝看起来不像数据目录的 HOME_DIR。**这是一道数据丢失闸门，不是洁癖。**

    `private.HOME_DIR` 来自 `$AGENT_WECHAT_HOME`。**空值**自 EA-003 起已在 `private` 那一侧回落
    默认目录（取值用 `or`）；但**相对路径**（如 `AGENT_WECHAT_HOME=.` 或 `data`）仍会按当前
    工作目录解析——于是 `purge --all --yes` 会递归删掉**当前工作目录**（此前空值时实测确认，
    且输出最后一行还打着 ✅）。该变量是文档化的一等开关（含 MCP 的 env），写错是现实输入。

    「用户主目录」跑的是 `_user_homes()` 的**全部候选**（`$HOME` ∪ 本进程 uid 的家 ∪
    `$SUDO_UID` 的家），而不是单个 `Path.home()`：提权下 `$HOME` 变成 `/var/root`，
    只比一个的话 `/Users/<你>` 就过闸了。
    """
    if not home.is_absolute():
        # 先判这个再 resolve：相对路径 resolve 之后就落在 CWD 下了，
        # 先 resolve 会让消息退化成「拒绝销毁用户主目录」——指不到真正的原因。
        raise errors.PurgeRefused(
            f"拒绝在相对路径上执行销毁：{home!r}",
            hint="AGENT_WECHAT_HOME 被设成了相对路径？它会按当前工作目录解析；请改成绝对路径")
    try:
        resolved = home.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        # 符号链接环：3.12 的 Path.resolve 抛 RuntimeError（3.13 才改成 OSError）。
        # 不接住的话它会以裸异常穿透 CLI，**dry-run 也会崩**——而这个命令的全部价值就在于
        # 让用户在动手前看清将发生什么。判不出来就不删。
        raise errors.PurgeRefused(
            f"无法解析待销毁目录，拒绝执行销毁：{home}",
            hint=f"{exc}；请检查该路径是否为符号链接环") from exc
    if resolved == pathlib.Path("/"):
        raise errors.PurgeRefused(f"拒绝销毁文件系统根：{resolved}",
                                  hint="AGENT_WECHAT_HOME 指向了不该被销毁的目录")
    homes = _user_homes()
    if not homes:
        raise errors.PurgeRefused(
            f"无法确认用户主目录位置，拒绝销毁：{resolved}",
            hint="请检查 HOME 环境变量或系统用户配置后重试")
    _refuse_protected(resolved, homes)
    # 微信容器（及其上级）是只读红线：`purge --all/--media/--tmp` 不经过 `private.ensure_home_dirs()`，
    # 必须在这里拦截。`None`（判不出来，例如父目录不可读）同样拒绝（fail-closed），文案指明真因。
    verdict = private.container_verdict(resolved)
    if verdict is True:
        raise errors.PurgeRefused(
            f"拒绝销毁落在微信容器（或其上级目录）的路径：{resolved}",
            hint="AGENT_WECHAT_HOME 必须指到容器之外（例如 ~/.agent-wechat）；微信容器是只读的")
    if verdict is None:
        raise errors.PurgeRefused(
            f"数据目录或其父路径不可读，无法确认是否落在微信容器内，拒绝销毁：{resolved}",
            hint="请先修正父目录权限后重试")


def _check_home_looks_like_ours(home: pathlib.Path) -> None:
    """`--all` 专用：目标必须**看起来像本工具的数据目录**，否则拒绝。

    `_check_home_is_sane` 是黑名单（根、主目录及其上级、系统目录、微信容器）；黑名单之外的
    真实目录它拦不住——`AGENT_WECHAT_HOME=~/Documents` 时 `purge --all --yes` 会把整个目录
    rmtree 掉。这里补一道正面判据，满足任一条即放行：
      · 目录不存在或是空的（幂等删除）；
      · 顶层有一个本工具的**真实普通文件**型产物（索引库、密钥缓存、排除清单、任务表…）。
    只有 `media/`、`models/`、`tmp/` 这类通用目录名不算凭据（与数据目录位置闸门同口径）：
    一个只装着通用子目录、没有任何本工具文件的目录不整树删除，让人自己确认。
    """
    try:
        ours = _looks_like_ours(home)
    except OSError as exc:
        raise errors.PurgeRefused(
            f"读不了待销毁目录，拒绝执行 --all：{home}",
            hint=f"{exc}；请先修正权限后重试") from exc
    if ours:
        return
    raise errors.PurgeRefused(
        f"拒绝 --all：{home} 里没有任何本工具的文件（索引库 / 密钥缓存 / 排除清单 / 任务表），"
        "却有别的内容——它看起来不是数据目录",
        hint="AGENT_WECHAT_HOME 指错了？确认无误的话请手工删除该目录；"
             "只想删某一类产物用具名范围（--media / --tmp 等）")


def _looks_like_ours(d: pathlib.Path) -> bool:
    """`_check_home_looks_like_ours` 的判据本身，对任意目录 `d` 判（已知产物按相对数据目录的
    位置平移到 `d` 下）：上次 `--all` 中途被打断留下的改名目录也走这一套。读不了目录抛 OSError。

    只认真实普通文件（`lstat` + `S_ISREG`）：同名目录或符号链接不能冒充数据目录标记。"""
    entries = list(d.iterdir()) if d.is_dir() else []
    if not entries:
        return True
    known: dict[pathlib.Path, str] = {}
    for a in known_artifacts():
        if a.kind == "table":
            continue        # 表产物与 index 共用库文件路径：不跳过会把 index.db 的 "file" 覆盖掉
        try:
            known[d / a.path.relative_to(private.HOME_DIR)] = a.kind
        except ValueError:
            continue
    for e in entries:
        if not stat.S_ISREG(e.lstat().st_mode):
            continue
        if known.get(e) == "file" or private._is_home_marker_entry(e):
            return True
    return False


_PURGING_INFIX = ".purging-"


def _purging_leftovers(home: pathlib.Path) -> tuple[pathlib.Path, ...]:
    """上次 `--all` 中途被打断留下的同级改名目录（`<数据目录名>.purging-*`，见
    `_remove_home_tree`）。只认真实目录（符号链接不认）；父目录读不了就当没有。"""
    prefix = home.name + _PURGING_INFIX
    try:
        names = sorted(n for n in os.listdir(home.parent) if n.startswith(prefix))
    except OSError:
        return ()
    out = []
    for n in names:
        q = home.parent / n
        with contextlib.suppress(OSError):
            if stat.S_ISDIR(q.lstat().st_mode):
                out.append(q)
    return tuple(out)


def plan(scopes: frozenset[str], all_: bool = False) -> PurgePlan:
    """生成删除计划。**纯只读**：不创建、不删除、不写任何东西。

    `--all` 的 loose 是「枚举 HOME_DIR 顶层减去**全部已知产物**」（known_artifacts()），
    而不是减去具名范围：后者列不出 models/ 这类**没有开关**的产物，它们会同时出现在 items
    与 loose 里，计划表把同一个路径渲染两遍。

    **没有 `home` 入参**（EA-031）：它曾让「计划里的路径」与「将被删的树」可以由两个不同的
    来源决定——`plan(home=A)` 给你看 A 的表，而 `execute` 只吃 plan、树却写死取
    `private.HOME_DIR`，于是真删删掉 B，连闸门检的都是 B 的理智性。那条入参自诞生起零调用方
    （全仓 grep 为零），照同模块 `plan_chat` 的先例删掉：树的拥有者只有 `private.HOME_DIR`
    一个来源。
    """
    home = private.HOME_DIR
    # 闸门在 plan 里而不是只在 execute 里：dry-run 的那张表就是用户据以说 --yes 的东西，
    # 计划表照常渲染完再由 execute 拒绝，等于默许了一张「将删除当前目录」的表。
    _check_home_is_sane(home)
    if all_:
        _check_home_looks_like_ours(home)      # dry-run 也拒：那张表就是用户据以说 --yes 的东西
    # 请求的范围必须真有产物认领。否则一次改名（或 CLI 开关与那张表各改一处）会让 purge 变成
    # **静默空操作**：dry-run 印一张空表、--yes 报「已删除 0 项，释放 0 B」并退 0——一门专门
    # 用来销毁数据的命令报成功却一个字节没删，是这个模块最不该产出的假象。
    named = {a.scope for a in artifacts()}
    unknown = sorted(str(s) for s in scopes if s not in named)
    if unknown:
        raise errors.PurgeRefused(
            f"未知的范围：{'、'.join(unknown)}",
            hint="CLI 的开关与 purge.artifacts() 的范围名漂移了（某一处改了名）")
    # spec §6 那一行：plan 阶段权限不足（目录不可读）→ PurgeRefused，**不是**「删除失败」，
    # 发生在任何 unlink 之前。此前这种情况会被 _item() 吞成「不存在」，于是 dry-run 对一堆
    # 活着的文件打「（不存在）」，而 --yes 会在 is_symlink() 上抛裸 PermissionError。
    # 用 os.access 取值而不是 try-stat：它对「不存在」返回 False（幂等路径要靠 exists 区分），
    # 而 exists() 在**父目录不可搜索**时会抛 EACCES 而非返回 False（3.12 的 _IGNORED_ERRNOS
    # 不含 EACCES），那种输入与「不可读」同归一类：判不出来就不删。
    try:
        unreadable = home.exists() and not os.access(home, os.R_OK | os.X_OK)
    except OSError:
        unreadable = True
    if unreadable:
        raise errors.PurgeRefused(f"目录不可读，拒绝生成销毁计划：{home}",
                                  hint="请先修正权限（需要读 + 进入权限），再重试")
    # --all 时 items 仍全部列出：计划表要显示 index/keys 的重建代价（spec §3 的 --all 表样）。
    # 表产物（kind == "table"）除外：`--all` 删的是整个库文件，它随 index 行一起没；单列一行
    # 还得打开库数行——库坏了 `--all` 恰恰是修法，不能因为读不了它就连计划都出不来。
    selected = [a for a in known_artifacts()
                if (all_ and a.kind != "table") or a.scope in scopes]
    # 每个待删路径本身也不许是系统目录 / 主目录（及其祖先）：dry-run 与 --yes 都经过这里
    homes = _user_homes()
    for a in selected:
        _check_target_is_sane(a, homes)
    items = tuple(_item(a) for a in selected)
    loose: tuple[LooseEntry, ...] = ()
    if all_:
        known = {a.path for a in known_artifacts()}
        try:
            top = sorted(home.iterdir())
        except OSError:
            # 承重分支，不是防御性填充：HOME_DIR 不存在时（全新安装，或刚跑过一次 --all
            # 之后）iterdir 会抛 FileNotFoundError，而 spec §5.1 第 5 步要求 --all 对此
            # 幂等。覆盖它的测试是 T4 的 test_execute_all_on_missing_home_is_idempotent，
            # 不是 T3 那两个（它们走 all_=False，根本不进这个分支）。
            top = []
        loose = tuple(_loose_entry(p) for p in top if p not in known)
    # 会删掉 index.db 的两条路（`--index`、`--all`）才盘点人工记录；按行删的 `--parts` / `--extras`
    # 只动可重建的载荷表，不涉及。盘点是只读的（`mode=ro`），失败只让对应项变「未知」，不拦销毁。
    destroys_index = all_ or "index" in scopes
    return PurgePlan(all_=all_, items=items, loose=loose,
                     leftovers=_purging_leftovers(home) if all_ else (),
                     manual=retention.inventory() if destroys_index else None,
                     gone=(retention.inventory(only=(retention.SOURCE_GONE_KEY,))
                           if not destroys_index and scopes & {"parts", "extras"} else None))


@dataclass(frozen=True)
class PurgeReport:
    removed: tuple[pathlib.Path, ...]
    failed: tuple[tuple[pathlib.Path, str], ...]
    freed: int                      # 已删除项的字节数之和
    home_removed: bool
    # 仅 `--parts`：本次连带影响到的账号（其 ANN 文件已被作废）。verify 只核查这些账号，
    # 避免把别的账号早先刷新失败留下的旧 ANN 文件误报成本次残留。
    parts_accounts: tuple[str, ...] = ()


def _remove(item: PlanItem) -> bool:
    """删除单个产物，返回是否真的删掉了东西。kind 决定 unlink 还是 rmtree——调用方不猜。

    入口重查存在性：CLI 是「先 plan（默认 dry-run）→ 用户确认 → 再 execute」，
    两步之间产物可能已被删掉，spec §5.1 第 5 步要求这算**成功**而不是失败。

    **判据是 `name_there`，不是 `exists()`**（EA-029）：`exists()` 跟随符号链接，悬空链接
    答「没有」，于是 `purge --media --yes`（`media/` 是悬空链接）走进上面那条幂等短路——
    报「已删除 0 项」、退 0，而同一份输出里的核查印 ❌「计划内仍未删除」。模块早就在
    `verify` / `execute_chat` / CLI 三处收敛到 `name_there`（「这个名字还在不在」），
    `_remove` 与 CLI 的退出码是这条例外的最后两处——判据只有一处时「报告说删了」与
    「核查说还在」不可能打架。
    """
    if not name_there(item.artifact.path):
        return False
    if item.artifact.kind == "file":
        item.artifact.path.unlink(missing_ok=True)
    else:
        shutil.rmtree(item.artifact.path)
    return True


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
    """整棵 `home` 树版本的逃逸判定（`--all` 及单元测试共用）。"""
    return _escapes_roots(link, (home,))


def _raise_oserror(exc: OSError) -> None:
    raise exc


def _tree_entries(root: pathlib.Path) -> list[pathlib.Path]:
    """整树的每个条目。指向目录的符号链接也要收——os.walk 把它们放进 dirnames
    且不跟随（followlinks 默认 False），只遍历 filenames 会漏掉它们。

    根不存在时返回空列表；存在的不可读子目录由 `onerror=_raise_oserror` fail-closed 抛出
    （外层转为 `PurgeRefused`），避免 `0o000` 子目录内藏匿逃逸符号链接/硬链接。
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

    与 `_escapes_home` 同一口径：判不出来就别删。**目录恒不适用**：目录的 `st_nlink` 是
    `2 + 子目录数`，天生 > 1（本机实测 `~/.agent-wechat` 32,151 个**文件**的 nlink 全为 1，
    所以正常安装不会被误伤）。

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


def _tree_size(root: pathlib.Path) -> int:
    """整树的字节数（只读元数据）。供 --all 用：那条路径绕过 items 循环，没有现成体积可加。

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


def execute(plan: PurgePlan) -> PurgeReport:
    """执行删除。**部分失败不中止**：敏感度高的产物应当继续被清除（spec §5.1 第 4 步）。"""
    # 与 plan() 同一道闸门，且必须是第一条语句：CLI 是「先 plan → 再 execute」，plan 到
    # execute 之间 private.HOME_DIR 可能被改指（或首次 plan 走的不是这条路径），到这里就
    # 只剩「已经开始删」了。
    _check_home_is_sane(private.HOME_DIR)
    if plan.all_:
        _check_home_looks_like_ours(private.HOME_DIR)
    # 在 HOME_DIR 已存在时通过 tasks.claim("purge") 与并发长任务互斥；HOME_DIR 本就不存在时
    # 跳过 claim，避免空目录幂等删除凭空造出目录与 tasks.json。数据目录是符号链接时只有 `--all`
    # 跳过（它本就拒绝链接目录，见 `_execute_locked`）：具名范围照常删链接目标里的产物，
    # 写入者也照常经这条链接登记——不登记的话，期间启动的导出 / 同步会被放行。
    if private.HOME_DIR.exists() and not (plan.all_ and private.HOME_DIR.is_symlink()):
        # 记录进 claim 前的整树体积（供 --all 计算 freed，不把本次 claim 临时写入的 tasks.json 算进去）
        pre_size = _tree_size(private.HOME_DIR) if plan.all_ else 0
        with contextlib.ExitStack() as stack:
            # **只容忍「登记不进注册表」**（写不动）：那时没有互斥、照常删。读不出来（损坏 / 无权限）
            # 不在此列——看不见别的进程的在飞任务，fail closed（`tasks.registry_unreadable`）。
            # 此前 try 包住的是整个 `_execute_locked`——删到一半抛 OSError 也会落进这里，
            # 对着已经半删的树在**没有 claim** 的情况下整个再跑一遍。
            try:
                own: str | None = stack.enter_context(tasks.claim("purge"))
            except errors.PurgeRefused:
                raise                     # 注册表读不出来：销毁类 fail closed，不当成「登记不进」放行
            except (OSError, errors.AgentWeChatError):
                own = None
            try:
                return _execute_locked(plan, own, pre_size=pre_size)
            except OSError as exc:
                # core 只抛项目异常；删除是幂等的，修正后重跑同一条命令即可收口
                raise errors.PurgeRefused(
                    f"销毁中途出错，部分产物可能已删除：{exc}",
                    hint="修正后重跑同一条命令（幂等）；删完会再做一次残留核查") from exc
    return _execute_locked(plan, None)


def _execute_locked(plan: PurgePlan, own_task: str | None, *,
                    pre_size: int | None = None) -> PurgeReport:
    # 表产物（`--parts`）不删任何名字：符号链接 / 硬链接 / 持有者三道闸都是为「删名字」设的，
    # 对它不适用（index.db 被 MCP server 开着是常态，按行删由 SQLite 的锁处理）。
    tables = [i for i in plan.items if i.artifact.kind == "table"]
    files = [i for i in plan.items if i.artifact.kind != "table"]
    # 符号链接检查在 **execute 时刻**重算，不用 plan 时刻的 i.is_symlink：CLI 是
    # 「先 plan（dry-run）→ 用户确认 → 再 execute」，这个窗口内路径被换成链接就漏掉了。
    try:
        dir_roots = tuple(i.artifact.path for i in files if i.artifact.kind == "dir")
        links = [i.artifact.path for i in files
                 if i.artifact.path.is_symlink()
                 and (_escapes_home(i.artifact.path, private.HOME_DIR)
                      if plan.all_
                      else (i.artifact.kind == "file"
                            or _escapes_roots(i.artifact.path, dir_roots)))]
        hard: list[pathlib.Path] = [
            i.artifact.path for i in files
            if not plan.all_ and i.artifact.kind == "file"
            and _has_another_name(i.artifact.path)]
        if plan.all_:
            # `--all` 扫整棵 HOME_DIR 即可，不再对具名子目录重复做第二遍 os.walk
            for p in _tree_entries(private.HOME_DIR):
                if p.is_symlink():
                    if _escapes_home(p, private.HOME_DIR):
                        links.append(p)
                elif _has_another_name(p):
                    hard.append(p)
            if private.HOME_DIR.is_symlink():
                links.append(private.HOME_DIR)
        else:
            for i in files:
                if i.artifact.kind != "dir" or i.artifact.path.is_symlink():
                    continue
                for p in _tree_entries(i.artifact.path):
                    if p.is_symlink():
                        if _escapes_roots(p, dir_roots):
                            links.append(p)
                    elif _has_another_name(p):
                        hard.append(p)
    except OSError as exc:
        raise errors.PurgeRefused(
            f"无法判定待删路径是否为符号链接，拒绝删除：{exc}",
            hint="请先修正权限（父目录需要读 + 进入权限），再重试") from exc
    links = list(dict.fromkeys(links))     # 同一路径可能既在 items 又在树扫描里，去重
    if links:
        raise errors.PurgeRefused(
            f"待删路径是符号链接，共 {len(links)} 处，拒绝删除：{links[0]}"
            + (f"（另有 {len(links) - 1} 处）" if len(links) > 1 else ""),
            hint="删链接不会删目标，会造成「已清干净」的假象；请手工处理")
    hard = list(dict.fromkeys(hard))
    if hard:
        raise errors.PurgeRefused(
            f"待删路径存在硬链接，共 {len(hard)} 处（同一个 inode 还有别的名字），"
            f"拒绝删除：{hard[0]}"
            + (f"（另有 {len(hard) - 1} 处）" if len(hard) > 1 else ""),
            hint="删名字不会删字节，会造成「已清干净」的假象；"
                 "请先处理那些链接（`ls -li` 看 inode 相同的就是）再重试")

    # 在飞任务检查（排除本次 claim 自身）：避免导出/向量构建/同步中途被整库删掉或删后写回。
    # 注册表读不出来 → `PurgeRefused`（fail closed）：不能把「看不见」当成「没有」。
    running = [t for t in tasks.running(strict=True) if t.get("id") != own_task]
    if running:
        kinds = sorted({t.get("kind") or "?" for t in running})
        raise errors.PurgeRefused(
            f"有长任务正在运行（{', '.join(kinds)}），拒绝销毁："
            "它可能在本次删除期间或之后写回数据",
            hint="等任务结束后重试（进度可用 MCP 的 `get_task_status` 查）")

    watched = [i.artifact.path for i in files if i.exists]
    if plan.all_:
        watched += [e.path for e in plan.loose]
    held = {p: pids for p in watched if (pids := _holders(p))}
    if held:
        detail = "；".join(f"{p.name} 被 pid {','.join(map(str, v))} 持有"
                          for p, v in held.items())
        raise errors.PurgeRefused(f"有进程正在使用待删产物，拒绝删除：{detail}",
                                  hint="等该进程结束（如向量构建任务）后重试")

    removed: list[pathlib.Path] = []
    failed: list[tuple[pathlib.Path, str]] = []
    ann_affected: set[str] = set()
    freed = 0

    if not plan.all_:
        for item in files:
            try:
                if not item.exists and not name_there(item.artifact.path):
                    continue
            except OSError as exc:
                failed.append((item.artifact.path, str(exc)))
                continue
            try:
                size = _tree_size(item.artifact.path) if item.artifact.kind == "dir" else (
                    item.size if item.exists else item.artifact.path.lstat().st_size)
                if not _remove(item):
                    continue
                removed.append(item.artifact.path)
                freed += size
            except OSError as exc:
                failed.append((item.artifact.path, str(exc)))
        # 表产物排在文件之后：同时给了 `--index` 时库文件已经没了，`_purge_table` 什么都不做。
        # 释放量不计：删行不缩小库文件（要缩只能 VACUUM 或 `--index` 重建）。
        for item in tables:
            try:
                if _purge_table(item.artifact, failed, ann_affected):
                    removed.append(item.artifact.path)
            except (sqlite3.Error, OSError, errors.AgentWeChatError) as exc:
                hint = getattr(exc, "hint", None)          # 修法只在 hint 里（如向量依赖没装）
                failed.append((item.artifact.path, f"{item.artifact.table} 表：{exc}"
                               + (f"（{hint}）" if hint else "")))

    home_removed = False
    if plan.all_:
        # 先取上次遗留的改名目录：本次改名出来的那个（删失败时）不在其中，留给核查去报
        stale = _purging_leftovers(private.HOME_DIR)
        if private.HOME_DIR.exists():
            freed = pre_size if pre_size is not None else _tree_size(private.HOME_DIR)
            shown = ([i.artifact.path for i in plan.items if i.exists]
                     + [e.path for e in plan.loose])
            root = _remove_home_tree(private.HOME_DIR, failed)

            def moved(p: pathlib.Path) -> pathlib.Path:
                # 计划里的路径是改名前的；改名成功后它们（若还在）在 root 之下
                try:
                    return root / p.relative_to(private.HOME_DIR)
                except ValueError:
                    return p
            if root.exists():
                freed = max(0, freed - _tree_size(root))
            failed_paths = {p for p, _ in failed}
            removed = []
            for p in shown:
                if moved(p) in failed_paths:
                    continue
                try:
                    if not name_there(moved(p)):
                        removed.append(p)
                except OSError:
                    continue
            try:
                # 改名成功时看的是改名后的那棵树：之后进场的写入者新建的数据目录不算没删掉
                home_removed = not name_there(root)
            except OSError:
                home_removed = False
        for left in stale:
            try:
                if not _looks_like_ours(left):
                    failed.append((left, "看起来不是本工具的数据目录，未删除（请手工确认）"))
                    continue
                size = _tree_size(left)
            except OSError as exc:
                failed.append((left, str(exc)))
                continue
            _remove_tree_by_fd(left, failed)
            with contextlib.suppress(OSError):
                if not name_there(left):
                    removed.append(left)
                    freed += size
    return PurgeReport(tuple(removed), tuple(failed), freed, home_removed,
                       tuple(sorted(ann_affected)))


def _remove_home_tree(home: pathlib.Path,
                      failed: list[tuple[pathlib.Path, str]]) -> pathlib.Path:
    """`--all` 的整树删除：**先把数据目录原子改名为同级的 `<名>.purging-<pid>-<ns>`，再删**。
    返回最后要删的那棵树的根（改名成功时是改名后的目录，否则是 `home`），供调用方核对。

    改名之前，别的写入者入场时（`tasks.claim` / `tasks.start`）靠 tasks.json 里那条 purge 记录
    拒绝；改名之后再进场的写入者看到数据目录不在，建的是一个全新的目录——那是 purge 之后的
    正常数据，不会写进正在删的树，也不会让收尾的 rmdir 失败。改名失败（父目录不可写等）时退回
    原地删：tasks.json 与它的锁文件**最后删**（删除期间那条记录一直在）。中途被打断留下的
    改名目录由下次 `--all` 清掉（`_purging_leftovers`）。

    **按目录 fd 删，不按路径删**：安全检查到这里之间隔着 lsof（窗口可达 15 s），这期间数据目录
    被换成符号链接时，逐条路径删会跟随链接、清空链接目标。`O_NOFOLLOW` 打开拿到 fd 之后，改名
    再核对改名出去的正是这个 fd 指的目录（不是就改回去、一个字节都不删），列条目与删除都相对
    这个 fd（`dir_fd=`）；打开就遇到链接（ELOOP）时记进 `failed`，一个字节都不删。
    部分失败不中止（同 `rmtree` 的 onexc 语义），逐条记进 `failed`。
    """
    try:
        fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        failed.append((home, str(exc)))
        return home
    try:
        root = _rename_aside(home, fd, failed)
        if root is None:
            return home
        _clear_dir_fd(fd, root, failed)
    finally:
        os.close(fd)
    try:
        root.rmdir()      # rmdir 不跟随末级链接（是链接时 ENOTDIR），照实进 failed
    except OSError as exc:
        failed.append((root, str(exc)))
    return root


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


def _clear_dir_fd(fd: int, root: pathlib.Path,
                  failed: list[tuple[pathlib.Path, str]]) -> None:
    """删掉 fd 所指目录里的全部条目（相对 fd，不跟随链接）；任务注册表最后删。"""
    def onexc(_fn: object, p: str | os.PathLike, exc: BaseException) -> None:
        q = pathlib.Path(p)
        failed.append((q if q.is_absolute() else root / q, str(exc)))

    last = [p.name for p in (tasks.TASKS_FILE, tasks.lock_file())
            if p.parent == private.HOME_DIR]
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


def _remove_tree_by_fd(root: pathlib.Path, failed: list[tuple[pathlib.Path, str]]) -> None:
    """不改名的整树删除（清上次遗留的改名目录用）：O_NOFOLLOW 打开、按 fd 清空、再 rmdir。"""
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        failed.append((root, str(exc)))
        return
    try:
        _clear_dir_fd(fd, root, failed)
    finally:
        os.close(fd)
    try:
        root.rmdir()
    except OSError as exc:
        failed.append((root, str(exc)))


@dataclass(frozen=True)
class ResidueReport:
    not_removed: tuple[pathlib.Path, ...]   # 计划内、但仍存在的 → 真残留
    kept: tuple[pathlib.Path, ...]          # HOME_DIR 里计划外的 → 按范围保留 / 散落
    held: dict[str, list[int]]              # 仍持有 index 的进程
    tmp_leaks: tuple[str, ...]              # $TMPDIR 下的 awcap_*
    tm_excluded: str
    snapshots: str
    rows_left: tuple[str, ...] = ()         # 表产物（`--parts`）核查后仍有的行「<库> 的 <表>：N 行」与 ANN 文件


def _tmutil(args: list[str]) -> str:
    """外部命令探测：带 timeout、异常降级为「无法判定」，绝不因探测失败而中断核查。"""
    try:
        r = _run(["tmutil", *args], capture_output=True, text=True, timeout=10)
    except Exception:
        return "无法判定（tmutil 不可用或超时）"
    if r.returncode != 0:
        # 非零退出此前被印成「无输出」——用户读到的意思是「就是没输出」而不是「判不出来」，
        # 而这两件事对一门专门用来抓假象的核查字段含义正相反。
        # 实测：正常用法恒 rc=0（[Included]/[Excluded] 都走 stdout，排没排除都是 0；
        # 用法错是 64），所以这个分支不会误伤正常输出。
        detail = (r.stderr or "").strip().splitlines()
        return f"无法判定（tmutil 退出码 {r.returncode}：{detail[0] if detail else '无 stderr'}）"
    return (r.stdout or "").strip() or "无输出"


def _ann_left(db: pathlib.Path, accounts: Iterable[str] | None = None) -> list[str]:
    """`--parts` 的 ANN 核查：本次受影响的账号里，与当前向量状态对不上的 ANN 文件（同
    `verify_chat`，`vector.ann_residue`）。受影响账号（删到分段，或仅主向量含引用 / 转发文本）
    token 已换，它的 ANN 文件没删掉就在这里现形。`accounts=None` 时退回核对 `vector_state` 里
    所有账号（兼容直接调 `verify` 的调用方）；给了列表就只看这些账号，不把别的账号早先留下的
    旧残留算进来。
    **只读打开**（同 `_table_rows`）；库不在（同时给了 `--index`）就无从对照，不报。"""
    if not name_there(db):
        return []
    try:
        con = sqlite3.connect(private.sqlite_ro_uri(db), uri=True)
        try:
            if accounts is None:
                if not store.has_table(con, "vector_state"):
                    return []
                accts = [r[0] for r in con.execute(
                    "SELECT account FROM vector_state ORDER BY account")]
            else:
                accts = sorted(set(accounts))
            return [f"{acct}: 近似索引 {p}" for acct in accts for p in vector.ann_residue(con, acct)]
        finally:
            con.close()
    except (sqlite3.Error, OSError) as exc:
        raise errors.PurgeRefused(
            f"核查失败，本次结果不可信：近似索引核对不了（{exc}）",
            hint="确认 index.db 与 vector_ann/ 可读后重跑核查") from exc


def verify(plan: PurgePlan, *, parts_accounts: Iterable[str] | None = None) -> ResidueReport:
    """删后核查。**必须接收 plan**：判据是「计划内的是否都没了、计划外的是什么」，
    不是「HOME_DIR 是否为空」——后者会把按范围故意保留的产物误报为残留。"""
    # 计划内 = 具名产物 ∪（--all 时的）loose 顶层条目。**两者都在删除范围内，故都要查存活**：
    # 只查 items 而把 loose 仅用于从 kept 里排除的话，一个在部分失败中活下来的 loose 条目
    # （models/、tasks.json、散落明文）**两个桶都不进**，报告会说「计划内路径已清空」——
    # 正是本字段存在的意义所在的那种假象（spec §5.2 第 1 项）。
    # 表产物不按路径核查：库文件本来就该留着（它是 `--index` 的产物），残留看的是行（rows_left）
    planned = ([i.artifact.path for i in plan.items if i.artifact.kind != "table"]
               + [e.path for e in plan.loose])
    if plan.all_:
        # 改名后没删完的树（本次的或更早的）：都算计划内仍未删除
        planned += [p for p in _purging_leftovers(private.HOME_DIR) if p not in planned]
    # 判据收敛到 `name_there`（模块里只留一个存活判据）：它不跟随符号链接（断链也算残留
    # ——`exists()` 会把「链接还在」判成「已删除」，在这门专门用来抓假象的字段里制造假象），
    # 也不把 `OSError` 吞成 False（`os.path.lexists` 会：父目录不可搜索时它会对残留报
    # 「不在」，同样是假象，M-4）。它抛出的 `OSError` 就地翻成 `PurgeRefused`——「核查不了」
    # 与「核查通过」必须分开，core 层也不许裸穿（同 `verify_chat`）。
    try:
        not_removed = tuple(p for p in planned if name_there(p))
    except OSError as exc:
        raise errors.PurgeRefused(
            f"核查失败，本次结果不可信：{exc}",
            hint="请先修正权限（父目录需要读 + 进入权限），再重试") from exc

    planned_set = set(planned)
    try:
        top = sorted(private.HOME_DIR.iterdir())
    except OSError:
        top = []
    kept = tuple(p for p in top if p not in planned_set)

    rows_left = []
    for i in plan.items:
        if i.artifact.kind != "table":
            continue
        try:
            n = _table_rows(i.artifact)
        except (sqlite3.Error, OSError) as exc:
            raise errors.PurgeRefused(
                f"核查失败，本次结果不可信：{i.artifact.path} 读不出来（{exc}）",
                hint="确认 index.db 可读、且没有别的进程正长时间持有写锁后重跑核查") from exc
        if n:
            rows_left.append(f"{i.artifact.path} 的 {i.artifact.table} 表：{n} 行")
    parts_db = next((i.artifact.path for i in plan.items
                     if i.artifact.kind == "table" and i.artifact.scope == "parts"), None)
    if parts_db is not None:
        rows_left += _ann_left(parts_db, parts_accounts)

    held = {i.artifact.path.name: pids
            for i in plan.items
            if i.artifact.kind != "table" and i.exists and (pids := _holders(i.artifact.path))}

    # 目录用 tempfile 的口径（mkstemp 落在那儿；**不要**在这里复刻回落链——EA-101）
    tmp_leaks = tuple(sorted(glob.glob(os.path.join(
        tempfile.gettempdir(), bootstrap.TMP_PREFIX + "*"))))

    return ResidueReport(
        not_removed=not_removed, kept=kept, held=held, tmp_leaks=tmp_leaks,
        tm_excluded=_tmutil(["isexcluded", str(private.HOME_DIR)]),
        snapshots=_tmutil(["listlocalsnapshots", "/"]),
        rows_left=tuple(rows_left),
    )


# ---------- 会话级销毁（`purge --chat`）：计划 → 执行 → 核查 ----------

def _require_current_schema(con: sqlite3.Connection) -> None:
    """只读路径（plan / verify）不迁移旧 schema：提前拒绝并给出可执行的重建命令。

    旧库缺表时查询会在半路抛泛化的 `sqlite3.OperationalError`，外层只能翻成「读不出来」；
    用户看不出该跑什么。版本检查把「索引 schema 较旧」与库损坏/权限问题分开，且不写库、
    不迁移（保持 plan_chat / verify_chat 的只读承诺）。
    """
    version = migrations.version_if_table_exists(con, scope=migrations.SCOPE_MAIN)
    if version < store.SCHEMA_VERSION:
        raise errors.PurgeRefused(
            f"索引库 schema 较旧（v{version}，本程序需要 v{store.SCHEMA_VERSION}）："
            "销毁计划 / 核查走只读路径，不自动迁移旧库",
            hint="先运行 `agent-wechat export --full`（或 `agent-wechat sync`）"
                 "升级索引 schema，再重试本命令")


def _root_cause(exc: BaseException) -> BaseException:
    """EA-074：`store.connect()` 已把建立段的 sqlite 错误翻成 `IndexUnavailable`——
    这里把**最深那层病因**取回来，让外层 `raise ... from` 的 `__cause__` 仍指向原始
    `sqlite3.Error` / `OSError`（调用方与测试都按那条契约看病因）。
    """
    cur, seen = exc, 0
    while isinstance(cur, errors.IndexUnavailable) and cur.__cause__ is not None and seen < 4:
        cur = cur.__cause__
        seen += 1
    return cur


@contextlib.contextmanager
def _open_index() -> Iterator[sqlite3.Connection]:
    """purge 的库连接：`store.open()` 的连接 + **尽力加载 sqlite-vec**。

    **为什么必须在这里收口**：`store.connect()` 从不加载扩展（加载是 `vector.connect()` 的
    职责，见 vector.py 的模块 docstring），而装了向量索引的机器上（本机即是）
    `chat_row_counts` / `delete_chat` **第一句**就碰 `vec_messages`——store 侧已把
    `no such module: vec0` 翻成 PurgeRefused（`store._vec_exec` 的契约），于是 plan /
    execute / verify 三处会全部死在第一句。把「purge 的连接必须能碰向量表」这条知识收在
    本函数一处，而不是散在三处 `with` 块里靠后来人记得。轻装安装上没有向量表，
    `vector.load` 返回 False 也无妨——`store.has_table` 自会跳过那几处。
    """
    with store.open() as con:
        vector.load(con)
        yield con


@dataclass(frozen=True)
class ChatEntry:
    """一个账号下、某个会话的待删账（导出物是**逐条**的）。

    导出物目录是**账号级**的（`media/<账号目录>/<md5>/`，ADR-0004）：跨账号 purge 的多条
    entry 各指向自己账号的目录，互不共享。旧布局的 `media/<md5>/`（归属不明）不属于任何一条
    entry，见 `ChatPlan.legacy_dirs`。
    """
    account: str
    chat_id: str
    chat_md5: str
    counts: dict[str, int]      # `store.chat_row_counts`：键见 `chat_copies.LABELS`
    tombstone: int              # 将写入的排除条数（= counts["messages"]）
    export_dir: pathlib.Path
    export_exists: bool
    export_size: int


@dataclass(frozen=True)
class ChatPlan:
    entries: tuple[ChatEntry, ...]
    # 各账号的 `chat index` 总目录页（`media/<账号目录>/index.html`）——**列着本会话时**才进删除面
    # （见 `index_page_listing`）。`cross_account` 时再加旧布局的总目录页（若列着本会话）。
    index_pages: tuple[pathlib.Path, ...] = ()
    # 旧布局（`media/<md5>/`，归属不明）里本会话的目录，与列着本会话的旧总目录页。
    # **只有 `cross_account`（= `--all-accounts`）才进删除面**；否则只在计划与核查里单列、绝不动。
    legacy_dirs: tuple[pathlib.Path, ...] = ()
    legacy_index_page: pathlib.Path | None = None
    cross_account: bool = False     # `--all-accounts` 的跨账号授权：旧布局目录与未列出账号的目录才进删除面
    # 索引 / 排除清单 / 磁盘上也有本会话、但**不在本次范围内**的账号（只提示，不动）。
    other_accounts: tuple[str, ...] = ()
    # `media/<账号目录>/<md5>/` 里账号**已不在微信目录、索引与排除清单里也没有它**的那些（账号名无从反推，
    # 只知道目录）。与旧布局同一授权：只有 `cross_account`（= `--all-accounts`）才进删除面与核查。
    other_namespace_dirs: tuple[pathlib.Path, ...] = ()


@dataclass(frozen=True)
class ChatReport:
    account: str
    deleted: dict[str, int]
    tombstone: int
    export_removed: bool


@dataclass(frozen=True)
class ChatResidue:
    leftover: tuple[str, ...]        # 核查后仍在的表/路径
    tombstone_written: int
    tombstone_expected: int
    export_dirs: tuple[pathlib.Path, ...]   # 核查时**仍在**的导出目录（去重）；核查文案（`cli._render_chat_residue`）要印它们
    # 不在本次范围内、核查时仍在的旧布局目录（归属不明，故意没删）：只提示，不算残留
    legacy_untouched: tuple[pathlib.Path, ...] = ()

    @property
    def export_still_there(self) -> bool:
        """是否还有导出目录留着。**派生自 `export_dirs`**，不另存一个 bool：
        两个字段能各说各话，而这里说的正是「核查有没有看见残留」。"""
        return bool(self.export_dirs)

    @property
    def tombstone_ok(self) -> bool:
        return self.tombstone_written >= self.tombstone_expected



def name_there(p: pathlib.Path) -> bool:
    """**这个路径名还在吗**——不跟随符号链接（悬空链接也算在），判不出来就抛。

    与 `exists()` 的分工：`exists()` 问「有没有内容」，悬空链接答「没有」，于是「说删了、
    链接还在、核查说干净」这种假象就成立了；这里问的是「这个名字还在不在」。
    与 `os.path.lexists()` 的分工：那个把 OSError 吞成 False——父目录不可搜索（EACCES）
    时它会对残留报「不在」，同样是假象。走 `Path.lstat()`（EACCES 会抛，由调用方的
    try 翻成 PurgeRefused），只有真的没有这个名字才返回 False。

    **公开**（此前叫 `_name_there`）：入口层已经在消费它了——`purge --chat` 在索引库不在
    的那条路上要判导出物在不在，而它必须与核查、与删除用的是**同一个**存活判据（CLI 另写
    一套 `exists()` 就会把悬空链接读成「已删除」）。私有名是谎，改成公开。
    """
    try:
        p.lstat()
    except FileNotFoundError:
        return False
    return True


def chat_export_dir(account: str, chat_id: str) -> pathlib.Path:
    """该账号下该会话的导出物目录：`media.export_root() / <账号目录> / md5(chat_id)`。

    **公开**：入口层也要走它。`purge --chat` 有一条**索引库不在**的路（`purge --index`
    之后），那条路上不能调 `plan_chat`——它开 `store.open()`，会把刚删掉的索引连 schema
    当场建回来；于是 CLI 此前自己拼了一遍同样的路径，`ChatEntry.export_dir` 成了同一件事
    的第二个说法。导出根的拥有者仍是 `media.export_root()`、账号目录与会话目录的拼法归
    `artifacts`、会话 md5 的拥有者仍是 `messages.chat_md5`，本函数只是把这些**既有的**单一
    来源合成一处。
    """
    return layout.chat_dir(media.export_root(), account, messages.chat_md5(chat_id))


def legacy_export_dirs(chat_ids: Iterable[str]) -> tuple[pathlib.Path, ...]:
    """旧布局（`media/<md5>/`，不分账号、归属不明）里这些会话的目录。只列名字还在的（含符号链接）。"""
    return tuple(layout.legacy_chat_dirs(
        media.export_root(), (messages.chat_md5(c) for c in chat_ids)))


def _page_listing(page: pathlib.Path, chat_ids: Iterable[str]) -> pathlib.Path | None:
    """`page` 这一页若列着这些会话，返回它（读不出来 fail-closed，理由见 `index_page_listing`）。"""
    if not page.is_file():
        return None
    try:
        text = page.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise errors.PurgeRefused(
            f"总目录页读不出来，未生成销毁计划：{page}（{exc}）",
            hint="确认该文件可读（它由 `chat index` 生成，删掉后重跑即重建）") from exc
    return page if any(messages.chat_md5(c) in text for c in chat_ids) else None


def index_page_listing(account: str, chat_ids: Iterable[str]) -> pathlib.Path | None:
    """默认导出根下**该账号**的总目录页（`chat index` 写的 `media/<账号目录>/index.html`）若列着这些会话，返回它。

    **公开**（此前叫 `_index_page_listing`、收 md5 集合）：`purge --chat` 在索引库不在的那条路
    上也要把这一页算进残留，而那条路不能调 `plan_chat`（理由见 `chat_export_dir`）——与
    `name_there` / `chat_export_dir` 同一个理由：入口层与计划用**同一个**判据。会话 md5 在这里
    就地派生（同 `chat_export_dir`），调用方不必自己拼。

    那一页按 `chat_md5` 列出每个已导出会话（会话 id、条数、指向 `<md5>/chat/` 的链接）：
    `media/<账号目录>/<md5>/` 删掉之后，这一行还留着会话 id 与条数。整页由 `chat index` 从磁盘现状
    重新生成，所以删掉它没有损失——重跑一次即重建（不含已删会话）。自定义 `--out` 根本
    模块无从得知，不在范围内（SECURITY.md 写明）。

    **符号链接也进计划**（`execute_chat` 不删它）：删链接只是删名字、内容还在别处，正是本
    模块到处在防的 false-clean。让它进删除面，核查才会把它报成残留，而不是静默放过。
    读不出来（EACCES 等）**同样不静默**：判不出「列没列着该会话」，按 fail-closed 拒绝，
    并用一条点明对象的文案（别落进 `plan_chat` 兜底那句「读取索引失败」）。
    """
    return _page_listing(layout.index_page(media.export_root(), account), chat_ids)


def legacy_index_page_listing(chat_ids: Iterable[str]) -> pathlib.Path | None:
    """旧布局的总目录页（`media/index.html`，可能列着多个账号的会话）若列着这些会话，返回它。"""
    return _page_listing(layout.legacy_index_page(media.export_root()), chat_ids)


def _export_roots(plan: ChatPlan) -> tuple[pathlib.Path, ...]:
    """本次计划**会删**的导出目录：各账号目录；`cross_account` 时再加旧布局目录。去重保序。"""
    dirs = [e.export_dir for e in plan.entries]
    if plan.cross_account:
        dirs += plan.legacy_dirs + plan.other_namespace_dirs
    return tuple(dict.fromkeys(dirs))


def _live_index_pages(plan: ChatPlan) -> tuple[pathlib.Path, ...]:
    """**当下**列着本会话的总目录页（各账号页；`cross_account` 时含旧页）。计划到执行之间别的进程
    可能刚 `chat index` 建出它，所以执行与核查都重算而不用计划里的旧值。"""
    pages = []
    for account in dict.fromkeys(e.account for e in plan.entries):
        page = index_page_listing(account, (e.chat_id for e in plan.entries if e.account == account))
        if page is not None:
            pages.append(page)
    if plan.cross_account:
        page = legacy_index_page_listing(e.chat_id for e in plan.entries)
        if page is not None:
            pages.append(page)
        for d in plan.other_namespace_dirs:
            page = _page_listing(layout.index_page_in(d.parent), (e.chat_id for e in plan.entries))
            if page is not None:
                pages.append(page)
    return tuple(dict.fromkeys(pages))


def _check_export_root_is_sane() -> None:
    """`purge --chat` 的导出物根（`media/`）不得经符号链接解析进微信容器：rmtree 会跟随父级
    链接删掉容器里的同名目录。判不出来（None）同样拒绝（fail-closed）。"""
    root = media.export_root()
    verdict = private.container_verdict(root)
    if verdict is True:
        raise errors.PurgeRefused(
            f"拒绝销毁落在微信容器（或其上级目录）的导出目录：{root}",
            hint="检查数据目录下的 media 是否为指向微信容器的符号链接；微信容器是只读的")
    if verdict is None:
        raise errors.PurgeRefused(
            f"无法确认导出目录是否落在微信容器内，拒绝销毁：{root}",
            hint="请先修正父目录权限后重试")


def _check_export_dir_is_sane(d: pathlib.Path) -> None:
    """要删的**会话目录**本身的闸门：解析后不得落进微信容器（True 与判不出来 None 都拒绝），
    且它的父级——账号目录这一层——不得是符号链接。

    `_check_export_root_is_sane` 只判 `media/` 根；ADR-0004 在根与会话目录之间加了账号目录这一层，
    它若被换成指向容器的链接，`rmtree(media/<账号目录>/<md5>)` 会顺着它删进微信的同名目录，而
    `_escaping_links` 只看会话目录自身及其内部、不查父级。非容器的链接也一并拒绝：删进去的东西
    无法证明在本工具的范围内。旧布局目录的父级就是 `media/` 根，根的链接由上面那道闸判。
    只补不放：根闸门与 `_escaping_links` 照旧。"""
    verdict = private.container_verdict(d)
    if verdict is True:
        raise errors.PurgeRefused(
            f"拒绝销毁落在微信容器（或其上级目录）的导出目录：{d}",
            hint="检查数据目录下 media/ 内的账号目录是否为指向微信容器的符号链接；微信容器是只读的")
    if verdict is None:
        raise errors.PurgeRefused(
            f"无法确认导出目录是否落在微信容器内，拒绝销毁：{d}",
            hint="请先修正父目录权限后重试")
    if d.parent != media.export_root() and d.parent.is_symlink():
        raise errors.PurgeRefused(
            f"拒绝销毁账号目录是符号链接的导出目录：{d.parent} → {_link_target(d.parent)}",
            hint="`media/` 里的账号目录应是真目录；链接会让删除落到本工具范围之外，请手工处理该链接后重试")


def unlisted_namespace_dirs(chat_ids: Iterable[str],
                            known: Iterable[pathlib.Path]) -> tuple[pathlib.Path, ...]:
    """`media/acct-*/<md5>/` 里这些会话的目录中、**不在 `known`** 的那些（名字还在的，含符号链接）。
    账号已不在微信目录、索引与排除清单里也没有它时，只有磁盘上的这些目录还指名该会话；
    `--all-accounts` 要把它们并进删除面与核查。导出根不存在 → 空；读不了目录 → 抛 OSError。"""
    root = media.export_root()
    try:
        names = sorted(os.listdir(root))
    except FileNotFoundError:
        return ()
    skip = set(known)
    md5s = list(dict.fromkeys(messages.chat_md5(c) for c in chat_ids))
    out = []
    for name in names:
        if not layout.is_namespace_dir(name):
            continue
        for md5 in md5s:
            d = root / name / private.safe_part(md5)
            if d not in skip and name_there(d):
                out.append(d)
    return tuple(out)


def plan_chat(resolved: list[dict], *, cross_account: bool = False) -> ChatPlan:
    """**纯只读**：只算将删什么，不建库、不迁移、不改权限、不改任何已有文件——库连接在
    `store.readonly_scope()` 里打开（缺 `exclusions.db` 时用内存空表，旧 schema 不升级）。
    WAL 库以只读方式 ATTACH 时 SQLite 可能留下空的 `-wal` / `-shm` 辅助文件（不是数据
    改动）。`resolved` 是
    `[{"account":…, "chat_id":…}, …]`（`usecases.purge_chat_targets` 的返回契约：**不带**
    `chat_md5`，EA-092——本模块就地派生，见下文 F7）。

    **多条 entry 是常态，不是异常**：CLI 的 `--chat` 收的是一个**会话名**，而
    `usecases.purge_chat_targets` 把它解析成「每个索引里有它的账号各一条」——跨账号 purge
    天生就是多条。所以导出物**逐条挂在 entry 上**（dir / exists / size 各自算），
    execute 与 verify 各自处理自己的那一份。
    （早先那版把三个字段放在 `ChatPlan` 上、只取 `resolved[0]` 的值：第 2..n 条既不删也不核，
    核查还会对着残留报 ✅。）

    `chat_md5` **就地派生**（`messages.chat_md5(item["chat_id"])`），不用 `item["chat_md5"]`：
    与 `verify_chat` / `store.chat_row_counts` / `store.delete_chat` 同一口径。调用方哪天若
    用 `md5_of` 解析退化会话名（`md5:<hex>`），传进来的值会指向一个**不存在**的目录——
    真目录永远删不掉，而核查看不见（与 F7 同一模式）。

    `home` 参数**没有过调用方**（全仓 grep 为零），已删：导出根的拥有者是
    `media.export_root()`，本模块开篇那条「不得自己拼字面量」禁的正是这种第二份来源。

    **账号范围（01-C）由 `resolved` 定，不由本函数扩大**：计划只含传进来的那些账号；
    `resolved[0]["other_accounts"]`（`purge_chat_targets` 附带的「有该会话但不在本次范围内」的
    账号）原样带进 `ChatPlan.other_accounts` 供入口提示。旧布局（`media/<md5>/`，归属不明）
    只有 `cross_account`（= `--all-accounts` 的跨账号授权）才进删除面，否则只列出、绝不动。
    """
    _check_home_is_sane(private.HOME_DIR)
    _check_export_root_is_sane()
    try:
        entries = []
        for item in resolved:
            with store.readonly_scope(), _open_index() as con:
                _require_current_schema(con)
                counts = store.chat_row_counts(con, item["account"], item["chat_id"])
            md5 = messages.chat_md5(item["chat_id"])
            d = chat_export_dir(item["account"], item["chat_id"])   # 与 CLI 那条路同一个出处（见本函数）
            _check_export_dir_is_sane(d)
            exists = d.exists()
            entries.append(ChatEntry(
                item["account"], item["chat_id"], md5, counts, counts["messages"],
                d, exists, _tree_size(d) if exists and not d.is_symlink() else 0))
        chat_ids = [e.chat_id for e in entries]
        other_ns = (unlisted_namespace_dirs(chat_ids, (e.export_dir for e in entries))
                    if cross_account else ())
        base = ChatPlan(
            entries=tuple(entries), legacy_dirs=legacy_export_dirs(chat_ids),
            legacy_index_page=legacy_index_page_listing(chat_ids), cross_account=cross_account,
            other_accounts=tuple(resolved[0].get("other_accounts", ())) if resolved else (),
            other_namespace_dirs=other_ns)
        for d in _export_roots(base):
            _check_export_dir_is_sane(d)
        pages = _live_index_pages(base)
    except (sqlite3.Error, OSError, errors.IndexUnavailable, errors.SchemaMigrationError) as exc:
        # 索引打不开/读不了（损坏、权限、被别的进程占着）时，裸 `sqlite3.DatabaseError` /
        # `sqlite3.OperationalError` 会一路逃到 CLI 的 `except AgentWeChatError` 之外——
        # 用户看到的是一整个 traceback 而不是一行拒绝。core 层只抛项目异常（errors.py 开篇
        # 契约），所以在模块边界翻，并点名**哪一步**失败。
        # EA-074 之后 `store.connect()` 会把建立段的 sqlite 错误先翻成 `IndexUnavailable`
        # ——那也是「读不了」，在同一处一并翻（`__cause__` 保持最深那层病因）。
        # `exists()` / `_tree_size()` 也在 try 里：`media/` 父目录不可搜索时 pathlib 抛 EACCES
        # （EACCES 不在它忽略的 errno 里），同样不许裸穿。
        raise errors.PurgeRefused(
            f"读取索引失败，未生成销毁计划：{exc}",
            hint="确认 index.db 可读、且没有别的进程正在写它（导出任务 / MCP server）；"
                 "库损坏（file is not a database 等）时：" + errors.INDEX_REPAIR_HINT
        ) from _root_cause(exc)
    return replace(base, index_pages=pages)


def _write_tombstone(con: sqlite3.Connection, account: str, chat_id: str) -> int:
    """把该会话当前**全部**消息写进排除清单，返回本次新写入的条数。

    **必须从同一个谓词派生**（`INSERT … SELECT`），不许「先在内存里读一个 msg_key 集合、
    再照着写」：后者在「读集合」与「写墓碑」之间留一个窗口，那期间写进来的新消息不在墓碑里、
    却会被随后的谓词 DELETE 一并删掉——**删了但没挡**，下次 `--full` 复活（spec §5.1）。

    **它被调用两次**（两段式，见 `execute_chat`）：① 独立事务里落一次（耐久），
    ② 删除事务里再落一次（盖住两次之间的窗口行）。`INSERT OR IGNORE` 让第二次是幂等的
    ——所以两次 `rowcount` 之和恰是**本次新增**的条数，重复的既不计入也不会真的写第二遍。

    单独成函数是为了**可注入**：`tests/test_purge.py` 的「墓碑没写成 → 核查必须报
    不可逆性未建立」那条测试要把它换成不写库的桩。

    EA-075：SQL 已归位到 `exclusions.add_from_messages`（生产写入端属于拥有排除清单的模块），
    本函数只是它在 purge 事务里的调用点。`add_from_side_tables` 挡的是 `delete_chat` 按前缀
    一并删掉的孤儿行（消息没进索引、回填命令写下的 `msg_parts` / `media_refs` / `msg_extras`）。
    """
    return (exclusions.add_from_messages(con, account, chat_id)
            + exclusions.add_from_side_tables(con, account, chat_id))


def _escaping_links(plan: ChatPlan, _home: pathlib.Path | None = None) -> list[pathlib.Path]:
    """导出物里**删完之后还会留下东西**的链接（判不出来也算）——按目录去重。

    判据的根是**本次要删的各 `export_dir`**（不是 `HOME_DIR`）：目标逃出这批实际删除目录
    （含指向 `HOME_DIR` 下其他保留目录，或根本身是非悬空符号链接）一律拒绝。
    保留可选参数 `_home` 兼容既有单测调用签名。
    """
    out: list[pathlib.Path] = []
    # 本次要删的各目录（账号目录；`cross_account` 时含旧布局目录）：同一棵树只扫一遍。
    roots = _export_roots(plan)
    for d in roots:
        if d.is_symlink():
            # 根是链接时不再往下走：`os.walk` 会**跟随**它，列出来的全是目标的内部条目。
            if _escapes_roots(d, roots):
                out.append(d)
            continue
        out += [p for p in _tree_entries(d) if p.is_symlink() and _escapes_roots(p, roots)]
    return out


def _hardlinked_entries(plan: ChatPlan) -> list[pathlib.Path]:
    """导出树里**还有第二个名字**的条目（硬链接）——`execute_chat` 的闸门之一（EA-030）。

    `rmtree` 删的是目录项：同 inode 的另一个名字不受影响，而报告（`export_removed=True`）
    与核查（`export_still_there=False`）都会说「清干净了」。判据、取舍与产物轴同源
    （`_has_another_name`：只判文件，目录的 `st_nlink` 天生 > 1）。

    **导出树那一侧不设「树内目标」那样的例外**：硬链接没有「目标」——两个名字是平的，
    谁也说不准另一个是不是也在删除面里（`--chat` 的删除面只有 `media/<md5>/`，而另一个
    名字按定义在树外才构成问题；在树内的情形见 `--all` 那条的取舍说明）。
    """
    out: list[pathlib.Path] = []
    for d in _export_roots(plan):
        if d.is_symlink():
            continue              # 根是链接时 `os.walk` 会跟随它，列出来的是目标的内部条目
        out += [p for p in _tree_entries(d) if _has_another_name(p)]
    return out


def _link_target(link: pathlib.Path) -> str:
    """链接指向哪里——**只用于错误消息**。读不出来就照实说，不猜。"""
    try:
        return os.readlink(link)
    except OSError as exc:
        return f"（读不出指向：{exc}）"


def _remove_export_dir(d: pathlib.Path) -> bool:
    """删一个导出目录，返回「这个名字现在不在了」。**幂等**：目录不在了也算成功（沿用既有约定
    「计划生成后已被删掉」= 成功）。部分失败不抛：返回 False，由调用方逐条报告、退 1。"""
    try:
        shutil.rmtree(d)
        return True
    except FileNotFoundError:
        # 「不在了」有两种：真的删掉了（幂等成功），以及 `d` 是**悬空符号链接**
        # ——`rmtree` 会**跟随**它、报 FileNotFoundError，而链接本身原封不动。后者必须报
        # False：它是残留，报成功就是「说删了、东西还在」，随后核查还会跟着说干净。
        #
        # 这次 re-check **自己抛的 OSError 不会被下面那个兄弟处理器接住**：Python 里
        # 处理器内抛出的异常不走同一 try 的同级 handler。所以就地兜住、按同一口径记 False
        # ——否则父目录在这两步之间变得不可搜索（EACCES）或不再是目录（NotADirectoryError）
        # 时，同一个错误从 `rmtree` 来是 `removed = False`、从 `lstat` 来却是裸 OSError
        # 穿透出去（违反「core 层只抛项目异常」）。
        try:
            return not name_there(d)
        except OSError:
            return False
    except OSError:
        return False


def execute_chat(plan: ChatPlan) -> tuple[ChatReport, ...]:
    """占一条 `purge_chat` 在飞任务记录后执行（见 `_execute_chat_locked`）。

    记录的意义是与 `chat index` 互斥：它先登记 `chat_index` 再检查 `running()`，这里先登记
    `purge_chat` 再检查 `running()`——两边都看得到对方，不可能一个在删 `media/<账号目录>/<md5>/` 与
    总目录页、另一个在枚举后把旧会话写回索引页。

    HOME 那道闸必须在**登记之前**：登记会先 `ensure_home_dirs()`，HOME 指到容器目录时那里
    抛的是 `PrivateArtifactRefused`——而本命令对坏 HOME 的口径是 `PurgeRefused`（「未做任何
    删除」），文案与修法都不同。"""
    _check_home_is_sane(private.HOME_DIR)
    _check_export_root_is_sane()
    with tasks.claim("purge_chat") as own:
        return _execute_chat_locked(plan, own)


def _refuse_if_running(own_task: str) -> None:
    """按会话销毁的在飞任务闸门（排除本次 claim 自身）：有长任务在跑就拒绝。"""
    running = [t for t in tasks.running(strict=True) if t.get("id") != own_task]
    if running:
        kinds = sorted({t.get("kind") or "?" for t in running})
        raise errors.PurgeRefused(
            f"有长任务正在运行（{', '.join(kinds)}），拒绝按会话销毁："
            f"它可能在本次删除之后把派生行写回来",
            hint="等任务结束后重试（进度可用 MCP 的 `get_task_status` 查）")


def forget_chat_traces_gated(chat_ids: Iterable[str],
                             accounts: Iterable[str] | None = None) -> None:
    """索引库不在时的 `purge --chat --yes`：与 `execute_chat` 同一道 claim + 在飞任务闸门，
    再清 `forget_chat_traces` 那两处痕迹。数据目录不在就没有痕迹可清，也不建它。"""
    ids = list(chat_ids)
    if not private.HOME_DIR.is_dir():
        return
    _check_home_is_sane(private.HOME_DIR)
    with tasks.claim("purge_chat") as own:
        _refuse_if_running(own)
        forget_chat_traces(ids, accounts)


def _ann_residue_left(account: str) -> bool:
    """该账号现在有没有 `verify_chat` 会报的 ANN 残留（同一个 `vector.ann_residue`）。读不出来按「没有」
    算——不因此无谓地作废账号的 ANN；真有残留时核查那一侧照样读不出来并报出。"""
    try:
        with store.readonly_scope(), _open_index() as con:
            return bool(vector.ann_residue(con, account))
    except (sqlite3.Error, OSError, errors.AgentWeChatError):
        return False


def _execute_chat_locked(plan: ChatPlan, own_task: str) -> tuple[ChatReport, ...]:
    """执行：**墓碑先落，然后才删**，两段式（spec §5.4）。

    顺序不能反：先删后挡的话崩在中间就是「删了但没挡」——那批东西会复活；
    先挡后删最坏只是「挡住了但没删掉」，核查看得见、重跑能收口（spec §5.1）。

    **保证的边界（诚实口径）**：本命令保证的是「索引里没有存活行 + 它们的 msg_key 进了排除
    清单」。**不是**「字节层面不存在」：`secure_delete` 只清 SQLite 自己释放的页，而 vec0 的
    `preview` 列装的是**被删行前一条消息的显示正文**（`vector._INSERT_VEC` 写入的 `preview` 列，真内容）——chunk 没整块
    清空时它仍留在**活跃页**里（评审实测 1200 行形态下，开了本 pragma 也还能在 `messages` 与
    `vec_messages_auxiliary` 的活跃页里搜到 1–3 次，dbstat 显示它们不在 freelist）。各张 FTS5 表
    开了 `secure-delete`（迁移 v8 起，每次连接还核一遍、缺就补），被删正文的 trigram 当场抹掉
    （SQLite < 3.42 除外，见 `store.SECURE_DELETE_FTS`）。要字节级
    清除只能重建：`purge --index` 后重跑 export。
    """
    # **在飞的长任务闸门**排在最前（紧随 claim 之后）：避免 `chat index` 正在写总目录页或
    # 导出/向量任务正在往 `media/<md5>/` 落文件时与本函数交叉。
    _refuse_if_running(own_task)
    # 在飞任务检查通过后再重算总目录页：plan 到 execute 之间别的进程可能刚 `chat index` 建出它。
    index_pages = _live_index_pages(plan)
    # 逃逸链接与硬链接闸门：**必须在任何删除/提交之前**。
    try:
        for d in _export_roots(plan):
            _check_export_dir_is_sane(d)
        links = _escaping_links(plan)
        hard = _hardlinked_entries(plan)
    except OSError as exc:
        raise errors.PurgeRefused(
            f"无法判定导出目录里的链接状态，拒绝删除：{exc}",
            hint="请先修正目录权限后重试") from exc
    if links:
        raise errors.PurgeRefused(
            f"导出目录里有 {len(links)} 处链接指向待删目录之外，拒绝删除："
            f"{links[0]} → {_link_target(links[0])}"
            + (f"（另有 {len(links) - 1} 处，同在该目录树内）" if len(links) > 1 else ""),
            hint="删链接不会删目标，会造成「已清干净」的假象；请手工处理这些链接后重试")
    if hard:
        raise errors.PurgeRefused(
            f"导出目录里有 {len(hard)} 处硬链接（同一个 inode 还有别的名字），拒绝删除："
            f"{hard[0]}"
            + (f"（另有 {len(hard) - 1} 处）" if len(hard) > 1 else ""),
            hint="删名字不会删字节，会造成「已清干净」的假象；请先处理那些链接"
                 "（`ls -li` 看 inode 相同的就是）再重试")
    out = []
    # fail-closed（spec §4.2）：读不出排除清单就没法建立不可逆性，这一次删除就只是「暂时看不见」。
    # 宁可什么都不做，也不做一个看起来成功的假删除。
    try:
        with _open_index() as con:
            exclusions.count(con)
    except (sqlite3.Error, OSError, errors.IndexUnavailable, errors.SchemaMigrationError) as exc:   # EA-074：connect 段已翻过一次
        # 这条闸门开的是**整条连接**（`store.connect()` 会 ATTACH 排除清单并跑 SCHEMA），
        # 所以异常有两个来源、修法完全不同，文案必须两个都点到。实测：**新库**形态下
        # `CREATE TABLE` 就要写锁，异常是从 connect 里抛的——跟排除清单一点关系都没有，
        # 只报「排除清单读不出来」会把用户支去查一个没问题的文件。
        raise errors.PurgeRefused(
            f"未做任何删除：排除清单或索引库不可用（{exc}）",
            hint="看括号里的真因：`database is locked` → 有别的进程正在写索引"
                 "（导出任务 / MCP server），等它结束后重试；"
                 f"否则检查 {exclusions.path()} 是否可读——它没了，被删内容下次导出就会回来"
        ) from _root_cause(exc)
    for e in plan.entries:
        try:
            with _open_index() as con:
                con.execute("PRAGMA secure_delete=ON")   # 必须在任何 DELETE 之前（spec §2.2b 实测）
                # ---- ① 墓碑先落，**独立提交一次** ----
                # 跨库事务在 WAL main 下**不保证崩溃中途的原子性**（spec §5.4 引 SQLite 官方原文：
                # 多库事务的原子性以「main 不是 WAL」为前提）。这一段事务只改 exclusions.db 一个
                # 文件，所以提交它没有跨库问题、崩溃也丢不了——而它要防的那一支是最坏的：
                # 删除落了、墓碑没落，被删内容的 msg_key 随行消失，墓碑再也补不回来。
                con.execute("BEGIN IMMEDIATE")
                written = _write_tombstone(con, e.account, e.chat_id)
                try:
                    con.commit()
                except (sqlite3.Error, OSError) as exc:
                    raise store.index_unavailable(exc) from exc
                # ---- ② 再派生一次 + 删除，同一事务 ----
                # 重派生是为了盖住「① 提交之后、② 删除之前别人写进来的行」：那些行会被下面的
                # 谓词 DELETE 删掉，必须同时被墓碑挡住。INSERT OR IGNORE，幂等。
                con.execute("BEGIN IMMEDIATE")
                store.require_fts_secure_delete(con)
                written += _write_tombstone(con, e.account, e.chat_id)
                # 删之前**逐条**确认全被挡住（同一把写锁内，判据与写墓碑同一个谓词）：
                # 墓碑写入出了任何岔子，这里拒绝并回滚（`store.open()` 的 except 分支），
                # 停在「没删」这一侧——不许删一批没挡住的行。
                unblocked = exclusions.count_unblocked(con, e.account, e.chat_id)
                if unblocked:
                    raise errors.PurgeRefused(
                        f"删除未执行：{e.account}/{e.chat_id} 有 {unblocked} 条消息没能写进"
                        f"排除清单（本次计划 {len(plan.entries)} 项，此前已完成 {len(out)} 项）",
                        hint=f"删掉它们下次导出就会复活；检查 {exclusions.path()} 是否可写后重试")
                deleted = store.delete_chat(con, account=e.account, chat_id=e.chat_id)
                try:
                    con.commit()
                except (sqlite3.Error, OSError) as exc:
                    raise store.index_unavailable(exc) from exc
                # 删除提交后再显式 checkpoint 一次（**best-effort**，失败不管）：被删的正文
                # 是在这条连接上删的，`-wal` 里可能还留着含它的旧帧，本来要等下一次 checkpoint
                # （或碰巧关连接时）才落盘/截断。另一个进程（MCP server）持着库时这一步会失败
                # ——那种情况只能等它自己 checkpoint，所以忽略失败，不因此让命令报错。
                with contextlib.suppress(sqlite3.Error):
                    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            # 该账号的 ANN 文件里有这个会话的向量（int8 量化）：删向量的同时删掉它（token 已在
            # `store.delete_chat` 里换过，下一次向量构建按删后的向量重建）。删不掉由核查报出。
            # 索引里该账号对本会话一行都没有（只为删导出物而设的目标）时不碰任何账号级向量产物：
            # 否则会无谓地让这个账号的整份 ANN 作废、下次重建。
            #
            # 判据与核查同源：计数非零，**或** `vector.ann_residue` 非空（该账号有与当前向量状态对不上的
            # ANN 文件）。只看计数的话，上一次删行已提交、ANN 没删掉（EACCES / 进程被杀）时重跑计数全 0，
            # 就再也不删，而核查无条件查残留——永久 ❌；反过来零计数目标撞上陈旧 ANN 又会被报成本次残留。
            if e.account and (any(e.counts.values()) or _ann_residue_left(e.account)):
                # `drop_ann` 的容器写闸会抛 `PrivateArtifactRefused`（AgentWeChatError，非
                # OSError）：删行已提交，这里漏接会跳过导出物删除与后续账号，核查也跑不到。
                # 吞掉并继续——核查的 ANN 残留一项会把它报出来。
                with contextlib.suppress(OSError, errors.AgentWeChatError):
                    vector.drop_ann(e.account)
        except (sqlite3.Error, OSError, errors.IndexUnavailable, errors.SchemaMigrationError) as exc:   # EA-074：connect 段已翻过一次
            # **这一层必须包住 `_open_index()` 本身**，不能只包 `BEGIN IMMEDIATE`——
            # `store.connect()` 每次都跑 `executescript(SCHEMA)`，而那是 DDL、要写锁。
            # 实测（本机 SQLite 3.50 / WAL，另一条连接持 `BEGIN IMMEDIATE` + 一次写）：
            #   · 表已齐全的库（跑过一次的机器、以及全部测试）→ connect 成功，
            #     异常从 phase ① 的 `BEGIN IMMEDIATE` 抛；
            #   · **新库**（SCHEMA 还没建过）→ `CREATE TABLE` 要写锁，异常就从 connect 里抛。
            # 两种形态都存在，所以包装范围不能跟着「哪一句抛」变：只包 BEGIN 的话，
            # 新库那条路上裸 `OperationalError` 会穿透出去，违反「core 层只抛项目异常」。
            # `OSError` 与 `sqlite3.Error` 并列接住：`store.connect()` 第一句就是
            # `private.ensure_home_dirs()`（mkdir），它的失败以 `OSError` 冒出来——另三处
            # （fail-closed 闸门 / `plan_chat` / `verify_chat`）本来就是这对二元组（M-1）。
            # 回滚不用手写：`store.open()` 的 except 分支已经做了。
            #
            # 消息只说**实际发生的事**：标题是**操作**（不是「拿不到写锁」——库损坏、磁盘满
            # 都会落到这一支，真因在 `{exc}` 里），并带上本轮进度——不然「此前已完成的」
            # 会被说成没发生。两个数字数的是**项**（`plan.entries` 的条数 = 账号 × 会话），
            # **不是会话数**：跨账号 purge 里同一个会话是两项（每个有它的账号各一条）。
            raise errors.PurgeRefused(
                f"删除未执行：{e.account}/{e.chat_id} 未被删除"
                f"（本次计划 {len(plan.entries)} 项，此前已完成 {len(out)} 项）：{exc}",
                hint="`database is locked` → 有别的进程正在写索引（导出任务 / MCP server），"
                     "等它结束后重试；库损坏（file is not a database 等）→ "
                     + errors.INDEX_REPAIR_HINT) from exc
        # 删**这条 entry 自己的**导出物目录（`media/<账号目录>/<md5>/`，账号级、不与别的账号共享）。
        # 判据取**当下**的文件系统，不用计划时刻的 `e.export_exists`：plan → --yes 之间
        # 目录可能被删掉、也可能被重新导出出来，后者同样该删（本命令要的正是它消失）。
        removed = _remove_export_dir(e.export_dir)
        # tombstone 报的是**本次真正新写进去的条数**（两阶段之和，见 _write_tombstone），
        # 既不是计划值、也不是「该会话当前被挡住的条数」：
        #  · 计划值会让「写入失败」照样报成功（测试用桩把写入变成 0 时，计划值仍是 N）；
        #  ·「当前被挡住的条数」在重跑时会把上一次写的**再报一遍**——那一次其实一条没写
        #    （`INSERT OR IGNORE` 全命中），而这门命令的幂等契约（spec §5.7）要求第二次报 0。
        #「当前被挡住的条数」是核查那一侧的事（`ChatResidue.tombstone_written`），
        # 它读的是排除清单的实际条数——核查才是证明不可逆性的那个字段。
        out.append(ChatReport(e.account, deleted, written, removed))
    if plan.cross_account:
        # 跨账号授权（--all-accounts）覆盖旧布局目录：归属不明，可能属于任何账号。失败不抛，
        # 核查（`export_dirs`）会把还在的列出来；不在授权内时一个字都不碰。
        for d in (*plan.legacy_dirs, *plan.other_namespace_dirs):
            _remove_export_dir(d)
    for index_page in index_pages:
        if not index_page.is_symlink():
            # 失败不抛（同导出目录的「部分失败继续」）：核查会把还在的那一页列进 leftover。
            # 符号链接**不删**：删名字不删内容（见 `index_page_listing`），留给核查去报。
            with contextlib.suppress(FileNotFoundError, OSError):
                index_page.unlink()
    forget_chat_traces((e.chat_id for e in plan.entries), {e.account for e in plan.entries})
    return tuple(out)


def forget_chat_traces(chat_ids: Iterable[str], accounts: Iterable[str] | None = None) -> None:
    """清掉索引与导出物之外、指名这些会话的两处痕迹。**不开索引**（索引库不在时 CLI 也走这里）。

    任务注册表里的 `chat_id` 也是该会话的副本（会话导出把它写进记录，最长留 30 天）。
    走 tasks 自己的锁与合并式落盘，只删已结束的——在飞的任务由 purge 的闸门挡掉。
    失败不抛（同总目录页）：核查会把还在的记录列进 leftover。
    翻页提示缓存里也有该会话的 md5（与 `media/<md5>/` 的目录名同级敏感）：剔掉它的条目。
    `ShardHints.forget` 自己不抛（读不出来时写一张空表，写不回去时整个文件删掉）。

    `accounts`（01-C）：只剔这些账号的任务记录——单账号清理不动别的账号的导出记录；
    记录里没有账号字段的照旧剔。`None` = 不分账号。翻页提示缓存是纯缓存、不分账号，照剔。
    """
    md5s = frozenset(messages.chat_md5(c) for c in chat_ids)
    scope = None if accounts is None else frozenset(accounts)
    with contextlib.suppress(OSError, errors.AgentWeChatError):
        tasks.forget(lambda rec: _task_names_chat(rec, md5s, scope))
    shard_hints.SHARED.forget(md5s)


def chat_trace_residue(chat_ids: Iterable[str],
                       accounts: Iterable[str] | None = None) -> list[str]:
    """`forget_chat_traces` 那两处痕迹的核查：任务注册表与翻页提示缓存里还指名这些会话的条目。
    **不开索引**（无索引那条 CLI 路也用它）；读不出来 ≠ 没有残留（它可能正留着会话 id），照残留报。

    **公开**：`verify_chat` 与 CLI 的无索引分支用同一个判据——CLI 另写一份就会各说各话。"""
    md5s = frozenset(messages.chat_md5(c) for c in chat_ids)
    scope = None if accounts is None else frozenset(accounts)
    out: list[str] = []
    registry = tasks.snapshot()
    if registry is None:
        out.append(f"任务注册表 {tasks.TASKS_FILE}（读不出来，无法核查）")
    else:
        n = sum(1 for rec in registry.values() if _task_names_chat(rec, md5s, scope))
        if n:
            out.append(f"任务注册表 {tasks.TASKS_FILE}：{n} 条记录")
    hinted = shard_hints.SHARED.chats()
    if hinted is None:
        out.append(f"翻页提示缓存 {shard_hints.path()}（读不出来，无法核查）")
    elif hinted & md5s:
        out.append(f"翻页提示缓存 {shard_hints.path()}：{len(hinted & md5s)} 个会话的条目")
    return out


def _task_names_chat(rec: dict, md5s: frozenset[str],
                     accounts: frozenset[str] | None = None) -> bool:
    """这条任务记录是否指名本会话。按 `chat_md5` 比（真名与退化形态 `md5:<hex>` 同一个会话）。
    `accounts` 给了时，**带账号字段且不在其中**的记录属于别的账号、不算（单账号清理的范围）；
    没有账号字段的记录无从判断归属，照旧算。"""
    chat = rec.get("chat_id")
    if not (isinstance(chat, str) and bool(chat) and messages.chat_md5(chat) in md5s):
        return False
    acct = rec.get("account")
    return not (accounts is not None and isinstance(acct, str) and acct and acct not in accounts)


def verify_chat(plan: ChatPlan) -> ChatResidue:
    """核查。**第二项比第一项要紧**：墓碑没写成功时文件系统上看不出任何异常，
    而下次 --full 会把它们全捞回来（spec §5.5）。

    `chat_md5` **就地派生**（`messages.chat_md5(e.chat_id)`），不复用计划里传进来的那个：
    墓碑行的 `chat_md5` 列来自 messages（`_write_tombstone` 的 `INSERT … SELECT`），两边必须
    同一口径才能对上——与 `store.chat_row_counts` / `store.delete_chat` 同一模式。退化会话名
    （`md5:<hex>`）正是两者分道扬镳的地方：调用方若拿了 `messages.md5_of` 那一支，传进来的
    值与墓碑对不上，核查会读 0 → 误报「不可逆性未建立」（真出问题时同样可能被垫成 ✅）。
    """
    try:
        leftover = []
        for e in plan.entries:
            with store.readonly_scope(), _open_index() as con:
                _require_current_schema(con)
                # 若本会话已立碑，只数「墓碑里有、库里还在」的残留（删除之后并发新到的消息不算残留）；
                # 若根本没写进任何墓碑（例如删除前即被拒绝），则全量统计，让核查如实报出未删行。
                has_tombstone = exclusions.count_chat(con, e.account, messages.chat_md5(e.chat_id)) > 0
                counts = store.chat_row_counts(con, e.account, e.chat_id,
                                               only_excluded=has_tombstone)
                # 与当前向量状态对不上的 ANN 文件（含临时残片）可能还装着被删会话的向量
                stale_ann = vector.ann_residue(con, e.account)
            leftover += [f"{e.account}/{e.chat_id}:{k}={v}" for k, v in counts.items() if v]
            leftover += [f"{e.account}: 近似索引 {p}" for p in stale_ann]
        with store.readonly_scope(), _open_index() as con:
            # **按会话数，不是全局总数**：全局数会被早先别的会话的排除垫高，于是「本次一条没写成」
            # 也照样 ≥ 期望 → 核查报 ✅ 而不可逆性其实没建立。这条命令最不该有的假象。
            # 判据走 `exclusions.count_chat`（`msg_key` 前缀）——与删除端（`store.delete_chat`）、
            # 撤销端（`exclusions.remove_chat`）**同源**，不押在 `account` / `chat_md5` 两个派生列
            # 的忠实上（那两个列只有「逐字等于 `msg_key` 的前两段」时才与前缀等价，而 §4 只是
            # 要求它们忠实）。判据同源，两处就不可能对同一个会话给出不同的答案。
            written = sum(exclusions.count_chat(con, e.account, messages.chat_md5(e.chat_id))
                          for e in plan.entries)
        # 导出物**逐条**查，并去重（含 `cross_account` 时的旧布局目录）：
        # 只查第一条会在多会话时漏报；只回一个 bool 则说不出「哪个还在」。
        # 存活判据是 `name_there`（**不跟随符号链接**）：悬空链接在这个字段里也算残留——
        # 这里问的是「这个名字还在吗」，不是「有没有内容」。
        # 它必须在 try 里：父目录不可搜索时 `lstat` 抛 EACCES（EACCES 不在 pathlib 忽略的
        # errno 里），那也要翻成 PurgeRefused，不许裸穿、更不许被吞成「不在」。
        surviving = tuple(d for d in _export_roots(plan) if name_there(d))
        # 不在授权范围内、故意没动的旧布局目录：只提示，不算残留
        # 旧总目录页同口径：计划表会印它「不会删除」，核查也得说「没动」（重算当下是否仍列着本会话）
        untouched: tuple[pathlib.Path, ...] = ()
        if not plan.cross_account:
            untouched = tuple(d for d in plan.legacy_dirs if name_there(d))
            legacy_page = legacy_index_page_listing(e.chat_id for e in plan.entries)
            if legacy_page is not None and name_there(legacy_page):
                untouched += (legacy_page,)
        # 重算当下总目录页（含 plan→execute 期间新建或未能删除的符号链接页）
        for live_index in _live_index_pages(plan):
            if name_there(live_index):
                leftover.append(f"总目录页 {live_index}")
        leftover += chat_trace_residue((e.chat_id for e in plan.entries),
                                       {e.account for e in plan.entries})
    except (sqlite3.Error, OSError, errors.IndexUnavailable, errors.SchemaMigrationError) as exc:   # EA-074：connect 段已翻过一次
        # 同 plan_chat：读不了库时不许裸 sqlite3.Error 逃到 CLI。而且**「核查不了」必须与
        # 「核查通过」区分开**——静默返回一个空 leftover 就是对着未知状态报 ✅。
        raise errors.PurgeRefused(
            f"核查失败，本次结果不可信：{exc}",
            hint="确认 index.db / exclusions.db 可读且没有别的进程正在写索引"
                 "（导出任务 / MCP server）；库损坏时：" + errors.INDEX_REPAIR_HINT
        ) from _root_cause(exc)
    return ChatResidue(tuple(leftover), written, sum(e.tombstone for e in plan.entries),
                       surviving, untouched)


@dataclass(frozen=True)
class UndoEntry:
    """撤销的一条目标：哪个账号、哪个会话、清单里有多少条待解除。"""
    account: str
    chat_md5: str
    count: int


def undo_chat(targets: list[dict], *, apply: bool = False) -> tuple[UndoEntry, ...]:
    """把该会话的墓碑从排除清单里移出。**只删墓碑，不直接恢复数据**（spec §5.6）。

    与 plan/execute/verify 同族，所以住在 core 而不是入口层：那三件事都由本模块拥有，
    撤销却整个住在 `cli.py` 里，别的入口就没法复用它——而 `--undo` 恰恰是「一次误删之后」
    的那条救援路径，不该只有 CLI 走得到。

    `apply=False` 只数、一个字都不改（投币前的预览）；`apply=True` 删净并提交。两者返回
    的都是**删之前**数出来的条数——入口要把它印给用户（`0 条` 也是一种要印出来的事实）。

    `chat_md5` **就地派生**（`messages.chat_md5(t["chat_id"])`），不用 `t["chat_md5"]`：
    与 `plan_chat` / `verify_chat` / `store.chat_row_counts` / `store.delete_chat` 同一口径。
    调用方哪天若用 `md5_of` 解析退化会话名（`md5:<hex>`），传进来的值指向另一个前缀——
    撤销会**静默不生效**（一条都不删，输出报「已解除 0 条」），而 `--undo` 恰恰是误删之后
    的救援路径，最不该静默失败（同 `plan_chat` 那段记的 F7 模式）。

    不写 `store.open()`：它的 `connect()` 会 `ensure_home_dirs()` + `executescript(SCHEMA)`，
    索引库不在时（`purge --index` 之后，而这正是撤销最可能被跑的时刻）会把刚删掉的
    `index.db` 连 schema 建回来——静默撤销那次索引 purge。走 `exclusions.standalone()`：
    `:memory:` + ATTACH，清单文件不存在时给一张**内存里的空表**，一个字节都不落盘。
    """
    _check_home_is_sane(private.HOME_DIR)
    ex_path = exclusions.path_for(store.DB_PATH)
    verdict = private.container_verdict(ex_path)
    if verdict is True:
        raise errors.PurgeRefused(
            f"拒绝撤销落在微信容器（或其上级目录）的排除清单：{ex_path}",
            hint="检查数据目录下的 exclusions.db 是否是指向微信容器的符号链接")
    if verdict is None:
        raise errors.PurgeRefused(
            f"无法确认排除清单是否落在微信容器内，拒绝撤销：{ex_path}",
            hint="请先修正父目录权限后重试")

    def _apply() -> tuple[UndoEntry, ...]:
        try:
            # 同上：位置与墓碑写入端同源（`store.connect()` 的 ATTACH 用 `path_for(DB_PATH)`）。
            with exclusions.standalone(store.DB_PATH, readonly=not apply) as con:
                per = []
                for t in targets:
                    md5 = messages.chat_md5(t["chat_id"])      # 就地派生，理由见 docstring
                    per.append(UndoEntry(t["account"], md5,
                                         exclusions.count_chat(con, t["account"], md5)))
                if apply:
                    for e in per:
                        exclusions.remove_chat(con, e.account, e.chat_md5)
                    try:
                        con.commit()      # remove_chat 不 commit（它的契约）：由调用方收口
                    except (sqlite3.Error, OSError) as exc:
                        raise store.index_unavailable(exc) from exc
        except (sqlite3.Error, OSError, errors.AgentWeChatError) as exc:
            # 读不出来就一行拒绝，不许裸异常穿到 CLI 的漏斗之外（core 层只抛项目异常）。
            # Task 6 更正：`exclusions.standalone()` 现在**自己**把读失败收成 `IndexUnavailable`
            # （不再裸穿 sqlite3），所以这里必须把项目异常也接住——否则本函数自己的
            # 「撤销未执行」这一行跑不到，CLI 契约（一条 PurgeRefused）当场破。
            raise errors.PurgeRefused(
                f"撤销未执行：{exc}",
                hint=f"检查 {exclusions.path()} 是否可读、是否损坏"
            ) from _root_cause(exc)
        return tuple(per)

    # 预览不动盘也不占任务记录；真正写墓碑时与 `purge --chat` 同一把互斥：
    # 先占 `purge_chat`，再拒绝其它在飞长任务（避免与导出 / 构建交错）。
    if apply and private.HOME_DIR.is_dir() and ex_path.exists():
        with tasks.claim("purge_chat") as own:
            _refuse_if_running(own)
            return _apply()
    return _apply()
