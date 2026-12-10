"""`purge --parts` 与近似索引（ANN）文件、与卸掉 sqlite-vec 的机器。

- 删到分段向量的账号，其 ANN 文件（int8 向量，含转发子消息的嵌入）随之删掉；删不掉要进 `failed`，
  核查（`verify`）也要看得见留在盘上的 ANN 文件——与 `verify_chat` 同口径（`vector.ann_residue`）。
- 装过向量、之后 sqlite-vec 不可用的机器上，向量表还在时 `--parts` 做不了：报错要告诉用户怎么装回来。

夹具同 test_purge_parts_vectors.py（真实 sqlite-vec + 假 embedder，全在 tmp）。
"""
from __future__ import annotations

import pytest

from agent_wechat import purge, vector

from test_cli import _isolate
from test_forward_chunks import _forward_env, n_chunks
from test_semantic_search_ann import ACCT


@pytest.fixture()
def venv(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    con = vector.connect()
    yield con
    con.close()


def _fake_ann(account: str) -> list:
    """该账号的一套 ANN 文件（内容是什么不要紧：元数据读不了 = 与向量状态对不上）。"""
    vector.ann_dir().mkdir(parents=True, exist_ok=True)
    files = [*vector.ann_files(account)]
    for p in files:
        p.write_bytes(b"int8 vectors")
    return files


def test_drop_ann_failure_is_reported_and_verify_sees_the_ann_files(venv, monkeypatch):
    _forward_env(venv, {})
    assert n_chunks(venv) == 2
    files = _fake_ann(ACCT)

    def refuse(account):
        raise PermissionError(13, "Permission denied", str(files[1]))
    monkeypatch.setattr(vector, "drop_ann", refuse)

    plan = purge.plan(frozenset({"parts"}))
    rep = purge.execute(plan)
    assert any("近似索引" in why for _, why in rep.failed), rep.failed
    left = purge.verify(plan).rows_left
    assert any("近似索引" in d and str(files[0]) in d for d in left), left


def test_verify_reports_nothing_once_the_ann_files_are_gone(venv):
    _forward_env(venv, {})
    _fake_ann(ACCT)
    plan = purge.plan(frozenset({"parts"}))
    rep = purge.execute(plan)
    assert not rep.failed, rep.failed
    assert not any(p.exists() for p in vector.ann_files(ACCT))
    assert purge.verify(plan).rows_left == ()


def test_parts_without_sqlite_vec_tells_how_to_install_it(venv, monkeypatch):
    """向量表在、扩展装不上（`vector.load` 失败）：`--parts` 删不了，`failed` 里写明怎么装回来。"""
    _forward_env(venv, {})
    venv.close()
    monkeypatch.setattr(vector, "load", lambda con: False)
    rep = purge.execute(purge.plan(frozenset({"parts"})))
    assert rep.failed
    why = " ".join(w for _, w in rep.failed)
    assert "uv sync" in why and "INSTALL.md" in why, why
