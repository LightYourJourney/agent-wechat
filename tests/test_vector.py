"""向量层：纯函数、索引管道、KNN 查询。默认用确定性假 embedder，不下载模型。"""
import argparse
import sqlite3

import pytest

from agent_wechat import errors, private, store, vector


@pytest.fixture(autouse=True)
def _isolate_model_cache(tmp_path, monkeypatch):
    """EA-064：`vector.MODEL_CACHE_DIR` 是 **import 期绑定**（`private.HOME_DIR / "models"`），
    conftest 那三道闸管不到它——本文件里任何走到 `FastEmbedEmbedder._ensure()` 的用例都会对
    **真实** `~/.agent-wechat/models` 执行 `mkdir`。

    指向用例自己的 `tmp_path`。**用文件级 autouse 而不是逐条 patch**：逐条补只修这一次，
    新加的用例照样会漏（同 conftest 开篇那段理由）。真模型用例在 `test_vector_real.py`
    （`-m slow`），不受影响。
    """
    monkeypatch.setattr(vector, "MODEL_CACHE_DIR", tmp_path / "models")

from helpers import mk_row


# 这几条桩的是 `fastembed.TextEmbedding` 本身：基础安装（不带 `[semantic]`）里没有这个模块可桩。
_needs_fastembed = pytest.mark.skipif(not vector.semantic_installed(),
                                      reason="需要可选安装项 [semantic]（fastembed）")


def vec(*xs):
    """构造 512 维测试向量（前几维可控，其余为 0）。"""
    v = [0.0] * vector.DIM
    for i, x in enumerate(xs):
        v[i] = x
    return v


def test_store_vector_schema_dim_matches_model_dim():
    assert vector.DIM == store.VECTOR_DIM          # 维度真值只在 store，vector 是别名
    assert f"float[{store.VECTOR_DIM}]" in store.VECTOR_SCHEMA


def test_connect_creates_vector_tables(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)   # 否则 store.connect 会对真实目录 mkdir + tmutil
    con = vector.connect()
    try:
        ver = con.execute("SELECT vec_version()").fetchone()[0]
        assert ver.startswith("v0.1")
        names = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'vec_%' OR name LIKE 'vector_%'")}
        assert {"vec_messages", "vector_meta", "vector_watermark"} <= names
        assert con.row_factory is sqlite3.Row
    finally:
        con.close()


def test_connect_wraps_extension_load_failure_in_vector_error(tmp_path, monkeypatch):
    """扩展加载失败必须是 VectorError（带可执行的修复指引），且不留半配置连接。"""
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)
    opened = []
    real_connect = store.connect

    def recording_connect(*args, **kwargs):
        con = real_connect(*args, **kwargs)
        opened.append(con)
        return con

    monkeypatch.setattr(store, "connect", recording_connect)

    def boom(con):
        raise sqlite3.OperationalError("boom")

    monkeypatch.setattr("sqlite_vec.load", boom)
    with pytest.raises(vector.VectorError, match="sqlite-vec"):
        vector.connect()
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")     # 失败路径必须关掉连接，不把半配置连接漏给调用方


def test_should_embed_rules():
    assert vector.should_embed(mk_row("a", "c", 1, "明天开会吗")) is True
    assert vector.should_embed(mk_row("a", "c", 1, "好的")) is True          # 2 字保留
    assert vector.should_embed(mk_row("a", "c", 1, "嗯")) is False           # <2 字跳过
    assert vector.should_embed(mk_row("a", "c", 1, "  ")) is False
    assert vector.should_embed(mk_row("a", "c", 1, None)) is False
    # appmsg：带标题才嵌入
    assert vector.should_embed(mk_row("a", "c", 1, "[appmsg: 分享标题]", msg_type=49)) is True
    assert vector.should_embed(mk_row("a", "c", 1, "[appmsg]", msg_type=49)) is False
    # 其余类型（图片/语音/视频/表情/位置/系统/撤回）一律跳过
    for t in (3, 34, 43, 47, 48, 51, 10000, 10002):
        assert vector.should_embed(mk_row("a", "c", 1, "[image]", msg_type=t,
                                          media_hint="[image]")) is False


def test_doc_text_format_with_and_without_prev():
    row = mk_row("a", "c", 1, "明天上午十点开评审会", is_self=0, sender_name="张三")
    row["ts"] = 1757462400                      # 2025-09-10 00:00 UTC
    text = vector.doc_text(row, None)
    # 用同一 helper 生成期望日期：断言格式，不依赖测试机时区
    assert text.startswith(f"[{vector._date(1757462400)} 张三]")
    assert text.endswith("| 明天上午十点开评审会")
    assert "上文" not in text

    with_prev = vector.doc_text(row, "上周说的那个方案定了吗" * 5)
    assert "上文: " in with_prev
    head = with_prev.split("上文: ", 1)[1].split("…", 1)[0]
    assert len(head) == 30                       # 前一条截断 30 字
    assert "\n" not in head


def test_doc_text_self_and_unknown_sender():
    me = mk_row("a", "c", 1, "我来安排", is_self=1)
    assert " 我]" in vector.doc_text(me, None)
    anon = mk_row("a", "c", 1, "你好", sender_id=None, sender_name=None)
    assert " ?]" in vector.doc_text(anon, None)


def test_query_text_adds_instruction():
    assert vector.query_text(" 爬山安排 ") == vector.QUERY_INSTRUCTION + "爬山安排"


@_needs_fastembed
def test_embedder_prefers_offline_loading_when_model_cached(monkeypatch):
    """模型已在本地时，默认 embedder 必须走 local_files_only=True（运行期零网络请求）。"""
    calls = []

    class FakeTE:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        def embed(self, texts, batch_size=256):
            return [[0.0] * vector.DIM for _ in texts]

    monkeypatch.setattr("fastembed.TextEmbedding", FakeTE)
    vector.FastEmbedEmbedder().embed(["x"])
    assert len(calls) == 1 and calls[0]["local_files_only"] is True


@_needs_fastembed
def test_embedder_falls_back_to_download_only_when_cache_missing(monkeypatch):
    """缓存缺失（离线加载抛错）时才允许下载；显式 local_files_only 调用必须保持失败语义。"""
    calls = []

    class FakeTE:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            if kwargs.get("local_files_only"):
                raise ValueError("model not cached")

        def embed(self, texts, batch_size=256):
            return [[0.0] * vector.DIM for _ in texts]

    monkeypatch.setattr("fastembed.TextEmbedding", FakeTE)
    vector.FastEmbedEmbedder().embed(["x"])
    assert [c["local_files_only"] for c in calls] == [True, False]

    calls.clear()
    with pytest.raises(errors.VectorError, match="模型不可用"):
        vector.FastEmbedEmbedder(local_files_only=True).embed(["x"])
    assert [c["local_files_only"] for c in calls] == [True]


