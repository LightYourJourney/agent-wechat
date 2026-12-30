"""第七轮审查：向量构建互斥、按账号 rebuild、首试加载异常翻译、后继查询走索引、同秒改写不误判。

真实 sqlite-vec + 假 embedder，全部在 tmp 里；不下载模型、不碰真实用户库。
"""
from __future__ import annotations

import fcntl
import pathlib
import time

import pytest

from agent_wechat import errors, private, store, tasks, usecases, vector

from test_vector import FakeEmbedder
from test_vector_dirty import ACCT, ACCT_B, CHAT, _key, _row, _seed, _texts, _vec_count


@pytest.fixture()
def con(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)
    c = vector.connect()
    yield c
    c.close()


# ---------------------------------------------------------------- 1. 构建互斥

def test_second_build_is_refused_while_one_is_running(con):
    """第一条构建正在嵌入时，第二条（这里是 rebuild）必须立刻被拒，且不清表、不动水位线。"""
    _seed(con, ["第一句正文", "第二句正文"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    store.upsert_batch(con, [_row(ACCT, CHAT, 3, "第三句正文")])
    caught: list[BaseException] = []

    class Reentrant(FakeEmbedder):
        def embed(self, texts):
            try:
                vector.build_index(accounts=[ACCT], rebuild=True, embedder=FakeEmbedder())
            except errors.VectorError as exc:
                caught.append(exc)
            return super().embed(texts)

    res = vector.build_index(accounts=[ACCT], embedder=Reentrant())
    assert res["embedded_this_run"] == 1
    assert len(caught) == 1 and "另一个向量构建正在进行" in (caught[0].hint or "")
    assert _vec_count(con) == 3, "被拒的 rebuild 不许清表"
    assert vector._vector_watermark(con, ACCT) == 3


def test_build_refused_when_lock_held_by_another_holder(con):
    """锁在数据目录的文件上（跨进程）：别的打开者持锁时立刻失败，不阻塞等待。"""
    _seed(con, ["第一句正文"])
    lock = vector.lock_file()
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        t = time.monotonic()
        with pytest.raises(errors.VectorError) as ei:
            vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
        assert time.monotonic() - t < 2
        assert "另一个向量构建正在进行" in (ei.value.hint or "")
        fcntl.flock(f, fcntl.LOCK_UN)
    # 锁释放后照常构建
    assert vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())["embedded_this_run"] == 1


# ---------------------------------------------------------------- 2. rebuild 只清目标账号

def test_rebuild_with_account_keeps_other_accounts(con):
    _seed(con, ["甲的第一句", "甲的第二句"], acct=ACCT)
    _seed(con, ["乙的第一句", "乙的第二句"], acct=ACCT_B)
    vector.build_index(embedder=FakeEmbedder())
    assert _vec_count(con, ACCT) == _vec_count(con, ACCT_B) == 2
    # 乙有一条待重嵌：甲的 rebuild 不许动它
    store.upsert_batch(con, [_row(ACCT_B, CHAT, 1, "乙改后的第一句")])
    wm_b = vector._vector_watermark(con, ACCT_B)

    fake = FakeEmbedder()
    res = vector.build_index(accounts=[ACCT], rebuild=True, embedder=fake)
    assert res["embedded_this_run"] == 2
    assert all("乙" not in t for t in _texts(fake)), "只重嵌目标账号"
    assert _vec_count(con, ACCT) == 2
    assert _vec_count(con, ACCT_B) == 2, "别的账号的向量被清掉了"
    assert vector._vector_watermark(con, ACCT_B) == wm_b
    assert store.reembed_queue_stats(con, ACCT_B)["pending"] == 1
    meta = con.execute("SELECT embedded FROM vector_meta WHERE model_id=?",
                       (vector.MODEL_ID,)).fetchone()
    assert meta["embedded"] == 4


def test_rebuild_with_account_refused_when_index_has_foreign_model(con):
    """换模型必须整库重建：按账号重建会让别的账号留着旧模型的向量。"""
    _seed(con, ["甲的第一句"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    con.execute("INSERT INTO vector_meta VALUES ('other-model', 512, 0, 0, 0)")
    con.commit()
    with pytest.raises(errors.VectorError, match="不一致"):
        vector.build_index(accounts=[ACCT], rebuild=True, embedder=FakeEmbedder())
    assert _vec_count(con) == 1, "被拒时不许先清表"


def _wait_done(tid, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = tasks.status(tid)
        if st["status"] != "running":
            return st
        time.sleep(0.01)
    raise AssertionError(f"任务 {tid} 未在 {timeout}s 内结束")


def test_build_vector_index_rejects_unknown_account(con, monkeypatch):
    # 不装 [semantic] 时 vector.build_index 拿到默认 embedder 就先报「未安装 fastembed」，
    # 与行内容无关；换成假 embedder，基础安装（CI base-install）下也照样跑到任务完成
    monkeypatch.setattr(vector, "default_embedder", FakeEmbedder)
    # 不可嵌入的图片行：账号校验看索引有行，但任务执行不碰嵌入模型
    store.upsert_batch(con, [_row("wxid_testacct01_ab12", CHAT, 1, "[image]", msg_type=3)])
    con.commit()
    with pytest.raises(errors.AccountNotFound):
        usecases.build_vector_index(account="typo", rebuild=True)
    assert tasks.status() == []
    seen = []
    for kwargs in ({"account": "wxid_testacct01_ab12"}, {}):
        res = usecases.build_vector_index(**kwargs)
        assert res["status"] == "running" and res["task_id"]
        st = _wait_done(res["task_id"])
        assert st["status"] == "done", st
        assert st["kind"] == "vector" and st["rebuild"] is False
        seen.append(st["account"])
    assert seen == ["wxid_testacct01_ab12", None]


# ---------------------------------------------------------------- 3. 首试加载的其它异常

@pytest.mark.skipif(not vector.semantic_installed(), reason="需要可选安装项 [semantic]（fastembed）")
def test_offline_first_try_non_value_error_becomes_vector_error(monkeypatch):
    """onnx 文件截断时 onnxruntime 抛 InvalidProtobuf（不是 ValueError）：要翻成 VectorError。"""
    class InvalidProtobuf(Exception):
        pass

    calls = []

    class FakeTE:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            raise InvalidProtobuf("Load model from model_optimized.onnx failed: Protobuf parsing failed")

    monkeypatch.setattr("fastembed.TextEmbedding", FakeTE)
    with pytest.raises(errors.VectorError) as ei:
        vector.FastEmbedEmbedder().embed(["x"])
    assert "删除" in (ei.value.hint or "") and str(vector.MODEL_CACHE_DIR) in ei.value.hint
    assert "ggml-*.bin" in ei.value.hint, "用户自己放的语音识别模型也在这个目录里，不能让人整个删掉"
    assert [c["local_files_only"] for c in calls] == [True], "损坏不是缺失：不该回退下载"


class _BrokenModel:
    def embed(self, texts, **k):
        raise RuntimeError("onnxruntime 推理出错")

    query_embed = embed


@pytest.mark.parametrize("call", [
    lambda e: e.embed(["x"]), lambda e: e.embed_query("x"),
], ids=["embed", "embed_query"])
def test_inference_failure_does_not_tell_the_user_to_delete_the_whole_model_dir(call):
    e = vector.FastEmbedEmbedder()
    e._model = _BrokenModel()
    with pytest.raises(errors.VectorError, match="推理出错") as ei:
        call(e)
    assert "ggml-*.bin" in ei.value.hint and str(vector.MODEL_CACHE_DIR) in ei.value.hint


def test_no_hint_tells_the_user_to_delete_the_whole_model_dir():
    src = pathlib.Path(vector.__file__).read_text("utf-8")
    assert "ggml-*.bin" in src and "删除模型缓存目录" not in src


# ---------------------------------------------------------------- 4. 后继查询走 idx_msg_chat_ts

def test_next_embed_key_uses_chat_index(con):
    _seed(con, ["第一句正文", "第二句正文"])
    row = con.execute(vector._DIRTY_ROW_SQL, (_key(1),)).fetchone()
    stmts: list[str] = []
    con.set_trace_callback(stmts.append)
    try:
        assert vector._next_embed_key(con, row) == _key(2)
    finally:
        con.set_trace_callback(None)
    sql = next(s for s in stmts if "FROM messages" in s)
    plan = " ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + sql))
    assert "idx_msg_chat_ts" in plan, plan


# ---------------------------------------------------------------- 5. 同一秒内的第二次改写

def test_same_second_rewrite_during_scan_is_reembedded(con, monkeypatch):
    """前向扫描期间同一秒内又改了一次：changed_at 不变，不能据此判「本轮已按当前正文嵌过」。"""
    now = int(time.time())
    monkeypatch.setattr(vector.time, "time", lambda: float(now))
    _seed(con, ["第一句正文"])
    vector.build_index(accounts=[ACCT], embedder=FakeEmbedder())
    # 新消息（高于水位线）进库后又被改写一次 → 进队列
    store.upsert_batch(con, [_row(ACCT, CHAT, 2, "第二句初稿")])
    store.upsert_batch(con, [_row(ACCT, CHAT, 2, "第二句改稿")])
    con.execute("UPDATE pending_reembed SET changed_at=?", (now,))
    con.commit()
    assert store.reembed_queue_stats(con, ACCT)["pending"] == 1

    class RewriteDuringScan(FakeEmbedder):
        def embed(self, texts):
            if len(self.calls) == 0:            # 前向扫描那一批：扫描已读到「改稿」
                store.upsert_batch(con, [_row(ACCT, CHAT, 2, "第二句终稿")])
                con.execute("UPDATE pending_reembed SET changed_at=?", (now,))   # 同一秒
                con.commit()
            return super().embed(texts)

    fake = RewriteDuringScan()
    vector.build_index(accounts=[ACCT], embedder=fake)
    assert any("第二句终稿" in t for t in _texts(fake)), _texts(fake)
    assert store.reembed_queue_stats(con, ACCT)["pending"] == 0

