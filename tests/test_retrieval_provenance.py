"""Phase 03-B：OCR / ASR 命中的来源要认得出来，不能被当成聊天原文。

此前 hybrid 全部命中同出一路时 MCP 会删掉 `sources` / `ranks`；只在 OCR / ASR 里命中的结果于是和
普通文本命中长得一模一样，模型可能把识别出的文字当成对方说过的话。现在派生命中恒带
`matched_in: "ocr" | "asr"`（人工校正过的另带 `corrected: true`），片段前缀 `[OCR] ` / `[语音转写] `；
普通文本命中不多一个字段。合成数据，不读微信、不下载模型。
"""
from __future__ import annotations

import pytest

from agent_wechat import messages, retrieval, store
from test_mcp_round8 import ACCT, CHAT, _account_env, _call, _row, _seed

PLAIN_KEYS = {"msg_key", "chat_id", "when", "sender", "snippet"}


def _derive(row, kind, text, *, status="auto", engine="fake"):
    with store.open() as con:
        con.execute(
            "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
            " engine, status, created_at) VALUES (?,?,?,?,?,?,?,?,1)",
            (f"{row['msg_key']}|{kind}", row["msg_key"], ACCT, CHAT, kind, text, engine, status))
        con.commit()


def _image(lid, **kw):
    return _row(lid, "[图片]", msg_type=messages.TYPE_IMAGE, **kw)


def _voice(lid, **kw):
    return _row(lid, "[语音]", msg_type=messages.TYPE_VOICE, **kw)


def _search(query="发票金额", **kw):
    return _call("search_messages", {"query": query, "account": ACCT, **kw})


# ---------------------------------------------------------------- 仅 OCR / ASR 命中

@pytest.mark.parametrize("kind,make,label", [("ocr", _image, "OCR"), ("asr", _voice, "语音转写")])
def test_derived_only_hit_says_where_the_text_came_from(monkeypatch, kind, make, label):
    _account_env(monkeypatch)
    row = make(1)
    _seed([row])
    _derive(row, kind, "发票金额一百元")
    hit = _search()["hits"][0]
    assert hit["matched_in"] == kind
    assert hit["snippet"].startswith(f"[{label}] ") and "发票金额" in hit["snippet"]
    assert "corrected" not in hit
    assert not {"sources", "ranks"} & set(hit), "单路时仍省掉（来源由 matched_in 表达）"


def test_manually_corrected_text_is_told_apart_from_engine_output(monkeypatch):
    _account_env(monkeypatch)
    auto, fixed = _image(1), _image(2)
    _seed([auto, fixed])
    _derive(auto, "ocr", "发票金额一百元")
    _derive(fixed, "ocr", "发票金额二百元", status="edited")
    hits = {h["snippet"][:16]: h for h in _search()["hits"]}
    by_text = {("二百" if "二百" in h["snippet"] else "一百"): h for h in hits.values()}
    assert "corrected" not in by_text["一百"] and by_text["一百"]["snippet"].startswith("[OCR] ")
    assert by_text["二百"]["corrected"] is True
    assert by_text["二百"]["snippet"].startswith("[OCR·已人工校正] ")


def test_deleted_derived_text_is_not_returned(monkeypatch):
    _account_env(monkeypatch)
    row = _image(1)
    _seed([row])
    _derive(row, "ocr", "", status="deleted")
    assert _search()["hits"] == []


# ---------------------------------------------------------------- 普通文本不多字段

def test_plain_text_hits_carry_no_provenance_fields(monkeypatch):
    _account_env(monkeypatch)
    _seed([_row(i, f"发票金额{i}") for i in range(1, 4)])
    out = _search()
    assert all(set(h) == PLAIN_KEYS for h in out["hits"]), out["hits"]


# ---------------------------------------------------------------- 多路融合

