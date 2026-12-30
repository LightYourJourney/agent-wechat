"""撤回 = 微信把**同一行**就地改成系统消息（10000 / 10002），`msg_key` 不变。

不变量：撤回之后的库 = 撤回之后才第一次导入的库——`msg_parts`（连带辅助检索文本）、
`msg_extras`、`media_refs` 都不留；存量（类型已改、旁表还在）在自愈之前读取侧也不给出来。

合成加密库 + 合成索引库；不碰真实数据目录（conftest 的隔离闸）。
"""
from __future__ import annotations

import html
import pathlib

import pytest

from agent_wechat import export, keys, messages, private, search, store, usecases

from test_reader_export_pipeline import PW, T0, build_shard, enc_db, md5

ACCT = "wxid_testacct01_ab12"
SELF = "wxid_testacct01"
FRIEND = "wxid_friend01"
SHARD = "message_0.db"
REVOKE_TEXT = "对方撤回了一条消息"

# local_id → 撤回前原文里的独有字样
SECRET = {1: "引用原文甲乙丙", 2: "转发内容丁戊己", 3: "地点名称庚辛壬", 4: "链接标题癸子丑",
          5: "图片无正文", 6: "视频无正文"}
KEPT = "没撤回的引用原文寅卯辰"
IMG_MD5, VID_MD5 = "a" * 32, "b" * 32


def _quote(title: str, quoted: str) -> str:
    return (f'<msg><appmsg><title>{title}</title><type>57</type><refermsg><type>1</type>'
            f'<displayname>张三</displayname><content>{quoted}</content></refermsg></appmsg></msg>')


def _forward(text: str) -> str:
    record = (f'<recordinfo><datalist count="1"><dataitem datatype="1"><datadesc>{text}</datadesc>'
              '</dataitem></datalist></recordinfo>')
    return (f'<msg><appmsg><title>聊天记录</title><type>19</type>'
            f'<recorditem>{html.escape(record)}</recorditem></appmsg></msg>')


def _rows() -> list[tuple]:
    link = (f'<msg><appmsg><title>{SECRET[4]}</title><type>5</type>'
            '<url>https://example.invalid/a</url></appmsg></msg>')
    loc = f'<msg><location x="1" y="2" label="{SECRET[3]}" poiname="{SECRET[3]}" /></msg>'
    return [
        (1, 49, 1, T0 + 1, _quote("好的", SECRET[1]), 0),
        (2, 49, 1, T0 + 2, _forward(SECRET[2]), 0),
        (3, 48, 1, T0 + 3, loc, 0),
        (4, 49, 1, T0 + 4, link, 0),
        (5, 3, 1, T0 + 5, "<msg><img/></msg>", 0, IMG_MD5.encode()),
        (6, 43, 1, T0 + 6, "<msg><videomsg/></msg>", 0, VID_MD5.encode()),
        (7, 49, 1, T0 + 7, _quote("收到", KEPT), 0),
    ]


def _revoked_rows() -> list[tuple]:
    return [r if r[0] == 7 else (r[0], 10000, r[2], r[3], REVOKE_TEXT, 0) for r in _rows()]


def _key(local_id: int) -> str:
    return messages.row_key(ACCT, md5(FRIEND), SHARD, local_id, T0 + local_id)


REVOKED = [_key(i) for i in range(1, 7)]
ALL = [_key(i) for i in range(1, 8)]


def _write_shard(wx, rows):
    build_shard(wx, ACCT, SHARD, {FRIEND: rows}, [FRIEND, SELF])


