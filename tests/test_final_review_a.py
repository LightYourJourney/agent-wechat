"""独立终审 A（数据完整性与多账号隔离）报出的 7 个问题的回归测试。全部合成数据、全在 tmp。

1. `purge --chat` 的会话目录父级（账号目录这一层）是指向微信容器的符号链接：不得删进容器；
2./3. `manual import` 判「已销毁」要按**时间**统一：键有墓碑，或该会话有墓碑且键的 create_time
   不晚于该会话最晚销毁时刻；主张按 created_at 同样判。两个性质都要有测试——被销毁的数据不会被
   备份带回来，销毁之后新建的人工数据能恢复。
4. ANN 残留重跑收敛；5. `--all-accounts` 并入已不在微信目录的账号的导出目录；
6. 备份列类型 / counts / 孤儿证据；7. 核查与计划对旧总目录页口径一致。
"""
from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace

import pytest

from agent_wechat import (artifacts, derived, destroy, errors, exclusions, messages, private, purge,
                          retention, store, usecases, vector)

from test_account_scoped_artifacts import A, B, FRIEND, FRIEND_MD5, _purge_seed, _seed, two  # noqa: F401
from test_retention import (ACCT, CHAT, CHAT2, T0, _export, _fresh_home, _md5, _row,  # noqa: F401
                            home)


# ---------------------------------------------------------------- 1. 账号目录这一层的符号链接

def _fake_container(tmp_path, monkeypatch) -> pathlib.Path:
    """tmp 下的假微信容器 + 其中一个「微信自己的附件目录」（里面有一个不许被删的文件）。"""
    data = tmp_path / "Containers" / "com.tencent.xinWeChat" / "Data"
    attach = data / "Documents" / "xwechat_files" / A / "msg" / "attach"
    (attach / FRIEND_MD5).mkdir(parents=True)
    (attach / FRIEND_MD5 / "wechat_owned.dat").write_text("x")
    monkeypatch.setattr(private, "CONTAINER_DATA", data)
    return attach


def test_purge_chat_refuses_when_account_root_links_into_the_container(two, tmp_path, monkeypatch):
    from agent_wechat import media
    attach = _fake_container(tmp_path, monkeypatch)
    _seed(two, A, ["a1"])
    root = media.export_root()
    root.mkdir(parents=True, exist_ok=True)
    (root / artifacts.account_namespace(A)).symlink_to(attach)      # media/acct-xxxx -> 微信容器
    assert private.container_verdict(root) is False                  # 根本身看不出问题（原闸门的盲区）
    with pytest.raises(errors.PurgeRefused):
        purge.plan_chat([{"account": A, "chat_id": FRIEND}])
    assert (attach / FRIEND_MD5 / "wechat_owned.dat").exists()


def test_execute_chat_refuses_a_plan_whose_account_root_was_swapped_for_a_container_link(
        two, tmp_path, monkeypatch):
    """计划做完之后、执行之前，账号目录被换成指向容器的链接：执行侧同样拒绝，且不删任何东西。"""
    from agent_wechat import media
    attach = _fake_container(tmp_path, monkeypatch)
    _seed(two, A, ["a1"])
    plan = purge.plan_chat([{"account": A, "chat_id": FRIEND}])
    root = media.export_root()
    root.mkdir(parents=True, exist_ok=True)
    (root / artifacts.account_namespace(A)).symlink_to(attach)
    with pytest.raises(errors.PurgeRefused):
        purge.execute_chat(plan)
    assert (attach / FRIEND_MD5 / "wechat_owned.dat").exists()
    with store.open() as con:     # 拒绝发生在任何删除 / 墓碑之前
        assert con.execute("SELECT count(*) FROM messages WHERE account=?", (A,)).fetchone()[0] == 1
        assert exclusions.count(con) == 0


def test_purge_chat_refuses_any_symlinked_account_root(two, tmp_path):
    """账号目录是指向别处（非容器）的链接：删进去的东西无法证明在范围内，同样拒绝。"""
    from agent_wechat import media
    _seed(two, A, ["a1"])
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / FRIEND_MD5).mkdir(parents=True)
    root = media.export_root()
    root.mkdir(parents=True, exist_ok=True)
    (root / artifacts.account_namespace(A)).symlink_to(elsewhere)
    with pytest.raises(errors.PurgeRefused):
        purge.plan_chat([{"account": A, "chat_id": FRIEND}])
    assert (elsewhere / FRIEND_MD5).exists()


