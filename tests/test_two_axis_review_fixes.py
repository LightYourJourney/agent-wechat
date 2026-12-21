"""0.7.0 合并后两轴审查（Standards / Spec）的修复回归。全部合成数据，只用 tmp 目录。

钉住的是**重构不改外部行为**（路径、SQL 文本、提示文案）与几处「两份来源 → 一份」的收口。
"""
from __future__ import annotations

import pathlib
import re
import stat

import pytest

from agent_wechat import artifacts, cli, derived, mcp_budget, mcp_server, retention, tasks
from test_cli import _isolate

A = "wxid" + "_aaaaaa01_ab12"


# ---------- S1：artifacts 是布局唯一来源，生成的路径与此前逐字相同 ----------

def test_account_paths_are_pinned(tmp_path):
    ns = artifacts.account_namespace(A)
    assert re.fullmatch(r"acct-[0-9a-f]{16}", ns)
    assert artifacts.account_root(tmp_path, A) == tmp_path / ns
    assert artifacts.index_page(tmp_path, A) == tmp_path / ns / "index.html"
    assert artifacts.index_page_in(tmp_path / ns) == tmp_path / ns / "index.html"
    assert artifacts.chat_dir(tmp_path, A, "ab" * 16) == tmp_path / ns / ("ab" * 16)
    assert artifacts.MOMENTS_MEDIA_DIR == "media"      # 朋友圈媒体子目录：`{moments}/{ns}/media/…`
    assert artifacts.INDEX_PAGE == "index.html"


def test_ensure_account_root_creates_the_same_path_as_account_root(tmp_path):
    root = artifacts.ensure_account_root(tmp_path, A)
    assert root == artifacts.account_root(tmp_path.resolve(), A)
    assert root.is_dir() and stat.S_IMODE(root.stat().st_mode) == 0o700


def test_legacy_moments_names_follow_the_constants():
    assert artifacts._LEGACY_MOMENTS == ("index.html", "media")


# ---------- S2：预算裁剪归 mcp_budget ----------

def test_clip_content_lives_in_mcp_budget_without_a_forwarder():
    assert not hasattr(mcp_server, "_clip_content")
    item = {"k": 1, "content": "0123456789", "z": 2}
    assert mcp_budget.clip_content(item, 0) is item                  # 整条原样
    assert mcp_budget.clip_content({"k": 1}, 2) == {"k": 1}          # 没有正文原样
    out = mcp_budget.clip_content(item, 2, 5)
    assert out == {"k": 1, "content": "234", "content_range": [2, 5, 10], "z": 2}
    assert list(out) == ["k", "content", "content_range", "z"]       # content_range 紧跟 content
    assert mcp_budget.clip_content(item, 20)["content"] == ""        # 起点越界按总长夹


def test_body_len():
    assert mcp_budget.body_len({"content": "héllo"}) == 5
    assert mcp_budget.body_len({"content": None}) == 0
    assert mcp_budget.body_len({}) == 0


def test_cut_first_body_returns_largest_fitting_seg_end():
    text = "x" * 100
    seen = []

    def build(end: int) -> dict:
        seen.append(end)
        return {"content": text[:end]}

    # 判据：整份响应序列化后字符数 ≤ 预算；用小预算让 build 只放得下一部分
    real = mcp_budget.within_budget
    try:
        mcp_budget.within_budget = lambda obj, **kw: len(obj["content"]) <= 30
        assert mcp_budget.cut_first_body(100, 0, build) == 30
        seen.clear()
        # 续读：已给出 10 个码点，截止码点是绝对位置（start + 取得下的长度），这里 build 看到的也是绝对位置
        mcp_budget.within_budget = lambda obj, **kw: len(obj["content"]) <= 40
        assert mcp_budget.cut_first_body(100, 10, build) == 40
    finally:
        mcp_budget.within_budget = real


