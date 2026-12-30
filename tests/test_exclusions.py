"""exclusions 模块的单元测试。**不得指向真实 ~/.agent-wechat**（红线同 test_purge.py）。"""

import pytest

from agent_wechat import exclusions, keys, messages, private, usecases
from helpers import destroy_clock
from test_reader_export_pipeline import PW, build_shard

ACCT = "acct_ab12"
CHAT = "c"


def _wx_appmsg(tmp_path, monkeypatch, rows):
    """合成加密微信树：rows 为 [(local_id, ts, raw_xml)] 的 49 类型消息。"""
    wx = tmp_path / "xwechat_files"
    build_shard(wx, ACCT, "message_0.db",
                {CHAT: [(lid, messages.TYPE_APPMSG, 1, ts, raw, 0)
                        for lid, ts, raw in rows]}, [CHAT])
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    keys.save_cached_hex(private.bare_wxid(ACCT), PW.encode().hex())
    return wx


@pytest.fixture(autouse=True)
def _never_touch_real_home(monkeypatch, tmp_path):
    """红线（同 `tests/test_purge.py` 的 autouse fixture）：**每一个**测试都不得指向真实数据。

    `store.DB_PATH` 必须单独 patch：它是 `private.HOME_DIR / "index.db"`，在**导入时**就绑定了，
    只 patch `private.HOME_DIR` 对它无效——而 `store.open()` 走的就是它。本文件里
    `run_export` / `store.open()` 这类调用会因此落到真实的 `~/.agent-wechat/index.db` 上。
    """
    from agent_wechat import store
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    # 断言查的是**结果**，不是「patch 了哪些常量」——漏 patch 的那一刻就要当场红
    assert store.DB_PATH.is_relative_to(tmp_path)
    assert exclusions.path().is_relative_to(tmp_path)
    yield


def test_path_is_call_time_and_follows_home_dir():
    """重定向 HOME_DIR 之后路径必须跟着走——import 时绑定值的常量会让红线 fixture 静默失效。"""
    before = exclusions.path()
    assert before.parent == private.HOME_DIR
    assert exclusions.path().name == "exclusions.db"


def test_add_is_idempotent_and_count_matches(tmp_path):
    import sqlite3
    con = sqlite3.connect(str(tmp_path / "x.db"))
    con.execute("ATTACH DATABASE ? AS exclusions", (str(tmp_path / "ex.db"),))
    con.executescript(exclusions.SCHEMA)
    rows = [("a|m1|message_0.db|1", "a", "m1"), ("a|m1|message_0.db|2", "a", "m1")]
    assert exclusions.add(con, rows) == 2, "第一次写 2 条新的"
    # 返回值是**本次真正新写入的条数**（与 `purge._write_tombstone` 同口径），不是入参长度：
    # 后者恒等于 len(rows)，去掉 `OR IGNORE` 也照样绿——那种断言钉不住它自称钉的幂等。
    assert exclusions.add(con, rows) == 0, "重复写入必须真正幂等（INSERT OR IGNORE）"
    assert exclusions.count(con) == 2
    assert [r[:3] for r in exclusions.by_chat(con)] == [("a", "m1", 2)]


def test_derived_columns_match_msg_key(tmp_path):
    """account / chat_md5 两列是 msg_key 的派生副本，存在的唯一凭据是它们不失真（spec §4）。"""
    import sqlite3
    con = sqlite3.connect(str(tmp_path / "x.db"))
    con.execute("ATTACH DATABASE ? AS exclusions", (str(tmp_path / "ex.db"),))
    con.executescript(exclusions.SCHEMA)
    exclusions.add(con, [("acct|deadbeef|message_3.db|77", "acct", "deadbeef")])
    key, acct, md5 = con.execute(
        "SELECT msg_key, account, chat_md5 FROM exclusions.excluded").fetchone()
    parts = key.split("|")
    assert acct == parts[0] and md5 == parts[1]


