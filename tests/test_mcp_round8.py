"""MCP 第八轮：need_confirm 候选被截时不再静默（total/truncated/hint）、hybrid 全部命中同出一路时
省掉没有信息量的 sources/ranks。全部用合成数据（docs/MCP_EFFICIENCY.md §16）。"""
import asyncio
import hashlib
import json

from agent_wechat import cli, keys, mcp_budget, mcp_server, messages, private, reader, store, usecases, vector
from agent_wechat.usecases import _core
from test_reader_export_pipeline import PW, T0, enc_db
from test_vector import vec

ACCT = "wxid_testacct01_ab12"
CHAT = "user_a"


def _call(name, args):
    return json.loads(asyncio.run(mcp_server.server.call_tool(name, args)).content[0].text)


# ---------- 1. need_confirm 候选截断要说 ----------

def _account_env(monkeypatch, contacts=None):
    """合成账号目录；contacts 非空时同时写加密 contact.db。"""
    root = store.DB_PATH.parent / "xwechat_files"
    (root / ACCT / "db_storage").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(private, "CONTAINER", root.parent)
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    keys.save_cached_hex(private.bare_wxid(ACCT), PW.encode().hex())
    monkeypatch.setattr(reader, "_contact_cache", {"sig": None, "items": {}})
    if contacts:
        enc_db(root / ACCT / "db_storage" / "contact" / "contact.db", {
            "name2id": ("CREATE TABLE name2id (username TEXT)",
                        [(u,) for u, _r, _n in contacts]),
            "contact": ("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
                        "nick_name TEXT, delete_flag INTEGER)",
                        [(u, None, r, n, None) for u, r, n in contacts]),
            "chat_room": ("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, "
                          "owner TEXT, ext_buffer BLOB)", []),
        })
    return root


def _ctx(monkeypatch, n):
    contacts = [(f"user_{i}", f"同事{i}", None) for i in range(n)]
    _account_env(monkeypatch, contacts)
    return _core.ChatContext(ACCT)


def test_resolve_records_total_and_truncated(monkeypatch):
    over = _ctx(monkeypatch, 25).resolve("同事")
    assert len(over.candidates) == usecases.MAX_CANDIDATES and over.total == 25 and over.truncated
    exact = _ctx(monkeypatch, usecases.MAX_CANDIDATES).resolve("同事")
    assert len(exact.candidates) == usecases.MAX_CANDIDATES and exact.total == 10   # 恰好 10 个：total 照记
    assert not exact.truncated                                                 # 没截


def test_need_confirm_over_ten_says_truncated_and_how_to_continue(monkeypatch):
    nc = _ctx(monkeypatch, 25).resolve("同事")
    out = mcp_server._need_confirm(nc)
    assert len(out["need_confirm"]) == 10
    assert out["total"] == 25 and out["truncated"] is True
    assert "共 25 个" in out["hint"] and "前 10 个" in out["hint"]
    assert "username" in out["hint"] and "list_contacts(query=" in out["hint"]


def test_need_confirm_at_most_ten_keeps_its_shape(monkeypatch):
    nc = _ctx(monkeypatch, usecases.MAX_CANDIDATES).resolve("同事")
    out = mcp_server._need_confirm(nc)
    assert list(out) == ["need_confirm", "untrusted"] and len(out["need_confirm"]) == 10
    # 老的直接构造（不带 total）同样不多出键
    assert list(mcp_server._need_confirm(usecases.NeedConfirm(
        [usecases.Candidate("u_a", "张三", "direct")]))) == ["need_confirm", "untrusted"]


def test_cli_need_confirm_truncation_adds_total_to_stderr(monkeypatch, capsys):
    assert cli._need_confirm("同事", _ctx(monkeypatch, 25).resolve("同事")) == 1
    out, err = capsys.readouterr()
    assert len(json.loads(out)) == 10                 # stdout 候选 JSON 不变
    assert "（共 25 个，只列了前 10 个）" in err
    assert cli._need_confirm("同事", _ctx(monkeypatch, usecases.MAX_CANDIDATES).resolve("同事")) == 1
    _, err = capsys.readouterr()
    assert "共 " not in err and "只列了前" not in err


def test_get_recent_messages_ambiguous_over_ten_end_to_end(monkeypatch):
    _ctx(monkeypatch, 25)
    out = _call("get_recent_messages", {"contact": "同事", "account": ACCT})
    assert out["truncated"] is True and out["total"] == 25 and len(out["need_confirm"]) == 10


# ---------- 2. hybrid 单路命中不带 sources/ranks ----------

