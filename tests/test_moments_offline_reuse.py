"""`with_media=False` 重导：不下载新的，但磁盘上上次已下好的产物照样引用（探测不联网）。

此前不联网时直接跳过、连本地探测都不做，重导后页面里已下好的图全变回占位。
"""
from __future__ import annotations

import hashlib
import socket

from agent_wechat import media, sns_media, usecases
from moments_fixtures import ACCT, build_env
from helpers import acct_root

GIF = b"GIF89a" + bytes(32)
GIF_MD5 = hashlib.md5(GIF).hexdigest()
JPEG = b"\xff\xd8\xff" + bytes(64) + b"\xff\xd9"

# 正文一张图 + 一条带表情的评论 + 一条带图片的评论
XML = f"""<SnsDataItem><TimelineObject>
 <id>P1</id><username>wxid_friend</username><createTime>1735689600</createTime>
 <contentDesc>正文</contentDesc>
 <ContentObject><type>2</type><mediaList><media>
   <id>m1</id><type>2</type>
   <url type="1" md5="aabbccddeeff00112233445566778899" key="3" enc_idx="1" token="TK">http://shmmsns.qpic.cn/sns/u/0</url>
 </media></mediaList></ContentObject>
</TimelineObject><LocalExtraInfo><nickname>老王</nickname>
 <comment_user_list>
  <user_comment><username>wxid_a</username><nickname>甲</nickname><type>2</type>
   <create_time>1735689700</create_time>
   <emojilist><emojiinfo><md5>{GIF_MD5}</md5><sns_emoji_data>
    <url>http://vweixinf.tc.qq.com/110/20402/stodownload?m=x&amp;filekey=K</url>
   </sns_emoji_data></emojiinfo></emojilist><imagelist/>
  </user_comment>
  <user_comment><username>wxid_b</username><nickname>乙</nickname><type>2</type>
   <content>看图</content><create_time>1735689800</create_time>
   <emojilist/><imagelist><imageinfo>
    <url>http://shmmsns.qpic.cn/mmsns/abc/0</url><token>T</token><key>1</key><enc_idx>1</enc_idx>
    <md5>00112233445566778899aabbccddeeff</md5>
   </imageinfo></imagelist>
  </user_comment>
 </comment_user_list>
</LocalExtraInfo></SnsDataItem>"""


def _run(**kw) -> usecases.MomentsExportResult:
    res = usecases.moments_export(account=ACCT, **kw)
    assert isinstance(res, usecases.MomentsExportResult)
    return res


def _forbid_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("with_media=False 不应发起任何网络请求")
    monkeypatch.setattr(sns_media, "fetch", boom)
    monkeypatch.setattr(media, "fetch_cdn_bytes", boom)
    monkeypatch.setattr(socket.socket, "connect", boom)


def test_offline_reexport_reuses_artifacts_without_network(tmp_path, monkeypatch):
    home = build_env(tmp_path, monkeypatch, XML)
    monkeypatch.setattr(media, "fetch_cdn_bytes", lambda url, md5, **k: (GIF, media.FETCH_OK))
    first = _run(with_media=True, fetch=lambda m: JPEG)
    assert first.report.media_downloaded == 1
    assert first.report.comment_media_downloaded == 2
    root = acct_root(home / "moments")
    body = next((root / "media" / "image").rglob("*.jpg")).relative_to(root)
    emo = next((root / "media" / "comment_emoji").rglob("*.gif")).relative_to(root)
    cimg = next((root / "media" / "comment_image").rglob("*.jpg")).relative_to(root)

    _forbid_network(monkeypatch)
    again = _run(with_media=False)
    doc = (root / "index.html").read_text("utf-8")
    assert f'<img src="{body}"' in doc
    assert f'<img class="emo" src="{emo}"' in doc
    assert f'<img class="cimg" src="{cimg}"' in doc
    assert "远程，未下载" not in doc
    r = again.report
    assert (r.media_downloaded, r.media_not_downloaded, r.media_failed) == (1, 0, 0)
    assert (r.comment_media_downloaded, r.comment_media_not_downloaded,
            r.comment_media_failed) == (2, 0, 0)


def test_offline_export_without_artifacts_still_placeholders(tmp_path, monkeypatch):
    build_env(tmp_path, monkeypatch, XML)
    _forbid_network(monkeypatch)
    r = _run(with_media=False).report
    assert (r.media_downloaded, r.media_not_downloaded) == (0, 1)
    assert (r.comment_media_downloaded, r.comment_media_not_downloaded,
            r.comment_media_failed) == (0, 2, 0)
