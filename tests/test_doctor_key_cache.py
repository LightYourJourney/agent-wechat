"""doctor 的 `key.cached`：给了账号时看的是**该账号**有没有缓存的密钥，而不只是缓存文件在不在。"""
from __future__ import annotations

from agent_wechat import keys, sync
from test_sync_ops import ACCT, ACCT2
from test_sync_ops import _env as sync_env


def test_cached_is_per_account_when_an_account_is_given(tmp_path, monkeypatch):
    sync_env(tmp_path, monkeypatch)
    assert keys.CACHE_FILE.exists()
    assert sync.diagnose(ACCT)["key"]["cached"] is True
    assert sync.diagnose(ACCT2)["key"]["cached"] is False, "文件在、但这个账号没有缓存的密钥"


def test_cached_without_an_account_still_reports_the_file(tmp_path, monkeypatch):
    sync_env(tmp_path, monkeypatch)
    assert sync.diagnose()["key"]["cached"] is True
    keys.CACHE_FILE.unlink()
    assert sync.diagnose()["key"]["cached"] is False


def test_cached_without_an_account_follows_the_logged_in_account(tmp_path, monkeypatch):
    """修前：不带 --account 时只看缓存文件在不在——文件在、里面却没有**当前登录账号**的密钥
    （或文件损坏）时报 true，用户照着去跑导出才发现还得先 bootstrap。"""
    from agent_wechat import account as account_mod
    sync_env(tmp_path, monkeypatch)
    other = account_mod.AccountStatus(running=True, current=ACCT2, accounts=[ACCT, ACCT2], pid=1)
    monkeypatch.setattr(sync.account_mod, "status", lambda: other)
    assert keys.CACHE_FILE.exists()
    assert sync.diagnose()["key"]["cached"] is False, "文件在、但当前登录账号没有缓存的密钥"


def test_cached_without_an_account_is_false_on_a_corrupt_cache(tmp_path, monkeypatch):
    sync_env(tmp_path, monkeypatch)
    keys.CACHE_FILE.write_text("{not json")
    assert sync.diagnose()["key"]["cached"] is False


def test_cached_without_a_logged_in_account_still_reports_the_file(tmp_path, monkeypatch):
    """没有登录账号可依：保持旧口径（只看文件在不在）。"""
    from agent_wechat import account as account_mod
    sync_env(tmp_path, monkeypatch)
    nobody = account_mod.AccountStatus(running=False, current=None, accounts=[ACCT], pid=None)
    monkeypatch.setattr(sync.account_mod, "status", lambda: nobody)
    assert sync.diagnose()["key"]["cached"] is True