class FakeEmbedder:
    """确定性假 embedder：按文本查表出向量，不下载模型（spec §9 的依赖注入点）。"""

    def __init__(self, mapping=None, default=None):
        self.mapping = mapping or {}
        self.default = default or vec(1.0)
        self.calls = []

    def embed(self, texts):
        self.calls.append(list(texts))
        return [self.mapping.get(t, self.default) for t in texts]

    def embed_query(self, text):
        return self.mapping.get(text, self.default)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)   # 隔离真实 ~/.agent-wechat
    con = vector.connect()          # 需 sqlite-vec 与 Row：断言直接查 vec_messages、按列名取值
    yield con
    con.close()


def test_build_index_embeds_text_and_skips_others(env):
    store.upsert_batch(env, [
        mk_row("acct", "chatA", 1, "明天上午十点开评审会", ts=1757462400),
        mk_row("acct", "chatA", 2, "嗯", ts=1757462460),                       # <2 字跳过
        mk_row("acct", "chatA", 3, "[image]", ts=1757462520, msg_type=3,
               media_hint="[image]"),                                          # 媒体跳过
        mk_row("acct", "chatA", 4, "[appmsg: 分享标题]", ts=1757462580, msg_type=49,
               media_hint="[appmsg: 分享标题]"),                                # appmsg 保留
    ])
    fake = FakeEmbedder()
    res = vector.build_index(embedder=fake)
    assert res == {"embedded_this_run": 2, "skipped_this_run": 2}
    meta = env.execute("SELECT embedded, skipped, model_id FROM vector_meta").fetchone()
    assert (meta["embedded"], meta["skipped"], meta["model_id"]) == (2, 2, vector.MODEL_ID)
    # 前缀文本确实进了 embedder（第 2 条带上了第 1 条的「上文」）
    flat = [t for call in fake.calls for t in call]
    assert any(f"[{vector._date(1757462400)}" in t and "明天上午十点开评审会" in t for t in flat)
    assert any("上文: " in t for t in flat)
    # acct_chat 分区键 = "{account}|{md5(chat_id)}"
    import hashlib
    parts = {r[0] for r in env.execute("SELECT DISTINCT acct_chat FROM vec_messages")}
    assert parts == {f"acct|{hashlib.md5('chatA'.encode()).hexdigest()}"}


def test_build_index_progress_is_monotonic_across_accounts(env):
    """多账号构建时进度必须单调递增，且终点等于总嵌入数。

    缺陷背景：`_build_account` 的计数是每账号局部的（各自从 0 起），`build_index`
    循环时未累加却把同一个 progress 回调透传下去，于是切换到第二个账号时 `rows`
    从大跳回小。MCP 默认 `account=None`（全部账号）正好踩中。
    """
    store.upsert_batch(env, [
        mk_row("acctA", "chatA", i, f"账号A的第{i}条消息") for i in (1, 2, 3)
    ] + [
        mk_row("acctB", "chatB", i, f"账号B的第{i}条消息") for i in (1, 2, 3)
    ])
    seen: list[int] = []
    res = vector.build_index(embedder=FakeEmbedder(), progress=seen.append)

    assert seen == sorted(seen), f"进度倒退: {seen}"
    assert seen[-1] == res["embedded_this_run"] == 6, f"进度终点不等于总嵌入数: {seen}"


def test_build_index_second_run_is_noop(env):
    store.upsert_batch(env, [mk_row("acct", "chatA", 1, "第一条消息")])
    assert vector.build_index(embedder=FakeEmbedder())["embedded_this_run"] == 1
    assert vector.build_index(embedder=FakeEmbedder())["embedded_this_run"] == 0   # 水位线生效


def test_build_does_not_write_back_rows_purged_while_embedding(env):
    """嵌入期间被销毁的会话，向量不许写回来；水位线也不许停在已删的高位。

    `build_index` 不登记任务（CLI 与 launchd 的 sync 直接调它），`purge --chat` 的闸门看不见
    它。注入点：embedder 被调用时另开连接把 victim 会话删掉并提交——等价于 purge 在嵌入
    （无锁、可长达分钟）的窗口里完成。victim 占着**最高的 id**：删掉后新消息复用这段 id，
    水位线若停在旧高位，它们从此静默不被嵌入。
    """
    store.upsert_batch(env, [mk_row("acct", "keeper", 1, "留下来的消息")]
                       + [mk_row("acct", "victim", i, f"被删的正文{i}") for i in (2, 3, 4)])
    env.commit()

    class _PurgeMidway(FakeEmbedder):
        def embed(self, texts):
            other = sqlite3.connect(store.DB_PATH)
            other.execute("DELETE FROM messages WHERE chat_id='victim'")
            other.commit(); other.close()
            return super().embed(texts)

    res = vector.build_index(embedder=_PurgeMidway())
    assert res["embedded_this_run"] == 1
    previews = [r[0] for r in env.execute("SELECT msg_rowid FROM vec_messages")]
    assert len(previews) == 1, f"被删会话的向量写回来了：{previews}"

    store.upsert_batch(env, [mk_row("acct", "keeper", 9, "删除之后的新消息")])
    env.commit()
    assert vector.build_index(embedder=FakeEmbedder())["embedded_this_run"] == 1, \
        "复用了被删 id 的新消息没被嵌入：水位线停在了已删的高位"


def test_watermark_cap_is_per_account_not_global(env):
    """封顶取**该账号**的 max(id)：取全局 max 时，A 的水位线会停在 B 的行上；之后 B 被销毁，
    `delete_chat` 只回压 B 的水位线，A 复用那段 id 的新消息就落在水位线之下、永不被嵌入。"""
    store.upsert_batch(env, [mk_row("A", "keep", 1, "留下来的消息A")]); env.commit()
    store.upsert_batch(env, [mk_row("B", "b", i, f"B的消息{i}") for i in (2, 3)]); env.commit()
    store.upsert_batch(env, [mk_row("A", "victim", i, f"被删的正文{i}") for i in (4, 5)])
    env.commit()
    fired: list[int] = []

    class _PurgeMidway(FakeEmbedder):
        def embed(self, texts):
            if not fired:
                fired.append(1)
                other = sqlite3.connect(store.DB_PATH)
                other.execute("DELETE FROM messages WHERE chat_id='victim'")
                other.commit(); other.close()
            return super().embed(texts)

    vector.build_index(embedder=_PurgeMidway())
    store.delete_chat(env, account="B", chat_id="b"); env.commit()
    store.upsert_batch(env, [mk_row("A", "keep", 9, "删除之后的新消息")]); env.commit()
    assert vector.build_index(embedder=FakeEmbedder())["embedded_this_run"] == 1, \
        "A 的新消息复用了 B 被删的 id，却落在 A 的水位线之下"


