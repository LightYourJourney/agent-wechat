"""第十轮：导出时就写 msg_parts、引用原文可检索（关键词 + 语义）、schema v13 的辅助 FTS。

- A：type 49 的行在写 messages 的同一事务里写 msg_parts，与 `appmsg rebuild` 的存盘形态一字不差；
  回填解出的 `ref_msg_key` 不被之后的导出抹掉；「缺 msg_parts」的降级按这批行判。
- B：引用原文进 `msg_aux_text` / `msg_aux_fts`（过滤后的那份，内层 XML 与凭据一字不进），
  三个检索入口都查它、命中标 `matched_in`；墓碑 / DENY / 时间窗 / 会话 / 源已删除与正文同口径；
  purge 连带删且 FTS 段数据不留 trigram；v13 迁移 + 存量分批补建；引用原文进向量文档、变了投递重嵌。

合成加密库（`build_shard` / `enc_db`）+ 合成索引库；不碰真实数据目录（conftest 的隔离闸）。
"""
from __future__ import annotations

import argparse
import html
import sqlite3
import zlib

import pytest

from agent_wechat import (appmsg, cli, errors, exclusions, export, mcp_server, messages,
                          migrations, purge, retrieval, search, store, usecases, vector)
from agent_wechat.scope import ReadScope

from test_reader_export_pipeline import ACCT, FRIEND, T0, build_shard, md5
from test_sync_audit import SHARD, _base, _key

# 内层 XML 里的凭据样本（合成值）：引用了一张图 / 一个文件时，`<refermsg><content>` 是一整段
# 内层 XML，带着媒体密钥与 CDN 地址——它们一个字节都不许进辅助文本与 FTS。
SECRET_KEY = "QZXAESKEYVALUE"
SECRET_FILEKEY = "FKQZXSECRETVAL"
IMG_INNER = (f'<msg><img aeskey="{SECRET_KEY}" '
             f'cdnthumburl="http://cdn.invalid/t?filekey={SECRET_FILEKEY}" /></msg>')
FILE_INNER = ('<msg><appmsg><title>季度报表</title><type>6</type><appattach>'
              f'<aeskey>{SECRET_KEY}</aeskey><fileuploadtoken>{SECRET_FILEKEY}</fileuploadtoken>'
              '</appattach></appmsg></msg>')


def quote_xml(title: str, quoted: str, *, ref_type: int = 1, svrid: int | None = None) -> str:
    return ('<msg><appmsg><title>' + html.escape(title) + '</title><type>57</type><refermsg>'
            f'<type>{ref_type}</type>' + (f'<svrid>{svrid}</svrid>' if svrid else '')
            + '<displayname>李四</displayname><content>' + html.escape(quoted)
            + '</content></refermsg></appmsg></msg>')


LINK = ('<msg><appmsg><title>一篇文章</title><type>5</type>'
        '<url>https://example.invalid/a</url><des>摘要</des></appmsg></msg>')


def _rows() -> list[tuple]:
    """1 文本 / 2 引用文本 / 3 引用图片 / 4 链接 / 5 标题与引用都含查询词 / 6 引用文件。"""
    return [
        (1, 1, 1, T0 + 1, "前情提要", 0, None, 9001),
        (2, 49, 1, T0 + 2, quote_xml("好的", "明天下午三点开会", svrid=9001), 0),
        (3, 49, 1, T0 + 3, quote_xml("这张图", IMG_INNER, ref_type=3), 0),
        (4, 49, 1, T0 + 4, LINK, 0),
        (5, 49, 1, T0 + 5, quote_xml("下午三点见", "下午三点开会吗"), 0),
        (6, 49, 1, T0 + 6, quote_xml("收到", FILE_INNER, ref_type=49), 0),
    ]


def _parts(con) -> dict[str, tuple]:
    return {r[0]: tuple(r[1:]) for r in con.execute(
        "SELECT msg_key, appmsg_type, ref_svrid, ref_msg_key, raw_xml FROM msg_parts")}


