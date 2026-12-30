"""索引库按用途打开：`require_index` / `reading()`，以及它们之上的读写路径。全部合成数据。"""
from __future__ import annotations

import json
import pathlib
import re
import sqlite3
from types import SimpleNamespace

import pytest

from agent_wechat import (account, artifacts, cli, derived, errors, media, private, retrieval,
                          search, store, usecases, vector)
from agent_wechat.usecases import _core, foreground
from agent_wechat.usecases import chat as uc_chat
from helpers import mk_row
from test_chat_export import _MSG_SQL, build_chat_wx
from test_exclusions import _corrupt_exclusions
from test_migrations import _legacy_db
from test_retrieval import TopicEmbedder

ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_testcontact02_cd34"
T0 = 1700000000
ROW = mk_row(ACCT, CHAT, 1, "周末爬山的安排定了吗", ts=T0)
KEY = ROW["msg_key"]
SECRET = "0123456789abcdef" * 4                      # 32 字节密钥的 hex 形态
RAW_KEY = f"x'{'ab' * 16}'"                          # SQLCipher 密钥字面量
UNREADABLE = "本地检索库不可用：file is not a database"


@pytest.fixture()
def home(tmp_path, monkeypatch) -> pathlib.Path:
    """空的数据目录 + 只有本账号目录的合成微信树；不许起外部进程。"""
    root = tmp_path / "home"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(private, "HOME_DIR", root)
    monkeypatch.setattr(store, "DB_PATH", root / "index.db")
    wx = tmp_path / "xwechat_files"
    (wx / ACCT / "db_storage").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    monkeypatch.setattr(vector, "MODEL_CACHE_DIR", tmp_path / "models")
    monkeypatch.setattr(vector, "default_embedder", lambda: TopicEmbedder())
    monkeypatch.delenv("AGENT_WECHAT_DENY", raising=False)

    def no_run(*a, **k):
        raise AssertionError(f"测试不许起外部进程：{a}")

    monkeypatch.setattr(account, "_run", no_run)
    return root


def _seed() -> None:
    with store.open() as con:
        store.upsert_batch(con, [ROW])


def _version(db: pathlib.Path) -> int | None:
    con = sqlite3.connect(db)
    try:
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='schema_version'").fetchone() is None:
            return None
        return con.execute("SELECT version FROM schema_version WHERE scope='main'").fetchone()[0]
    finally:
        con.close()


def _columns(db: pathlib.Path) -> set[str]:
    con = sqlite3.connect(db)
    try:
        return {r[1] for r in con.execute("PRAGMA table_info(messages)")}
    finally:
        con.close()


def _old_index(db: pathlib.Path) -> None:
    """旧库：整套基线 DDL、版本停在 1（缺迁移才加的 `source_gone_at` 列），带一条消息。"""
    con = _legacy_db(db)
    con.execute("CREATE TABLE schema_version (scope TEXT PRIMARY KEY, version INTEGER NOT NULL,"
                " applied_at INTEGER NOT NULL)")
    con.execute("INSERT INTO schema_version VALUES ('main', 1, 1)")
    con.execute(_MSG_SQL, (KEY, ACCT, ROW["chat_md5"], CHAT, "message_0.db", 1, T0, 1, 0,
                           "周末爬山的安排定了吗", T0))
    con.commit()
    con.close()


def _files(root: pathlib.Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if not p.name.endswith(("-wal", "-shm"))}


class _Broken:
    """真实连接外面套一层：指定的方法抛错并记数，其余原样转给真实连接。开事务那句照常执行，坏在事务里头。"""

    def __init__(self, con, hits: list, exc: BaseException, fail: tuple[str, ...]):
        self._con, self._hits, self._exc, self._fail = con, hits, exc, fail

    def __getattr__(self, name):
        if name in self._fail:
            def boom(*a, **k):
                if a[:1] == ("BEGIN IMMEDIATE",):
                    return self._con.execute(*a, **k)
                self._hits.append((name, a[:1]))
                raise self._exc
            return boom
        return getattr(self._con, name)