def test_remove_chat_is_exact_match_not_like(tmp_path):
    """删得准，靠的是等值而不是 LIKE——`_` 与 `%` 都是 LIKE 的通配符，而这里用等值更直接。"""
    import sqlite3
    con = sqlite3.connect(str(tmp_path / "x.db"))
    con.execute("ATTACH DATABASE ? AS exclusions", (str(tmp_path / "ex.db"),))
    con.executescript(exclusions.SCHEMA)
    exclusions.add(con, [("a_c|m1|message_0.db|1", "a_c", "m1"),
                         ("abc|m1|message_0.db|1", "abc", "m1")])
    assert exclusions.remove_chat(con, "a_c", "m1") == 1
    left = [r[0] for r in con.execute("SELECT account FROM exclusions.excluded")]
    assert left == ["abc"], f"`a_c` 的前缀误伤了别的账号：{left}"


def test_chat_ops_go_by_msg_key_prefix_not_the_derived_columns(tmp_path):
    """判据是 `msg_key` 前缀，不是 `account` / `chat_md5` 两个派生列（spec §5.6）。

    两列只有**忠实**（逐字等于 `msg_key` 的前两段）时才与前缀等价，而 §4 只是**要求**
    它们忠实——`store.delete_chat` / `store.chat_row_counts` 删/数同一件事走的都是前缀，
    撤销端换成派生列就成了同一件事的第二套判据。

    判别法：把谓词改回 `account=? AND chat_md5=?`，下面那行**派生列故意写错**的墓碑
    就既数不到、也删不掉（计数与删除必须一起改——只改一个，预览与实际删掉的条数分家）。
    """
    import sqlite3
    con = sqlite3.connect(str(tmp_path / "x.db"))
    con.execute("ATTACH DATABASE ? AS exclusions", (str(tmp_path / "ex.db"),))
    con.executescript(exclusions.SCHEMA)
    exclusions.add(con, [("a|m1|message_0.db|1", "别的账号", "别的md5"),   # 派生列失真
                         ("a|m2|message_0.db|1", "a", "m2")])
    assert exclusions.count_chat(con, "a", "m1") == 1
    assert exclusions.remove_chat(con, "a", "m1") == 1
    assert exclusions.count_chat(con, "a", "m1") == 0
    assert exclusions.count_chat(con, "a", "m2") == 1, "别的会话不该被前缀误伤"


def test_connect_attaches_and_creates_the_table(tmp_path):
    """`store.connect()` 之后，排除表必须在同一个连接上可见、且已建好。"""
    from agent_wechat import store
    con = store.connect(tmp_path / "index.db")
    try:
        assert con.execute(
            "SELECT count(*) FROM exclusions.excluded").fetchone()[0] == 0
        assert (tmp_path / "exclusions.db").exists(), "ATTACH 应当建出同目录的排除清单"
        assert con.execute("SELECT count(*) FROM main.sqlite_master "
                           "WHERE name IN ('excluded','idx_excluded_chat')").fetchone()[0] == 0
    finally:
        con.close()


def test_excluded_rows_are_never_written_but_watermark_still_advances(tmp_path, monkeypatch):
    """两条一起钉：① 被排除的行不写库；② **水位线照常推进**——跳过写、不跳过水位线，
    否则该会话的增量导出会卡在被排除的那一段反复重扫（spec §5.4 第 1 条）。"""
    from agent_wechat import store
    destroy_clock(monkeypatch, 50)
    con = store.connect()                      # 走 patch 过的 DB_PATH，不另开路径
    exclusions.add(con, [("a|aaaa|message_0.db|1|100", "a", "aaaa")])
    con.commit()
    rows = [{"msg_key": "a|aaaa|message_0.db|1|100", "account": "a", "chat_md5": "aaaa",
             "chat_id": "victim", "shard": "message_0.db", "local_id": 1, "server_id": 1,
             "ts": 100, "msg_type": 1, "sender_id": None, "sender_name": None,
             "is_self": 0, "content": "被排除的", "media_hint": None},
            {"msg_key": "a|aaaa|message_0.db|2|200", "account": "a", "chat_md5": "aaaa",
             "chat_id": "victim", "shard": "message_0.db", "local_id": 2, "server_id": 2,
             "ts": 200, "msg_type": 1, "sender_id": None, "sender_name": None,
             "is_self": 0, "content": "正常的", "media_hint": None}]
    skipped = store.upsert_batch(con, rows)
    assert skipped == 1
    assert con.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
    assert con.execute("SELECT count(*) FROM messages WHERE content='正常的'"
                       ).fetchone()[0] == 1
    wm = con.execute("SELECT max_local_id FROM watermark WHERE chat_md5='aaaa'").fetchone()[0]
    assert wm == 2, f"水位线必须推进到整批的 max，实际 {wm}"
    con.close()


