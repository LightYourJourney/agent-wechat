"""MCP 信封形状与「默认不联网」契约。"""
import contextlib
import json
import sqlite3

import pytest

from agent_wechat import mcp_server, private, sns_media
from moments_fixtures import ACCT, _passthrough, env  # noqa: F401  (EA-117 共享夹具)

# 媒体**带 url + token + md5**：这样 with_media=True 时 fetch 才会真的被调用
# （mediaList 为空的话，「默认不联网」那条测试就是空的——把默认改成 True 也照样绿）。
# token 取一个正文里不会自然出现的字面量，供「信封不泄 token」断言盯住。
TOKEN = "TK_SECRET_9f3a1c"
XML = f"""<SnsDataItem><TimelineObject><id>P1</id><username>u</username>
<createTime>1735689600</createTime><contentDesc>正文</contentDesc>
<ContentObject><type>2</type><mediaList><media>
  <id>m1</id><type>2</type>
  <url type="1" md5="aabbccddeeff00112233445566778899" key="3" enc_idx="1"
       token="{TOKEN}">http://shmmsns.qpic.cn/sns/u/0</url>
</media></mediaList></ContentObject></TimelineObject>
<LocalExtraInfo><nickname>老王</nickname></LocalExtraInfo></SnsDataItem>"""


# 第二条动态（createTime 更晚）：只为 limit 造对照组，共享夹具仍只插一条。
SECOND_XML = XML.replace("<id>P1</id>", "<id>P2</id>").replace(
    "<createTime>1735689600</createTime>", "<createTime>1735776000</createTime>")


def test_envelope_shape(env):
    d = mcp_server.export_moments(account=ACCT)
    assert set(d) == {"out_dir", "counts", "window", "degraded", "truncated"}
    assert set(d["counts"]) == {"posts", "comments", "likes", "remaining", "failed",
                                "media_downloaded", "media_not_downloaded", "media_failed",
                                "comment_media_downloaded", "comment_media_not_downloaded",
                                "comment_media_failed"}
    assert d["counts"]["remaining"] == 0                # 未触顶时恒为 0，不是缺席
    assert d["counts"]["posts"] == 1
    assert d["counts"]["failed"] == 0                   # 解析失败与媒体失败各算各的
    assert d["window"] == {"earliest": 1735689600, "latest": 1735689600}
    assert d["degraded"] == [] and d["truncated"] is False


def test_mcp_defaults_to_no_network(env, monkeypatch):
    """MCP 侧也不许静默联网——与 CLI 同默认。"""
    def boom(*a, **k):
        raise AssertionError("MCP 默认不应发起网络请求")
    monkeypatch.setattr(sns_media, "fetch", boom)
    d = mcp_server.export_moments(account=ACCT)
    assert d["counts"]["media_downloaded"] == 0
    # 该媒体确实解析出来了、且**可下载**（fetch 会被调到）——只是默认路径不去碰它。
    # 少了这条，把 with_media 默认改成 True 时这条测试可能照样绿。
    assert d["counts"]["media_not_downloaded"] == 1


def test_envelope_never_leaks_token(env):
    d = mcp_server.export_moments(account=ACCT)
    assert "token" not in repr(d).lower()
    assert TOKEN not in repr(d)


def test_envelope_reports_parse_failures(env):
    """XML 形状变了（每条都解析不了）时，信封必须**说出**来：否则 `{"posts": 0,
    "degraded": []}` 与「这个账号没有朋友圈」逐字节相同。

    变异：删掉 mcp_server 里的 `"failed": r.failed` → KeyError → 红；删掉 usecases
    里那条降级 → `degraded` 为空 → 红。
    """
    con = sqlite3.connect(private.db_storage(ACCT) / "sns" / "sns.db")
    con.execute("UPDATE SnsTimeLine SET content = '<FutureShape><Whatever/></FutureShape>'")
    con.commit()
    con.close()
    d = mcp_server.export_moments(account=ACCT)
    assert d["counts"]["posts"] == 0
    assert d["counts"]["failed"] == 1
    assert any("解析失败" in x for x in d["degraded"])


def test_envelope_reports_remaining_when_truncated(env):
    """触顶时信封要报出还有多少条没进来——「truncated: true」不带数量是一句没有数字的话。

    变异：把信封里的 `"remaining": r.remaining` 写死成 0（或删掉该键 → 上一条的键集断言红）→ 红。
    """
    con = sqlite3.connect(private.db_storage(ACCT) / "sns" / "sns.db")
    con.execute("INSERT INTO SnsTimeLine(tid, user_name, content) VALUES (2,'u',?)",
                (SECOND_XML,))
    con.commit()
    con.close()
    d = mcp_server.export_moments(account=ACCT, limit=1)
    assert d["truncated"] is True
    assert d["counts"]["posts"] == 1
    assert d["counts"]["remaining"] == 1         # 夹具共 2 条，留下最新的 1 条


def test_need_confirm_passthrough(env):
    """作者名歧义走 need_confirm 信封（与其它工具同形），不是 error、也不许猜。"""
    db = private.db_storage(ACCT) / "contact" / "contact.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
                "nick_name TEXT, delete_flag INTEGER)")
    con.executemany("INSERT INTO contact VALUES (?,?,?,?,?)", [
        ("wxid_a", None, "老王", "a", None),
        ("wxid_b", None, "老王", "b", None)])
    con.commit()
    con.close()
    d = mcp_server.export_moments(contact="老王", account=ACCT)
    assert list(d) == ["need_confirm", "untrusted"]
    assert d["need_confirm"] == [{"username": "wxid_a", "display": "老王"},
                                 {"username": "wxid_b", "display": "老王"}]   # 省略 kind=direct