# ---------------------------------------------------------------- 2./3. 按时间判「已销毁」

def _set_purge_time(at: int) -> None:
    """把排除清单里全部墓碑的销毁时刻定在 `at`（真实 purge 用的是当下的 time.time()）。"""
    with store.open() as con:
        con.execute("UPDATE exclusions.excluded SET excluded_at=?", (at,))
        con.commit()


def _tombstone_chat(chat: str, at: int) -> None:
    with store.open() as con:
        exclusions.add_from_messages(con, ACCT, chat)
        con.commit()
    _set_purge_time(at)


def _rewrite(path: pathlib.Path, edit) -> pathlib.Path:
    doc = json.loads(path.read_text(encoding="utf-8"))
    edit(doc)
    doc["counts"] = {k: len(v) for k, v in doc["tables"].items()}
    doc["sha256"] = retention._digest(doc["tables"])
    out = path.with_name("edited.json")
    out.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return out


def test_import_does_not_resurrect_manual_data_of_a_purged_chat_even_if_key_has_no_tombstone(
        home, tmp_path, monkeypatch):
    """终审 A#2：备份里的消息 k1 之后在微信里删了（重导回不来，没有墓碑）；会话被 purge --chat 销毁；
    导入不得把 k1 的人工 OCR 文本与证据带回来。"""
    k1 = _row(1)["msg_key"]
    j1 = _row(1, CHAT2)["msg_key"]
    with store.open() as con:
        store.upsert_batch(con, [_row(1), _row(2), _row(1, CHAT2)])
        con.execute("INSERT INTO derived_text(derivation_id,msg_key,account,chat_id,kind,text,engine,"
                    "status,created_at) VALUES(?,?,?,?,'ocr','机器','e','auto',?)",
                    (f"{k1}|ocr", k1, ACCT, CHAT, T0))
        con.commit()
    derived.edit_derived(f"{k1}|ocr", "X会话的人工纠正SECRET", now=T0 + 10)
    derived.add_claim(ACCT, "跨会话", evidence=[k1, j1], chat_id=CHAT2, now=T0 + 20)
    backup = _export(tmp_path)
    _fresh_home(tmp_path, monkeypatch)
    with store.open() as con:                       # 重导：k1 已在微信删除、回不来
        store.upsert_batch(con, [_row(2), _row(1, CHAT2)])
    _tombstone_chat(CHAT, T0 + 1000)                # purge --chat X：k1 没有墓碑，k2 有
    rep = retention.import_manual(backup)
    assert rep.tables["derived_text"]["skipped_excluded"] == 1
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM derived_text WHERE chat_id=?", (CHAT,)).fetchone()[0] == 0
        assert con.execute("SELECT count(*) FROM derived_fts WHERE derived_fts MATCH 'SECRET'"
                           ).fetchone()[0] == 0
        assert [r[0] for r in con.execute("SELECT msg_key FROM fact_evidence")] == [j1]


def test_import_keeps_claims_and_derived_created_after_the_purge(home, tmp_path, monkeypatch):
    """终审 A#3：会话销毁之后新到的消息照常入索引，其上建的主张 / 人工 OCR 是合法的人工数据，
    manual import 必须恢复；销毁之前的同会话数据照旧不恢复。"""
    old = [_row(i) for i in (1, 2)]
    new = _row(1000)                                  # create_time = T0+1000，晚于销毁时刻
    with store.open() as con:
        store.upsert_batch(con, [*old, new])
        for r in (old[0], new):
            con.execute("INSERT INTO derived_text(derivation_id,msg_key,account,chat_id,kind,text,"
                        "engine,status,created_at) VALUES(?,?,?,?,'ocr','机器','e','auto',?)",
                        (f"{r['msg_key']}|ocr", r["msg_key"], ACCT, CHAT, T0))
        con.commit()
    derived.edit_derived(f"{old[0]['msg_key']}|ocr", "旧的人工文本", now=T0 + 10)
    derived.edit_derived(f"{new['msg_key']}|ocr", "销毁后的人工文本", now=T0 + 2001)
    c_old = derived.add_claim(ACCT, "销毁前的主张", evidence=[old[0]["msg_key"]], chat_id=CHAT,
                              now=T0 + 50)["claim_id"]
    c_new = derived.add_claim(ACCT, "销毁后的主张", evidence=[new["msg_key"]], chat_id=CHAT,
                              now=T0 + 2000)["claim_id"]
    derived.set_claim_status(c_new, "confirmed", now=T0 + 2002)
    backup = _export(tmp_path)
    _fresh_home(tmp_path, monkeypatch)
    with store.open() as con:                        # 重导：旧消息有墓碑（之前 purge 写的），新消息正常入库
        store.upsert_batch(con, [*old, new])
    # 墓碑来自销毁当时：只覆盖旧消息；销毁时刻 = T0+100
    with store.open() as con:
        exclusions.add(con, [(r["msg_key"], ACCT, _md5(CHAT)) for r in old])
        con.commit()
    _set_purge_time(T0 + 100)
    rep = retention.import_manual(backup)
    assert rep.tables["fact_claim"]["skipped_excluded"] == 1 and rep.tables["fact_claim"]["inserted"] == 1
    assert rep.tables["fact_evidence"]["skipped_excluded"] == 1
    assert rep.tables["fact_evidence"]["inserted"] == 1
    assert rep.tables["derived_text"]["skipped_excluded"] == 1
    assert rep.tables["derived_text"]["inserted"] == 1
    got = derived.get_claim(c_new)
    assert got["status"] == "confirmed" and len(got["evidence"]) == 1
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM fact_claim WHERE claim_id=?",
                           (c_old,)).fetchone()[0] == 0