def test_full_reimport_does_not_resurrect(tmp_path):
    """**「永久」这个承诺的判据本身**（spec §7 第 2 条）：删掉再全量重导，一条都不许回来。

    **必须走 `store.connect()` 而不是自开一个路径**：`run_export` 内部用的是 `store.open()`
    → `store.DB_PATH`。种墓碑种在另一个文件里的话，这条测试会「通过」而什么都没验到。
    """
    from agent_wechat import store
    from agent_wechat import export as export_mod
    con = store.connect()
    exclusions.add(con, [("a|aaaa|message_0.db|1", "a", "aaaa")])
    con.commit()
    con.close()
    # 用桩 reader 模拟「微信库里那条还在」
    row = {"msg_key": "a|aaaa|message_0.db|1", "account": "a", "chat_md5": "aaaa",
           "chat_id": "victim", "shard": "message_0.db", "local_id": 1, "server_id": 1,
           "ts": 100, "msg_type": 1, "sender_id": None, "sender_name": None,
           "is_self": 0, "content": "本该删掉的", "media_hint": None}
    class _R:
        def iter_all(self, **kw): yield [row], [], []
    n = export_mod.run_export("a", full=True, _reader_factory=lambda _a: _R()).rows
    assert n == 0, "被排除的行不许计入导出条数"
    con = store.connect()
    assert con.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
    con.close()


def test_watermark_advances_when_the_excluded_row_is_the_batch_max(tmp_path, monkeypatch):
    """**水位线走全量 rows 的判别性形状**：被排除的那条恰好是批内 max 时必须照样推进。

    为什么不能只靠上面那条（被排除的行 `local_id=1`、正常的是 `2`）：两种实现——水位线走
    全量 rows / 只走写入的 rows——在那里**同值**（都是 2），断言红不了。这里把 max 那条
    排掉之后，「只走写入的行」会停在 1，该会话的增量导出于是卡在被排除的那一段反复重扫
    （spec §5.4 第 1 条）。
    """
    from agent_wechat import store
    destroy_clock(monkeypatch, 50)
    con = store.connect()
    exclusions.add(con, [("a|aaaa|message_0.db|2|200", "a", "aaaa")])
    con.commit()
    rows = [{"msg_key": "a|aaaa|message_0.db|1|100", "account": "a", "chat_md5": "aaaa",
             "chat_id": "victim", "shard": "message_0.db", "local_id": 1, "server_id": 1,
             "ts": 100, "msg_type": 1, "sender_id": None, "sender_name": None,
             "is_self": 0, "content": "正常的", "media_hint": None},
            {"msg_key": "a|aaaa|message_0.db|2|200", "account": "a", "chat_md5": "aaaa",
             "chat_id": "victim", "shard": "message_0.db", "local_id": 2, "server_id": 2,
             "ts": 200, "msg_type": 1, "sender_id": None, "sender_name": None,
             "is_self": 0, "content": "被排除的", "media_hint": None}]
    assert store.upsert_batch(con, rows) == 1
    wm = con.execute("SELECT max_local_id FROM watermark WHERE chat_md5='aaaa'").fetchone()[0]
    assert wm == 2, f"水位线必须越过被排除的那条推进到整批的 max，实际 {wm}"
    con.close()


