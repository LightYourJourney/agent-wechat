"""分片「没有更早消息」的翻页提示（`shard_hints`）。

一个 `ShardHints()` 实例就是一个进程的记忆，两个实例即两个进程。没有落盘的那一半，每条 CLI
命令（新进程）第一次大幅往前翻都要把比目标新的分片逐个打开一遍（真机 6 片 × 约 28 ms）。
全部用临时目录里的假分片 / 合成库，不碰微信目录。"""
import contextlib
import json
import pathlib
import time
import types

import pytest

from agent_wechat import private, reader, shard_hints
from test_msg_key_v10 import ACCT, T0, wx  # noqa: F401  （夹具）
from test_reader_export_pipeline import FRIEND, GROUP, SELF, build_shard

INF = float("inf")


def _shard(tmp_path: pathlib.Path, data: bytes = b"shard") -> pathlib.Path:
    p = tmp_path / "message" / "message_0.db"
    p.parent.mkdir(parents=True, exist_ok=True)
    private.HOME_DIR.mkdir(parents=True, exist_ok=True)   # 数据目录不在时 `flush` 不存（不建目录）
    p.write_bytes(data)
    return p


def _learn(hints, shard, md5, below) -> None:
    """记一条提示（`before=inf`：看最近消息那种，没有时间上界）。"""
    hints.learn(hints.look(shard, md5, INF), below)


def _knows(hints, shard, md5, before) -> bool:
    return hints.look(shard, md5, before).empty


def _on_disk() -> list[str]:
    return [e[1] for e in json.loads(shard_hints.path().read_text())["entries"]]


def test_hints_survive_a_new_process(tmp_path):
    shard = _shard(tmp_path)
    first = shard_hints.ShardHints()
    _learn(first, shard, "a" * 32, 1700000000.0)
    first.flush()
    assert (private.HOME_DIR / "shard_hints.json").is_file()

    second = shard_hints.ShardHints()
    assert _knows(second, shard, "a" * 32, 1700000000)
    assert not _knows(second, shard, "a" * 32, 1700000001)
    assert second.chats() == {"a" * 32}


def test_a_changed_shard_invalidates_its_hints(tmp_path):
    """微信写过这个分片（签名变）：旧提示不再可信，丢掉重扫。"""
    shard = _shard(tmp_path)
    first = shard_hints.ShardHints()
    _learn(first, shard, "b" * 32, 17)
    first.flush()
    shard.write_bytes(b"shard longer now")

    assert not _knows(shard_hints.ShardHints(), shard, "b" * 32, 0)


def test_a_shard_that_vanished_invalidates_its_hints(tmp_path):
    shard = _shard(tmp_path)
    first = shard_hints.ShardHints()
    _learn(first, shard, "c" * 32, 17)
    first.flush()
    shard.unlink()

    assert not _knows(shard_hints.ShardHints(), shard, "c" * 32, 0)


def test_what_was_learned_is_tied_to_the_signature_seen_before_reading(tmp_path):
    """读的期间微信写了这个分片：记在看那一眼时的签名上，这条自然不再命中。"""
    shard = _shard(tmp_path)
    hints = shard_hints.ShardHints()
    look = hints.look(shard, "a" * 32, 100)
    shard.write_bytes(b"shard longer now")
    hints.learn(look, 100)
    assert not _knows(hints, shard, "a" * 32, 100)


def test_a_broken_hints_file_is_ignored():
    private.HOME_DIR.mkdir(parents=True, exist_ok=True)
    (private.HOME_DIR / "shard_hints.json").write_text("{ not json", encoding="utf-8")
    hints = shard_hints.ShardHints()
    hints.look(pathlib.Path("/x"), "a" * 32, 1)          # 不抛
    assert hints._below == {}


def test_a_shard_without_the_chat_is_persisted_as_null(tmp_path):
    """`inf`（分片里根本没有这个会话的表）最值得记：下次连开都不用开。JSON 没有 Infinity，
    落盘用 `null`，读回来还是 inf。"""
    shard = _shard(tmp_path)
    first = shard_hints.ShardHints()
    _learn(first, shard, "d" * 32, INF)
    first.flush()
    raw = (private.HOME_DIR / "shard_hints.json").read_text(encoding="utf-8")
    assert "Infinity" not in raw and "null" in raw

    second = shard_hints.ShardHints()
    second.look(shard, "d" * 32, 1)                      # 有限的上界才读盘
    assert _knows(second, shard, "d" * 32, INF)


def test_a_later_hint_wins_after_a_reload(tmp_path):
    """跨进程合并：两份提示取更强的那个（「没有比更晚的时刻更早的消息」）。"""
    shard = _shard(tmp_path)
    first = shard_hints.ShardHints()
    _learn(first, shard, "e" * 32, 200)
    first.flush()
    second = shard_hints.ShardHints()
    _learn(second, shard, "e" * 32, 100)                 # 更弱的提示不会盖掉强的
    second.flush()

    third = shard_hints.ShardHints()
    assert _knows(third, shard, "e" * 32, 200)
    assert not _knows(third, shard, "e" * 32, 201)


def test_saving_is_immediate_at_first_then_rate_limited(tmp_path, monkeypatch):
    """首次立即写：`monotonic()` 是开机时长，刚开机时也不许被限流挡住。之后 30 s 一次；
    没有新学到的那次什么都不做，也不占掉限流窗口。"""
    shard = _shard(tmp_path)
    clock = [5.0]
    monkeypatch.setattr(shard_hints, "time", types.SimpleNamespace(
        monotonic=lambda: clock[0], time_ns=time.time_ns))
    hints = shard_hints.ShardHints()
    hints.flush()
    assert not shard_hints.path().exists()

    _learn(hints, shard, "a" * 32, 100)
    hints.flush()
    assert _on_disk() == ["a" * 32]

    _learn(hints, shard, "b" * 32, 200)
    clock[0] += 29.9
    hints.flush()
    assert _on_disk() == ["a" * 32]

    clock[0] += 0.2
    hints.flush()
    assert _on_disk() == ["a" * 32, "b" * 32]


