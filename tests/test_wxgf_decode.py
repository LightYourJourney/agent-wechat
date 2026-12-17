"""第十轮：wxgf 转码从 HEVC 码流的 VPS 起读，而不是第一个 00 00 00 01。

真机实测：wxgf 头部的整数字段里常有 `00 00 00 01`，从那里喂给 ffmpeg 会先读到一段假的
「access unit」并报 `missing picture in access unit`，于是约两成 wxgf 被判 failed、永远重试；
从 VPS（NAL 头 0x40 0x01）起读，317 张全部无报错。
"""
from agent_wechat import media

_VPS = b"\x00\x00\x00\x01\x40\x01"
# 头部里夹着一个假起始码（像 wxgf 头的整数字段），之后才是真正的码流
_WXGF = b"wxgf" + b"\x00" * 8 + b"\x00\x00\x00\x01\x2a\x00\x00\x00" + b"\x11" * 16 + _VPS + b"stream"


def _capture(seen):
    def run(argv, **kw):
        seen["input"] = kw.get("input")
        return type("R", (), {"returncode": 0, "stdout": b"\xff\xd8\xffjpeg", "stderr": b""})()
    return run


def test_wxgf_feeds_ffmpeg_from_vps_not_first_start_code(tmp_path, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(media, "_find_ffmpeg", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(media.subprocess, "run", _capture(seen))
    assert media._wxgf_to_jpeg(_WXGF, tmp_path / "x.jpg") is True
    assert seen["input"] == _VPS + b"stream"


def test_wxgf_without_vps_falls_back_to_first_start_code(tmp_path, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(media, "_find_ffmpeg", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(media.subprocess, "run", _capture(seen))
    data = b"wxgf" + b"\x00\x00\x00\x01\x26\x01rest"
    assert media._wxgf_to_jpeg(data, tmp_path / "x.jpg") is True
    assert seen["input"] == b"\x00\x00\x00\x01\x26\x01rest"


def test_wxgf_degraded_note_once_per_export_across_months(tmp_path, monkeypatch):
    """无 ffmpeg 时「wxgf 图未转 JPEG」一次导出只说一次：此前按月份重置，多月份重复出现。"""
    import shutil

    import test_media as tm
    import test_media_ffmpeg_regressions as r9
    from agent_wechat import private

    root, account, cm = tm.make_media_tree(tmp_path, monkeypatch)
    r9._fake_ffmpeg(monkeypatch, r9._DEC_NO_HEVC)
    attach = private.XWECHAT_FILES / account / "msg/attach" / cm
    (attach / "2026-10" / "Img").mkdir(parents=True)
    shutil.copy(attach / "2026-09" / "Img" / "c0de.dat", attach / "2026-10" / "Img" / "c0de.dat")
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                             months=["2026-09", "2026-10"], out_dir=root / "home" / "media")
    assert rep.image.failed == 0, rep.image
    assert rep.degraded.count("wxgf 图未转 JPEG（无 ffmpeg 或转码失败），存原容器") == 1, rep.degraded
