"""Phase 07：本地工作台的接口、分页与安全故障测试（合成索引，不联网）。"""
from __future__ import annotations

import hashlib
import http.client
import json
import sys
import threading
import urllib.parse
from types import SimpleNamespace

import pytest

from agent_wechat import account as account_mod
from agent_wechat import derived, errors, media, messages, private, store, webui

ACCT = "wxid_testacct01_ab12"
CHAT = "wxid_friend01"
T0 = 1700000000


def _key(lid: int) -> str:
    return messages.row_key(ACCT, hashlib.md5(CHAT.encode()).hexdigest(),
                            "message_0.db", lid, T0 + lid)   # 与 _env 里那一行的 ts 同源


def _env(tmp_path, monkeypatch, *, seed=True):
    wx = tmp_path / "wx"
    (wx / ACCT / "db_storage").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "home")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "home" / "index.db")
    monkeypatch.delenv("AGENT_WECHAT_DENY", raising=False)
    monkeypatch.setattr(webui.account_mod, "status", lambda: account_mod.AccountStatus(
        running=False, current=None, accounts=[], pid=None))
    if seed:
        rows = [messages.make_row(
            account=ACCT, chat_md5=hashlib.md5(CHAT.encode()).hexdigest(),
            chat_id=CHAT, shard="message_0.db", local_id=i, ts=T0 + i,
            msg_type=1, sender_id=None, sender_name=None, is_self=0,
            content=f"第{i}条消息", media_hint=None) for i in range(1, 6)]
        with store.open() as con:
            store.upsert_batch(con, rows)
            con.execute("INSERT INTO display_names VALUES (?,?,?,?)",
                        (ACCT, CHAT, CHAT, "张三"))
            con.execute(
                "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id,"
                " kind, text, engine, source, quality, status, created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (f"{_key(1)}|ocr", _key(1), ACCT, CHAT, "ocr", "截图里的字",
                 "fake", "/tmp/x.png", 0.8, "auto", 1))
            con.commit()


