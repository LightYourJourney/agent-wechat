"""三条回填命令（`appmsg rebuild` / `extras rebuild` / `media rebuild-refs`）遇到读不了的分片：
已解出的引用回指不被清空，降级照常报到 stderr、退出码仍是 0。合成加密树，不碰真实数据目录。
"""
from __future__ import annotations

import os

import pytest

from agent_wechat import keys, messages, private, store, usecases
from test_reader_export_pipeline import PW, build_shard, enc_db

ACCT = "acct_ab12"
QUOTER_CHAT = "aaa"
TARGET_CHAT = "bbb"
_SKIPPED = "message/message_1.db"

_QUOTE = ('<msg><appmsg><title>同意</title><type>57</type><refermsg>'
          '<content>明天开会</content><svrid>1001</svrid></refermsg></appmsg></msg>')
_QUOTER = messages.row_key(ACCT, messages.chat_md5(QUOTER_CHAT),
                           "message_0.db", 2, 1002)
_TARGET = messages.row_key(ACCT, messages.chat_md5(TARGET_CHAT),
                           "message_1.db", 1, 1001)


def _wx_meta(wx, chats):
    ds = wx / ACCT / "db_storage"
    enc_db(ds / "session" / "session.db", {
        "SessionTable": ("CREATE TABLE SessionTable (username TEXT)",
                         [(c,) for c in chats])})
    enc_db(ds / "contact" / "contact.db", {
        "name2id": ("CREATE TABLE name2id (username TEXT)", [(c,) for c in chats]),
        "contact": ("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
                    "nick_name TEXT, delete_flag INTEGER)",
                    [(c, None, c, None, None) for c in chats]),
        "chat_room": ("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, "
                      "owner TEXT, ext_buffer BLOB)", [])})


def _write_tree(tmp_path, monkeypatch, *, target_shard=True, extra_target=None,
                corrupt_1=False, include_0=True):
    """合成树：message_0 放引用者（server_id 1002），message_1 放被引用原文（server_id 1001）。

    extra_target=(shard_name, local_id, ts) 可在另一个分片里放同一 server_id 的原文。
    """
    wx = tmp_path / "xwechat_files"
    _wx_meta(wx, [QUOTER_CHAT, TARGET_CHAT])
    shard_dir = wx / ACCT / "db_storage" / "message"
    if not target_shard:
        (shard_dir / "message_1.db").unlink(missing_ok=True)
    if include_0:
        build_shard(wx, ACCT, "message_0.db", {QUOTER_CHAT: [
            (2, messages.TYPE_APPMSG, 1, 1002, _QUOTE, 0, None, 1002)]}, [QUOTER_CHAT])
    if target_shard:
        build_shard(wx, ACCT, "message_1.db", {TARGET_CHAT: [
            (1, 1, 1, 1001, "被引用的原文", 0, None, 1001)]}, [TARGET_CHAT])
    if extra_target:
        shard, lid, ts = extra_target
        build_shard(wx, ACCT, shard, {TARGET_CHAT: [
            (lid, 1, 1, ts, "被引用的原文", 0, None, 1001)]}, [TARGET_CHAT])
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    keys.save_cached_hex(private.bare_wxid(ACCT), PW.encode().hex())
    if corrupt_1:
        (wx / ACCT / "db_storage" / "message" / "message_1.db").write_bytes(
            os.urandom(8192))
    return wx


def _ref() -> str | None:
    with store.open() as con:
        return store.msg_parts_by_keys(con, [_QUOTER])[_QUOTER][2]


# ---------------------------------------------------------------- 1. 回指不被清空

def test_a_skipped_shard_does_not_clear_refs_resolved_by_an_earlier_run(
        tmp_path, monkeypatch):
    """修前：阶段 2 对整表 `SET ref_msg_key = (SELECT … FROM sid_map)`，被跳过分片里的
    server_id 进不了 sid_map，上一轮已解出的回指被清成 NULL。"""
    _write_tree(tmp_path, monkeypatch)
    assert usecases.appmsg_rebuild_parts(account=ACCT)["resolved"] == 1
    assert _ref() == _TARGET

    _write_tree(tmp_path, monkeypatch, corrupt_1=True)
    res = usecases.appmsg_rebuild_parts(account=ACCT)
    assert _ref() == _TARGET, "被跳过的分片里的引用目标不该被当成「不存在」"
    assert res["resolved"] == 1 and res["unresolved"] == 0


