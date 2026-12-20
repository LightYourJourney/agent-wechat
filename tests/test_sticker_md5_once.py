"""贴纸 CDN 取件：同一个 md5 一次导出只取一次件（TOOLS §9 / USAGE 的口径）。

此前本轮去重按 `(会话, 月, md5)`：同一个贴纸在三个月里各发过一次，就明文请求三次。
现在按 md5 记下第一次的结局：成功的后续月份从那份产物复制（本地读写，不联网），
失败 / 拒取的按同样的结局计数、不再请求。
"""
from __future__ import annotations

import datetime

from agent_wechat import media, messages, store
from test_media import make_tree
from helpers import acct_root

MD5 = "d0f46ed3" + "0" * 24
GIF = b"GIF89a" + bytes(32)
MONTHS = [(2026, 7), (2026, 8), (2026, 9)]


def _three_months_index(account: str, chats=("wxid_x",)):
    con = store.connect()
    rows = []
    for chat in chats:
        cm = messages.md5_of(chat)
        for i, (y, m) in enumerate(MONTHS):
            rows.append(messages.make_row(
                account=account, chat_md5=cm, chat_id=chat, shard="message_0.db",
                local_id=7 + i, ts=int(datetime.datetime(y, m, 15, 12, 0).timestamp()),
                msg_type=messages.TYPE_STICKER, sender_id=chat, sender_name=None, is_self=0,
                content=messages.sticker_display(MD5, None), media_hint="[sticker]"))
    store.upsert_batch(con, rows)
    store.upsert_media_refs(con, [(r["msg_key"], "sticker", MD5, None) for r in rows])
    con.commit()
    return con


def _stub(monkeypatch, chats, result):
    urls = {(messages.md5_of(c), "message_0.db", 7 + i): ("http://wxapp.tc.qq.com/x", MD5)
            for c in chats for i in range(len(MONTHS))}
    monkeypatch.setattr(media, "sticker_cdn_urls", lambda acct, items, **k: (urls, None))
    fetched: list[str] = []
    monkeypatch.setattr(media, "fetch_cdn_bytes",
                        lambda url, expect, **k: fetched.append(url) or result)
    return fetched


def _export(account, tmp_path, chats):
    con = _three_months_index(account, chats)
    try:
        return media.export_media(account, list(chats), kinds=["sticker"],
                                  out_dir=tmp_path / "media", con=con, with_cdn=True)
    finally:
        con.close()


def test_same_md5_across_three_months_is_fetched_once(tmp_path, monkeypatch):
    _, account = make_tree(tmp_path, monkeypatch)
    fetched = _stub(monkeypatch, ["wxid_x"], (GIF, media.FETCH_OK))
    rep = _export(account, tmp_path, ["wxid_x"])
    assert len(fetched) == 1, f"同一个 md5 取了 {len(fetched)} 次件"
    cm = messages.md5_of("wxid_x")
    for y, m in MONTHS:
        p = acct_root(tmp_path / "media", account) / cm / "sticker" / f"{y:04d}-{m:02d}" / f"{MD5}.gif"
        assert p.read_bytes() == GIF, p
    assert rep.sticker.ok == 3 and rep.sticker.failed == 0


def test_same_md5_across_chats_is_fetched_once(tmp_path, monkeypatch):
    _, account = make_tree(tmp_path, monkeypatch)
    chats = ["wxid_x", "wxid_y"]
    fetched = _stub(monkeypatch, chats, (GIF, media.FETCH_OK))
    rep = _export(account, tmp_path, chats)
    assert len(fetched) == 1
    assert rep.sticker.ok == 6


def test_failed_md5_is_not_retried_in_later_months(tmp_path, monkeypatch):
    _, account = make_tree(tmp_path, monkeypatch)
    fetched = _stub(monkeypatch, ["wxid_x"], (None, media.FETCH_FAILED))
    rep = _export(account, tmp_path, ["wxid_x"])
    assert len(fetched) == 1
    assert rep.sticker.failed == 3 and rep.sticker.ok == 0


def test_refused_md5_counts_missing_without_requests(tmp_path, monkeypatch):
    _, account = make_tree(tmp_path, monkeypatch)
    fetched = _stub(monkeypatch, ["wxid_x"], (None, media.FETCH_REFUSED))
    rep = _export(account, tmp_path, ["wxid_x"])
    assert len(fetched) == 1
    assert rep.sticker.missing == 3


def test_kept_old_wxgf_is_not_copied_over_later_months(tmp_path, monkeypatch):
    """有 ffmpeg 但这次 wxgf 又没转成：第一个（会话, 月）已有旧 .wxgf → 记 skipped、不重写、
    不占 limit。同 md5 的后来者此前却把那份 .wxgf 复制过来、记 ok、占 limit，还重写了它们
    自己已有的 .wxgf。按同一约定，后来者已有 .wxgf 的也记 skipped；没有的才复制、记 ok。"""
    from test_media import WXGF_BLOB
    _, account = make_tree(tmp_path, monkeypatch)
    fetched = _stub(monkeypatch, ["wxid_x"], (WXGF_BLOB, media.FETCH_OK))
    monkeypatch.setattr(media, "_find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(media, "_wxgf_to_jpeg", lambda data, dest: False)
    cm = messages.md5_of("wxid_x")
    mon_dir = [acct_root(tmp_path / "media", account) / cm / "sticker" / f"{y:04d}-{m:02d}" for y, m in MONTHS]
    olds = {}
    for d in mon_dir[:2]:                       # 前两个月已有旧容器，第三个月没有
        d.mkdir(parents=True)
        olds[d] = WXGF_BLOB + d.name.encode()   # 各自内容不同，才看得出被重写
        (d / f"{MD5}.wxgf").write_bytes(olds[d])
    rep = _export(account, tmp_path, ["wxid_x"])
    assert len(fetched) == 1
    assert (rep.sticker.skipped, rep.sticker.ok) == (2, 1), rep.sticker
    for d, old in olds.items():
        assert (d / f"{MD5}.wxgf").read_bytes() == old, f"{d.name} 的旧 .wxgf 被重写了"
    assert (mon_dir[2] / f"{MD5}.wxgf").exists()          # 没有的照旧从那份复制
