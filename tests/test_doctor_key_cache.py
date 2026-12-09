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
