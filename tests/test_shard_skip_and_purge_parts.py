"""第十轮审查 P1b：单库解密失败不再中止整轮导出、`purge --parts` 具名范围、贴纸回源防串代、
图片 missing 计数、CDN 白名单约束端口。

合成加密树 / 合成索引库；不联网、不碰真实数据目录（conftest 的隔离闸 + 各用例自己的 patch）。
"""
from __future__ import annotations

import contextlib
import datetime
import json
import os
import shutil

import pytest

from agent_wechat import (cli, decrypt, errors, export, keys, media, messages, private, purge,
                          store, sync, tasks, usecases)

import test_media as tm
from test_reader_export_pipeline import (ACCT, FRIEND, GROUP, PW, SELF, T0,  # noqa: F401
                                         build_shard, env, md5, wechat)
from test_sync_ops import _env as sync_env
from helpers import acct_root


# ---------------------------------------------------------------- 1. 单库解密失败跳过该库

def _tree_copy(env, tmp_path, monkeypatch):
    """模块级夹具是共享的：要改库就先拷一份，再把路径常量指过去。"""
    root = tmp_path / "wx"
    shutil.copytree(env.wx, root)
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    return root


def _shard(root, name):
    return root / ACCT / "db_storage" / "message" / name


def _fail_open(monkeypatch, name, exc, *, when=lambda: True):
    """`decrypt.open_db` 包一层：打开名为 `name` 的库、且 `when()` 为真时抛 `exc()`。"""
    real = decrypt.open_db

    @contextlib.contextmanager
    def fake(db, pp):
        if db.name == name and when():
            raise exc()
        with real(db, pp) as con:
            yield con
    monkeypatch.setattr(decrypt, "open_db", fake)


def test_one_undecryptable_shard_is_skipped_and_the_rest_exported(env, tmp_path, monkeypatch):
    """真实解密链路：message_1.db 被换成一页乱码（解不开）。改前整轮导出抛 DecryptError、
    message_0.db 一行都进不来；改后 0 号库照常导出、1 号库水位线不推进、降级点名那个库。"""
    root = _tree_copy(env, tmp_path, monkeypatch)
    _shard(root, "message_1.db").write_bytes(os.urandom(8192))
    res = export.run_export(ACCT, full=True)
    assert res.rows == 6                                         # friend 5 + group 1（全在 0 号库）
    with store.open() as con:
        wm = store.load_export_watermarks(con, ACCT)
    assert {s for s, _ in wm} == {"message_0.db"}, f"跳过的库水位线不该推进：{wm}"
    effects = [d.effect for d in usecases.degradations_of(res.drift, res.source_notes)]
    assert any("message/message_1.db" in e and "已跳过该库" in e for e in effects), effects
    assert [rel for rel, _ in res.skipped_shards] == ["message/message_1.db"]


def test_a_skipped_shard_is_picked_up_once_it_decrypts_again(env, tmp_path, monkeypatch):
    """跳过的库水位线没动：它恢复之后下一轮增量把它的行补齐（不是永远漏掉）。"""
    root = _tree_copy(env, tmp_path, monkeypatch)
    good = _shard(root, "message_1.db").read_bytes()
    _shard(root, "message_1.db").write_bytes(os.urandom(8192))
    assert export.run_export(ACCT, full=True).rows == 6
    _shard(root, "message_1.db").write_bytes(good)
    assert export.run_export(ACCT).rows == 2


def test_all_shards_failing_still_raises_the_original_error(env, tmp_path, monkeypatch):
    """密钥失效时每个库都解不开：必须照旧抛错，不能变成「成功导出 0 条」。"""
    _tree_copy(env, tmp_path, monkeypatch)
    keys.save_cached_hex(SELF, ("f" * 32).encode().hex())
    out = export.ExportResult()
    with pytest.raises(errors.DecryptError) as ei:
        export.run_export(ACCT, full=True, out=out)
    assert not isinstance(ei.value, errors.SourceUnreadable), "密钥不对不是源侧失败"
    assert out == export.ExportResult(), "没有「跳过了这几个、其余照常」可说"
    with store.open() as con:
        assert store.load_export_watermarks(con, ACCT) == {}