def _aux(con) -> dict[str, tuple[str, str]]:
    return {k: (kind, text) for k, kind, text in con.execute(
        f"SELECT msg_key, kind, text FROM {store.AUX_TABLE}")}


def _fts_blob(con, table: str = "msg_aux_fts") -> bytes:
    return b"".join(r[0] for r in con.execute(f"SELECT block FROM {table}_data")
                    if isinstance(r[0], bytes))


def _trigrams_left(blob: bytes, word: str) -> list[str]:
    """`word` 的 trigram 里还在段数据里的那些（trigram 分词器折叠大小写：段里存小写）。"""
    w = word.lower()
    return [t for t in (w[i:i + 3] for i in range(len(w) - 2)) if t.encode() in blob]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    wx, home = _base(tmp_path, monkeypatch, _rows())
    assert export.run_export(ACCT).rows == 6
    return wx, home


# ================================================================ A. 导出写 msg_parts

def test_export_writes_msg_parts_for_every_parsable_appmsg(env):
    with store.open() as con:
        parts = _parts(con)
    assert set(parts) == {_key(i) for i in (2, 3, 4, 5, 6)}, "文本消息不进、appmsg 一条不漏"
    assert parts[_key(2)][:2] == (57, 9001) and parts[_key(4)][0] == 5


def test_export_and_backfill_store_byte_identical_parts(env):
    """导出写的行与 `appmsg rebuild` 写的行：类型、svrid、raw_xml、辅助文本一字不差。"""
    with store.open() as con:
        exported, exported_aux = _parts(con), _aux(con)
        con.execute("DELETE FROM msg_parts")
        con.commit()
        assert _aux(con) == {}, "删 msg_parts 时辅助文本由触发器连带删"
    res = usecases.appmsg_rebuild_parts(account=ACCT)
    assert res["parts"] == 5
    with store.open() as con:
        rebuilt, rebuilt_aux = _parts(con), _aux(con)
    assert {k: v[:2] + v[3:] for k, v in exported.items()} == \
        {k: v[:2] + v[3:] for k, v in rebuilt.items()}
    assert exported_aux == rebuilt_aux
    assert rebuilt[_key(2)][2] == _key(1), "回填解出了回指"
    assert exported[_key(2)][2] is None, "导出不解回指（要账号级 server_id 表）"


def test_export_does_not_wipe_a_resolved_back_reference(env):
    usecases.appmsg_rebuild_parts(account=ACCT)
    export.run_export(ACCT, full=True)                      # 重扫整段：每条 appmsg 都再写一遍
    with store.open() as con:
        assert _parts(con)[_key(2)][2] == _key(1)


def test_appmsg_arriving_after_the_backfill_gets_its_parts_on_the_next_export(env):
    wx, _ = env
    usecases.appmsg_rebuild_parts(account=ACCT)
    late = (7, 49, 1, T0 + 7, quote_xml("后来的", "周五团建去哪"), 0)
    build_shard(wx, ACCT, SHARD, {FRIEND: _rows() + [late]}, [FRIEND])
    assert export.run_export(ACCT).rows == 1
    res = usecases.message_parts(FRIEND, keys=[_key(7)], account=ACCT)
    assert [p.msg_key for p in res.parts] == [_key(7)]
    assert res.parts[0].appmsg.quote.content == "周五团建去哪"
    assert res.not_backfilled == ()


def test_excluded_appmsg_is_not_written_and_counts_as_skipped(tmp_path, monkeypatch):
    _base(tmp_path, monkeypatch, _rows())
    with store.open() as con:
        con.execute("INSERT INTO exclusions.excluded(msg_key, account, chat_md5, excluded_at) "
                    "VALUES (?,?,?,0)", (_key(2), ACCT, md5(FRIEND)))
        con.commit()
    res = export.run_export(ACCT)
    with store.open() as con:
        assert _key(2) not in _parts(con) and _key(2) not in _aux(con)
    assert res.skipped == 2, "消息行与它的 msg_parts 各计一行（跨表口径）"