def test_tombstone_committed_mid_export_still_blocks_later_batches(tmp_path):
    """**并发**（spec §5.4、计划的 Review Focus 第 1 条）：导出**跑到一半**时另一个进程
    （`purge --chat`）才提交墓碑，后面那批仍不许被写回去。

    判别性：判据一旦被写成「整次运行只加载一次集合」（那正是被 §5.4 否掉的初版），
    这条会红——第 1 批时清单还是空的。判据必须**每批现查**、且与写同事务。
    中间那步故意走**另一条连接**（同进程，等价于另一个进程），模拟提交真实发生。
    """
    from agent_wechat import store
    from agent_wechat import export as export_mod

    def _row(local_id: int, content: str) -> dict:
        return {"msg_key": f"a|aaaa|message_0.db|{local_id}", "account": "a",
                "chat_md5": "aaaa", "chat_id": "victim", "shard": "message_0.db",
                "local_id": local_id, "server_id": local_id, "ts": local_id * 100,
                "msg_type": 1, "sender_id": None, "sender_name": None, "is_self": 0,
                "content": content, "media_hint": None}

    doomed = _row(2, "本该删掉的")

    class _R:
        def iter_all(self, **kw):
            yield [_row(1, "正常的")], [], []
            con = store.connect()            # ← 导出进行中，另一个写者提交墓碑
            exclusions.add(con, [(doomed["msg_key"], "a", "aaaa")])
            con.commit()
            con.close()
            yield [doomed], [], []

    n = export_mod.run_export("a", full=True, _reader_factory=lambda _a: _R()).rows
    assert n == 1, "第 2 批在被挡下之前就写进去了（陈旧集合）"
    con = store.connect()
    assert [r[0] for r in con.execute("SELECT content FROM messages")] == ["正常的"]
    con.close()


def test_msg_parts_and_media_refs_intercepts(tmp_path, monkeypatch):
    """另外两处出口（spec §5.4 第 2、3 条）：`appmsg rebuild` 与 `media rebuild-refs`
    都是**全量重扫微信库**，被排除的 `msg_key` 一条都不许落回这两张表。

    与 `upsert_batch` 分开钉：三处各写各的 `keep`，改坏一处不会连带另两处变红。
    """
    from agent_wechat import store
    destroy_clock(monkeypatch, 101)
    con = store.connect()
    exclusions.add(con, [("a|aaaa|message_0.db|1|101", "a", "aaaa")])
    con.commit()
    parts = [("a|aaaa|message_0.db|1|101", 57, None, None, b"<excluded/>"),
             ("a|aaaa|message_0.db|2|102", 57, None, None, b"<kept/>")]
    refs = [("a|aaaa|message_0.db|1|101", "image", "f" * 32, None),
            ("a|aaaa|message_0.db|2|102", "video", "d" * 32, None)]
    assert store.upsert_msg_parts(con, parts) == 1
    assert store.upsert_media_refs(con, refs) == 1
    # 数用**不 join messages 的那两个入口**（`count_msg_parts` / `count_media_refs`）：
    # 它们才是核查的判据，而这里根本没有 messages 行可 join。
    assert store.count_msg_parts(con, "a") == 1
    assert store.count_media_refs(con, "a") == 1
    assert [r[0] for r in con.execute(
        "SELECT substr(msg_key, -1) FROM msg_parts")] == ["2"], "被排除的那条落库了"
    assert [r[0] for r in con.execute(
        "SELECT substr(msg_key, -1) FROM media_refs")] == ["2"], "被排除的那条落库了"
    con.close()