def test_a_shard_failing_mid_read_is_skipped_too(env, tmp_path, monkeypatch):
    """进程内后端按页惰性解密：页校验失败可能在查询中途才抛（SourceUnreadable），同样只跳过该库。"""
    _tree_copy(env, tmp_path, monkeypatch)
    real = decrypt.open_db

    class _TornCon:
        def __init__(self, con):
            self._con = con

        @property
        def text_factory(self):
            return self._con.text_factory

        @text_factory.setter
        def text_factory(self, v):
            self._con.text_factory = v

        def execute(self, sql, params=()):
            if "local_id >" in sql:
                raise errors.SourceUnreadable("读取微信库时页校验失败（页无法解密或已损坏）")
            return self._con.execute(sql, params)

    @contextlib.contextmanager
    def fake(db, pp):
        with real(db, pp) as con:
            yield _TornCon(con) if db.name == "message_0.db" else con
    monkeypatch.setattr(decrypt, "open_db", fake)
    res = export.run_export(ACCT, full=True)
    assert res.rows == 2                                   # 1 号库那两条
    assert [rel for rel, _ in res.skipped_shards] == ["message/message_0.db"]


def test_cli_export_names_the_skipped_shard_on_stderr(env, tmp_path, monkeypatch, capsys):
    root = _tree_copy(env, tmp_path, monkeypatch)
    _shard(root, "message_1.db").write_bytes(os.urandom(8192))
    monkeypatch.setattr(tasks, "TASKS_FILE", env.home / f"tasks-{tmp_path.name}.json")
    with pytest.raises(SystemExit) as ei:
        cli.main(["export", "--account", ACCT, "--full"])
    assert ei.value.code == 0
    assert "message/message_1.db" in capsys.readouterr().err


def _two_shard_sync_env(tmp_path, monkeypatch):
    e = sync_env(tmp_path, monkeypatch)
    build_shard(e.wx, ACCT, "message_1.db",
                {FRIEND: [(1, 1, 1, T0 - 50, "更早一", 0), (2, 1, 1, T0 - 49, "更早二", 0)]},
                [FRIEND])
    monkeypatch.setattr(sync, "SOURCE_RETRY_DELAY", 0)
    attempts = []
    real_run = export.run_export

    def counting(*a, **k):
        attempts.append(k.get("full"))
        return real_run(*a, **k)
    monkeypatch.setattr(sync.export, "run_export", counting)
    return attempts


def test_sync_retries_a_transient_shard_failure_within_the_round(tmp_path, monkeypatch):
    """页校验失败（快照撕裂）只发生在一个库上：跳过逻辑不许吞掉 sync 的「本轮内重试一次」。
    第二次尝试读得出来 → 本轮就把那个库补齐，不留降级。"""
    attempts = _two_shard_sync_env(tmp_path, monkeypatch)
    _fail_open(monkeypatch, "message_1.db",
               lambda: errors.SourceUnreadable("读取微信库时页校验失败（页无法解密或已损坏）"),
               when=lambda: len(attempts) == 1)
    res = sync.run_sync(ACCT, skip_vector=True)
    assert (res.status, res.exported, len(attempts)) == ("ok", 4, 2)
    assert not any("message_1.db" in d["effect"] for d in res.degraded), res.degraded


def test_the_retry_after_a_torn_shard_is_incremental(tmp_path, monkeypatch):
    """`full` 那一趟已经把其余的库读完：再全量重扫一遍只是白读，还把挡下的行数多数一遍。"""
    attempts = _two_shard_sync_env(tmp_path, monkeypatch)
    _fail_open(monkeypatch, "message_1.db",
               lambda: errors.SourceUnreadable("读取微信库时页校验失败（页无法解密或已损坏）"),
               when=lambda: len(attempts) == 1)
    res = sync.run_sync(ACCT, full=True, skip_vector=True)
    assert (res.status, res.exported) == ("ok", 4) and attempts == [True, False]


