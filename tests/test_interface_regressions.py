"""第三轮审查（接口层）：工作台日期筛选的本地日界、CLI 三条命令的库损坏兜底、semantic_search 翻页
上限、`when` 对越界时间戳的容错、build_vector_index 的破坏性注解、只读检索工具不凭空建库、
`out_dir` 含 NUL、月份校验收口、search_history 的 limit 上界、工作台会话输入框 / 拒读过滤 /
`--host` 白名单。全部用合成数据与 tmp_path。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import sqlite_vec

from agent_wechat import (account, cli, decrypt, errors, keys, mcp_budget, mcp_server, messages, private,
                          store, tasks, usecases, vector, webui)
from agent_wechat.usecases import _core, media, retrieve
from test_msg_key_v10 import ACCT, wx  # noqa: F401  （夹具）
from test_webui import ACCT as WEB_ACCT
from test_webui import CHAT, T0, _req, srv  # noqa: F401  （夹具）


def _call(name, args, *, acct=True):
    payload = {**args, "account": ACCT} if acct else args
    r = asyncio.run(mcp_server.server.call_tool(name, payload))
    return json.loads(r.content[0].text)


def _touch_index():
    """建一个空索引库：读工具的「没有索引」闸只看文件在不在。"""
    with store.open():
        pass


# ---------- 1. 工作台日期筛选：按本地日界换算，「止」含当天 ----------

def test_page_script_does_not_parse_date_inputs_as_utc():
    """修前：`Date.parse('YYYY-MM-DD')` 按 UTC 零点解析，「止」原样当开区间上界——起止同一天必空、
    「止」那天整天被排除、东八区下「起」当天 0–8 点漏掉。"""
    js = webui._APP_JS
    assert "Date.parse" not in js
    assert "function dayStart" in js and "new Date(y, m - 1, d + " in js


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node：只做上面的文本断言")
def test_day_start_gives_a_24_hour_window_in_local_time():
    """用 node 在 TZ=Asia/Shanghai 下跑页面脚本里的 dayStart：同一天起止得到 24 小时窗口，
    且「起」恰是本地当天零点（UTC 前一天 16:00）。"""
    m = re.search(r"function dayStart\(.*?\n}\n", webui._APP_JS, re.S)
    assert m, "页面脚本里没有 dayStart"
    code = (m.group(0) + "\nconst a = dayStart('2026-06-01', 0), b = dayStart('2026-06-01', 1);"
            "\nconsole.log(JSON.stringify([a, b]));")
    out = subprocess.run([shutil.which("node"), "-e", code], capture_output=True, text=True, timeout=30,
                         env={"TZ": "Asia/Shanghai"}, check=True)
    start, end = json.loads(out.stdout)
    assert end - start == 86400
    assert start == datetime(2026, 6, 1, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


# ---------- 2. CLI：库损坏时的 sqlite 错误翻成单行中文 ----------

def _assert_one_line_error(capsys, ei, needle):
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert len(err.strip().splitlines()) == 1 and needle in err


def test_vector_status_on_a_garbage_index_is_one_line(capsys):
    """修前：`open_readonly` 只翻译连接段，查询段的 `sqlite3.DatabaseError` 原样逃出 `cli.main`。"""
    store.DB_PATH.write_bytes("这不是数据库".encode() * 100)
    with pytest.raises(SystemExit) as ei:
        cli.main(["vector-status"])
    _assert_one_line_error(capsys, ei, "本地检索库不可用")


class _BrokenCon:
    text_factory = None

    def execute(self, *a, **k):
        raise sqlite3.DatabaseError("file is not a database")

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _stub_decrypt_env(tmp_path, monkeypatch):
    db = tmp_path / "message" / "message_0.db"
    db.parent.mkdir(parents=True)
    db.write_bytes(b"x")
    monkeypatch.setattr(account, "resolve_account", lambda a: ACCT)
    monkeypatch.setattr(private, "db_storage", lambda acc: db.parent)
    monkeypatch.setattr(keys, "get_passphrase", lambda acc: b"p" * 32)
    monkeypatch.setattr(decrypt, "open_db", lambda d, pp: _BrokenCon())


def test_decrypt_quick_check_on_a_corrupt_db_is_one_line(tmp_path, monkeypatch, capsys):
    """修前：`PRAGMA quick_check` 抛 DatabaseError，整屏 traceback。"""
    _stub_decrypt_env(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as ei:
        cli.main(["decrypt", "message_0.db"])
    _assert_one_line_error(capsys, ei, "库读不出来")


def test_inspect_on_a_corrupt_db_is_one_line(tmp_path, monkeypatch, capsys):
    """修前：`inspect` 的查询段没有 sqlite 错误兜底，库损坏时 traceback。"""
    _stub_decrypt_env(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as ei:
        cli.main(["inspect", "message_0.db"])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err and len(err.strip().splitlines()) == 1
    assert "库读不出来" in err


# ---------- 3. semantic_search：next_offset 不超过用例允许的上限 ----------

def _seed_semantic_hits(monkeypatch, tmp_path):
    """合成 4096 条向量：首尾各 10 条正文超长（触发预算截断），其余短正文。
    向量全等距（距离 0），KNN 按 rowid 排序，于是 offset=0 与窗口末尾两页都是长正文。"""
    wx = tmp_path / "wx"
    (wx / ACCT / "db_storage").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    chat = "wxid_friend01"
    cm = hashlib.md5(chat.encode()).hexdigest()
    ts0 = 1_700_000_000
    rows = [messages.make_row(
        account=ACCT, chat_md5=cm, chat_id=chat, shard="message_0.db", local_id=i,
        ts=ts0 + i, msg_type=messages.TYPE_TEXT, sender_id=None, sender_name=None,
        is_self=0, content=("长" * 400 if i <= 10 or i >= 4087 else "x"),
        media_hint=None) for i in range(1, 4097)]
    con = vector.connect()
    try:
        store.upsert_batch(con, rows)
        con.commit()
        ids = [r[0] for r in con.execute(
            "SELECT id FROM messages WHERE account=? ORDER BY id", (ACCT,))]
        blob = sqlite_vec.serialize_float32([1.0] + [0.0] * (vector.DIM - 1))
        con.executemany(
            "INSERT INTO vec_messages(msg_rowid, embedding, acct_chat, account, ts, preview)"
            " VALUES (?,?,?,?,?,?)",
            [(rid, blob, messages.acct_chat(ACCT, cm), ACCT, ts0 + i, "")
             for i, rid in enumerate(ids, 1)])
        con.execute("INSERT INTO vector_meta(model_id, dim, built_at, embedded, skipped)"
                    " VALUES (?,?,?,?,0)", (vector.MODEL_ID, vector.DIM, 0, len(ids)))
        con.execute("INSERT INTO vector_state(account, token, vectors) VALUES (?,?,?)",
                    (ACCT, "tok", len(ids)))
        con.commit()
    finally:
        con.close()

    class _Emb:
        def embed_query(self, _text):
            return [1.0] + [0.0] * (vector.DIM - 1)

    monkeypatch.setattr(vector, "default_embedder", lambda: _Emb())
    monkeypatch.setattr(mcp_budget, "OUTPUT_TOKEN_BUDGET", 1500)


def test_semantic_search_truncation_at_the_offset_ceiling_gives_no_next_offset(
        monkeypatch, tmp_path):
    """修前：offset 到顶时截断仍给 next_offset=offset+keep，照做会因 offset + limit 越过可翻页的窗口
    （第十轮起是 sqlite-vec 的 k 上限 4096）被拒掉。"""
    _seed_semantic_hits(monkeypatch, tmp_path)
    res = _call("semantic_search", {"query": "q", "offset": retrieve.SEMANTIC_WINDOW - 10})
    assert res["truncated"] is True
    assert "next_offset" not in res
    assert "search_history" in res["hint"] and "上限" in res["hint"]


def test_semantic_search_truncation_below_the_ceiling_still_gives_next_offset(
        monkeypatch, tmp_path):
    _seed_semantic_hits(monkeypatch, tmp_path)
    res = _call("semantic_search", {"query": "q", "offset": 0})
    assert res["truncated"] is True and res["next_offset"] == res["total"]
    assert "next_offset" in res["hint"]


# ---------- 4. `when`：越界时间戳不让后处理抛异常 ----------

def test_for_agent_survives_an_out_of_range_timestamp():
    """修前：`time.localtime(2**62)` 抛 OSError，而 `mcp_budget.for_agent` 在 `_guard` 之外。"""
    out = mcp_budget.for_agent({"msg_key": "wxid_a:1:2", "ts": 2**62, "content": "x"})
    assert out["ts"] == 2**62 and "when" not in out
    assert mcp_budget.when(2**62) == ""
    assert mcp_budget.for_agent({"msg_key": "wxid_a:1:2", "ts": 1700000000})["when"]


def test_call_tool_survives_an_out_of_range_timestamp():
    """修前：经 `server.call_tool` 的紧凑化后处理抛 OSError，变成 SDK 的通用工具错误。"""
    tasks.TASKS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tasks.TASKS_FILE.write_text(json.dumps({"t1": {
        "id": "t1", "kind": "export", "status": "done", "rows": 1,
        "started_at": 1, "updated_at": 1, "error": None,
        "msg_key": "wxid_a:1:2", "ts": 2**62}}), encoding="utf-8")
    res = _call("get_task_status", {"task_id": "t1"}, acct=False)
    assert res["ts"] == 2**62 and "when" not in res


def test_slim_message_survives_an_out_of_range_timestamp():
    out = mcp_budget.slim_message({"msg_key": "k", "time": 2**62, "sender": "a", "content": "x"})
    assert "when" not in out and "time" not in out


# ---------- 5. build_vector_index 的注解：rebuild=true 会清空索引 ----------

def test_build_vector_index_is_declared_destructive_and_not_idempotent():
    """修前：与导出类共用注解组，声明 destructive=False / idempotent=True，而 rebuild=true 会清空
    向量索引（重建数小时）。"""
    tools = {t.name: t.annotations for t in asyncio.run(mcp_server.server.list_tools())}
    a = tools["build_vector_index"]
    assert a.destructive_hint is True and a.idempotent_hint is False
    assert a.read_only_hint is False and a.open_world_hint is True
    for n in ("export_full_history", "export_chat_media", "export_moments", "export_chat"):
        assert tools[n].destructive_hint is False and tools[n].idempotent_hint is True


# ---------- 6. 依赖索引的只读工具：索引不存在时不建库 ----------

_NEEDS_INDEX = {
    "search_history": {"query": "你好"},
    "search_messages": {"query": "你好"},
    "semantic_search": {"query": "你好"},
    "get_message_context": {"contact": "张三", "msg_key": "k"},
    "get_message_media": {"contact": "张三"},
    "get_message_parts": {"contact": "张三", "keys": "k"},
}


@pytest.mark.parametrize("tool", sorted(_NEEDS_INDEX))
def test_index_reading_tools_do_not_create_the_index(tool, wx):  # noqa: F811
    """修前：空数据目录下调这些 readOnlyHint 工具会凭空建出 index.db / -wal / -shm / exclusions.db。"""
    home = private.HOME_DIR
    before = {p.name for p in home.iterdir()}
    assert not store.DB_PATH.exists()
    res = _call(tool, _NEEDS_INDEX[tool])
    assert res == {"error": "本地索引还不存在",
                   "hint": "请先运行一次导出（MCP：`export_full_history`）"}
    assert {p.name for p in home.iterdir()} == before
    assert not store.DB_PATH.exists()


def test_index_reading_tools_still_work_once_the_index_exists(wx):  # noqa: F811
    wx([(1, T0, "你好世界")])
    from agent_wechat import export
    export.run_export(ACCT)
    res = _call("search_history", {"query": "你好"})
    assert "error" not in res and res["total"] == 1


# ---------- 7. out_dir 含 NUL ----------

def test_resolve_out_translates_a_nul_path_to_a_project_error():
    """修前：`Path("a\\0b").resolve()` / `stat()` 抛 ValueError，只接了 RuntimeError / OSError。"""
    with pytest.raises(errors.MediaOutputError) as ei:
        media._resolve_out("a\x00b")
    assert "换一个正常的目录" in (ei.value.hint or "")


def test_get_message_media_with_a_nul_out_dir_reports_an_actionable_error(wx):  # noqa: F811
    """修前：MCP 上是不可操作的「内部错误」。"""
    _touch_index()
    res = _call("get_message_media", {"contact": "张三", "out_dir": "a\x00b"})
    assert "内部错误" not in res["error"] and "换一个正常的目录" in res["hint"]


# ---------- 8. 月份格式：ASCII 数字，校验收口 ----------

def test_month_re_rejects_fullwidth_digits():
    """修前：`\\d` 接受全角数字，`２０２６-01` 通过校验，而磁盘目录名是 ASCII 的 `%Y-%m`，静默 0 命中。"""
    assert _core.MONTH_RE.fullmatch("２０２６-01") is None
    assert _core.MONTH_RE.fullmatch("2026-01") and not _core.MONTH_RE.fullmatch("2026-13")


def test_validate_months_is_the_single_check():
    _core.validate_months(None)
    _core.validate_months(["2026-01", "2026-12"])
    with pytest.raises(errors.SearchInputError, match="月份格式应为 YYYY-MM：２０２６-01, 2026-1"):
        _core.validate_months(["2026-02", "２０２６-01", "2026-1"])


def test_media_use_cases_reject_a_fullwidth_month(wx):  # noqa: F811
    with pytest.raises(errors.SearchInputError, match="YYYY-MM"):
        usecases.message_media("张三", months=["２０２６-01"], account=ACCT)
    with pytest.raises(errors.SearchInputError, match="YYYY-MM"):
        usecases.media_export("张三", kinds=["image"], months=["２０２６-01"], account=ACCT)


# ---------- 9. search_history 的 limit 上界 ----------

def test_search_history_clamps_limit_to_a_ceiling(tmp_path, monkeypatch):
    """修前：只夹下界，`limit=100000000` 会在体积预算之前把全部命中的完整正文读进内存。"""
    wx = tmp_path / "wx"
    (wx / ACCT / "db_storage").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    chat = "wxid_friend01"
    cm = hashlib.md5(chat.encode()).hexdigest()
    with store.open() as con:
        store.upsert_batch(con, [messages.make_row(
            account=ACCT, chat_md5=cm, chat_id=chat, shard="message_0.db",
            local_id=i, ts=1_700_000_000 + i, msg_type=messages.TYPE_TEXT,
            sender_id=None, sender_name=None, is_self=0, content=f"hello {i}",
            media_hint=None) for i in range(1, 1006)])

    res = usecases.search_history("hello", limit=10**8, account=ACCT)
    assert len(res["hits"]) == res["total"] == retrieve.LIMIT_HISTORY[1] == 1000 and res["more"] is True
    res = usecases.search_history("hello", limit=10**8, whole_second=True, account=ACCT)
    assert len(res["hits"]) == 1000 and res["more"] is True
    res = usecases.search_history("hello", limit=0, account=ACCT)
    assert len(res["hits"]) == 1
    res = usecases.search_history("hello 1005", limit=1, account=ACCT)
    assert len(res["hits"]) == 1 and res["more"] is False


# ---------- 10. 工作台 ----------

def test_chat_input_placeholder_does_not_promise_name_resolution():
    """修前：占位写「名称或 wxid」，但 /api/timeline、/api/search 把输入原样当 chat_id，键入展示名静默空结果。"""
    assert "名称或 wxid" not in webui._INDEX_HTML
    assert 'placeholder="从列表选择，或填 wxid / 群 id"' in webui._INDEX_HTML


def test_chats_dropdown_filters_denied_before_truncating(srv, monkeypatch):  # noqa: F811
    """修前：先取够 limit 条再过滤拒读会话，被拒的会话占满最近的几条时下拉被挤空。"""
    md5 = lambda c: hashlib.md5(c.encode()).hexdigest()   # noqa: E731
    rows = [messages.make_row(
        account=WEB_ACCT, chat_md5=md5(c), chat_id=c, shard="message_0.db", local_id=1,
        ts=T0 + 1000 + i, msg_type=1, sender_id=None, sender_name=None, is_self=0,
        content="x", media_hint=None)
        for i, c in enumerate(("wxid_blocked", "wxid_gone", "wxid_unknown"))]
    with store.open() as con:
        store.upsert_batch(con, rows)
        con.commit()
    monkeypatch.setenv("AGENT_WECHAT_DENY", "wxid_blocked,wxid_gone,wxid_unknown")
    res, body = _req(srv, f"/api/chats?account={WEB_ACCT}&limit=2")
    assert res.status == 200
    got = [c["chat_id"] for c in json.loads(body)["chats"]]
    assert got == [CHAT]          # 三个被拒的最近，剩下的只有种子里那一个


@pytest.mark.parametrize("host", ["127.0.0.2", "::ffff:127.0.0.1", "127.1.2.3",
                                  "0:0:0:0:0:ffff:7f00:1"])
def test_create_server_rejects_loopback_hosts_the_allowlist_would_421(host):
    """修前：`ip.is_loopback` 放行这些地址，服务启动成功，但 Host/Origin 白名单只认 127.0.0.1 /
    localhost / [::1]，于是所有请求 421。"""
    with pytest.raises(errors.ScopeDenied) as ei:
        webui.create_server(host, 0)
    assert "127.0.0.1" in (ei.value.hint or "")


def test_create_server_still_accepts_the_two_canonical_loopbacks():
    for host in ("127.0.0.1", "::1"):
        httpd = webui.create_server(host, 0)
        httpd.server_close()


@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node 执行页面脚本")
def test_workbench_discards_late_responses_on_account_change():
    """运行页面脚本。旧账号的请求延后完成，模拟浏览器已收到响应、切换时尚未渲染。"""
    env = r"""
