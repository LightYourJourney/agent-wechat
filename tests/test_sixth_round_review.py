"""第六轮全量审查的回归用例（数据目录标记、锁文件不重建/权限、DENY 脱敏与归属、
WebUI 容器路径脱敏、LaunchAgents 容器闸门、混合 chat_id 归并、purge --parts ANN 核查范围）。
全部合成数据。"""
from __future__ import annotations

import hashlib
import pathlib
import sqlite3

import pytest

from agent_wechat import mcp_budget
from agent_wechat import (derived, errors, keys, messages, private, purge, retrieval, store,
                          sync, tasks, usecases, webui)
from agent_wechat.usecases import retrieve as uc_retrieve
from agent_wechat.scope import ReadScope
from test_reader_export_pipeline import PW, build_shard, enc_db

ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_friend01"
BLOCKED = "wxid_blocked"


def _md5(chat: str) -> str:
    return hashlib.md5(chat.encode()).hexdigest()


def _container(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    bundle.mkdir(exist_ok=True)
    monkeypatch.setattr(private, "CONTAINER_DATA", bundle / "Data")
    return bundle


# ================================================================ 1. 数据目录标记

def test_exclusions_journal_is_a_home_marker(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "exclusions.db-journal").write_text("")
    monkeypatch.setattr(private, "HOME_DIR", home)
    private.ensure_home_dirs()
    assert home.is_dir()


# ================================================================ 2. 锁文件：不重建 / 0600

def test_open_append_private_create_false_never_creates_file(tmp_path, monkeypatch):
    _container(tmp_path, monkeypatch)
    missing = tmp_path / "missing.lock"
    with pytest.raises(FileNotFoundError):
        private.open_append_private(missing, create=False)
    assert not missing.exists()


def test_tasks_file_lock_create_false_does_not_recreate_lock(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(tasks, "TASKS_FILE", home / "tasks.json")
    tasks.TASKS_FILE.write_text("{}")
    with pytest.raises(errors.HomeUnavailable):
        with tasks._file_lock(create=False):
            pass
    assert not (home / "tasks.json.lock").exists()


def test_keys_cache_lock_tightens_existing_lock_mode(tmp_path, monkeypatch):
    _container(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    lock = home / "passphrase.json.lock"
    lock.write_text("")
    lock.chmod(0o644)
    with private.open_append_private(lock) as f:
        assert lock.stat().st_mode & 0o777 == 0o600
        assert not f.closed


def test_keys_cache_lock_context_enforces_0600(tmp_path, monkeypatch):
    from agent_wechat import keys
    _container(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(keys, "CACHE_FILE", home / "passphrase.json")
    lock = keys.lock_file()
    lock.write_text("")
    lock.chmod(0o644)
    with keys._cache_lock(lock):
        pass
    assert lock.stat().st_mode & 0o777 == 0o600


# ================================================================ 3. DENY 脱敏与归属

def _wx_contacts(tmp_path, monkeypatch, contacts):
    """合成 contact.db；contacts: [(username, remark)]。"""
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


def test_search_messages_denied_explicit_username_echoes_only_user_input(tmp_path, monkeypatch):
    _wx_contacts(tmp_path, monkeypatch, [("ZhangSan", "张三")])
    monkeypatch.setenv("AGENT_WECHAT_DENY", "ZhangSan")
    with store.open():          # 索引得在：「索引不在」是第一个报出来的错
        pass
    opened: list = []
    real_connect = store.connect
    monkeypatch.setattr(store, "connect", lambda *a: opened.append(1) or real_connect(*a))
    with pytest.raises(errors.ScopeDenied) as ei:
        uc_retrieve.search_messages("x", contact="ZHANGSAN", account=ACCT)
    msg = str(ei.value)
    assert "ZHANGSAN" in msg and "ZhangSan" not in msg
    assert not opened, "入口拒读后不得再刷新名册或查索引"
    monkeypatch.delenv("AGENT_WECHAT_DENY")
    uc_retrieve.search_messages("x", contact="ZHANGSAN", account=ACCT)
    assert opened, "正对照：放行时确实会开索引"


def test_message_context_cross_denied_chat_does_not_leak_chat_id(tmp_path, monkeypatch):
    _wx_contacts(tmp_path, monkeypatch, [(CHAT, "张三")])
    monkeypatch.setenv("AGENT_WECHAT_DENY", BLOCKED)
    key = messages.row_key(ACCT, _md5(BLOCKED), "message_0.db", 1, 1700000000)
    with store.open() as con:
        store.upsert_batch(con, [messages.make_row(
            account=ACCT, chat_md5=_md5(BLOCKED), chat_id=BLOCKED, shard="message_0.db",
            local_id=1, ts=1700000000, msg_type=1, sender_id=None, sender_name=None,
            is_self=0, content="被拒会话正文", media_hint=None)])
    with pytest.raises(errors.DataNotFound) as ei:
        uc_retrieve.message_context(key, contact="张三", account=ACCT)
    assert BLOCKED not in str(ei.value)
    with pytest.raises(errors.ScopeDenied) as ei:
        uc_retrieve.message_context(key, account=ACCT)
    assert BLOCKED not in str(ei.value)


def test_derived_delete_deny_does_not_echo_chat_id(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    key = f"{ACCT}|{_md5(CHAT)}|message_0.db|1|1700000000"
    did = f"{key}|ocr"
    with store.open() as con:
        con.execute(
            "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
            " engine, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (did, key, ACCT, CHAT, "ocr", "x", "e", 1))
        con.commit()
    with pytest.raises(errors.ScopeDenied) as ei:
        derived.delete_derived(did, scope=ReadScope((CHAT,)))
    assert CHAT not in str(ei.value)


# ================================================================ 4. WebUI 错误脱敏

def test_webui_scrubs_container_bundle_abs_path(tmp_path, monkeypatch):
    bundle = _container(tmp_path, monkeypatch)
    text = f"拒绝把数据目录指向微信容器目录（{bundle}）：/tmp/x"
    scrubbed = webui._scrub_abs_paths(text)
    assert str(bundle) not in scrubbed
    assert "bundle" in scrubbed


# ================================================================ 5. LaunchAgents 容器闸门

def test_schedule_install_and_uninstall_refuse_container_dir(tmp_path, monkeypatch):
    bundle = _container(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    container_agents = bundle / "Library" / "LaunchAgents"
    monkeypatch.setattr(private, "launch_agents_dir", lambda: container_agents)
    with pytest.raises(errors.PrivateArtifactRefused):
        sync.schedule_install()
    assert not container_agents.exists()

    container_agents.mkdir(parents=True)
    dest = container_agents / f"{sync.LABEL}.plist"
    dest.write_text("keep")
    with pytest.raises(errors.PrivateArtifactRefused):
        sync.schedule_uninstall()
    assert dest.read_text() == "keep"


def test_schedule_uninstall_removes_dangling_symlink(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    monkeypatch.setattr(private, "launch_agents_dir", lambda: agents)
    dest = agents / f"{sync.LABEL}.plist"
    dest.symlink_to(tmp_path / "does-not-exist")
    assert sync.schedule_uninstall() is True
    assert not dest.is_symlink() and not dest.exists()


# ================================================================ 6. chats_in_index 混合 chat_id 归并

def test_chats_in_index_merges_real_and_degraded_chat_ids():
    degraded = messages.degraded_chat_id(_md5(CHAT))

    def row(lid: int, chat_id: str):
        return messages.make_row(
            account=ACCT, chat_md5=_md5(CHAT), chat_id=chat_id, shard="message_0.db",
            local_id=lid, ts=1700000000 + lid, msg_type=1, sender_id=None,
            sender_name=None, is_self=0, content="x", media_hint=None)

    real_row, deg_row = row(1, CHAT), row(2, degraded)
    with store.open() as con:
        # 绕过 upsert_batch 的自愈：先正常写入，再把第二条改回退化 chat_id，
        # 构造「真假两种 chat_id 并存」的存量行
        store.upsert_batch(con, [real_row, deg_row])
        con.execute("UPDATE messages SET chat_id=? WHERE msg_key=?",
                    (degraded, deg_row["msg_key"]))
        con.commit()
    with store.open() as con:
        got = store.chats_in_index(con, ACCT)
    assert len(got) == 1
    assert got[0]["chat_id"] == CHAT
    assert got[0]["messages"] == 2


# ================================================================ 7. purge --parts ANN 核查范围

def test_ann_left_only_checks_given_accounts(tmp_path, monkeypatch):
    from agent_wechat import vector
    _container(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    other = "wxid_other_account"
    con = vector.connect()
    try:
        con.execute("INSERT INTO vector_state(account, token) VALUES (?, ?)", (ACCT, "t1"))
        con.execute("INSERT INTO vector_state(account, token) VALUES (?, ?)", (other, "t2"))
        con.commit()
    finally:
        con.close()
    ann = vector.ann_dir()
    ann.mkdir(parents=True, exist_ok=True)
    stale_other = vector.ann_files(other)[0]
    stale_other.write_bytes(b"stale other")
    assert any(other in x for x in purge._ann_left(store.DB_PATH))
    assert purge._ann_left(store.DB_PATH, [ACCT]) == []


# ================================================================ 8. 向量嵌入异常翻译

def _vector_env(tmp_path, monkeypatch):
    from agent_wechat import vector
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)
    con = vector.connect()
    try:
        store.upsert_batch(con, [messages.make_row(
            account=ACCT, chat_md5=_md5(CHAT), chat_id=CHAT, shard="message_0.db",
            local_id=1, ts=1700000001, msg_type=1, sender_id=None, sender_name=None,
            is_self=0, content="明天上午开会", media_hint=None)])
        con.commit()
    finally:
        con.close()


def test_build_index_wraps_embedder_inference_error(tmp_path, monkeypatch):
    from agent_wechat import vector
    _vector_env(tmp_path, monkeypatch)

    class Boom:
        def embed(self, texts):
            raise ValueError("onnx boom")

    with pytest.raises(errors.VectorError, match="嵌入推理失败") as ei:
        vector.build_index(embedder=Boom())
    assert "onnx boom" in str(ei.value)


def test_semantic_search_wraps_embed_query_error(tmp_path, monkeypatch):
    from agent_wechat import vector
    _vector_env(tmp_path, monkeypatch)
    good = [1.0] + [0.0] * (vector.DIM - 1)

    class Good:
        def embed(self, texts):
            return [list(good) for _ in texts]

        def embed_query(self, text):
            return list(good)

    vector.build_index(embedder=Good())

    class BoomQuery:
        def embed_query(self, text):
            raise RuntimeError("onnx query boom")

    with pytest.raises(errors.VectorError, match="查询嵌入失败") as ei:
        vector.semantic_search("开会", account=ACCT, embedder=BoomQuery())
    assert "onnx query boom" in str(ei.value)


# ================================================================ 9. 回填分批提交释放写锁

def _wx_messages(tmp_path, monkeypatch, rows):
    wx = tmp_path / "xwechat_files"
    build_shard(wx, ACCT, "message_0.db", {CHAT: rows}, [CHAT])
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    keys.save_cached_hex(private.bare_wxid(ACCT), PW.encode().hex())
    return wx


def _observe_count(table):
    def probe(_n):
        other = sqlite3.connect(store.DB_PATH, timeout=0.5)
        try:
            other.execute("BEGIN IMMEDIATE")
            probe.counts.append(
                other.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
            other.rollback()
        finally:
            other.close()
    probe.counts = []
    return probe


def test_msgextra_rebuild_commits_each_batch(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "BATCH", 1)
    with store.open():
        pass
    _wx_messages(tmp_path, monkeypatch, [
        (i, 48, 1, 100 + i, "<msg><other/></msg>", 0) for i in (1, 2)])
    probe = _observe_count("msg_extras")
    usecases.msgextra_rebuild(account=ACCT, progress=probe)
    assert probe.counts == [1, 2], "第一批提交后其他写者应立刻能拿写锁并看见已提交行"


def test_appmsg_rebuild_parts_commits_each_batch(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "BATCH", 1)
    with store.open():
        pass
    raw = "<msg><appmsg><title>标题</title><type>5</type></appmsg></msg>"
    _wx_messages(tmp_path, monkeypatch, [
        (i, messages.TYPE_APPMSG, 1, 100 + i, raw, 0, None, 1000 + i)
        for i in (1, 2)])
    probe = _observe_count("msg_parts")
    res = usecases.appmsg_rebuild_parts(account=ACCT, progress=probe)
    assert res["parts"] == 2
    assert probe.counts == [1, 2], "第一批提交后其他写者应立刻能拿写锁并看见已提交行"


# ================================================================ 10. MCP 媒体预算与 unanswered

def test_mcp_get_message_media_budget_covers_unanswered(tmp_path, monkeypatch):
    import asyncio
    import json
    from agent_wechat import mcp_server
    _wx_contacts(tmp_path, monkeypatch, [(CHAT, "张三")])
    valid = [messages.row_key(ACCT, _md5(CHAT), "message_0.db", i, 1700000000 + i)
             for i in range(1, 4)]
    with store.open() as con:
        store.upsert_batch(con, [messages.make_row(
            account=ACCT, chat_md5=_md5(CHAT), chat_id=CHAT, shard="message_0.db",
            local_id=i, ts=1700000000 + i, msg_type=messages.TYPE_IMAGE,
            sender_id=None, sender_name=None, is_self=0, content="[图片]",
            media_hint="image") for i in range(1, 4)])
    # 单个未答 key 很长：不能整串反射回去；总数 ≤ MAX_MEDIA_KEYS(500)
    keys = valid + [messages.row_key(ACCT, _md5(CHAT), "message_0.db", i, 1700000000 + i)
                    + "a" * 120 for i in range(10, 10 + 497)]
    monkeypatch.setattr(mcp_budget, "OUTPUT_CHAR_BUDGET", 1500)
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 10**6)
    r = asyncio.run(mcp_server.server.call_tool(
        "get_message_media",
        {"contact": "张三", "keys": ",".join(keys), "account": ACCT}))
    text = r.content[0].text
    data = json.loads(text)
    assert len(text) <= 1500, len(text)
    assert data["truncated"] is True
    assert data["omitted_unanswered"] > 0
    assert len(data["messages"]) >= 1
    assert len(data["unanswered"]) < len(keys)


# ================================================================ 11. 事实记忆证据查询分批

def test_add_claim_batches_evidence_lookup(tmp_path, monkeypatch):
    import contextlib
    rows = [messages.make_row(
        account=ACCT, chat_md5=_md5(CHAT), chat_id=CHAT, shard="message_0.db",
        local_id=i, ts=1700000000 + i, msg_type=1, sender_id=None, sender_name=None,
        is_self=0, content=f"消息{i}", media_hint=None) for i in range(1, 5)]
    with store.open() as con:
        store.upsert_batch(con, rows)
        con.commit()
    queries: list[int] = []
    real_open = derived._writing_index

    @contextlib.contextmanager
    def recording_open():
        with real_open() as con:
            class Proxy:
                def execute(self, sql, params=()):
                    if "SELECT msg_key, chat_id FROM messages WHERE msg_key IN" in sql:
                        queries.append(len(params))
                    return con.execute(sql, params)

                def __getattr__(self, name):
                    return getattr(con, name)

            yield Proxy()

    monkeypatch.setattr(derived, "_writing_index", recording_open)
    monkeypatch.setattr(store, "KEYS_BATCH", 2)
    claim = derived.add_claim(ACCT, "事实", evidence=[r["msg_key"] for r in rows])
    assert len(claim["evidence"]) == 4
    assert queries == [3, 3], "证据存在性查询应按 KEYS_BATCH 分批（2 个键 + account）"
