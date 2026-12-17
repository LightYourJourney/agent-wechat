"""第八轮性能专项：`MessageReader._source_gone` 的批量回查。

直接构造合成 SQLite 源表（会话消息表的 `local_id` / `create_time` 两列），核对：

- 批量查询与旧逐条参考（`_table_rebuilt` 逐行调用）结果完全一致：存在、缺失、同号不同
  `create_time`、NULL / 0 归一化、重复候选、空候选、跨 500 块边界；
- 源库查询次数随批（`ceil(候选数 / 500)`）而不是随行增长，且单条 SQL 的参数不超过上限；
- 候选为生成器 / 非 Iterator 的 Iterable 时会被正确迭代并关闭（含查询中途出错的路径）；
- `_table_rebuilt` 行为保持不变，供其它调用方继续使用。

全部是合成数据，不碰真实目录。
"""
from __future__ import annotations

import math
import sqlite3

import pytest

from agent_wechat import reader

TABLE = "Msg_testchat"
BATCH = 500


class CountingConnection:
    """只代理 `execute` 的包装连接：记录每次查询的 SQL 与参数。"""

    def __init__(self, con: sqlite3.Connection) -> None:
        self._con = con
        self.sql: list[str] = []
        self.params: list[list[int]] = []

    def execute(self, sql: str, parameters: object = ()) -> sqlite3.Cursor:
        self.sql.append(sql)
        self.params.append(list(parameters))  # type: ignore[arg-type]
        return self._con.execute(sql, parameters)


@pytest.fixture()
def db():
    con = sqlite3.connect(":memory:")
    try:
        con.execute(f"CREATE TABLE {TABLE} (local_id INTEGER PRIMARY KEY, create_time INTEGER)")
        yield con
    finally:
        con.close()


def _reader() -> reader.MessageReader:
    return reader.MessageReader("acct")


def _reference(db: sqlite3.Connection, candidates: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """旧逐条算法的参考：每个候选调一次 `_table_rebuilt`。"""
    r = _reader()
    return [(lid, ts) for lid, ts in candidates if r._table_rebuilt(db, TABLE, lid, ts)]


def test_source_gone_matches_per_row_reference(db):
    db.executemany(
        f"INSERT INTO {TABLE} (local_id, create_time) VALUES (?, ?)",
        [(1, 1000), (2, 1001), (3, None), (4, 0), (5, 0)])
    db.commit()
    candidates = [
        (1, 1000),      # 命中
        (2, 9999),      # 同号不同 create_time
        (3, 0),         # NULL create_time 归一化为 0，命中
        (4, 0),         # create_time=0，命中
        (5, 1),         # 0 != 1
        (6, 1000),      # 源表行已缺失
        (1, 1000),      # 重复候选（命中）
        (2, 9999),      # 重复候选（缺失）
        (3, 7),         # NULL 但候选 ts 非 0
    ]
    expected = [(2, 9999), (5, 1), (6, 1000), (2, 9999), (3, 7)]
    counting = CountingConnection(db)
    got = _reader()._source_gone(counting, TABLE, candidates)
    assert got == expected
    assert got == _reference(db, candidates)
    assert counting.params and all(len(p) <= BATCH for p in counting.params)
    # 9 个候选一批完成：查询次数不随候选行数增长
    assert len(counting.sql) == 1


@pytest.mark.parametrize(("n", "queries"), [
    (1, 1), (BATCH, 1), (BATCH + 1, 2), (2 * BATCH, 2), (2 * BATCH + 1, 3),
])
def test_query_count_scales_with_batches_not_rows(db, n, queries):
    db.executemany(
        f"INSERT INTO {TABLE} (local_id, create_time) VALUES (?, ?)",
        [(i, 9000 + i) for i in range(1, n + 1)])
    db.commit()
    candidates = [(i, 9000 + i) for i in range(1, n + 1)]
    counting = CountingConnection(db)
    assert _reader()._source_gone(counting, TABLE, candidates) == []
    assert len(counting.sql) == queries
    assert all(len(p) <= BATCH for p in counting.params)
    assert all(sql.count("?") == len(p) for sql, p in zip(counting.sql, counting.params))


def test_large_candidates_cross_batch_boundaries_match_reference(db):
    rows = [(i, 5000 + i) for i in range(1, 1101) if i % 41 != 0]
    db.executemany(
        f"INSERT INTO {TABLE} (local_id, create_time) VALUES (?, ?)", rows)
    db.commit()
    candidates: list[tuple[int, int]] = []
    expected: list[tuple[int, int]] = []
    for i in range(1, 1101):
        if i % 41 == 0:
            ts = 5000 + i          # 行已被删
            expected.append((i, ts))
        elif i % 37 == 0:
            ts = 5000 + i + 3      # 同号不同 create_time
            expected.append((i, ts))
        else:
            ts = 5000 + i
        candidates.append((i, ts))
    candidates.append(candidates[0])      # 重复候选（命中）
    candidates.append(candidates[499])    # 块边界附近重复（命中）
    counting = CountingConnection(db)
    got = _reader()._source_gone(counting, TABLE, iter(candidates))
    assert got == expected
    assert got == _reference(db, candidates)
    assert len(counting.sql) == math.ceil(len(candidates) / BATCH) == 3
    assert all(len(p) <= BATCH for p in counting.params)
    assert all(sql.count("?") == len(p) for sql, p in zip(counting.sql, counting.params))


def test_empty_candidates_issue_no_query(db):
    r = _reader()
    for candidates in ([], iter([]), (x for x in [])):
        counting = CountingConnection(db)
        assert r._source_gone(counting, TABLE, candidates) == []
        assert counting.sql == []


def test_generator_and_iterable_candidates_are_closed(db):
    db.execute(f"INSERT INTO {TABLE} (local_id, create_time) VALUES (?, ?)", (1, 1000))
    db.commit()
    r = _reader()

    closed: list[bool] = []

    def gen():
        try:
            yield (1, 1000)
        finally:
            closed.append(True)

    assert r._source_gone(CountingConnection(db), TABLE, gen()) == []
    assert closed == [True]

    class RowsIterable:
        def __init__(self) -> None:
            self.closed = False

        def __iter__(self):
            def inner():
                try:
                    yield (1, 1000)
                finally:
                    self.closed = True

            return inner()

    iterable = RowsIterable()
    assert r._source_gone(CountingConnection(db), TABLE, iterable) == []
    assert iterable.closed is True

    closed_on_error: list[bool] = []

    def big_gen():
        try:
            for i in range(1, 601):
                yield (i, i)
        finally:
            closed_on_error.append(True)

    class Boom:
        def execute(self, sql, parameters=()):
            raise sqlite3.OperationalError("模拟查询失败")

    with pytest.raises(sqlite3.OperationalError):
        r._source_gone(Boom(), TABLE, big_gen())
    assert closed_on_error == [True], "查询失败时也要关闭尚未耗尽的候选生成器"


def test_table_rebuilt_behavior_is_preserved(db):
    db.executemany(
        f"INSERT INTO {TABLE} (local_id, create_time) VALUES (?, ?)",
        [(1, 1000), (2, None), (3, 0)])
    db.commit()
    r = _reader()
    assert r._table_rebuilt(db, TABLE, 1, 1000) is False
    assert r._table_rebuilt(db, TABLE, 1, 999) is True
    assert r._table_rebuilt(db, TABLE, 2, 0) is False
    assert r._table_rebuilt(db, TABLE, 2, 1) is True
    assert r._table_rebuilt(db, TABLE, 3, 0) is False
    assert r._table_rebuilt(db, TABLE, 4, 0) is True
