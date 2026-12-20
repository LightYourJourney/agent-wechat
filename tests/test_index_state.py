"""02-C：「没搜到」要分清是哪一种——按**账号**判索引状态，而不是看整张 messages 表有没有数据。

A、B 两个账号已导入、C 尚未导入：查 C 时，旧的 `index_ready()`（整表有数据 → True）让提示
消失，Agent 看到的是一个与「C 里确实没有匹配」逐字节相同的空结果。
"""
import hashlib

import pytest

from agent_wechat import account, mcp_server, messages, private, reader, store, tasks, usecases

A = "wxid_testacct01_ab12"
B = "wxid_other2222_ab12"
C = "wxid_stub_ab12"
CHAT = "wxid_friend01"
T0 = 1700000000


def _rows(acct, n=3):
    md5 = hashlib.md5(CHAT.encode()).hexdigest()
    return [messages.make_row(
        account=acct, chat_md5=md5, chat_id=CHAT, shard="message_0.db", local_id=i,
        ts=T0 + i, msg_type=1, sender_id=None, sender_name=None, is_self=0,
        content=f"第{i}条 苹果", media_hint=None) for i in range(1, n + 1)]


@pytest.fixture()
def idx(monkeypatch, tmp_path):
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "home")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "home" / "index.db")
    monkeypatch.setattr(private, "account_dirs", lambda: [A, B, C])
    monkeypatch.setattr(account, "resolve_account", lambda a: a or A)
    monkeypatch.delenv("AGENT_WECHAT_DENY", raising=False)

    class _R:
        def __init__(self, acct):
            self._drift = []

        def roster(self):
            return []

        def resolve_one(self, contact, *, prefer_exact=True):
            return CHAT, []

        def display_name(self, chat_id):
            return chat_id

        def display_names(self, ids):
            return {c: c for c in ids}
    monkeypatch.setattr(reader, "MessageReader", _R)
    with store.open() as con:
        store.upsert_batch(con, _rows(A) + _rows(B))
        con.commit()
    return tmp_path


def _note(acct):
    return usecases.index_state(acct).note(export="export_full_history", tasks="get_task_status")


def test_state_distinguishes_imported_and_not_imported_accounts(idx):
    assert usecases.index_state(A).state == "imported"
    assert usecases.index_state(B).state == "imported"
    st = usecases.index_state(C)
    assert st.state == "account_not_imported" and st.account == C


def test_no_index_file(idx):
    store.DB_PATH.unlink()
    assert usecases.index_state(A).state == "no_index"


def test_unreadable_index_is_unavailable_not_empty(idx):
    store.DB_PATH.write_bytes(b"this is not a sqlite database" * 100)
    st = usecases.index_state(A)
    assert st.state == "unavailable"
    assert "不代表没有记录" in _note(A)["hint"]


def test_running_export_means_building(idx):
    with tasks.claim("export", account=C):
        assert usecases.index_state(C).state == "building"
        assert usecases.index_state(A).state == "imported"          # 别的账号的任务不相干
    with tasks.claim("export", account=None):                       # 不限账号的导出
        assert usecases.index_state(C).state == "building"
    assert usecases.index_state(C).state == "account_not_imported"


@pytest.mark.parametrize("status", ["partial", "failed", "source_unavailable"])
def test_last_sync_not_clean_means_incomplete(idx, status):
    with store.open() as con:
        store.record_sync_state(con, A, started_at=1, finished_at=2, status=status,
                                error=None, stats="{}")
        con.commit()
    assert usecases.index_state(A).state == "incomplete"
    assert usecases.index_state(B).state == "imported"


def test_last_sync_ok_is_plain_imported(idx):
    with store.open() as con:
        store.record_sync_state(con, A, started_at=1, finished_at=2, status="ok",
                                error=None, stats="{}")
        con.commit()
    assert usecases.index_state(A).state == "imported"


def test_note_is_empty_for_a_genuine_no_match(idx):
    assert _note(A) == {}


# ---- MCP 信封：同样的 0 命中，不同的原因要看得出来 ----

