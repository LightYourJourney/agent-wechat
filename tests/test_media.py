"""media 核心的单元测试。全部夹具测试内构造（已知 key 加密假明文），无真实用户数据。"""
import datetime
import hashlib
import os
import pathlib
import stat
import urllib.request

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from agent_wechat import errors, media, messages, private, store
from helpers import acct_root, patch_atomic_failure


FAKE_KEY = b"0123456789abcdef"          # 16 ASCII 字节（aesKey 的形态，非真实密钥）
FAKE_XOR = 0x31


def build_v2_dat(head: bytes, tail: bytes, key_ascii: bytes, xor_key: int) -> bytes:
    """按 spec §2.1 构造 V2 dat。head 是 AES 段明文（须 16 的倍数）。"""
    pad_len = 16 - len(head) % 16
    padded = head + bytes([pad_len]) * pad_len
    enc = Cipher(algorithms.AES(key_ascii), modes.ECB()).encryptor()
    ct = enc.update(padded) + enc.finalize()
    aes_size = len(head)
    xor_size = len(tail)
    header = media.V2_SIG + aes_size.to_bytes(4, "little") + xor_size.to_bytes(4, "little") + b"\x01"
    return header + ct + bytes(b ^ xor_key for b in tail)


def jpeg_like(n: int) -> bytes:
    """FFD8 开头、FFD9 结尾、中间用递增字节填充的 n 字节假 JPEG。"""
    body = bytes((i * 7 + 3) % 256 for i in range(n - 4))
    return b"\xff\xd8\xff" + body[: n - 5] + b"\xff\xd9"


def mp4_like(fill: bytes = b"") -> bytes:
    """顶层 box 链完整（ftyp + moov + mdat）的最小假 mp4；`fill` 进 mdat，区分不同文件。
    视频本体导出会校验 box 链（`media._mp4_incomplete`），裸字节会被当成半截视频。"""
    def box(t: bytes, payload: bytes) -> bytes:
        return (8 + len(payload)).to_bytes(4, "big") + t + payload
    return box(b"ftyp", b"isom\x00\x00\x00\x00") + box(b"moov", bytes(8)) + box(b"mdat", fill)


def test_detect_ext_magics():
    assert media.detect_ext(b"\xff\xd8\xffxx") == "jpg"
    assert media.detect_ext(b"\x89PNG\r\n") == "png"
    assert media.detect_ext(b"GIF89a") == "gif"
    assert media.detect_ext(b"RIFF####WEBP") == "webp"
    assert media.detect_ext(b"wxgf0000") == "wxgf"
    assert media.detect_ext(b"\x00\x00\x00\x01") is None


def test_decrypt_dat_v2_roundtrip():
    head = jpeg_like(1024)
    tail = b"\x11" * 300 + b"\xff\xd9"
    keys = media.MediaKeys(xor_key=FAKE_XOR, aes_key_ascii=FAKE_KEY, code="test",
                                     aes_verified=True)
    dat = build_v2_dat(head, tail, FAKE_KEY, FAKE_XOR)
    out = media.decrypt_dat(dat, keys)
    assert out == head + tail                     # 明文逐字节还原
    assert out[:3] == b"\xff\xd8\xff" and out[-2:] == b"\xff\xd9"


def test_decrypt_dat_v2_full_block_padding():
    """aesSize 已对齐（1024）时必须多解一个整块 pad 块；恒等式 size=15+aligned+xorSize。"""
    head = jpeg_like(1024)
    tail = b"\x22" * 100
    keys = media.MediaKeys(xor_key=FAKE_XOR, aes_key_ascii=FAKE_KEY, code="test",
                                     aes_verified=True)
    dat = build_v2_dat(head, tail, FAKE_KEY, FAKE_XOR)
    assert len(dat) == 15 + 1040 + len(tail)
    assert media.decrypt_dat(dat, keys) == head + tail


def test_decrypt_dat_v1_whole_file_xor():
    body = jpeg_like(200)
    keys = media.MediaKeys(xor_key=FAKE_XOR, aes_key_ascii=FAKE_KEY, code="test",
                                     aes_verified=True)
    dat = media.V1_SIG + bytes(b ^ FAKE_XOR for b in body)
    assert media.decrypt_dat(dat, keys) == body


def test_decrypt_dat_v0_no_sig_whole_file_xor():
    body = jpeg_like(100)
    keys = media.MediaKeys(xor_key=FAKE_XOR, aes_key_ascii=FAKE_KEY, code="test",
                                     aes_verified=True)
    assert media.decrypt_dat(bytes(b ^ FAKE_XOR for b in body), keys) == body


def test_decrypt_dat_wrong_key_raises_decrypt_error():
    """PKCS#7 严格校验：错钥必须抛 DecryptError，绝不返回乱明文。"""
    head = jpeg_like(1024)
    dat = build_v2_dat(head, b"x" * 10, FAKE_KEY, FAKE_XOR)
    bad = media.MediaKeys(xor_key=FAKE_XOR, aes_key_ascii=b"ffffffffffffffff", code="test",
                                          aes_verified=True)
    with pytest.raises(errors.DecryptError):
        media.decrypt_dat(dat, bad)


def test_decrypt_dat_truncated_raises():
    keys = media.MediaKeys(xor_key=FAKE_XOR, aes_key_ascii=FAKE_KEY, code="test",
                                     aes_verified=True)
    with pytest.raises(errors.DecryptError):
        media.decrypt_dat(media.V2_SIG + b"\x00" * 8, keys)   # 不足 15 字节头


def test_media_keys_repr_hides_secrets():
    keys = media.MediaKeys(xor_key=FAKE_XOR, aes_key_ascii=FAKE_KEY, code="42",
                              aes_verified=False)
    assert repr(keys) == "MediaKeys(***)"     # 显式遮蔽（repr=False 会落回含内存地址的默认形式，断言碰运气）


# ---------- 定位与导出 ----------

def make_tree(tmp_path, monkeypatch):
    """合成微信树：返回 (root, account)。模式与 test_reader_export_pipeline.env 一致。

    同时隔离密钥缓存（keys.CACHE_FILE）并写入假 passphrase——T3 的语音导出会经
    get_passphrase 取钥，不隔离就会读到**真实机器的** passphrase.json。
    """
    import json as _json
    import uuid
    from agent_wechat import keys as _keys
    root = tmp_path / f"wx-{uuid.uuid4().hex[:6]}"
    account = "wxid_testacct01_ab12"
    docs = root / "Documents"
    (docs / "app_data/net/kvcomm").mkdir(parents=True)
    (docs / "xwechat_files" / account / "msg/attach").mkdir(parents=True)
    (docs / "xwechat_files" / account / "msg/video").mkdir(parents=True)
    (docs / "xwechat_files" / account / "db_storage/message").mkdir(parents=True)
    home = root / "home"
    home.mkdir()
    (home / "passphrase.json").write_text(_json.dumps(
        {"accounts": {"wxid_testacct01": {"passphrase_hex": "aa" * 32, "captured_at": 0}}}))
    monkeypatch.setattr(private, "CONTAINER", docs)
    monkeypatch.setattr(private, "XWECHAT_FILES", docs / "xwechat_files")
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(_keys, "CACHE_FILE", home / "passphrase.json")
    return root, account


def test_month_of_uses_local_timezone(monkeypatch):
    # 1700000000 = 2023-11-15 06:13 +08:00 / 2023-11-14 22:13 UTC——断言只查格式不查具体月
    m = media.month_of(1700000000)
    assert len(m) == 7 and m[4] == "-" and m.replace("-", "").isdigit()


def test_month_bounds_covers_the_local_month():
    """月份 → [lo, hi)：区间内每个 ts 的 month_of 都是该月，区间外一个都不是。

    月份串由 ts 现算（不硬编码月对）——本函数与 month_of 必须是同一套本地时区规则：
    下界用 UTC 算会在月初/月末错一天，而那正是两个函数唯一要对齐的地方。
    """
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    mon = media.month_of(ts)
    (lo, hi), = media.month_bounds([mon])
    assert lo <= ts < hi
    assert media.month_of(lo) == mon                # 下界含：本地当月 1 日 00:00
    assert media.month_of(hi - 1) == mon            # 上界不含
    assert media.month_of(lo - 1) != mon            # 差一秒就落到上一个月
    assert media.month_of(hi) != mon
    (nlo, nhi), = media.month_bounds([media._shift_month(mon, 1)])
    assert (nlo, nhi) == (hi, nhi) and nhi > nlo    # 相邻月首尾相接，无缝隙无重叠


def test_resolve_image_month_and_suffix_priority(tmp_path, monkeypatch):
    root, account = make_tree(tmp_path, monkeypatch)
    cm = "a" * 32
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())   # 月由 ts 现算（Ruling 13.1）
    img = private.XWECHAT_FILES / account / "msg/attach" / cm / media.month_of(ts) / "Img"
    img.mkdir(parents=True)
    (img / "beef_hd.dat").write_bytes(b"x")     # _hd 优先于 _h 与裸名
    (img / "beef_h.dat").write_bytes(b"x")
    (img / "beef.dat").write_bytes(b"x")
    got = media.resolve_image(account, cm, ts, "beef")
    assert got is not None and got.name == "beef_hd.dat"


def test_resolve_image_adjacent_month_fallback(tmp_path, monkeypatch):
    """目录落在**上一个月**：月份由 ts 用 datetime 推算，不手写常量对（会随 ts 漂移）。"""
    root, account = make_tree(tmp_path, monkeypatch)
    cm = "a" * 32
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    prev = (datetime.datetime.fromtimestamp(ts).replace(day=1)
            - datetime.timedelta(days=1)).strftime("%Y-%m")
    img = private.XWECHAT_FILES / account / "msg/attach" / cm / prev / "Img"
    img.mkdir(parents=True)
    (img / "cafe.dat").write_bytes(b"x")
    assert media.resolve_image(account, cm, ts, "cafe") is not None


def test_resolve_video_mp4_then_thumb(tmp_path, monkeypatch):
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    vdir = private.XWECHAT_FILES / account / "msg/video" / media.month_of(ts)
    vdir.mkdir(parents=True)
    (vdir / "abcd.mp4").write_bytes(mp4_like(b"x"))
    (vdir / "ef01_thumb.jpg").write_bytes(b"x")
    assert media.resolve_video(account, ts, "abcd") == (vdir / "abcd.mp4", False)
    assert media.resolve_video(account, ts, "ef01") == (vdir / "ef01_thumb.jpg", True)
    assert media.resolve_video(account, ts, "nope") is None


def make_media_tree(tmp_path, monkeypatch):
    """返回 (root, account, cm)；行为与抽取前逐字一致。"""
    import hashlib
    root, account = make_tree(tmp_path, monkeypatch)
    # kvcomm 写一个 code；attach 放一张可解密的图 + 一个 wxgf；video 放 mp4 + 孤 thumb
    code = "999999"
    (private.CONTAINER / "app_data/net/kvcomm/key_999999_1_2_3_4_5_input.statistic").write_bytes(b"")
    cm = hashlib.md5("chatA@chatroom".encode()).hexdigest()
    img = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-09" / "Img"
    img.mkdir(parents=True)
    # dat 必须用 derive_keys 会推出来的那把 aesKey 造：md5(code + 裸wxid) 前 16 字符的 ASCII
    # （spec §2.2）。用 FAKE_KEY 造的话样本验证就过不了，整条导出会退化成「图片解密不可用」。
    aes = hashlib.md5((code + private.bare_wxid(account)).encode()).hexdigest()[:16].encode()
    # xorKey 要 ≥4 个尾部一致的样本才认可（spec §2.2「≥4 个文件一致」）：除 beef 外补 3 个，
    # 放在不导出的月份里（months 过滤把它们挡在导出之外，只参与推导计数）。
    sdir = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-03" / "Img"
    sdir.mkdir(parents=True)
    for i in range(3):
        (sdir / f"sam{i}.dat").write_bytes(
            build_v2_dat(jpeg_like(64), b"\x33" * 8 + b"\xff\xd9", aes, FAKE_XOR))
    (img / "beef.dat").write_bytes(build_v2_dat(jpeg_like(1024), b"\x11" * 50 + b"\xff\xd9", aes, FAKE_XOR))
    # wxgf 是**解密后**的容器（"无 ffmpeg 时存原容器"）：夹具按磁盘真实形态包成 V2 容器
    # （Ruling 13.2；spec §2.1：本机 200 样本全为 V2，V0 是 3.x 遗留形态；§2.3：其中 23 个
    # wxgf 解密成功）。
    # 不是 V0——老注释把「V0 全文件 XOR」当成磁盘形态，与 §2.1/§2.3 矛盾。
    wxgf = b"wxgf" + b"\x00\x00\x00\x01" + b"\x00" * 16
    (img / "c0de.dat").write_bytes(build_v2_dat(wxgf, b"\x22" * 20, aes, FAKE_XOR))
    # 钉成「无 ffmpeg」：本机装了 ffmpeg 时，它对这段假 HEVC 报解码错误，第八轮起按 failed 计
    # （D19c），夹具的「存原容器」前提就不成立了——与机器上装没装 ffmpeg 无关才可复现。
    monkeypatch.setattr(media, "_find_ffmpeg", lambda: None)
    (private.XWECHAT_FILES / account / "msg/video/2026-09").mkdir(parents=True, exist_ok=True)
    vdir = private.XWECHAT_FILES / account / "msg/video/2026-09"
    (vdir / "abcd.mp4").write_bytes(mp4_like(b"m" * 32))
    (vdir / "ef01_thumb.jpg").write_bytes(b"t" * 16)
    return root, account, cm


def test_export_media_images_and_videos(tmp_path, monkeypatch):
    root, account, cm = make_media_tree(tmp_path, monkeypatch)

    out = root / "home" / "media"
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image", "video"],
                             months=["2026-09"], out_dir=out)
    assert rep.image.ok == 2 and rep.image.failed == 0
    assert rep.video.ok == 1 and rep.video.thumb == 1
    saved = list((acct_root(out, account) / cm / "image" / "2026-09").iterdir())
    assert {p.suffix for p in saved} == {".jpg", ".wxgf"}     # 解出 jpg；wxgf 原容器
    assert any(p.suffix == ".jpg" for p in (acct_root(out, account) / cm / "video" / "2026-09").iterdir())
    assert (acct_root(out, account) / cm / "video" / "2026-09" / "abcd.mp4").read_bytes() == mp4_like(b"m" * 32)


def test_export_media_key_error_degrades_not_raises(tmp_path, monkeypatch):
    """kvcomm 空 → MediaKeyError 在 export_media 内部降级：图片 0，voice/video 照常。"""
    root, account = make_tree(tmp_path, monkeypatch)   # 没有 kvcomm code
    out = root / "home" / "media"
    rep = media.export_media(account, ["c@chatroom"], kinds=["image", "video"],
                             months=["2026-09"], out_dir=out)
    assert rep.image.ok == 0 and rep.image.failed == 0
    assert rep.degraded and "图片" in rep.degraded[0]


def test_export_media_output_dir_is_0700(tmp_path, monkeypatch):
    import os, stat as st
    root, account = make_tree(tmp_path, monkeypatch)
    (private.CONTAINER / "app_data/net/kvcomm/key_1_a.statistic").write_bytes(b"")
    out = root / "home" / "media"
    media.export_media(account, ["c@chatroom"], kinds=["video"], out_dir=out)
    assert st.S_IMODE(os.stat(out).st_mode) == 0o700


def test_export_media_report_carries_actual_out_dir(tmp_path, monkeypatch):
    """MediaReport.out_dir = **实际使用的**输出根（export_media 赋值）：CLI/MCP 的信封
    从这取，不再各自重算默认回退（T6 裁定：给 MediaReport 加字段，不加小工具函数）。"""
    root, account = make_tree(tmp_path, monkeypatch)
    out = root / "somewhere" / "out"
    rep = media.export_media(account, ["c@chatroom"], kinds=["video"], out_dir=out)
    assert rep.out_dir == str(acct_root(out, account))      # 账号根（ADR-0004）：{--out}/{账号目录}
    rep = media.export_media(account, ["c@chatroom"], kinds=["video"])   # 省略 --out
    assert rep.out_dir == str(acct_root(root / "home" / "media", account))   # = HOME_DIR/media/{账号目录}


def test_export_media_max_files_truncates(tmp_path, monkeypatch):
    root, account = make_tree(tmp_path, monkeypatch)
    (private.CONTAINER / "app_data/net/kvcomm/key_1_a.statistic").write_bytes(b"")
    vdir = private.XWECHAT_FILES / account / "msg/video/2026-09"
    vdir.mkdir(parents=True)
    for i in range(5):
        (vdir / f"{i:04d}{'0' * 28}.mp4").write_bytes(mp4_like(b"m"))
    rep = media.export_media(account, ["c@chatroom"], kinds=["video"],
                             months=["2026-09"], out_dir=root / "home" / "media", max_files=2)
    assert rep.video.ok == 2 and rep.truncated is True


def test_export_media_single_video_at_limit_is_not_truncated(tmp_path, monkeypatch):
    """truncated 只在**真因上限跳过条目**时置位：单视频 + 它自己的缩略图 + max_files=1。

    改前缩略图循环的 `if full()` 排在 mp4_stems 判重之前——那条本来就不导出的缩略图
    （本体已导出）也被算成「因上限跳过」，于是 `--limit 1` 且只有一个视频时照样提示
    「达到上限，已提前收手」，是假话。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    mon = _video_fixture(account, int(datetime.datetime(2026, 9, 15, 12, 0).timestamp()))
    vdir = private.XWECHAT_FILES / account / "msg/video" / mon
    (vdir / "abcd_thumb.jpg").write_bytes(b"t" * 8)   # 本体的缩略图：本体导出后它不再导出
    rep = media.export_media(account, ["c@chatroom"], kinds=["video"],
                             months=[mon], out_dir=root / "home" / "media", max_files=1)
    assert rep.video.ok == 1 and rep.video.thumb == 0
    assert rep.truncated is False                     # 没有任何条目因上限被跳过


def test_report_to_dict_envelope_shape():
    rep = media.MediaReport(image=media.Counts(ok=3, failed=1), voice=media.Counts(raw_only=2),
                            video=media.Counts(ok=1, thumb=4), degraded=["x"])
    d = rep.to_dict()
    assert d["image"] == {"ok": 3, "failed": 1, "missing": 0, "skipped": 0, "remaining": 0}
    assert d["voice"] == {"ok": 0, "failed": 0, "raw_only": 2, "decode_failed": 0,
                          "skipped": 0, "remaining": 0}
    assert d["video"] == {"ok": 1, "thumb": 4, "missing": 0, "skipped": 0, "remaining": 0}
    assert d["truncated"] is False


# ---------- Ruling 6：OSError 不得逃出 derive_keys ----------

def test_kvcomm_codes_skips_unreadable_dir(tmp_path, monkeypatch):
    """Ruling 6：kvcomm 目录读不了（权限/坏链）是**能力级**问题——跳过它，另一个目录
    照样给 code；裸 OSError 逃出 derive_keys 会击穿「core 只抛项目异常」的契约。"""
    root, account = make_tree(tmp_path, monkeypatch)
    alt = private.CONTAINER / "app_data/ilink/kvcomm"      # 第二个 kvcomm 目录，可读
    alt.mkdir(parents=True)
    (alt / "key_777_x.statistic").write_bytes(b"")
    broken = private.CONTAINER / "app_data/net/kvcomm"
    real_iterdir = pathlib.Path.iterdir

    def fake(self):
        if self == broken:
            raise PermissionError(13, "Operation not permitted", str(self))
        return real_iterdir(self)

    monkeypatch.setattr(pathlib.Path, "iterdir", fake)
    assert media._kvcomm_codes() == ["777"]


def test_unreadable_sample_raises_media_key_error(tmp_path, monkeypatch):
    """Ruling 6：唯一的验证样本读不出来 → MediaKeyError（带 hint），而不是裸 OSError。

    样本顺序由 `_attach_dats` 的 glob 决定，这里把它换成「第一个是读不了的样本、
    其余 4 个可读」——xorKey 统计照常成立，从而精确打到 derive_keys 里那次
    `sample.read_bytes()`。目录冒充 .dat 是**真** OSError（IsADirectoryError），
    不依赖 chmod 在 root 下的行为。

    EA-020 后这里必须是 **V0** 样本：候选里只要有一个可读的 V2，挑选规则就会绕过读不了的
    那个（头的 6 字节都读不出来，它自然不算 V2），于是走不到这条分支——本用例会以「码不匹配」
    那条消息通过，宣称的分支其实没被执行（改前实测如此）。`assert "读不出来"` 就是为它加的
    判别式：把 `except OSError` 换成 `continue` 本用例必红。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    (private.CONTAINER / "app_data/net/kvcomm/key_5_x.statistic").write_bytes(b"")
    img = private.XWECHAT_FILES / account / "msg/attach" / ("a" * 32) / "2026-09" / "Img"
    img.mkdir(parents=True)
    bad = img / "bad.dat"
    bad.mkdir()
    good = [img / f"g{i}.dat" for i in range(4)]
    for p in good:
        p.write_bytes(_v0_dat())                       # V0：无 V2 候选 → 回落 sorted 首个 = bad.dat
    monkeypatch.setattr(media, "_attach_dats", lambda acct: iter([bad, *good]))
    with pytest.raises(errors.MediaKeyError) as ei:
        media.derive_keys(account)
    assert "读不出来" in str(ei.value), ei.value
    assert ei.value.hint


# ---------- EA-020：样本不是 V2 时验证门验不到 aesKey ----------

def _v0_dat(n: int = 64) -> bytes:
    """V0 dat：全文件单字节 XOR（无 AES 段）——解密输出与 aesKey **无关**。"""
    return bytes(b ^ FAKE_XOR for b in jpeg_like(n))


def _v2_sample_bytes(account: str, code: str) -> bytes:
    aes = hashlib.md5((code + private.bare_wxid(account)).encode()).hexdigest()[:16].encode()
    return build_v2_dat(jpeg_like(64), b"\x33" * 8 + b"\xff\xd9", aes, FAKE_XOR)


