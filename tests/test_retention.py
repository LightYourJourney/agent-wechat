"""01-A：索引销毁不得悄悄丢人工数据——数据分类、销毁预览 / 直接执行的风险提示、错误提示措辞、
人工数据的导出与恢复（`manual export / verify / import`）。全部用 tmp 目录 + 合成数据。"""
from __future__ import annotations

import hashlib
import itertools
import json
import os
import pathlib
import re
import sqlite3
import stat

import pytest

from agent_wechat import (cli, derived, errors, exclusions, keys, messages, purge, retention,
                          search, store, tasks, vector)

ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_friend01"
CHAT2 = "wxid_friend02"
T0 = 1700000000
SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "agent_wechat"


def _md5(chat: str) -> str:
    return hashlib.md5(chat.encode()).hexdigest()


def _row(lid: int, chat: str = CHAT, msg_type: int = 3):
    return messages.make_row(
        account=ACCT, chat_md5=_md5(chat), chat_id=chat, shard="message_0.db", local_id=lid,
        ts=T0 + lid, msg_type=msg_type, sender_id="wxid_other", sender_name=None, is_self=0,
        content="[图片]", media_hint=None)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """同 tests/test_cli.py 的 `_isolate`：purge 会碰的路径全部指向 tmp_path，外部命令注入桩。"""
    from agent_wechat import private
    h = tmp_path / "home"
    h.mkdir(parents=True)
    monkeypatch.setattr(private, "HOME_DIR", h)
    monkeypatch.setattr(keys, "CACHE_FILE", h / "passphrase.json")
    monkeypatch.setattr(store, "DB_PATH", h / "index.db")
    monkeypatch.setattr(vector, "MODEL_CACHE_DIR", h / "models")
    monkeypatch.setattr(tasks, "TASKS_FILE", h / "tasks.json")
    monkeypatch.setattr(purge, "_run", lambda *a, **kw: type(
        "R", (), {"stdout": "", "stderr": "", "returncode": 0})())
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmpdir"))
    return h


def _seed(*, chat: str = CHAT) -> dict[str, str]:
    """一个含全部人工记录种类的索引：确认 / 候选 / 撤回 / 争议主张（一条带备注）、证据、
    人工编辑与人工删除的 OCR/ASR 文本、一条机器识别的、墓碑、一条微信里已删除的消息。"""
    k1, k2, k3, k4 = (_row(i, chat)["msg_key"] for i in (1, 2, 3, 4))
    with store.open() as con:
        store.upsert_batch(con, [_row(i, chat) for i in (1, 2, 3, 4, 5)])
        con.execute("UPDATE messages SET source_gone_at=? WHERE msg_key=?",
                    (T0 + 99, _row(5, chat)["msg_key"]))
        for i, key in enumerate((k1, k2, k3), 1):
            con.execute("INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind,"
                        " text, engine, status, created_at, quality) VALUES(?,?,?,?, 'ocr',"
                        " ?, 'fake', 'auto', ?, ?)",
                        (f"{key}|ocr", key, ACCT, chat, f"机器识别{i}", T0, 0.5 * i))
        con.commit()
    derived.edit_derived(f"{k1}|ocr", "人工纠正后的文字", now=T0 + 10)
    derived.delete_derived(f"{k2}|ocr", now=T0 + 11)
    c_conf = derived.add_claim(ACCT, "他周五到", evidence=[k1, k2], chat_id=chat, note="很确定",
                               now=T0 + 20)["claim_id"]
    derived.set_claim_status(c_conf, "confirmed", now=T0 + 21)
    c_cand = derived.add_claim(ACCT, "候选一条", evidence=[k3], chat_id=chat, now=T0 + 22)["claim_id"]
    c_ret = derived.add_claim(ACCT, "撤回的", evidence=[k4], chat_id=chat, now=T0 + 23)["claim_id"]
    derived.set_claim_status(c_ret, "retracted", now=T0 + 24)
    c_dis = derived.add_claim(ACCT, "有争议", evidence=[k4], chat_id=chat, now=T0 + 25)["claim_id"]
    derived.set_claim_status(c_dis, "disputed", conflicts_with=c_conf, now=T0 + 26)
    return {"conf": c_conf, "cand": c_cand, "ret": c_ret, "dis": c_dis, "k1": k1, "k2": k2, "k3": k3}


EXPECTED = {"claim_confirmed": 1, "claim_candidate": 1, "claim_disputed": 1, "claim_retracted": 1,
            "claim_noted": 1, "evidence": 5, "derived_edited": 1, "derived_deleted": 1,
            "derived_tombstone": 1, "messages_source_gone": 1, "derived_auto": 1}


# ------------------------------------------------------------------ 分类（单一事实源）

