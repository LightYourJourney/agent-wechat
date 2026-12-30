"""`purge --chat` 按销毁时刻挡：这个（账号，会话）里 `create_time` 不晚于销毁时刻的消息一律不再写回。

只按 `msg_key` 认不够：重装微信、换电脑、迁移聊天记录之后旧消息换了编号，清单认不出来，下次导出就把
销毁过的内容当新消息导回来。

走真实链路的用例复用 `test_e2e_synthetic_flow` 的 `world`（双账号的加密合成微信库）；`exclusions` 看到的
时钟由 `clock` 拨到夹具的时间轴上，销毁时刻于是落在合成消息之间。
"""
from __future__ import annotations

import os
import sqlite3
import time
import zlib
from types import SimpleNamespace

import pytest

from agent_wechat import (artifacts, cli, errors, exclusions, export, media, messages, private,
                          purge, store, tasks, usecases)

import test_e2e_synthetic_flow as e2e
from test_e2e_synthetic_flow import A, B, CM, FRIEND, SELF_A, T0, WANG1, _A_ROWS, _build_account
from test_reader_export_pipeline import md5

world = e2e.world
CUT = T0 + 100                        # 销毁时刻：夹具里既有消息都早于它


def _when(ts: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


@pytest.fixture()
def clock(monkeypatch):
    """`exclusions` 看到的「现在」。改 `clock.now` 拨动它。"""
    c = SimpleNamespace(now=CUT)
    monkeypatch.setattr(exclusions, "time", SimpleNamespace(
        time=lambda: c.now, strftime=time.strftime, localtime=time.localtime))
    monkeypatch.setattr(purge, "_run",
                        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr=""))
    return c


def _cli(*argv: str) -> int:
    with pytest.raises(SystemExit) as ei:
        cli.main(list(argv))
    return ei.value.code


def _purge(*extra: str, chat: str = FRIEND, acct: str = A) -> int:
    return _cli("purge", "--chat", chat, "--account", acct, *extra)


def _lids(acct: str, chat: str = FRIEND) -> list[int]:
    with store.open() as con:
        return [r[0] for r in con.execute(
            "SELECT local_id FROM messages WHERE account=? AND chat_id=? ORDER BY local_id",
            (acct, chat))]


def _renumbered(rows: list[tuple]) -> list[tuple]:
    """重装 / 迁移之后的形态：同样的消息（同 `create_time`），编号换了。"""
    return [(r[0] + 100, *r[1:]) for r in rows]


def _text(local_id: int, ts: int, text: str) -> tuple:
    return (local_id, 1, 1, ts, text, 0)


def _rebuild_a(world, rows: list[tuple]) -> None:
    _build_account(world.root, A, SELF_A, rows, with_wangs=True)


def _destroyed_at(acct: str = A, chat: str = FRIEND) -> int | None:
    with exclusions.standalone(store.DB_PATH, readonly=True) as con:
        return exclusions.destroyed_at(con, acct, messages.chat_md5(chat))


# ---------- A：旧消息换了编号 ----------

def test_renumbered_old_messages_stay_out_until_undo(world, clock, capsys):
    export.run_export(A)
    assert _purge("--yes") == 0
    _rebuild_a(world, _renumbered(_A_ROWS))

    res = export.run_export(A, full=True)
    assert _lids(A) == [], "换了编号的旧消息不许导回来"
    assert res.skipped >= len(_A_ROWS), "要计入被挡下的行数"
    assert _lids(A, WANG1) == [1], "正对照：别的会话照常导出"

    assert _purge("--undo", "--yes") == 0
    export.run_export(A, full=True)
    assert _lids(A) == [101, 102, 103, 104, 105], "撤销之后能进"


# ---------- B：销毁时还没导出过的旧消息与边界 ----------

