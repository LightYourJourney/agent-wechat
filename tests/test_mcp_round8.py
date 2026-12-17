"""MCP 第八轮：need_confirm 候选被截时不再静默（total/truncated/hint）、hybrid 全部命中同出一路时
省掉没有信息量的 sources/ranks。全部用合成数据（docs/MCP_EFFICIENCY.md §16）。"""
import asyncio
import json

from agent_wechat import mcp_budget
from agent_wechat import cli, mcp_server, store, usecases


def _call(name, args):
    return json.loads(asyncio.run(mcp_server.server.call_tool(name, args)).content[0].text)


# ---------- 1. need_confirm 候选截断要说 ----------

class _Reader:
    def __init__(self, n):
        self._cands = [{"username": f"user_{i}", "display": f"同事{i}", "kind": "direct",
                        "remark": f"同事{i}", "nick_name": None, "alias": None} for i in range(n)]

    def resolve_one(self, contact, *, prefer_exact=True):
        return None, self._cands


class _Ctx(usecases._core.ChatContext):
    def __init__(self, n):                  # 不解析账号：只要假 reader 与真 resolve
        self.account = "acct"
        self._reader = _Reader(n)


def test_resolve_records_total_and_truncated():
    over = _Ctx(25).resolve("同事")
    assert len(over.candidates) == usecases.MAX_CANDIDATES and over.total == 25 and over.truncated
    exact = _Ctx(usecases.MAX_CANDIDATES).resolve("同事")
    assert len(exact.candidates) == usecases.MAX_CANDIDATES and exact.total == 10   # 恰好 10 个：total 照记
    assert not exact.truncated                                                 # 没截


def test_need_confirm_over_ten_says_truncated_and_how_to_continue():
    nc = _Ctx(25).resolve("同事")
    out = mcp_server._need_confirm(nc)
    assert len(out["need_confirm"]) == 10
    assert out["total"] == 25 and out["truncated"] is True
    assert "共 25 个" in out["hint"] and "前 10 个" in out["hint"]
    assert "username" in out["hint"] and "list_contacts(query=" in out["hint"]


def test_need_confirm_at_most_ten_keeps_its_shape():
    nc = _Ctx(usecases.MAX_CANDIDATES).resolve("同事")
    out = mcp_server._need_confirm(nc)
    assert list(out) == ["need_confirm", "untrusted"] and len(out["need_confirm"]) == 10
    # 老的直接构造（不带 total）同样不多出键
    assert list(mcp_server._need_confirm(usecases.NeedConfirm(
        [usecases.Candidate("u_a", "张三", "direct")]))) == ["need_confirm", "untrusted"]


def test_cli_need_confirm_truncation_adds_total_to_stderr(capsys):
    assert cli._need_confirm("同事", _Ctx(25).resolve("同事")) == 1
    out, err = capsys.readouterr()
    assert len(json.loads(out)) == 10                 # stdout 候选 JSON 不变
    assert "（共 25 个，只列了前 10 个）" in err
    assert cli._need_confirm("同事", _Ctx(usecases.MAX_CANDIDATES).resolve("同事")) == 1
    _, err = capsys.readouterr()
    assert "共 " not in err and "只列了前" not in err


def test_get_recent_messages_ambiguous_over_ten_end_to_end(monkeypatch):
    monkeypatch.setattr(usecases, "ChatContext", lambda acct=None: _Ctx(25))
    out = _call("get_recent_messages", {"contact": "同事"})
    assert out["truncated"] is True and out["total"] == 25 and len(out["need_confirm"]) == 10


# ---------- 2. hybrid 单路命中不带 sources/ranks ----------

def _hit(i, sources, ranks):
    return {"msg_key": f"k:{i}:1", "chat_id": "user_a", "ts": 1_700_000_000 + i,
            "sender": "张三", "snippet": f"片段{i}", "untrusted": True,
            "sources": sources, "ranks": ranks}


def _search(monkeypatch, hits, mode="hybrid"):
    store.DB_PATH.touch()                           # _needs_index：要有索引库
    res = {"mode": mode, "query": "q", "hits": hits, "untrusted": True,
           "chats": {"user_a": "张三"}, "degraded": [], "budget": {"approx_tokens": 1}}
    monkeypatch.setattr(usecases, "search_messages", lambda *a, **k: res)
    return _call("search_messages", {"query": "q"})


def test_hybrid_single_route_hits_drop_sources_and_ranks(monkeypatch):
    out = _search(monkeypatch, [_hit(i, ["keyword"], {"keyword": i + 1}) for i in range(3)])
    assert len(out["hits"]) == 3
    assert all(not {"sources", "ranks", "untrusted"} & set(h) for h in out["hits"])
    assert out["untrusted"] is True


def test_hybrid_single_non_keyword_route_also_dropped(monkeypatch):
    out = _search(monkeypatch, [_hit(0, ["derived"], {"derived": 1})])
    assert "sources" not in out["hits"][0] and "ranks" not in out["hits"][0]


def test_hybrid_multiple_routes_keep_sources_and_ranks_on_every_hit(monkeypatch):
    hits = [_hit(0, ["keyword"], {"keyword": 1}),
            _hit(1, ["keyword", "semantic"], {"keyword": 2, "semantic": 1}),
            _hit(2, ["semantic"], {"semantic": 2})]
    out = _search(monkeypatch, hits)
    assert [h["sources"] for h in out["hits"]] == [["keyword"], ["keyword", "semantic"], ["semantic"]]
    assert out["hits"][1]["ranks"] == {"keyword": 2, "semantic": 1}


def test_hybrid_truncated_to_single_route_drops_sources_and_ranks(monkeypatch):
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 0)   # 只留第一条
    hits = [_hit(0, ["keyword"], {"keyword": 1}), _hit(1, ["semantic"], {"semantic": 1})]
    out = _search(monkeypatch, hits)
    assert out["truncated"] is True and len(out["hits"]) == 1
    assert not {"sources", "ranks"} & set(out["hits"][0])


def test_hybrid_one_hit_with_two_routes_keeps_everything(monkeypatch):
    out = _search(monkeypatch, [_hit(0, ["keyword", "derived"], {"keyword": 1, "derived": 1})])
    assert out["hits"][0]["sources"] == ["keyword", "derived"]


def test_description_says_sources_ranks_only_with_multiple_routes():
    desc = next(t.description for t in asyncio.run(mcp_server.server.list_tools())
                if t.name == "search_messages")
    assert "多路才含 sources/ranks" in desc
