"""第七轮审查（媒体 / 朋友圈 / out_dir 闸门）修复的回归测试。合成数据、全程离线、不碰真机。

每条的 docstring 写「修前会怎样」。数据目录一律重定向到 tmp（`private.HOME_DIR` / `HOME`）。
"""
from __future__ import annotations

import hashlib
import pathlib

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import test_media as tm
import test_moments_usecases as tmu
import test_appmsg_media_regressions as r3
import test_usecases_media_link as tml
from agent_wechat import errors, media, messages, private, usecases
from agent_wechat.usecases.media import _resolve_out, _state_of
from moments_fixtures import ACCT, env  # noqa: F401  (共享夹具)
from helpers import acct_root

XML = tmu.XML          # `env` 夹具按调用方模块的 XML 取数据


# ---------------------------------------------------------------- 1. out_dir 的 `~`

def test_mcp_gate_and_write_side_agree_on_tilde(env, tmp_path, monkeypatch):
    """修前：闸门 `refuse_mcp_out` 先 `expanduser()` 再判范围，写侧 `_resolve_out` 不展开——
    `out_dir="~/.agent-wechat/x"` 被放行，产物却写进 `<server CWD>/~/.agent-wechat/x`。"""
    home = env                                       # private.HOME_DIR = tmp/home
    monkeypatch.setenv("HOME", str(tmp_path))        # `~` → tmp_path
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    out = "~/home/mo"
    private.refuse_mcp_out(out)                        # 闸门放行（在数据目录之下）
    res = usecases.moments_export(account=ACCT, out_dir=out)
    assert pathlib.Path(res.out_dir) == acct_root((home / "mo").resolve())
    assert (acct_root(home / "mo") / "index.html").is_file()
    assert not (cwd / "~").exists(), "不得在 CWD 下建出字面量 `~` 目录"