def test_search_history_on_unimported_account_says_so(idx):
    res = mcp_server.search_history("苹果", account=C)
    assert res["total"] == 0
    assert res["index_state"] == "account_not_imported"
    assert "export_full_history" in res["hint"] and C in res["hint"]


def test_search_history_genuine_no_match_has_no_state_noise(idx):
    res = mcp_server.search_history("不存在的词", account=A)
    assert res["total"] == 0 and "index_state" not in res and "hint" not in res


def test_search_history_hit_in_other_account_not_leaked(idx):
    r = mcp_server.search_history("苹果", account=A)
    assert r.get("total") == 3, r
    assert mcp_server.search_history("苹果", account=C)["total"] == 0


def test_search_messages_on_unimported_account_says_so(idx):
    res = mcp_server.search_messages("苹果", account=C, mode="keyword")
    assert res["total"] == 0 and res["index_state"] == "account_not_imported"
    assert "index_state" not in mcp_server.search_messages("不存在的词", account=A,
                                                           mode="keyword")


def test_building_wins_over_not_imported_in_the_envelope(idx):
    with tasks.claim("export", account=C):
        res = mcp_server.search_history("苹果", account=C)
    assert res["index_state"] == "building" and "get_task_status" in res["hint"]


def test_get_message_media_empty_on_unimported_account(idx):
    res = mcp_server.get_message_media(CHAT, account=C)
    assert res["messages"] == [] and res["index_state"] == "account_not_imported"
    res = mcp_server.get_message_media(CHAT, account=A)
    assert "index_state" not in res


# ---- CLI：同样的 0 命中，同一份判定（`usecases.index_state`），说明走 stderr ----

def _cli(argv, capsys):
    from agent_wechat import cli
    with pytest.raises(SystemExit) as ei:
        cli.main(argv)
    rc = ei.value.code
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def test_cli_search_on_unimported_account_says_so_on_stderr(idx, capsys):
    rc, out, err = _cli(["search", "苹果", "--account", C], capsys)
    assert rc == 0 and "total=0" in out
    assert "还没有导入记录" in err and C in err and "agent-wechat export" in err
    assert "export_full_history" not in err           # MCP 的工具名不进 CLI


def test_cli_search_genuine_no_match_and_hits_stay_quiet(idx, capsys):
    rc, out, err = _cli(["search", "不存在的词", "--account", A], capsys)
    assert rc == 0 and "total=0" in out and err == ""
    rc, out, err = _cli(["search", "苹果", "--account", A], capsys)
    assert "total=3" in out and err == ""


def test_cli_search_building_names_the_task(idx, capsys):
    with tasks.claim("export", account=C):
        rc, out, err = _cli(["search", "苹果", "--account", C], capsys)
    assert "正在进行" in err and "agent-wechat export" not in err.split("正在进行")[0]


def test_cli_retrieve_zero_hits_keeps_stdout_json_clean(idx, capsys):
    import json
    rc, out, err = _cli(["retrieve", "苹果", "--account", C, "--mode", "keyword"], capsys)
    assert json.loads(out)["total"] == 0              # stdout 仍可被脚本直接解析
    assert "还没有导入记录" in err
    rc, out, err = _cli(["retrieve", "不存在的词", "--account", A, "--mode", "keyword"], capsys)
    assert err == ""


def test_cli_semantic_zero_hits_says_why_before_the_existing_hint(idx, capsys, monkeypatch):
    empty = {"mode": "semantic", "total": 0, "hits": [], "degraded": [],
             "hint": "候选都在默认距离上限之外"}
    monkeypatch.setattr(usecases, "semantic_search", lambda *a, **k: dict(empty))
    rc, out, err = _cli(["semantic", "苹果", "--account", C], capsys)
    assert "还没有导入记录" in err and "候选都在默认距离上限之外" in err
    assert err.index("还没有导入记录") < err.index("候选都在默认距离上限之外")
    rc, out, err = _cli(["semantic", "苹果", "--account", A], capsys)
    assert "还没有导入记录" not in err and "候选都在默认距离上限之外" in err