def _all_table_names() -> set[str]:
    """真实 schema（主库 SCHEMA + 向量 DDL）建出来的全部表，去掉 FTS / vec0 的影子表。"""
    names = set()
    with store.open() as con:
        names |= {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    ddl = store.VECTOR_SCHEMA
    names |= set(re.findall(r"CREATE (?:VIRTUAL )?TABLE IF NOT EXISTS (\w+)", ddl))
    virtual = {c for c in names if any(
        n.startswith(c + "_") for n in names if n != c)}        # 有 `<名>_data` 等影子表的虚拟表
    shadow = {n for n in names for v in virtual if n != v and n.startswith(v + "_")
              and n not in {"vector_meta", "vector_watermark", "vector_state", "vector_changes",
                            "vector_ann"}}
    return names - shadow


def test_every_index_table_is_classified(home):
    """新加的表必须在 `retention.CATALOG` 里登记分类（人工数据 / 可重建），否则这条红——
    这是「统一的数据分类」不会悄悄漂移的门禁。"""
    covered = {t for c in retention.CATALOG for t in c.tables}
    missing = _all_table_names() - covered
    assert not missing, f"这些表没有在 retention.CATALOG 里分类：{sorted(missing)}"


def test_catalog_keys_unique_and_counted_ones_have_sql():
    keys_ = [c.key for c in retention.CATALOG]
    assert len(keys_) == len(set(keys_))
    for c in retention.CATALOG:
        assert c.rebuild in (retention.NONE, retention.PARTIAL, retention.FULL)
        if c.rebuild != retention.FULL:
            assert c.count is not None, f"{c.key}：不可重建 / 部分可重建的类必须能数出数量"
    assert {c.key for c in retention.counted()} == set(EXPECTED)


def test_backup_columns_match_real_schema(home):
    """备份表的列必须与真实 schema 逐列一致：将来给这四张表加列而忘了更新备份，这条红，
    而不是备份悄悄丢列。"""
    with store.open() as con:
        for t in retention.BACKUP_TABLES:
            cols = [r[1] for r in con.execute(f"PRAGMA table_info({t.name})")]
            assert list(t.columns) == cols, t.name
            pk = [r[1] for r in con.execute(f"PRAGMA table_info({t.name})") if r[5]]
            assert set(t.pk) == set(pk), t.name


def test_three_behaviors_are_distinguished():
    names = [b[0] for b in retention.BEHAVIORS]
    assert names == ["索引修复", "索引重建", "数据销毁"]
    destroy = dict((n, e) for n, _c, e in retention.BEHAVIORS)["数据销毁"]
    assert "永久丢失" in destroy


# ------------------------------------------------------------------ 盘点

def test_inventory_counts_every_kind(home):
    _seed()
    inv = retention.inventory()
    assert inv.present and inv.error is None
    assert dict(inv.counts) == EXPECTED


def test_inventory_absent_index_is_present_false_not_unknown(home):
    inv = retention.inventory()
    assert inv.present is False and not inv.unknown
    assert all(v == 0 for v in inv.counts.values())


def test_inventory_unreadable_index_is_unknown_not_zero(home):
    """读不出来 ≠ 没有：整库读不出时每一项都是 None，且带原因。"""
    (home / "index.db").write_bytes("这不是一个数据库".encode() * 50)
    inv = retention.inventory()
    assert inv.present and inv.error
    assert all(v is None for v in inv.counts.values())
    text = "\n".join(retention.loss_lines(inv))
    assert "未知" in text and "不要当作 0" in text
    assert "  0 条" not in text


def test_inventory_single_table_failure_only_blanks_that_item(home, monkeypatch):
    _seed()
    real = retention._open_ro

    class Flaky(sqlite3.Connection):
        def execute(self, sql, *a):
            if "FROM fact_evidence" in sql:
                raise sqlite3.OperationalError("database disk image is malformed")
            return super().execute(sql, *a)

    monkeypatch.setattr(retention, "_open_ro", lambda p: sqlite3.connect(
        retention.private.sqlite_ro_uri(p), uri=True, factory=Flaky))
    inv = retention.inventory()
    assert inv.counts["evidence"] is None
    assert inv.counts["claim_confirmed"] == 1          # 别的项照常
    assert inv.unknown and inv.error is None
    assert "未知" in "\n".join(retention.loss_lines(inv))
    assert real is not None


def test_inventory_old_schema_without_tables_counts_zero(home):
    """旧库没有这些表 / 列 = 真的没有这类记录（0），不是未知。"""
    con = sqlite3.connect(home / "index.db")
    con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, msg_key TEXT)")
    con.commit()
    con.close()
    inv = retention.inventory()
    assert not inv.unknown and all(v == 0 for v in inv.counts.values())


def test_loss_lines_list_kinds_and_counts(home):
    _seed()
    text = "\n".join(retention.loss_lines(retention.inventory()))
    assert "数据销毁" in text and "不是索引修复或重建" in text
    for label in ("已确认的事实主张", "人工编辑过的 OCR/ASR 文本", "OCR/ASR 删除墓碑",
                  "微信里已删除"):
        assert label in text
    assert "manual export" in text and "不会偷偷留副本" in text


