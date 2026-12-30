"""读取范围（`scope.ReadScope` / `AGENT_WECHAT_DENY`）：没传 = 按环境变量限制，只有显式
`UNRESTRICTED` 才不限。全部合成数据（加密的合成微信库 + 合成索引），不碰真实数据。"""
from __future__ import annotations

import inspect
import pathlib

import pytest

from agent_wechat import (cli, derived, errors, export, keys, messages, private, purge, search,
                          store, tasks, usecases, vector)
from agent_wechat import scope as scope_mod
from agent_wechat.scope import UNRESTRICTED, ReadScope
from test_reader_export_pipeline import PW, T0, build_shard, enc_db, md5
from test_vector import FakeEmbedder

ACCT = "wxid_testacct01_ab12"
SELF = "wxid_testacct01"
VISIBLE = "wxid_friend01"            # 备注「张三」
HIDDEN = "wxid_abc123def456"         # 备注「李四」，用例里写进 AGENT_WECHAT_DENY
QUERY = "爬山计划"


def _key(chat: str, lid: int) -> str:
    return messages.row_key(ACCT, md5(chat), "message_0.db", lid, T0 + lid)


def _moment(tid: int, user: str, nick: str) -> tuple:
    return (tid, "u", f"<SnsDataItem><TimelineObject><id>P{tid}</id><username>{user}</username>"
                      f"<createTime>{T0 + tid}</createTime><contentDesc>正文</contentDesc>"
                      f"</TimelineObject><LocalExtraInfo><nickname>{nick}</nickname>"
                      "</LocalExtraInfo></SnsDataItem>", None)


@pytest.fixture()
def wx(tmp_path, monkeypatch):
    root, home = tmp_path / "xwechat_files", tmp_path / "home"
    home.mkdir(mode=0o700)
    ds = root / ACCT / "db_storage"
    enc_db(ds / "session" / "session.db", {"SessionTable": (
        "CREATE TABLE SessionTable (username TEXT)", [(VISIBLE,), (HIDDEN,), (SELF,)])})
    enc_db(ds / "contact" / "contact.db", {
        "name2id": ("CREATE TABLE name2id (username TEXT)", [(VISIBLE,), (HIDDEN,)]),
        "contact": ("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
                    "nick_name TEXT, delete_flag INTEGER)",
                    [(VISIBLE, None, "张三", None, None), (HIDDEN, None, "李四", None, None)]),
        "chat_room": ("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, "
                      "owner TEXT, ext_buffer BLOB)", [])})
    enc_db(ds / "sns" / "sns.db", {"SnsTimeLine": (
        "CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT,"
        " pack_info_buf TEXT)",
        [_moment(1, VISIBLE, "张三朋友圈"), _moment(2, HIDDEN, "李四朋友圈")])})
    build_shard(root, ACCT, "message_0.db",
                {chat: [(1, 1, rowid, T0 + 1, f"{QUERY} {mark}", 0),
                        (2, 3, rowid, T0 + 2, "<img/>", 0)]
                 for chat, rowid, mark in ((VISIBLE, 1, "甲"), (HIDDEN, 2, "乙"))},
                [VISIBLE, HIDDEN, SELF])
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(keys, "CACHE_FILE", home / "passphrase.json")
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    monkeypatch.setattr(vector, "default_embedder", FakeEmbedder)
    monkeypatch.delenv("AGENT_WECHAT_DENY", raising=False)
    keys.save_cached_hex(SELF, PW.encode().hex())
    export.run_export(ACCT)
    with store.open() as con:
        for chat in (VISIBLE, HIDDEN):
            con.execute(
                "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
                " engine, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (f"{_key(chat, 2)}|ocr", _key(chat, 2), ACCT, chat, "ocr", f"{QUERY}的截图",
                 "fake", "auto", T0))
    for chat in (VISIBLE, HIDDEN):
        derived.add_claim(ACCT, f"{QUERY}定在周六", evidence=[_key(chat, 1)])
    con = vector.connect()
    try:
        vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    finally:
        con.close()
    monkeypatch.setenv("AGENT_WECHAT_DENY", HIDDEN)
    return home