def test_a_complete_scan_still_clears_a_ref_whose_target_is_gone(tmp_path, monkeypatch):
    """对照：所有分片都读到了、目标确实不在了——仍按原口径清成 NULL（快照语义不变）。"""
    _write_tree(tmp_path, monkeypatch)
    usecases.appmsg_rebuild_parts(account=ACCT)
    _write_tree(tmp_path, monkeypatch, target_shard=False)
    res = usecases.appmsg_rebuild_parts(account=ACCT)
    assert _ref() is None
    assert res["resolved"] == 0 and res["unresolved"] == 1


def test_a_skipped_shard_still_lets_readable_shards_refresh_refs(tmp_path, monkeypatch):
    """有分片被跳过时，读得到的目标照常改写（不是「只填原为 NULL 的行」）。"""
    _write_tree(tmp_path, monkeypatch)
    usecases.appmsg_rebuild_parts(account=ACCT)
    moved = messages.row_key(ACCT, messages.chat_md5(TARGET_CHAT),
                             "message_2.db", 7, 2001)
    _write_tree(tmp_path, monkeypatch, target_shard=True, corrupt_1=True,
                extra_target=("message_2.db", 7, 2001))
    # message_1 损坏被跳过，message_2 里的同号 server_id 改写回指
    usecases.appmsg_rebuild_parts(account=ACCT)
    assert _ref() == moved


# ---------------------------------------------------------------- 2. 降级要报出来

_REBUILDS = {
    "appmsg": usecases.appmsg_rebuild_parts,
    "extras": usecases.msgextra_rebuild,
    "refs": usecases.media_rebuild_refs,
}


def _degraded_tree(tmp_path, monkeypatch, *, corrupt: bool):
    """健康分片 message_0 + （可选）损坏分片 message_1。"""
    wx = tmp_path / "xwechat_files"
    _wx_meta(wx, [QUOTER_CHAT, TARGET_CHAT])
    build_shard(wx, ACCT, "message_0.db", {QUOTER_CHAT: [
        (1, 1, 1, 100, "你好", 0, None, 1)]}, [QUOTER_CHAT])
    if corrupt:
        build_shard(wx, ACCT, "message_1.db", {TARGET_CHAT: [
            (1, 1, 1, 101, "原文", 0, None, 2)]}, [TARGET_CHAT])
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    keys.save_cached_hex(private.bare_wxid(ACCT), PW.encode().hex())
    if corrupt:
        (wx / ACCT / "db_storage" / "message" / "message_1.db").write_bytes(
            os.urandom(8192))
    return wx


@pytest.mark.parametrize("name", list(_REBUILDS))
def test_rebuild_usecases_hand_out_the_skipped_shard_degradation(
        tmp_path, monkeypatch, name):
    _degraded_tree(tmp_path, monkeypatch, corrupt=True)
    seen: list = []
    _REBUILDS[name](account=ACCT, on_degraded=seen.append)
    assert len(seen) == 1, seen
    shards = [d for d in seen[0] if d.capability == "message_shard"]
    assert len(shards) == 1 and _SKIPPED in shards[0].effect, seen[0]


@pytest.mark.parametrize("name", list(_REBUILDS))
def test_rebuild_usecases_stay_quiet_when_nothing_degraded(tmp_path, monkeypatch, name):
    _degraded_tree(tmp_path, monkeypatch, corrupt=False)
    seen: list = []
    _REBUILDS[name](account=ACCT, on_degraded=seen.append)
    assert seen == []


@pytest.mark.parametrize("argv", [
    ["appmsg", "rebuild"], ["extras", "rebuild"], ["media", "rebuild-refs"]])
def test_rebuild_cli_prints_the_skipped_shard_on_stderr_and_exits_0(
        tmp_path, monkeypatch, capsys, argv):
    """修前：降级只记在 reader 上，三条命令照样只印「完成：…」，用户不知道少读了一个库。"""
    from agent_wechat import cli
    _degraded_tree(tmp_path, monkeypatch, corrupt=True)
    with pytest.raises(SystemExit) as ei:
        cli.main([*argv, "--account", ACCT])
    assert ei.value.code == 0
    cap = capsys.readouterr()
    assert "完成：" in cap.out
    assert f"{_SKIPPED} 读不出来" in cap.err
    assert _SKIPPED not in cap.out