def test_destroyed_judgement_boundaries(home, tmp_path, monkeypatch):
    """判据细节：create_time 恰等于销毁时刻算已销毁；4 段旧键在有墓碑的会话里算已销毁、
    没墓碑的会话不算；没墓碑的会话（含别的会话）一概不受影响。"""
    k_eq, k_after = _row(100)["msg_key"], _row(101)["msg_key"]    # ts = T0+100 / T0+101
    legacy4 = "|".join(k_after.split("|")[:4])
    other = _row(1, CHAT2)["msg_key"]
    with store.open() as con:
        store.upsert_batch(con, [_row(100), _row(101), _row(1, CHAT2)])
        for k, chat in ((k_eq, CHAT), (k_after, CHAT), (other, CHAT2)):
            con.execute("INSERT INTO derived_text(derivation_id,msg_key,account,chat_id,kind,text,"
                        "engine,status,created_at,edited_at) VALUES(?,?,?,?,'ocr','人工','e','edited',?,?)",
                        (f"{k}|ocr", k, ACCT, chat, T0, T0 + 1))
        con.execute("INSERT INTO derived_tombstone(msg_key,kind,deleted_at) VALUES(?,?,?)",
                    (legacy4, "asr", T0))
        con.execute("INSERT INTO derived_tombstone(msg_key,kind,deleted_at) VALUES(?,?,?)",
                    ("|".join(other.split("|")[:4]), "asr", T0))
        con.commit()
    backup = _export(tmp_path)
    _fresh_home(tmp_path, monkeypatch)
    with store.open() as con:
        exclusions.add(con, [(_row(5)["msg_key"], ACCT, _md5(CHAT))])   # CHAT 有墓碑，CHAT2 没有
        con.commit()
    _set_purge_time(T0 + 100)
    rep = retention.import_manual(backup)
    with store.open() as con:
        restored = {r[0] for r in con.execute("SELECT msg_key FROM derived_text")}
        tomb = {r[0] for r in con.execute("SELECT msg_key FROM derived_tombstone")}
    assert restored == {k_after, other}               # k_eq（= 销毁时刻）按已销毁处理
    assert tomb == {"|".join(other.split("|")[:4])}   # CHAT 的 4 段旧键按已销毁处理
    assert rep.tables["derived_tombstone"]["skipped_excluded"] == 1


# ---------------------------------------------------------------- 4. ANN 残留重跑收敛

def _write_ann(account: str) -> list[pathlib.Path]:
    vector.ann_dir().mkdir(parents=True, exist_ok=True)
    files = [*vector.ann_files(account)]
    for p in files:
        p.write_bytes(b"int8 vectors of chat X")
    return files