def test_message_parts_flags_history_exported_before_parts_were_written(env):
    """升级前入库的历史（msg_parts 里没有）照样被点名，提示跑回填。"""
    with store.open() as con:
        con.execute("DELETE FROM msg_parts WHERE msg_key = ?", (_key(4),))
        con.commit()
    res = usecases.message_parts(FRIEND, keys=[_key(2), _key(4), _key(1)], account=ACCT)
    assert res.backfilled and res.not_backfilled == (_key(4),)
    env_ = mcp_server.get_message_parts(contact=FRIEND, keys=_key(4), account=ACCT)
    assert "appmsg rebuild" in env_["hint"] and "回填之后才到" not in str(env_)


def test_chat_export_degrades_per_row_not_per_account(env, tmp_path):
    """账号级的「回填过没有」不再说明问题：导出写了新 appmsg，表就非空了。按这批行数缺的。"""
    out = tmp_path / "out"
    res = usecases.chat_export(FRIEND, out_dir=str(out), account=ACCT)
    assert not any(d.capability == "msg_parts" for d in res.degraded)
    with store.open() as con:
        con.execute("DELETE FROM msg_parts WHERE msg_key = ?", (_key(4),))
        con.commit()
    res = usecases.chat_export(FRIEND, out_dir=str(out), account=ACCT)
    (d,) = [d for d in res.degraded if d.capability == "msg_parts"]
    assert d.effect.startswith("1 条 appmsg") and "appmsg rebuild" in d.effect


# ================================================================ B. 辅助文本的口径

def test_aux_text_is_the_filtered_quote_text(env):
    with store.open() as con:
        aux = _aux(con)
    assert aux[_key(2)] == ("quote", "明天下午三点开会")
    assert _key(3) not in aux, "非文本引用的类型占位不入索引（第十轮审查）"
    assert aux[_key(6)] == ("quote", "季度报表"), "占位头去掉、真实标题照留"
    assert _key(4) not in aux, "链接没有引用原文"
    res = usecases.message_parts(FRIEND, keys=[_key(2)], account=ACCT)
    assert aux[_key(2)][1] == res.parts[0].appmsg.quote.content, "与 get_message_parts 同一份"


def test_credentials_in_inner_xml_never_reach_the_aux_index(env):
    with store.open() as con:
        texts = " ".join(t for _, t in _aux(con).values())
        blob = _fts_blob(con)
        for secret in (SECRET_KEY, SECRET_FILEKEY, "cdn.invalid", "aeskey", "<msg"):
            assert secret.lower() not in texts.lower()
        assert _trigrams_left(blob, SECRET_KEY) == []
        assert _trigrams_left(blob, SECRET_FILEKEY) == []
    for q in (SECRET_KEY, SECRET_FILEKEY, "aeskey", "cdnthumburl"):
        assert search.search(q, account=ACCT)["hits"] == [], q


# ================================================================ B. 关键词检索

def test_quote_hit_is_marked_matched_in_quote(env):
    res = search.search("下午三点", account=ACCT)
    by_key = {h["msg_key"]: h for h in res["hits"]}
    assert set(by_key) == {_key(2), _key(5)}
    assert by_key[_key(2)]["matched_in"] == "quote"
    assert "【下午三点】" in by_key[_key(2)]["snip"]
    assert "matched_in" not in by_key[_key(5)], "与正文同时命中按正文算"
    assert [h["ts"] for h in res["hits"]] == sorted((h["ts"] for h in res["hits"]), reverse=True)


def test_short_query_uses_like_on_the_aux_text_too(env):
    hits = search.search("三点", account=ACCT)["hits"]
    assert {h["msg_key"]: h.get("matched_in") for h in hits} == {_key(2): "quote", _key(5): None}


