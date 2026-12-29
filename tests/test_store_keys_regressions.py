"""第三轮审查在 store / exclusions / bootstrap / keys / private 上确认的修复，每条一个修前会红的用例。"""
from __future__ import annotations

import json
import sqlite3
import stat
import threading
import time

import pytest

from agent_wechat import bootstrap, errors, exclusions, keys, messages, private, store

_REAL = "wxid_abc123def456"
_MD5 = messages.chat_md5(_REAL)


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "home")
    c = store.connect(tmp_path / "index.db")
    yield c
    c.close()


def _row(local_id: int = 1, account: str = "acct"):
    return messages.make_row(account=account, chat_md5=_MD5, chat_id=_REAL,
                             shard="message_0.db", local_id=local_id, ts=local_id, msg_type=1,
                             sender_id=None, sender_name=None, is_self=0, content="x",
                             media_hint=None)


# ---------- 1. accounts_holding_chat：孤儿向量一支接不到扩展就跳过 ----------

def test_accounts_holding_chat_skips_vec_branch_when_extension_not_loaded(con, monkeypatch):
    """`has_table(vec_messages)` 为真而连接没加载 sqlite-vec 时，`_vec_exec` 抛 `PurgeRefused`。
    修前这支只接 `sqlite3.Error` / `IndexUnavailable`，`PurgeRefused` 穿出去，装了向量索引的
    机器上 `purge --chat` 在解析目标时就失败；修后跳过孤儿向量这一支、其它来源照常。"""
    store.upsert_batch(con, [_row()])
    monkeypatch.setattr(store, "has_table", lambda c, name: True)

    def _refuse(c, sql, args=()):
        raise errors.PurgeRefused("无法访问向量表 vec_messages：no such module: vec0")
    monkeypatch.setattr(store, "_vec_exec", _refuse)
    assert store.accounts_holding_chat(con, _REAL) == ["acct"]


# ---------- 2. fts_bulk：+1 只对应一次 -1 ----------

def test_fts_bulk_counter_stays_zero_when_body_raises_on_nonempty_table(con):
    """消息表非空时 `fts_bulk_begin` 返回 False：先减一次再 `yield False`，with 体抛异常又被外层
    `except BaseException` 减一次，`_bulk_active` 变 -1。修后恒为 0。"""
    store.upsert_batch(con, [_row()])
    with pytest.raises(RuntimeError):
        with store.fts_bulk(con):
            raise RuntimeError("boom")
    assert store._bulk_active == 0


def test_fts_bulk_counter_zero_on_normal_and_disabled_paths(con):
    """正常路径（空表进入批量）与 `enabled=False` 路径结束后计数也为 0。"""
    with store.fts_bulk(con) as entered:
        assert entered is True
        assert store._bulk_active == 1
    assert store._bulk_active == 0
    with store.fts_bulk(con, enabled=False) as entered:
        assert entered is False
    assert store._bulk_active == 0
    store.upsert_batch(con, [_row()])
    with store.fts_bulk(con) as entered:      # 非空：不进入，也不泄漏
        assert entered is False
    assert store._bulk_active == 0


# ---------- 3. 四个 upsert：排除库读失败翻成 IndexUnavailable ----------

def _boom(con_, keys_):
    raise sqlite3.OperationalError("database is locked")


@pytest.mark.parametrize("call", [
    lambda c: store.upsert_batch(c, [_row()]),
    lambda c: store.upsert_media_refs(c, [("k1", "image", "aa" * 16, None)]),
    lambda c: store.upsert_extras(c, [("k1", 48, b"x")]),
    lambda c: store.upsert_msg_parts(c, [("k1", 1, None, None, b"x")]),
], ids=["batch", "media_refs", "extras", "msg_parts"])
def test_upsert_filter_excluded_failure_is_index_unavailable(con, monkeypatch, call):
    """`_filter_excluded` 的读在 try 之外：排除库读失败时裸 `sqlite3.OperationalError` 穿出 core。
    修后与写入段同一出口，翻成 `IndexUnavailable`。"""
    monkeypatch.setattr(store, "_filter_excluded", _boom)
    with pytest.raises(errors.IndexUnavailable):
        call(con)