def test_rerun_converges_after_a_failed_ann_drop(two, monkeypatch):
    _seed(two, A, ["a1", "a2"])
    files = _write_ann(A)
    real = vector.drop_ann

    def boom(account):
        raise OSError("EACCES simulated")
    monkeypatch.setattr(vector, "drop_ann", boom)
    plan = purge.plan_chat([{"account": A, "chat_id": FRIEND}])
    purge.execute_chat(plan)
    assert purge.verify_chat(plan).leftover                      # 第一次：ANN 没删掉，核查看得见
    monkeypatch.setattr(vector, "drop_ann", real)                # 故障消失，用户重跑同一条命令
    plan2 = purge.plan_chat([{"account": A, "chat_id": FRIEND}])
    assert not any(plan2.entries[0].counts.values())             # 行已删，计数全 0
    purge.execute_chat(plan2)
    assert not any(p.exists() for p in files)
    assert purge.verify_chat(plan2).leftover == ()


def test_zero_count_target_with_stale_ann_is_cleaned_not_reported_as_residue(two):
    """另一面：该会话在索引里没有行，账号下却有陈旧 ANN 文件——与核查同判据，一并清掉并核查干净。"""
    _seed(two, A, ["a1"])
    files = _write_ann(A)
    plan = purge.plan_chat([{"account": A, "chat_id": "wxid_nobody"}])
    assert not any(plan.entries[0].counts.values())
    purge.execute_chat(plan)
    assert not any(p.exists() for p in files)
    assert purge.verify_chat(plan).leftover == ()


# ---------------------------------------------------------------- 5. --all-accounts 的导出目录并集

C_GONE = "wxid" + "_gone0003_ef56"      # 已不在微信目录、索引里也没有行的账号


def test_all_accounts_purge_also_removes_exports_of_accounts_no_longer_known(two):
    out = _purge_seed(two, None)
    gone = artifacts.chat_dir(out, C_GONE, FRIEND_MD5)
    (gone / "chat").mkdir(parents=True)
    (gone / "chat" / "index.html").write_text("已登出账号的明文")
    page = out / artifacts.account_namespace(C_GONE) / "index.html"
    page.write_text(f"<a href='{FRIEND_MD5}/chat/'>x</a>")
    # 不加 --all-accounts：别的账号一个字节不动
    single = purge.plan_chat(usecases.purge_chat_targets(FRIEND, account=A))
    assert gone not in purge._export_roots(single)
    targets = usecases.purge_chat_targets(FRIEND, account=A, all_accounts=True)
    plan = purge.plan_chat(targets, cross_account=True)
    assert gone in purge._export_roots(plan)
    purge.execute_chat(plan)
    res = purge.verify_chat(plan)
    assert not gone.exists() and not page.exists()
    assert not res.export_dirs and not res.leftover


def test_all_accounts_unknown_account_dir_still_there_is_reported_not_clean(two, monkeypatch):
    """删不掉（这里用桩模拟）时，核查必须列出它，而不是报干净。"""
    out = _purge_seed(two, None)
    gone = artifacts.chat_dir(out, C_GONE, FRIEND_MD5)
    (gone / "chat").mkdir(parents=True)
    (gone / "chat" / "index.html").write_text("x")
    targets = usecases.purge_chat_targets(FRIEND, account=A, all_accounts=True)
    plan = purge.plan_chat(targets, cross_account=True)
    real = purge._remove_export_dir
    monkeypatch.setattr(purge, "_remove_export_dir", lambda d: False if d == gone else real(d))
    purge.execute_chat(plan)
    assert gone in purge.verify_chat(plan).export_dirs


def test_purge_chat_targets_sees_dangling_link_and_does_not_leak_permission_error(
        two, monkeypatch):
    """目录判存活用 `name_there`：悬空链接也算「还在」（账号 B 在微信目录里、索引里没有该会话，
    只剩一条悬空链接）；EACCES 不裸穿。"""
    from agent_wechat import media
    _seed(two, A, ["a1"])
    root = media.export_root()
    d = artifacts.chat_dir(root, B, FRIEND_MD5)
    d.parent.mkdir(parents=True)
    d.symlink_to(root / "nowhere")                      # 悬空链接：exists() 说「没有」
    assert not d.exists()
    t = usecases.purge_chat_targets(FRIEND, account=A, all_accounts=True)
    assert B in {x["account"] for x in t}
    real = destroy.name_there

    def eacces(p):
        if p == d:
            raise PermissionError(13, "Permission denied", str(p))
        return real(p)
    monkeypatch.setattr(destroy, "name_there", eacces)
    with pytest.raises(errors.PurgeRefused):
        usecases.purge_chat_targets(FRIEND, account=A, all_accounts=True)


# ---------------------------------------------------------------- 6. 备份列类型 / counts / 孤儿证据

