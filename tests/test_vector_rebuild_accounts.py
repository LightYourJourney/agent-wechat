"""第八轮审查：构建锁忙改抛 VectorBusy、按账号 rebuild 的 meta 账目与「覆盖全部账号走整表重建」、
向量构建的账号校验看索引、重嵌后继按写锁下重读的行查、乱序入库的上文前缀与后继投递。

真实 sqlite-vec + 假 embedder，全部在 tmp 里；不下载模型、不碰真实用户库。
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import time

import pytest

from agent_wechat import errors, messages, private, store, tasks, usecases, vector

from test_vector import FakeEmbedder, vec

T0 = 1700000000
ACCT = "wxid_testacct01"
ACCT_B = "wxid_testacct02"
CHAT = "wxid_friend01"
CHAT_MD5 = hashlib.md5(CHAT.encode()).hexdigest()


def _row(lid: int, content: str, *, ts: int | None = None, acct: str = ACCT,
         chat_id: str = CHAT, msg_type: int = 1):
    return messages.make_row(
        account=acct, chat_md5=CHAT_MD5, chat_id=chat_id, shard="message_0.db",
        local_id=lid, ts=T0 + lid if ts is None else ts, msg_type=msg_type,
        sender_id=None, sender_name=None, is_self=0, content=content, media_hint=None)


def _key(lid: int, *, ts: int | None = None, acct: str = ACCT) -> str:
    return messages.row_key(acct, CHAT_MD5, "message_0.db", lid, T0 + lid if ts is None else ts)


def _texts(fake) -> list[str]:
    return [t for batch in fake.calls for t in batch]


def _last_text(fake, content: str) -> str | None:
    """这条正文**最后一次**被嵌入时的 doc_text。"""
    hits = [t for t in _texts(fake) if t.endswith(f"| {content}")]
    return hits[-1] if hits else None


def _meta(con):
    return con.execute("SELECT embedded, skipped FROM vector_meta WHERE model_id=?",
                       (vector.MODEL_ID,)).fetchone()


def _vec_total(con, acct: str | None = None) -> int:
    if acct is None:
        return con.execute("SELECT count(*) FROM vec_messages").fetchone()[0]
    return con.execute("SELECT count(*) FROM vec_messages WHERE account=?", (acct,)).fetchone()[0]


@pytest.fixture()
def con(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)
    c = vector.connect()
    yield c
    c.close()


@pytest.fixture()
def traced(monkeypatch):
    """记下构建连接执行过的全部 SQL（判断走的是整表 DROP 还是按账号 DELETE）。"""
    stmts: list[str] = []
    real = vector.connect

    def connect():
        c = real()
        c.set_trace_callback(stmts.append)
        return c

    monkeypatch.setattr(vector, "connect", connect)
    return stmts


def _dropped(stmts) -> bool:
    return any("DROP TABLE IF EXISTS vec_messages" in s for s in stmts)


def _partial(stmts) -> bool:
    return any("DELETE FROM vec_messages WHERE account" in s for s in stmts)


# ---------------------------------------------------------------- 1. 构建锁忙 → VectorBusy

def test_lock_held_raises_vector_busy(con):
    store.upsert_batch(con, [_row(1, "第一句正文")])
    lock = vector.lock_file()
    with open(lock, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        with pytest.raises(errors.VectorBusy) as ei:
            vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
        fcntl.flock(f, fcntl.LOCK_UN)
    assert "另一条构建" in str(ei.value) and "另一个向量构建正在进行" in (ei.value.hint or "")


# ---------------------------------------------------------------- 2. 按账号 rebuild 的 meta 账目

def test_interrupted_partial_rebuild_recounts_embedded(con):
    """乙只有图片（有水位线、没有向量）⇒ 甲的 rebuild 走按账号清理；中途失败后 embedded 必须是
    表里真实的 0，语义检索报「索引为空」而不是静默 total 0。"""
    store.upsert_batch(con, [_row(1, "甲的第一句"), _row(2, "甲的第二句"),
                             _row(1, "[image]", acct=ACCT_B, msg_type=3)])
    vector.build_index(embedder=FakeEmbedder())
    assert _meta(con)["embedded"] == 2

    class Boom(FakeEmbedder):
        def embed(self, texts):
            raise RuntimeError("嵌入中途失败")

    with pytest.raises(RuntimeError):
        vector.build_index(accounts=[ACCT], rebuild=True, embedder=Boom())
    assert _vec_total(con) == 0
    assert _meta(con)["embedded"] == 0
    with pytest.raises(errors.VectorIndexEmpty):
        vector.semantic_search("第一句", account=ACCT, embedder=FakeEmbedder())


def test_partial_rebuild_does_not_double_count_skipped(con):
    store.upsert_batch(con, [_row(1, "甲的第一句"), _row(2, "[image]", msg_type=3),
                             _row(1, "乙的第一句", acct=ACCT_B),
                             _row(2, "[image]", acct=ACCT_B, msg_type=3)])
    vector.build_index(embedder=FakeEmbedder())
    assert tuple(_meta(con)) == (2, 2)
    vector.build_index(accounts=[ACCT], rebuild=True, embedder=FakeEmbedder())
    assert tuple(_meta(con)) == (2, 2), "甲跳过的那一行被重复计了"


# ---------------------------------------------------------------- 3. 覆盖全部账号 → 整表重建

def test_rebuild_listing_every_account_takes_drop_path(con, traced):
    store.upsert_batch(con, [_row(1, "甲的第一句"), _row(2, "甲的第二句")])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    traced.clear()
    res = vector.build_index(accounts=[ACCT], rebuild=True, embedder=FakeEmbedder())
    assert _dropped(traced) and not _partial(traced)
    assert res["embedded_this_run"] == 2 and tuple(_meta(con)) == (2, 0)


@pytest.mark.parametrize("where", ["vec", "watermark", "pending", "failures"])
def test_rebuild_keeps_partial_path_when_another_account_is_anywhere(con, traced, where):
    """乙只出现在某一张表里，也不算「覆盖全部账号」：不许整表 DROP 把它带走。"""
    store.upsert_batch(con, [_row(1, "甲的第一句")])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    other_key = messages.row_key(ACCT_B, CHAT_MD5, "message_0.db", 1, T0 + 1)
    if where == "vec":
        con.execute(vector._INSERT_VEC, (999, vector._sqlite_vec().serialize_float32(vec(1.0)),
                                         f"{ACCT_B}|{CHAT_MD5}", ACCT_B, T0, ""))
    elif where == "watermark":
        con.execute("INSERT INTO vector_watermark VALUES (?,?,5,0)", (vector.MODEL_ID, ACCT_B))
    elif where == "pending":
        con.execute("INSERT INTO pending_reembed(msg_key, changed_at, reason) VALUES (?,0,'content')",
                    (other_key,))
    else:
        con.execute("INSERT INTO reembed_failures VALUES (?,1,'x',0)", (other_key,))
    con.commit()
    traced.clear()
    vector.build_index(accounts=[ACCT], rebuild=True, embedder=FakeEmbedder())
    assert _partial(traced) and not _dropped(traced)
    if where == "vec":
        assert _vec_total(con, ACCT_B) == 1
    elif where == "watermark":
        assert vector._vector_watermark(con, ACCT_B) == 5
    elif where == "pending":
        assert con.execute("SELECT count(*) FROM pending_reembed").fetchone()[0] == 1
    else:
        assert con.execute("SELECT count(*) FROM reembed_failures").fetchone()[0] == 1


# ---------------------------------------------------------------- 4. 账号校验看索引

def _wait_done(tid, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = tasks.status(tid)
        if st["status"] != "running":
            return st
        time.sleep(0.01)
    raise AssertionError(f"任务 {tid} 未在 {timeout}s 内结束")


def test_build_vector_index_validates_account_against_index(con, monkeypatch):
    # 不可嵌入的图片行：账号校验看索引有行，但任务执行不碰嵌入模型
    store.upsert_batch(con, [_row(1, "[image]", msg_type=3)])
    con.commit()
    monkeypatch.setattr(private, "account_dirs", lambda: [])     # 微信账号目录一个都没有
    # 不装 [semantic] 时 vector.build_index 拿到默认 embedder 就先报「未安装 fastembed」，
    # 与行内容无关；换成假 embedder，基础安装（CI base-install）下也照样跑到任务完成
    monkeypatch.setattr(vector, "default_embedder", FakeEmbedder)
    res = usecases.build_vector_index(account=ACCT)
    assert res["status"] == "running" and res["task_id"]
    st = _wait_done(res["task_id"])
    assert st["status"] == "done", st
    assert (st["kind"], st["account"], st["rebuild"]) == ("vector", ACCT, False)
    with pytest.raises(errors.AccountNotFound, match="索引里没有"):
        usecases.build_vector_index(account=ACCT_B)
    assert [r.get("account") for r in tasks.status()] == [ACCT]


def test_build_vector_index_without_index_reports_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)
    with pytest.raises(errors.IndexMissing):
        usecases.build_vector_index(account=ACCT)
    assert not store.DB_PATH.exists(), "校验不许凭空建库"
    assert tasks.status() == []


def test_cli_vector_build_validates_account_against_index(con, monkeypatch):
    from agent_wechat import cli
    store.upsert_batch(con, [_row(1, "甲的第一句")])
    con.commit()
    monkeypatch.setattr(private, "account_dirs", lambda: [])
    calls: list = []
    monkeypatch.setattr(vector, "build_index", lambda **kw: calls.append(kw) or
                        {"embedded_this_run": 0, "skipped_this_run": 0})
    with pytest.raises(errors.AccountNotFound, match="索引里没有"):
        cli.cmd_vector_build(argparse.Namespace(account=ACCT_B, rebuild=True))
    assert calls == []
    assert cli.cmd_vector_build(argparse.Namespace(account=ACCT, rebuild=False)) == 0
    assert calls and calls[0]["accounts"] == [ACCT]


# ---------------------------------------------------------------- 5. 后继按写锁下重读的行查

def test_successor_enqueued_after_chat_renamed_during_embed(con):
    """嵌入窗口内会话名从 `md5:<hex>` 修成真名：后继要按重读的行查，否则 prefix 重嵌永不投递。"""
    degraded = messages.degraded_chat_id(CHAT_MD5)
    store.upsert_batch(con, [_row(1, "第一句原文", chat_id=degraded),
                             _row(2, "第二句正文", chat_id=degraded)])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(con, [_row(1, "第一句改后", chat_id=degraded)])
    con.commit()

    class RenameDuringEmbed(FakeEmbedder):
        def embed(self, texts):
            if not self.calls:
                con.execute("UPDATE messages SET chat_id=? WHERE chat_md5=?", (CHAT, CHAT_MD5))
                con.commit()
            return super().embed(texts)

    fake = RenameDuringEmbed()
    vector.build_index(accounts=[ACCT], embedder=fake)
    assert "上文: 第一句改后" in (_last_text(fake, "第二句正文") or ""), _texts(fake)
    assert store.reembed_queue_stats(con, ACCT)["pending"] == 0


# ---------------------------------------------------------------- 6. 乱序入库

def _expected(con, content: str) -> str:
    row = con.execute(vector._DIRTY_ROW_SQL.replace("msg_key=?", "content=?"),
                      (content,)).fetchone()
    return vector.doc_text(row, vector._prev_text(con, row))


def test_late_insert_gets_time_prefix_and_successor_is_reembedded(con):
    store.upsert_batch(con, [_row(1, "甲消息", ts=T0 + 10), _row(3, "丙消息", ts=T0 + 30)])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(con, [_row(2, "乙消息", ts=T0 + 20)])       # 较早的消息后入库
    con.commit()
    fake = FakeEmbedder()
    vector.build_index(accounts=[ACCT], embedder=fake)
    assert "上文: 甲消息" in _last_text(fake, "乙消息")
    assert "上文: 乙消息" in (_last_text(fake, "丙消息") or ""), "原后继没被投递重嵌"
    rid = con.execute("SELECT id FROM messages WHERE content='丙消息'").fetchone()[0]
    assert con.execute("SELECT preview FROM vec_messages WHERE msg_rowid=?",
                       (rid,)).fetchone()[0] == "乙消息"
    assert store.reembed_queue_stats(con, ACCT)["pending"] == 0


def test_late_insert_after_newer_one_in_same_run(con):
    """同一轮里先入库较新的丁、再入库较早的乙：乙的上文不能是丁（按 id 推进的前缀）。"""
    store.upsert_batch(con, [_row(1, "甲消息", ts=T0 + 10), _row(3, "丙消息", ts=T0 + 30)])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(con, [_row(4, "丁消息", ts=T0 + 40)])
    store.upsert_batch(con, [_row(2, "乙消息", ts=T0 + 20)])
    store.upsert_batch(con, [_row(5, "戊消息", ts=T0 + 50)])
    con.commit()
    fake = FakeEmbedder()
    vector.build_index(accounts=[ACCT], embedder=fake)
    for c in ("乙消息", "丙消息", "丁消息", "戊消息"):
        assert _last_text(fake, c) == _expected(con, c), (c, _texts(fake))
    assert store.reembed_queue_stats(con, ACCT)["pending"] == 0


def test_full_build_with_out_of_order_ids_matches_time_prefix(con):
    store.upsert_batch(con, [_row(3, "丙消息", ts=T0 + 30)])
    store.upsert_batch(con, [_row(1, "甲消息", ts=T0 + 10)])
    store.upsert_batch(con, [_row(2, "乙消息", ts=T0 + 20)])
    store.upsert_batch(con, [_row(4, "丁消息", ts=T0 + 40)])
    con.commit()
    fake = FakeEmbedder()
    vector.build_index(accounts=[ACCT], embedder=fake)
    for c in ("甲消息", "乙消息", "丙消息", "丁消息"):
        assert _last_text(fake, c) == _expected(con, c), (c, _texts(fake))
    assert store.reembed_queue_stats(con, ACCT)["pending"] == 0