# ---------------------------------------------------------------- 单元

def test_from_env_strips_drops_empties_and_keeps_order_and_duplicates(monkeypatch):
    monkeypatch.setenv("AGENT_WECHAT_DENY", " 张三 ,,wxid_b, ,wxid_a,wxid_b ")
    assert scope_mod.from_env().entries == ("张三", "wxid_b", "wxid_a", "wxid_b")
    monkeypatch.delenv("AGENT_WECHAT_DENY")
    assert scope_mod.from_env() == UNRESTRICTED


def test_from_env_is_read_every_time_and_or_env_keeps_an_explicit_scope(monkeypatch):
    monkeypatch.setenv("AGENT_WECHAT_DENY", "wxid_a")
    assert scope_mod.or_env(None).entries == ("wxid_a",)
    assert scope_mod.or_env(UNRESTRICTED) is UNRESTRICTED
    monkeypatch.setenv("AGENT_WECHAT_DENY", "wxid_b")
    assert scope_mod.or_env(None).entries == ("wxid_b",)


@pytest.mark.parametrize("entry", [HIDDEN, messages.degraded_chat_id(md5(HIDDEN))])
def test_name_and_degraded_id_are_the_same_chat(entry):
    sc = ReadScope((entry,))
    assert not sc.allows(HIDDEN)
    assert not sc.allows(messages.degraded_chat_id(md5(HIDDEN)))
    assert sc.allows(VISIBLE)
    assert sc.allows(None) and sc.allows("")


def test_ensure_message_and_shown():
    sc = ReadScope((HIDDEN,))
    with pytest.raises(errors.ScopeDenied) as ei:
        sc.ensure(HIDDEN)
    assert str(ei.value) == f"会话 {HIDDEN} 不在读取范围内（AGENT_WECHAT_DENY）"
    assert ei.value.hint == "从 AGENT_WECHAT_DENY 里去掉它，或改用其它会话"
    with pytest.raises(errors.ScopeDenied) as ei:
        sc.ensure(HIDDEN, shown="用户的原样输入")
    assert str(ei.value).startswith("会话 用户的原样输入 ")
    sc.ensure(VISIBLE)
    sc.ensure(None)


def test_sql_fragment_and_params():
    assert UNRESTRICTED.sql("m.chat_md5") == ("", ())
    sc = ReadScope((HIDDEN, VISIBLE, messages.degraded_chat_id(md5(HIDDEN))))
    clause, params = sc.sql("m.chat_md5")
    assert clause == "m.chat_md5 NOT IN (?,?)"
    assert params == tuple(sorted({md5(HIDDEN), md5(VISIBLE)}))


def test_unrestricted_allows_everything():
    assert UNRESTRICTED.entries == () and UNRESTRICTED.denied_md5 == frozenset()
    assert UNRESTRICTED.allows(HIDDEN)
    UNRESTRICTED.ensure(HIDDEN)


# ---------------------------------------------------------------- 忘传 scope 仍受限

def _moments(contact, **kw) -> str:
    res = usecases.moments_export(contact, account=ACCT, **kw)
    return (pathlib.Path(res.out_dir) / "index.html").read_text()


def _export_history(monkeypatch, **kw) -> str:
    seen: list = []
    monkeypatch.setattr(tasks, "start", lambda kind, fn, **meta: seen.append(meta) or "t1")
    usecases.export_history("李四", account=ACCT, **kw)
    return repr(seen)


def _vector_search(chat_id=None, **kw) -> str:
    return repr(vector.semantic_search(QUERY, chat_id=chat_id, account=ACCT,
                                       embedder=FakeEmbedder(), **kw))


def _chats_in_index(**kw) -> str:
    with store.open() as con:
        return repr(store.chats_in_index(con, ACCT, **kw))


def _claim_of(chat: str) -> str:
    return next(c["claim_id"] for c in derived.list_claims(ACCT, scope=UNRESTRICTED)["items"]
                if c["chat_id"] == chat)


def _delete_derived(**kw) -> str:
    return repr(derived.delete_derived(f"{_key(HIDDEN, 2)}|ocr", **kw))