def _one_claim_backup(tmp_path) -> pathlib.Path:
    k1 = _row(1)["msg_key"]
    with store.open() as con:
        store.upsert_batch(con, [_row(1)])
    derived.add_claim(ACCT, "c", evidence=[k1], now=T0)
    return _export(tmp_path)


@pytest.mark.parametrize("edit", [
    lambda d: d["tables"]["fact_claim"][0].__setitem__("chat_id", 123),
    lambda d: d["tables"]["fact_evidence"][0].__setitem__("msg_key", 5),
    lambda d: d["tables"]["fact_claim"][0].__setitem__("created_at", "yesterday"),
    lambda d: d["tables"]["fact_claim"][0].__setitem__("claim", 7),
    lambda d: d["tables"]["fact_evidence"][0].__setitem__("created_at", 1.5),
], ids=["chat_id_int", "msg_key_int", "created_at_str", "claim_int", "evidence_ts_float"])
def test_load_backup_rejects_wrongly_typed_columns(home, tmp_path, edit):
    bad = _rewrite(_one_claim_backup(tmp_path), edit)
    with pytest.raises(errors.ManualBackupError):
        retention.load_backup(bad)
    with pytest.raises(errors.ManualBackupError):       # import 也是项目错误，不是裸 AttributeError
        retention.import_manual(bad)


@pytest.mark.parametrize("edit", [
    lambda d: d["counts"].__setitem__("x", "abc"),
    lambda d: d["counts"].__setitem__("fact_claim", "1"),
    lambda d: d["counts"].__setitem__("fact_claim", True),
], ids=["extra_key", "string_count", "bool_count"])
def test_load_backup_rejects_malformed_counts(home, tmp_path, edit):
    path = _one_claim_backup(tmp_path)
    doc = json.loads(path.read_text(encoding="utf-8"))
    edit(doc)
    bad = path.with_name("bad-counts.json")
    bad.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(errors.ManualBackupError):
        retention.load_backup(bad)


def test_import_does_not_write_orphan_evidence(home, tmp_path, monkeypatch):
    """证据的 claim_id 既不在备份里、也不在索引里：不写（孤儿证据会被计数却没有主张可挂）。"""
    path = _one_claim_backup(tmp_path)
    bad = _rewrite(path, lambda d: d["tables"]["fact_evidence"][0].__setitem__("claim_id", "nope"))
    _fresh_home(tmp_path, monkeypatch)
    rep = retention.import_manual(bad)
    assert rep.tables["fact_evidence"]["skipped_orphan"] == 1
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM fact_evidence").fetchone()[0] == 0


def test_import_accepts_evidence_whose_claim_is_already_in_the_index(home, tmp_path, monkeypatch):
    """证据的主张不在备份里、但已在索引中：合法（主张先导入过 / 本来就在），照写。"""
    path = _one_claim_backup(tmp_path)
    cid = json.loads(path.read_text(encoding="utf-8"))["tables"]["fact_claim"][0]["claim_id"]
    only_evidence = _rewrite(path, lambda d: d["tables"].__setitem__("fact_claim", []))
    _fresh_home(tmp_path, monkeypatch)
    with store.open() as con:
        con.execute("INSERT INTO fact_claim(claim_id,account,chat_id,claim,status,created_at,updated_at)"
                    " VALUES(?,?,?,?,?,?,?)", (cid, ACCT, None, "c", "candidate", T0, T0))
        con.commit()
    rep = retention.import_manual(only_evidence)
    assert rep.tables["fact_evidence"]["inserted"] == 1


def test_backup_column_types_match_the_real_schema_affinity(home):
    """`BackupTable.ints / nums` 与真实表的声明类型逐列对账：加列 / 改类型而忘了更新，这里红。"""
    with store.open() as con:
        for t in retention.BACKUP_TABLES:
            decl = {r[1]: r[2].upper() for r in con.execute(f"PRAGMA table_info({t.name})")}
            for col in t.columns:
                kind = "int" if col in t.ints else "num" if col in t.nums else "str"
                want = {"INTEGER": "int", "REAL": "num", "TEXT": "str"}[decl[col]]
                assert kind == want, (t.name, col, decl[col])


# ---------------------------------------------------------------- 7. 核查与计划对旧总目录页一致

