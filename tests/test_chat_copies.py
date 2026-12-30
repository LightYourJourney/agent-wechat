"""会话副本登记表（`chat_copies`）：`purge --chat` 的计划、删除、核查、立碑都照它走。

红线：本文件每个测试都不得指向真实 ~/.agent-wechat。
"""
from types import SimpleNamespace

import pytest
import sqlite_vec

from agent_wechat import (
    chat_copies,
    cli,
    exclusions,
    keys,
    messages,
    private,
    purge,
    store,
    tasks,
    usecases,
    vector,
)

ACCT = "wxid_testacct01_ab12"
OTHER_ACCT = "wxid_testcontact02_cd34"
CHAT = "wxid_friend01"
OTHER = "wxid_friend02"
SHARD = "message_0.db"


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    monkeypatch.setattr(keys, "CACHE_FILE", home / "passphrase.json")
    monkeypatch.setattr(tasks, "TASKS_FILE", home / "tasks.json")
    monkeypatch.setattr(vector, "MODEL_CACHE_DIR", home / "models")
    monkeypatch.setattr(purge, "_run",
                        lambda *a, **kw: type("R", (), {"stdout": "", "stderr": "",
                                                        "returncode": 0})())
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmpdir"))


@pytest.fixture
def con():
    """建全的库：主库全部表 + 向量表（扩展已加载）。"""
    c = vector.connect()
    yield c
    c.close()


def _msg(account: str, chat_id: str, local_id: int) -> messages.MessageRow:
    return messages.make_row(account=account, chat_md5=messages.chat_md5(chat_id), chat_id=chat_id,
                             shard=SHARD, local_id=local_id, ts=1000 + local_id, msg_type=1,
                             sender_id=None, sender_name=None, is_self=0, content=f"消息 {local_id}",
                             media_hint=None)


def _key(account: str, chat_id: str, local_id: int) -> str:
    return messages.row_key(account, messages.chat_md5(chat_id), SHARD, local_id, 1000 + local_id)


def _display_name(con, account, chat_id, member):
    con.execute("INSERT INTO display_names(account, chat_id, member_key, display_name)"
                " VALUES (?,?,?,'某人')", (account, chat_id, member))


def _claim(con, claim_id, account, chat_id, *evidence):
    con.execute("INSERT INTO fact_claim(claim_id, account, chat_id, claim, status, created_at,"
                " updated_at) VALUES (?,?,?,'某主张','candidate',1,1)", (claim_id, account, chat_id))
    for key in evidence:
        con.execute("INSERT INTO fact_evidence(claim_id, msg_key, role, created_at)"
                    " VALUES (?,?,'support',1)", (claim_id, key))


def _queue(con, key):
    con.execute("INSERT INTO pending_reembed(msg_key, changed_at, reason) VALUES (?,1,'content')",
                (key,))
    con.execute("INSERT INTO reembed_failures(msg_key, attempts, last_error, last_attempt_at)"
                " VALUES (?,1,'boom',1)", (key,))


def _vector(con, table, rowid, account, chat_id, msg_rowid=None):
    emb = sqlite_vec.serialize_float32([0.1] * store.VECTOR_DIM)
    acct_chat = messages.acct_chat(account, messages.chat_md5(chat_id))
    if table == "vec_messages":
        con.execute("INSERT INTO vec_messages(msg_rowid, embedding, acct_chat, account, ts, preview)"
                    " VALUES (?,?,?,?,1,NULL)", (rowid, emb, acct_chat, account))
    else:
        con.execute("INSERT INTO vec_chunks(chunk_rowid, embedding, acct_chat, account, msg_rowid,"
                    " ts) VALUES (?,?,?,?,?,1)", (rowid, emb, acct_chat, account, msg_rowid))


# ---------- 销毁目标是退化 id、副本存的是真名 ----------

def _seed_named_copies(con):
    """两个账号都有 CHAT 的副本、存的都是真名；第二个账号只有名册行。"""
    mine, elsewhere = _key(ACCT, CHAT, 1), _key(ACCT, OTHER, 2)
    store.upsert_batch(con, [_msg(ACCT, CHAT, 1), _msg(ACCT, OTHER, 2)])
    _display_name(con, ACCT, CHAT, "u1")
    _display_name(con, OTHER_ACCT, CHAT, "u1")
    _display_name(con, ACCT, OTHER, "u1")
    # 证据挂在**别的会话**的消息上：只按 msg_key 前缀删够不到它
    _claim(con, "c-mine", ACCT, CHAT, mine, elsewhere)
    _claim(con, "c-null", ACCT, None, elsewhere)
    con.commit()