def test_never_exported_messages_are_cut_at_the_destroy_time(world, clock, capsys):
    export.run_export(A)
    assert _purge("--yes") == 0
    _rebuild_a(world, _A_ROWS + [_text(6, CUT - 50, "销毁前发的，当时没导出过"),
                                 _text(7, CUT, "恰在销毁时刻"),
                                 _text(8, CUT + 1, "销毁之后的新消息")])
    export.run_export(A)
    assert _lids(A) == [8], "早于与恰等于销毁时刻的都挡，之后的照常进"


# ---------- C：回填命令 ----------

def test_backfill_tables_are_cut_the_same_way(world, clock, capsys):
    export.run_export(A)
    assert _purge("--yes") == 0

    def key(local_id: int, ts: int) -> str:
        return messages.row_key(A, CM, "message_0.db", local_id, ts)

    blocked = [key(101, T0 + 3), key(6, CUT - 50)]       # A（换编号）与 B（没导出过）
    fresh = key(8, CUT + 1)
    keys = [*blocked, fresh]
    xml = zlib.compress(b"<msg><appmsg><title>t</title></appmsg></msg>")
    with store.open() as con:
        assert store.upsert_msg_parts(con, [(k, 5, None, None, xml) for k in keys]) == 2
        assert store.upsert_extras(con, [(k, 48, b"<msg/>") for k in keys]) == 2
        assert store.upsert_media_refs(con, [(k, "image", "f" * 32, None) for k in keys]) == 2
    with store.open() as con:
        for table in ("msg_parts", "msg_extras", "media_refs"):
            got = [r[0] for r in con.execute(f"SELECT msg_key FROM {table}")]
            assert got == [fresh], f"{table}: {got}"


def test_media_rebuild_refs_skips_renumbered_messages(world, clock, capsys):
    export.run_export(A)
    assert _purge("--yes") == 0
    _rebuild_a(world, _renumbered(_A_ROWS))
    skipped: list[int] = []
    n = usecases.media_rebuild_refs(A, on_skipped=skipped.append)
    assert n == 0 and skipped and skipped[0] >= 1
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM media_refs WHERE msg_key LIKE ?",
                           (f"{A}|{CM}|%",)).fetchone()[0] == 0


# ---------- D：0.8.0 之前写下的清单 ----------

_D_MD5 = messages.chat_md5(FRIEND)


def _row(local_id: int, ts: int, content: str, *, msg_type: int = 1,
         account: str = "a", chat_id: str = FRIEND) -> dict:
    chat_md5 = messages.chat_md5(chat_id)
    return {"msg_key": messages.row_key(account, chat_md5, "message_0.db", local_id, ts),
            "account": account, "chat_md5": chat_md5, "chat_id": chat_id,
            "shard": "message_0.db", "local_id": local_id, "server_id": local_id, "ts": ts,
            "msg_type": msg_type, "sender_id": None, "sender_name": None, "is_self": 0,
            "content": content, "media_hint": None}


def test_pre_080_list_cuts_at_the_latest_time_and_keeps_updating_indexed_rows():
    """没有会话级那一行时按清单里最晚的 `excluded_at` 挡；索引里已经有的旧消息（销毁之后补同步到、
    当时导进来了）照常吸收改写与撤回。"""
    with store.open() as con:
        store.upsert_batch(con, [_row(9, 300, "原文"), _row(10, 310, "将撤回")])
    with store.open() as con:
        con.executemany(
            "INSERT INTO exclusions.excluded (msg_key, account, chat_md5, excluded_at) "
            "VALUES (?,?,?,?)",
            [(_row(1, 100, "")["msg_key"], "a", _D_MD5, 200),
             (_row(2, 150, "")["msg_key"], "a", _D_MD5, 500)])
    with store.open() as con:
        skipped = store.upsert_batch(con, [
            _row(9, 300, "改过的正文"), _row(10, 310, "撤回了一条消息", msg_type=10000),
            _row(3, 400, "换了编号的旧消息"), _row(4, 500, "恰在时刻"), _row(5, 501, "新消息")])
    assert skipped == 2, "索引里已有的两条不算被挡下"
    with store.open() as con:
        got = dict(con.execute("SELECT local_id, content FROM messages").fetchall())
    assert got == {5: "新消息", 9: "改过的正文", 10: "撤回了一条消息"}