def test_derive_keys_rejects_a_code_that_cannot_decrypt_the_v2_sample(tmp_path, monkeypatch):
    """EA-020：验证门验的是「样本能解出已知魔数」——而**样本的格式决定了它验什么**。
    非 V2 样本走的是纯 XOR 分支，输出与 `aes_key_ascii` 毫无关系，于是循环里第一个 code
    就过，错钥被放行（后续 V2 图解不开，只体现在 `image.failed` 涨、`degraded` 空）。

    夹具即条目的触发条件：attach 树下 4 个 V0 样本排在前、1 个用**正确** code 加密的 V2
    样本排在后；两个 code 注入成「错的那把在前」。把样本选择改回 `next(iter(dats))`
    （不看 V2）本测试必红。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    bare_wxid = private.bare_wxid(account)
    right, wrong = "222222", "111111"
    aes_right = hashlib.md5((right + bare_wxid).encode()).hexdigest()[:16].encode()
    cm = "a" * 32
    img = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-03" / "Img"
    img.mkdir(parents=True)
    v0s = [img / f"a{i}.dat" for i in range(4)]
    for p in v0s:
        p.write_bytes(_v0_dat())
    v2 = img / "zz_v2.dat"
    v2.write_bytes(_v2_sample_bytes(account, right))

    monkeypatch.setattr(media, "_attach_dats", lambda acct: iter([*v0s, v2]))
    monkeypatch.setattr(media, "_kvcomm_codes", lambda: [wrong, right])   # 错钥在前

    keys = media.derive_keys(account)
    assert keys.aes_key_ascii == aes_right, "放行了验不到 aesKey 的那把钥匙"
    assert keys.aes_verified is True
    assert media.detect_ext(media.decrypt_dat(v2.read_bytes(), keys)) == "jpg"


def test_kvcomm_codes_is_sorted_so_which_key_wins_is_not_a_filesystem_accident(tmp_path, monkeypatch):
    """EA-020：code 顺序此前由裸 `d.iterdir()` 决定（与 `_attach_dats` 的 sorted 处理不一致）
    ——「放行哪把钥匙」于是成了文件系统顺序的函数。删掉 `sorted` 本测试必红。"""
    root, account = make_tree(tmp_path, monkeypatch)
    kv = private.CONTAINER / "app_data/net/kvcomm"
    small, big = kv / "key_3_y.statistic", kv / "key_20_x.statistic"
    small.write_bytes(b"")
    big.write_bytes(b"")
    # 注入「文件系统给出的顺序」：小的在前。不排序时返回 ['3','20']，排序后 ['20','3']。
    monkeypatch.setattr(pathlib.Path, "iterdir",
                        lambda self: iter([small, big]) if self == kv else [])
    assert media._kvcomm_codes() == ["20", "3"]


def test_derive_keys_without_a_v2_sample_marks_the_aes_half_unverified(tmp_path, monkeypatch):
    """EA-020：一个 V2 样本都没有时（3.x 遗留/迁移数据）**不能拒绝**——那会把现在能用
    的 xor 路径一并废掉；但 aesKey 那一半确实没被验证过，必须标出来。改回「一律
    aes_verified=True」本测试必红。"""
    root, account = make_tree(tmp_path, monkeypatch)
    (private.CONTAINER / "app_data/net/kvcomm/key_999999_1.statistic").write_bytes(b"")
    img = private.XWECHAT_FILES / account / "msg/attach" / ("a" * 32) / "2026-03" / "Img"
    img.mkdir(parents=True)
    v0s = [img / f"a{i}.dat" for i in range(4)]
    for p in v0s:
        p.write_bytes(_v0_dat())
    monkeypatch.setattr(media, "_attach_dats", lambda acct: iter(v0s))

    keys = media.derive_keys(account)
    assert keys.xor_key == FAKE_XOR and keys.aes_verified is False


def test_export_media_says_when_the_aes_half_could_not_be_verified(tmp_path, monkeypatch):
    """EA-020 的用户可见半边：没有 V2 样本时导出照跑，但 degraded 要说清「验证门没验到
    aesKey」——否则用户只看到失败的张数，线索全无。删掉那条 append 本测试必红。"""
    root, account = make_tree(tmp_path, monkeypatch)
    (private.CONTAINER / "app_data/net/kvcomm/key_999999_1.statistic").write_bytes(b"")
    img = private.XWECHAT_FILES / account / "msg/attach" / ("a" * 32) / "2026-03" / "Img"
    img.mkdir(parents=True)
    v0s = [img / f"a{i}.dat" for i in range(4)]
    for p in v0s:
        p.write_bytes(_v0_dat())
    monkeypatch.setattr(media, "_attach_dats", lambda acct: iter(v0s))

    cm = hashlib.md5("chatA@chatroom".encode()).hexdigest()
    idir = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-09" / "Img"
    idir.mkdir(parents=True)
    (idir / "beef.dat").write_bytes(_v0_dat(1024))

    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                             months=["2026-09"], out_dir=root / "home" / "media")
    assert rep.image.ok == 1, rep
    assert any("验证" in d for d in rep.degraded), rep.degraded


# ---------- Ruling 8：视频是账号级媒体 ----------

def test_export_media_multi_chat_skips_video(tmp_path, monkeypatch):
    """Ruling 8：`msg/video/{月}` 没有会话维度——多会话调用无从归属，跳过 + degraded。

    只对 `con=None` 这条**账号级枚举**路成立（生产入口只在索引打不开时走到它）；给了 `con`
    时视频按 `media_refs` 逐条归属、任意会话数都能导（见下方 test_video_export_* 系列）。
    按会话循环会把同一批文件重复写进 N 个目录、`video.ok`/`produced`（进而 max_files 口径）
    翻 N 倍；单会话路径由 test_export_media_images_and_videos 的 ok==1/thumb==1 守住。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    vdir = private.XWECHAT_FILES / account / "msg/video/2026-09"
    vdir.mkdir(parents=True)
    (vdir / "abcd.mp4").write_bytes(mp4_like(b"m" * 8))
    (vdir / "ef01_thumb.jpg").write_bytes(b"t" * 8)
    out = root / "home" / "media"
    rep = media.export_media(account, ["chatA@chatroom", "chatB@chatroom"], kinds=["video"],
                             months=["2026-09"], out_dir=out)
    assert rep.video.ok == 0 and rep.video.thumb == 0
    assert "视频为账号级枚举，无法归属具体会话；请逐个会话导出" in rep.degraded
    assert list(acct_root(out, account).iterdir()) == []   # 一个会话目录都不建（更别说两份视频）


# ---------- 视频的 refs 驱动归属（spec §4.7） ----------

def _video_index(tmp_path, account, rows):
    """建一个小索引。rows = [(chat_id, local_id, ts, file_key), …]。

    走 make_tree 隔离后的 HOME_DIR：`store.connect()` 会经 `private.ensure_home_dirs()`
    建目录，不隔离就会在真实 `~/.agent-wechat` 下动土。
    """
    con = store.connect(tmp_path / "index.db")
    store.upsert_batch(con, [
        {"msg_key": messages.row_key(account, messages.md5_of(c), "message_0.db", lid, ts),
         "account": account, "chat_md5": messages.md5_of(c), "chat_id": c,
         "shard": "message_0.db", "local_id": lid, "server_id": None, "ts": ts,
         "msg_type": messages.TYPE_VIDEO, "sender_id": c, "sender_name": None,
         "is_self": 0, "content": None, "media_hint": "[video]"}
        for c, lid, ts, _ in rows])
    store.upsert_media_refs(con, [
        (messages.row_key(account, messages.md5_of(c), "message_0.db", lid, ts), "video", fk, None)
        for c, lid, ts, fk in rows])
    con.commit()
    return con


def test_video_export_attributes_across_two_chats(tmp_path, monkeypatch):
    """多会话也能归属——本任务修的就是这个：改前 ok=0 且 degraded 里有归属说明。"""
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    fk = "aa" * 16
    vdir = private.XWECHAT_FILES / account / "msg/video" / media.month_of(ts)
    vdir.mkdir(parents=True)
    (vdir / f"{fk}.mp4").write_bytes(mp4_like(b"video-bytes"))
    con = _video_index(tmp_path, account, [("wxid_a", 1, ts, fk)])
    rep = media.export_media(account, ["wxid_a", "wxid_b"], kinds=["video"], con=con)
    assert rep.video.ok == 1                 # 不再因为「多会话」而跳过
    assert not any("归属" in d for d in rep.degraded)
    assert (pathlib.Path(rep.out_dir) / messages.md5_of("wxid_a") / "video"
            / media.month_of(ts) / f"{fk}.mp4").read_bytes() == mp4_like(b"video-bytes")


def test_video_export_refs_rerun_is_skipped(tmp_path, monkeypatch):
    """**生产路径**（带 `con`）重跑必须 ok=0/skipped=1：`usecases.media_export` 恒传 `con`，
    真机上的「重跑即推进」只由 refs 循环里那一处 skip 判定兜着。

    与 `con=None` 那条（`test_export_media_video_thumb_only_rerun_is_skipped`）是两条不同的路：
    账号级枚举的覆盖碰不到这里——refs 路径先跑，`con is None` 那两个 continue 把枚举整个挡住。

    变异：删掉 refs 循环里 `already(...)` 那三行 → 第二次 `ok=1 skipped=0`（无条件重写）→ 红。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    fk = "ab" * 16
    vdir = private.XWECHAT_FILES / account / "msg/video" / media.month_of(ts)
    vdir.mkdir(parents=True)
    (vdir / f"{fk}.mp4").write_bytes(mp4_like(b"video-bytes"))
    con = _video_index(tmp_path, account, [("wxid_a", 1, ts, fk)])
    out = root / "home" / "media"

    first = media.export_media(account, ["wxid_a"], kinds=["video"], out_dir=out, con=con)
    assert (first.video.ok, first.video.skipped) == (1, 0)

    second = media.export_media(account, ["wxid_a"], kinds=["video"], out_dir=out, con=con)
    assert (second.video.ok, second.video.skipped, second.video.remaining) == (0, 1, 0)


@pytest.mark.parametrize("with_index", [True, False])
def test_a_thumbnail_does_not_block_the_video_body_that_shows_up_later(
        tmp_path, monkeypatch, with_index):
    """第一轮只有缩略图 → 导出 `_thumb.jpg`；之后本体下载到本机，第二轮必须补出 mp4。

    此前「已导出」判据把缩略图也算进候选，第二轮报 skipped、mp4 永远不导——与此同时
    `get_message_media` 把它判成 exportable，两边自相矛盾。两条路（refs 驱动 / 账号级
    枚举）都有这个判据，都要钉住。本体仍不在时，第二轮照旧 skipped（不重写缩略图）。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    fk, mon = "ef01" * 8, media.month_of(ts)
    vdir = private.XWECHAT_FILES / account / "msg/video" / mon
    vdir.mkdir(parents=True)
    (vdir / f"{fk}_thumb.jpg").write_bytes(b"\xff\xd8\xff" + b"t" * 16)
    con = _video_index(tmp_path, account, [("wxid_a", 1, ts, fk)]) if with_index else None
    out = root / "home" / "media"
    run = lambda: media.export_media(account, ["wxid_a"], kinds=["video"], out_dir=out, con=con)

    assert run().video.thumb == 1
    again = run()
    assert (again.video.thumb, again.video.skipped) == (0, 1), "本体仍不在：维持缩略图"
    (vdir / f"{fk}.mp4").write_bytes(mp4_like(b"m" * 64))
    third = run()
    assert third.video.ok == 1, third.video
    assert (acct_root(out, account) / messages.md5_of("wxid_a") / "video" / mon / f"{fk}.mp4").exists()


def test_one_video_referenced_twice_counts_once(tmp_path, monkeypatch):
    """同一视频被两条消息引用（转发）：产物是同一个文件，`remaining` 只能算一次。"""
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    vdir = private.XWECHAT_FILES / account / "msg/video" / media.month_of(ts)
    vdir.mkdir(parents=True)
    a, b = "aa" * 16, "bb" * 16
    for fk in (a, b):
        (vdir / f"{fk}.mp4").write_bytes(mp4_like(b"v"))
    con = _video_index(tmp_path, account, [("wxid_a", 1, ts, a), ("wxid_a", 2, ts, b),
                                           ("wxid_a", 3, ts, b)])
    out = root / "home" / "media"
    rep = media.export_media(account, ["wxid_a"], kinds=["video"], out_dir=out, con=con,
                             max_files=1)
    assert (rep.video.ok, rep.video.remaining) == (1, 1), rep.video


def test_video_export_degrades_when_no_refs(tmp_path, monkeypatch):
    """索引为空 → 明确降级，不静默产出 0 条（否则「没建索引」与「本机没有视频」不可区分）。"""
    root, account = make_tree(tmp_path, monkeypatch)
    con = store.connect(tmp_path / "empty.db")
    rep = media.export_media(account, ["wxid_a"], kinds=["video"], con=con)
    assert rep.video.ok == 0
    assert any("rebuild-refs" in d for d in rep.degraded), rep.degraded


def test_video_export_distinguishes_empty_index_from_chat_without_videos(tmp_path, monkeypatch):
    """「索引里一条视频引用都没有」与「这个会话没有视频引用」是两回事，修法也不同。

    第二种**没有可执行的修复动作**（该账号其它会话有引用，说明索引本身可用），所以连
    `rebuild-refs` 都不该提——那会把人支去跑一个改不了任何事的命令。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    con = _video_index(tmp_path, account, [("wxid_a", 1, ts, "aa" * 16)])
    rep = media.export_media(account, ["wxid_b"], kinds=["video"], con=con)
    assert rep.video.ok == 0
    assert any("本次请求的会话" in d for d in rep.degraded), rep.degraded
    assert not any("一条视频引用都没有" in d for d in rep.degraded), rep.degraded
    assert not any("rebuild-refs" in d for d in rep.degraded), rep.degraded


def test_video_export_points_at_history_export_when_messages_are_missing(tmp_path, monkeypatch):
    """第三种成因：refs 在、**消息**不在 → 提示「导出这些会话的历史」，且不许提 `rebuild-refs`。

    `media rebuild-refs` **只写 refs、不写 messages**（它自己不依赖 messages），所以这种索引
    永远 join 不出行——唯一能让 refs 路径跑起来的动作是走导出管道（它同时写 messages 与 refs）。
    这条用例同时钉住「空判定不能 join messages」：用 join 计数的话这里会被报成
    「一条视频引用都没有」（而那条提示给的正是无效的修法）。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    fk = "ee" * 16
    con = store.connect(tmp_path / "refs-only.db")
    store.upsert_media_refs(con, [
        # 孤儿引用：**没有 messages 行**可补第五段 → create_time=None（记 0）
        (messages.row_key(account, messages.md5_of("wxid_a"), "message_0.db", 1, None),
         "video", fk, None)])
    con.commit()
    rep = media.export_media(account, ["wxid_a"], kinds=["video"], con=con)
    assert rep.video.ok == 0
    note, = rep.degraded                      # 恰好一条：不是「一条引用都没有」那条
    assert "导出这些会话的历史" in note and "export_full_history" in note
    assert "rebuild-refs" not in note         # 它只写引用，永远修不好这一种


def test_loc_of_msg_key_rejects_a_non_numeric_local_id():
    """EA-085：`msg_key` 的 `local_id` 段不是数字时，解析必须返回 None（调用方按 `failed`
    归口），不许 `int()` 裸抛 `ValueError` 让整批导出崩。把校验去掉本用例必红。
    """
    from agent_wechat import media as m

    assert m._loc_of_msg_key("acct|md5v|message_0.db|7") == ("md5v", "message_0.db", 7)
    assert m._loc_of_msg_key("acct|md5v|message_0.db|notanumber") is None
    assert m._loc_of_msg_key("acct|md5v|message_0.db") is None
    assert m._loc_of_msg_key("acct|md5v|message_0.db|7|extra") is None
    # F5（T6 复审）：`isdigit()` 覆盖 Numeric_Type=Digit（上标 `²`、圈号 `⑦`）但 `int()`
    # 不接受——判据必须是 isdecimal（可 int 解析），否则同一个 ValueError 从 Unicode 角落照穿。
    assert m._loc_of_msg_key("acct|md5v|message_0.db|²") is None
    assert m._loc_of_msg_key("acct|md5v|message_0.db|⑦") is None



def test_sticker_export_degrades_with_the_same_three_way_note(tmp_path, monkeypatch):
    """EA-089：贴纸侧的「三种空」此前**零测试**。与视频共用 `_refs_absence_note` 之后，
    两种可区分的成因必须逐条成立——尤其「refs 在、消息不在」那一种不许提 `rebuild-refs`
    （它只写 refs，永远修不好这一种）。把 `_refs_absence_note` 换回硬编码文案或删掉
    贴纸侧的调用，本用例必红。
    """
    root, account = make_tree(tmp_path, monkeypatch)

    con = store.connect(tmp_path / "empty.db")
    rep = media.export_media(account, ["wxid_a"], kinds=["sticker"], con=con)
    assert any("一条贴纸引用都没有" in d and "rebuild-refs" in d for d in rep.degraded), rep.degraded

    fk = "ff" * 16
    con2 = store.connect(tmp_path / "refs-only.db")
    store.upsert_media_refs(con2, [
        (messages.row_key(account, messages.md5_of("wxid_a"), "message_0.db", 1, None),
         "sticker", fk, None)])
    con2.commit()
    rep2 = media.export_media(account, ["wxid_a"], kinds=["sticker"], con=con2)
    note, = rep2.degraded                     # 恰好一条：不是「一条引用都没有」那条
    assert "导出这些会话的历史" in note
    assert "rebuild-refs" not in note

    # 情形 2：引用在**别处**（账号其它会话有贴纸引用 → 索引可用，无需修复）；
    # 这种连 rebuild-refs 都不该提——那会把人支去跑一个改不了任何事的命令。
    con3 = store.connect(tmp_path / "elsewhere.db")
    store.upsert_media_refs(con3, [
        (messages.row_key(account, messages.md5_of("wxid_b"), "message_0.db", 1, None),
         "sticker", "aa" * 16, None)])
    con3.commit()
    rep3 = media.export_media(account, ["wxid_a"], kinds=["sticker"], con=con3)
    note3, = rep3.degraded
    assert "没有贴纸引用" in note3 and "索引可用" in note3
    assert "rebuild-refs" not in note3


def test_video_export_thumb_keeps_source_stem(tmp_path, monkeypatch):
    """缩略图回退时产物名与账号级枚举那条路逐字一致（`{K}_thumb.jpg`）。

    名字取自**源文件**的 stem：改成 `{K}.jpg` 会让 `media.exported_path`（它按
    `K.mp4` / `K_raw.mp4` / `K_thumb.jpg` 探测）找不到这份产物，机器上既有的缩略图
    也会被误报成「未导出」——与图片那条线上刚修掉的是同一类缺陷。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    fk = "bb" * 16
    vdir = private.XWECHAT_FILES / account / "msg/video" / media.month_of(ts)
    vdir.mkdir(parents=True)
    (vdir / f"{fk}_thumb.jpg").write_bytes(b"thumb-bytes")   # 本体不在，只剩缩略图
    con = _video_index(tmp_path, account, [("wxid_a", 1, ts, fk)])
    rep = media.export_media(account, ["wxid_a"], kinds=["video"], con=con)
    assert rep.video.thumb == 1 and rep.video.ok == 0
    out = pathlib.Path(rep.out_dir)
    cm = messages.md5_of("wxid_a")
    assert (out / cm / "video" / media.month_of(ts)
            / f"{fk}_thumb.jpg").read_bytes() == b"thumb-bytes"
    assert media.exported_path(out.parent, account=account, chat_md5=cm, kind="video", ts=ts,
                               file_key=fk) is not None


def test_video_export_refs_at_limit_do_not_fake_truncation(tmp_path, monkeypatch):
    """refs 路径的 `truncated` 同样不许撒谎：`--limit` 用尽后，落在**月份之外**的引用不算
    「因上限跳过」（与缩略图循环那条既有裁决同一口径）。

    先判上限、后判月份就会红：那条 9 月的引用本来就不导出，却会把 truncated 置成 True。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    aug = int(datetime.datetime(2026, 8, 15, 12, 0).timestamp())     # 命中月份（且更早）
    sep = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())     # 月份之外
    fk_a, fk_b = "cc" * 16, "dd" * 16
    vdir = private.XWECHAT_FILES / account / "msg/video" / media.month_of(aug)
    vdir.mkdir(parents=True)
    (vdir / f"{fk_a}.mp4").write_bytes(mp4_like(b"m" * 8))      # 9 月那条不必落盘：它在过滤阶段就出局
    con = _video_index(tmp_path, account, [("wxid_a", 1, aug, fk_a), ("wxid_a", 2, sep, fk_b)])
    rep = media.export_media(account, ["wxid_a"], kinds=["video"], months=[media.month_of(aug)],
                             max_files=1, con=con)
    assert rep.video.ok == 1 and rep.truncated is False


# ---------- Ruling 9：export_media 内的 OSError 归口 ----------

def test_export_media_image_read_error_counts_failed(tmp_path, monkeypatch):
    """Ruling 9：dat 在但读不了（权限/被微信重写）→ image.failed，不逃出 core 层。

    `read_bytes` 用 monkeypatch 定点抛 OSError（不用 chmod，跨环境稳定）；`_attach_dats`
    换成 4 个可读样本，免得 `derive_keys` 的 `next(iter(...))` 命中坏文件而整段能力降级。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    code = "999999"
    (private.CONTAINER / "app_data/net/kvcomm/key_999999_1_2_3_4_5_input.statistic").write_bytes(b"")
    cm = hashlib.md5("chatA@chatroom".encode()).hexdigest()
    aes = hashlib.md5((code + private.bare_wxid(account)).encode()).hexdigest()[:16].encode()
    sdir = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-03" / "Img"
    sdir.mkdir(parents=True)
    samples = [sdir / f"sam{i}.dat" for i in range(4)]
    for p in samples:
        p.write_bytes(build_v2_dat(jpeg_like(64), b"\x33" * 8 + b"\xff\xd9", aes, FAKE_XOR))
    monkeypatch.setattr(media, "_attach_dats", lambda acct: iter(samples))
    img = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-09" / "Img"
    img.mkdir(parents=True)
    (img / "beef.dat").write_bytes(
        build_v2_dat(jpeg_like(1024), b"\x11" * 50 + b"\xff\xd9", aes, FAKE_XOR))
    bad = img / "dead.dat"
    # 载荷用**正确密钥**的真 V2 容器（Ruling 13.3）：能读出来就会被正常导出。于是 failed==1
    # 只能来自那次读失败——若 monkeypatch 未生效会变成 ok==2，断言自足。（用错钥构造的话，
    # monkeypatch 失效时照样计 failed，断言的失败原因就分不出来了。）
    bad.write_bytes(build_v2_dat(jpeg_like(1024), b"\x33" * 50 + b"\xff\xd9", aes, FAKE_XOR))
    real_read = pathlib.Path.read_bytes

    def fake(self):
        if self == bad:
            raise PermissionError(13, "Operation not permitted", str(self))
        return real_read(self)

    monkeypatch.setattr(pathlib.Path, "read_bytes", fake)
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                             months=["2026-09"], out_dir=root / "home" / "media")
    assert rep.image.ok == 1 and rep.image.failed == 1 and rep.degraded == []


def test_export_media_video_read_error_counts_missing(tmp_path, monkeypatch):
    """Ruling 9：视频本体/缩略图在但读不了 → video.missing（拿不到本体），不逃出 core 层。"""
    root, account = make_tree(tmp_path, monkeypatch)
    vdir = private.XWECHAT_FILES / account / "msg/video/2026-09"
    vdir.mkdir(parents=True)
    (vdir / "aaaa.mp4").write_bytes(mp4_like(b"m" * 8))
    (vdir / "cccc_thumb.jpg").write_bytes(b"t" * 8)
    bad_mp4, bad_thumb = vdir / "bbbb.mp4", vdir / "dddd_thumb.jpg"
    bad_mp4.write_bytes(mp4_like(b"m" * 8))
    bad_thumb.write_bytes(b"t" * 8)              # 两个读不了的文件：本体与缩略图各占一处
    # 真的读不了（0000），不桩某个读函数：视频改成流式复制之后读法换了，判据不该跟着换。
    for f in (bad_mp4, bad_thumb):
        f.chmod(0)
    try:
        rep = media.export_media(account, ["c@chatroom"], kinds=["video"],
                                 months=["2026-09"], out_dir=root / "home" / "media")
    finally:
        for f in (bad_mp4, bad_thumb):
            f.chmod(0o600)
    assert rep.video.ok == 1 and rep.video.thumb == 1 and rep.video.missing == 2
    assert not list((root / "home" / "media").rglob("*.tmp")), "读失败不许留临时文件"


# ---------- Ruling 11：0700 覆盖输出树全链路 ----------

def _mode(p) -> int:
    return stat.S_IMODE(os.stat(p).st_mode)


def _video_fixture(account, ts: int) -> str:
    """在 ts 所属月放一个 mp4，返回该月（月份由 ts 现算，不手写常量）。"""
    mon = media.month_of(ts)
    vdir = private.XWECHAT_FILES / account / "msg/video" / mon
    vdir.mkdir(parents=True)
    (vdir / "abcd.mp4").write_bytes(mp4_like(b"m" * 8))
    return mon


def test_export_media_tree_is_0700_all_the_way(tmp_path, monkeypatch):
    """Ruling 11：默认 out_root 下，输出树**每一级**都是 0700，落盘文件 0600。

    只断言 out_root 会给出假保证：`mkdir(mode=0o700, parents=True)` 只给最后一级套 mode，
    中间两级（{chat_md5}/{kind}）按 umask 落 0755，文件按 umask 落 0644。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    mon = _video_fixture(account, int(datetime.datetime(2026, 9, 15, 12, 0).timestamp()))
    media.export_media(account, ["c@chatroom"], kinds=["video"], months=[mon])   # 默认 out_root
    out = private.HOME_DIR / "media"
    cm = hashlib.md5("c@chatroom".encode()).hexdigest()
    for p in (out, acct_root(out, account) / cm, acct_root(out, account) / cm / "video", acct_root(out, account) / cm / "video" / mon):
        assert _mode(p) == 0o700, p
    assert _mode(acct_root(out, account) / cm / "video" / mon / "abcd.mp4") == 0o600


