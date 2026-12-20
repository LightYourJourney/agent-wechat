"""第十轮：朋友圈评论里的表情与图片——解析、下载落盘、渲染、计数、凭据不外泄。

全程离线：表情的 `media.fetch_cdn_bytes` 与图片的 `fetch` 一律打桩。XML 是合成的，
凭据字面量用一眼可辨的占位（`FILEKEY_SECRET` / `AESKEY_SECRET` / `TOKEN_SECRET`），
断言它们不出现在任何对外产物里。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest

from agent_wechat import mcp_server, media, moments, moments_html, private, sns_media, usecases
from moments_fixtures import ACCT, env  # noqa: F401  (EA-117 共享夹具)
from helpers import acct_root

GIF = b"GIF89a" + bytes(32)
GIF_MD5 = hashlib.md5(GIF).hexdigest()
JPEG = b"\xff\xd8\xff" + bytes(64) + b"\xff\xd9"

EMOJI_URL = "http://vweixinf.tc.qq.com/110/20402/stodownload?m=x&filekey=FILEKEY_SECRET"
IMG_URL = "http://shmmsns.qpic.cn/mmsns/abc/0"

# 一条动态，两条评论：①纯表情 ②有正文、带一张图片；外加一个点赞。
XML = f"""<SnsDataItem><TimelineObject>
 <id>P1</id><username>wxid_friend</username><createTime>1735689600</createTime>
 <contentDesc>正文</contentDesc>
</TimelineObject><LocalExtraInfo><nickname>老王</nickname>
 <comment_user_list>
  <user_comment><username>wxid_a</username><nickname>甲</nickname><type>2</type>
   <create_time>1735689700</create_time>
   <comment_content_type>1</comment_content_type>
   <comment_emojiinfo_count>1</comment_emojiinfo_count>
   <comment_imageinfo_count>0</comment_imageinfo_count>
   <emojilist><emojiinfo><md5>{GIF_MD5.upper()}</md5><width>120</width><height>120</height>
    <size>38</size><sns_emoji_data>
     <url>{EMOJI_URL.replace("&", "&amp;")}</url>
     <encrypt_url>http://vweixinf.tc.qq.com/110/20402/enc?filekey=FILEKEY_SECRET</encrypt_url>
     <aes_key>AESKEY_SECRET</aes_key>
     <extern_url>http://vweixinf.tc.qq.com/110/20402/ext?filekey=FILEKEY_SECRET</extern_url>
     <extern_md5>00112233445566778899aabbccddeeff</extern_md5>
    </sns_emoji_data></emojiinfo></emojilist><imagelist/>
  </user_comment>
  <user_comment><username>wxid_b</username><nickname>乙</nickname><type>2</type>
   <content>看图</content><create_time>1735689800</create_time>
   <comment_content_type>2</comment_content_type>
   <comment_emojiinfo_count>0</comment_emojiinfo_count>
   <comment_imageinfo_count>1</comment_imageinfo_count>
   <emojilist/><imagelist><imageinfo>
    <url>{IMG_URL}</url><token>TOKEN_SECRET</token><key>12345</key><enc_idx>1</enc_idx>
    <thumb_url>http://shmmsns.qpic.cn/mmsns/abc/60</thumb_url>
    <thumb_url_token>TOKEN_SECRET</thumb_url_token><thumb_key>12345</thumb_key>
    <md5>aabbccddeeff00112233445566778899</md5><width>800</width><height>600</height>
   </imageinfo></imagelist>
  </user_comment>
 </comment_user_list>
 <like_user_list>
  <user_comment><username>wxid_c</username><nickname>丙</nickname><type>1</type>
   <create_time>1735689900</create_time><emojilist/><imagelist/></user_comment>
 </like_user_list>