def test_purging_by_the_degraded_id_removes_rows_stored_under_the_real_name(con):
    _seed_named_copies(con)
    deg = messages.degraded_chat_id(messages.md5_of(CHAT))

    assert store.accounts_holding_chat(con, deg) == sorted([ACCT, OTHER_ACCT])
    before = store.chat_row_counts(con, ACCT, deg)
    assert (before["display_names"], before["claims"]) == (1, 1)

    for account in (ACCT, OTHER_ACCT):
        store.delete_chat(con, account=account, chat_id=deg)
    con.commit()

    assert [tuple(r) for r in con.execute("SELECT account, chat_id FROM display_names")] == \
        [(ACCT, OTHER)]
    assert [tuple(r) for r in con.execute("SELECT claim_id, status FROM fact_claim")] == \
        [("c-null", "candidate")], "chat_id 为 NULL 的主张一条不动"
    assert [r[0] for r in con.execute("SELECT claim_id FROM fact_evidence")] == ["c-null"]
    for account in (ACCT, OTHER_ACCT):
        assert not any(store.chat_row_counts(con, account, deg).values())


def test_purge_by_the_degraded_id_verifies_clean_only_after_the_rows_are_gone(con):
    """整条销毁路（计划 → 执行 → 核查）：计划数得到、执行删得掉、核查为空。"""
    _seed_named_copies(con)
    con.close()
    deg = messages.degraded_chat_id(messages.md5_of(CHAT))

    plan = purge.plan_chat([{"account": ACCT, "chat_id": deg}])
    assert (plan.entries[0].counts["display_names"], plan.entries[0].counts["claims"]) == (1, 1)
    purge.execute_chat(plan)
    res = purge.verify_chat(plan)

    assert res.leftover == () and res.tombstone_ok
    with store.open() as after:
        assert after.execute("SELECT count(*) FROM display_names WHERE account=? AND chat_id=?",
                             (ACCT, CHAT)).fetchone()[0] == 0
        assert after.execute("SELECT count(*) FROM fact_claim WHERE claim_id='c-mine'"
                             ).fetchone()[0] == 0


# ---------- 两张队列表进计划、报告与核查 ----------

def test_queue_tables_show_up_in_plan_report_and_verification(con, monkeypatch, capsys):
    store.upsert_batch(con, [_msg(ACCT, CHAT, 1)])
    _queue(con, _key(ACCT, CHAT, 1))
    _queue(con, _key(ACCT, CHAT, 90))
    con.commit()
    con.close()
    target = [{"account": ACCT, "chat_id": CHAT}]

    plan = purge.plan_chat(target)
    assert (plan.entries[0].counts["reembed_queue"],
            plan.entries[0].counts["reembed_failures"]) == (2, 2)
    leftover = purge.verify_chat(plan).leftover           # 还没删：核查要把它们点出来
    assert f"{ACCT}/{CHAT}:reembed_queue=2" in leftover
    assert f"{ACCT}/{CHAT}:reembed_failures=2" in leftover

    monkeypatch.setattr(usecases, "purge_chat_targets", lambda *a, **kw: target)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", CHAT, "--yes"])
    assert ei.value.code == 0
    plan_out, report_out = capsys.readouterr().out.split("已执行：")
    for label in ("重嵌队列", "重嵌失败记录"):
        assert any(label in line and "2 条" in line and "工作清单，不含正文" in line
                   for line in plan_out.splitlines()), label
        assert any(label in line and "2 行已删除" in line for line in report_out.splitlines()), label


# ---------- 漏登记检查 ----------

_ID_COLUMNS = {"msg_key", "chat_id", "chat_md5", "acct_chat"}
# 带会话标识、但刻意不登记的表 → 理由
_EXEMPT = {"messages_fts": "外部内容 FTS（content='messages'），由 messages 上的触发器跟随"}


def _tables(con) -> list[str]:
    return [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]


def _unregistered(con) -> list[str]:
    registered = {c.table for c in chat_copies.COPIES}
    return [t for t in _tables(con)
            if t not in registered and t not in _EXEMPT
            and _ID_COLUMNS & {r[1] for r in con.execute(f"PRAGMA table_info({t})")}]