def test_destroyed_summary_only_nonzero_and_flags_unknown(home):
    _seed()
    s = retention.destroyed_summary(retention.inventory())
    assert s and "已确认的事实主张 1 条" in s and "事实证据 5 条" in s
    assert retention.destroyed_summary(retention.Inventory(present=False)) is None
    unk = retention.Inventory(present=True, counts={"evidence": None}, error="x")
    assert "删前未能读出数量" in (retention.destroyed_summary(unk) or "")


# ------------------------------------------------------------------ purge 计划与 CLI

def test_plan_carries_manual_only_when_index_is_destroyed(home):
    _seed()
    assert purge.plan(frozenset({"index"})).manual is not None
    assert purge.plan(frozenset(), all_=True).manual is not None
    assert purge.plan(frozenset({"parts"})).manual is None
    assert purge.plan(frozenset({"media"})).manual is None
    assert dict(purge.plan(frozenset({"index"})).manual.counts) == EXPECTED


def test_index_artifact_no_longer_calls_destroy_a_rebuild(home):
    a = next(a for a in purge.known_artifacts() if a.scope == "index" and a.path == store.DB_PATH)
    assert "人工记录不可重建" in a.rebuild


def test_dry_run_preview_lists_manual_records_and_three_behaviors(home, capsys):
    _seed()
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--index"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert store.DB_PATH.exists()
    assert "数据销毁" in out and "已确认的事实主张" in out and "事实证据" in out
    assert "事实证据：5 条" in out, out
    for name in ("索引修复", "索引重建", "数据销毁"):
        assert name in out
    assert "未删除任何文件" in out


def test_dry_run_all_also_lists_manual_records(home, capsys):
    _seed()
    with pytest.raises(SystemExit):
        cli.main(["purge", "--all"])
    assert "人工编辑过的 OCR/ASR 文本" in capsys.readouterr().out


def test_dry_run_unreadable_index_says_unknown(home, capsys):
    (home / "index.db").write_bytes(b"not a database " * 40)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--index"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "未知" in out and "读不出来 index.db" in out


def test_direct_yes_prints_the_same_risk_before_and_summary_after(home, capsys):
    """不看预览直接 --yes：删前（stderr）列出同样的人工记录与数量，删后（stdout）再汇总。"""
    _seed()
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--index"])
    preview = capsys.readouterr().out
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--index", "--yes"])
    assert ei.value.code == 0
    cap = capsys.readouterr()
    assert not store.DB_PATH.exists()
    assert "数据销毁" in cap.err and "不要" not in cap.err.replace("不要当作 0", "")
    for needle in ("事实证据", "5 条", "已确认的事实主张"):
        assert needle in cap.err and needle in preview
    assert "已永久删除的人工记录" in cap.out and "事实证据 5 条" in cap.out


def test_direct_yes_with_unreadable_index_still_proceeds_and_says_unknown(home, capsys):
    (home / "index.db").write_bytes(b"not a database " * 40)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--index", "--yes"])
    assert ei.value.code == 0                       # 只提示不拦：--yes 就是明确授权
    cap = capsys.readouterr()
    assert "未知" in cap.err
    assert "已永久删除的人工记录" in cap.out and "删前未能读出数量" in cap.out
    assert not (home / "index.db").exists()


def test_parts_and_media_scopes_do_not_print_manual_block(home, capsys):
    _seed()
    with pytest.raises(SystemExit):
        cli.main(["purge", "--parts"])
    assert "数据销毁" not in capsys.readouterr().out


@pytest.mark.parametrize("scope", ["--parts", "--extras"])
def test_row_scopes_preview_warns_about_source_gone_messages(home, capsys, scope):
    """`--parts` / `--extras` 清的是可重扫的派生行，但「微信里已删除、源库已不存在」的消息（CATALOG 的
    PARTIAL 类）重扫读不回来：预览要说有多少条（同一份计数，不另写）。"""
    _seed()
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", scope])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "源库已不存在" in out and "1 条" in out and "读不回来" in out
    assert "数据销毁" not in out                       # 不是整库销毁：不借用 --index 的那块文案


def test_row_scopes_direct_yes_warns_before_deleting(home, capsys):
    _seed()
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--parts", "--yes"])
    assert ei.value.code == 0
    cap = capsys.readouterr()
    assert "源库已不存在" in cap.err and "1 条" in cap.err      # 删前 stderr，与 --index 的风险提示同口径


def test_row_scopes_say_nothing_when_no_source_gone_messages(home, capsys):
    with store.open() as con:
        store.upsert_batch(con, [_row(1)])
        con.commit()
    with pytest.raises(SystemExit):
        cli.main(["purge", "--parts"])
    assert "源库已不存在" not in capsys.readouterr().out