def _break(monkeypatch, exc: BaseException | None = None,
           fail: tuple[str, ...] = ("execute", "executemany")) -> list:
    hits: list = []
    exc = exc or sqlite3.DatabaseError("file is not a database")
    real = store.connect

    def connect(db_path=None):
        return _Broken(real(db_path), hits, exc, fail)

    monkeypatch.setattr(store, "connect", connect)
    return hits


# ---------------------------------------------------------------- require_index / reading

def test_require_index_only_looks_at_the_file(home):
    with pytest.raises(errors.IndexMissing) as ei:
        store.require_index()
    assert str(ei.value) == "本地索引还不存在" and ei.value.hint == "请先运行一次导出"
    with pytest.raises(errors.IndexMissing) as ei:
        store.require_index(hint="另一句")
    assert ei.value.hint == "另一句"
    assert _files(home) == set()
    store.DB_PATH.write_bytes("不是数据库".encode() * 100)      # 不打开，所以内容好坏不管
    store.require_index()


def test_reading_never_creates_or_migrates(home):
    with pytest.raises(errors.IndexMissing):
        with store.reading():
            pass
    assert _files(home) == set()

    _old_index(store.DB_PATH)
    before = _files(home)
    with store.reading() as con:
        assert con.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
    assert _version(store.DB_PATH) == 1 and "source_gone_at" not in _columns(store.DB_PATH)
    assert _files(home) == before
    with store.open():                               # 正对照：可写打开确实会升级它
        pass
    assert _version(store.DB_PATH) == store.SCHEMA_VERSION and _files(home) != before


def test_reading_translates_errors_raised_in_the_block(home):
    _seed()
    raw = f"database is locked {RAW_KEY} {SECRET}"
    for exc, cls in ((sqlite3.OperationalError(raw), errors.IndexUnavailable),
                     (OSError(f"disk I/O error {SECRET}"), errors.IndexUnavailable)):
        with pytest.raises(cls) as ei:
            with store.reading():
                raise exc
        text = json.dumps(errors.to_payload(ei.value), ensure_ascii=False)
        assert str(ei.value).startswith("本地检索库不可用："), text
        assert SECRET not in text and "ab" * 16 not in text, text
        if "locked" in str(exc):
            assert "锁" in ei.value.hint and "损坏" not in ei.value.hint
    with pytest.raises(errors.DataNotFound, match="^原样$"):
        with store.reading():
            raise errors.DataNotFound("原样")


def test_reading_reports_a_corrupt_file(home):
    store.DB_PATH.write_bytes("这不是数据库".encode() * 100)
    with pytest.raises(errors.IndexUnavailable) as ei:
        with store.reading() as con:
            con.execute("SELECT count(*) FROM messages")
    assert str(ei.value).startswith("本地检索库不可用：") and "损坏" in ei.value.hint


def test_reading_reports_a_missing_main_table(home):
    store.DB_PATH.touch()
    with pytest.raises(errors.IndexMissing) as ei:
        with store.reading() as con:
            con.execute("SELECT count(*) FROM messages")
    assert str(ei.value).startswith("本地索引还没有建好") and ei.value.hint == "请先运行一次导出"


def test_write_paths_keep_their_own_opening_for_a_missing_main_table():
    exc = store.index_unavailable(sqlite3.OperationalError("no such table: messages"),
                                  what="派生数据写不进去")
    assert isinstance(exc, errors.IndexMissing) and str(exc).startswith("派生数据写不进去：")


# ---------------------------------------------------------------- 每个读函数同一句话

def _export_now(monkeypatch):
    monkeypatch.setattr(foreground.uc_chat, "run_export_plan",
                        lambda plan, **k: (SimpleNamespace(rows=0, skipped=0), ()))
    return foreground.export_now(SimpleNamespace(account=ACCT, chat_id=None),
                                 progress=lambda n: None)


def _index_account(monkeypatch):
    def nobody(a):
        raise errors.AccountNotFound("微信未运行")

    monkeypatch.setattr(account, "resolve_account", nobody)
    return uc_chat._index_account(None)


