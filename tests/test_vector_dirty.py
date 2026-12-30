"""Phase 03：向量索引一致性与重嵌队列。

真实 sqlite-vec + 假 embedder（`test_vector.FakeEmbedder`），全部在 tmp 里；不下载模型、
不碰真实用户库。要验证「改写后局部重嵌」，就必须能改 `messages`——所以每条用例自己种数据。
"""
from __future__ import annotations

import hashlib

import pytest
import sqlite_vec

from agent_wechat import errors, exclusions, messages, private, purge, store, vector

from test_vector import FakeEmbedder, vec

T0 = 1700000000
ACCT = "acct_a"
ACCT_B = "acct_b"
CHAT = "wxid_friend01"
CHAT_MD5 = hashlib.md5(CHAT.encode()).hexdigest()


def _row(acct: str, chat: str, lid: int, content: str, *, msg_type: int = 1,
         ts: int | None = None):
    return messages.make_row(
        account=acct, chat_md5=hashlib.md5(chat.encode()).hexdigest(), chat_id=chat,
        shard="message_0.db", local_id=lid, ts=T0 + lid if ts is None else ts,
        msg_type=msg_type, sender_id=None, sender_name=None, is_self=0,
        content=content, media_hint=None)


def _key(lid: int, acct: str = ACCT, chat: str = CHAT) -> str:
    return messages.row_key(acct, hashlib.md5(chat.encode()).hexdigest(),
                            "message_0.db", lid, T0 + lid)   # `_row` 的 ts 就是 T0+lid


@pytest.fixture()
def con(tmp_path, monkeypatch):
    """真实 sqlite-vec 连接（行工厂 sqlite3.Row），每例独立 index.db。"""
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)
    c = vector.connect()
    yield c
    c.close()


def _seed(c, texts, acct=ACCT, chat=CHAT):
    rows = [_row(acct, chat, i, t) for i, t in enumerate(texts, 1)]
    store.upsert_batch(c, rows)
    return rows


def _texts(fake) -> list[str]:
    return [t for batch in fake.calls for t in batch]


def _vec_count(c, acct=ACCT, chat=CHAT) -> int:
    return c.execute("SELECT count(*) FROM vec_messages WHERE acct_chat=?",
                     (f"{acct}|{hashlib.md5(chat.encode()).hexdigest()}",)).fetchone()[0]


# ---------------------------------------------------------------- sqlite-vec 能力探针

def test_vec0_supports_delete_insert_and_rollback(con):
    """任务书 §2：钉住我们**实际依赖**的 vec0 行为，别假设 UPDATE 语义。"""
    c = con
    c.execute("INSERT INTO vec_messages(msg_rowid, embedding, acct_chat, account, ts, preview)"
              " VALUES (1, ?, 'a|c', 'a', 1, '')",
              (sqlite_vec.serialize_float32(vec(1.0)),))
    c.commit()
    assert c.execute("SELECT count(*) FROM vec_messages WHERE msg_rowid=1").fetchone()[0] == 1

    # 事务内删除 → 回滚 → 行还在（我们依赖「向量写与队列删在同一事务」）
    c.execute("BEGIN IMMEDIATE")
    c.execute("DELETE FROM vec_messages WHERE msg_rowid=1")
    c.rollback()
    assert c.execute("SELECT count(*) FROM vec_messages WHERE msg_rowid=1").fetchone()[0] == 1

    # 先删后插（本模块采用的更新路径）
    c.execute("DELETE FROM vec_messages WHERE msg_rowid=1")
    c.execute("INSERT INTO vec_messages(msg_rowid, embedding, acct_chat, account, ts, preview)"
              " VALUES (1, ?, 'a|c', 'a', 1, 'new')",
              (sqlite_vec.serialize_float32(vec(0.5)),))
    c.commit()
    assert c.execute("SELECT preview FROM vec_messages WHERE msg_rowid=1").fetchone()[0] == "new"


# ---------------------------------------------------------------- 局部重嵌 vs 全量

