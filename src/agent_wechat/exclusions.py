"""排除清单：被用户删掉的会话里那批消息的墓碑，以及每个会话的销毁时刻。**不可重建的独立文件**（`index.db` 里另有人工记录，见 retention.py）。

会把已销毁内容写回来的路径有五条（导出、`media rebuild-refs`、`appmsg rebuild`、`extras rebuild`、名册重建），
每一条都在写入的同一事务里查它。

两条不可违反的约定：
- 路径**调用时求值**（`path()`），绝不做模块常量——purge 的红线 fixture 靠 monkeypatch
  `private.HOME_DIR` 把路径重定向到临时目录，import 时绑定值会让那条保护静默失效，
  后果是测试去删真实数据。
- 本模块的表在 SQL 里一律写成 **`exclusions.excluded`**（带库名前缀）：它由
  `store.connect()` ATTACH 进来，而 SQLite 的 upsert 伪表就叫 `excluded`，不限定就有歧义。
  唯一的例外是 `SCHEMA` 里 CREATE INDEX 的 ON 子句（SQLite 不接受那里带库名），见其注释。
"""
from __future__ import annotations

import contextlib
import pathlib
import sqlite3
import time
from collections.abc import Iterator, Sequence

from . import chat_copies, errors, messages, private, strictfs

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


# 表里两种行：`msg_key` 是完整键的逐条墓碑；`msg_key` 只有前缀 `账号|md5|` 的会话级行，
# `excluded_at` = 销毁时刻。真键最后一段是数字，不会以 `|` 结尾——数「条」时据此把会话级行排开。
_IS_MESSAGE = "substr(msg_key, -1) <> '|'"


def when_text(ts: int) -> str:
    """销毁时刻给人看的形态（本机时间）。"""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def path() -> pathlib.Path:
    """排除清单文件。**调用时求值**，理由见模块 docstring。"""
    return private.home_path("exclusions.db")


def path_for(db_path: pathlib.Path) -> pathlib.Path:
    """给定索引库路径，返回与它同目录的排除清单。

    `store.connect()` 用它而不是 `path()`：测试普遍传一个 tmp 的 `db_path`，跟着它走
    才能让排除表也落在 tmp 里。生产上两者一致——`store.DB_PATH` 就是 `HOME_DIR/index.db`。
    """
    return db_path.parent / "exclusions.db"


def unavailable(exc: BaseException) -> errors.IndexUnavailable:
    """排除清单打不开 / 读不了时的报错（`standalone` 与 `store.connect` 共用一份提示）。

    单独点名它：说成「索引库损坏」会让人去删 index.db——删了照样打不开，索引与只剩索引里
    还有的消息白丢。
    """
    return errors.IndexUnavailable(
        f"排除清单不可用：{errors.redact(str(exc))}",
        hint="确认数据目录可写、磁盘有空间；仍失败先别删它：排除清单删不回来，"
             "删掉后被 purge --chat 销毁的内容下次导出会回来（可先复制留底，`purge --excluded` 看规模）")


# 清单文件坏了（或是个空壳）时 SQLite 的说法；占用、权限不算
_DAMAGE = ("malformed", "not a database", "disk I/O error", "no such table")


def damaged(db_path: pathlib.Path) -> bool:
    """索引库 `db_path` 旁边的清单是不是坏了。不在、被占用、判不出来都答「没坏」。

    同一条查询既读索引又读清单时，SQLite 的报错不说坏的是哪个库：说「索引库坏了」之前先问这一句，
    免得人照提示去删好端端的 index.db（见 `unavailable`）。"""
    try:
        with standalone(db_path, readonly=True) as con:
            con.execute("SELECT 1 FROM exclusions.excluded LIMIT 1")
            return con.execute("PRAGMA exclusions.quick_check(1)").fetchone()[0] != "ok"
    except (sqlite3.Error, errors.IndexUnavailable) as exc:
        return any(s in str(exc) for s in _DAMAGE)
    except (OSError, errors.AgentWeChatError):
        return False