def _chat_index(monkeypatch):
    page = artifacts.chat_dir(media.export_root(), ACCT, ROW["chat_md5"]) / "chat" / "index.html"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text("x", encoding="utf-8")
    return usecases.chat_index(account=ACCT)


def _media_with_con(monkeypatch):
    con = store.connect()
    try:
        return usecases.message_media(CHAT, account=ACCT, _con=con)
    finally:
        con.close()


READERS = {
    "search": lambda m: search.search("爬山", account=ACCT),
    "chat_hit_counts": lambda m: search.chat_hit_counts("爬山", account=ACCT),
    "get_context": lambda m: retrieval.get_context(KEY, account=ACCT),
    "get_context_at": lambda m: retrieval.get_context_at(CHAT, "2026-01-01 10:00", account=ACCT),
    "search_derived": lambda m: derived.search_derived("发票金额", account=ACCT),
    "list_derived": lambda m: derived.list_derived(ACCT),
    "get_derived": lambda m: derived.get_derived(f"{KEY}|ocr"),
    "get_claim": lambda m: derived.get_claim("nope"),
    "list_claims": lambda m: derived.list_claims(ACCT),
    "timeline": lambda m: usecases.timeline(CHAT, account=ACCT),
    "chats": lambda m: usecases.chats(ACCT),
    "message_parts": lambda m: usecases.message_parts(CHAT, keys=[KEY], account=ACCT),
    "message_media": lambda m: usecases.message_media(CHAT, account=ACCT),
    "message_media(_con)": _media_with_con,
    "chat_export": lambda m: usecases.chat_export(CHAT, account=ACCT),
    "_index_account": _index_account,
    "chat_index": _chat_index,
    "export_now": _export_now,
}


@pytest.mark.parametrize("name", list(READERS))
def test_every_index_reader_says_the_same_thing(home, monkeypatch, name):
    _seed()
    monkeypatch.setattr(_core.ChatContext, "resolve", lambda self, contact, **k: CHAT)
    hits = _break(monkeypatch)
    with pytest.raises(errors.IndexUnavailable) as ei:
        READERS[name](monkeypatch)
    assert hits, "注入的故障没有打到"
    assert str(ei.value) == UNREADABLE
    assert "损坏" in ei.value.hint


def test_roster_refresh_swallows_an_unreadable_index(home, monkeypatch):
    _seed()
    hits = _break(monkeypatch)
    _core._refresh_roster(SimpleNamespace(account=ACCT, reader=None))
    assert hits


def test_semantic_search_keeps_its_vector_error(home, monkeypatch):
    _seed()
    hits = _break(monkeypatch)
    with pytest.raises(errors.VectorError, match="语义检索读取索引失败"):
        vector.semantic_search("爬山", account=ACCT)
    assert hits


def test_semantic_search_names_a_corrupt_exclusions_db(home, monkeypatch):
    """语义一路也读排除清单：它坏了时重建向量索引没有用。"""
    _seed()
    _corrupt_exclusions("data_pages")                 # 打开时看不出来的那种坏法
    hits = _break(monkeypatch)
    with pytest.raises(errors.IndexUnavailable, match="排除清单不可用") as ei:
        vector.semantic_search("爬山", account=ACCT)
    assert hits and "先别删它" in ei.value.hint


def test_semantic_search_never_creates_the_index(home):
    with pytest.raises(errors.IndexMissing):
        vector.semantic_search("爬山", account=ACCT)
    assert _files(home) == set()


@pytest.mark.parametrize("call", [
    lambda: usecases.search_history("爬山", contact=CHAT, account="wxid_friend02"),
    lambda: usecases.search_messages("爬山", contact=CHAT, account="wxid_friend02"),
    lambda: usecases.semantic_search("爬山", contact=CHAT, account="wxid_friend02"),
], ids=["search_history", "search_messages", "semantic_search"])
def test_search_usecases_report_the_missing_index_first(home, call):
    with pytest.raises(errors.IndexMissing):
        call()
    assert _files(home) == set()


