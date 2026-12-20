"""跨模块的合成用户全流程（Phase 08）：一条用例走完真实用户会做的每一步，逐步核对数据。

    导入 → 检索 → 获取上下文 → 媒体关联 → 人工编辑（OCR/ASR 校正、事实记忆）→ 切换账号
    → 再次导出 → 增量更新 → purge 重建预览（应列出人工记录）→ 手工备份 / 销毁 / 重导 / 恢复

**双账号、同一联系人**：账号 A、B 的微信目录里都有 `wxid_friend01`，且两边都聊过「预算」；
任何一步把 A 的数据（消息、媒体状态、人工记录）漏给 B（或反过来）都会在这里红。

走真实链路，不 mock 被测逻辑：合成的是**输入**（sqlcipher 加密的微信库——复用
`test_reader_export_pipeline` 的 `enc_db` / `build_shard`），其余都是生产代码：`export.run_export`
→ 索引 → `usecases.*` 检索与上下文 → `derived` 人工编辑 → `purge.plan` / `retention`。
只有三处是桩：OCR / ASR 引擎（本机没有 tesseract / whisper，用与 `test_derived` 同形的假引擎）、
微信进程探测（`account._run`，沿用 `test_account_switch.FakeWeChat`，这就是「切换账号」）、
`purge._run`（conftest 第五个闸：测试期不起 tmutil / lsof，预览不执行外部命令）。
"""
from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace

import pytest

from agent_wechat import (account, cli, derived, errors, export, keys, media, mcp_server,
                          private, purge, retention, store, usecases)
from helpers import acct_root
from test_account_switch import FakeWeChat
from test_derived import FakeAsr, FakeOcr
from test_reader_export_pipeline import PW, build_shard, enc_db, md5

A = "wxid_t_a1b2"                                   # 与 test_reader_export_pipeline / test_account_switch 同一批已登记的合成 id
B = "wxid_other2222_ab12"
SELF_A, SELF_B = "wxid_t", "wxid_other2222"
FRIEND = "wxid_friend01"
WANG1, WANG2 = "wxid_testmember01", "wxid_testmember02"        # 两个同名「小王」：歧义场景
T0 = 1700000000
IMG_MD5 = "a" * 32                                  # 两个账号里这张图的文件键相同
MONTH = "2023-11"                                   # T0 所在月（UTC 与本机 +08:00 都是 11 月）
CM = md5(FRIEND)

_CONTACT_DDL = ("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
                "nick_name TEXT, delete_flag INTEGER)")
_ROOM_DDL = ("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, "
             "owner TEXT, ext_buffer BLOB)")

# 账号 A 与 B 与 FRIEND 的往来（local_id, local_type, 发送者 Name2Id rowid, ts, 正文, ct, packed）。
# Name2Id 顺序 [FRIEND, SELF]：rowid 1 = 对方，2 = 本人。
_A_ROWS = [
    (1, 1, 1, T0 + 1, "你好，下周的项目预算怎么安排", 0),
    (2, 1, 2, T0 + 2, "预算先按去年的来", 0),
    (3, 3, 1, T0 + 3, "<msg><img md5=\"" + IMG_MD5 + "\"/></msg>", 0, IMG_MD5.encode()),
    (4, 34, 1, T0 + 4, "<msg><voicemsg voicelength=\"3000\"/></msg>", 0),
    (5, 1, 2, T0 + 5, "收到，周五前给你", 0),
]
_B_ROWS = [
    (1, 1, 1, T0 + 11, "B号里也聊过项目预算", 0),
    (2, 1, 2, T0 + 12, "乙号独有的暗号：蓝鲸", 0),
    (3, 3, 1, T0 + 13, "<msg><img md5=\"" + IMG_MD5 + "\"/></msg>", 0, IMG_MD5.encode()),
]


