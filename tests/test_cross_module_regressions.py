"""全量审查第二阶段修掉的几处缺陷，各一组回归用例。只用合成数据，不碰真实微信数据与 ~/.agent-wechat。

A. purge --chat 与**同步执行**的导出（媒体 / 会话）之间的竞态：`tasks.claim`；
   以及索引库不在时 `purge --chat --yes` 漏查总目录页。
B. sync 源侧重试与导出失败：已提交/已跳过的行从调用方传给 `export.run_export` 的 `out` 里数。
C. `message_content` 源级降级的友好文案。
D. 只读 sqlite URI 的百分号转义（`private.sqlite_ro_uri`）。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time

import pytest

from agent_wechat import (cli, errors, exclusions, export, keys, media, messages, private,
                          purge, reader, search, store, sync, tasks, usecases, vector)
from agent_wechat.usecases import _core

from test_cli import _isolate
from test_reader_export_pipeline import ACCT, FRIEND, PW, T0, enc_db
from test_sync_ops import _env
from helpers import acct_root, destroy_clock

CHAT = "victim@chatroom"


# ---------------------------------------------------------------- A. 同步导出占住在飞闸门

def _wx_contact(tmp_path, monkeypatch, contacts):
    """合成 contact.db（账号目录 ACCT）+ 密钥缓存。contacts: [(username, remark)]。"""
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


def _purge_refused() -> bool:
    """`execute_chat` 的在飞闸门此刻拒不拒绝（空计划：闸门之后什么都不删）。"""
    try:
        purge.execute_chat(purge.ChatPlan(()))
    except errors.PurgeRefused as exc:
        assert "长任务正在运行" in str(exc)
        return True
    return False


def test_purge_refused_while_media_export_runs_and_allowed_after(tmp_path, monkeypatch):
    import test_media as tm
    _isolate(tmp_path, monkeypatch)
    _wx_contact(tmp_path, monkeypatch, [(CHAT, "小李")])
    docs = tmp_path / "Documents"
    monkeypatch.setattr(private, "CONTAINER", docs)
    kv = docs / "app_data/net/kvcomm"
    kv.mkdir(parents=True)
    (kv / "key_999999_1_2_3_4_5_input.statistic").write_bytes(b"")
    # 4 个可验证样本（放在别的会话目录）让 derive_keys 通过；目标会话目录放一个 FIFO，
    # 真实 media.export_media 读它时会阻塞，主线程据此观察在飞记录与 purge 闸门。
    bare = private.bare_wxid(ACCT)
    aes = hashlib.md5(("999999" + bare).encode()).hexdigest()[:16].encode()
    sample_dir = (private.XWECHAT_FILES / ACCT / "msg/attach" / ("b" * 32)
                  / "2026-08" / "Img")
    sample_dir.mkdir(parents=True)
    for i in range(4):
        (sample_dir / f"sam{i}.dat").write_bytes(tm.build_v2_dat(
            tm.jpeg_like(64), b"\x33" * 8 + b"\xff\xd9", aes, tm.FAKE_XOR))
    cm = messages.chat_md5(CHAT)
    img_dir = private.XWECHAT_FILES / ACCT / "msg/attach" / cm / "2026-09" / "Img"
    img_dir.mkdir(parents=True)
    fifo = img_dir / "beef.dat"
    os.mkfifo(fifo)
    seen = {}
    result = {}

    def worker():
        result["res"] = usecases.media_export("小李", kinds=["image"], account=ACCT)

    t = threading.Thread(target=worker)
    t.start()
    for _ in range(2000):
        if any(x.get("chat_id") == CHAT for x in tasks.running()):
            break
        time.sleep(0.005)
    seen["running"] = [(x["kind"], x.get("chat_id")) for x in tasks.running()]
    seen["refused"] = _purge_refused()
    with open(fifo, "wb") as f:          # 放行：写入非法 dat，解密失败计 failed
        f.write(b"not a dat")
    t.join(timeout=10)
    assert not t.is_alive()
    assert seen == {"running": [("media_export", CHAT)], "refused": True}
    assert tasks.running() == [] and not _purge_refused(), "导出结束后 purge 放行"
    assert tasks.snapshot() == {}, "claim 的记录退出即删，不占已结束记录的名额"


def test_chat_export_claim_is_released_when_export_raises(tmp_path, monkeypatch):
    """会话导出读索引那一步就抛：记录照样释放，purge 随后放行。"""
    _isolate(tmp_path, monkeypatch)
    _wx_contact(tmp_path, monkeypatch, [(CHAT, "小李")])
    with store.open():
        pass
    # 另一条连接把索引库切到回滚日志并持排他锁：chat_export 在 claim 内读索引会等锁超时，
    # 抛 IndexUnavailable——等待期间主线程观察在飞记录与 purge 闸门。
    lock = sqlite3.connect(store.DB_PATH, timeout=0.1)
    lock.execute("PRAGMA journal_mode=DELETE")
    lock.execute("BEGIN EXCLUSIVE")
    seen = {}
    result = {}

    def worker():
        try:
            usecases.chat_export("小李", account=ACCT)
        except BaseException as exc:          # noqa: BLE001
            result["exc"] = exc

    t = threading.Thread(target=worker)
    t.start()
    for _ in range(2000):
        if tasks.running():
            break
        time.sleep(0.005)
    seen["refused"] = _purge_refused()
    t.join(timeout=15)
    lock.rollback()
    lock.close()
    assert not t.is_alive()
    assert isinstance(result.get("exc"), errors.IndexUnavailable)
    assert seen == {"refused": True}
    assert tasks.running() == [] and not _purge_refused()


def test_claim_keeps_long_task_history_and_is_not_absorbed(tmp_path, monkeypatch):
    """大量短 claim 不挤掉已结束的长任务记录（`KEEP_FINISHED` 上限）；同目标的后台导出
    不会被吸收进 claim 那条没有 runner 的记录（kind 不同）。"""
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(tasks, "KEEP_FINISHED", 3)
    done = {"id": "longtask0001", "kind": "export", "status": "done", "rows": 9,
            "started_at": T0, "updated_at": T0, "finished_at": 2**31 - 1, "error": None,
            "pid": 1, "account": ACCT, "chat_id": None, "full": False}
    tasks._persist_locked({done["id"]: done})
    for _ in range(5):
        with tasks.claim("media_export", account=ACCT, chat_id=CHAT):
            pass
    assert list(tasks.snapshot() or {}) == ["longtask0001"]
    with tasks.claim("chat_export", account=ACCT, chat_id=CHAT):
        (claimed,) = [t["id"] for t in tasks.running()]
        tid = tasks.start("export", lambda _tid: 0, account=ACCT, chat_id=CHAT, full=False)
    assert tid != claimed
    for _ in range(500):          # 等后台线程到终态（conftest 的隔离闸要求）
        rec = tasks.status(tid)
        assert isinstance(rec, dict)
        if rec["status"] != "running":
            break
        time.sleep(0.01)
    assert rec["status"] == "done" and claimed not in (tasks.snapshot() or {})


def test_media_export_refused_during_purge_does_not_recreate_index(tmp_path, monkeypatch):
    """purge 期间被拒的 media export 不许先把被删的 index.db 建回来。"""
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(tasks, "TASKS_FILE", tmp_path / "tasks.json")
    if store.DB_PATH.exists():
        store.DB_PATH.unlink()
    tasks.TASKS_FILE.write_text(json.dumps({"p": {
        "id": "p", "kind": "purge", "status": "running", "pid": __import__("os").getpid(),
        "started_at": int(time.time()), "updated_at": int(time.time())}}))
    with pytest.raises(errors.TaskBusy, match="正在销毁"):
        usecases.media_export("小李", kinds=["video"])
    assert not store.DB_PATH.exists(), "被拒的导出不许重建索引库"


def test_purge_chat_yes_without_index_counts_the_index_page(tmp_path, monkeypatch, capsys):
    """索引库不在、`media/<md5>/` 已没了，但总目录页 `media/index.html` 还列着该会话那一行：
    `--yes` 不许退 0（此前这一支只看导出目录，总目录页里的会话 id 与条数被放过）。"""
    home = _isolate(tmp_path, monkeypatch)
    md5 = messages.chat_md5("victim")
    with store.open() as con:
        exclusions.add(con, [(f"{ACCT}|{md5}|message_0.db|1", ACCT, md5)])
    (home / "index.db").unlink()
    acct_root(home / "media", ACCT).mkdir(parents=True)
    page = acct_root(home / "media", ACCT) / "index.html"
    page.write_text(f'<a href="{md5}/chat/index.html">victim</a>', encoding="utf-8")
    _wx_contact(tmp_path, monkeypatch, [("victim", "小李")])
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--yes", "--account", ACCT])
    assert ei.value.code == 1
    assert str(page) in capsys.readouterr().err
    assert page.exists() and not (home / "index.db").exists()


# ---------------------------------------------------------------- B. sync 重试的计数

def _tear_after_first_batch(monkeypatch):
    """第一次导出交出第一批（随即逐批提交）后抛 SourceUnreadable；之后照常。"""
    orig = reader.MessageReader.iter_all
    calls = []

    def tearing(self, *a, **k):
        calls.append(1)
        it = orig(self, *a, **k)
        if len(calls) > 1:
            yield from it
            return
        yield next(it)
        raise errors.SourceUnreadable("读取微信库时页校验失败（页无法解密或已损坏）")
    monkeypatch.setattr(reader.MessageReader, "iter_all", tearing)
    return calls


def _exclude_first_message(monkeypatch) -> None:
    # 销毁时刻定在第一条上：其余几条是销毁之后的新消息
    destroy_clock(monkeypatch, T0 + 1)
    md5 = messages.chat_md5(FRIEND)
    with store.open() as con:
        exclusions.add(con, [(messages.row_key(ACCT, md5, "message_0.db", 1, T0 + 1), ACCT, md5)])


@pytest.mark.parametrize("full", [False, True])
def test_sync_retry_counts_rows_committed_and_skipped_by_the_failed_attempt(
        tmp_path, monkeypatch, full):
    """失败那次已提交 1 行、跳过 1 行（被排除），重试时水位线已前进。增量：两个数都要累加进来
    （此前 skipped 数不到）；全量：重试清水位线重扫整段，失败那次不能再加一遍（此前按 max(id)
    推算会把那 1 行数两次）。第八轮起行数只计「真正新插入」，全量重试重扫时那 1 行已在库里、
    不会再数，所以失败那次的行数两种模式都累加。"""
    _env(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "SOURCE_RETRY_DELAY", 0)
    _exclude_first_message(monkeypatch)
    calls = _tear_after_first_batch(monkeypatch)
    res = sync.run_sync(ACCT, full=full, skip_vector=True)
    with store.open() as con:
        in_index = con.execute("SELECT count(*) FROM messages").fetchone()[0]
    assert len(calls) == 2 and in_index == 1
    assert (res.status, res.exported, res.skipped) == ("ok", 1, 1)


def test_run_export_reports_partial_counts_on_failure(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    _exclude_first_message(monkeypatch)
    _tear_after_first_batch(monkeypatch)
    out = export.ExportResult()
    with pytest.raises(errors.SourceUnreadable):
        export.run_export(ACCT, out=out)
    assert (out.rows, out.skipped) == (1, 1)


def _batch_fails(monkeypatch, nth):
    """每批 2 行；第 nth 批写库时抛 `IndexUnavailable`（不重试的那一类），前面几批已提交。"""
    monkeypatch.setattr(store, "BATCH", 2)
    real = store.upsert_batch_counted
    batches = []

    def failing(con, rows):
        batches.append(len(rows))
        if len(batches) == nth:
            raise errors.IndexUnavailable("本地检索库不可用：disk I/O error")
        return real(con, rows)
    monkeypatch.setattr(store, "upsert_batch_counted", failing)
    return batches


@pytest.mark.parametrize("full", [False, True])
def test_a_failed_export_still_reports_committed_rows(tmp_path, monkeypatch, full):
    _env(tmp_path, monkeypatch, texts=("甲一", "乙二", "丙三"))
    _exclude_first_message(monkeypatch)
    batches = _batch_fails(monkeypatch, 2)
    out = export.ExportResult()
    with pytest.raises(errors.IndexUnavailable):
        export.run_export(ACCT, full=full, out=out)
    with store.open() as con:
        in_index = con.execute("SELECT count(*) FROM messages").fetchone()[0]
    assert batches == [2, 1]
    assert (out.rows, out.skipped, in_index) == (1, 1, 1)


@pytest.fixture
def export_fails_midway(tmp_path, monkeypatch):
    """第三批写库失败：前两批已提交 3 行、挡下 1 行；进度只在第一批之后报过一次（那时是 1 行）。"""
    _env(tmp_path, monkeypatch, texts=("甲一", "乙二", "丙三", "丁四", "戊五"))
    _exclude_first_message(monkeypatch)
    batches = _batch_fails(monkeypatch, 3)
    yield
    assert batches == [2, 2, 1]
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM messages").fetchone()[0] == 3


@pytest.mark.parametrize("full", [False, True])
def test_a_failed_export_task_reports_what_was_committed(export_fails_midway, full):
    """MCP：失败的任务记录里 `rows` 不能停在上一次进度，`skipped` 也不能缺。"""
    seen = tasks.finished_count()
    tid = usecases.export_history(full=full, account=ACCT)["task_id"]
    tasks.wait_finished(seen, 20)
    st = tasks.status(tid)
    assert (st["status"], st["rows"], st["skipped"]) == ("failed", 3, 1)
    assert "disk I/O error" in st["error"] and "processed" not in st


def test_a_failed_cli_export_says_what_was_committed(export_fails_midway, capsys):
    with pytest.raises(SystemExit) as ei:
        cli.main(["export", "--account", ACCT])
    assert ei.value.code == 1
    err = capsys.readouterr().err.splitlines()
    assert err[0] == "提示：停下之前已写入 3 行，都在索引里；重跑不会重复写"
    assert "disk I/O error" in err[1] and len(err) == 2


def test_a_cli_export_that_committed_nothing_only_reports_the_error(tmp_path, monkeypatch, capsys):
    _env(tmp_path, monkeypatch)
    _batch_fails(monkeypatch, 1)
    with pytest.raises(SystemExit):
        cli.main(["export", "--account", ACCT])
    err = capsys.readouterr().err
    assert "disk I/O error" in err and "已写入" not in err


def _sync_counts():
    """sync 一轮之后 `sync_state.stats` 与 `sync.log` 末行各自记的 (行数, 跳过数)。"""
    with store.open() as con:
        stats = json.loads(store.load_sync_state(con, ACCT)["stats"])
    line = json.loads(sync.log_path().read_text().splitlines()[-1])
    return ((stats.get("exported"), stats.get("skipped")), (line["exported"], line["skipped"]))


@pytest.mark.parametrize("full", [False, True])
def test_sync_reports_committed_counts_when_the_export_fails(tmp_path, monkeypatch, full):
    """不重试的失败：`full` 下这一次的跳过数也算数（没有下一次重扫来重报）。"""
    _env(tmp_path, monkeypatch, texts=("甲一", "乙二", "丙三"))
    _exclude_first_message(monkeypatch)
    batches = _batch_fails(monkeypatch, 2)
    res = sync.run_sync(ACCT, full=full, skip_vector=True)
    assert batches == [2, 1]
    assert (res.status, res.exported, res.skipped) == ("index_unavailable", 1, 1)
    assert _sync_counts() == ((1, 1), (1, 1))


@pytest.mark.parametrize("full", [False, True])
def test_sync_counts_when_every_attempt_fails_at_the_source(tmp_path, monkeypatch, full):
    """两次都读到一半失败，两种模式都只该记 1：增量第二次从水位线之后读、读不到第一次那批；
    `full` 的两次扫的是同一批被排除的行，只能算一遍。"""
    _env(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "SOURCE_RETRY_DELAY", 0)
    _exclude_first_message(monkeypatch)
    orig = reader.MessageReader.iter_all
    calls = []

    def always_tears(self, *a, **k):
        calls.append(1)
        yield from orig(self, *a, **k)
        raise errors.SourceUnreadable("读取微信库时页校验失败（页无法解密或已损坏）")
    monkeypatch.setattr(reader.MessageReader, "iter_all", always_tears)
    res = sync.run_sync(ACCT, full=full, skip_vector=True)
    assert len(calls) == 2
    assert (res.status, res.exported, res.skipped) == ("source_unavailable", 1, 1)
    assert _sync_counts() == ((1, 1), (1, 1))


# ---------------------------------------------------------------- C. 解压失败的降级文案

def test_message_content_degradation_has_a_friendly_effect():
    class _R:
        _drift: list = []
        _source_notes = [("message_content", "message/message_0.db")]
    (d,) = _core.collect_degradations(_R())    # type: ignore[arg-type]
    assert d.effect == "部分消息正文解压失败，以 [解压失败] 占位（message/message_0.db）"
    assert d.envelope() == {"capability": "message_content", "effect": d.effect}
    assert not d.drift


# ---------------------------------------------------------------- D. 只读 URI 的转义

@pytest.fixture
def odd_dir(tmp_path):
    d = tmp_path / "a?b#c%41 d"
    d.mkdir()
    return d


def _make_db(p) -> None:
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE t (x)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    con.close()


def test_sqlite_ro_uri_opens_the_named_file_read_only(odd_dir, tmp_path):
    db = odd_dir / "index.db"
    _make_db(db)
    con = sqlite3.connect(private.sqlite_ro_uri(db), uri=True)
    try:
        assert con.execute("SELECT x FROM t").fetchall() == [(1,)]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            con.execute("INSERT INTO t VALUES (2)")
    finally:
        con.close()
    assert sorted(p.name for p in tmp_path.iterdir()) == [odd_dir.name]


def test_store_open_readonly_with_odd_home(odd_dir, tmp_path, monkeypatch):
    db = odd_dir / "index.db"
    _make_db(db)
    monkeypatch.setattr(store, "DB_PATH", db)
    with store.open_readonly() as con:
        assert con.execute("SELECT x FROM t").fetchall() == [(1,)]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            con.execute("INSERT INTO t VALUES (2)")
    assert sorted(p.name for p in tmp_path.iterdir()) == [odd_dir.name], "不许另开一个截断路径"


def test_vector_warm_up_reads_the_odd_home(odd_dir, tmp_path, monkeypatch):
    db = odd_dir / "index.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE vector_meta (model_id TEXT, embedded INTEGER)")
    con.execute("INSERT INTO vector_meta VALUES (?, 0)", (vector.MODEL_ID,))
    con.commit()
    con.close()
    models = odd_dir / "models"
    models.mkdir()
    (models / "x").write_text("")
    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(vector, "MODEL_CACHE_DIR", models)
    monkeypatch.setattr(vector, "semantic_installed", lambda: True)
    assert vector.warm_up_if_ready() is False          # embedded=0：读到的是这个库
    assert sorted(p.name for p in tmp_path.iterdir()) == [odd_dir.name], "不许另开一个截断路径"