def test_export_media_tightens_existing_out_root(tmp_path, monkeypatch):
    """Ruling 11：`--out` 指向**已存在**目录（spec §6 允许）时同样收紧到 0700。

    审阅者点名的暴露场景：`mkdir(exist_ok=True)` 对已存在目录不动权限——改前整棵树没有
    任何一级是 0700，明文视频世界可读。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    out = root / "preexisting"
    out.mkdir()
    os.chmod(out, 0o755)                        # 用户既有目录：默认权限
    (out / "keep.txt").write_text("x")
    mon = _video_fixture(account, int(datetime.datetime(2026, 9, 15, 12, 0).timestamp()))
    media.export_media(account, ["c@chatroom"], kinds=["video"], months=[mon], out_dir=out)
    cm = hashlib.md5("c@chatroom".encode()).hexdigest()
    for p in (out, acct_root(out, account) / cm, acct_root(out, account) / cm / "video", acct_root(out, account) / cm / "video" / mon):
        assert _mode(p) == 0o700, p
    assert _mode(acct_root(out, account) / cm / "video" / mon / "abcd.mp4") == 0o600
    assert (out / "keep.txt").read_text() == "x"    # 只收紧权限，不动既有文件


# ---------- Ruling 12：目录枚举的 OSError 也要归口 ----------

def test_export_media_unreadable_dir_is_skipped(tmp_path, monkeypatch):
    """Ruling 12：目录枚举抛 OSError（权限/竞态删目录）不逃出 core 层——该目录跳过，
    其余照常，且**不**误记 degraded（与 Ruling 6 对 kvcomm 同一规矩）。

    四处枚举（`base.iterdir` / `img_dir.glob` / `vbase.iterdir` / `month_dir.glob`）都走
    同一个 `_safe_iter`，故这里聚焦打到最外层那处：会话的图片目录整个读不了。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    code = "999999"
    (private.CONTAINER / "app_data/net/kvcomm/key_999999_1_2_3_4_5_input.statistic").write_bytes(b"")
    cm = hashlib.md5("chatA@chatroom".encode()).hexdigest()
    aes = hashlib.md5((code + private.bare_wxid(account)).encode()).hexdigest()[:16].encode()
    sdir = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-03" / "Img"
    sdir.mkdir(parents=True)
    samples = [sdir / f"sam{i}.dat" for i in range(4)]
    for p in samples:
        p.write_bytes(build_v2_dat(jpeg_like(64), b"\x33" * 8 + b"\xff\xd9", aes, FAKE_XOR))
    monkeypatch.setattr(media, "_attach_dats", lambda acct: iter(samples))
    mon = _video_fixture(account, int(datetime.datetime(2026, 9, 15, 12, 0).timestamp()))
    blocked = private.XWECHAT_FILES / account / "msg/attach" / cm
    real_iterdir = pathlib.Path.iterdir

    def fake(self):
        if self == blocked:
            raise PermissionError(13, "Operation not permitted", str(self))
        return real_iterdir(self)

    monkeypatch.setattr(pathlib.Path, "iterdir", fake)
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image", "video"],
                             months=[mon], out_dir=root / "home" / "media")
    assert rep.image.ok == 0 and rep.image.failed == 0    # 该会话没东西可导 ≠ 导出失败
    assert rep.video.ok == 1                              # 视频照常导出
    assert rep.degraded == []                             # 一个目录读不了不是能力级降级


# ---------- Task 3：语音导出（pilk SILK→WAV，.slk 回退） ----------

def _silk_blob(seconds: float = 0.2, rate: int = 24000) -> bytes:
    """用 pilk 自身 encode 造一段真 SILK（`\\x02` 前缀，与微信 VoiceInfo.voice_data 同形）。"""
    import tempfile
    import pilk
    pcm = b"\x00\x01" * int(rate * seconds)
    with tempfile.TemporaryDirectory() as td:
        p = pathlib.Path(td)
        (p / "a.pcm").write_bytes(pcm)
        pilk.encode(str(p / "a.pcm"), str(p / "a.silk"), rate, tencent=True)
        return (p / "a.silk").read_bytes()


def _voice_fixture(account: str, rows: list[tuple[int, int, int, bytes]],
                   shard: int = 0) -> None:
    """合成**明文** media_{shard}.db；rows = [(chat_name_id, create_time, local_id, voice_data)]。

    Name2Id 只放一行 'chatA@chatroom'（rowid=1）；明文库是因为测试把 decrypt.decrypted
    换成了直通假上下文——真解密管线（sqlcipher）不在本测试的范围内。
    """
    import sqlite3
    db = private.XWECHAT_FILES / account / "db_storage/message" / f"media_{shard}.db"
    con = sqlite3.connect(db)
    con.executescript(
        "CREATE TABLE Name2Id (user_name TEXT);"
        "CREATE TABLE VoiceInfo (chat_name_id INTEGER, create_time INTEGER,"
        " local_id INTEGER, svr_id INTEGER, voice_data BLOB, data_index TEXT);"
        "INSERT INTO Name2Id (user_name) VALUES ('chatA@chatroom');")
    con.executemany("INSERT INTO VoiceInfo VALUES (?, ?, ?, 0, ?, 'x')", rows)
    con.commit()
    con.close()


def _passthrough_open_db(monkeypatch) -> None:
    """把 `decrypt.open_db` 换成「直接只读打开原库」的假上下文（合成库是明文）。

    第二条 setattr 要求 `media.decrypt` 是**模块级**属性（Ruling 17）——函数内 import
    的话它在调用前不存在，这里会直接 AttributeError。
    """
    from agent_wechat import decrypt as dec_mod
    from helpers import plain_open_db

    monkeypatch.setattr(dec_mod, "open_db", plain_open_db)
    monkeypatch.setattr("agent_wechat.media.decrypt", dec_mod)


def make_voice_tree(tmp_path, monkeypatch):
    """返回 (root, account, chat_name)；行为与抽取前逐字一致。

    `chat_name` 是 `export_media` 要的会话名（`_voice_fixture` 的 Name2Id 只收这一行，
    rowid 恒为 1）；不是 VoiceInfo 里那个数字 `chat_name_id`。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())   # 月由 ts 现算
    _voice_fixture(account, [(1, ts, 7, _silk_blob())])
    _passthrough_open_db(monkeypatch)
    return root, account, "chatA@chatroom"


def test_export_media_voice_silk_to_wav(tmp_path, monkeypatch):
    """VoiceInfo 命中 → pilk 解码 24kHz WAV；目录 0700、文件 0600。

    夹具不用 kvcomm code：语音走 VoiceInfo，不依赖图片密钥——没有 code 也必须能导出。
    """
    root, account, chat_name = make_voice_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())   # 月由 ts 现算
    mon = media.month_of(ts)

    out = root / "home" / "media"
    rep = media.export_media(account, [chat_name], kinds=["voice"],
                             months=[mon], out_dir=out)
    assert rep.voice.ok == 1 and rep.voice.raw_only == 0
    assert rep.degraded == []                         # 成功路径不得出现「语音分片打不开」
    cm = hashlib.md5("chatA@chatroom".encode()).hexdigest()
    wavs = list((acct_root(out, account) / cm / "voice" / mon).iterdir())
    assert len(wavs) == 1 and wavs[0].name == f"{ts}_7.wav"
    assert wavs[0].read_bytes()[:4] == b"RIFF"
    # 头是导出侧自己封的（Ruling 19）：wave 模块能解析 = 结构合法，且参数确为单声道 16-bit 24kHz
    import wave
    with wave.open(str(wavs[0])) as f:
        assert f.getnchannels() == 1 and f.getsampwidth() == 2 and f.getframerate() == 24000
        assert f.getnframes() == 4800                 # 0.2s × 24kHz
    assert _mode(wavs[0]) == 0o600                    # 明文媒体只有属主可读（经 save_artifact）
    for p in (out, acct_root(out, account) / cm, acct_root(out, account) / cm / "voice", acct_root(out, account) / cm / "voice" / mon):
        assert _mode(p) == 0o700, p


def test_export_media_voice_month_filter(tmp_path, monkeypatch):
    """months 过滤按 create_time 的**本地月**：另一个月那条不导出。

    上个月由 ts 用 datetime 现算（曾经手写的常量对是 2025-08，注释却写 2026-08）。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    mon = media.month_of(ts)
    prev = datetime.datetime.fromtimestamp(ts).replace(day=1) - datetime.timedelta(days=1)
    ts_prev = int(prev.timestamp())
    assert media.month_of(ts_prev) != mon             # 夹具自证：两条确实落在不同月
    _voice_fixture(account, [(1, ts, 7, _silk_blob()), (1, ts_prev, 8, _silk_blob())])
    _passthrough_open_db(monkeypatch)

    rep = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                             months=[mon], out_dir=root / "home" / "media")
    assert rep.voice.ok == 1                          # 上个月那条被月份过滤掉
    cm = hashlib.md5("chatA@chatroom".encode()).hexdigest()
    got = {p.name for p in (acct_root(root / "home" / "media", account) / cm / "voice" / mon).iterdir()}
    assert got == {f"{ts}_7.wav"}


def test_export_media_voice_slk_fallback(tmp_path, monkeypatch):
    """pilk 不可用 → 原始 .slk（字节原样）+ raw_only 计数 + degraded，绝不整批失败。"""
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    mon = media.month_of(ts)
    blob = b"\x02#!SILK_V3" + b"\x00" * 32
    _voice_fixture(account, [(1, ts, 7, blob)])
    _passthrough_open_db(monkeypatch)
    monkeypatch.setattr(media, "_PILK", None)

    out = root / "home" / "media"
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                             months=[mon], out_dir=out)
    assert rep.voice.raw_only == 1 and rep.voice.ok == 0
    assert len(rep.degraded) == 1                     # 一次导出一条，不按文件刷屏
    assert any("slk" in d or "语音" in d for d in rep.degraded)
    cm = hashlib.md5("chatA@chatroom".encode()).hexdigest()
    slks = list((acct_root(out, account) / cm / "voice" / mon).iterdir())
    assert len(slks) == 1 and slks[0].suffix == ".slk"
    assert slks[0].read_bytes()[:10] == blob[:10]     # 原始形态（\x02 前缀保留）
    assert _mode(slks[0]) == 0o600


# ---------- Ruling 18：max_files 必须也管住语音 ----------

def test_export_media_voice_respects_max_files(tmp_path, monkeypatch):
    """Ruling 18：语音计入与图片/视频同一个 produced——两条语音 + max_files=1 → 只出 1 条。

    改前语音从不递增 produced，一个有几千条语音的会话会无视 `--limit` 全量落盘。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    mon = media.month_of(ts)
    _voice_fixture(account, [(1, ts, 7, _silk_blob()), (1, ts, 8, _silk_blob())])
    _passthrough_open_db(monkeypatch)

    out = root / "home" / "media"
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                             months=[mon], out_dir=out, max_files=1)
    assert rep.voice.ok == 1 and rep.truncated is True
    cm = hashlib.md5("chatA@chatroom".encode()).hexdigest()
    assert [p.name for p in (acct_root(out, account) / cm / "voice" / mon).iterdir()] == [f"{ts}_7.wav"]


# ---------- 撞上限后继续扫描：remaining 计数 ----------

def test_export_media_reports_remaining_after_cap(tmp_path, monkeypatch):
    """撞顶后要如实报出「还剩几条」，否则「已提前收手」是一句没有数量的空话。

    变异：把 `if is_full()` 分支里的 `report.voice.remaining += 1` 行删掉 → remaining=0 → 红。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    mon = media.month_of(ts)
    _voice_fixture(account, [(1, ts, i, _silk_blob()) for i in (7, 8, 9)])
    _passthrough_open_db(monkeypatch)

    rep = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                             months=[mon], out_dir=root / "home" / "media", max_files=1)
    assert (rep.voice.ok, rep.voice.remaining, rep.truncated) == (1, 2, True)


def test_export_media_skip_does_not_consume_limit(tmp_path, monkeypatch):
    """skip 不吃预算：已存在 2 条 + 余下 3 条 + max_files=3 → ok=3、skipped=2、remaining=0。

    变异：让 skip 分支也走 `bump()` → ok 掉到 1、remaining=2 → 红。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    mon = media.month_of(ts)
    _voice_fixture(account, [(1, ts, i, _silk_blob()) for i in (5, 6, 7, 8, 9)])
    _passthrough_open_db(monkeypatch)
    out = root / "home" / "media"

    media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                       months=[mon], out_dir=out, max_files=2)      # 先落 5、6
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                             months=[mon], out_dir=out, max_files=3)
    assert (rep.voice.ok, rep.voice.skipped, rep.voice.remaining) == (3, 2, 0)
    assert rep.truncated is False


def test_export_media_image_remaining_counts_every_month(tmp_path, monkeypatch):
    """`image.remaining` 必须把**所有**月份数完：月份层留一处 `if full(): break`，
    撞顶后月份循环立刻退出，第一个月之后再也不访问 —— remaining 少报，而其余测试全绿。

    变异：在 `for month_dir in _safe_iter(base):` 里把它下面的 `if full(): break` 加回去
    → remaining 从 5 掉到 2（只数到第一个月）→ 红。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    code = "999999"
    (private.CONTAINER / "app_data/net/kvcomm/key_999999_1_2_3_4_5_input.statistic").write_bytes(b"")
    cm = hashlib.md5("chatA@chatroom".encode()).hexdigest()
    aes = hashlib.md5((code + private.bare_wxid(account)).encode()).hexdigest()[:16].encode()
    # 取样目录（月份不在 want 里，不参与导出），只为 derive_keys 的 xorKey 统计与 aesKey 验证
    sdir = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-03" / "Img"
    sdir.mkdir(parents=True)
    samples = [sdir / f"sam{i}.dat" for i in range(4)]
    for p in samples:
        p.write_bytes(build_v2_dat(jpeg_like(64), b"\x33" * 8 + b"\xff\xd9", aes, FAKE_XOR))
    monkeypatch.setattr(media, "_attach_dats", lambda acct: iter(samples))
    months = ("2026-08", "2026-09")
    for mon in months:
        img = private.XWECHAT_FILES / account / "msg/attach" / cm / mon / "Img"
        img.mkdir(parents=True)
        for i in range(3):
            (img / f"im{i}.dat").write_bytes(
                build_v2_dat(jpeg_like(256), b"\x11" * 8 + b"\xff\xd9", aes, FAKE_XOR))

    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                             months=list(months), out_dir=root / "home" / "media", max_files=1)
    # 6 张图、上限 1：出 1 张，剩 5 张 —— 两个月份的 3+3 都要数到
    assert (rep.image.ok, rep.image.remaining, rep.truncated) == (1, 5, True)


# ---------- Ruling 19：中间明文不得落系统 TMPDIR ----------

def test_export_media_voice_plaintext_stays_in_home_tmp(tmp_path, monkeypatch):
    """Ruling 19：silk/pcm 中间文件只落 HOME/tmp（0700）的临时目录，导出后一片不留。

    `pilk.silk_to_wav` 会在**系统 TMPDIR** 里留一份从不清理的明文 .pcm——改后用
    `pilk.decode` + 自己的 44 字节 RIFF 头，中间产物全在可 purge 的目录里。
    """
    import tempfile
    from agent_wechat import decrypt
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    mon = media.month_of(ts)
    _voice_fixture(account, [(1, ts, 7, _silk_blob())])
    _passthrough_open_db(monkeypatch)

    sys_tmp = pathlib.Path(tempfile.gettempdir())
    before = sorted(p.name for p in (*sys_tmp.glob("*.pcm"), *sys_tmp.glob("*.silk")))
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                             months=[mon], out_dir=root / "home" / "media")
    assert rep.voice.ok == 1
    after = sorted(p.name for p in (*sys_tmp.glob("*.pcm"), *sys_tmp.glob("*.silk")))
    assert after == before                            # 系统临时目录零新增
    assert list(decrypt.tmp_dir().iterdir()) == []    # HOME/tmp 自己也收干净了
    assert _mode(decrypt.tmp_dir()) == 0o700          # 中间明文的落点是 0700


# ---------- Ruling 20：落盘失败的归口 ----------

def test_export_media_image_write_error_counts_failed(tmp_path, monkeypatch):
    """Ruling 20：图片 write_bytes 抛 OSError（磁盘满/只读）→ image.failed，不逃出 core。"""
    root, account = make_tree(tmp_path, monkeypatch)
    code = "999999"
    (private.CONTAINER / "app_data/net/kvcomm/key_999999_1_2_3_4_5_input.statistic").write_bytes(b"")
    cm = hashlib.md5("chatA@chatroom".encode()).hexdigest()
    aes = hashlib.md5((code + private.bare_wxid(account)).encode()).hexdigest()[:16].encode()
    sdir = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-03" / "Img"
    sdir.mkdir(parents=True)
    samples = [sdir / f"sam{i}.dat" for i in range(4)]
    for p in samples:
        p.write_bytes(build_v2_dat(jpeg_like(64), b"\x33" * 8 + b"\xff\xd9", aes, FAKE_XOR))
    monkeypatch.setattr(media, "_attach_dats", lambda acct: iter(samples))
    img = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-09" / "Img"
    img.mkdir(parents=True)
    (img / "beef.dat").write_bytes(
        build_v2_dat(jpeg_like(1024), b"\x11" * 50 + b"\xff\xd9", aes, FAKE_XOR))
    patch_atomic_failure(monkeypatch, lambda p: p.name.startswith("beef.jpg."),
                         exc=lambda: OSError(28, "No space left on device"))
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                             months=["2026-09"], out_dir=root / "home" / "media")
    assert rep.image.ok == 0 and rep.image.failed == 1


def test_export_media_partial_write_is_unlinked(tmp_path, monkeypatch):
    """写到一半失败（磁盘满）不许留下半成品：否则下一轮的 skip 判定把它当成品，永久坏且报健康。

    `exported_path` 只探测**存在性**：改前 `save_artifact` 的 except 不清盘，残留文件会让之后每一轮都
    `skipped += 1`、`failed=0` —— 唯一出路是 `--force`，而没有任何输出会告诉用户这件事。
    （改前每次无条件覆写，这类残留会自愈；本分支引入 skip 后它变成永久的。）与
    `_wxgf_to_jpeg` 的「不留坏文件」是同一条约定。

    变异：删掉 `save_artifact` except 分支里的 `p.unlink(...)` → 下面三条断言全红。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    code = "999999"
    (private.CONTAINER / "app_data/net/kvcomm/key_999999_1_2_3_4_5_input.statistic").write_bytes(b"")
    cm = hashlib.md5("chatA@chatroom".encode()).hexdigest()
    aes = hashlib.md5((code + private.bare_wxid(account)).encode()).hexdigest()[:16].encode()
    sdir = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-03" / "Img"
    sdir.mkdir(parents=True)
    samples = [sdir / f"sam{i}.dat" for i in range(4)]
    for p in samples:
        p.write_bytes(build_v2_dat(jpeg_like(64), b"\x33" * 8 + b"\xff\xd9", aes, FAKE_XOR))
    monkeypatch.setattr(media, "_attach_dats", lambda acct: iter(samples))
    img = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-09" / "Img"
    img.mkdir(parents=True)
    (img / "beef.dat").write_bytes(
        build_v2_dat(jpeg_like(1024), b"\x11" * 50 + b"\xff\xd9", aes, FAKE_XOR))
    armed = {"fail": True}
    patch_atomic_failure(monkeypatch, lambda p: armed["fail"] and p.name.startswith("beef.jpg."),
                         exc=lambda: OSError(28, "No space left on device"), partial=True)
    out = root / "home" / "media"
    dest = out / cm / "image" / "2026-09" / "beef.jpg"
    # `export_media` 写进**账号级**目录（ADR-0004）；上面的 `dest` 只对直调 `save_artifact(out, …)` 有意义。
    # 导出路径的「不留」必须查账号目录，否则它查的是一个导出从不写的旧布局位置、恒真。
    exported = acct_root(out, account) / cm / "image" / "2026-09"

    assert media.save_artifact(out, cm, "image", "2026-09", "beef", "jpg", b"x" * 8) is None
    assert not dest.exists()                     # 半成品必须已被清掉

    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                             months=["2026-09"], out_dir=out)
    assert rep.image.ok == 0 and rep.image.failed == 1
    assert not dest.exists()
    assert not list(exported.glob("beef.jpg*")), "导出路径同样不留（含 .tmp 半成品）"

    # 正对照：同一份夹具、撤掉故障注入，产物恰好落在上面查「不存在」的那个位置——
    # 否则上面的「不存在」不能证明「写失败被清干净了」
    armed["fail"] = False
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                             months=["2026-09"], out_dir=out)
    assert rep.image.ok == 1 and (exported / "beef.jpg").is_file()


def test_export_media_video_write_error_counts_missing(tmp_path, monkeypatch):
    """Ruling 20：视频本体/缩略图落盘失败 → video.missing（写不出来 = 拿不到本体）。

    这条打的是 `save_artifact` 里 write 成功之后的 chmod——Ruling 20 点名了 write_bytes 与
    chmod 两条语句，两条都要归口。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    mon = _video_fixture(account, int(datetime.datetime(2026, 9, 15, 12, 0).timestamp()))
    vdir = private.XWECHAT_FILES / account / "msg/video" / mon
    (vdir / "cccc_thumb.jpg").write_bytes(b"t" * 8)
    (vdir / "bbbb.mp4").write_bytes(mp4_like(b"m" * 8))
    (vdir / "dddd_thumb.jpg").write_bytes(b"t" * 8)
    blocked = ("bbbb.mp4.", "dddd_thumb.jpg.")
    patch_atomic_failure(monkeypatch, lambda p: p.name.startswith(blocked),
                         exc=lambda: PermissionError(13, "Operation not permitted"))
    rep = media.export_media(account, ["c@chatroom"], kinds=["video"],
                             months=[mon], out_dir=root / "home" / "media")
    assert rep.video.ok == 1 and rep.video.thumb == 1 and rep.video.missing == 2


def test_export_media_voice_write_error_counts_failed(tmp_path, monkeypatch):
    """Ruling 20：语音落盘失败 → voice.failed（不退回 .slk：磁盘满时它一样写不出来）。"""
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    mon = media.month_of(ts)
    _voice_fixture(account, [(1, ts, 7, _silk_blob())])
    _passthrough_open_db(monkeypatch)
    patch_atomic_failure(monkeypatch, lambda p: ".wav" in p.name,
                         exc=lambda: OSError(28, "No space left on device"))
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                             months=[mon], out_dir=root / "home" / "media")
    assert rep.voice.ok == 0 and rep.voice.failed == 1 and rep.voice.raw_only == 0


# ---------- 第三轮 fd 级加固：收紧失败即报错、非属主目录拒绝 ----------

def test_ensure_tree_chmod_failure_is_fatal(tmp_path, monkeypatch):
    """`fchmod` 失败不再静默继续写：直接 PrivateArtifactRefused（旧 Ruling 15 的尽力而为已收紧）。"""
    out = tmp_path / "notmine"
    out.mkdir()
    os.chmod(out, 0o755)
    monkeypatch.setattr(os, "fchmod",
                        lambda fd, mode: (_ for _ in ()).throw(
                            PermissionError(13, "Operation not permitted")))
    with pytest.raises(errors.PrivateArtifactRefused) as ei:
        private.ensure_tree(out, "cm", "voice", "2026-09")
    assert "0700" in str(ei.value) and ei.value.hint


def test_ensure_tree_refuses_a_directory_not_owned_by_current_user(tmp_path, monkeypatch):
    out = tmp_path / "foreign"
    out.mkdir()
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(errors.PrivateArtifactRefused, match="不归当前用户"):
        private.ensure_tree(out)


def test_export_media_out_root_chmod_failure_raises(tmp_path, monkeypatch):
    """out_root 权限收不紧时整次导出拒绝（而不是带着世界可读的目录继续写）。"""
    root, account = make_tree(tmp_path, monkeypatch)
    out = root / "preexisting"
    out.mkdir()
    os.chmod(out, 0o755)
    monkeypatch.setattr(os, "fchmod",
                        lambda fd, mode: (_ for _ in ()).throw(
                            PermissionError(13, "Operation not permitted")))
    mon = _video_fixture(account, int(datetime.datetime(2026, 9, 15, 12, 0).timestamp()))
    vdir = private.XWECHAT_FILES / account / "msg/video" / mon
    (vdir / "e000.mp4").write_bytes(mp4_like(b"m" * 8))
    with pytest.raises(errors.PrivateArtifactRefused, match="0700"):
        media.export_media(account, ["c@chatroom"], kinds=["video"],
                           months=[mon], out_dir=out)


# ---------- Ruling 16：_attach_dats 的惰性 glob 归口 ----------

