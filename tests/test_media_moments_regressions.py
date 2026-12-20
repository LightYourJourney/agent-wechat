"""第八轮审查（媒体 / 朋友圈）修复的回归测试。合成数据、全程离线、不碰真机。

每条的 docstring 写「修前会怎样」。数据目录一律重定向到 tmp（`make_tree` / `env` 夹具）。
"""
from __future__ import annotations

import datetime
import os
import pathlib
import zlib

import pytest

import test_media as tm
import test_moments_usecases as tmu
import test_appmsg_media_regressions as r3
import test_media_outdir_gate as r7
from agent_wechat import errors, media, messages, private, usecases
from moments_fixtures import ACCT, env  # noqa: F401  (共享夹具)
from helpers import acct_root

XML = tmu.XML          # `env` 夹具按调用方模块的 XML 取数据


# ---------------------------------------------------------------- 合成 JPEG / PNG

def _seg(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + (len(payload) + 2).to_bytes(2, "big") + payload


# 熵编码数据：含字节填充 FF00 与重启标记 FFD0，其余字节无 0xFF
_ENT = b"\x11\x22\xff\x00\x33" * 40 + b"\xff\xd0" + b"\x44\x55" * 60
_THUMB = (b"\xff\xd8" + _seg(0xDB, bytes(65)) + _seg(0xDA, bytes(10))
          + b"\x12\x34\xff\x00\x56" + b"\xff\xd9")           # EXIF 缩略图：自带 SOI/EOI
_APP1 = _seg(0xE1, b"Exif\x00\x00" + bytes(20) + _THUMB + bytes(8))
_HEAD = b"\xff\xd8" + _APP1 + _seg(0xDB, bytes(65))


def _baseline(tail: bytes = b"", reps: int = 1) -> bytes:
    return (_HEAD + _seg(0xC0, bytes(15)) + _seg(0xC4, bytes(30))
            + _seg(0xDA, bytes(10)) + _ENT * reps + b"\xff\xd9" + tail)


def _progressive(tail: bytes = b"") -> bytes:
    return (_HEAD + _seg(0xC2, bytes(15)) + _seg(0xC4, bytes(30))
            + _seg(0xDA, bytes(10)) + _ENT
            + _seg(0xC4, bytes(30)) + _seg(0xDA, bytes(10)) + _ENT
            + _seg(0xDA, bytes(10)) + _ENT + b"\xff\xd9" + tail)


# 结束标记之后的附加数据：真机样本里是另一张 JPEG 的开头（不以 FFD9 收尾）
_TRAILER = b"\xff\xd8\xff\xe1" + bytes(300)


def _chunk(t: bytes, data: bytes) -> bytes:
    return len(data).to_bytes(4, "big") + t + data + zlib.crc32(t + data).to_bytes(4, "big")


_PNG_SIG = b"\x89PNG\r\n\x1a\n"


def _png(tail: bytes = b"", idat: bytes = bytes(300)) -> bytes:
    return (_PNG_SIG + _chunk(b"IHDR", bytes(13)) + _chunk(b"IDAT", idat)
            + _chunk(b"IEND", b"") + tail)


# ---------------------------------------------------------------- D2：结构化完整性判定

@pytest.mark.parametrize("build", [_baseline, _progressive])
def test_jpeg_with_trailing_data_after_eoi_is_complete(build):
    """修前：只看末 64 字节里有没有 FFD9——主图 EOI 之后带附加数据（真机 V2 样本里有 3 张，
    附加的是另一张 JPEG）的完整图被判失败，之后每轮都失败、永远导不出来。"""
    assert media.image_complete(build(_TRAILER), "jpg")
    assert media.image_complete(build(), "jpg")


def test_jpeg_truncated_in_entropy_data_is_incomplete():
    full = _baseline()
    assert not media.image_complete(full[:-50], "jpg")


def test_jpeg_truncated_after_exif_thumbnail_is_incomplete():
    """EXIF 缩略图自带 EOI，不能当成主图 EOI。修前：截在 APP1 段之后时末 64 字节里恰有
    缩略图的 FFD9，半截图被判完整、之后永久跳过。"""
    cut = _baseline()[:2 + len(_APP1)]
    assert b"\xff\xd9" in cut[-64:]                  # 前提：旧判据会被它骗过
    assert not media.image_complete(cut, "jpg")


def test_progressive_jpeg_truncated_between_scans_is_incomplete():
    full = _progressive()
    cut = full[:full.index(_ENT) + len(_ENT)]        # 第一段扫描结束、第二个 DHT 之前
    assert not media.image_complete(cut, "jpg")


def test_png_with_trailing_data_after_iend_is_complete():
    assert media.image_complete(_png(bytes(200)), "png")
    assert media.image_complete(_png(), "png")


def test_png_truncated_inside_iend_chunk_is_incomplete():
    """IEND 必须是一个完整的 12 字节 chunk（长度 + 类型 + CRC）：截在最后 1–11 字节也算截断。"""
    full = _png()
    for cut in range(1, 12):
        assert not media.image_complete(full[:-cut], "png"), cut


def test_png_truncated_with_iend_bytes_inside_idat_is_incomplete():
    """IDAT 数据里碰巧出现 `IEND` 字节：修前截在那附近就被判完整。"""
    full = _png(idat=bytes(250) + b"IEND" + bytes(46))
    cut = full[:len(_PNG_SIG) + 25 + 8 + 260]
    assert b"IEND" in cut[-64:]
    assert not media.image_complete(cut, "png")
    assert not media.image_complete(full[:100], "png")


def test_v2_jpeg_with_trailing_data_exports(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "derive_keys", r7._fake_keys)
    plain = _baseline(_TRAILER, reps=6)
    assert len(plain) > 2048
    rep, d = r3._export_one(tmp_path, monkeypatch, r7._v2_with_raw(plain, 1024, 1024))
    assert rep.image.ok == 1 and rep.image.failed == 0, rep.image
    assert [p.read_bytes() for p in d.iterdir()] == [plain]


# ---------------------------------------------------------------- D16：不再用 V1 样本验证

def _v1_garbage() -> bytes:
    return media.V1_SIG + bytes(b ^ tm.FAKE_XOR for b in bytes(64))   # 解出全零，不是图片


def _key_tree(tmp_path, monkeypatch, dats: list[tuple[str, bytes]]):
    root, account = tm.make_tree(tmp_path, monkeypatch)
    (private.CONTAINER / "app_data/net/kvcomm/key_999999_1.statistic").write_bytes(b"")
    img = private.XWECHAT_FILES / account / "msg/attach" / ("a" * 32) / "2026-03" / "Img"
    samples = r3._put(img, dats)
    monkeypatch.setattr(media, "_attach_dats", lambda acct: iter(samples))
    return account


def test_derive_keys_skips_v1_sample_and_falls_back_to_v0(tmp_path, monkeypatch):
    """修前：没有 V2 样本时回落取首个 dat，恰是 V1 时按未经样本确认的 V1 格式去解，解不出
    魔数就 MediaKeyError——连只需 XOR 的 V0 图也一并关掉。"""
    account = _key_tree(tmp_path, monkeypatch,
                        [("a0.dat", _v1_garbage())]
                        + [(f"b{i}.dat", tm._v0_dat()) for i in range(4)])
    keys = media.derive_keys(account)
    assert keys.xor_key == tm.FAKE_XOR and keys.aes_verified is False


def test_derive_keys_with_only_v1_samples_has_no_usable_sample(tmp_path, monkeypatch):
    account = _key_tree(tmp_path, monkeypatch,
                        [(f"a{i}.dat", _v1_garbage()) for i in range(5)])
    with pytest.raises(errors.MediaKeyError) as ei:
        media.derive_keys(account)
    assert "没有可用的样本" in str(ei.value), ei.value


# ---------------------------------------------------------------- D19d：视频本体顶层 box 链

def _box(t: bytes, payload: bytes = b"") -> bytes:
    return (8 + len(payload)).to_bytes(4, "big") + t + payload


_MP4 = _box(b"ftyp", b"isom\x00\x00\x00\x00") + _box(b"moov", bytes(40)) + _box(b"mdat", bytes(100))


@pytest.mark.parametrize("data,ok", [
    (_MP4, True),
    (_box(b"ftyp", bytes(8)) + _box(b"moov", bytes(8))
     + b"\x00\x00\x00\x01mdat" + (16 + 100).to_bytes(8, "big") + bytes(100), True),  # largesize
    (_box(b"ftyp", bytes(8)) + _box(b"moov", bytes(8)) + b"\x00\x00\x00\x00mdat" + bytes(100),
     True),                                                                         # size==0：到文件尾
    (_MP4[:-30], False),                                                            # mdat 被截断
    (_box(b"ftyp", bytes(8)) + _box(b"mdat", bytes(100)), False),                   # 没有 moov
    (_box(b"moov", bytes(8)) + _box(b"mdat", bytes(100)), True),                    # 没有 ftyp（第九轮放行）
    (_MP4 + b"\x00\x00\x00", True),                                                 # 尾部零碎字节（第九轮放行）
    (_box(b"ftyp", bytes(8)) + b"\x00\x00\x00\x04moov" + bytes(8), False),          # size < 8
    (b"", False),
])
def test_mp4_incomplete(tmp_path, data, ok):
    p = tmp_path / "v.mp4"
    p.write_bytes(data)
    assert media._mp4_incomplete(p) is (not ok)


def test_unreadable_mp4_is_not_judged_incomplete(tmp_path):
    """读不了不在这里下结论：交给复制那一步照旧计 missing（Ruling 9）。"""
    p = tmp_path / "v.mp4"
    p.mkdir()                                        # 目录冒充文件：真 OSError，不依赖 chmod
    assert media._mp4_incomplete(p) is False


def _video_src(tmp_path, monkeypatch, body: bytes):
    root, account = tm.make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    fk = "ac" * 16
    vdir = private.XWECHAT_FILES / account / "msg/video" / media.month_of(ts)
    vdir.mkdir(parents=True)
    (vdir / f"{fk}.mp4").write_bytes(body)
    (vdir / f"{fk}_thumb.jpg").write_bytes(b"t" * 8)
    return root, account, ts, fk, vdir


@pytest.mark.parametrize("with_index", [True, False])
def test_truncated_video_body_falls_back_to_thumb_and_upgrades_later(tmp_path, monkeypatch,
                                                                     with_index):
    """修前：`{K}.mp4` 存在就原样复制、计 ok——微信还没下完的半截视频被当本体导出，之后
    `already(accept_thumb=False)` 认它是本体，永远不会再升级。现在本体不完整按「本体不在」
    处理：落缩略图，下次本体完整了再升级成 mp4。"""
    root, account, ts, fk, vdir = _video_src(tmp_path, monkeypatch, _MP4[:-30])
    con = tm._video_index(tmp_path, account, [("wxid_a", 1, ts, fk)]) if with_index else None
    out = root / "home" / "media"
    d = acct_root(out, account) / messages.md5_of("wxid_a") / "video" / media.month_of(ts)

    first = media.export_media(account, ["wxid_a"], kinds=["video"], out_dir=out, con=con)
    assert (first.video.ok, first.video.thumb) == (0, 1), first.video
    assert sorted(p.name for p in d.iterdir()) == [f"{fk}_thumb.jpg"]

    (vdir / f"{fk}.mp4").write_bytes(_MP4)          # 微信下完了
    second = media.export_media(account, ["wxid_a"], kinds=["video"], out_dir=out, con=con)
    assert second.video.ok == 1, second.video
    assert (d / f"{fk}.mp4").read_bytes() == _MP4


def test_truncated_video_body_without_thumb_is_missing(tmp_path, monkeypatch):
    root, account, ts, fk, vdir = _video_src(tmp_path, monkeypatch, _MP4[:-30])
    (vdir / f"{fk}_thumb.jpg").unlink()
    con = tm._video_index(tmp_path, account, [("wxid_a", 1, ts, fk)])
    rep = media.export_media(account, ["wxid_a"], kinds=["video"],
                             out_dir=root / "home" / "media", con=con)
    assert (rep.video.ok, rep.video.missing) == (0, 1), rep.video


# ---------------------------------------------------------------- D1：旧名产物按 mtime 认领

_MD5 = "00112233445566778899aabbccddeeff"
_CT = 1735776000                                     # `_md5_xml` / VIDEO15_XML 的 createTime
_MON = media.month_of(_CT)
_JPG = b"\xff\xd8\xff" + bytes(64) + b"\xff\xd9"     # 收了尾的最小 JPEG


def _legacy(kind: str, stem: str, mtime: float) -> pathlib.Path:
    p = media.out_path(acct_root(private.HOME_DIR / "moments"), "media", kind, _MON, stem, "jpg")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\xff\xd8\xff" + b"someone-else" + b"\xff\xd9")
    os.utime(p, (mtime, mtime))
    return p


def _recording_fetch(calls: list[str], body=lambda m: _JPG):
    def fetch(m, **kw):
        calls.append(m.url)
        return body(m)
    return fetch


def test_legacy_artifact_older_than_post_is_not_reused(env):
    """修前：新名探不到就无条件认旧名 `url@md5`——升级后新发的帖子填同一个 md5，照样认领
    别人的旧文件。旧文件早于帖子发布，不可能是这条帖子的产物。"""
    tmu._add_post(tmu._md5_xml(_MD5), tid=2)
    old = _legacy("image", _MD5, _CT - 3600)
    calls: list[str] = []
    res = usecases.moments_export(account=ACCT, with_media=True, fetch=_recording_fetch(calls))
    assert "http://shmmsns.qpic.cn/sns/u/9" in calls
    doc = (pathlib.Path(res.out_dir) / "index.html").read_text("utf-8")
    assert f"{_MD5}.jpg" not in doc
    assert old.read_bytes().endswith(b"someone-else\xff\xd9")   # 旧文件不动


@pytest.mark.parametrize("delta", [0, 3600])
def test_legacy_artifact_not_older_than_post_is_reused(env, delta):
    tmu._add_post(tmu._md5_xml(_MD5), tid=2)
    _legacy("image", _MD5, _CT + delta)
    calls: list[str] = []
    res = usecases.moments_export(account=ACCT, with_media=True, fetch=_recording_fetch(calls))
    assert "http://shmmsns.qpic.cn/sns/u/9" not in calls
    doc = (pathlib.Path(res.out_dir) / "index.html").read_text("utf-8")
    assert f'src="media/image/{_MON}/{_MD5}.jpg"' in doc


def test_legacy_cover_older_than_post_is_not_reused(env):
    tmu._add_post(tmu.VIDEO15_XML)
    vmd5 = "aabbccddeeff00112233445566778899"
    _legacy("video", f"{vmd5}_thumb", _CT - 3600)
    calls: list[str] = []
    fetch = _recording_fetch(
        calls, lambda m: tmu._mp4_plain() if "/102/" in m.url else _JPG)
    res = usecases.moments_export(account=ACCT, with_media=True, fetch=fetch)
    assert any("150/20250" in u for u in calls), calls
    thumbs = {p.name for p in pathlib.Path(res.out_dir).rglob("*_thumb.jpg")}
    assert len(thumbs) == 2 and f"{vmd5}_thumb.jpg" in thumbs   # 新名另落一份


# ---------------------------------------------------------------- D19b：朋友圈落盘前校验收尾

@pytest.mark.parametrize("half", [b"\xff\xd8\xff" + bytes(64), _PNG_SIG + bytes(64)])
def test_moments_truncated_image_is_failed_not_written(env, half):
    """修前：下载件只嗅魔数，半截 JPEG/PNG 照样落盘、之后按「已有产物」永久复用。"""
    tmu._add_post(tmu._md5_xml(_MD5), tid=2)
    fetch = _recording_fetch([], lambda m: half if m.url.endswith("/9") else _JPG)
    res = usecases.moments_export(account=ACCT, with_media=True, fetch=fetch)
    assert res.report.media_downloaded == 1 and res.report.media_failed == 1
    files = list((pathlib.Path(res.out_dir) / "media" / "image").rglob("*"))
    assert [p.read_bytes() for p in files if p.is_file()] == [_JPG]   # 只有基线那张


def test_moments_truncated_cover_is_failed_not_written(env):
    tmu._add_post(tmu.VIDEO15_XML)
    fetch = _recording_fetch([], lambda m: (tmu._mp4_plain() if "/102/" in m.url
                                            else b"\xff\xd8\xff" + bytes(64) if "150/20250" in m.url
                                            else _JPG))
    res = usecases.moments_export(account=ACCT, with_media=True, fetch=fetch)
    assert res.report.media_downloaded == 2 and res.report.media_failed == 1
    assert not list(pathlib.Path(res.out_dir).rglob("*_thumb.jpg"))


# ---------------------------------------------------------------- D19c：ffmpeg 报解码错误 → failed

def _fake_ff(returncode: int, stderr: bytes):
    def run(argv, **kw):
        return type("R", (), {"returncode": returncode, "stdout": b"\xff\xd8\xffjpeg",
                              "stderr": stderr})()
    return run


def test_wxgf_ffmpeg_error_output_means_failed(tmp_path, monkeypatch):
    """`-loglevel error` 下 stderr 有输出（如 missing picture in access unit）或退出码非 0：
    返回 None（调用方计 failed、不落盘、下次重试），不落 JPEG、也不退回存原容器。"""
    dest = tmp_path / "x.jpg"
    monkeypatch.setattr(media, "_find_ffmpeg", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(media.subprocess, "run",
                        _fake_ff(0, b"[hevc @ 0x1] missing picture in access unit\n"))
    assert media._wxgf_to_jpeg(b"\x00\x00\x00\x01rest", dest) is None
    assert not dest.exists()
    monkeypatch.setattr(media.subprocess, "run", _fake_ff(1, b""))
    assert media._wxgf_to_jpeg(b"\x00\x00\x00\x01rest", dest) is None
    monkeypatch.setattr(media.subprocess, "run", _fake_ff(0, b"  \n"))
    assert media._wxgf_to_jpeg(b"\x00\x00\x00\x01rest", dest) is True