@pytest.mark.parametrize("name,table", [
    ("upsert_batch", "messages"),
    ("upsert_media_refs", "media_refs"),
    ("upsert_msg_parts", "msg_parts"),
])
def test_write_entry_points_read_exclusions_inside_the_write_transaction(name, table,
                                                                        tmp_path, monkeypatch):
    """**三个写入口的排除判据都必须在写事务里读**（spec §5.4「判据与写入同事务」）。

    钉的是**后果**，不是「有没有那句 BEGIN」——光有 BEGIN 也不够：判据若读在 BEGIN 之前，
    窗口照样存在。构造：在 `_filter_excluded` **返回之后**、本函数写库之前，让**另一条连接**
    （同进程，等价于另一个进程里的 `purge --chat`）把窗口里会发生的事做一遍
    （阶段 1 写墓碑、阶段 2 删数据），`busy_timeout=0` 让它立刻报错而非挂 5 秒。

    - 修好之后：本连接此刻已持写锁，那个写者**进不来**（实测 main 与 ATTACH 的 exclusions
      两边都报 `database is locked`），窗口不存在 ⇒ 本批照常写入（没有墓碑）;
    - 丢掉事务保护（这三个函数里**任一处**）：墓碑当场提交成功，随后的写把已删的行写回去，
      而此后**没有任何东西会清它**（永久复活）⇒ 两条断言都红：
      `blocked` 为假、`表 ⋈ excluded` 计数为 1。

    `upsert_batch` 那句 BEGIN IMMEDIATE 是既有代码——它在本次修复前**没有任何测试**
    （删掉它全套照样绿），这条把它一并护住。
    """
    import sqlite3
    from agent_wechat import store

    key = "a|aaaa|message_0.db|1"
    msg = {"msg_key": key, "account": "a", "chat_md5": "aaaa", "chat_id": "victim",
           "shard": "message_0.db", "local_id": 1, "server_id": 1, "ts": 100,
           "msg_type": 1, "sender_id": None, "sender_name": None, "is_self": 0,
           "content": "本该删掉的", "media_hint": None}
    calls = {
        "upsert_batch": lambda con: store.upsert_batch(con, [msg]),
        "upsert_media_refs": lambda con: store.upsert_media_refs(
            con, [(key, "image", "f" * 32, None)]),
        "upsert_msg_parts": lambda con: store.upsert_msg_parts(
            con, [(key, 57, None, None, b"<x/>")]),
    }

    real = store._filter_excluded
    seen: dict = {}

    def purge_in_the_window(con, keys):
        out = real(con, keys)                 # ← 判据在这里读完，窗口从这里开始
        other = None
        try:
            other = store.connect()
            other.execute("PRAGMA busy_timeout=0")
            exclusions.add(other, [(key, "a", "aaaa")])           # 阶段 1：墓碑
            other.execute(f"DELETE FROM {table} WHERE msg_key=?", (key,))   # 阶段 2：删
            other.commit()
            seen["blocked"] = False
        except sqlite3.OperationalError as e:
            # `store.connect()` 自己在被锁时也会抛——那同样是「写者进不来」，一并算挡住。
            seen["blocked"] = "locked" in str(e)
        finally:
            if other is not None:
                other.rollback()
                other.close()
        return out

    monkeypatch.setattr(store, "_filter_excluded", purge_in_the_window)
    with store.open() as con:
        assert calls[name](con) == 0, "没有墓碑提交成功，这一批本来就该照常写入"
    with store.open() as con:
        resurrected = con.execute(
            f"SELECT count(*) FROM {table} t JOIN exclusions.excluded e "
            "ON e.msg_key = t.msg_key").fetchone()[0]
        assert resurrected == 0, \
            f"{name}：墓碑已提交而那一行还在——已删的行被写回来了（永久复活）"
        assert seen.get("blocked"), \
            f"{name}：另一个写者没被挡住——判据读在写事务之外，窗口存在"


def test_appmsg_rebuild_reports_rows_actually_written(tmp_path, monkeypatch):
    """**I-3**：`parts` 报**实际落库**的条数，不许把被墓碑挡下的算进去。

    回调与返回值的口径必须一致，否则 CLI 会印「完成：本轮写入 msg_parts N 条」而实际一条没写
    ——同一份交付里另两处（`run_export` / `media_rebuild_refs` 的返回值）早已是落库口径，
    所以这是不一致，不是设计选择。

    **判别性**：把返回值改回缓冲计数（`return {"parts": parts, …}`）即红。
    """
    from agent_wechat import store

    raw = "<msg><appmsg><title>标题</title><type>5</type></appmsg></msg>"
    _wx_appmsg(tmp_path, monkeypatch, [(1, 100, raw)])
    md5 = messages.chat_md5(CHAT)
    key = messages.row_key(ACCT, md5, "message_0.db", 1, 100)
    with store.open() as con:                     # 先落墓碑：这批载荷整批都该被挡下
        exclusions.add(con, [(key, ACCT, md5)])
    res = usecases.appmsg_rebuild_parts(account=ACCT)
    assert res["skipped"] == 1, f"前提：那条载荷应当被墓碑挡下：{res}"
    assert res["parts"] == 0, f"落库 0 条就得报 0：{res}"
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM msg_parts").fetchone()[0] == 0, \
            "前提：确实一行都没落库"