def test_sync_reports_a_persistently_skipped_shard_in_json(tmp_path, monkeypatch, capsys):
    attempts = _two_shard_sync_env(tmp_path, monkeypatch)
    _fail_open(monkeypatch, "message_1.db",
               lambda: errors.SourceUnreadable("读取微信库时页校验失败（页无法解密或已损坏）"))
    res = sync.run_sync(ACCT, skip_vector=True)
    assert (res.status, res.exported, len(attempts)) == ("partial", 2, 2)
    assert any("message/message_1.db" in d["effect"] for d in res.to_dict()["degraded"])


def test_sync_does_not_retry_a_key_shaped_single_shard_failure(tmp_path, monkeypatch):
    """单库「解不开」（非源侧瞬时失败）重试也没用：跳过、记降级，不再跑第二遍。"""
    attempts = _two_shard_sync_env(tmp_path, monkeypatch)
    _fail_open(monkeypatch, "message_1.db",
               lambda: errors.DecryptError("message_1.db: 解密失败（DatabaseError）"))
    res = sync.run_sync(ACCT, skip_vector=True)
    assert (res.status, res.exported, len(attempts)) == ("partial", 2, 1)
    assert any("message/message_1.db" in d["effect"] for d in res.degraded)


def test_sync_all_shards_torn_keeps_source_unavailable(tmp_path, monkeypatch):
    attempts = _two_shard_sync_env(tmp_path, monkeypatch)
    real = decrypt.open_db

    @contextlib.contextmanager
    def fake(db, pp):
        if db.name.startswith("message_"):
            raise errors.SourceUnreadable("读取微信库时页校验失败（页无法解密或已损坏）")
        with real(db, pp) as con:
            yield con
    monkeypatch.setattr(decrypt, "open_db", fake)
    res = sync.run_sync(ACCT, skip_vector=True)
    assert (res.status, len(attempts)) == ("source_unavailable", 2)


def _said(entry, capsys) -> list[str]:
    """跑一遍失败的导出，交回这个入口说出来的降级说明。"""
    if entry == "sync":
        res = sync.run_sync(ACCT, skip_vector=True)
        assert not res.ok
        with store.open() as con:
            stats = json.loads(store.load_sync_state(con, ACCT)["stats"])
        logged = json.loads(sync.log_path().read_text().splitlines()[-1])
        named = [stats.get("skipped_shards", []), logged.get("skipped_shards", [])]
        assert named == [res.skipped_shards] * 2, "终态与日志要和结果一致"
        return [d["effect"] for d in res.degraded] + res.skipped_shards
    if entry == "mcp":
        seen = tasks.finished_count()
        tid = usecases.export_history(account=ACCT)["task_id"]
        tasks.wait_finished(seen, 20)
        st = tasks.status(tid)
        assert st["status"] == "failed"
        return [d["effect"] for d in st.get("degraded", [])]
    with pytest.raises(SystemExit) as ei:
        cli.main(["export", "--account", ACCT])
    assert ei.value.code == 1
    return capsys.readouterr().err.splitlines()


@pytest.mark.parametrize("entry", ["sync", "mcp", "cli"])
def test_a_failed_run_still_names_the_shard_it_could_not_read(tmp_path, monkeypatch, capsys, entry):
    """一个库解不开、索引又写不进去：只报后一件的话，修好盘重跑之前不知道还有一个库读不了。"""
    _two_shard_sync_env(tmp_path, monkeypatch)
    _fail_open(monkeypatch, "message_0.db",
               lambda: errors.DecryptError("message_0.db: 解密失败（DatabaseError）"))
    writes = []

    def full_disk(con, rows):
        writes.append(len(rows))
        raise errors.IndexUnavailable("本地检索库不可用：disk I/O error")
    monkeypatch.setattr(store, "upsert_batch_counted", full_disk)
    said = _said(entry, capsys)
    assert writes, "没走到写库那一步"
    assert any("message/message_0.db 读不出来" in s for s in said), said


@pytest.mark.parametrize("entry", ["sync", "mcp", "cli"])
def test_a_run_that_read_nothing_does_not_say_the_rest_went_through(tmp_path, monkeypatch, capsys, entry):
    """一个库都没读成不是「跳过了这几个、其余照常导出」，只报错误本身。"""
    _two_shard_sync_env(tmp_path, monkeypatch)
    keys.save_cached_hex(SELF, ("f" * 32).encode().hex())
    said = _said(entry, capsys)
    assert not [s for s in said if "message/message_" in s or "照常" in s or "不受影响" in s], said


