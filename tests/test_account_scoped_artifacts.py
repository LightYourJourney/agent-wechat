"""01-B / 01-C（ADR-0004）：导出产物按账号分目录；`purge --chat` 的账号范围。

复现的缺陷：同一台机器上两个账号里有同一个联系人时，`chat_md5` 相同，旧布局
`{out}/{chat_md5}/…` 与 `moments/…` 让后导出的账号覆盖前一个账号的 HTML / MD / 媒体 / 朋友圈页，
`purge --chat --account A` 还会连账号 B 的导出物一起删。全部用合成数据。
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import sqlite3

import pytest

from agent_wechat import (artifacts, errors, keys, media, messages, private, purge, store,
                          usecases)
from test_media import FAKE_XOR, build_v2_dat, jpeg_like, make_tree
from test_reader_export_pipeline import PW, enc_db

A = "wxid" + "_aaaaaa01_ab12"      # 拼接：不让夹具账号名以字面量形态入库（security/README）
B = "wxid" + "_bbbbbb02_cd34"
FRIEND = "wxid_friend01"
FRIEND_MD5 = messages.chat_md5(FRIEND)

_MSG_SQL = ("INSERT INTO messages (msg_key, account, chat_md5, chat_id, shard, local_id,"
            " ts, msg_type, is_self, content, exported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)")


def _contacts(wx: pathlib.Path, account: str, chat: str = FRIEND) -> None:
    enc_db(wx / account / "db_storage" / "contact" / "contact.db", {
        "name2id": ("CREATE TABLE name2id (username TEXT)", [(chat,)]),
        "contact": ("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
                    "nick_name TEXT, delete_flag INTEGER)", [(chat, None, "老友", None, None)]),
        "chat_room": ("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, "
                      "owner TEXT, ext_buffer BLOB)", [])})
    keys.save_cached_hex(private.bare_wxid(account), PW.encode().hex())


@pytest.fixture()
def two(tmp_path, monkeypatch):
    """两个账号（合成 contact.db 里都有 FRIEND）+ 索引库 + 数据目录。"""
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(keys, "CACHE_FILE", home / "passphrase.json")
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    wx = tmp_path / "xwechat_files"
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    for acct in (A, B):
        _contacts(wx, acct)
    con = store.connect(home / "index.db")
    yield con
    con.close()


def _seed(con, account: str, texts: list[str]) -> None:
    con.executemany(_MSG_SQL, [
        (messages.row_key(account, FRIEND_MD5, "message_0.db", i, 100 + i), account,
         FRIEND_MD5, FRIEND, "message_0.db", i, 100 + i, 1, 0, t, 0)
        for i, t in enumerate(texts, 1)])
    con.commit()


def _read(res, suffix: str) -> str:
    return pathlib.Path(next(f for f in res.files if f.endswith(suffix))).read_text("utf-8")


# ---------------- 命名空间本身 ----------------

def test_namespace_is_stable_safe_and_does_not_leak_the_account():
    ns_a, ns_b = artifacts.account_namespace(A), artifacts.account_namespace(B)
    assert ns_a == artifacts.account_namespace(A) != ns_b
    assert artifacts.is_namespace_dir(ns_a)
    assert "wxid" not in ns_a and A not in ns_a and "/" not in ns_a
    # 与旧布局的会话目录名（全小写 hex）在名字上永不混淆
    from agent_wechat import chat_index
    assert not chat_index.is_chat_dir(ns_a)
    with pytest.raises(errors.MediaOutputError):
        artifacts.account_namespace("")


# ---------------- 会话 HTML / MD（01-B ①②）----------------

def test_chat_export_of_the_same_contact_in_two_accounts_does_not_overwrite(two, tmp_path):
    out = tmp_path / "out"
    _seed(two, A, ["A 账号的正文"])
    _seed(two, B, ["B 账号的正文", "B 的第二条"])
    ra = usecases.chat_export(FRIEND, out_dir=str(out), account=A)
    a_html, a_md = _read(ra, ".html"), _read(ra, ".md")
    snap = {f: pathlib.Path(f).read_bytes() for f in ra.files}
    rb = usecases.chat_export(FRIEND, out_dir=str(out), account=B)
    assert not set(ra.files) & set(rb.files), "两个账号写到了同一个文件"
    for f, data in snap.items():                       # 第二次导出没有动 A 的文件
        assert pathlib.Path(f).read_bytes() == data
    assert "A 账号的正文" in a_html and "B 账号的正文" not in a_html
    assert "A 账号的正文" in a_md and "B 账号的正文" not in a_md
    assert "B 账号的正文" in _read(rb, ".html") and "A 账号的正文" not in _read(rb, ".html")
    assert not (out / FRIEND_MD5).exists(), "不应再写旧布局的共享目录"


def test_interleaved_formats_stay_inside_their_own_account(two, tmp_path):
    out = tmp_path / "out"
    _seed(two, A, ["只属于A"])
    _seed(two, B, ["只属于B"])
    usecases.chat_export(FRIEND, out_dir=str(out), account=A, formats=("html",))
    usecases.chat_export(FRIEND, out_dir=str(out), account=B, formats=("md",))
    usecases.chat_export(FRIEND, out_dir=str(out), account=A, formats=("md",))
    usecases.chat_export(FRIEND, out_dir=str(out), account=B, formats=("html",))
    for acct, mine, other in ((A, "只属于A", "只属于B"), (B, "只属于B", "只属于A")):
        d = artifacts.chat_dir(out, acct, FRIEND_MD5) / "chat"
        for name in ("index.html", "index.md"):
            text = (d / name).read_text("utf-8")
            assert mine in text and other not in text, f"{acct}/{name} 被另一账号污染"


# ---------------- 会话总目录（01-B ⑤）----------------

def test_chat_index_is_per_account_and_does_not_mix_accounts(two, tmp_path):
    out = tmp_path / "out"
    _seed(two, A, ["a1", "a2"])
    _seed(two, B, ["b1", "b2", "b3"])
    usecases.chat_export(FRIEND, out_dir=str(out), account=A)
    usecases.chat_export(FRIEND, out_dir=str(out), account=B)
    ia = usecases.chat_index(out_dir=str(out), account=A)
    ib = usecases.chat_index(out_dir=str(out), account=B)
    assert ia.file != ib.file
    assert pathlib.Path(ia.file) == artifacts.index_page(out, A)
    assert pathlib.Path(ib.file) == artifacts.index_page(out, B)
    assert "2 条" in pathlib.Path(ia.file).read_text("utf-8")
    assert "3 条" in pathlib.Path(ib.file).read_text("utf-8")
    assert ia.chats == ib.chats == 1


# ---------------- 媒体：状态查询 + 导出（01-B ③④）----------------

def _seed_image(con, account: str, ts: int = 100, fk: str = "f" * 32) -> str:
    key = messages.row_key(account, FRIEND_MD5, "message_0.db", 1, ts)
    con.execute(_MSG_SQL, (key, account, FRIEND_MD5, FRIEND, "message_0.db", 1, ts,
                           messages.TYPE_IMAGE, 0, "[图片]", 0))
    store.upsert_media_refs(con, [(key, "image", fk, fk)])
    con.commit()
    return key


def test_media_status_only_sees_the_asking_accounts_exports(two, tmp_path):
    out = tmp_path / "out"
    ka, kb = _seed_image(two, A), _seed_image(two, B)
    f = (artifacts.chat_dir(out, A, FRIEND_MD5) / "image" / media.month_of(100)
         / f"{'f' * 32}.jpg")
    f.parent.mkdir(parents=True)
    f.write_bytes(b"\xff\xd8\xffA-owned")
    ra = usecases.message_media(FRIEND, keys=[ka], out_dir=str(out), account=A)
    rb = usecases.message_media(FRIEND, keys=[kb], out_dir=str(out), account=B)
    assert ra.states[0].status == "exported" and ra.states[0].path == str(f.resolve())
    assert rb.states[0].status != "exported", "B 的状态被 A 的产物冒充成已导出"


def test_exported_path_is_account_scoped(tmp_path):
    out = tmp_path / "out"
    f = (artifacts.chat_dir(out, A, FRIEND_MD5) / "voice" / media.month_of(100) / "100_7.wav")
    f.parent.mkdir(parents=True)
    f.write_bytes(b"RIFF")
    assert media.exported_path(out, account=A, chat_md5=FRIEND_MD5, kind="voice", ts=100,
                               local_id=7) == f
    assert media.exported_path(out, account=B, chat_md5=FRIEND_MD5, kind="voice", ts=100,
                               local_id=7) is None


def _add_images(account: str, chat: str, name: str, size: int) -> str:
    """给 `account` 在 `chat` 下放一张可解密的图（与 test_media.make_media_tree 同形）。"""
    cm = hashlib.md5(chat.encode()).hexdigest()
    aes = hashlib.md5(("999999" + private.bare_wxid(account)).encode()).hexdigest()[:16].encode()
    base = private.XWECHAT_FILES / account / "msg/attach" / cm
    sdir = base / "2026-03" / "Img"
    sdir.mkdir(parents=True)
    for i in range(3):
        (sdir / f"sam{i}.dat").write_bytes(
            build_v2_dat(jpeg_like(64), b"\x33" * 8 + b"\xff\xd9", aes, FAKE_XOR))
    img = base / "2026-09" / "Img"
    img.mkdir(parents=True)
    (img / f"{name}.dat").write_bytes(
        build_v2_dat(jpeg_like(size), b"\x11" * 50 + b"\xff\xd9", aes, FAKE_XOR))
    return cm


def test_media_export_of_two_accounts_writes_separate_files(tmp_path, monkeypatch):
    root, _ = make_tree(tmp_path, monkeypatch)
    (private.CONTAINER / "app_data/net/kvcomm/key_999999_1_2_3_4_5_input.statistic").write_bytes(b"")
    monkeypatch.setattr(media, "_find_ffmpeg", lambda: None)
    chat = "chatA@chatroom"
    cm = _add_images(A, chat, "beef", 1024)
    _add_images(B, chat, "beef", 2048)             # 同会话、同文件名、不同内容
    out = root / "home" / "media"
    ra = media.export_media(A, [chat], kinds=["image"], months=["2026-09"], out_dir=out)
    fa = next((artifacts.chat_dir(out, A, cm) / "image" / "2026-09").glob("beef.*"))
    a_bytes = fa.read_bytes()
    rb = media.export_media(B, [chat], kinds=["image"], months=["2026-09"], out_dir=out)
    fb = next((artifacts.chat_dir(out, B, cm) / "image" / "2026-09").glob("beef.*"))
    assert ra.image.ok == 1 and rb.image.ok == 1, "B 的图被当成「A 已导出」跳过了"
    assert fa != fb and fa.read_bytes() == a_bytes != fb.read_bytes()
    assert not artifacts.legacy_chat_dir(out, cm).exists(), "不应再写旧布局的共享目录"
    assert media.exported_path(out, account=A, chat_md5=cm, kind="image", ts=1789046525,
                               file_key="beef") in (fa, None)


# ---------------- 朋友圈（01-B ⑥）----------------

def test_moments_export_of_two_accounts_does_not_overwrite(tmp_path, monkeypatch):
    from moments_fixtures import build_env
    from test_moments_usecases import XML
    home = build_env(tmp_path, monkeypatch, XML)
    from moments_fixtures import ACCT as M_A
    m_b = "wxid" + "_testacct09_cd34"
    d = private.XWECHAT_FILES / m_b / "db_storage" / "sns"
    d.mkdir(parents=True)
    con = sqlite3.connect(d / "sns.db")
    con.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT,"
                " content TEXT, pack_info_buf TEXT)")
    con.execute("INSERT INTO SnsTimeLine(tid, user_name, content) VALUES (1,'u',?)",
                (XML.replace("正文", "账号B的动态"),))
    con.commit()
    con.close()
    pw = json.loads((home / "passphrase.json").read_text())
    pw["accounts"]["wxid" + "_testacct09"] = {"passphrase_hex": "bb" * 32, "captured_at": 0}
    (home / "passphrase.json").write_text(json.dumps(pw))
    out = tmp_path / "mout"
    ra = usecases.moments_export(account=M_A, out_dir=str(out))
    a_page = pathlib.Path(ra.out_dir) / "index.html"
    a_bytes = a_page.read_bytes()
    rb = usecases.moments_export(account=m_b, out_dir=str(out))
    b_page = pathlib.Path(rb.out_dir) / "index.html"
    assert a_page != b_page and a_page.read_bytes() == a_bytes, "朋友圈页被另一账号覆盖"
    assert "账号B的动态" in b_page.read_text("utf-8") and "账号B的动态" not in a_bytes.decode()
    assert pathlib.Path(ra.out_dir) == artifacts.account_root(out, M_A)
    assert not (out / "index.html").exists()


# ---------------- 旧布局：不猜归属、不碰、要提示 ----------------

def test_legacy_dir_is_not_read_not_modified_and_is_announced(two, tmp_path):
    out = tmp_path / "out"
    ka = _seed_image(two, A)
    legacy = out / FRIEND_MD5 / "image" / media.month_of(100) / f"{'f' * 32}.jpg"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"\xff\xd8\xffLEGACY")
    res = usecases.message_media(FRIEND, keys=[ka], out_dir=str(out), account=A)
    assert res.states[0].status != "exported", "旧布局的文件被猜成了 A 的产物"
    assert any("旧版" in d.effect for d in res.degraded), "发现旧目录必须提示"
    _seed(two, A, ["导出一次"])
    usecases.chat_export(FRIEND, out_dir=str(out), account=A)
    assert legacy.read_bytes() == b"\xff\xd8\xffLEGACY", "旧产物被改动"
    assert sorted(p.name for p in (out / FRIEND_MD5).iterdir()) == ["image"], "旧目录里被写入了东西"


# ---------------- 01-C：purge --chat 的账号范围 ----------------

def _purge_seed(two, tmp_path):
    out = pathlib.Path(private.HOME_DIR) / "media"
    _seed(two, A, ["a1"])
    _seed(two, B, ["b1"])
    for acct in (A, B):
        d = artifacts.chat_dir(out, acct, FRIEND_MD5) / "chat"
        d.mkdir(parents=True)
        (d / "index.html").write_text(f"{acct} 的明文")
    legacy = out / FRIEND_MD5 / "chat"
    legacy.mkdir(parents=True)
    (legacy / "index.html").write_text("旧布局，归属不明")
    return out


def test_purge_chat_targets_default_to_the_selected_account_only(two, tmp_path):
    _purge_seed(two, tmp_path)
    assert [t["account"] for t in usecases.purge_chat_targets(FRIEND, account=A)] == [A]
    assert [t["account"] for t in usecases.purge_chat_targets(FRIEND, account=B)] == [B]
    both = usecases.purge_chat_targets(FRIEND, account=A, all_accounts=True)
    assert sorted(t["account"] for t in both) == sorted([A, B])


def test_single_account_purge_leaves_other_accounts_and_legacy_alone(two, tmp_path):
    out = _purge_seed(two, tmp_path)
    targets = usecases.purge_chat_targets(FRIEND, account=A)
    plan = purge.plan_chat(targets)
    assert [e.account for e in plan.entries] == [A]
    assert plan.entries[0].export_dir == artifacts.chat_dir(out, A, FRIEND_MD5)
    assert plan.legacy_dirs == (out / FRIEND_MD5,), "旧布局目录要在计划里单列（未纳入）"
    purge.execute_chat(plan)
    res = purge.verify_chat(plan)
    assert not artifacts.chat_dir(out, A, FRIEND_MD5).exists()
    assert (artifacts.chat_dir(out, B, FRIEND_MD5) / "chat" / "index.html").exists()
    assert (out / FRIEND_MD5 / "chat" / "index.html").exists(), "归属不明的旧目录不许被静默删除"
    assert not res.export_dirs and res.tombstone_ok
    with store.open() as con:       # 账号 B 的行与墓碑原样
        assert con.execute("SELECT count(*) FROM messages WHERE account=?", (B,)).fetchone()[0] == 1
        assert con.execute("SELECT count(*) FROM messages WHERE account=?", (A,)).fetchone()[0] == 0


def test_all_accounts_purge_covers_every_account_and_legacy(two, tmp_path):
    out = _purge_seed(two, tmp_path)
    targets = usecases.purge_chat_targets(FRIEND, account=A, all_accounts=True)
    plan = purge.plan_chat(targets, include_legacy=True)
    assert sorted(e.account for e in plan.entries) == sorted([A, B])
    purge.execute_chat(plan)
    res = purge.verify_chat(plan)
    assert not res.export_dirs and not res.leftover
    for acct in (A, B):
        assert not artifacts.chat_dir(out, acct, FRIEND_MD5).exists()
    assert not (out / FRIEND_MD5).exists()


def test_dry_run_plan_equals_the_executed_plan(two, tmp_path):
    """dry-run 与 execute 共用同一个 `purge_chat_targets` → `plan_chat`：账号范围与目录一致。"""
    _purge_seed(two, tmp_path)
    t1 = usecases.purge_chat_targets(FRIEND, account=A)
    t2 = usecases.purge_chat_targets(FRIEND, account=A)
    assert purge.plan_chat(t1) == purge.plan_chat(t2)


def test_undo_only_releases_the_selected_account(two, tmp_path):
    _purge_seed(two, tmp_path)
    purge.execute_chat(purge.plan_chat(usecases.purge_chat_targets(
        FRIEND, account=A, all_accounts=True)))
    only_a = usecases.purge_chat_targets(FRIEND, account=A)
    assert [t["account"] for t in only_a] == [A]
    per = purge.undo_chat(only_a, apply=True)
    assert [(e.account, e.count) for e in per] == [(A, 1)]
    from agent_wechat import exclusions
    with exclusions.standalone(store.DB_PATH, readonly=True) as con:
        assert exclusions.count_chat(con, A, FRIEND_MD5) == 0
        assert exclusions.count_chat(con, B, FRIEND_MD5) == 1, "B 的墓碑被一并撤销了"


# ---------------- 01-C：CLI 层的范围可见性 ----------------

def test_cli_all_accounts_only_goes_with_chat(two, capsys):
    from agent_wechat import cli
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--media", "--all-accounts"])
    assert ei.value.code == 2


def test_cli_dry_run_names_the_scope_and_the_untouched_accounts_and_legacy(two, tmp_path, capsys):
    from agent_wechat import cli
    out = _purge_seed(two, tmp_path)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "老友", "--account", A])
    assert ei.value.code == 0
    text = capsys.readouterr().out
    assert f"账号范围：仅 {A}" in text
    assert B in text and "不在本次范围内" in text and "--all-accounts" in text
    assert str(out / FRIEND_MD5) in text and "归属账号不明" in text
    assert artifacts.chat_dir(out, B, FRIEND_MD5).exists(), "dry-run 不删任何东西"


def test_cli_yes_single_account_then_verify_prints_legacy_as_info_not_failure(two, tmp_path, capsys):
    from agent_wechat import cli
    out = _purge_seed(two, tmp_path)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "老友", "--account", A, "--yes"])
    assert ei.value.code == 0, "未纳入的旧布局目录不算残留失败"
    text = capsys.readouterr().out
    assert "旧布局目录未动" in text
    assert (out / FRIEND_MD5).exists() and artifacts.chat_dir(out, B, FRIEND_MD5).exists()
    assert not artifacts.chat_dir(out, A, FRIEND_MD5).exists()


def test_chat_index_and_moments_announce_legacy_and_never_touch_it(two, tmp_path):
    out = tmp_path / "out"
    _seed(two, A, ["正文"])
    usecases.chat_export(FRIEND, out_dir=str(out), account=A)
    legacy_page = out / "index.html"
    legacy_page.write_text("旧总目录页", encoding="utf-8")
    res = usecases.chat_index(out_dir=str(out), account=A)
    assert any("旧版" in d.effect for d in res.degraded)
    assert legacy_page.read_text("utf-8") == "旧总目录页", "旧总目录页被改写了"
    assert pathlib.Path(res.file) == artifacts.index_page(out, A)
    assert artifacts.legacy_moments_notice(tmp_path / "nomoments", A) is None
    mroot = tmp_path / "moments"
    mroot.mkdir()
    (mroot / "index.html").write_text("旧朋友圈", encoding="utf-8")
    note = artifacts.legacy_moments_notice(mroot, A)
    assert note and artifacts.account_namespace(A) in note and str(tmp_path) not in note