def test_row_scopes_unreadable_count_is_unknown_not_zero(home, capsys, monkeypatch):
    _seed()
    unknown = retention.Inventory(present=True, counts={"messages_source_gone": None})
    monkeypatch.setattr(retention, "inventory", lambda *a, **k: unknown)
    with pytest.raises(SystemExit):
        cli.main(["purge", "--extras"])
    out = capsys.readouterr().out
    assert "未知" in out and "0 条" not in out


def test_other_scopes_do_not_carry_the_source_gone_note(home, capsys):
    _seed()
    assert purge.plan(frozenset({"media"})).gone is None
    assert purge.plan(frozenset({"index"})).gone is None      # 整库销毁的块里已经列了这一类
    assert purge.plan(frozenset({"parts"})).gone is not None
    with pytest.raises(SystemExit):
        cli.main(["purge", "--media"])
    assert "源库已不存在" not in capsys.readouterr().out


def test_existing_exclusions_still_reported_with_manual_block(home, capsys):
    _seed()
    with store.open() as con:
        exclusions.add(con, [("a|m|message_0.db|1", "a", "m")])
    with pytest.raises(SystemExit):
        cli.main(["purge", "--index", "--yes"])
    cap = capsys.readouterr()
    assert "排除清单保留：1 条" in cap.out
    assert (home / "exclusions.db").exists()


def test_destroy_does_not_leave_a_copy(home, tmp_path, capsys):
    """用户明确销毁时不得偷偷留副本：整个 tmp 树里只能剩排除清单，没有任何含人工记录的文件。"""
    _seed()
    marker = "人工纠正后的文字"
    with pytest.raises(SystemExit):
        cli.main(["purge", "--all", "--yes"])
    capsys.readouterr()
    hits = [p for p in tmp_path.rglob("*") if p.is_file() and marker.encode() in p.read_bytes()]
    assert not hits, f"销毁后仍有副本：{hits}"


# ------------------------------------------------------------------ 错误提示不再误导

def test_index_unavailable_hint_does_not_advise_plain_purge(home):
    exc = store.index_unavailable(sqlite3.DatabaseError("file is not a database"))
    h = exc.hint or ""
    assert "manual export" in h and "数据销毁" in h and "manual import" in h
    assert "agent-wechat purge --index" in h


def test_search_hints_do_not_advise_plain_purge():
    exc = store.index_unavailable(sqlite3.DatabaseError("disk image is malformed"))
    assert "manual export" in (exc.hint or "")
    notes: list[dict] = []
    search._structural_degrade(notes, "no such table: messages_fts")
    eff = notes[0]["effect"]
    assert "不要为此 purge --index" in eff and "数据销毁" in eff


# 这些措辞是「把 purge --index 当成修复手段」的旧说法，全仓不许再出现
_MISLEADING = ("清掉索引库", "purge --index 后重跑", "purge --index 删掉再重跑", "purge --index 整个删掉",
               "仍失败可删掉排除清单")


def test_no_source_file_tells_users_to_purge_index_as_a_repair():
    bad = []
    for p in SRC.rglob("*.py"):
        rel = p.relative_to(SRC).as_posix()
        txt = p.read_text(encoding="utf-8")
        bad += [f"{rel}: {m}" for m in _MISLEADING if m in txt]
    assert not bad, bad


# ------------------------------------------------------------------ 导出 / 校验 / 恢复

def _fresh_home(tmp_path, monkeypatch, name="home2"):
    """另一个全新的数据目录（模拟销毁后重建的新索引）。"""
    from agent_wechat import private
    h = tmp_path / name
    h.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", h)
    monkeypatch.setattr(store, "DB_PATH", h / "index.db")
    monkeypatch.setattr(tasks, "TASKS_FILE", h / "tasks.json")
    return h


def _export(tmp_path) -> pathlib.Path:
    out = tmp_path / "backup.json"
    retention.export_manual(out)
    return out


def test_export_is_0600_with_counts_and_checksum(home, tmp_path):
    _seed()
    rep = retention.export_manual(tmp_path / "b.json")
    assert stat.S_IMODE(os.stat(rep.path).st_mode) == 0o600
    assert rep.counts == {"fact_claim": 4, "fact_evidence": 5, "derived_text": 2,
                          "derived_tombstone": 1}
    doc = json.loads(rep.path.read_text(encoding="utf-8"))
    assert doc["counts"] == rep.counts and doc["sha256"] == rep.sha256
    assert "机器识别" not in rep.path.read_text(encoding="utf-8")    # auto 行不备份（重算即可）
    assert retention.load_backup(rep.path).sha256 == rep.sha256


def test_export_same_data_gives_same_checksum_and_never_overwrites(home, tmp_path):
    _seed()
    a = retention.export_manual(tmp_path / "a.json")
    b = retention.export_manual(tmp_path / "b.json")
    assert a.sha256 == b.sha256
    with pytest.raises(errors.ManualBackupError, match="拒绝覆盖"):
        retention.export_manual(tmp_path / "a.json")