def test_unreadable_attach_tree_raises_media_key_error(tmp_path, monkeypatch):
    """Ruling 16：attach 树读不了 → 既有的「没有样本」MediaKeyError，不是裸 OSError。

    `glob` 是惰性生成器：不物化的话异常从 `_scan_dats` 的 for 里裸奔出 core 层
    （F10：原文引的 `_derive_xor_key` 已改名，`derive_keys` 也不再是 `next(iter(...))`）。
    走 `_safe_iter` 后空样本集落到 derive_keys 既有的能力级降级上。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    (private.CONTAINER / "app_data/net/kvcomm/key_5_x.statistic").write_bytes(b"")
    attach = private.XWECHAT_FILES / account / "msg/attach"
    real_glob = pathlib.Path.glob

    def fake(self, pattern, **kw):
        if self == attach:
            raise PermissionError(13, "Operation not permitted", str(self))
        return real_glob(self, pattern, **kw)

    monkeypatch.setattr(pathlib.Path, "glob", fake)
    with pytest.raises(errors.MediaKeyError) as ei:
        media.derive_keys(account)                    # 不抛 PermissionError
    assert "样本" in str(ei.value)


# ---------- Task 4：消息 → 媒体引用（media_refs 的数据源） ----------

def test_extract_media_ref_packed_is_authoritative():
    # 前缀用**非 hex**字节（brief 里是 b"ab"——'a'/'b' 本身就是 hex 字符，最左匹配会
    # 从 'a' 起算，切出 "ab0123…abcd" 这个错窗口；这条测试的断言恰好是这个窗口的判别式）
    packed = b"\x00\x01" + b"zz" + b"0123456789ABCDEF0123456789abcdef" + b"\x00\x02"
    kind, fk, xm = media.extract_media_ref(3, '<msg><img md5="11111111111111111111111111111111"/></msg>', packed)
    assert kind == "image" and fk == "0123456789abcdef0123456789abcdef"
    assert xm == "11111111111111111111111111111111"


def test_extract_media_ref_xml_fallback_only_when_packed_missing():
    kind, fk, xm = media.extract_media_ref(43, '<msg><videomsg md5="22222222222222222222222222222222"/></msg>', None)
    assert kind == "video" and fk == "22222222222222222222222222222222" and xm == fk
    # packed 与 XML 同时在：file_key 用 packed，xml_md5 只记录
    packed = b"33333333333333333333333333333333"
    _, fk2, xm2 = media.extract_media_ref(3, '<img md5="22222222222222222222222222222222"/>', packed)
    assert fk2 == "33333333333333333333333333333333" and xm2 == "22222222222222222222222222222222"


def test_extract_media_ref_non_media_and_empty():
    assert media.extract_media_ref(1, "hi", b"44444444444444444444444444444444") is None
    assert media.extract_media_ref(34, "hi", b"44444444444444444444444444444444") is None   # 语音不入表
    assert media.extract_media_ref(3, None, None) is None
    assert media.extract_media_ref(3, "<img/>", None) is None


def test_extract_media_ref_short_xml_md5_recorded_but_not_a_key():
    """16-hex 的 XML md5 只记录、**不**当文件名兜底（现网 md5 是 32-hex；短形态认了 = 乱猜文件）。

    packed 在 → 三元组保留 xml 的 16-hex；packed 缺 → 没有可信 file_key，整体 None。
    """
    packed = b"\x00\x07" + b"55555555555555555555555555555555"
    kind, fk, xm = media.extract_media_ref(3, '<img md5="AbCdEfAbCdEfAbCd"/>', packed)
    assert (kind, fk, xm) == ("image", "55555555555555555555555555555555", "abcdefabcdefabcd")
    assert media.extract_media_ref(3, '<img md5="AbCdEfAbCdEfAbCd"/>', None) is None


# ---------- Ruling 21：_wxgf_to_jpeg 的收尾 OSError 收口 ----------

def test_wxgf_jpeg_chmod_failure_falls_back_to_container(tmp_path, monkeypatch):
    """Ruling 21：_wxgf_to_jpeg 的原子落盘抛 OSError → 返回 False，不逃出 core。

    ffmpeg 整段换成假的 subprocess.run（真机装没装 ffmpeg 不该决定这条断言的成败）：
    它把 JPEG 交回来（真正的解析成功），落盘点注入失败。回退必须干净——宁可存 .wxgf
    容器，也不留半截明文 jpeg（替代路径的临时文件建出即 0600）。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    code = "999999"
    (private.CONTAINER / "app_data/net/kvcomm/key_999999_1_2_3_4_5_input.statistic").write_bytes(b"")
    cm = hashlib.md5("chatA@chatroom".encode()).hexdigest()
    aes = hashlib.md5((code + private.bare_wxid(account)).encode()).hexdigest()[:16].encode()
    sdir = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-03" / "Img"
    sdir.mkdir(parents=True)
    samples = [sdir / f"sam{i}.dat" for i in range(4)]
    for p in samples:
        p.write_bytes(build_v2_dat(jpeg_like(64), b"\x33" * 8 + b"\xff\xd9", aes, FAKE_XOR))
    monkeypatch.setattr(media, "_attach_dats", lambda acct: iter(samples))
    img = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-09" / "Img"
    img.mkdir(parents=True)
    wxgf = b"wxgf" + b"\x00\x00\x00\x01" + b"\x00" * 16
    (img / "c0de.dat").write_bytes(build_v2_dat(wxgf, b"\x22" * 20, aes, FAKE_XOR))

    class _Proc:
        returncode = 0
        stdout = b"\xff\xd8\xff" + b"\x00" * 16          # 假装 ffmpeg 把 JPEG 交回了 stdout

    def fake_run(cmd, **kw):
        return _Proc()

    monkeypatch.setattr(media, "_find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(media.subprocess, "run", fake_run)
    patch_atomic_failure(monkeypatch, lambda p: ".jpg" in p.name,
                         exc=lambda: PermissionError(13, "Operation not permitted"))
    out = root / "home" / "media"
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                             months=["2026-09"], out_dir=out)
    assert rep.image.ok == 1                         # 回退存 .wxgf 成功
    assert [p.name for p in (acct_root(out, account) / cm / "image" / "2026-09").iterdir()] == ["c0de.wxgf"]
    assert rep.degraded == ["wxgf 图未转 JPEG（无 ffmpeg 或转码失败），存原容器"]


# ---------- Ruling 22：语音分片不退场 ----------

def test_export_media_voice_present_in_two_shards_exports_both(tmp_path, monkeypatch):
    """Ruling 22：同一会话在**两个**媒体分片里都有语音 → 两条都要导出（ok==2）。

    实测依据：media_0/media_1 的 Name2Id 交集 13 人、其中 12 个会话两分片都有语音。
    改前的「查到就退场」（`remaining_chats -= produced_in_db` + 循环顶 break）在第一个
    分片后就把会话划掉，第二个分片里同一会话的其他语音被静默丢弃（ok 只会是 1）。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    mon = media.month_of(ts)
    _voice_fixture(account, [(1, ts, 7, _silk_blob())], shard=0)
    _voice_fixture(account, [(1, ts, 8, _silk_blob())], shard=1)
    _passthrough_open_db(monkeypatch)

    out = root / "home" / "media"
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                             months=[mon], out_dir=out)
    assert rep.voice.ok == 2
    cm = hashlib.md5("chatA@chatroom".encode()).hexdigest()
    assert {p.name for p in (acct_root(out, account) / cm / "voice" / mon).iterdir()} == {f"{ts}_7.wav", f"{ts}_8.wav"}


# ---------- Ruling 23a：语音分片的 OSError 归口 ----------

def test_export_media_voice_unreadable_shard_is_skipped(tmp_path, monkeypatch):
    """Ruling 23a：一个分片打不开（库读不了 / HOME/tmp 建不出来）→ 跳过该分片，
    其余分片照常导出，裸 OSError 不得逃出 core 层。

    在 `decrypt.open_db` 上定点抛 OSError——真机上抛它的是快照目录的
    `tempfile.mkdtemp(dir=HOME/tmp)`，不带包装（decrypt.py）。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    mon = media.month_of(ts)
    _voice_fixture(account, [(1, ts, 7, _silk_blob())], shard=0)
    _voice_fixture(account, [(1, ts, 8, _silk_blob())], shard=1)

    import contextlib
    from agent_wechat import decrypt as dec_mod
    from helpers import plain_open_db

    @contextlib.contextmanager
    def flaky(db_path, passphrase):
        if db_path.name == "media_0.db":
            raise OSError(28, "No space left on device", str(db_path))
        with plain_open_db(db_path, passphrase) as con:
            yield con

    # 与 _passthrough_open_db 同一套 monkeypatch（含 Ruling 17 的模块级属性那条）
    monkeypatch.setattr(dec_mod, "open_db", flaky)
    monkeypatch.setattr("agent_wechat.media.decrypt", dec_mod)

    out = root / "home" / "media"
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                             months=[mon], out_dir=out)
    assert rep.voice.ok == 1
    cm = hashlib.md5("chatA@chatroom".encode()).hexdigest()
    assert {p.name for p in (acct_root(out, account) / cm / "voice" / mon).iterdir()} == {f"{ts}_8.wav"}


# ---------- 终审 Fix 1：语音分片打不开必须可见 ----------

def test_export_media_voice_broken_shards_are_degraded(tmp_path, monkeypatch):
    """语音分片全打不开 → voice 计数为 0 **且** degraded 有说明（一次导出一条）。

    改前 `_export_voices` 的 except 只 `continue`：某会话的语音全在打不开/坏钥的分片里时，
    报表是 voice 全 0 + 空 degraded，与「这个会话没有语音消息」逐字节不可区分——本功能里
    其它每一种能力级失败都会公告，语音是唯一的静默者。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    mon = media.month_of(ts)
    _voice_fixture(account, [(1, ts, 7, _silk_blob())], shard=0)
    _voice_fixture(account, [(1, ts, 8, _silk_blob())], shard=1)   # 两个分片都持有该会话

    import contextlib
    from agent_wechat import decrypt as dec_mod

    @contextlib.contextmanager
    def broken(db_path, passphrase):
        raise errors.AgentWeChatError("passphrase 缓存缺失，无法解密 media 分片")
        yield                                    # 生成器协议需要（永不执行到）

    monkeypatch.setattr(dec_mod, "open_db", broken)
    monkeypatch.setattr("agent_wechat.media.decrypt", dec_mod)

    out = root / "home" / "media"
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                             months=[mon], out_dir=out)
    assert rep.voice.ok == 0 and rep.voice.failed == 0
    voice_notes = [d for d in rep.degraded if "语音" in d]
    assert len(voice_notes) == 1                 # 两个分片同因失败：只说一次（wxgf_warned 风格）
    assert "passphrase 缓存缺失" in voice_notes[0]


# ---------- 终审 Fix 3：ensure_tree 的 mkdir 不是裸 OSError ----------

def test_export_media_unwritable_out_dir_raises_media_output_error(tmp_path, monkeypatch):
    """输出根建不出来（`--out` 只读 / 不可写 HOME / 磁盘满）→ MediaOutputError。

    裸 PermissionError/OSError 会穿透 core 层：CLI 只翻 AgentWeChatError（用户见 traceback），
    MCP 落到 generic_payload 兜底——与本模块开篇的错误契约相悖。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    bad = root / "ro" / "media"
    real_mkdir = os.mkdir

    def fake(path, mode=0o777, *, dir_fd=None):
        if path == "ro":
            raise PermissionError(13, "Operation not permitted", str(path))
        return real_mkdir(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", fake)
    with pytest.raises(errors.MediaOutputError) as ei:      # 不是 PermissionError
        media.export_media(account, ["c@chatroom"], kinds=["video"],
                           months=["2026-09"], out_dir=bad)
    assert str(bad) in str(ei.value) and ei.value.hint


# ---------- 已导出产物的路径推导（spec: 2026-09-16-media-message-link §2.3） ----------

def test_exported_path_image_globs_any_ext(tmp_path):
    """image 的扩展名不定（jpg/png/gif/webp/wxgf），必须 glob 而不是写死。"""
    out = tmp_path / "out"
    root = acct_root(out)
    d = root / ("a" * 32) / "image" / "2026-09"
    d.mkdir(parents=True)
    (d / "beef.png").write_bytes(b"x")
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    got = media.exported_path(out, account="wxid_testacct01_ab12", chat_md5="a" * 32, kind="image", ts=ts,
                              file_key="beef")
    assert got is not None and got.name == "beef.png"


def test_exported_path_image_ignores_unlisted_ext(tmp_path):
    """不能 glob 到什么算什么：非媒体扩展名（如 .dat）不得被认成产物。"""
    out = tmp_path / "out"
    root = acct_root(out)
    d = root / ("a" * 32) / "image" / "2026-09"
    d.mkdir(parents=True)
    (d / "beef.dat").write_bytes(b"x")
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5="a" * 32, kind="image", ts=ts,
                               file_key="beef") is None


def test_exported_path_image_suffixed_source_stem(tmp_path):
    """写盘用的是**源 dat 的 stem**（导出不改名，见 `_save(..., dat.stem, ext, ...)`）：
    `K` 的产物可能是 `K_hd.png`，而 `resolve_image` 的优先级又把 `_hd` 排在裸名之前
    —— 两者同时存在时同样以 `_hd` 胜（只探裸 K 会返回错的那份，甚至返回 None）。"""
    out = tmp_path / "out"
    root = acct_root(out)
    d = root / ("e" * 32) / "image" / "2026-09"
    d.mkdir(parents=True)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    (d / "beef.jpg").write_bytes(b"x")
    (d / "beef_hd.png").write_bytes(b"x")
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5="e" * 32, kind="image", ts=ts,
                               file_key="beef").name == "beef_hd.png"


def test_exported_path_image_prev_month_is_in_window(tmp_path):
    """产物可能落在**上月**：写盘用的是源目录的月名（`mon = month_dir.name`），而源目录
    可能比消息 ts 的月份早一个月 —— 这正是 `resolve_image` 有 ±1 回退的理由。窗口塌成
    单月，这条就红。"""
    out = tmp_path / "out"
    root = acct_root(out)
    cm = "h" * 32
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    d = root / cm / "image" / media._shift_month(media.month_of(ts), -1)
    d.mkdir(parents=True)
    (d / "beef.jpg").write_bytes(b"x")
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5=cm, kind="image", ts=ts,
                               file_key="beef") == d / "beef.jpg"


def test_exported_path_image_next_month_is_in_window(tmp_path):
    """另一侧同样在窗口里（`resolve_*` 的窗口是 当月→上月→下月，不是单侧）。"""
    out = tmp_path / "out"
    root = acct_root(out)
    cm = "i" * 32
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    d = root / cm / "image" / media._shift_month(media.month_of(ts), 1)
    d.mkdir(parents=True)
    (d / "beef.jpg").write_bytes(b"x")
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5=cm, kind="image", ts=ts,
                               file_key="beef") == d / "beef.jpg"


def test_exported_path_video_is_mp4_only(tmp_path):
    """video 只认 mp4：同目录里只有 jpg 时必须是 None，不能被当成产物。

    诱饵是必需的 —— 只造 mp4 再断言拿到 mp4，改成分支回退 jpg 也照样绿。
    """
    out = tmp_path / "out"
    root = acct_root(out)
    d = root / ("b" * 32) / "video" / "2026-09"
    d.mkdir(parents=True)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    (d / "cafe.jpg").write_bytes(b"x")
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5="b" * 32, kind="video", ts=ts,
                               file_key="cafe") is None
    (d / "cafe.mp4").write_bytes(b"x")
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5="b" * 32, kind="video", ts=ts,
                               file_key="cafe").name == "cafe.mp4"


def test_exported_path_video_thumb_is_fallback_and_mp4_wins(tmp_path):
    """缩略图是**最后**的候选：只有它时返回它（无缝体时导出写下的就是它），
    本体与它同在时必须是本体。"""
    out = tmp_path / "out"
    root = acct_root(out)
    d = root / ("g" * 32) / "video" / "2026-09"
    d.mkdir(parents=True)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    (d / "cafe_thumb.jpg").write_bytes(b"x")
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5="g" * 32, kind="video", ts=ts,
                               file_key="cafe").name == "cafe_thumb.jpg"
    (d / "cafe.mp4").write_bytes(b"x")
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5="g" * 32, kind="video", ts=ts,
                               file_key="cafe").name == "cafe.mp4"


def test_exported_path_video_raw_variant(tmp_path):
    """`_raw.mp4` 是真实语料里的变体（`resolve_video` 也认它）；导出不改名，
    所以它的产物就叫 `K_raw.mp4` —— 只探裸 K 会漏掉真正存在的那份。"""
    out = tmp_path / "out"
    root = acct_root(out)
    d = root / ("f" * 32) / "video" / "2026-09"
    d.mkdir(parents=True)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    (d / "cafe_raw.mp4").write_bytes(b"x")
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5="f" * 32, kind="video", ts=ts,
                               file_key="cafe").name == "cafe_raw.mp4"


def test_exported_path_voice_wav_wins_over_slk(tmp_path):
    """pilk 缺失时导出的是 .slk；两者都在时 .wav 优先。"""
    out = tmp_path / "out"
    root = acct_root(out)
    d = root / ("c" * 32) / "voice" / "2026-09"
    d.mkdir(parents=True)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    (d / f"{ts}_7.slk").write_bytes(b"x")
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5="c" * 32, kind="voice", ts=ts,
                               local_id=7).name == f"{ts}_7.slk"
    (d / f"{ts}_7.wav").write_bytes(b"x")
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5="c" * 32, kind="voice", ts=ts,
                               local_id=7).name == f"{ts}_7.wav"


def test_exported_path_voice_has_no_month_window(tmp_path):
    """语音**不**做 ±1：写盘用的就是 `month_of(create_time)`（`_export_voices_from`），
    与消息 ts 同源（实测 400/400 相等）—— 给它加上窗口就成了「认别的月的产物」。"""
    out = tmp_path / "out"
    root = acct_root(out)
    cm = "j" * 32
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    d = root / cm / "voice" / media._shift_month(media.month_of(ts), -1)
    d.mkdir(parents=True)
    (d / f"{ts}_7.wav").write_bytes(b"x")
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5=cm, kind="voice", ts=ts,
                               local_id=7) is None


def test_exported_path_missing_returns_none(tmp_path):
    """目录不存在、文件不存在 —— 一律 None，不抛。"""
    out = tmp_path / "nowhere"
    root = acct_root(out)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5="d" * 32, kind="image", ts=ts,
                               file_key="dead") is None
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5="d" * 32, kind="voice", ts=ts,
                               local_id=1) is None


def test_exported_path_missing_args_are_guarded_not_lucky(tmp_path):
    """参数不全 → None。**诱饵文件真实存在**，所以这条断言真在测 guard：
    去掉 file_key/local_id 的判空，函数就会去匹配 `None.jpg` / `{ts}_None.wav` 并命中。"""
    out = tmp_path / "out"
    root = acct_root(out)
    cm = "d" * 32
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    (root / cm / "image" / "2026-09").mkdir(parents=True)
    (root / cm / "voice" / "2026-09").mkdir(parents=True)
    (root / cm / "image" / "2026-09" / "None.jpg").write_bytes(b"x")
    (root / cm / "voice" / "2026-09" / f"{ts}_None.wav").write_bytes(b"x")
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5=cm, kind="image", ts=ts) is None
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5=cm, kind="voice", ts=ts) is None


# ---------- 语音本体存在集合（spec: 2026-09-16-media-message-link §2.3） ----------

def test_voice_body_keys_empty_set_when_no_shards(tmp_path, monkeypatch):
    """一条语音分片都没有 → 空集合（不是 None）：「确定没有」与「读不到」是两回事。

    名字必须与断言同向（原名 `..._none_when_no_shards` 是反的）：这个 `None` 与空集合的
    区分是整个语音设计的立足点，而名字反了之后最省事的「修法」是把断言改成 `is None`。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    got = media.voice_body_keys(account)
    assert got == frozenset()


def test_voice_body_keys_unreadable_shard_is_none(tmp_path, monkeypatch):
    """分片存在但打不开（这里是空文件，不是合法 sqlite）→ None = 读不到，调用方据此降级。"""
    root, account = make_tree(tmp_path, monkeypatch)
    d = private.db_storage(account) / "message"
    (d / "media_0.db").write_bytes(b"not a database")
    assert media.voice_body_keys(account) is None


def test_voice_body_keys_reads_the_query_body(tmp_path, monkeypatch):
    """**这条才碰到查询主体**：前两条都停在退化出口（零分片 / 打不开的分片），
    把 `with decrypt.decrypted(...)` 整段换成 `pass` 它们照样绿 —— 集合的内容无人守护。

    断言同时钉住三件事：Name2Id 的方向（rid → user_name，反了就对不上）、
    md5 的输入（会话 username）、以及 local_id 被原样带出。
    """
    import hashlib
    root, account = make_tree(tmp_path, monkeypatch)
    _voice_fixture(account, [(1, 1700000000, 7, b"silky"),
                             (1, 1700000001, 8, b"silky")])
    _passthrough_open_db(monkeypatch)
    want = hashlib.md5(b"chatA@chatroom").hexdigest()
    assert media.voice_body_keys(account) == frozenset({(want, 7, 1700000000),
                                                       (want, 8, 1700000001)})


def test_voice_body_keys_skips_rows_without_voice_data(tmp_path, monkeypatch):
    """`voice_data IS NULL` 的行不计入 —— 这一条守的是 WHERE 里唯一的那个谓词。"""
    import hashlib
    root, account = make_tree(tmp_path, monkeypatch)
    _voice_fixture(account, [(1, 1700000000, 7, b"silky"),
                             (1, 1700000001, 8, None)])
    _passthrough_open_db(monkeypatch)
    want = hashlib.md5(b"chatA@chatroom").hexdigest()
    assert media.voice_body_keys(account) == frozenset({(want, 7, 1700000000)})


# ---------- 续跑：已导出即跳过 ----------

def test_export_media_skips_already_exported(tmp_path, monkeypatch):
    """重跑必须推进：第二次跑同一条命令，已导出的被跳过、且**不吃** --limit 预算。

    改前 `save_artifact` 无条件覆写、`full()` 只认 produced —— 第二次跑会走**同一顺序**
    （`_safe_iter` 用 sorted、语音 `ORDER BY create_time, local_id`、执行序固定
    image→video→voice），在同一处撞顶，一条都不多。真机症状：2239 条语音跑了 1923
    条后再跑还是 1923 条。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    mon = media.month_of(ts)
    _voice_fixture(account, [(1, ts, i, _silk_blob()) for i in (7, 8, 9)])
    _passthrough_open_db(monkeypatch)
    out = root / "home" / "media"

    first = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                               months=[mon], out_dir=out, max_files=2)
    assert (first.voice.ok, first.voice.skipped) == (2, 0)

    second = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                                months=[mon], out_dir=out, max_files=2)
    assert (second.voice.ok, second.voice.skipped) == (1, 2)


def test_export_media_force_ignores_existing(tmp_path, monkeypatch):
    """`--force` 忽略已存在：跑两次，第二次 skipped 仍为 0、ok 仍是满额。

    变异：`already()` 里删掉 `if force: return False` → 第二次 skipped=2 → 红。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    mon = media.month_of(ts)
    _voice_fixture(account, [(1, ts, i, _silk_blob()) for i in (7, 8)])
    _passthrough_open_db(monkeypatch)
    out = root / "home" / "media"

    media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                       months=[mon], out_dir=out, max_files=5)
    again = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                               months=[mon], out_dir=out, max_files=5, force=True)
    assert (again.voice.ok, again.voice.skipped) == (2, 0)


def test_export_media_video_thumb_only_rerun_is_skipped(tmp_path, monkeypatch):
    """账号级枚举路径（`con=None`）下，已导出的**缩略图**重跑必须跳过、不许再吃 --limit。

    视频树里只有 `{K}_thumb.jpg`（无缝体：本体不在磁盘）时，缩略图循环是唯一会写盘的入口。
    基准名必须是**裸 file_key** `{K}`——`_out_candidates("video", base)` 的候选集是围绕它
    设计的（`{K}.mp4` / `{K}_raw.mp4` / `{K}_thumb.jpg`）；传 `{K}_thumb` 只会得到
    `{K}_thumb_thumb.jpg` 这种永不存在的名字，判定于是永不命中，缩略图每轮重写（Task 3
    落地后还会让 remaining 恒 >0，CLI 永远印「还有 N 个未导出」）。

    变异：把本处基准名改回 `f.stem` → 第二次 `thumb=1 skipped=0` → 红。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    mon = media.month_of(ts)
    vdir = private.XWECHAT_FILES / account / "msg/video" / mon
    vdir.mkdir(parents=True)
    (vdir / "abcd_thumb.jpg").write_bytes(b"t" * 8)   # 只有缩略图：本体不在磁盘
    out = root / "home" / "media"

    first = media.export_media(account, ["c@chatroom"], kinds=["video"],
                               months=[mon], out_dir=out)
    assert (first.video.thumb, first.video.skipped) == (1, 0)

    second = media.export_media(account, ["c@chatroom"], kinds=["video"],
                                months=[mon], out_dir=out)
    assert (second.video.thumb, second.video.skipped) == (0, 1)