def _build_account(root, acct: str, self_id: str, rows: list[tuple], *, with_wangs: bool) -> None:
    ds = root / acct / "db_storage"
    contacts = [(FRIEND, None, "张三", "zs", None)]
    users = [FRIEND, self_id]
    msg_tables = {FRIEND: rows}
    if with_wangs:
        contacts += [(WANG1, None, "小王", "w1", None), (WANG2, None, "小王", "w2", None)]
        users += [WANG1, WANG2]
        msg_tables[WANG1] = [(1, 1, 3, T0 + 20, "小王甲的消息", 0)]
        msg_tables[WANG2] = [(1, 1, 4, T0 + 21, "小王乙的消息", 0)]
    enc_db(ds / "session" / "session.db", {
        "SessionTable": ("CREATE TABLE SessionTable (username TEXT)",
                         [(u,) for u in users])})
    enc_db(ds / "contact" / "contact.db", {
        "name2id": ("CREATE TABLE name2id (username TEXT)", [(u,) for u in users]),
        "contact": (_CONTACT_DDL, contacts),
        "chat_room": (_ROOM_DDL, [])})
    build_shard(root, acct, "message_0.db", msg_tables, users)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """两个账号的合成微信目录 + 隔离的数据目录；`wx.open` 决定「微信里当前登录的是谁」。"""
    root = tmp_path / "xwechat_files"
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    _build_account(root, A, SELF_A, _A_ROWS, with_wangs=True)
    _build_account(root, B, SELF_B, _B_ROWS, with_wangs=False)
    # A 的这张图在微信目录里还有本体（.dat）→ 未导出时是 exportable
    img_dir = root / A / "msg" / "attach" / CM / MONTH / "Img"
    img_dir.mkdir(parents=True)
    (img_dir / f"{IMG_MD5}.dat").write_bytes(b"x")
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(keys, "CACHE_FILE", home / "passphrase.json")
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    for self_id in (SELF_A, SELF_B):
        keys.save_cached_hex(self_id, PW.encode().hex())
    fake = FakeWeChat()
    fake.open = [A]
    monkeypatch.setattr(account, "_run", fake)
    return SimpleNamespace(root=root, home=home, out=home / "media", wechat=fake,
                           tmp=tmp_path)


def _switch_to(world, acct: str) -> None:
    """微信里切号：pid 与账号目录列表都不变，只是当前打开的账号换了（旧缓存拦不住的形态）。"""
    world.wechat.open = [acct]
    account.invalidate()


def _hits(res: dict) -> list[dict]:
    assert not isinstance(res, usecases.NeedConfirm), res
    return res["hits"]


def _count(acct: str) -> int:
    with store.open() as con:
        return con.execute("SELECT count(*) FROM messages WHERE account=?", (acct,)).fetchone()[0]


def _key_of(acct: str, local_id: int) -> str:
    with store.open() as con:
        return con.execute("SELECT msg_key FROM messages WHERE account=? AND chat_id=? "
                           "AND local_id=?", (acct, FRIEND, local_id)).fetchone()[0]