def _row(lid, content, *, ts=None, chat=CHAT, msg_type=messages.TYPE_TEXT):
    cm = hashlib.md5(chat.encode()).hexdigest()
    return messages.make_row(
        account=ACCT, chat_md5=cm, chat_id=chat, shard="message_0.db", local_id=lid,
        ts=T0 + lid if ts is None else ts, msg_type=msg_type, sender_id=chat,
        sender_name="张三", is_self=0, content=content, media_hint=None)


def _seed(rows):
    with store.open() as con:
        store.upsert_batch(con, rows)
        con.commit()


def _build_vector(embedder):
    con = vector.connect()
    try:
        vector.build_index(accounts=[ACCT], embedder=embedder)
    finally:
        con.close()


class _RouteEmbedder:
    """按文档标记出向量：query 恒指 hike 方向；文档只有带标记的才同向。"""

    def __init__(self, markers=()):
        self.markers = markers

    def embed(self, texts):
        return [vec(1.0) if any(m in t for m in self.markers) else vec(0.0, 1.0)
                for t in texts]

    def embed_query(self, text):
        return vec(1.0)


def test_hybrid_single_route_hits_drop_sources_and_ranks(monkeypatch):
    _account_env(monkeypatch)
    _seed([_row(i, f"会议记录{i}") for i in range(1, 4)])
    out = _call("search_messages", {"query": "会议", "account": ACCT})
    assert len(out["hits"]) == 3
    assert all(not {"sources", "ranks", "untrusted"} & set(h) for h in out["hits"])
    assert out["untrusted"] is True


def test_hybrid_single_non_keyword_route_also_dropped(monkeypatch):
    _account_env(monkeypatch)
    row = _row(1, "[图片]", msg_type=messages.TYPE_IMAGE)
    _seed([row])
    with store.open() as con:
        con.execute(
            "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
            " engine, created_at) VALUES (?,?,?,?, 'ocr', '隐藏文字', 'fake', 1)",
            (f"{row['msg_key']}|ocr", row["msg_key"], ACCT, CHAT))
        con.commit()
    out = _call("search_messages", {"query": "隐藏文字", "account": ACCT})
    assert len(out["hits"]) == 1
    hit = out["hits"][0]
    assert "sources" not in hit and "ranks" not in hit
    # 单路时省掉 sources/ranks 之后，识别文本的来源由 matched_in 与片段前缀保住（03-B）
    assert hit["matched_in"] == "ocr" and hit["snippet"].startswith("[OCR] ")


def test_hybrid_multiple_routes_keep_sources_and_ranks_on_every_hit(monkeypatch):
    _account_env(monkeypatch)
    _seed([_row(1, "爬山双路", ts=T0 + 1, chat="chat_both"),
           _row(2, "爬山单路", ts=T0 + 2, chat="chat_kw"),
           _row(3, "登山多义", ts=T0 + 3, chat="chat_sem")])
    emb = _RouteEmbedder(markers=("双路", "多义"))
    _build_vector(emb)
    monkeypatch.setattr(vector, "default_embedder", lambda: emb)
    out = _call("search_messages", {"query": "爬山", "account": ACCT})
    assert len(out["hits"]) == 3
    assert all("sources" in h and "ranks" in h for h in out["hits"])
    combos = {tuple(h["sources"]) for h in out["hits"]}
    assert combos == {("keyword", "semantic"), ("keyword",), ("semantic",)}


def test_hybrid_truncated_to_single_route_drops_sources_and_ranks(monkeypatch):
    _account_env(monkeypatch)
    _seed([_row(1, "爬山单路", ts=T0 + 100, chat="chat_kw"),
           _row(2, "登山多义", ts=T0 + 1, chat="chat_sem")])
    emb = _RouteEmbedder(markers=("多义",))
    _build_vector(emb)
    monkeypatch.setattr(vector, "default_embedder", lambda: emb)
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 0)
    out = _call("search_messages", {"query": "爬山", "account": ACCT})
    assert out["truncated"] is True and len(out["hits"]) == 1
    assert not {"sources", "ranks"} & set(out["hits"][0])


def test_hybrid_one_hit_with_two_routes_keeps_everything(monkeypatch):
    _account_env(monkeypatch)
    row = _row(1, "发票金额原文")
    _seed([row])
    with store.open() as con:
        con.execute(
            "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
            " engine, created_at) VALUES (?,?,?,?, 'ocr', '发票金额一百', 'fake', 1)",
            (f"{row['msg_key']}|ocr", row["msg_key"], ACCT, CHAT))
        con.commit()
    out = _call("search_messages", {"query": "发票金额", "account": ACCT})
    assert out["hits"][0]["sources"] == ["keyword", "derived"]


def test_description_says_sources_ranks_only_with_multiple_routes():
    desc = next(t.description for t in asyncio.run(mcp_server.server.list_tools())
                if t.name == "search_messages")
    assert "多路才含 sources/ranks" in desc