def test_quote_hits_respect_tombstone_deny_window_chat_and_limit(env):
    assert search.search("三点开会", account=ACCT, scope=ReadScope((FRIEND,)))["hits"] == []
    assert search.search("三点开会", account=ACCT, after_ts=T0 + 100)["hits"] == []
    assert search.search("三点开会", account=ACCT, before_ts=T0 + 2)["hits"] == []
    assert search.search("三点开会", account=ACCT, chat_id="other@chatroom")["hits"] == []
    assert len(search.search("三点开会", account=ACCT, limit=1)["hits"]) == 1
    with store.open() as con:
        con.execute("INSERT INTO exclusions.excluded(msg_key, account, chat_md5, excluded_at) "
                    "VALUES (?,?,?,0)", (_key(2), ACCT, md5(FRIEND)))
        con.commit()
    assert [h["msg_key"] for h in search.search("三点开会", account=ACCT)["hits"]] == [_key(5)]


def test_quote_hit_carries_source_deleted(env):
    with store.open() as con:
        con.execute("UPDATE messages SET source_gone_at = 1 WHERE msg_key = ?", (_key(2),))
        con.commit()
    (hit,) = [h for h in search.search("明天下午", account=ACCT)["hits"]]
    assert hit["matched_in"] == "quote" and hit[messages.SOURCE_DELETED] is True


def test_unified_retrieval_and_mcp_and_cli_mark_quote_hits(env, capsys):
    res = retrieval.search_messages("明天下午", account=ACCT, mode="keyword")
    (hit,) = res["hits"]
    assert hit["matched_in"] == "quote" and hit["snippet"].startswith("[引用原文] ")
    assert "明天下午三点开会" in hit["snippet"]
    both = retrieval.search_messages("下午三点", account=ACCT, mode="keyword")["hits"]
    assert {h["msg_key"]: h.get("matched_in") for h in both} == {_key(2): "quote", _key(5): None}

    env_ = mcp_server.search_history(query="明天下午", account=ACCT)
    (h,) = env_["hits"]
    assert h["matched_in"] == "quote" and "matched_text" not in h
    plain = mcp_server.search_history(query="前情提要", account=ACCT)["hits"]
    assert plain and "matched_in" not in plain[0], "正文命中不出这个字段"

    cli.cmd_search(argparse.Namespace(query="明天下午", contact=None, n=20, account=ACCT))
    assert "命中引用原文：明天下午三点开会" in capsys.readouterr().out


# ================================================================ B. purge 连带删、不留 trigram

@pytest.mark.skipif(not store.FTS_SECURE_DELETE_SUPPORTED, reason="SQLite < 3.42 没有 FTS5 secure-delete")
def test_purge_chat_removes_aux_rows_and_their_trigrams(env):
    secret = "明天下午三点开会"
    with store.open() as con:
        assert store.chat_row_counts(con, ACCT, FRIEND)["aux"] == 3, "计划里要看得见这张表"
        assert _trigrams_left(_fts_blob(con), secret), "前提：删之前段数据里有"
    plan = purge.plan_chat([{"account": ACCT, "chat_id": FRIEND}])
    (rep,) = purge.execute_chat(plan)
    assert rep.deleted["aux"] == 3
    with store.open() as con:
        counts = store.chat_row_counts(con, ACCT, FRIEND)
        assert counts["aux"] == 0 and counts["aux_fts_orphans"] == 0
        assert _trigrams_left(_fts_blob(con), secret) == []
    assert purge.verify_chat(plan).leftover == ()
    assert search.search("明天下午", account=ACCT)["hits"] == []


@pytest.mark.skipif(not store.FTS_SECURE_DELETE_SUPPORTED, reason="SQLite < 3.42 没有 FTS5 secure-delete")
def test_purge_parts_removes_aux_rows_and_their_trigrams(env):
    plan = purge.plan(frozenset({"parts"}))
    rows = {i.artifact.table: i.rows for i in plan.items}
    assert rows == {store.AUX_TABLE: 3, store.PARTS_TABLE: 5}
    purge.execute(plan)
    assert purge.verify(plan).rows_left == ()
    with store.open() as con:
        assert _aux(con) == {} and con.execute("SELECT count(*) FROM msg_aux_fts").fetchone()[0] == 0
        assert _trigrams_left(_fts_blob(con), "明天下午三点开会") == []


