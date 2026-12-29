"""`iter_extras_input` / `iter_parts_input`（extras / appmsg 回填的供料）沿用 `iter_all` 的分片策略：
单个分片解不开就跳过、记源级降级，其余照常供料；全部解不开才抛。合成加密树，不碰真实数据。
"""
from __future__ import annotations

import contextlib

import pytest

from agent_wechat import decrypt, errors, keys, reader, usecases
from test_reader_export_pipeline import (ACCT, FRIEND, SELF, T0, build_shard, env,  # noqa: F401
                                         wechat)
from test_shard_skip_and_purge_parts import _fail_open, _tree_copy

_FEEDS = ("iter_parts_input", "iter_extras_input")


def _degraded(r: reader.MessageReader, rel: str) -> bool:
    return any(rel in d.effect for d in usecases.collect_degradations(r))


def test_parts_feed_skips_an_undecryptable_shard_and_feeds_the_rest(env, tmp_path, monkeypatch):  # noqa: F811
    _tree_copy(env, tmp_path, monkeypatch)
    _fail_open(monkeypatch, "message_1.db", lambda: errors.DecryptError("解不开"))
    r = reader.MessageReader(ACCT)
    got = list(r.iter_parts_input())
    assert len(got) == 6, "0 号库 friend 5 + group 1 照常供料"
    assert sum(raw is not None for _sid, _k, raw in got) == 1
    assert [rel for rel, _ in r.skipped_shards] == ["message/message_1.db"]
    assert _degraded(r, "message/message_1.db")


def test_extras_feed_skips_an_undecryptable_shard(env, tmp_path, monkeypatch):  # noqa: F811
    _tree_copy(env, tmp_path, monkeypatch)
    _fail_open(monkeypatch, "message_0.db", lambda: errors.SourceUnreadable("页校验失败"))
    r = reader.MessageReader(ACCT)
    assert list(r.iter_extras_input()) == []            # 夹具里没有 48/42；关键是不抛
    assert [rel for rel, _ in r.skipped_shards] == ["message/message_0.db"]
    assert _degraded(r, "message/message_0.db")


@pytest.mark.parametrize("feed", _FEEDS)
def test_every_shard_failing_still_raises(env, tmp_path, monkeypatch, feed):  # noqa: F811
    """密钥失效时每个库都解不开：照旧抛，不能变成「回填成功、0 条」。"""
    _tree_copy(env, tmp_path, monkeypatch)
    keys.save_cached_hex(SELF, ("f" * 32).encode().hex())
    with pytest.raises(errors.DecryptError):
        list(getattr(reader.MessageReader(ACCT), feed)())


def test_extras_feed_still_feeds_the_other_shard(env, tmp_path, monkeypatch):  # noqa: F811
    root = _tree_copy(env, tmp_path, monkeypatch)
    build_shard(root, ACCT, "message_1.db",
                {FRIEND: [(1, 48, 1, T0 + 1, '<msg><location x="1" y="2" label="某地"/></msg>', 0)]},
                [FRIEND])
    _fail_open(monkeypatch, "message_0.db", lambda: errors.DecryptError("解不开"))
    r = reader.MessageReader(ACCT)
    assert [t for _key, t, _payload in r.iter_extras_input()] == [48]
    assert [rel for rel, _ in r.skipped_shards] == ["message/message_0.db"]


@pytest.mark.parametrize("feed", ("iter_all", *_FEEDS))
def test_every_shard_failing_raises_the_first_error(env, tmp_path, monkeypatch, feed):  # noqa: F811
    _tree_copy(env, tmp_path, monkeypatch)
    errs = {"message_0.db": errors.DecryptError("零号解不开"),
            "message_1.db": errors.SourceUnreadable("一号页校验失败")}
    real = decrypt.open_db

    @contextlib.contextmanager
    def fake(db, pp):
        if db.name in errs:
            raise errs[db.name]
        with real(db, pp) as con:
            yield con
    monkeypatch.setattr(decrypt, "open_db", fake)
    r = reader.MessageReader(ACCT)
    with pytest.raises(errors.DecryptError) as ei:
        list(getattr(r, feed)())
    assert ei.value is errs["message_0.db"]
    assert [rel for rel, _ in r.skipped_shards] == ["message/message_0.db",
                                                    "message/message_1.db"]