def test_a_single_edit_reembeds_only_that_row_and_its_successor(con):
    """一条旧消息改写：只重嵌它 + 因前缀依赖而过时的后继，**不重建整库**。"""
    c = con
    _seed(c, ["第一句正文", "第二句正文", "第三句正文"])
    first = FakeEmbedder()
    assert vector.build_index(accounts=[ACCT], embedder=first)["embedded_this_run"] == 3

    store.upsert_batch(c, [_row(ACCT, CHAT, 2, "改后的第二句")])
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 1

    local = FakeEmbedder()
    assert vector.build_index(accounts=[ACCT], embedder=local)["embedded_this_run"] == 2
    text = _texts(local)
    assert len(text) == 2, f"只该重嵌两条，实际 {text}"
    assert any("改后的第二句" in t for t in text)
    assert any("上文: 改后的第二句" in t for t in text), "后继的上文前缀必须跟着更新"

    # 全量重建做对照：调用次数 = 全部消息数（不编造「快了多少」）
    full = FakeEmbedder()
    vector.build_index(accounts=[ACCT], rebuild=True, embedder=full)
    assert len(_texts(full)) == 3

    assert store.reembed_queue_stats(c, ACCT)["pending"] == 0
    assert _vec_count(c) == 3


def test_repeated_edits_before_consumption_coalesce(con):
    c = con
    _seed(c, ["甲方正文", "乙方正文"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    for i in range(3):
        store.upsert_batch(c, [_row(ACCT, CHAT, 1, f"第{i}次改写")])
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 1, "队列是集合，不是日志"
    fake = FakeEmbedder()
    vector.build_index(accounts=[ACCT], embedder=fake)
    assert any("第2次改写" in t for t in _texts(fake)), "消费的是**当前**内容"


# ---------------------------------------------------------------- 失败与恢复

def test_embed_failure_keeps_the_queue_and_records_attempts(con):
    c = con
    _seed(c, ["一条正文"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(c, [_row(ACCT, CHAT, 1, "改后正文")])

    class Boom(FakeEmbedder):
        def embed(self, texts):
            raise RuntimeError("模型炸了")

    with pytest.raises(errors.VectorError):
        vector.build_index(accounts=[ACCT], embedder=Boom())
    stats = store.reembed_queue_stats(c, ACCT)
    assert stats["pending"] == 1 and stats["failed"] == 1 and stats["max_attempts"] == 1
    # 失败不能丢工作：换一个好 embedder 就收敛
    good = FakeEmbedder()
    vector.build_index(accounts=[ACCT], embedder=good)
    stats = store.reembed_queue_stats(c, ACCT)
    assert (stats["pending"], stats["failed"], stats["max_attempts"]) == (0, 0, 0)
    assert stats["by_reason"] == {}
    assert any("改后正文" in t for t in _texts(good))


def test_bounded_drain_resumes_after_a_restart(con):
    c = con
    _seed(c, ["甲方", "乙方", "丙方", "丁方"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    for lid in range(1, 5):
        store.upsert_batch(c, [_row(ACCT, CHAT, lid, f"改{lid}")])
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 4

    fake = FakeEmbedder()
    first = vector.apply_dirty(c, accounts=[ACCT], limit=2, embedder=fake)
    assert first["embedded"] == 2
    assert store.reembed_queue_stats(c, ACCT)["pending"] >= 2

    # 「重启」：新连接接着消费，不从头再来
    fresh = vector.connect()
    try:
        rest = vector.apply_dirty(fresh, accounts=[ACCT], limit=10, embedder=fake)
        assert rest["embedded"] >= 2
        assert store.reembed_queue_stats(fresh, ACCT)["pending"] == 0
    finally:
        fresh.close()


# ---------------------------------------------------------------- 陈旧 / 销毁保护

def test_purged_chat_does_not_get_vecs_back(con):
    c = con
    _seed(c, ["甲方正文", "乙方正文"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(c, [_row(ACCT, CHAT, 1, "改后")])
    purge.execute_chat(purge.plan_chat(
        [{"account": ACCT, "chat_id": CHAT, "chat_md5": CHAT_MD5}]))

    assert store.reembed_queue_stats(c, ACCT)["pending"] == 0, "purge 连队列一起清"
    fake = FakeEmbedder()
    vector.build_index(accounts=[ACCT], embedder=fake)
    assert _vec_count(c) == 0
    assert _texts(fake) == [], "被销毁的数据一条都不许重嵌"


def test_excluded_message_is_dropped_not_embedded(con):
    c = con
    key = _key(1)
    exclusions.add(c, [(key, ACCT, CHAT_MD5)])
    c.commit()
    store.enqueue_reembed(c, key)
    c.commit()
    fake = FakeEmbedder()
    stats = vector.apply_dirty(c, accounts=[ACCT], embedder=fake)
    assert stats["dropped"] == 1 and stats["embedded"] == 0
    assert _texts(fake) == []
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 0


def test_type_change_removes_the_old_vector(con):
    c = con
    _seed(c, ["会被改成图片"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    assert _vec_count(c) == 1
    store.upsert_batch(c, [_row(ACCT, CHAT, 1, "[image]", msg_type=messages.TYPE_IMAGE)])
    fake = FakeEmbedder()
    stats = vector.apply_dirty(c, accounts=[ACCT], embedder=fake)
    assert stats["dropped"] == 1 and _vec_count(c) == 0 and _texts(fake) == []


def test_message_gone_from_index_is_dequeued(con):
    """消息行没了 → 队列作废、不嵌入；搜索也查不到（vec 行与 messages 的 join 过滤）。"""
    c = con
    _seed(c, ["会消失"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    key = _key(1)
    store.enqueue_reembed(c, key)
    c.execute("DELETE FROM messages WHERE msg_key=?", (key,))
    c.commit()
    fake = FakeEmbedder()
    stats = vector.apply_dirty(c, accounts=[ACCT], embedder=fake)
    assert stats["dropped"] == 1 and _texts(fake) == []
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 0


# ---------------------------------------------------------------- 多账号 / 模型

def test_multi_account_drain_is_scoped(con):
    c = con
    _seed(c, ["A 的正文"], acct=ACCT, chat="wxid_friend02")
    _seed(c, ["B 的正文"], acct=ACCT_B, chat="wxid_otherchat")
    vector.build_index(accounts=[ACCT, ACCT_B], embedder=FakeEmbedder())
    store.upsert_batch(c, [_row(ACCT, "wxid_friend02", 1, "A 改后")])
    store.upsert_batch(c, [_row(ACCT_B, "wxid_otherchat", 1, "B 改后")])
    fake = FakeEmbedder()
    vector.apply_dirty(c, accounts=[ACCT], limit=10, embedder=fake)
    assert any("A 改后" in t for t in _texts(fake))
    assert not any("B 改后" in t for t in _texts(fake))
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 0
    assert store.reembed_queue_stats(c, ACCT_B)["pending"] == 1


def test_model_mismatch_refuses_before_touching_the_queue(con):
    c = con
    _seed(c, ["正文"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(c, [_row(ACCT, CHAT, 1, "改后")])
    c.execute("INSERT INTO vector_meta VALUES ('other-model', 512, 0, 0, 0)")
    c.commit()
    with pytest.raises(errors.VectorError, match="不一致"):
        vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 1, "队列不许被动"


def test_rebuild_clears_the_queue(con):
    c = con
    _seed(c, ["甲方正文", "乙方正文"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(c, [_row(ACCT, CHAT, 1, "改后")])
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 1
    fake = FakeEmbedder()
    res = vector.build_index(accounts=[ACCT], rebuild=True, embedder=fake)
    assert len(_texts(fake)) == 2, "全量重建会按当前内容重嵌所有行"
    assert res["embedded_this_run"] == 2
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 0


# ---------------------------------------------------------------- 新鲜度诊断

def test_freshness_reports_queue_and_watermark(con):
    c = con
    _seed(c, ["甲方正文"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(c, [_row(ACCT, CHAT, 1, "改后")])
    info = vector.freshness(c, ACCT)
    assert info["model"] == vector.MODEL_ID
    assert info["pending"] == 1 and info["failed"] == 0
    assert info["embedded"] == 1
    assert info["watermark"] == {ACCT: 1}


# ---------------------------------------------------------------- 队列原因 / 前缀依赖原因

def test_queue_records_the_reason_and_prefix_cascade_is_tagged(con):
    c = con
    _seed(c, ["第一句正文", "第二句正文"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(c, [_row(ACCT, CHAT, 1, "改后的第一句")])
    row = c.execute("SELECT reason FROM pending_reembed WHERE msg_key=?",
                    (_key(1),)).fetchone()
    assert row["reason"] == "content", "触发器要写清是哪一种变化"

    vector.apply_dirty(c, accounts=[ACCT], limit=10, embedder=FakeEmbedder())
    row = c.execute("SELECT reason FROM pending_reembed WHERE msg_key=?",
                    (_key(2),)).fetchone()
    assert row is not None and row["reason"] == "prefix", \
        "后继不是自己变了，是上文前缀过期"


def test_sender_change_is_queued_and_updates_the_row(con):
    """`doc_text` 的发送者前缀来自 `sender_name`——它变了也要落库、也要重嵌。"""
    c = con
    row = messages.make_row(
        account=ACCT, chat_md5=CHAT_MD5, chat_id=CHAT, shard="message_0.db",
        local_id=1, ts=T0 + 1, msg_type=1, sender_id="wxid_x",
        sender_name="张三", is_self=0, content="群里的正文", media_hint=None)
    store.upsert_batch(c, [row])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())

    store.upsert_batch(c, [dict(row, sender_name="李四")])
    assert c.execute("SELECT sender_name FROM messages").fetchone()[0] == "李四"
    assert c.execute("SELECT reason FROM pending_reembed").fetchone()[0] == "sender"
    fake = FakeEmbedder()
    vector.build_index(accounts=[ACCT], embedder=fake)
    assert any("李四" in t for t in _texts(fake))


def test_type_change_with_same_content_is_queued(con):
    c = con
    _seed(c, ["会被标成图片"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(c, [_row(ACCT, CHAT, 1, "会被标成图片",
                                msg_type=messages.TYPE_IMAGE)])
    assert c.execute("SELECT reason FROM pending_reembed").fetchone()[0] == "msg_type"
    stats = vector.apply_dirty(c, accounts=[ACCT], embedder=FakeEmbedder())
    assert stats["dropped"] == 1 and _vec_count(c) == 0


# ---------------------------------------------------------------- 崩溃恢复 / 不重复嵌入

def test_a_crash_mid_batch_rolls_back_and_keeps_the_queue(con, monkeypatch):
    """向量写与队列删同事务：中途异常必须整批回滚，队列行一条不少。"""
    c = con
    _seed(c, ["甲一", "甲二"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(c, [_row(ACCT, CHAT, 1, "甲一改"), _row(ACCT, CHAT, 2, "甲二改")])
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 2

    real = store.dequeue_reembed
    calls = {"n": 0}

    def boom(con_, key):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("模拟崩溃")
        return real(con_, key)

    monkeypatch.setattr(store, "dequeue_reembed", boom)
    with pytest.raises(RuntimeError):
        vector.apply_dirty(c, accounts=[ACCT], limit=10, embedder=FakeEmbedder())
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 2, "整批回滚，队列不丢"
    assert _vec_count(c) == 2, "向量写入也回滚"

    monkeypatch.setattr(store, "dequeue_reembed", real)
    stats = vector.apply_dirty(c, accounts=[ACCT], limit=10, embedder=FakeEmbedder())
    assert stats["embedded"] == 2
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 0


def test_a_new_row_edited_before_first_embed_is_not_embedded_twice(con):
    """前向扫描刚按当前正文嵌过的新行，drain 只作废队列行，不再嵌一次。"""
    c = con
    _seed(c, ["第一条正文"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())

    store.upsert_batch(c, [_row(ACCT, CHAT, 2, "第二条初稿")])
    store.upsert_batch(c, [_row(ACCT, CHAT, 2, "第二条改后")])
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 1

    fake = FakeEmbedder()
    res = vector.build_index(accounts=[ACCT], embedder=fake)
    assert len(_texts(fake)) == 1, f"只该嵌一次：{_texts(fake)}"
    assert "第二条改后" in _texts(fake)[0]
    assert res["embedded_this_run"] == 1
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 0


# ---------------------------------------------------------------- 检索不返回已销毁的行

def test_semantic_search_does_not_return_purged_rows(con):
    c = con
    _seed(c, ["保留会话的正文"], chat="wxid_friend02")
    _seed(c, ["待销毁会话的正文"], chat="wxid_otherchat")
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    purge.execute_chat(purge.plan_chat(
        [{"account": ACCT, "chat_id": "wxid_otherchat",
          "chat_md5": hashlib.md5("wxid_otherchat".encode()).hexdigest()}]))

    res = vector.semantic_search("任意查询", account=ACCT, embedder=FakeEmbedder())
    assert res["hits"], "另一个会话还在，索引不是空的"
    assert {h["chat_id"] for h in res["hits"]} == {"wxid_friend02"}


# ---------------------------------------------------------------- 与并发写者的竞态

class _HookEmbedder(FakeEmbedder):
    """第 `at` 次 `embed` 调用时先跑一次 `hook`——模拟嵌入（几秒 CPU）期间别的进程在写库。"""

    def __init__(self, hook, at=1):
        super().__init__()
        self.hook, self.at = hook, at

    def embed(self, texts):
        if len(self.calls) + 1 == self.at:
            self.hook()
        return super().embed(texts)


def test_a_row_edited_while_the_forward_scan_embeds_it_is_reembedded(con):
    """前向扫描读到旧正文、正在嵌入时，并发导出改写了它（触发器入队）。此前 drain 把
    「id 高于扫描前水位线」一律当成本轮已按当前正文嵌过、直接作废——那个向量永远停在旧正文上。"""
    c = con
    _seed(c, [f"第{i}句原始正文" for i in range(1, 6)])

    def edit():
        with store.open() as other:
            store.upsert_batch(other, [_row(ACCT, CHAT, 3, "第3句被改写后的正文")])
    fake = _HookEmbedder(edit)
    vector.build_index(accounts=[ACCT], embedder=fake)
    assert any("第3句被改写后的正文" in t for t in _texts(fake)), _texts(fake)
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 0


def test_a_dirty_drain_racing_a_purge_does_not_write_the_vector_back(con):
    """drain 的读不在锁里、嵌入又要几秒：`purge --chat` 在这段窗口里删完，此前照样把被删会话的
    向量（`preview` 列是正文）写回去，核查早已报过 ✅。"""
    c = con
    _seed(c, ["要删的第一句", "要删的第二句"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(c, [_row(ACCT, CHAT, 2, "要删的第二句改")])

    def purge_now():
        plan = purge.plan_chat([{"account": ACCT, "chat_id": CHAT}])
        purge.execute_chat(plan)
        assert purge.verify_chat(plan).leftover == ()
    vector.apply_dirty(c, accounts=[ACCT], embedder=_HookEmbedder(purge_now))
    assert _vec_count(c) == 0
    assert store.chat_row_counts(c, ACCT, CHAT)["vectors"] == 0


def test_ids_freed_by_a_purge_and_reused_during_the_embed_are_still_embedded(con):
    """嵌入期间 `purge --chat` 删掉最高的那批 id、随后的导出**复用**了它们：此前水位线照样推过
    这些 id（封顶看的 max(id) 又回来了），新会话一条都不进向量索引、以后也不会进。"""
    c = con
    _seed(c, [f"甲会话第{i}句" for i in range(1, 4)])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    _seed(c, [f"乙会话第{i}句" for i in range(1, 4)], chat="wxid_bbb")

    def purge_then_export():
        purge.execute_chat(purge.plan_chat([{"account": ACCT, "chat_id": "wxid_bbb"}]))
        with store.open() as other:
            _seed(other, [f"丙会话第{i}句" for i in range(1, 4)], chat="wxid_ccc")
    vector.build_index(accounts=[ACCT], embedder=_HookEmbedder(purge_then_export))
    ids = [r[0] for r in c.execute("SELECT id FROM messages WHERE chat_id='wxid_ccc'")]
    assert ids == [4, 5, 6], "前提：丙会话复用了被删的 id"
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    assert _vec_count(c, chat="wxid_ccc") == 3
    assert _vec_count(c, chat="wxid_bbb") == 0


def test_one_edit_does_not_cascade_through_the_rest_of_the_chat(con):
    """后继只因**上一条**变了才进队列（`prefix`），它自己的正文没变——再往后的前缀不受影响。
    此前一律级联：改一条就把之后的每一条都重嵌一遍，每轮推进 4 条，队列长期挂着一条积压。"""
    c = con
    _seed(c, [f"第{i}句正文内容" for i in range(1, 41)])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(c, [_row(ACCT, CHAT, 20, "第20句改过了")])
    fake = FakeEmbedder()
    vector.build_index(accounts=[ACCT], embedder=fake)
    assert len(_texts(fake)) == 2, _texts(fake)
    assert store.reembed_queue_stats(c, ACCT)["pending"] == 0


def test_a_cascade_does_not_downgrade_a_queued_content_change(con):
    """后继本来就因正文改写在队列里：上一条的级联只该刷新时间，不许把原因降成 `prefix`——
    降了之后它被消费时不再级联，再往后那条的前缀永远过时。"""
    c = con
    _seed(c, ["第一句正文", "第二句正文", "第三句正文"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(c, [_row(ACCT, CHAT, 2, "第二句改")])
    store.enqueue_reembed(c, _key(2), reason="prefix")
    c.commit()
    assert c.execute("SELECT reason FROM pending_reembed WHERE msg_key=?",
                     (_key(2),)).fetchone()[0] == "content"


# ---------------------------------------------------------------- 中断、续跑与前缀

def test_an_interrupted_first_build_still_counts_as_an_index(con):
    """首次构建中途被打断：已提交的向量与水位线都在，`vector_meta.embedded` 此前却停在 0——
    `sync` 判「没建过索引」从此跳过向量阶段，`doctor` 也只报「未建」。"""
    from agent_wechat import sync
    c = con
    _seed(c, [f"第{i}句正文内容" for i in range(1, 7)])

    class Dies(FakeEmbedder):
        def embed(self, texts):
            if self.calls:
                raise RuntimeError("进程被杀")
            return super().embed(texts)
    with pytest.raises(RuntimeError):
        vector.build_index(accounts=[ACCT], embedder=Dies(), batch=2, commit_rows=2)
    assert _vec_count(c) == 2, "前提：第一批已提交"
    assert c.execute("SELECT embedded FROM vector_meta").fetchone()[0] == 2
    assert sync._vector_ready(c)


def test_an_incremental_build_gives_the_first_new_row_its_prefix(con):
    """续跑时每个会话本轮第一条的上文在水位线之下：此前它不带前缀，与全量重建的向量不一致。"""
    c = con
    _seed(c, ["第一句正文", "第二句正文", "第三句正文"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    row = _row(ACCT, CHAT, 4, "第四句正文")
    store.upsert_batch(c, [row])
    fake = FakeEmbedder()
    vector.build_index(accounts=[ACCT], embedder=fake)
    assert _texts(fake) == [vector.doc_text(row, "第三句正文")]


def test_a_failing_row_does_not_keep_the_head_of_the_queue(con):
    """嵌入一直失败的那条（失败账本里有次数）排到没失败过的后面：后面的改写照样轮得到。"""
    c = con
    _seed(c, ["甲方正文", "乙方正文", "丙方正文"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(c, [_row(ACCT, CHAT, 1, "毒丸正文")])
    store.upsert_batch(c, [_row(ACCT, CHAT, 3, "改后的丙")])
    c.execute("UPDATE pending_reembed SET changed_at = changed_at - 10 WHERE msg_key=?", (_key(1),))
    c.commit()

    class Poison(FakeEmbedder):
        def embed(self, texts):
            if any("毒丸" in t for t in texts):
                raise RuntimeError("这条嵌不了")
            return super().embed(texts)

    with pytest.raises(errors.VectorError):
        vector.apply_dirty(c, accounts=[ACCT], limit=1, embedder=Poison())
    got = vector.apply_dirty(c, accounts=[ACCT], limit=1, embedder=Poison())
    assert got["embedded"] == 1
    left = [r[0] for r in c.execute("SELECT msg_key FROM pending_reembed")]
    assert left == [_key(1)], "失败的那条还在队列里等重试，别的已消费"


def test_revoking_an_embedded_quote_removes_its_vector(con):
    """撤回 = 同一行改成系统消息：类型变化投递重嵌，系统消息不可嵌入，向量随之删掉。"""
    c = con
    _seed(c, ["[appmsg: 好的]"])
    store.upsert_msg_parts(c, [(_key(1), 57, None, None, b"x")],
                           aux={_key(1): ("quote", "被引用的原话")})
    c.commit()
    fake = FakeEmbedder()
    vector.build_index(accounts=[ACCT], embedder=fake)
    assert _vec_count(c) == 1 and "被引用的原话" in _texts(fake)[0]
    store.upsert_batch(c, [_row(ACCT, CHAT, 1, "对方撤回了一条消息",
                                msg_type=messages.TYPE_SYSTEM)])
    assert c.execute("SELECT count(*) FROM pending_reembed WHERE msg_key = ?",
                     (_key(1),)).fetchone()[0] == 1
    after = FakeEmbedder()
    stats = vector.apply_dirty(c, accounts=[ACCT], embedder=after)
    assert stats["dropped"] == 1 and _vec_count(c) == 0 and _texts(after) == []
