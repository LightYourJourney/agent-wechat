"""ADR-0004 之后旧布局产物不读不改不删，只提示：`status`（CLI）与 `get_account_status`（MCP）
也要在诊断位置说一句，不能只在导出时的 degraded 里一闪而过。全部 tmp 目录 + 合成数据。"""
from __future__ import annotations

import hashlib

import pytest

from agent_wechat import account, artifacts, cli, mcp_server, media, moments, private, store, usecases

ACCT = "wxid_testacct01_ab12"
MD5 = hashlib.md5(b"wxid_friend01").hexdigest()


@pytest.fixture()
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", h)
    monkeypatch.setattr(store, "DB_PATH", h / "index.db")
    monkeypatch.setattr(account, "status", lambda: account.AccountStatus(
        running=True, pid=1, current=ACCT, accounts=[ACCT]))
    return h


def _legacy(h):
    (media.export_root() / MD5 / "chat").mkdir(parents=True)
    (media.export_root() / MD5 / "chat" / "index.html").write_text("旧布局")
    (media.export_root() / "index.html").write_text("旧总目录页")
    moments.export_root().mkdir(parents=True)
    (moments.export_root() / "index.html").write_text("旧朋友圈页")


def _status(capsys):
    with pytest.raises(SystemExit) as ei:
        cli.main(["status"])
    assert ei.value.code == 0
    return capsys.readouterr().out


def test_cli_status_reports_legacy_artifacts_without_touching_them(home, capsys):
    _legacy(home)
    before = sorted(p.relative_to(home) for p in home.rglob("*"))
    out = _status(capsys)
    assert "发现旧布局产物 3 处" in out and "ADR-0004" in out and "USAGE" in out
    assert MD5 not in out                       # status 不回显目录名 / 绝对路径
    assert sorted(p.relative_to(home) for p in home.rglob("*")) == before   # 不读不改不删不建


def test_cli_status_is_quiet_without_legacy_artifacts(home, capsys):
    assert "旧布局" not in _status(capsys)
    # 新布局（账号目录）不算旧布局
    (artifacts.account_root(media.export_root(), ACCT) / MD5 / "chat").mkdir(parents=True)
    (artifacts.index_page(media.export_root(), ACCT)).write_text("新")
    assert "旧布局" not in _status(capsys)


def test_mcp_account_status_carries_the_same_note(home):
    _legacy(home)
    res = mcp_server.get_account_status()
    assert any("发现旧布局产物 3 处" in n for n in res["artifact_notes"])
    assert str(home) not in "".join(res["artifact_notes"])      # 进信封的文案不带绝对路径


def test_mcp_account_status_omits_the_key_when_clean(home):
    assert "artifact_notes" not in usecases.account_status()


def test_count_reuses_artifacts_recognition(home):
    """计数口径 = artifacts 的识别：会话目录 + 旧总目录页 + 朋友圈根下的旧页 / media。"""
    assert artifacts.legacy_artifact_count(media.export_root(), moments.export_root()) == 0
    _legacy(home)
    (moments.export_root() / "media").mkdir()
    assert artifacts.legacy_artifact_count(media.export_root(), moments.export_root()) == 4
