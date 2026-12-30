"""Phase 06：本地派生文本（OCR/ASR）的摄取、编辑、删除与 purge 生命周期。

引擎用假实现（真实 tesseract 另有一条 skipif 冒烟）；不联网、不下载模型。
"""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import pathlib

import pytest

from agent_wechat import (derived, errors, exclusions, media, messages, private, retention,
                          retrieval, store)
from agent_wechat.scope import ReadScope
from helpers import acct_root, disk_free

ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_friend01"
T0 = 1700000000


class FakeOcr:
    name = "fake-ocr"

    def __init__(self, text="识别出的文字", quality=0.9):
        self.text, self.quality, self.calls = text, quality, []

    def available(self):
        return True

    def version(self):
        return "1.0"

    def extract(self, path):
        self.calls.append(path)
        return self.text, self.quality


class FakeAsr(FakeOcr):
    name = "fake-asr"

    def __init__(self, text="转写出的语音", quality=None):
        super().__init__(text, quality)


def _row(lid: int, msg_type: int, content: str | None):
    return messages.make_row(
        account=ACCT, chat_md5=hashlib.md5(CHAT.encode()).hexdigest(), chat_id=CHAT,
        shard="message_0.db", local_id=lid, ts=T0 + lid, msg_type=msg_type,
        sender_id="wxid_other", sender_name=None, is_self=0, content=content,
        media_hint=None)


def _env(tmp_path, monkeypatch, *, export_image=True, export_voice=True):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "home")
    monkeypatch.setattr(private, "launch_agents_dir", lambda: tmp_path / "LaunchAgents")
    out = tmp_path / "media"
    monkeypatch.setattr(media, "export_root", lambda: out)
    with store.open() as con:
        store.upsert_batch(con, [_row(1, messages.TYPE_IMAGE, "[图片]"),
                                 _row(2, messages.TYPE_VOICE, "[语音]")])
        store.upsert_media_refs(con, [
            (_row(1, 3, None)["msg_key"], "image", "f" * 32, None)])
        con.commit()
    md5 = hashlib.md5(CHAT.encode()).hexdigest()
    month = dt.datetime.fromtimestamp(T0 + 1, dt.timezone.utc).strftime("%Y-%m")
    if export_image:
        p = acct_root(out, ACCT) / md5 / "image" / month / f"{'f' * 32}.png"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    if export_voice:
        p = acct_root(out, ACCT) / md5 / "voice" / month / f"{T0 + 2}_2.wav"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"RIFF" + b"0" * 64)
    return out


def _keys():
    return _row(1, messages.TYPE_IMAGE, None)["msg_key"], _row(2, messages.TYPE_VOICE, None)["msg_key"]


# ---------------------------------------------------------------- 摄取