@contextlib.contextmanager
def standalone(db_path: pathlib.Path | None = None, *,
               readonly: bool = False, create: bool = False) -> Iterator[sqlite3.Connection]:
    """只连排除清单本身的连接：`:memory:` + `ATTACH DATABASE ? AS exclusions`。

    给**不能走 `store.open()`** 的场合用——`store.connect()` 会 `ensure_home_dirs()` 并把整个
    索引 schema 建出来，于是「看一眼/改一下清单」会把刚被 `purge --index` 删掉的 index.db
    当场重建。别名与生产一致（`store.connect()` ATTACH 用的也是 `exclusions`，见模块
    docstring），所以本模块与 `purge.py` 里那些带库名前缀的 SQL 原样可用。

    清单文件不存在时给一张**空表**（在内存里建同一份 schema），而不是让 ATTACH 顺手把它
    建出来——一条只读的查询不该在用户磁盘上落新文件。只有 `create=True`（索引库不在时记销毁时刻）
    才把文件与表建出来；上级目录不在时照样不建。

    `db_path`：**必须与 `store.connect()` 同一个推导时传进来**（`exclusions.path_for(DB_PATH)`）。
    默认的 `path()`（`HOME_DIR/exclusions.db`）在生产上恰好相等，但 `store.DB_PATH` 可被
    重定向（测试、以及将来任何多库布局）——那时两者分叉，读到的是另一份清单。

    **不把默认值改成 `path_for(store.DB_PATH)`**：那要 import `store`（`store` 已 import
    本模块，成环），且 `store.DB_PATH` 在 import 期绑定——测试靠 monkeypatch `private.HOME_DIR`
    重定向，默认值跟着 import 期常量走会读到真实数据目录。

    **安全边界**：文件族（基库 / `-wal` / `-shm` / `-journal`）任何一项是符号链接即拒绝；
    解析后落在微信容器（或判不出来）时 fail-closed。`readonly=True` 时用 `mode=ro`（缺失时是
    内存空表 + `PRAGMA query_only`）打开，纯读调用不会修改外部 SQLite 文件；只有显式写入口
    （`purge --chat --undo --yes`，以及索引库不在时记销毁时刻）走可写连接。
    """
    p = path_for(db_path) if db_path is not None else path()
    family = (p, pathlib.Path(f"{p}-wal"), pathlib.Path(f"{p}-shm"),
              pathlib.Path(f"{p}-journal"))
    con: sqlite3.Connection | None = None
    try:
        for f in family:
            if strictfs.is_symlink(f):
                raise errors.PrivateArtifactRefused(
                    f"排除清单路径是符号链接，拒绝使用：{f}",
                    hint="把该符号链接换回普通文件或删掉；数据目录下的数据库文件不能是符号链接")
        private.refuse_container_write(p, what="排除清单")
        for f in family[1:]:
            if strictfs.exists(f):
                private.refuse_container_write(f, what="排除清单")
        # uri=True：Python 3.12 下 ATTACH 的 `file:…?mode=ro` 只有在连接启用 URI 解析时生效。
        con = sqlite3.connect(":memory:", uri=True)
        if strictfs.exists(p) or create:
            target = (private.sqlite_ro_uri(p) if readonly else str(p))
            con.execute("ATTACH DATABASE ? AS exclusions", (target,))
            if create:
                con.executescript(SCHEMA)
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
        raise unavailable(exc) from exc
    try:
        yield con
    finally:
        try:
            if not readonly:
                private.harden_file_family(p, label="排除清单")
        finally:
            con.close()


