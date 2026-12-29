"""水位线那条（会话最新一条）被删时不再按「表重建」从 0 重扫：表尾已越过水位线、且抽查一条更早的
已索引行在源表里仍对得上，就判为「只删了最新一条」——标 source_gone、照常增量。抽查对不上仍按
表重建处理。合成加密库，不碰真实数据目录。
"""
from __future__ import annotations

import pytest

from agent_wechat import export, store
from test_msg_key_v10 import ACCT, _contents, wx  # noqa: F401  （夹具）
from test_reader_export_pipeline import T0


def _spy_resets(monkeypatch) -> list:
    resets: list = []
    real = store.reset_export_watermark
    monkeypatch.setattr(store, "reset_export_watermark",
                        lambda *a: (resets.append(a), real(*a)))
    return resets


def _gone_ts() -> set[int]:
    with store.open() as con:
        return {r[0] for r in con.execute(
            "SELECT ts FROM messages WHERE source_gone_at IS NOT NULL")}


def test_deleting_the_newest_message_marks_it_and_stays_incremental(wx, monkeypatch):  # noqa: F811
    """修前：local_id=3（水位线）不在 → 判表重建 → 水位线归零、整表重扫。修后：表尾 4 ≥ 3、
    抽查的旧行对得上 → 不重扫；3 号标成源已删除；新来的 4 号照收。"""
    wx([(1, T0 + 1, "一"), (2, T0 + 2, "二"), (3, T0 + 3, "三")])
    export.run_export(ACCT)
    wx([(1, T0 + 1, "一"), (2, T0 + 2, "二"), (4, T0 + 4, "四")])
    resets = _spy_resets(monkeypatch)
    assert export.run_export(ACCT).rows == 1
    assert resets == [], "只删了最新一条：不该当表重建清水位线"
    assert _gone_ts() == {T0 + 3}
    assert _contents() == [(T0 + 1, "一"), (T0 + 2, "二"), (T0 + 3, "三"), (T0 + 4, "四")]
    with store.open() as con:
        assert tuple(con.execute("SELECT max_local_id, anchor_ts FROM watermark").fetchone()) \
            == (4, T0 + 4)
    assert export.run_export(ACCT).rows == 0
    assert resets == []


@pytest.mark.parametrize("new_gen", [
    pytest.param([(1, T0 + 101, "二代一"), (2, T0 + 102, "二代二"), (4, T0 + 104, "二代四")],
                 id="create_time对不上"),
    pytest.param([(1, T0 + 2, "二"), (2, T0 + 5, "五"), (4, T0 + 6, "六")],
                 id="local_id重排"),
])
def test_a_rebuilt_table_whose_anchor_row_is_missing_still_rescans(wx, monkeypatch, new_gen):  # noqa: F811
    """表尾同样越过了旧水位线、锚点那行同样不在，但抽查的旧行（local_id, create_time）在源表里
    对不上 = 真的重建过：仍归零重扫，新一代编号 ≤ 旧水位线的行不能漏。"""
    wx([(1, T0 + 1, "一"), (2, T0 + 2, "二"), (3, T0 + 3, "三")])
    export.run_export(ACCT)
    wx(new_gen)
    resets = _spy_resets(monkeypatch)
    export.run_export(ACCT)
    assert len(resets) == 1
    got = set(_contents())
    assert {(ts, text) for _lid, ts, text in new_gen} <= got


def test_deleting_the_newest_few_marks_all_of_them_in_the_same_round(wx, monkeypatch):  # noqa: F811
    """源表 1..4，删掉 3、4 再来 5。修前：抽查的是**最早**一条（1 号，对得上）→ 判「只删了最新
    一条」→ 只核对水位线那一行，4 号当轮标上、3 号要等回看游标（大会话可能几十天）。
    修后：抽查水位线下方**最近**一条已索引行（3 号）→ 对不上 → 退回整表重扫一次，3、4 当轮都标。"""
    wx([(1, T0 + 1, "一"), (2, T0 + 2, "二"), (3, T0 + 3, "三"), (4, T0 + 4, "四")])
    export.run_export(ACCT)
    wx([(1, T0 + 1, "一"), (2, T0 + 2, "二"), (5, T0 + 5, "五")])
    # 回看关掉：夹具会话只有几行，默认回看一轮就扫完整表、顺手把 3 号标上，掩盖了缺陷；
    # 大会话里回看游标在别处，正是这个形态
    export.run_export(ACCT, audit_rows=0)
    assert _gone_ts() == {T0 + 3, T0 + 4}
    assert (T0 + 5, "五") in _contents()