def test_ingest_records_engine_provenance_and_leaves_messages_untouched(
        tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    res = derived.ingest(ACCT, CHAT, ocr=FakeOcr(), asr=FakeAsr(), now=1000)
    assert res["counts"] == {"ocr": 1, "asr": 1}, res
    items = derived.list_derived(ACCT)["items"]
    img = next(i for i in items if i["kind"] == "ocr")
    assert img["engine"] == "fake-ocr" and img["engine_version"] == "1.0"
    assert img["status"] == "auto" and img["quality"] == 0.9
    voice = next(i for i in items if i["kind"] == "asr")
    assert voice["text"] == "转写出的语音"
    with store.open() as con:
        content = con.execute("SELECT content FROM messages WHERE msg_key=?",
                              (_keys()[0],)).fetchone()[0]
    assert content == "[图片]", "派生文本绝不能覆盖原始消息"


def test_unexported_media_and_missing_engines_are_reported_not_faked(
        tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch, export_image=False, export_voice=False)

    class NoEngine(FakeOcr):
        def available(self):
            return False

    res = derived.ingest(ACCT, CHAT, ocr=FakeOcr(), asr=FakeAsr())
    assert res["counts"] == {}
    assert res["skipped"].get("media_not_exported") == 2

    # 引擎检查在「文件存在」之后：没有文件时先报 media_not_exported 是对的。
    _env(tmp_path, monkeypatch, export_image=True, export_voice=True)
    res2 = derived.ingest(ACCT, CHAT, ocr=NoEngine(), asr=NoEngine())
    assert res2["skipped"].get("engine_unavailable") == 2
    assert res2["degraded"], "引擎缺失必须带 degraded 说明"


def test_size_duration_and_batch_limits(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    original = derived.MAX_FILE_BYTES
    monkeypatch.setattr(derived, "MAX_FILE_BYTES", 10)
    res = derived.ingest(ACCT, CHAT, ocr=FakeOcr(), asr=FakeAsr())
    assert res["skipped"].get("too_large") == 2

    monkeypatch.setattr(derived, "MAX_FILE_BYTES", original)
    monkeypatch.setattr(derived, "_probe_audio_seconds", lambda p: 10_000.0)
    res2 = derived.ingest(ACCT, CHAT, ocr=FakeOcr(), asr=FakeAsr())
    assert res2["skipped"].get("too_long") == 1 and res2["counts"].get("ocr") == 1

    monkeypatch.setattr(derived, "_probe_audio_seconds", lambda p: 1.0)
    res3 = derived.ingest(ACCT, CHAT, ocr=FakeOcr(), asr=FakeAsr(), limit=1)
    assert sum(res3["counts"].values()) == 1, "批量上限必须生效"


def test_concurrent_ingest_is_refused(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    private.ensure_home_dirs()
    holder = open(private.HOME_DIR / derived.LOCK_NAME, "a")
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(errors.DerivedBusy):
            derived.ingest(ACCT, CHAT, ocr=FakeOcr(), asr=FakeAsr())
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        holder.close()


# ---------------------------------------------------------------- 编辑 / 删除 / 搜索

def test_edit_updates_search_and_delete_leaves_a_tombstone(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    derived.ingest(ACCT, CHAT, ocr=FakeOcr("旧文字"), asr=FakeAsr())
    item = next(i for i in derived.list_derived(ACCT)["items"] if i["kind"] == "ocr")
    derived.edit_derived(item["derivation_id"], "新文字", now=2000)
    assert derived.search_derived("新文字", account=ACCT)["total"] == 1
    assert derived.search_derived("旧文字", account=ACCT)["total"] == 0
    assert derived.list_derived(ACCT)["items"][0]["status"] in ("edited", "auto")

    derived.delete_derived(item["derivation_id"], now=3000)
    assert derived.search_derived("新文字", account=ACCT)["total"] == 0
    # 普通重扫：已派生的行压根不进候选（也顺带避免覆盖纠正）
    derived.ingest(ACCT, CHAT, ocr=FakeOcr("旧文字"), asr=FakeAsr())
    assert derived.search_derived("旧文字", account=ACCT)["total"] == 0
    # force 重扫：墓碑挡在派生之前
    again = derived.ingest(ACCT, CHAT, ocr=FakeOcr("旧文字"), asr=FakeAsr(),
                           force=True)
    assert again["skipped"].get("deleted") == 1, "删除后重扫不得复活"
    assert again["skipped"].get("edited", 0) == 0
    row = derived.list_derived(ACCT, status="deleted")["items"][0]
    assert row["text"] == "", "删除必须清空正文"


def test_fts_query_is_a_substring_phrase_like_keyword_search(tmp_path, monkeypatch):
    """派生路与关键词路（search.py）同一语义：子串短语，不是 FTS 语法。

    此前原始串直接交给 MATCH：`world hello` 按 AND 命中、`hel*` 按前缀命中，
    同一查询在关键词路是 0 命中——融合检索里两路答案互相矛盾。
    """
    _env(tmp_path, monkeypatch)
    derived.ingest(ACCT, CHAT, ocr=FakeOcr("hello big world"), asr=FakeAsr())
    assert derived.search_derived("big world", account=ACCT)["total"] == 1
    assert derived.search_derived("world hello", account=ACCT)["total"] == 0
    assert derived.search_derived("hel*", account=ACCT)["total"] == 0
    assert derived.search_derived("a-b NOT x", account=ACCT)["total"] == 0


def test_short_query_falls_back_to_like(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    derived.ingest(ACCT, CHAT, ocr=FakeOcr("爬山"), asr=FakeAsr())
    assert derived.search_derived("爬山", account=ACCT)["total"] == 1


def test_hybrid_retrieval_fuses_derived_evidence(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    derived.ingest(ACCT, CHAT, ocr=FakeOcr("会议纪要截图"), asr=FakeAsr())
    hy = retrieval.search_messages("会议纪要", account=ACCT, mode="hybrid")
    hit = next(h for h in hy["hits"] if h["msg_key"] == _keys()[0])
    assert "derived" in hit["sources"]
    kw = retrieval.search_messages("会议纪要", account=ACCT, mode="keyword")
    assert all("derived" not in h["sources"] for h in kw["hits"]), \
        "keyword 模式保持既有语义（原消息 FTS）"


# ---------------------------------------------------------------- purge / 排除

def test_purge_removes_derived_rows_and_claims(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    derived.ingest(ACCT, CHAT, ocr=FakeOcr(), asr=FakeAsr())
    derived.add_claim(ACCT, "周末去爬山", evidence=[_keys()[0]])
    with store.open() as con:
        before = store.chat_row_counts(con, ACCT, CHAT)
        assert before["derived"] == 2 and before["claims"] == 1
        store.delete_chat(con, account=ACCT, chat_id=CHAT)
        con.commit()
        after = store.chat_row_counts(con, ACCT, CHAT)
    assert after["derived"] == 0 and after["claims"] == 0 and after["evidence"] == 0
    assert derived.list_derived(ACCT)["total"] == 0


def test_excluded_messages_are_never_derived(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    with store.open() as con:
        exclusions.add(con, [(_keys()[0], ACCT, hashlib.md5(CHAT.encode()).hexdigest())])
        con.commit()
    res = derived.ingest(ACCT, CHAT, ocr=FakeOcr(), asr=FakeAsr())
    assert res["skipped"].get("excluded") == 1
    assert res["counts"].get("asr") == 1


def test_purge_during_recognition_does_not_write_the_text_back(tmp_path, monkeypatch):
    """识别（单条最长 60s）期间会话被销毁：结果不许写回来。

    `derived ingest` 不登记任务，`purge --chat` 的闸门看不见它；调引擎之前那次
    `is_excluded` 早就过了。注入点：引擎被调用时另开连接写墓碑、删消息并提交——
    与 purge 的两段式落下的状态一致。
    """
    _env(tmp_path, monkeypatch)
    victim = _keys()[0]

    class PurgeMidway(FakeOcr):
        def extract(self, path):
            with store.open() as other:
                exclusions.add_from_messages(other, ACCT, CHAT)
                store.delete_chat(other, account=ACCT, chat_id=CHAT)
            return super().extract(path)

    res = derived.ingest(ACCT, CHAT, kinds=("ocr",), ocr=PurgeMidway("被删图片里的隐私文字"))
    assert res["counts"] == {} and res["skipped"].get("excluded") == 1, res
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM derived_text WHERE msg_key=?",
                           (victim,)).fetchone()[0] == 0, "被删图片的 OCR 正文写回来了"


# ---------------------------------------------------------------- 真实引擎冒烟

@pytest.mark.skipif(not derived.TesseractOcr().available(),
                    reason="本机没有 tesseract")
def test_real_tesseract_recognises_english_text(tmp_path):
    """本机真实 OCR 冒烟：画一张含英文的图，认出单词（不涉及中文语言包）。"""
    PIL = pytest.importorskip("PIL.Image")
    draw_mod = pytest.importorskip("PIL.ImageDraw")
    img = PIL.new("RGB", (420, 120), "white")
    draw_mod.Draw(img).text((10, 40), "HELLO WECHAT", fill="black")
    p = tmp_path / "shot.png"
    img.save(p)
    text, _quality = derived.TesseractOcr().extract(p)
    assert "HELLO" in text.upper()


def test_whisper_without_a_local_model_is_unavailable():
    eng = derived.WhisperCliAsr(model=pathlib.Path("/nonexistent/ggml-base.bin"))
    assert eng.available() is False


# ---------------------------------------------------------------- 复审补充

def test_edited_text_survives_a_force_reingest(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    derived.ingest(ACCT, CHAT, ocr=FakeOcr("原始识别"), asr=FakeAsr())
    img = next(i for i in derived.list_derived(ACCT)["items"] if i["kind"] == "ocr")
    derived.edit_derived(img["derivation_id"], "用户纠正过")
    res = derived.ingest(ACCT, CHAT, ocr=FakeOcr("新识别"), asr=FakeAsr(), force=True)
    assert res["skipped"].get("edited") == 1
    row = derived.get_derived(img["derivation_id"])
    assert row["text"] == "用户纠正过" and row["status"] == "edited", \
        "重扫不得覆盖用户纠正"


def test_repeated_ingest_advances_to_older_media(tmp_path, monkeypatch):
    out = _env(tmp_path, monkeypatch)
    # 补第二条更早的图片：已派生的行不再进候选，扫描必须能推进到它
    with store.open() as con:
        store.upsert_batch(con, [_row(3, messages.TYPE_IMAGE, "[图片2]")])
        store.upsert_media_refs(con, [
            (_row(3, messages.TYPE_IMAGE, None)["msg_key"], "image", "e" * 32, None)])
        con.commit()
    md5 = hashlib.md5(CHAT.encode()).hexdigest()
    month = dt.datetime.fromtimestamp(T0 + 3, dt.timezone.utc).strftime("%Y-%m")
    p = acct_root(out, ACCT) / md5 / "image" / month / f"{'e' * 32}.png"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)

    first = derived.ingest(ACCT, CHAT, kinds=("ocr",), ocr=FakeOcr(), limit=1)
    second = derived.ingest(ACCT, CHAT, kinds=("ocr",), ocr=FakeOcr(), limit=1)
    assert first["counts"] == {"ocr": 1} and second["counts"] == {"ocr": 1}
    assert derived.list_derived(ACCT, kind="ocr")["total"] == 2


def test_unexported_newer_media_do_not_starve_older_exported_ones(tmp_path, monkeypatch):
    """较新的媒体大多没导出时，扫描要能越过它们推进到更早那张已导出的图。

    此前候选只取最新的 `limit × 4` 条：没导出的媒体不会被标记，每一轮都占满名额，
    于是每一轮都卡在同一批上（实测连跑 3 轮都是 `media_not_exported: 200`）。
    """
    out = _env(tmp_path, monkeypatch, export_image=False, export_voice=False)
    with store.open() as con:
        store.upsert_batch(con, [_row(100 + i, messages.TYPE_IMAGE, "[图片]") for i in range(30)])
        store.upsert_batch(con, [_row(0, messages.TYPE_IMAGE, "[老图]")])
        store.upsert_media_refs(con, [
            (_row(0, messages.TYPE_IMAGE, None)["msg_key"], "image", "b" * 32, None)])
        con.commit()
    md5 = hashlib.md5(CHAT.encode()).hexdigest()
    month = dt.datetime.fromtimestamp(T0, dt.timezone.utc).strftime("%Y-%m")
    p = acct_root(out, ACCT) / md5 / "image" / month / f"{'b' * 32}.png"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)

    res = derived.ingest(ACCT, CHAT, kinds=("ocr",), ocr=FakeOcr(), limit=2)   # 一页 8 条
    assert res["counts"] == {"ocr": 1}, res


def test_force_reingest_rerecognises_rows_nobody_edited(tmp_path, monkeypatch):
    """`--force` 要重新识别**没编辑过**（auto）的行；此前遇到已存在的行一律按 exists 跳过。"""
    _env(tmp_path, monkeypatch)
    derived.ingest(ACCT, CHAT, kinds=("ocr",), ocr=FakeOcr("旧识别"))
    res = derived.ingest(ACCT, CHAT, kinds=("ocr",), ocr=FakeOcr("新识别"), force=True)
    assert res["counts"] == {"ocr": 1}, res
    img = next(i for i in derived.list_derived(ACCT)["items"] if i["kind"] == "ocr")
    assert img["text"] == "新识别"


def test_ingest_requires_an_explicit_chat_or_all(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    with pytest.raises(errors.DerivedInputError):
        derived.ingest(ACCT, ocr=FakeOcr(), asr=FakeAsr())
    assert derived.ingest(ACCT, allow_all=True, ocr=FakeOcr(),
                          asr=FakeAsr())["counts"] == {"ocr": 1, "asr": 1}


@pytest.mark.parametrize("free", [0, 4096])
def test_disk_low_stops_ingest(tmp_path, monkeypatch, free):
    _env(tmp_path, monkeypatch)
    disk_free(monkeypatch, free)
    with pytest.raises(errors.HomeUnavailable, match="磁盘可用空间不足"):
        derived.ingest(ACCT, CHAT, ocr=FakeOcr(), asr=FakeAsr())


def test_unknown_free_space_is_not_reported_as_disk_full(tmp_path, monkeypatch):
    """探测失败是「未知」：与 sync 同口径放行，不报「不足 50 MB」。"""
    _env(tmp_path, monkeypatch)
    disk_free(monkeypatch, None)
    assert derived.ingest(ACCT, CHAT, ocr=FakeOcr(), asr=FakeAsr())["counts"]


def test_derived_show_includes_engine_source_and_quality(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    derived.ingest(ACCT, CHAT, ocr=FakeOcr(quality=0.9), asr=FakeAsr())
    img = next(i for i in derived.list_derived(ACCT)["items"] if i["kind"] == "ocr")
    row = derived.get_derived(img["derivation_id"])
    assert row["quality"] == 0.9 and row["engine"] == "fake-ocr"
    assert str(row["source"]).endswith(".png")


def test_derived_hits_report_is_self(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch, export_image=False, export_voice=False)
    mine = messages.make_row(
        account=ACCT, chat_md5=hashlib.md5(CHAT.encode()).hexdigest(), chat_id=CHAT,
        shard="message_0.db", local_id=9, ts=T0 + 9, msg_type=messages.TYPE_IMAGE,
        sender_id=None, sender_name=None, is_self=1, content="[图片]", media_hint=None)
    with store.open() as con:
        store.upsert_batch(con, [mine])
        con.commit()
    # 直接种一条派生行，避免依赖引擎/媒体文件
    with store.open() as con:
        con.execute(
            "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind,"
            " text, engine, status, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (f"{mine['msg_key']}|ocr", mine["msg_key"], ACCT, CHAT, "ocr",
             "自己发的图", "fake", "auto", 1))
        con.commit()
    hit = derived.search_derived("自己发的图", account=ACCT)["hits"][0]
    assert hit["is_self"] is True


@pytest.mark.skipif(not derived.TesseractOcr().available(),
                    reason="本机没有 tesseract")
def test_end_to_end_ocr_ingest_search_and_jump(tmp_path, monkeypatch):
    """验收链：本机 PNG → 真实 OCR → 摄取 → hybrid 检索 → msg_key 跳回原消息。"""
    PIL = pytest.importorskip("PIL.Image")
    draw_mod = pytest.importorskip("PIL.ImageDraw")
    out = _env(tmp_path, monkeypatch, export_voice=False)
    img = PIL.new("RGB", (520, 140), "white")
    draw_mod.Draw(img).text((12, 50), "HELLO EVIDENCE", fill="black")
    md5 = hashlib.md5(CHAT.encode()).hexdigest()
    month = dt.datetime.fromtimestamp(T0 + 1, dt.timezone.utc).strftime("%Y-%m")
    p = acct_root(out, ACCT) / md5 / "image" / month / f"{'f' * 32}.png"
    p.parent.mkdir(parents=True, exist_ok=True)
    img.save(p)

    res = derived.ingest(ACCT, CHAT, kinds=("ocr",))
    assert res["counts"] == {"ocr": 1}, res
    row = derived.list_derived(ACCT, kind="ocr")["items"][0]
    assert "HELLO" in row["text"].upper()
    assert row["quality"] is not None

    hy = retrieval.search_messages("HELLO", account=ACCT, mode="hybrid")
    hit = next(h for h in hy["hits"] if h["msg_key"] == _keys()[0])
    assert "derived" in hit["sources"]
    ctx = retrieval.get_context(hit["msg_key"], account=ACCT, before=0, after=0)
    assert ctx["messages"][0]["content"] == "[图片]", "跳回的是原消息，不是派生文本"


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_chat_never_starts_account_wide_ingest(tmp_path, monkeypatch, blank):
    _env(tmp_path, monkeypatch)
    with pytest.raises(errors.DerivedInputError, match="--chat"):
        derived.ingest(ACCT, blank, ocr=FakeOcr(), asr=FakeAsr())
    assert derived.list_derived(ACCT)["total"] == 0


@pytest.mark.parametrize("legacy", [False, True])
def test_pending_purge_hides_derived_text_before_limit_and_blocks_edits(tmp_path, monkeypatch, legacy):
    _env(tmp_path, monkeypatch)
    derived.ingest(ACCT, CHAT, ocr=FakeOcr(), asr=FakeAsr(), now=100)
    key, other = _keys()
    with store.open() as con:
        con.execute("UPDATE derived_text SET created_at=200 WHERE msg_key=?", (key,))
        exclusions.add(con, [(messages.legacy_key(key) if legacy else key, ACCT, messages.md5_of(CHAT))])
    items = derived.list_derived(ACCT, limit=1)["items"]
    assert [i["msg_key"] for i in items] == [other]
    with pytest.raises(errors.DataNotFound):
        derived.get_derived(f"{key}|ocr")
    with pytest.raises(errors.DataNotFound):
        derived.edit_derived(f"{key}|ocr", "修正")


def test_ingest_probes_engine_once_per_batch(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)

    class CountingOcr(FakeOcr):
        probes = versions = 0

        def available(self):
            self.probes += 1
            return True

        def version(self):
            self.versions += 1
            return str(self.versions)

    engine = CountingOcr()
    res = derived.ingest(ACCT, CHAT, kinds=("ocr",), ocr=engine, asr=FakeAsr())
    assert res["counts"] == {"ocr": 1}
    assert engine.probes == engine.versions == 1
    assert derived.list_derived(ACCT)["items"][0]["engine_version"] == res["engines"]["ocr"]["version"]


@pytest.mark.parametrize("operation", ["edit", "delete"])
def test_derived_status_read_is_under_write_lock(tmp_path, monkeypatch, operation):
    import sqlite3
    _env(tmp_path, monkeypatch)
    derived.ingest(ACCT, CHAT, kinds=("ocr",), ocr=FakeOcr(), asr=FakeAsr())
    original = derived._get

    def read_and_try_write(con, derivation_id):
        row = original(con, derivation_id)
        other = sqlite3.connect(store.DB_PATH, timeout=0)
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")
        finally:
            other.close()
        return row

    monkeypatch.setattr(derived, "_get", read_and_try_write)
    did = f"{_keys()[0]}|ocr"
    if operation == "edit":
        assert derived.edit_derived(did, "纠正")["status"] == "edited"
    else:
        assert derived.delete_derived(did)["status"] == "deleted"


def test_ingest_refused_during_purge_leaves_no_lock_file(tmp_path, monkeypatch):
    """`derived.ingest` 先 claim 再拿文件锁：purge 期间被拒时不许在正被删的目录里留 derived.lock。"""
    import json, os, time
    from agent_wechat import tasks
    _env(tmp_path, monkeypatch)
    tasks.TASKS_FILE.write_text(json.dumps({"p": {
        "id": "p", "kind": "purge", "status": "running", "pid": os.getpid(),
        "started_at": int(time.time()), "updated_at": int(time.time())}}))
    with pytest.raises(errors.TaskBusy, match="正在销毁"):
        derived.ingest(ACCT, CHAT, ocr=FakeOcr(), asr=FakeAsr())
    assert not (private.HOME_DIR / derived.LOCK_NAME).exists()


def test_ingest_translates_sqlite_errors_to_project_errors(tmp_path, monkeypatch):
    """`database is locked` 等库侧失败必须翻成项目异常，不裸穿 core。"""
    import sqlite3
    _env(tmp_path, monkeypatch)

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(derived, "_candidates", locked)
    with pytest.raises(errors.IndexUnavailable, match="派生识别读写索引失败"):
        derived.ingest(ACCT, CHAT, kinds=("ocr",), ocr=FakeOcr(), asr=FakeAsr())


# ---------------------------------------------------------------- `--force` 轮着重做

def _many_images(tmp_path, monkeypatch, n: int) -> list[str]:
    """`n` 张已导出的图（local_id 从 100 起），返回它们的 msg_key。"""
    out = _env(tmp_path, monkeypatch, export_image=False, export_voice=False)
    md5 = hashlib.md5(CHAT.encode()).hexdigest()
    rows = [_row(100 + i, messages.TYPE_IMAGE, "[图片]") for i in range(n)]
    with store.open() as con:
        con.execute("DELETE FROM messages")
        store.upsert_batch(con, rows)
        store.upsert_media_refs(con, [(r["msg_key"], "image", f"{i:032x}", None)
                                      for i, r in enumerate(rows)])
    for i, r in enumerate(rows):
        month = dt.datetime.fromtimestamp(r["ts"], dt.timezone.utc).strftime("%Y-%m")
        p = acct_root(out, ACCT) / md5 / "image" / month / f"{i:032x}.png"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    return [r["msg_key"] for r in rows]


def _redone(since: int) -> set[str]:
    with store.open() as con:
        return {r[0] for r in con.execute(
            "SELECT msg_key FROM derived_text WHERE created_at >= ?", (since,))}


def test_force_ingest_works_through_the_backlog_oldest_first(tmp_path, monkeypatch):
    keys = _many_images(tmp_path, monkeypatch, 201)      # 200 张可重做 + 1 张用户改过的
    while derived.ingest(ACCT, CHAT, ocr=FakeOcr(), asr=FakeAsr(), now=1000)["counts"]:
        pass
    derived.edit_derived(f"{keys[0]}|ocr", "人工纠正")
    engine = FakeOcr(text="新结果")
    for round_no in range(4):
        derived.ingest(ACCT, CHAT, ocr=engine, asr=FakeAsr(), force=True, now=2000 + round_no)
    assert len(engine.calls) == len(set(engine.calls)) == 200, "每条恰好重做一次"
    assert _redone(2000) == set(keys[1:])
    assert derived.get_derived(f"{keys[0]}|ocr")["text"] == "人工纠正"


def test_force_ingest_takes_never_recognised_media_first(tmp_path, monkeypatch):
    keys = _many_images(tmp_path, monkeypatch, 3)
    derived.ingest(ACCT, CHAT, ocr=FakeOcr(), asr=FakeAsr(), limit=2, now=1000)
    derived.ingest(ACCT, CHAT, ocr=FakeOcr(text="新"), asr=FakeAsr(), force=True, limit=1,
                   now=2000)
    assert _redone(2000) == {keys[0]}, "最旧的那张从没识别过，排在已识别的前面"


def test_force_ingest_never_redoes_a_row_twice_in_one_run(tmp_path, monkeypatch):
    """本轮重做过的行识别时间变成现在、排到了后面的页里，翻到时要跳过。"""
    keys = _many_images(tmp_path, monkeypatch, 30)
    derived.ingest(ACCT, CHAT, ocr=FakeOcr(), asr=FakeAsr(), now=500)
    with store.open() as con:                   # 4 条最早识别、可重做；其余是用户改过的
        con.executemany("UPDATE derived_text SET created_at=100 WHERE msg_key=?",
                        [(k,) for k in keys[:4]])
        con.executemany("UPDATE derived_text SET status='edited' WHERE msg_key=?",
                        [(k,) for k in keys[4:]])
    engine = FakeOcr(text="新结果")
    res = derived.ingest(ACCT, CHAT, ocr=engine, asr=FakeAsr(), force=True, limit=5, now=2000)
    assert res["counts"] == {"ocr": 4} and len(engine.calls) == 4
    assert res["skipped"] == {"edited": 26}


# ---------------------------------------------------------------- 清单截断要说

def test_derived_listing_reports_the_real_total_under_every_filter(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    denied = "wxid_friend02"

    def insert(con, key: str, chat: str, kind: str, status: str):
        con.execute(
            "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
            " engine, status, created_at) VALUES (?,?,?,?,?,'t','e',?,1)",
            (f"{key}|{kind}", key, ACCT, chat, kind, status))

    def key(chat: str, lid: int) -> str:
        return messages.row_key(ACCT, hashlib.md5(chat.encode()).hexdigest(), "message_0.db",
                                lid, T0 + lid)

    with store.open() as con:
        for i in range(5):
            insert(con, key(CHAT, 10 + i), CHAT, "ocr", "auto")
        insert(con, key(CHAT, 20), CHAT, "asr", "auto")
        insert(con, key(CHAT, 21), CHAT, "ocr", "edited")
        insert(con, key(denied, 1), denied, "ocr", "auto")
        insert(con, key(CHAT, 30), CHAT, "ocr", "auto")
        exclusions.add(con, [(key(CHAT, 30), ACCT, hashlib.md5(CHAT.encode()).hexdigest())])

    def listed(**kw):
        res = derived.list_derived(ACCT, scope=ReadScope((denied,)), limit=2, **kw)
        return res["total"], len(res["items"]), res.get("truncated", False)

    assert listed() == (7, 2, True)                             # 拒读与墓碑不计
    assert listed(chat=CHAT, kind="ocr", status="auto") == (5, 2, True)
    assert listed(kind="asr") == (1, 1, False)
    assert "truncated" not in derived.list_derived(ACCT, scope=ReadScope((denied,)), kind="asr")


@pytest.mark.parametrize("query", ["发票抬头", "发票"], ids=["fts", "like"])
def test_derived_search_says_when_there_is_more(tmp_path, monkeypatch, query):
    """与 `derived list` 同一个记号：只看 `total` 的话，默认 20 条会被读成「一共 20 条」。"""
    _env(tmp_path, monkeypatch)
    with store.open() as con:
        rows = [_row(100 + i, messages.TYPE_IMAGE, "[图片]") for i in range(3)]
        store.upsert_batch(con, rows)
        con.executemany(
            "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text, engine,"
            " created_at) VALUES (?,?,?,?, 'ocr', '发票抬头', 'e', 1)",
            [(f"{r['msg_key']}|ocr", r["msg_key"], ACCT, CHAT) for r in rows])

    def found(limit):
        res = derived.search_derived(query, account=ACCT, limit=limit)
        assert res["total"] == len(res["hits"])
        return res["total"], res.get("truncated", False)

    assert [found(n) for n in (2, 3, 4)] == [(2, True), (3, False), (3, False)]


# ---------------------------------------------------------------- 撤回之后：搜不到，数据留着

@pytest.mark.parametrize("recalled_as", messages.SYSTEM_TYPES)
def test_text_recognised_from_a_recalled_message_is_hidden_but_kept(tmp_path, monkeypatch,
                                                                    recalled_as):
    """微信把撤回的那一行就地改成系统消息：此前识别出的文字检索与清单都不再给，按编号仍取得到、照样进备份。"""
    _env(tmp_path, monkeypatch)
    derived.ingest(ACCT, CHAT, ocr=FakeOcr(), asr=FakeAsr(), now=1000)
    img, voice = _keys()
    derived.edit_derived(f"{img}|ocr", "人工纠正过的字样")

    def visible():
        return (derived.search_derived("人工纠正过", account=ACCT)["total"],
                derived.search_derived("字样", account=ACCT)["total"],           # 1–2 字走逐行扫描
                len(retrieval.search_messages("人工纠正过", account=ACCT)["hits"]),
                [i["msg_key"] for i in derived.list_derived(ACCT)["items"]],
                derived.list_derived(ACCT)["total"], derived.list_derived(ACCT, kind="ocr")["total"])

    before = visible()
    assert before[:3] == (1, 1, 1) and set(before[3]) == {img, voice} and before[4:] == (2, 1)
    with store.open() as con:
        store.upsert_batch(con, [_row(1, recalled_as, "对方撤回了一条消息")])
        con.commit()
    assert visible() == (0, 0, 0, [voice], 1, 0)
    assert derived.get_derived(f"{img}|ocr")["text"] == "人工纠正过的字样"
    rep = retention.export_manual(tmp_path / "backup.json")
    assert rep.counts["derived_text"] == 1