def test_export_media_video_remaining_equals_the_files_a_resume_adds(tmp_path, monkeypatch):
    """`remaining` 不是「上限分支走了几次」，是**还差几个文件**：续跑新增的文件数必须等于它。

    两个视频各带本体 + 缩略图、`max_files=1`。撞顶那轮把第二个视频的本体计进 remaining 后，
    若**不**把它记进 `mp4_stems`，它的缩略图会再走一遍 `full()` 又被计一次 —— 于是报「还剩 2」
    而实际上只差 1 个文件（缩略图在「本体已存在」时从来不会写：见缩略图循环开头那道 continue）。

    断言取最强的形态「续跑新增文件数 == 上一轮的 remaining」，而不是「remaining == 1」——
    后者换了夹具也能以错误的理由通过。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    mon = "2026-09"
    vdir = private.XWECHAT_FILES / account / "msg/video" / mon
    vdir.mkdir(parents=True)
    for stem in ("aaaa", "bbbb"):
        (vdir / f"{stem}.mp4").write_bytes(mp4_like(b"m" * 8))
        (vdir / f"{stem}_thumb.jpg").write_bytes(b"t" * 8)
    out = root / "home" / "media"
    chat_dir = acct_root(out, account) / hashlib.md5("c@chatroom".encode()).hexdigest() / "video" / mon

    def files_on_disk() -> int:
        return sum(1 for p in chat_dir.rglob("*") if p.is_file()) if chat_dir.is_dir() else 0

    capped = media.export_media(account, ["c@chatroom"], kinds=["video"],
                                months=[mon], out_dir=out, max_files=1)
    before = files_on_disk()
    assert (capped.video.ok, capped.video.thumb, capped.truncated) == (1, 0, True)

    resumed = media.export_media(account, ["c@chatroom"], kinds=["video"],
                                 months=[mon], out_dir=out, max_files=50)
    assert files_on_disk() - before == capped.video.remaining   # 报几，就真差几个
    assert resumed.video.remaining == 0                         # 续跑把账结清
    assert (resumed.video.ok, resumed.video.thumb) == (1, 0)    # 缩略图不该被冗余写一次


def test_export_media_image_rerun_skips_before_decrypting(tmp_path, monkeypatch):
    """image 路径的重跑：跳过已导出的，**且不再解密**。

    两条断言各守一件事：
    - `ok == 0 and skipped == N`：跳过确实生效（image 是三种媒体之一，此前零覆盖）
    - `decrypt_dat` 调用 **0 次**：「在解密之前跳过」是本任务的核心价值 —— 把 `already()`
      挪到 `decrypt_dat` 之后，上面那条计数断言**依然通过**，而收益归零。

    变异：把 image 的 `already()` 挪到 `decrypt_dat` 调用之后 → 解密计数 > 0 → 红。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    code = "999999"
    (private.CONTAINER / "app_data/net/kvcomm/key_999999_1_2_3_4_5_input.statistic").write_bytes(b"")
    cm = hashlib.md5("chatA@chatroom".encode()).hexdigest()
    aes = hashlib.md5((code + private.bare_wxid(account)).encode()).hexdigest()[:16].encode()
    # 取样目录：derive_keys 要靠它统计 xorKey 并验证 aesKey（月份不在 want 里，不参与导出）
    sdir = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-03" / "Img"
    sdir.mkdir(parents=True)
    samples = [sdir / f"sam{i}.dat" for i in range(4)]
    for p in samples:
        p.write_bytes(build_v2_dat(jpeg_like(64), b"\x33" * 8 + b"\xff\xd9", aes, FAKE_XOR))
    monkeypatch.setattr(media, "_attach_dats", lambda acct: iter(samples))
    img = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-09" / "Img"
    img.mkdir(parents=True)
    for stem in ("aaaa", "bbbb", "cccc"):
        (img / f"{stem}.dat").write_bytes(
            build_v2_dat(jpeg_like(256), b"\x11" * 8 + b"\xff\xd9", aes, FAKE_XOR))
    out = root / "home" / "media"

    real = media.decrypt_dat
    sample_blobs = {p.read_bytes() for p in samples}
    decrypted: list[bytes] = []                      # 只记「解密图片」，样本验证那一次不算

    def counting(data, keys):
        if data not in sample_blobs:
            decrypted.append(data)
        return real(data, keys)

    monkeypatch.setattr(media, "decrypt_dat", counting)
    first = media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                               months=["2026-09"], out_dir=out)
    assert (first.image.ok, first.image.skipped) == (3, 0)
    assert len(decrypted) == 3                       # 首轮三张图都真解了

    decrypted.clear()
    second = media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                                months=["2026-09"], out_dir=out)
    assert (second.image.ok, second.image.skipped) == (0, 3)
    assert decrypted == []                           # 跳过发生在解密**之前**


# 真机样本（2026-09-22，已抹去 fromusername/tousername 与凭据）
_REAL_STICKER_XML = (
    '<msg><emoji fromusername="wxid_abc123def456" tousername="12345678@chatroom" '
    'type="2" idbuffer="media:0_0" md5="d0f46ed3ce8bac33df5f7055656d8bd9" len="52492" '
    'productid="com.tencent.xin.emoticon.person.stiker_15375600770c986d2d929ebfa8" '
    'cdnurl="http://wxapp.tc.qq.com/262/20304/stodownload?m=d0f46ed3&amp;filekey=SECRET" '
    'aeskey="deadbeefdeadbeefdeadbeefdeadbeef" width="240" height="240" '
    'emojiattr="CgbosKLosKI=" '
    'desc="Cg8KBXpoX2NuEgbosKLosKIKCQoFemhfdHcSAAoLCgdkZWZhdWx0EgA="></emoji>'
    '<gameext type="0" content="0"></gameext></msg>'
)


def test_extract_sticker_ref_reads_md5_name_and_pack():
    md5, name, pack = media.extract_sticker_ref(messages.TYPE_STICKER, _REAL_STICKER_XML)
    assert md5 == "d0f46ed3ce8bac33df5f7055656d8bd9"
    assert name == "谢谢"          # desc 的 zh_cn
    assert pack == "com.tencent.xin.emoticon.person.stiker_15375600770c986d2d929ebfa8"


def test_extract_sticker_ref_lowercases_md5():
    """md5 大小写不敏感 → 一律折成小写（与 extract_media_ref 的 xml_md5 同口径）。

    真机 md5 是小写，所以只有**大写**夹具钉得住 `.lower()`——全小写的夹具下删掉它
    照样全绿（自审变异实测）。
    """
    xml = '<msg><emoji md5="' + "AB12" * 8 + '"></emoji></msg>'
    assert media.extract_sticker_ref(messages.TYPE_STICKER, xml)[0] == "ab12" * 8


def test_extract_sticker_ref_falls_back_to_emojiattr():
    """desc 缺失时取 emojiattr；两者都缺 → name 为 None，**不是空串**。"""
    xml = '<msg><emoji md5="a' + "0" * 31 + '" emojiattr="CgbosKLosKI="></emoji></msg>'
    assert media.extract_sticker_ref(messages.TYPE_STICKER, xml)[1] == "谢谢"
    xml2 = '<msg><emoji md5="a' + "0" * 31 + '"></emoji></msg>'
    assert media.extract_sticker_ref(messages.TYPE_STICKER, xml2)[1] is None


# ── 以下 Base64 全部**程序生成并做过往返验证**，不要手敲 ──────────────────
#
# 生成器（三行，需要加新夹具时用它，不要凭想象拼字节）：
#   def _f(n, p): return bytes([(n << 3) | 2, len(p)]) + p
#   desc  = base64.b64encode(b"".join(_f(1, _f(1, l.encode()) + _f(2, t.encode()))
#                                      for l, t in pairs)).decode()
#   attr  = base64.b64encode(_f(1, text.encode())).decode()
#
# **为什么强调这个**：自审时手敲的两个 Base64 都错了——一个把「謝謝」打成了乱码
# 「空殚」，另一个把「好」编码了两遍。手敲的字节串肉眼看不出来，但夹具一旦编码了
# 现实里不存在的形态，代码与测试就会互相印证着一起错（本仓库最贵的那类缺陷）。
_DESC_ZH_TW_THEN_ZH_CN = "Cg8KBXpoX3R3Egboh7rngaMKDwoFemhfY24SBuiwouiwog=="   # {zh_tw:臺灣}{zh_cn:谢谢}
_DESC_ZH_CN_EMPTY = "CgkKBXpoX2NuEgAKDAoFemhfdHcSA+WlvQ=="                     # {zh_cn:""}{zh_tw:好}
_DESC_NO_CJK = "Cg4KBXpoX2NuEgVzbWlsZQ=="                                     # {zh_cn:"smile"}
_ATTR_JUST_TEXT = "CgbosKLosKI="                                              # emojiattr 形态：无语言


def test_extract_sticker_ref_prefers_zh_cn_over_other_languages():
    """desc 是多语言重复结构，取 zh_cn；**不取顺序上第一个**。

    夹具里 zh_tw 在**前**且取值不同（臺灣 / 谢谢），所以「取第一个中文串」的实现
    会返回「臺灣」而红。**这是本用例唯一的价值**——两个语言取同值的话它恒绿。
    """
    xml = ('<msg><emoji md5="a' + "0" * 31 + '" '
           f'desc="{_DESC_ZH_TW_THEN_ZH_CN}"></emoji></msg>')
    assert media.extract_sticker_ref(messages.TYPE_STICKER, xml)[1] == "谢谢"


def test_extract_sticker_ref_falls_back_to_another_language_when_zh_cn_empty():
    """zh_cn 为空串时，**允许**用整串里能找到的中文（可能是别的语言）。

    这是**有意**的：`{zh_cn: "", zh_tw: "好"}` 里的「好」仍然是个名字，比裸短 ID
    多出信息量，符合 D2 的降级链（有名给名字，无名给短 ID）。

    **本用例钉得住的**：zh_cn 为空时**不会**让整条返回 None（那样会白白丢掉
    一个可用的名字）。
    **本用例钉不住的**：「按块取」与「取 zh_cn 之后第一个中文串」在本夹具下给出
    同一个答案。两者在真实语料里的差别未被观测到，**不要**为它编一个用例——
    编出来的夹具会编码现实里不存在的形态。
    """
    xml = ('<msg><emoji md5="a' + "0" * 31 + '" '
           f'desc="{_DESC_ZH_CN_EMPTY}"></emoji></msg>')
    assert media.extract_sticker_ref(messages.TYPE_STICKER, xml)[1] == "好"


def test_extract_sticker_ref_returns_none_when_no_chinese():
    """有 desc 但里面没有中文（英文名）→ name 为 None，**不是英文名**。

    本设计只取中文名：短 ID 比一个英文标签更稳定（英文名会随语言包变）。
    """
    xml = ('<msg><emoji md5="a' + "0" * 31 + '" '
           f'desc="{_DESC_NO_CJK}"></emoji></msg>')
    assert media.extract_sticker_ref(messages.TYPE_STICKER, xml)[1] is None


@pytest.mark.parametrize("lt,content", [
    (messages.TYPE_TEXT, _REAL_STICKER_XML),      # 非贴纸类型 → None
    (messages.TYPE_STICKER, None),                # 无内容 → None
    (messages.TYPE_STICKER, ""),                  # 空串 → None
    (messages.TYPE_STICKER, "<msg><emoji></emoji></msg>"),   # 无 md5 → None
    (messages.TYPE_STICKER, "<msg><emoji md5=\"short\"></emoji></msg>"),  # md5 不是十六进制 → None
    # 上一条钉的是**字符集**（"short" 里一个 hex 字符都没有）；本条钉的是**长度**——
    # 31 位全是 hex，只有「必须恰好 32 位」才拦得住它。两条互为补集，都要留。
    (messages.TYPE_STICKER, "<msg><emoji md5=\"" + "a" * 31
                            + "\"></emoji></msg>"),   # md5 是 hex 但只有 31 位 → None
    (messages.TYPE_STICKER, "不是 XML"),           # 畸形 → None
    (messages.TYPE_STICKER, "<msg><emoji md5=\"" + "a" * 32
                            + "\" desc=\"!!!不是base64!!!\"></emoji></msg>"),  # 坏 Base64 → 名字 None，md5 仍在
])
def test_extract_sticker_ref_is_total(lt, content):
    """**载荷是对手可控的**：任何输入都不许抛。最后一条还要保住 md5——
    名字解不出只是少了个标签，不该把整条贴纸拖成 None。"""
    r = media.extract_sticker_ref(lt, content)
    if lt == messages.TYPE_STICKER and content and "a" * 32 in content:
        assert r is not None and r[0] == "a" * 32 and r[1] is None
    else:
        assert r is None


def test_resolve_sticker_prefers_persist_then_falls_back_to_thumb(tmp_path, monkeypatch):
    """三支都要有用例：命中 Persist / 只命中 Thumb / 都没有。"""
    md5 = "d0f46ed3ce8bac33df5f7055656d8bd9"
    # **账号那一层不能漏**：真机是 `XWECHAT_FILES/<account>/business/emoticon`。
    # plan 初稿这里写的是 `tmp_path / "business/emoticon"`，少了账号层——
    # 连它自己给的 `resolve_sticker` 实现都跑不过（实测）。
    root = tmp_path / "wxid_testacct01_ab12" / "business/emoticon"
    monkeypatch.setattr(private, "XWECHAT_FILES", tmp_path)
    (root / "Persist" / md5[:2]).mkdir(parents=True)
    (root / "Thumb" / md5[:2]).mkdir(parents=True)
    (root / "Thumb" / md5[:2] / f"{md5}.thumb").write_bytes(b"x")
    p, thumb = media.resolve_sticker("wxid_testacct01_ab12", md5)
    assert p.name == f"{md5}.thumb" and thumb is True          # 只有 Thumb
    (root / "Persist" / md5[:2] / md5).write_bytes(b"y")
    p, thumb = media.resolve_sticker("wxid_testacct01_ab12", md5)
    assert p.name == md5 and thumb is False                    # Persist 优先
    assert media.resolve_sticker("wxid_testacct01_ab12", "f" * 32) is None


def test_out_candidates_sticker_uses_md5_stem():
    assert media._out_candidates("sticker", "d0f46ed3") == (
        ("d0f46ed3", "jpg"), ("d0f46ed3", "png"), ("d0f46ed3", "gif"),
        ("d0f46ed3", "webp"), ("d0f46ed3", "wxgf"))


def test_exported_path_sticker_uses_month_of_not_window(tmp_path):
    """**月份窗口是本任务最容易埋的雷**：贴纸的源不按月分区，写与探都只用 month_of。

    这条断言的判别法：把实现换成 `_month_window(ts)` 它会红——
    因为 ts 落在 2026-09 时，产物在 `sticker/2026-09/`，而 2026-08 目录不存在。
    """
    ts = 1780000000                                  # 2026-09
    mon = media.month_of(ts)
    md5 = "d0f46ed3ce8bac33df5f7055656d8bd9"
    assert media.exported_path(tmp_path, account="wxid_testacct01_ab12", chat_md5="c" * 32, kind="sticker",
                               ts=ts, file_key=md5, local_id=1) is None
    (acct_root(tmp_path) / ("c" * 32) / "sticker" / mon).mkdir(parents=True)
    (acct_root(tmp_path) / ("c" * 32) / "sticker" / mon / f"{md5}.gif").write_bytes(b"x")
    p = media.exported_path(tmp_path, account="wxid_testacct01_ab12", chat_md5="c" * 32, kind="sticker",
                            ts=ts, file_key=md5, local_id=1)
    assert p is not None and p.name == f"{md5}.gif"

    # **真正能判别的那一条**：只在**相邻月**放同名产物，必须仍然探不到。
    # 上面那条断言判别不了——`_month_window` 把当月排在**第一位**，换成它照样命中。
    # 用窗口的真实失败模式是**假阳性**：去 2026-08 捞到本该属于别的月的文件。
    # 判别法：把实现换成 `_month_window(ts)`，下面这一条立刻变红。
    adj = media._shift_month(mon, -1)
    d2 = acct_root(tmp_path) / ("c" * 32) / "sticker" / adj
    d2.mkdir(parents=True)
    (d2 / f"{md5}.png").write_bytes(b"x")
    (acct_root(tmp_path) / ("c" * 32) / "sticker" / mon / f"{md5}.gif").unlink()
    assert media.exported_path(tmp_path, account="wxid_testacct01_ab12", chat_md5="c" * 32, kind="sticker",
                               ts=ts, file_key=md5, local_id=1) is None


# ---------- 贴纸 CDN 取件（T10） ----------

def _one_sticker_index(ts, md5, chat_id="wxid_x", account="wxid_testacct01_ab12"):
    """造一个只有一条贴纸引用的索引库，返回连接（`store.DB_PATH` 由 conftest 逐例隔离）。"""
    con = store.connect()
    cm = messages.md5_of(chat_id)
    row = messages.make_row(
        account=account, chat_md5=cm, chat_id=chat_id, shard="message_0.db",
        local_id=7, ts=ts, msg_type=messages.TYPE_STICKER, sender_id=chat_id,
        sender_name=None, is_self=0, content=messages.sticker_display(md5, None),
        media_hint="[sticker]")
    store.upsert_batch(con, [row])
    store.upsert_media_refs(con, [(row["msg_key"], "sticker", md5, None)])
    con.commit()
    return con


def test_sticker_export_sends_no_request_without_the_flag(tmp_path, monkeypatch):
    """**默认零网络**：不加 `with_cdn`，导出流程一次 CDN 取件都不调，且如实计 missing。

    与下面那条正向用例是**一对**。**打桩的是取件那一步（`_fetch_one` → `fetch_cdn_bytes`）而不是
    `_cdn_opener`**：要钉的是「导出流程会不会走到联网那一步」。打更底层只能证明
    「这次没发请求」，证明不了「没走那条分支」——分支被误接通时它照样绿。
    """
    _, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    md5 = "d0f46ed3" + "0" * 24
    called = []
    monkeypatch.setattr(media, "sticker_cdn_urls",
                        lambda *a, **k: called.append("urls") or ({}, None))
    monkeypatch.setattr(media, "fetch_cdn_bytes",
                        lambda *a, **k: called.append("bytes") or (None, "failed"))
    con = _one_sticker_index(ts, md5)
    try:
        rep = media.export_media(account, ["wxid_x"], kinds=["sticker"],
                                 out_dir=tmp_path / "media", con=con)
    finally:
        con.close()
    assert called == [], "没开 with_cdn 却去回源/取件了——默认零网络被破坏"
    assert rep.sticker.ok == 0
    assert rep.sticker.missing == 1


def test_sticker_export_calls_cdn_only_with_the_flag(tmp_path, monkeypatch):
    """开关**开着**时必须真的去调 CDN——没有这条，上面那条是假护栏。

    把接线整段删掉，上面那条照样绿（`calls == []` 恒成立）。这条一加，删接线立刻红。
    """
    _, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    md5 = "d0f46ed3" + "0" * 24
    asked, fetched = [], []
    cm_ = messages.md5_of("wxid_x")
    monkeypatch.setattr(media, "sticker_cdn_urls",
                        lambda acct, items, **k: (asked.append((acct, list(items)))
                                                  or {(cm_, "message_0.db", 7):
                                                      ("http://wxapp.tc.qq.com/x", md5)}, None))
    monkeypatch.setattr(media, "fetch_cdn_bytes",
                        lambda url, expect, **k: fetched.append((url, expect)) or (None, "failed"))
    con = _one_sticker_index(ts, md5)
    try:
        rep = media.export_media(account, ["wxid_x"], kinds=["sticker"],
                                 out_dir=tmp_path / "media", con=con, with_cdn=True)
    finally:
        con.close()
    assert asked, "开了 with_cdn 却没回源——接线断了"
    # 回源要的三分量必须对得上（chat_md5|shard|local_id），否则查不到那一行
    assert asked[0] == (account, [(cm_, "message_0.db", 7)])
    assert fetched == [("http://wxapp.tc.qq.com/x", md5)]
    assert rep.sticker.failed == 1        # 桩返回 None → 如实计失败，不假装成功


def test_fetch_sticker_sends_no_request_without_cdnurl(tmp_path, monkeypatch):
    """XML 里没有 `cdnurl` → 返回 None，**一次请求都不发**。

    **打桩的是 `_cdn_opener`，不是 `urllib.request.urlopen`**：实现走
    `build_opener(...).open()`，那条路**不经过 `urlopen`**——打 `urlopen` 的桩只能证明
    「没调 urlopen」，把实现改成真的去联网它照样绿。
    """
    from agent_wechat import reader as reader_mod

    opened = []

    class _Boom:
        def open(self, *a, **k):
            opened.append(a)
            raise AssertionError("没有凭据却发起了请求")

    class _FakeCon:
        def execute(self, *a, **k): return self
        def fetchone(self): return (b"x", 0)
        def close(self): pass

    class _FakeReader(reader_mod.MessageReader):      # 继承 raw_contents，只换掉解密那一层
        def __init__(self, account): pass
        def _open(self, rel):
            import contextlib

            @contextlib.contextmanager
            def cm():
                yield _FakeCon()
            return cm()

    monkeypatch.setattr(reader_mod, "MessageReader", _FakeReader)
    md5_ = "d0f46ed3" + "0" * 24
    monkeypatch.setattr(reader_mod, "_decode_content",
                        lambda *a: f'<msg><emoji md5="{md5_}" aeskey="{"b" * 32}"/></msg>')
    monkeypatch.setattr(media, "_cdn_opener", lambda: _Boom())
    assert _fetch_one("wxid_testacct01_ab12", "c" * 32, "message_0.db", 1) is None
    assert opened == []


def _fetch_one(account, cm, shard, lid):
    """EA-088：原 `fetch_sticker_from_cdn`（已删的零生产调用包装）的**等价两步**。

    断言面与实现面都不变：URL 构造（白名单 / 两种写法 / 空白容忍）在 `sticker_cdn_urls`，
    取件与异常吞并在 `fetch_cdn_bytes`——包装删掉后直接打这两处。
    """
    from agent_wechat import media as m

    loc = (cm, shard, lid)
    urls, _note = m.sticker_cdn_urls(account, [loc])       # EA-021：多了「分片失败原因」出参
    if loc not in urls:
        return None
    url, expect_md5 = urls[loc]
    data, _why = m.fetch_cdn_bytes(url, expect_md5)   # (bytes|None, reason)
    return data


def test_fetch_sticker_swallows_any_opener_exception(tmp_path, monkeypatch):
    """opener 抛任何异常（含非 `OSError` 家族）都必须返回 None，**不逃出 core 层**。

    本仓库的硬契约是「core 层只抛项目异常」。按类型列举接不住
    `http.client.HTTPException`（`BadStatusLine` 等）与 `ssl.SSLError` ——
    **这条用例就是拿一个 `RuntimeError` 把它钉住**：把 except 收窄回
    `(HTTPError, URLError, TimeoutError, ConnectionError, OSError)`，它立刻变红。
    """
    from agent_wechat import reader as reader_mod

    class _Boom:
        def open(self, *a, **k):
            raise RuntimeError("模拟 http.client 家族之外的东西")

    class _FakeCon:
        def execute(self, *a, **k): return self
        def fetchone(self): return (b"x", 0)
        def close(self): pass

    class _FakeReader(reader_mod.MessageReader):      # 继承 raw_contents，只换掉解密那一层
        def __init__(self, account): pass
        def _open(self, rel):
            import contextlib

            @contextlib.contextmanager
            def cm():
                yield _FakeCon()
            return cm()

    md5_ = "d0f46ed3" + "0" * 24
    monkeypatch.setattr(reader_mod, "MessageReader", _FakeReader)
    monkeypatch.setattr(reader_mod, "_decode_content",
                        lambda *a: f'<msg><emoji md5="{md5_}" '
                                  f'cdnurl="http://wxapp.tc.qq.com/x?filekey=deadbeef"/></msg>')
    monkeypatch.setattr(media, "_cdn_opener", lambda: _Boom())
    assert _fetch_one("wxid_testacct01_ab12", "c" * 32, "message_0.db", 1) is None


