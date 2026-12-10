"""三条回填命令（`appmsg rebuild` / `extras rebuild` / `media rebuild-refs`）遇到读不了的分片：
已解出的引用回指不被清空，降级照常报到 stderr、退出码仍是 0。桩 reader，不碰真实数据目录。
"""
from __future__ import annotations

import pytest

from agent_wechat import errors, store, usecases

_QUOTE = ('<msg><appmsg><title>同意</title><type>57</type><refermsg>'
          '<content>明天开会</content><svrid>1001</svrid></refermsg></appmsg></msg>')
_TARGET = "acct|bbb|message_1.db|1"          # 被引用的原文，在 message_1.db
_QUOTER = "acct|aaa|message_0.db|2"          # 引用它的那条，在 message_0.db
_FULL = [(1001, _TARGET, None), (1002, _QUOTER, _QUOTE)]
_WITHOUT_SHARD_1 = [(1002, _QUOTER, _QUOTE)]
_SKIPPED = "message/message_1.db"


class _Reader:
    """按真实 reader 的口径：迭代器开头清空 `skipped_shards`，跳过的分片记一条源级降级。"""

    def __init__(self, parts=(), skipped=()):
        self._parts = list(parts)
        self._skipped = list(skipped)
        self.skipped_shards: list = []
        self._drift: list = []
        self._source_notes: list = []

    def _skip(self):
        for rel in self._skipped:
            self.skipped_shards.append((rel, errors.SourceUnreadable("读不动")))
            self._source_notes.append(("message_shard", rel))

    def iter_parts_input(self):
        self.skipped_shards = []
        yield from self._parts
        self._skip()

    def iter_extras_input(self):
        self.skipped_shards = []
        yield from ()
        self._skip()

    def iter_all(self, *a, **k):
        self.skipped_shards = []
        yield from ()
        self._skip()


def _use(monkeypatch, rdr):
    monkeypatch.setattr(usecases, "ChatContext", lambda acct=None: type(
        "C", (), {"account": "acct", "reader": rdr})())


def _ref() -> str | None:
    with store.open() as con:
        return store.msg_parts_by_keys(con, [_QUOTER])[_QUOTER][2]


# ---------------------------------------------------------------- 1. 回指不被清空

def test_a_skipped_shard_does_not_clear_refs_resolved_by_an_earlier_run(monkeypatch):
    """修前：阶段 2 对整表 `SET ref_msg_key = (SELECT … FROM sid_map)`，被跳过分片里的
    server_id 进不了 sid_map，上一轮已解出的回指被清成 NULL。"""
    _use(monkeypatch, _Reader(_FULL))
    assert usecases.appmsg_rebuild_parts(account="acct")["resolved"] == 1
    assert _ref() == _TARGET

    _use(monkeypatch, _Reader(_WITHOUT_SHARD_1, skipped=[_SKIPPED]))
    res = usecases.appmsg_rebuild_parts(account="acct")
    assert _ref() == _TARGET, "被跳过的分片里的引用目标不该被当成「不存在」"
    assert res["resolved"] == 1 and res["unresolved"] == 0


def test_a_complete_scan_still_clears_a_ref_whose_target_is_gone(monkeypatch):
    """对照：所有分片都读到了、目标确实不在了——仍按原口径清成 NULL（快照语义不变）。"""
    _use(monkeypatch, _Reader(_FULL))
    usecases.appmsg_rebuild_parts(account="acct")
    _use(monkeypatch, _Reader(_WITHOUT_SHARD_1))
    res = usecases.appmsg_rebuild_parts(account="acct")
    assert _ref() is None
    assert res["resolved"] == 0 and res["unresolved"] == 1


def test_a_skipped_shard_still_lets_readable_shards_refresh_refs(monkeypatch):
    """有分片被跳过时，读得到的目标照常改写（不是「只填原为 NULL 的行」）。"""
    _use(monkeypatch, _Reader(_FULL))
    usecases.appmsg_rebuild_parts(account="acct")
    moved = "acct|bbb|message_2.db|7"
    _use(monkeypatch, _Reader([(1001, moved, None), (1002, _QUOTER, _QUOTE)],
                              skipped=[_SKIPPED]))
    usecases.appmsg_rebuild_parts(account="acct")
    assert _ref() == moved


# ---------------------------------------------------------------- 2. 降级要报出来

_REBUILDS = {
    "appmsg": usecases.appmsg_rebuild_parts,
    "extras": usecases.msgextra_rebuild,
    "refs": usecases.media_rebuild_refs,
}


@pytest.mark.parametrize("name", list(_REBUILDS))
def test_rebuild_usecases_hand_out_the_skipped_shard_degradation(monkeypatch, name):
    _use(monkeypatch, _Reader(skipped=[_SKIPPED]))
    seen: list = []
    _REBUILDS[name](account="acct", on_degraded=seen.append)
    assert len(seen) == 1, seen
    assert [d.capability for d in seen[0]] == ["message_shard"]
    assert _SKIPPED in seen[0][0].effect


@pytest.mark.parametrize("name", list(_REBUILDS))
def test_rebuild_usecases_stay_quiet_when_nothing_degraded(monkeypatch, name):
    _use(monkeypatch, _Reader())
    seen: list = []
    _REBUILDS[name](account="acct", on_degraded=seen.append)
    assert seen == []


@pytest.mark.parametrize("argv", [
    ["appmsg", "rebuild"], ["extras", "rebuild"], ["media", "rebuild-refs"]])
def test_rebuild_cli_prints_the_skipped_shard_on_stderr_and_exits_0(monkeypatch, capsys, argv):
    """修前：降级只记在 reader 上，三条命令照样只印「完成：…」，用户不知道少读了一个库。"""
    from agent_wechat import cli
    _use(monkeypatch, _Reader(skipped=[_SKIPPED]))
    with pytest.raises(SystemExit) as ei:
        cli.main([*argv, "--account", "acct"])
    assert ei.value.code == 0
    cap = capsys.readouterr()
    assert "完成：" in cap.out
    assert f"{_SKIPPED} 读不出来" in cap.err
    assert _SKIPPED not in cap.out