def test_build_does_not_hold_the_write_lock_while_embedding(env):
    """嵌入期间别的连接要能写库，构建自己也不能因为别人提交过而失败。

    两种旧形态都会在这里红：① 事务从第一次 INSERT 开到 `commit_rows` 行之后才提交，中间
    的嵌入全程持写锁——另一条连接等满 timeout 报 locked；② 贯穿整轮的扫描游标把本连接钉在
    旧快照上，别人提交过一次之后本连接的写拿不到锁（BUSY_SNAPSHOT，同样报 locked）。
    """
    store.upsert_batch(env, [mk_row("acct", "chatA", i, f"第{i}条消息") for i in range(1, 8)])
    env.commit()
    writes: list[int] = []

    class _ConcurrentWriter(FakeEmbedder):
        def embed(self, texts):
            other = sqlite3.connect(store.DB_PATH, timeout=0.5)
            try:
                other.execute("INSERT INTO display_names VALUES ('acct','x',?, 'y')",
                              (str(len(writes)),))
                other.commit()
                writes.append(1)
            finally:
                other.close()
            return super().embed(texts)

    res = vector.build_index(embedder=_ConcurrentWriter(), batch=1, commit_rows=3)
    assert res["embedded_this_run"] == 7
    assert len(writes) == 7, "嵌入期间另一条连接的写入被写锁挡住了"


def test_build_index_resumes_after_new_rows(env):
    store.upsert_batch(env, [mk_row("acct", "chatA", 1, "第一条消息")])
    vector.build_index(embedder=FakeEmbedder())
    store.upsert_batch(env, [mk_row("acct", "chatA", 2, "第二条消息")])
    assert vector.build_index(embedder=FakeEmbedder())["embedded_this_run"] == 1   # 只补新增
    assert env.execute("SELECT count(*) FROM vec_messages").fetchone()[0] == 2


def test_build_index_rebuild_drops_and_reembeds(env):
    store.upsert_batch(env, [mk_row("acct", "chatA", 1, "第一条消息")])
    vector.build_index(embedder=FakeEmbedder())
    res = vector.build_index(rebuild=True, embedder=FakeEmbedder())
    assert res["embedded_this_run"] == 1
    assert env.execute("SELECT count(*) FROM vec_messages").fetchone()[0] == 1   # 未翻倍