def test_resolve_out_expands_tilde(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert _resolve_out("~/x") == (tmp_path / "x").resolve()


def test_resolve_out_unknown_user_tilde_is_a_project_error(tmp_path, monkeypatch):
    """`~nouser/x` 展不开（RuntimeError）→ 项目异常，不是裸 traceback。"""
    monkeypatch.chdir(tmp_path)
    with pytest.raises(errors.MediaOutputError):
        _resolve_out("~no_such_user_zz9/x")


def test_container_gate_expands_tilde_too(tmp_path, monkeypatch):
    """写侧展开 `~` 之后，容器闸门也必须按展开后的路径判：否则 `~/Library/Containers/…`
    被当成 CWD 下的相对路径放行，实际却写进容器。"""
    monkeypatch.setenv("HOME", str(tmp_path))
    data = tmp_path / "Library/Containers/com.tencent.xinWeChat/Data"
    data.mkdir(parents=True)
    monkeypatch.setattr(private, "CONTAINER_DATA", data)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    with pytest.raises(errors.PrivateArtifactRefused):
        private.refuse_container_out("~/Library/Containers/com.tencent.xinWeChat/Data/x")
    # `~nouser` 展不开：闸门不在这里误判，交给写侧 `_resolve_out` 报它自己的错
    private.refuse_container_out("~no_such_user_zz9/x")


# ---------------------------------------------------------------- 2. V2 中段截断

def _v2_with_raw(plain: bytes, aes_size: int, xor_size: int) -> bytes:
    """完整 V2：AES 段 + 中段直通 + XOR 尾（`tm.build_v2_dat` 没有中段）。"""
    head = plain[:aes_size]
    pad = 16 - len(head) % 16
    enc = Cipher(algorithms.AES(tm.FAKE_KEY), modes.ECB()).encryptor()
    ct = enc.update(head + bytes([pad]) * pad) + enc.finalize()
    raw = plain[aes_size:len(plain) - xor_size]
    tail = bytes(b ^ tm.FAKE_XOR for b in plain[len(plain) - xor_size:])
    hdr = (media.V2_SIG + aes_size.to_bytes(4, "little")
           + xor_size.to_bytes(4, "little") + b"\x01")
    return hdr + ct + raw + tail


def _fake_keys(acct):
    return media.MediaKeys(xor_key=tm.FAKE_XOR, aes_key_ascii=tm.FAKE_KEY, code="t",
                           aes_verified=True)


def test_v2_truncated_in_raw_segment_is_failed_not_exported(tmp_path, monkeypatch):
    """修前：V2 头只记 AES 段与 XOR 尾的长度，中段被截断时 `decrypt_dat` 不报错、魔数照样对，
    而导出处 `dat_bytes[:6] != V2_SIG` 跳过了完整性校验——半截大图记 ok、之后永远被跳过。"""
    plain = tm.jpeg_like(8192)
    full = _v2_with_raw(plain, 1024, 1024)
    cut = full[:-3000]                               # 截在中段：剩余仍 ≥ xor_size
    buf = media.decrypt_dat(cut, _fake_keys(None))   # 前提：解密不报错、魔数对、但没收尾
    assert media.detect_ext(buf) == "jpg" and not media.image_complete(buf, "jpg")

    monkeypatch.setattr(media, "derive_keys", _fake_keys)
    rep, d = r3._export_one(tmp_path, monkeypatch, cut)
    assert rep.image.failed == 1 and rep.image.ok == 0, rep.image
    assert not d.exists() or not list(d.iterdir())


def test_complete_v2_with_raw_segment_still_exports(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "derive_keys", _fake_keys)
    plain = tm.jpeg_like(8192)
    rep, d = r3._export_one(tmp_path, monkeypatch, _v2_with_raw(plain, 1024, 1024))
    assert rep.image.ok == 1 and rep.image.failed == 0, rep.image
    assert [p.read_bytes() for p in d.iterdir()] == [plain]


# ---------------------------------------------------------------- 3. 朋友圈同 md5 共用文件

_MD5 = "00112233445566778899aabbccddeeff"
_MON = media.month_of(1735776000)                    # `_md5_xml` 的 createTime


def _jpeg_for(m, **kw) -> bytes:
    """按 URL 出不同内容：两条动态拿到的字节必须各是各的。"""
    return b"\xff\xd8\xff\x00" + hashlib.md5(m.url.encode()).digest() + bytes(32) + b"\xff\xd9"


def test_two_posts_with_same_md5_attr_do_not_share_a_file(env):
    """修前：产物名直接取好友可控的 `url@md5`，两条同 kind 同月同 md5 的媒体共用一个文件——
    后处理的那条命中「已有产物」，`local` 指向别人的图。"""
    tmu._add_post(tmu._md5_xml(_MD5), tid=2)
    tmu._add_post(tmu._md5_xml(_MD5).replace("/sns/u/9", "/sns/u/10"), tid=3)
    res = usecases.moments_export(account=ACCT, with_media=True, fetch=_jpeg_for)
    assert res.report.media_downloaded == 3 and res.report.media_failed == 0
    d = pathlib.Path(res.out_dir) / "media" / "image"
    got = {p.read_bytes() for p in (d / _MON).iterdir()}
    want = {_jpeg_for(type("M", (), {"url": f"http://shmmsns.qpic.cn/sns/u/{n}"}))
            for n in (9, 10)}
    assert want <= got, "两条动态的图都要各自落盘"
    doc = (pathlib.Path(res.out_dir) / "index.html").read_text("utf-8")
    srcs = {s.split('"')[0] for s in doc.split('src="media/image/')[1:]}
    # 夹具那条 + 两条动态，各引用各的文件（夹具的时间恰在 UTC 跨月处，月份目录随本机时区，不比它）
    assert len(srcs) == 3 and all((d / s).is_file() for s in srcs), srcs


def test_legacy_md5_named_artifact_is_still_reused(env):
    """兼容：升级前按 `url@md5` 命名落下的产物照样复用，不重下（CDN 已清理时不丢引用）。"""
    tmu._add_post(tmu._md5_xml(_MD5), tid=2)
    out_root = acct_root(private.HOME_DIR / "moments")
    legacy = media.out_path(out_root, "media", "image", _MON, _MD5, "jpg")
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(tmu._jpeg())

    calls = []

    def fetch(m, **kw):
        calls.append(m.url)
        return tmu._jpeg()

    res = usecases.moments_export(account=ACCT, with_media=True, fetch=fetch)
    assert calls == ["http://shmmsns.qpic.cn/sns/u/0"], calls   # 只有夹具那条（无旧产物）发请求
    doc = (pathlib.Path(res.out_dir) / "index.html").read_text("utf-8")
    assert f'src="media/image/{_MON}/{_MD5}.jpg"' in doc


# ---------------------------------------------------------------- 4. 语音跨分片同 local_id

def test_voice_body_keys_carry_create_time(tmp_path, monkeypatch):
    root, account = tm.make_tree(tmp_path, monkeypatch)
    tm._voice_fixture(account, [(1, 1700000000, 7, b"silky")])
    tm._passthrough_open_db(monkeypatch)
    want = hashlib.md5(b"chatA@chatroom").hexdigest()
    assert media.voice_body_keys(account) == frozenset({(want, 7, 1700000000)})


def test_voice_same_local_id_other_shard_is_not_exportable(tmp_path):
    """修前：键只有 `(chat_md5, local_id)`，而 local_id 只在单个消息分片内唯一——另一分片里
    同 local_id、但本机没有音频的那条语音也被报 exportable。"""
    have = tml._row(5, messages.TYPE_VOICE)
    other = dict(tml._row(5, messages.TYPE_VOICE, ts=tml.TS + 86400),
                 shard="message_1.db")
    keys = frozenset({(tml.CM, 5, tml.TS)})
    kw = {"out_root": tmp_path / "media", "account": tml.ACCT, "voice_keys": keys}
    assert _state_of(have, None, **kw).status == "exportable"
    assert _state_of(other, None, **kw).status == "gone"