@pytest.fixture()
def srv(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    httpd = webui.create_server("127.0.0.1", 0)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield Simple(port=port, token=httpd.aw_state.token, tmp=tmp_path)
    finally:
        httpd.shutdown()
        httpd.server_close()


class Simple:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _req(s: Simple, path: str, *, method="GET", headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", s.port, timeout=5)
    hdrs = dict(headers or {})
    if path.startswith("/api/"):
        hdrs.setdefault("X-AW-Token", s.token)    # 前端 `api()` 每次都带；缺 token 的用例显式给 None
    hdrs = {k: v for k, v in hdrs.items() if v is not None}
    payload = None
    if body is not None:
        payload = json.dumps(body).encode()
        hdrs.setdefault("Content-Type", "application/json")
    conn.request(method, urllib.parse.quote(path, safe="/?&=%"), body=payload,
                 headers=hdrs)
    res = conn.getresponse()
    raw = res.read()
    conn.close()
    return res, raw


def _json(res, raw):
    return json.loads(raw)


# ---------------------------------------------------------------- 静态面

def test_index_has_csp_and_notice(srv):
    res, raw = _req(srv, "/")
    assert res.status == 200
    assert res.getheader("Content-Security-Policy")
    assert res.getheader("Cache-Control") == "no-store"
    text = raw.decode()
    assert "不要截图外传" in text and srv.token not in text


def test_assets_are_served_without_filesystem_access(srv):
    res, raw = _req(srv, "/app.js")
    assert res.status == 200 and b"textContent" in raw
    assert b"innerHTML" not in raw, "前端不许拼 HTML（XSS）"
    res, _ = _req(srv, "/style.css")
    assert res.status == 200


def test_path_traversal_and_unknown_paths_are_404(srv):
    for path in ("/../index.db", "/index.db", "/app/../../etc/passwd", "/nope"):
        res, _ = _req(srv, path)
        assert res.status == 404, path


# ---------------------------------------------------------------- 安全面

def test_dns_rebinding_is_rejected(srv):
    res, body = _req(srv, "/api/status", headers={"Host": "evil.example:80"})
    assert res.status == 421


def test_get_api_requires_csrf_token(srv):
    """跨站的简单 GET 带着本机 Host 也能打进来（Host 校验只防 DNS rebinding）：
    读接口同样要 token，否则任意网页都能触发检索 / 模型加载 / 诊断。"""
    for path in ("/api/status", f"/api/chats?account={ACCT}",
                 f"/api/search?account={ACCT}&q=abc"):
        res, _ = _req(srv, path, headers={"X-AW-Token": None})
        assert res.status == 401, path
        res, _ = _req(srv, path, headers={"X-AW-Token": "wrong"})
        assert res.status == 401, path
    res, _ = _req(srv, "/api/status")
    assert res.status == 200


def test_frontend_sends_the_csrf_header_on_every_api_call(srv):
    """前端只有一个出口 `api()`：它不带头，整页功能就全挂在 403 上。"""
    _res, raw = _req(srv, "/app.js")
    assert b"'X-AW-Token': token" in raw


def test_post_requires_origin_and_csrf(srv):
    res, _ = _req(srv, "/api/derived/delete", method="POST",
                  body={"derivation_id": f"{_key(1)}|ocr"})
    assert res.status == 403, "缺 Origin 必须拒绝"

    res, _ = _req(srv, "/api/derived/delete", method="POST",
                  headers={"Origin": "http://127.0.0.1:%d" % srv.port, "X-AW-Token": None},
                  body={"derivation_id": f"{_key(1)}|ocr"})
    assert res.status == 401, "缺令牌必须拒绝"

    bad = _req(srv, "/api/derived/delete", method="POST",
               headers={"Origin": f"http://127.0.0.1:{srv.port}",
                        "X-AW-Token": "wrong"},
               body={"derivation_id": f"{_key(1)}|ocr"})
    assert bad[0].status == 401


def test_unsupported_methods_are_405(srv):
    res, _ = _req(srv, "/api/status", method="PUT")
    assert res.status == 405


def test_accounts_are_explicit_and_validated(srv):
    res, body = _req(srv, "/api/chats")
    assert res.status == 400 and "account" in _json(res, body)["error"]
    res, body = _req(srv, "/api/chats?account=wxid_other")
    assert res.status == 400 and "账号目录不存在" in _json(res, body)["error"]


def test_read_only_ui_never_creates_an_index(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch, seed=False)
    httpd = webui.create_server("127.0.0.1", 0)
    s = Simple(port=httpd.server_address[1], token=httpd.aw_state.token, tmp=tmp_path)
    t = threading.Thread(target=httpd.serve_forever, daemon=True); t.start()
    try:
        res, body = _req(s, "/api/status")
        assert _json(res, body)["index_exists"] is False
        res, body = _req(s, f"/api/chats?account={ACCT}")
        assert res.status == 400 and "本地索引还不存在" in _json(res, body)["error"]
        deleted = _req(s, "/api/derived/delete", method="POST", body={"derivation_id": "x"},
                       headers={"Origin": f"http://127.0.0.1:{s.port}"})
        assert deleted[0].status == 400 and _json(*deleted) == _json(res, body), "同一句话、同一个下一步"
        assert _json(*deleted)["hint"]
        assert not store.DB_PATH.exists(), "只读接口不得建库"
    finally:
        httpd.shutdown(); httpd.server_close()


# ---------------------------------------------------------------- 数据面

def test_chats_and_timeline_are_bounded_and_paginated(srv):
    res, body = _req(srv, f"/api/chats?account={ACCT}")
    data = _json(res, body)
    assert data["chats"][0]["chat_id"] == CHAT and data["chats"][0]["display"] == "张三"

    res, body = _req(srv, f"/api/timeline?account={ACCT}&chat={CHAT}&limit=2")
    page1 = _json(res, body)
    assert len(page1["messages"]) == 2 and page1["next_cursor"]
    assert page1["messages"][0]["ts"] > page1["messages"][1]["ts"]

    c = page1["next_cursor"]
    res, body = _req(srv, f"/api/timeline?account={ACCT}&chat={CHAT}&limit=2"
                            f"&ts={c['ts']}&local_id={c['local_id']}")
    page2 = _json(res, body)
    assert {m["msg_key"] for m in page1["messages"]}.isdisjoint(
        {m["msg_key"] for m in page2["messages"]})


def test_search_is_bounded_and_respects_deny_list(srv, monkeypatch):
    res, body = _req(srv, f"/api/search?account={ACCT}&q=消息&limit=999")
    data = _json(res, body)
    assert data["hits"] and data["budget"]["limit"] == 100

    monkeypatch.setenv("AGENT_WECHAT_DENY", CHAT)
    res, body = _req(srv, f"/api/search?account={ACCT}&q=消息&limit=5")
    assert _json(res, body)["hits"] == []


def test_evidence_returns_full_text_and_refuses_tombstones(srv):
    res, body = _req(srv, f"/api/evidence?account={ACCT}&key={_key(1)}")
    ctx = _json(res, body)
    assert ctx["messages"][0]["content"] == "第1条消息"

    with store.open() as con:
        con.execute("INSERT INTO exclusions.excluded(msg_key, account, chat_md5,"
                    " excluded_at) VALUES(?,?,?,1)", (_key(2), ACCT, "m" * 32))
        con.commit()
    res, body = _req(srv, f"/api/evidence?account={ACCT}&key={_key(2)}")
    assert res.status == 400 and "销毁" in _json(res, body)["error"]


def test_derived_list_and_delete_via_post(srv):
    res, body = _req(srv, f"/api/derived?account={ACCT}")
    items = _json(res, body)["items"]
    assert items and items[0]["text"] == "截图里的字"

    headers = {"Origin": f"http://127.0.0.1:{srv.port}"}
    res, body = _req(srv, "/api/derived/delete", method="POST", headers=headers,
                     body={"derivation_id": f"{_key(1)}|ocr"})
    assert _json(res, body)["status"] == "deleted"

    res, body = _req(srv, f"/api/derived?account={ACCT}")
    assert all(i["status"] == "deleted" for i in _json(res, body)["items"])
    with store.open() as con:
        assert con.execute("SELECT count(*) FROM derived_tombstone").fetchone()[0] == 1


def test_media_paths_are_reduced_to_basenames():
    # 形状照抄 `/api/media` 真实交来的 asdict(MessageMediaResult)：states[] + out_dir。
    data = {"chat_id": CHAT, "out_dir": "/" + "Users/example/secret/media",
            "states": [{"msg_key": "k", "status": "exported",
                        "path": "/" + "Users/example/secret/a.png"}]}
    out = webui._strip_paths(data)
    assert out["states"][0]["path"] == "a.png"
    assert out["out_dir"] == "media"


def test_media_route_does_not_leak_absolute_paths(srv):
    res, raw = _req(srv, f"/api/media?account={ACCT}&chat={CHAT}&key={_key(1)}")
    assert res.status == 200, raw
    assert str(srv.tmp) not in raw.decode()


def test_responses_do_not_leak_absolute_paths(srv):
    for path in (f"/api/chats?account={ACCT}",
                 f"/api/timeline?account={ACCT}&chat={CHAT}",
                 f"/api/search?account={ACCT}&q=消息",
                 f"/api/evidence?account={ACCT}&key={_key(1)}",
                 f"/api/diagnostics?account={ACCT}"):
        _, raw = _req(srv, path)
        assert str(srv.tmp) not in raw.decode(), path


def test_diagnostics_scrubs_sync_state_error_paths(srv):
    """`/api/diagnostics` 的 sync_state.error 是自由文本，可能带本机绝对路径；按错误信封口径脱敏。"""
    home = str(store.DB_PATH.parent)
    with store.open() as con:
        store.record_sync_state(con, ACCT, started_at=1, finished_at=2, status="failed",
                                error=f"读取不了 {home}/secret/index.db", stats="{}")
        con.commit()
    res, raw = _req(srv, f"/api/diagnostics?account={ACCT}")
    assert res.status == 200
    assert home not in raw.decode()


def test_server_refuses_non_loopback_bind():
    with pytest.raises(errors.ScopeDenied):
        webui.create_server("0.0.0.0", 0)


def test_server_refuses_a_hostname_instead_of_a_traceback():
    """`--host localhost`：`ipaddress` 抛的裸 ValueError 此前会印一整屏 traceback。"""
    with pytest.raises(errors.ScopeDenied, match="不是一个 IP 地址") as ei:
        webui.create_server("localhost", 0)
    assert "127.0.0.1" in (ei.value.hint or "")


def test_serve_on_ipv6_loopback_prints_a_bracketed_url(monkeypatch, capsys):
    """`--host ::1`：地址要原样交给 create_server，URL 里的 IPv6 要加方括号。"""
    seen = []

    class _Stop(Exception):
        pass

    class _Fake:
        server_address = ("::1", 8765)
        aw_state = type("S", (), {"token": "tok"})()

        def serve_forever(self):
            raise _Stop

        def server_close(self):
            pass

    def _create(host, port):
        seen.append((host, port))
        return _Fake()

    monkeypatch.setattr(webui, "create_server", _create)
    with pytest.raises(_Stop):
        webui.serve(0, host="::1")
    assert seen == [("::1", 0)]
    assert "http://[::1]:8765/#token=tok" in capsys.readouterr().out


def test_context_with_a_chat_id_contact_needs_no_wechat_key(srv):
    """contact 已是 chat_id 时不得去读密钥：本环境没有 passphrase 缓存，读即抛。

    MCP `get_message_context` 的 contact 是必填——此前只要给了它（哪怕是 wxid），这个
    只读索引的工具就离不开微信密钥，而 CLI 不带 `--contact` 时完全不需要。
    """
    from agent_wechat import usecases
    res = usecases.message_context(_key(1), contact=CHAT, account=ACCT)
    assert res["chat_id"] == CHAT


def test_message_content_is_never_rewritten_by_path_scrubbing(srv):
    """工作台是**只读**的：正文/片段里出现本机路径也不许改写。

    回归对象：`_strip_paths` 一度对所有字符串替换「已知根」，于是正文
    `我的资料在 /Users/…/.agent-wechat` 在页面上变成 `我的资料在 .agent-wechat`——
    展示层篡改聊天内容。夹具必须让内容**含有**数据目录路径，否则这条测不出来。
    """
    home = str(store.DB_PATH.parent)
    with store.open() as con:
        con.execute("UPDATE messages SET content=? WHERE local_id=1",
                    (f"备份在 {home}/media 里",))
        con.commit()

    res, raw = _req(srv, f"/api/evidence?account={ACCT}&key={_key(1)}")
    assert _json(res, raw)["messages"][0]["content"] == f"备份在 {home}/media 里"


def test_error_envelopes_do_not_carry_absolute_paths(tmp_path, monkeypatch):
    """错误文案是自由文本，按键名截不住——两个已知根要换成末段（工作台在浏览器里）。"""
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "home")
    text = f"数据目录不可用：{private.HOME_DIR}"
    out = webui._scrub_abs_paths(text)
    assert str(private.HOME_DIR) not in out
    assert webui._scrub_abs_paths(None) is None


def test_strip_paths_keeps_relative_paths(srv):
    """`path` 键下的相对逻辑路径（媒体页的 `../image/…`）不许截成 basename。"""
    data = {"states": [{"path": "../image/2026-09/a.jpg"}], "out_dir": "/abs/dir"}
    out = webui._strip_paths(data)
    assert out["states"][0]["path"] == "../image/2026-09/a.jpg"
    assert out["out_dir"] == "dir"


def test_post_error_envelope_has_the_same_shape_as_get(srv):
    """GET 与 POST 的错误信封必须是同一份（`to_payload` + 路径遮蔽）。

    回归对象：POST 分支曾手写 `{"error": str(exc)}`——没有 `redact`、没有 `hint`，
    与 GET 那份两套形状；下一次谁在这里抛一个带密钥或路径的异常就漏了。
    """
    headers = {"Origin": f"http://127.0.0.1:{srv.port}"}
    res, body = _req(srv, "/api/derived/delete", method="POST", headers=headers,
                     body={"derivation_id": "nope"})
    data = _json(res, body)
    assert res.status == 400 and "error" in data
    assert data.get("hint"), "项目异常必须带下一步指引（与 GET 同一份信封）"


@pytest.mark.parametrize("body", [[1], 1, "x"])
def test_a_non_object_post_body_is_a_400_not_a_dropped_connection(srv, body):
    headers = {"Origin": f"http://127.0.0.1:{srv.port}"}
    res, raw = _req(srv, "/api/derived/delete", method="POST", headers=headers, body=body)
    assert res.status == 400 and "JSON 对象" in _json(res, raw)["error"]


@pytest.mark.parametrize("path", [
    f"/api/search?account={ACCT}&q=消息&after=99999999999999999999",
    f"/api/timeline?account={ACCT}&chat={CHAT}&ts=99999999999999999999&local_id=1",
])
def test_out_of_range_integers_are_a_400_not_a_dropped_connection(srv, path):
    res, raw = _req(srv, path)
    assert res.status == 400 and "超出范围" in _json(res, raw)["error"]


def test_timeline_cursor_keeps_same_second_rows_from_different_shards(tmp_path, monkeypatch):
    from helpers import mk_row
    _env(tmp_path, monkeypatch, seed=False)
    rows = [mk_row(ACCT, CHAT, 1, str(i), shard=f"message_{i}.db", ts=T0)
            for i in range(3)]
    with store.open() as con:
        store.upsert_batch(con, rows)
    qs = {"account": [ACCT], "chat": [CHAT], "limit": ["1"]}
    for i in (2, 1, 0):
        page = webui._route("/api/timeline", qs)
        assert [r["content"] for r in page["messages"]] == [str(i)]
        if i:
            qs.update(urllib.parse.parse_qs(urllib.parse.urlencode(page["next_cursor"])))
    assert page["next_cursor"] is None


def test_chats_applies_deny_before_the_hard_limit(tmp_path, monkeypatch):
    from helpers import mk_row
    _env(tmp_path, monkeypatch)
    blocked = [f"blocked{i}@chatroom" for i in range(100)]
    with store.open() as con:
        store.upsert_batch(con, [mk_row(ACCT, chat, 1, "x", ts=T0 + 100 + i)
                                 for i, chat in enumerate(blocked)])
    monkeypatch.setenv("AGENT_WECHAT_DENY", ",".join(blocked))
    page = webui._route("/api/chats", {"account": [ACCT], "limit": ["100"]})
    assert [c["chat_id"] for c in page["chats"]] == [CHAT]


def test_search_says_whether_the_results_are_complete(srv):
    """页面的「没有给全」提示读的是接口这个键。"""
    def search(limit: int) -> dict:
        res, body = _req(srv, f"/api/search?account={ACCT}&mode=keyword&limit={limit}&q="
                              + urllib.parse.quote("条消息"))
        return _json(res, body)

    assert search(2)["truncated"] is True
    assert search(20)["truncated"] is False


# ---------------------------------------------------------------- 终端与断开的连接

def test_serve_flushes_the_link_before_blocking(monkeypatch):
    """stdout 是管道时缓冲不刷，带令牌的链接要等进程退出才看得到，而它只印在这一处。"""
    events: list[tuple[str, str]] = []

    class Out:
        def write(self, text):
            events.append(("write", text))

        def flush(self):
            events.append(("flush", ""))

    fake = SimpleNamespace(server_address=("127.0.0.1", 1), aw_state=SimpleNamespace(token="tok"),
                           serve_forever=lambda: events.append(("serve", "")),
                           server_close=lambda: None)
    monkeypatch.setattr(webui, "create_server", lambda host, port: fake)
    monkeypatch.setattr(sys, "stdout", Out())
    webui.serve(1)
    kinds = [kind for kind, _ in events]
    assert "#token=tok" in "".join(text for _, text in events)
    assert "flush" in kinds[:kinds.index("serve")]


def _handler_that_cannot_write(path: str, exc: OSError, writes: list):
    handler = webui._Handler.__new__(webui._Handler)

    def write(data):
        writes.append(data)
        raise exc

    handler.wfile = SimpleNamespace(write=write)
    handler.server = SimpleNamespace(aw_state=SimpleNamespace(port=1, token="tok"))
    handler.path, handler.command, handler.request_version = path, "GET", "HTTP/1.1"
    handler.requestline = f"GET {path} HTTP/1.1"
    handler.client_address = ("127.0.0.1", 1)
    handler.headers = {"Host": "127.0.0.1:1", "X-AW-Token": "tok"}
    return handler


@pytest.mark.parametrize("path", ["/", "/api/status"])
@pytest.mark.parametrize("exc", [BrokenPipeError, ConnectionResetError, ConnectionAbortedError])
def test_a_closed_connection_is_ignored_and_not_written_twice(monkeypatch, path, exc):
    monkeypatch.setattr(webui, "_route", lambda *a: {})
    writes: list = []
    _handler_that_cannot_write(path, exc(), writes).do_GET()
    assert len(writes) == 1


def test_other_write_errors_still_surface():
    writes: list = []
    with pytest.raises(OSError, match="磁盘"):
        _handler_that_cannot_write("/", OSError("磁盘"), writes).do_GET()