def test_every_table_that_names_a_chat_is_registered(con):
    assert _unregistered(con) == []
    missing = ({c.table for c in chat_copies.COPIES} | set(_EXEMPT)) - set(_tables(con))
    assert not missing, f"登记或豁免了库里不存在的表：{missing}"
    con.execute("CREATE TABLE probe_copy (msg_key TEXT)")           # 正对照：漏登记的会被点名
    assert _unregistered(con) == ["probe_copy"]


# ---------- 逐表删空 ----------

# 测试自己认行用的列，**不借 `Copy.where`**。键集必须等于登记表（见下面那条用例）
_ID_COLUMN = {
    "messages": "chat_md5", "vec_messages": "acct_chat", "vec_chunks": "acct_chat",
    "msg_parts": "msg_key", "msg_aux_text": "msg_key", "msg_extras": "msg_key",
    "media_refs": "msg_key", "display_names": "chat_id", "derived_text": "msg_key",
    "fact_claim": "chat_id", "fact_evidence": "msg_key", "derived_tombstone": "msg_key",
    "pending_reembed": "msg_key", "reembed_failures": "msg_key", "watermark": "chat_md5",
    "audit_cursor": "chat_md5",
}
# `_seed_every_table` 给一个会话播下的条数
_SEEDED = {
    "messages": 1, "vectors": 3, "parts": 2, "aux": 2, "extras": 2, "refs": 2, "display_names": 2,
    "derived": 2, "claims": 2, "evidence": 2, "derived_tombstones": 2, "reembed_queue": 2,
    "reembed_failures": 2, "watermark": 1, "audit_cursor": 1,
    "derived_fts_orphans": 0, "aux_fts_orphans": 0, "short_fts_orphans": 0,
}


def _seed_every_table(con, account, chat_id, base):
    """给每张登记的表各播这个会话的行：一条挂在消息上，`msg_key` / 向量类另播一条消息已不在的孤儿；
    只有 `chat_id` 列的两张表另播一条存成退化 id 的。"""
    md5 = messages.md5_of(chat_id)
    store.upsert_batch(con, [_msg(account, chat_id, base + 1)])        # messages + watermark
    mine, orphan = _key(account, chat_id, base + 1), _key(account, chat_id, base + 90)
    rowid = con.execute("SELECT id FROM messages WHERE msg_key=?", (mine,)).fetchone()[0]
    _vector(con, "vec_messages", rowid, account, chat_id)
    _vector(con, "vec_messages", 10_000 + base, account, chat_id)      # 孤儿向量
    _vector(con, "vec_chunks", vector.chunk_key(rowid, 1), account, chat_id, msg_rowid=rowid)
    for key in (mine, orphan):
        store.upsert_msg_parts(con, [(key, 57, None, None, b"<x/>")])
        store.upsert_media_refs(con, [(key, "image", "f" * 32, None)])
        store.upsert_extras(con, [(key, 48, b"<x/>")])
        con.execute("INSERT INTO msg_aux_text(msg_key, kind, text) VALUES (?,'quote','引用原文')",
                    (key,))
        con.execute("INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
                    " engine, status, created_at) VALUES (?,?,?,?,'ocr','识别文本','t','auto',1)",
                    (f"{key}|ocr", key, account, chat_id))
        con.execute("INSERT INTO derived_tombstone(msg_key, kind, deleted_at) VALUES (?,'asr',1)",
                    (key,))
        _queue(con, key)
    for member, stored, key in (("u1", chat_id, mine),
                                ("u2", messages.degraded_chat_id(md5), orphan)):
        _display_name(con, account, stored, member)
        _claim(con, f"{account}-{chat_id}-{member}", account, stored, key)
    con.execute("INSERT INTO audit_cursor(account, shard, chat_md5, audited_local_id, updated_at)"
                " VALUES (?,?,?,1,1)", (account, SHARD, md5))
    con.commit()


def _rows_in(con, table, account, chat_id) -> int:
    md5 = messages.md5_of(chat_id)
    column = _ID_COLUMN[table]
    if column == "msg_key":
        return sum(k.startswith(f"{account}|{md5}|")
                   for (k,) in con.execute(f"SELECT msg_key FROM {table}"))
    if column == "acct_chat":
        return sum(v == f"{account}|{md5}"
                   for (v,) in con.execute(f"SELECT acct_chat FROM {table}"))
    wanted = {chat_id, messages.degraded_chat_id(md5)} if column == "chat_id" else {md5}
    return sum(a == account and v in wanted
               for a, v in con.execute(f"SELECT account, {column} FROM {table}"))