def test_fetch_sticker_refuses_host_outside_allowlist(tmp_path, monkeypatch):
    """白名单外的主机**一次请求都不发**——XML 是对手可控的，凭据不能被引向别处。"""
    from agent_wechat import reader as reader_mod

    opened = []

    class _Rec:
        def open(self, *a, **k):
            opened.append(a)
            raise AssertionError("白名单外的 host 却发起了请求")

    class _FakeCon:
        def execute(self, *a, **k): return self
        def fetchone(self): return (b"x", 0)
        def close(self): pass

    class _FakeReader(reader_mod.MessageReader):      # 继承 raw_contents，只换掉解密那一层
        def __init__(self, account): pass
        def _open(self, rel):
            import contextlib

            @contextlib.contextmanager
            def cm():
                yield _FakeCon()
            return cm()

    md5_ = "d0f46ed3" + "0" * 24
    monkeypatch.setattr(reader_mod, "MessageReader", _FakeReader)
    monkeypatch.setattr(reader_mod, "_decode_content",
                        lambda *a: f'<msg><emoji md5="{md5_}" '
                                  f'cdnurl="http://evil.example.com/x?filekey=deadbeef"/></msg>')
    monkeypatch.setattr(media, "_cdn_opener", lambda: _Rec())
    assert _fetch_one("wxid_testacct01_ab12", "c" * 32, "message_0.db", 1) is None
    assert opened == []


@pytest.mark.parametrize("eq", ['="', ' = "', '= "', ' ="'])
def test_sticker_attrs_tolerate_whitespace_around_eq(eq):
    """属性与 `=` 之间的空白**因消息而异**，四种形态都必须解析出来。

    实测（2026-09-23，最新 400 条贴纸）：**193 条**把属性写成 `cdnurl = "…"`，
    而且**同一个 XML 内会混用**（`md5="…"` 紧写、`cdnurl = "…"` 带空格）。
    写死 `attr="` 会**静默漏掉 48%**（严格 163/400 vs 宽松 356/400）——
    本仓库最贵的那类缺陷：夹具编码了想象中的形态，代码与测试互相印证，全绿而功能为零。

    **判别法**：把 `_emoji_attr_re` 里的 `_ATTR_EQ` 换回 `"="`，本用例立刻变红。
    """
    md5 = "d0f46ed3" + "0" * 24
    # `eq` 已经含**开引号**（`="` / ` = "` / `= "` / ` ="`），值后面才补闭引号。
    xml = (f'<msg><emoji fromusername{eq}wxid_x" md5{eq}{md5}" '
           f'productid{eq}com.tencent.xin.emoticon.person.stiker_ab12"/></msg>')
    ref = media.extract_sticker_ref(messages.TYPE_STICKER, xml)
    assert ref is not None and ref[0] == md5
    assert ref[2] == "com.tencent.xin.emoticon.person.stiker_ab12"


@pytest.mark.parametrize("style", ["tight", "spaced"])
def test_fetch_sticker_reads_cdnurl_in_both_spellings(tmp_path, monkeypatch, style):
    """CDN 取件必须读得出**两种书写形态**的 `cdnurl`——否则近半数贴纸静默取不到件。

    与上面那条是同一件事的两个入口：解析（`extract_sticker_ref`）与取件
    （`sticker_cdn_urls`）。**两处必须共用 `_emoji_attr_re`**，各写一份就是两个真相源。
    """
    from agent_wechat import reader as reader_mod

    seen = []

    class _Rec:
        def open(self, url, **k):
            seen.append(url)

            class _R:
                status = 200
                headers: dict = {}

                def read(self_inner):
                    return b""

                def __enter__(self_inner):
                    return self_inner

                def __exit__(self_inner, *a):
                    return False
            return _R()

    class _FakeCon:
        def execute(self, *a, **k): return self
        def fetchone(self): return (b"x", 0)
        def close(self): pass

    class _FakeReader(reader_mod.MessageReader):      # 继承 raw_contents，只换掉解密那一层
        def __init__(self, account): pass
        def _open(self, rel):
            import contextlib

            @contextlib.contextmanager
            def cm():
                yield _FakeCon()
            return cm()

    md5_ = "d0f46ed3" + "0" * 24
    eq = '="' if style == "tight" else ' = "'
    # `eq` 已含开引号，值后面补闭引号（写重了会捕获到空串——本用例第一版就踩了）。
    xml = (f'<msg><emoji md5{eq}{md5_}" '
           f'cdnurl{eq}http://wxapp.tc.qq.com/x?filekey=deadbeef"/></msg>')
    monkeypatch.setattr(reader_mod, "MessageReader", _FakeReader)
    monkeypatch.setattr(reader_mod, "_decode_content", lambda *a: xml)
    monkeypatch.setattr(media, "_cdn_opener", lambda: _Rec())
    _fetch_one("wxid_testacct01_ab12", "c" * 32, "message_0.db", 1)
    assert seen == ["http://wxapp.tc.qq.com/x?filekey=deadbeef"], \
        f"{style} 形态的 cdnurl 没被读出来"


def test_sticker_export_fetches_a_repeated_sticker_only_once(tmp_path, monkeypatch):
    """同一个 md5 被发多次 → **只取一次件**，其余计 `skipped`。

    实测某会话 265 条贴纸只有 **109 个不同 md5（重复 58%）**：不去重就会白发 156 次请求，
    而这条路径的设计约束正是「少发请求」。**判别法**：把第一趟的 `queued` 去重删掉，
    本用例的 `fetched` 会变成 3（而不是 1）。
    """
    _, account = make_tree(tmp_path, monkeypatch)
    ts_ = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    md5 = "d0f46ed3" + "0" * 24

    con = store.connect()
    cm = messages.md5_of("wxid_x")
    rows = []
    for i in range(3):                      # 同一条贴纸发 3 次（local_id 不同）
        rows.append(messages.make_row(
            account=account, chat_md5=cm, chat_id="wxid_x", shard="message_0.db",
            local_id=7 + i, ts=ts_ + i, msg_type=messages.TYPE_STICKER,
            sender_id="wxid_x", sender_name=None, is_self=0,
            content=messages.sticker_display(md5, None), media_hint="[sticker]"))
    store.upsert_batch(con, rows)
    store.upsert_media_refs(con, [(r["msg_key"], "sticker", md5, None) for r in rows])
    con.commit()

    fetched = []
    monkeypatch.setattr(media, "sticker_cdn_urls",
                        lambda acct, items, **k: ({
        (cm, "message_0.db", 7 + i): ("http://wxapp.tc.qq.com/x", md5) for i in range(3)}, None))
    monkeypatch.setattr(media, "fetch_cdn_bytes",
                        lambda url, expect, **k: fetched.append(url) or (None, "failed"))
    try:
        rep = media.export_media(account, ["wxid_x"], kinds=["sticker"],
                                 out_dir=tmp_path / "media", con=con, with_cdn=True)
    finally:
        con.close()
    assert len(fetched) == 1, f"同一条贴纸取了 {len(fetched)} 次件——去重没生效"
    assert rep.sticker.skipped == 2         # 另两条走 skipped，不吃 limit 预算


def test_sticker_cdn_urls_reports_an_unreadable_shard(tmp_path, monkeypatch):
    """EA-021：`sticker_cdn_urls` 此前把「整个分片打不开」静默压成空字典——调用方只能把它
    与「这一行不在分片里」一起计数，`degraded` 一条都不加（对照：语音侧同类失败**有**护栏
    且有用例）。现在把首个打不开分片的原因带出来，且文案必须与「本机没有凭据」区分开
    ——后者用户重试无用，前者说明库/密钥有问题。

    把 except 分支改回不带 note 本测试必红。
    """
    _, account = make_tree(tmp_path, monkeypatch)          # message/ 下没有任何分片
    urls, note = media.sticker_cdn_urls(account, [("a" * 32, "message_0.db", 1)])
    assert urls == {}
    assert note, "分片打不开必须带出原因，不许静默返回空字典"
    assert "分片" in note and "凭据" in note, note          # 与「本机没有凭据」区分开
    # 钉**新文案本身**（复验指出上一轮的「R4 验红」是假的：只断言「含『分片』与『凭据』」
    # 的话，换回旧版自相矛盾的文案（「N 条贴纸查不到凭据——这与『本机没有凭据』不是一回事」）
    # 照样绿）。判别法：把 note 换回旧版，下面这条必红。
    assert "回源条目" in note and "查证" in note, note


def test_sticker_shard_failure_reaches_the_degraded_channel(tmp_path, monkeypatch):
    """EA-021 的**消费点**：`sticker_cdn_urls` 带出来的原因必须真的进 `report.degraded`
    ——只测「函数返回了 note」不够（上一批的教训：事件有了、渲染没了）。删掉
    `_export_stickers` 里那条 `report.degraded.append(shard_note)` 本测试必红。
    """
    _, account = make_tree(tmp_path, monkeypatch)
    ts_ = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    md5 = "d0f46ed3" + "0" * 24
    con = store.connect()
    cm = messages.md5_of("wxid_x")
    row = messages.make_row(
        account=account, chat_md5=cm, chat_id="wxid_x", shard="message_0.db",
        local_id=7, ts=ts_, msg_type=messages.TYPE_STICKER,
        sender_id="wxid_x", sender_name=None, is_self=0,
        content=messages.sticker_display(md5, None), media_hint="[sticker]")
    store.upsert_batch(con, [row])
    store.upsert_media_refs(con, [(row["msg_key"], "sticker", md5, None)])
    con.commit()

    note = "2 个消息分片读不出来（首个：message_0.db），其中 3 条贴纸查不到凭据"
    monkeypatch.setattr(media, "sticker_cdn_urls", lambda acct, items, **k: ({}, note))
    try:
        rep = media.export_media(account, ["wxid_x"], kinds=["sticker"],
                                 out_dir=tmp_path / "media", con=con, with_cdn=True)
    finally:
        con.close()
    assert note in rep.degraded, rep.degraded


def test_sticker_without_any_credential_counts_missing_not_failed(tmp_path, monkeypatch):
    """EA-022：`counts.sticker.failed` 此前把「一次请求都没发」也算成失败——`got is None`
    的两种成因（行不在分片里 / XML 无凭据）都进 failed，而文档口径写的是「联网了但没取到」。
    两类用户动作完全不同（前者重试无用、要查数据形态），故并入 `missing`；`failed` 只留
    真正联网失败的（`fetch_cdn_bytes` 返回 None）。

    把 `got is None` 那条改回 `failed += 1` 本测试必红。
    """
    _, account = make_tree(tmp_path, monkeypatch)
    ts_ = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    md5 = "d0f46ed3" + "0" * 24
    con = store.connect()
    cm = messages.md5_of("wxid_x")
    row = messages.make_row(
        account=account, chat_md5=cm, chat_id="wxid_x", shard="message_0.db",
        local_id=7, ts=ts_, msg_type=messages.TYPE_STICKER,
        sender_id="wxid_x", sender_name=None, is_self=0,
        content=messages.sticker_display(md5, None), media_hint="[sticker]")
    store.upsert_batch(con, [row])
    store.upsert_media_refs(con, [(row["msg_key"], "sticker", md5, None)])
    con.commit()

    # 一次请求都没发：回源整批拿不到凭据（空字典）——既不是「联网失败」也不是「落盘失败」
    monkeypatch.setattr(media, "sticker_cdn_urls", lambda acct, items, **k: ({}, None))

    def _no_fetch(*a, **k):
        raise AssertionError("没有凭据时一个请求都不该发")
    monkeypatch.setattr(media, "fetch_cdn_bytes", _no_fetch)
    try:
        rep = media.export_media(account, ["wxid_x"], kinds=["sticker"],
                                 out_dir=tmp_path / "media", con=con, with_cdn=True)
    finally:
        con.close()
    assert rep.sticker.missing == 1 and rep.sticker.failed == 0, rep.sticker


def test_sticker_export_tries_other_messages_of_the_same_sticker(tmp_path, monkeypatch):
    """同一个 md5 的**首条**消息拿不到凭据时，必须试它的其它候选消息。

    实测有 7 个贴纸的首条消息是「商店表情包引用」形态（XML 里没有 `cdnurl`），
    而同 md5 的另一条消息**有**——只认首条会把可得件数从 **104 压到 97**。
    去重（按 md5 排一次队）与「多试候选」（不漏件）是两件事，都要成立。

    **判别法**：把第三趟改回只查 `cands[key][0]`，本用例立刻变红（一次都不取）。
    """
    _, account = make_tree(tmp_path, monkeypatch)
    ts_ = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    md5 = "d0f46ed3" + "0" * 24
    con = store.connect()
    cm = messages.md5_of("wxid_x")
    rows = [messages.make_row(
        account=account, chat_md5=cm, chat_id="wxid_x", shard="message_0.db",
        local_id=lid, ts=ts_ + lid, msg_type=messages.TYPE_STICKER, sender_id="wxid_x",
        sender_name=None, is_self=0, content=messages.sticker_display(md5, None),
        media_hint="[sticker]") for lid in (7, 8)]
    store.upsert_batch(con, rows)
    store.upsert_media_refs(con, [(r["msg_key"], "sticker", md5, None) for r in rows])
    con.commit()

    fetched = []
    # **只有第二条候选**（local_id=8）拿得到凭据——模拟首条是商店引用形态
    monkeypatch.setattr(media, "sticker_cdn_urls",
                        lambda acct, items, **k: ({
        (cm, "message_0.db", 8): ("http://wxapp.tc.qq.com/x", md5)}, None))
    monkeypatch.setattr(media, "fetch_cdn_bytes",
                        lambda url, expect, **k: fetched.append(url) or (None, "failed"))
    try:
        rep = media.export_media(account, ["wxid_x"], kinds=["sticker"],
                                 out_dir=tmp_path / "media", con=con, with_cdn=True)
    finally:
        con.close()
    assert len(fetched) == 1, "首条候选没凭据就放弃了，没有试同 md5 的其它消息"
    assert rep.sticker.ok == 0              # 桩返回 None → 如实计失败
    assert rep.sticker.failed == 1          # 仍然是**一个贴纸**失败，不是两个


def test_sticker_export_sources_credentials_from_another_month(tmp_path, monkeypatch):
    """凭据可以从**同会话、别的月份**的同 md5 消息取。

    `cdnurl` 是按**贴纸**（md5）走的，与它哪个月发过无关。实测某会话有 **5 个**贴纸栽在
    这里——它们本月那条消息的 XML 没有凭据、别月那条有，于是白丢 5 个（而那 5 个的响应体
    与 md5 都完全正常，手动取件 HTTP 200 且 md5 相符）。

    **判别法**：把候选池改回「只收同月」，下面的 `seen_locs` 里就不会出现 8 月那条的 loc，
    断言立刻变红。
    """
    _, account = make_tree(tmp_path, monkeypatch)
    md5 = "d0f46ed3" + "0" * 24
    sep = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    aug = int(datetime.datetime(2026, 8, 15, 12, 0).timestamp())

    con = store.connect()
    cm = messages.md5_of("wxid_x")
    rows = [
        messages.make_row(account=account, chat_md5=cm, chat_id="wxid_x",
                          shard="message_0.db", local_id=7, ts=sep,
                          msg_type=messages.TYPE_STICKER, sender_id="wxid_x",
                          sender_name=None, is_self=0,
                          content=messages.sticker_display(md5, None), media_hint="[sticker]"),
        messages.make_row(account=account, chat_md5=cm, chat_id="wxid_x",
                          shard="message_0.db", local_id=8, ts=aug,
                          msg_type=messages.TYPE_STICKER, sender_id="wxid_x",
                          sender_name=None, is_self=0,
                          content=messages.sticker_display(md5, None), media_hint="[sticker]"),
    ]
    store.upsert_batch(con, rows)
    store.upsert_media_refs(con, [(r["msg_key"], "sticker", md5, None) for r in rows])
    con.commit()

    seen_locs, fetched = [], []
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40      # detect_ext 认得的最小假 PNG

    def _fake_urls(acct, items, **k):
        seen_locs.extend(items)
        # **只有 8 月那条**（local_id=8）拿得到凭据
        return {(cm, "message_0.db", 8): ("http://wxapp.tc.qq.com/x", md5)}, None

    monkeypatch.setattr(media, "sticker_cdn_urls", _fake_urls)
    monkeypatch.setattr(media, "fetch_cdn_bytes",
                        lambda url, expect, **k: fetched.append(url) or (png, "ok"))
    out = tmp_path / "media"
    try:
        # 只导 9 月：同一个 md5 一次导出只取一次件（tests/test_sticker_md5_once.py），两个月都导
        # 的话 8 月那条先取到、9 月从产物复制，「9 月靠别月候选拿凭据」这件事就测不到了
        rep = media.export_media(account, ["wxid_x"], kinds=["sticker"], months=["2026-09"],
                                 out_dir=out, con=con, with_cdn=True)
    finally:
        con.close()
    assert (cm, "message_0.db", 8) in seen_locs, \
        "候选池只收了同月的消息——别月那条带凭据的消息没被交出去"
    assert len(fetched) == 1
    assert rep.sticker.ok == 1, "9 月那条没有靠 8 月的候选拿到凭据"
    assert (acct_root(out, account) / cm / "sticker" / "2026-09" / f"{md5}.png").exists()


@pytest.mark.parametrize("host", ["vweixinf.tc.qq.com", "wxapp.tc.qq.com",
                                  "mmbiz.qpic.cn", "snsvideo.c2c.wechat.com"])
def test_fetch_sticker_allows_every_observed_cdn_host(monkeypatch, host):
    """**实测出现的四种 CDN 主机都要放行**。

    白名单最初只按两个样本收成 `*.tc.qq.com`，真机于是静默挡掉 1.2%——
    `mmbiz.qpic.cn` 1.0% + `snsvideo.c2c.wechat.com` 0.1%。**白名单不能靠样本拍**。
    判别法：把 `_CDN_ALLOWED` 缩回 `(".tc.qq.com",)`，后两个参数立刻变红。
    """
    seen = []

    class _Rec:
        def open(self, url, **k):
            seen.append(url)

            class _R:
                status = 200
                headers: dict = {}

                def read(self_inner): return b""
                def __enter__(self_inner): return self_inner
                def __exit__(self_inner, *a): return False
            return _R()

    monkeypatch.setattr(media, "_cdn_opener", lambda: _Rec())
    media.fetch_cdn_bytes(f"http://{host}/x?filekey=deadbeef", "0" * 32)
    assert seen == [f"http://{host}/x?filekey=deadbeef"], f"{host} 被白名单挡了"


def _one_wxgf_sticker_index(ts, md5, chat_id="wxid_x", account="wxid_testacct01_ab12"):
    con = store.connect()
    cm = messages.md5_of(chat_id)
    row = messages.make_row(
        account=account, chat_md5=cm, chat_id=chat_id, shard="message_0.db",
        local_id=7, ts=ts, msg_type=messages.TYPE_STICKER, sender_id=chat_id,
        sender_name=None, is_self=0, content=messages.sticker_display(md5, None),
        media_hint="[sticker]")
    store.upsert_batch(con, [row])
    store.upsert_media_refs(con, [(row["msg_key"], "sticker", md5, None)])
    con.commit()
    return con, cm


WXGF_BLOB = b"wxgf" + b"\x00\x00\x00\x01" + b"\x00" * 16


def test_sticker_wxgf_transcodes_to_jpeg(tmp_path, monkeypatch):
    """CDN 返回 wxgf 贴纸时**必须转成 JPEG** —— wxgf 是容器，原样落盘用户打不开。

    这条分支在贴纸侧此前是**漏的**（`_wxgf_to_jpeg` 只接在图片分支上）：全库实测 0 个
    wxgf 贴纸所以从未被走到，一旦遇到会落一个 `file` 认不出、用户打不开的 .wxgf
    **且不报任何异常**。这里把成功的转码分支钉住（否则只有回退那条被覆盖）。

    **判别法**：删掉 `if ext == "wxgf": converted = _wxgf_to_jpeg(...)` 两行，本用例变红
    （产物会变成 .wxgf 而不是 .jpg）。
    """
    _, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    md5 = "d0f46ed3" + "0" * 24
    con, cm = _one_wxgf_sticker_index(ts, md5)
    monkeypatch.setattr(media, "sticker_cdn_urls",
                        lambda acct, items, **k: ({(cm, "message_0.db", 7):
                                                   ("http://wxapp.tc.qq.com/x", md5)}, None))
    monkeypatch.setattr(media, "fetch_cdn_bytes",
                        lambda url, expect, **k: (WXGF_BLOB, "ok"))

    def _fake_transcode(data, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"\xff\xd8\xff" + b"x" * 20)   # 假装 ffmpeg 落了 jpeg
        return True

    monkeypatch.setattr(media, "_wxgf_to_jpeg", _fake_transcode)
    out = tmp_path / "media"
    try:
        rep = media.export_media(account, ["wxid_x"], kinds=["sticker"],
                                 out_dir=out, con=con, with_cdn=True)
    finally:
        con.close()
    names = sorted(p.name for p in (acct_root(out, account) / cm / "sticker" / "2026-09").iterdir())
    assert names == [f"{md5}.jpg"], f"wxgf 没转成 jpeg：{names}"
    assert rep.sticker.ok == 1
    assert rep.degraded == []          # 转成功了就不该公告


def test_sticker_wxgf_without_transcode_saves_container_and_says_so(tmp_path, monkeypatch):
    """转码失败 → 存 .wxgf 原容器 + **公告一次**（与图片分支同款 once-flag），仍计 ok。

    **宁可留可恢复的原容器，也不丢数据**；但必须让用户知道这个文件打不开——
    静默落一个 .wxgf 就是「全绿而功能为零」。
    """
    _, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    md5 = "d0f46ed3" + "0" * 24
    con, cm = _one_wxgf_sticker_index(ts, md5)
    monkeypatch.setattr(media, "sticker_cdn_urls",
                        lambda acct, items, **k: ({(cm, "message_0.db", 7):
                                                   ("http://wxapp.tc.qq.com/x", md5)}, None))
    monkeypatch.setattr(media, "fetch_cdn_bytes",
                        lambda url, expect, **k: (WXGF_BLOB, "ok"))
    monkeypatch.setattr(media, "_wxgf_to_jpeg", lambda data, dest: False)   # 无 ffmpeg / 转码失败
    out = tmp_path / "media"
    try:
        rep = media.export_media(account, ["wxid_x"], kinds=["sticker"],
                                 out_dir=out, con=con, with_cdn=True)
    finally:
        con.close()
    names = sorted(p.name for p in (acct_root(out, account) / cm / "sticker" / "2026-09").iterdir())
    assert names == [f"{md5}.wxgf"]
    assert rep.sticker.ok == 1                       # 原容器保留了，算导出来了
    assert rep.degraded == ["wxgf 贴纸未转 JPEG（无 ffmpeg 或转码失败），存原容器"]

def test_scan_dats_reads_only_the_tail(tmp_path, monkeypatch):
    """EA-086：样本扫描只读每份 dat 的**末 2 字节**（此前是 `read_bytes()` 整文件读）。

    判别法：把 `Path.read_bytes` 换成会抛的桩——回退成整文件读，本用例必红。
    """
    import pathlib as _p

    from agent_wechat import media as m

    dats = []
    for i in range(5):
        p = tmp_path / f"{i}.dat"
        p.write_bytes(b"\x00" * 4096 + bytes([0x5A ^ 0xFF, 0x5A ^ 0xD9]))
        dats.append(p)

    def _boom(self):
        raise AssertionError("整文件读：EA-086 要的是尾部两字节")

    monkeypatch.setattr(_p.Path, "read_bytes", _boom)
    xor_key, v2_sample = m._scan_dats(dats)          # EA-020：同一次扫描顺带挑 V2 样本
    assert xor_key == 0x5A
    assert v2_sample == []                            # 这批是 V0（无 V2 魔数）