# 点名被拒会话：默认抛错；`UNRESTRICTED` 时结果里有期望的串。(调用, 默认异常, 放开后应见)
REFUSED = {
    "recent_messages": (lambda mp, **kw: repr(usecases.recent_messages(HIDDEN, account=ACCT, **kw)),
                        errors.ScopeDenied, "乙"),
    # export_plan / export_history：点名 chat_id 按文档仍放行，按备注名解析到被拒会话才按找不到处理
    "export_plan": (lambda mp, **kw: repr(usecases.export_plan("李四", account=ACCT, **kw)),
                    errors.ContactNotFound, HIDDEN),
    "export_history": (_export_history, errors.ContactNotFound, HIDDEN),
    "chat_export": (lambda mp, **kw: repr(usecases.chat_export(HIDDEN, account=ACCT, **kw)),
                    errors.ScopeDenied, HIDDEN),
    "message_parts": (lambda mp, **kw: repr(usecases.message_parts(
        HIDDEN, keys=[_key(HIDDEN, 1)], account=ACCT, **kw)), errors.ScopeDenied, _key(HIDDEN, 1)),
    "message_media": (lambda mp, **kw: repr(usecases.message_media(HIDDEN, account=ACCT, **kw)),
                      errors.ScopeDenied, _key(HIDDEN, 2)),
    "media_export": (lambda mp, **kw: repr(usecases.media_export(
        HIDDEN, kinds=["image"], account=ACCT, **kw)), errors.ScopeDenied, HIDDEN),
    "moments_export(contact)": (lambda mp, **kw: _moments(HIDDEN, **kw),
                                errors.ScopeDenied, "李四朋友圈"),
    "search_history(contact)": (lambda mp, **kw: repr(usecases.search_history(
        QUERY, contact=HIDDEN, account=ACCT, **kw)), errors.ScopeDenied, "乙"),
    "semantic_search(contact)": (lambda mp, **kw: repr(usecases.semantic_search(
        QUERY, contact=HIDDEN, account=ACCT, **kw)), errors.ScopeDenied, "乙"),
    "timeline": (lambda mp, **kw: repr(usecases.timeline(HIDDEN, account=ACCT, **kw)),
                 errors.ScopeDenied, "乙"),
    "derived.list_derived(chat)": (lambda mp, **kw: repr(derived.list_derived(
        ACCT, chat=HIDDEN, **kw)), errors.ScopeDenied, HIDDEN),
    "derived.get_derived": (lambda mp, **kw: repr(derived.get_derived(
        f"{_key(HIDDEN, 2)}|ocr", **kw)), errors.ScopeDenied, "截图"),
    "derived.get_claim": (lambda mp, **kw: repr(derived.get_claim(_claim_of(HIDDEN), **kw)),
                          errors.ScopeDenied, "定在周六"),
    "derived.delete_derived": (lambda mp, **kw: _delete_derived(**kw),
                               errors.ScopeDenied, "deleted"),
}


@pytest.mark.parametrize("name", list(REFUSED))
def test_forgetting_the_scope_still_restricts(wx, monkeypatch, name):
    call, exc, seen = REFUSED[name]
    with pytest.raises(exc):
        call(monkeypatch)
    assert seen in call(monkeypatch, scope=UNRESTRICTED)      # 正对照：放开就读得到


