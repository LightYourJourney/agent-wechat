"""本地只读工作台（Phase 07）。

**默认关闭**：只有显式运行 `agent-wechat ui` 才会起服务；进程退出即关闭。
**只监听 loopback**，并把 Host/Origin 钉死在本机——防 DNS rebinding 与跨站请求。
**凭访问令牌进门**：令牌只出现在终端打印的链接的 fragment 里（`/#token=…`，fragment 不发给
服务器），前端存进 sessionStorage（按源隔离，含端口）、每个 `/api/*` 请求以 `X-AW-Token` 头带上；
没有它，接口一律 401——loopback 挡不住本机的其他账户与进程。不用 cookie：cookie 不按端口隔离，
本机别的端口上起的服务被打开时就能从 Cookie 头读走它。页面/脚本/样式不含数据与令牌，不鉴权。
**不服务任何文件系统路径**：页面/脚本/样式都是本模块里的字符串，`/../index.db`
这类请求一律 404（没有路径拼接这条路）。**不写访问日志**：查询串本身就是敏感内容。

前端只拿**有界分页**（时间线/会话/检索都有上限），不整库下发；所有文本都经
`textContent` 渲染，不拼 HTML。
"""
from __future__ import annotations

import contextlib
import dataclasses
import hmac
import ipaddress
import json
import os
import pathlib
import secrets
import socket
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import account as account_mod
from . import derived, errors, private, retrieval, store, sync, usecases
from .scope import from_env

DEFAULT_PORT = 8765
MAX_LIMIT = 100
MAX_QUERY = 200

_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; "
        "connect-src 'self'; img-src 'none'; base-uri 'none'; "
        "frame-ancestors 'none'")

_INDEX_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>agent-wechat 本地工作台</title>
<link rel="stylesheet" href="/style.css"></head>
<body>
<header>
  <h1>agent-wechat 本地工作台</h1>
  <p class="warn">这里会显示你的聊天内容。仅在本机使用，不要截图外传；
  页面不联网、不写浏览器缓存。MCP 的本地 stdio 也不等于内容不会进入云端模型。</p>
</header>
<p id="noauth" class="warn" hidden>请用终端里打印的链接打开（`agent-wechat ui` 启动时印出的
带 #token= 的地址）。</p>
<p id="error" role="alert"></p>
<main>
<section>
  <h2>账号 / 会话</h2>
  <label>账号 <select id="account"></select></label>
  <span id="scope" class="meta"></span>
  <label>会话 <input id="chat" list="chats" placeholder="从列表选择，或填 wxid / 群 id">
    <datalist id="chats"></datalist></label>
  <button id="loadChats">刷新会话</button>
</section>
<section>
  <h2>检索</h2>
  <label>关键词 <input id="q" maxlength="200"></label>
  <label>模式 <select id="mode">
    <option>hybrid</option><option>keyword</option><option>semantic</option>
  </select></label>
  <label>起 <input id="after" type="date"></label>
  <label>止 <input id="before" type="date"></label>
  <label>条数 <input id="limit" type="number" min="1" max="100" value="20"></label>
  <button id="search">检索</button>
</section>
<section><h2>结果</h2><ol id="hits"></ol></section>
<section><h2>证据 / 上下文</h2><div id="evidence"></div></section>
<section>
  <h2>时间线</h2>
  <div id="timeline"></div><button id="older" disabled>加载更早</button>