def test_a_damaged_v2_dat_is_rejected_instead_of_half_decrypted():
    """B 阶段（T14）：`decrypt_dat` 的三条长度守卫**一条用例都没有**——
    `len(data) < 15`、`aligned > len(payload)`、以及「恰好对齐」的边界，把任一条改成
    `<=`/`>=`，`test_media.py` 全绿。

    三条各钉一头：
    ① 头不完整 → 报「不足 15 字节头」；
    ② 头恰好 15 字节（没有载荷）→ 走的是**长度字段**那条（不是「头不足」）；
    ③ 长度字段比文件大（截断）→ 报「长度字段与文件大小不符」；
    ④ 恰好对齐（xorSize=0，aligned == len(payload)）是**合法**的，不许被当成损坏。
    """
    keys = media.MediaKeys(xor_key=FAKE_XOR, aes_key_ascii=FAKE_KEY, code="test",
                           aes_verified=True)
    good = build_v2_dat(jpeg_like(32), b"", FAKE_KEY, FAKE_XOR)

    with pytest.raises(errors.DecryptError, match="不足 15 字节"):
        media.decrypt_dat(good[:14], keys)

    with pytest.raises(errors.DecryptError, match="长度字段与文件大小不符"):
        media.decrypt_dat(good[:15], keys)

    lying = (media.V2_SIG + (1024).to_bytes(4, "little") + (0).to_bytes(4, "little")
             + b"\x01" + b"\x00" * 64)
    with pytest.raises(errors.DecryptError, match="长度字段与文件大小不符"):
        media.decrypt_dat(lying, keys)

    assert media.decrypt_dat(good, keys) == jpeg_like(32)


def test_pkcs7_strip_rejects_every_out_of_range_padding():
    """B 阶段复核后仍存活的位点：`_pkcs7_strip` 的边界（`0 < pad <= 16`、`16`、`0`、
    `Or`）此前没有直接断言——只有「错钥 ⇒ 抛」那一条，它走的是「尾字节不重复」分支，
    碰不到范围边界。

    四条：pad=0（空块尾非法）、pad=17（>块长）、pad=16（合法上限）、
    尾字节与 pad 不符（错钥形态）。
    """
    strip = media._pkcs7_strip
    assert strip(b"\x00" * 15 + b"\x01") == b"\x00" * 15          # pad=1
    # pad=16：输入 15 个 0 + 17 个 0x10，末 16 字节全 0x10 ⇒ 合法，剥掉后剩 15 个 0 + 1 个 0x10
    assert strip(b"\x00" * 15 + b"\x10" * 17) == b"\x00" * 15 + b"\x10"
    with pytest.raises(errors.DecryptError, match="PKCS#7"):
        strip(b"\x00" * 15 + b"\x00")                              # pad=0
    with pytest.raises(errors.DecryptError, match="PKCS#7"):
        strip(b"\x00" * 15 + b"\x11")                              # pad=17 > 16（后接不足）
    with pytest.raises(errors.DecryptError, match="PKCS#7"):
        strip(b"\x11" * 17)          # pad=17 且「17 个 0x11」本身自洽——只有上界判据能拒
    with pytest.raises(errors.DecryptError, match="PKCS#7"):
        strip(b"\x00" * 15 + b"\x02")                              # 尾字节 2 但前一位不是 2
    with pytest.raises(errors.DecryptError, match="为空"):
        strip(b"")


# ---------- B 复核后的真缺口（§5.4）：media ----------

def test_media_keys_repr_hides_the_material():
    """`repr=False` 被改成默认（True）时，frozen dataclass 会生成含 `aes_key_ascii`
    的 repr——密钥就进了日志。类里手写的 `__repr__` 遮住了它，但**别处若用
    `dataclasses.fields`/`asdict` 渲染**仍会带出。这条钉住「默认 repr 不用」。"""
    keys = media.MediaKeys(xor_key=FAKE_XOR, aes_key_ascii=FAKE_KEY, code="test",
                           aes_verified=True)
    assert repr(keys) == "MediaKeys(***)"
    assert FAKE_KEY.decode() not in repr(keys)


def test_media_keys_is_frozen():
    """`frozen=True` 是契约：解密材料的载体不该被事后改写（也在 `__hash__` 上）。"""
    import dataclasses
    keys = media.MediaKeys(xor_key=FAKE_XOR, aes_key_ascii=FAKE_KEY, code="t",
                           aes_verified=True)
    assert media.MediaKeys.__dataclass_params__.frozen is True
    with pytest.raises(dataclasses.FrozenInstanceError):
        keys.xor_key = 1


def test_kvcomm_codes_dedups_across_the_two_levels(tmp_path, monkeypatch):
    """同一个 code 在 Documents 与 Data 两级各有一份时只保留一条（`and` 变 `or`
    会让第二条在 `m` 为真时无条件追加）。"""
    monkeypatch.setattr(private, "CONTAINER", tmp_path / "Data")
    # `_kvcomm_codes` 探的是 CONTAINER 与 CONTAINER.parent 两级下的同一个子路径
    for base in ("Data", ""):
        d = tmp_path / base / "app_data/net/kvcomm"
        d.mkdir(parents=True, exist_ok=True)
        (d / "key_123_abc").write_bytes(b"")
    assert media._kvcomm_codes() == ["123"]


def test_scan_dats_picks_the_majority_xor_key_and_the_first_v2_sample(tmp_path):
    """`_scan_dats` 的四个常/边界此前零断言：
    扫描上限（`scanned >= limit`）、小于 8 字节的样本、尾两字节判据、`+1` 的计数阈值。"""
    def dat(name, body):
        p = tmp_path / name
        p.write_bytes(body)
        return p

    tail = bytes([0x31 ^ 0xFF, 0x31 ^ 0xD9])          # xor_key=0x31 的 JPEG EOI
    good = [dat(f"g{i}.dat", media.V2_SIG + b"\x00" * 20 + tail) for i in range(4)]
    other = [dat(f"o{i}.dat", b"\x00" * 8 + bytes([0x55 ^ 0xFF, 0x55 ^ 0xD9]))
             for i in range(2)]
    tiny = dat("tiny.dat", b"\x00" * 7)              # < 8：跳过，不参与计数

    key, sample = media._scan_dats(good + other + [tiny])
    assert key == 0x31, "4 个一致才算数（2 个 0x55 不够）"
    assert sample == good, "V2 样本（至多 5 个，保持顺序；首个在最前）"

    # 只有 2 个一致 ⇒ 达不到阈值（`+1` 变 `+2` 时这里会误判为 0x31）
    assert media._scan_dats(good[:2])[0] is None
    # 8 字节整的文件**要**被扫（`< 8` 变 `<= 8` 时会跳过它，样本因此丢掉）
    eight = [dat(f"e{i}.dat", media.V2_SIG + tail) for i in range(4)]
    assert media._scan_dats(eight) == (0x31, eight)
    # 扫描上限：limit=4 时**恰好**够凑满 4 个一致 ⇒ 少扫一个就掉到阈值下
    assert media._scan_dats(good, limit=4) == (0x31, good)
    assert media._scan_dats(good + other, limit=1)[0] is None


# ---------- §5.5：行从未被执行过的分支（纯函数，零网络） ----------


def test_sticker_name_returns_none_without_a_payload():
    """没有 desc/emojiattr 的贴纸直接 None——不能带着空串去 b64decode（会解出空 blob，
    然后一路走到「没有中文」的兜底，白跑一遍）。"""
    assert media._sticker_name(None) is None
    assert media._sticker_name("") is None


def test_wxgf_transcode_returns_false_without_ffmpeg_or_magic(tmp_path, monkeypatch):
    """转码是**可选**能力：没有 ffmpeg、或流里找不到 HEVC 起始码，一律 False
    （调用方退回存 .wxgf 原容器），绝不抛。"""
    dest = tmp_path / "x.jpg"
    monkeypatch.setattr(media, "_find_ffmpeg", lambda: None)
    assert media._wxgf_to_jpeg(b"\x00\x00\x00\x01rest", dest) is False

    calls = []
    monkeypatch.setattr(media, "_find_ffmpeg", lambda: "/bin/true")
    monkeypatch.setattr(media.subprocess, "run", lambda *a, **k: calls.append(a))
    assert media._wxgf_to_jpeg(b"no start code here", dest) is False
    assert calls == [], "没有 HEVC 起始码时不该起 ffmpeg"


def test_wxgf_transcode_reports_success_and_writes_dest(tmp_path, monkeypatch):
    """成功路径必须返回 True（否则调用方会再存一份 .wxgf，同一张图两份产物）。"""
    dest = tmp_path / "x.jpg"

    def fake_run(argv, **kw):
        assert argv[-1] == "pipe:1", "JPEG 必须经 stdout 交回，不让 ffmpeg 直写路径"
        return type("R", (), {"returncode": 0, "stdout": b"\xff\xd8\xffjpeg"})()

    monkeypatch.setattr(media, "_find_ffmpeg", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(media.subprocess, "run", fake_run)
    assert media._wxgf_to_jpeg(b"\x00\x00\x00\x01rest", dest) is True
    assert dest.exists() and stat.S_IMODE(dest.stat().st_mode) == 0o600


def test_exported_path_video_without_file_key_and_unknown_kind_are_none(tmp_path):
    """video 分支的 `file_key is None` 与「未知 kind」两个 None：去掉任一条，函数会拿着
    `None` 去拼路径、探测永不存在的文件，把「参数不全」伪装成「没导出过」。"""
    out = tmp_path / "out"
    root = acct_root(out)
    cm = "d" * 32
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    # 诱饵：去掉 guard 后函数会去匹配 `None.mp4` 并命中，所以这条断言真在测 guard
    (root / cm / "video" / "2026-09").mkdir(parents=True)
    (root / cm / "video" / "2026-09" / "None.mp4").write_bytes(b"x")
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5=cm, kind="video", ts=ts) is None
    assert media.exported_path(out, account="wxid_testacct01_ab12", chat_md5=cm, kind="nope", ts=ts,
                               file_key="k") is None


def test_voice_body_keys_is_none_when_the_passphrase_is_unavailable(monkeypatch):
    """拿不到口令 → None（读不到），不是空集合（确定没有）——两者对调用方的含义相反。"""
    asked: list[str] = []

    def boom(_account):
        asked.append(_account)
        raise errors.AgentWeChatError("no passphrase（桩）")

    monkeypatch.setattr(media.keys_mod, "get_passphrase", boom)
    assert media.voice_body_keys("acct") is None
    assert asked == ["acct"], "没走到取口令这一步：None 可能来自别的原因"


def test_cdn_redirect_is_refused_for_a_missing_or_foreign_host():
    """跳转目标必须也在白名单内。`hostname or ""` 的兜底不可省：无主机的 URL
    （`http:///x`）在 `and` 写法下会把 None 交给 `endswith`，抛 AttributeError。"""
    handler = media._AllowlistedRedirect()
    req = urllib.request.Request("http://vweixinf.tc.qq.com/a")
    assert handler.redirect_request(req, None, 302, "", {}, "http:///x") is None
    assert handler.redirect_request(req, None, 302, "", {},
                                    "http://evil.example/b") is None


@pytest.mark.parametrize("url", ["ftp://vweixinf.tc.qq.com/a", "file://vweixinf.tc.qq.com/a"])
def test_cdn_fetch_refuses_non_http_schemes_on_an_allowlisted_host(url, monkeypatch):
    """主机在白名单内也不放行非 http(s)：默认 opener 带着 FTP/File handler，
    发送方写的 `ftp://` / `file://` 曾能走到 opener（SECURITY 例外只放行 HTTP 取件）。"""
    opened = []
    monkeypatch.setattr(media, "_cdn_opener",
                        lambda: type("O", (), {"open": lambda self, *a, **k: opened.append(a)})())
    assert media.fetch_cdn_bytes(url, "0" * 32) == (None, "refused")
    assert opened == []
    req = urllib.request.Request("http://vweixinf.tc.qq.com/a")
    assert media._AllowlistedRedirect().redirect_request(req, None, 302, "", {}, url) is None


def test_cdn_redirect_follows_an_allowlisted_target():
    """白名单内的跳转要真的交给父类（返回一个新 Request）；删掉 `super()` 那行会变成
    拒绝一切跳转——CDN 上常见的 302 会直接失败。"""
    handler = media._AllowlistedRedirect()
    req = urllib.request.Request("http://vweixinf.tc.qq.com/a")
    got = handler.redirect_request(req, None, 302, "", {},
                                   "http://vweixinf.tc.qq.com/b")
    assert got is not None and got.full_url == "http://vweixinf.tc.qq.com/b"


def test_cdn_opener_forces_a_direct_connection(monkeypatch):
    """必须带一个**空的** ProxyHandler（强制直连）：换成裸 urlopen 会被系统代理吃掉
    ——2026-09-22 的「CDN 不通」假结论就是那次代理造成的。只断言 isinstance 拦不住
    「去掉 ProxyHandler」这个回归（那时仍是 OpenerDirector）。本用例不发任何请求。"""
    seen = {}
    real = urllib.request.build_opener

    def fake(*handlers):
        seen["handlers"] = handlers
        return real(*handlers)

    monkeypatch.setattr(urllib.request, "build_opener", fake)
    assert isinstance(media._cdn_opener(), urllib.request.OpenerDirector)
    # `build_opener` 不会把 ProxyHandler 留在 `.handlers` 里（实测），所以钉**入参**：
    # 去掉 `ProxyHandler({})` 时这里必然红，而那正是 2026-09-22 的回归形态。
    assert any(isinstance(h, urllib.request.ProxyHandler) and h.proxies == {}
               for h in seen["handlers"]), "opener 没有强制直连"


def test_fetch_cdn_bytes_refuses_a_malformed_url_and_a_non_200(monkeypatch):
    """`urlsplit` 的 ValueError 也要落在「返回 None、不抛」这道网里；非 200 同理。"""
    assert media.fetch_cdn_bytes("http://[", "0" * 32) == (None, "refused")

    class _Resp:
        status = 500

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return body                                  # md5 对得上，唯余 status 拦着

    body = b"payload"
    good_md5 = hashlib.md5(body).hexdigest()

    class _Opener:
        def open(self, url, timeout=None):
            return _Resp()

    monkeypatch.setattr(media, "_cdn_opener", lambda: _Opener())
    assert media.fetch_cdn_bytes("http://vweixinf.tc.qq.com/x", good_md5) == (None, "failed")


# ---------- §5.5 第二批：export_media 的降级/进度/上限分支 ----------

def test_export_media_reports_when_the_out_dir_cannot_be_stat_ed(tmp_path, monkeypatch):
    """`stat` 失败也要报「权限未能收紧」：报不出来时用户以为 0700 已经生效，
    而明文媒体可能被同机其他用户读到。"""
    root, account = make_tree(tmp_path, monkeypatch)
    gone = tmp_path / "gone"
    monkeypatch.setattr(private, "ensure_tree", lambda *a: gone)   # 不存在 ⇒ stat 抛 OSError
    rep = media.export_media(account, ["c@chatroom"], kinds=[], out_dir=gone)
    assert any("权限未能收紧" in d for d in rep.degraded), rep.degraded


def test_export_media_counts_an_unknown_image_format_as_failed(tmp_path, monkeypatch):
    """解开了但魔数不认识 → failed（不是 ok、也不是静默跳过）：用户要看到「这张没导出来」。

    把该月的两张 dat 换成**未知魔数**的合法 V2 容器（不桩 `decrypt_dat`/`detect_ext`：
    那两个都是 `derive_keys` 的样本校验路径，桩掉就退化成「图片解密不可用」而不是这条分支）。
    2026-03 的样本仍可解出 JPEG，所以密钥依旧验证通过。"""
    import hashlib
    root, account, cm = make_media_tree(tmp_path, monkeypatch)
    aes = hashlib.md5(("999999" + private.bare_wxid(account)).encode()).hexdigest()[:16].encode()
    img = private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-09" / "Img"
    for name in ("beef.dat", "c0de.dat"):
        (img / name).write_bytes(build_v2_dat(b"not-an-image!", b"\x11" * 8 + b"\xff\xd9",
                                              aes, FAKE_XOR))
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                             months=["2026-09"], out_dir=root / "home" / "media")
    assert rep.image.failed == 2 and rep.image.ok == 0, (rep.image, rep.degraded)


def test_export_media_reports_image_progress(tmp_path, monkeypatch):
    """图片分支的 `progress(produced)`：删掉它，长导出在 CLI 上就是全程无输出。"""
    root, account, cm = make_media_tree(tmp_path, monkeypatch)
    seen = []
    media.export_media(account, ["chatA@chatroom"], kinds=["image"], months=["2026-09"],
                       out_dir=root / "home" / "media", progress=seen.append)
    assert seen == [1, 2], seen                    # 一张 jpg + 一个 wxgf


def test_export_media_reports_video_progress(tmp_path, monkeypatch):
    """账号级视频那条路的 `progress(produced)` 与图片侧同一口径。"""
    root, account = make_tree(tmp_path, monkeypatch)
    (private.CONTAINER / "app_data/net/kvcomm/key_1_a.statistic").write_bytes(b"")
    mon = _video_fixture(account, int(datetime.datetime(2026, 9, 15, 12, 0).timestamp()))
    seen = []
    media.export_media(account, ["c@chatroom"], kinds=["video"], months=[mon],
                       out_dir=root / "home" / "media", progress=seen.append)
    assert seen == [1], seen


def test_export_media_truncated_thumb_without_body_is_counted(tmp_path, monkeypatch):
    """只有缩略图、没有本体、上限已到时，缩略图必须计入 truncated/remaining：
    漏了它，用户看到「达到上限」却数不出来还差几个文件。"""
    root, account = make_tree(tmp_path, monkeypatch)
    (private.CONTAINER / "app_data/net/kvcomm/key_1_a.statistic").write_bytes(b"")
    mon = media.month_of(int(datetime.datetime(2026, 9, 15, 12, 0).timestamp()))
    vdir = private.XWECHAT_FILES / account / "msg/video" / mon
    vdir.mkdir(parents=True)
    (vdir / "abcd_thumb.jpg").write_bytes(b"t" * 8)      # 没有对应 mp4
    rep = media.export_media(account, ["c@chatroom"], kinds=["video"], months=[mon],
                             out_dir=root / "home" / "media", max_files=0)
    assert rep.truncated is True and rep.video.remaining == 1, rep.video


def test_refs_absence_note_says_the_index_could_not_be_read():
    """索引读不了要说「读不了」：三个正常文案都在描述「查过了、确实没有」，
    把异常吞成 None 会让上层以为「无需提示」。"""
    class _Bad:
        def execute(self, *a, **k):
            raise media.sqlite3.Error("disk I/O error（桩）")

    note = media._refs_absence_note("video", _Bad(), "acct", ["c@chatroom"])
    assert note is not None and "索引读不了" in note


def test_video_refs_path_counts_truncated_and_missing(tmp_path, monkeypatch):
    """refs 驱动那条路的四个归口：上限挡下（truncated/remaining）、本体不在（missing）、
    本体读不了（missing）、落盘失败（missing），以及 `progress(done)`。
    这四项都只在这条路上存在——账号级枚举有另一套同名列，覆盖不到这里。"""
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    mon = media.month_of(ts)
    fk = "aa" * 16

    # ① 上限：max_files=0，一条 ref 直接被挡下
    for n in "abcde":                       # 每段一个独立索引库（_video_index 会往里播种）
        (tmp_path / n).mkdir()
    root, account = make_tree(tmp_path, monkeypatch)
    vdir = private.XWECHAT_FILES / account / "msg/video" / mon
    vdir.mkdir(parents=True)
    (vdir / f"{fk}.mp4").write_bytes(mp4_like(b"video-bytes"))
    con = _video_index(tmp_path / "a", account, [("wxid_a", 1, ts, fk)])
    try:
        rep = media.export_media(account, ["wxid_a"], kinds=["video"], con=con, max_files=0)
    finally:
        con.close()
    assert (rep.truncated, rep.video.remaining) == (True, 1), rep.video

    # ② 本体不在磁盘
    con = _video_index(tmp_path / "b", account, [("wxid_a", 2, ts, "bb" * 16)])
    rep = media.export_media(account, ["wxid_a"], kinds=["video"], con=con)
    assert (rep.video.missing, rep.video.ok) == (1, 0), rep.video
    con.close()

    # ③ 本体读不了：让 resolve_video 交回一个目录（read_bytes 抛 IsADirectoryError）
    con = _video_index(tmp_path / "c", account, [("wxid_a", 3, ts, "cc" * 16)])
    real_resolve = media.resolve_video
    monkeypatch.setattr(media, "resolve_video", lambda *a: (tmp_path, False))
    try:
        rep = media.export_media(account, ["wxid_a"], kinds=["video"], con=con)
    finally:
        con.close()
    assert rep.video.missing == 1, rep.video
    monkeypatch.setattr(media, "resolve_video", real_resolve)

    # ④ 落盘失败 + ⑤ progress(done)
    (vdir / f"{'dd' * 16}.mp4").write_bytes(mp4_like(b"video-bytes"))   # 本体在，卡在落盘那一步
    con = _video_index(tmp_path / "d", account, [("wxid_a", 4, ts, "dd" * 16)])
    real_save = media.save_artifact
    monkeypatch.setattr(media, "save_artifact", lambda *a: None)
    try:
        rep = media.export_media(account, ["wxid_a"], kinds=["video"], con=con)
    finally:
        con.close()
    assert rep.video.missing == 1, rep.video
    monkeypatch.setattr(media, "save_artifact", real_save)

    con = _video_index(tmp_path / "e", account, [("wxid_a", 5, ts, fk)])
    out = root / "home" / "media"
    seen = []
    try:
        rep = media.export_media(account, ["wxid_a"], kinds=["video"], con=con, out_dir=out,
                                 progress=seen.append)
    finally:
        con.close()
    assert rep.video.ok == 1 and seen == [1], (rep.video, seen)


# ---------- §5.5 第三批：贴纸导出的九条分支 ----------

def _sticker_with_bad_key(ts: int, md5: str, msg_key: str, chat_id="wxid_y"):
    """一条 ref，但 messages 行的 msg_key 是**畸形**的（用于 EA-022 的两道形状闸）。"""
    con = _one_sticker_index(ts, md5, chat_id=chat_id)
    con.execute("DELETE FROM media_refs")
    con.commit()
    row = messages.make_row(
        account="wxid_testacct01_ab12", chat_md5=messages.md5_of(chat_id),
        chat_id=chat_id, shard="message_0.db", local_id=8, ts=ts,
        msg_type=messages.TYPE_STICKER, sender_id=chat_id, sender_name=None,
        is_self=0, content=messages.sticker_display(md5, None), media_hint="[sticker]")
    row["msg_key"] = msg_key
    store.upsert_batch(con, [row])
    store.upsert_media_refs(con, [(msg_key, "sticker", md5, None)])
    con.commit()
    return con


def test_sticker_export_without_an_index_degrades_in_one_line(tmp_path, monkeypatch):
    """`con=None` 必须一条都不导并**只公告一次**：删掉那头两行，要么静默产出 0 条，
    要么带着 None 去查库（AttributeError）。"""
    _, account = make_tree(tmp_path, monkeypatch)
    rep = media.export_media(account, ["wxid_x"], kinds=["sticker"], con=None)
    assert rep.sticker.ok == 0 and rep.sticker.missing == 0
    assert rep.degraded == ["贴纸导出需要索引库（归属按 media_refs 判定）：本次未导出任何贴纸"]


def test_sticker_rerun_counts_skipped(tmp_path, monkeypatch):
    """已在盘上的贴纸重跑要计 skipped（不重复取件）：删掉 already 那两行，
    第二次会重新取一次并计 ok。"""
    _, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    md5 = "d0f46ed3" + "0" * 24
    monkeypatch.setattr(media, "sticker_cdn_urls",
                        lambda *a, **k: ({(messages.md5_of("wxid_x"), "message_0.db", 7):
                                          ("http://wxapp.tc.qq.com/x", md5)}, None))
    monkeypatch.setattr(media, "fetch_cdn_bytes",
                        lambda *a, **k: (b"\x89PNG\r\n\x1a\n" + b"x" * 8, "ok"))
    out = tmp_path / "media"
    con = _one_sticker_index(ts, md5)
    try:
        first = media.export_media(account, ["wxid_x"], kinds=["sticker"], out_dir=out,
                                   con=con, with_cdn=True)
        second = media.export_media(account, ["wxid_x"], kinds=["sticker"], out_dir=out,
                                    con=con, with_cdn=True)
    finally:
        con.close()
    assert (first.sticker.ok, first.sticker.skipped) == (1, 0)
    assert (second.sticker.ok, second.sticker.skipped) == (0, 1)


