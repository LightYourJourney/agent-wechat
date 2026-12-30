"""CLI 入口策略的回归护栏。

缺陷背景：`-n` 的非正值会一路传到 SQL 而不被拦下——`reader.recent` 的
`LIMIT -1` 在 SQLite 里表示「不限量」，取回后再被 `pieces[-limit:]` 错位切片，
于是 `-n -1` **静默丢掉一条**消息、`-n 0` 返回空；`search` 则退化成无上限全表
扫描。归一化现已收进 usecases（见 tests/test_usecases.py），CLI 只负责渲染。
"""
import hashlib
import json
import os
import re
import pathlib
import shutil
import sqlite3
from types import SimpleNamespace

import pytest

from agent_wechat import (account, bootstrap, cli, decrypt, errors, keys, media, messages, private,
                          reader, search, store, usecases, vector)
# 合成微信目录（真实 sqlcipher 解密链路；路径全部指向 tmp_path，绝不碰真实数据）。
# 跨模块复用夹具与 test_usecases 同法：`env` 依赖它**自己模块**里的 module 级 `wechat`。
from test_reader_export_pipeline import (ACCT, FRIEND, PW, SELF, T0, build_shard,  # noqa: F401
                                         drift_tree, enc_db, env, wechat)
# T8 的 C3 用例走**真实** message_media，要的就是一份只含 messages 的索引：与
# test_usecases_media_link 同一套夹具，抄一份必漂。导入的都是常量与 fixture，
# 没有 test_* 名，不会被本模块重复收集。
from test_usecases_media_link import CM, MON, TS  # noqa: F401
from helpers import acct_root, mk_row, plain_open_db
import test_media as tm


@pytest.fixture()
def captured(monkeypatch):
    """替掉 MessageReader 与账号解析，捕获传给核心函数的 limit。"""
    seen: dict = {}

    class _StubReader:
        def __init__(self, acct):
            self.acct = acct
            self._drift = []         # 真实 MessageReader 的状态：collect_degradations 会读

        def resolve_one(self, contact, *, prefer_exact=True):
            return ("wxid_target", [])

        def recent(self, chat_id, limit=50, before_ts=None):
            seen["recent_limit"] = limit
            return []

        def display_name(self, chat_id):
            return "张三"

    monkeypatch.setattr(reader, "MessageReader", _StubReader)
    monkeypatch.setattr(account, "resolve_account", lambda a: "acct")
    return seen


def test_recent_clamps_non_positive_limit(captured):
    for n in (-1, 0):
        cli.cmd_recent(SimpleNamespace(account=None, contact="张三", n=n))
        assert captured["recent_limit"] == 1, f"-n {n} 未被夹到 1"


def test_recent_clamps_large_limit_to_500(captured):
    """C2 起 CLI 也夹上界：`-n 1000` 与 MCP 的 1-500 对齐（有意的行为变更）。"""
    cli.cmd_recent(SimpleNamespace(account=None, contact="张三", n=1000))
    assert captured["recent_limit"] == 500


def test_search_clamps_non_positive_limit(env, monkeypatch):
    """`env` 不只是给数据：`usecases._core._refresh_roster` 会开 `store.open()`，缺了它就按
    import 期绑定的 `store.DB_PATH` 打开**真实** index.db（新加的 DDL 会写进去）。"""
    seen: dict = {}

    def fake_search(query, **kwargs):
        seen["limit"] = kwargs["limit"]
        return {"mode": "fts", "total": 0, "hits": []}

    monkeypatch.setattr(account, "resolve_account", lambda a: "acct")
    monkeypatch.setattr(search, "search", fake_search)
    with store.open():
        pass
    for n in (-1, 0):
        cli.cmd_search(SimpleNamespace(account=None, contact=None, query="会议", n=n))
        assert seen["limit"] == 2, f"-n {n} 未被夹到 1（外加一条探「后面还有没有」）"


def test_search_renders_self_as_me(env, capsys):
    """自己发的消息一律印「我」，CLI search 也不例外。

    终审端到端实测的缺口：cmd_recent / cmd_semantic / mcp_server 三处都有
    `is_self` 分支，唯独 search 的 hit 渲染漏了——自己发的私聊消息印成自己的 wxid。
    """
    with store.open() as con:
        store.upsert_batch(con, [mk_row(ACCT, FRIEND, 1, "今晚一起吃饭吗",
                                        is_self=1, sender_id=SELF, ts=T0)])
    assert cli.cmd_search(SimpleNamespace(account=ACCT, contact=None,
                                          query="一起吃饭", n=10)) == 0
    assert capsys.readouterr().out == (
        f"mode=fts total=1\n  [{T0}] {FRIEND} 我: 今晚一起吃饭吗\n")


def test_cut_message_text_ends_with_an_ellipsis(monkeypatch, capsys):
    """正文被截短时要看得出来：不带标记的话，半句话会被当成对方说完了的一整句。"""
    from agent_wechat import usecases

    def body(n: int) -> str:
        return "长" * n

    def hit(n: int) -> dict:
        return {"ts": T0, "chat_id": FRIEND, "is_self": 1, "sender_name": None, "sender_id": None,
                "sender": "我", "content": body(n), "distance": 0.1}

    monkeypatch.setattr(usecases, "recent_messages", lambda *a, **k: SimpleNamespace(
        messages=[SimpleNamespace(ts=T0, is_self=1, content=body(n), media_hint=None)
                  for n in (200, 201)], degraded=()))
    for name in ("search_history", "semantic_search"):
        monkeypatch.setattr(usecases, name, lambda *a, **k: {
            "mode": "x", "total": 2, "hits": [hit(120), hit(121)], "degraded": []})
    for run, limit in (
            (lambda: cli.cmd_recent(SimpleNamespace(account=None, contact="张三", n=2)), 200),
            (lambda: cli.cmd_search(SimpleNamespace(account=None, contact=None, query="长", n=2)), 120),
            (lambda: cli.cmd_semantic(SimpleNamespace(account=None, contact=None, query="长", n=2,
                                                      max_distance=None)), 120)):
        assert run() == 0
        whole, cut = [ln for ln in capsys.readouterr().out.splitlines() if "长" in ln]
        assert whole.count("长") == cut.count("长") == limit
        assert "…" not in whole and body(limit) + "…" in cut


def test_contacts_says_when_the_list_is_cut(monkeypatch, capsys):
    from agent_wechat import usecases
    people = [{"username": f"user_{i:03d}", "kind": "contact", "display": f"同事{i}"} for i in range(201)]
    monkeypatch.setattr(usecases, "contacts", lambda limit=200, **k: people[:limit])
    args = SimpleNamespace(query="同事", account=None)
    assert cli.cmd_contacts(args) == 0
    out, err = capsys.readouterr()
    assert len(out.splitlines()) == 200 and "200" in err and "更具体" in err
    people.pop()
    assert cli.cmd_contacts(args) == 0
    out, err = capsys.readouterr()
    assert len(out.splitlines()) == 200 and err == "", "刚好 200 个不算截断"


# ---------- C1：统一错误契约（core 抛项目异常，CLI 翻转成 stderr + 退出码 1） ----------

def test_main_prints_project_error_to_stderr_and_exits_1(monkeypatch, capsys):
    """错误路径必须是单行中文 + 退出码 1，且**不得**出现 Traceback。"""
    monkeypatch.setattr(account.private, "account_dirs", lambda: [])
    with pytest.raises(SystemExit) as ei:
        cli.main(["contacts", "--account", "wxid_missing_0000"])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "账号目录不存在" in err and "wxid_missing_0000" in err
    assert "Traceback" not in err


def test_main_keeps_argparse_exit_code_2():
    """退出码维持 0/1；argparse 自己的参数错（SystemExit(2)）必须原样保留。"""
    with pytest.raises(SystemExit) as ei:
        cli.main(["definitely-not-a-subcommand"])
    assert ei.value.code == 2


def test_main_success_still_exits_0(monkeypatch):
    class _StubReader:
        def __init__(self, acct):
            self._drift = []         # 真实 MessageReader 的状态：collect_degradations 会读

        def contacts(self, query=None, limit=200):
            return []

    monkeypatch.setattr(account, "resolve_account", lambda a: "acct")
    monkeypatch.setattr(reader, "MessageReader", _StubReader)
    with pytest.raises(SystemExit) as ei:
        cli.main(["contacts"])
    assert ei.value.code == 0


def test_semantic_core_error_reaches_stderr_with_hint(env, monkeypatch, capsys):
    """semantic_search 现在抛异常而非返回 error dict；CLI 的翻转必须含 hint 单行输出。

    `env` 同 test_search_clamps_non_positive_limit：这条也会先经 `_refresh_roster`
    开一次 store——不隔离就会碰真实 index.db。"""
    monkeypatch.setattr(account, "resolve_account", lambda a: "acct")

    def boom(*a, **k):
        # EA-096：core 现在给中立文案，入口专属命令名由 CLI 按异常类型追加
        raise errors.VectorIndexEmpty("向量索引为空", hint="请先构建向量语义索引")

    monkeypatch.setattr(vector, "semantic_search", boom)
    with store.open():
        pass
    with pytest.raises(SystemExit) as ei:
        cli.main(["semantic", "爬山"])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "向量索引为空（请先构建向量语义索引）" in err
    assert "agent-wechat vector-build" in err, "印出来的必须是本入口可执行的命令"
    assert "build_vector_index" not in err, "MCP 工具名不得出现在 CLI 输出里"
    assert "Traceback" not in err

def test_cli_index_unavailable_names_the_cli_rebuild_command(tmp_path, monkeypatch, capsys):
    """EA-096：`media locate` 撞「索引还不存在」→ 只点名 CLI 可执行的 `agent-wechat export`。
    （第八轮：只有 `IndexMissing` 追加命令名；锁/损坏不追加，见 test_store_mcp_adapter.py。）"""
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "missing.db")
    with pytest.raises(SystemExit) as ei:
        cli.main(["media", "locate", "--chat", "wxid_abc123def456"])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "agent-wechat export" in err
    assert "export_full_history" not in err


# ---------- C8：bootstrap 的 print 迁到 CLI，四处输出逐字（同序/同流向 stdout） ----------

def _one_hit_capture(timeout, on_hit=None):
    """`capture_passphrase_lldb` 的桩：只有一个候选，按真实现的约定交给回调。"""
    if on_hit is not None:
        on_hit("ab" * 32)
    return ["ab" * 32]