# ---------- 4. _resolve_short_key：只对「旁表不在」继续 ----------

def test_resolve_short_key_locked_is_not_swallowed_as_missing_table(con, monkeypatch):
    """`except sqlite3.OperationalError: continue` 把 `database is locked` 也当成旁表不在，
    答成「找不到」。修后只对 no such table / unknown database 继续，其余翻成 IndexUnavailable。"""
    real = con

    class _Con:
        def execute(self, sql, args=()):
            if "FROM msg_parts" in sql:
                raise sqlite3.OperationalError("database is locked")
            return real.execute(sql, args)
    with pytest.raises(errors.IndexUnavailable):
        store._resolve_short_key(_Con(), "acct", "k", "a" * 8, 1, 1)


def test_resolve_short_key_missing_sidecar_table_still_continues(con, monkeypatch):
    """旁表不在（`exclusions.excluded` 没挂上）仍按「找不到」原样返回 key——不能因收紧而回归。"""
    real = con

    class _Con:
        def execute(self, sql, args=()):
            if "exclusions.excluded" in sql:
                raise sqlite3.OperationalError("no such table: exclusions.excluded")
            return real.execute(sql, args)
    assert store._resolve_short_key(_Con(), "acct", "k", "a" * 8, 1, 1) == "k"


# ---------- 5. save_audit_cursors：失败要 rollback ----------

def test_save_audit_cursors_failure_rolls_back(con, monkeypatch):
    """executemany 已开出隐式事务、commit 失败后没有 `rollback()`：连接停在事务里，后面的写
    都跟着这个半开事务走（`reset_export_watermark` 有这一句，本函数漏了）。修后 `in_transaction` 为假。"""
    real = con

    class _Con:
        in_transaction = property(lambda self: real.in_transaction)

        def executemany(self, *a, **kw):
            return real.executemany(*a, **kw)

        def commit(self):
            raise sqlite3.OperationalError("disk I/O error")

        def rollback(self):
            real.rollback()
    with pytest.raises(errors.IndexUnavailable):
        store.save_audit_cursors(_Con(), "acct", {("message_0.db", _MD5): 5})
    assert real.in_transaction is False


# ---------- 7. bootstrap.capture_passphrase_lldb：timeout 校验先于建临时文件 ----------

def test_capture_nonpositive_timeout_leaves_no_lldb_script(tmp_path, monkeypatch):
    """`timeout <= 0` 的校验原在 `mkstemp` 写完 lldb 脚本之后：抛错时脚本文件没人清理。
    修后校验在建文件之前，临时目录里一个 .lldb 都不留。（桩法同 test_bootstrap：不起真 lldb。）"""
    from types import SimpleNamespace

    def _boom(*a, **k):
        raise AssertionError("不得启动子进程")
    monkeypatch.setattr(bootstrap, "subprocess", SimpleNamespace(Popen=_boom, run=_boom))
    monkeypatch.setattr(bootstrap, "shutil", SimpleNamespace(which=lambda name: "/usr/bin/lldb"))
    monkeypatch.setattr(bootstrap.account, "wechat_pids", lambda: (4242,))
    monkeypatch.setattr(bootstrap.tempfile, "tempdir", str(tmp_path))
    with pytest.raises(errors.CaptureError, match="timeout 必须为正整数"):
        bootstrap.capture_passphrase_lldb(0)
    assert list(tmp_path.glob("*.lldb")) == []


# ---------- 8. keys.save_cached_hex：跨进程锁 + 损坏文件另存 ----------