def test_body_and_derived_on_one_message_keep_the_body_snippet_and_both_sources(monkeypatch):
    """正文关键词命中同时 OCR 也命中：片段取正文（真话），`sources` 如实说两路都有。"""
    _account_env(monkeypatch)
    both = _row(1, "发票金额已转", msg_type=messages.TYPE_TEXT)
    ocr_only = _image(2)
    _seed([both, ocr_only])
    _derive(both, "ocr", "发票金额一百")
    _derive(ocr_only, "ocr", "发票金额二百")
    hits = {h["snippet"][:3]: h for h in _search()["hits"]}
    assert len(hits) == 2
    body = next(h for h in hits.values() if not h["snippet"].startswith("["))
    ocr = next(h for h in hits.values() if h["snippet"].startswith("[OCR]"))
    assert body["sources"] == ["keyword", "derived"] and "matched_in" not in body
    assert ocr["sources"] == ["derived"] and ocr["matched_in"] == "ocr", (
        "两路以上时每条都带 sources：这条的片段来自 derived 一路")


def test_semantic_plus_derived_snippet_is_the_recognized_text_not_the_media_hint(monkeypatch):
    """语义一路带来的是消息正文（图片只有 `[图片]`）；派生一路命中时片段取识别文本并标 OCR。"""
    _account_env(monkeypatch)
    row = _image(1)
    _seed([row])
    _derive(row, "ocr", "爬山路线截图文字")
    sem = {"msg_key": row["msg_key"], "chat_id": CHAT, "ts": row["ts"], "sender": "张三",
           "is_self": False, "content": "[图片]", "media_hint": None, "distance": 0.1}
    monkeypatch.setattr(retrieval, "_semantic", lambda *a, **k: ([sem], [], {}))
    hit = retrieval.search_messages("爬山", account=ACCT, mode="hybrid")["hits"][0]
    assert hit["sources"] == ["semantic", "derived"]
    assert hit["matched_in"] == "ocr" and hit["snippet"].startswith("[OCR] 爬山路线")
    assert hit["distance"] == 0.1


def test_core_result_tags_derived_hits_for_cli_retrieve_too(monkeypatch):
    _account_env(monkeypatch)
    row = _voice(1)
    _seed([row])
    _derive(row, "asr", "发票金额三百")
    res = retrieval.search_messages("发票金额", account=ACCT, mode="hybrid")
    hit = res["hits"][0]
    assert (hit["sources"], hit["matched_in"]) == (["derived"], "asr")
    assert hit["snippet"].startswith("[语音转写] ")


# ---------------------------------------------------------------- 隐私遮盖保持

def test_recognized_text_is_masked_like_any_snippet(monkeypatch):
    _account_env(monkeypatch)
    filler = "无关" * 60
    ocr, edited = _image(1), _image(2)
    _seed([ocr, edited])
    secret = "wxid_abc123def456 电话13800138000 群12345678@chatroom"
    _derive(ocr, "ocr", filler + "发票金额" + secret + filler)
    _derive(edited, "ocr", "发票金额" + secret, status="edited")
    out = _search()
    assert len(out["hits"]) == 2
    for h in out["hits"]:
        for leak in ("wxid_abc123def456", "13800138000", "12345678@chatroom"):
            assert leak not in h["snippet"], h["snippet"]
        assert retrieval.MASK in h["snippet"]


def test_custom_wechat_id_inside_recognized_text_is_masked(monkeypatch):
    _account_env(monkeypatch)
    row = _image(1)
    _seed([row])
    with store.open() as con:
        con.execute("INSERT INTO display_names(account, chat_id, member_key, display_name)"
                    " VALUES (?,?,?,?)", (ACCT, CHAT, "zhangsan88", "张三"))
        con.commit()
    _derive(row, "ocr", "发票金额 联系 zhangsan88 确认")
    snippet = _search()["hits"][0]["snippet"]
    assert "zhangsan88" not in snippet and retrieval.MASK in snippet


# ---------------------------------------------------------------- 窗口语义也适用于派生一路

def test_derived_route_reports_its_window_edge():
    rows = [_image(i + 1) for i in range(101)]
    _seed(rows)
    for r in rows:
        _derive(r, "ocr", "发票金额")
    res = retrieval.search_messages("发票金额", account=ACCT, mode="hybrid", limit=100)
    assert res["total"] == 100 and res["truncated"] is True and res["window_exhausted"] is True
    assert all(h["matched_in"] == "ocr" for h in res["hits"])
