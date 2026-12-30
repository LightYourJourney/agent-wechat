"""第五轮全量审查的回归用例（数据目录/purge 闸门、排除清单独立连接、文件族 journal、
DENY 展示名、日志与锁的权限/不跟随链接、回填分批提交、语音 NULL 时间、派生退化会话、
空账号向量、只读查询优化）。全部合成数据。"""
from __future__ import annotations

import hashlib
import os
import pathlib
import sqlite3

import pytest
import sqlite_vec

from agent_wechat import (derived, errors, exclusions, keys, media, messages, private, purge,
                          search, shard_hints, store, sync, tasks, usecases, vector)
from agent_wechat.usecases import _core
from agent_wechat.scope import ReadScope
from test_reader_export_pipeline import PW, build_shard, enc_db
from helpers import acct_root

ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_friend01"
BLOCKED = "wxid_blocked"


def _container(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    bundle.mkdir(exist_ok=True)
    monkeypatch.setattr(private, "CONTAINER_DATA", bundle / "Data")
    return bundle


# ================================================================ 1. 标记与 purge --all

@pytest.mark.parametrize("kind", ["dir", "symlink"])
def test_home_gate_requires_a_real_regular_file_marker(tmp_path, monkeypatch, kind):
    home = tmp_path / "home"
    home.mkdir()
    marker = home / "passphrase.json"
    if kind == "dir":
        marker.mkdir()
    else:
        target = tmp_path / "outside.json"
        target.write_text("{}")
        marker.symlink_to(target)
    monkeypatch.setattr(private, "HOME_DIR", home)
    with pytest.raises(errors.PrivateArtifactRefused, match="不是本工具"):
        private.ensure_home_dirs()


@pytest.mark.parametrize("kind", ["dir", "symlink"])
def test_purge_all_requires_a_real_regular_file_marker(tmp_path, monkeypatch, kind):
    home = tmp_path / "home"
    home.mkdir()
    (home / "media").mkdir()
    marker = home / "index.db"
    if kind == "dir":
        marker.mkdir()
    else:
        target = tmp_path / "outside.db"
        target.write_text("x")
        marker.symlink_to(target)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    monkeypatch.setattr(tasks, "TASKS_FILE", home / "tasks.json")
    with pytest.raises(errors.PurgeRefused, match="看起来不是数据目录"):
        purge.plan(frozenset(), all_=True)


# ================================================================ 2. exclusions.standalone 安全边界

def test_standalone_rejects_symlinked_exclusions_and_leaves_target(tmp_path, monkeypatch):
    _container(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    (home / "index.db").write_bytes(b"")
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    target = tmp_path / "external.db"
    con = sqlite3.connect(target)
    con.execute("CREATE TABLE t (x)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    con.close()
    before = target.read_bytes()
    (home / "exclusions.db").symlink_to(target)
    with pytest.raises(errors.PrivateArtifactRefused, match="符号链接"):
        with exclusions.standalone(store.DB_PATH, readonly=True):
            pass
    assert target.read_bytes() == before


def test_standalone_refuses_container_path_fail_closed(tmp_path, monkeypatch):
    bundle = _container(tmp_path, monkeypatch)
    home = bundle / "home"        # bundle 的子树 = 容器内
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    with pytest.raises(errors.PrivateArtifactRefused):
        with exclusions.standalone(store.DB_PATH, readonly=True):
            pass


def test_standalone_readonly_cannot_write_or_modify_file(tmp_path, monkeypatch):
    _container(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    with store.open() as con:
        exclusions.add(con, [("a|aaaa|message_0.db|1", "a", "aaaa")])
    p = home / "exclusions.db"
    before = p.read_bytes()
    with exclusions.standalone(store.DB_PATH, readonly=True) as con:
        assert exclusions.count(con) == 1
        with pytest.raises(sqlite3.OperationalError):
            con.execute("DELETE FROM exclusions.excluded")
    assert p.read_bytes() == before, "只读调用不得修改清单文件"


# ================================================================ 3. 文件族 -journal

def test_db_file_families_include_journal_and_purge_plan_knows_them(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "passphrase.json").write_text("{}")
    (home / "index.db").write_bytes(b"")
    (home / "index.db-journal").write_bytes(b"journal")
    (home / "exclusions.db").write_bytes(b"")
    (home / "exclusions.db-journal").write_bytes(b"journal")
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    assert store.db_paths()[-1] == home / "index.db-journal"
    assert store.exclusions_db_paths()[-1] == home / "exclusions.db-journal"
    plan = purge.plan(frozenset(), all_=True)
    items = {i.artifact.path for i in plan.items}
    loose = {e.path for e in plan.loose}
    for p in (home / "index.db-journal", home / "exclusions.db-journal"):
        assert p in items and p not in loose
    assert [i.artifact.path for i in purge.plan(frozenset({"index"})).items].count(
        home / "index.db-journal") == 1


# ================================================================ 4. DENY 解析不泄露规范 username

class _DenyReader:
    def resolve_one(self, contact, *, prefer_exact=True):
        mapping = {"张三": "wxid_testacct01", "同事1": "wxid_testacct01",
                   "ZHANGSAN": "ZhangSan"}
        return mapping.get(contact), []


def test_resolve_deny_hides_display_hits_but_keeps_explicit_username():
    ctx = object.__new__(_core.ChatContext)
    ctx.account = ACCT
    ctx._reader = _DenyReader()
    ctx.scope = ReadScope(("wxid_testacct01",))
    with pytest.raises(errors.ContactNotFound) as ei:
        ctx.resolve("张三")
    assert "wxid_testacct01" not in str(ei.value)
    # 显式输入（忽略大小写）等于规范 username 算点名：`named_ok` 时照常返回，否则拒读
    ctx.scope = ReadScope(("ZhangSan",))
    assert ctx.resolve("ZHANGSAN", named_ok=True) == "ZhangSan"
    # 拒读的回显用用户原样输入，不是解析出的规范 username
    with pytest.raises(errors.ScopeDenied) as ei:
        ctx.resolve("ZHANGSAN")
    assert "ZHANGSAN" in str(ei.value) and "ZhangSan" not in str(ei.value)


# ================================================================ 5. 日志 / 锁：O_NOFOLLOW + 0600

def test_open_append_private_tightens_existing_file_and_rejects_symlink(tmp_path, monkeypatch):
    _container(tmp_path, monkeypatch)
    p = tmp_path / "log.jsonl"
    p.write_text("old\n")
    p.chmod(0o644)
    with private.open_append_private(p) as f:
        f.write("new\n")
    assert p.stat().st_mode & 0o777 == 0o600
    assert p.read_text() == "old\nnew\n"
    target = tmp_path / "victim"
    target.write_text("keep")
    link = tmp_path / "link.log"
    link.symlink_to(target)
    with pytest.raises(errors.PrivateArtifactRefused):
        private.open_append_private(link)
    assert target.read_text() == "keep"


def test_sync_log_tightens_mode_and_refuses_non_container_symlink(tmp_path, monkeypatch):
    _container(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    (home / "passphrase.json").write_text("{}")
    monkeypatch.setattr(private, "HOME_DIR", home)
    log = home / "sync.log"
    log.write_text("")
    log.chmod(0o644)
    sync._append_log({"status": "ok"})
    assert log.stat().st_mode & 0o777 == 0o600
    target = tmp_path / "external.log"
    target.write_text("keep")
    log.unlink()
    log.symlink_to(target)
    sync._append_log({"status": "should-not-write"})
    assert target.read_text() == "keep"


def test_lock_files_refuse_non_container_symlinks(tmp_path, monkeypatch):
    _container(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    (home / "passphrase.json").write_text("{}")
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(tasks, "TASKS_FILE", home / "tasks.json")
    target = tmp_path / "external.lock"
    target.write_text("keep")
    cases = [
        ("sync.lock", sync._sync_lock, errors.PrivateArtifactRefused),
        ("tasks.json.lock", tasks._file_lock, errors.PrivateArtifactRefused),
        ("derived.lock", derived._lock, errors.PrivateArtifactRefused),
        ("vector_build.lock", vector._build_lock, errors.PrivateArtifactRefused),
        ("shard_hints.json.lock", shard_hints._file_lock, errors.PrivateArtifactRefused),
    ]
    for name, cm, exc in cases:
        link = home / name
        link.symlink_to(target)
        try:
            with pytest.raises(exc):
                with cm():
                    pass
            assert target.read_text() == "keep", name
        finally:
            link.unlink(missing_ok=True)


# ================================================================ 6. media_rebuild_refs 分批提交

def test_media_rebuild_refs_commits_each_batch(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    with store.open():
        pass
    wx = tmp_path / "xwechat_files"
    ds = wx / ACCT / "db_storage"
    enc_db(ds / "session" / "session.db", {
        "SessionTable": ("CREATE TABLE SessionTable (username TEXT)", [(CHAT,)])})
    enc_db(ds / "contact" / "contact.db", {
        "name2id": ("CREATE TABLE name2id (username TEXT)", [(CHAT,)]),
        "contact": ("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
                    "nick_name TEXT, delete_flag INTEGER)",
                    [(CHAT, None, "好友", None, None)]),
        "chat_room": ("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, "
                      "owner TEXT, ext_buffer BLOB)", [])})
    fk1, fk2 = "f" * 32, "e" * 32
    build_shard(wx, ACCT, "message_0.db", {CHAT: [
        (1, messages.TYPE_IMAGE, 1, 100, f'<msg><img md5="{fk1}"/></msg>', 0,
         None, 1)]}, [CHAT])
    build_shard(wx, ACCT, "message_1.db", {CHAT: [
        (2, messages.TYPE_IMAGE, 1, 101, f'<msg><img md5="{fk2}"/></msg>', 0,
         None, 2)]}, [CHAT])
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    keys.save_cached_hex(private.bare_wxid(ACCT), PW.encode().hex())
    monkeypatch.setattr(store, "BATCH", 20_000)
    observed: list[int] = []

    def probe(_n):
        other = sqlite3.connect(store.DB_PATH, timeout=0.5)
        try:
            other.execute("BEGIN IMMEDIATE")
            observed.append(other.execute("SELECT count(*) FROM media_refs").fetchone()[0])
            other.rollback()
        finally:
            other.close()

    assert usecases.media_rebuild_refs(ACCT, progress=probe) == 2
    assert observed == [1, 2], "每批提交后其他写者应立刻能拿写锁并看见已提交行"


# ================================================================ 7. 语音 NULL create_time

def test_voice_null_create_time_is_normalized_to_zero(tmp_path, monkeypatch):
    import test_media as tm
    root, account = tm.make_tree(tmp_path, monkeypatch)
    cm = hashlib.md5(b"chatA@chatroom").hexdigest()
    tm._voice_fixture(account, [(1, None, 7, b"\x02#!SILK_V3" + b"\x00" * 16)])
    tm._passthrough_open_db(monkeypatch)
    monkeypatch.setattr(media, "_PILK", None)
    mon = media.month_of(0)              # UTC 以西是 1969-12：月份随本机时区，不写死
    assert media.month_of(None) == mon
    assert media.voice_body_keys(account) == frozenset({(cm, 7, 0)})
    out = tmp_path / "out"
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["voice"], out_dir=out,
                             months=[mon])
    assert rep.voice.raw_only == 1 and rep.voice.failed == 0
    p = acct_root(out, account) / cm / "voice" / mon / "0_7.slk"
    assert p.exists()
    assert media.exported_path(out, account=account, chat_md5=cm, kind="voice", ts=None, local_id=7) == p


# ================================================================ 8. derived 退化会话过滤

def test_derived_chat_filter_includes_degraded_id(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    cm = messages.chat_md5(CHAT)
    degraded = messages.degraded_chat_id(cm)
    rows = [
        messages.make_row(account=ACCT, chat_md5=cm, chat_id=CHAT,
                          shard="message_0.db", local_id=1, ts=100, msg_type=3,
                          sender_id=None, sender_name=None, is_self=0,
                          content="[图片]", media_hint="image"),
        messages.make_row(account=ACCT, chat_md5=cm, chat_id=degraded,
                          shard="message_0.db", local_id=2, ts=101, msg_type=3,
                          sender_id=None, sender_name=None, is_self=0,
                          content="[图片]", media_hint="image"),
    ]
    with store.open() as con:
        store.upsert_batch(con, [rows[0]])
        # 另一形态直接落库：真实索引里同一 chat_md5 可以同时留真名与退化 id 两种行
        # （`upsert_batch` 会把后到的退化行自愈成真名，这里绕过写入侧的自愈）。
        cols = ", ".join(messages.ROW_COLUMNS)
        vals = ", ".join(f":{c}" for c in messages.ROW_COLUMNS)
        con.execute(f"INSERT INTO messages ({cols}, exported_at) VALUES ({vals}, 0)", rows[1])
        for r in rows:
            derived._insert(con, row=r, kind="ocr", text="识别", engine="fake",
                            version="1", source=None, quality=None, now=1)
        con.commit()
    with store.open() as con:
        got = derived._candidates(con, ACCT, CHAT, {"ocr"}, 10, force=True)
        assert {r["chat_id"] for r in got} == {CHAT, degraded}
        got2 = derived._candidates(con, ACCT, degraded, {"ocr"}, 10, force=True)
        assert {r["chat_id"] for r in got2} == {CHAT, degraded}
    assert derived.list_derived(ACCT, chat=CHAT)["total"] == 2


# ================================================================ 9. 空账号 purge 不写幽灵向量状态

def test_delete_chat_with_empty_account_skips_vector_state(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    with store.open() as con:
        con.enable_load_extension(True)
        sqlite_vec.load(con)
        con.enable_load_extension(False)
        con.executescript(store.VECTOR_SCHEMA)
        con.execute("INSERT INTO vector_state(account, token, vectors) VALUES('real', 'tok', 1)")
        con.commit()
        store.delete_chat(con, account="", chat_id=CHAT)
        con.commit()
        assert con.execute("SELECT count(*) FROM vector_state WHERE account=''").fetchone()[0] == 0
        assert con.execute("SELECT token FROM vector_state WHERE account='real'").fetchone()[0] == "tok"


def test_execute_chat_account_without_any_rows_does_not_drop_ann(tmp_path, monkeypatch):
    """被选账号在索引里对该会话一行都没有（只为删导出物）：不碰账号级向量产物（ADR-0004 之后
    不再有 `account=""` 的占位目标，判据改为「没删到向量」，见下一条）。"""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    calls: list[str] = []
    monkeypatch.setattr(vector, "drop_ann", lambda acct: calls.append(acct))
    with store.open():
        pass
    md5 = messages.chat_md5(CHAT)
    entry = purge.ChatEntry("acct_noindex", CHAT, md5,
                           {"messages": 0, "vectors": 0, "parts": 0, "refs": 0,
                            "display_names": 0},
                           0, acct_root(home / "media", "acct_noindex") / md5, False, 0)
    purge.execute_chat(purge.ChatPlan((entry,)))
    assert calls == []


def test_only_purging_a_chat_with_vectors_costs_the_account_its_ann(tmp_path, monkeypatch):
    """删掉近似索引，整个账号要重建一遍。只有图片、还没嵌入的会话没有向量可清，不该付这个代价。"""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    calls: list[str] = []
    monkeypatch.setattr(vector, "drop_ann", calls.append)
    embedded = "wxid_friend02"
    con = vector.connect()
    try:
        store.upsert_batch(con, [messages.make_row(
            account=ACCT, chat_md5=messages.chat_md5(chat), chat_id=chat, shard="message_0.db",
            local_id=1, ts=1700000001, msg_type=3, sender_id=None, sender_name=None, is_self=0,
            content="[图片]", media_hint=None) for chat in (CHAT, embedded)])
        con.execute(
            "INSERT INTO vec_messages(msg_rowid, embedding, acct_chat, account, ts, preview) "
            "SELECT id, ?, ?, ?, ts, NULL FROM messages WHERE chat_id=?",
            (sqlite_vec.serialize_float32([0.1] * store.VECTOR_DIM),
             messages.acct_chat(ACCT, messages.chat_md5(embedded)), ACCT, embedded))
        con.commit()
    finally:
        con.close()
    for chat, dropped in ((CHAT, []), (embedded, [ACCT])):
        plan = purge.plan_chat([{"account": ACCT, "chat_id": chat}])
        assert plan.entries[0].counts["messages"] == 1
        purge.execute_chat(plan)
        assert calls == dropped, chat


# ================================================================ 10. chat_index HOME 不可解析

def test_chat_index_wraps_unresolvable_home(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    a, b = tmp_path / "a", tmp_path / "b"
    a.symlink_to(b)
    b.symlink_to(a)
    monkeypatch.setattr(private, "HOME_DIR", a)
    with pytest.raises(errors.HomeUnavailable, match="数据目录无法解析"):
        usecases.chat_index(out_dir=str(out), account=ACCT)


# ================================================================ 11. 优化：短查询不依赖 trigram FTS / contacts 有界

class _OneCon:
    def __init__(self, con):
        self.con = con

    def __enter__(self):
        return self.con

    def __exit__(self, *a):
        return False


def test_short_query_skips_trigram_fts_when_fts_table_missing(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    with store.open() as con:
        store.upsert_batch(con, [messages.make_row(
            account=ACCT, chat_md5=messages.chat_md5(CHAT), chat_id=CHAT,
            shard="message_0.db", local_id=1, ts=100, msg_type=1,
            sender_id=None, sender_name=None, is_self=0, content="甲乙", media_hint=None)])
        con.commit()
        con.execute("DROP TABLE messages_fts")
        con.commit()
        monkeypatch.setattr(store, "open", lambda *a: _OneCon(con))
        res = search.search("乙", account=ACCT)
        assert res["mode"] == "short", res
        assert [h["content"] for h in res["hits"]] == ["甲乙"]
        assert res["degraded"] == []


def test_contacts_with_deny_uses_bounded_windows(tmp_path, monkeypatch):
    wx = tmp_path / "xwechat_files"
    enc_db(wx / ACCT / "db_storage" / "contact" / "contact.db", {
        "name2id": ("CREATE TABLE name2id (username TEXT)",
                    [(BLOCKED,), ("wxid_testacct01",), ("wxid_otherchat",)]),
        "contact": ("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
                    "nick_name TEXT, delete_flag INTEGER)",
                    [(BLOCKED, None, "a被拒", None, None),
                     ("wxid_testacct01", None, "b甲", None, None),
                     ("wxid_otherchat", None, "c乙", None, None)]),
        "chat_room": ("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, "
                      "owner TEXT, ext_buffer BLOB)", [])})
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    keys.save_cached_hex(private.bare_wxid(ACCT), PW.encode().hex())
    got = usecases.contacts(limit=1, offset=0, account=ACCT, scope=ReadScope((BLOCKED,)))
    assert [r["username"] for r in got] == ["wxid_testacct01"]