def test_clip_hint_texts_are_unchanged():
    assert mcp_server._clip_action("这条消息正文", "传 cursor=next_cursor 续读后文") == (
        "这条消息正文自身超出预算，只给了一段（content_range=[起,止,总] 为码点范围）：传 cursor=next_cursor 续读后文")
    assert mcp_server._clip_action("第一条正文", "用 X", "开头一段") == (
        "第一条正文自身超出预算，只给了开头一段（content_range=[起,止,总] 为码点范围）：用 X")


# ---------- S6：任务种类与备份表标签集中声明 ----------

_KIND_CALLS = re.compile(r"""(?:tasks\.(?:claim|start)|in_flight)\(\s*["'](\w+)["']""")
# 现有的、不往 `messages` 里写的任务种类。新增种类会让下面那条红：逼着加它的人决定要不要进 BUILD_KINDS。
_NOT_BUILD = {"vector", "cli_vector", "media_export", "chat_export", "chat_index", "moments_export",
              "rebuild", "derived_ingest", "derived_edit", "derived_delete", "memory_add",
              "memory_status", "memory_delete", "manual_import", "purge", "purge_chat"}


def test_every_task_kind_is_classified_as_build_or_not():
    src = pathlib.Path(cli.__file__).parent
    found = {m for p in src.rglob("*.py") for m in _KIND_CALLS.findall(p.read_text(encoding="utf-8"))}
    assert tasks.BUILD_KINDS <= found, "BUILD_KINDS 里有已不存在的任务种类（改名漏同步？）"
    assert found - tasks.BUILD_KINDS == _NOT_BUILD, (
        f"出现了未表态的任务种类：{sorted(found - tasks.BUILD_KINDS - _NOT_BUILD)}"
        "——会往 messages 写的要加进 tasks.BUILD_KINDS，否则加进本测试的 _NOT_BUILD")


def test_every_backup_table_has_a_label():
    assert all(t.label for t in retention.BACKUP_TABLES)


# ---------- S10：derived_text 状态常量，SQL 文本语义不变 ----------

def test_derived_status_constants_and_catalog_sql_text():
    assert derived.DERIVED_STATUSES == ("auto", "edited", "deleted")
    sql = {c.key: c.count[0] for c in retention.CATALOG if c.count}
    assert sql["derived_edited"] == "SELECT count(*) FROM derived_text WHERE status='edited'"
    assert sql["derived_deleted"] == "SELECT count(*) FROM derived_text WHERE status='deleted'"
    assert sql["derived_auto"] == "SELECT count(*) FROM derived_text WHERE status='auto'"
    manual = next(t for t in retention.BACKUP_TABLES if t.name == "derived_text")
    assert manual.where == "status IN ('edited', 'deleted')"


# ---------- P3：purge 的预览与帮助如实说明范围 ----------

@pytest.mark.parametrize("flag", ["--media", "--moments", "--all"])
def test_purge_preview_states_it_covers_all_accounts(tmp_path, monkeypatch, capsys, flag):
    home = _isolate(tmp_path, monkeypatch)
    (home / "tasks.json").write_bytes(b"{}")            # `--all` 只接受「看起来像数据目录」的目录
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", flag])
    assert ei.value.code == 0
    assert "范围：全部账号（含旧布局产物）" in capsys.readouterr().out


def test_purge_preview_of_other_scopes_does_not_claim_all_accounts(tmp_path, monkeypatch, capsys):
    home = _isolate(tmp_path, monkeypatch)
    (home / "passphrase.json").write_bytes(b"x")
    with pytest.raises(SystemExit):
        cli.main(["purge", "--keys"])
    assert "全部账号" not in capsys.readouterr().out


def test_purge_help_says_media_and_moments_cover_all_accounts(capsys):
    with pytest.raises(SystemExit):
        cli.main(["purge", "--help"])
    flat = " ".join(capsys.readouterr().out.split())
    assert flat.count("全部账号，含旧布局") >= 3
