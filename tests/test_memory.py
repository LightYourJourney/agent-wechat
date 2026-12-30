"""Phase 06：事实记忆的状态机、证据与 purge 生命周期。"""
from __future__ import annotations

import hashlib

import pytest

from agent_wechat import derived, errors, exclusions, messages, private, store

ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_friend01"
T0 = 1700000000


def _key(lid: int) -> str:
    return messages.row_key(ACCT, hashlib.md5(CHAT.encode()).hexdigest(),
                            "message_0.db", lid, T0 + lid)   # 造行时 ts=T0+lid


def _env(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "home")
    with store.open() as con:
        store.upsert_batch(con, [messages.make_row(
            account=ACCT, chat_md5=hashlib.md5(CHAT.encode()).hexdigest(),
            chat_id=CHAT, shard="message_0.db", local_id=1, ts=T0 + 1,
            msg_type=1, sender_id=None, sender_name=None, is_self=0,
            content="周末去爬山", media_hint=None)])


def test_claims_start_as_candidates_and_need_evidence(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    claim = derived.add_claim(ACCT, "周末去爬山", evidence=[_key(1)])
    assert claim["status"] == "candidate", "自动抽取不存在：新增永远是候选"
    assert [e["msg_key"] for e in claim["evidence"]] == [_key(1)]

    with pytest.raises(errors.DerivedInputError):
        derived.add_claim(ACCT, "无证据", evidence=[])
    with pytest.raises(errors.DataNotFound):
        derived.add_claim(ACCT, "证据不存在", evidence=[_key(99)])


def test_status_machine_distinguishes_confirmed_retracted_disputed(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    a = derived.add_claim(ACCT, "事实 A", evidence=[_key(1)])
    b = derived.add_claim(ACCT, "事实 B", evidence=[_key(1)])

    confirmed = derived.set_claim_status(a["claim_id"], "confirmed", now=10)
    assert confirmed["status"] == "confirmed"
    with pytest.raises(errors.DerivedInputError) as ei:
        derived.set_claim_status(a["claim_id"], "candidate"), "确认后不能退回候选"
    # hint 列出的迁移要与判据是同一份：漏掉的那几条会让人以为走不通
    for src, dsts in derived._TRANSITIONS.items():
        listed = next(p for p in ei.value.hint.removeprefix("允许：").split("；") if p.startswith(src + "→"))
        assert set(listed.partition("→")[2].split("/")) == dsts, listed

    disputed = derived.set_claim_status(a["claim_id"], "disputed",
                                        conflicts_with=b["claim_id"], now=11)
    assert disputed["status"] == "disputed"
    assert disputed["conflicts_with"] == b["claim_id"]

    retracted = derived.set_claim_status(a["claim_id"], "retracted", now=12)
    assert retracted["status"] == "retracted"

    with pytest.raises(errors.DerivedInputError):
        derived.set_claim_status(a["claim_id"], "disputed",
                                 conflicts_with=a["claim_id"])
    with pytest.raises(errors.DataNotFound):
        derived.set_claim_status(a["claim_id"], "disputed",
                                 conflicts_with="nope")


def test_listing_and_hard_delete(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    a = derived.add_claim(ACCT, "可删除", evidence=[_key(1)])
    assert derived.list_claims(ACCT)["total"] == 1
    assert derived.delete_claim(a["claim_id"]) is True
    assert derived.list_claims(ACCT)["total"] == 0
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM fact_evidence").fetchone()[0] == 0


def test_purge_retracts_a_claim_whose_evidence_is_destroyed(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    with store.open() as con:
        con.execute(
            "INSERT INTO fact_claim(claim_id, account, chat_id, claim, status,"
            " created_at, updated_at) VALUES('c1',? ,NULL,'无会话主张','confirmed',1,1)",
            (ACCT,))
        con.execute(
            "INSERT INTO fact_evidence(claim_id, msg_key, role, created_at)"
            " VALUES('c1', ?, 'support', 1)", (_key(1),))
        con.commit()
        store.delete_chat(con, account=ACCT, chat_id=CHAT)
        con.commit()
    claim = derived.get_claim("c1")
    assert claim["status"] == "retracted", "证据被销毁后主张不得继续成立"
    assert claim["note"] == "evidence_purged"
    assert claim["evidence"] == []


def test_duplicate_evidence_is_deduped(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    claim = derived.add_claim(ACCT, "重复证据", evidence=[_key(1), _key(1)])
    assert [e["msg_key"] for e in claim["evidence"]] == [_key(1)]


def test_purge_removes_cross_chat_evidence_of_a_deleted_claim(tmp_path, monkeypatch):
    """证据可能挂在别的会话；主张按 chat_id 删除时，它的证据一条都不能留。"""
    _env(tmp_path, monkeypatch)
    other = "wxid_otherchat"
    with store.open() as con:
        store.upsert_batch(con, [messages.make_row(
            account=ACCT, chat_md5=hashlib.md5(other.encode()).hexdigest(),
            chat_id=other, shard="message_0.db", local_id=1, ts=T0 + 1,
            msg_type=1, sender_id=None, sender_name=None, is_self=0,
            content="别的会话", media_hint=None)])
        con.execute(
            "INSERT INTO fact_claim(claim_id, account, chat_id, claim, status,"
            " created_at, updated_at) VALUES('c-cross',?,?,'跨会话','confirmed',1,1)",
            (ACCT, CHAT))
        con.execute(
            "INSERT INTO fact_evidence(claim_id, msg_key, role, created_at)"
            " VALUES('c-cross', ?, 'support', 1)",
            (messages.row_key(ACCT, hashlib.md5(other.encode()).hexdigest(),
                              "message_0.db", 1, T0 + 1),))
        con.commit()
        store.delete_chat(con, account=ACCT, chat_id=CHAT)
        con.commit()
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM fact_evidence").fetchone()[0] == 0
    with pytest.raises(errors.DataNotFound):
        derived.get_claim("c-cross")


def test_evidence_check_and_insert_share_one_write_lock(tmp_path, monkeypatch):
    """证据判据与写入之间不能有窗口：此前判据是自动提交的 SELECT，`purge --chat` 在判完、写之前
    删完证据所在会话的话，主张与证据就落在已销毁的会话上（核查早已报 ✅）。判据：判完到写之间，
    别的连接拿不到写锁。"""
    import sqlite3
    import uuid as _uuid
    _env(tmp_path, monkeypatch)
    real, seen = _uuid.uuid4, []

    def between_check_and_insert():
        other = sqlite3.connect(store.DB_PATH, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            seen.append("别的写者在窗口里拿到了写锁")
            other.rollback()
        except sqlite3.OperationalError:
            seen.append("locked")
        finally:
            other.close()
        return real()
    # 只替掉 derived 模块看到的 uuid4（`tasks.claim` 也用全局 uuid.uuid4，不能误触这个探针）
    import types
    monkeypatch.setattr(derived, "uuid", types.SimpleNamespace(uuid4=between_check_and_insert))
    derived.add_claim(ACCT, "周末去爬山", evidence=[_key(1)])
    assert seen == ["locked"]


@pytest.mark.parametrize("status", ["confirmed", "disputed"])
def test_claim_needs_live_evidence_during_two_stage_purge(tmp_path, monkeypatch, status):
    from agent_wechat import exclusions
    _env(tmp_path, monkeypatch)
    claim = derived.add_claim(ACCT, "候选", evidence=[_key(1)])
    with store.open() as con:
        exclusions.add(con, [(messages.legacy_key(_key(1)), ACCT, messages.md5_of(CHAT))])
    with pytest.raises(errors.DerivedInputError, match="有效证据"):
        derived.set_claim_status(claim["claim_id"], status)
    assert derived.get_claim(claim["claim_id"])["status"] == "candidate"


# ---------------------------------------------------------------- `--chat` 要对得上会话

def _claim_rows() -> int:
    with store.open() as con:
        return con.execute("SELECT count(*) FROM fact_claim").fetchone()[0] \
            + con.execute("SELECT count(*) FROM fact_evidence").fetchone()[0]


@pytest.mark.parametrize("chat", ["张三", "wxid_friend02"], ids=["display_name", "mistyped_id"])
def test_a_chat_that_is_neither_indexed_nor_in_the_roster_is_refused(tmp_path, monkeypatch, chat):
    """写错的会话 id 落进库里，`purge --chat` 那个会话时找不到这条主张，核查却通过。"""
    _env(tmp_path, monkeypatch)
    with store.open() as con:                       # 展示名在名册里有，但它不是会话 id
        store.replace_roster(con, ACCT, [(CHAT, CHAT, "张三")])
    with pytest.raises(errors.DerivedInputError, match="索引和名册里都没有这个会话") as ei:
        derived.add_claim(ACCT, "周末去爬山", evidence=[_key(1)], chat_id=chat)
    assert "username" in ei.value.hint and "联系人查询" in ei.value.hint
    assert "名册" in ei.value.hint          # 名册是缓存：刚加的联系人、从没检索过的机器上可以没有它
    assert _claim_rows() == 0


@pytest.mark.parametrize("chat", [CHAT, f"md5:{hashlib.md5(CHAT.encode()).hexdigest()}"],
                         ids=["username", "degraded"])
def test_an_indexed_chat_is_accepted(tmp_path, monkeypatch, chat):
    _env(tmp_path, monkeypatch)
    assert derived.add_claim(ACCT, "周末去爬山", evidence=[_key(1)],
                             chat_id=chat)["chat_id"] == chat


def test_a_roster_only_chat_and_cross_chat_evidence_are_accepted(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    with store.open() as con:                       # 名册里有、索引里没有消息；证据在别的会话
        store.replace_roster(con, ACCT, [("wxid_friend02", "wxid_friend02", "李四")])
    claim = derived.add_claim(ACCT, "周末去爬山", evidence=[_key(1)], chat_id="wxid_friend02")
    assert claim["chat_id"] == "wxid_friend02"
    assert derived.add_claim(ACCT, "周末去爬山", evidence=[_key(1)])["chat_id"] == CHAT


# ---------------------------------------------------------------- 截断要说

def test_claim_listing_reports_the_real_total_and_truncation(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    with store.open() as con:
        con.executemany(
            "INSERT INTO fact_claim(claim_id, account, chat_id, claim, status, created_at,"
            " updated_at) VALUES (?,?,?,?,?,?,?)",
            [(f"c{i:03}", ACCT, CHAT, f"主张{i}", "confirmed" if i < 3 else "candidate", i, i)
             for i in range(260)])
    res = derived.list_claims(ACCT)
    assert (res["total"], len(res["items"]), res["truncated"]) == (260, 50, True)
    confirmed = derived.list_claims(ACCT, status="confirmed")       # 过滤条件同样作用在 total 上
    assert (confirmed["total"], len(confirmed["items"])) == (3, 3)
    assert "truncated" not in confirmed


def test_a_purged_chat_without_new_messages_is_still_a_known_chat(tmp_path, monkeypatch):
    """销毁过的会话在索引与名册里都没有了，凭别处的证据记它的事仍然可以。"""
    _env(tmp_path, monkeypatch)
    md5 = hashlib.md5(b"wxid_friend02").hexdigest()
    with store.open() as con:
        exclusions.add(con, [(f"{ACCT}|{md5}|message_0.db|1", ACCT, md5)])
    assert derived.add_claim(ACCT, "周末去爬山", evidence=[_key(1)],
                             chat_id="wxid_friend02")["chat_id"] == "wxid_friend02"
