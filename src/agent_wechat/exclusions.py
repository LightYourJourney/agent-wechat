"""排除清单：被用户删掉的会话里那批消息的墓碑。**唯一一个删了就不可重建的产物。**

四条复活路径的取舍见下方约定。

两条不可违反的约定：
- 路径**调用时求值**（`path()`），绝不做模块常量——purge 的红线 fixture 靠 monkeypatch
  `paths.HOME_DIR` 把路径重定向到临时目录，import 时绑定值会让那条保护静默失效，
  后果是测试去删真实数据。
- 本模块的表在 SQL 里一律写成 **`exclusions.excluded`**（带库名前缀）：它由
  `store.connect()` ATTACH 进来，而 SQLite 的 upsert 伪表就叫 `excluded`，不限定就有歧义。
  唯一的例外是 `SCHEMA` 里 CREATE INDEX 的 ON 子句（SQLite 不接受那里带库名），见其注释。
"""
from __future__ import annotations

import contextlib
import errno
import os
import pathlib
import sqlite3
import time
from collections.abc import Iterator, Sequence

from . import errors, messages, paths

SCHEMA = """
CREATE TABLE IF NOT EXISTS exclusions.excluded (
    msg_key     TEXT PRIMARY KEY,   -- 与 messages.msg_key 逐字相同（v10 之前写下的是 4 段旧键）
    account     TEXT NOT NULL,      -- 从 msg_key 派生，存下来只为能建索引
    chat_md5    TEXT NOT NULL,      -- 同上
    excluded_at INTEGER NOT NULL
);
-- ON 后面那张表**只能**是不带库名的 `excluded`：SQLite 的 CREATE INDEX 语法不接受
-- `ON 库名.表名`（实测 3.50.4 报 `near ".": syntax error`）。把库名放在**索引名**上
-- 同样足够、而且更严：索引必须与它索引的表同库，于是 SQLite 只在 exclusions 里找 `excluded`
-- （不限定索引名时它会去 main 找，报 `no such table: main.excluded`）。
CREATE INDEX IF NOT EXISTS exclusions.idx_excluded_chat ON excluded(account, chat_md5);
"""


def path() -> pathlib.Path:
    """排除清单文件。**调用时求值**，理由见模块 docstring。"""
    return paths.HOME_DIR / "exclusions.db"


def path_for(db_path: pathlib.Path) -> pathlib.Path:
    """给定索引库路径，返回与它同目录的排除清单。

    `store.connect()` 用它而不是 `path()`：测试普遍传一个 tmp 的 `db_path`，跟着它走
    才能让排除表也落在 tmp 里。生产上两者一致——`store.DB_PATH` 就是 `HOME_DIR/index.db`。
    """
    return db_path.parent / "exclusions.db"


