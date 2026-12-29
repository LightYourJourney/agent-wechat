"""第十轮审查回归（核心）：并发导出误标「源已删除」、跳过分片的同步记 `partial`、在途构建漏投
重嵌、合成占位进辅助索引、1–2 字辅助命中没有片段、转发子项的发送人 / 时间不设限、补建裸 sqlite
错误、孤立代理字符、图片 missing 多计、语音库每批重开、评论表情重复取件。

合成加密库 / 合成索引库；不联网、不碰真实数据目录（conftest 的隔离闸 + 各用例自己的 patch）。
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import html
import json
import sqlite3
import sys

import pytest

from agent_wechat import (appmsg, cli, decrypt, errors, export, mcp_server, media, messages, private,
                          reader, search, sns_media, store, sync, usecases)

import test_media as tm
import test_forward_parse as fwd
import test_moments_comment_media as mom
import test_shard_skip_and_purge_parts as p1b
from moments_fixtures import build_env
from test_chat_export import _MSG_SQL, chat_env, con  # noqa: F401  （夹具）
from test_reader_export_pipeline import ACCT, FRIEND, T0, build_shard
from test_quote_aux_index import (_aux, _key, _queue, _requeue_env, _write_quote,  # noqa: F401
                                 env)
from test_source_gone_marks import _marks
from test_sync_audit import SHARD, _base, _rows
from helpers import acct_root


# ---------------------------------------------------------------- 1. 并发导出不误标

@pytest.mark.parametrize("audit_rows", [0, 10], ids=["forward", "lookback"])
def test_concurrent_export_never_marks_rows_beyond_its_own_snapshot(tmp_path, monkeypatch,
                                                                   audit_rows):
    """A 取完分片快照（只有 1–3）之后，B 从更新的快照写进 4、5；A 接着核对这张表时不得把 4、5
    当成「源里已没有」——它们根本不在 A 的快照里。改前前向核对的区间开到表尾（`hi=None`），
    回看读到表尾时同样开到表尾，两条路都会标上。"""
    wx_root, _ = _base(tmp_path, monkeypatch, _rows(3))
    assert export.run_export(ACCT, audit_rows=0).rows == 3
    real = reader.MessageReader._shard_tables
    nested = {"done": False}

    def racing(self, con, want):
        tables = real(self, con, want)
        if not nested["done"]:
            nested["done"] = True
            build_shard(wx_root, ACCT, SHARD, {FRIEND: _rows(5)}, [FRIEND])
            assert export.run_export(ACCT, audit_rows=0).rows == 2           # B：写进 4、5
        return tables

    monkeypatch.setattr(reader.MessageReader, "_shard_tables", racing)
    export.run_export(ACCT, audit_rows=audit_rows)                     # A
    assert nested["done"]
    with store.open() as con_:
        assert con_.execute("SELECT count(*) FROM messages").fetchone()[0] == 5
        assert _marks(con_) == set()


def _second_generation(n: int) -> list[tuple]:
    """删表重建后的新一代：local_id 从 1 重来，create_time 与旧一代（`T0 + i`）错开。"""
    return [(i, 1, 1, T0 + 100 + i, f"二代{i}", 0) for i in range(1, n + 1)]


def _marked_ts(con_) -> set[int]:
    return {r[0] for r in con_.execute(
        "SELECT ts FROM messages WHERE source_gone_at IS NOT NULL")}


@pytest.mark.parametrize(("a_rows", "new_gen", "audit_rows"),
                         [(5, 5, 0), (3, 2, 10)], ids=["forward", "lookback"])
def test_a_rebuild_seen_by_a_concurrent_export_is_not_marked_from_the_old_snapshot(
        tmp_path, monkeypatch, a_rows, new_gen, audit_rows):
    """A 取快照时表还是旧一代；随后微信删表重建，B 从新快照导出（识别重建、标旧一代、写进新一代）。
    A 接着核对：索引里 B 刚写的新一代行与 A 快照里同号的旧行 create_time 对不上，改前被当成
    「源里已没有」标上——活着的消息被标成已删除。前向（新一代编号落在 A 的 `(水位线, 快照表尾]`
    里）与回看（新一代编号落在回看段里）两条路都会中。"""
    wx_root, _ = _base(tmp_path, monkeypatch, _rows(3))
    assert export.run_export(ACCT, audit_rows=0).rows == 3
    build_shard(wx_root, ACCT, SHARD, {FRIEND: _rows(a_rows)}, [FRIEND])   # A 将看到的旧一代
    real = reader.MessageReader._shard_tables
    nested = {"done": False}

    def racing(self, con, want):
        tables = real(self, con, want)
        if not nested["done"]:
            nested["done"] = True
            build_shard(wx_root, ACCT, SHARD, {FRIEND: _second_generation(new_gen)}, [FRIEND])
            assert export.run_export(ACCT, audit_rows=0).rows == new_gen      # B：重建 → 写新一代
        return tables

    monkeypatch.setattr(reader.MessageReader, "_shard_tables", racing)
    export.run_export(ACCT, audit_rows=audit_rows)                       # A（旧快照）
    assert nested["done"]
    live = {T0 + 100 + i for i in range(1, new_gen + 1)}
    with store.open() as con_:
        assert _marked_ts(con_) & live == set(), "新一代是活消息，不得被旧快照标成已删除"


def test_a_rebuild_inside_one_snapshot_still_marks_the_old_generation(tmp_path, monkeypatch):
    """收紧候选之后，一致快照里的重建照标：上一轮写下的旧一代在新快照里没有了。"""
    wx_root, _ = _base(tmp_path, monkeypatch, _rows(3))
    assert export.run_export(ACCT, audit_rows=10).rows == 3
    build_shard(wx_root, ACCT, SHARD, {FRIEND: _second_generation(2)}, [FRIEND])
    assert export.run_export(ACCT, audit_rows=10).rows == 2
    with store.open() as con_:
        assert _marked_ts(con_) == {T0 + 1, T0 + 2, T0 + 3}


def test_snapshot_bound_still_marks_a_deleted_row_inside_it(tmp_path, monkeypatch):
    """上界收紧到快照里的最大 local_id 之后，快照之内的删除照标（不是一刀切不标了）。"""
    wx_root, _ = _base(tmp_path, monkeypatch, _rows(4))
    assert export.run_export(ACCT, audit_rows=10).rows == 4
    build_shard(wx_root, ACCT, SHARD, {FRIEND: [r for r in _rows(4) if r[0] != 2]}, [FRIEND])
    export.run_export(ACCT, audit_rows=10)
    with store.open() as con_:
        assert _marks(con_) == {2}


# ---------------------------------------------------------------- 2. 跳过分片的同步记 partial

TORN = "读取微信库时页校验失败（页无法解密或已损坏）"


def test_a_persistently_skipped_shard_makes_sync_partial_and_is_persisted(tmp_path, monkeypatch):
    p1b._two_shard_sync_env(tmp_path, monkeypatch)
    p1b._fail_open(monkeypatch, "message_1.db", lambda: errors.SourceUnreadable(TORN))
    res = sync.run_sync(ACCT, skip_vector=True)
    assert (res.status, res.exported, res.ok) == (sync.PARTIAL, 2, True)
    assert sync.PARTIAL == "partial"
    assert "message/message_1.db" in (res.detail or "") and res.hint
    # 终态与日志里都留着：只看那一次的 JSON 才知道少了一个库是不够的
    info = sync.diagnose(ACCT)
    st = info["sync_state"]
    assert st["status"] == "partial" and "message/message_1.db" in st["error"]
    assert json.loads(st["stats"])["skipped_shards"] == ["message/message_1.db"]
    assert any("message/message_1.db" in p for p in info["problems"]), info["problems"]
    last = json.loads(sync.log_path().read_text(encoding="utf-8").splitlines()[-1])
    assert last["status"] == "partial" and last["skipped_shards"] == ["message/message_1.db"]


def test_skipped_shard_still_reaches_doctor_when_the_vector_phase_also_fails(tmp_path, monkeypatch):
    """同一轮向量阶段也失败时状态被 `vector_unavailable` 盖掉（退出码 1 更重），但被跳过的库
    不能因此从 doctor 里消失：改前 doctor 只认 `status == partial`。"""
    p1b._two_shard_sync_env(tmp_path, monkeypatch)
    p1b._fail_open(monkeypatch, "message_1.db", lambda: errors.SourceUnreadable(TORN))
    monkeypatch.setattr(sync, "_sync_vector", lambda acct: {"error": "向量构建失败（测试）"})
    res = sync.run_sync(ACCT)
    assert res.status == sync.VECTOR_UNAVAILABLE
    info = sync.diagnose(ACCT)
    assert any("message/message_1.db" in p for p in info["problems"]), info["problems"]


def test_partial_sync_exits_zero(tmp_path, monkeypatch, capsys):
    p1b._two_shard_sync_env(tmp_path, monkeypatch)
    p1b._fail_open(monkeypatch, "message_1.db",
                   lambda: errors.DecryptError("message_1.db: 解密失败（DatabaseError）"))
    code = cli.cmd_sync(argparse.Namespace(account=ACCT, full=False, skip_vector=True, json=True))
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["status"] == "partial" and out["ok"] is True


def test_a_clean_sync_after_a_partial_one_clears_the_problem(tmp_path, monkeypatch):
    p1b._two_shard_sync_env(tmp_path, monkeypatch)
    real = decrypt.open_db
    p1b._fail_open(monkeypatch, "message_1.db", lambda: errors.SourceUnreadable(TORN))
    assert sync.run_sync(ACCT, skip_vector=True).status == "partial"
    monkeypatch.setattr(decrypt, "open_db", real)
    assert sync.run_sync(ACCT, skip_vector=True).status == "ok"
    assert not any("跳过" in p for p in sync.diagnose(ACCT)["problems"])


def test_the_health_snapshot_describes_this_round_not_the_previous_one(tmp_path, monkeypatch):
    """终态里的健康快照与随后跑一次 doctor 看到的是同一个数。改前快照在本轮终态落库之前取，
    「上次同步不完整」判的是上一轮：失败之后成功的那一轮多报一个，跳过了库的那一轮反而少报一个。"""
    p1b._two_shard_sync_env(tmp_path, monkeypatch)
    real_run, real_open = sync.export.run_export, decrypt.open_db

    def problems():
        res = sync.run_sync(ACCT, skip_vector=True)
        return res.status, res.health["problems"], len(sync.diagnose(ACCT)["problems"])

    status, clean, doctor = problems()
    assert (status, doctor) == ("ok", clean)

    def gone(*a, **k):
        raise errors.DataNotFound("找不到微信数据目录（测试）")
    monkeypatch.setattr(sync.export, "run_export", gone)
    assert sync.run_sync(ACCT, skip_vector=True).status == sync.SOURCE_UNAVAILABLE
    monkeypatch.setattr(sync.export, "run_export", real_run)
    assert problems() == ("no_new", clean, clean)

    p1b._fail_open(monkeypatch, "message_1.db", lambda: errors.SourceUnreadable(TORN))
    assert problems() == ("partial", clean + 1, clean + 1)
    monkeypatch.setattr(decrypt, "open_db", real_open)
    assert problems() == ("no_new", clean, clean)


@pytest.mark.parametrize("status", [sync.KEY_MISSING, sync.KEY_INVALID])
def test_a_key_failure_does_not_hide_the_shard_skipped_one_round_earlier(tmp_path, monkeypatch,
                                                                         status):
    """每个账号只留最近一次的终态：上一轮跳过的库还没补上，这一轮又卡在密钥上，记录被它盖掉。
    改前密钥两态不算「没做完」，查那个库里的消息得 0 条、一句提示也没有。"""
    p1b._two_shard_sync_env(tmp_path, monkeypatch)
    p1b._fail_open(monkeypatch, "message_1.db", lambda: errors.SourceUnreadable(TORN))
    assert sync.run_sync(ACCT, skip_vector=True).status == "partial"

    def fail(*a, **k):
        raise (errors.KeyNotFound("没有密钥缓存（测试）") if status == sync.KEY_MISSING
               else errors.DecryptError("sqlcipher 解密失败: bad key"))
    monkeypatch.setattr(*((sync.keys, "get_passphrase") if status == sync.KEY_MISSING
                          else (sync.export, "run_export")), fail)
    assert sync.run_sync(ACCT, skip_vector=True).status == status
    assert usecases.index_state(ACCT).state == "incomplete"
    assert any(p.startswith("上次同步不完整") for p in sync.diagnose(ACCT)["problems"])


# ---------------------------------------------------------------- 3. 在途构建的引用改写也投递重嵌

def test_quote_changed_above_the_vector_watermark_is_still_queued(env):
    """在途的向量构建已经读过这一行、水位线还没走过它：改前只投 `last_rowid >= id` 的行，这条的
    旧引用向量就永远留着。改后只要消息在索引里就投（与正文触发器同口径，队列按 msg_key 去重）。"""
    _requeue_env(embedded_upto=0)
    _write_quote(_key(2), "明天上午十点开会")
    _write_quote(_key(2), "后天上午十点开会")
    assert _queue() == {_key(2): "aux"}


def test_quote_change_without_any_vector_table_is_queued_like_body_edits(env):
    with store.open() as con_:
        con_.execute("DROP TABLE IF EXISTS vector_watermark")
        con_.execute("DELETE FROM pending_reembed")
        con_.commit()
    _write_quote(_key(2), "明天上午十点开会")
    assert _queue() == {_key(2): "aux"}


# ---------------------------------------------------------------- 4. 合成占位不进辅助索引

IMG_QUOTE = ('<msg><appmsg><title>这张图</title><type>57</type><refermsg><type>3</type>'
             '<content>&lt;msg&gt;&lt;img /&gt;&lt;/msg&gt;</content></refermsg></appmsg></msg>')


def _quote_of(inner_type: int, inner: str) -> str:
    return ('<msg><appmsg><title>回</title><type>57</type><refermsg>'
            f'<type>{inner_type}</type><content>{html.escape(inner)}</content>'
            '</refermsg></appmsg></msg>')


def test_placeholder_helpers():
    assert appmsg.strip_placeholder("[image]") == ""
    assert appmsg.strip_placeholder("[图片]") == ""
    assert appmsg.strip_placeholder("[datatype:99]") == ""
    assert appmsg.strip_placeholder("[type10002]") == ""
    assert appmsg.strip_placeholder("[链接] 一篇文章") == "一篇文章"
    assert appmsg.strip_placeholder("[appmsg:62] 某卡片") == "某卡片"
    for real in ("明天开会", "[图片]呢", "[笑脸] 哈哈", "", "[链接]\n标题"):
        assert appmsg.strip_placeholder(real) == real, real
    assert appmsg.strip_placeholder("[voice]") == appmsg.strip_placeholder("[appmsg]") == ""


def test_aux_text_drops_synthesized_placeholders_and_keeps_real_titles():
    a = appmsg.parse(IMG_QUOTE).appmsg
    assert a.quote.content == "[image]", "信封与产物里照旧显示占位"
    assert appmsg.aux_text(a) is None
    link = appmsg.parse(_quote_of(49, '<msg><appmsg><title>一篇文章</title><type>5</type>'
                                     '</appmsg></msg>')).appmsg
    assert link.quote.content == "[链接] 一篇文章"
    assert appmsg.aux_text(link) == ("quote", "一篇文章")
    fw = appmsg.parse(fwd.BASIC).appmsg
    assert appmsg.aux_text(fw) == ("forwarded", "周五下午团建\n一篇攻略\n名单.xlsx")


def test_placeholder_words_no_longer_match_quotes(env):
    for q in ("image", "文件"):
        hits = search.search(q, account=ACCT)["hits"]
        assert not [h for h in hits if h.get("matched_in")], (q, hits)
    with store.open() as con_:
        aux = _aux(con_)
    assert _key(3) not in aux and aux[_key(6)] == ("quote", "季度报表")


def test_existing_placeholder_aux_rows_are_rederived_once(env):
    """升级前写下的占位行：导出开头的存量补建按新口径重推一遍（旧版本的「已补完」不算数），
    之后不再扫。"""
    with store.open() as con_:
        con_.execute(f"INSERT OR REPLACE INTO {store.AUX_TABLE}(msg_key, kind, text) VALUES (?,?,?)",
                     (_key(3), "quote", "[image]"))
        con_.execute(f"UPDATE {store.AUX_TABLE} SET text='[文件] 季度报表' WHERE msg_key=?",
                     (_key(6),))
        con_.execute("UPDATE aux_backfill SET last_key='', done=1")       # v13 代码写的「补完了」
        con_.commit()
        assert store.aux_backfill_cursor(con_) == ""
    export.run_export(ACCT)
    with store.open() as con_:
        aux = _aux(con_)
        assert _key(3) not in aux and aux[_key(6)] == ("quote", "季度报表")
        assert store.aux_backfill_cursor(con_) is None
        assert export.backfill_aux(con_) == 0, "重推完一次就不再扫"


# ---------------------------------------------------------------- 5. 1–2 字辅助命中也有片段

def test_short_query_hit_in_the_quote_gets_a_snippet(env):
    (hit,) = [h for h in search.search("三点", account=ACCT)["hits"] if h.get("matched_in")]
    assert hit["msg_key"] == _key(2) and "【三点】" in hit["snip"]
    mcp_hits = mcp_server.search_history(query="三点", account=ACCT)["hits"]
    (m,) = [h for h in mcp_hits if h.get("matched_in")]
    assert "三点" in m["snip"] and "matched_text" not in m


def test_like_snippet_folds_ascii_case_and_marks_the_ellipsis():
    s = search._like_snippet("前面有很长很长很长很长的一段话 Hello World 后面也有很长很长很长的一段", "wo")
    assert "【Wo】" in s and s.startswith("…") and s.endswith("…")
    assert search._like_snippet("短句ab", "AB") == "短句【ab】"


# ---------------------------------------------------------------- 6. 转发子项的发送人 / 时间

def _dataitem(sender: str, time: str) -> str:
    return (f'<dataitem datatype="1"><datadesc>正文</datadesc>'
            f'<sourcename>{html.escape(sender)}</sourcename>'
            f'<sourcetime>{html.escape(time)}</sourcetime></dataitem>')


def test_forward_child_sender_and_time_are_capped_filtered_and_counted():
    xml = fwd.forward_xml([_dataitem("名" * 50_000, "2026-11-30 10:00"),
                           _dataitem("王五", "2026-11-30?token=QZXTOKEN&aeskey=QZXKEY"),
                           _dataitem("赵六", "2026-11-30 11:00")])
    a = appmsg.parse(xml).appmsg
    big, cred, ok = a.children
    assert len(big.sender) == appmsg._FORWARD_META_MAX and big.sender.endswith("…")
    assert cred.sender == "王五" and cred.time is None
    assert (ok.sender, ok.time) == ("赵六", "2026-11-30 11:00")
    assert a.children_clipped == 1
    assert "QZX" not in repr(a.children)


# ---------------------------------------------------------------- 7. 补建不漏裸 sqlite 错误

class _Locked:
    in_transaction = False

    def execute(self, *a, **k):
        raise sqlite3.OperationalError("database is locked")

    def rollback(self):
        pass


def test_aux_and_short_backfill_translate_sqlite_errors():
    for call in (lambda: store.aux_backfill_cursor(_Locked()),
                 lambda: store.aux_backfill_page(_Locked(), "", 10),
                 lambda: export.backfill_aux(_Locked()),
                 lambda: export.backfill_short(_Locked())):
        with pytest.raises(errors.IndexUnavailable):
            call()


# ---------------------------------------------------------------- 8. 孤立代理字符

@pytest.mark.parametrize("q", ["\ud83d", "前\udcff后"])
def test_lone_surrogate_query_is_an_input_error(env, q):
    with pytest.raises(errors.SearchInputError) as ei:
        search.search(q, account=ACCT)
    assert ei.value.hint
    got = mcp_server.search_history(query=q, account=ACCT)
    assert "error" in got and got.get("hint")


def test_lone_surrogate_in_the_derived_text_search_is_an_input_error(env):
    """CLI `derived search` 直达 `search_derived`：同一道闸（与 `check_ts` 一样借 search 的）。"""
    from agent_wechat import derived
    with pytest.raises(errors.SearchInputError):
        derived.search_derived("\ud83d", account=ACCT)


def test_lone_surrogate_from_argv_is_a_one_line_cli_error(env, capsys):
    with pytest.raises(SystemExit) as ei:
        cli.main(["search", "\udcff", "--account", ACCT])     # 非 UTF-8 的 argv 字节就长这样
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err and "代理" in err


# ---------------------------------------------------------------- 9. image.missing 认后缀与相邻月

def test_image_missing_honours_suffixed_and_adjacent_month_artifacts(tmp_path, monkeypatch):
    root, account, cm = tm.make_media_tree(tmp_path, monkeypatch)
    chat = "chatA@chatroom"
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    out = root / "home" / "media"
    for mon, name in (("2026-09", "f00d_hd.jpg"), ("2026-08", "abcd.jpg")):
        (acct_root(out, account) / cm / "image" / mon).mkdir(parents=True, exist_ok=True)
        (acct_root(out, account) / cm / "image" / mon / name).write_bytes(b"x")
    con_ = p1b._image_index(account, chat, [(4, ts, "f00d"), (6, ts, "abcd"), (7, ts, "dead")])
    try:
        rep = media.export_media(account, [chat], kinds=["image"], months=["2026-09"],
                                 out_dir=out, con=con_)
    finally:
        con_.close()
    assert (rep.image.missing, rep.image.skipped) == (1, 2), rep.to_dict()


# ---------------------------------------------------------------- 10. 语音库只开一次

_VOICE_OPENS = {"active": False, "count": 0}


def _voice_open_audit(event, args):
    if _VOICE_OPENS["active"] and event == "sqlite3.connect":
        db = str(args[0]) if args else ""
        if "media_0.db" in db:
            _VOICE_OPENS["count"] += 1


sys.addaudithook(_voice_open_audit)


def test_chat_export_reads_the_voice_db_once_across_media_batches(tmp_path, monkeypatch):
    """501 条语音 → 500 + 1 两批媒体查询；语音库（media_0.db）只该打开一次。"""
    root, account, chat = tm.make_voice_tree(tmp_path, monkeypatch)
    cm = messages.chat_md5(chat)
    ts0 = 1_700_000_000
    db = private.db_storage(account) / "message" / "media_0.db"
    c = sqlite3.connect(db)
    c.execute("DELETE FROM VoiceInfo")
    c.executemany("INSERT INTO VoiceInfo VALUES (?, ?, ?, 0, ?, 'x')",
                  [(1, ts0 + i, i, b"\x02#!SILK_V3" + b"\x00" * 32)
                   for i in range(1, 502)])
    c.commit()
    c.close()
    with store.open() as con:
        store.upsert_batch(con, [messages.make_row(
            account=account, chat_md5=cm, chat_id=chat, shard="message_0.db",
            local_id=i, ts=ts0 + i, msg_type=messages.TYPE_VOICE,
            sender_id=None, sender_name=None, is_self=0, content="[voice]",
            media_hint=None) for i in range(1, 502)])
    _VOICE_OPENS.update(active=True, count=0)
    try:
        res = usecases.chat_export(chat, out_dir=str(tmp_path / "out"), account=account,
                                   limit=1000)
    finally:
        _VOICE_OPENS["active"] = False
    assert res.counts and _VOICE_OPENS["count"] == 1


# ---------------------------------------------------------------- 12. 评论表情一次导出只取一次件

@pytest.fixture()
def moments_env(tmp_path, monkeypatch):
    return build_env(tmp_path, monkeypatch, mom.XML)


def _three_posts_with_the_same_emoji() -> None:
    c = sqlite3.connect(private.db_storage(mom.ACCT) / "sns" / "sns.db")
    for tid in (2, 3):
        c.execute("INSERT INTO SnsTimeLine(tid, user_name, content) VALUES (?,'u',?)",
                  (tid, mom.XML.replace("<id>P1</id>", f"<id>P{tid}</id>")))
    c.commit()
    c.close()


def test_a_failing_emoji_is_requested_at_most_three_times_per_run(moments_env, monkeypatch):
    _three_posts_with_the_same_emoji()
    monkeypatch.setattr(sns_media.time, "sleep", lambda s: None)
    calls = mom._stub_emoji(monkeypatch, (None, "failed"))
    res = mom._run(account=mom.ACCT, with_media=True, fetch=lambda m: mom.JPEG)
    assert len(calls) == sns_media._EMOJI_ATTEMPTS == 3, calls       # 改前 9 次
    assert res.report.comment_media_failed == 3                         # 每次出现照计


def test_a_downloaded_emoji_is_reused_for_later_posts(moments_env, monkeypatch):
    _three_posts_with_the_same_emoji()
    calls = mom._stub_emoji(monkeypatch)
    res = mom._run(account=mom.ACCT, with_media=True, fetch=lambda m: mom.JPEG)
    assert calls == [(mom.EMOJI_URL, mom.GIF_MD5)]
    assert res.report.comment_media_downloaded == 6
    emo = list((acct_root(moments_env / "moments") / "media" / "comment_emoji").rglob("*.gif"))
    assert len(emo) == 3 and all(p.read_bytes() == mom.GIF for p in emo), "每条动态各落一份"
    assert hashlib.md5(f"3\0emoji\0{mom.GIF_MD5}".encode()).hexdigest() in {p.stem for p in emo}


def test_semantic_entry_points_reject_lone_surrogates():
    """semantic_search 与 search_messages(mode="semantic") 也按入参拒孤立代理字符（不交给嵌入器）。"""
    from agent_wechat import errors, retrieval, vector
    with pytest.raises(errors.SearchInputError):
        vector.semantic_search("\ud83d", account="acct")
    with pytest.raises(errors.SearchInputError):
        retrieval.search_messages("\ud83d", account="acct", mode="semantic")