def test_full_user_journey_across_two_accounts(world, monkeypatch, capsys):
    # ───────── 1. 导入：两个账号各导一遍，行数 = 源库行数，互不串 ─────────
    n_a = export.run_export(A)
    n_b = export.run_export(B)
    assert (n_a, n_b) == (len(_A_ROWS) + 2, len(_B_ROWS)), "A 含两个「小王」各一条"
    assert (_count(A), _count(B)) == (n_a, n_b)
    with store.open() as con:      # 同一联系人同一 local_id 在两个账号里是两行，键不同
        keys_ = [r[0] for r in con.execute("SELECT msg_key FROM messages")]
    assert len(set(keys_)) == len(keys_) == n_a + n_b

    # ───────── 2. 检索：A 只见 A 的，B 只见 B 的；同词两边都有 ─────────
    hits_a = _hits(usecases.search_messages("预算", contact=FRIEND, account=A, mode="keyword"))
    hits_b = _hits(usecases.search_messages("预算", contact=FRIEND, account=B, mode="keyword"))
    assert len(hits_a) == 2 and len(hits_b) == 1
    assert {h["msg_key"] for h in hits_a}.isdisjoint({h["msg_key"] for h in hits_b})
    assert not _hits(usecases.search_messages("蓝鲸", contact=FRIEND, account=A, mode="keyword")), \
        "B 独有的暗号不得在 A 的检索里出现"
    assert len(_hits(usecases.search_messages("蓝鲸", contact=FRIEND, account=B,
                                               mode="keyword"))) == 1

    # ───────── 3. 获取上下文：命中前后各一条，按时间序，且都是 A 的消息 ─────────
    target = next(h for h in hits_a if "预算先按去年" in h["snippet"])
    ctx = usecases.message_context(target["msg_key"], contact=FRIEND, account=A, before=1, after=1)
    assert [m["content"] for m in ctx["messages"]][:1] == ["你好，下周的项目预算怎么安排"]
    assert len(ctx["messages"]) == 3 and ctx["messages"][1]["msg_key"] == target["msg_key"]
    assert all("乙号" not in m["content"] for m in ctx["messages"])
    with pytest.raises(errors.AgentWeChatError):                 # 拿 A 的键去 B 里读：不可见
        usecases.message_context(target["msg_key"], contact=FRIEND, account=B)

    # ───────── 4. 媒体关联：exportable → exported；另一账号不继承 ─────────
    img_a = _key_of(A, 3)
    img_b = _key_of(B, 3)
    st = usecases.message_media(FRIEND, keys=[img_a], out_dir=str(world.out), account=A)
    assert [s.status for s in st.states] == ["exportable"]
    art = acct_root(world.out, A) / CM / "image" / MONTH / f"{IMG_MD5}.jpg"
    art.parent.mkdir(parents=True)
    art.write_bytes(b"\xff\xd8\xff" + b"0" * 64 + b"\xff\xd9")   # 「已导出」的产物
    st = usecases.message_media(FRIEND, keys=[img_a], out_dir=str(world.out), account=A)
    assert [s.status for s in st.states] == ["exported"]
    st_b = usecases.message_media(FRIEND, keys=[img_b], out_dir=str(world.out), account=B)
    assert [s.status for s in st_b.states] == ["gone"], \
        "同一联系人、同一文件键：A 导出了不等于 B 导出了（产物按账号分目录）"

    # ───────── 5. 人工编辑：OCR/ASR 摄取 → 校正；事实记忆 ─────────
    voice = acct_root(world.out, A) / CM / "voice" / MONTH / f"{T0 + 4}_4.wav"
    voice.parent.mkdir(parents=True)
    voice.write_bytes(b"RIFF" + b"0" * 64)
    res = derived.ingest(A, FRIEND, ocr=FakeOcr("发票金额 九千"), asr=FakeAsr("明天开会"),
                         out_root=world.out)
    assert res["counts"].get("ocr") == 1 and res["counts"].get("asr") == 1, res["counts"]
    listed = derived.list_derived(A, kind="ocr")
    assert listed["total"] == 1 and listed["items"][0]["msg_key"] == img_a
    did = listed["items"][0]["derivation_id"]
    derived.edit_derived(did, "发票金额 九千八百")                   # 人工校正机器识别
    assert derived.get_derived(did)["status"] == "edited"
    hits = _hits(usecases.search_messages("九千八百", contact=FRIEND, account=A))
    assert [h["msg_key"] for h in hits] == [img_a] and hits[0].get("matched_in") == "ocr"
    assert not _hits(usecases.search_messages("九千八百", contact=FRIEND, account=B)), \
        "A 的人工校正不得出现在 B 的检索里"
    claim = derived.add_claim(A, "张三要求周五前给预算", evidence=[_key_of(A, 1)],
                              chat_id=FRIEND)
    derived.set_claim_status(claim["claim_id"], "confirmed")
    claim_b = derived.add_claim(B, "B 号的另一条事实", evidence=[_key_of(B, 1)], chat_id=FRIEND)

    # ───────── 6. 切换账号：默认账号跟着微信走，人工数据不跟着串 ─────────
    assert account.resolve_account(None) == A
    _switch_to(world, B)
    assert account.resolve_account(None) == B
    default_hits = _hits(usecases.search_messages("预算", contact=FRIEND, mode="keyword"))
    assert [h["msg_key"] for h in default_hits] == [hits_b[0]["msg_key"]], "默认账号 = 切换后的 B"
    assert [c["claim_id"] for c in derived.list_claims(B)["items"]] == [claim_b["claim_id"]]
    assert [c["claim_id"] for c in derived.list_claims(A)["items"]] == [claim["claim_id"]]
    _switch_to(world, A)

    # ───────── 7. 再次导出：幂等，人工数据与媒体状态都不动 ─────────
    assert export.run_export(A) == 0 and export.run_export(B) == 0
    assert (_count(A), _count(B)) == (n_a, n_b)
    assert derived.get_derived(did)["text"] == "发票金额 九千八百"
    assert derived.get_claim(claim["claim_id"])["status"] == "confirmed"

    # ───────── 8. 增量更新：新消息只补新行，旧键不变，人工记录仍挂在原消息上 ─────────
    _build_account(world.root, A, SELF_A,
                   _A_ROWS + [(6, 1, 1, T0 + 6, "补充：预算上限九十万", 0)], with_wangs=True)
    assert export.run_export(A) == 1
    assert _count(A) == n_a + 1 and _count(B) == n_b
    assert _key_of(A, 3) == img_a, "增量不得改写既有消息的键（人工记录靠它挂接）"
    assert len(_hits(usecases.search_messages("预算", contact=FRIEND, account=A,
                                               mode="keyword"))) == 3
    assert derived.get_derived(did)["msg_key"] == img_a

    # ───────── 9. purge 重建预览：必须如实列出这些不可重建的人工记录，且不动任何东西 ─────────
    monkeypatch.setattr(purge, "_run", lambda *a, **k: SimpleNamespace(
        returncode=1, stdout="", stderr=""))        # 预览不执行外部命令；万一调了也只得到「无」
    db_state = (store.DB_PATH.stat().st_size, store.DB_PATH.stat().st_mtime_ns)
    plan = purge.plan(frozenset({"index"}))
    inv = plan.manual
    assert inv is not None and inv.present and not inv.unknown
    assert inv.counts["claim_confirmed"] == 1 and inv.counts["claim_candidate"] == 1
    lines = "\n".join(retention.loss_lines(inv))
    assert "已确认的事实主张：1 条" in lines and "候选事实主张（未确认）：1 条" in lines
    assert "manual export" in lines, "预览要告诉用户销毁前怎么备份"
    with pytest.raises(SystemExit) as ei:                         # CLI 预览（不带 --yes）同样列出
        cli.main(["purge", "--index"])
    assert ei.value.code == 0
    preview = capsys.readouterr().out
    assert "已确认的事实主张" in preview and store.DB_PATH.exists()
    assert (store.DB_PATH.stat().st_size, store.DB_PATH.stat().st_mtime_ns) == db_state, \
        "预览只读：不得改动索引库"

    # ───────── 10. 数据一致性：备份 → 销毁索引 → 重导 → 恢复，人工数据逐项还原 ─────────
    backup = world.tmp / "manual-backup.json"                     # 放在数据目录之外
    rep = retention.export_manual(backup)
    assert rep.counts["fact_claim"] == 2 and rep.counts["derived_text"] >= 1
    assert retention.load_backup(backup).sha256 == rep.sha256
    claims_before = {c["claim_id"]: (c["status"], c["claim"])
                     for acct in (A, B) for c in derived.list_claims(acct)["items"]}
    purge.execute(purge.plan(frozenset({"index"})))
    assert not store.DB_PATH.exists(), "销毁后索引没了——人工记录随之消失（这正是预览要警告的）"
    assert export.run_export(A) == n_a + 1 and export.run_export(B) == n_b   # 消息从微信重导
    assert derived.list_claims(A)["items"] == [], "重导只恢复消息，恢复不了人工记录"
    imp = retention.import_manual(backup)
    assert imp.tables["fact_claim"]["inserted"] == 2
    claims_after = {c["claim_id"]: (c["status"], c["claim"])
                    for acct in (A, B) for c in derived.list_claims(acct)["items"]}
    assert claims_after == claims_before
    assert derived.get_derived(did)["text"] == "发票金额 九千八百"
    assert derived.get_derived(did)["status"] == "edited"
    again = retention.import_manual(backup)                       # 重复导入安全（幂等）
    assert again.tables["fact_claim"].get("inserted", 0) == 0
    hits = _hits(usecases.search_messages("九千八百", contact=FRIEND, account=A))
    assert [h["msg_key"] for h in hits] == [img_a], "恢复后人工校正的文字重新可检索"
    assert derived.get_claim(claim["claim_id"])["evidence"][0]["msg_key"] == _key_of(A, 1)
