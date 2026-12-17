"""MCP list_contacts 的篇幅预算与翻页：limit 不设上界，但结果要装进单个工具结果——超出时截断、
标 truncated，并给 next_offset 续取（与其它点读工具同一口径）。全部用合成联系人。"""
import asyncio
import json

import pytest

from agent_wechat import keys, mcp_budget, mcp_server, private, store, usecases
from test_reader_export_pipeline import ACCT, PW, SELF, enc_db

N = 3000


@pytest.fixture(scope="module")
def contacts_wx(tmp_path_factory):
    """一份含 3000 个联系人的加密 contact.db（真实 sqlcipher 解密链路）。"""
    root = tmp_path_factory.mktemp("contacts-wx")
    wx = root / "wx"
    enc_db(wx / ACCT / "db_storage" / "contact" / "contact.db", {
        "name2id": ("CREATE TABLE name2id (username TEXT)",
                    [(f"user_{i:05d}",) for i in range(N)]),
        "contact": (
            "CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
            "nick_name TEXT, delete_flag INTEGER)",
            [(f"user_{i:05d}", None, f"联系人{i:05d}", f"nick{i:05d}", None)
             for i in range(N)]),
        "chat_room": ("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, "
                      "owner TEXT, ext_buffer BLOB)", []),
    })
    return wx


@pytest.fixture()
def env(tmp_path, monkeypatch, contacts_wx):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "XWECHAT_FILES", contacts_wx)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(keys, "CACHE_FILE", home / "passphrase.json")
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    keys.save_cached_hex(SELF, PW.encode().hex())
    return home


def _call(**args) -> tuple[dict, str]:
    r = asyncio.run(mcp_server.server.call_tool("list_contacts",
                                                {**args, "account": ACCT}))
    return json.loads(r.content[0].text), r.content[0].text


def test_huge_limit_is_cut_to_the_budget_and_pages_on(env):
    res, text = _call(limit=N)
    assert len(text) <= mcp_budget.OUTPUT_CHAR_BUDGET + 200
    got = res["contacts"]
    assert res["truncated"] is True and 0 < len(got) < N
    assert res["next_offset"] == len(got) and "query" in res["hint"]
    nxt, _ = _call(limit=N, offset=res["next_offset"])
    assert nxt["contacts"][0]["username"] == f"user_{len(got):05d}", "续取不重不漏"


def test_small_page_is_not_truncated_but_says_where_to_continue(env):
    res, _ = _call(limit=5, offset=10)
    assert [c["username"] for c in res["contacts"]] == [f"user_{i:05d}" for i in range(10, 15)]
    assert res["truncated"] is False and res["next_offset"] == 15 and "hint" not in res


def test_last_page_has_no_next_offset(env):
    res, _ = _call(limit=50, offset=N - 3)
    assert len(res["contacts"]) == 3 and res["truncated"] is False and "next_offset" not in res


def test_usecase_offset_for_cli(env):
    assert [c["username"] for c in usecases.contacts(limit=2, offset=4, account=ACCT)] == [
        "user_00004", "user_00005"]
    assert usecases.contacts(limit=2, offset=-3, account=ACCT)[0]["username"] == "user_00000"
