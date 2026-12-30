"""02-D：工作台的账号——默认选中可确认的当前账号；多账号且确认不了就要求选择；
页面显示的账号与实际查询的账号是同一个；切号后旧账号的结果与在途请求都作废。

后端契约（`/api/status` 的 `default_account` / `choose_account`）用 HTTP 测；前端逻辑用 node 跑真实的页面脚本
（与 test_interface_regressions 同法，没有 node 时跳过）。
"""
import json
import shutil
import subprocess

import pytest

from agent_wechat import account as account_mod
from agent_wechat import private, webui
from test_webui import ACCT, _env, _json, _req, srv  # noqa: F401

OTHER = "wxid_other2222_ab12"


def _status(srv, monkeypatch, *, current, accounts):
    monkeypatch.setattr(private, "account_dirs", lambda: accounts)
    monkeypatch.setattr(webui.account_mod, "status", lambda: account_mod.AccountStatus(
        running=current is not None, current=current, accounts=accounts, pid=None))
    res, raw = _req(srv, "/api/status")
    assert res.status == 200
    return _json(res, raw)


def test_status_defaults_to_the_confirmed_current_account(srv, monkeypatch):
    s = _status(srv, monkeypatch, current=OTHER, accounts=[ACCT, OTHER])
    assert s["current"] == OTHER and s["default_account"] == OTHER
    assert s["choose_account"] is False


def test_status_does_not_guess_among_several_accounts(srv, monkeypatch):
    s = _status(srv, monkeypatch, current=None, accounts=[ACCT, OTHER])
    assert s["default_account"] is None and s["choose_account"] is True


def test_status_single_account_is_the_only_choice(srv, monkeypatch):
    s = _status(srv, monkeypatch, current=None, accounts=[ACCT])
    assert s["default_account"] == ACCT and s["choose_account"] is False


def test_status_current_not_in_accounts_is_not_trusted(srv, monkeypatch):
    s = _status(srv, monkeypatch, current="wxid_missing_0000", accounts=[ACCT, OTHER])
    assert s["default_account"] is None and s["choose_account"] is True


def test_status_no_accounts_nothing_to_choose(srv, monkeypatch):
    s = _status(srv, monkeypatch, current=None, accounts=[])
    assert s["default_account"] is None and s["choose_account"] is False


def test_status_probes_fresh(srv, monkeypatch):
    """工作台开页 / 刷新要答此刻的账号，不是 60 秒缓存里的。"""
    calls = []
    real = account_mod.invalidate
    monkeypatch.setattr(webui.account_mod, "invalidate", lambda: (calls.append(1), real())[1])
    _status(srv, monkeypatch, current=ACCT, accounts=[ACCT])
    assert calls == [1]


def test_api_never_defaults_the_account(srv):
    """前端没带 account 时后端不替它选（不做跨账号默认）——显示的账号就是查询的账号。"""
    for path in ("/api/chats", "/api/search?q=x", "/api/timeline?chat=c"):
        res, raw = _req(srv, path)
        assert res.status == 400 and "account" in json.loads(raw)["error"]


# ---------------------------------------------------------------- 前端脚本（node）

_ENV = r"""
const assert = require('node:assert/strict');
const elements = {};
function element() {
  return {value:'', children:[], dataset:{}, textContent:'', hidden:false, disabled:false,
    addEventListener(type, fn) { this[type] = fn; },
    replaceChildren(...c) { this.children = c; },
    append(...c) { this.children.push(...c); }};
}
const document = {getElementById: id => elements[id] ??= element(), createElement: element};
const window = element(), location = {hash:''}, sessionStorage = {getItem: () => 't', setItem(){}};
const history = {replaceState(){}};
const urls = [];
let respond = () => ({});
const pending = [];
const fetch = (path) => {
  urls.push(path);
  const [p] = path.split('?');
  return new Promise(resolve => {
    const answer = (data) => resolve({ok: !data.error, status: data.error ? 400 : 200, json: async () => data});
    const auto = respond(p, path);
    if (auto !== undefined) answer(auto); else pending.push({path, answer});
  });
};
const tick = () => new Promise(r => setImmediate(r));
"""