def test_vector_drop_keeps_the_watermark_table(env):
    """EA-043：`VECTOR_DROP` 此前把**进度指针**（`vector_watermark`）与两张数据表一起 DROP
    ——「清表」与「重置进度」是两件事：水位线记录「已嵌入到哪」，与表里有没有行无关。
    混在一个常量里意味着任何整表重建路径都会顺手抹掉续跑能力。现在 DROP 只清数据表，
    rebuild **显式**重置本模型水位线（且与清表同**一笔事务**，见下一条用例）。

    把 `DROP TABLE IF EXISTS vector_watermark;` 加回常量本测试必红。
    """
    env.execute("INSERT INTO vector_watermark(model_id, account, last_rowid, updated_at) "
                "VALUES ('m', 'acct', 7, 0)")
    env.commit()
    env.executescript(store.VECTOR_DROP)
    env.commit()
    names = {r[0] for r in env.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "vector_watermark" in names, "DROP 不该顺手删进度指针"
    assert "vec_messages" not in names and "vector_meta" not in names


def test_rebuild_resets_the_watermark_explicitly(env):
    """EA-043 的另一半：rebuild 仍**必须**重置水位线——否则重建会从旧水位线之后开始，
    留下一批没重嵌的旧向量（换模型时那就是**上一个模型**的向量）。

    删掉 `build_index` 里那条 `DELETE FROM vector_watermark WHERE model_id=?` 本测试必红。
    """
    store.upsert_batch(env, [mk_row("acct", "chatA", 1, "第一条消息"),
                             mk_row("acct", "chatA", 2, "第二条消息")])
    vector.build_index(embedder=FakeEmbedder())
    assert env.execute("SELECT last_rowid FROM vector_watermark").fetchone()[0] == 2

    res = vector.build_index(rebuild=True, embedder=FakeEmbedder())
    assert res["embedded_this_run"] == 2, "水位线没重置 → 重建只补了尾巴"
    assert env.execute("SELECT count(*) FROM vec_messages").fetchone()[0] == 2   # 未翻倍


def test_rebuild_wipes_tables_and_pointer_in_one_transaction(env, monkeypatch):
    """F2（复审，P3）：清表与水位线重置必须**同一笔事务**。实测（本机 sqlite3）：
    `executescript` 逐条提交、**不原子**——脚本中段出错时前面的 DROP 已经落库，所以
    「放进同一个脚本」并不能消灭那个窗口，只有显式 `BEGIN; … COMMIT;` 才是一笔。

    判别法：让脚本里 DELETE 那步语法错（`MODEL_ID` 换成含引号的值），然后**另开连接**看
    **已持久化**的状态——原子时 DROP 整体回滚（表还在）。把显式事务去掉（回到裸
    `executescript`）本测试必红。
    """
    store.upsert_batch(env, [mk_row("acct", "chatA", 1, "第一条消息")])
    vector.build_index(embedder=FakeEmbedder())
    monkeypatch.setattr(vector, "MODEL_ID", "fastembed:bad'id:512")

    # 异常类型由裸 `sqlite3.OperationalError` 改为项目异常（Task 6：core 只抛项目异常的
    # 契约；原断言把「裸异常穿到 CLI」当成了契约）。判别力不变——去掉显式事务后 DROP 会
    # 落库，下面那条 `vec_messages in names` 照样红。
    with pytest.raises(errors.AgentWeChatError, match="重建向量索引失败"):
        vector.build_index(rebuild=True, embedder=FakeEmbedder())

    con2 = sqlite3.connect(store.DB_PATH)          # 新连接：只看已提交的状态
    try:
        names = {r[0] for r in con2.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert "vec_messages" in names, "DROP 与重置不在同一笔：表已清空而指针还在"
        # 旧数据仍在的判据用**普通表**（`vec_messages` 是 vec0 虚表，裸连接查它要扩展）
        assert con2.execute("SELECT count(*) FROM vector_meta").fetchone()[0] == 1
    finally:
        con2.close()


def test_a_wrong_dimension_is_rejected_before_the_first_batch(env):
    """EA-123：换模型时维度不一致的失败面此前是**循环中途**的裸 `sqlite3.OperationalError`
    （vec0 表按 512 维建，插 768 维的行由 sqlite-vec 报错），发生在已经嵌了几批之后、
    异常还不是项目异常。起手自检一条常量字符串：不符就在**首批之前**抛 `VectorError`。

    删掉起手自检本测试必红（会变成中途的 OperationalError 或静默写入失败）。
    """
    store.upsert_batch(env, [mk_row("acct", "chatA", 1, "第一条消息")])

    class _WrongDim(FakeEmbedder):
        def embed(self, texts):
            return [[0.0] * 384 for _ in texts]

    with pytest.raises(vector.VectorError) as ei:
        vector.build_index(embedder=_WrongDim())
    assert ei.value.hint, "hint 要给两个修法（换回原模型 / 用 --rebuild）"
    assert "维度" in str(ei.value) or "dim" in str(ei.value).lower(), ei.value
    assert env.execute("SELECT count(*) FROM vec_messages").fetchone()[0] == 0


def test_flush_rejects_a_short_vector_batch(env):
    """EA-059：`flush` 用 `zip(order, vecs)` 配对——嵌入少返向量时**静默截断**：少的那几行
    不进索引，而 `embedded += len(buf_rows)` 照记（账目漂移 + 那些消息永远搜不到）。
    真实 fastembed 恒等长，这条防的是嵌入层被换/出错的形态。

    删掉那条长度校验本测试必红。
    """
    store.upsert_batch(env, [mk_row("acct", "chatA", i, f"第{i}条消息") for i in (1, 2, 3)])

    class _Short(FakeEmbedder):
        def embed(self, texts):
            return super().embed(texts)[:-1]          # 少返一个
    with pytest.raises(vector.VectorError) as ei:
        vector.build_index(embedder=_Short())
    msg = str(ei.value)
    assert "向量" in msg, msg
    # 复审 F3：文案必须指向**重跑**（水位线还没推进 ⇒ 不带 rebuild 就能续），
    # 「请用 rebuild 重建」会把已经嵌好的 2.5–3 小时全部作废。
    assert "重跑" in msg and "rebuild" in msg, msg


@_needs_fastembed
def test_a_cache_dir_that_cannot_be_read_does_not_fall_back_to_download(tmp_path, monkeypatch):
    """EA-060（复审 F1 定稿）：**夹具照生产形态**——真 fastembed 把「缺缓存 / 权限错 /
    半份快照 / 坏文件」在 `download_model` 里两级 `except Exception` 之后**统一压成同一个
    `ValueError`**（实测五类里四类如此），所以「按异常类型收窄」在生产路径上等价于原来的
    宽接，而**异常类型里根本没有可分辨的信息**。判据因此换成「自己看缓存目录」：
    目录存在但读不了 ⇒ 不回退下载。

    上一版的夹具让假 `TextEmbedding` 抛 `PermissionError`——恰好把「真组件会把权限错改写成
    ValueError」这一层桩掉了，于是守卫在测试里成立、在生产路径上不成立（复审实测：那版代码
    在权限错下**照样**发起下载）。把 `cache_dir_blocks_loading` 那条分支删掉本测试必红。
    """
    cache = tmp_path / "models"
    cache.mkdir()
    cache.chmod(0o000)
    monkeypatch.setattr(vector, "MODEL_CACHE_DIR", cache)
    calls = []

    class FakeTE:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            raise ValueError("Could not load model from any source.")   # 生产形态
    monkeypatch.setattr("fastembed.TextEmbedding", FakeTE)

    try:
        with pytest.raises(vector.VectorError) as ei:
            vector.FastEmbedEmbedder().embed(["x"])
        assert len(calls) == 1, "读不了的缓存不是「缺失」，不许回退下载"
        assert "缓存" in str(ei.value) and ei.value.hint
    finally:
        cache.chmod(0o700)          # 让 pytest 的清理能删掉它


@_needs_fastembed
def test_a_non_missing_exception_is_raised_as_is(monkeypatch):
    """另一支：**不在**「缓存缺失」两类里的异常（如 `PermissionError`）不回退下载，翻成
    VectorError（第七轮审查：此前原样抛出，onnx 截断的 InvalidProtobuf 让 CLI 打 traceback）。
    这一条桩的是 `TextEmbedding` 的**抛错面**，不是缓存形态——真组件不会这么抛（见上一条），
    所以它守的是「别把 except 放得太宽」这一半，不能替代上一条。"""
    calls = []

    class FakeTE:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            if kwargs.get("local_files_only"):
                raise PermissionError(13, "Operation not permitted")
            raise AssertionError("原样抛出的异常不该走到下载")
    monkeypatch.setattr("fastembed.TextEmbedding", FakeTE)

    with pytest.raises(errors.VectorError) as ei:
        vector.FastEmbedEmbedder().embed(["x"])
    assert isinstance(ei.value.__cause__, PermissionError)
    assert len(calls) == 1


@_needs_fastembed
def test_offline_load_missing_entry_still_falls_back_to_download(monkeypatch):
    """EA-060 的反向守卫（防收窄过头）：`FileNotFoundError` 一类（含 huggingface_hub 的
    `LocalEntryNotFoundError`，其 MRO 是 `(FileNotFoundError, EntryNotFoundError)`——**不含**
    `ValueError`，初版这里写错过）**确实**等同缓存缺失，必须仍走回退下载。
    把收窄做成「只认 ValueError」本测试必红。
    """
    calls = []

    class FakeTE:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            if kwargs.get("local_files_only"):
                raise FileNotFoundError("no local entry")

        def embed(self, texts, batch_size=None):
            return [[0.0] * vector.DIM for _ in texts]
    monkeypatch.setattr("fastembed.TextEmbedding", FakeTE)

    vector.FastEmbedEmbedder().embed(["x"])
    assert [c["local_files_only"] for c in calls] == [True, False]


@_needs_fastembed
def test_fastembed_inference_batch_is_small_not_the_flush_size(monkeypatch):
    """Phase 02：推理批（EMBED_BATCH）与 flush 行数（BATCH）是两回事。把推理批改回 BATCH，
    整组 256 条又会被 padding 到组内最长的那条（实测吞吐约 1/6、峰值内存约 13 倍）——本测试必红。"""
    seen = []

    class FakeTE:
        def __init__(self, **kwargs):
            pass

        def embed(self, texts, batch_size=None):
            seen.append(batch_size)
            return [[0.0] * vector.DIM for _ in texts]
    monkeypatch.setattr("fastembed.TextEmbedding", FakeTE)

    vector.FastEmbedEmbedder().embed(["x"] * 300)
    assert seen == [vector.EMBED_BATCH]
    assert vector.EMBED_BATCH < vector.BATCH


def test_build_index_account_scoped(env):
    store.upsert_batch(env, [mk_row("acct1", "chatA", 1, "账号一的消息"),
                             mk_row("acct2", "chatA", 2, "账号二的消息")])
    assert vector.build_index(accounts=["acct1"], embedder=FakeEmbedder())["embedded_this_run"] == 1
    wm = {(r["account"], r["last_rowid"]) for r in
          env.execute("SELECT account, last_rowid FROM vector_watermark")}
    assert len(wm) == 1 and wm.pop()[0] == "acct1"


def test_build_index_accounts_list_selects_exactly_those_accounts(env):
    store.upsert_batch(env, [mk_row("acct1", "chatA", 1, "账号一的消息"),
                             mk_row("acct2", "chatA", 2, "账号二的消息")])
    res = vector.build_index(accounts=["acct1", "acct2"], embedder=FakeEmbedder())
    assert res == {"embedded_this_run": 2, "skipped_this_run": 0}
    got = {r[0] for r in env.execute("SELECT DISTINCT account FROM vec_messages")}
    assert got == {"acct1", "acct2"}


def test_build_index_empty_accounts_indexes_nothing(env):
    """accounts=[] 是「一个都不索引」，不能退化成「全部账号」——这正是复数参数名的价值。"""
    store.upsert_batch(env, [mk_row("acct", "chatA", 1, "不该被索引的消息")])
    res = vector.build_index(accounts=[], embedder=FakeEmbedder())
    assert res == {"embedded_this_run": 0, "skipped_this_run": 0}
    assert env.execute("SELECT count(*) FROM vec_messages").fetchone()[0] == 0


def test_build_index_return_counts_are_this_run_not_cumulative(env):
    """返回键是「本轮」计数：第二次运行水位线已到顶 → 本轮 0，而 vector_meta 累计值不变。"""
    store.upsert_batch(env, [mk_row("acct", "chatA", 1, "第一条消息"),
                             mk_row("acct", "chatA", 2, "嗯")])     # 1 嵌入 + 1 跳过
    assert vector.build_index(embedder=FakeEmbedder()) == {
        "embedded_this_run": 1, "skipped_this_run": 1}
    meta = env.execute("SELECT embedded, skipped FROM vector_meta").fetchone()
    assert (meta["embedded"], meta["skipped"]) == (1, 1)
    assert vector.build_index(embedder=FakeEmbedder()) == {
        "embedded_this_run": 0, "skipped_this_run": 0}
    meta2 = env.execute("SELECT embedded, skipped FROM vector_meta").fetchone()
    assert (meta2["embedded"], meta2["skipped"]) == (1, 1)   # 累计列不受本轮 0 影响


def test_build_index_counts_accumulate_across_accounts(env):
    """跨账号累加：两个账号各自的 embedded/skipped 汇总成本轮总数。"""
    store.upsert_batch(env, [
        mk_row("acctA", "chatA", 1, "账号A的消息"),
        mk_row("acctA", "chatA", 2, "嗯"),                                   # <2 字跳过
        mk_row("acctB", "chatB", 3, "账号B的消息"),
        mk_row("acctB", "chatB", 4, "[image]", msg_type=3, media_hint="[image]"),
    ])
    assert vector.build_index(embedder=FakeEmbedder()) == {
        "embedded_this_run": 2, "skipped_this_run": 2}


def test_build_index_large_batch_crosses_vec_chunk_boundary(env):
    """spec §9 的合成用例：vec0 内部按 1024 行分块（sqlite-vec issue #245 的回归点），
    跨过该边界时构建必须跑完，且一行不漏。"""
    n = 1100
    store.upsert_batch(env, [mk_row("acct", "chatA", i, f"第 {i} 条消息") for i in range(1, n + 1)])

    res = vector.build_index(embedder=FakeEmbedder())

    assert res["embedded_this_run"] == n
    assert env.execute("SELECT count(*) FROM vec_messages").fetchone()[0] == n
    max_id = env.execute("SELECT max(id) FROM messages").fetchone()[0]
    wm = env.execute("SELECT last_rowid FROM vector_watermark WHERE account='acct'").fetchone()
    assert wm["last_rowid"] == max_id


def test_build_index_mid_run_commit_keeps_rows_and_watermark_in_sync(env):
    """中途提交路径：小 batch/commit_rows 经接口注入（不再 monkeypatch 模块常量），
    逼出提交分支；行数/水位线/返回值三者一致。"""
    store.upsert_batch(env, [mk_row("acct", "chatA", i, f"第 {i} 条需要嵌入的消息")
                             for i in range(1, 6)])

    res = vector.build_index(accounts=["acct"], embedder=FakeEmbedder(),
                             batch=2, commit_rows=2)

    assert res == {"embedded_this_run": 5, "skipped_this_run": 0}
    assert env.execute("SELECT count(*) FROM vec_messages").fetchone()[0] == 5
    wm = env.execute("SELECT last_rowid FROM vector_watermark WHERE account='acct'").fetchone()
    assert wm["last_rowid"] == 5                   # 第 2、4 行各提交过一次，末批补齐第 5 行


def test_build_index_custom_batch_controls_embed_batch_size(env):
    """batch 经接口注入后同时决定分页步长与单次嵌入的行数上限（默认 256 时会是单批 5 行）。"""
    batches: list[int] = []

    class Counting(FakeEmbedder):
        def embed(self, texts):
            batches.append(len(texts))
            return super().embed(texts)

    store.upsert_batch(env, [mk_row("acct", "chatA", i, f"第 {i} 条需要嵌入的消息")
                             for i in range(1, 6)])
    res = vector.build_index(accounts=["acct"], embedder=Counting(), batch=2, commit_rows=4)

    assert batches == [2, 2, 1]
    assert res == {"embedded_this_run": 5, "skipped_this_run": 0}


def test_build_index_custom_commit_rows_sets_crash_boundary(env):
    """commit_rows 经接口注入后决定中途提交点：batch=2、commit_rows=4、第 5 行嵌失败时，
    已落盘的行与水位线都停在第 4 行（默认 commit_rows=5120 时这里会是 0 行）。"""

    class FailOnThirdBatch(FakeEmbedder):
        def __init__(self):
            super().__init__()
            self.embed_calls = 0

        def embed(self, texts):
            self.embed_calls += 1
            if self.embed_calls == 3:
                raise RuntimeError("boom")
            return super().embed(texts)

    store.upsert_batch(env, [mk_row("acct", "chatA", i, f"第 {i} 条需要嵌入的消息")
                             for i in range(1, 6)])
    with pytest.raises(RuntimeError, match="boom"):
        vector.build_index(accounts=["acct"], embedder=FailOnThirdBatch(),
                           batch=2, commit_rows=4)

    assert env.execute("SELECT count(*) FROM vec_messages").fetchone()[0] == 4
    wm = env.execute("SELECT last_rowid FROM vector_watermark WHERE account='acct'").fetchone()
    assert wm["last_rowid"] == 4


class _FailingOnSecondBatch(FakeEmbedder):
    """第二次 embed 抛错：模拟两次提交之间进程被杀（此时新批还没写进 vec_messages）。"""

    def __init__(self):
        super().__init__()
        self.embed_calls = 0

    def embed(self, texts):
        self.embed_calls += 1
        if self.embed_calls == 2:
            raise RuntimeError("boom")
        return super().embed(texts)


def test_build_index_crash_mid_run_leaves_watermark_and_rows_consistent(env):
    """崩溃后「已提交的向量行」必须等于水位线；续跑只补缺口、绝不重复嵌入。"""
    total = 5
    store.upsert_batch(env, [mk_row("acct", "chatA", i, f"第 {i} 条需要嵌入的消息")
                             for i in range(1, total + 1)])

    with pytest.raises(RuntimeError, match="boom"):
        vector.build_index(accounts=["acct"], embedder=_FailingOnSecondBatch(),
                           batch=2, commit_rows=2)

    committed = env.execute("SELECT count(*) FROM vec_messages").fetchone()[0]
    wm = env.execute("SELECT last_rowid FROM vector_watermark WHERE account='acct'").fetchone()
    assert committed > 0, "第一批（2 行）应已在中段提交点落盘，未提交批在 con.close() 时回滚"
    assert wm is not None and wm["last_rowid"] == committed, "水位线必须与其批次同事务提交"

    res = vector.build_index(accounts=["acct"], embedder=FakeEmbedder())
    assert res["embedded_this_run"] == total - committed      # 只补未嵌入的行
    assert env.execute("SELECT count(*) FROM vec_messages").fetchone()[0] == total
    assert env.execute("SELECT count(DISTINCT msg_rowid) FROM vec_messages").fetchone()[0] == total
    wm2 = env.execute("SELECT last_rowid FROM vector_watermark WHERE account='acct'").fetchone()
    assert wm2["last_rowid"] == total


def _seed_search_fixture(env):
    """三条消息、三个可区分向量：问爬山 → A 最相近。"""
    store.upsert_batch(env, [
        mk_row("acct", "chatA", 1, "周末爬山的安排定了吗", ts=1757462400),
        mk_row("acct", "chatB", 2, "明天的会议改到下午三点", ts=1757462500),
        mk_row("acct2", "chatA", 3, "别的账号的爬山消息", ts=1757462600),
    ])
    fake = FakeEmbedder(mapping={
        vector.query_text("爬山"): vec(1.0),
        vector.doc_text(mk_row("acct", "chatA", 1, "周末爬山的安排定了吗", ts=1757462400), None): vec(0.9, 0.1),
        vector.doc_text(mk_row("acct", "chatB", 2, "明天的会议改到下午三点", ts=1757462500), None): vec(0.0, 1.0),
        vector.doc_text(mk_row("acct2", "chatA", 3, "别的账号的爬山消息", ts=1757462600), None): vec(0.95, 0.05),
    }, default=vec(0.0, 1.0))
    vector.build_index(embedder=fake)
    return fake


def test_semantic_search_ranks_and_isolates_account(env):
    fake = _seed_search_fixture(env)
    # 默认距离上限（0.45，另有用例）会丢掉与查询正交的 chatB；这里钉的是排序与账号隔离，显式放开上限
    res = vector.semantic_search("爬山", account="acct", limit=5, embedder=fake,
                                 max_distance=vector.MAX_DISTANCE)
    assert res["mode"] == "semantic" and res["model"] == vector.MODEL_ID
    assert [h["chat_id"] for h in res["hits"]] == ["chatA", "chatB"]
    assert res["hits"][0]["distance"] < res["hits"][1]["distance"]
    assert res["hits"][0]["distance"] < 0.5
    assert all("别的账号" not in (h["content"] or "") for h in res["hits"])


def test_semantic_search_chat_filter_and_limit(env):
    fake = _seed_search_fixture(env)
    # chat 过滤真的限定在该会话：chatA 查询只返回 chatA 自己的那条（它离「会议」很远：放开默认上限）
    a_hits = vector.semantic_search("会议", chat_id="chatA", account="acct", limit=5,
                                    embedder=fake, max_distance=vector.MAX_DISTANCE)["hits"]
    assert [h["chat_id"] for h in a_hits] == ["chatA"]
    assert [h["content"] for h in a_hits] == ["周末爬山的安排定了吗"]
    hits = vector.semantic_search("会议", chat_id="chatB", account="acct", limit=5,
                                  embedder=fake)["hits"]
    assert [h["content"] for h in hits] == ["明天的会议改到下午三点"]
    one = vector.semantic_search("爬山", account="acct", limit=1, embedder=fake)
    assert len(one["hits"]) == 1


def test_semantic_search_errors(env):
    fake = FakeEmbedder()
    # C1 错误契约：core 不再返回 {"error"} dict，而是抛项目异常（hint 走异常属性），
    # 由适配层翻回同样的对外信封。故断言从「dict 字段」改为「异常类型+文案+hint」。
    with pytest.raises(vector.SearchInputError, match="semantic_search 需要"):
        vector.semantic_search("x", account="")
    with pytest.raises(vector.VectorError, match="向量索引为空") as e:
        vector.semantic_search("x", account="acct", embedder=fake)
    assert e.value.hint == "请先构建向量语义索引"      # EA-096：core 只给中立动作
    # 模型不匹配：手工塞一条别的 model_id 的 meta 行
    vector.build_index(embedder=fake)
    env.execute("UPDATE vector_meta SET model_id='fastembed:other:512'")
    env.commit()
    with pytest.raises(vector.VectorError, match="不一致") as e:
        vector.semantic_search("x", account="acct", embedder=fake)
    assert "rebuild" in e.value.hint


def test_semantic_search_requires_account_arg():
    import inspect
    sig = inspect.signature(vector.semantic_search)
    assert sig.parameters["account"].default == ""


def test_build_index_refuses_model_change_without_rebuild(env):
    """换模型不重建 = 往旧模型的向量表里追加新模型的向量 → 必须报错而非静默混用。"""
    store.upsert_batch(env, [mk_row("acct", "chatA", 1, "第一条消息")])
    vector.build_index(embedder=FakeEmbedder())
    env.execute("UPDATE vector_meta SET model_id='fastembed:other:512'")
    env.commit()
    with pytest.raises(vector.VectorError, match="rebuild"):
        vector.build_index(embedder=FakeEmbedder())
    assert vector.build_index(rebuild=True, embedder=FakeEmbedder())["embedded_this_run"] == 1


def test_semantic_search_accepts_degraded_md5_chat_id(env):
    """reader 对无法反查的会话返回 "md5:<hex>"（reader.py 的退化值）；
    把它当过滤条件时必须仍能命中，否则该会话静默搜不到任何东西。"""
    import hashlib
    row = mk_row("acct", "chatA", 1, "周末爬山的安排定了吗")
    store.upsert_batch(env, [row])
    fake = FakeEmbedder(mapping={
        vector.query_text("爬山"): vec(1.0),
        vector.doc_text(row, None): vec(0.9, 0.1),
    }, default=vec(1.0))
    vector.build_index(embedder=fake)
    degraded = "md5:" + hashlib.md5(b"chatA").hexdigest()
    res = vector.semantic_search("爬山", chat_id=degraded, account="acct", embedder=fake)
    assert res["total"] == 1 and res["hits"][0]["chat_id"] == "chatA"


def test_build_index_refuses_when_any_meta_row_is_foreign(env):
    """多行 meta（旧模型行 + 当前模型行）也必须被拦住——只看「最新一行」会漏，
    因为异模型行可能比当前模型行更旧（built_at 只有秒级分辨率）。"""
    store.upsert_batch(env, [mk_row("acct", "chatA", 1, "第一条消息")])
    vector.build_index(embedder=FakeEmbedder())
    env.execute("INSERT INTO vector_meta(model_id, dim, built_at, embedded, skipped) "
                "VALUES ('fastembed:other:512', 512, 1, 7, 0)")   # 比当前模型行更旧
    env.commit()
    with pytest.raises(vector.VectorError, match="rebuild"):
        vector.build_index(embedder=FakeEmbedder())


def test_model_guard_is_shared_by_build_and_search(env):
    """构建与查询的换模型守卫是同一个 helper：同一条件 → 逐字相同的文案与 hint。"""
    store.upsert_batch(env, [mk_row("acct", "chatA", 1, "第一条消息")])
    vector.build_index(embedder=FakeEmbedder())
    env.execute("UPDATE vector_meta SET model_id='fastembed:other:512'")
    env.commit()

    errs = []
    for call in (lambda: vector.build_index(embedder=FakeEmbedder()),
                 lambda: vector.semantic_search("x", account="acct", embedder=FakeEmbedder())):
        with pytest.raises(vector.VectorError) as e:
            call()
        errs.append(e.value)

    assert str(errs[0]) == str(errs[1])                # 文案同源
    assert "不一致" in str(errs[0]) and "rebuild" in str(errs[0])
    assert errs[0].hint == errs[1].hint and "rebuild" in errs[0].hint


def test_build_index_refuses_real_model_change(env, monkeypatch):
    """守卫的真正场景：模型常量变了（而非手工改 meta 行）。"""
    store.upsert_batch(env, [mk_row("acct", "chatA", 1, "第一条消息")])
    vector.build_index(embedder=FakeEmbedder())
    monkeypatch.setattr(vector, "MODEL_ID", "fastembed:other:512")
    with pytest.raises(vector.VectorError, match="rebuild"):
        vector.build_index(embedder=FakeEmbedder())


def test_semantic_search_model_mismatch_wins_over_empty(env):
    """存在异模型行且当前模型行 embedded=0 时，必须报「不一致」而非「索引为空」
    ——这正是两个检查顺序真正起作用的场景。"""
    store.upsert_batch(env, [mk_row("acct", "chatA", 1, "第一条消息")])
    vector.build_index(embedder=FakeEmbedder())
    env.execute("UPDATE vector_meta SET embedded = 0")
    env.execute("INSERT INTO vector_meta(model_id, dim, built_at, embedded, skipped) "
                "VALUES ('fastembed:other:512', 512, 1, 0, 0)")
    env.commit()
    with pytest.raises(vector.VectorError, match="不一致"):
        vector.semantic_search("x", account="acct", embedder=FakeEmbedder())


def test_semantic_search_rejects_non_positive_limit(env):
    """CLI 的 -n 可为负：不能把 k=-1 透传给 sqlite（会抛裸 OperationalError）。"""
    store.upsert_batch(env, [mk_row("acct", "chatA", 1, "第一条消息")])
    vector.build_index(embedder=FakeEmbedder())
    # C1：错误改为抛 SearchInputError，文案不变（原为返回 {"error": ...}）
    with pytest.raises(vector.SearchInputError, match="limit 必须为正整数"):
        vector.semantic_search("x", account="acct", limit=-1, embedder=FakeEmbedder())


def test_cmd_vector_build_prints_progress(tmp_path, monkeypatch, capsys):
    from agent_wechat import cli
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)
    con = store.connect()
    store.upsert_batch(con, [mk_row("acct", "chatA", 1, "明天开评审会")])
    con.close()
    monkeypatch.setattr(vector, "default_embedder", lambda: FakeEmbedder())

    args = argparse.Namespace(account="acct", rebuild=False)
    assert cli.cmd_vector_build(args) == 0
    out = capsys.readouterr().out
    assert "完成" in out and "嵌入 1 行" in out


def test_build_index_embeds_length_sorted(env):
    """spec §7：同批文本按长度升序嵌入，压掉混合长度批次的 padding 浪费。"""
    store.upsert_batch(env, [
        mk_row("acct", "chatA", 1, "这是一条相当长的消息内容需要占用不少字符" * 6),
        mk_row("acct", "chatA", 2, "短消息"),
        mk_row("acct", "chatA", 3, "中等长度的消息内容大概这样子"),
    ])
    seen: list[list[str]] = []

    class Capturing(FakeEmbedder):
        def embed(self, texts):
            seen.append(list(texts))
            return [vec(1.0)] * len(texts)

    vector.build_index(embedder=Capturing())
    assert len(seen) == 1                       # 单批
    lens = [len(t) for t in seen[0]]
    assert lens == sorted(lens)                 # 批内按长度升序


# ---------- T6：消息信封加稳定标识 msg_key（spec §4.3） ----------

def test_semantic_search_hits_carry_msg_key(env):
    """语义检索命中也要带稳定标识 —— 其 hits 是手写字典而非 dict(r)，
    忘加 msg_key 不会在选列那步报错，只会静默缺字段。"""
    from agent_wechat import messages
    fake = _seed_search_fixture(env)
    res = vector.semantic_search("爬山", account="acct", limit=5, embedder=fake)
    assert res["hits"], "夹具没建出命中，下面的断言将恒真"
    for h in res["hits"]:
        assert "msg_key" in h, "semantic_search 的手写字典漏了 msg_key"
        # 形态校验：account|chat_md5|shard|local_id|create_time
        parts = h["msg_key"].split("|")
        assert len(parts) == 5, f"msg_key 形态不对：{h['msg_key']!r}"

def test_display_text_takes_content_only():
    """EA-058：`media_hint` 回退分支已删——它在唯一调用点上不可达（`should_embed` 保证
    content 非空），留着会让 docstring 与代码互相矛盾。把回退加回来，本用例必红。"""
    from agent_wechat import vector

    assert vector.display_text({"content": "  正文  ", "media_hint": "[图片]"}) == "正文"
    assert vector.display_text({"content": "", "media_hint": "[图片]"}) == ""


def test_semantic_search_rejects_an_empty_query():
    """空/全空白 query 必须在入口被拒——与 `search` 的 EA-073 同源。

    此前这里没有判据：空的 query 经 `query_text` 只剩 BGE 指令前缀，照样进 KNN，
    **有索引时**返回 k 条「最近邻」噪声、`total > 0`，用户以为搜到了东西。
    """
    with pytest.raises(errors.SearchInputError):
        vector.semantic_search("   ", account="acct")
    with pytest.raises(errors.SearchInputError):
        vector.semantic_search("", account="acct")


def test_a_held_write_lock_surfaces_as_vector_error_not_bare_sqlite(env):
    """另一条写入方占着锁时，增量段的失败必须是 `VectorError`（带中文原因与指引）。

    此前只有 rebuild 段包了异常：增量段的 `database is locked` 以裸 `OperationalError`
    逃出 core，`sync._sync_vector` 只接项目异常，整次同步被记成 failed。
    """
    import sqlite3
    store.upsert_batch(env, [mk_row("acct", "chatA", 1, "第一条消息")])
    holder = sqlite3.connect(store.DB_PATH, timeout=0)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(vector.VectorError, match="向量索引写入失败") as ei:
            vector.build_index(embedder=FakeEmbedder())
        assert "写锁" in (ei.value.hint or "")
    finally:
        holder.rollback()
        holder.close()


def test_default_embedder_is_one_instance_under_concurrent_first_calls(monkeypatch):
    """MCP SDK 把同步工具放进线程池：两个并发的首次调用此前会各建一个实例、各载一份模型
    （实例内的锁只管同一个实例）。构造放慢到能让线程交错，断言只建出一个。"""
    import threading
    import time

    made = []

    class _Slow:
        def __init__(self):
            time.sleep(0.05)
            made.append(self)

    monkeypatch.setattr(vector, "FastEmbedEmbedder", _Slow)
    monkeypatch.setattr(vector, "_default_embedder", None)
    got = []
    ts = [threading.Thread(target=lambda: got.append(vector.default_embedder()))
          for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(made) == 1 and all(g is made[0] for g in got), (len(made), len(got))


def test_a_missing_semantic_extra_is_a_vector_error_naming_the_extra(monkeypatch):
    """fastembed 是可选安装项：没装时给项目异常（检索据此降级），不让裸 ImportError 穿出去。"""
    import sys
    from agent_wechat import errors, vector
    monkeypatch.setitem(sys.modules, "fastembed", None)       # import 即 ImportError
    with pytest.raises(errors.VectorError, match="未安装语义检索组件") as ei:
        vector.FastEmbedEmbedder()._ensure()
    assert "--extra semantic" in ei.value.hint


def test_the_semantic_hint_covers_both_environments_and_names_no_unpublished_package():
    """项目 `.venv`（`uv sync --extra semantic`）与 `uv tool install` 的全局工具环境各自独立：
    只给前一条会让全局命令的用户装完仍报「未安装」；项目没发布到 PyPI，`pip install agent-wechat[…]` 装不到。"""
    from agent_wechat import vector
    hints = [vector.SEMANTIC_HINT]
    assert all("--extra semantic" in h and "uv tool install" in h for h in hints), hints
    assert not any("pip install" in h for h in hints), hints


def test_rebuild_without_the_semantic_extra_refuses_before_dropping_anything(monkeypatch):
    """没装 fastembed 时 `--rebuild` 不许先把现有索引删光、再在第一次嵌入时失败。"""
    from agent_wechat import errors, vector
    monkeypatch.setattr(vector, "semantic_installed", lambda: False)
    monkeypatch.setattr(vector, "connect", lambda: pytest.fail("不该打开索引（更不该清表）"))
    with pytest.raises(errors.VectorError, match="未安装语义检索组件"):
        vector.build_index(rebuild=True, embedder=vector.FastEmbedEmbedder())


def test_semantic_search_offset_pages_through_the_ranking(env):
    """offset 跳过排在前面的命中：两页拼起来等于一次取全，不重不漏。"""
    fake = _seed_search_fixture(env)
    wide = vector.MAX_DISTANCE                  # 第二名离查询很远：放开默认距离上限
    full = vector.semantic_search("爬山", account="acct", limit=5, embedder=fake,
                                  max_distance=wide)["hits"]
    p1 = vector.semantic_search("爬山", account="acct", limit=1, embedder=fake,
                                max_distance=wide)["hits"]
    p2 = vector.semantic_search("爬山", account="acct", limit=1, offset=1, embedder=fake,
                                max_distance=wide)
    assert [h["msg_key"] for h in p1 + p2["hits"]] == [h["msg_key"] for h in full]
    assert p2["total"] == 1
    assert vector.semantic_search("爬山", account="acct", limit=1, offset=9, embedder=fake)["hits"] == []
    with pytest.raises(errors.SearchInputError, match="offset"):
        vector.semantic_search("爬山", account="acct", offset=-1, embedder=fake)