const assert = require('node:assert/strict');
const elements = {};
function element() {
  return {value:'', children:[], dataset:{},
    addEventListener(type, fn) { this[type] = fn; },
    replaceChildren(...children) { this.children = children; },
    append(...children) { this.children.push(...children); }};
}
const document = {getElementById: id => elements[id] ??= element(), createElement: element};
const window = element(), location = {hash:''}, sessionStorage = {getItem: () => null};
const pending = {};
const fetch = path => new Promise(resolve => {
  pending[path.split('?')[0]] = data => resolve({ok:true, json:async () => data});
});
"""
    check = r"""
(async () => {
  $('account').value = 'first';
  $('chat').value = 'group';
  $('q').value = 'word';
  $('chat').change();
  $('search').click();
  $('evidence').append('old');
  $('account').value = 'second';
  $('account').change();
  pending['/api/chats']({chats:[]});
  pending['/api/search']({hits:[{snippet:'old', sources:['keyword']}], degraded:[]});
  pending['/api/timeline']({messages:[{content:'old'}], next_cursor:{ts:1,local_id:1}});
  await new Promise(resolve => setImmediate(resolve));
  for (const id of ['timeline', 'hits', 'evidence']) assert.equal($(id).children.length, 0, id);
  assert.equal($('chat').value, '');
  assert.equal($('older').disabled, true);
})().catch(e => {console.error(e); process.exitCode = 1;});
"""
    run = subprocess.run(["node", "-e", env + webui._APP_JS + check],
                         capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stderr