def _node(script: str) -> None:
    """`script` 以 `respond = …;` 开头（页面脚本一加载就会请求 /api/status，应答规则必须先于它设好），
    后面是 `(async () => {…})()` 断言体。"""
    setup, body = script.split("(async", 1)
    run = subprocess.run(["node", "-e", _ENV + setup + webui._APP_JS + "(async" + body],
                         capture_output=True, text=True, timeout=20)
    assert run.returncode == 0, run.stderr


node = pytest.mark.skipif(shutil.which("node") is None, reason="需要 node 执行页面脚本")


@node
def test_page_selects_default_account_and_queries_it():
    _node(f"""
respond = (p) => p === '/api/status'
  ? {{accounts:['{ACCT}','{OTHER}'], current:'{OTHER}', default_account:'{OTHER}',
      choose_account:false, index_exists:true}}
  : {{chats:[]}};
(async () => {{
  await tick(); await tick();
  assert.equal($('account').value, '{OTHER}');
  assert.ok(urls.some(u => u.startsWith('/api/chats') && u.includes('account={OTHER}')), urls.join());
  assert.ok($('scope').textContent.includes('{OTHER}'));
}})().catch(e => {{console.error(e); process.exitCode = 1;}});
""")


@node
def test_page_requires_a_choice_when_account_is_unconfirmed():
    _node(f"""
respond = (p) => p === '/api/status'
  ? {{accounts:['{ACCT}','{OTHER}'], current:null, default_account:null,
      choose_account:true, index_exists:true}}
  : {{chats:[], hits:[], degraded:[]}};
(async () => {{
  await tick(); await tick();
  assert.equal($('account').value, '');                       // 占位项，不是第一个账号
  assert.ok(!urls.some(u => u.startsWith('/api/chats')), urls.join());   // 没选之前不查
  $('q').value = 'x';
  $('search').click();
  await tick();
  assert.ok(!urls.some(u => u.startsWith('/api/search')), urls.join());
  assert.match($('error').textContent, /选择账号/);
  $('account').value = '{ACCT}';                              // 用户选了
  $('account').change();
  await tick();
  assert.ok(urls.some(u => u.startsWith('/api/chats') && u.includes('account={ACCT}')));
  $('search').click();
  await tick();
  assert.ok(urls.some(u => u.startsWith('/api/search') && u.includes('account={ACCT}')));
}})().catch(e => {{console.error(e); process.exitCode = 1;}});
""")


@node
def test_late_response_of_the_old_account_is_ignored_and_scope_follows():
    """A 的检索还没回来就切到 B：A 的结果不得出现在页面上，之后的查询只带 B。"""
    _node(f"""
respond = (p) => p === '/api/status'
  ? {{accounts:['{ACCT}','{OTHER}'], current:'{ACCT}', default_account:'{ACCT}',
      choose_account:false, index_exists:false}}
  : undefined;
(async () => {{
  await tick(); await tick();
  $('q').value = 'word';
  $('search').click();                       // 挂起，account={ACCT}
  assert.ok(pending[0].path.includes('account={ACCT}'));
  $('account').value = '{OTHER}';
  $('account').change();
  pending[0].answer({{hits:[{{snippet:'旧账号命中', sources:['keyword'], sender:'x', ts:1}}], degraded:[]}});
  await tick(); await tick();
  assert.equal($('hits').children.length, 0);
  assert.ok($('scope').textContent.includes('{OTHER}') && !$('scope').textContent.includes('{ACCT}'));
  $('q').value = 'word';
  $('search').click();
  assert.ok(pending[pending.length - 1].path.includes('account={OTHER}'));
}})().catch(e => {{console.error(e); process.exitCode = 1;}});
""")


@node
def test_a_response_that_arrives_after_switch_is_dropped_even_if_not_aborted():
    """不依赖 AbortController 一定生效：渲染前再核对一次「发请求时的账号 == 此刻选中的账号」。"""
    _node(f"""
respond = (p) => p === '/api/status'
  ? {{accounts:['{ACCT}','{OTHER}'], current:'{ACCT}', default_account:'{ACCT}',
      choose_account:false, index_exists:false}}
  : undefined;
(async () => {{
  await tick(); await tick();
  $('q').value = 'word';
  $('search').click();
  const req = pending[0];
  $('account').value = '{OTHER}';           // 只改下拉框，不触发 change（模拟事件顺序的竞态）
  req.answer({{hits:[{{snippet:'旧账号命中', sources:['keyword'], sender:'x', ts:1}}], degraded:[]}});
  await tick(); await tick();
  assert.equal($('hits').children.length, 0);
}})().catch(e => {{console.error(e); process.exitCode = 1;}});
""")