# ---------------------------------------------------------------- 2. `purge --parts`

P_ACCTS = ("wxid_testacct01_ab12", "wxid_testcontact02_cd34")


@pytest.fixture()
def phome(tmp_path, monkeypatch):
    from test_cli import _isolate
    return _isolate(tmp_path, monkeypatch)


def _seed_parts(n: int = 2) -> None:
    """两个账号各 n 条 msg_parts，外加一条普通消息（`--parts` 不许碰它）。"""
    cm = "a" * 32
    with store.open() as con:
        store.upsert_batch(con, [messages.make_row(
            account=P_ACCTS[0], chat_md5=cm, chat_id="wxid_x", shard="message_0.db",
            local_id=1, ts=T0, msg_type=1, sender_id=None, sender_name=None, is_self=0,
            content="留着", media_hint=None)])
        store.upsert_msg_parts(con, [
            (f"{acct}|{cm}|message_0.db|{i}|{T0 + i}", 57, None, None, b"zlib-xml")
            for acct in P_ACCTS for i in range(1, n + 1)])
        con.commit()


def _parts_count() -> int:
    with store.open() as con:
        return con.execute("SELECT count(*) FROM msg_parts").fetchone()[0]


def test_parts_is_a_named_scope_with_a_cli_flag(phome, capsys):
    _seed_parts()
    assert "parts" in {a.scope for a in purge.artifacts()}
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--parts"])                     # dry-run
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "  parts " in out and "4 行" in out, out
    assert _parts_count() == 4, "dry-run 一行都不许删"


def test_purge_parts_deletes_every_row_and_nothing_else(phome, capsys):
    _seed_parts()
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--parts", "--yes"])
    out = capsys.readouterr().out
    assert ei.value.code == 0, out
    assert _parts_count() == 0
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
    assert (phome / "index.db").exists(), "按表删不删库文件"
    assert "❌" not in out, out
    assert "按范围保留 / 散落：" in out and "index.db" in out, "库文件按范围保留，核查如实列出"


def test_purge_parts_without_an_index_creates_nothing(phome, capsys):
    plan = purge.plan(frozenset({"parts"}))
    # 第十轮：parts 范围多了一张表（v13 的辅助检索文本 msg_aux_text），两行都不在
    assert [i.artifact.table for i in plan.items] == [store.AUX_TABLE, store.PARTS_TABLE]
    assert all(i.exists is False and i.rows == 0 for i in plan.items)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--parts", "--yes"])
    assert ei.value.code == 0
    assert not (phome / "index.db").exists(), "删一张表不许把索引库建出来"


def test_verify_reports_parts_rows_still_there(phome, capsys):
    _seed_parts()
    plan = purge.plan(frozenset({"parts"}))
    purge.execute(plan)
    _seed_parts(1)                                         # 删完又被写回（核查要看得见）
    res = purge.verify(plan)
    assert res.rows_left and "msg_parts" in res.rows_left[0], res
    cli._render_residue(res)
    out = capsys.readouterr().out
    assert "❌" in out and "msg_parts" in out and "已清空" not in out


def test_purge_parts_refuses_an_unreadable_index(phome):
    (phome / "index.db").write_bytes(b"not a database" * 100)
    with pytest.raises(errors.PurgeRefused):
        purge.plan(frozenset({"parts"}))


def test_purge_all_plan_does_not_open_the_index_for_parts(phome):
    """`--all` 删整个文件：不为它单列 parts 行，更不去读（坏库也照样能出计划）。"""
    (phome / "index.db").write_bytes(b"not a database" * 100)
    plan = purge.plan(frozenset(), all_=True)
    assert all(i.artifact.scope != "parts" for i in plan.items)


def test_parts_flag_is_exclusive_with_chat(phome, capsys):
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--parts", "--chat", "x"])
    assert ei.value.code == 2


# ---------------------------------------------------------------- 3. 贴纸回源不取另一代的行

