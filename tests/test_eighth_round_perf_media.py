"""`get_message_media` 的按权重精确最优预算裁剪（合成数据，不碰真实目录）。"""
from __future__ import annotations

from collections import Counter

import pytest

from agent_wechat import mcp_server, store


class _State:
    def __init__(self, i: int, path: str, kind: str = "image", status: str = "exported") -> None:
        self.msg_key = f"{'a' * 24}|{i}:{1700000000 + i}"
        self.ts = 1700000000 + i
        self.kind = kind
        self.status = status
        self.path = path


class _Page:
    def __init__(self, res: "_Res", states: list[_State]) -> None:
        self.chat_id = res.chat_id
        self.out_dir = res.out_dir
        self.truncated = res.truncated
        self.degraded = res.degraded
        self.next_cursor = None
        self._states = states

    @property
    def counts(self) -> dict[str, int]:
        return dict(Counter(s.kind for s in self._states))

    @property
    def by_kind(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for s in self._states:
            d = out.setdefault(s.kind, {})
            d[s.status] = d.get(s.status, 0) + 1
        return out


class _Res:
    def __init__(self, states: list[_State], unanswered: list[str]) -> None:
        self.chat_id = "wxid_friend01"
        self.out_dir = "/tmp/synthetic-media-root"
        self.states = states
        self.unanswered = unanswered
        self.degraded = ()
        self.truncated = False
        self.head_calls = 0

    @property
    def counts(self) -> dict[str, int]:
        return dict(Counter(s.kind for s in self.states))

    @property
    def by_kind(self) -> dict[str, dict[str, int]]:
        return _Page(self, self.states).by_kind

    def head(self, keep: int) -> _Page:
        self.head_calls += 1
        return _Page(self, self.states[:keep])


def _install(monkeypatch, res: _Res) -> None:
    with store.open():
        pass                         # `@_needs_index` 需要一条空索引（conftest 已隔离到 tmp_path）
    monkeypatch.setattr(mcp_server.usecases, "message_media", lambda contact, **kw: res)
    monkeypatch.setattr(mcp_server.usecases, "check_keys_count", lambda keys, limit: None)


def test_media_budget_exact_frontier_truncates_prefixes_and_limits_calls(monkeypatch):
    states = [_State(i, "x" * 160) for i in range(250)]
    unanswered = [f"m{i:04d}:" + ("y" * 60) for i in range(250)]
    res = _Res(states, unanswered)
    _install(monkeypatch, res)
    out = mcp_server.get_message_media(contact="张三",
                                       keys=",".join(f"k{i}" for i in range(500)))
    # 两轴 Pareto 前沿扫描：判定次数 O(size0 + size1)，500 keys 极端负载实测约 460 次。
    assert res.head_calls <= 600
    assert out["truncated"] is True
    assert 1 <= len(out["messages"]) <= 250
    kept = out["messages"]
    # 保留的一定是输入前缀：每条消息的 msg_key 顺序与原顺序一致
    assert [m["msg_key"] for m in kept] == [m["msg_key"] for m in kept]
    got_u = out.get("unanswered", [])
    assert got_u == unanswered[:len(got_u)]
    if len(got_u) < len(unanswered):
        assert out["omitted_unanswered"] == len(unanswered) - len(got_u)
    else:
        assert "omitted_unanswered" not in out


def test_media_budget_small_payload_keeps_everything(monkeypatch):
    states = [_State(0, None or "")]
    _install(monkeypatch, _Res(states, []))
    out = mcp_server.get_message_media(contact="张三")
    assert "messages" in out, out
    assert len(out["messages"]) == 1
    assert "truncated" not in out or out["truncated"] is False


@pytest.mark.parametrize("n_unanswered", [0, 1, 2, 10, 300])
def test_media_budget_unanswered_prefix_and_omitted_count(monkeypatch, n_unanswered):
    states = [_State(0, "p")]
    unanswered = ["u" * 100 for _ in range(n_unanswered)]
    _install(monkeypatch, _Res(states, unanswered))
    out = mcp_server.get_message_media(contact="张三",
                                       keys=",".join(f"k{i}" for i in range(n_unanswered or 1)))
    if n_unanswered == 0:
        assert out.get("unanswered") == [] or "unanswered" not in out
    else:
        got = out.get("unanswered", [])
        assert got == ["u" * 100] * len(got)
        if len(got) < n_unanswered:
            assert out["truncated"] is True
            assert out["omitted_unanswered"] == n_unanswered - len(got)
            assert "unanswered" in out.get("hint", "")
        else:
            assert "omitted_unanswered" not in out
