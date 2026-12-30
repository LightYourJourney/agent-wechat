"""第九轮审查（媒体）修复的回归测试。合成数据、全程离线、不碰真机、**不起真实 ffmpeg**。

每条的 docstring 写「修前会怎样」。数据目录一律重定向到 tmp（`make_tree` 系夹具）。
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

import test_media as tm
import test_media_moments_regressions as r8
from agent_wechat import media, private
from helpers import acct_root

_REAL_FIND_FFMPEG = media._find_ffmpeg     # `make_media_tree` 会把它钉成 None，这里留一份原函数


# ---------------------------------------------------------------- 1：段/chunk 长度越界退回尾部判据

def _jpeg_with_bogus_marker() -> bytes:
    """熵编码数据近尾处出现 `FF C4 7F FF`（坏字节被读成 DHT 段、长度远超文件尾），EOI 仍在。"""
    full = r8._baseline()
    k = len(full) - 40
    return full[:k] + b"\xff\xc4\x7f\xff" + full[k + 4:]


def _png_with_bad_idat_len() -> bytes:
    full = r8._png()
    i = full.find(b"IDAT") - 4
    n = int.from_bytes(full[i:i + 4], "big")
    return full[:i] + (n + 1000).to_bytes(4, "big") + full[i + 4:]


def test_jpeg_segment_length_past_eof_falls_back_to_tail_rule():
    """修前：段长度越过文件尾判截断（False）——比改前的尾部判据更严，EOI 好好在末尾的图
    被永久判失败。"""
    buf = _jpeg_with_bogus_marker()
    assert media._jpeg_walk(buf) is None
    assert media.image_complete(buf, "jpg")


def test_png_chunk_length_past_eof_falls_back_to_tail_iend():
    """越界时看末尾有没有完整的 IEND chunk（长度 + 类型 + CRC），不只看 `IEND` 四个字节。"""
    buf = _png_with_bad_idat_len()
    assert media._png_walk(buf) is True
    assert media.image_complete(buf, "png")
    assert media._png_walk(buf[:-12]) is False


@pytest.mark.parametrize("build", [r8._baseline, _jpeg_with_bogus_marker, r8._progressive])
def test_truncated_jpeg_is_still_incomplete(build):
    """放宽只针对「越界」：截断的图末尾没有 EOI，退回尾部判据照样判不完整；截在文件头
    （含 EXIF 缩略图之后）的仍由结构判定直接判截断。"""
    full = build()
    bad = [n for n in range(3, len(full) - 1, 7) if media.image_complete(full[:n], "jpg")]
    assert bad == []


@pytest.mark.parametrize("build", [r8._png, _png_with_bad_idat_len])
def test_truncated_png_is_still_incomplete(build):
    full = build()
    bad = [n for n in range(9, len(full) - 11, 5) if media.image_complete(full[:n], "png")]
    assert bad == []


# ---------------------------------------------------------------- 4：熵编码数据扫描不再逐字节

_SOS = b"\xff\xda\x00\x08" + b"\x01\x01\x00\x00\x3f\x00"


@pytest.mark.parametrize("buf", [
    b"\xff\xd8" + _SOS + b"\xff\x00" * (5 * 1024 * 1024) + b"\xff\xd9",
    b"\xff\xd8" + _SOS + b"\xff" * (10 * 1024 * 1024) + b"\xff\xd9",
    b"\xff\xd8" + b"\xff" * (10 * 1024 * 1024) + _SOS + b"\x11\x22" + b"\xff\xd9",
], ids=["ff00", "ff-in-scan", "ff-fill-before-marker"])
def test_crafted_10mb_jpeg_is_judged_fast(buf):
    """修前：熵编码数据里逐个 FF 回到 Python 判断，10 MB 全 FF 要 ~12 s、5 MB FF00 要 ~4.5 s。"""
    t0 = time.monotonic()
    assert media.image_complete(buf, "jpg")
    assert time.monotonic() - t0 < 2


def test_entropy_scan_keeps_stuffing_rst_and_fill_semantics():
    """FF00 / FFD0–D7 / FFFF 都不是段边界，之后的真 EOI 才是。"""
    buf = b"\xff\xd8" + _SOS + b"\x01\xff\x00\xff\xd3\x02\xff\xff\xff\x00\x03" + b"\xff\xd9"
    assert media._jpeg_walk(buf) is True
    assert media._jpeg_walk(buf[:-1]) is False


# ---------------------------------------------------------------- 2：视频 box 链

_box = r8._box
_FTYP = _box(b"ftyp", b"isom\x00\x00\x00\x00")


@pytest.mark.parametrize("data,ok", [
    (r8._MP4 + b"\x00", True),                                            # 尾部 1 字节
    (r8._MP4 + b"\x00" * 7, True),                                        # 尾部 7 字节
    (_box(b"wide") + _box(b"mdat", bytes(10)) + _box(b"moov", bytes(8)), True),  # 老 QuickTime
    (_box(b"moov", bytes(8)) + _box(b"mdat", bytes(100)), True),          # 没有 ftyp
    (_FTYP + _box(b"moov") + _box(b"moof") + _box(b"mdat", b"z") + _box(b"mfra"), True),  # 分片
    (_FTYP + _box(b"moov") + b"\x00\x00\x00\x01mdat" + (16 + 5).to_bytes(8, "big") + b"12345",
     True),                                                               # largesize
    (_FTYP + _box(b"moov") + b"\x00\x00\x00\x00mdat" + bytes(50), True),  # size==0：到文件尾
    (r8._MP4[:-30], False),                                               # mdat 被截断
    (_box(b"wide") + _box(b"mdat", bytes(10)), False),                    # 没有 moov
    (_FTYP + _box(b"moov") + b"\x00\x00\x00\x01mdat" + b"\x00\x00\x00\x00", False),  # largesize 头残缺
])
def test_mp4_box_chain(tmp_path, data, ok):
    """修前：尾部 1–7 个零碎字节、或首个 box 不是 ftyp（`wide`+`mdat`+`moov`）的完整视频
    被判半截，永远只导出缩略图。"""
    p = tmp_path / "v.mp4"
    p.write_bytes(data)
    assert media._mp4_incomplete(p) is (not ok)


def test_account_scan_counts_incomplete_video_without_thumb_as_missing(tmp_path, monkeypatch):
    """修前：账号级枚举那条路遇到半截本体直接 `continue`，又没有缩略图可补位——这条视频
    不进任何计数，从报告里凭空消失（按消息那条路计 missing）。"""
    root, account, _ts, fk, vdir = r8._video_src(tmp_path, monkeypatch, r8._MP4[:-30])
    (vdir / f"{fk}_thumb.jpg").unlink()
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["video"],
                             out_dir=root / "home" / "media")
    assert (rep.video.ok, rep.video.thumb, rep.video.missing) == (0, 0, 1), rep.video


def test_account_scan_incomplete_video_with_prior_thumb_is_skipped(tmp_path, monkeypatch):
    """上一轮已落过缩略图、源缩略图后来没了：与按消息那条路同口径算 skipped，不算 missing。"""
    root, account, _ts, fk, vdir = r8._video_src(tmp_path, monkeypatch, r8._MP4[:-30])
    out = root / "home" / "media"
    first = media.export_media(account, ["chatA@chatroom"], kinds=["video"], out_dir=out)
    assert (first.video.thumb, first.video.missing) == (1, 0), first.video
    (vdir / f"{fk}_thumb.jpg").unlink()
    second = media.export_media(account, ["chatA@chatroom"], kinds=["video"], out_dir=out)
    assert (second.video.skipped, second.video.missing) == (1, 0), second.video


# ---------------------------------------------------------------- 3：ffmpeg 没有 HEVC 解码器

def _fake_ffmpeg(monkeypatch, decoders: bytes) -> list[list[str]]:
    """桩掉全部子进程：`-version` 成功、`-decoders` 回 `decoders`、转码交回一张 JPEG。"""
    calls: list[list[str]] = []

    class _P:
        def __init__(self, stdout: bytes = b""):
            self.returncode, self.stdout, self.stderr = 0, stdout, b""

    def fake_run(argv, **kw):
        calls.append(list(argv))
        assert "ffmpeg" in argv[0], argv              # 不许起任何真实外部命令
        if "-decoders" in argv:
            return _P(decoders)
        if "-version" in argv:
            return _P(b"ffmpeg version x")
        return _P(b"\xff\xd8\xff" + bytes(16) + b"\xff\xd9")

    monkeypatch.setattr(media, "_find_ffmpeg", _REAL_FIND_FFMPEG)
    monkeypatch.setattr(media, "_ffmpeg_cache", False)
    monkeypatch.setattr(media.subprocess, "run", fake_run)
    return calls


_DEC_NO_HEVC = b" V....D h264  H.264 / AVC\n V....D mjpeg  MJPEG\n"
_DEC_HEVC = _DEC_NO_HEVC + b" V....D hevc  HEVC (High Efficiency Video Coding)\n"


def test_ffmpeg_without_hevc_decoder_saves_raw_wxgf_with_notice(tmp_path, monkeypatch):
    """修前：ffmpeg 在但不含 HEVC 解码器时，每个 wxgf 每轮都转码失败、计 failed、永远重试，
    也没有任何降级提示。现在等同于没有 ffmpeg：存原容器 + 原有的降级公告，重跑算已完成。"""
    root, account, cm = tm.make_media_tree(tmp_path, monkeypatch)
    calls = _fake_ffmpeg(monkeypatch, _DEC_NO_HEVC)
    out = root / "home" / "media"
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                             months=["2026-09"], out_dir=out)
    assert rep.image.failed == 0 and rep.image.ok == 2, rep.image
    assert (acct_root(out, account) / cm / "image" / "2026-09" / "c0de.wxgf").exists()
    assert "wxgf 图未转 JPEG（无 ffmpeg 或转码失败），存原容器" in rep.degraded
    assert not any("hevc" in a for c in calls for a in c), calls   # 没去转码
    probes = sum("-decoders" in c for c in calls)
    again = media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                               months=["2026-09"], out_dir=out)
    assert again.image.skipped == 2 and again.image.failed == 0, again.image
    assert sum("-decoders" in c for c in calls) == probes          # 结果已缓存，不再探测


def test_ffmpeg_with_hevc_decoder_attempts_conversion(tmp_path, monkeypatch):
    root, account, cm = tm.make_media_tree(tmp_path, monkeypatch)
    calls = _fake_ffmpeg(monkeypatch, _DEC_HEVC)
    out = root / "home" / "media"
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                             months=["2026-09"], out_dir=out)
    assert any(c[c.index("-f") + 1] == "hevc" for c in calls if "-f" in c), calls
    assert (acct_root(out, account) / cm / "image" / "2026-09" / "c0de.jpg").exists(), rep
    assert not any("wxgf" in d for d in rep.degraded), rep.degraded


def test_decoder_probe_failure_keeps_trying_conversion(monkeypatch):
    """探测本身失败（超时/起不来）算「不知道」：照旧用这个 ffmpeg，不把转码能力关掉。"""
    def fake_run(argv, **kw):
        if "-decoders" in argv:
            raise media.subprocess.TimeoutExpired(argv, 10)
        return type("P", (), {"returncode": 0, "stdout": b""})()

    monkeypatch.setattr(media, "_ffmpeg_cache", False)
    monkeypatch.setattr(media.subprocess, "run", fake_run)
    assert media._find_ffmpeg() == media.FFMPEG_CANDIDATES[0]


# ---------------------------------------------------------------- 没下完的 wxgf：dat 变新就重导

def _wxgf_tree(tmp_path, monkeypatch):
    """`make_media_tree` 里的 `c0de.dat` 换成半截的 wxgf；返回 (导出函数, dat, 产物目录, 补完函数)。"""
    root, account, cm = tm.make_media_tree(tmp_path, monkeypatch)
    dat = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-09" / "Img" / "c0de.dat"
    aes = hashlib.md5(("999999" + private.bare_wxid(account)).encode()).hexdigest()[:16].encode()

    def write(stream: bytes) -> None:
        dat.write_bytes(tm.build_v2_dat(b"wxgf\x00\x00\x00\x01" + stream, b"\x22" * 20,
                                        aes, tm.FAKE_XOR))

    write(b"\x11" * 16)
    out = root / "home" / "media"

    def export():
        return media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                                  months=["2026-09"], out_dir=out).image

    def complete(newer_than) -> None:
        write(b"\x11" * 400)
        t = newer_than.stat().st_mtime_ns + 10**9       # 显式给时间：不赌文件系统的时间粒度
        os.utime(dat, ns=(t, t))

    return export, acct_root(out, account) / cm / "image" / "2026-09", complete


def _truncation_tolerant_ffmpeg(monkeypatch):
    """像真 ffmpeg 一样：半截的 HEVC 流照样返回 0、stderr 为空，只是画面不全（这里用长度代表）。"""
    def run(argv, **kw):
        jpeg = b"\xff\xd8\xff" + str(len(kw["input"])).encode() + b"\xff\xd9"
        return SimpleNamespace(returncode=0, stdout=jpeg, stderr=b"")
    monkeypatch.setattr(media, "_find_ffmpeg", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(media, "subprocess", SimpleNamespace(
        run=run, TimeoutExpired=subprocess.TimeoutExpired))


def test_a_wxgf_exported_half_downloaded_is_redone_once_the_dat_is_newer(tmp_path, monkeypatch):
    """残图会落盘并计成功；微信下完之后 dat 比产物新，不带 `--force` 重跑就得换成完整的。"""
    export, images, complete = _wxgf_tree(tmp_path, monkeypatch)
    _truncation_tolerant_ffmpeg(monkeypatch)
    assert export().ok == 2
    half = (images / "c0de.jpg").read_bytes()

    rep = export()
    assert (rep.ok, rep.skipped) == (0, 2), rep          # 正对照：没变过的 dat 照旧跳过

    complete(images / "c0de.jpg")
    rep = export()
    assert (rep.ok, rep.skipped) == (1, 1), rep
    assert (images / "c0de.jpg").read_bytes() != half


def test_a_half_stored_wxgf_container_is_rewritten_once_the_dat_is_newer(tmp_path, monkeypatch):
    """转不了 JPEG 时存的是原容器：它同样可能是半截的，dat 变新后要重写。"""
    export, images, complete = _wxgf_tree(tmp_path, monkeypatch)     # 夹具钉成无 ffmpeg
    assert export().ok == 2
    half = (images / "c0de.wxgf").read_bytes()
    assert export().skipped == 2

    complete(images / "c0de.wxgf")
    rep = export()
    assert (rep.ok, rep.skipped) == (1, 1), rep
    assert len((images / "c0de.wxgf").read_bytes()) > len(half)


@pytest.mark.parametrize("ext", ["jpg", "wxgf"])
def test_a_dat_completed_while_it_was_being_exported_is_redone_next_round(tmp_path, monkeypatch, ext):
    """读完 dat 之后、写出产物之前微信把它下完：产物里是半截的内容，时间却比 dat 新，
    修前以后每一轮都当成已导出跳过。"""
    export, images, complete = _wxgf_tree(tmp_path, monkeypatch)
    dat = next(private.XWECHAT_FILES.rglob("c0de.dat"))
    past = time.time_ns() - 60 * 10**9
    os.utime(dat, ns=(past, past))
    raced = []

    def finish_download() -> None:
        if not raced:
            raced.append(dat.stat().st_size)
            complete(dat)
            os.utime(dat, ns=(past + 10**9, past + 10**9))   # 比读之前晚，仍早于随后写出的产物

    if ext == "jpg":
        _truncation_tolerant_ffmpeg(monkeypatch)
        convert = media.subprocess.run
        monkeypatch.setattr(media.subprocess, "run",
                            lambda argv, **kw: (finish_download(), convert(argv, **kw))[1])
    else:
        save = media.save_artifact

        def racing_save(out_root, rel_dir, kind, mon, stem, ext, data):
            if stem == "c0de":
                finish_download()
            return save(out_root, rel_dir, kind, mon, stem, ext, data)
        monkeypatch.setattr(media, "save_artifact", racing_save)

    assert export().ok == 2
    assert raced and dat.stat().st_size > raced[0]           # 夹具自证：dat 确实在半途变长了
    assert dat.stat().st_mtime_ns == past + 10**9            # 改的是产物的时间，微信的文件一个字节都不动
    half = (images / f"c0de.{ext}").read_bytes()

    rep = export()
    assert (rep.ok, rep.skipped) == (1, 1), rep
    assert (images / f"c0de.{ext}").read_bytes() != half
    rep = export()
    assert (rep.ok, rep.skipped) == (0, 2), rep              # 换成完整的之后不再重导


# ---------------------------------------------------------------- 探测进行中，别的线程不许读到「没有」

def test_a_second_thread_never_sees_ffmpeg_missing_while_it_is_being_probed(monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def run(argv, **kw):
        if threading.current_thread().name == "first-probe":
            entered.set()
            release.wait(5)
        return SimpleNamespace(returncode=0, stdout=b" V..... hevc", stderr=b"")
    monkeypatch.setattr(media, "_ffmpeg_cache", False)
    monkeypatch.setattr(media, "subprocess", SimpleNamespace(
        run=run, TimeoutExpired=subprocess.TimeoutExpired))
    first = threading.Thread(target=media._find_ffmpeg, name="first-probe")
    first.start()
    try:
        assert entered.wait(5)
        assert media._find_ffmpeg() == media.FFMPEG_CANDIDATES[0]
    finally:
        release.set()
        first.join(5)
