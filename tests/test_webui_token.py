"""第八轮审查（工作台）修复的回归测试：访问令牌改走 URL fragment + 请求头（D8）、
`/api/derived` 的拒读会话在 SQL 里排除（F8）。合成索引、全程离线。"""
from __future__ import annotations

import hashlib
import http.client
import json
import threading
import urllib.parse

import pytest

import test_webui as tw
from agent_wechat import derived, messages, store, webui
from agent_wechat.scope import ReadScope

ACCT, CHAT, T0 = tw.ACCT, tw.CHAT, tw.T0
BLOCKED = "wxid_blocked"


@pytest.fixture()
def srv(tmp_path, monkeypatch):
    tw._env(tmp_path, monkeypatch)
    httpd = webui.create_server("127.0.0.1", 0)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield tw.Simple(port=httpd.server_address[1], token=httpd.aw_state.token,  # type: ignore[attr-defined]
                        tmp=tmp_path)
    finally:
        httpd.shutdown()
        httpd.server_close()


def _raw(port: int, path: str, headers: dict | None = None, *, method="GET", body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(method, urllib.parse.quote(path, safe="/?&=%#"), body=body,
                 headers=headers or {})
    res = conn.getresponse()
    raw = res.read()
    conn.close()
    return res, raw


# ---------------------------------------------------------------- D8 访问令牌

_API = (
    "/api/status",
    f"/api/chats?account={ACCT}",
    f"/api/timeline?account={ACCT}&chat={CHAT}",
    f"/api/search?account={ACCT}&q=消息",
    f"/api/derived?account={ACCT}",
    f"/api/diagnostics?account={ACCT}",
)


def test_api_requires_the_token_header(srv):
    for path in _API:
        res, _ = _raw(srv.port, path)
        assert res.status == 401, path
        res, _ = _raw(srv.port, path, {"X-AW-Token": "wrong"})
        assert res.status == 401, path
        res, raw = _raw(srv.port, path, {"X-AW-Token": srv.token})
        assert res.status == 200, (path, raw)
        assert res.getheader("Set-Cookie") is None, path


def test_a_cookie_without_the_header_is_rejected(srv):
    """cookie 不按端口隔离：本机任何端口上的服务都能从 Cookie 头读到它，所以不再认 cookie。"""
    cookie = {"Cookie": f"aw_token_{srv.port}={srv.token}"}
    for path in _API:
        assert _raw(srv.port, path, cookie)[0].status == 401, path


def test_no_cookie_is_ever_set_and_query_token_is_not_a_login(srv):
    for path in ("/", f"/?token={srv.token}", "/app.js", "/style.css"):
        res, raw = _raw(srv.port, path)
        assert res.status == 200, path
        assert res.getheader("Set-Cookie") is None, path
        assert srv.token.encode() not in raw, "静态资源不得带出令牌"


def test_static_assets_carry_no_data_and_need_no_token(srv):
    res, raw = _raw(srv.port, "/")
    assert res.status == 200 and res.getheader("Content-Security-Policy")
    assert b"aw-csrf" not in raw, "首页不再嵌任何令牌（谁都能 GET 到它）"


def test_frontend_reads_the_fragment_and_sends_the_header():
    js = webui._APP_JS
    assert "location.hash" in js
    assert "sessionStorage" in js
    assert "history.replaceState" in js
    assert "'X-AW-Token'" in js
    assert "document.cookie" not in js
    assert "请用终端里打印的链接打开" in js + webui._INDEX_HTML


def test_post_requires_token_header_and_origin(srv):
    origin = f"http://127.0.0.1:{srv.port}"
    body = json.dumps({"derivation_id": f"{tw._key(1)}|ocr"}).encode()
    ctype = {"Content-Type": "application/json"}
    res, _ = _raw(srv.port, "/api/derived/delete", {**ctype, "Origin": origin},
                  method="POST", body=body)
    assert res.status == 401, "缺令牌头必须拒绝"
    res, _ = _raw(srv.port, "/api/derived/delete",
                  {**ctype, "Origin": origin, "Cookie": f"aw_token_{srv.port}={srv.token}"},
                  method="POST", body=body)
    assert res.status == 401, "cookie 不算令牌"
    res, _ = _raw(srv.port, "/api/derived/delete", {**ctype, "X-AW-Token": srv.token},
                  method="POST", body=body)
    assert res.status == 403, "缺 Origin 必须拒绝"
    res, _ = _raw(srv.port, "/api/derived/delete",
                  {**ctype, "X-AW-Token": srv.token, "Origin": "http://evil.example"},
                  method="POST", body=body)
    assert res.status == 403
    res, raw = _raw(srv.port, "/api/derived/delete",
                    {**ctype, "X-AW-Token": srv.token, "Origin": origin},
                    method="POST", body=body)
    assert res.status == 200 and json.loads(raw)["status"] == "deleted"


def test_host_whitelist_still_applies_before_the_token(srv):
    res, _ = _raw(srv.port, "/api/status", {"Host": "evil.example", "X-AW-Token": srv.token})
    assert res.status == 421
    res, _ = _raw(srv.port, "/", {"Host": "evil.example"})
    assert res.status == 421


def test_serve_prints_and_opens_the_fragment_link(tmp_path, monkeypatch, capsys):
    tw._env(tmp_path, monkeypatch, seed=False)
    made = []
    real = webui.create_server

    def fake_create(host, port):
        h = real(host, 0)
        made.append(h)

        def stop():
            raise KeyboardInterrupt
        h.serve_forever = stop                     # type: ignore[method-assign]
        return h
    monkeypatch.setattr(webui, "create_server", fake_create)
    import webbrowser
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", opened.append)
    webui.serve(0, open_browser=True)
    h = made[0]
    url = f"http://127.0.0.1:{h.server_address[1]}/#token={h.aw_state.token}"  # type: ignore[attr-defined]
    out = capsys.readouterr().out
    assert url in out and "?token=" not in out
    assert opened == [url]


# ---------------------------------------------------------------- F8 /api/derived

def _seed_blocked_derived(n: int) -> None:
    """拒读会话里塞 n 条比允许会话更新的派生行（真名与退化 id 各一半，后者无源消息行）。"""
    md5 = hashlib.md5(BLOCKED.encode()).hexdigest()
    with store.open() as con:
        for i in range(n):
            key = messages.row_key(ACCT, md5, "message_0.db", 100 + i, T0 + 100 + i)
            chat_id = BLOCKED if i % 2 == 0 else f"md5:{md5}"
            con.execute(
                "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id,"
                " kind, text, engine, status, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (f"{key}|ocr", key, ACCT, chat_id, "ocr", f"不该出现{i}", "fake", "auto",
                 1000 + i))
        con.commit()


def test_list_derived_excludes_chats_in_sql(srv):
    _seed_blocked_derived(4)
    res = derived.list_derived(ACCT, limit=2, scope=ReadScope((BLOCKED,)))
    assert res["total"] == 1
    assert [it["chat_id"] for it in res["items"]] == [CHAT]
    # 退化形态写进拒读名单也一样排除
    md5 = hashlib.md5(BLOCKED.encode()).hexdigest()
    res = derived.list_derived(ACCT, limit=2, scope=ReadScope((f"md5:{md5}",)))
    assert [it["chat_id"] for it in res["items"]] == [CHAT]
    # 不传时行为不变
    assert derived.list_derived(ACCT, limit=10)["total"] == 5


def test_api_derived_window_is_not_eaten_by_denied_chats(srv, monkeypatch):
    _seed_blocked_derived(4)
    monkeypatch.setenv("AGENT_WECHAT_DENY", BLOCKED)
    res, raw = _raw(srv.port, f"/api/derived?account={ACCT}&limit=2",
                    {"X-AW-Token": srv.token})
    data = json.loads(raw)
    assert res.status == 200
    assert data["total"] == 1 and [it["chat_id"] for it in data["items"]] == [CHAT]
    assert "不该出现" not in raw.decode()