def test_export_refuses_container_and_missing_dir(home, tmp_path, monkeypatch):
    _seed()
    with pytest.raises(errors.ManualBackupError, match="目录不存在"):
        retention.export_manual(tmp_path / "nope" / "b.json")
    from agent_wechat import private
    fake = tmp_path / "Containers" / "com.tencent.xinWeChat"
    fake.mkdir(parents=True)
    monkeypatch.setattr(private, "container_bundle", lambda: fake)
    with pytest.raises(errors.AgentWeChatError):
        retention.export_manual(fake / "b.json")


def test_export_without_index_and_with_unreadable_index(home, tmp_path):
    with pytest.raises(errors.ManualBackupError, match="索引不存在"):
        retention.export_manual(tmp_path / "b.json")
    (home / "index.db").write_bytes(b"not a database " * 40)
    with pytest.raises(errors.IndexUnavailable) as ei:
        retention.export_manual(tmp_path / "b.json")
    assert not (tmp_path / "b.json").exists()               # 读不出来不留半截文件
    assert "留底" in (ei.value.hint or "")


def test_roundtrip_into_fresh_index_is_complete(home, tmp_path, monkeypatch):
    ids = _seed()
    backup = _export(tmp_path)
    before = retention.inventory()
    _fresh_home(tmp_path, monkeypatch)
    rep = retention.import_manual(backup)
    assert rep.tables["fact_claim"]["inserted"] == 4
    assert rep.tables["fact_evidence"]["inserted"] == 5
    assert rep.tables["derived_text"]["inserted"] == 2
    assert rep.tables["derived_tombstone"]["inserted"] == 1
    after = retention.inventory()
    for k in ("claim_confirmed", "claim_candidate", "claim_disputed", "claim_retracted",
              "claim_noted", "evidence", "derived_edited", "derived_deleted", "derived_tombstone"):
        assert after.counts[k] == before.counts[k], k
    got = derived.get_claim(ids["conf"])
    assert got["status"] == "confirmed" and got["note"] == "很确定" and len(got["evidence"]) == 2
    with store.open() as con:
        row = con.execute("SELECT text, status FROM derived_text WHERE derivation_id=?",
                          (f"{ids['k1']}|ocr",)).fetchone()
        assert (row["text"], row["status"]) == ("人工纠正后的文字", "edited")
        # 全文索引跟随（触发器）：恢复的编辑文本能被搜到
        assert con.execute("SELECT count(*) FROM derived_fts WHERE derived_fts MATCH ?",
                           ("人工纠正",)).fetchone()[0] == 1


def test_import_is_idempotent(home, tmp_path, monkeypatch):
    _seed()
    backup = _export(tmp_path)
    _fresh_home(tmp_path, monkeypatch)
    retention.import_manual(backup)
    again = retention.import_manual(backup)
    for name, stats in again.tables.items():
        assert set(stats) <= {"identical"}, (name, dict(stats))
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM fact_claim").fetchone()[0] == 4


def test_import_into_the_original_index_changes_nothing(home, tmp_path):
    _seed()
    backup = _export(tmp_path)
    again = retention.import_manual(backup)
    assert all(set(s) <= {"identical"} for s in again.tables.values())


def test_import_keeps_newer_human_records_and_upgrades_auto(home, tmp_path, monkeypatch):
    ids = _seed()
    backup = _export(tmp_path)
    h2 = _fresh_home(tmp_path, monkeypatch)
    k1, k2 = ids["k1"], ids["k2"]
    with store.open() as con:
        store.upsert_batch(con, [_row(i) for i in (1, 2)])
        # k1：新索引里又自动识别了一遍（auto）→ 应被备份里的人工版本升级
        con.execute("INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
                    " engine, status, created_at) VALUES(?,?,?,?, 'ocr','机器重识别','e','auto',?)",
                    (f"{k1}|ocr", k1, ACCT, CHAT, T0))
        # k2：新索引里用户已经人工编辑成了别的 → 保留现有，不被备份覆盖
        con.execute("INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
                    " engine, status, created_at, edited_at) VALUES(?,?,?,?, 'ocr','新的人工文本','e',"
                    " 'edited', ?, ?)", (f"{k2}|ocr", k2, ACCT, CHAT, T0, T0 + 500))
        con.commit()
    rep = retention.import_manual(backup)
    assert rep.tables["derived_text"]["upgraded"] == 1
    assert rep.tables["derived_text"]["kept_existing"] == 1
    with store.open() as con:
        assert con.execute("SELECT text FROM derived_text WHERE derivation_id=?",
                           (f"{k1}|ocr",)).fetchone()[0] == "人工纠正后的文字"
        assert con.execute("SELECT text FROM derived_text WHERE derivation_id=?",
                           (f"{k2}|ocr",)).fetchone()[0] == "新的人工文本"
    assert h2.exists()