# 不点名（或 core 层直接点名、只滤结果不抛错）：默认结果里没有被拒会话，`UNRESTRICTED` 有。
HIDDEN_FROM = {
    "contacts": (lambda **kw: repr(usecases.contacts(account=ACCT, **kw)), HIDDEN),
    "chats": (lambda **kw: repr(usecases.chats(ACCT, **kw)), HIDDEN),
    "moments_export": (lambda **kw: _moments(None, **kw), "李四朋友圈"),
    "search_history": (lambda **kw: repr(usecases.search_history(QUERY, account=ACCT, **kw)),
                       HIDDEN),
    "semantic_search": (lambda **kw: repr(usecases.semantic_search(QUERY, account=ACCT, **kw)),
                        HIDDEN),
    "search.search": (lambda **kw: repr(search.search(QUERY, account=ACCT, **kw)), HIDDEN),
    "search.search(chat_id)": (lambda **kw: repr(search.search(
        QUERY, chat_id=HIDDEN, account=ACCT, **kw)), HIDDEN),
    "search.chat_hit_counts": (lambda **kw: repr(search.chat_hit_counts(
        QUERY, account=ACCT, **kw)), HIDDEN),
    "derived.list_derived": (lambda **kw: repr(derived.list_derived(ACCT, **kw)), HIDDEN),
    "derived.search_derived": (lambda **kw: repr(derived.search_derived(
        QUERY, account=ACCT, **kw)), HIDDEN),
    "derived.search_derived(chat_id)": (lambda **kw: repr(derived.search_derived(
        QUERY, account=ACCT, chat_id=HIDDEN, **kw)), HIDDEN),
    "derived.list_claims": (lambda **kw: repr(derived.list_claims(ACCT, **kw)), HIDDEN),
    "vector.semantic_search": (_vector_search, HIDDEN),
    "vector.semantic_search(chat_id)": (lambda **kw: _vector_search(HIDDEN, **kw), HIDDEN),
    "store.chats_in_index": (_chats_in_index, HIDDEN),
}


@pytest.mark.parametrize("name", list(HIDDEN_FROM))
def test_forgetting_the_scope_still_hides(wx, name):
    call, mark = HIDDEN_FROM[name]
    assert mark not in call()
    assert mark in call(scope=UNRESTRICTED)                   # 正对照


def test_claims_of_a_denied_chat_do_not_count_either(wx):
    assert derived.list_claims(ACCT)["total"] == 1
    assert derived.list_claims(ACCT, scope=UNRESTRICTED)["total"] == 2


def test_a_claim_tied_to_no_chat_is_listed(wx):
    """表里允许 `chat_id` 为空：按编号取得到，列表也要列出来。"""
    with store.open() as con:
        con.execute("UPDATE fact_claim SET chat_id=NULL WHERE chat_id=?", (VISIBLE,))
    page = derived.list_claims(ACCT)
    assert page["total"] == 1 and HIDDEN not in repr(page)
    assert derived.get_claim(page["items"][0]["claim_id"])["chat_id"] is None


def test_writing_a_claim_still_echoes_what_was_written(wx):
    """范围只管读：记一条、改状态都照常交回那一条，不会写完了再报「不在读取范围内」。"""
    c = derived.add_claim(ACCT, "周六出发", evidence=[_key(HIDDEN, 1)])
    assert c["claim"] == "周六出发"
    assert derived.set_claim_status(c["claim_id"], "confirmed")["status"] == "confirmed"


@pytest.mark.parametrize("contact", [HIDDEN, f"md5:{md5(HIDDEN)}"])
def test_naming_a_denied_chat_by_id_can_still_export_it(wx, contact):
    """`export_full_history` 只写本地索引：直接给 id 时不受名单约束（TOOLS「通用约定」）。"""
    plan = usecases.export_plan(contact, account=ACCT)
    assert isinstance(plan, usecases.ExportPlan) and messages.chat_md5(plan.chat_id) == md5(HIDDEN)


# ---------------------------------------------------------------- 接口形状

# 带会话入参却没有 `scope` 的用例，逐个说明理由
NO_SCOPE = {
    "search_messages": "统一检索恒按环境变量（CLI retrieve 与 MCP / 工作台同口径），不给调用方放开",
    "message_context": "同上：CLI context 与 MCP 恒受限",
    "purge_chat_targets": "销毁类：被禁读的会话必须仍能 purge --chat，内部固定 UNRESTRICTED",
    "settle_sync_state": "导出收尾的记账：不读会话内容，chat_id 只用来判断是不是整账号导出",
}


def test_every_read_usecase_takes_a_scope():
    with_chat = {
        name: inspect.signature(fn).parameters
        for name, fn in inspect.getmembers(usecases, inspect.isfunction)
        if not name.startswith("_") and fn.__module__.startswith("agent_wechat.usecases")
        and {"contact", "chat", "chat_id"} & set(inspect.signature(fn).parameters)
    }
    assert {n for n, p in with_chat.items() if "scope" not in p} == set(NO_SCOPE)