def test_a_later_purge_by_070_moves_the_destroy_time(clock):
    """换回 0.7.0 又销毁了一次：它只立新碑，不动旧行，也不知道会话级那一行。取最近那一次——
    停在第一次的话，两次之间的消息换了编号就会导回来。"""
    between = CUT + 10
    with store.open() as con:
        exclusions.mark_chat(con, "a", _D_MD5)                        # 0.8.0，在 CUT
        con.execute("INSERT OR IGNORE INTO exclusions.excluded "      # 0.7.0，在 CUT + 100
                    "(msg_key, account, chat_md5, excluded_at) VALUES (?,?,?,?)",
                    (_row(1, between, "")["msg_key"], "a", _D_MD5, CUT + 100))
        con.commit()
        assert exclusions.destroyed_at(con, "a", _D_MD5) == CUT + 100
        assert exclusions.by_chat(con) == [("a", _D_MD5, 1, CUT + 100)]
    with store.open() as con:
        assert store.upsert_batch(con, [_row(101, between, "换了编号的旧消息"),
                                        _row(5, CUT + 101, "新消息")]) == 1
        assert [r[0] for r in con.execute("SELECT local_id FROM messages")] == [5]


# ---------- E：没有消息的会话 ----------

def test_chat_without_messages_gets_a_destroy_time(world, clock, capsys):
    export.run_export(A, chat_id=WANG1)
    assert _lids(A) == []
    capsys.readouterr()
    assert _purge("--yes") == 0
    out = capsys.readouterr().out
    assert f"✅ 排除清单：0 条，销毁时刻 {_when(CUT)}（不可逆性已建立）" in out
    assert _destroyed_at() == CUT
    export.run_export(A, full=True)
    assert _lids(A) == [], "它的旧消息一条都不进"
    assert _lids(A, WANG1) == [1], "正对照：别的会话照常"


# ---------- F：索引库不在 ----------

def _drop_index() -> None:
    for p in store.DB_PATH.parent.glob(store.DB_PATH.name + "*"):
        p.unlink()


@pytest.mark.parametrize("list_exists", [True, False])
def test_without_the_index_the_destroy_time_is_recorded(world, clock, capsys, list_exists):
    export.run_export(A)
    _drop_index()
    if not list_exists:
        for p in world.home.glob("exclusions.db*"):
            p.unlink()
    assert exclusions.path_for(store.DB_PATH).exists() is list_exists
    capsys.readouterr()

    assert _purge() == 0
    err = capsys.readouterr().err
    assert "没有活消息可删；加 --yes 会记下销毁时刻，这个会话在那之前的消息不再导入。" in err
    assert _destroyed_at() is None, "预览不记"
    assert exclusions.path_for(store.DB_PATH).exists() is list_exists, "预览不建文件"

    assert _purge("--yes") == 0
    err = capsys.readouterr().err
    assert (f"没有活消息可删；已记下销毁时刻 {_when(CUT)}，那之前的消息不会再被导入"
            "（要解除请加 --undo）。") in err
    assert not store.DB_PATH.exists(), "不许把索引库建回来"
    assert _destroyed_at() == CUT

    clock.now = CUT + 500
    assert _purge() == 0
    err = capsys.readouterr().err
    assert (f"没有活消息可删；上次销毁于 {_when(CUT)}，那之前的消息不会再被导入"
            "（要解除请加 --undo）。") in err

    export.run_export(A, full=True)
    assert _lids(A) == []
    assert _lids(A, WANG1) == [1], "正对照"