# ---------------------------------------------------------------- 写路径

def _claim() -> str:
    return derived.add_claim(ACCT, "周末去爬山", evidence=[KEY])["claim_id"]


def _derived_row() -> str:
    with store.open() as con:
        con.execute("INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
                    " engine, created_at) VALUES (?,?,?,?, 'ocr', '发票', 'fake', 1)",
                    (f"{KEY}|ocr", KEY, ACCT, CHAT))
    return f"{KEY}|ocr"


WRITERS = {
    "edit_derived": (_derived_row, lambda i: derived.edit_derived(i, "改过")),
    "delete_derived": (_derived_row, lambda i: derived.delete_derived(i)),
    "add_claim": (lambda: None, lambda i: _claim()),
    "set_claim_status": (_claim, lambda i: derived.set_claim_status(i, "confirmed")),
    "delete_claim": (_claim, lambda i: derived.delete_claim(i)),
}


def _says_redacted(ei, hits, what: str) -> None:
    assert hits, "注入的故障没有打到"
    text = json.dumps(errors.to_payload(ei.value), ensure_ascii=False) + str(ei.value)
    assert str(ei.value).startswith(f"{what}：disk I/O error"), text
    assert SECRET not in text and "ab" * 16 not in text, text


@pytest.mark.parametrize("step", ["execute", "commit"])
@pytest.mark.parametrize("name", list(WRITERS))
def test_derived_write_errors_are_redacted(home, monkeypatch, name, step):
    _seed()
    setup, write = WRITERS[name]
    ident = setup()
    exc = sqlite3.OperationalError(f"disk I/O error {RAW_KEY} {SECRET}")
    hits = _break(monkeypatch, exc, fail=(step,))
    with pytest.raises(errors.IndexUnavailable) as ei:
        write(ident)
    _says_redacted(ei, hits, "派生数据写不进去")


def test_appmsg_backfill_write_errors_are_redacted(home, monkeypatch):
    _seed()
    monkeypatch.setattr(_core, "ChatContext", lambda *a, **k: SimpleNamespace(account=ACCT))
    exc = sqlite3.OperationalError(f"disk I/O error {RAW_KEY} {SECRET}")
    hits = _break(monkeypatch, exc)
    with pytest.raises(errors.IndexUnavailable) as ei:
        usecases.appmsg_rebuild_parts(ACCT)
    _says_redacted(ei, hits, "appmsg 回填写不进去")


# ---------------------------------------------------------------- CLI 读命令

CLI_READS = {
    "search": ["search", "爬山", "--contact", CHAT],
    "retrieve": ["retrieve", "爬山", "--contact", CHAT],
    "context": ["context", KEY, "--contact", CHAT],
    "semantic": ["semantic", "爬山", "--contact", CHAT],
    "media locate": ["media", "locate", "--chat", CHAT],
    "derived list": ["derived", "list"],
    "derived search": ["derived", "search", "发票金额"],
    "derived show": ["derived", "show", f"{KEY}|ocr"],
    "memory list": ["memory", "list"],
    "memory show": ["memory", "show", "nope"],
}
_ACCOUNT_LESS = {"derived show", "memory show"}


def _run_cli(name: str, acct: str, capsys) -> tuple[int, str]:
    argv = [*CLI_READS[name], *([] if name in _ACCOUNT_LESS else ["--account", acct])]
    with pytest.raises(SystemExit) as ei:
        cli.main(argv)
    return ei.value.code, capsys.readouterr().err


@pytest.mark.parametrize("name", list(CLI_READS))
def test_cli_read_commands_never_create_on_an_empty_home(home, capsys, name):
    # 账号与联系人都不存在：「索引不在」仍须是第一个报出来的错
    code, err = _run_cli(name, "wxid_friend02", capsys)
    assert code == 1 and "本地索引还不存在" in err, err
    assert _files(home) == set() and not list(home.iterdir())