def test_sticker_candidate_whose_row_now_holds_another_sticker_is_not_used(tmp_path, monkeypatch):
    """表重建后旧 msg_key 的 (分片, local_id) 指向了另一条消息：那一行若是**别的贴纸**，
    此前会照它的 cdnurl 取件、按它的 md5 校验通过，再以本贴纸的 md5 为名落盘（内容张冠李戴）。
    现在候选行 XML 里的 md5 必须就是本贴纸：对不上就换下一个候选。"""
    _, account = tm.make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    want, other = "d0f46ed3" + "0" * 24, "e1" * 16
    chat = "wxid_x"
    cm = messages.md5_of(chat)
    con = store.connect()
    rows = [messages.make_row(
        account=account, chat_md5=cm, chat_id=chat, shard="message_0.db", local_id=lid,
        ts=t, msg_type=messages.TYPE_STICKER, sender_id=chat, sender_name=None, is_self=0,
        content=messages.sticker_display(want, None), media_hint="[sticker]")
        for lid, t in ((7, ts), (9, ts + 60))]
    store.upsert_batch(con, rows)
    store.upsert_media_refs(con, [(r["msg_key"], "sticker", want, None) for r in rows])
    con.commit()
    urls = {(cm, "message_0.db", 7): ("http://wxapp.tc.qq.com/stale", other),
            (cm, "message_0.db", 9): ("http://wxapp.tc.qq.com/fresh", want)}
    fetched = []
    monkeypatch.setattr(media, "sticker_cdn_urls", lambda *a, **k: (urls, None))
    monkeypatch.setattr(media, "fetch_cdn_bytes",
                        lambda url, expect, **k: fetched.append((url, expect)) or (None, "failed"))
    try:
        media.export_media(account, [chat], kinds=["sticker"], out_dir=tmp_path / "media",
                           con=con, with_cdn=True)
    finally:
        con.close()
    assert fetched == [("http://wxapp.tc.qq.com/fresh", want)]


# ---------------------------------------------------------------- 4. image.missing

def _image_index(account, chat, refs):
    """refs = [(local_id, ts, file_key)]：图片消息 + media_refs（与视频那份夹具同形）。"""
    con = store.connect()
    cm = messages.md5_of(chat)
    rows = [messages.make_row(
        account=account, chat_md5=cm, chat_id=chat, shard="message_0.db", local_id=lid,
        ts=t, msg_type=messages.TYPE_IMAGE, sender_id=chat, sender_name=None, is_self=0,
        content=None, media_hint="[image]") for lid, t, _ in refs]
    store.upsert_batch(con, rows)
    store.upsert_media_refs(con, [(r["msg_key"], "image", fk, None)
                                  for r, (_, _, fk) in zip(rows, refs)])
    con.commit()
    return con


def test_image_missing_counts_referenced_images_absent_on_disk(tmp_path, monkeypatch):
    """口径同视频：消息引用了图片、本机却没有那个 dat → `image.missing`。磁盘上有的照旧走
    枚举（ok / failed）；产物已在而本体被微信清理了的算 skipped；月份外的不计。"""
    root, account, cm = tm.make_media_tree(tmp_path, monkeypatch)
    chat = "chatA@chatroom"
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    old = int(datetime.datetime(2026, 5, 15, 12, 0).timestamp())
    out = root / "home" / "media"
    done = acct_root(out, account) / cm / "image" / "2026-09"
    done.mkdir(parents=True)
    (done / "f00d.jpg").write_bytes(b"x")
    con = _image_index(account, chat, [
        (1, ts, "beef"),            # 本机有 → 枚举导出（ok）
        (2, ts, "dead"),            # 本机没有 → missing
        (3, ts + 1, "dead"),        # 同一张图的第二条引用：不重复计
        (4, ts, "f00d"),            # 本机没有、产物已在 → skipped
        (5, old, "cafe"),           # 月份外：不计
    ])
    try:
        rep = media.export_media(account, [chat], kinds=["image"], months=["2026-09"],
                                 out_dir=out, con=con)
    finally:
        con.close()
    assert (rep.image.ok, rep.image.missing, rep.image.skipped) == (2, 1, 1), rep.to_dict()


def test_image_missing_stays_zero_without_an_index(tmp_path, monkeypatch):
    root, account, _cm = tm.make_media_tree(tmp_path, monkeypatch)
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                             months=["2026-09"], out_dir=root / "home" / "media")
    assert (rep.image.ok, rep.image.missing) == (2, 0)