def test_cmd_bootstrap_renders_the_ownership_warning(monkeypatch, capsys):
    """F6（T9 复审，P3）：EA-005 的用户可见半边（属主未归还的 `⚠️` 行）在 CLI **渲染层**
    零覆盖——`tests/test_bootstrap.py` 那条只断言**事件**存在，于是删掉 `_render_bootstrap`
    的 `warn` 分支，全量 1145 条仍绿。这条把事件钉到 stdout 上。

    判别力（覆盖洞的证明方式）：删掉 cli 里 `elif ev.kind == "warn":` 那两行 → 本测试必红
    （已按此变异验过）。
    """
    from types import SimpleNamespace

    monkeypatch.setattr(bootstrap.account, "wechat_pids", lambda: (999,))
    monkeypatch.setattr(
        bootstrap.account, "status",
        lambda: SimpleNamespace(logged_in=True, current="wxid_testacct01_ab12", pid=999))
    monkeypatch.setattr(bootstrap, "capture_passphrase_lldb", _one_hit_capture)
    monkeypatch.setattr(bootstrap.keys, "verify_passphrase", lambda a, p: ([("m/a.db", True)], 0))
    monkeypatch.setattr(bootstrap.keys, "save_cached_hex",
                        lambda bare, h: "属主未归还（桩）：sudo 之外的用户可能读不到密钥缓存")

    with pytest.raises(SystemExit) as ei:
        cli.main(["bootstrap", "--timeout", "7"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "✅ HMAC 校验通过" in out, "非致命降级不许把整次引导判负——verified 行照报"
    assert "⚠️" in out and "属主未归还" in out, out


def test_cmd_bootstrap_output_is_verbatim(monkeypatch, capsys):
    """跑真实 bootstrap 编排（仅桩掉账号/捕获/校验/落盘），断言 CLI 的完整 stdout。"""
    monkeypatch.setattr(bootstrap.account, "wechat_pids", lambda: (999,))
    monkeypatch.setattr(
        bootstrap.account, "status",
        lambda: SimpleNamespace(logged_in=True, current="wxid_testacct01_ab12", pid=999))
    monkeypatch.setattr(bootstrap, "capture_passphrase_lldb", _one_hit_capture)
    monkeypatch.setattr(
        bootstrap.keys, "verify_passphrase",
        lambda acct, pw: ([("m/message_0.db", True)] * 3 + [("m/message_1.db", False)] * 2, 0))
    saved: dict = {}
    monkeypatch.setattr(bootstrap.keys, "save_cached_hex",
                        lambda bare, h: saved.update(bare=bare, h=h))

    with pytest.raises(SystemExit) as ei:
        cli.main(["bootstrap", "--timeout", "7"])
    assert ei.value.code == 0

    out = capsys.readouterr()
    assert out.err == ""                      # 全部流向 stdout
    assert out.out == (
        "当前登录账号: wxid_testacct01 (pid=999)\n"
        "正在 attach lldb… 请在微信内【退出登录 → 重新登录】以触发密钥派生。\n"
        "捕获到第 1 个候选值，校验中…\n"
        f"✅ HMAC 校验通过 3/5 个库，passphrase 已缓存到 {keys.CACHE_FILE}\n"
        "账号 wxid_testacct01 引导完成。之后所有操作均无需 sudo。\n"
    )
    assert saved == {"bare": "wxid_testacct01", "h": "ab" * 32}


def test_contact_miss_suffix_names_the_cli_command(env, capsys):
    """未命中时 CLI 该提示 `contacts`，不是 MCP 的工具名 list_contacts。

    core 只抛中立的 ContactNotFound；下一步指引是入口专属的，由适配层追加
    （USAGE.md §9「输出约定与错误提示」文档化的就是这一条）。
    """
    with pytest.raises(SystemExit) as ei:
        cli.main(["recent", "张三丰", "--account", ACCT])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert err.strip() == "找不到联系人「张三丰」，请用 contacts 查询"
    assert "list_contacts" not in err          # 不能把 MCP 工具名报给 CLI 用户


# ---------- purge：手写互斥（spec §3）与 dry-run 渲染（spec §6） ----------

def test_purge_without_scope_exits_2(capsys):
    """用法错误 = 2（仓库既有约定：argparse 的参数错是 2、应用层是 1，见 cli.py:281）。"""
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge"])
    assert ei.value.code == 2
    assert "范围" in capsys.readouterr().err


def test_purge_all_with_named_scope_exits_2(capsys):
    """--all 与具名范围互斥。**用手写校验 + parser.error()**，不用 argparse 互斥组：
    互斥组不支持嵌套，把四个 flag 放一组会连 --index --tmp 一起禁掉（spec §3）。"""
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--all", "--keys"])
    assert ei.value.code == 2
    assert "不能与" in capsys.readouterr().err


def _isolate(tmp_path, monkeypatch):
    """把 purge 会碰的路径全部指向 tmp_path，并把外部命令注入桩。patch 的是**模块属性**——
    purge.py 用 `from . import keys` 取常量，所以 patch keys.CACHE_FILE 才生效
    （`from .keys import CACHE_FILE` 那种写法 patch 不掉，会删到真实数据，spec §4）。"""
    from agent_wechat import keys, private, purge, store, tasks, vector
    home = tmp_path / "home"; home.mkdir(parents=True)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(keys, "CACHE_FILE", home / "passphrase.json")
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    # models/ 与 tasks.json 是**没有 CLI 开关**的产物（scope=None）：`--foo` 选不中它们，但
    # `--all` 会删，而 purge 取的正是 known_artifacts() 里那两个**真实路径**。此前不必 patch
    # 只是因为它们仅作为从 home 枚举出的 loose 行存在；升成产物后不 patch 就真的会碰真机
    # ——实测症状是 `purge --all --yes` 去扫真实的 ~/.agent-wechat/models（huggingface 布局里
    # snapshots/ 全是符号链接），报「待删路径是符号链接」退出 1。
    monkeypatch.setattr(vector, "MODEL_CACHE_DIR", home / "models")
    monkeypatch.setattr(tasks, "TASKS_FILE", home / "tasks.json")
    # lsof（_holders）与 tmutil（_tmutil）都经 _run：桩打在最低层，一处覆盖两个外部命令。
    # 不加这个，任何走进 execute/verify 的 CLI 测试都会去跑**真实的** lsof 与 tmutil。
    # 三个字段都是被测代码的隐式契约：_holders 只读 stdout，_tmutil 还要读 returncode 与
    # stderr（非零退出要报「无法判定」而不是「无输出」）。少一个就是一个 AttributeError。
    monkeypatch.setattr(purge, "_run",
                        lambda *a, **kw: type("R", (), {"stdout": "", "stderr": "",
                                                        "returncode": 0})())
    # $TMPDIR 同样要隔离：verify 会 glob 它找 awcap_* 残留，否则读的是本机真实临时目录
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmpdir"))
    # 红线（同 tests/test_purge.py 的 autouse fixture，但查的是结果而不是 patch 列表）：
    # 每一条已知产物的路径都必须落在 tmp_path 下。上面漏 patch 过一次，症状不是测试失败，
    # 而是测试去读真实数据目录——所以兜底断言必须不看具体 patch 了哪些常量。
    for a in purge.known_artifacts():
        assert a.path.is_relative_to(tmp_path), f"红线：{a.path} 指向真实数据目录"
    return home


def _contacts_tree(tmp_path, monkeypatch, contacts) -> None:
    """合成微信账号目录：加密 contact.db（contacts = [(username, remark, nick_name)]）。"""
    wx = tmp_path / "wx"
    enc_db(wx / ACCT / "db_storage" / "contact" / "contact.db", {
        "name2id": ("CREATE TABLE name2id (username TEXT)",
                    [(u,) for u, _remark, _nick in contacts]),
        "contact": ("CREATE TABLE contact (username TEXT, alias TEXT, remark TEXT, "
                    "nick_name TEXT, delete_flag INTEGER)",
                    [(u, None, remark, nick, None)
                     for u, remark, nick in contacts]),
        "chat_room": ("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, "
                      "owner TEXT, ext_buffer BLOB)", []),
    })
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    keys.save_cached_hex(private.bare_wxid(ACCT), PW.encode().hex())


def _contact_tree(tmp_path, monkeypatch, chat_id: str = "victim",
                  display: str = "小李") -> None:
    """加密 contact.db 让真实 ChatContext 把 `display` 解析成 `chat_id`。

    账号目录必须落在 `private.XWECHAT_FILES` 下，显式 `--account ACCT` / `account=ACCT`
    才能通过 `private.account_dirs()` 校验；密钥缓存由 `_isolate` 隔离后落盘。
    """
    _contacts_tree(tmp_path, monkeypatch, [(chat_id, display, None)])


def test_purge_named_scopes_can_combine(tmp_path, monkeypatch):
    """具名范围可任意组合——这正是 argparse 互斥组做不到的那一半（spec §3）。"""
    home = _isolate(tmp_path, monkeypatch)
    (home / "index.db").write_bytes(b"x" * 10)
    # main() 结尾是 raise SystemExit(code)，**从不返回**（cli.py:284）。既有测试一律
    # 写成 pytest.raises(SystemExit) 再断 ei.value.code（tests/test_cli.py:70-71 等）。
    # 写成 `assert cli.main(...) == 0` 的话 SystemExit(0) 会逃出测试体，测试以未捕获
    # 异常失败而非断言失败，实现者会误判成「实现没跑通」。
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--index", "--media", "--moments", "--tmp"])   # dry-run，退出 0
    assert ei.value.code == 0
    assert (home / "index.db").exists()                     # 一个字节没删


@pytest.mark.parametrize("scope", ["keys", "index", "parts", "extras", "media", "moments",
                                   "tmp"])
def test_every_named_scope_has_a_working_flag(scope, tmp_path, monkeypatch, capsys):
    """七个具名范围各要有一个**真的能用**的开关。两半缺一不可：argparse 必须接受
    `--<scope>`（开关存在），且 plan() 里必须有产物认领它（否则是静默空操作——报成功、
    一个字节没删）。

    漂移的两个方向都被这条钉住：加了开关没加产物 → plan 抛「未知的范围」、退出 1（不是 0）；
    加了产物没加开关 → argparse 退 2。tests/test_purge.py 里另有一条钉住名单本身。
    """
    _isolate(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", f"--{scope}"])
    assert ei.value.code == 0, f"--{scope} 没被接受，或 dry-run 不是干净退出"
    out = capsys.readouterr().out
    assert f"  {scope} " in out, f"--{scope} 没有渲染出属于它的行：{out!r}"


def test_purge_refused_renders_single_line_not_traceback(tmp_path, monkeypatch, capsys):
    """有进程持有产物时，CLI 必须打一行中文（含 hint）到 stderr 并退 1，
    而不是让 PurgeRefused 穿透成 traceback——这正是 C1 契约要消灭的东西，spec §6 有明文行。

    **这条路径此前零覆盖**，而且藏法和 T6 那个 NameError 一模一样：_isolate 的 _run 桩
    令 _holders 恒返回 []，于是占用拒绝这个分支一次都不会进——被桩挡住的不可达代码，
    看起来像被测过。"""
    from agent_wechat import purge as _purge
    home = _isolate(tmp_path, monkeypatch)
    (home / "passphrase.json").write_bytes(b"x")
    monkeypatch.setattr(_purge, "_holders",
                        lambda p: [4242] if p.name == "passphrase.json" else [])
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--keys", "--yes"])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "4242" in err, f"拒绝理由必须带 pid，实际：{err!r}"
    assert "（" in err, f"to_text 应渲染成 message（hint），实际：{err!r}"
    assert "Traceback" not in err
    assert (home / "passphrase.json").exists()          # 拒绝时一个字节都没删


def test_render_residue_shows_held_with_pids(capsys):
    """held 的**渲染层**钉子。T6 的复审指出：execute 在有进程持有时会拒绝执行，
    所以走 cli.main 不可能构造出「verify 时有进程持有」的状态——这条只能直接单测渲染函数。

    空 pid 列表的**过滤在 verify 侧**（purge.py 的 `and (pids := _holders(...))`），
    渲染层并不设防：它只是照 `','.join(map(str, pids))` 直印。本测试钉的是**格式串**，
    即那些 pid 确实会被印出来，而不是断言渲染函数自带空列表守卫。"""
    from agent_wechat import cli as _cli, purge as _purge
    rep = _purge.ResidueReport(not_removed=(), kept=(), held={"index.db": [4242]},
                               tmp_leaks=(), tm_excluded="否", snapshots="无输出")
    _cli._render_residue(rep)
    out = capsys.readouterr().out
    assert "index.db" in out and "4242" in out
    assert "pid  持有" not in out           # 空 pid 的假警告形态


def test_purge_yes_executes_and_reports(tmp_path, monkeypatch, capsys):
    """--yes 是唯一真正删东西的路径，其汇总行「已删除 N 项，释放 X」是两条裁定的**唯一
    用户可见出口**——而 T7 的四个测试此前全是 dry-run 或以退出码 2 结束，这条路径零覆盖，
    只有 T9 的手工验收护着，手工验收不防回归。"""
    home = _isolate(tmp_path, monkeypatch)
    (home / "passphrase.json").write_bytes(b"x" * 2_000_000)   # 2 MB，便于断言体积
    (home / "index.db").write_bytes(b"y" * 3000)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--keys", "--yes"])
    assert ei.value.code == 0
    assert not (home / "passphrase.json").exists()
    assert (home / "index.db").exists()          # 范围外的一个字节没删
    out = capsys.readouterr().out
    assert "已删除 1 项" in out
    assert "2 MB" in out, f"freed 必须反映真实字节数，而实际输出是：{out!r}"


def test_render_plan_shows_tree_size_for_directory(tmp_path, monkeypatch, capsys):
    """目录行必须显示**整树**体积，不能是 inode 自身大小。

    这条此前是反过来的（要求目录行印「—」占位）：当时 `PlanItem.size` 对目录取
    `lstat().st_size`，与 execute 汇总行的 `destroy.tree_size` 差好几个数量级，渲染器只好回避。
    回避的代价是**最大的一项看不到体积**——media/ 有 10 GB，在那张用户据以说 --yes 的表上
    看起来无事发生。修法挪到了源头：`_item` 对目录走 `destroy.tree_size`，两处同源，渲染器不必再藏。
    """
    home = _isolate(tmp_path, monkeypatch)
    (home / "tmp").mkdir()
    (home / "tmp" / "plaintext.db").write_bytes(b"x" * 500_000)   # 目录里确实有半 MB 明文
    with pytest.raises(SystemExit):
        cli.main(["purge", "--tmp"])
    out = capsys.readouterr().out
    assert "500 KB" in out, f"目录行必须显示整树体积：{out!r}"
    assert "—" not in out, f"不该再有「—」占位（它等于让用户看不见要删多少）：{out!r}"


def test_purge_dry_run_spells_out_the_unrebuildable_exclusion_count(tmp_path, monkeypatch, capsys):
    """spec §4.1③：排除清单是**唯一一个删了就不可重建**的产物，`--all` 的计划表必须为它
    单列一句给出条数。dry-run 是用户**唯一**能先看到后果的地方，而条数此前只在 `--yes`
    分支取、且印在删除**之后**——「这一删我会失去多少」在最该看到的地方看不到。

    两半都要钉，缺一半就是个假判据：
    · `--all` 印条数（清单确实会随之失效）；
    · `--index` **不印**——清单必须活过索引重建（spec §4.1①），在那儿说「随之失效」是假话。
    """
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions, store
    con = store.connect()
    md5 = "a" * 32
    exclusions.add(con, [(f"acct|{md5}|message_0.db|{n}", "acct", md5) for n in range(3)])
    con.commit()
    con.close()

    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--index"])            # 不加 --yes
    assert ei.value.code == 0
    out = capsys.readouterr().out
    # 判据是「个会话的排除随之失效」这句**失效声明**，不是「不可重建」四个字：01-A 之后 `--index` 的预览
    # 会列出 index.db 里不可重建的人工记录，并说明排除清单不可重建但 `--index` 不动它。
    assert "个会话的排除随之失效" not in out, f"清单活过索引重建，--index 不许说它失效：{out!r}"
    assert "`purge --index` 不动它" in out

    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--all"])              # 不加 --yes
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "不可重建：3 条、1 个会话的排除随之失效，被删内容下次导出会回来" in out, \
        f"计划表必须给出条数（它是不可重建的那一项）：{out!r}"
    assert exclusions.path().exists(), "dry-run 一个字节都不该动"
    with exclusions.standalone() as con:
        assert exclusions.count(con) == 3

    # 第三路：读不出来。按 M-6 单独一句降级（**不能静默**），且**不许**说成「0 条」——
    # 那是「一条都没被挡」的意思，与事实正相反，而用户正是据这句话判断重导会不会把已删
    # 内容带回来。判据落在渲染分支上，故只把「读」这一下换成桩。
    monkeypatch.setattr(cli, "_exclusion_count", lambda: (None, "坏掉了"))
    with pytest.raises(SystemExit):
        cli.main(["purge", "--all"])
    captured = capsys.readouterr()
    assert "排除清单读不出来（坏掉了）" in captured.err, \
        f"读不出来必须出声（它说的是「无法确认还在不在生效」）：{captured.err!r}"
    assert "不可重建：0 条" not in captured.out, captured.out


def test_exclusion_count_keeps_the_missing_file_sentinel(tmp_path, monkeypatch):
    """`_exclusion_count` 的四态各是各的，**不许合并**（那是 M-6 契约的下半截）。

    `(None, None)`（文件不在）与 `((0, 0), None)`（清单在、0 条）在下游**不同义**：`--index`
    执行末尾那句「排除清单保留：N 条」判的是 `ex_count is not None`——哨兵丢了，就会对着
    一份**不存在**的清单说「保留 0 条、重建索引后仍生效」。

    **这条的判别性**：`_exclusion_count` 现在走 `exclusions.standalone()`，而它对缺失文件
    给的是内存空表（读出来 0 条）。删掉那句存在性检查，第一格就从 `(None, None)` 变成
    `((0, 0), None)`——本条的第一次断言即红（复审实测：删掉后 test_cli + test_purge +
    test_exclusions 共 190 条全绿，只有本条会红）。
    """
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions, messages, store

    assert cli._exclusion_count() == (None, None), "文件不在 → 哨兵，不是「读到 0 条」"

    with store.open():                       # 空清单：文件已建出来（schema 在、0 行）
        pass
    assert cli._exclusion_count() == ((0, 0), None), "空清单就是 0 条，与「没清单」是两回事"

    md5 = messages.chat_md5("victim")
    with store.open() as con:
        exclusions.add(con, [(f"acct|{md5}|message_0.db|{n}", "acct", md5) for n in range(3)])
        con.commit()
    assert cli._exclusion_count() == ((3, 1), None)

    (home / "exclusions.db").write_bytes(b"not a database at all")
    count, err = cli._exclusion_count()
    assert count is None and err, "读不出来要报原因（**绝不抛**，也绝不报成 0 条）"


def test_the_unrebuildable_line_goes_by_the_flag_not_by_the_path(capsys):
    """「不可重建：N 条、M 个会话的排除随之失效」那句的判据是 `Artifact.unrebuildable` 这个**标志**，
    不是「路径等于排除清单」——所以这条用的是个**假产物**：路径故意不是
    `exclusions.path()`，照样要印。

    判别法（本轮实测）：把 `cli.py` 的判据换回 `i.artifact.path == exclusions.path()`，
    **这条红**，而上面那条走 `--all` 的仍绿——那正是按路径比对那版的盲区：第二件不可重建的
    产物会被静默漏掉，真产物改名/换路径也会连带把这句话弄丢。标志不依赖任何一个路径。
    """
    from agent_wechat import exclusions, purge
    fake = purge.Artifact(None, pathlib.Path("/nowhere/not-the-exclusions-db"), "file", True,
                          "重新导出：需联网抓 CDN", unrebuildable=True)
    # 这条断言护的是**本测试自己的判别力**：假产物的路径一旦与真产物重合，两种判据都会印，
    # 这条就退化成「怎么改都绿」的假护栏。
    assert fake.path != exclusions.path()
    plan = purge.PurgePlan(True, (purge.PlanItem(fake, False, 0, False),), ())
    cli._render_plan(plan, (7, 2), None)
    out = capsys.readouterr().out
    assert "不可重建：7 条、2 个会话的排除随之失效" in out, f"判据必须是 unrebuildable 标志：{out!r}"


def test_purge_all_dry_run_renders_loose_rows(tmp_path, monkeypatch, capsys):
    """--all 的 `plan.loose` 渲染分支此前**从未被执行过**：测试全用具名范围，
    报告的冒烟也用 `--index`。那儿一个格式串写坏会静默发布，而它正是
    spec §3「枚举 HOME_DIR 顶层条目逐条列出」那条要求的落点。"""
    home = _isolate(tmp_path, monkeypatch)
    (home / "leaked.db").write_bytes(b"stray")      # 真散落：不属于任何已知产物
    # `--all` 只接受「看起来像数据目录」的目录：至少有一个本工具的文件型产物
    (home / "tasks.json").write_bytes(b"{}")
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--all"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "leaked.db" in out
    assert "不属于任何已知产物" in out
    # 敏感度写「未知」而不是留空：这张表里空着读起来是「已检查过、不要紧」，
    # 而真实含义是「没人认识它」——两者正相反。
    assert "未知" in out, f"无主条目的敏感度必须写「未知」：{out!r}"
    assert (home / "leaked.db").exists()            # dry-run，一个字节没删


def test_render_plan_all_shows_size_for_loose_entries(tmp_path, monkeypatch, capsys):
    """spec §3 的 `--all` 样例表里 `models/` 有 95 MB、`tasks.json` 有 2 B，而实现只印路径。
    目录必须用**整树**体积，不能用 `lstat().st_size`（inode 自身大小）——那正是 T4 在 freed
    上修过的同一个错误的兄弟形态，落在渲染器里：models/ 会印成「96 B」。"""
    home = _isolate(tmp_path, monkeypatch)
    (home / "models").mkdir()
    (home / "models" / "model.onnx").write_bytes(b"x" * 500_000)
    (home / "tasks.json").write_bytes(b"{}")
    with pytest.raises(SystemExit):
        cli.main(["purge", "--all"])
    out = capsys.readouterr().out
    assert "500 KB" in out, f"loose 目录行必须印整树体积（不是 inode 大小）：{out!r}"
    assert "2 B" in out, f"loose 文件行必须印体积：{out!r}"


def test_render_plan_uses_decimal_units(tmp_path, monkeypatch, capsys):
    """体积单位必须是十进制且标签与数字相符。此前 ≥1 GiB 分支除以 1024**3 却标 GB
    （印 4.94 GB，与 help 的 5.3 GB 打架），小文件走 MiB 分支把 182 B 印成 0.0 MiB
    （读起来像空文件）——同一个文件在一次会话里出现三个数字。"""
    home = _isolate(tmp_path, monkeypatch)
    (home / "index.db").write_bytes(b"x" * 2_000_000)      # 2 MB
    (home / "passphrase.json").write_bytes(b"y" * 182)     # 182 B
    with pytest.raises(SystemExit):
        cli.main(["purge", "--index", "--keys"])
    out = capsys.readouterr().out
    assert "2 MB" in out, f"十进制 MB 未出现：{out!r}"
    assert "182 B" in out, f"小文件必须印字节数而不是 0.0 MiB：{out!r}"


def test_human_size_never_rounds_into_the_next_unit():
    """999,500–999,999 此前印成「1000 KB」、999,999,999 印成「1000.0 MB」——用户按单位读
    会以为「1000.0 MB」比「1.00 GB」还大（真实值差 1 字节）。舍入把数字推进下一档时，
    单位必须跟着走。

    同时钉住 spec §3 计划表的五个样例：GB 保两位小数、整数不印「.0」——`5.30 GB` 与
    `12 MB` 只在「整数省略小数」这一条规则下同时成立（spec 自己的格式并不自洽，
    这是唯一解）。"""
    assert cli._human_size(999_499) == "999 KB"
    assert cli._human_size(999_500) == "1.0 MB"
    assert cli._human_size(999_999) == "1.0 MB"
    assert cli._human_size(999_949_999) == "999.9 MB"
    assert cli._human_size(999_999_999) == "1.00 GB"
    assert cli._human_size(5_300_000_000) == "5.30 GB"
    assert cli._human_size(12_000_000) == "12 MB"
    assert cli._human_size(182) == "182 B"
    assert cli._human_size(95_000_000) == "95 MB"
    assert cli._human_size(2) == "2 B"


def test_purge_index_help_has_no_hardcoded_size(capsys):
    """help 里硬编码的「5.3 GB」与渲染器是两个独立数字来源，会随索引增长漂移（今天一致
    纯属巧合）。argparse 的 help 是构建时字符串，动态取值要在 --help 时读盘——不合适。
    这个数字的正确位置是 dry-run 表，那里它取自真实产物。"""
    with pytest.raises(SystemExit):
        cli.main(["purge", "--help"])
    out = capsys.readouterr().out
    assert "5.3 GB" not in out, f"help 不该带会漂移的硬编码体积：{out!r}"
    assert "--index" in out, "反面：别把整行 help 删掉来过关"
    assert "MiB" not in out and "4.94 GB" not in out


def test_purge_all_refuses_on_empty_home_env(tmp_path, monkeypatch, capsys):
    """`AGENT_WECHAT_HOME=`（设了但为空）会让 os.environ.get 返回 ""，
    而 Path("") 是 `.`——`purge --all --yes` 因此会递归删掉当前工作目录。
    实测确认过：目录连内容全没，而最后一行还打着 ✅。这是一道数据丢失闸门。

    注意这条**不走 `_isolate`**：`_isolate` 会把 HOME_DIR patch 成绝对路径，正好把这个缺陷
    掩掉。也因此它必须由 plan() 的第一道闸门拦下——任何一次 execute 都已经太晚了。

    `chdir(tmp_path)` 是**爆炸半径控制**，不是隔离洁癖：闸门一旦回归，这条测试做的第一件事就是
    rmtree 当前工作目录，而 pytest 的 CWD 就是仓库本身。绑到 tmp_path 后，回归只毁一个临时目录，
    测试仍然照常红（断言「相对路径」在 stderr 里）。"""
    from agent_wechat import private as _private
    monkeypatch.chdir(tmp_path)          # CWD 就是缺陷要删的东西，先挪到临时目录
    monkeypatch.setenv("AGENT_WECHAT_HOME", "")
    monkeypatch.setattr(_private, "HOME_DIR", pathlib.Path(""))
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--all", "--yes"])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "相对路径" in err and "Traceback" not in err


def test_bare_purge_lists_each_scope_once(capsys):
    """范围名从产物表来，一个范围好几样产物：报用法错时每个开关只列一次。"""
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge"])
    assert ei.value.code == 2
    flags = capsys.readouterr().err.split("必须指定至少一个范围：")[1].split()
    flags = [f for f in flags if f != "/"]
    assert len(flags) == len(set(flags)) and {"--keys", "--index", "--media", "--all"} <= set(flags)


def test_purge_dry_run_refuses_symlink_loop_without_traceback(tmp_path, monkeypatch, capsys):
    """指向符号链接环的 AGENT_WECHAT_HOME 让裸 RuntimeError 穿透 CLI——而这条是 **dry-run**：
    用户只是想看看会删什么，拿到的是一整个 traceback。核心修复在 purge._check_home_is_sane，
    这里钉的是用户可见的那个结果：退 1、理由可读、不出现 traceback。

    不走 `_isolate`：它会把 HOME_DIR patch 成绝对路径，正好把这个输入掩掉。
    闸门在 plan() 第一句，所以任何真实产物都不会被 lstat 到。"""
    from agent_wechat import private as _private
    a = tmp_path / "a"; b = tmp_path / "b"
    a.symlink_to(b); b.symlink_to(a)
    monkeypatch.setattr(_private, "HOME_DIR", a)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--index"])          # dry-run：没有 --yes
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err, f"不得以裸异常穿透：{err!r}"
    assert "无法解析" in err


def test_status_refuses_symlink_loop_home_without_traceback(tmp_path, monkeypatch, capsys):
    """status 是诊断命令：环境坏掉时它正是用户唯一的工具，不能自己也崩。
    头三行不依赖 HOME_DIR，照常打印；到读缓存那行转成项目异常，退 1、理由可读。

    账号用 stub——不依赖微信此刻是否在跑（真实 st.accounts 为空时循环不执行，
    这条测试就会静默地什么都不测）。"""
    from agent_wechat import private as _private
    a = tmp_path / "a"; b = tmp_path / "b"
    a.symlink_to(b); b.symlink_to(a)
    monkeypatch.setattr(account, "status",
                        lambda: SimpleNamespace(running=False, current=None,
                                                accounts=["wxid_stub_ab12"], pid=None))
    monkeypatch.setattr(_private, "HOME_DIR", a)
    monkeypatch.setattr(keys, "CACHE_FILE", a / "passphrase.json")
    with pytest.raises(SystemExit) as ei:
        cli.main(["status"])
    assert ei.value.code == 1
    out, err = capsys.readouterr()
    assert "本机账号: wxid_stub_ab12" in out, f"不依赖 HOME_DIR 的部分该照常输出：{out!r}"
    assert "Traceback" not in err, f"不得以裸异常穿透：{err!r}"
    assert "无法读取" in err


def test_purge_dry_run_prints_absolute_target(tmp_path, monkeypatch, capsys):
    """计划表必须印出绝对目标目录。此前只印相对路径（`keys passphrase.json`、`all sub`），
    用户按下 --yes 时看不出这些相对路径指的是当前工作目录。"""
    home = _isolate(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--all"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert f"目标目录：{home.resolve()}" in out, f"计划表未印绝对目标：{out!r}"


def test_purge_index_refuses_when_artifact_parent_unreadable(tmp_path, monkeypatch, capsys):
    """产物父目录不可搜索时，CLI 必须是「一行中文 + 退出码 1」，不是 traceback。
    实测（修复前）：`purge --index --yes` 从 purge.py 的 is_symlink() 抛裸 PermissionError
    穿透到用户面前。这里把 index.db 挪进一个 mode 000 的子目录——HOME_DIR 本身仍可读，
    所以 plan 那道「目录不可读」的闸门不触发，走的正是这条历史 traceback 路径。"""
    from agent_wechat import store as _store
    home = _isolate(tmp_path, monkeypatch)
    sub = home / "sub"; sub.mkdir()
    (sub / "index.db").write_bytes(b"x" * 10)
    monkeypatch.setattr(_store, "DB_PATH", sub / "index.db")
    os.chmod(sub, 0o000)
    try:
        with pytest.raises(SystemExit) as ei:
            cli.main(["purge", "--index", "--yes"])
    finally:
        os.chmod(sub, 0o700)
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert len(err.strip().splitlines()) == 1, f"应当是单行中文，实际：{err!r}"
    assert (sub / "index.db").exists()


def test_purge_dry_run_refuses_when_artifact_parent_unreadable(tmp_path, monkeypatch, capsys):
    """dry-run 也必须退 1，而不是对着**活文件**印「（不存在）」——这个命令的全部价值就在于让
    用户在动手前看清将发生什么。根因是 _item() 把 lstat 的 OSError 一律当成「不存在」，
    这条走的是 plan 阶段（没有 --yes）。"""
    from agent_wechat import store as _store
    home = _isolate(tmp_path, monkeypatch)
    sub = home / "sub"; sub.mkdir()
    (sub / "index.db").write_bytes(b"x" * 10)
    monkeypatch.setattr(_store, "DB_PATH", sub / "index.db")
    os.chmod(sub, 0o000)
    try:
        with pytest.raises(SystemExit) as ei:
            cli.main(["purge", "--index"])              # dry-run：没有 --yes
    finally:
        os.chmod(sub, 0o700)
    assert ei.value.code == 1
    out, err = capsys.readouterr()
    assert "无法读取待删路径" in err and "Traceback" not in err
    assert "将删除" not in out, f"拒绝时不得印出计划表：{out!r}"


def test_purge_all_yes_reports_home_removed(tmp_path, monkeypatch, capsys):
    """`--all` 成功时 removed 数的是 HOME_DIR 的顶层条目，目录自身不在其中——空目录的 --all
    会印「已删除 0 项，释放 0 B」，用户从输出里看不出「目录本身也没了」。"""
    home = _isolate(tmp_path, monkeypatch)
    (home / "index.db").write_bytes(b"x" * 10)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--all", "--yes"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert not home.exists()
    assert "数据目录本身" in out, f"未报告目录自身也被删：{out!r}"


def test_purge_all_scopeless_artifacts_are_full_rows(tmp_path, monkeypatch, capsys):
    """`models/` 与 `tasks.json` 有拥有者、没有 CLI 开关（scope=None）。它们此前的呈现是
    loose 段里一句「已知产物：…」——**敏感度与重建代价两列是空的**，而整张 `--all` 表的意义
    就在于让用户看清自己要删掉什么、删了要付什么代价。

    现在它们进 items 段，与有开关的产物共用同一套列。spec §3「每行点名它属于哪个已知产物」
    那条要求因此以更强的形式满足：不只是点名，还带上了那两列。"""
    home = _isolate(tmp_path, monkeypatch)          # 这两个常量由 _isolate 一并重定向
    (home / "models").mkdir()
    (home / "tasks.json").write_text("{}")
    (home / "leaked.db").write_bytes(b"stray")
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--all"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    lines = {name: next(l for l in out.splitlines() if name in l)
             for name in ("models", "tasks.json", "leaked.db")}
    assert "重新下载" in lines["models"], "models 行必须带重建代价——loose 行时代这一列是空的"
    assert "否" in lines["models"], "models 是公开模型资产，敏感度列应为「否」"
    assert "敏感" in lines["tasks.json"], "任务记录里有导出过的会话 id，不能标成「否」"
    # 反断言：它们不得再作为「不属于任何已知产物」的散落行出现——那读起来是「没人认识的野
    # 文件」，而 models/ 恰恰是向量模型的落点（删了要重新下载）。
    assert "不属于任何已知产物" not in lines["models"]
    assert "不属于任何已知产物" not in lines["tasks.json"]
    assert "不属于任何已知产物" in lines["leaked.db"]


def test_purge_dry_run_prints_plan_and_deletes_nothing(tmp_path, monkeypatch, capsys):
    home = _isolate(tmp_path, monkeypatch)
    (home / "index.db").write_bytes(b"x" * 2048)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--index"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "将删除" in out and "未删除任何文件" in out
    assert (home / "index.db").exists()


def test_purge_index_says_the_exclusion_list_survives(tmp_path, monkeypatch, capsys):
    """`purge --index` 是常规操作（回收 5.6 GB / 强制重建）。它删完之后必须**响亮地**
    告诉用户排除清单还在——否则用户会以为隐私删除随索引一起没了，
    或者更糟：以为索引没了删除就没了、于是不敢重建。"""
    # 用既有的 _isolate；预先塞两条墓碑
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions, store
    with store.open() as con:
        exclusions.add(con, [("a|m|message_0.db|1", "a", "m"),
                             ("a|m|message_0.db|2", "a", "m")])
    (home / "index.db").write_bytes(b"x" * 10)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--index", "--yes"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "排除清单保留" in out and "2 条" in out
    assert (home / "index.db").exists() is False


def test_exclusions_survive_index_purge(tmp_path, monkeypatch):
    """**AC4 前半、不变式①（spec §4.1）**：`purge --index` 之后排除清单必须**还在**。

    它没了，用户重建后以为早删干净的会话原样回来，而**他不会知道**——所以这条不挂任何
    标记：它是全套里唯一一条断言「清单活过 --index」的测试（上面那条只断言那句提示，
    不断言文件本身）。与后半（重导后仍被拦）是两个不同的东西，故意分开两条。
    """
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions, store
    with store.open() as con:
        exclusions.add(con, [("a|aaaa|message_0.db|1", "a", "aaaa")])
    (home / "index.db").write_bytes(b"x" * 10)
    with pytest.raises(SystemExit):
        cli.main(["purge", "--index", "--yes"])
    assert (home / "exclusions.db").exists(), "排除清单必须活过 --index"
    with store.open() as con:
        assert exclusions.count(con) == 1


def test_reimport_after_index_purge_is_still_blocked(tmp_path, monkeypatch):
    """**AC4 后半**：重建索引之后，那批仍必须被拦（spec §5.4 第 1 条）。

    拦在**写入端**的判据是 Task 4 的（`_filter_excluded` + `upsert_batch` 的返回值）。
    """
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions, store
    with store.open() as con:
        exclusions.add(con, [("a|aaaa|message_0.db|1", "a", "aaaa")])
    (home / "index.db").write_bytes(b"x" * 10)
    with pytest.raises(SystemExit):
        cli.main(["purge", "--index", "--yes"])
    with store.open() as con:          # 重建索引（store.open 会把 schema 建回来）
        n = store.upsert_batch(con, [{
            "msg_key": "a|aaaa|message_0.db|1", "account": "a", "chat_md5": "aaaa",
            "chat_id": "victim", "shard": "message_0.db", "local_id": 1, "server_id": 1,
            "ts": 100, "msg_type": 1, "sender_id": None, "sender_name": None,
            "is_self": 0, "content": "本该删掉的", "media_hint": None}])
        assert n == 1, "重建索引之后那条仍必须被拦"
        assert con.execute("SELECT count(*) FROM messages").fetchone()[0] == 0


def test_purge_all_says_how_many_exclusions_are_lost(tmp_path, monkeypatch, capsys):
    """`--all` 是真把清单删掉的那条路，它必须报出**失去了多少条**（spec §4.1③）——
    而这个数只能是删**之前**那份：删完文件就没了，那时读只剩 0 或「没有」。"""
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions, store
    with store.open() as con:
        exclusions.add(con, [("a|m|message_0.db|1", "a", "m"),
                             ("a|m|message_0.db|2", "a", "m")])
    (home / "index.db").write_bytes(b"x" * 10)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--all", "--yes"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert not home.exists()
    assert "排除清单已随之删除：2 条" in out, f"--all 必须报出删前那份计数：{out!r}"


def test_purge_all_does_not_claim_an_empty_list_was_lost(tmp_path, monkeypatch, capsys):
    """空清单是**常态**：`store.connect()` 每次都把 exclusions.db 建出来，所以每个跑过一次
    工具的用户都有它。此时「已随之删除：0 条排除失效」是假话——没有任何东西失效。"""
    home = _isolate(tmp_path, monkeypatch)
    with store.open():                 # 只把清单文件建出来，一条墓碑都不写
        pass
    (home / "index.db").write_bytes(b"x" * 10)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--all", "--yes"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert not home.exists()
    assert "排除清单" not in out, f"空清单不该印「已随之删除」那句：{out!r}"


def test_purge_index_says_when_the_exclusion_list_is_unreadable(tmp_path, monkeypatch,
                                                                capsys):
    """**「读不了」必须与「没有清单」分开说**（M-6）——两者此前都返回 `None`、都不出声，
    而含义正相反：前者意味着**无法确认排除还在不在生效**（用户此刻最需要知道的一句），
    后者是常态（`store.connect()` 每次都把清单文件建出来）。

    夹具是「不是数据库的文件」：`ATTACH` 本身不报错，读它才报 `file is not a database`。
    提示走 stderr、且**不影响退出码**——这句提示不该把销毁本身弄成失败。
    """
    home = _isolate(tmp_path, monkeypatch)
    (home / "exclusions.db").write_bytes("这不是一个数据库".encode())
    (home / "index.db").write_bytes(b"x" * 10)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--index", "--yes"])
    assert ei.value.code == 0, "读不出来只是提示，不许把销毁本身弄成失败"
    captured = capsys.readouterr()
    assert "排除清单读不出来" in captured.err, f"这句必须印出来：{captured.err!r}"
    assert "排除清单保留" not in captured.out, "读不出来时不许说「保留 N 条」"


def test_purge_all_says_an_unreadable_list_is_gone_without_a_count(tmp_path, monkeypatch,
                                                                   capsys):
    """`--all` 把读不出来的清单**真删掉**时，后果那句话照样要说（M-6）：
    条数缺了不代表「被删内容下次导出会回来」这条后果也缺了——那正是用户必须知道的。"""
    home = _isolate(tmp_path, monkeypatch)
    (home / "exclusions.db").write_bytes("这不是一个数据库".encode())
    (home / "index.db").write_bytes(b"x" * 10)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--all", "--yes"])
    assert ei.value.code == 0
    assert not home.exists()
    captured = capsys.readouterr()
    assert "排除清单读不出来" in captured.err, "那句警告（读不出来）照旧要在 stderr 上"
    # 「已随之删除」那句与它的兄弟（带条数的那句）同在 stdout：这里是同一句话的**缺数据形态**。
    assert "条数读不出来" in captured.out and "下次导出会回来" in captured.out


# ---------- T6：降级说明的出口（spec §7） ----------

def test_recent_renders_degradation_to_stderr_not_stdout(env, tmp_path, monkeypatch,
                                                         capsys):
    """降级是**成功但有保留**——它不该污染 stdout（那是给人看的表，也是管道里
    机器可读的部分），所以走 stderr（spec §7）。"""
    from agent_wechat import private
    root = tmp_path / "wxdrift"
    shutil.copytree(env.wx, root)
    drift_tree(root, ACCT, drop_table="chat_room")
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    with pytest.raises(SystemExit) as ei:
        cli.main(["recent", FRIEND, "-n", "3", "--account", ACCT])
    assert ei.value.code == 0
    out, err = capsys.readouterr()
    assert "显示名暂不可用" in err
    assert "显示名暂不可用" not in out


def test_search_renders_roster_degradation_to_stderr_not_stdout(env, tmp_path,
                                                                monkeypatch, capsys):
    """Ruling 13：search 的 hits 靠名册取 `sender_name`（`search.py:13`），而
    `_refresh_roster` 吞掉漂移——显示名**静默**回落成 wxid，用户无从知道。所以这条路
    也要与 recent 同一个出口：stderr 一行说明，stdout 不含它。走真实链路（漂移的
    contact.db：`chat_room` 没了、检索本身照常）。"""
    from agent_wechat import private
    root = tmp_path / "wx"
    drift_tree(root, ACCT, drop_table="chat_room")
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    with store.open():
        pass
    assert cli.cmd_search(SimpleNamespace(account=ACCT, contact=None,
                                          query="会议记录", n=5)) == 0
    out, err = capsys.readouterr()
    assert out == "mode=fts total=0\n"          # 空索引：stdout 只有表头这一行
    assert "显示名" in err


def test_semantic_renders_degradation_to_stderr_not_stdout(monkeypatch, capsys, tmp_path):
    """semantic 的 hits 同样靠名册（`display` 由 `display_name` 富化，Ruling 13）。
    这条走**用例层**：漂移挂在 reader 上（T4 记的形状），`usecases.semantic_search`
    翻成信封的 degraded，CLI 把它印到 stderr——接线与渲染一起钉住。"""
    from agent_wechat import private, store

    class _DriftedReader:
        def __init__(self, acct):
            self._drift = [errors.SchemaDrift("roster", "contact/contact.db", "chat_room")]

        def roster(self):
            return []                    # 名册不可用 → 空 → 不写库（T5 的守卫）

    monkeypatch.setattr(account, "resolve_account", lambda a: "acct")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")   # _refresh_roster 会开库
    # HOME_DIR 也要隔离：store.connect → private.ensure_home_dirs() 否则会对真实
    # ~/.agent-wechat 做 mkdir 并跑一次 tmutil addexclusion
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)
    monkeypatch.setattr(reader, "MessageReader", _DriftedReader)
    monkeypatch.setattr(vector, "semantic_search", lambda *a, **k: {
        "mode": "semantic", "total": 0, "hits": []})
    with store.open():
        pass
    assert cli.cmd_semantic(SimpleNamespace(account=None, contact=None,
                                            query="爬山", n=5, max_distance=None)) == 0
    out, err = capsys.readouterr()
    assert out == "mode=semantic total=0\n"
    assert "显示名" in err             # 策略表的文案（不是表名），与 recent 同一出口


def test_export_renders_username_pool_degradation_to_stderr(env, tmp_path, monkeypatch, capsys):
    """`username_pool` 是**唯一按设计降级**的能力（spec §6），而 export 是它唯一的
    消费者——导出只返回行数，漂移以前被丢掉：索引里静默躺着 `md5:<hex>` 会话，之后按
    群名 search 返回 0 且**无任何提示**。更糟的是它把一个原本响亮的失败（裸
    OperationalError → 导出失败）变成了「成功」。降级说明走 stderr、不进 stdout——那是
    给人看的表，也是管道里机器可读的部分（spec §7）。"""
    from agent_wechat import private
    root = tmp_path / "wx"
    ds = root / ACCT / "db_storage"
    # session 源漂移：SessionTable 少了 username 列（微信改列比删表常见）。
    # 导出本身照常跑——消息在分片里，与 session 无关。
    enc_db(ds / "session" / "session.db", {
        "SessionTable": ("CREATE TABLE SessionTable (user_name TEXT)", [(FRIEND,)])})
    build_shard(root, ACCT, "message_0.db", {FRIEND: [(1, 1, 1, T0, "你好", 0)]}, [FRIEND])
    monkeypatch.setattr(private, "XWECHAT_FILES", root)

    assert cli.cmd_export(SimpleNamespace(account=ACCT, contact=None, full=False)) == 0
    out, err = capsys.readouterr()
    assert out == ("  已写入 1 行…\n"
                   f"完成：本轮 1 行；索引总量 {{'messages': 1, 'chats': 1, 'last_ts': {T0}}}\n")
    assert "部分会话的显示名无法反查" in err      # 策略表的文案，用户不需要知道表名
    assert "SessionTable" in err                 # Degradation 形状带得出诊断


# ---------- media export / media rebuild-refs（CLI 渲染层；用例层测试在 test_usecases.py） ----------

def _simple_image_tree(tmp_path, monkeypatch):
    """一份可导出的合成图片树：KV 密钥码、4 个一致样本、1 张目标图。"""
    docs = tmp_path / "docs"
    kv = docs / "app_data/net/kvcomm"
    kv.mkdir(parents=True)
    (kv / "key_999999_1_2_3_4_5_input.statistic").write_bytes(b"")
    wx = docs / "xwechat_files"
    (wx / ACCT / "db_storage" / "message").mkdir(parents=True)
    monkeypatch.setattr(private, "CONTAINER", docs)
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    aes = hashlib.md5(("999999" + private.bare_wxid(ACCT)).encode()).hexdigest()[:16].encode()
    img = wx / ACCT / "msg/attach" / CM / MON / "Img"
    img.mkdir(parents=True)
    (img / "aaaa.dat").write_bytes(tm.build_v2_dat(
        tm.jpeg_like(1024), b"\x11" * 50 + b"\xff\xd9", aes, tm.FAKE_XOR))
    sample = wx / ACCT / "msg/attach" / CM / "2020-01" / "Img"
    sample.mkdir(parents=True)
    for i in range(3):
        (sample / f"s{i}.dat").write_bytes(tm.build_v2_dat(
            tm.jpeg_like(64), b"\x33" * 8 + b"\xff\xd9", aes, tm.FAKE_XOR))
    with store.open():
        pass
    return wx


def _counts_media_tree(tmp_path, monkeypatch):
    """合成四类媒体：让每个计数列都有真实非零值（含 truncation 与真实降级）。"""
    docs = tmp_path / "docs"
    kv = docs / "app_data/net/kvcomm"
    kv.mkdir(parents=True)
    (kv / "key_999999_1_2_3_4_5_input.statistic").write_bytes(b"")
    wx = docs / "xwechat_files"
    (wx / ACCT / "db_storage" / "message").mkdir(parents=True)
    monkeypatch.setattr(private, "CONTAINER", docs)
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    keys.save_cached_hex(private.bare_wxid(ACCT), PW.encode().hex())
    aes = hashlib.md5(("999999" + private.bare_wxid(ACCT)).encode()).hexdigest()[:16].encode()
    # 图片：aaaa 导出 ok；bbbb 产物已存在 → skipped；cccc 假字节 → failed；样本另放一月
    img = wx / ACCT / "msg/attach" / CM / MON / "Img"
    img.mkdir(parents=True)
    for name, tail in (("aaaa", b"\x11" * 50 + b"\xff\xd9"),
                       ("bbbb", b"\x22" * 50 + b"\xff\xd9")):
        (img / f"{name}.dat").write_bytes(tm.build_v2_dat(
            tm.jpeg_like(1024), tail, aes, tm.FAKE_XOR))
    (img / "cccc.dat").write_bytes(b"\x00" * 100)
    sample = wx / ACCT / "msg/attach" / CM / "2020-01" / "Img"
    sample.mkdir(parents=True)
    for i in range(3):
        (sample / f"s{i}.dat").write_bytes(tm.build_v2_dat(
            tm.jpeg_like(64), b"\x33" * 8 + b"\xff\xd9", aes, tm.FAKE_XOR))
    # 视频：vid1 ok、vid2 产物已存在、vid3 仅缩略图、vid4 本体不在、vid5 ok
    vdir = wx / ACCT / "msg/video" / MON
    vdir.mkdir(parents=True)
    (vdir / "vid1.mp4").write_bytes(tm.mp4_like(b"a"))
    (vdir / "vid3_thumb.jpg").write_bytes(b"t" * 16)
    (vdir / "vid5.mp4").write_bytes(tm.mp4_like(b"b"))
    # 语音：1 ok、2 已导出、3 坏 SILK → decode_failed、4 触顶 remaining
    silk = tm._silk_blob()
    enc_db(wx / ACCT / "db_storage/message/media_0.db", {
        "Name2Id": ("CREATE TABLE Name2Id (user_name TEXT)", [("wxid_x",)]),
        "VoiceInfo": ("CREATE TABLE VoiceInfo (chat_name_id INTEGER, create_time INTEGER, "
                      "local_id INTEGER, svr_id INTEGER, voice_data BLOB, data_index TEXT)",
                      [(1, TS, 1, 0, silk, "x"),
                       (1, TS + 1, 1, 0, silk, "x"),
                       (1, TS + 2, 1, 0, b"garbage", "x"),
                       (1, TS + 3, 1, 0, silk, "x")]),
    })
    out_root = tmp_path / "out"
    for sub, name in ((("image", MON), "bbbb.jpg"),
                      (("video", MON), "vid2.mp4"),
                      (("voice", MON), f"{TS + 1}_1.wav")):
        d = acct_root(out_root, ACCT) / CM / sub[0] / sub[1]
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_bytes(b"x")
    with store.open() as con:
        img_ref = mk_row(ACCT, "wxid_x", 101, "[image]",
                         msg_type=messages.TYPE_IMAGE, ts=TS + 50)
        vid_refs = [mk_row(ACCT, "wxid_x", 201 + i, "[video]",
                           msg_type=messages.TYPE_VIDEO, ts=TS + 1 + i)
                    for i in range(5)]
        sticker = mk_row(ACCT, "wxid_x", 301, "[sticker]",
                         msg_type=messages.TYPE_STICKER, ts=TS + 60)
        store.upsert_batch(con, [img_ref, *vid_refs, sticker])
        store.upsert_media_refs(con, [
            (img_ref["msg_key"], "image", "eeee", None),
            *((r["msg_key"], "video", f"vid{i + 1}", None)
              for i, r in enumerate(vid_refs)),
            (sticker["msg_key"], "sticker", "f" * 32, None),
        ])
    return out_root


def test_media_export_needs_confirm_on_ambiguous_contact(tmp_path, monkeypatch, capsys):
    """多候选 → stdout 出候选 JSON、退出码 1（与 recent/search 同形）。"""
    _contacts_tree(tmp_path, monkeypatch, [("wxid_a", "张三01", "a"),
                                           ("wxid_b", "张三02", "b")])
    with pytest.raises(SystemExit) as ei:
        cli.main(["media", "export", "--chat", "张三", "--account", ACCT])
    assert ei.value.code == 1
    out, err = capsys.readouterr()
    cands = json.loads(out)              # stdout 可被脚本直接 json 解析（_need_confirm 契约）
    assert [c["username"] for c in cands] == ["wxid_a", "wxid_b"]
    assert cands[0] == {"username": "wxid_a", "display": "张三01", "kind": "direct"}
    assert "无法唯一解析「张三」" in err


def test_media_export_renders_counts_and_degraded_to_stderr(tmp_path, monkeypatch, capsys):
    """ok/failed 计数到 stdout；degraded 行到 stderr（spec §7）。

    真实 media.export_media 跑在合成树（图片 / 视频 / 加密语音库 / 索引媒体引用）上：
    每个计数列都有非零来源，degraded 来自真实的「未开 --with-cdn 的贴纸」；
    `--kinds/--months/--limit/--out/--account` 都由行为差异钉住。"""
    out_root = _counts_media_tree(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as ei:
        cli.main(["media", "export", "--chat", "wxid_x", "--account", ACCT,
                  "--kinds", "image,voice,video,sticker", "--months", MON,
                  "--limit", "6", "--out", str(out_root)])
    assert ei.value.code == 0
    out, err = capsys.readouterr()
    assert out == (f"会话 wxid_x\n"
                   "图片   ok=1  skipped=1  failed=1  missing=1\n"
                   "语音   ok=1  skipped=1  failed=0  raw_only=0  decode_failed=1\n"
                   "视频   ok=2  skipped=1  thumb=1  missing=1\n"
                   "贴纸   ok=0  skipped=0  failed=0  missing=1\n"
                   "（达到 --limit 上限，还有 1 个未导出 —— 重跑同一条命令即可继续）\n"
                   f"输出目录: {acct_root(out_root, ACCT)}\n")
    assert "⚠️  1 个贴纸未导出：" in err
    assert "⚠️" not in out


def test_media_export_force_flag_is_forwarded(tmp_path, monkeypatch, capsys):
    """`--force` 必须一路透到用例层：已有产物时不加是 skipped、加了才重导为 ok。"""
    wx = _simple_image_tree(tmp_path, monkeypatch)
    out_root = tmp_path / "out"
    existing = acct_root(out_root, ACCT) / CM / "image" / MON / "aaaa.jpg"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"old")
    base = ["media", "export", "--chat", "wxid_x", "--account", ACCT,
            "--kinds", "image", "--months", MON, "--out", str(out_root)]
    with pytest.raises(SystemExit) as ei:
        cli.main(base)
    assert ei.value.code == 0
    assert "图片   ok=0  skipped=1  failed=0  missing=0" in capsys.readouterr().out
    with pytest.raises(SystemExit) as ei:
        cli.main([*base, "--force"])
    assert ei.value.code == 0
    assert "图片   ok=1  skipped=0  failed=0  missing=0" in capsys.readouterr().out


def test_media_rebuild_refs_prints_total(env, tmp_path, monkeypatch, capsys):
    """进度行与总数行都到 stdout（真实全量回填 20042 条图片引用）。"""
    root = tmp_path / "bigwx"
    xml = f'<msg><img md5="{"0" * 32}"/></msg>'
    n = 20_042
    build_shard(root, ACCT, "message_0.db",
                {FRIEND: [(i + 1, 3, 1, T0 + i, xml, 0, b"E" * 32)
                          for i in range(n)]}, [FRIEND, SELF])
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    with pytest.raises(SystemExit) as ei:
        cli.main(["media", "rebuild-refs", "--account", ACCT])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "  已回填 20000 条媒体引用…" in out
    assert "完成：media_refs 共 20042 条" in out


def test_media_export_rejects_unknown_kind_with_search_input_error(captured, capsys):
    """kinds 非法 → SearchInputError 经 main() 既有 AgentWeChatError 翻译：单行中文到
    stderr、退出码 1。这条走**真实** usecases.media_export（captured 桩掉账号与
    reader）——非法 kinds 必须在碰任何导出逻辑之前被拒。

    **本轮订正**：原先拿 `image,sticker` 当非法值，改用拼错的 `stikers`——免得这条
    「非法值要被拒」和「贴纸本轮是不是可导出 kind」缠在一起（后者由下一条专门钉）。
    """
    with pytest.raises(SystemExit) as ei:
        cli.main(["media", "export", "--chat", "张三", "--kinds", "image,stikers"])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "未知的媒体类型" in err and "stikers" in err
    assert "Traceback" not in err


def test_media_export_accepts_sticker_kind(captured, capsys):
    """**导出恢复后贴纸是可导出 kind**：`--kinds sticker` 不再被拒，走完流程并如实报 0 条。

    这条是 `test_media_export_still_rejects_sticker_kind` 的**反面**——那条是导出挂起期间
    的守卫（`sticker` 在非法值之列）。T13 把 `MEDIA_KINDS` 收编 sticker，那条守卫必红，
    故就地换成这一条。**判别法**：把 `sticker` 从 `MEDIA_KINDS` 拿掉，这条立刻变红。

    夹具是空索引（`captured` 桩掉账号与 reader），所以 `_export_stickers` 走「无引用」
    那条降级路径：**不联网**、不落盘、退出码 0。
    """
    assert "sticker" in usecases.MEDIA_KINDS
    with pytest.raises(SystemExit) as ei:
        cli.main(["media", "export", "--chat", "张三", "--kinds", "sticker"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "贴纸" in out               # 计数行渲染出来了，不是走到校验就退出


def test_media_export_help_declares_cdn_credential_egress(capsys):
    """`--with-cdn` 必须在帮助里**讲明它会把凭据发出去**。

    这不是文案洁癖：`SECURITY.md` 承诺「不加则一次请求都不发」，而 CLI 帮助是用户
    唯一会读到的现场提示。藏着一个会外发凭据的开关，等于让那份承诺实际失效。
    """
    with pytest.raises(SystemExit) as ei:
        cli.main(["media", "export", "--help"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "--with-cdn" in out
    assert "filekey" in out or "凭据" in out


def test_media_export_rejects_bad_months_with_search_input_error(captured, capsys):
    """`--months 2026-9` → 单行报错 + 退出码 1，而不是静默 0 命中、exit 0。"""
    with pytest.raises(SystemExit) as ei:
        cli.main(["media", "export", "--chat", "张三", "--months", "2026-9"])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "月份格式应为 YYYY-MM" in err and "2026-9" in err
    assert "Traceback" not in err


def test_media_export_unwritable_out_dir_is_one_line(captured, tmp_path, monkeypatch, capsys):
    """`--out` 建不出来（只读目录/磁盘满）→ MediaOutputError 经既有翻译成单行，不是 traceback。"""
    import os
    bad = tmp_path / "ro" / "media"
    real_mkdir = os.mkdir

    def fake(path, mode=0o777, *, dir_fd=None):
        if path == "ro":
            raise PermissionError(13, "Operation not permitted", str(path))
        return real_mkdir(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", fake)
    with pytest.raises(SystemExit) as ei:
        cli.main(["media", "export", "--chat", "张三", "--out", str(bad)])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "输出目录不可用" in err and str(bad) in err
    assert "Traceback" not in err


# ---------- T8：media locate（CLI 渲染层；用例层测试在 test_usecases_media_link.py） ----------

def _media_index_env(tmp_path, monkeypatch, rows, *, refs=(), voice=(),
                     corrupt_voice=False):
    """合成账号树 + 索引：rows 直接进 messages，voice 造加密 media_0.db。"""
    wx = tmp_path / "wx"
    (wx / ACCT / "db_storage" / "message").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", wx)
    keys.save_cached_hex(private.bare_wxid(ACCT), PW.encode().hex())
    if voice:
        names = list(dict.fromkeys(u for u, _ts, _lid in voice))
        enc_db(wx / ACCT / "db_storage" / "message" / "media_0.db", {
            "Name2Id": ("CREATE TABLE Name2Id (user_name TEXT)",
                        [(u,) for u in names]),
            "VoiceInfo": ("CREATE TABLE VoiceInfo (chat_name_id INTEGER, "
                          "create_time INTEGER, local_id INTEGER, svr_id INTEGER, "
                          "voice_data BLOB, data_index TEXT)",
                          [(names.index(u) + 1, ts, lid, 0, b"x", "x")
                           for u, ts, lid in voice]),
        })
    if corrupt_voice:
        (wx / ACCT / "db_storage" / "message" / "media_0.db").write_bytes(
            b"not a sqlite database")
    with store.open() as con:
        store.upsert_batch(con, rows)
        if refs:
            store.upsert_media_refs(con, list(refs))
    return wx


def _locate_args(out, *, keys=None, limit=200):
    return SimpleNamespace(chat="wxid_x", keys=keys, months=None, limit=limit,
                           cursor=None, out=str(out) if out else None, account=ACCT)


def test_media_locate_renders_states_and_counts(tmp_path, monkeypatch, capsys):
    """逐条 + 汇总都要印出来（真实 message_media 跑在合成索引上）。"""
    rows = [mk_row(ACCT, "wxid_x", 3, "[image]", msg_type=messages.TYPE_IMAGE, ts=TS),
            mk_row(ACCT, "wxid_x", 5, "[voice]", msg_type=messages.TYPE_VOICE, ts=TS + 1)]
    _media_index_env(tmp_path, monkeypatch, rows,
                     refs=[(rows[0]["msg_key"], "image", "c" * 32, None)])
    out_root = tmp_path / "m"
    d = acct_root(out_root, ACCT) / CM / "image" / MON
    d.mkdir(parents=True)
    artifact = d / ("c" * 32 + ".jpg")
    artifact.write_bytes(b"x")
    assert cli.cmd_media_locate(_locate_args(out_root)) == 0
    out = capsys.readouterr().out
    assert f"  [exported  ] image {TS}  {artifact.resolve()}" in out
    assert f"  [gone      ] voice {TS + 1}  " in out
    assert "汇总：exported=1 exportable=0 gone=1 none=0" in out
    # 提示的主因是「微信只为近期（尚未导出）的消息保留本体」（与 MCP 工具描述同一套措辞，
    # 两个入口文档承诺「同一套四态」）——只写「微信已清理本体」会把用户支去「修复」而不是
    # 去导历史。断言落在主因那句话上，退回旧措辞即红。
    assert "微信只为近期（尚未导出）的消息保留本体" in out


def test_media_locate_wires_args_and_defaults(tmp_path, monkeypatch, capsys):
    """argparse 编组：--keys/--months 逗号拆列表、--limit 默认 200、--out/--account 透传。

    直接调 `cmd_*` 的测试绕开了 argparse，参数名与默认值改错也测不出来，所以这里必须经
    `cli.main` 走一遍真参数表，以真实索引上的行为差异作判据。"""
    r_exp = mk_row(ACCT, "wxid_x", 3, "[image]", msg_type=messages.TYPE_IMAGE, ts=TS)
    r_gone = mk_row(ACCT, "wxid_x", 2, "[image]", msg_type=messages.TYPE_IMAGE, ts=TS + 1)
    _media_index_env(tmp_path, monkeypatch, [r_exp, r_gone],
                     refs=[(r_exp["msg_key"], "image", "c" * 32, None)])
    out_root = tmp_path / "out"
    d = acct_root(out_root, ACCT) / CM / "image" / MON
    d.mkdir(parents=True)
    artifact = d / ("c" * 32 + ".jpg")
    artifact.write_bytes(b"x")
    missing = f"{ACCT}|{CM}|message_0.db|999|{TS}"
    with pytest.raises(SystemExit) as ei:
        cli.main(["media", "locate", "--chat", "wxid_x", "--account", ACCT,
                  "--keys", f"{r_exp['msg_key']}, {missing}",
                  "--months", f"{MON}, 2020-01", "--out", str(out_root)])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert f"产物根 {acct_root(out_root.resolve(), ACCT)}" in out          # --out 透传并绝对化
    assert f"  [exported  ] image {TS}  {artifact.resolve()}" in out  # keys 拆开
    assert "未答 1 个 key" in out and missing in out      # spaces after comma stripped
    # months 拆成两个合法月份才不会被 validate_months 拒；若整串不拆会 exit 1
    # --limit 默认 200：插入到总媒体数 > 200 后不传 limit 必须看到截断提示
    with store.open() as con:
        store.upsert_batch(con, [
            mk_row(ACCT, "wxid_x", 1000 + i, "[image]",
                   msg_type=messages.TYPE_IMAGE, ts=TS + 2) for i in range(200)])
    with pytest.raises(SystemExit) as ei:
        cli.main(["media", "locate", "--chat", "wxid_x", "--account", ACCT])
    assert ei.value.code == 0
    assert "达到 --limit 上限，已提前收手" in capsys.readouterr().out


def test_media_locate_breaks_counts_down_by_kind(tmp_path, monkeypatch, capsys):
    """按 kind 再拆一次（C2）：池化的四个数字会把「语音几乎全可导出」与「图片视频几乎全
    gone」加成一个数，读起来像「这个会话的媒体大多没了」，拆开才是实情。

    夹具**必须含两种以上 kind 且状态不同**：只有一种 kind 时拆与不拆印出来一样，这里的
    断言会恒真。`none` 态没有 kind，只该进「汇总」。"""
    rows = [mk_row(ACCT, "wxid_x", 5, "[voice]", msg_type=messages.TYPE_VOICE, ts=TS),
            mk_row(ACCT, "wxid_x", 6, "[voice]", msg_type=messages.TYPE_VOICE, ts=TS),
            mk_row(ACCT, "wxid_x", 1, "[image]", msg_type=messages.TYPE_IMAGE, ts=TS),
            mk_row(ACCT, "wxid_x", 2, "[video]", msg_type=messages.TYPE_VIDEO, ts=TS),
            mk_row(ACCT, "wxid_x", 3, "文本", msg_type=messages.TYPE_TEXT, ts=TS)]
    _media_index_env(tmp_path, monkeypatch, rows,
                     voice=[("wxid_x", TS, 5), ("wxid_x", TS, 6)])
    keys = ",".join(r["msg_key"] for r in rows)
    assert cli.cmd_media_locate(_locate_args(tmp_path / "media", keys=keys)) == 0
    out = capsys.readouterr().out
    assert "汇总：exported=0 exportable=2 gone=2 none=1" in out      # 池化那行仍在：它是总数
    assert "  按类型 image exported=0 exportable=0 gone=1" in out
    assert "  按类型 video exported=0 exportable=0 gone=1" in out
    assert "  按类型 voice exported=0 exportable=2 gone=0" in out
    # 只有这三个媒体类型：顺序由固定表决定（夹具里 voice 排在最前，印出来仍在最后），
    # `none` 态不进这一节
    assert out.count("  按类型 ") == 3
    # 夹具里那条 none 态（kind=None）**必须被断言到**：否则它是一条对该测试恒定无效的条目
    # ——删掉它、或让它混进 kind 桶，上面三条断言照样绿（那是本仓库定义里的假护栏）。
    # 它证明的是「none 态有逐条明细（kind 印成 `-`），但没有 kind 桶」。
    assert f"  [none      ] -     {TS}  " in out


def test_media_locate_prints_truncation_notice_only_when_truncated(tmp_path, monkeypatch,
                                                                   capsys):
    """触顶要印（C1）：没有这行，「就这些」与「我在 --limit 处停了」分不出来，
    而计数只是答完的这些。未截断时不许有——正常路径不该多一行噪音。"""
    rows = [mk_row(ACCT, "wxid_x", 1, "[image]", msg_type=messages.TYPE_IMAGE, ts=TS),
            mk_row(ACCT, "wxid_x", 2, "[image]", msg_type=messages.TYPE_IMAGE, ts=TS + 1)]
    _media_index_env(tmp_path, monkeypatch, rows)
    out_root = tmp_path / "media"
    assert cli.cmd_media_locate(_locate_args(out_root, limit=1)) == 0
    assert "达到 --limit 上限，已提前收手" in capsys.readouterr().out
    assert cli.cmd_media_locate(_locate_args(out_root, limit=2)) == 0
    assert "达到 --limit 上限" not in capsys.readouterr().out


def test_media_locate_shows_sticker_bucket_and_qualifies_its_gone(tmp_path, monkeypatch,
                                                                  capsys):
    """贴纸进了 `by_kind` → 按类型那一节必须印它；它那句 `gone` 提示必须另说。

    两件都钉在这条上，因为两处都是**写死的枚举**：
    1. `cmd_media_locate` 的按类型循环用固定元组 `("image", "video", "voice", "sticker")`——
       漏掉 sticker 时该桶在 CLI 里静默消失（而 MCP 信封有，两个入口的文档承诺
       「同一套 by_kind」）。删掉元组里的 "sticker" 这条必红。
    2. 上面那句「gone = 消息引用了媒体但本机找不到，导出更多历史比修复有用」**对贴纸
       是句错话**：贴纸取不出来是微信侧存成加密格式、方案未破，与「本机有没有」无关
       （`chat_text.STICKER_GONE` 就是为这句话设的）。没有贴纸时不许印那句——否则它是
       恒定的噪音，也证明不了它「针对贴纸」。
    """
    img = mk_row(ACCT, "wxid_x", 1, "[image]", msg_type=messages.TYPE_IMAGE, ts=TS)
    sticker = mk_row(ACCT, "wxid_x", 2, "[sticker]",
                     msg_type=messages.TYPE_STICKER, ts=TS + 1)
    _media_index_env(tmp_path, monkeypatch, [img, sticker])
    out_root = tmp_path / "media"
    assert cli.cmd_media_locate(_locate_args(out_root)) == 0
    out = capsys.readouterr().out
    assert "  按类型 sticker exported=0 exportable=0 gone=1" in out
    assert "取不出来" in out            # 贴纸专用那句：通用那句对它不成立
    assert "sticker" in out

    # 只问图片 key：没有贴纸的会话，通用那句照旧，贴纸专用那句不出现在这里
    assert cli.cmd_media_locate(_locate_args(out_root, keys=img["msg_key"])) == 0
    plain = capsys.readouterr().out
    assert "微信只为近期（尚未导出）的消息保留本体" in plain
    assert "按类型 sticker" not in plain
    assert "取不出来" not in plain


def test_media_locate_prints_absolute_paths_for_relative_out(tmp_path, monkeypatch, capsys):
    """`--out media`（相对路径）→ 打印出来的产物根与产物路径必须**绝对**（C3）：CLI 与 MCP
    的消费方都用不了相对路径，且它是 `cd` 之后才解析的——同一份产物在两次运行里会是两个串。

    走真实 `usecases.message_media`（合成索引 + 账号树）。"""
    row = mk_row(ACCT, "wxid_x", 3, "[image]", msg_type=messages.TYPE_IMAGE, ts=TS)
    _media_index_env(tmp_path, monkeypatch, [row],
                     refs=[(row["msg_key"], "image", "c" * 32, None)])
    monkeypatch.chdir(tmp_path)
    d = acct_root(tmp_path / "media", ACCT) / CM / "image" / MON
    d.mkdir(parents=True)
    artifact = d / ("c" * 32 + ".jpg")
    artifact.write_bytes(b"x")                   # 产物已落盘
    with pytest.raises(SystemExit) as ei:
        cli.main(["media", "locate", "--chat", "wxid_x", "--keys", row["msg_key"],
                  "--out", "media", "--account", ACCT])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert f"产物根 {acct_root((tmp_path / 'media').resolve(), ACCT)}" in out
    assert f"  [exported  ] image {TS}  {artifact.resolve()}" in out


def test_media_locate_rejects_bad_months_with_search_input_error(captured, tmp_path,
                                                                monkeypatch, capsys):
    """`--months 2026-9` → SearchInputError 经 main() 既有翻译：单行中文 + 退出码 1，
    不是静默 0 命中、exit 0。校验在用例层，CLI 不另写一套（这条走**真实**
    usecases.message_media，`captured` 只桩掉账号与 reader）。

    索引库必须隔离：它今天安全**只是因为**月份校验排在 `store.open()` 之前——把那道校验
    删掉或挪后（正是本用例要抓的变异），真实 `~/.agent-wechat/index.db` 就会被打开并跑一遍
    DDL。夹具不许依赖「被测代码的执行顺序恰好没走到那一步」。
    """
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "home")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    with pytest.raises(SystemExit) as ei:
        cli.main(["media", "locate", "--chat", "张三", "--months", "2026-9"])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "月份格式应为 YYYY-MM" in err and "2026-9" in err
    assert "Traceback" not in err


def test_media_locate_renders_degraded_to_stderr(tmp_path, monkeypatch, capsys):
    """降级说明走 stderr（spec §7）：成功但有保留，不该污染 stdout——那里是逐条明细与
    计数，也是管道里机器可读的部分。语音库损坏时真实 voice_body_keys 返回 None → 降级。"""
    row = mk_row(ACCT, "wxid_x", 5, "[voice]", msg_type=messages.TYPE_VOICE, ts=TS)
    _media_index_env(tmp_path, monkeypatch, [row], corrupt_voice=True)
    assert cli.cmd_media_locate(_locate_args(tmp_path / "media")) == 0
    out, err = capsys.readouterr()
    assert "语音库读不到" in err
    assert "语音库读不到" not in out


def test_media_locate_needs_confirm_on_ambiguous_contact(tmp_path, monkeypatch, capsys):
    """多候选 → stdout 出候选 JSON、退出码 1（与 media export 同形，不猜）。"""
    _contacts_tree(tmp_path, monkeypatch, [("wxid_a", "张三01", "a"),
                                           ("wxid_b", "张三02", "b")])
    with store.open():
        pass
    with pytest.raises(SystemExit) as ei:
        cli.main(["media", "locate", "--chat", "张三", "--account", ACCT])
    assert ei.value.code == 1
    out, err = capsys.readouterr()
    assert [c["username"] for c in json.loads(out)] == ["wxid_a", "wxid_b"]
    assert "无法唯一解析「张三」" in err


def test_cli_query_commands_do_not_print_msg_key(env, capsys):
    """`--keys` 的 msg_key **只来自 MCP 信封**（USAGE.md §7 写的就是这句），CLI 自己的
    `recent` / `search` 不打印它。

    这条钉住 USAGE 那句能力宣称：给 CLI 任何一行加上 msg_key，那句「CLI 不打印」就变成假话。
    （行格式本身是刻意冻结的契约，本测试不锁整行，只锁「key 不出现在输出里」。）
    """
    assert cli.cmd_recent(SimpleNamespace(account=ACCT, contact=FRIEND, n=5)) == 0
    out = capsys.readouterr().out
    assert "你好" in out and "|message_0.db|" not in out and "msg_key" not in out

    from agent_wechat import export
    export.run_export(ACCT, full=True)
    assert cli.cmd_search(SimpleNamespace(query="你好", contact=None, n=5,
                                          account=ACCT)) == 0
    out = capsys.readouterr().out
    assert "你好" in out and "|message_0.db|" not in out and "msg_key" not in out


# ---------- `purge --chat` / `--undo` / `--excluded`（Task 7） ----------
#
# 这是用户唯一直接接触的一层：销毁不可逆，所以「删的是谁」「删掉了什么」「没删掉什么」
# 三件事都必须出现在 stdout 上，且有测试盯着它们不被顺手删掉。

def _chat_row(n: int = 1, chat_id: str = "victim", account: str = "a") -> dict:
    """一条 messages 行；`chat_md5` 与 `chat_id` **自洽**。

    不自洽的夹具（`chat_id="victim"` 配 `chat_md5="aaaa"`）会让「导出目录对不对」这类断言
    变瞎——`tests/test_purge.py` 开篇记过这笔账。
    """
    from agent_wechat import messages
    md5 = messages.chat_md5(chat_id)
    return {"msg_key": f"{account}|{md5}|message_0.db|{n}", "account": account,
            "chat_md5": md5, "chat_id": chat_id, "shard": "message_0.db", "local_id": n,
            "server_id": n, "ts": 100, "msg_type": 1, "sender_id": None,
            "sender_name": None, "is_self": 0, "content": "要删的", "media_hint": None}


def test_purge_chat_is_mutually_exclusive_with_scopes(tmp_path, monkeypatch, capsys):
    _isolate(tmp_path, monkeypatch)
    for argv in (["purge", "--chat", "小李", "--media"],
                 ["purge", "--chat", "小李", "--all"]):
        with pytest.raises(SystemExit) as ei:
            cli.main(argv)
        assert ei.value.code == 2, f"{argv} 应当退 2"


def test_purge_chat_dry_run_shows_the_resolved_identity_and_the_moments_warning(
        tmp_path, monkeypatch, capsys):
    """计划表第一行必须印**解析真身**（这个项目栽过一次：61% 的会话按真名解析会静默落到裸 id），
    并且必须说清朋友圈不在范围内——否则用户以为清干净了。"""
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions
    with store.open() as con:
        store.upsert_batch(con, [_chat_row(1)])
    _contact_tree(tmp_path, monkeypatch, "victim")
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "victim" in out, "必须印出解析到的会话真身"
    assert "朋友圈" in out and "仍可能留在其中" in out
    # 判据是「不删任何东西、不改索引内容」——**不是「磁盘零变化」**（USAGE §7：要读索引的
    # 命令都会把 `exclusions.db` ATTACH 进来，本机还没有它会因此建出一个空文件）。
    # 墓碑也是磁盘状态：只查 index.db 的大小，一个会顺手写墓碑的实现照样能过。
    with store.open() as con:
        assert exclusions.count(con) == 0, "dry-run 不许写墓碑"
        assert store.chat_row_counts(con, "a", "victim")["messages"] == 1
    assert (home / "index.db").stat().st_size > 0        # 一个字节没删


def test_purge_chat_plan_warns_about_the_write_lock(tmp_path, monkeypatch, capsys):
    """spec §5.3 点名要求计划表写明的这一句：「执行期间正在跑的导出任务会因写锁而失败」。

    为什么非印不可：purge 在每条待删记录开始写墓碑**之前**才 `BEGIN IMMEDIATE` 取写锁
    （SQLite 同时只允许一个写者；计划与安全检查先只读完成），正在跑的导出下一批写入会
    等满 5 秒然后 `database is locked`；而**提前拦截做不到**——purge 是独立进程，`tasks`
    注册表一读就把磁盘上的 running 改判成 failed。于是这张表是用户唯一能提前知道的出口。
    判别法：删掉那行 print，这条当场红。
    """
    _isolate(tmp_path, monkeypatch)
    with store.open() as con:
        store.upsert_batch(con, [_chat_row(1)])
    _contact_tree(tmp_path, monkeypatch, "victim")
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "执行期间正在跑的导出任务会因写锁而失败" in out, \
        "spec §5.3 要求计划表写明这一句（另一侧无法阻止，只能先说）"
    assert "写锁" in out and "导出" in out


def test_purge_chat_with_no_messages_still_plans_and_removes_the_export(
        tmp_path, monkeypatch, capsys):
    """**空会话不许早退**（spec §5.7 / 评审 §2.1.2）：计划表照印、导出物照删、退 0。

    可达形态（就是这条夹具）：索引还在，但这个会话**一条消息都没有**——`purge --index`
    之后索引被逐会话重建、它还没被重新导出。此时 `media/<md5>/` 里解密出的图/语音/HTML
    仍摊在盘上，而「没有可删的东西 + 退 0」的实现一个字都不说、也一个字节都不删。

    判别性：退回早退版（stderr 一句、退 0）之后，这条在**三处**同时红——没有计划表那一行、
    导出目录还在、`--yes` 的退出码仍然 0 但什么都没删。
    """
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions, messages
    md5 = messages.chat_md5("victim")
    d = acct_root(home / "media", ACCT) / md5
    d.mkdir(parents=True)
    (d / "chat.html").write_bytes("<html>解密后的会话</html>".encode())
    (home / "passphrase.json").write_text("{}")     # 已有数据目录的文件型标记（新闸门）
    with store.open() as con:                  # 索引在，但这个会话一行都没有
        store.upsert_batch(con, [_chat_row(1, chat_id="别的会话")])
    _contact_tree(tmp_path, monkeypatch, "victim")    # 不桩 purge_chat_targets：要跑的正是空集那条路

    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "victim" in out, "计划表第一行仍要印解析真身（销毁不可逆）"
    assert str(d) in out, "导出物那一行必须印出来——它就是这一趟唯一要删的东西"
    assert "0 条" in out
    assert d.exists(), "dry-run 不许删东西"

    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--yes"])
    assert ei.value.code == 0
    assert not d.exists(), "AC2 的「导出目录消失」在空会话形态下也必须可达"
    with store.open() as con:
        assert exclusions.count(con) == 0, "没有消息就没有墓碑可写（spec §5.7）"
        assert con.execute("SELECT count(*) FROM messages").fetchone()[0] == 1, \
            "别的会话一个字节都不许动"


def test_purge_chat_also_finds_accounts_that_only_have_side_table_copies(
        tmp_path, monkeypatch, capsys):
    """回填命令（`appmsg rebuild` / `media rebuild-refs` / 名册刷新）扫的是**整个微信库**：
    账号 b 一条消息都没导过，`msg_parts` / `media_refs` / `display_names` 里却有这个会话。
    此前只按 `messages` 找账号——b 的这些行一行不删，核查只看 a，照样 ✅、退 0；而删掉的
    孤儿行也没进清单，下一次回填原样写回来。"""
    _isolate(tmp_path, monkeypatch)
    import zlib
    from agent_wechat import messages
    md5 = messages.chat_md5("victim@chatroom")
    orphan_part = (f"b|{md5}|message_0.db|8", 5, None, None,
                   zlib.compress(b"<msg><appmsg><title>B SECRET</title></appmsg></msg>"))
    with store.open() as con:
        store.upsert_batch(con, [_chat_row(1, account="a", chat_id="victim@chatroom"),
                                 _chat_row(2, account="b", chat_id="别的会话")])
        store.upsert_media_refs(con, [(f"b|{md5}|message_0.db|9", "image", "f" * 32, None)])
        store.upsert_msg_parts(con, [orphan_part])
        store.replace_roster(con, "b", [("victim@chatroom", "member01", "真名")])
    _contact_tree(tmp_path, monkeypatch, "victim@chatroom")

    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--all-accounts", "--yes"])
    assert ei.value.code == 0
    with store.open() as con:
        for acct in ("a", "b"):
            left = {k: v for k, v in store.chat_row_counts(con, acct, "victim@chatroom").items() if v}
            assert left == {}, f"账号 {acct} 仍有残留：{left}"
        assert store.upsert_msg_parts(con, [orphan_part]) == 1, "删掉的孤儿行必须进清单，回填不许写回"
        assert con.execute("SELECT count(*) FROM messages WHERE account='b'").fetchone()[0] == 1, \
            "b 的别的会话一个字节都不许动"


def test_purge_chat_without_a_value_exits_2(tmp_path, monkeypatch, capsys):
    """`--chat` 缺值退 2（spec §6 第二行）。

    argparse 恰好覆盖住，但「恰好」不是判据：一旦有人把它改成 `nargs="?"` 或给个 default，
    缺值就会静默退化成另一条路（`--chat --yes` 尤其危险——它看起来像一条完整的命令）。
    """
    _isolate(tmp_path, monkeypatch)
    for argv in (["purge", "--chat"], ["purge", "--chat", "--yes"]):
        with pytest.raises(SystemExit) as ei:
            cli.main(argv)
        assert ei.value.code == 2, f"{argv} 应当退 2"


def test_chat_table_keys_match_store_chat_row_counts(tmp_path, monkeypatch):
    """渲染表与计数共用 `chat_copies.LABELS`：计数的键与顺序必须就是它。

    读回那一侧是静默的 `e.counts.get(key, 0)`：键集一旦对不上，渲染会对着 12,345 行印
    **0 条**——一门专门用来回答「删掉了什么」的命令，印出来的是最坏的那种假象。
    """
    _isolate(tmp_path, monkeypatch)
    from agent_wechat import chat_copies
    with store.open() as con:
        for only_excluded in (False, True):
            counts = store.chat_row_counts(con, "a", "victim", only_excluded=only_excluded)
            assert list(counts) == list(chat_copies.LABELS)


def test_purge_undo_needs_the_chat_flag(tmp_path, monkeypatch, capsys):
    """`--undo` 只对会话有意义（评审 F2）。

    少了这一条，`purge --undo --media --yes` 会被当成一条普通的范围删除**跑掉**：整棵
    `media/` 没了（不可逆），而用户要的 `--undo` 毫无效果、也没有一个字提示。
    """
    _isolate(tmp_path, monkeypatch)
    for argv in (["purge", "--undo", "--media", "--yes"],
                 ["purge", "--undo", "--all", "--yes"],
                 ["purge", "--undo"]):
        with pytest.raises(SystemExit) as ei:
            cli.main(argv)
        assert ei.value.code == 2, f"{argv} 应当退 2（--undo 只与 --chat 同用）"


def test_purge_excluded_lists_by_chat_md5(tmp_path, monkeypatch, capsys):
    _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions
    with store.open() as con:
        exclusions.add(con, [("a|aaaa|message_0.db|1", "a", "aaaa"),
                             ("a|aaaa|message_0.db|2", "a", "aaaa")])
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--excluded"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "aaaa" in out and "2" in out


def test_purge_excluded_rejects_any_other_flag(tmp_path, monkeypatch, capsys):
    """spec §3 的字面要求：`--excluded` 与其它 flag 同给时退 2——**`--yes` 也是「其它
    flag」**（M-2）。带上它说明用户以为这条查询会动手；安静地忽略一个「执行」开关，等于
    让那个误解留着。"""
    _isolate(tmp_path, monkeypatch)
    for argv in (["purge", "--excluded", "--yes"],
                 ["purge", "--excluded", "--chat", "小李"],
                 ["purge", "--excluded", "--media"],
                 ["purge", "--excluded", "--all"]):
        with pytest.raises(SystemExit) as ei:
            cli.main(argv)
        assert ei.value.code == 2, f"{argv} 应当退 2"


def test_purge_undo_needs_yes(tmp_path, monkeypatch, capsys):
    _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions, messages
    md5 = messages.md5_of("victim")
    with store.open() as con:
        store.upsert_batch(con, [_chat_row(1)])
        exclusions.add(con, [(f"a|{md5}|message_0.db|1", "a", md5)])
    _contact_tree(tmp_path, monkeypatch, "victim")
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--undo"])
    assert ei.value.code == 0
    with store.open() as con:
        assert exclusions.count(con) == 1, "不带 --yes 不许动"


def test_purge_undo_yes_clears_the_tombstone_but_keeps_the_data_gone(
        tmp_path, monkeypatch, capsys):
    """**AC5 的后半，也是最容易漏的一半**：`--undo --yes` 之后清单里该会话的条目为 0，
    而**数据仍然不在**——撤销只放开拦截，重导才把消息带回来。

    少了后半句，这条命令的语义会被读成「撤销 = 恢复」——那正是它的输出里必须印死一句的原因。

    **夹具必须自洽**（`chat_id` ↔ `chat_md5` 成对，见 `_chat_row`）：不自洽时墓碑存的是
    messages 行里的列、而核查按**派生值**数（`purge.py` 的 `_write_tombstone` / `verify_chat`），
    于是真删那次会退 1——一条永远退 1 的实现也能过这条测试。
    """
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions
    with store.open() as con:
        store.upsert_batch(con, [_chat_row(1)])
    _contact_tree(tmp_path, monkeypatch, "victim")
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--all-accounts", "--yes"])  # 先真删一次
    assert ei.value.code == 0, "删除成功就该退 0"
    with store.open() as con:
        assert exclusions.count(con) == 1
        assert con.execute("SELECT count(*) FROM messages").fetchone()[0] == 0

    capsys.readouterr()
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--all-accounts", "--undo", "--yes"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "不会" in out and "export --full" in out, "必须写明撤销不恢复数据"
    with store.open() as con:
        assert exclusions.count(con) == 0, "撤销后清单里该会话应当为空"
        assert con.execute("SELECT count(*) FROM messages").fetchone()[0] == 0, \
            "撤销**不恢复数据**——消息要重跑 export --full 才回来"


def test_purge_chat_plan_lists_each_accounts_export_dir_once_with_its_own_size(
        tmp_path, monkeypatch, capsys):
    """跨账号（`--all-accounts`）：导出物目录是**账号级**的（ADR-0004），两个账号各一个目录、各占一行、
    各算各的体积。

    此前（`media/<md5>/` 不分账号）两条 entry 共享同一个目录，本测试钉的是「同一个目录只算一遍」；
    共享目录这个设计本身就是 01-B 的缺陷（后导出的账号覆盖前一个），新契约是每账号一棵树。
    用户据以判断「删了能省多少」的仍是这一行，所以每个目录仍只能出现一次、不能累加两遍。
    """
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import messages
    md5 = messages.md5_of("victim")
    dirs = [acct_root(home / "media", acct) / md5 for acct in ("a", "b")]
    for d in dirs:
        d.mkdir(parents=True)
        (d / "chat.html").write_bytes(b"x" * 1_200_000)
    (home / "passphrase.json").write_text("{}")     # 已有数据目录的文件型标记（新闸门）
    with store.open() as con:                    # 有索引的机器（索引库不在时走的是另一条提示）
        store.upsert_batch(con, [_chat_row(1), _chat_row(1, account="b")])
    _contact_tree(tmp_path, monkeypatch, "victim")
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--all-accounts"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    for d in dirs:
        assert out.count(str(d)) == 1, "每个导出目录只该占一行"
    assert out.count("1.2 MB") == 2 and "2.4 MB" not in out, "每个账号目录各算各的体积"


@pytest.fixture
def undeletable_export(tmp_path, monkeypatch):
    """`victim` 的导出目录删不掉：目录不可写，里面的文件 unlink 不了。"""
    if os.geteuid() == 0:
        pytest.skip("root 不受 chmod 500 限制")
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import messages
    d = acct_root(home / "media", "a") / messages.md5_of("victim")
    d.mkdir(parents=True)
    (d / "index.html").write_text("导出物")
    (home / "passphrase.json").write_text("{}")     # 已有数据目录的文件型标记（新闸门）
    d.chmod(0o500)
    yield d
    d.chmod(0o700)


def test_purge_chat_reports_an_undeletable_export_dir_and_exits_1(undeletable_export, tmp_path,
                                                                  monkeypatch, capsys):
    """`ChatReport.export_removed == False` 是「删了但没删掉」的**唯一**信号，
    必须被用户看见、并因此退 1——Task 6 的安全论证依赖这条通道存在。"""
    with store.open() as con:
        store.upsert_batch(con, [_chat_row(1)])
    _contact_tree(tmp_path, monkeypatch, "victim")
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--all-accounts", "--yes"])
    assert ei.value.code == 1, "导出物没删掉就必须退 1"
    out = capsys.readouterr().out
    assert "导出物" in out and "未能删除" in out, "「删了但没删掉」必须在报告里说出来"
    assert f"导出目录仍在：{undeletable_export}" in out, "核查那行要点名残留的是哪个目录"


def test_purge_chat_refuses_an_escaping_link_before_deleting_anything(
        tmp_path, monkeypatch, capsys):
    """`media/<md5>/` 树内指向**数据目录之外**的链接，必须在删任何东西之前拒绝（终审 I-2）。

    不拒的后果是 false-clean：`rmtree` 把链接当普通条目 unlink、**目标明文原封不动**，
    而运行报「导出物已删除」、核查也报干净——用户以为外面那份没了，它还在。
    判据与具名范围的目录型产物同源（`destroy` 的整树扫描与逃逸判据）。

    **判别性**：摘掉 `execute_chat` 开头那道闸门，这条当场红——删除会照常跑完
    （messages 归零、墓碑落库、导出目录消失），只剩树外那份文件还在。
    """
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions, messages
    md5 = messages.chat_md5("victim")            # 与 `_chat_row` 自洽的那一个
    with store.open() as con:
        store.upsert_batch(con, [_chat_row(1)])
    export_dir = acct_root(home / "media", "a") / md5
    export_dir.mkdir(parents=True)
    (export_dir / "chat.html").write_text("导出物")
    outside = tmp_path / "outside"; outside.mkdir()
    secret = outside / "secret.txt"; secret.write_text("外面那份明文")
    # 链接存**相对目标**：`os.readlink` 原样报出来，消息里就看得见它指向哪里（绝对路径会长到
    # 被 `errors.redact` 那 300 字的上限截掉后半段——那是渲染层既有的长度上限，不是这里的判据）。
    (export_dir / "leak.txt").symlink_to("../../../../outside/secret.txt")
    _contact_tree(tmp_path, monkeypatch, "victim")
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--all-accounts", "--yes"])
    assert ei.value.code == 1, "拒绝就必须退 1，不许当成功"
    err = capsys.readouterr().err
    assert str(export_dir / "leak.txt") in err, "要点名是哪个链接"
    assert "../../../../outside/secret.txt" in err, "还要说清它指向哪里"
    # 判据：拒绝时 messages / exclusions / 盘上的导出物**全部零变化**
    with store.open() as con:
        assert exclusions.count(con) == 0, "拒绝时不许写墓碑"
        assert store.chat_row_counts(con, "a", "victim")["messages"] == 1, "拒绝时不许删消息"
    assert (export_dir / "chat.html").read_text() == "导出物"
    assert secret.read_text() == "外面那份明文"


def test_purge_chat_puts_the_link_count_before_redaction_can_hide_it(
        tmp_path, monkeypatch, capsys):
    """拒绝消息把**总数**放在最前——`errors.redact` 会把超过 300 字符的消息从尾部剪掉，
    而一对「绝对路径的链接 → 目标」就 ~150 字符起：全列出来必被剪，用户连「有几处」都看不到。

    上一条测试用**相对目标**绕开了这个上限（它注释里也写明了），于是上限本身无人守。

    **判别性**：把消息改回 `"、".join(f"{p} → {_link_target(p)}" for p in links)` 即红——
    被剪之后连「3 处」这个数字都不出现。
    """
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import messages
    md5 = messages.chat_md5("victim")
    with store.open() as con:
        store.upsert_batch(con, [_chat_row(1)])
    export_dir = acct_root(home / "media", "a") / md5
    export_dir.mkdir(parents=True)
    outside = tmp_path / "outside"; outside.mkdir()
    for i in range(3):
        (outside / f"s{i}.txt").write_text("外面那份明文")
        (export_dir / f"leak{i}.txt").symlink_to(f"../../../../outside/s{i}.txt")
    _contact_tree(tmp_path, monkeypatch, "victim")
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--all-accounts", "--yes"])
    assert ei.value.code == 1, "拒绝就必须退 1"
    err = capsys.readouterr().err
    assert "3 处" in err, f"被 300 字上限剪掉之前，必须先说清有几处：{err!r}"


def test_purge_chat_exits_1_even_when_the_check_says_clean(undeletable_export, tmp_path,
                                                           monkeypatch, capsys):
    """报告侧那一句**自己**也是退出码的判据（注入式判据，不是真夹具）。

    今天 `export_removed == False` 必然伴随核查侧的残留，所以「只信核查」的写法也能过——
    但那样「删了但没删掉」就只剩**一条**通道兜着，而那条通道（不跟随链接的判据）恰好是
    本特性反复修过的地方。把核查换成一份干净的桩，报告侧那一句就成了唯一的判据：
    摘掉 `all(r.export_removed ...)`，这条必红。
    """
    from agent_wechat import purge
    with store.open() as con:
        store.upsert_batch(con, [_chat_row(1)])
    _contact_tree(tmp_path, monkeypatch, "victim")
    monkeypatch.setattr(purge, "verify_chat",
                        lambda plan: purge.ChatResidue((), 1, 1, (), destroyed_at=1))
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--all-accounts", "--yes"])
    assert ei.value.code == 1, "报告说导出物没删掉，就不能退 0"
    assert "未能删除" in capsys.readouterr().out


def test_purge_chat_checks_the_result_before_letting_writers_back_in(tmp_path, monkeypatch, capsys):
    """执行完就放开占位的话，等在外面的同步抢在核查之前跑完，会把这个会话的水位线与回看游标写回来，
    核查就把它们报成没删掉的残留、退 1。"""
    _isolate(tmp_path, monkeypatch)
    from agent_wechat import purge, tasks
    with store.open() as con:
        store.upsert_batch(con, [_chat_row(1)])
    _contact_tree(tmp_path, monkeypatch, "victim")
    let_in = []
    real = purge.verify_chat

    def verify(plan):
        try:
            with tasks.claim("sync"):
                let_in.append(True)
        except errors.AgentWeChatError:
            let_in.append(False)
        return real(plan)

    monkeypatch.setattr(purge, "verify_chat", verify)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--all-accounts", "--yes"])
    assert (ei.value.code, let_in) == (0, [False])
    with tasks.claim("sync"):                  # 命令结束后照常放行
        pass


def test_purge_excluded_and_undo_do_not_recreate_the_index(tmp_path, monkeypatch, capsys):
    """这两条命令是**紧跟销毁之后**跑的那两条，而 `store.open()` 会把刚删掉的 index.db
    连同整个 schema 一起建回来（`_exclusion_count` 的开篇记的就是这笔账）。

    `--excluded` 的用途之一正是「`purge --index` 之后看看清单还剩多少」；`--undo` 同理
    ——它只碰 `exclusions.db`，跟索引库没有关系。

    **只提供合成联系人**，不桩 `purge_chat_targets`：桩掉它这条断言就成了假的
    ——生产路径上第一个 `store.open()` 就在那个函数里（评审 F1），桩掉之后守卫测不到它。
    """
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions, messages
    md5 = messages.md5_of("victim")
    with store.open() as con:
        exclusions.add(con, [(f"a|{md5}|message_0.db|1", "a", md5)])
    _contact_tree(tmp_path, monkeypatch, "victim")
    for argv in (["purge", "--excluded"],
                 ["purge", "--chat", "小李", "--account", ACCT, "--undo"]):
        (home / "index.db").unlink(missing_ok=True)   # 模拟 purge --index（第二轮它已被证明不在）
        with pytest.raises(SystemExit) as ei:
            cli.main(argv)
        assert ei.value.code == 0, argv
        assert not (home / "index.db").exists(), f"{argv} 把刚删掉的索引建回来了"
    with store.open() as con:            # 不带 --yes：清单一个字节都没动（两轮都没动）
        assert exclusions.count(con) == 1


def test_purge_chat_without_an_index_does_not_rebuild_it(tmp_path, monkeypatch, capsys):
    """删除那条路也不许把索引库建回来（F1 那个洞的另一半）。

    索引库不在时目标仍可能非空（只剩墓碑的那些账号），而 `plan_chat` 一进门就 `store.open()`
    ——刚被 `purge --index` 删掉的索引会当场长回来。活消息一条都没有：没有东西可删，
    说清楚，并指向 `--undo`。
    """
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions, messages
    md5 = messages.md5_of("victim")
    with store.open() as con:
        exclusions.add(con, [(f"{ACCT}|{md5}|message_0.db|1", ACCT, md5)])
    (home / "index.db").unlink()                   # 模拟 purge --index
    _contact_tree(tmp_path, monkeypatch, "victim")
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--yes"])
    assert ei.value.code == 0
    assert not (home / "index.db").exists(), "删除路线把刚删掉的索引建回来了"
    err = capsys.readouterr().err
    assert "索引库不在" in err and "--undo" in err
    with exclusions.standalone() as con:
        assert exclusions.count(con) == 1, "什么都没删（活消息本来就没有）"


def test_purge_chat_without_an_index_names_the_leftover_export(tmp_path, monkeypatch, capsys):
    """索引库不在那条路上，该会话的导出目录**仍在盘上**时要点名（M-3）。

    不说这句，用户会把「没有活消息可删」读成「这个会话在本工具里什么都不剩了」——而那份
    解密后的图/视频/语音（外加双击就能打开的 HTML）还摊在盘上，且本命令这一支一个字节
    都不会动它。判据走 `destroy.name_there`（不跟随符号链接）：这里用**悬空符号链接**钉住
    这一点——`exists()` 会说「不在」，而那个名字确实还在。
    """
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions, messages
    md5 = messages.chat_md5("victim")
    with store.open() as con:
        exclusions.add(con, [(f"a|{md5}|message_0.db|1", "a", md5)])
    (home / "index.db").unlink()                   # 模拟 purge --index
    media = acct_root(home / "media", "a"); media.mkdir(parents=True)
    (media / md5).symlink_to(media / "早就没有了")  # 悬空：名字还在，内容不在
    _contact_tree(tmp_path, monkeypatch, "victim")
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--all-accounts", "--yes"])
    # `--yes` 而导出物原封不动：退 1（全量审查修正，此前断言的 0 正是那个缺陷）
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "索引库不在" in err and "没有活消息可删。" in err
    assert "已记下" not in err, f"什么都没做，不许说已记下：{err!r}"
    assert "导出物仍在盘上" in err, f"盘上那份导出物必须点名：{err!r}"
    assert str(media / md5) in err
    assert not (home / "index.db").exists(), "删除路线不许把刚删掉的索引建回来"
    with exclusions.standalone() as con:
        assert exclusions.count(con) == 1, "这一支什么都不改"


def test_purge_chat_undo_works_with_no_index_db_at_all(tmp_path, monkeypatch, capsys):
    """**撤销必须能在索引库完全不存在时跑通**（评审 F1 的判别条）。

    `--undo` 的典型用法就是 `purge --chat X --yes` 之后反悔，而用户还可能顺手跑过
    `purge --index` 去回收空间（本命令自己的汇总就在推荐它）。若这条路线里任何一个
    `store.open()` 走到，就会冒出一个全 schema 的 index.db——**静默撤销那次索引 purge**。
    所以：索引库不在时，目标只从排除清单出，一个字节都不建。
    """
    home = _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions, messages
    md5 = messages.md5_of("victim")
    with store.open() as con:                      # 先建索引写墓碑，再把它删掉
        exclusions.add(con, [(f"a|{md5}|message_0.db|1", "a", md5)])
    (home / "index.db").unlink()
    _contact_tree(tmp_path, monkeypatch, "victim")        # 不桩 purge_chat_targets
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--all-accounts", "--undo", "--yes"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "已解除 1 条排除" in out
    assert not (home / "index.db").exists(), "撤销把刚删掉的索引建回来了"
    with exclusions.standalone() as con:           # 读清单**也不能**把索引建回来
        assert exclusions.count(con) == 0


def test_purge_chat_undo_reaches_a_chat_whose_messages_are_already_gone(
        tmp_path, monkeypatch, capsys):
    """**撤销的落地形态**：`purge` 之后索引里一条消息都没有，而 `--undo` 必须还能解除排除。

    目标集合若只按 `messages` 找会话，撤销会在这里报「没有可删的东西」并退 0——用户以为
    撤销成功，重跑 `export --full` 却什么也回不来（墓碑还在），而输出里没有一个字说破。
    （spec §5.6：撤销的存在理由就是「一次误删之后」——那时消息必然已经不在索引里。）
    """
    _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions, messages
    md5 = messages.md5_of("victim")
    with store.open() as con:
        exclusions.add(con, [(f"a|{md5}|message_0.db|1", "a", md5)])
    _contact_tree(tmp_path, monkeypatch, "victim")           # 不桩 purge_chat_targets
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT, "--all-accounts", "--undo", "--yes"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "已解除 1 条排除" in out
    with store.open() as con:
        assert exclusions.count(con) == 0, "消息没了也要能撤销"


def test_purge_chat_targets_derives_the_md5_of_a_degraded_chat_id(tmp_path, monkeypatch):
    """退化会话名（`md5:<hex>`）**不再哈希一次**：`chat_md5` 必须走 `messages.chat_md5`。

    错法是全静默的（spec 终审 D1）：`media/<错 md5>/` 指向一个不存在的目录，真目录永远
    删不掉，而核查对着空目录报一片 ✅。判别法：这里换回 `messages.md5_of`，这条必红。
    """
    _isolate(tmp_path, monkeypatch)
    from agent_wechat import exclusions, messages
    with store.open() as con:
        store.upsert_batch(con, [_chat_row(1, chat_id="md5:aaaa", account="b")])
        # 判别力靠这一支：墓碑按**正确的** md5 建，走 md5_of 就命中不了它
        exclusions.add(con, [("wxid_abc123def456|" + messages.chat_md5("md5:aaaa") + "|0.db|1",
                              "a", messages.chat_md5("md5:aaaa"))])
        con.commit()
    _contact_tree(tmp_path, monkeypatch, "md5:aaaa")
    targets = usecases.purge_chat_targets("小李", account=ACCT, all_accounts=True)
    assert [(t["account"], t["chat_id"]) for t in targets] == [
        ("a", "md5:aaaa"), ("b", "md5:aaaa"), (ACCT, "md5:aaaa")], \
        "账号 a 只能经墓碑支命中；被选账号总在"
    assert "chat_md5" not in targets[0], "EA-092：返回不含 chat_md5（消费者自行派生）"
    assert messages.md5_of("md5:aaaa") != "aaaa", "前提：走 md5_of 会得到另一个值"


def test_purge_chat_targets_are_scoped_to_one_account_unless_all_accounts_is_asked_for(
        tmp_path, monkeypatch):
    """账号范围（01-C）：`--account` 既是联系人解析账号、也是清理范围。

    此前凡是索引里有这个会话的账号都进计划（隐私不按账号分）——于是 `--account A` 只管解析、
    清理却跨账号展开，用户以为只动了一个账号。现在缺省只清被选账号，其余只当提示
    （`other_accounts`）；要跨账号必须显式 `all_accounts=True`。
    """
    _isolate(tmp_path, monkeypatch)
    with store.open() as con:
        store.upsert_batch(con, [_chat_row(1), _chat_row(1, account="b"),
                                 _chat_row(1, chat_id="别的会话", account="c")])
    _contact_tree(tmp_path, monkeypatch, "victim")
    one = usecases.purge_chat_targets("小李", account=ACCT)
    assert [t["account"] for t in one] == [ACCT], "缺省只清被选的账号"
    assert one[0]["other_accounts"] == ("a", "b"), "范围之外的账号只提示、不进计划"
    allacc = usecases.purge_chat_targets("小李", account=ACCT, all_accounts=True)
    assert [t["account"] for t in allacc] == ["a", "b", ACCT], \
        "持有该会话的账号，加上被选账号；只持有别的会话的不该进来"
    assert allacc[0]["other_accounts"] == ()


def test_purge_excluded_on_a_fresh_machine_prints_zero_and_creates_nothing(
        tmp_path, monkeypatch, capsys):
    """清单文件**不存在**的那条支路（`exclusions.standalone()` 的内存空表分支，评审 F5①）。

    这是新特性最可能的第一次运行形态（还没删过任何东西）。判据有两条，缺一不可：
    印「0 条」、且**没有**在磁盘上落下 exclusions.db——ATTACH 一个不存在的路径会把它建出来，
    一条只读的列清单命令不该做这件事。
    """
    home = _isolate(tmp_path, monkeypatch)
    assert not (home / "exclusions.db").exists(), "前提：清单文件不存在"
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--excluded"])
    assert ei.value.code == 0
    assert "0 条" in capsys.readouterr().out
    assert not (home / "exclusions.db").exists(), "一条只读命令把清单文件建出来了"


def test_purge_excluded_turns_a_broken_list_into_one_line(tmp_path, monkeypatch, capsys):
    """排除清单损坏 → 一行 `PurgeRefused`（退 1），不是 traceback、更不是「0 条」（评审 F4）。

    夹具是真的（往清单文件里写垃圾字节），不是注入式判据：损坏的清单是 spec §6 明列的
    拒绝场景，而**报 0 条**是这里最坏的失败——那意思是「一条都没被挡」，与事实相反，
    用户会以为重导不会把东西带回来。
    """
    home = _isolate(tmp_path, monkeypatch)
    (home / "exclusions.db").write_bytes(b"not a sqlite database" * 100)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--excluded"])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "排除清单读不出来" in err and "Traceback" not in err


def test_purge_chat_undo_turns_a_broken_list_into_one_line(tmp_path, monkeypatch, capsys):
    """`--undo` 的读/写失败翻成项目异常（评审 F4），撤销那段是真的。

    （目标解析会先读同一份损坏清单并先拒绝，故这里直接调撤销适配层喂真实目标列表，
    仍走真实的 `purge.undo_chat` 与损坏清单。）
    这是注入式判据（清单损坏是构造出来的），但判据本身是真的：拆掉 `_cmd_purge_chat_undo`
    的 `try/except`，裸 `sqlite3.DatabaseError` 会从 `main()` 的 `AgentWeChatError` 漏斗外
    穿出去——用户看到的是一整个 traceback。
    """
    home = _isolate(tmp_path, monkeypatch)
    (home / "exclusions.db").write_bytes(b"not a sqlite database" * 100)
    with pytest.raises(errors.PurgeRefused) as ei:
        cli._cmd_purge_chat_undo([{"account": "a", "chat_id": "victim"}], yes=True)
    assert "撤销未执行" in str(ei.value)
    assert "Traceback" not in str(ei.value)


def test_purge_chat_turns_a_broken_index_into_one_line(tmp_path, monkeypatch, capsys):
    """索引库损坏 → `purge_chat_targets` 那一层就翻成一行（评审 F4）。

    与 Task 6 的 `test_plan_chat_turns_a_broken_index_into_purge_refused` 同一形状、不同入口：
    这里要钉的是**新表面**不许把裸 `sqlite3.DatabaseError` 漏给用户。
    """
    home = _isolate(tmp_path, monkeypatch)
    (home / "index.db").write_bytes(b"not a sqlite database" * 100)
    _contact_tree(tmp_path, monkeypatch, "victim")
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--chat", "小李", "--account", ACCT])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "读不出会话" in err and "Traceback" not in err


def test_export_wires_the_skipped_note_to_stderr(env, capsys):
    """跳过行数的 CLI 接线，三处之一：被排除清单挡下的行走 stderr。

    先真实导出落库，再把其中 5 条的 msg_key 写进排除清单；`--full` 重扫时这 5 行被拦下。"""
    from agent_wechat import exclusions, export
    export.run_export(ACCT, full=True)
    with store.open() as con:
        rows = con.execute(
            "SELECT msg_key, chat_md5 FROM messages WHERE account=? ORDER BY msg_key LIMIT 5",
            (ACCT,)).fetchall()
        assert len(rows) == 5
        exclusions.add(con, [(r["msg_key"], ACCT, r["chat_md5"]) for r in rows])
    capsys.readouterr()
    with pytest.raises(SystemExit) as ei:
        cli.main(["export", "--full", "--account", ACCT])
    assert ei.value.code == 0
    out, err = capsys.readouterr()
    assert "跳过 5 行（已排除）" in err
    assert "跳过" not in out, "「成功但有保留」走 stderr，不污染 stdout（spec §7）"


def test_media_rebuild_refs_wires_the_skipped_note_to_stderr(env, tmp_path, monkeypatch,
                                                             capsys):
    """三处之二：`media rebuild-refs` 只写 media_refs，**一条 messages 都不写**。"""
    from agent_wechat import exclusions
    root = tmp_path / "wx7"
    shutil.copytree(env.wx, root)
    xml = f'<msg><img md5="{"0" * 32}"/></msg>'
    build_shard(root, ACCT, "message_0.db",
                {FRIEND: [(i + 1, 3, 1, T0 + i, xml, 0, b"E" * 32) for i in range(7)]},
                [FRIEND, SELF])
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    md5 = messages.chat_md5(FRIEND)
    keys = [(messages.row_key(ACCT, md5, "message_0.db", i + 1, T0 + i), ACCT, md5)
            for i in range(7)]
    with store.open() as con:
        exclusions.add(con, keys)
    capsys.readouterr()
    with pytest.raises(SystemExit) as ei:
        cli.main(["media", "rebuild-refs", "--account", ACCT])
    assert ei.value.code == 0
    out, err = capsys.readouterr()
    assert "跳过 7 行（已排除）" in err and "跳过" not in out


def test_appmsg_rebuild_wires_the_skipped_note_to_stderr(env, tmp_path, monkeypatch, capsys):
    """三处之三：`appmsg rebuild` 只写 msg_parts。"""
    from agent_wechat import exclusions
    root = tmp_path / "wx11"
    shutil.copytree(env.wx, root)
    xml = "<msg><appmsg><title>标题</title><type>5</type></appmsg></msg>"
    build_shard(root, ACCT, "message_0.db",
                {FRIEND: [(i + 1, 49, 1, T0 + i, xml, 0, None, 9000 + i)
                          for i in range(11)]}, [FRIEND, SELF])
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    md5 = messages.chat_md5(FRIEND)
    keys = [(messages.row_key(ACCT, md5, "message_0.db", i + 1, T0 + i), ACCT, md5)
            for i in range(11)]
    with store.open() as con:
        exclusions.add(con, keys)
    capsys.readouterr()
    with pytest.raises(SystemExit) as ei:
        cli.main(["appmsg", "rebuild", "--account", ACCT])
    assert ei.value.code == 0
    out, err = capsys.readouterr()
    assert "跳过 11 行（已排除）" in err and "跳过" not in out

def test_decrypt_out_absolute_path_is_written_there_and_chmods_0600(tmp_path, monkeypatch, capsys):
    """EA-050：`--out` 给绝对路径时**按原样写到该处**（帮助文本与 SECURITY 已照此改），
    且产物必须是 0600——它是整库明文。

    红过（修前）：无 chmod，文件是 umask 默认的 0644。
    """
    db = tmp_path / "message" / "message_0.db"
    db.parent.mkdir(parents=True)
    db.write_bytes(b"x")
    plain = tmp_path / "plain.db"
    plain.write_bytes(b"SECRET")
    monkeypatch.setattr(account, "resolve_account", lambda a: "wxid_testacct01_ab12")
    monkeypatch.setattr(private, "db_storage", lambda acc: db.parent)
    monkeypatch.setattr(keys, "get_passphrase", lambda acc: b"p" * 32)

    class _Ctx:
        def __enter__(self):
            return plain

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(decrypt, "decrypted", lambda d, pp: _Ctx())
    target = tmp_path / "elsewhere" / "m0.db"
    with pytest.raises(SystemExit) as ei:
        cli.main(["decrypt", "message_0.db", "--out", str(target)])
    assert ei.value.code == 0
    assert target.read_bytes() == b"SECRET", "绝对路径按原样写入"
    assert (target.stat().st_mode & 0o777) == 0o600, "整库明文必须 0600"
    assert str(target) in capsys.readouterr().out


def _watched_decrypt_out(tmp_path, monkeypatch):
    """`decrypt --out` 的现场：明文来自桩，`--out` 指向一个「共享目录」，并在**落盘过程的每个关键点**
    （fsync / replace / chmod 之前）扫一遍目标目录，记下带明文却有 g/o 位的文件。

    返回 `(outdir, lax, seen)`：`lax` 是违规记录，`seen` 是被扫到的「含明文的文件」次数——
    后者用来证明观察点真的在路上（此前观察的是 `Path.chmod`，而 `atomic_copy` 建出时就是 0600、
    根本不再调它：观察点从不触发，`lax == []` 恒真，用例静默失去意义）。
    """
    import os as _os
    db = tmp_path / "message" / "message_0.db"
    db.parent.mkdir(parents=True)
    db.write_bytes(b"x")
    plain = tmp_path / "plain.db"
    plain.write_bytes(b"SECRET")
    monkeypatch.setattr(account, "resolve_account", lambda a: "wxid_testacct01_ab12")
    monkeypatch.setattr(private, "db_storage", lambda acc: db.parent)
    monkeypatch.setattr(keys, "get_passphrase", lambda acc: b"p" * 32)

    class _Ctx:
        def __enter__(self):
            return plain

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(decrypt, "decrypted", lambda d, pp: _Ctx())
    outdir = tmp_path / "shared"
    lax: list[str] = []
    seen: list[int] = []

    def scan():
        for p in outdir.rglob("*"):
            if p.is_file() and b"SECRET" in p.read_bytes():
                seen.append(1)
                if p.stat().st_mode & 0o077:
                    lax.append(f"{p.name}:{oct(p.stat().st_mode & 0o777)}")

    def watching(real):
        def wrapper(*a, **kw):
            scan()
            return real(*a, **kw)
        return wrapper

    for name in ("fsync", "replace", "chmod", "fchmod"):
        monkeypatch.setattr(_os, name, watching(getattr(_os, name)))
    return outdir, lax, seen


def test_decrypt_out_plaintext_never_exists_with_group_or_other_bits(tmp_path, monkeypatch):
    """先写后 chmod 的窗口：明文以 umask 权限（0644）落盘、随后才收紧——`--out` 指向共享目录
    时别的本地用户在窗口里读得到整库明文。判据：**任何时刻**盘上带明文的文件都没有 g/o 位
    （在 fsync / replace / chmod 之前各扫一遍目标目录；修前 chmod 前那一刻正是 0644）。"""
    import os as _os
    outdir, lax, seen = _watched_decrypt_out(tmp_path, monkeypatch)
    old = _os.umask(0o022)
    try:
        with pytest.raises(SystemExit) as ei:
            cli.main(["decrypt", "message_0.db", "--out", str(outdir / "m0.db")])
    finally:
        _os.umask(old)
    assert ei.value.code == 0
    assert (outdir / "m0.db").read_bytes() == b"SECRET"
    assert seen, "观察点一次都没扫到含明文的文件：本用例没有在观察任何东西"
    assert lax == [], f"明文曾以宽权限落盘：{lax}"


def test_the_plaintext_watcher_does_catch_a_write_then_chmod_regression(tmp_path, monkeypatch):
    """负对照：把落盘换回「先按 umask 写、再 chmod」的旧做法，上面的观察必须报出 0644——
    否则「lax 为空」不能证明什么。"""
    import os as _os
    import shutil as _sh
    outdir, lax, seen = _watched_decrypt_out(tmp_path, monkeypatch)

    def naive_copy(src, dest, *, mode=0o600):
        _sh.copyfile(src, dest)                 # 按 umask 建出（0644）
        _os.chmod(dest, mode)                   # 之后才收紧：窗口就在这两行之间
    monkeypatch.setattr(private, "atomic_copy", naive_copy)
    old = _os.umask(0o022)
    try:
        with pytest.raises(SystemExit):
            cli.main(["decrypt", "message_0.db", "--out", str(outdir / "m0.db")])
    finally:
        _os.umask(old)
    assert lax and lax[0].endswith(":0o644"), lax


def test_core_index_hints_name_no_entry_specific_commands():
    """F4（复审补强）：读索引失败的 hint 只给**中立动作**，命令名由适配层追加——
    把任一条改回 `export_full_history`，本用例必红。

    （为什么不用端到端：今天没有 CLI 入口会真抛这条——`search`/`chat index` 在缺表时
    走 EA-013/EA-033 的降级返回 0；等 T6 修好 EA-013 后可把这条升级成端到端。）
    """
    import pathlib

    from agent_wechat import usecases

    # `usecases` 2026-11-21 拆成包：`getsource` 只读得到一个 `__init__.py`，得扫整个目录。
    files = [*sorted(pathlib.Path(usecases.__file__).parent.glob("*.py")),
             pathlib.Path(store.__file__)]
    src = "\n".join(p.read_text(encoding="utf-8") for p in files)
    hints = re.findall(r'"索引库可能损坏[^"]*"', src)
    # 这句话只在 `store.index_unavailable` 一处拼，用例层不另写一份
    assert len(hints) == 1, f"核心 hint 应只剩 `store.index_unavailable` 一条，实际 {len(hints)}"
    for h in hints:
        assert "export_full_history" not in h and "agent-wechat" not in h, h
    # 行为同测：锁 / 损坏两条分支的最终 hint 都不带入口专属命令名
    import sqlite3

    for exc in (sqlite3.OperationalError("database is locked"),
                sqlite3.DatabaseError("file is not a database")):
        h = store.index_unavailable(exc).hint
        assert "export_full_history" not in h, h


def test_render_degradations_marks_only_real_drift(capsys):
    """EA-095：`结构不符` 只属于真漂移；非漂移成因（未回填 / 覆盖不足）不加后缀。

    反面同测：真漂移那条**仍**带后缀——免得将来有人把整句删掉也算「修好」。
    """
    from agent_wechat.usecases import Degradation

    cli._render_degradations([
        Degradation(capability="msg_parts", db="index.db", table="msg_parts",
                    missing_columns=(), effect="msg_parts 未回填，appmsg 会显示成占位",
                    drift=False),
        Degradation(capability="roster", db="contact.db", table="contact",
                    missing_columns=("nick_name",), effect="名册表缺列"),
    ])
    err = capsys.readouterr().err
    assert "msg_parts 未回填" in err
    assert err.count("结构不符") == 1, "只有真漂移那条带后缀"
    assert "（contact.db 的 contact 结构不符）" in err

def test_decrypt_without_out_runs_quick_check(tmp_path, monkeypatch, capsys):
    """EA-097/114：省略 `--out` 时走 `quick_check` 分支（退出码 0、stdout 有 `quick_check:`）。

    把 `cmd_decrypt` 的 `--out` 分支改成无条件走 / 或把退出码改错，本用例（或它的两条兄弟）
    必红。
    """
    import sqlite3

    from agent_wechat import decrypt, keys
    db = tmp_path / "message" / "message_0.db"
    db.parent.mkdir(parents=True)
    db.write_bytes(b"x")
    plain = tmp_path / "plain.db"
    con = sqlite3.connect(plain)
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    monkeypatch.setattr(account, "resolve_account", lambda a: "wxid_testacct01_ab12")
    monkeypatch.setattr(private, "db_storage", lambda acc: db.parent)
    monkeypatch.setattr(keys, "get_passphrase", lambda acc: b"p" * 32)
    # 不带 `--out` 只做完整性检查：走 `open_db`（与日常读取同一后端），不再要 CLI 整库导出
    monkeypatch.setattr(decrypt, "open_db", lambda d, pp: plain_open_db(plain, pp))
    monkeypatch.setattr(decrypt, "decrypted", lambda d, pp: pytest.fail("不该走整库明文导出"))
    with pytest.raises(SystemExit) as ei:
        cli.main(["decrypt", "message_0.db"])
    assert ei.value.code == 0
    assert "quick_check: ok" in capsys.readouterr().out


def test_decrypt_out_relative_path_lands_under_home_with_0700_parent(tmp_path, monkeypatch, capsys):
    """EA-097/114：相对 `--out` 落在 `private.HOME_DIR` 下，父目录 0700（整库明文的目录面）。"""
    from agent_wechat import decrypt, keys
    db = tmp_path / "message" / "message_0.db"
    db.parent.mkdir(parents=True)
    db.write_bytes(b"x")
    plain = tmp_path / "plain.db"
    plain.write_bytes(b"SECRET")
    home = tmp_path / "home"
    monkeypatch.setattr(account, "resolve_account", lambda a: "wxid_testacct01_ab12")
    monkeypatch.setattr(private, "db_storage", lambda acc: db.parent)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(keys, "get_passphrase", lambda acc: b"p" * 32)

    class _Ctx:
        def __enter__(self):
            return plain

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(decrypt, "decrypted", lambda d, pp: _Ctx())
    with pytest.raises(SystemExit) as ei:
        cli.main(["decrypt", "message_0.db", "--out", "sub/m0.db"])
    assert ei.value.code == 0
    target = home / "sub" / "m0.db"
    assert target.read_bytes() == b"SECRET"
    assert (target.parent.stat().st_mode & 0o777) == 0o700
    assert (target.stat().st_mode & 0o777) == 0o600


def test_decrypt_missing_db_is_one_line_and_exit_1(tmp_path, monkeypatch, capsys):
    """EA-097：`db` 不存在 → stderr 一行中文、退出码 1（不是 traceback）。"""
    monkeypatch.setattr(account, "resolve_account", lambda a: "wxid_testacct01_ab12")
    monkeypatch.setattr(private, "db_storage", lambda acc: tmp_path / "message")
    with pytest.raises(SystemExit) as ei:
        cli.main(["decrypt", "message_9.db"])
    assert ei.value.code == 1
    out, err = capsys.readouterr()
    assert "库不存在" in err and "Traceback" not in err and out == ""

def test_status_success_path_covers_both_entries(tmp_path, monkeypatch, capsys):
    """EA-038：`status` 的**成功面**此前零覆盖（MCP 说明书第一句点名的工具）。一条用例盖
    两个入口：CLI `cmd_status` 的四行输出 ＋ MCP `get_account_status` 的信封。

    把 `key_ready` 写成 `True` 常量（或改掉 `缓存✓/✗` 判据），本用例必红。
    """
    from types import SimpleNamespace

    from agent_wechat import keys as keys_mod
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(keys_mod, "CACHE_FILE", home / "passphrase.json")
    monkeypatch.setattr(account, "status", lambda: account.AccountStatus(
        running=True, pid=999, current="wxid_testacct01_ab12",
        accounts=["wxid_testacct01_ab12"]))
    keys_mod.save_cached_hex("wxid_testacct01", "aa" * 32)

    with pytest.raises(SystemExit) as ei:
        cli.main(["status"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "微信运行: True  pid: 999" in out
    assert "当前登录: wxid_testacct01_ab12" in out
    assert "wxid_testacct01_ab12: 缓存✓" in out

    from agent_wechat import mcp_server

    res = mcp_server.get_account_status()
    assert res["wechat_running"] is True and res["current_account"] == "wxid_testacct01_ab12"
    assert res["accounts"] == ["wxid_testacct01_ab12"] and res["key_ready"] is True
    # F2：负向样本——只钉正向时 `key_ready` 可被写成常量 `True` 而无人知（复审 M8 实测绿）。
    monkeypatch.setattr(keys_mod, "load_cached_hex", lambda bare: None)
    assert mcp_server.get_account_status()["key_ready"] is False
    # F2 续：五字段里的 `index` 此前零断言（M10b：改成 {-1,-1,None} 依然全绿）
    idx = res["index"]
    assert set(idx) == {"messages", "chats", "last_ts"}, idx     # store.counts 的三键
    assert isinstance(idx["messages"], int) and isinstance(idx["chats"], int)
    assert idx["last_ts"] is None or isinstance(idx["last_ts"], int)


def test_status_explains_why_no_account_was_found(tmp_path, monkeypatch, capsys):
    """issue #1：微信在跑、「当前登录：未知（未运行或启动中）」「本机账号：（无）」——前一句与
    「微信运行: True」自相矛盾，后一句分不清「数据目录不在」与「在，但一个都没认出来」。"""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(account, "wechat_pids", lambda: (999,))
    monkeypatch.setattr(account, "current_account", lambda pids, known=None: None)

    root = tmp_path / "xwechat_files"
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    with pytest.raises(SystemExit):
        cli.main(["status"])
    out = capsys.readouterr().out
    assert "当前登录: 未识别（微信在运行" in out and "未运行或启动中" not in out
    assert f"微信数据目录 {root}：不存在" in out

    root.mkdir()
    with pytest.raises(SystemExit):
        cli.main(["status"])
    out = capsys.readouterr().out
    assert f"微信数据目录 {root}：存在，但没认出账号" in out and "未识别的子目录" not in out

    # 目录名不合规则时列出**形状**（贴进 issue 不泄露微信号），已知的非账号目录原名列出
    (root / "Zhang3_ab12").mkdir()
    (root / "all_users").mkdir()
    with pytest.raises(SystemExit):
        cli.main(["status"])
    out = capsys.readouterr().out
    assert "（未识别的子目录：aaaaa0_aa00, all_users）" in out and "Zhang3" not in out


def test_status_does_not_create_the_index_db(tmp_path, monkeypatch):
    """EA-025（只读诊断不许建库）：HOME 空的机器上跑一次 `status`，`store.open()` 会
    `executescript(SCHEMA)` 凭空建出 index.db 与 exclusions.db（实测）——诊断命令不该
    留下副作用；库不在 ≡ 零计数（与 `purge_chat_targets` 同一配方）。

    把 `if store.DB_PATH.exists()` 改成恒真，第二条断言必红。
    """
    from types import SimpleNamespace

    from agent_wechat import usecases
    monkeypatch.setattr(account, "status", lambda: account.AccountStatus(
        running=True, pid=999, current=None, accounts=[]))

    res = usecases.account_status()
    assert res["index"] == {"messages": 0, "chats": 0, "last_ts": None}, res
    assert not store.DB_PATH.exists(), "只读诊断不许建库"


def test_status_does_not_create_exclusions_db_either(tmp_path, monkeypatch):
    """F9（T7 复审）：`store.open()` 的建文件副作用有**两处**（connect 建 index.db、
    ATTACH 建 exclusions.db）——闸必须覆盖两个文件。「index 在、排除清单缺」的手工态下，
    只读诊断仍会补建一个空排除清单（与 `--all` 的「墓碑一并删除」语义冲突）。

    排除清单的位置用 `path_for(DB_PATH)` 取——那正是 `store.connect` ATTACH 的目标
    （生产上等于 `exclusions.path()`，测试里两者分叉）。把闸退回只看 index.db，
    第二条断言必红。
    """
    from types import SimpleNamespace

    from agent_wechat import exclusions, usecases
    monkeypatch.setattr(account, "status", lambda: account.AccountStatus(
        running=True, pid=999, current=None, accounts=[]))
    store.DB_PATH.write_bytes(b"")                     # 「索引在、排除清单缺」的手工态
    ex_path = exclusions.path_for(store.DB_PATH)
    assert not ex_path.exists(), "前提：排除清单确实缺"

    res = usecases.account_status()
    assert res["index"] == {"messages": 0, "chats": 0, "last_ts": None}, res
    assert not ex_path.exists(), \
        "只读诊断不许补建排除清单（store.open 的第二处建文件副作用）"


def test_status_still_counts_when_the_exclusion_list_is_missing(tmp_path, monkeypatch):
    """排除清单被手工删掉、索引还在：此前 `status` 把有数据的索引报成 0 条。只读连接只开
    index.db，照样数得出来，也不会把清单补建出来；清单没了这件事另用一条说明讲。"""
    from agent_wechat import exclusions, usecases
    with store.open() as con:
        store.upsert_batch(con, [_chat_row(1), _chat_row(2)])
    ex_path = exclusions.path_for(store.DB_PATH)
    ex_path.unlink()

    index, notes = usecases.index_snapshot()
    assert index["messages"] == 2 and index["chats"] == 1, index
    assert len(notes) == 1 and "排除清单不在" in notes[0], notes
    assert not ex_path.exists(), "只读诊断不许补建排除清单"


def test_status_says_when_the_index_cannot_be_read(tmp_path, monkeypatch):
    """F10（T7 复审）：读不出来的索引库不许被折叠成「空索引」——把「库坏了」说成
    「还没导出过」正是本仓到处在消灭的形态（`message_media` 等处同立场）。
    计数仍按零呈现（形状不变），但 `schema_notes` 必须带上说明；健康库不许误报。
    把 except 分支改回 `pass`，第二条断言必红。
    """
    from types import SimpleNamespace

    from agent_wechat import exclusions, usecases
    monkeypatch.setattr(account, "status", lambda: account.AccountStatus(
        running=True, pid=999, current=None, accounts=[]))
    ex_path = exclusions.path_for(store.DB_PATH)
    store.DB_PATH.write_bytes("这不是数据库".encode())
    ex_path.write_bytes(b"")                    # 两个文件都在 → 闸放行 → 打开时才失败

    res = usecases.account_status()
    assert res["index"] == {"messages": 0, "chats": 0, "last_ts": None}, res
    assert res["schema_notes"] and "读不出来" in res["schema_notes"][0], res

    # 反例：健康库不许带这条说明
    store.DB_PATH.unlink()
    ex_path.unlink()
    with store.open():
        pass                                    # 建一个健康库（含 schema 与排除清单）
    assert usecases.account_status()["schema_notes"] == [], "健康库不许误报"


def test_status_reports_the_real_backup_exclusion_state(tmp_path, monkeypatch, capsys):
    """F2（T9 复审，P2）：`status` 印的是**只读查询**到的真实状态（桩在 `private.subprocess`
    层的那条测试负责查询本身，这条负责渲染——两层合起来才是端到端）。

    原实现记的是进程内「上次尝试的成败」，在「一次调用一个进程」的 CLI 里恒为 None，
    那行**永不打印**；原测试直接 `monkeypatch.setattr(private, "_tm_exclusion_ok", False)`
    把它测成绿的（假护栏）。另：F12——这条此前没隔离 `keys.CACHE_FILE`，会读**真实**
    `~/.agent-wechat/passphrase.json`。
    """
    from types import SimpleNamespace

    from agent_wechat import keys as keys_mod
    monkeypatch.setattr(keys_mod, "CACHE_FILE", tmp_path / "passphrase.json")   # F12：不读真实缓存
    monkeypatch.setattr(account, "status", lambda: account.AccountStatus(
        running=True, pid=999, current="wxid_testacct01_ab12",
        accounts=["wxid_testacct01_ab12"]))

    monkeypatch.setattr(private, "time_machine_excluded", lambda: "[Included]")   # 未排除
    with pytest.raises(SystemExit) as ei:
        cli.main(["status"])
    assert ei.value.code == 0
    assert "备份排除: [Included]" in capsys.readouterr().out

    monkeypatch.setattr(private, "time_machine_excluded", lambda: None)           # 判不出来
    with pytest.raises(SystemExit):
        cli.main(["status"])
    assert "备份排除" not in capsys.readouterr().out, "判不出来 ≠ 没排除，不许印"


def test_status_verify_keys_renders_the_hmac_line(tmp_path, monkeypatch, capsys):
    """F3（EA-038②）：`status --verify-keys` 的 HMAC 渲染此前零覆盖——把它改成
    `"  HMAC 999/999"` 全仓 1070 条不红。桩 `verify_passphrase` 钉住 `HMAC 1/2`。
    """
    from types import SimpleNamespace

    from agent_wechat import keys as keys_mod
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(keys_mod, "CACHE_FILE", home / "passphrase.json")
    monkeypatch.setattr(account, "status", lambda: account.AccountStatus(
        running=True, pid=999, current="wxid_testacct01_ab12",
        accounts=["wxid_testacct01_ab12"]))
    keys_mod.save_cached_hex("wxid_testacct01", "aa" * 32)
    monkeypatch.setattr(keys_mod, "verify_passphrase",
                        lambda acc, raw: ([("session/session.db", True), ("contact/contact.db", False)], 0))
    with pytest.raises(SystemExit) as ei:
        cli.main(["status", "--verify-keys"])
    assert ei.value.code == 0
    assert "HMAC 1/2" in capsys.readouterr().out


def test_status_verify_keys_survives_a_corrupt_cache(tmp_path, monkeypatch, capsys):
    """F7（T9 复审，P3）：EA-049 加固的是 `get_passphrase` 那条解码口，而 `status --verify-keys`
    在 cli 里又 `bytes.fromhex` 解了一次——坏 hex 裸抛 ValueError（CLI 一整个 traceback），
    长度不足的值还会照印「缓存✓ HMAC 0/0」（把「缓存坏了」说成「密钥不匹配」）。

    解码收口到 `keys.decode_cached_hex`；把 cli 那行换回 `bytes.fromhex(cached)` 本测试必红。
    """
    import json as _json
    from types import SimpleNamespace

    from agent_wechat import keys as keys_mod
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(keys_mod, "CACHE_FILE", home / "passphrase.json")
    monkeypatch.setattr(account, "status", lambda: account.AccountStatus(
        running=True, pid=999, current="wxid_testacct01_ab12",
        accounts=["wxid_testacct01_ab12"]))
    (home / "passphrase.json").write_text(_json.dumps(
        {"accounts": {"wxid_testacct01": {"passphrase_hex": "zz" * 32}}}))

    with pytest.raises(SystemExit) as ei:
        cli.main(["status", "--verify-keys"])
    assert ei.value.code == 1
    out = capsys.readouterr()
    assert "缓存损坏" in (out.err + out.out), out
    assert "Traceback" not in (out.err + out.out), out


def test_status_verify_keys_names_the_unreadable_dbs(tmp_path, monkeypatch, capsys):
    """EA-051 的 CLI 半边：读不到的库数非零时 `HMAC a/b` 后面要带一句——否则用户会
    把「读不到」读成「密钥不对」，跑去重新 bootstrap（那也会失败）。

    把 `if unreadable:` 那两行删掉本测试必红。
    """
    from types import SimpleNamespace

    from agent_wechat import keys as keys_mod
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(keys_mod, "CACHE_FILE", home / "passphrase.json")
    monkeypatch.setattr(account, "status", lambda: account.AccountStatus(
        running=True, pid=999, current="wxid_testacct01_ab12",
        accounts=["wxid_testacct01_ab12"]))
    keys_mod.save_cached_hex("wxid_testacct01", "aa" * 32)
    monkeypatch.setattr(keys_mod, "verify_passphrase",
                        lambda acc, raw: ([("session/session.db", True)], 4))
    with pytest.raises(SystemExit) as ei:
        cli.main(["status", "--verify-keys"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "HMAC 1/1" in out and "4 个库读不到" in out, out


# ---------- 批 B7 · 销毁路径（T13）----------

def test_purge_named_axis_exits_1_when_the_check_finds_residue(tmp_path, monkeypatch, capsys):
    """EA-029 的第二半：具名轴的退出码只读 `report.failed`，**不读核查**（`return 1 if
    report.failed else 0`），而会话轴的 `_cmd_purge_chat` 读（`1 if report.failed or
    res.not_removed else 0`）——两条轴对同一份 `ResidueReport` 有两种用法，EA-029 那个
    「退 0 而核查印 ❌」正是这个不对称的产物。

    **这条测的是什么、不测什么**：它直接给 `verify` 喂一份「核查发现残留」的结果，验的是
    **退出码那一条规则**（核查与 `failed` 任一非空即退 1）。删掉 `or res.not_removed`
    它必红。第一半（「悬空目录链接被静默当作已删除」）由
    `tests/test_purge.py::test_a_dangling_dir_symlink_is_reported_not_silently_counted_as_removed`
    从执行侧覆盖——`_remove` 换回 `exists()` 时那条红、这条不红，两者守的不是同一件事。
    """
    from agent_wechat import purge as _purge
    home = _isolate(tmp_path, monkeypatch)
    (home / "passphrase.json").write_bytes(b"x" * 10)
    left = home / "passphrase.json"
    real_verify = _purge.verify

    def _verify(plan):
        rep = real_verify(plan)
        return _purge.ResidueReport(not_removed=(left,), kept=rep.kept, held=rep.held,
                                    tmp_leaks=rep.tmp_leaks, tm_excluded=rep.tm_excluded,
                                    snapshots=rep.snapshots)

    monkeypatch.setattr(_purge, "verify", _verify)
    with pytest.raises(SystemExit) as ei:
        cli.main(["purge", "--keys", "--yes"])
    out = capsys.readouterr().out
    assert "❌ 计划内仍未删除" in out, "核查看见了残留，输出里必须有那一行"
    assert ei.value.code == 1, "核查发现残留，退出码却是 0——脚本会把它读成完成"


def test_render_residue_flags_an_included_home_and_local_snapshots(capsys):
    """EA-032：残留核查里**唯一**直指「外置面 / 可恢复面」的两格此前只印 tmutil 原文——
    `[Included]` 与 `[Excluded]` 对用户是同一类中性词，而前者意味着**删除前的明文可能还在
    备份里**；快照那格更糟：没有任何快照时 `tmutil listlocalsnapshots` 也会印一行表头
    （`Snapshots for disk /:`），于是「有几个快照」读不出来。

    这条钉住危险义的**成文**（渲染层判定，不改 `ResidueReport` 的字段语义）。
    """
    from agent_wechat import purge as _purge
    rep = _purge.ResidueReport(
        not_removed=(), kept=(), held={}, tmp_leaks=(),
        tm_excluded="[Included]  /tmp/h",
        snapshots=("Snapshots for disk /:\n"
                   "com.apple.TimeMachine.2026-01-01-120000.local\n"
                   "com.apple.TimeMachine.2026-01-02-120000.local"))
    cli._render_residue(rep)
    out = capsys.readouterr().out
    assert "在 Time Machine 范围内" in out and "备份" in out, f"没读出危险义：{out!r}"
    assert "2 个本地快照" in out, f"快照数没数出来：{out!r}"


def test_render_residue_says_excluded_and_no_snapshots(capsys):
    """EA-032 的反向：安全的形态要**说成安全**，而不是把 tmutil 原文换个地方印一遍。
    没有快照时那一行是 `listlocalsnapshots` 的**表头**（不是快照名），必须读成「无」。"""
    from agent_wechat import purge as _purge
    rep = _purge.ResidueReport(
        not_removed=(), kept=(), held={}, tmp_leaks=(),
        tm_excluded="[Excluded]  /tmp/h",
        snapshots="Snapshots for disk /:")
    cli._render_residue(rep)
    out = capsys.readouterr().out
    assert "已排除" in out
    assert "⚠️" not in out, f"安全形态不该有告警：{out!r}"


def test_render_residue_keeps_the_undecidable_wording(capsys):
    """EA-032 的边界：`_tmutil` 的「无法判定（…）」与「无输出」是**判不出来**，与「没有」
    正相反（`_tmutil` 的 docstring 记着这条）。新加的判定句不许把它们吞成「已排除 / 无」。"""
    from agent_wechat import purge as _purge
    for raw in ("无法判定（tmutil 不可用或超时）", "无输出",
                "无法判定（tmutil 退出码 64：usage: …）"):
        rep = _purge.ResidueReport(not_removed=(), kept=(), held={}, tmp_leaks=(),
                                   tm_excluded=raw, snapshots=raw)
        cli._render_residue(rep)
        out = capsys.readouterr().out
        assert raw in out, f"{raw!r} 被判定句吞掉了：{out!r}"
        assert "已排除" not in out and "个本地快照" not in out


def test_ui_reports_a_bad_port_in_one_line(monkeypatch, capsys):
    """`ui` 的端口错误必须是单行中文 + 退出码 1，不是 traceback。

    `--port` 只做 `type=int`，此前 `webui.serve` 的 bind 异常无人接住：`-1` / `70000`
    抛 `OverflowError`、`<1024` 抛 `PermissionError`、端口被占抛 `OSError`，三种都是整屏堆栈。
    """
    from agent_wechat import webui

    def boom(port, *, host="127.0.0.1", open_browser=False):
        raise OverflowError("bind(): port must be 0-65535.")
    monkeypatch.setattr(webui, "serve", boom)

    with pytest.raises(SystemExit) as ei:
        cli.main(["ui", "--port", "-1"])
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "无法在端口 -1 上启动工作台" in err
    assert "Traceback" not in err


def test_ui_passes_the_host_through(monkeypatch):
    """`--host ::1`（只解析 IPv6 的机器用得上）：CLI 要把地址原样交给 webui.serve。"""
    from agent_wechat import webui
    seen = []
    monkeypatch.setattr(webui, "serve",
                        lambda port, *, host, open_browser: seen.append((port, host)))
    with pytest.raises(SystemExit) as ei:
        cli.main(["ui", "--port", "9001", "--host", "::1"])
    assert ei.value.code == 0
    assert seen == [(9001, "::1")]


def test_cli_status_prints_the_same_index_notes_as_mcp(tmp_path, monkeypatch, capsys):
    """CLI `status` 与 MCP `get_account_status` 同一份索引自检：库读不出来时 CLI 也要说。"""
    from types import SimpleNamespace

    from agent_wechat import exclusions
    monkeypatch.setattr(account, "status", lambda: account.AccountStatus(
        running=True, pid=999, current=None, accounts=[]))
    monkeypatch.setattr(private, "time_machine_excluded", lambda: None)
    store.DB_PATH.write_bytes("这不是数据库".encode())
    exclusions.path_for(store.DB_PATH).write_bytes(b"")

    with pytest.raises(SystemExit) as ei:
        cli.main(["status"])
    assert ei.value.code == 0
    assert "索引库: 索引库读不出来" in capsys.readouterr().out


def test_vector_status_has_the_same_keys_with_or_without_an_index(capsys):
    """没有索引时的零值字典曾少了 `by_reason`：同一条命令的 JSON 形状随有无索引而变。"""
    from agent_wechat import vector
    assert not store.DB_PATH.exists()
    with pytest.raises(SystemExit) as ei:
        cli.main(["vector-status"])
    assert ei.value.code == 0
    empty = json.loads(capsys.readouterr().out)
    with store.open() as con:
        real = vector.freshness(con, None)
    assert set(empty) == set(real)


def test_index_snapshot_is_read_only_and_reports_an_old_version(tmp_path):
    """`status` 的自检只读：旧版本库只提示「跑导出自会升级」，不在这里写（更不迁移）。

    此前它走 `store.open()`——诊断命令会 executescript(SCHEMA) 并跑迁移，另一个进程持写锁
    时还要等满 timeout，然后把「忙」报成「库坏了」并建议删库。
    """
    from agent_wechat import migrations, usecases
    with store.open():
        pass                                  # 建到当前版本
    con = sqlite3.connect(store.DB_PATH)
    con.execute(f"UPDATE {migrations.VERSION_TABLE} SET version=2 WHERE scope='main'")
    con.commit(); con.close()

    _, notes = usecases.index_snapshot()
    assert any("自动升级" in n for n in notes), notes
    con = sqlite3.connect(store.DB_PATH)
    assert con.execute(f"SELECT version FROM {migrations.VERSION_TABLE}"
                       " WHERE scope='main'").fetchone()[0] == 2, "只读：版本不许被就地升级"
    con.close()