def test_without_the_index_nothing_is_recorded_when_exports_block(world, clock, capsys):
    export.run_export(A)
    _drop_index()
    leftover = artifacts.chat_dir(media.export_root(), A, CM)
    leftover.mkdir(parents=True)
    capsys.readouterr()
    for extra, code in (((), 0), (("--yes",), 1)):
        assert _purge(*extra) == code
        err = capsys.readouterr().err
        assert "没有活消息可删。" in err and "导出物仍在盘上" in err
        assert "记下" not in err, f"--yes 会被挡住，预览也不许说它会记下什么：{err!r}"
    assert _destroyed_at() is None

    leftover.rmdir()                               # 以前销毁过的：被挡住时说的是上一次
    assert _purge("--yes") == 0
    leftover.mkdir()
    clock.now = CUT + 500
    capsys.readouterr()
    for extra, code in (((), 0), (("--yes",), 1)):
        assert _purge(*extra) == code
        err = capsys.readouterr().err
        assert f"没有活消息可删；上次销毁于 {_when(CUT)}，" in err and "--undo" in err
    assert _destroyed_at() == CUT, "被挡住就不刷新"


def test_without_a_data_dir_nothing_is_created(tmp_path, monkeypatch, clock, capsys):
    home = tmp_path / "nohome"
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    target = {"account": A, "chat_id": FRIEND, "other_accounts": ()}
    res = usecases.purge_chat_without_index([target], apply=True)
    assert res.ok and res.destroyed_at is None
    assert not home.exists()

    monkeypatch.setattr(usecases, "purge_chat_targets", lambda *a, **k: [target])
    assert _purge() == 0
    err = capsys.readouterr().err
    assert "加 --yes 也不会建立排除：数据目录还不存在" in err and "会记下销毁时刻" not in err
    assert _purge("--yes") == 0
    err = capsys.readouterr().err
    assert "没有活消息可删。没有建立排除：数据目录还不存在" in err and "agent-wechat bootstrap" in err
    assert not home.exists()


def test_an_account_whose_wechat_directory_is_locked_is_still_covered(world, clock, capsys):
    """B 的微信目录进不去（权限），但它导出过这个会话。只删它的导出物、不给它记销毁时刻的话，权限修好之后旧消息
    会导回来，而核查刚说过「不可逆性已建立」。"""
    if os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制")
    export.run_export(A)
    d = purge.chat_export_dir(B, FRIEND)
    d.mkdir(parents=True)
    (d / "index.html").write_text("B 的导出物", encoding="utf-8")
    wechat_dir = private.XWECHAT_FILES / B
    wechat_dir.chmod(0)
    try:
        assert _purge() == 0
        out = capsys.readouterr().out
        assert "另外 1 个账号里也有数据" in out and B in out, "只销毁 A 时要说 B 也有"
        assert _purge(acct=B) == 1
        err = capsys.readouterr().err
        assert "进不去" in err and "不存在" not in err, err
        assert _purge("--all-accounts", "--yes") == 0
    finally:
        wechat_dir.chmod(0o700)
    assert not d.exists() and _destroyed_at(B) == CUT
    export.run_export(B, full=True)
    assert _lids(B) == [], "权限修好之后，销毁过的旧消息不许导回来"
    assert _purge("--undo", "--yes", acct=B) == 0
    export.run_export(B, full=True)
    assert _lids(B) == [1, 2, 3], "正对照：撤销之后能进"


# ---------- G：--undo ----------

def test_undo_removes_the_chat_row_even_when_it_is_the_only_one(world, clock, capsys):
    export.run_export(A, chat_id=WANG1)
    capsys.readouterr()
    assert _purge("--undo") == 0
    out = capsys.readouterr().out
    assert "没有可解除的排除：这个会话没有被销毁过（或已经解除）。" in out

    assert _purge("--yes") == 0
    capsys.readouterr()
    assert _purge("--undo") == 0
    out = capsys.readouterr().out
    assert "将解除排除：0 条消息" in out
    assert f"{A}  {CM}  0 条  销毁于 {_when(CUT)}" in out
    assert _destroyed_at() == CUT, "预览不动"

    assert _purge("--undo", "--yes") == 0
    assert "已解除 0 条排除，销毁时刻也已撤掉。" in capsys.readouterr().out
    assert _destroyed_at() is None
    with exclusions.standalone(store.DB_PATH, readonly=True) as con:
        assert con.execute("SELECT count(*) FROM exclusions.excluded").fetchone()[0] == 0
    export.run_export(A, full=True)
    assert _lids(A) == [1, 2, 3, 4, 5]


