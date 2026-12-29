"""第四轮全量审查的回归用例（CDN 主机校验、数据目录/子路径闸门、CLI 只读、
DENY 候选过滤、chat index 墓碑与错误/任务边界）。全部合成数据。"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sqlite3
import types

import pytest

from agent_wechat import (account, cli, decrypt, derived, errors, exclusions, keys, mcp_server,
                          media, messages, moments, private, purge, search,
                          sns_media, store, sync, tasks, usecases)
from agent_wechat.usecases import _core
from agent_wechat.scope import ReadScope
from test_reader_export_pipeline import PW as WX_PW, SELF as WX_SELF, enc_db
from helpers import acct_root

ACCT = "wxid_t_a1b2"
CHAT = "wxid_friend01"
BLOCKED = "wxid_blocked"


def _mcp(name: str, args: dict):
    r = asyncio.run(mcp_server.server.call_tool(name, {**args, "account": ACCT}))
    return json.loads(r.content[0].text)


# ================================================================ 1. CDN 主机校验

@pytest.mark.parametrize("url", [
    "http://127.0.0.1%00.tc.qq.com/x",
    "https://127.0.0.1%00.tc.qq.com/x",
    "http://vweixinf.tc.qq.com%00.tc.qq.com/x",
    "http://evil.example\\@vweixinf.tc.qq.com/x",
    "http://例子.tc.qq.com/x",
    "http://a\x00b.tc.qq.com/x",
    "http://.tc.qq.com/x",
    "http://a..b.tc.qq.com/x",
])
def test_cdn_host_bypasses_are_rejected_by_both_download_paths(url):
    assert moments.safe_host(url) is None
    assert media._cdn_url_allowed(url) is False
    assert sns_media.host_allowed(url) is False
    assert sns_media.https_allowed(url) is False


def test_cdn_valid_hosts_still_pass():
    assert media._cdn_url_allowed("http://vweixinf.tc.qq.com/x?filekey=k")
    assert sns_media.https_allowed("https://shmmsns.qpic.cn/x")
    assert sns_media.https_allowed("https://wxapp.tc.qq.com/x")


# ================================================================ 2. 数据目录闸门

def test_home_gate_rejects_a_directory_with_only_generic_subdirs(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "tmp").mkdir(parents=True)
    (home / "media").mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(private, "_tm_exclusion_checked", True)
    with pytest.raises(errors.PrivateArtifactRefused, match="不是本工具"):
        private.ensure_home_dirs()
    assert not (home / "index.db").exists()


def test_home_gate_rejects_an_ancestor_of_user_home(tmp_path, monkeypatch):
    user_home = tmp_path / "Users" / "alice"
    user_home.mkdir(parents=True)
    monkeypatch.setattr(private.pathlib.Path, "home", classmethod(lambda cls: user_home))
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "Users")
    with pytest.raises(errors.PrivateArtifactRefused, match="祖先"):
        private.ensure_home_dirs()


def test_home_gate_fails_closed_when_chmod_fails(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o755)
    home.chmod(0o755)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(private, "_tm_exclusion_checked", True)

    def boom(*a, **k):
        raise PermissionError("denied")
    monkeypatch.setattr(private.os, "chmod", boom)
    with pytest.raises(errors.PrivateArtifactRefused, match="收紧"):
        private.ensure_home_dirs()


def test_home_gate_rejects_a_directory_owned_by_another_user(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(private, "_tm_exclusion_checked", True)
    monkeypatch.setattr(private.os, "geteuid", lambda: -1)
    with pytest.raises(errors.PrivateArtifactRefused, match="不归当前用户"):
        private.ensure_home_dirs()


# ================================================================ 3. 子路径符号链接/容器闸门

def _container_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    (home / "passphrase.json").write_text("{}")
    container = tmp_path / "bundle"
    container.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    monkeypatch.setattr(private, "CONTAINER_DATA", container / "Data")
    monkeypatch.setattr(private, "_tm_exclusion_checked", True)
    return home, container


def test_symlinked_index_db_is_refused(tmp_path, monkeypatch):
    home, container = _container_env(tmp_path, monkeypatch)
    target = container / "index.db"
    (home / "index.db").symlink_to(target)
    monkeypatch.setattr(account, "resolve_account", lambda a: ACCT)
    with pytest.raises(errors.PrivateArtifactRefused, match="符号链接"):
        with store.open():
            pass
    assert not target.exists()


def test_symlinked_exclusions_db_into_container_is_refused(tmp_path, monkeypatch):
    home, container = _container_env(tmp_path, monkeypatch)
    (home / "index.db").write_bytes(b"")
    target = container / "exclusions.db"
    (home / "exclusions.db").symlink_to(target)
    with pytest.raises(errors.PrivateArtifactRefused, match="符号链接"):
        with store.open():
            pass
    assert not target.exists()


def test_symlinked_wal_into_container_is_refused(tmp_path, monkeypatch):
    home, container = _container_env(tmp_path, monkeypatch)
    (home / "exclusions.db").write_bytes(b"")
    target = container / "index.db-wal"
    (home / "index.db-wal").symlink_to(target)
    with pytest.raises(errors.PrivateArtifactRefused, match="符号链接"):
        with store.open():
            pass
    assert not target.exists()


def test_home_tmp_symlink_into_container_is_refused(tmp_path, monkeypatch):
    home, container = _container_env(tmp_path, monkeypatch)
    target = container / "tmp_probe"
    (home / "tmp").symlink_to(target)
    with pytest.raises(errors.PrivateArtifactRefused, match="临时目录"):
        decrypt.ensure_home_dirs()
    assert not target.exists()


def test_home_sync_log_symlink_into_container_is_not_written(tmp_path, monkeypatch):
    home, container = _container_env(tmp_path, monkeypatch)
    target = container / "sync.log"
    (home / "sync.log").symlink_to(target)
    sync._append_log({"ts": 1, "status": "ok"})
    assert not target.exists()


def test_harden_file_family_does_not_follow_a_symlink(tmp_path):
    victim = tmp_path / "victim.db"
    victim.write_bytes(b"x")
    victim.chmod(0o644)
    link = tmp_path / "index.db"
    link.symlink_to(victim)
    with pytest.raises(errors.PrivateArtifactRefused, match="符号链接"):
        private.harden_file_family(link, label="索引库")
    assert victim.stat().st_mode & 0o777 == 0o644


# ================================================================ 4. DENY 候选与联系人列表

class _ResolveReader:
    def __init__(self, cands):
        self._cands = cands
        self._drift = []

    def resolve_one(self, contact, *, prefer_exact=True):
        return None, self._cands


def test_resolve_filters_denied_candidates_and_hides_all_denied(monkeypatch):
    cands = [
        {"username": "wxid_testacct01", "display": "张三", "kind": "direct"},
        {"username": BLOCKED, "display": "张三（被拒）", "kind": "direct"},
    ]

    class _Ctx(_core.ChatContext):
        def __init__(self):
            self.account = ACCT
            self._reader = _ResolveReader(cands)
            self.scope = ReadScope((BLOCKED,))

    ctx = _Ctx()
    nc = ctx.resolve("张三")
    assert isinstance(nc, usecases.NeedConfirm)
    assert [c.username for c in nc.candidates] == ["wxid_testacct01"]
    assert nc.total == 1
    ctx.scope = ReadScope(("wxid_testacct01", BLOCKED))
    with pytest.raises(errors.ContactNotFound):
        ctx.resolve("张三")


def _contact_wx(tmp_path, monkeypatch, rows):
    wx = tmp_path / "wx"
    (wx / ACCT / "db_storage").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    home = tmp_path / "home"
    home.mkdir(mode=0o700, exist_ok=True)
    keys.save_cached_hex(WX_SELF, WX_PW.encode().hex())
    enc_db(wx / ACCT / "db_storage" / "contact" / "contact.db", {
        "name2id": ("CREATE TABLE name2id (username TEXT)", [(r[0],) for r in rows]),
        "contact": ("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
                    "nick_name TEXT, delete_flag INTEGER)", rows),
        "chat_room": ("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, "
                      "owner TEXT, ext_buffer BLOB)", []),
    })
    return wx


def test_contacts_filter_deny_before_pagination(tmp_path, monkeypatch):
    _contact_wx(tmp_path, monkeypatch, [
        (BLOCKED, None, "1 被拒", None, None),
        ("wxid_testacct01", None, "2 甲", None, None),
        ("wxid_other", None, "3 乙", None, None),
    ])
    first = usecases.contacts(limit=1, offset=0, scope=ReadScope((BLOCKED,)), account=ACCT)
    second = usecases.contacts(limit=1, offset=1, scope=ReadScope((BLOCKED,)), account=ACCT)
    assert [r["username"] for r in first] == ["wxid_testacct01"]
    assert [r["username"] for r in second] == ["wxid_other"]


def test_mcp_list_contacts_and_need_confirm_mark_untrusted(tmp_path, monkeypatch):
    _contact_wx(tmp_path, monkeypatch, [
        ("wxid_testacct01", None, "甲", None, None),
        (BLOCKED, None, "甲（被拒）", None, None),
    ])
    monkeypatch.setenv("AGENT_WECHAT_DENY", BLOCKED)
    out = mcp_server.list_contacts(query="甲", account=ACCT)
    assert out["untrusted"] is True
    assert [c["username"] for c in out["contacts"]] == ["wxid_testacct01"]
    nc = usecases.NeedConfirm([usecases.Candidate("wxid_testacct01", "甲", "direct")])
    assert mcp_server._need_confirm(nc)["untrusted"] is True


# ================================================================ 5. CLI 只读查询缺索引不建库

def test_cli_readonly_queries_missing_index_do_not_create_files(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "missing" / "index.db")
    monkeypatch.setattr(account, "resolve_account", lambda a: ACCT)
    with pytest.raises(errors.IndexMissing):
        cli.cmd_search(types.SimpleNamespace(account=None, contact=None, query="会议", n=5))
    with pytest.raises(errors.IndexMissing):
        cli.cmd_retrieve(types.SimpleNamespace(account=None, contact=None, query="会议",
                                               after=None, before=None, limit=5, mode="hybrid"))
    with pytest.raises(errors.IndexMissing):
        cli.cmd_semantic(types.SimpleNamespace(account=None, contact=None, query="爬山",
                                               n=5, max_distance=None))
    with pytest.raises(errors.IndexMissing):
        cli.cmd_media_locate(types.SimpleNamespace(chat=CHAT, keys=None, months=None,
                                                   limit=200, cursor=None, out=None,
                                                   account=None))
    assert not store.DB_PATH.exists()
    assert not (home / "index.db").exists()
    assert not (home / "exclusions.db").exists()


def test_cli_derived_and_memory_readonly_do_not_create_index(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "missing" / "index.db")
    with pytest.raises(errors.IndexMissing):
        cli.cmd_derived(types.SimpleNamespace(derived_cmd="list", account=ACCT, chat=None,
                                              kind=None, status=None, limit=10))
    with pytest.raises(errors.IndexMissing):
        cli.cmd_memory(types.SimpleNamespace(memory_cmd="list", account=ACCT, status=None,
                                             limit=10))
    assert not store.DB_PATH.exists()


# ================================================================ 6. chat index 墓碑与缺账号

def test_chat_index_without_index_needs_no_current_account_but_a_named_one(tmp_path, monkeypatch):
    """索引库不在：不开库、按 md5 回落。产物按账号分目录（ADR-0004）后，要找到账号目录就得
    知道账号——显式 `--account` 即可（不依赖微信是否在运行）；而导出根下一个账号目录都没有时
    仍然零依赖、不解析账号。"""
    out = tmp_path / "media"
    cm = ((__import__("hashlib")).md5(b"wxid_testacct02").hexdigest())
    (acct_root(out, ACCT) / cm / "chat").mkdir(parents=True)
    (acct_root(out, ACCT) / cm / "chat" / "index.html").write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "missing" / "index.db")
    monkeypatch.setattr(account, "resolve_account", lambda a: a)
    res = usecases.chat_index(out_dir=str(out), account=ACCT)
    assert res.chats == 1 and "md5:" in pathlib.Path(res.file).read_text(encoding="utf-8")
    assert not (tmp_path / "missing").exists(), "不许把索引库建出来"
    monkeypatch.setattr(account, "resolve_account",
                        lambda a: pytest.fail("没有任何账号目录时不该解析账号"))
    empty = usecases.chat_index(out_dir=str(tmp_path / "nothing-exported"))
    assert empty.file is None and empty.chats == 0


def test_chat_index_excludes_tombstoned_messages(tmp_path, monkeypatch):
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "home")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(account, "resolve_account", lambda a: ACCT)
    with store.open() as con:
        md5 = messages.chat_md5(CHAT)
        keys = [f"{ACCT}|{md5}|message_0.db|1|100", f"{ACCT}|{md5}|message_0.db|2|101"]
        con.executemany(
            "INSERT INTO messages (msg_key, account, chat_md5, chat_id, shard, local_id,"
            " ts, msg_type, is_self, content, exported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [(keys[0], ACCT, md5, CHAT, "message_0.db", 1, 100, 1, 0, "一", 0),
             (keys[1], ACCT, md5, CHAT, "message_0.db", 2, 101, 1, 0, "二", 0)])
        exclusions.add(con, [(keys[0], ACCT, md5)])
        con.commit()
    out = tmp_path / "media"
    (acct_root(out, ACCT) / md5 / "chat").mkdir(parents=True)
    (acct_root(out, ACCT) / md5 / "chat" / "index.html").write_text("<html></html>", encoding="utf-8")
    res = usecases.chat_index(out_dir=str(out), account=ACCT)
    page = pathlib.Path(res.file).read_text(encoding="utf-8")
    assert ">1 条<" in page


# ================================================================ 7. 派生/记忆写入登记与异常翻译

def test_derived_write_refuses_while_purge_is_running(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    (home / "passphrase.json").write_text("{}")
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    monkeypatch.setattr(tasks, "TASKS_FILE", home / "tasks.json")
    with tasks.claim("purge"):
        with pytest.raises(errors.TaskBusy):
            derived.edit_derived("x|ocr", "新文本")


def test_appmsg_rebuild_translates_raw_sqlite_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    wx = tmp_path / "wx"
    (wx / ACCT / "db_storage").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    with store.open():
        pass

    def boom(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(store, "begin_immediate", boom)
    with pytest.raises(errors.IndexUnavailable, match="appmsg 回填"):
        usecases.appmsg_rebuild_parts(account=ACCT)


# ================================================================ 8. ensure_tree / drop_aux_vectors

def test_ensure_tree_wraps_root_open_and_close_errors(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    (home / "passphrase.json").write_text("{}")
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(private, "CONTAINER_DATA", tmp_path / "bundle" / "Data")
    real_open = private.os.open

    def fail_root(path, *a, **k):
        if path == "/":
            raise OSError(24, "Too many open files")
        return real_open(path, *a, **k)
    monkeypatch.setattr(private.os, "open", fail_root)
    with pytest.raises(errors.MediaOutputError, match="根目录"):
        private.ensure_tree(tmp_path / "out")


def test_drop_aux_vectors_bumps_token_for_main_only_account(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    (home / "passphrase.json").write_text("{}")
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    with store.open() as con:
        con.execute("CREATE TABLE IF NOT EXISTS vector_state(account TEXT PRIMARY KEY,"
                    " token TEXT NOT NULL, vectors INTEGER)")
        con.execute("INSERT INTO vector_state(account, token, vectors) VALUES(?, 'old', 1)",
                    (ACCT,))
        con.execute("CREATE TABLE IF NOT EXISTS vec_messages(msg_rowid INTEGER, acct_chat TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS msg_aux_text(msg_key TEXT, aux TEXT)")
        key = f"{ACCT}|{'a' * 32}|message_0.db|1|100"
        con.execute("INSERT INTO messages (msg_key, account, chat_md5, chat_id, shard,"
                    " local_id, ts, msg_type, is_self, content, exported_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (key, ACCT, "a" * 32, CHAT, "message_0.db", 1, 100, 49, 0, "x", 0))
        con.execute("INSERT INTO msg_aux_text(msg_key, kind, text) VALUES(?, 'quote', '引用')",
                    (key,))
        store.drop_aux_vectors(con)
        token = con.execute("SELECT token FROM vector_state WHERE account=?",
                            (ACCT,)).fetchone()[0]
        assert token != "old"
