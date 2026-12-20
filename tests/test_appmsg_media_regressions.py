"""第三轮审查（appmsg 过滤 / 朋友圈下载 / 媒体导出）修复的回归测试。合成数据、全程离线、不碰真机。

每条的 docstring 写「修前会怎样」。appmsg 的过滤规则依据是**审查合成复现**，不是真机计数。
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import pathlib
import urllib.error

import pytest

import test_media as tm
import test_moments_usecases as tmu
from agent_wechat import appmsg, errors, media, moments, private, sns_media, usecases
from helpers import acct_root
from moments_fixtures import ACCT, build_env, env  # noqa: F401  (共享夹具)

XML = tmu.XML          # `env` 夹具按调用方模块的 XML 取数据


# ---------------------------------------------------------------- 1/2. _leaf_fields 嵌套与深度

def _parse_fields(inner: str, kind: int = 57) -> dict[str, str]:
    res = appmsg.parse(f"<msg><appmsg><type>{kind}</type>{inner}</appmsg></msg>")
    assert res.appmsg is not None, res.reason
    return dict(res.appmsg.fields)


@pytest.mark.parametrize("tag", appmsg._INNER_XML_PAYLOADS)
def test_inner_xml_payload_is_skipped_at_any_depth(tag):
    """修前：只在 `<appmsg>` 的直接子节点处跳过 recorditem / refermsg，嵌套一层
    （`<x><recorditem>…`）整段内层 XML 就作为普通叶子进了字段表（再进信封与导出页）。"""
    f = _parse_fields(f"<x><{tag}>PAYLOAD</{tag}><keep>ok</keep></x>"
                      f"<a><b><c><{tag}>DEEP</{tag}></c></b></a>")
    assert not any(p.rsplit(".", 1)[-1] == tag for p in f), f
    assert "PAYLOAD" not in f.values() and "DEEP" not in f.values()
    assert f["x.keep"] == "ok"                    # 同层的普通叶子照旧保留


def test_named_names_still_only_apply_at_top_level():
    """`type` / `title`（自身已具名）只跳顶层：更深处同名叶子是那棵子树自己的数据。"""
    f = _parse_fields("<x><type>7</type><title>T</title></x>")
    assert f["x.type"] == "7" and f["x.title"] == "T"


def test_a_very_deep_payload_neither_blows_up_nor_builds_huge_paths():
    """修前：每层重建整条路径，O(n²)——深 5 万层的载荷叶子路径长 10 万字符、`parse` 要 1 秒以上；
    8 万层 2 秒多。现在超过 `_MAX_FIELD_DEPTH` 的子树整棵跳过。"""
    n = 50_000
    inner = "<a>" * n + "deep" + "</a>" * n
    f = _parse_fields(inner + "<shallow>s</shallow>")
    assert f["shallow"] == "s"
    assert all(len(p) < 1000 for p in f), max(len(p) for p in f)
    assert "deep" not in f.values()


# ---------------------------------------------------------------- 3. 值过滤

@pytest.mark.parametrize("value", [
    "key=SECRET&a=1",                       # 无前导分隔符的裸查询串
    "aeskey=SECRET",
    "token=SECRET&x=1",
    "https://user:pw@host/p",               # URL userinfo
    "https://a.com/?u=https%3A%2F%2Fb.com%2F%3Ftoken%3DSEC",    # 百分号编码的嵌套 URL
    "https://a.com/?u=https%3A%2F%2Fb.com%2F%3Fa%3D1%26sessionid%3DSEC",
])
def test_credential_shaped_values_are_secret(value):
    """修前：参数名必须紧跟 `?&;,#` 才认，值开头的 `key=…`、userinfo、一层百分号编码都原样放行。"""
    assert appmsg._is_secret("x.url", value), value


@pytest.mark.parametrize("value", [
    "https://host:8080/x@y",                # `@` 在路径里，不是 userinfo
    "https://a.com/?email=a@b.com",         # `?` 之后的 `@` 不是 userinfo
    "https://h.example:8080?email=a@b.com",
    "https://h.example/p?a=1&b=2",
    "https://a.com/?u=https%3A%2F%2Fb.com%2Fpath",     # 编码的嵌套 URL 但不带凭据
    "1+1=2",
    "price=5",
    "plain text",
])
def test_benign_values_are_not_secret(value):
    assert not appmsg._is_secret("x.url", value), value


def test_link_url_with_userinfo_or_bare_credential_is_dropped():
    """修前：`_link()` 与字段表走同一个 `_has_credential_param`，同样放行 userinfo / 裸参数。"""
    for url in ("https://user:pw@host/p", "aeskey=SECRET", "token=S&amp;x=1"):
        res = appmsg.parse(f"<msg><appmsg><type>5</type><title>t</title>"
                           f"<url>{url}</url></appmsg></msg>")
        assert res.appmsg is not None and res.appmsg.link is not None
        assert res.appmsg.link.url is None, url


def _wrapped_b64(raw: bytes) -> str:
    return base64.encodebytes(raw).decode()      # 每 76 字符一个换行、末尾也有


_RAW = bytes(range(256)) * 2


@pytest.mark.parametrize("blob", [
    _wrapped_b64(_RAW),                                              # MIME 风格换行
    base64.urlsafe_b64encode(_RAW).decode(),                         # URL-safe 字母表
    base64.urlsafe_b64encode(_RAW).decode().replace("A", "A "),      # 夹空格
    base64.b64encode(_RAW).decode()[:90] + " \t " + base64.b64encode(_RAW).decode()[90:],
])
def test_opaque_blob_shape_ignores_whitespace_and_accepts_urlsafe(blob):
    """修前：`_OPAQUE_B64` 只认无空白的标准字母表，夹了换行/空格或用 `-_` 的长 Base64 原样进字段表。"""
    assert appmsg._is_opaque_blob(blob)
    res = appmsg.parse(f"<msg><appmsg><type>57</type><emojiinfo>{blob}</emojiinfo>"
                       f"<ok>1</ok></appmsg></msg>")
    assert res.appmsg is not None
    assert dict(res.appmsg.fields) == {"ok": "1"}
    assert res.dropped_blobs == 1


def test_opaque_blob_threshold_and_prose_are_unchanged():
    short = base64.b64encode(bytes(range(60))).decode()              # 80 字符，低于阈值
    assert len(short) < appmsg._OPAQUE_MIN and not appmsg._is_opaque_blob(short)
    # 长英文句子夹空格，去空白后全是字母：不是 Base64，不许被当块吞掉
    prose = " ".join(["word"] * 40)
    assert len(prose.replace(" ", "")) >= appmsg._OPAQUE_MIN
    assert not appmsg._is_opaque_blob(prose)


_NEW_BLOCK_NAMES = ("session_id", "sid", "passwd", "pwd", "cookie", "authorization",
                    "credential", "credentials", "key1", "token2", "aeskey2",
                    "user_session_id", "userpwd", "Cookie", "SID")
# 以这些词开头/包含但不以凭据词结尾，或 `sid` 只是词的一部分——新增的词不许扩大误伤
_NEW_KEEP_NAMES = ("side", "inside", "cookiecutter", "pwdless", "sidebar", "consider",
                   "residual", "authorize_url", "credit")


@pytest.mark.parametrize("name", _NEW_BLOCK_NAMES)
def test_new_credential_names_are_blocked_as_params_and_paths(name):
    """修前：session_id / sid / passwd / pwd / cookie / authorization / credential(s) 与
    「凭据词后跟数字」（key1、token2）都不认。"""
    assert appmsg._is_secret("x.url", f"https://h.example/p?a=1&{name}=V"), name
    assert appmsg._is_secret(f"x.{name}", "V"), name


@pytest.mark.parametrize("name", _NEW_KEEP_NAMES)
def test_new_credential_words_do_not_widen_false_positives(name):
    assert not appmsg._is_secret(f"x.{name}", "V"), name
    assert not appmsg._is_secret("x.url", f"https://h.example/p?{name}=V"), name


def test_sid_only_counts_as_a_whole_name():
    """`sid` 整名才算：以 `sid` 结尾的普通词（如 `x.hsid`）不拦。"""
    assert appmsg._is_secret("x.sid", "V")
    assert not appmsg._is_secret("x.hsid", "V")
    assert not appmsg._is_secret("x.url", "https://h.example/p?hsid=V")


# ---------------------------------------------------------------- 4. sns_media.fetch

class _Resp:
    def __init__(self, body: bytes, *, status: int = 200, headers: dict | None = None):
        self._body, self.status, self.headers = body, status, headers or {}

    def read(self, amt=None) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Seq:
    """按序给出响应（`_Resp`）或异常，并记录请求次数。"""

    def __init__(self, *results):
        self.results, self.calls = list(results), 0

    def open(self, req, timeout=None):
        self.calls += 1
        r = self.results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture()
def no_sleep(monkeypatch):
    monkeypatch.setattr(sns_media.time, "sleep", lambda _s: None)


def _plain_media():
    return moments.SnsMedia(kind=moments.KIND_IMAGE, auth=moments.AUTH_READY, token=None,
                            key=None, encrypted=False,
                            url="https://szmmsns.qpic.cn/mmsns/XYZ/0")


_JPEG = b"\xff\xd8\xff" + bytes(51)           # 54 字节，魔数正确


def test_fetch_truncated_body_is_a_retryable_failure(no_sleep):
    """修前：声明 `Content-Length: 1000` 却只给 54 字节（连接中途断开），只要魔数对就被当成功返回、
    之后落盘。现在按可重试失败：重试用尽抛错；重试拿到整份则成功。"""
    short = _Resp(_JPEG, headers={"Content-Length": "1000"})
    op = _Seq(short, short)
    with pytest.raises(sns_media.SnsMediaError) as ei:
        sns_media.fetch(_plain_media(), opener=op, attempts=2)
    assert op.calls == 2
    assert "TOK" not in str(ei.value) and "qpic" not in str(ei.value)

    full = _JPEG + bytes(946)
    op = _Seq(short, _Resp(full, headers={"Content-Length": "1000"}))
    assert sns_media.fetch(_plain_media(), opener=op, attempts=2) == full


def test_fetch_length_check_is_skipped_for_chunked(no_sleep):
    """chunked 响应的 Content-Length（若有）不可信：不拿它卡长度。"""
    op = _Seq(_Resp(_JPEG, headers={"Content-Length": "1000", "Transfer-Encoding": "chunked"}))
    assert sns_media.fetch(_plain_media(), opener=op, attempts=1) == _JPEG


@pytest.mark.parametrize("status", [204, 206])
def test_fetch_only_accepts_200(no_sleep, status):
    """修前：不看 `resp.status`，204（空体）/ 206（部分内容）只要体对得上就当成功。"""
    op = _Seq(_Resp(_JPEG, status=status), _Resp(_JPEG, status=200))
    assert sns_media.fetch(_plain_media(), opener=op, attempts=2) == _JPEG
    assert op.calls == 2
    op = _Seq(_Resp(_JPEG, status=status))
    with pytest.raises(sns_media.SnsMediaError):
        sns_media.fetch(_plain_media(), opener=op, attempts=1)


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://x.invalid/a?token=TOK", code, "x",
                                  http.client.HTTPMessage(), None)


@pytest.mark.parametrize("code", [408, 429])
def test_fetch_retries_408_and_429(no_sleep, code):
    """修前：4xx 一律「服务端已清理、不再重试」，限流/超时第一次就放弃。"""
    op = _Seq(_http_error(code), _Resp(_JPEG))
    assert sns_media.fetch(_plain_media(), opener=op, attempts=2) == _JPEG
    assert op.calls == 2


def test_fetch_other_4xx_still_stops_at_once(no_sleep):
    op = _Seq(_http_error(404), _Resp(_JPEG))
    with pytest.raises(sns_media.SnsMediaError) as ei:
        sns_media.fetch(_plain_media(), opener=op, attempts=3)
    assert op.calls == 1 and "不再重试" in str(ei.value)


# ---------------------------------------------------------------- 5. 朋友圈带媒体重导复用

def _export(**kw):
    return usecases.moments_export(account=ACCT, **kw)


def _boom_fetch(m, **kw):
    raise AssertionError("已有产物时不该再发请求")


def test_reexport_with_media_reuses_files_without_network(env):
    """修前：带媒体导出无条件重下；第二次导出 CDN 已清理/离线时，磁盘上明明有上次的文件，
    新的 index.html 却全降级成「远程，未下载」。"""
    first = _export(with_media=True, fetch=lambda m, **k: tmu._jpeg())
    assert first.report.media_downloaded == 1
    saved = next(pathlib.Path(first.out_dir).glob("media/image/*/*"))

    second = _export(with_media=True, fetch=_boom_fetch)
    assert second.report.media_downloaded == 1 and second.report.media_failed == 0
    doc = (pathlib.Path(second.out_dir) / "index.html").read_text(encoding="utf-8")
    assert f'src="{saved.relative_to(second.out_dir)}"' in doc
    assert "远程，未下载" not in doc


def test_reexport_reuses_when_the_cdn_has_already_cleaned_it(env):
    """CDN 回 4xx（`SnsMediaError`）时同样用磁盘上的老产物，不记失败。"""
    _export(with_media=True, fetch=lambda m, **k: tmu._jpeg())

    def gone(m, **kw):
        raise sns_media.SnsMediaError("服务端已清理（HTTP 404），不再重试：该媒体已不可取")

    res = _export(with_media=True, fetch=gone)
    assert res.report.media_downloaded == 1 and res.report.media_failed == 0
    assert 'src="media/image/' in (pathlib.Path(res.out_dir) / "index.html").read_text("utf-8")


def test_reexport_reuse_also_works_for_non_hex_md5_stem(tmp_path, monkeypatch):
    """md5 不是 32 位 hex 时产物名取自 URL 的哈希：复用探测必须用同一条命名规则。"""
    build_env(tmp_path, monkeypatch, tmu._md5_xml("not-a-hex-md5"))
    _export(with_media=True, fetch=lambda m, **k: tmu._jpeg())
    res = _export(with_media=True, fetch=_boom_fetch)
    assert res.report.media_downloaded == 1


def test_export_without_media_reuses_existing_files(env):
    """不带媒体导出不下载新的，但磁盘上上次的产物照样引用（纯本地探测，
    详见 tests/test_moments_offline_reuse.py）。"""
    _export(with_media=True, fetch=lambda m, **k: tmu._jpeg())
    res = _export(with_media=False)
    assert res.report.media_not_downloaded == 0 and res.report.media_downloaded == 1
    assert 'src="media/' in (pathlib.Path(res.out_dir) / "index.html").read_text("utf-8")


# ---------------------------------------------------------------- 6. derive_keys

def _v2_good(account: str, code: str) -> bytes:
    return tm._v2_sample_bytes(account, code)


def _v2_truncated(account: str, code: str) -> bytes:
    return _v2_good(account, code)[:20]        # 头完整、载荷被截断：任何 code 都解不开


def _put(img, names_and_bytes):
    img.mkdir(parents=True, exist_ok=True)
    out = []
    for name, data in names_and_bytes:
        p = img / name
        p.write_bytes(data)
        out.append(p)
    return out


def test_derive_keys_survives_a_truncated_first_v2_sample(tmp_path, monkeypatch):
    """修前：验证只用**一个** V2 样本，恰好是截断/损坏的 dat 时所有 code 都解不开，
    报成「密钥码不匹配」并关停全部图片导出。现在取前若干个 V2 样本，任一个验证通过即放行。"""
    root, account = tm.make_tree(tmp_path, monkeypatch)
    code = "222222"
    img = private.XWECHAT_FILES / account / "msg/attach" / ("a" * 32) / "2026-03" / "Img"
    dats = _put(img, [("a_trunc.dat", _v2_truncated(account, code))]
                + [(f"b{i}.dat", tm._v0_dat()) for i in range(4)]
                + [("z_good.dat", _v2_good(account, code))])
    monkeypatch.setattr(media, "_attach_dats", lambda acct: iter(dats))
    monkeypatch.setattr(media, "_kvcomm_codes", lambda: [code])
    keys = media.derive_keys(account)
    assert keys.aes_verified is True and keys.code == code


def test_derive_keys_with_no_codes_says_so(tmp_path, monkeypatch):
    """修前：`codes` 为空也落到「密钥码与账号不匹配」，把「没有 code」说成「code 不对」。"""
    root, account = tm.make_tree(tmp_path, monkeypatch)
    img = private.XWECHAT_FILES / account / "msg/attach" / ("a" * 32) / "2026-03" / "Img"
    dats = _put(img, [(f"a{i}.dat", tm._v0_dat()) for i in range(4)])
    monkeypatch.setattr(media, "_attach_dats", lambda acct: iter(dats))
    monkeypatch.setattr(media, "_kvcomm_codes", lambda: [])
    with pytest.raises(errors.MediaKeyError) as ei:
        media.derive_keys(account)
    assert "没有可用的 kvcomm 密钥码" in str(ei.value)
    assert "不匹配" not in str(ei.value)


def _old_format_tree(tmp_path, monkeypatch, n_old: int):
    root, account = tm.make_tree(tmp_path, monkeypatch)
    code = "222222"
    img = private.XWECHAT_FILES / account / "msg/attach" / ("a" * 32) / "2026-03" / "Img"
    dats = _put(img, [(f"a{i:04d}.dat", tm._v0_dat()) for i in range(n_old)]
                + [("zz_v2.dat", _v2_good(account, code))])
    monkeypatch.setattr(media, "_attach_dats", lambda acct: iter(dats))
    return account, code


def test_derive_keys_finds_a_v2_sample_past_the_first_200(tmp_path, monkeypatch):
    """修前：找 V2 样本受 `limit=200` 限制，前 200 个都是旧格式时一个 V2 都找不到，
    验证门退化成只验 xorKey（`aes_verified=False`、错钥照样放行）。"""
    account, code = _old_format_tree(tmp_path, monkeypatch, 210)
    monkeypatch.setattr(media, "_kvcomm_codes", lambda: [code])
    assert media.derive_keys(account).aes_verified is True

    monkeypatch.setattr(media, "_kvcomm_codes", lambda: ["111111"])      # 错钥必须被挡住
    with pytest.raises(errors.MediaKeyError):
        media.derive_keys(account)


def test_scan_dats_keeps_the_tail_sample_cap_at_200(tmp_path):
    """尾部采样仍限 200 个（xorKey 统计口径不变）；200 个之后只读头 6 字节找 V2，不读尾部。"""
    junk = b"\x00" * 16 + b"\x01\x02"                       # 尾部不构成 xorKey 证据
    good_tail = b"\x00" * 16 + bytes([0x22 ^ 0xFF, 0x22 ^ 0xD9])
    dats = _put(tmp_path, [(f"a{i:04d}.dat", junk) for i in range(200)]
                + [(f"b{i}.dat", good_tail) for i in range(5)]      # 第 200 个之后：不计入统计
                + [("c_v2.dat", media.V2_SIG + good_tail)])
    xor_key, v2 = media._scan_dats(dats)
    assert xor_key is None
    assert [p.name for p in v2] == ["c_v2.dat"]


# ---------------------------------------------------------------- 7. V0/V1 半截图片

def _xor_dat(plain: bytes) -> bytes:
    return bytes(b ^ tm.FAKE_XOR for b in plain)


_PNG_HEAD = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200
_PNG_IEND = b"\x00\x00\x00\x00IEND\xaeB`\x82"


def _export_one(tmp_path, monkeypatch, dat_bytes: bytes):
    root, account = tm.make_tree(tmp_path, monkeypatch)
    (private.CONTAINER / "app_data/net/kvcomm/key_999999_1.statistic").write_bytes(b"")
    img = private.XWECHAT_FILES / account / "msg/attach" / ("a" * 32) / "2026-03" / "Img"
    samples = _put(img, [(f"a{i}.dat", tm._v0_dat()) for i in range(4)])
    monkeypatch.setattr(media, "_attach_dats", lambda acct: iter(samples))
    cm = hashlib.md5(b"chatA@chatroom").hexdigest()
    _put(private.XWECHAT_FILES / account / "msg/attach" / cm / "2026-09" / "Img",
         [("beef.dat", dat_bytes)])
    out = root / "home" / "media"
    rep = media.export_media(account, ["chatA@chatroom"], kinds=["image"],
                             months=["2026-09"], out_dir=out)
    return rep, acct_root(out, account) / cm / "image" / "2026-09"


def test_truncated_v0_jpeg_is_failed_not_exported(tmp_path, monkeypatch):
    """修前：V0/V1 解出后只验魔数，微信还在下载的半截 JPEG 被当成功导出、之后永久跳过。
    现在没有 EOI（`FF D9`）算 failed、不落盘，下次重试。"""
    full = tm.jpeg_like(1024)
    rep, d = _export_one(tmp_path, monkeypatch, _xor_dat(full[:600]))
    assert rep.image.failed == 1 and rep.image.ok == 0, rep.image
    assert not d.exists() or not list(d.iterdir())


def test_complete_v0_jpeg_is_exported_even_with_padding(tmp_path, monkeypatch):
    full = tm.jpeg_like(1024)
    rep, d = _export_one(tmp_path, monkeypatch, _xor_dat(full + b"\x00" * 30))
    assert rep.image.ok == 1 and rep.image.failed == 0, rep.image
    assert [p.suffix for p in d.iterdir()] == [".jpg"]


def test_truncated_v1_jpeg_is_failed_too(tmp_path, monkeypatch):
    full = tm.jpeg_like(1024)
    rep, _ = _export_one(tmp_path, monkeypatch, media.V1_SIG + _xor_dat(full[:600]))
    assert rep.image.failed == 1 and rep.image.ok == 0, rep.image


def test_truncated_v0_png_is_failed_and_complete_png_ok(tmp_path, monkeypatch):
    rep, _ = _export_one(tmp_path, monkeypatch, _xor_dat(_PNG_HEAD))
    assert rep.image.failed == 1 and rep.image.ok == 0, rep.image
    rep, d = _export_one(tmp_path / "ok", monkeypatch, _xor_dat(_PNG_HEAD + _PNG_IEND))
    assert rep.image.ok == 1 and [p.suffix for p in d.iterdir()] == [".png"]


def test_other_formats_are_not_checked_for_completeness(tmp_path, monkeypatch):
    """只对 JPEG / PNG 加校验：GIF 等其它格式不动（没有 EOI 概念也照常导出）。"""
    rep, d = _export_one(tmp_path, monkeypatch, _xor_dat(b"GIF89a" + b"\x01" * 100))
    assert rep.image.ok == 1 and rep.image.failed == 0, rep.image


# ---------------------------------------------------------------- 8. 语音临时目录

def test_voice_tempdir_failure_does_not_leak_a_bare_oserror(tmp_path, monkeypatch):
    """HOME/tmp 不可写或满盘时，创建语音临时目录的 `OSError` 不得裸穿出 core。

    **审查所述「创建在 try 之外」在当前代码里不成立**：它已在 `try … except OSError` 内，翻成
    degraded 说明并跳过语音（图片/视频已写出的成果不作废）。本用例把这条现状钉住（修前即绿）。
    """
    root, account = tm.make_tree(tmp_path, monkeypatch)

    def boom(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(media.tempfile, "TemporaryDirectory", boom)
    try:
        rep = media.export_media(account, ["c@chatroom"], kinds=["voice"],
                                 out_dir=root / "home" / "media")
    except OSError as exc:                                   # pragma: no cover - 失败路径
        pytest.fail(f"裸 OSError 穿出 core：{exc}")
    except errors.MediaOutputError:
        return                                               # 翻成项目异常也可接受
    assert any("语音临时目录" in d for d in rep.degraded), rep.degraded


# ---------------------------------------------------------------- 9. 贴纸回源按会话表隔离

def _sticker_reader(monkeypatch, bad_chat: str, calls: list):
    from agent_wechat import reader as reader_mod

    class _R:
        def __init__(self, account):
            pass

        def raw_contents(self, shard, wanted):
            wanted = list(wanted)
            calls.append((shard, [c for c, _ in wanted]))
            if any(c == bad_chat for c, _ in wanted):
                raise RuntimeError("no such table: Msg_" + bad_chat)
            return {(c, lid): f'<msg><emoji md5="{"d0f46ed3" + "0" * 24}" '
                              f'cdnurl="http://wxapp.tc.qq.com/x?filekey=k{lid}"/></msg>'
                    for c, lid in wanted}

    monkeypatch.setattr(reader_mod, "MessageReader", _R)


def test_sticker_cdn_urls_isolates_a_missing_chat_table(monkeypatch):
    """修前：同一分片里某个 `Msg_<md5>` 表不存在，`raw_contents` 抛错被判成「整个分片读不出来」，
    该分片所有贴纸都丢。现在同一分片的请求按会话分组，坏的只丢这一组。"""
    bad, good = "b" * 32, "c" * 32
    calls: list = []
    _sticker_reader(monkeypatch, bad, calls)
    urls, note = media.sticker_cdn_urls(
        "acct", [(bad, "message_0.db", 1), (good, "message_0.db", 2), (good, "message_0.db", 3)])
    assert set(urls) == {(good, "message_0.db", 2), (good, "message_0.db", 3)}
    assert note and "会话表" in note and "1 个" in note, note
    assert "凭据" in note                          # 仍要说清「没法查」不等于「确实没有」


def test_sticker_cdn_urls_still_opens_the_shard_once_when_all_is_well(monkeypatch):
    calls: list = []
    _sticker_reader(monkeypatch, "z" * 32, calls)
    urls, note = media.sticker_cdn_urls(
        "acct", [("b" * 32, "message_0.db", 1), ("c" * 32, "message_0.db", 2)])
    assert len(urls) == 2 and note is None
    assert len(calls) == 1                         # 批量的前提：一个分片只开一次