@pytest.fixture()
def wx(tmp_path, monkeypatch):
    root = tmp_path / "xwechat_files"
    ds = root / ACCT / "db_storage"
    enc_db(ds / "session" / "session.db", {
        "SessionTable": ("CREATE TABLE SessionTable (username TEXT)", [(FRIEND,)])})
    enc_db(ds / "contact" / "contact.db", {
        "name2id": ("CREATE TABLE name2id (username TEXT)", [(FRIEND,)]),
        "contact": ("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
                    "nick_name TEXT, delete_flag INTEGER)", [(FRIEND, None, "张三", "zc", None)]),
        "chat_room": ("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, "
                      "owner TEXT, ext_buffer BLOB)", [])})
    _write_shard(root, _rows())
    home = tmp_path / "home"
    home.mkdir(mode=0o700, exist_ok=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(keys, "CACHE_FILE", home / "passphrase.json")
    keys.save_cached_hex(SELF, PW.encode().hex())
    assert export.run_export(ACCT).rows == 7
    usecases.msgextra_rebuild(account=ACCT)
    return root


def _side_keys(con) -> dict[str, set[str]]:
    return {t: {r[0] for r in con.execute(f"SELECT msg_key FROM {t}")}
            for t in ("msg_parts", "msg_extras", "media_refs", store.AUX_TABLE)}


FULL_SIDE = {"msg_parts": {_key(i) for i in (1, 2, 4, 7)}, "msg_extras": {_key(3)},
             "media_refs": {_key(5), _key(6)},
             store.AUX_TABLE: {_key(i) for i in (1, 2, 7)}}
CLEAN_SIDE = {"msg_parts": {_key(7)}, "msg_extras": set(), "media_refs": set(),
              store.AUX_TABLE: {_key(7)}}


def _hits(query: str) -> list[str]:
    return [h["msg_key"] for h in search.search(query, account=ACCT)["hits"]]


def _export_text(tmp_path) -> list[str]:
    res = usecases.chat_export(FRIEND, out_dir=str(tmp_path / "out"), account=ACCT)
    assert len(res.files) == 2
    return [pathlib.Path(f).read_text(encoding="utf-8") for f in res.files]


def _assert_read_side_is_clean(tmp_path) -> None:
    for i in (1, 2):
        assert _hits(SECRET[i]) == [], SECRET[i]
    assert _hits(KEPT) == [_key(7)]
    res = usecases.message_parts(FRIEND, keys=ALL, account=ACCT)
    assert [p.msg_key for p in res.parts] == [_key(7)] and res.extras == ()
    assert res.unanswered == tuple(REVOKED) and res.not_backfilled == ()
    with store.open() as con:
        assert set(store.msg_parts_by_keys(con, ALL)) == {_key(7)}
        assert store.extras_by_keys(con, ALL) == {}
        for kind in ("image", "video"):
            assert store.media_refs_by_chat(con, ACCT, [FRIEND], kind=kind) == {}, kind
    for text in _export_text(tmp_path):
        assert text.count(REVOKE_TEXT) == 6 and KEPT in text
        for secret in (SECRET[1], SECRET[2], SECRET[3], SECRET[4]):
            assert secret not in text, secret


def test_before_the_revoke_everything_is_there(wx, tmp_path):
    """下面各条「不再有」的正对照。"""
    with store.open() as con:
        assert _side_keys(con) == FULL_SIDE
        assert set(store.extras_by_keys(con, ALL)) == {_key(3)}
        for kind in ("image", "video"):
            assert store.media_refs_by_chat(con, ACCT, [FRIEND], kind=kind), kind
    for i in (1, 2):
        assert _hits(SECRET[i]) == [_key(i)]
    res = usecases.message_parts(FRIEND, keys=ALL, account=ACCT)
    assert [p.msg_key for p in res.parts] == [_key(i) for i in (1, 2, 4, 7)]
    for text in _export_text(tmp_path):
        assert REVOKE_TEXT not in text
        for secret in (SECRET[1], SECRET[2], SECRET[3], SECRET[4], KEPT):
            assert secret in text, secret


def test_revoke_drops_every_side_row(wx, tmp_path):
    _write_shard(wx, _revoked_rows())
    export.run_export(ACCT)                       # 旧行的改写由历史回看读到
    with store.open() as con:
        assert _side_keys(con) == CLEAN_SIDE
    _assert_read_side_is_clean(tmp_path)


def _make_stock(con) -> None:
    """存量形态：消息行已是系统消息，旁表原样还在。"""
    con.executemany(
        "UPDATE messages SET msg_type = 10000, content = ?, media_hint = NULL WHERE msg_key = ?",
        [(REVOKE_TEXT, k) for k in REVOKED])
    con.commit()


def test_stock_rows_are_hidden_on_read_and_cleaned_by_a_full_export(wx, tmp_path):
    _write_shard(wx, _revoked_rows())
    with store.open() as con:
        _make_stock(con)
        assert _side_keys(con) == FULL_SIDE
    _assert_read_side_is_clean(tmp_path)
    export.run_export(ACCT, full=True)            # 消息行一字未变，旁表照样要清
    with store.open() as con:
        assert _side_keys(con) == CLEAN_SIDE


def test_side_rows_without_a_message_row_are_still_answered(wx):
    """只跑过回填命令的索引：`messages` 里没有这一行，不能当成撤回。"""
    with store.open() as con:
        con.execute("DELETE FROM messages")
        con.commit()
        assert set(store.msg_parts_by_keys(con, ALL)) == FULL_SIDE["msg_parts"]
        assert set(store.extras_by_keys(con, ALL)) == {_key(3)}


def test_a_blocked_degraded_reread_keeps_the_side_rows(wx):
    """退化会话名的来行不写库（库里仍是原类型），旁表也就不该动。"""
    degraded = messages.make_row(
        account=ACCT, chat_md5=md5(FRIEND), chat_id=messages.degraded_chat_id(md5(FRIEND)),
        shard=SHARD, local_id=1, ts=T0 + 1, msg_type=10000, sender_id=None, sender_name=None,
        is_self=0, content=REVOKE_TEXT, media_hint=None)
    with store.open() as con:
        store.upsert_batch(con, [degraded])
        assert _key(1) in _side_keys(con)["msg_parts"]


def test_a_batch_without_system_messages_issues_no_side_delete(wx):
    seen: list[str] = []
    row = messages.make_row(
        account=ACCT, chat_md5=md5(FRIEND), chat_id=FRIEND, shard=SHARD, local_id=9, ts=T0 + 9,
        msg_type=1, sender_id=None, sender_name=None, is_self=0, content="普通文本", media_hint=None)
    with store.open() as con:
        con.set_trace_callback(seen.append)
        store.upsert_batch(con, [row])
        assert any("INSERT INTO messages" in s for s in seen)          # 追踪确实接上了
        assert not any(s.startswith("DELETE FROM") for s in seen)


def test_revoked_image_is_no_longer_counted_by_media_export(wx, tmp_path):
    """图片引用删掉之后，导出不再把它算成「本机缺失」，状态也只剩 `none`。"""
    out = str(tmp_path / "media-out")

    def missing() -> int:
        return usecases.media_export(FRIEND, kinds=["image"], out_dir=out,
                                     account=ACCT).report.image.missing

    def state() -> str:
        res = usecases.message_media(FRIEND, keys=[_key(5)], account=ACCT)
        return res.states[0].status

    assert missing() == 1 and state() == "gone"
    _write_shard(wx, _revoked_rows())
    export.run_export(ACCT)
    assert missing() == 0 and state() == "none"
