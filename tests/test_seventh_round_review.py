"""第七轮全量审查的回归用例（launchd plist 位置闸门、位置/名片值的凭据过滤、
会话导出目录名的单段校验、工作台诊断引擎错误脱敏、purge 吞下 ANN 容器拒写、
重嵌失败记账的异常翻译、get_message_parts 的 unanswered 预算、ensure_tree 返回解析路径）。
全部合成数据。"""
from __future__ import annotations

import asyncio
import json
import pathlib
import plistlib
import sqlite3
import threading

import pytest

from agent_wechat import mcp_budget
from agent_wechat import (errors, keys, media, messages, mcp_server, msgextra, private, purge,
                          store, sync, usecases, vector, webui)
from test_reader_export_pipeline import PW, enc_db
from helpers import acct_root

ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_friend01"


def _md5(chat: str) -> str:
    import hashlib
    return hashlib.md5(chat.encode()).hexdigest()


# ================================================================ 1. launchd plist 位置闸门

def test_launchd_plist_refuses_home_inside_container(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    monkeypatch.setattr(private, "CONTAINER_DATA", bundle / "Data")
    monkeypatch.setattr(private, "HOME_DIR", bundle / "Data" / "home")
    with pytest.raises(errors.PrivateArtifactRefused):
        sync.launchd_plist()


def test_launchd_plist_refuses_an_unrelated_home_directory(tmp_path, monkeypatch):
    home = tmp_path / "docs"
    home.mkdir()
    (home / "notes.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(private, "HOME_DIR", home)
    with pytest.raises(errors.PrivateArtifactRefused):
        sync.launchd_plist()


def test_launchd_plist_accepts_a_custom_home_with_a_marker(tmp_path, monkeypatch):
    home = tmp_path / "custom"
    home.mkdir()
    (home / "passphrase.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(private, "HOME_DIR", home)
    d = plistlib.loads(sync.launchd_plist().encode())
    assert d["EnvironmentVariables"] == {"AGENT_WECHAT_HOME": str(home)}


# ================================================================ 2. msgextra 值的凭据过滤

def test_msgextra_drops_secret_marker_and_opaque_values():
    blob = "CiAxMDVkNjdjZjg1MDJkYmY3MWZkMGY0ZjNmYTQ3MTliNBLEAmh0dHA6Ly92d2VpeGlu" * 4
    raw = ('<msg><location x="1" y="2" label="&lt;img aeskey=&quot;SECRET123&quot;/&gt;" '
           f'poiname="{blob}" sign="{"长" * 2100}" adcode="100000"/></msg>')
    fields = dict(msgextra.parse(48, raw).fields)
    assert "label" not in fields and "poiname" not in fields and "sign" not in fields
    assert fields["adcode"] == "100000", "干净的值照常保留"


# ================================================================ 3. 会话导出目录名单段校验

def _wx_contact(tmp_path, monkeypatch, contacts):
    wx = tmp_path / "xwechat_files"
    enc_db(wx / ACCT / "db_storage" / "contact" / "contact.db", {
        "name2id": ("CREATE TABLE name2id (username TEXT)",
                    [(u,) for u, _ in contacts]),
        "contact": ("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
                    "nick_name TEXT, delete_flag INTEGER)",
                    [(u, None, remark, None, None) for u, remark in contacts]),
        "chat_room": ("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, "
                      "owner TEXT, ext_buffer BLOB)", [])})
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    keys.save_cached_hex(private.bare_wxid(ACCT), PW.encode().hex())
    return wx


def _chat_env(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    monkeypatch.setattr(store, "DB_PATH", db)
    c = store.connect(db)
    _wx_contact(tmp_path, monkeypatch, [(CHAT, "好友")])
    return c, tmp_path / "media"


def test_chat_export_keeps_a_malformed_chat_md5_inside_the_out_root(tmp_path, monkeypatch):
    c, out = _chat_env(tmp_path, monkeypatch)
    try:
        c.execute(
            "INSERT INTO messages (msg_key, account, chat_md5, chat_id, shard, local_id,"
            " ts, msg_type, is_self, content, exported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (f"{ACCT}|../escape|message_0.db|1", ACCT, "../escape", CHAT,
             "message_0.db", 1, 101, 1, 0, "正文", 0))
        c.commit()
        res = usecases.chat_export(CHAT, out_dir=str(out), account=ACCT)
        for f in res.files:
            p = pathlib.Path(f)
            assert p.is_relative_to(out.resolve())
        assert not (tmp_path / "escape").exists()
        assert (acct_root(out, ACCT) / _md5(CHAT) / "chat" / "index.html").exists()
    finally:
        c.close()


# ================================================================ 4. 工作台诊断引擎错误脱敏

def test_webui_diagnostics_scrubs_engine_error_paths(tmp_path, monkeypatch):
    from test_webui import _env, _req, Simple
    _env(tmp_path, monkeypatch)
    home = str(store.DB_PATH.parent)
    monkeypatch.setattr(webui.derived, "engine_status", lambda: {
        "ocr": {"name": "tesseract", "available": False, "error": f"读不了 {home}/model"}})
    httpd = webui.create_server("127.0.0.1", 0)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        port = httpd.server_address[1]
        srv = Simple(port=port, token=httpd.aw_state.token, tmp=tmp_path)
        res, raw = _req(srv, f"/api/diagnostics?account={ACCT}")
        assert res.status == 200
        assert home not in raw.decode()
    finally:
        httpd.shutdown()
        httpd.server_close()


# ================================================================ 5. purge 吞下 drop_ann 的策略拒写

def test_execute_chat_continues_when_drop_ann_refuses(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    md5 = _md5(CHAT)
    with store.open() as con:
        store.upsert_batch(con, [messages.make_row(
            account=ACCT, chat_md5=md5, chat_id=CHAT, shard="message_0.db", local_id=1,
            ts=1700000000, msg_type=1, sender_id=None, sender_name=None, is_self=0,
            content="要删的", media_hint=None)])
    export_dir = acct_root(home / "media", ACCT) / md5
    export_dir.mkdir(parents=True)
    (export_dir / "x.txt").write_text("x", encoding="utf-8")
    vector.ann_dir().mkdir()
    vector.ann_files(ACCT)[0].write_bytes(b"x")          # 有 ANN 残留才轮得到 drop_ann
    refused: list[str] = []

    def refuse(acct: str) -> None:
        refused.append(acct)
        raise errors.PrivateArtifactRefused("拒绝写入")
    monkeypatch.setattr(vector, "drop_ann", refuse)
    plan = purge.plan_chat([{"account": ACCT, "chat_id": CHAT}])
    reports = purge.execute_chat(plan)
    assert refused == [ACCT]
    assert reports[0].export_removed is True
    assert not export_dir.exists()


# ================================================================ 6. 重嵌失败记账的异常翻译

def test_apply_dirty_translates_failure_bookkeeping_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)
    con = vector.connect()
    try:
        store.upsert_batch(con, [messages.make_row(
            account=ACCT, chat_md5=_md5(CHAT), chat_id=CHAT, shard="message_0.db",
            local_id=1, ts=1700000001, msg_type=1, sender_id=None, sender_name=None,
            is_self=0, content="明天上午开会", media_hint=None)])
        vector.build_index(accounts=[ACCT], embedder=_GoodEmbedder())
        store.upsert_batch(con, [messages.make_row(
            account=ACCT, chat_md5=_md5(CHAT), chat_id=CHAT, shard="message_0.db",
            local_id=1, ts=1700000001, msg_type=1, sender_id=None, sender_name=None,
            is_self=0, content="明天上午开例会", media_hint=None)])

        class _Boom:
            def embed(self, texts):
                raise ValueError("onnx boom")

        def _locked(*a, **k):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(store, "record_reembed_failure", _locked)
        with pytest.raises(errors.IndexUnavailable):
            vector.apply_dirty(con, accounts=[ACCT], embedder=_Boom())
    finally:
        con.close()


class _GoodEmbedder:
    def __init__(self):
        self.v = [1.0] + [0.0] * (vector.DIM - 1)

    def embed(self, texts):
        return [list(self.v) for _ in texts]

    def embed_query(self, text):
        return list(self.v)


# ================================================================ 7. get_message_parts 的 unanswered 预算

def test_get_message_parts_budget_covers_unanswered(tmp_path, monkeypatch):
    import zlib
    _wx_contact(tmp_path, monkeypatch, [(CHAT, "张三")])
    valid = messages.row_key(ACCT, _md5(CHAT), "message_0.db", 1, 1700000000)
    with store.open() as con:
        store.upsert_msg_parts(con, [(valid, 5, None, None, zlib.compress(
            b'<msg><appmsg><title>x</title><type>5</type>'
            b'<url>http://x</url></appmsg></msg>', 6))])
    # 50 = MAX_PART_KEYS：1 条真实 part + 49 条长未答 key
    keys = [valid] + [messages.row_key(ACCT, _md5(CHAT), "message_0.db", i,
                                       1700000000 + i) + "a" * 120
                      for i in range(10, 59)]
    monkeypatch.setattr(mcp_budget, "OUTPUT_CHAR_BUDGET", 1500)
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 10**6)
    r = asyncio.run(mcp_server.server.call_tool(
        "get_message_parts",
        {"contact": "张三", "keys": ",".join(keys), "account": ACCT}))
    text = r.content[0].text
    data = json.loads(text)
    assert len(text) <= 1500, len(text)
    assert data["truncated"] is True
    assert data["omitted_unanswered"] > 0
    assert len(data["unanswered"]) < len(keys)


# ================================================================ 8. ensure_tree 返回解析路径

def test_ensure_tree_expands_and_resolves_the_root(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(private, "CONTAINER_DATA", tmp_path / "bundle" / "Data")
    p = private.ensure_tree(pathlib.Path("~/aw-export"), "chat")
    assert p == (tmp_path / "aw-export" / "chat").resolve()
    assert p.is_dir()


# ================================================================ 9. chat index 微信未运行时回落索引账号

def _chat_index_env(tmp_path, monkeypatch, accounts=("acct",)):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")

    def _not_running(account):
        raise errors.AccountNotFound("微信未运行或无法确定当前登录账号")

    monkeypatch.setattr("agent_wechat.account.resolve_account", _not_running)
    with store.open() as con:
        for acct in accounts:
            con.execute(
                "INSERT INTO messages (msg_key, account, chat_md5, chat_id, shard, local_id,"
                " ts, msg_type, is_self, content, exported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (f"{acct}|{_md5(CHAT)}|message_0.db|1|101", acct, _md5(CHAT), CHAT,
                 "message_0.db", 1, 101, 1, 0, "正文", 0))
        con.commit()
    out = tmp_path / "media"
    ns = acct_root(out, accounts[0])        # 总目录页按账号分目录（ADR-0004）
    (ns / _md5(CHAT) / "chat").mkdir(parents=True)
    (ns / _md5(CHAT) / "chat" / "index.html").write_text("<html></html>", encoding="utf-8")
    return out


def test_chat_index_falls_back_to_the_single_indexed_account(tmp_path, monkeypatch):
    out = _chat_index_env(tmp_path, monkeypatch)
    res = usecases.chat_index(out_dir=str(out))
    page = pathlib.Path(res.file).read_text(encoding="utf-8")
    assert CHAT in page and "1 条" in page


def test_chat_index_wechat_not_running_and_empty_index_falls_back_to_md5(
        tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    def _resolve(account):
        if account:
            return account
        raise errors.AccountNotFound("x")
    monkeypatch.setattr("agent_wechat.account.resolve_account", _resolve)
    with store.open():
        pass
    out = tmp_path / "media"
    ns = acct_root(out, "acct")
    (ns / _md5(CHAT) / "chat").mkdir(parents=True)
    (ns / _md5(CHAT) / "chat" / "index.html").write_text("<html></html>", encoding="utf-8")
    res = usecases.chat_index(out_dir=str(out), account="acct")
    assert "md5:" in pathlib.Path(res.file).read_text(encoding="utf-8")
    # 产物按账号分目录后：微信没运行、索引里也没有账号、又没给 --account → 无从知道看哪个账号目录
    with pytest.raises(errors.AccountNotFound) as ei:
        usecases.chat_index(out_dir=str(out))
    assert "--account" in str(ei.value.hint or "")


def test_chat_index_wechat_not_running_with_multiple_accounts_asks_for_account(
        tmp_path, monkeypatch):
    out = _chat_index_env(tmp_path, monkeypatch, accounts=("acct_a", "acct_b"))
    with pytest.raises(errors.AccountNotFound) as ei:
        usecases.chat_index(out_dir=str(out))
    assert "--account" in str(ei.value.hint or "")


def test_chat_index_explicit_missing_account_does_not_fall_back(tmp_path, monkeypatch):
    out = _chat_index_env(tmp_path, monkeypatch)
    with pytest.raises(errors.AccountNotFound):
        usecases.chat_index(out_dir=str(out), account="acct_missing")


# ================================================================ 10. purge 计划 / 目标解析只读

def _purge_ro_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    with store.open() as con:
        store.upsert_batch(con, [messages.make_row(
            account=ACCT, chat_md5=_md5(CHAT), chat_id=CHAT, shard="message_0.db",
            local_id=1, ts=1700000000, msg_type=1, sender_id=None, sender_name=None,
            is_self=0, content="要删的", media_hint=None)])
    ex = home / "exclusions.db"
    for suffix in ("", "-wal", "-shm", "-journal"):
        pathlib.Path(f"{ex}{suffix}").unlink(missing_ok=True)
    assert not ex.exists()
    return home, ex


def test_plan_chat_does_not_create_the_missing_exclusions_db(tmp_path, monkeypatch):
    home, ex = _purge_ro_env(tmp_path, monkeypatch)
    plan = purge.plan_chat([{"account": ACCT, "chat_id": CHAT}])
    assert plan.entries[0].counts["messages"] == 1
    assert not ex.exists(), "只读计划不许补建 exclusions.db"


def test_purge_chat_targets_does_not_create_the_missing_exclusions_db(tmp_path, monkeypatch):
    from agent_wechat.usecases import memory
    home, ex = _purge_ro_env(tmp_path, monkeypatch)
    _wx_contact(tmp_path, monkeypatch, [(CHAT, "小李")])
    targets = memory.purge_chat_targets("小李", account=ACCT)
    assert [(t["account"], t["chat_id"]) for t in targets] == [(ACCT, CHAT)]
    assert not ex.exists(), "解析销毁目标不许补建 exclusions.db"