def _harden_file_family(p: pathlib.Path) -> None:
    """把排除清单文件族收紧到 0600（fail-closed；与 `store._harden_db_perms` 同口径）。

    为什么在本模块写一份局部实现：`store` 已 import `exclusions`，反向 import 会成环。
    对已存在文件以 `O_NOFOLLOW` 打开后校验属主并 `fchmod(0600)`；`ENOENT` 跳过，
    符号链接的 `ELOOP` 不跟随也不改目标（入口闸门已拒绝符号链接），其余失败/属主不符翻成
    `errors.IndexUnavailable`。"""
    euid = os.geteuid()
    for f in (p, pathlib.Path(f"{p}-wal"), pathlib.Path(f"{p}-shm"),
              pathlib.Path(f"{p}-journal")):
        fd = -1
        try:
            fd = os.open(f, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                continue
            raise errors.IndexUnavailable(
                f"无法检查排除清单文件权限：{errors.redact(str(exc))}",
                hint="确认数据目录下的 exclusions.db 及其 -wal/-shm/-journal 可读且属于当前用户；"
                     "修复权限或属主后重试") from exc
        try:
            try:
                st = os.fstat(fd)
            except OSError as exc:
                raise errors.IndexUnavailable(
                    f"无法读取排除清单文件状态：{errors.redact(str(exc))}",
                    hint="确认排除清单文件可用；修复权限后重试") from exc
            if st.st_uid != euid:
                raise errors.IndexUnavailable(
                    f"排除清单文件不归当前用户所有：{f.name}",
                    hint="exclusions.db 及其 -wal/-shm/-journal 必须属于当前用户；"
                         "修复属主后重试")
            try:
                os.fchmod(fd, 0o600)
            except OSError as exc:
                raise errors.IndexUnavailable(
                    f"无法把排除清单文件权限收紧到 0600：{f.name}：{errors.redact(str(exc))}",
                    hint="确认文件属主属于当前用户且文件系统可改权限；修复后重试") from exc
        finally:
            try:
                os.close(fd)
            except OSError:
                pass


@contextlib.contextmanager
def standalone(db_path: pathlib.Path | None = None, *,
               readonly: bool = False) -> Iterator[sqlite3.Connection]:
    """只连排除清单本身的连接：`:memory:` + `ATTACH DATABASE ? AS exclusions`。

    给**不能走 `store.open()`** 的场合用——`store.connect()` 会 `ensure_home_dirs()` 并把整个
    索引 schema 建出来，于是「看一眼/改一下清单」会把刚被 `purge --index` 删掉的 index.db
    当场重建。别名与生产一致（`store.connect()` ATTACH 用的也是 `exclusions`，见模块
    docstring），所以本模块与 `purge.py` 里那些带库名前缀的 SQL 原样可用。

    清单文件不存在时给一张**空表**（在内存里建同一份 schema），而不是让 ATTACH 顺手把它
    建出来——一条只读的查询不该在用户磁盘上落新文件。

    `db_path`：**必须与 `store.connect()` 同一个推导时传进来**（`exclusions.path_for(DB_PATH)`）。
    默认的 `path()`（`HOME_DIR/exclusions.db`）在生产上恰好相等，但 `store.DB_PATH` 可被
    重定向（测试、以及将来任何多库布局）——那时两者分叉，读到的是另一份清单。

    **不把默认值改成 `path_for(store.DB_PATH)`**：那要 import `store`（`store` 已 import
    本模块，成环），且 `store.DB_PATH` 在 import 期绑定——测试靠 monkeypatch `paths.HOME_DIR`
    重定向，默认值跟着 import 期常量走会读到真实数据目录。

    **安全边界**：文件族（基库 / `-wal` / `-shm` / `-journal`）任何一项是符号链接即拒绝；
    解析后落在微信容器（或判不出来）时 fail-closed。`readonly=True` 时用 `mode=ro`（缺失时是
    内存空表 + `PRAGMA query_only`）打开，纯读调用不会修改外部 SQLite 文件；只有显式写入口
    （`purge --chat --undo --yes`）走可写连接。
    """
    p = path_for(db_path) if db_path is not None else path()
    family = (p, pathlib.Path(f"{p}-wal"), pathlib.Path(f"{p}-shm"),
              pathlib.Path(f"{p}-journal"))
    con: sqlite3.Connection | None = None
    try:
        for f in family:
            if f.is_symlink():
                raise errors.IndexUnavailable(
                    f"排除清单路径是符号链接，拒绝使用：{f}",
                    hint="把该符号链接换回普通文件或删掉；数据目录下的数据库文件不能是符号链接")
        paths.refuse_container_write(p, what="排除清单")
        for f in family[1:]:
            if f.exists():
                paths.refuse_container_write(f, what="排除清单")
        # uri=True：Python 3.12 下 ATTACH 的 `file:…?mode=ro` 只有在连接启用 URI 解析时生效。
        con = sqlite3.connect(":memory:", uri=True)
        if p.exists():
            target = (paths.sqlite_ro_uri(p) if readonly else str(p))
            con.execute("ATTACH DATABASE ? AS exclusions", (target,))
        else:
            con.execute("ATTACH DATABASE ':memory:' AS exclusions")
            con.executescript(SCHEMA)
        if readonly:
            con.execute("PRAGMA query_only=ON")
    except (sqlite3.Error, OSError) as exc:
        if con is not None:
            with contextlib.suppress(sqlite3.Error):
                con.close()
        # A 矩阵：连接 / ATTACH / executescript 三处此前裸穿（磁盘满、权限、库损坏都实测到）。
        # 排除清单是本地状态库，进不去就没有降级可言——按 core 契约只能是项目异常。
        raise errors.IndexUnavailable(
            f"排除清单不可用：{errors.redact(str(exc))}",
            hint="确认数据目录可写、磁盘有空间；仍失败可删掉排除清单后重跑一次"
        ) from exc
    try:
        yield con
    finally:
        try:
            if not readonly:
                _harden_file_family(p)
        finally:
            con.close()


def add_from_messages(con: sqlite3.Connection, account: str, chat_id: str) -> int:
    """把该会话当前**全部**消息写进排除清单（`INSERT … SELECT`，返回新写入条数）。

    **这是生产写路径**（EA-075：从 `purge._write_tombstone` 原样搬来，SQL 一字不改）——
    墓碑的生产写入端属于拥有排除清单的模块。**必须从同一个谓词派生**，不许「先读一个
    msg_key 集合、再照着写」：后者在「读集合」与「写墓碑」之间留一个窗口，那期间写进来的
    新消息不在墓碑里、却会被随后的谓词 DELETE 一并删掉——**删了但没挡**，下次 `--full`
    复活（spec §5.1）。`INSERT OR IGNORE` 让重复调用幂等。
    """
    ident = messages.ChatIdentity.of(account, chat_id)
    cur = con.execute(
        "INSERT OR IGNORE INTO exclusions.excluded "
        "(msg_key, account, chat_md5, excluded_at) "
        "SELECT msg_key, account, chat_md5, ? FROM messages "
        f"WHERE account=? AND {ident.messages_where}",
        (int(time.time()), *ident.messages_args))
    return cur.rowcount


# 存「消息没进索引也会有」的副本、且按 `msg_key` 存的表：回填命令（`appmsg rebuild` /
# `media rebuild-refs` / `extras rebuild`）扫的是整个微信库，会给没导出的消息写这些行。
ORPHAN_KEY_TABLES = ("msg_parts", "media_refs", "msg_extras")


def add_from_side_tables(con: sqlite3.Connection, account: str, chat_id: str) -> int:
    """把该会话在 `ORPHAN_KEY_TABLES` 里的 `msg_key` 也写进清单（`messages` 里有的那些已由
    `add_from_messages` 写过，`OR IGNORE` 跳过——这里真正新增的是孤儿行）。

    `add_from_messages` 只挡 `messages` 里的行；而 `purge` 按前缀删的还有这几张表里的孤儿行
    ——不挡的话，下一次回填命令原样把刚删掉的载荷（`msg_parts.raw_xml` 是完整 appmsg）写回来。
    与 `add_from_messages` 一样从谓词派生（`INSERT … SELECT`），`OR IGNORE` 幂等，返回新写入条数。
    """
    p = messages.msg_key_prefix(account, messages.chat_md5(chat_id))
    now, n = int(time.time()), 0
    for t in ORPHAN_KEY_TABLES:
        n += con.execute(
            "INSERT OR IGNORE INTO exclusions.excluded (msg_key, account, chat_md5, excluded_at) "
            f"SELECT msg_key, ?, ?, ? FROM {t} WHERE substr(msg_key, 1, ?) = ?",
            (account, messages.chat_md5(chat_id), now, len(p), p)).rowcount
    return n


def count_unblocked(con: sqlite3.Connection, account: str, chat_id: str) -> int:
    """该会话**谓词命中、却不在清单里**的消息条数——与 `add_from_messages` 同一个谓词。

    `purge` 在删除事务里、DELETE 之前要它为 0：「墓碑总数 ≥ 计划条数」那种判据会被同一
    会话的**历史墓碑**垫高（上一次 purge 留下 5 条，这次新来 3 条且一条没挡住，5 ≥ 3 照样
    报 ✅），这 3 条随后被删、下次导出复活。逐条判 `NOT EXISTS` 才没有这个盲区。
    """
    ident = messages.ChatIdentity.of(account, chat_id)
    return con.execute(
        "SELECT count(*) FROM messages m "
        f"WHERE m.account=? AND {ident.messages_where} "
        "AND NOT EXISTS (SELECT 1 FROM exclusions.excluded x WHERE x.msg_key IN "
        f"(m.msg_key, {messages.LEGACY_KEY_SQL.format(p='m.')}))",
        ident.messages_args).fetchone()[0]


def add(con: sqlite3.Connection, rows: list[tuple[str, str, str]]) -> int:
    """批量写墓碑（**仅供测试播种/夹具**——生产写入端是 `add_from_messages`）。幂等
    （`INSERT OR IGNORE`）。不 commit：由调用方收口。

    **返回本次真正新写进去的条数**（与 `purge._write_tombstone` 同口径）：重复的既不计入、
    也不会真的写第二遍，所以同一个会话重跑返回 0。此前返回 `len(rows)`——重跑报 2 条而实际
    入库 0 条，与写端的承诺正相反（`_write_tombstone` 的 docstring 写着「只数本次真正新写
    进去的条数」）。

    计数用 `con.total_changes` 的前后差，不用 `executemany` 的 `rowcount`：后者在
    `OR IGNORE` 下不可靠。`total_changes` 数的是这条连接上真正改了行的语句数，被 IGNORE
    掉的 INSERT 一条都不计。
    """
    if not rows:
        return 0
    now = int(time.time())
    before = con.total_changes
    con.executemany(
        "INSERT OR IGNORE INTO exclusions.excluded "
        "(msg_key, account, chat_md5, excluded_at) VALUES (?,?,?,?)",
        [(k, a, m, now) for k, a, m in rows])
    return con.total_changes - before


def excluded_keys(con: sqlite3.Connection, keys: Sequence[str], *, batch: int = 500) -> set[str]:
    """`keys` 里被立过碑的那些。**墓碑判据的唯一实现**（写入侧拦截、读取侧回读都走它，
    嵌在 `INSERT … SELECT` 里、必须与写同一条语句的两处除外）。

    每个键连同它的旧 4 段形态（`messages.legacy_key`）一起查：schema v10 之前写下的墓碑
    只有 4 段，它挡住前四段相同的所有消息。走主键、按 `batch` 分批（SQLite 的参数上限）。
    """
    by_form: dict[str, list[str]] = {}
    for k in dict.fromkeys(keys):
        by_form.setdefault(k, []).append(k)
        lk = messages.legacy_key(k)
        if lk != k:
            by_form.setdefault(lk, []).append(k)
    forms = list(by_form)
    out: set[str] = set()
    for i in range(0, len(forms), batch):
        chunk = forms[i:i + batch]
        for (hit,) in con.execute("SELECT msg_key FROM exclusions.excluded "
                                  f"WHERE msg_key IN ({','.join('?' * len(chunk))})", chunk):
            out.update(by_form[hit])
    return out


def is_excluded(con: sqlite3.Connection, msg_key: str) -> bool:
    """该消息是否已被 `purge --chat` 立碑（单键版 `excluded_keys`）。

    调用方给的若是 4 段旧键（库里已找不到对应消息，没能换成新键），还要认 5 段的新墓碑：
    按 `旧键|` 前缀做主键范围扫描（`|` 之后是 `}`）。
    """
    if excluded_keys(con, [msg_key]):
        return True
    kp = messages.split_key(msg_key)
    return kp is not None and kp.create_time is None and con.execute(
        "SELECT 1 FROM exclusions.excluded WHERE msg_key > ? AND msg_key < ? LIMIT 1",
        (msg_key + "|", msg_key + "}")).fetchone() is not None


def count_chat(con: sqlite3.Connection, account: str, chat_md5: str) -> int:
    """该会话在清单里有多少条——**与 `remove_chat` 同一个谓词**（见 `messages.msg_key_prefix`）。

    此前这条计数写在入口层（`cli._cmd_purge_chat_undo` 的行内 SQL），与删除分处两个文件：
    预览说 N 条、实际删掉 M 条这种各说各话，正是「两处各写一遍同一个判据」的产物。
    """
    p = messages.msg_key_prefix(account, chat_md5)
    return con.execute("SELECT count(*) FROM exclusions.excluded "
                       "WHERE substr(msg_key, 1, ?) = ?", (len(p), p)).fetchone()[0]


def remove_chat(con: sqlite3.Connection, account: str, chat_md5: str) -> int:
    """按 `msg_key` 前缀删该会话的全部条目——**不用 LIKE**：`_` 与 `%` 都是通配符。

    **不用 `account=? AND chat_md5=?`**：那两个派生列只有忠实（逐字等于 `msg_key` 的前两段）
    时才与前缀等价，而 design spec §4 只是**要求**它们忠实——判据不该建立在一个「要求」上，何况
    `store.delete_chat` / `store.chat_row_counts` 删/数同一件事时走的就是这条前缀。
    删除端与核查端读同一段 `msg_key`，两处就不可能对同一个会话给出不同的答案。

    谓词与 `_write_tombstone` 的 `INSERT … SELECT` 也同源：那条写的是
    `account|chat_md5|…` 形态的 `msg_key`，前缀删与它天然配对。前缀本身
    （`messages.msg_key_prefix`）与 `count_chat` 共用——两者的谓词必须同源，一旦分道扬镳，
    「预览说 N 条、实际删掉 M 条」这种各说各话就会成立。
    """
    p = messages.msg_key_prefix(account, chat_md5)
    cur = con.execute("DELETE FROM exclusions.excluded WHERE substr(msg_key, 1, ?) = ?",
                      (len(p), p))
    return cur.rowcount


def count(con: sqlite3.Connection) -> int:
    return con.execute("SELECT count(*) FROM exclusions.excluded").fetchone()[0]


def by_chat(con: sqlite3.Connection) -> list[tuple[str, int]]:
    """`(chat_md5, 条数)`，按条数降序。`--excluded` 的输出用它。"""
    return [(r[0], r[1]) for r in con.execute(
        "SELECT chat_md5, count(*) AS n FROM exclusions.excluded "
        "GROUP BY chat_md5 ORDER BY n DESC, chat_md5")]
