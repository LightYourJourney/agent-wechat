"""`get_message_media` 的按权重精确最优预算裁剪（合成索引与合成导出文件，不碰真实目录）。"""
from __future__ import annotations

import cProfile
import pathlib
import pstats

import pytest

from agent_wechat import artifacts, mcp_server, media, messages, private, store

ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_friend01"
TS0 = 1700000000


def _env(tmp_path, monkeypatch) -> tuple[pathlib.Path, str]:
    """建合成账号目录（账号解析需要）+ 隔离的 HOME/索引；返回 (out_root, chat_md5)。"""
    home = tmp_path / "home"
    wx = tmp_path / "wx"
    (wx / ACCT / "db_storage").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    with store.open():
        pass                         # `@_needs_index` 需要索引存在
    (home / "passphrase.json").write_text("{}", encoding="utf-8")   # 数据目录标记
    return home / "media", messages.chat_md5(CHAT)


def _seed_exported_images(tmp_path, monkeypatch, n: int) -> tuple[list[dict], pathlib.Path, str]:
    out_root, cm = _env(tmp_path, monkeypatch)
    rows, refs = [], []
    for i in range(n):
        ts = TS0 + i * 60
        file_key = f"{i + 1:032x}"
        row = messages.make_row(
            account=ACCT, chat_md5=cm, chat_id=CHAT, shard="message_0.db",
            local_id=i + 1, ts=ts, msg_type=messages.TYPE_IMAGE, sender_id=CHAT,
            sender_name=None, is_self=0, content=None, media_hint=None)
        rows.append(row)
        refs.append((row["msg_key"], "image", file_key, None))
        # 导出产物按账号分目录（ADR-0004）：写在账号根下才算「已导出」
        p = media.out_path(artifacts.account_root(out_root, ACCT), cm, "image", media.month_of(ts),
                           file_key, "jpg")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    with store.open() as con:
        store.upsert_batch(con, rows)
        store.upsert_media_refs(con, refs)
        con.commit()
    return rows, out_root, cm


def _head_calls(fn) -> tuple[int, object]:
    prog = cProfile.Profile()
    prog.enable()
    try:
        out = fn()
    finally:
        prog.disable()
    stats = pstats.Stats(prog).stats
    calls = sum(v[1] for k, v in stats.items()
                if k[2] == "head" and k[0].endswith("usecases/media.py"))
    return calls, out


def test_media_budget_exact_frontier_truncates_prefixes_and_limits_calls(tmp_path, monkeypatch):
    rows, _out_root, cm = _seed_exported_images(tmp_path, monkeypatch, 250)
    keys = [r["msg_key"] for r in rows]
    missing = [f"{ACCT}|{cm}|message_0.db|{100000 + i}|{TS0 + i}" for i in range(250)]
    all_keys = keys + missing
    calls, out = _head_calls(lambda: mcp_server.get_message_media(
        contact=CHAT, keys=",".join(all_keys), account=ACCT))
    # 两轴 Pareto 前沿扫描：判定次数 O(size0 + size1)，500 keys 极端负载实测约 460 次。
    assert calls <= 600
    assert out["truncated"] is True
    assert 1 <= len(out["messages"]) <= 250
    kept = out["messages"]
    # 保留的一定是输入前缀：每条消息的 msg_key 顺序与原顺序一致
    got_keys = [m["msg_key"] for m in kept]
    assert got_keys == [r["msg_key"] for r in rows][::-1][:len(kept)]
    got_u = out.get("unanswered", [])
    assert got_u == missing[:len(got_u)]
    if len(got_u) < len(missing):
        assert out["omitted_unanswered"] == len(missing) - len(got_u)
    else:
        assert "omitted_unanswered" not in out


def test_media_budget_small_payload_keeps_everything(tmp_path, monkeypatch):
    rows, _out_root, _cm = _seed_exported_images(tmp_path, monkeypatch, 1)
    out = mcp_server.get_message_media(contact=CHAT, account=ACCT)
    assert "messages" in out, out
    assert len(out["messages"]) == 1
    assert out["truncated"] is False
    assert out["messages"][0]["msg_key"] == rows[0]["msg_key"]


@pytest.mark.parametrize("n_unanswered", [0, 1, 2, 10, 300])
def test_media_budget_unanswered_prefix_and_omitted_count(tmp_path, monkeypatch, n_unanswered):
    rows, _out_root, _cm = _seed_exported_images(tmp_path, monkeypatch, 1)
    fake = ["u" * 90 + f"{i:010d}" for i in range(n_unanswered)]
    keys = [rows[0]["msg_key"], *fake]
    out = mcp_server.get_message_media(contact=CHAT, keys=",".join(keys), account=ACCT)
    if n_unanswered == 0:
        assert out.get("unanswered") == []
    else:
        got = out.get("unanswered", [])
        assert got == fake[:len(got)]
        if len(got) < n_unanswered:
            assert out["truncated"] is True
            assert out["omitted_unanswered"] == n_unanswered - len(got)
            assert "unanswered" in out.get("hint", "")
        else:
            assert "omitted_unanswered" not in out