def test_appmsg_rebuild_progress_reports_written_rows(tmp_path, monkeypatch):
    """进度回调报的也是**实际落库**的数——与返回值、另两处（`run_export` /
    `media_rebuild_refs`）同口径。

    钉的是两件事：① 回调那一刻报的是**落库**数、不是缓冲数（报缓冲数会让进度条一路虚高，
    与完成行对不上）；② 它是**累计值**、不是增量（增量会让进度条往回跳）。

    它**不**钉「最后一格等于完成行」——`flush` 只在**批满**时调 `progress`，循环末尾那次
    `flush(False)` 不调，所以最后一格天然小于完成行（终审建议的断言就是这么错的：实测在
    **正确**的代码上也失败）。

    **判别性**：`progress(parts)` → `[2, 4]`；改成增量 → `[1, 2]`。两者都红。
    """
    from agent_wechat import store
    destroy_clock(monkeypatch, 101)    # 第一条的 create_time
    monkeypatch.setattr(store, "BATCH", 2)          # 攒满 2 条即 flush，好让回调跑起来
    rows = [(i, 100 + i, f"<msg><appmsg><title>t{i}</title><type>5</type></appmsg></msg>")
            for i in (1, 2, 3, 4, 5)]
    _wx_appmsg(tmp_path, monkeypatch, rows)
    md5 = messages.chat_md5(CHAT)
    keys_ = [messages.row_key(ACCT, md5, "message_0.db", lid, ts) for lid, ts, _ in rows]
    with store.open() as con:               # 挡住第一条：那一批就是「缓冲 2 − 落库 1」
        exclusions.add(con, [(keys_[0], ACCT, md5)])
    seen: list[int] = []
    res = usecases.appmsg_rebuild_parts(account=ACCT, progress=seen.append)
    # 两次回调：第 1 批后落库 1（2 缓冲 − 1 被挡）、第 2 批后落库 3（4 − 1）。
    assert seen == [1, 3], (
        f"两次回调都该报**累计**落库数（第 1 批 2−1=1，第 2 批 4−1=3）——"
        f"报缓冲数会得到 [2, 4]、报增量会得到 [1, 2]：{seen}")
    assert (res["parts"], res["skipped"]) == (4, 1), res


def test_parts_write_after_the_temp_table_write_is_still_locked(tmp_path, monkeypatch):
    """`appmsg_rebuild_parts` 的**真实形态**：它先写 TEMP 表（sid_map）、再写 msg_parts。

    上面那条参数化测试用的是干净的连接（自动提交），所以 `upsert_msg_parts` 里那句
    `if not con.in_transaction: BEGIN IMMEDIATE` 能触发。本形态**不能**：TEMP 写会先开出
    一个 **deferred** 事务——`con.in_transaction` 为真（实测 True），而主库写锁还没拿到
    （实测：此刻另一个连接**可以**提交墓碑）。于是判据的读与随后的写之间照样有窗口，
    这个洞只能由**调用方**堵：`appmsg_rebuild_parts` 是这次写入的事务 owner
    （commit 在 `store.open()` 出口），它在入口把事务开成 IMMEDIATE。

    判别性：删掉 `usecases.appmsg_rebuild_parts` 入口那句 `BEGIN IMMEDIATE`，本测试红
    （实测：墓碑提交成功、`msg_parts` 里那行载荷被写回来）。
    """
    import sqlite3
    from agent_wechat import store

    raw = "<msg><appmsg><title>标题</title><type>5</type></appmsg></msg>"
    _wx_appmsg(tmp_path, monkeypatch, [(1, 100, raw)])
    md5 = messages.chat_md5(CHAT)
    key = messages.row_key(ACCT, md5, "message_0.db", 1, 100)

    real = store._filter_excluded
    seen: dict = {}

    def purge_in_the_window(con, keys):
        out = real(con, keys)
        other = None
        try:
            other = store.connect()
            other.execute("PRAGMA busy_timeout=0")
            exclusions.add(other, [(key, ACCT, md5)])          # 阶段 1：墓碑
            other.execute("DELETE FROM msg_parts WHERE msg_key=?", (key,))   # 阶段 2：删
            other.commit()
            seen["blocked"] = False
        except sqlite3.OperationalError as e:
            seen["blocked"] = "locked" in str(e)
        finally:
            if other is not None:
                other.rollback()
                other.close()
        return out

    monkeypatch.setattr(store, "_filter_excluded", purge_in_the_window)
    res = usecases.appmsg_rebuild_parts(account=ACCT)
    # `parts == 1` 在这里**不是**「多报」：本测试挡住的正是那次墓碑写入，所以这一批
    # `skipped == 0`、那一条载荷真的落库了（`parts` 自终审 I-3 起是**实际落库**数，
    # 见 `test_appmsg_rebuild_reports_rows_actually_written`）。两句一起断言，把
    # 「1 条缓冲 = 1 条落库」钉死——只写 `parts == 1` 的话，一个恒报缓冲数的实现照样过。
    assert res["parts"] == 1 and res["skipped"] == 0, f"夹具没走到写入那一步：{res}"
    with store.open() as con:
        resurrected = con.execute(
            "SELECT count(*) FROM msg_parts t JOIN exclusions.excluded e "
            "ON e.msg_key = t.msg_key").fetchone()[0]
        assert resurrected == 0, "墓碑已提交而载荷还在——appmsg 原始载荷被写回来了（永久复活）"
        assert seen.get("blocked"), \
            "appmsg rebuild 的入口没把事务开成 IMMEDIATE——判据读在写事务之外，窗口存在"