def test_import_respects_exclusions(home, tmp_path, monkeypatch):
    """备份不能成为销毁的后门：被 `purge --chat` 立了碑的会话，主张 / 证据 / 派生 / 墓碑都不恢复。"""
    _seed(chat=CHAT)
    backup = _export(tmp_path)
    _fresh_home(tmp_path, monkeypatch)
    with store.open() as con:
        exclusions.add(con, [(_row(i)["msg_key"], ACCT, _md5(CHAT)) for i in (1, 2, 3, 4, 5)])
    rep = retention.import_manual(backup)
    assert rep.tables["fact_claim"]["skipped_excluded"] == 4
    assert rep.tables["fact_evidence"]["skipped_excluded"] == 5
    assert rep.tables["derived_text"]["skipped_excluded"] == 2
    assert rep.tables["derived_tombstone"]["skipped_excluded"] == 1
    with store.open() as con:
        for t in ("fact_claim", "fact_evidence", "derived_text", "derived_tombstone"):
            assert con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] == 0, t


def test_import_retracts_claims_whose_evidence_was_purged(home, tmp_path, monkeypatch):
    """主张挂在别的会话（chat_id 不同），但证据所在的会话被销毁：按 purge 的口径落成 retracted。"""
    k_dead = _row(1, CHAT)["msg_key"]
    with store.open() as con:
        store.upsert_batch(con, [_row(1, CHAT), _row(1, CHAT2)])
    cid = derived.add_claim(ACCT, "跨会话的", evidence=[k_dead], chat_id=CHAT2,
                            now=T0)["claim_id"]
    derived.set_claim_status(cid, "confirmed", now=T0 + 1)
    backup = _export(tmp_path)
    _fresh_home(tmp_path, monkeypatch)
    with store.open() as con:
        exclusions.add(con, [(k_dead, ACCT, _md5(CHAT))])
    rep = retention.import_manual(backup)
    assert rep.tables["fact_claim"]["retracted_for_purge"] == 1
    got = derived.get_claim(cid)
    assert got["status"] == "retracted" and got["note"] == store.EVIDENCE_PURGED
    assert got["evidence"] == []
    assert retention.import_manual(backup).tables["fact_claim"]["identical"] == 1   # 仍幂等


def test_tampered_or_foreign_backups_are_rejected_without_writing(home, tmp_path, monkeypatch):
    _seed()
    backup = _export(tmp_path)
    _fresh_home(tmp_path, monkeypatch)
    counter = itertools.count()

    def mutate(fn):
        doc = json.loads(backup.read_text(encoding="utf-8"))
        fn(doc)
        p = tmp_path / f"bad{next(counter)}.json"
        p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        return p

    cases = {
        "改了正文": mutate(lambda d: d["tables"]["fact_claim"][0].update(claim="被篡改")),
        "少了一行": mutate(lambda d: d["tables"]["fact_evidence"].pop()),
        "版本不认": mutate(lambda d: d.update(version=99)),
        "format 不符": mutate(lambda d: d.update(format="其它")),
        "多了表": mutate(lambda d: d["tables"].update(messages=[])),
        "未知状态": mutate(lambda d: d["tables"]["fact_claim"][0].update(status="bogus")),
        "多一列": mutate(lambda d: d["tables"]["fact_claim"][0].update(extra=1)),
    }
    for name, p in cases.items():
        with pytest.raises(errors.ManualBackupError):
            retention.import_manual(p)
        with pytest.raises(errors.ManualBackupError):
            retention.load_backup(p)
    notjson = tmp_path / "x.json"
    notjson.write_text("{not json")
    with pytest.raises(errors.ManualBackupError, match="JSON"):
        retention.load_backup(notjson)
    assert not store.DB_PATH.exists(), "校验不过一行都不许写：连索引都不该建出来"


def test_import_rolls_back_whole_restore_on_integrity_error(home, tmp_path, monkeypatch):
    _seed()
    backup = _export(tmp_path)
    _fresh_home(tmp_path, monkeypatch)
    real = retention._restore

    def boom(con, t, rows, **kw):
        if t.name == "derived_tombstone":
            raise sqlite3.IntegrityError("NOT NULL constraint failed")
        return real(con, t, rows, **kw)

    monkeypatch.setattr(retention, "_restore", boom)
    with pytest.raises(errors.ManualBackupError, match="整体回滚"):
        retention.import_manual(backup)
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM fact_claim").fetchone()[0] == 0


def test_import_refused_while_a_purge_is_running(home, tmp_path):
    """与 purge 双向互斥：销毁进行中不许把记录写回来。"""
    _seed()
    backup = _export(tmp_path)
    with tasks.claim("purge"), pytest.raises(errors.AgentWeChatError):
        retention.import_manual(backup)


# ------------------------------------------------------------------ CLI

