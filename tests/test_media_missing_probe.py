"""`image.missing` 的批量探测（`media._ImageProbe`）：结论必须与逐条 `resolve_image` /
`exported_path` 完全一致。合成目录树覆盖：后缀变体、相邻月、大小写不同的写法、断掉的符号链接、
`Img` 是普通文件、`file_key` 含路径分隔符 / 非 ASCII / 空串，以及 `force` 与月份过滤。
"""
from __future__ import annotations

import datetime
import os

import pytest

from agent_wechat import media, messages, private, store
from helpers import acct_root

ACCT = "wxid_testacct01"
CHAT = "chatA@chatroom"
CM = messages.chat_md5(CHAT)


def _ts(y: int, m: int) -> int:
    return int(datetime.datetime(y, m, 15, 12, 0).timestamp())


MONTHS = [(2026, 3), (2026, 4), (2026, 5), (2026, 6), (2026, 9)]
KEYS = ["have", "hd", "adj", "upper", "broken", "gone", "art_t", "art_up", "art_adj",
        "art_broken", "art_wxgf", "imgfile", "../escape", "", ".", "é", "a\\b"]


@pytest.fixture()
def tree(tmp_path, monkeypatch):
    wx = tmp_path / "wx"
    out = tmp_path / "out"
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)

    def src(mon: str):
        d = wx / ACCT / "msg/attach" / CM / mon / "Img"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def art(mon: str):
        d = acct_root(out, ACCT) / CM / "image" / mon
        d.mkdir(parents=True, exist_ok=True)
        return d

    s4, s5 = src("2026-04"), src("2026-05")
    (s4 / "have.dat").write_bytes(b"x")
    (s4 / "hd_hd.dat").write_bytes(b"x")
    (s5 / "adj_b.dat").write_bytes(b"x")              # 引用在 4 月或 6 月：相邻月命中
    (s4 / "UPPER_H.DAT").write_bytes(b"x")            # 大小写不敏感卷上 exists 命中
    os.symlink(s4 / "nowhere", s4 / "broken_t.dat")   # 断链：列得出、exists 为假
    (s4.parent.parent / "escape.dat").write_bytes(b"x")   # `../escape` 指到 Img 外
    (s4 / "é.dat").write_bytes(b"x")
    # 6 月的 Img 是普通文件
    (wx / ACCT / "msg/attach" / CM / "2026-06").mkdir(parents=True)
    (wx / ACCT / "msg/attach" / CM / "2026-06" / "Img").write_bytes(b"")
    a4, a3 = art("2026-04"), art("2026-03")
    (a4 / "art_t_t.png").write_bytes(b"x")
    (a4 / "ART_UP.JPG").write_bytes(b"x")
    (a3 / "art_adj_hd.gif").write_bytes(b"x")
    os.symlink(a4 / "nowhere", a4 / "art_broken.jpg")
    (a4 / "art_wxgf_h.wxgf").write_bytes(b"x")
    return acct_root(out, ACCT)        # `_ImageProbe` / `_ExportState` 收的是账号根（ADR-0004）


def test_probe_matches_per_ref_functions(tree):
    probe = media._ImageProbe(ACCT, tree)
    checked = 0
    for y, m in MONTHS:
        ts = _ts(y, m)
        for fk in KEYS:
            assert probe.has_source(CM, ts, fk) == (
                media.resolve_image(ACCT, CM, ts, fk) is not None), (fk, y, m)
            assert probe.has_artifact(CM, ts, fk) == (
                media._exported_in(tree, chat_md5=CM, kind="image", ts=ts,
                                   file_key=fk) is not None), (fk, y, m)
            checked += 1
    assert checked == len(MONTHS) * len(KEYS)
    # 用例本身要有区分度：两类结论都得出现
    assert probe.has_source(CM, _ts(2026, 4), "have")
    assert not probe.has_source(CM, _ts(2026, 4), "broken")
    assert probe.has_artifact(CM, _ts(2026, 4), "art_adj")
    assert not probe.has_artifact(CM, _ts(2026, 4), "art_broken")


def _old_count(st, chat_ids, refs):
    """改前的逐条实现（照抄），作一致性对照。"""
    seen = set()
    for chat in chat_ids:
        cm = messages.chat_md5(chat)
        for _k, ts, fk in refs.get(chat, ()):
            mon = media.month_of(ts)
            if st.want is not None and mon not in st.want:
                continue
            if (cm, mon, fk) in seen:
                continue
            seen.add((cm, mon, fk))
            if media.resolve_image(st.account, cm, ts, fk) is not None:
                continue
            if not st.force and media._exported_in(st.out_root, chat_md5=cm, kind="image",
                                              ts=ts, file_key=fk) is not None:
                st.report.image.skipped += 1
            else:
                st.report.image.missing += 1


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("want", [None, {"2026-04"}])
def test_count_missing_images_same_as_old(tree, monkeypatch, force, want):
    refs = {CHAT: [(f"k{i}", _ts(y, m) + i % 3, fk)
                   for i, ((y, m), fk) in enumerate((ym, fk) for ym in MONTHS for fk in KEYS)]}
    refs[CHAT] += refs[CHAT][:10]                       # 重复引用：只计一次
    monkeypatch.setattr(store, "media_refs_by_chat", lambda con, a, ids, kind: refs)

    def state():
        return media._ExportState(ACCT, tree, media.MediaReport(), want, 10**6, force, None)
    new, old = state(), state()
    media._count_missing_images(new, [CHAT], object())  # type: ignore[arg-type]
    _old_count(old, [CHAT], refs)
    assert new.report.to_dict() == old.report.to_dict()
    assert new.report.image.missing > 0
    if not force:
        assert new.report.image.skipped > 0