# ---------------------------------------------------------------- 检索结果区：没给全要说、0 命中要说

_SEARCH_PAGE = """
respond = (p) => p === '/api/status'
  ? {accounts:['ACCT'], current:'ACCT', default_account:'ACCT', choose_account:false, index_exists:false}
  : p === '/api/search' ? SEARCH
  : p === '/api/timeline' ? {messages:[{ts:1, sender:null, content:'c', msg_key:'k'}], next_cursor:null}
  : p === '/api/evidence' ? {chat_id:null, messages:[{time:1, sender:null, msg_key:'k', content:'c'}]}
  : {};
const texts = (n) => [n.textContent, ...n.children.flatMap(texts)].filter(Boolean);
"""


def _search_page(response: str) -> str:
    return _SEARCH_PAGE.replace("ACCT", ACCT).replace("SEARCH", response)


@node
def test_page_says_when_search_results_are_incomplete():
    hit = "{snippet:'s', sources:['keyword'], sender:null, ts:1}"
    _node(_search_page(f"{{hits:[{hit}], degraded:[], truncated:true, hint:'<b>缩小时间窗</b>'}}") + """
(async () => {
  await tick(); await tick();
  $('q').value = 'x';
  $('search').click();
  await tick(); await tick();
  const shown = texts($('hits')).join('|');
  assert.match(shown, /没有给全/);
  assert.ok(shown.includes('<b>缩小时间窗</b>'), shown);     // 原样进 textContent，不当 HTML
  assert.ok(!shown.includes('没有命中') && !shown.includes('null'), shown);
  assert.ok(shown.includes(' · ? · '), shown);
})().catch(e => {console.error(e); process.exitCode = 1;});
""")


@node
def test_page_says_when_there_is_no_hit():
    _node(_search_page("{hits:[], degraded:[], truncated:false}") + """
(async () => {
  await tick(); await tick();
  $('q').value = 'x';
  $('search').click();
  await tick(); await tick();
  assert.deepEqual(texts($('hits')), ['没有命中']);
})().catch(e => {console.error(e); process.exitCode = 1;});
""")


@node
def test_page_does_not_call_a_capped_search_empty():
    """日期窗里确有命中、只是没排进最相近的那几千条候选：说「没有命中」会被当成「那几天没聊过」。"""
    _node(_search_page("{hits:[], degraded:[], truncated:false, candidates_capped:true,"
                       " capped_hint:'候选到上限了'}") + """
(async () => {
  await tick(); await tick();
  $('q').value = 'x';
  $('search').click();
  await tick(); await tick();
  assert.deepEqual(texts($('hits')), ['看过的候选里没有命中', '候选到上限了']);
})().catch(e => {console.error(e); process.exitCode = 1;});
""")


@node
@pytest.mark.parametrize("answer,shown", [
    ("{error:'本地索引还不存在', hint:'先运行一次导出'}", "Error: 本地索引还不存在（先运行一次导出）"),
    ("{error:'q 过长'}", "Error: q 过长"),
], ids=["with_hint", "without_hint"])
def test_page_shows_the_next_step_of_an_error(answer, shown):
    _node(_search_page(answer) + f"""
(async () => {{
  await tick(); await tick();
  $('q').value = 'x';
  $('search').click();
  await tick(); await tick();
  assert.equal($('error').textContent, {json.dumps(shown)});
}})().catch(e => {{console.error(e); process.exitCode = 1;}});
""")


@node
def test_page_shows_a_question_mark_for_a_missing_sender():
    _node(_search_page("{}") + """
(async () => {
  await tick(); await tick();
  $('chat').value = 'c';
  $('chat').change();
  await tick(); await tick();
  $('timeline').children[0].click();
  await tick(); await tick();
  for (const id of ['timeline', 'evidence']) {
    const shown = texts($(id)).join('|');
    assert.ok(shown.includes(' · ?') && !shown.includes('null'), shown);
  }
})().catch(e => {console.error(e); process.exitCode = 1;});
""")