def test_cli_export_verify_import(home, tmp_path, monkeypatch, capsys):
    _seed()
    out = tmp_path / "cli-backup.json"
    with pytest.raises(SystemExit) as ei:
        cli.main(["manual", "export", str(out)])
    assert ei.value.code == 0
    text = capsys.readouterr().out
    assert "事实主张" in text and "sha256：" in text and out.exists()
    with pytest.raises(SystemExit) as ei:
        cli.main(["manual", "verify", str(out)])
    assert ei.value.code == 0
    vout = capsys.readouterr().out
    assert "备份有效" in vout and "导出时间" in vout and "schema v14" in vout
    _fresh_home(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as ei:
        cli.main(["manual", "import", str(out)])
    assert ei.value.code == 0
    assert "新写入 4" in capsys.readouterr().out
    with pytest.raises(SystemExit) as ei:
        cli.main(["manual", "import", str(out)])
    assert "已存在（相同） 4" in capsys.readouterr().out


def test_cli_export_inside_home_warns_purge_all_would_delete_it(home, capsys):
    _seed()
    with pytest.raises(SystemExit):
        cli.main(["manual", "export", str(home / "backup.json")])
    assert "purge --all" in capsys.readouterr().err


def test_cli_bad_backup_exits_1_with_one_line(home, tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    with pytest.raises(SystemExit) as ei:
        cli.main(["manual", "verify", str(bad)])
    assert ei.value.code == 1
    assert "format 不符" in capsys.readouterr().err


# ---------------------------------------------------------------- 坏备份只报项目错误

def _edited_backup(tmp_path, edit) -> pathlib.Path:
    """一份合法备份改过之后重算 sha256（文本里可能有编码不了的字符，sha 算不出就留旧的）。"""
    _seed()
    doc = json.loads(_export(tmp_path).read_text(encoding="utf-8"))
    edit(doc)
    try:
        doc["sha256"] = retention._digest(doc["tables"])
    except UnicodeEncodeError:
        pass
    out = tmp_path / "edited.json"
    out.write_text(json.dumps(doc), encoding="utf-8")        # ensure_ascii：代理字符写成 \ud800
    return out


def _verify(path: pathlib.Path) -> int:
    with pytest.raises(SystemExit) as ei:
        cli.main(["manual", "verify", str(path)])
    return ei.value.code


def _set(table: str, column: str, value):
    return lambda d: d["tables"][table][0].__setitem__(column, value)


@pytest.mark.parametrize("edit", [
    _set("fact_claim", "claim", "截断的\ud800"),
    _set("fact_claim", "created_at", 1 << 63),
    _set("fact_evidence", "created_at", -(1 << 63) - 1),
    _set("derived_text", "quality", float("inf")),
    _set("derived_text", "quality", float("nan")),
    _set("derived_text", "quality", 10 ** 400),
], ids=["lone_surrogate", "int_too_big", "int_too_small", "infinite", "nan", "huge_quality"])
def test_a_bad_value_is_refused_by_verify_not_at_import(home, tmp_path, capsys, edit):
    bad = _edited_backup(tmp_path, edit)
    with pytest.raises(errors.ManualBackupError):
        retention.load_backup(bad)
    assert _verify(bad) == 1
    assert "Traceback" not in capsys.readouterr().err


def test_deeply_nested_json_is_a_backup_error(home, tmp_path, capsys):
    bad = tmp_path / "deep.json"
    bad.write_text("[" * 200_000, encoding="utf-8")
    with pytest.raises(errors.ManualBackupError):
        retention.load_backup(bad)
    assert _verify(bad) == 1
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize("created", [10 ** 30, -(10 ** 12), 1 << 62],
                         ids=["huge", "far_past", "far_future"])
def test_an_undatable_created_at_reads_as_unknown(home, tmp_path, capsys, created):
    path = _edited_backup(tmp_path, lambda d: d.__setitem__("created_at", created))
    assert retention.load_backup(path).created_at is None
    assert _verify(path) == 0
    assert "导出时间 未知" in capsys.readouterr().out


def test_the_largest_int64_and_an_ordinary_created_at_still_load(home, tmp_path):
    path = _edited_backup(tmp_path, _set("fact_claim", "updated_at", (1 << 63) - 1))
    back = retention.load_backup(path)
    assert back.created_at is not None and back.tables["fact_claim"]


# ---------------------------------------------------------------- 旧格式（4 段键）的备份

def _as_legacy(key: str) -> str:
    return "|".join(key.split("|")[:4])


def _legacy_backup(tmp_path) -> tuple[pathlib.Path, str, str]:
    """一条主张（证据 k1）、一条人工纠正的文本（k1）、一个删除墓碑（k2），键都写成 4 段。"""
    k1, k2 = _row(1)["msg_key"], _row(2)["msg_key"]
    with store.open() as con:
        store.upsert_batch(con, [_row(1), _row(2)])
        con.execute("INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
                    " engine, status, created_at, edited_at) VALUES (?,?,?,?,'ocr','人工纠正过的字',"
                    " 'e','edited',?,?)", (f"{k1}|ocr", k1, ACCT, CHAT, T0 + 10, T0 + 11))
        con.execute("INSERT INTO derived_tombstone(msg_key, kind, deleted_at) VALUES (?,?,?)",
                    (k2, "asr", T0 + 10))
    claim = derived.add_claim(ACCT, "旧备份里的主张", evidence=[k1], chat_id=CHAT, now=T0 + 10)
    doc = json.loads(_export(tmp_path).read_text(encoding="utf-8"))
    for name in ("fact_evidence", "derived_text", "derived_tombstone"):
        for row in doc["tables"][name]:
            row["msg_key"] = _as_legacy(row["msg_key"])
            if name == "derived_text":
                row["derivation_id"] = f"{row['msg_key']}|{row['kind']}"
    doc["sha256"] = retention._digest(doc["tables"])
    out = tmp_path / "legacy.json"
    out.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return out, claim["claim_id"], k1


def test_a_legacy_backup_is_usable_after_import(home, tmp_path, monkeypatch):
    backup, claim_id, k1 = _legacy_backup(tmp_path)
    _fresh_home(tmp_path, monkeypatch)
    with store.open() as con:
        store.upsert_batch(con, [_row(1), _row(2)])
    rep = retention.import_manual(backup)
    assert not any(stats["legacy_key_unresolved"] for stats in rep.tables.values())
    assert [h["msg_key"] for h in derived.search_derived("纠正过的", account=ACCT)["hits"]] == [k1]
    assert derived.set_claim_status(claim_id, "confirmed")["status"] == "confirmed"
    with store.open() as con:
        assert con.execute("SELECT derivation_id FROM derived_text").fetchone()[0] == f"{k1}|ocr"
        assert con.execute("SELECT msg_key FROM derived_tombstone").fetchone()[0] == _row(2)["msg_key"]
    again = retention.import_manual(backup)                              # 仍然幂等
    assert not any(stats["inserted"] for stats in again.tables.values())


@pytest.mark.parametrize("rows", [[], ["twice"]], ids=["no_message", "two_messages"])
def test_legacy_keys_that_cannot_be_translated_are_kept_and_counted(home, tmp_path, monkeypatch,
                                                                    capsys, rows):
    """索引里没有对应消息、或对应两条（会话表重建过）：原样写入，汇总里看得到。"""
    backup, _claim, k1 = _legacy_backup(tmp_path)
    _fresh_home(tmp_path, monkeypatch)
    with store.open() as con:
        for k in (_row(1), _row(2)) if rows else ():
            other = dict(k, ts=k["ts"] + 500,
                         msg_key=f"{_as_legacy(k['msg_key'])}|{k['ts'] + 500}")
            store.upsert_batch(con, [k, other])
    rep = retention.import_manual(backup)
    assert [rep.tables[t]["legacy_key_unresolved"]
            for t in ("fact_evidence", "derived_text", "derived_tombstone")] == [1, 1, 1]
    with store.open() as con:
        assert con.execute("SELECT msg_key FROM fact_evidence").fetchone()[0] == _as_legacy(k1)
    with pytest.raises(SystemExit):
        cli.main(["manual", "import", str(backup)])
    assert "旧格式的键在索引里找不到对应消息，暂时用不上 1" in capsys.readouterr().out


@pytest.mark.parametrize("purged", [True, False], ids=["purged", "never_purged"])
def test_a_legacy_record_never_moves_onto_a_newer_message(home, tmp_path, monkeypatch, purged):
    """会话表重建过（删会话后再聊，编号从头数起）：旧键恰好对上同编号的一条，那却是另一条消息。
    会话销毁过时旧记录按已销毁处理；没销毁过时原样留着、计数。"""
    backup, _claim, k1 = _legacy_backup(tmp_path)
    _fresh_home(tmp_path, monkeypatch)
    newer = [dict(r, ts=r["ts"] + 500, msg_key=f"{_as_legacy(r['msg_key'])}|{r['ts'] + 500}")
             for r in (_row(1), _row(2))]
    with store.open() as con:
        if purged:
            exclusions.add(con, [(k1, ACCT, _md5(CHAT))])
            con.execute("UPDATE exclusions.excluded SET excluded_at=?", (T0 + 100,))
        store.upsert_batch(con, newer)
        assert con.execute("SELECT count(*) FROM messages").fetchone()[0] == 2     # 新消息照常进来
    rep = retention.import_manual(backup)
    names = ("fact_evidence", "derived_text", "derived_tombstone")
    counted = "skipped_excluded" if purged else "legacy_key_unresolved"
    assert [rep.tables[t][counted] for t in names] == [1, 1, 1]
    with store.open() as con:
        kept = [k for t in names for (k,) in con.execute(f"SELECT msg_key FROM {t}")]
    assert kept == ([] if purged else [_as_legacy(k1), _as_legacy(k1), _as_legacy(_row(2)["msg_key"])])