def _by_table(con, account, chat_id) -> dict[str, int]:
    return {t: _rows_in(con, t, account, chat_id) for t in _ID_COLUMN}


@pytest.mark.parametrize("target", [CHAT, messages.degraded_chat_id(messages.md5_of(CHAT))],
                         ids=["real_name", "degraded_id"])
def test_deleting_a_chat_empties_every_registered_table(con, target):
    assert set(_ID_COLUMN) == {c.table for c in chat_copies.COPIES}, "新登记的表要在这里播种"
    _seed_every_table(con, ACCT, CHAT, 0)
    keepers = [(ACCT, OTHER, 100), (OTHER_ACCT, CHAT, 200)]     # 同账号另一会话、另一账号同会话
    for account, chat_id, base in keepers:
        _seed_every_table(con, account, chat_id, base)
    mine = _by_table(con, ACCT, CHAT)
    assert all(mine.values()), f"前提：每张表都播到了 {mine}"
    kept = [_by_table(con, account, chat_id) for account, chat_id, _ in keepers]
    assert store.chat_row_counts(con, ACCT, target) == _SEEDED

    got = store.delete_chat(con, account=ACCT, chat_id=target)
    con.commit()

    assert got == _SEEDED
    assert _by_table(con, ACCT, CHAT) == dict.fromkeys(_ID_COLUMN, 0)
    assert [_by_table(con, account, chat_id) for account, chat_id, _ in keepers] == kept
    assert not any(store.chat_row_counts(con, ACCT, target).values())


# ---------- 核查口径（only_excluded） ----------

@pytest.mark.parametrize("fresh", [False, True], ids=["no_new_message", "new_message_arrived"])
def test_only_excluded_counts(con, fresh, monkeypatch):
    store.upsert_batch(con, [_msg(ACCT, CHAT, 1)])
    mine, unblocked = _key(ACCT, CHAT, 1), _key(ACCT, CHAT, 90)
    rowid = con.execute("SELECT id FROM messages WHERE msg_key=?", (mine,)).fetchone()[0]
    _vector(con, "vec_messages", rowid, ACCT, CHAT)           # 消息在墓碑里
    _vector(con, "vec_messages", 10_000, ACCT, CHAT)          # 消息已不在
    _queue(con, mine)
    _queue(con, unblocked)                                    # 没立碑：不算残留
    _display_name(con, ACCT, CHAT, "u1")
    _claim(con, "c1", ACCT, CHAT)
    con.execute("INSERT INTO audit_cursor(account, shard, chat_md5, audited_local_id, updated_at)"
                " VALUES (?,?,?,1,1)", (ACCT, SHARD, messages.md5_of(CHAT)))
    # 销毁时刻定在第一条上：第二条是销毁之后的新消息
    monkeypatch.setattr(exclusions, "time", SimpleNamespace(time=lambda: 1001))
    exclusions.add(con, [(mine, ACCT, messages.md5_of(CHAT))])
    if fresh:
        store.upsert_batch(con, [_msg(ACCT, CHAT, 2)])
        new_rowid = con.execute("SELECT max(id) FROM messages").fetchone()[0]
        _vector(con, "vec_messages", new_rowid, ACCT, CHAT)   # 新消息的向量不算残留
    con.commit()

    got = store.chat_row_counts(con, ACCT, CHAT, only_excluded=True)

    rebuilt = {k: got[k] for k in ("display_names", "claims", "watermark", "audit_cursor")}
    assert rebuilt == dict.fromkeys(rebuilt, 0 if fresh else 1)
    assert (got["messages"], got["vectors"]) == (1, 2)
    assert (got["reembed_queue"], got["reembed_failures"]) == (1, 1)


# ---------- 孤儿行立碑 ----------

def test_orphans_of_backfilled_tables_are_blocked(con):
    """回填命令会写的三张表：消息没进索引的行也要进清单。"""
    parts, refs, extras = (_key(ACCT, CHAT, n) for n in (91, 92, 93))
    store.upsert_msg_parts(con, [(parts, 57, None, None, b"<x/>")])
    store.upsert_media_refs(con, [(refs, "image", "f" * 32, None)])
    store.upsert_extras(con, [(extras, 48, b"<x/>")])
    store.upsert_msg_parts(con, [(_key(ACCT, OTHER, 94), 57, None, None, b"<x/>")])

    assert exclusions.add_from_side_tables(con, ACCT, CHAT) == 3
    assert {r[0] for r in con.execute("SELECT msg_key FROM exclusions.excluded")} == \
        {parts, refs, extras}