# ---------------------------------------------------------------- 5. CDN 白名单约束端口

@pytest.mark.parametrize("url,ok", [
    ("http://vweixinf.tc.qq.com/x", True),
    ("http://vweixinf.tc.qq.com:80/x", True),
    ("https://wxapp.tc.qq.com:443/x", True),
    ("http://vweixinf.tc.qq.com:22/x", False),
    ("http://vweixinf.tc.qq.com:8080/x", False),
    ("http://vweixinf.tc.qq.com:99999/x", False),       # 越界：`parts.port` 抛 ValueError
    ("http://vweixinf.tc.qq.com:abc/x", False),         # 非数字：同上
    ("http://evil.example.com:80/x", False),
])
def test_cdn_allowlist_constrains_the_port(url, ok):
    assert media._cdn_url_allowed(url) is ok


def test_a_redirect_to_another_port_is_not_followed():
    import urllib.request
    h = media._AllowlistedRedirect()
    req = urllib.request.Request("http://vweixinf.tc.qq.com/x")
    assert h.redirect_request(req, None, 302, "Found", {},
                              "http://vweixinf.tc.qq.com:22/y") is None


def test_a_non_default_port_is_refused_before_any_request(monkeypatch):
    monkeypatch.setattr(media, "_cdn_opener",
                        lambda: pytest.fail("端口不在放行范围内却发了请求"))
    assert media.fetch_cdn_bytes("http://vweixinf.tc.qq.com:22/x", "0" * 32) \
        == (None, "refused")


# ---------------------------------------------------------------- 第十轮补充：--extras / 朋友圈端口 / 跳库文案

def _seed_extras(n: int = 2) -> None:
    cm = "b" * 32
    with store.open() as con:
        store.upsert_extras(con, [
            (f"{acct}|{cm}|message_0.db|{i}|{T0 + i}", 48, b"zlib-xml")
            for acct in P_ACCTS for i in range(1, n + 1)])
        con.commit()


def _extras_count() -> int:
    with store.open() as con:
        return con.execute(f"SELECT count(*) FROM {store.EXTRAS_TABLE}").fetchone()[0]


def test_extras_is_a_named_scope_that_deletes_only_its_table(phome, capsys):
    _seed_parts()
    _seed_extras()
    assert "extras" in {a.scope for a in purge.artifacts()}
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--extras"])
    out = capsys.readouterr().out
    assert ei.value.code == 0 and "  extras " in out and "4 行" in out, out
    assert _extras_count() == 4
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--extras", "--yes"])
    out = capsys.readouterr().out
    assert ei.value.code == 0 and "❌" not in out, out
    assert _extras_count() == 0
    assert _parts_count() == 4, "--extras 不许碰 msg_parts"


def test_parts_and_extras_table_names_come_from_store():
    tables = {a.scope: a.table for a in purge.known_artifacts() if a.kind == "table"}
    assert tables == {"parts": store.PARTS_TABLE, "extras": store.EXTRAS_TABLE}


@pytest.mark.parametrize("url,ok", [
    ("https://shmmsns.qpic.cn/x", True),
    ("https://shmmsns.qpic.cn:443/x", True),
    ("https://shmmsns.qpic.cn:80/x", True),
    ("https://shmmsns.qpic.cn:22/x", False),
    ("https://shmmsns.qpic.cn:99999/x", False),
    ("https://shmmsns.qpic.cn:abc/x", False),
])
def test_sns_allowlist_constrains_the_port(url, ok):
    from agent_wechat import sns_media
    assert sns_media.https_allowed(url) is ok


def test_skipped_shard_degradation_says_what_happened(env, tmp_path, monkeypatch):
    root = _tree_copy(env, tmp_path, monkeypatch)
    _shard(root, "message_1.db").write_bytes(os.urandom(8192))
    res = export.run_export(ACCT, full=True)
    effects = [d.effect for d in usecases.degradations_of(res.drift, res.source_notes)]
    assert ("message/message_1.db 读不出来，已跳过该库，本轮其余库照常导出；下轮会重试"
            in effects), effects
    assert not any("消息读取不可用" in e for e in effects), effects