def test_every_read_of_derived_text_and_claims_takes_a_scope():
    reads = {name: inspect.signature(fn).parameters
             for name, fn in inspect.getmembers(derived, inspect.isfunction)
             if fn.__module__ == derived.__name__ and name.startswith(("get_", "list_", "search_"))}
    assert set(reads) >= {"get_derived", "list_derived", "search_derived", "get_claim", "list_claims"}
    assert [n for n, p in reads.items() if "scope" not in p] == []


# ---------------------------------------------------------------- 入口

def _cli(capsys, *argv) -> str:
    with pytest.raises(SystemExit) as ei:
        cli.main(list(argv))
    out = capsys.readouterr()
    assert ei.value.code == 0, out
    return out.out


# CLI 是本机用户自己的终端：这些子命令显式不限。(参数, stdout 里应见的串)
CLI_UNRESTRICTED = {
    "contacts": (["contacts"], HIDDEN),
    "recent": (["recent", HIDDEN], "乙"),
    "export": (["export", "--contact", "李四"], "完成"),
    "search": (["search", QUERY], HIDDEN),
    "semantic": (["semantic", QUERY], HIDDEN),
    "derived list": (["derived", "list", "--chat", HIDDEN], HIDDEN),
    "derived search": (["derived", "search", QUERY], HIDDEN),
    "derived show": (["derived", "show", f"{_key(HIDDEN, 2)}|ocr"], HIDDEN),
    "derived delete": (["derived", "delete", f"{_key(HIDDEN, 2)}|ocr"], "deleted"),
    "memory list": (["memory", "list"], HIDDEN),
    "media export": (["media", "export", "--chat", HIDDEN, "--kinds", "image"], HIDDEN),
    "media locate": (["media", "locate", "--chat", HIDDEN], HIDDEN),
    "moments export": (["moments", "export", "--chat", HIDDEN], "已导出 1 条动态"),
    "chat export": (["chat", "export", "--chat", HIDDEN], HIDDEN),
}


@pytest.mark.parametrize("name", list(CLI_UNRESTRICTED))
def test_cli_commands_are_not_scoped(wx, capsys, name):
    argv, seen = CLI_UNRESTRICTED[name]
    by_id = name in ("derived show", "derived delete")               # 按 derivation_id 定位，不带账号
    assert seen in _cli(capsys, *argv, *([] if by_id else ["--account", ACCT]))


def test_cli_memory_show_is_not_scoped(wx, capsys):
    assert HIDDEN in _cli(capsys, "memory", "show", _claim_of(HIDDEN))


def test_cli_retrieve_and_context_stay_scoped(wx, capsys):
    out = _cli(capsys, "retrieve", QUERY, "--account", ACCT)
    assert VISIBLE in out and HIDDEN not in out
    with pytest.raises(SystemExit) as ei:
        cli.main(["context", _key(HIDDEN, 1), "--account", ACCT])
    assert ei.value.code == 1
    assert "不在读取范围内" in capsys.readouterr().err


@pytest.mark.parametrize("contact", [HIDDEN, "李四"])
def test_cli_can_purge_a_denied_chat(wx, monkeypatch, capsys, contact):
    """禁读不等于禁毁：环境变量拒了某会话，`purge --chat` 仍能把它删掉（按 id 或按备注名）。"""
    monkeypatch.setattr(purge, "_run",                        # 不起真实 lsof / tmutil
                        lambda *a, **kw: type("R", (), {"stdout": "", "stderr": "",
                                                        "returncode": 0})())
    monkeypatch.setenv("TMPDIR", str(wx.parent / "tmpdir"))

    def count(chat: str) -> int:
        with store.open() as con:
            return con.execute("SELECT count(*) FROM messages WHERE chat_id=?",
                               (chat,)).fetchone()[0]

    assert count(HIDDEN) == 2
    _cli(capsys, "purge", "--chat", contact, "--account", ACCT, "--yes")
    assert count(HIDDEN) == 0 and count(VISIBLE) == 2