# ---------- H：文案 ----------

def test_plan_shows_the_last_destroy_time_and_older_rows(world, clock, capsys):
    export.run_export(A)
    capsys.readouterr()
    assert _purge() == 0
    out = capsys.readouterr().out
    assert "上次销毁于" not in out
    assert ("随后永久排除：登记 5 条消息，并记下销毁时刻。这个会话在那之前的消息都不再导入"
            "（包括还没导出过、还没同步到本机的），之后的新消息照常进索引") in out

    assert _purge("--yes") == 0
    capsys.readouterr()
    assert _purge() == 0
    out = capsys.readouterr().out
    assert f"    上次销毁于 {_when(CUT)}" in out
    assert "早于那一刻" not in out

    with store.open() as con:                     # 升级前补同步进来的旧消息
        for local_id, ts in ((50, CUT), (51, CUT + 1)):
            row = _row(local_id, ts, "旧内容", account=A)
            con.execute(f"INSERT INTO messages ({', '.join(row)}, exported_at) "
                        f"VALUES ({', '.join(':' + c for c in row)}, 0)", row)
    assert _purge() == 0
    out = capsys.readouterr().out
    assert ("⚠️ 索引里有 1 条消息早于那一刻：没删干净、又导回来了，"
            "或是升级到 0.8.0 之前补同步进来的") in out


def test_counts_show_messages_and_chats(world, clock, monkeypatch, capsys):
    monkeypatch.setattr(tasks, "TASKS_FILE", world.home / "tasks.json")   # `--all` 核查要它在数据目录里
    export.run_export(A, chat_id=FRIEND)
    assert _purge("--yes") == 0
    clock.now = CUT + 7
    assert _purge("--yes", chat=WANG1) == 0       # 一条消息都没导过：只有会话级那一行
    capsys.readouterr()

    assert _cli("purge", "--excluded") == 0
    out = capsys.readouterr().out
    assert "：5 条，2 个会话" in out
    assert f"  {A}  {CM}  5 条  销毁于 {_when(CUT)}" in out
    assert f"  {A}  {md5(WANG1)}  0 条  销毁于 {_when(CUT + 7)}" in out

    assert _cli("purge", "--index", "--yes") == 0
    assert "排除清单保留：5 条、2 个会话（exclusions.db），重建索引后仍生效。" \
        in capsys.readouterr().out
    assert _cli("purge", "--all") == 0
    assert "不可重建：5 条、2 个会话的排除随之失效，被删内容下次导出会回来" \
        in capsys.readouterr().out
    assert _cli("purge", "--all", "--yes") == 0
    assert "排除清单已随之删除：5 条、2 个会话的排除失效，被删内容下次导出会回来。" \
        in capsys.readouterr().out


