"""第三轮全量审查的回归用例（安全闸门、只读连接、预算、缺失索引与错误翻译）。全部合成数据。"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import pathlib
import sqlite3
import zlib

import pytest

from agent_wechat import (appmsg, derived, errors, exclusions, mcp_budget, mcp_server, messages,
                          private, purge, store, sync, tasks, usecases, vector, webui)
from agent_wechat.usecases import foreground
from helpers import acct_root, mk_row, patch_atomic_failure
from test_msg_key_v10 import ACCT, FRIEND, T0, con, md5, wx  # noqa: F401  （夹具）
from test_webui import srv  # noqa: F401  （夹具）


def _mcp(name: str, args: dict):
    r = asyncio.run(mcp_server.server.call_tool(name, {**args, "account": ACCT}))
    return json.loads(r.content[0].text)


# ================================================================ 1. 引用内层标题过滤

def test_quote_of_appmsg_drops_credential_shaped_inner_title():
    from xml.sax.saxutils import escape
    inner = ('<msg><appmsg><title>点我 https://x.example/a?token=SECRET123</title>'
             '<type>5</type><url>https://x.example/a</url></appmsg></msg>')
    xml = ('<msg><appmsg><title>看这个</title><type>57</type><refermsg><type>49</type>'
           '<svrid>1</svrid><displayname>张三</displayname>'
           f'<content>{escape(inner)}</content></refermsg></appmsg></msg>')
    q = appmsg.parse(xml).appmsg.quote
    assert q is not None and q.content == "[链接]"
    assert "SECRET123" not in (q.content or "")


def test_quote_of_appmsg_caps_a_huge_inner_title():
    from xml.sax.saxutils import escape
    inner = f'<msg><appmsg><title>{"长" * 900}</title><type>5</type></appmsg></msg>'
    xml = ('<msg><appmsg><title>看这个</title><type>57</type><refermsg><type>49</type>'
           '<svrid>1</svrid><displayname>张三</displayname>'
           f'<content>{escape(inner)}</content></refermsg></appmsg></msg>')
    q = appmsg.parse(xml).appmsg.quote
    assert q is not None and len(q.content or "") <= len("[链接] ") + 500


# ================================================================ 2. 数据目录闸门与 fd 级原子写

def test_ensure_home_dirs_refuses_an_unrelated_existing_directory(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "notes.txt").write_text("别动我", encoding="utf-8")
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(private, "_tm_exclusion_checked", True)
    with pytest.raises(errors.PrivateArtifactRefused, match="不是本工具"):
        private.ensure_home_dirs()
    assert (home / "notes.txt").read_text(encoding="utf-8") == "别动我"


def test_ensure_home_dirs_refuses_protected_system_directory(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(private, "protected_system_dirs",
                        lambda: frozenset({home.resolve()}))
    with pytest.raises(errors.PrivateArtifactRefused, match="系统或共享"):
        private.ensure_home_dirs()


def test_ensure_home_dirs_accepts_an_existing_tool_directory_and_tightens(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o755)
    (home / "index.db").touch()
    home.chmod(0o755)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(private, "_tm_exclusion_checked", True)
    private.ensure_home_dirs()
    assert home.stat().st_mode & 0o777 == 0o700


def test_atomic_write_detects_tmp_path_swap_and_keeps_targets(tmp_path, monkeypatch):
    dest = tmp_path / "dest.txt"
    dest.write_bytes(b"old")
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"safe")
    real_fdopen = os.fdopen

    def fake_fdopen(fd, *a, **kw):
        buf = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024)
        tmp = pathlib.Path(buf.split(b"\0", 1)[0].decode())
        real = real_fdopen(fd, *a, **kw)

        class _Swap:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                real.close()
                return False

            def write(self, data):
                real.write(data)
                real.flush()
                os.unlink(tmp)
                tmp.symlink_to(victim)
                return len(data)

            def flush(self):
                return real.flush()

            def fileno(self):
                return real.fileno()

            def close(self):
                return real.close()

        return _Swap()

    monkeypatch.setattr(os, "fdopen", fake_fdopen)
    with pytest.raises(OSError, match="被替换"):
        private.atomic_write(dest, b"new")
    assert dest.read_bytes() == b"old"
    assert victim.read_bytes() == b"safe"
    assert list(tmp_path.glob("dest.txt.*.tmp")) == []


# ================================================================ 3. 只读入口不建库不迁移

def test_readonly_mcp_tool_does_not_recreate_exclusions_db(wx):
    with store.open() as c:
        store.upsert_batch(c, [mk_row(ACCT, FRIEND, 1, "hello", ts=T0 + 1)])
        c.commit()
    ex = exclusions.path_for(store.DB_PATH)
    for suffix in ("", "-wal", "-shm"):
        pathlib.Path(f"{ex}{suffix}").unlink(missing_ok=True)
    res = _mcp("search_history", {"contact": "张三", "query": "hello"})
    assert "error" not in res, res
    assert not ex.exists(), "只读工具不得补建 exclusions.db"


def test_readonly_mcp_tool_does_not_run_schema_self_heal(wx):
    with store.open() as c:
        store.upsert_batch(c, [mk_row(ACCT, FRIEND, 1, "hello", ts=T0 + 1)])
        c.execute("DROP TABLE display_names")
        c.commit()
    res = _mcp("search_history", {"contact": "张三", "query": "hello"})
    assert "error" not in res, res
    with store.open_readonly() as c:
        assert c.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                         "AND name='display_names'").fetchone() is None, "只读连接不得补建缺失的表"


def test_webui_get_does_not_create_exclusions_or_missing_tables(srv):
    from test_webui import ACCT as W_ACCT, CHAT, _req
    ex = private.HOME_DIR / "exclusions.db"
    with store.open() as con:
        con.execute("DROP TABLE display_names")
        con.commit()
    for suffix in ("", "-wal", "-shm"):
        pathlib.Path(f"{ex}{suffix}").unlink(missing_ok=True)
    res, raw = _req(srv, f"/api/derived?account={W_ACCT}")
    assert res.status == 200, raw
    assert not ex.exists()
    with store.open_readonly() as con:
        assert con.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                           "AND name='display_names'").fetchone() is None


# ================================================================ 4. get_message_parts 预算/untrusted

def test_get_message_parts_budget_truncates_extras_separately(wx, monkeypatch):
    cm = md5(FRIEND)
    keys = [f"{ACCT}|{cm}|message_0.db|{i}|{T0 + i}" for i in range(1, 16)]
    loc_xml = f'<msg><location poiname="{"长" * 300}" /></msg>'
    payload = zlib.compress(loc_xml.encode(), 6)
    appmsg_xml = ('<msg><appmsg><title>t</title><type>5</type>'
                  '<url>https://e.invalid</url></appmsg></msg>')
    with store.open() as con:
        assert store.upsert_extras(con, [(k, 48, payload) for k in keys]) == 0
        # 另种一条 msg_parts：让 backfilled=True、不附带「未回填」降级（与原夹具同形）
        store.upsert_msg_parts(con, [(
            f"{ACCT}|{cm}|message_0.db|999|{T0 + 999}", 5, None, None,
            zlib.compress(appmsg_xml.encode(), 6))])
        con.commit()
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 700)
    res = _mcp("get_message_parts", {"contact": "张三", "keys": ",".join(keys)})
    assert res["untrusted"] is True
    assert res["truncated"] is True
    assert 0 < len(res["extras"]) < len(keys)
    assert "omitted_keys" not in res
    assert res["omitted_extra_keys"] == [messages.short_key(k)
                                         for k in keys[len(res["extras"]):]]
    compact = json.dumps(res, ensure_ascii=False, separators=(",", ":"))
    assert len(compact) <= mcp_budget.OUTPUT_CHAR_BUDGET
    assert mcp_budget.est_tokens(compact) <= mcp_budget.OUTPUT_TOKEN_BUDGET


# ================================================================ 5. contact / 缺失索引边界

def test_message_context_rejects_explicit_empty_contact():
    with pytest.raises(errors.SearchInputError, match="contact 不能为空"):
        usecases.message_context("acct|md5|message_0.db|1", contact="", account=ACCT)
    with pytest.raises(errors.SearchInputError, match="contact 不能为空"):
        usecases.message_context(at="2026-01-01 00:00", contact="  ", account=ACCT)


def test_build_vector_index_without_account_requires_an_existing_index(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "missing" / "index.db")
    with pytest.raises(errors.IndexMissing):
        usecases.build_vector_index(account=None)
    assert not store.DB_PATH.exists()


def test_build_vectors_now_without_account_requires_an_existing_index(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "missing" / "index.db")
    monkeypatch.setattr(vector, "build_index",
                        lambda **k: pytest.fail("不应开始构建"))
    with pytest.raises(errors.IndexMissing):
        foreground.build_vectors_now(None, False, progress=lambda n: None)
    assert not store.DB_PATH.exists()


def test_media_export_without_index_does_not_create_one(wx):
    res = usecases.media_export("张三", kinds=["image", "video"], account=ACCT)
    assert isinstance(res, usecases.MediaExportResult)
    assert not store.DB_PATH.exists(), "媒体导出不得在空目录建 index.db"
    assert any("索引库不可用" in d and "视频" in d for d in res.report.degraded)


def test_chat_export_and_message_reads_require_index_without_creating_it(wx):
    with pytest.raises(errors.IndexMissing):
        usecases.chat_export("张三", account=ACCT)
    assert not store.DB_PATH.exists()
    with pytest.raises(errors.IndexMissing):
        usecases.message_media("张三", account=ACCT)
    assert not store.DB_PATH.exists()
    with pytest.raises(errors.IndexMissing):
        usecases.message_parts("张三", keys=["k"], account=ACCT)
    assert not store.DB_PATH.exists()


# ================================================================ 6. chat_index 自定义 out 也在 HOME 内

def test_chat_index_claims_even_with_custom_out_inside_home(wx, monkeypatch):
    out = private.HOME_DIR / "media" / "sub"
    md5s = messages.chat_md5(FRIEND)
    chat_dir = acct_root(out, ACCT) / md5s / "chat"
    chat_dir.mkdir(parents=True)
    (chat_dir / "index.html").write_text("<html></html>", encoding="utf-8")
    kinds: list[str] = []

    @contextlib.contextmanager
    def claim(kind, **kw):
        kinds.append(kind)
        yield "tid"

    monkeypatch.setattr(tasks, "claim", claim)
    res = usecases.chat_index(out_dir=str(out), account=ACCT)
    assert res.chats == 1 and kinds == ["chat_index"]

    outside = private.HOME_DIR.parent / "outside"
    outside.mkdir()
    (acct_root(outside, ACCT) / md5s / "chat").mkdir(parents=True)
    (acct_root(outside, ACCT) / md5s / "chat" / "index.html").write_text("<html></html>", encoding="utf-8")
    kinds.clear()
    res2 = usecases.chat_index(out_dir=str(outside), account=ACCT)
    assert res2.chats == 1 and kinds == [], "HOME 之外的 out 不登记"


# ================================================================ 7. 派生错误翻译与 ANN 失效

def test_derived_crud_translates_raw_sqlite_errors(monkeypatch):
    class _BadCon:
        def execute(self, *a, **k):
            raise sqlite3.DatabaseError("database disk image is malformed")

    @contextlib.contextmanager
    def _open(*a, **k):
        yield _BadCon()

    monkeypatch.setattr(derived.store, "open", _open)
    with pytest.raises(errors.IndexUnavailable, match="派生数据读写失败"):
        derived.get_derived("x|ocr")


def test_drop_aux_vectors_resets_ann_for_main_only_aux_account():
    con = vector.connect()
    try:
        con.execute("DELETE FROM vec_chunks")
        row = mk_row(ACCT, FRIEND, 1, "[appmsg: 回复]", ts=T0 + 1)
        store.upsert_batch(con, [row])
        con.execute(f"INSERT INTO {store.AUX_TABLE}(msg_key, kind, text) VALUES (?,?,?)",
                    (row["msg_key"], appmsg.AUX_QUOTE, "被引用的文字"))
        con.commit()
        con.execute("BEGIN IMMEDIATE")
        accts = store.drop_aux_vectors(con)
        con.commit()
        assert accts == [ACCT], "只有主向量受影响的账号也要返回以删 ANN"
        assert con.execute("SELECT count(*) FROM pending_reembed WHERE reason=?",
                           (store.REASON_AUX,)).fetchone()[0] == 1
    finally:
        con.close()


def test_require_fts_secure_delete_restores_missing_config_in_transaction():
    if not store.FTS_SECURE_DELETE_SUPPORTED:
        pytest.skip("SQLite 不支持 FTS5 secure-delete")
    with store.open() as con:
        t = store.SECURE_DELETE_FTS[0]
        con.execute("BEGIN IMMEDIATE")
        con.execute(f"INSERT INTO {t}({t}, rank) VALUES('secure-delete', 0)")
        store.require_fts_secure_delete(con)
        v = con.execute(f"SELECT v FROM {t}_config WHERE k='secure-delete'").fetchone()
        assert v is not None and v[0] == 1
        con.rollback()


# ================================================================ 8. purge undo / logs 闸门与 WebUI 拒读

def test_purge_undo_and_logs_clean_go_through_home_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(private, "HOME_DIR", pathlib.Path("relative/home"))
    with pytest.raises(errors.PurgeRefused):
        purge.undo_chat([{"account": "a", "chat_id": "wxid_x"}])
    with pytest.raises(errors.PrivateArtifactRefused):
        sync.clean_logs(yes=False)


def test_webui_derived_delete_respects_deny_and_optional_account(srv, monkeypatch):
    from test_webui import ACCT as W_ACCT, CHAT, _key, _req

    headers = {"Origin": f"http://127.0.0.1:{srv.port}"}
    monkeypatch.setenv("AGENT_WECHAT_DENY", CHAT)
    res, raw = _req(srv, "/api/derived/delete", method="POST", headers=headers,
                    body={"derivation_id": f"{_key(1)}|ocr"})
    assert res.status == 400 and "AGENT_WECHAT_DENY" in json.loads(raw)["error"]
    with store.open() as con:
        status = con.execute("SELECT status FROM derived_text WHERE derivation_id=?",
                             (f"{_key(1)}|ocr",)).fetchone()[0]
    assert status == "auto", "被拒会话的派生文本不得被删除"

    monkeypatch.delenv("AGENT_WECHAT_DENY")
    res, raw = _req(srv, "/api/derived/delete", method="POST", headers=headers,
                    body={"derivation_id": f"{_key(1)}|ocr", "account": "wxid_nobody"})
    assert res.status == 400 and "账号目录不存在" in json.loads(raw)["error"]
    res, raw = _req(srv, "/api/derived/delete", method="POST", headers=headers,
                    body={"derivation_id": f"{_key(1)}|ocr", "account": W_ACCT})
    assert res.status == 200 and json.loads(raw)["status"] == "deleted"