# ---------------------------------------------------------------- 只有排除清单坏了

def _healthy_index(tmp_path, monkeypatch):
    """两个库都好的起点：导出过一轮。"""
    from agent_wechat import export
    _wx_appmsg(tmp_path, monkeypatch, [(1, 1700000001, "<msg><appmsg><title>t</title>"
                                                       "<type>5</type></appmsg></msg>")])
    export.run_export(ACCT)


def _corrupt_exclusions(how: str = "whole_file"):
    """把清单弄坏。`data_pages`：文件头、结构与各表的根页都好，只有数据页是零——打开那几步
    看不出来，查到它才报错；`empty`：0 字节（建到一半被杀），只读入口不建表。"""
    p = exclusions.path()
    if how == "data_pages":
        with exclusions.standalone(create=True) as con:
            exclusions.add(con, [(f"{ACCT}|{i:032x}|message_0.db|1|1", ACCT, f"{i:032x}")
                                 for i in range(3000)])
            con.commit()
            size = con.execute("PRAGMA exclusions.page_size").fetchone()[0]
            keep = {1, *(r[0] for r in con.execute("SELECT rootpage FROM exclusions.sqlite_master"))}
            con.execute("PRAGMA exclusions.wal_checkpoint(TRUNCATE)")
        raw = p.read_bytes()
        broken = b"".join(raw[i:i + size] if i // size + 1 in keep else bytes(size)
                          for i in range(0, len(raw), size))
    else:
        broken = b"" if how == "empty" else b"not a database" * 200
    for suf in ("-wal", "-shm", "-journal"):
        p.with_name("exclusions.db" + suf).unlink(missing_ok=True)
    p.write_bytes(broken)


def _doctor_problems(monkeypatch) -> list[str]:
    from agent_wechat import account as account_mod
    from agent_wechat import sync
    fake = account_mod.AccountStatus(running=True, current=ACCT, accounts=[ACCT], pid=1)
    monkeypatch.setattr(sync.account_mod, "status", lambda: fake)
    return sync.diagnose(ACCT)["problems"]


def _uses_of_the_index():
    from agent_wechat import export, search, store

    def writable():
        with store.open():
            pass

    def readonly():
        with store.reading():
            pass

    return {"writable": writable, "readonly": readonly,
            "export": lambda: export.run_export(ACCT, full=True),
            "search": lambda: search.search("分享", account=ACCT)}


@pytest.mark.parametrize("use,how", [
    ("writable", "whole_file"), ("readonly", "whole_file"),
    ("export", "whole_file"), ("export", "data_pages"),
    ("search", "whole_file"), ("search", "data_pages"), ("search", "empty"),
])
def test_a_corrupt_exclusions_db_is_named_and_never_blamed_on_the_index(tmp_path, monkeypatch,
                                                                        use, how):
    from agent_wechat import errors
    _healthy_index(tmp_path, monkeypatch)
    _corrupt_exclusions(how)
    with pytest.raises(errors.IndexUnavailable) as ei:
        _uses_of_the_index()[use]()
    assert str(ei.value).startswith("排除清单不可用：")
    assert "purge --index" not in ei.value.hint and "先别删它" in ei.value.hint