def test_save_cached_hex_concurrent_different_accounts_keep_both(monkeypatch):
    """读整份 → 改 → 整份写没有锁时，两个并发 bootstrap（不同账号）会各读各的、后写盖先写，
    丢一个账号。这里把 `_load_cache` 读完后让出一会儿，放大窗口；修后锁内重读，两条都在。"""
    real_load = keys._load_cache

    def slow_load():
        c = real_load()
        time.sleep(0.2)
        return c
    monkeypatch.setattr(keys, "_load_cache", slow_load)
    ts = [threading.Thread(target=keys.save_cached_hex, args=(b, h * 64))
          for b, h in (("wxid_a", "a"), ("wxid_b", "b"))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    monkeypatch.setattr(keys, "_load_cache", real_load)
    assert keys.load_cached_hex("wxid_a") == "a" * 64
    assert keys.load_cached_hex("wxid_b") == "b" * 64


def test_save_cached_hex_preserves_corrupt_cache_as_dot_corrupt():
    """损坏的缓存被 `_load_cache` 当空缓存，随后整份覆盖会静默丢掉其它账号。修后覆盖前先把
    原文件另存为 `passphrase.json.corrupt`（0600，覆盖旧的）。"""
    keys.CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    keys.CACHE_FILE.write_text('{"accounts": {"wxid_old": {"passphrase_hex": "' + "c" * 64)  # 截断
    keys.save_cached_hex("wxid_new", "d" * 64)
    saved = keys.CACHE_FILE.with_name(keys.CACHE_FILE.name + ".corrupt")
    assert "wxid_old" in saved.read_text()
    assert (saved.stat().st_mode & 0o777) == 0o600
    assert keys.load_cached_hex("wxid_new") == "d" * 64
    # 健康的缓存再写一次，不产生新的 .corrupt 内容（仍是旧那份）
    keys.save_cached_hex("wxid_other", "e" * 64)
    assert "wxid_old" in saved.read_text()
    assert keys.load_cached_hex("wxid_new") == "d" * 64


def test_save_cached_hex_no_corrupt_file_for_empty_or_healthy_cache():
    """不误伤：不存在 / 健康的缓存不产生 `.corrupt`。"""
    saved = keys.CACHE_FILE.with_name(keys.CACHE_FILE.name + ".corrupt")
    keys.save_cached_hex("wxid_a", "a" * 64)
    keys.save_cached_hex("wxid_b", "b" * 64)
    assert not saved.exists()


# ---------- 9. private._name_shape：非 ASCII → ? ----------

def test_name_shape_masks_non_ascii_characters():
    """非 ASCII 字符（含中文）修前原样输出，`status` 的 unrecognized 列表会把目录名整个打出来，
    与「只给形状」的隐私说明不符。修后→`?`，ASCII 字母→a、数字→0、ASCII 标点原样。"""
    assert private._name_shape("张三_wxid-12.ab@x") == "??_aaaa-00.aa@a"
    assert private._name_shape("é٣") == "??"       # 非 ASCII 的字母 / 数字同样遮掉


# ---------- 10. private.sweep_stale_tmp：pid 被复用 ----------

def test_sweep_stale_tmp_removes_tmp_whose_pid_was_reused_by_later_process(tmp_path, monkeypatch):
    """只用 `pid_alive` 时，pid 被无关进程复用后残留永不清理（tmp 里可能是密钥缓存半成品）。
    修后：pid 活着、但持有它的进程晚于文件 mtime 才启动，也视为陈旧；判不出来（False）仍不清。"""
    dest = tmp_path / "passphrase.json"
    tmp = tmp_path / "passphrase.json.4242.7.tmp"
    tmp.write_text("half")
    monkeypatch.setattr(private, "pid_alive", lambda pid: True)
    monkeypatch.setattr(private, "pid_started_after", lambda pid, ts: False)
    private.sweep_stale_tmp(dest)
    assert tmp.exists()                      # 判不出来：保守不清
    monkeypatch.setattr(private, "pid_started_after", lambda pid, ts: True)
    private.sweep_stale_tmp(dest)
    assert not tmp.exists()


@pytest.mark.parametrize("entry,kept", [("ab" * 32, True), ({"passphrase_hex": "ab" * 32}, False)],
                         ids=["条目不是对象", "全部正常"])
def test_saving_another_account_keeps_a_copy_of_an_entry_that_would_be_dropped(entry, kept):
    keys.CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    original = json.dumps({"accounts": {"wxid_testacct02": entry}}).encode()
    keys.CACHE_FILE.write_bytes(original)
    keys.save_cached_hex("wxid_testacct01", "cd" * 32)
    assert keys.load_cached_hex("wxid_testacct01") == "cd" * 32
    copy = keys.corrupt_copy()
    assert copy.exists() is kept
    if kept:
        assert copy.read_bytes() == original
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600