@pytest.mark.parametrize("state", ["present", "missing", "malformed"])
def test_a_forgotten_chat_is_not_written_back_by_a_resident_process(tmp_path, monkeypatch, state):
    """常驻进程内存里还没存盘的条目可能正是刚被 `purge --chat` 删掉的会话：无论当时
    文件在不在、读不读得出，都不许写回。"""
    monkeypatch.setattr(shard_hints, "_HINTS_SAVE_SECONDS", 0.0)   # 限流另有用例
    shard = _shard(tmp_path)
    keeper, victim = "a" * 32, "b" * 32
    resident = shard_hints.ShardHints()
    if state == "present":
        _learn(resident, shard, keeper, 100)
        resident.flush()
    _learn(resident, shard, victim, 200)
    if state == "malformed":
        shard_hints.path().write_text("{ broken", encoding="utf-8")

    shard_hints.ShardHints().forget([victim])            # 另一个进程的 purge --chat
    resident.flush()

    assert _on_disk() == ([keeper] if state == "present" else [])
    assert not _knows(resident, shard, victim, 0)


def test_what_was_learned_before_the_first_older_page_does_not_outlive_a_purge(tmp_path):
    """常驻进程起来后只看过最近消息（不带时间上界），学到「这片里没有张三」；别的进程随后 `purge --chat`
    了他；本进程这时才头一次往前翻。翻页前后的 purge 计数不能都算成自己的，否则张三的 md5 又被写回文件。"""
    shard = _shard(tmp_path)
    victim, other = "a" * 32, "b" * 32
    resident = shard_hints.ShardHints()
    _learn(resident, shard, victim, INF)
    shard_hints.ShardHints().forget([victim])            # 另一个进程的 purge --chat
    resident.learn(resident.look(shard, other, 200), 100)
    resident.flush()
    assert victim not in _on_disk()


def test_a_refused_lock_file_does_not_break_reading(tmp_path):
    """锁文件被换成符号链接时闸门拒绝打开它：提示这次不存，翻页照常——它只是缓存。"""
    shard = _shard(tmp_path)
    hints = shard_hints.ShardHints()
    _learn(hints, shard, "f" * 32, 1700000000.0)
    shard_hints.lock_path().symlink_to(tmp_path / "elsewhere")
    hints.flush()                                     # 不抛
    assert not shard_hints.path().exists()
    assert _knows(hints, shard, "f" * 32, 1700000000)

    shard_hints.lock_path().unlink()                  # 正对照：锁文件正常时同一条存得下来
    again = shard_hints.ShardHints()
    _learn(again, shard, "f" * 32, 1700000000.0)
    again.flush()
    assert _on_disk() == ["f" * 32]


def test_chats_tells_a_missing_file_from_an_unreadable_one():
    private.HOME_DIR.mkdir(parents=True, exist_ok=True)
    hints = shard_hints.ShardHints()
    assert hints.chats() == frozenset()
    shard_hints.path().write_text("{ not json", encoding="utf-8")
    assert hints.chats() is None


def _build(name: str, chat: str, rows: list[tuple[int, int, str]]) -> None:
    build_shard(private.XWECHAT_FILES, ACCT, name,
                {chat: [(lid, 1, 1, ts, text, 0) for lid, ts, text in rows]},
                [FRIEND, SELF, GROUP])


def test_recent_does_not_reopen_a_shard_known_to_be_empty(wx, monkeypatch):  # noqa: F811
    _build("message_0.db", FRIEND, [(1, T0 + 10, "旧一"), (2, T0 + 20, "旧二")])
    _build("message_1.db", FRIEND, [(1, T0 + 1000, "新一"), (2, T0 + 1001, "新二")])
    _build("message_2.db", GROUP, [(1, T0 + 2000, "别的会话")])
    opened: list[str] = []
    real = reader.MessageReader._open

    @contextlib.contextmanager
    def spy(self, rel):
        if rel.startswith("message/"):
            opened.append(rel.removeprefix("message/message_").removesuffix(".db"))
        with real(self, rel) as con:
            yield con

    monkeypatch.setattr(reader.MessageReader, "_open", spy)
    r = reader.MessageReader(ACCT)

    def page(limit, before_ts=None):
        opened.clear()
        return [m.content for m in r.recent(FRIEND, limit=limit, before_ts=before_ts)]

    # 不翻页：内存里照样记（分片 2 没有这个会话），但不落盘
    assert page(1) == ["新二"] and opened == ["2", "1"]
    assert page(1) == ["新二"] and opened == ["1"]
    assert not shard_hints.path().exists()
    # 两次翻页之间第二次少开
    assert page(5, T0 + 500) == ["旧一", "旧二"] and opened == ["1", "0"]
    assert shard_hints.path().is_file()
    assert page(5, T0 + 400) == ["旧一", "旧二"] and opened == ["0"]
    # 换一个进程：从落盘文件读回来，同样不开
    monkeypatch.setattr(shard_hints, "SHARED", shard_hints.ShardHints())
    assert page(5, T0 + 400) == ["旧一", "旧二"] and opened == ["0"]
    # 分片一写入就重开
    _build("message_1.db", FRIEND, [(1, T0 + 30, "补进来的"), (2, T0 + 1000, "新一")])
    assert page(5, T0 + 400) == ["旧一", "旧二", "补进来的"] and opened == ["1", "0"]