</LocalExtraInfo></SnsDataItem>"""

SECRETS = ("FILEKEY_SECRET", "AESKEY_SECRET", "TOKEN_SECRET", "12345", "vweixinf", "shmmsns")


def _parse() -> moments.SnsPost:
    p = moments.parse_post("1", XML)
    assert p is not None
    return p


def _run(**kw) -> usecases.MomentsExportResult:
    res = usecases.moments_export(**kw)
    assert isinstance(res, usecases.MomentsExportResult)
    return res


def _stub_emoji(monkeypatch, result=(GIF, "ok")):
    calls = []

    def fake(url, expect_md5, **kw):
        calls.append((url, expect_md5))
        return result
    monkeypatch.setattr(media, "fetch_cdn_bytes", fake)
    return calls


def _no_net(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("不应发起网络请求")
    monkeypatch.setattr(media, "fetch_cdn_bytes", boom)
    monkeypatch.setattr(sns_media, "fetch", boom)


# ---------- 解析 ----------

def test_parse_comment_emoji_and_image():
    p = _parse()
    c1, c2, like = p.comments
    assert like.kind == moments.CMT_LIKE and like.emojis == () and like.images == ()
    assert c1.content is None and c1.images == ()
    (e,) = c1.emojis
    # 取的是明文地址 `url`（实体已还原），md5 归一成小写；encrypt_url/aes_key 不进结构
    assert e.url == EMOJI_URL and e.md5 == GIF_MD5 and e.local is None
    assert not hasattr(e, "aes_key") and not hasattr(e, "encrypt_url")
    assert c2.content == "看图" and c2.emojis == ()
    (m,) = c2.images
    # token/key/enc_idx 是**子元素**（不同于正文 media 的属性形态）
    assert (m.kind, m.auth, m.url, m.token, m.key, m.enc_idx) == (
        moments.KIND_IMAGE, moments.AUTH_SNS, IMG_URL, "TOKEN_SECRET", "12345", "1")
    # 图片评论的取法与正文图片同一个 build_url：拼 token、https
    url = sns_media.build_url(m)
    assert url is not None and url.startswith("https://shmmsns.qpic.cn/") and "token=" in url


def test_parse_old_comment_without_lists_unchanged():
    """旧版 XML（没有 emojilist/imagelist）：两个新字段为空元组，不影响既有解析。"""
    xml = XML.replace("<emojilist>", "<x>").replace("</emojilist>", "</x>").replace(
        "<imagelist>", "<y>").replace("</imagelist>", "</y>")
    p = moments.parse_post("1", xml)
    assert p is not None and all(c.emojis == () and c.images == () for c in p.comments)


def test_repr_hides_credentials():
    p = _parse()
    text = repr(p)
    for s in ("FILEKEY_SECRET", "AESKEY_SECRET", "TOKEN_SECRET", "12345"):
        assert s not in text


# ---------- 导出：下载、复用、回落、计数 ----------

def test_offline_export_counts_not_downloaded_and_renders_placeholders(env, monkeypatch):
    _no_net(monkeypatch)
    res = _run(account=ACCT)
    r = res.report
    assert (r.comment_media_downloaded, r.comment_media_not_downloaded,
            r.comment_media_failed) == (0, 2, 0)
    doc = (acct_root(env / "moments") / "index.html").read_text()
    assert "[表情评论]" in doc and "看图[图片评论]" in doc
    assert "<img class=" not in doc


def test_with_media_downloads_renders_and_never_leaks(env, monkeypatch):
    calls = _stub_emoji(monkeypatch)
    res = _run(account=ACCT, with_media=True, fetch=lambda m: JPEG)
    r = res.report
    assert (r.comment_media_downloaded, r.comment_media_not_downloaded,
            r.comment_media_failed) == (2, 0, 0)
    assert calls == [(EMOJI_URL, GIF_MD5)]          # 只请求明文 url，带 md5 校验
    root = acct_root(env / "moments")
    emo = list((root / "media" / "comment_emoji").rglob("*.gif"))
    img = list((root / "media" / "comment_image").rglob("*.jpg"))
    assert len(emo) == 1 and emo[0].read_bytes() == GIF
    assert len(img) == 1 and img[0].read_bytes() == JPEG
    doc = (root / "index.html").read_text()
    assert f'<img class="emo" src="{emo[0].relative_to(root)}"' in doc
    assert f'<img class="cimg" src="{img[0].relative_to(root)}"' in doc
    assert "[表情评论]" not in doc.split("</style>")[1].replace('alt="[表情评论]"', "")
    # 凭据与 CDN 地址不进 HTML，也不进 MCP 信封
    for s in SECRETS:
        assert s not in doc
    env_json = json.dumps(mcp_server.export_moments(account=ACCT, with_media=True))
    for s in SECRETS:
        assert s not in env_json


def test_mcp_and_cli_expose_comment_media_counts(env, monkeypatch, capsys):
    _no_net(monkeypatch)
    d = mcp_server.export_moments(account=ACCT)
    assert d["counts"]["comment_media_not_downloaded"] == 2
    assert d["counts"]["comment_media_downloaded"] == 0
    assert d["counts"]["comment_media_failed"] == 0
    from agent_wechat import cli
    with pytest.raises(SystemExit) as ei:
        cli.main(["moments", "export", "--account", ACCT])
    assert ei.value.code == 0
    assert "评论表情/图片：已下载 0 / 未下载 2 / 失败 0" in capsys.readouterr().out


def test_download_failure_falls_back_to_placeholder_and_counts(env, monkeypatch):
    monkeypatch.setattr(sns_media.time, "sleep", lambda s: None)
    _stub_emoji(monkeypatch, (None, "failed"))

    def bad_fetch(m):
        raise sns_media.SnsMediaError("下载失败（重试 3 次）：URLError")
    res = _run(account=ACCT, with_media=True, fetch=bad_fetch)
    r = res.report
    assert (r.comment_media_downloaded, r.comment_media_not_downloaded,
            r.comment_media_failed) == (0, 0, 2)
    doc = (acct_root(env / "moments") / "index.html").read_text()
    assert "[表情评论]" in doc and "[图片评论]" in doc
    assert not (acct_root(env / "moments") / "media" / "comment_emoji").exists()


def test_garbage_or_truncated_bodies_not_saved(env, monkeypatch):
    """md5 对上但不是图（如 wxgf）/ 半截 JPEG：都算失败、不落盘。"""
    _stub_emoji(monkeypatch, (b"wxgf" + bytes(16), "ok"))
    res = _run(account=ACCT, with_media=True,
                                  fetch=lambda m: b"\xff\xd8\xff" + bytes(64))
    assert res.report.comment_media_failed == 2 and res.report.comment_media_downloaded == 0
    assert not list((acct_root(env / "moments")).rglob("*.gif"))
    assert not list((acct_root(env / "moments") / "media").rglob("comment_image/*/*"))


def test_refused_host_is_not_downloaded_not_failed(env, monkeypatch):
    _stub_emoji(monkeypatch, (None, "refused"))
    res = _run(account=ACCT, with_media=True, fetch=lambda m: JPEG)
    assert res.report.comment_media_not_downloaded == 1
    assert res.report.comment_media_failed == 0
    assert res.report.comment_media_downloaded == 1      # 图片那件照常


def test_emoji_without_plain_url_is_failed_without_request(env, monkeypatch):
    """只剩需解密的 encrypt_url（解法未实测）：不猜、不请求，记失败。"""
    xml = XML.replace(f"<url>{EMOJI_URL.replace('&', '&amp;')}</url>", "")
    con = sqlite3.connect(private.db_storage(ACCT) / "sns" / "sns.db")
    con.execute("UPDATE SnsTimeLine SET content=? WHERE tid=1", (xml,))
    con.commit()
    con.close()
    calls = _stub_emoji(monkeypatch)
    res = _run(account=ACCT, with_media=True, fetch=lambda m: JPEG)
    assert calls == []
    assert res.report.comment_media_failed == 1 and res.report.comment_media_downloaded == 1


def test_second_export_reuses_files_without_network(env, monkeypatch):
    _stub_emoji(monkeypatch)
    first = _run(account=ACCT, with_media=True, fetch=lambda m: JPEG)
    assert first.report.comment_media_downloaded == 2
    names = sorted(p.relative_to(env) for p in (acct_root(env / "moments") / "media").rglob("*")
                   if p.is_file())
    _no_net(monkeypatch)
    second = _run(account=ACCT, with_media=True,
                                     fetch=sns_media.fetch)   # 被 _no_net 换成会炸的桩
    assert second.report.comment_media_downloaded == 2
    assert second.report.comment_media_failed == 0
    assert sorted(p.relative_to(env) for p in (acct_root(env / "moments") / "media").rglob("*")
                  if p.is_file()) == names


def test_filename_includes_post_key(env, monkeypatch):
    """同一表情（同 md5）出现在两条动态里：各落一份，文件名含帖子主键、互不认领。"""
    con = sqlite3.connect(private.db_storage(ACCT) / "sns" / "sns.db")
    con.execute("INSERT INTO SnsTimeLine(tid, user_name, content) VALUES (2,'u',?)",
                (XML.replace("<id>P1</id>", "<id>P2</id>"),))
    con.commit()
    con.close()
    _stub_emoji(monkeypatch)
    res = _run(account=ACCT, with_media=True, fetch=lambda m: JPEG)
    assert res.report.comment_media_downloaded == 4
    emo = sorted(p.stem for p in (acct_root(env / "moments") / "media" / "comment_emoji").rglob("*.gif"))
    assert len(emo) == 2 and emo[0] != emo[1]
    assert hashlib.md5(f"1\0emoji\0{GIF_MD5}".encode()).hexdigest() in emo


# ---------- 渲染（纯函数） ----------

def test_render_mixed_content_and_placeholders():
    e_ok = moments.SnsCommentEmoji(url=EMOJI_URL, md5=GIF_MD5, local="media/x/a.gif")
    e_bad = moments.SnsCommentEmoji(url=EMOJI_URL, md5=GIF_MD5)
    c = moments.SnsComment(kind=moments.CMT_COMMENT, nickname="甲", content="哈",
                           ref_nickname=None, create_time=0, is_rich=False,
                           emojis=(e_ok, e_bad))
    blank = moments.SnsComment(kind=moments.CMT_COMMENT, nickname="乙", content=None,
                               ref_nickname=None, create_time=0, is_rich=False)
    p = moments.SnsPost(tid="1", post_id="P", username="wxid_friend", nickname="老王",
                        create_time=1735689600, text=None, is_video_post=False,
                        media=(), comments=(c, blank))
    doc = moments_html.render([p], moments.MomentsReport(comment_media_downloaded=1,
                                                         comment_media_failed=1))
    assert '甲：哈<img class="emo" src="media/x/a.gif"' in doc
    assert 'alt="[表情评论]">[表情评论]</div>' in doc       # 失败那件回落占位
    assert "乙：[表情评论]" in doc                            # 旧版无附件：既有占位不变
    assert "评论里的表情/图片：已下载 1 · 未下载 0 · 失败 1" in doc
    assert "FILEKEY_SECRET" not in doc


# ---------- 第十轮补：重试口径与「不是图」的降级说明 ----------

def test_emoji_retry_matches_sns_fetch(env, monkeypatch):
    """`failed` 重试到 3 次（间隔 2 秒、超时 20 秒，同 `sns_media.fetch` 默认）；第三次成功即成功。"""
    sleeps: list[float] = []
    monkeypatch.setattr(sns_media.time, "sleep", sleeps.append)
    seq = [(None, "failed"), (None, "failed"), (GIF, "ok")]
    seen: list[float] = []

    def fake(url, expect_md5, *, timeout=15.0):
        seen.append(timeout)
        return seq.pop(0)
    monkeypatch.setattr(media, "fetch_cdn_bytes", fake)
    res = _run(account=ACCT, with_media=True, fetch=lambda m: JPEG)
    assert res.report.comment_media_downloaded == 2 and res.report.comment_media_failed == 0
    assert seen == [20.0, 20.0, 20.0] and sleeps == [2.0, 2.0]


def test_emoji_gives_up_after_three_and_deterministic_not_retried(env, monkeypatch):
    monkeypatch.setattr(sns_media.time, "sleep", lambda s: None)
    calls = _stub_emoji(monkeypatch, (None, "failed"))
    res = _run(account=ACCT, with_media=True, fetch=lambda m: JPEG)
    assert len(calls) == 3 and res.report.comment_media_failed == 1
    for why in ("refused", "too_large"):
        calls = _stub_emoji(monkeypatch, (None, why))
        _run(account=ACCT, with_media=True, fetch=lambda m: JPEG)
        assert len(calls) == 1, why


def test_non_image_comment_media_counted_and_degraded(env, monkeypatch, capsys):
    """不是图：计 failed + garbage，降级说明一条（带件数），CLI stderr / MCP / 页首都可见。
    半截 JPEG 只算失败、不算「不是图」（同正文媒体口径）。"""
    _stub_emoji(monkeypatch, (b"wxgf" + bytes(16), "ok"))
    res = _run(account=ACCT, with_media=True, fetch=lambda m: b"\x00" * 32)
    r = res.report
    assert r.comment_media_failed == 2 and r.comment_media_garbage == 2
    note = "2 件评论表情/图片下载后不是已知图片格式（未落盘）"
    assert r.degraded == [note]
    assert note in (acct_root(env / "moments") / "index.html").read_text()
    monkeypatch.setattr(sns_media, "fetch", lambda m, **k: JPEG[:20])   # 半截 JPEG
    d = mcp_server.export_moments(account=ACCT, with_media=True)
    assert d["counts"]["comment_media_failed"] == 2
    assert d["degraded"] == ["1 件评论表情/图片下载后不是已知图片格式（未落盘）"]
    from agent_wechat import cli
    with pytest.raises(SystemExit):
        cli.main(["moments", "export", "--account", ACCT, "--with-media"])
    assert "1 件评论表情/图片下载后不是已知图片格式" in capsys.readouterr().err