@pytest.mark.parametrize("name", list(CLI_READS))
def test_cli_read_commands_never_migrate(home, monkeypatch, capsys, name):
    _old_index(store.DB_PATH)
    monkeypatch.setattr(_core.ChatContext, "resolve", lambda self, contact, **k: CHAT)
    code, err = _run_cli(name, ACCT, capsys)
    assert code in (0, 1) and "Traceback" not in err and "本地索引还不存在" not in err, err
    if "no such " in err:                             # 旧结构读不了：跑一次导出就好，不是索引坏了
        assert "重跑一次导出会自动补齐索引结构" in err and "确认要重建索引" not in err, err
    assert _version(store.DB_PATH) == 1 and "source_gone_at" not in _columns(store.DB_PATH)


def test_the_missing_index_message_is_built_in_one_place():
    src = pathlib.Path(store.__file__).parent
    found = [p.name for p in sorted(src.rglob("*.py"))
             for _ in re.finditer(r'IndexMissing\(\s*"本地索引还不存在"', p.read_text(encoding="utf-8"))]
    assert found == ["store.py"]


# ---------------------------------------------------------------- 共用连接

def _stamped(con) -> int:
    return con.execute("SELECT version FROM schema_version WHERE scope='main'").fetchone()[0]


def test_shared_connection_keeps_reading_and_writing_connections_apart(home):
    _old_index(store.DB_PATH)
    with store.shared_connection():
        with store.reading() as ro:
            assert _stamped(ro) == 1
        with store.reading() as again:
            assert again is ro
        with store.open() as rw:
            assert rw is not ro and _stamped(rw) == store.SCHEMA_VERSION
        with store.open() as again:
            assert again is rw
    with store.shared_connection():
        with store.open() as rw:
            pass
        with store.reading() as ro:
            assert ro is not rw
        with store.open() as again:
            assert again is rw


def test_chat_export_still_upgrades_an_old_index(home, tmp_path, monkeypatch):
    build_chat_wx(tmp_path, monkeypatch)
    chat, acct = "wxid_testacct02", "acct_ab12"
    con = _legacy_db(store.DB_PATH)
    row = mk_row(acct, chat, 1, "第一条旧消息", ts=T0)
    con.execute(_MSG_SQL, (row["msg_key"], acct, row["chat_md5"], chat, "message_0.db", 1, T0, 1, 0,
                           "第一条旧消息", T0))
    con.commit()
    con.close()
    assert _version(store.DB_PATH) is None
    res = usecases.chat_export(chat, account=acct)
    assert _version(store.DB_PATH) == store.SCHEMA_VERSION
    assert res.files and "第一条旧消息" in pathlib.Path(res.files[0]).read_text(encoding="utf-8")


def test_media_export_still_upgrades_an_old_index(home, monkeypatch):
    """视频与贴纸按索引认归属，走的是可写打开：旧库第一次用到时照样升级。"""
    _old_index(store.DB_PATH)
    monkeypatch.setattr(_core.ChatContext, "resolve", lambda self, contact, **k: CHAT)
    usecases.media_export(CHAT, kinds=["video"], account=ACCT)
    assert _version(store.DB_PATH) == store.SCHEMA_VERSION


def test_hybrid_survives_a_broken_vec_extension(home, monkeypatch):
    _seed()
    con = vector.connect()
    try:
        vector.build_index(accounts=[ACCT], embedder=TopicEmbedder())
    finally:
        con.close()
    loads: list = []

    def boom(con):
        loads.append(con)
        raise sqlite3.OperationalError("boom")

    monkeypatch.setattr("sqlite_vec.load", boom)
    res = usecases.search_messages("爬山", account=ACCT, mode="hybrid", with_chats=True)
    assert loads, "扩展加载的故障没有打到"
    assert [h["msg_key"] for h in res["hits"]] == [KEY]
    caps = [d["capability"] for d in res["degraded"]]
    assert "semantic" in caps and "derived" not in caps, res["degraded"]
    assert res["chat_hits"] == {CHAT: 1}