def add_from_messages(con: sqlite3.Connection, account: str, chat_id: str) -> int:
    """把该会话当前**全部**消息写进排除清单（`INSERT … SELECT`，返回新写入条数），并记下销毁时刻。

    **这是生产写路径**（EA-075：从 `purge._write_tombstone` 原样搬来，SQL 一字不改）——
    墓碑的生产写入端属于拥有排除清单的模块。**必须从同一个谓词派生**，不许「先读一个
    msg_key 集合、再照着写」：后者在「读集合」与「写墓碑」之间留一个窗口，那期间写进来的
    新消息不在墓碑里、却会被随后的谓词 DELETE 一并删掉——**删了但没挡**，下次 `--full`
    复活（spec §5.1）。`INSERT OR IGNORE` 让重复调用幂等。

    写完之后记销毁时刻（`mark_chat`）：一条消息都没有也记。
    """
    ident = messages.ChatIdentity.of(account, chat_id)
    now = int(time.time())
    cur = con.execute(
        "INSERT OR IGNORE INTO exclusions.excluded "
        "(msg_key, account, chat_md5, excluded_at) "
        "SELECT msg_key, account, chat_md5, ? FROM messages "
        f"WHERE account=? AND {ident.messages_where}",
        (now, *ident.messages_args))
    mark_chat(con, account, ident.md5)
    return cur.rowcount


def mark_chat(con: sqlite3.Connection, account: str, chat_md5: str) -> None:
    """记下这个会话此刻被销毁：写会话级那一行，并把该会话**全部**行的 `excluded_at` 刷成现在。不 commit。

    全部刷新：写入侧按销毁时刻挡、人工数据恢复按它判一条记录是销毁之前还是之后的
    （`destroyed_at`）。再次销毁时时间停在上一次的话，两次之间的消息会导回来、记下的主张会从
    备份里复活。
    """
    now = int(time.time())
    prefix = messages.msg_key_prefix(account, chat_md5)         # 谓词同 `count_chat` / `remove_chat`
    con.execute("INSERT OR IGNORE INTO exclusions.excluded "
                "(msg_key, account, chat_md5, excluded_at) VALUES (?,?,?,?)",
                (prefix, account, chat_md5, now))
    con.execute("UPDATE exclusions.excluded SET excluded_at = ? WHERE substr(msg_key, 1, ?) = ?",
                (now, len(prefix), prefix))


def add_from_side_tables(con: sqlite3.Connection, account: str, chat_id: str) -> int:
    """把该会话在回填表（`chat_copies.COPIES` 里 `backfilled` 的那几张）里的 `msg_key` 也写进清单
    （`messages` 里有的那些已由 `add_from_messages` 写过，`OR IGNORE` 跳过——这里真正新增的是孤儿行）。

    `add_from_messages` 只挡 `messages` 里的行；而 `purge` 按前缀删的还有这几张表里的孤儿行
    ——不挡的话，下一次回填命令原样把刚删掉的载荷（`msg_parts.raw_xml` 是完整 appmsg）写回来。
    与 `add_from_messages` 一样从谓词派生（`INSERT … SELECT`），`OR IGNORE` 幂等，返回新写入条数。
    """
    ident = messages.ChatIdentity.of(account, chat_id)
    now, n = int(time.time()), 0
    for c in chat_copies.COPIES:
        if not c.backfilled:
            continue
        where, args = c.where(ident)
        n += con.execute(
            "INSERT OR IGNORE INTO exclusions.excluded (msg_key, account, chat_md5, excluded_at) "
            f"SELECT t.msg_key, ?, ?, ? FROM {c.table} AS t WHERE {where}",
            (account, ident.md5, now, *args)).rowcount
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