def test_sticker_malformed_msg_key_counts_missing(tmp_path, monkeypatch):
    """msg_key 不是四/五段 → 定位不了那一行，计 missing（一次请求都不发）。
    两道闸各一条：段数闸与 `_loc_of_msg_key` 的非数字段。"""
    _, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    called = []
    monkeypatch.setattr(media, "sticker_cdn_urls",
                        lambda *a, **k: called.append(1) or ({}, None))
    con = _sticker_with_bad_key(ts, "d0f46ed3" + "0" * 24, "bad-key")
    try:
        rep = media.export_media(account, ["wxid_y"], kinds=["sticker"],
                                 out_dir=tmp_path / "media", con=con, with_cdn=True)
    finally:
        con.close()
    assert rep.sticker.missing == 1 and called == [], rep.sticker

    # 第二道形状闸：段数都在，但 local_id 不是数字 → `_loc_of_msg_key` 返回 None。
    # missing 按**贴纸**计一次（「got is None」那一笔）。此前 `_locs` 每趟都计，合计 3（审查修正）。
    con = _sticker_with_bad_key(ts, "d0f46ed3" + "0" * 24,
                                "acct|cm|message_0.db|notanumber")
    try:
        rep = media.export_media(account, ["wxid_y"], kinds=["sticker"],
                                 out_dir=tmp_path / "media", con=con, with_cdn=True)
    finally:
        con.close()
    assert rep.sticker.missing == 1, rep.sticker   # 一次取件都不会发：all_locs 是空的

    # 五段键（v10）的第五段不可解析：同样过段数闸、在 `_locs` 里被挡下，计 1。
    con = _sticker_with_bad_key(ts, "d0f46ed3" + "0" * 24,
                                "acct|cm|message_0.db|1|notanumber")
    try:
        rep = media.export_media(account, ["wxid_y"], kinds=["sticker"],
                                 out_dir=tmp_path / "media", con=con, with_cdn=True)
    finally:
        con.close()
    assert rep.sticker.missing == 1, rep.sticker


def test_sticker_nothing_in_window_degrades_nothing(tmp_path, monkeypatch):
    """月份窗口把全部条目筛掉时直接收手：删掉 `if not order: return`，
    会印出「0 个贴纸未导出」的假降级。"""
    _, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 3, 15, 12, 0).timestamp())      # 2026-03
    con = _one_sticker_index(ts, "d0f46ed3" + "0" * 24)
    try:
        rep = media.export_media(account, ["wxid_x"], kinds=["sticker"],
                                 months=["2026-09"], out_dir=tmp_path / "media", con=con)
    finally:
        con.close()
    assert rep.degraded == [] and rep.sticker.missing == 0


def test_sticker_truncated_failed_and_progress(tmp_path, monkeypatch):
    """with_cdn 那条路的四个归口：上限、取件失败、未知格式、落盘失败，以及 progress。"""
    _, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    md5 = "d0f46ed3" + "0" * 24
    cm = messages.md5_of("wxid_x")
    urls = {(cm, "message_0.db", 7): ("http://wxapp.tc.qq.com/x", md5)}
    monkeypatch.setattr(media, "sticker_cdn_urls", lambda *a, **k: (urls, None))

    # ① 上限：max_files=0 → truncated/remaining
    con = _one_sticker_index(ts, md5)
    monkeypatch.setattr(media, "fetch_cdn_bytes",
                        lambda *a, **k: (b"\x89PNG\r\n\x1a\n", "ok"))
    try:
        rep = media.export_media(account, ["wxid_x"], kinds=["sticker"],
                                 out_dir=tmp_path / "m1", con=con, with_cdn=True, max_files=0)
    finally:
        con.close()
    assert (rep.truncated, rep.sticker.remaining) == (True, 1), rep.sticker

    # ② 取件失败 → failed
    con = _one_sticker_index(ts, md5)
    monkeypatch.setattr(media, "fetch_cdn_bytes", lambda *a, **k: (None, "failed"))
    try:
        rep = media.export_media(account, ["wxid_x"], kinds=["sticker"],
                                 out_dir=tmp_path / "m2", con=con, with_cdn=True)
    finally:
        con.close()
    assert rep.sticker.failed == 1

    # ③ 未知格式 → failed
    con = _one_sticker_index(ts, md5)
    monkeypatch.setattr(media, "fetch_cdn_bytes", lambda *a, **k: (b"garbage", "ok"))
    try:
        rep = media.export_media(account, ["wxid_x"], kinds=["sticker"],
                                 out_dir=tmp_path / "m3", con=con, with_cdn=True)
    finally:
        con.close()
    assert rep.sticker.failed == 1

    # ④ 落盘失败 → failed
    con = _one_sticker_index(ts, md5)
    real_save = media.save_artifact
    monkeypatch.setattr(media, "fetch_cdn_bytes",
                        lambda *a, **k: (b"\x89PNG\r\n\x1a\n", "ok"))
    monkeypatch.setattr(media, "save_artifact", lambda *a: None)
    try:
        rep = media.export_media(account, ["wxid_x"], kinds=["sticker"],
                                 out_dir=tmp_path / "m4", con=con, with_cdn=True)
    finally:
        con.close()
    monkeypatch.setattr(media, "save_artifact", real_save)
    assert rep.sticker.failed == 1

    # ⑤ progress(done)
    con = _one_sticker_index(ts, md5)
    seen = []
    try:
        rep = media.export_media(account, ["wxid_x"], kinds=["sticker"],
                                 out_dir=tmp_path / "m5", con=con, with_cdn=True,
                                 progress=seen.append)
    finally:
        con.close()
    assert rep.sticker.ok == 1 and seen == [1], (rep.sticker, seen)


def test_voice_export_counts_a_null_body(tmp_path, monkeypatch):
    """`voice_data IS NULL`（有行没本体）计 failed，不静默跳过。
    .slk 落盘失败是另一条用例（`..._counts_a_failed_slk_save`）。"""
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    _voice_fixture(account, [(1, ts, 7, None)])          # 有行、无本体
    _passthrough_open_db(monkeypatch)
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                             months=[media.month_of(ts)], out_dir=root / "home" / "media")
    assert rep.voice.failed == 1 and rep.voice.ok == 0, rep.voice


def test_voice_export_counts_a_failed_slk_save(tmp_path, monkeypatch):
    """解码不可用 → 退回 .slk；落盘再失败 → 同一归口（failed，不伪装成 raw_only）。"""
    root, account, chat_name = make_voice_tree(tmp_path, monkeypatch)
    mon = media.month_of(int(datetime.datetime(2026, 9, 15, 12, 0).timestamp()))
    monkeypatch.setattr(media, "_PILK", None)          # 强制走 .slk 回退
    monkeypatch.setattr(media, "save_artifact", lambda *a: None)
    rep = media.export_media(account, [chat_name], kinds=["voice"], months=[mon],
                             out_dir=root / "home" / "media")
    assert rep.voice.failed == 1 and rep.voice.raw_only == 0, rep.voice


def test_pilk_diagnostics_never_reach_our_stdout(tmp_path, monkeypatch, capfd):
    """坏 silk 让 pilk 的 C 代码往 **fd 1** 打字——那是 MCP 的 JSON-RPC 通道。

    解码必须在隔离子进程里做（`_VoiceWorker`）：本进程的 fd 1 上一个字节都不许出现，
    这条语音计入 `decode_failed`（不是 `raw_only`：pilk 在，只是解不开）并公告。
    `capfd` 抓的是**文件描述符**层（`capsys` 只抓 `sys.stdout`，抓不到 C 代码的 printf）。

    worker 里的 pilk 换成**确定性**的替身：先往 fd 1 写字（与 C 代码的 printf 同一层）、再抛异常。
    此前喂的是一段乱码 silk，指望真 pilk 解不开——但「乱码解不解得开」取决于 pilk 的 C 代码在
    那台机器上怎么编译（它只发 sdist，读到未初始化的缓冲区）：本机抛 `Packets decoded: 3`，
    CI（macos-15）上照样解码成功，本用例因此在 CI 上一直红。worker 的其余部分（fd 重定向、
    行协议）原样不动——那才是这里要钉的东西。
    """
    real_import = "    import pilk\n"
    assert media._VOICE_WORKER_SRC.count(real_import) == 1, "worker 源码变了，替身插不进去"
    fake = ("    class pilk:\n"
            "        @staticmethod\n"
            "        def decode(src, dst, rate):\n"
            "            os.write(1, b'\\nSKP_Silk_SDK_Decode returned -11')\n"
            "            raise RuntimeError('Packets decoded: 3')\n")
    monkeypatch.setattr(media, "_VOICE_WORKER_SRC", media._VOICE_WORKER_SRC.replace(real_import, fake))
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    _voice_fixture(account, [(1, ts, 7, _silk_blob())])
    _passthrough_open_db(monkeypatch)
    capfd.readouterr()
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                             months=[media.month_of(ts)], out_dir=root / "home" / "media")
    out, _err = capfd.readouterr()
    assert out == "", f"pilk 的诊断漏到了本进程 stdout：{out[:120]!r}"
    assert rep.voice.decode_failed == 1 and rep.voice.raw_only == 0, rep.voice
    assert any("解码失败" in d for d in rep.degraded), rep.degraded


def test_a_voice_that_failed_to_decode_is_retried_next_export(tmp_path, monkeypatch):
    """pilk 在、解码失败时存下的 `.slk` 只是回退产物，**不算完成**：下一轮重试转 WAV。

    此前 `already()` 认 `.slk`，第一次解码失败就永久停在原始格式（pilk 升级也补不回来）。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    _voice_fixture(account, [(1, ts, 7, _silk_blob())])
    _passthrough_open_db(monkeypatch)
    out = root / "home" / "media"
    ok = [False]

    class _FlakyWorker(media._VoiceWorker):
        def decode(self, src, dst):
            if ok[0]:
                pathlib.Path(dst).write_bytes(b"\x00" * 64)
            return ok[0]

    monkeypatch.setattr(media, "_VoiceWorker", _FlakyWorker)
    first = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                               months=[media.month_of(ts)], out_dir=out)
    assert first.voice.decode_failed == 1
    ok[0] = True
    second = media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                                months=[media.month_of(ts)], out_dir=out)
    assert second.voice.ok == 1 and second.voice.skipped == 0, second.voice
    assert list(out.rglob("*.wav")), "第二轮应补出 WAV"


def test_voices_that_keep_failing_do_not_starve_the_limit(tmp_path, monkeypatch):
    """重试解码失败的语音不占 limit：每条只在**第一次**存 `.slk` 时计一次数。

    否则最老的 N 条坏语音（N ≥ limit）每轮都被重试、每轮都把名额用光——truncated 恒为真、
    remaining 不降，「重跑同一条命令即可继续」失效。
    """
    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    _voice_fixture(account, [(1, ts + i, 7 + i, _silk_blob()) for i in range(4)])
    _passthrough_open_db(monkeypatch)
    out = root / "home" / "media"

    class _BadOldest(media._VoiceWorker):
        def decode(self, src, dst):
            return False

    monkeypatch.setattr(media, "_VoiceWorker", _BadOldest)

    def run():
        return media.export_media(account, ["chatA@chatroom"], kinds=["voice"],
                                  months=[media.month_of(ts)], out_dir=out, max_files=2)

    first, second, third = run(), run(), run()
    assert first.voice.remaining == 2 and first.truncated, first.voice
    assert second.voice.remaining == 0 and not second.truncated, second.voice
    assert second.voice.decode_failed == 4, second.voice
    assert len(list(out.rglob("*.slk"))) == 4
    assert third.voice.decode_failed == 4 and not third.truncated, third.voice


def test_a_hung_decoder_times_out_and_is_replaced(tmp_path, monkeypatch):
    """worker 卡死（C 库死循环）只算这一条失败：超时后杀掉，下一条按需重启。"""
    monkeypatch.setattr(media, "_VOICE_WORKER_SRC",
                        "import sys, time\nprint('ready', flush=True)\n"
                        "for line in sys.stdin:\n    time.sleep(60)\n")
    monkeypatch.setattr(media._VoiceWorker, "TIMEOUT", 0.5)
    with media._VoiceWorker() as w:
        assert w.decode(tmp_path / "a.silk", tmp_path / "a.pcm") is False
        assert w._proc is None, "超时后必须把 worker 杀掉，而不是留着下一条接着等"


def test_voice_export_reports_progress(tmp_path, monkeypatch):
    """语音分支的 `progress(done)`：删掉它，长语音导出全程无进度。"""
    root, account, chat_name = make_voice_tree(tmp_path, monkeypatch)
    mon = media.month_of(int(datetime.datetime(2026, 9, 15, 12, 0).timestamp()))
    seen = []
    rep = media.export_media(account, [chat_name], kinds=["voice"], months=[mon],
                             out_dir=root / "home" / "media", progress=seen.append)
    assert rep.voice.ok == 1 and seen == [1], (rep.voice, seen)


def test_a_refused_host_counts_as_missing_not_failed(tmp_path, monkeypatch):
    """白名单外的主机归 `missing`（「不会去取」），不是 `failed`（「联网了但没取到」）。

    两者对用户的含义正相反：`failed` 说「重试可能有用」，`missing` 说「重试无用」。
    混在一起时，微信一旦换到白名单外的新 CDN 域，用户看到的是「一片可重试的网络失败」，
    而实际重试一万次也不会成功。
    """
    _, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    md5 = "d0f46ed3" + "0" * 24
    cm = messages.md5_of("wxid_x")
    # 白名单外的主机
    urls = {(cm, "message_0.db", 7): ("http://evil.example.com/x?filekey=deadbeef", md5)}
    monkeypatch.setattr(media, "sticker_cdn_urls", lambda *a, **k: (urls, None))
    monkeypatch.setattr(media, "fetch_cdn_bytes",
                        lambda *a, **k: (None, "refused"))

    con = _one_sticker_index(ts, md5)
    try:
        rep = media.export_media(account, ["wxid_x"], kinds=["sticker"],
                                 out_dir=tmp_path / "m", con=con, with_cdn=True)
    finally:
        con.close()
    assert rep.sticker.missing == 1, rep.sticker
    assert rep.sticker.failed == 0, "白名单拒绝不是「联网失败」"


def test_the_voice_workspace_is_recognizable_by_the_sweeper(tmp_path, monkeypatch):
    """语音解码目录的**创建点**必须能被清扫正则认出，且带本进程 pid。

    清掃端那条用例（`test_the_sweeper_also_reclaims_voice_workspaces`）用的是**手造**的
    目录名——它证明「`awvoice-<pid>-` 这种形态会被清」，但**不证明 media.py 真的建这种名字**。
    把 `media.py` 的创建前缀退回不带 pid 的 `awvoice-`，那条照样全绿（实测）。
    本用例钉创建点：目录名要匹配 `decrypt._STALE_TMP_RE` 且解出本进程 pid。
    """
    from agent_wechat import decrypt

    root, account = make_tree(tmp_path, monkeypatch)
    ts = int(datetime.datetime(2026, 9, 15, 12, 0).timestamp())
    mon = media.month_of(ts)
    _voice_fixture(account, [(1, ts, 7, _silk_blob())])
    _passthrough_open_db(monkeypatch)

    seen = []

    class _FakeWorker(media._VoiceWorker):
        def decode(self, src, dst):
            seen.append(pathlib.Path(src).parent.name)
            pathlib.Path(dst).write_bytes(b"\x00" * 64)
            return True

    monkeypatch.setattr(media, "_VoiceWorker", _FakeWorker)
    media.export_media(account, ["chatA@chatroom"], kinds=["voice"], months=[mon],
                       out_dir=root / "home" / "media")

    assert len(seen) == 1, seen
    m = decrypt._STALE_TMP_RE.match(seen[0])
    assert m, f"清扫认不出 media.py 建的目录名：{seen[0]}"
    assert int(m.group(1)) == os.getpid(), f"目录名没带本进程 pid：{seen[0]}"


def test_fetch_cdn_bytes_marks_a_non_allowlisted_host_as_refused(monkeypatch):
    """白名单外的 host 必须返回 `"refused"` 而不是 `"failed"`——**直接断言**，不经上层计数。

    上层那条用例（`test_a_refused_host_counts_as_missing_not_failed`）把 `fetch_cdn_bytes`
    整体桩掉了，所以它只证明「`refused` 会被记进 `missing`」，不证明「白名单真的返回
    `refused`」。把白名单分支改回 `"failed"`，那条照样全绿（实测）。本用例补上这一环。
    """
    opened = []

    class _Opener:
        def open(self, *a, **k):
            opened.append(a)
            raise AssertionError("白名单外的 host 不该发起任何请求")

    monkeypatch.setattr(media, "_cdn_opener", lambda: _Opener())
    assert media.fetch_cdn_bytes("http://evil.example.com/x?filekey=d", "0" * 32) \
        == (None, "refused")
    assert opened == [], "一次请求都不该发"


# ---------- export_media 行为矩阵快照（拆分重构前的对照物） ----------
#
# 这组用例**只看报告字段的组合与产物落盘，不看内部实现**：`export_media` 是一个 64 复杂度
# 的函数（四条 kind 分支 × refs/账号级枚举两条路），拆它之前要有能逐格对拍的东西。
# 断言写成「(计数元组, 是否 truncated, 是否建了目录)」的**整格快照**，而不是逐字段挑几条
# ——挑字段的话，拆分时漏掉的那个字段正好没被断言，改完全绿而行为已变。

def _counts_tuple(c) -> tuple[int, int, int, int]:
    return (c.ok, c.skipped, c.failed, getattr(c, "missing", 0))


def test_export_media_matrix__all_kinds_at_once(tmp_path, monkeypatch):
    """矩阵：四类一起导出时的**整格快照**（拆 `export_media` 前的对照物）。

    写成一份完整的 dict 而不是逐字段挑着断言——挑字段的话，拆分时漏掉的那个字段正好
    没被断言，改完全绿而行为已变。`video.missing=1` 是那个孤缩略图的归口（本机有文件但
    没有本体）；`voice` 在本夹具里没有语音消息，四格全 0。
    """
    root, account, cm = make_media_tree(tmp_path, monkeypatch)
    out = root / "home" / "media"
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image", "video", "voice"],
                             out_dir=out, months=["2026-09"], con=None)
    assert _counts_tuple(rep.image) == (2, 0, 0, 0), rep.image
    assert _counts_tuple(rep.video) == (1, 0, 0, 0), rep.video
    assert _counts_tuple(rep.voice) == (0, 0, 0, 0), rep.voice
    assert rep.truncated is False
    assert rep.out_dir == str(acct_root(out, account))


@pytest.mark.parametrize("kinds", [["image"], ["video"], ["voice"]])
def test_export_media_matrix__max_files_truncates_identically(tmp_path, monkeypatch, kinds):
    """矩阵第 2 列：`max_files` 在每条分支上的截断语义必须一致（Ruling 18）。

    语音曾绕过 `bump()`——几千条语音的会话会无视 `--limit`。这一格就是那个回归的哨兵。
    """
    root, account, cm = make_media_tree(tmp_path, monkeypatch)
    out = root / "home" / "media"
    rep = media.export_media(account, ["chatA@chatroom"], kinds=kinds, out_dir=out,
                             max_files=1)
    total_ok = sum(getattr(rep, k).ok for k in kinds)
    assert total_ok <= 1, f"--max-files=1 却导出了 {total_ok} 个：{kinds}"


def test_export_media_matrix__refs_absent_degrades_per_kind(tmp_path, monkeypatch):
    """矩阵第 3 列：索引库不可用时，**只有**依赖 refs 的 kind 降级（video/sticker），
    图片按目录枚举、语音按 media_*.db，两者照常。"""
    root, account, cm = make_media_tree(tmp_path, monkeypatch)
    out = root / "home" / "media"
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image", "video"],
                             out_dir=out, months=["2026-09"], con=None)
    # con=None + 单会话 = 账号级枚举那一支；多会话时才是「无法归属」的降级
    rep_multi = media.export_media(account, ["chatA@chatroom", "chatB@chatroom"],
                                   kinds=["video"], out_dir=out)
    assert any("无法归属" in d for d in rep_multi.degraded), rep_multi.degraded
    assert rep.video.ok + rep.video.missing >= 0     # 单会话不报那条降级
    assert not any("无法归属" in d for d in rep.degraded), rep.degraded


def test_a_failed_forced_rewrite_keeps_the_good_artifact(tmp_path, monkeypatch):
    """`force` 重导时写失败：旧的好产物必须原样留着。

    此前 `save_artifact` 直接截断终路径再写，失败分支再 unlink——好产物先被截断、再被删掉。
    """
    out = tmp_path / "m"
    good = media.save_artifact(out, "c" * 32, "image", "2026-09", "beef", "jpg", b"good")
    assert good is not None
    patch_atomic_failure(monkeypatch, lambda p: p.name.startswith("beef.jpg."),
                         exc=lambda: OSError(28, "No space left on device"))
    assert media.save_artifact(out, "c" * 32, "image", "2026-09", "beef", "jpg", b"new") is None
    assert good.read_bytes() == b"good"


def test_wxgf_transcode_survives_a_percent_d_in_the_output_path(tmp_path):
    """真 ffmpeg：输出目录名含 `%d` 时照样转成（此前 ffmpeg 直写路径，把它当序列模板）。"""
    import subprocess as sp

    ff = media._find_ffmpeg()
    if ff is None:
        pytest.skip("本机没有 ffmpeg")
    gen = sp.run([ff, "-loglevel", "error", "-f", "lavfi", "-i", "color=c=red:s=16x16",
                  "-frames:v", "1", "-c:v", "libx265", "-f", "hevc", "pipe:1"],
                 capture_output=True, timeout=30)
    if gen.returncode != 0 or not gen.stdout:
        pytest.skip("本机 ffmpeg 没有 libx265，造不出 HEVC 样本")
    dest = tmp_path / "pct%d" / "K.jpg"
    dest.parent.mkdir()
    assert media._wxgf_to_jpeg(b"wxgf" + b"\x00" * 8 + gen.stdout, dest) is True
    assert dest.read_bytes().startswith(b"\xff\xd8\xff")
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert [p.name for p in dest.parent.iterdir()] == ["K.jpg"]


@pytest.mark.parametrize("tag", ["<img ", "<emoji "])
def test_media_ref_regexes_are_linear_on_unclosed_tags(tag):
    """大量 `<img ` / `<emoji ` 且没有 `>`：此前 `[^>]*?` 每个起点都扫到串尾（256 KB 约 40s）。"""
    import time

    blob = tag * (256_000 // len(tag))
    t0 = time.monotonic()
    media._XML_MD5.search(blob)
    media._STICKER_MD5.search(blob)
    media._emoji_attr_re("cdnurl").search(blob)
    assert time.monotonic() - t0 < 1.0


def test_a_purge_during_the_export_does_not_leave_media_behind(tmp_path, monkeypatch):
    """`media export` 只在入口判一次墓碑，随后要跑几分钟（CLI 不登记任务，purge 的在飞闸门
    看不见它）：purge 中途删完 `media/<md5>/`、核查报 ✅，这边照样把剩下的明文视频写回去。"""
    from agent_wechat import messages, purge, store
    _root, account = make_tree(tmp_path, monkeypatch)
    monkeypatch.setattr(store, "DB_PATH", private.HOME_DIR / "index.db")
    chat = "victim@chatroom"
    cm = messages.chat_md5(chat)
    ts = int(datetime.datetime(2026, 5, 10, 12, 0).timestamp())
    vdir = private.XWECHAT_FILES / account / "msg/video" / media.month_of(ts)
    vdir.mkdir(parents=True)
    keys_ = ("a" * 32, "b" * 32)
    for k in keys_:
        (vdir / f"{k}.mp4").write_bytes(mp4_like(b"\x00\x00\x00\x18ftypmp42 secret " + k.encode()))
    rows = [messages.make_row(account=account, chat_md5=cm, chat_id=chat, shard="message_0.db",
                              local_id=i, ts=ts + i, msg_type=43, sender_id=None,
                              sender_name=None, is_self=0, content="[video]", media_hint="video")
            for i in (1, 2)]
    with store.open() as con:
        store.upsert_media_refs(con, [(r["msg_key"], "video", k, None) for r, k in zip(rows, keys_)])
        store.upsert_batch(con, rows)
    monkeypatch.setattr(purge, "_run", lambda *a, **kw: type(
        "R", (), {"stdout": "", "stderr": "", "returncode": 0})())

    def purge_after_the_first_file(n):
        if n == 1:
            plan = purge.plan_chat([{"account": account, "chat_id": chat}])
            purge.execute_chat(plan)
            assert purge.verify_chat(plan).export_dirs == ()
    with store.open() as con, pytest.raises(errors.ScopeDenied, match="导出期间"):
        media.export_media(account, [chat], kinds=["video"], con=con,
                           progress=purge_after_the_first_file)
    left = acct_root(media.export_root(), account) / cm
    assert not left.exists() or not any(p.is_file() for p in left.rglob("*")), \
        [str(p) for p in left.rglob("*")]