@pytest.mark.parametrize("how", ["whole_file", "data_pages"])
@pytest.mark.parametrize("index_there", [True, False], ids=["with_index", "without_index"])
@pytest.mark.parametrize("extra", [[], ["--yes"], ["--undo"], ["--undo", "--yes"]],
                         ids=["preview", "yes", "undo", "undo_yes"])
def test_purge_chat_names_the_corrupt_exclusions_db(tmp_path, monkeypatch, capsys, how, index_there,
                                                    extra):
    """用过销毁的人最先在 `purge --chat` 上撞见它：不许叫人查 index.db、更不许引到 `purge --index`。"""
    from agent_wechat import cli, store
    from agent_wechat.usecases import _core
    _healthy_index(tmp_path, monkeypatch)
    monkeypatch.setattr(_core.ChatContext, "resolve", lambda self, contact, **k: CHAT)
    _corrupt_exclusions(how)
    if not index_there:
        store.DB_PATH.unlink()
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", CHAT, "--account", ACCT, *extra])
    err = capsys.readouterr().err
    assert ei.value.code == 1 and "排除清单" in err and "先别删它" in err, err
    assert "purge --index" not in err and "index.db" not in err, err


def test_purge_chat_steps_name_the_corrupt_exclusions_db(tmp_path, monkeypatch):
    """目标解析之后清单才坏：出计划与核查两步说的也是它。"""
    from agent_wechat import errors, purge
    _healthy_index(tmp_path, monkeypatch)
    targets = [{"account": ACCT, "chat_id": CHAT}]
    plan = purge.plan_chat(targets)
    _corrupt_exclusions("data_pages")
    for step in (lambda: purge.plan_chat(targets), lambda: purge.execute_chat(plan),
                 lambda: purge.verify_chat(plan)):
        with pytest.raises(errors.PurgeRefused) as ei:
            step()
        assert "排除清单" in str(ei.value) and "purge --index" not in ei.value.hint, ei.value


def test_a_corrupt_index_is_not_blamed_on_the_exclusions(tmp_path, monkeypatch):
    from agent_wechat import errors, store
    _healthy_index(tmp_path, monkeypatch)
    for suf in ("-wal", "-shm"):
        store.DB_PATH.with_name("index.db" + suf).unlink(missing_ok=True)
    store.DB_PATH.write_bytes(b"not a database" * 200)
    for use in ("writable", "readonly"):
        with pytest.raises(errors.IndexUnavailable) as ei:
            _uses_of_the_index()[use]()
        assert "排除清单" not in str(ei.value) and "purge --index" in ei.value.hint, use


def test_a_locked_exclusions_db_says_retry_not_corrupt(tmp_path, monkeypatch):
    import sqlite3

    from agent_wechat import errors, store
    _healthy_index(tmp_path, monkeypatch)
    real = sqlite3.connect
    monkeypatch.setattr(store.sqlite3, "connect",
                        lambda *a, **kw: real(*a, **{**kw, "timeout": 0.1}))
    holder = real(exclusions.path())
    try:
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("UPDATE excluded SET excluded_at = excluded_at")
        holder.execute("CREATE TABLE held (x)")
        with pytest.raises(errors.IndexUnavailable) as ei:
            _uses_of_the_index()["writable"]()
    finally:
        holder.close()
    assert str(ei.value).startswith("排除清单不可用：") and "稍后重试" in ei.value.hint
    assert "损坏" not in ei.value.hint


def test_doctor_names_an_unreadable_exclusions_db(tmp_path, monkeypatch):
    _healthy_index(tmp_path, monkeypatch)
    assert not any("排除清单" in p for p in _doctor_problems(monkeypatch))     # 正对照
    _corrupt_exclusions()
    assert any(p.startswith("排除清单读不出来：") for p in _doctor_problems(monkeypatch))
