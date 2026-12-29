"""朋友圈导出的 `AGENT_WECHAT_DENY`：不只拦动态作者，也拦评论者 / 点赞者（合成数据，全程离线）。

「A 回复 X」里 X 被拒时，回复本身留下（A 不在拒绝名单里），但「回复 X」那段省掉——
走的是解析层「被回复者昵称查不到」的同一条渲染路径，X 的昵称不进产物。
"""
from __future__ import annotations

import hashlib
import pathlib

from agent_wechat import media, moments, usecases
from agent_wechat.scope import ReadScope
from moments_fixtures import ACCT, build_env

GIF = b"GIF89a" + bytes(32)
GIF_MD5 = hashlib.md5(GIF).hexdigest()
EMOJI_URL = "http://vweixinf.tc.qq.com/110/20402/stodownload?m=x&amp;filekey=K"

# 作者老王；评论：被拒的「甲」发一条带表情的评论，「乙」回复甲，「丁」普通评论；
# 点赞：甲、丙。
XML = f"""<SnsDataItem><TimelineObject>
 <id>P1</id><username>wxid_friend</username><createTime>1735689600</createTime>
 <contentDesc>正文</contentDesc>
</TimelineObject><LocalExtraInfo><nickname>老王</nickname>
 <comment_user_list>
  <user_comment><username>wxid_z</username><nickname>甲被拒</nickname><type>2</type>
   <content>甲的悄悄话</content><create_time>1735689700</create_time>
   <emojilist><emojiinfo><md5>{GIF_MD5}</md5><sns_emoji_data>
    <url>{EMOJI_URL}</url></sns_emoji_data></emojiinfo></emojilist><imagelist/>
  </user_comment>
  <user_comment><username>wxid_b</username><nickname>乙</nickname><type>2</type>
   <content>乙的回复</content><create_time>1735689800</create_time>
   <ref_username>wxid_z</ref_username><emojilist/><imagelist/>
  </user_comment>
  <user_comment><username>wxid_d</username><nickname>丁</nickname><type>2</type>
   <content>丁的评论</content><create_time>1735689850</create_time><emojilist/><imagelist/>
  </user_comment>
 </comment_user_list>
 <like_user_list>
  <user_comment><username>wxid_z</username><nickname>甲被拒</nickname><type>1</type>
   <create_time>1735689900</create_time></user_comment>
  <user_comment><username>wxid_c</username><nickname>丙</nickname><type>1</type>
   <create_time>1735689950</create_time></user_comment>
 </like_user_list>
</LocalExtraInfo></SnsDataItem>"""


def test_parse_keeps_commenter_and_ref_usernames():
    p = moments.parse_post("1", XML)
    assert p is not None
    assert [c.username for c in p.comments] == [
        "wxid_z", "wxid_b", "wxid_d", "wxid_z", "wxid_c"]
    assert p.comments[1].ref_username == "wxid_z"
    assert p.comments[1].ref_nickname == "甲被拒"     # 不过滤时照常反查


def test_denied_commenter_and_liker_are_dropped(tmp_path, monkeypatch):
    build_env(tmp_path, monkeypatch, XML)
    calls: list[str] = []

    def fake_cdn(url, md5=None, **kw):
        calls.append(url)
        return GIF, "ok"
    monkeypatch.setattr(media, "fetch_cdn_bytes", fake_cdn)

    def no_fetch(m):
        raise AssertionError("本用例没有正文媒体，不应调 fetch")
    res = usecases.moments_export(account=ACCT, with_media=True, fetch=no_fetch,
                                  scope=ReadScope(("wxid_z",)))
    assert isinstance(res, usecases.MomentsExportResult)
    doc = (pathlib.Path(res.out_dir) / "index.html").read_text("utf-8")
    assert "甲被拒" not in doc and "甲的悄悄话" not in doc
    assert "乙的回复" in doc and "丁的评论" in doc and "丙" in doc
    assert "乙：乙的回复" in doc                      # 回复目标被拒 → 省掉「回复 X」
    assert calls == []                                # 被拒者的表情评论也不去取
    assert res.report.comments == 2 and res.report.likes == 1
    assert res.report.comment_media_downloaded == 0


def test_without_deny_everything_stays(tmp_path, monkeypatch):
    build_env(tmp_path, monkeypatch, XML)
    monkeypatch.setattr(media, "fetch_cdn_bytes", lambda url, md5=None, **kw: (GIF, "ok"))
    res = usecases.moments_export(account=ACCT)
    assert isinstance(res, usecases.MomentsExportResult)
    doc = (pathlib.Path(res.out_dir) / "index.html").read_text("utf-8")
    assert "乙 回复 甲被拒：乙的回复" in doc
    assert res.report.comments == 3 and res.report.likes == 2