def test_delete_chat_also_clears_aux_orphans_without_parts(env):
    """触发器之外留下的孤儿（没有 msg_parts 行的辅助文本）也按前缀删掉。"""
    with store.open() as con:
        con.execute("DROP TRIGGER msg_parts_aux_ad")
        con.execute("DELETE FROM msg_parts")
        con.commit()
        assert len(_aux(con)) == 3
        con.execute("BEGIN IMMEDIATE")
        store.delete_chat(con, account=ACCT, chat_id=FRIEND)
        con.commit()
        assert _aux(con) == {}


# ================================================================ B. 迁移 v13 与存量补建

def _downgrade_to_v12(con) -> None:
    for t in ("msg_aux_fts_ai", "msg_aux_fts_au", "msg_aux_fts_ad", "msg_parts_aux_ad"):
        con.execute(f"DROP TRIGGER IF EXISTS {t}")
    for t in ("msg_aux_fts", store.AUX_TABLE, "aux_backfill"):
        con.execute(f"DROP TABLE IF EXISTS {t}")
    con.execute(f"UPDATE {migrations.VERSION_TABLE} SET version = 12 WHERE scope = ?",
                (migrations.SCOPE_MAIN,))
    con.commit()


def _seed_v12_parts(n: int) -> list[str]:
    """v12 形态：msg_parts 有行、没有辅助文本（直接写，不经 aux）。"""
    keys = [messages.row_key(ACCT, md5(FRIEND), SHARD, i, T0 + i) for i in range(1, n + 1)]
    rows = [(k, 57, None, None, zlib.compress(appmsg.normalize(
        quote_xml("回", f"第{i}句被引用的话")).encode(), 6)) for i, k in enumerate(keys, 1)]
    with store.open() as con:
        store.upsert_msg_parts(con, rows)
        con.commit()
    return keys