def test_verify_reports_legacy_index_page_as_untouched_like_the_plan(two):
    out = _purge_seed(two, None)
    page = out / "index.html"
    page.write_text(f"<a href='{FRIEND_MD5}/chat/'>x</a>")
    plan = purge.plan_chat(usecases.purge_chat_targets(FRIEND, account=A))
    assert plan.legacy_index_page == page                # 计划表会印「不会删除」
    purge.execute_chat(plan)
    res = purge.verify_chat(plan)
    assert page in res.legacy_untouched and page.exists()
    assert not res.leftover


def test_all_accounts_deletes_legacy_index_page_and_verify_has_no_untouched(two):
    out = _purge_seed(two, None)
    page = out / "index.html"
    page.write_text(f"<a href='{FRIEND_MD5}/chat/'>x</a>")
    plan = purge.plan_chat(usecases.purge_chat_targets(FRIEND, account=A, all_accounts=True),
                           cross_account=True)
    purge.execute_chat(plan)
    res = purge.verify_chat(plan)
    assert not page.exists() and res.legacy_untouched == () and not res.leftover


# ---------------------------------------------------------------- 第二次销毁刷新墓碑时间

def _destroy(monkeypatch, chat: str, at: int) -> None:
    """`purge --chat` 的索引那一半：同一事务里立碑、删行，时刻定在 `at`。"""
    monkeypatch.setattr(exclusions, "time", SimpleNamespace(time=lambda: at))
    with store.open() as con:
        exclusions.add_from_messages(con, ACCT, chat)
        store.delete_chat(con, account=ACCT, chat_id=chat)


def test_a_second_purge_also_covers_claims_recorded_after_the_first(home, tmp_path, monkeypatch):
    """第二次销毁时该会话没有新消息可立碑，销毁时刻也得是这一次的——否则两次之间记的主张
    被当成「销毁之后新建的」，从备份里复活。"""
    j1 = _row(1, CHAT2)["msg_key"]
    with store.open() as con:
        store.upsert_batch(con, [_row(1), _row(1, CHAT2)])
    _destroy(monkeypatch, CHAT, T0 + 100)
    between = derived.add_claim(ACCT, "两次销毁之间记的", evidence=[j1], chat_id=CHAT,
                                now=T0 + 200)["claim_id"]
    backup = _export(tmp_path)
    _destroy(monkeypatch, CHAT, T0 + 300)
    after = derived.add_claim(ACCT, "第二次销毁之后记的", evidence=[j1], chat_id=CHAT,
                              now=T0 + 400)["claim_id"]
    later = retention.export_manual(tmp_path / "later.json").path
    assert retention.import_manual(backup).tables["fact_claim"]["skipped_excluded"] == 1
    with store.open() as con:
        assert [r[0] for r in con.execute("SELECT claim_id FROM fact_claim")] == [after]
    derived.delete_claim(after)
    rep = retention.import_manual(later)                        # 正对照：销毁之后的照常恢复
    assert rep.tables["fact_claim"]["inserted"] == 1
    assert derived.get_claim(after)["status"] == "candidate"
    with pytest.raises(errors.DataNotFound):
        derived.get_claim(between)


def test_refreshing_tombstones_creates_none(home, monkeypatch):
    with store.open() as con:
        store.upsert_batch(con, [_row(1, CHAT2)])
    _destroy(monkeypatch, CHAT2, T0 + 100)
    monkeypatch.setattr(exclusions, "time", SimpleNamespace(time=lambda: T0 + 300))
    with store.open() as con:
        assert exclusions.add_from_messages(con, ACCT, CHAT) == 0      # 这个会话没有墓碑
        assert exclusions.count(con) == 1, "不新增消息墓碑，只记下 CHAT 的销毁时刻"

        def times(chat: str) -> list[tuple[str, int]]:
            return [(r[0], r[1]) for r in con.execute(
                "SELECT msg_key, excluded_at FROM exclusions.excluded WHERE chat_md5=? "
                "ORDER BY msg_key", (messages.chat_md5(chat),))]

        chat_row = messages.msg_key_prefix(ACCT, messages.chat_md5(CHAT))
        assert times(CHAT) == [(chat_row, T0 + 300)]
        before = times(CHAT2)
        assert [t for _, t in before] == [T0 + 100, T0 + 100], "别的会话的时刻不动"
        assert exclusions.add_from_messages(con, ACCT, CHAT2) == 0     # 重复销毁：不新增
        assert times(CHAT2) == [(k, T0 + 300) for k, _ in before]