</section>
<section><h2>状态</h2><pre id="status"></pre></section>
</main>
<script src="/app.js"></script></body></html>"""

_STYLE = """body{font:14px/1.5 -apple-system,system-ui,sans-serif;margin:0;padding:16px;
max-width:980px}header .warn{background:#fff3cd;padding:8px;border-radius:6px}
section{border-top:1px solid #ddd;margin-top:16px;padding-top:8px}
label{display:inline-block;margin:4px 8px 4px 0}input,select{padding:4px}
#hits li,#timeline div{cursor:pointer;padding:4px;border-bottom:1px solid #eee}
#hits li:hover{background:#f4f4f4}.meta{color:#777;font-size:12px}
pre{white-space:pre-wrap}"""

_APP_JS = r"""'use strict';
const $ = (id) => document.getElementById(id);
// 访问令牌在终端链接的 fragment 里（不发给服务器）：读出存进 sessionStorage（按源隔离，含端口），
// 随即从地址栏抹掉，不留在历史里。此后每个接口请求以 X-AW-Token 头带上。
// 浏览器禁止站点存储时读写 sessionStorage 会抛 SecurityError：退回本页内存，别让整个脚本中止。
let token = null;
let storageOk = true;       // 存储被禁时刷新会丢令牌：提示里要说清，否则用户以为链接失效了
try { token = sessionStorage.getItem('aw_token'); } catch (e) { storageOk = false; }
function takeTokenFromHash() {
  if (!location.hash.startsWith('#token=')) return false;
  // 只取合法字符前缀：终端可能把紧跟链接的标点也圈进来；不管取没取到都抹掉地址栏
  const m = /^#token=([A-Za-z0-9_-]+)/.exec(location.hash);
  history.replaceState(null, '', location.pathname + location.search);
  if (!m) return false;
  token = m[1];
  try { sessionStorage.setItem('aw_token', token); } catch (e) { storageOk = false; /* 只留在本页内存 */ }
  return true;
}
function needLink() {
  $('noauth').hidden = false;
  const n = $('noauth');
  if (storageOk || n.dataset.storage) return;      // 每个 401 都会调到这里：只追加一次
  n.dataset.storage = '1';
  n.textContent += '浏览器禁止了本站存储，令牌只保存在当前页面里：' +
    '刷新或新开标签页后需要重新用终端里的链接打开。';
}
let cursor = null;
const fmt = (ts) => new Date(ts * 1000).toLocaleString();
// 索引里还留着、微信里已经删了的消息（接口只在为真时给 source_deleted）：元信息行尾标出来
const deletedNote = (m) => (m.source_deleted ? ' · 微信里已删除' : '');
function el(tag, text, cls) {
  const n = document.createElement(tag);
  if (text !== undefined && text !== null) n.textContent = text;
  if (cls) n.className = cls;
  return n;
}
// 每个区域只接收最后一次请求的结果。切换账号时连已经返回、尚在解析的响应也作废。
const requests = new Map();
function clearPanel(id) {
  requests.get(id)?.abort();
  requests.delete(id);
  $(id).replaceChildren();
}
async function run(id, render) {
  requests.get(id)?.abort();
  const controller = new AbortController();
  requests.set(id, controller);
  $('error').textContent = '';
  try {
    await render(controller.signal);
  } catch (e) {
    if (!controller.signal.aborted) $('error').textContent = String(e);
  } finally {
    if (requests.get(id) === controller) requests.delete(id);
  }
}
async function api(path, signal) {
  const res = await fetch(path, {signal, headers: {'X-AW-Token': token}});
  const body = await res.json();
  signal.throwIfAborted();
  if (res.status === 401) needLink();
  if (!res.ok) throw new Error((body.error || res.status) + (body.hint ? '（' + body.hint + '）' : ''));
  return body;
}
// 页面上所有查询共用的账号就是下拉框当前的值，且每个请求在**发出时**取一次、渲染前核对：
// 页面显示（#scope）、请求参数、渲染结果三者必然同一个账号。空值 = 还没选。
function acct() { return $('account').value; }
function showScope() {
  const a = acct();
  $('scope').textContent = a ? '查询账号：' + a : '查询账号：未选择';
}
// 没有账号就不发请求：多账号而确认不了当前登录账号时，由用户自己选，页面不替他猜。
function needAccount() {
  if (acct()) return false;
  $('error').textContent = '请先选择账号（无法确认微信当前登录的是哪个账号）';
  return true;
}
// 响应回来时账号已经换了（abort 没赶上、或下拉框被直接改写）：丢掉，不渲染。
const stale = (account) => account !== acct();
function params(obj) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(obj)) if (v !== '' && v != null) q.set(k, v);
  return q.toString();
}
async function loadAccounts(signal) {
  const s = await api('/api/status', signal);
  const sel = $('account');
  const opts = s.accounts.map((a) => {
    const o = el('option', a + (a === s.current ? '（当前登录）' : ''));
    o.value = a;
    return o;
  });
  // 有账号却没有可确认的默认：放一个空的占位项并选中它——否则下拉框会静默落在第一个账号上
  if (!s.default_account && s.accounts.length) {
    const o = el('option', '请选择账号');
    o.value = '';
    opts.unshift(o);
  }
  sel.replaceChildren(...opts);
  sel.value = s.default_account || '';
  $('status').textContent = JSON.stringify(s, null, 2);
  showScope();
  if (acct() && s.index_exists) run('chats', loadChats);
  else if (!acct() && s.accounts.length) $('error').textContent = '请先选择账号（无法确认微信当前登录的是哪个账号）';
}
async function loadChats(signal) {
  const account = acct();
  if (!account) return;
  const res = await api('/api/chats?' + params({account, q: $('chat').value}), signal);
  if (stale(account)) return;
  $('chats').replaceChildren(...res.chats.map((c) => {
    const o = el('option'); o.value = c.chat_id; o.label = c.display + ' (' + c.messages + ')';
    return o;
  }));
}
// 日期输入是本地日历日：直接解析 'YYYY-MM-DD' 字符串按 UTC 零点算（东八区漏掉当天 0–8 点），
// 且服务端的 before 是开区间——「止」要取次日本地零点，当天才整天包含在内。
function dayStart(str, addDays) {
  const [y, m, d] = str.split('-').map(Number);
  return new Date(y, m - 1, d + addDays).getTime() / 1000;
}
async function doSearch(signal) {
  const account = acct();
  if (needAccount()) return;
  $('hits').replaceChildren();
  clearPanel('evidence');
  const after = $('after').value ? dayStart($('after').value, 0) : null;
  const before = $('before').value ? dayStart($('before').value, 1) : null;
  const res = await api('/api/search?' + params({
    account, chat: $('chat').value, q: $('q').value,
    mode: $('mode').value, limit: $('limit').value, after, before }), signal);
  if (stale(account)) return;
  const items = res.hits.map((h) => {
    const li = el('li');
    li.append(el('div', h.snippet));
    li.append(el('div', fmt(h.ts) + ' · ' + (h.sender || '?') + ' · ' + h.sources.join('+') +
                 deletedNote(h), 'meta'));
    li.addEventListener('click', () => showEvidence(h.msg_key));
    return li;
  });
  $('hits').replaceChildren(...items);
  if (!items.length) $('hits').append(el('li', res.capped_hint ? '看过的候选里没有命中' : '没有命中', 'meta'));
  // 没给全要说出来：只列出条数上限内的几条时，页面上看不出后面还有
  if (res.truncated) {
    $('hits').append(el('li', '结果没有给全：调大条数（最多 100），或缩小时间范围、换更具体的关键词', 'meta'));
  }
  if (res.capped_hint) $('hits').append(el('li', res.capped_hint, 'meta'));
  if (res.hint) $('hits').append(el('li', res.hint, 'meta'));
  if (res.degraded.length) $('hits').append(el('li', '降级：' + JSON.stringify(res.degraded), 'meta'));
}
function showEvidence(msgKey) {
  clearPanel('evidence');
  return run('evidence', signal => loadEvidence(msgKey, signal));
}
async function loadEvidence(msgKey, signal) {
  const account = acct();
  if (needAccount()) return;
  const res = await api('/api/evidence?' + params({account, key: msgKey}), signal);
  if (stale(account)) return;
  const box = $('evidence');
  box.replaceChildren(...res.messages.map((m) => {
    const d = el('div');
    d.append(el('div', fmt(m.time) + ' · ' + (m.sender || '?') + ' · ' + m.msg_key + deletedNote(m), 'meta'));
    d.append(el('div', m.content));
    return d;
  }));
  const chatId = res.chat_id || $('chat').value;
  if (chatId) {
    try {
      const media = await api('/api/media?' + params({account, key: msgKey, chat: chatId}), signal);
      if (stale(account)) return;
      box.append(el('pre', JSON.stringify(media, null, 2)));
    } catch (e) {
      if (!signal.aborted) box.append(el('div', '媒体状态查询失败：' + String(e), 'meta'));
    }
  }
}
async function loadTimeline(signal) {
  const account = acct();
  if (needAccount()) return;
  const q = {account, chat: $('chat').value, limit: 30, ...cursor};
  $('older').disabled = true;
  let res;
  try {
    res = await api('/api/timeline?' + params(q), signal);
  } finally {
    if (!signal.aborted) $('older').disabled = !cursor;
  }
  if (stale(account)) return;
  const rows = res.messages.map((m) => {
    const d = el('div');
    d.append(el('div', fmt(m.ts) + ' · ' + (m.sender || '?') + deletedNote(m), 'meta'));
    d.append(el('div', m.content || m.media_hint || ''));
    d.addEventListener('click', () => showEvidence(m.msg_key));
    return d;
  });
  $('timeline').append(...rows);
  cursor = res.next_cursor;
  $('older').disabled = !cursor;
}
function resetChat() {
  for (const id of ['timeline', 'evidence', 'hits']) clearPanel(id);
  cursor = null;
  $('older').disabled = true;
  $('error').textContent = '';
}
function resetAccount() {
  resetChat();
  clearPanel('chats');
  $('chat').value = '';
  $('q').value = '';
}
$('account').addEventListener('change', () => {
  resetAccount();
  showScope();
  if (acct()) run('chats', loadChats);
  else needAccount();
});
$('chat').addEventListener('input', resetChat);
$('chat').addEventListener('change', () => {
  resetChat();
  if ($('chat').value) run('timeline', loadTimeline);
});
$('loadChats').addEventListener('click', () => run('chats', loadChats));
$('search').addEventListener('click', () => run('hits', doSearch));
$('older').addEventListener('click', () => run('timeline', loadTimeline));
function start() {
  if (token) {
    $('noauth').hidden = true;
    resetAccount();
    clearPanel('account');
    clearPanel('status');
    run('status', loadAccounts);
  } else needLink();
}
takeTokenFromHash();
start();
// 服务重启后照提示把新链接粘进**同一个**标签页：只有 fragment 变了，浏览器不重新加载页面
window.addEventListener('hashchange', () => { if (takeTokenFromHash()) start(); });
"""


def _loopback(host_header: str | None, port: int) -> bool:
    """Host 头只允许本机（含端口）。防 DNS rebinding 的关键一步。"""
    if not host_header:
        return False
    allowed = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    if host_header in allowed:
        return True
    # 默认端口时可省端口；显式拒绝其它任何主机名/IP
    if port == 80 and host_header in ("127.0.0.1", "localhost", "[::1]"):
        return True
    return False


def _origin_ok(origin: str | None, port: int) -> bool:
    if origin is None:
        return False
    allowed = {f"http://127.0.0.1:{port}", f"http://localhost:{port}", f"http://[::1]:{port}"}
    if port == 80:
        allowed |= {"http://127.0.0.1", "http://localhost", "http://[::1]"}
    return origin in allowed


class _State:
    def __init__(self, port: int) -> None:
        self.port = port
        # 访问令牌：只印在终端链接的 fragment 里。防**本机**的其他账户/进程（loopback 对它们
        # 是敞开的，Host 校验也挡不住），也兼作 CSRF 令牌——见 `_Handler._reject_unauthed`。
        self.token = secrets.token_urlsafe(32)


def _same(given: str, expect: str) -> bool:
    return hmac.compare_digest(given.encode(), expect.encode())


def _json(handler: BaseHTTPRequestHandler, code: int, obj: object) -> None:
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    with contextlib.suppress(ConnectionError):      # 对端已断开，见 `_text`
        handler.send_response(code)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(raw)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Referrer-Policy", "no-referrer")
        handler.send_header("Cross-Origin-Resource-Policy", "same-origin")
        handler.end_headers()
        handler.wfile.write(raw)


def _text(handler: BaseHTTPRequestHandler, code: int, text: str,
          ctype: str) -> None:
    raw = text.encode("utf-8")
    # 浏览器换会话 / 重搜时会中止在途请求：对端断开是常事，安静放弃。不接住的话它在请求处理里
    # 落进兜底分支，再写一次 500、再抛一次，终端刷两段 traceback。
    with contextlib.suppress(ConnectionError):
        handler.send_response(code)
        handler.send_header("Content-Type", ctype)
        handler.send_header("Content-Length", str(len(raw)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Referrer-Policy", "no-referrer")
        handler.send_header("Content-Security-Policy", _CSP)
        handler.send_header("Cross-Origin-Resource-Policy", "same-origin")
        handler.end_headers()
        handler.wfile.write(raw)


class _Handler(BaseHTTPRequestHandler):
    server_version = "agent-wechat-ui"
    timeout = 10
    sys_version = ""

    def log_message(self, *args: object) -> None:            # noqa: D401 — 不写访问日志（查询串敏感）
        return

    @property
    def state(self) -> _State:
        return self.server.aw_state                      # type: ignore[attr-defined]

    def _reject_host(self) -> bool:
        if not _loopback(self.headers.get("Host"), self.state.port):
            _json(self, 421, {"error": "Host 不在本机允许列表"})
            return True
        return False

    def _reject_unauthed(self) -> bool:
        """`/api/*`（GET 与 POST）一律要 `X-AW-Token` 头等于本进程的访问令牌（常量时间比较）。

        它同时顶替了原先单独的 CSRF 令牌（`X-AW-CSRF`）：跨站页面带不上自定义请求头（要过
        CORS 预检，本服务不应答），也读不到令牌本身——拒读条件只严不松。不认 cookie。"""
        given = self.headers.get("X-AW-Token") or ""
        if given and _same(given, self.state.token):
            return False
        _json(self, 401, {"error": "未授权：请用 `agent-wechat ui` 在终端打印的链接打开工作台"})
        return True

    def do_GET(self) -> None:                # noqa: N802 — BaseHTTPRequestHandler 协议
        sem = getattr(self.server, "aw_sem", None)
        if sem is not None and not sem.acquire(blocking=False):
            _json(self, 503, {"error": "工作台并发请求过多，请稍后重试"})
            return
        try:
            self._handle_get()
        finally:
            if sem is not None:
                sem.release()

    def _handle_get(self) -> None:
        if self._reject_host():
            return
        path = urllib.parse.urlparse(self.path)
        # 页面/脚本/样式不含数据与令牌，不鉴权（令牌在 fragment 里，打开首页的请求本就不带它）
        if path.path == "/":
            _text(self, 200, _INDEX_HTML, "text/html; charset=utf-8")
            return
        if path.path == "/app.js":
            _text(self, 200, _APP_JS, "text/javascript; charset=utf-8")
            return
        if path.path == "/style.css":
            _text(self, 200, _STYLE, "text/css; charset=utf-8")
            return
        if path.path.startswith("/api/"):
            if self._reject_unauthed():
                return
            # keep_blank_values：`chat=` 这类空值要让 `_opt` / `_int` 看得见并报错，而不是被默默丢掉、
            # 变成「没给」（那会把空的范围参数当成不限）
            qs = urllib.parse.parse_qs(path.query, keep_blank_values=True)
            try:
                _json(self, 200, _strip_paths(_route(path.path, qs)))
            except errors.AgentWeChatError as exc:
                payload = errors.to_payload(exc)
                _json(self, 400, {k: _scrub_abs_paths(v) for k, v in payload.items()})
            except Exception as exc:          # noqa: BLE001 — 兜底避免断开连接/裸露 traceback
                payload = errors.generic_payload(exc)
                _json(self, 500, {k: _scrub_abs_paths(v) for k, v in payload.items()})
            return
        _json(self, 404, {"error": "not found"})

    def do_POST(self) -> None:               # noqa: N802
        sem = getattr(self.server, "aw_sem", None)
        if sem is not None and not sem.acquire(blocking=False):
            _json(self, 503, {"error": "工作台并发请求过多，请稍后重试"})
            return
        try:
            self._handle_post()
        finally:
            if sem is not None:
                sem.release()

    def _handle_post(self) -> None:
        if self._reject_host():
            return
        if self._reject_unauthed():
            return
        if not _origin_ok(self.headers.get("Origin"), self.state.port):
            _json(self, 403, {"error": "Origin 不在本机允许列表"})
            return
        path = urllib.parse.urlparse(self.path)
        if path.path != "/api/derived/delete":
            _json(self, 404, {"error": "not found"})
            return
        try:
            _require_index()
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 4096:
                raise errors.DerivedInputError("请求体缺失或过大")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):   # `[1]` / `1`：此前 `.get` 抛裸 AttributeError、连接断开
                raise errors.DerivedInputError("请求体必须是 JSON 对象")
            derivation_id = str(body.get("derivation_id") or "")
            acct_raw = body.get("account")
            acct = None
            if acct_raw is not None:
                if not isinstance(acct_raw, str) or not acct_raw.strip():
                    raise errors.DerivedInputError("account 必须是非空字符串")
                acct = _account({"account": [acct_raw.strip()]})
            _json(self, 200, derived.delete_derived(derivation_id, account=acct))
        except (ValueError, errors.AgentWeChatError) as exc:
            payload = (errors.to_payload(exc) if isinstance(exc, errors.AgentWeChatError)
                       else {"error": errors.redact(str(exc))})
            _json(self, 400, {k: _scrub_abs_paths(v) for k, v in payload.items()})
        except Exception as exc:             # noqa: BLE001
            payload = errors.generic_payload(exc)
            _json(self, 500, {k: _scrub_abs_paths(v) for k, v in payload.items()})

    def do_PUT(self) -> None:                # noqa: N802
        if self._reject_host():
            return
        _json(self, 405, {"error": "method not allowed"})

    do_DELETE = do_PUT                       # type: ignore[assignment]
    do_PATCH = do_PUT                        # type: ignore[assignment]


_PATH_KEYS = ("path", "out_dir")


def _strip_paths(data: object) -> object:
    """最小披露：浏览器只看到文件名与相对路径，不拿到本机绝对路径。**API 出口递归做一次**。

    **只认路径键**（`path` / `out_dir`）：那是本工具自己产出的路径。
    · **绝对**路径 → 只剩文件名；相对的逻辑路径（媒体页里的 `../image/…`）原样保留，
      截了就是改写展示数据。

    **不对普通字符串做任何替换**。曾经把已知根（数据目录、微信容器）从所有字符串里换掉，
    结果连**消息正文与检索片段**一起改了——正文里写着数据目录的地方在页面上少了前缀。
    工作台是只读的，展示层不许改写聊天内容，哪怕那是本机路径。错误信封另走
    `_scrub_abs_paths`（那是本工具自己的文案，不是用户内容）。
    """
    if isinstance(data, dict):
        return {k: (_basename(v) if k in _PATH_KEYS
                    and isinstance(v, str) and os.path.isabs(v)
                    else _strip_paths(v))
                for k, v in data.items()}
    if isinstance(data, list):
        return [_strip_paths(v) for v in data]
    return data


def _scrub_abs_paths(text: str | None) -> str | None:
    """本工具**自己的**文案里的绝对路径 → 换成已知根的末段。

    只给错误信封用（`DataNotFound(f"{db} 不存在")` 这类），**不得**用在聊天内容上
    ——见 `_strip_paths` 的说明。
    """
    if not text:
        return text
    roots: list[pathlib.Path] = []
    # 容器 bundle 是 XWECHAT_FILES 的祖先：容器闸门的错误文案里带的是它的绝对路径，
    # 单靠 XWECHAT_FILES 替换不到（例如 AGENT_WECHAT_HOME 指进容器时的拒绝消息）。
    for root in (private.XWECHAT_FILES, private.HOME_DIR, private.container_bundle()):
        roots.append(root)
        try:
            resolved = root.resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            continue
        if resolved not in roots:
            roots.append(resolved)
    for root in sorted(roots, key=lambda p: len(str(p)), reverse=True):
        text = text.replace(str(root), os.path.basename(str(root)))
    return text


def _basename(path: str) -> str:
    return os.path.basename(path.rstrip("/")) or path


def _account(qs: dict) -> str:
    value = (qs.get("account") or [""])[0].strip()
    if not value:
        raise errors.AccountNotFound("必须显式指定 account（不做跨账号默认）")
    if value not in {str(p) for p in private.account_dirs()}:
        raise errors.AccountNotFound(f"账号目录不存在: {value}")
    return value


def _one(qs: dict, name: str, default: str = "") -> str:
    value = (qs.get(name) or [default])[0]
    if len(value) > MAX_QUERY:
        raise errors.SearchInputError(f"{name} 过长（>{MAX_QUERY} 字符）")
    return value


def _opt(qs: dict, name: str) -> str | None:
    """可选的范围参数：没带该键 = 没给；带了却是空串 / 全空白 = 错误（不当成「不限」）。
    前端的 `params()` 本就不发空值，所以空串只会来自手写请求或脚本 bug。"""
    if name not in qs:
        return None
    value = _one(qs, name)
    if not value.strip():
        raise errors.SearchInputError(f"{name} 不能为空", hint=f"不需要时省略 {name}")
    return value


def _int(qs: dict, name: str) -> int | None:
    if name not in qs:
        return None
    raw = qs[name][0]
    if not raw.strip():
        raise errors.SearchInputError(f"{name} 不能为空", hint=f"不需要时省略 {name}")
    try:
        n = int(raw)
    except ValueError as exc:
        raise errors.SearchInputError(f"{name} 必须是整数") from exc
    if not -(1 << 63) <= n < 1 << 63:     # 绑进 SQLite 时会抛裸 OverflowError，连接直接断开
        raise errors.SearchInputError(f"{name} 超出范围")
    return n


def _limit(qs: dict, default: int = 30) -> int:
    n = _int(qs, "limit")
    return default if n is None else max(1, min(n, MAX_LIMIT))


def _require_index() -> None:
    """工作台不得顺手建库：没有索引就如实说，不制造一个空库。"""
    store.require_index(hint="先运行一次 `agent-wechat sync` 或导出")


def _route(path: str, qs: dict) -> dict:
    with store.readonly_scope():
        return _route_impl(path, qs)


def _route_impl(path: str, qs: dict) -> dict:
    if path == "/api/status":
        return _status()
    acct = _account(qs)
    _require_index()
    # 读取范围（AGENT_WECHAT_DENY）由被调函数按默认值执行
    if path == "/api/chats":
        limit = _limit(qs, 50)
        return {"chats": usecases.chats(acct, query=_one(qs, "q"), limit=limit)}
    if path == "/api/timeline":
        chat = _one(qs, "chat")
        if not chat:
            raise errors.SearchInputError("timeline 需要 chat")
        return usecases.timeline(chat, account=acct, before_ts=_int(qs, "ts"),
                                 before_local_id=_int(qs, "local_id"),
                                 before_msg_key=_opt(qs, "msg_key"),
                                 limit=_limit(qs))
    if path == "/api/search":
        # 直接用 core retrieval + 显式 chat_id：工作台检索侧只读索引，不做展示名解析
        return retrieval.search_messages(
            _one(qs, "q"), account=acct,
            chat_id=_opt(qs, "chat"),
            after_ts=_int(qs, "after"), before_ts=_int(qs, "before"),
            limit=_limit(qs, 20), mode=_one(qs, "mode") or "hybrid")
    if path == "/api/evidence":
        key = _one(qs, "key")
        if not key:
            raise errors.SearchInputError("evidence 需要 key")
        res = usecases.message_context(key, account=acct, before=2, after=2)
        # 不给 contact 就不做名字解析，所以不会有 NeedConfirm（也因此不碰微信密钥）
        if isinstance(res, usecases.NeedConfirm):
            raise errors.SearchInputError("evidence 只按 msg_key 取，不做名字解析")
        return res
    if path == "/api/derived":
        return derived.list_derived(acct, chat=_opt(qs, "chat"), limit=_limit(qs, 100))
    if path == "/api/media":
        # 注意：语音消息四态探测会解密本机 media_*.db（与 CLI `media locate` 同源）
        key = _one(qs, "key")
        chat = _one(qs, "chat")
        if not (key and chat):
            raise errors.SearchInputError("media 需要 key 与 chat")
        from_env().ensure(chat)          # 先拒再解析会话：否则要先解密 contact.db 才拒
        res = usecases.message_media(chat, keys=[key], account=acct, limit=1)
        return dataclasses.asdict(res) if dataclasses.is_dataclass(res) else dict(res)
    if path == "/api/diagnostics":
        info = sync.diagnose(acct)
        sync_state = info["sync_state"]
        if sync_state:
            # 同步失败文案是自由文本，可能带本机绝对路径；这是工具自己的诊断记录，不是聊天正文，
            # 走与错误信封同一份脱敏（`_strip_paths` 只按 path/out_dir 键截不到它）。
            sync_state = {**sync_state,
                          "error": _scrub_abs_paths(sync_state.get("error"))}
        engines = derived.engine_status()
        for eng in engines.values():
            if eng.get("error"):
                eng["error"] = _scrub_abs_paths(eng["error"])
        return {"wechat": info["wechat"], "schema": info["schema"],
                "fts": info["fts"], "dirty": info["dirty"],
                "vector": info["vector"], "tasks": info["tasks"],
                "sync_state": sync_state, "disk": info["disk"],
                "engines": engines,
                "problems_count": len(info["problems"])}
    raise errors.SearchInputError("未知接口")


def _status() -> dict:
    """页面启动 / 刷新时调：现探一次当前账号（不用 60 秒缓存），并给出页面该默认选哪个账号。

    `default_account`：**可确认**的才给——微信此刻登录的账号（且确实在本机账号目录里）；确认不了、
    本机恰好只有一个账号时就是那一个（没有别的可选）；多账号而确认不了给 `null`，同时
    `choose_account` 为真，前端据此要求用户选，不替他猜。"""
    account_mod.invalidate()
    st = account_mod.status()
    accounts = [str(p) for p in private.account_dirs()]
    if st.current in accounts:
        default = st.current
    elif st.current is None and len(accounts) == 1:
        default = accounts[0]
    else:
        default = None
    out = {
        "accounts": accounts,
        "wechat_running": st.running,
        "current": st.current,
        "default_account": default,
        "choose_account": default is None and len(accounts) > 1,
        "index_exists": None,
        "notice": "本页面只读且只监听本机；检索结果会进入你的浏览器，不要截图外传。",
    }
    # 数据目录进不去时账号照样列出来，页面的状态区如实写原因（不能答成「没有索引」）
    try:
        out["index_exists"] = store.index_exists()
    except errors.HomeUnavailable as exc:
        out["problem"] = _scrub_abs_paths(errors.to_text(exc))
    return out


def create_server(host: str = "127.0.0.1", port: int = DEFAULT_PORT
                  ) -> ThreadingHTTPServer:
    """建服务但不启动。**只允许 loopback**（传其它地址直接拒绝）。"""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError as exc:      # `localhost` 这类主机名：裸 ValueError 会印一整屏 traceback
        raise errors.ScopeDenied(f"不是一个 IP 地址：{host}",
                                 hint="用 127.0.0.1 或 ::1") from exc
    # 不用 `ip.is_loopback`：它放行 127.0.0.2、::ffff:127.0.0.1 等，而 Host/Origin 白名单只认
    # 127.0.0.1 / localhost / [::1]——那样启动成功却所有请求 421。
    if ip not in (ipaddress.IPv4Address("127.0.0.1"), ipaddress.IPv6Address("::1")):
        raise errors.ScopeDenied("工作台只允许监听 loopback 地址",
                                 hint="用 127.0.0.1 或 ::1")
    # ThreadingHTTPServer 默认只开 IPv4 套接字：`::1` 要显式换 AF_INET6，否则 bind 抛 gaierror。
    httpd = (_V6Server if ip.version == 6 else ThreadingHTTPServer)((host, port), _Handler)
    httpd.daemon_threads = True
    httpd.aw_state = _State(httpd.server_address[1])     # type: ignore[attr-defined]
    httpd.aw_sem = threading.BoundedSemaphore(16)        # type: ignore[attr-defined]
    return httpd


class _V6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def serve(port: int = DEFAULT_PORT, *, host: str = "127.0.0.1",
          open_browser: bool = False) -> None:
    """显式启动才起服务；Ctrl-C 退出。默认**不**自动打开浏览器。

    `host` 只能是 loopback（`create_server` 校验）：IPv4 `127.0.0.1` 或 IPv6 `::1`——后者
    在只解析 IPv6 的机器上才有意义，URL 里的地址要加方括号。"""
    httpd = create_server(host, port)
    addr = f"[{host}]" if ":" in host else host
    # 带访问令牌的链接只印在这里：凭它进门，别贴给别人（同 Jupyter）。令牌放 fragment，不发给服务器。
    url = f"http://{addr}:{httpd.server_address[1]}/#token={httpd.aw_state.token}"  # type: ignore[attr-defined]
    # flush：stdout 是管道 / 文件时默认整块缓冲，链接要到进程退出才写出来
    print(f"本地工作台：{url}（仅本机；链接含访问令牌，勿外传；Ctrl-C 停止）", flush=True)
    if open_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