def test_migration_v13_creates_the_tables_and_queues_a_backfill(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    keys = _seed_v12_parts(3)
    with store.open() as con:
        _downgrade_to_v12(con)
    with store.open() as con:            # 重连 → 迁移 v13
        assert migrations.stored_version(con, migrations.SCOPE_MAIN) == store.SCHEMA_VERSION == 14
        assert store.aux_backfill_cursor(con) == ""
        assert _aux(con) == {}, "迁移本身不逐行解析（不长时间持写锁）"
        if store.FTS_SECURE_DELETE_SUPPORTED:
            assert con.execute("SELECT v FROM msg_aux_fts_config WHERE k='secure-delete'"
                               ).fetchone()[0] == 1
        assert export.backfill_aux(con, batch=2) == 3
        assert store.aux_backfill_cursor(con) is None
        assert _aux(con) == {k: ("quote", f"第{i}句被引用的话") for i, k in enumerate(keys, 1)}
        assert export.backfill_aux(con) == 0, "补完一次就不再扫"


def test_backfill_commits_page_by_page_and_resumes(tmp_path, monkeypatch):
    """每页一个短写事务：中途失败，已提交的页留下、进度停在那里，重跑从断点续。"""
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    keys = _seed_v12_parts(5)
    real = appmsg.parse_stored
    calls = {"n": 0}

    def flaky(blob):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("模拟中途被杀")
        return real(blob)

    with store.open() as con:
        con.execute("UPDATE aux_backfill SET last_key = '', done = 0")
        con.commit()
        monkeypatch.setattr(appmsg, "parse_stored", flaky)
        with pytest.raises(RuntimeError):
            export.backfill_aux(con, batch=2)
        assert set(_aux(con)) == set(keys[:2]) and store.aux_backfill_cursor(con) == keys[1]
        monkeypatch.setattr(appmsg, "parse_stored", real)
        assert export.backfill_aux(con, batch=2) == 3
        assert set(_aux(con)) == set(keys)


def test_backfill_does_not_resurrect_a_purged_part(tmp_path, monkeypatch):
    """读完一页之后那几行被删了：写入时在写锁下复查，不留孤儿辅助文本。"""
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    (key,) = _seed_v12_parts(1)
    with store.open() as con:
        raw = dict(store.aux_backfill_page(con, "", 10))
        con.execute("DELETE FROM msg_parts")
        con.commit()
        store.aux_backfill_apply(con, {key: ("quote", "被删的原话")}, None, read=raw)
        assert _aux(con) == {}
        con.execute("INSERT INTO exclusions.excluded(msg_key, account, chat_md5, excluded_at) "
                    "VALUES (?,?,?,0)", (key, ACCT, md5(FRIEND)))
        con.commit()
    _seed_v12_parts(1)
    with store.open() as con:
        store.aux_backfill_apply(con, {key: ("quote", "被删的原话")}, None, read=raw)
        assert _aux(con) == {}, "已立碑的也不写"


def test_export_runs_the_backfill_before_exporting(tmp_path, monkeypatch):
    _base(tmp_path, monkeypatch, _rows())
    keys = _seed_v12_parts(2)
    with store.open() as con:
        con.execute("UPDATE aux_backfill SET last_key = '', done = 0")
        con.commit()
    export.run_export(ACCT)
    with store.open() as con:
        assert store.aux_backfill_cursor(con) is None
        assert set(keys) <= set(_aux(con))


# ================================================================ B. 语义：文档文本与重嵌投递

_VECTOR_WM = ("CREATE TABLE IF NOT EXISTS vector_watermark (model_id TEXT NOT NULL,"
              " account TEXT NOT NULL, last_rowid INTEGER NOT NULL DEFAULT 0,"
              " updated_at INTEGER NOT NULL, PRIMARY KEY (model_id, account))")


def test_doc_text_prefixes_the_quote_and_caps_its_length(env):
    with store.open() as con:
        row = con.execute(vector._DIRTY_ROW_SQL, (_key(2),)).fetchone()
        page = con.execute(vector._SELECT_PAGE, (ACCT, 0, 100)).fetchall()
    assert row["quote_text"] == "明天下午三点开会"
    assert "回复「明天下午三点开会」：[appmsg: 好的]" in vector.doc_text(row, None)
    assert {r["msg_key"]: r["quote_text"] for r in page}[_key(2)] == "明天下午三点开会"
    long = dict(row) | {"quote_text": "长" * 200}
    text = vector.doc_text(long, None)
    assert "长" * vector.QUOTE_DOC_MAX + "…」" in text and "长" * (vector.QUOTE_DOC_MAX + 1) not in text
    plain = dict(row) | {"quote_text": None}
    assert "回复" not in vector.doc_text(plain, None)


def _requeue_env(embedded_upto: int) -> None:
    with store.open() as con:
        con.execute(_VECTOR_WM)
        con.execute("INSERT INTO vector_watermark VALUES ('m', ?, ?, 0)", (ACCT, embedded_upto))
        con.execute("DELETE FROM pending_reembed")
        con.commit()


def _write_quote(key: str, quoted: str) -> None:
    _, part = appmsg.to_part(key, quote_xml("好的", quoted))
    with store.open() as con:
        store.upsert_msg_parts(con, [part.row()], aux={key: part.aux})


def _queue() -> dict[str, str]:
    with store.open() as con:
        return dict(con.execute("SELECT msg_key, reason FROM pending_reembed").fetchall())


def test_changed_quote_of_an_embedded_message_is_queued_for_reembedding(env):
    _requeue_env(embedded_upto=10_000)
    _write_quote(_key(2), "明天下午三点开会")              # 原样写回：不投递
    assert _queue() == {}
    _write_quote(_key(2), "明天上午十点开会")
    assert _queue() == {_key(2): "aux"}
    assert "aux" in vector._NO_CASCADE_REASONS, "引用原文变了不级联后继（后继的上文只取正文）"


def test_backfill_queues_embedded_quote_messages(env):
    _requeue_env(embedded_upto=10_000)
    with store.open() as con:
        con.execute(f"DELETE FROM {store.AUX_TABLE}")
        con.execute("DELETE FROM pending_reembed")
        con.execute("UPDATE aux_backfill SET last_key = '', done = 0")
        con.commit()
        export.backfill_aux(con)
    assert set(_queue()) == {_key(i) for i in (2, 5, 6)}, "3 是图片引用：占位不入索引，无可投"


def test_reason_quote_does_not_downgrade_a_stronger_queued_reason(env):
    _requeue_env(embedded_upto=10_000)
    with store.open() as con:
        store.enqueue_reembed(con, _key(2), reason="content")
        con.commit()
    _write_quote(_key(2), "明天上午十点开会")
    assert _queue() == {_key(2): "content"}


def test_existing_rows_without_aux_table_are_harmless_for_semantic_rows(env):
    """quote_text 列不在的行（直接造的 dict）按没有引用算，不抛。"""
    row = {"ts": T0, "is_self": 0, "sender_name": "张三", "sender_id": None, "content": "好"}
    assert vector.doc_text(row, None).endswith("| 好")


def test_aux_fts_sqlite_error_other_than_structural_is_translated(env, monkeypatch):
    """辅助那一路的库侧失败照样翻成项目异常（不裸穿）。"""
    class Boom:
        def execute(self, *a, **k):
            raise sqlite3.DatabaseError("database disk image is malformed")
    with pytest.raises(errors.IndexUnavailable):
        with store.reading():          # 检索的两个入口都在这个块里调它，翻译在块的出口
            search._aux_rows(Boom(), "下午三点", "1", [], 5, [])
    notes: list = []

    class Missing:
        def execute(self, *a, **k):
            raise sqlite3.OperationalError("no such table: msg_aux_text")
    assert search._aux_rows(Missing(), "下午三点", "1", [], 5, notes) == []
    assert notes and notes[0]["capability"] == "search_aux"


def test_tombstone_helper_matches_the_exclusion_module(env):
    """夹具自检：上面直接写排除清单的那条 SQL 与 `exclusions` 的判据认同一个键。"""
    with store.open() as con:
        con.execute("INSERT INTO exclusions.excluded(msg_key, account, chat_md5, excluded_at) "
                    "VALUES (?,?,?,0)", (_key(3), ACCT, md5(FRIEND)))
        con.commit()
        assert exclusions.excluded_keys(con, [_key(3)], batch=10) == {_key(3)}


# ================================================================ C. 超出 int64 的载荷数字

def test_a_svrid_beyond_int64_does_not_wedge_the_export(tmp_path, monkeypatch):
    """绑进 SQLite 时抛裸 OverflowError 的话，这一批永远提交不了、水位线不前进。"""
    huge = int("9" * 30)
    _base(tmp_path, monkeypatch, [(1, 49, 1, T0 + 1, quote_xml("好的", "原话", svrid=huge), 0)])
    assert export.run_export(ACCT).rows == 1
    with store.open() as con:
        assert _parts(con)[_key(1)][1] is None
        assert con.execute("SELECT max_local_id FROM watermark WHERE account = ?",
                           (ACCT,)).fetchone()[0] == 1


def test_mcp_marks_a_withheld_link_url_only_when_it_was_withheld(env):
    def link_of(key: str) -> dict:
        (part,) = mcp_server.get_message_parts(contact=FRIEND, keys=key, account=ACCT)["parts"]
        return part["link"]

    normal = link_of(_key(4))
    assert normal["url"] == "https://example.invalid/a" and "url_withheld" not in normal
    _, part = appmsg.to_part(_key(4), LINK.replace("/a</url>", "/a?token=abc</url>"))
    with store.open() as con:
        store.upsert_msg_parts(con, [part.row()])
        con.commit()
    withheld = link_of(_key(4))
    assert withheld["url"] is None and withheld["url_withheld"] is True