@pytest.mark.parametrize("step", ["mark", "delete"])
def test_a_failed_delete_says_whether_the_exclusion_already_holds(world, clock, monkeypatch, capsys, step):
    """两段式：先记销毁时刻、再删。第二段失败时一条没删，但那一刻之前的消息已经导不进来——只说「删除未执行」，
    人会以为什么都没发生。"""
    export.run_export(A)

    def boom(*_a, **_k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(*((purge, "_write_tombstone") if step == "mark" else (store, "delete_chat")), boom)
    assert _purge("--yes") == 1
    err = capsys.readouterr().err
    held = step == "delete"
    assert "删除未执行" in err and "disk I/O error" in err
    assert ("销毁时刻已经记下" in err) is held, err
    assert (_destroyed_at(A) is not None) is held


@pytest.mark.parametrize("list_there", [True, False])
def test_an_empty_list_is_not_reported_as_kept(world, capsys, list_there):
    """谁都没销毁过（清单是空的，或者还没有这个文件）：没有排除可言，不必说「保留 0 条」。"""
    export.run_export(A)
    if not list_there:
        exclusions.path().unlink()
    capsys.readouterr()
    assert _cli("purge", "--index", "--yes") == 0
    out = capsys.readouterr().out
    assert "已删除" in out and "排除清单" not in out, out


def test_listing_has_one_line_per_account_and_chat(world, clock, capsys):
    """同一个会话在两个账号里都销毁过：首行说几个会话，下面就有几行，各有各的时刻。"""
    export.run_export(A)
    export.run_export(B)
    assert _purge("--yes") == 0
    clock.now = CUT + 7
    assert _purge("--yes", acct=B) == 0
    capsys.readouterr()
    assert _cli("purge", "--excluded") == 0
    out = capsys.readouterr().out
    assert "：8 条，2 个会话" in out
    assert f"  {A}  {CM}  5 条  销毁于 {_when(CUT)}" in out
    assert f"  {B}  {CM}  3 条  销毁于 {_when(CUT + 7)}" in out


def test_listing_shows_the_destroy_time_that_actually_blocks(clock):
    """旁表里的孤儿行后补墓碑，可能晚一秒：清单印的与起作用的仍是同一个时刻。"""
    with store.open() as con:
        exclusions.mark_chat(con, "a", _D_MD5)
        clock.now = CUT + 1
        exclusions.add(con, [(_row(1, 100, "")["msg_key"], "a", _D_MD5)])
        assert exclusions.by_chat(con) == [("a", _D_MD5, 1, CUT + 1)]
        assert exclusions.destroyed_at(con, "a", _D_MD5) == CUT + 1


def test_a_chat_row_alone_is_still_announced(tmp_path, clock, capsys):
    private.HOME_DIR.mkdir(parents=True, mode=0o700)
    (private.HOME_DIR / "passphrase.json").write_text("{}")
    with store.open() as con:
        exclusions.mark_chat(con, A, CM)
    assert _cli("purge", "--all") == 0
    assert "不可重建：0 条、1 个会话的排除随之失效" in capsys.readouterr().out


def test_media_export_refusal_names_the_destroy_time(world, clock, capsys):
    export.run_export(A, chat_id=WANG1)
    media._refuse_purged(A, [FRIEND])              # 正对照：没销毁过放行
    assert _purge("--yes") == 0
    with pytest.raises(errors.ScopeDenied) as ei:
        media._refuse_purged(A, [FRIEND])
    assert f"会话 {FRIEND} 已被 purge --chat 销毁（{_when(CUT)}），拒绝重新导出它的媒体" \
        in str(ei.value)


def test_media_export_on_an_unreadable_list_does_not_say_delete_it(clock):
    """清单读不出来时拒绝导出媒体；提示不许叫人删清单——删了，销毁过的内容下次导出就回来。"""
    with store.open():
        pass
    media._refuse_purged(A, [FRIEND])              # 正对照：读得了就放行
    for p in private.HOME_DIR.glob("exclusions.db*"):
        p.unlink()
    exclusions.path_for(store.DB_PATH).write_bytes(b"")
    with pytest.raises(errors.IndexUnavailable, match="拒绝导出媒体") as ei:
        media._refuse_purged(A, [FRIEND])
    assert "先别删它" in (ei.value.hint or "")


# ---------- I：别的会话、别的账号 ----------

def test_other_chats_and_accounts_are_untouched(world, clock, capsys):
    export.run_export(A)
    export.run_export(B)
    assert _purge("--yes") == 0
    rows = [_row(60, CUT - 1, "销毁过的会话", account=A),
            _row(61, CUT - 1, "同一账号的别的会话", account=A, chat_id=WANG1),
            _row(62, CUT - 1, "同一会话的另一个账号", account=B)]
    for batch in (rows, rows[::-1]):               # 与批内顺序无关
        with store.open() as con:
            assert store.upsert_batch(con, batch) == 1
    assert _lids(A) == []
    assert _lids(A, WANG1) == [1, 61]
    assert _lids(B) == [1, 2, 3, 62]


def test_all_accounts_includes_the_current_one(world, clock, capsys):
    """当前账号还没导出过这个会话、别的账号有：不加 `--all-accounts` 记得下，加了反而漏掉它就错了。"""
    export.run_export(B)
    assert _purge("--all-accounts", "--yes") == 0
    assert _destroyed_at(A) == _destroyed_at(B) == CUT
    export.run_export(A)
    assert _lids(A) == [], "打了勾就要挡得住"
    assert _lids(A, WANG1) == [1], "正对照：别的会话照常"


# ---------- J：核查 ----------

def test_verification_fails_without_a_destroy_time(world, clock, monkeypatch, capsys):
    export.run_export(A, chat_id=WANG1)
    monkeypatch.setattr(exclusions, "mark_chat", lambda *a, **k: None)
    capsys.readouterr()
    assert _purge("--yes") == 1
    out = capsys.readouterr().out
    assert "❌ 不可逆性未建立：没有记下销毁时刻——**被删内容下次导出会回来**" in out
    assert "不可逆性已建立" not in out


# ---------- K：性能 ----------

def test_empty_list_costs_one_statement(monkeypatch):
    def _no_split(_key):
        raise AssertionError("清单为空时不许逐键拆")
    monkeypatch.setattr(messages, "split_key", _no_split)
    keys = [f"a|{CM}|message_0.db|{i}|100" for i in range(200_000)]
    with store.open() as con:
        sql: list[str] = []
        con.set_trace_callback(sql.append)
        assert exclusions.blocked_keys(con, keys) == set()
        con.set_trace_callback(None)
    assert len(sql) == 1, sql[:5]


def test_fully_tombstoned_chat_is_not_asked_for_its_destroy_time(clock, monkeypatch):
    """问一次要扫该会话的全部墓碑（几十万条的会话约 0.1 秒）。平常重扫销毁过的会话，键都立过碑，不该再问。"""
    keys = [f"a|{CM}|message_0.db|{i}|100" for i in range(3000)]
    asked, real = [], exclusions.destroyed_at
    monkeypatch.setattr(exclusions, "destroyed_at",
                        lambda con, a, m: (asked.append((a, m)), real(con, a, m))[1])
    with store.open() as con:
        exclusions.add(con, [(k, "a", CM) for k in keys])
        assert exclusions.blocked_keys(con, keys) == set(keys) and asked == []
        renumbered = f"a|{CM}|message_1.db|1|100"
        assert renumbered in exclusions.blocked_keys(con, [*keys, renumbered])
    assert asked == [("a", CM)], "正对照：有没立过碑的键才问，而且只问一次"


def test_one_destroyed_chat_among_many_keys(clock, monkeypatch):
    """每个会话问一次销毁时刻，只对销毁过的会话逐键拆。"""
    chats = [f"{i:032x}" for i in range(100)]
    keys = [f"a|{chats[i % 100]}|message_0.db|{i}|100" for i in range(200_000)]
    split, calls = messages.split_key, []
    monkeypatch.setattr(messages, "split_key", lambda k: (calls.append(k), split(k))[1])
    with store.open() as con:
        exclusions.mark_chat(con, "a", chats[0])
        con.commit()
        calls.clear()
        sql: list[str] = []
        con.set_trace_callback(sql.append)
        t0 = time.monotonic()
        got = exclusions.blocked_keys(con, keys)
        took = time.monotonic() - t0
        con.set_trace_callback(None)
    assert len(got) == 2000
    assert len(calls) <= 2 * 2000, "没销毁过的会话不逐键拆"
    # 按批查（5 段键连同旧 4 段形态 800 批）加每个会话至多两句，没有逐键查询
    assert len(sql) <= 1100, len(sql)
    assert took < 30, took