def blocked_keys(con: sqlite3.Connection, keys: Sequence[str], *,
                 batch: int = 500) -> set[str]:
    """`keys` 里不许写进索引的那些。**写入侧判据**（唯一调用点是 `store._filter_excluded`）：
    立过碑的（`excluded_keys`），加上所在会话销毁过、`create_time` 为空或不晚于销毁时刻、
    且 `messages` 里没有这个键的。

    按时刻挡：重装微信、换电脑、迁移聊天记录之后旧消息换了编号，只按键认不出来。
    索引里已有的不挡：0.8.0 之前销毁的会话，销毁之后补同步到的旧消息可能已经导进来了，撤回与
    改写要照常更新它们。

    全量导出一次约 80 万键：每个会话只问一次销毁时刻，键全都立过碑的会话不问；只对销毁过的会话逐键拆。
    """
    if con.execute("SELECT 1 FROM exclusions.excluded LIMIT 1").fetchone() is None:
        return set()
    out = excluded_keys(con, keys, batch=batch)
    by_chat_keys: dict[tuple[str, str], list[str]] = {}
    for k in keys:
        parts = k.split("|", 2)
        if len(parts) == 3 and k not in out:
            by_chat_keys.setdefault((parts[0], parts[1]), []).append(k)
    late: list[str] = []
    for (account, chat_md5), chat_keys in by_chat_keys.items():
        cutoff = destroyed_at(con, account, chat_md5)
        if cutoff is None:
            continue
        for k in chat_keys:
            kp = messages.split_key(k)
            if kp is not None and (kp.create_time is None or kp.create_time <= cutoff):
                late.append(k)
    indexed: set[str] = set()
    for i in range(0, len(late), batch):
        chunk = late[i:i + batch]
        indexed.update(r[0] for r in con.execute(
            f"SELECT msg_key FROM messages WHERE msg_key IN ({','.join('?' * len(chunk))})", chunk))
    out.update(k for k in late if k not in indexed)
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
    """该会话在清单里有多少条消息（不数会话级那一行）——会话范围**与 `remove_chat` 同一个谓词**
    （见 `messages.msg_key_prefix`）。

    此前这条计数写在入口层（`cli._cmd_purge_chat_undo` 的行内 SQL），与删除分处两个文件：
    预览说 N 条、实际删掉 M 条这种各说各话，正是「两处各写一遍同一个判据」的产物。
    """
    p = messages.msg_key_prefix(account, chat_md5)
    return con.execute("SELECT count(*) FROM exclusions.excluded "
                       f"WHERE substr(msg_key, 1, ?) = ? AND {_IS_MESSAGE}",
                       (len(p), p)).fetchone()[0]


def destroyed_at(con: sqlite3.Connection, account: str, chat_md5: str) -> int | None:
    """该会话**最近一次**被销毁的时刻；没销毁过（或已撤销）为 `None`。

    取该会话全部行里最晚的 `excluded_at`，不只看会话级那一行：0.7.0 及以前（含换回旧版本时）销毁只插新行、
    不刷新旧行。走主键区间（`}` 紧跟在 `|` 之后，恰好是这个前缀），20 万条的会话一次约 0.1 秒——写入路径上
    只有带着没立过碑的键的会话才问到这里（`blocked_keys`）。
    """
    p = messages.msg_key_prefix(account, chat_md5)
    return con.execute("SELECT max(excluded_at) FROM exclusions.excluded "
                       "WHERE msg_key >= ? AND msg_key < ?", (p, p[:-1] + "}")).fetchone()[0]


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
    """清单里的消息条数（不数会话级那一行）。"""
    return con.execute(f"SELECT count(*) FROM exclusions.excluded WHERE {_IS_MESSAGE}").fetchone()[0]


def count_chats(con: sqlite3.Connection) -> int:
    """清单里不同（账号，会话）的个数。"""
    return con.execute("SELECT count(*) FROM "
                       "(SELECT DISTINCT account, chat_md5 FROM exclusions.excluded)").fetchone()[0]


def by_chat(con: sqlite3.Connection) -> list[tuple[str, str, int, int]]:
    """`(账号, chat_md5, 消息条数, 销毁时刻)`，按条数降序；行数就是 `count_chats`。`--excluded` 的输出用它。
    只有会话级那一行的会话条数为 0、照样列出。"""
    return [(r[0], r[1], r[2], r[3]) for r in con.execute(
        f"SELECT account, chat_md5, sum({_IS_MESSAGE}) AS n, max(excluded_at) FROM exclusions.excluded "
        "GROUP BY account, chat_md5 ORDER BY n DESC, account, chat_md5")]
