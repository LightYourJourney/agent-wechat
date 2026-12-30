"""agent-wechat CLI。MCP Server 是这里同一批核心函数的另一个入口。"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import pathlib
import pwd
import re
import sqlite3
import sys
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

from . import account, bootstrap, chat_text, errors, keys, private
from .retrieval_modes import MODES as RETRIEVAL_MODES
from .scope import UNRESTRICTED

if TYPE_CHECKING:
    # 仅类型检查期：usecases 会连带拉起 vector→fastembed，不能进 CLI 的启动路径
    # （本文件其余地方也一律在函数内惰性 import usecases）。
    from . import usecases
    # purge 同理（它的 import 链带起 vector→sqlite_vec）：此处只为 _render_* 的签名取类型，
    # 真身仍在 cmd_purge 里惰性 import，冷启动不为它买单。
    from . import purge


def _need_confirm(contact: str, nc: usecases.NeedConfirm) -> int:
    """消歧输出（recent/search/export/semantic 四处一致，策略见 usecases）：

    候选列表（每个都带 kind；MCP 的 need_confirm 省略空值与私聊的 kind）打到 stdout，一行说明打到
    stderr，退出码 1。stdout 保持可被脚本直接 json 解析。
    """
    rows = [{**c.to_dict(), "username": chat_text.one_line(c.username),
             "display": chat_text.one_line(c.display)} for c in nc.candidates]
    print(json.dumps(rows, ensure_ascii=False))
    more = f"（共 {nc.total} 个，只列了前 {len(nc.candidates)} 个）" if nc.truncated else ""
    print(f"无法唯一解析「{contact}」；候选见 stdout 列表{more}，请用 username 重试",
          file=sys.stderr)
    return 1


# 开头读起来就是「我」的名字：`我`、`我: 钱已经转给你了`、前后夹着零宽字符的 `我`（`我们` 不算）
_READS_LIKE_ME = re.compile(r"^(\W*我)(?!\w)")


def _display_name(name: str | None) -> str:
    """对方的名字（清洗过）。读起来像「我」时紧跟着注明，免得与本人那一行分不开。"""
    return _READS_LIKE_ME.sub(r"\1（不是本人）", chat_text.one_line(name))


def _progress(template: str) -> Callable[[int], None]:
    """长任务的进度打印。没人看进度（管道被关掉）不能让任务失败——异常抛进任务里还会被
    当成写库失败来报。"""
    def report(n: int) -> None:
        with contextlib.suppress(OSError):
            print(template.format(n), flush=True)
    return report


# 限定操作范围的 flag / 位置参数名（`main()` 里统一拒绝空串）。逗号分隔的几个另在各命令里经
# `usecases.split_csv` 拆（全是逗号同样报错）。
_SCOPE_ARGS = ("account", "contact", "chat", "months", "keys", "kinds", "kind", "format")


def cmd_status(args: argparse.Namespace) -> int:
    account.invalidate()                    # 用户在核对账号：现探，不用缓存
    st = account.status()
    print(f"微信运行: {st.running}  pid: {st.pid}")
    if st.current:
        cur = st.current
    elif st.running:
        cur = "未识别（微信在运行，但没找到它打开的账号目录：未登录、启动中、同时开着几个微信登着不同的号，或目录名不是 <微信号>_<hex4> 形态）"
    else:
        cur = "未知（微信未运行）"
    print(f"当前登录: {cur}")
    print(f"本机账号: {', '.join(st.accounts) or '（无）'}")
    if not st.accounts:
        # issue #1：「（无）」分不清「目录不在」与「在，但一个都没认出来」，排障要先知道是哪种。
        # 未识别的子目录只给形状（字母→a、数字→0），贴进 issue 不泄露微信号。
        if not st.data_dir_exists:
            where = "不存在（微信版本或安装位置与实测不同？）"
        else:
            where = "存在，但没认出账号（账号目录应形如 <微信号>_<hex4>，且其下有 db_storage/）"
            if st.unrecognized:
                where += f"\n  （未识别的子目录：{', '.join(st.unrecognized)}）"
        print(f"  微信数据目录 {private.XWECHAT_FILES}：{where}")
    for acc in st.accounts:
        bare = private.bare_wxid(acc)
        cached = keys.load_cached_hex(bare)
        line = f"  {acc}: 缓存{'✓' if cached else '✗'}"
        if cached and args.verify_keys:
            # F7：解码收口到 keys.decode_cached_hex（坏 hex/长度不符 → KeyNotFound 单行中文，
            # 不是裸 ValueError 的 traceback；也不再印「缓存✓ HMAC 0/0」）
            results, unreadable = keys.verify_passphrase(
                acc, keys.decode_cached_hex(bare, cached))
            ok = sum(1 for _, good in results if good)
            line += f"  HMAC {ok}/{len(results)}"
            if unreadable:
                line += f"（另有 {unreadable} 个库读不到）"   # EA-051：读不到 ≠ 不过
        print(line)
    tm = private.time_machine_state()
    if tm is not None:
        # EA-054（F2 修法）：印**只读查询**到的真实状态（与 purge 的核查同源）。查不出来时
        # 不印——「判不出来」与「没排除」是两件事，混成一行正是本仓在消灭的那种假象。
        print(f"备份排除: {tm}")
    # 索引库的自检说明（触发器漂移 / 库读不出来 / 排除清单缺失）与 MCP `get_account_status`
    # 同一份：此前只有 MCP 拿得到，index.db 坏了 CLI `status` 一句都不提。
    from . import usecases
    _, notes = usecases.index_snapshot()
    for note in notes:
        print(f"索引库: {note}")
    # AGENT_WECHAT_DENY 写成展示名时静默失效（CLI 只有 retrieve / context 按它过滤，MCP 与工作台
    # 全按它；status 是排查入口）。
    # 本机终端原样回显条目；MCP 那边只报序号
    for note in usecases.deny_notes(show_entries=True):
        print(f"读取范围: {note}")
    for note in usecases.artifact_notes():
        print(f"导出产物: {note}")
    return 0


def _render_bootstrap(ev: bootstrap.BootstrapProgress) -> None:
    """bootstrap 进度事件的渲染（核心层只发结构化事件，文案在此）。"""
    if ev.kind == "account":
        print(f"当前登录账号: {ev.bare} (pid={ev.pid})")
    elif ev.kind == "attach":
        print("正在 attach lldb… 请在微信内【退出登录 → 重新登录】以触发密钥派生。")
    elif ev.kind == "hit":
        print(f"捕获到第 {ev.candidates} 个候选值，校验中…")
    elif ev.kind == "verified":
        where = pathlib.Path(os.path.abspath(keys.CACHE_FILE))
        print(f"✅ HMAC 校验通过 {ev.ok_libs}/{ev.total_libs} 个库，"
              f"passphrase 已缓存到 {where}")
        caller_home = _sudo_caller_home()
        if caller_home is not None and not where.is_relative_to(caller_home):
            # sudo 默认重置环境：调用者 shell 里自定义的 AGENT_WECHAT_HOME 不会传进来
            print(f"⚠️  缓存不在 {caller_home} 之下：sudo 不会传递你 shell 里的 "
                  "AGENT_WECHAT_HOME。若数据目录是自定义的，请用 "
                  "`sudo AGENT_WECHAT_HOME=<数据目录> PYTHONDONTWRITEBYTECODE=1 "
                  "~/.local/bin/agent-wechat bootstrap` 重跑。")
    elif ev.kind == "warn":
        print(f"⚠️  {ev.warning}")


def _sudo_caller_home() -> pathlib.Path | None:
    """经 sudo 以 root 运行时，调用者（SUDO_USER）的家目录；不是这种情形或查不到 → None。"""
    user = os.environ.get("SUDO_USER")
    if os.geteuid() != 0 or not user:
        return None
    try:
        return pathlib.Path(pwd.getpwnam(user).pw_dir)
    except KeyError:
        return None


def cmd_bootstrap(args: argparse.Namespace) -> int:
    bare = bootstrap.bootstrap(timeout=args.timeout, progress=_render_bootstrap)
    print(f"账号 {bare} 引导完成。之后所有操作均无需 sudo。")
    return 0


def _db_under_storage(acc: str, rel: str) -> pathlib.Path:
    """把 `--db` 解析在账号 `db_storage` 之下，拒绝绝对路径或 `..` 穿越。"""
    base = private.db_storage(acc).resolve()
    cand = (base / rel).resolve()
    if not cand.is_relative_to(base):
        raise errors.SearchInputError(
            f"库路径不能越出 db_storage：{rel}",
            hint="只填相对 db_storage 的路径（如 message/message_0.db）")
    return cand


def _unreadable_db(exc: sqlite3.Error) -> errors.DecryptError:
    """解密后的库查不动（损坏 / 微信升级后结构变化）：裸 sqlite3 错误会印整屏 traceback。"""
    return errors.DecryptError(
        "库读不出来（损坏 / 微信升级后结构变化）",
        hint=f"{type(exc).__name__}: {exc}；确认库文件完整、密钥有效；微信刚升级过则稍后重试或重新 bootstrap")


def cmd_decrypt(args: argparse.Namespace) -> int:
    from . import decrypt   # 惰性：sqlcipher3 只在真解密时才需要（冷启动不为它买单）
    if args.out:
        # C-11：整库明文（SECURITY.md §1 标为极高敏感）**绝不**落进微信自己的容器目录。
        # 判据在 private，且先于账号解析与解密——那才是真正贵的两步。
        # 路径与下面写入时**逐字一致**（`HOME_DIR / args.out`：绝对路径时 pathlib 丢弃左操作数）。
        out_path = pathlib.Path(args.out)
        if not out_path.is_absolute():
            private.ensure_home_dirs()
        private.refuse_file_out(private.HOME_DIR / out_path)
    acc = account.resolve_account(args.account)
    db = _db_under_storage(acc, args.db)
    if private.source_missing(db):
        print(f"库不存在: {db}", file=sys.stderr)
        return 1
    passphrase = keys.get_passphrase(acc)
    if not args.out:
        # 只做完整性检查：走与日常读取同一个后端（进程内时不需要 sqlcipher 命令，也不落明文）
        try:
            with decrypt.open_db(db, passphrase) as con:
                found = [row[0] for row in con.execute("PRAGMA quick_check")]
        except sqlite3.Error as exc:
            raise _unreadable_db(exc) from exc
        for line in found:
            print(f"quick_check: {line}")
        return 0 if found == ["ok"] else 1
    # `--out` 要的就是一份整库明文文件：只有 CLI 后端的 sqlcipher_export 产得出来
    with decrypt.decrypted(db, passphrase) as plain:
        out = private.HOME_DIR / args.out
        try:
            out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # 上次被强杀留下的 `<out>.<pid>.<tid>.tmp` 也是整库明文、无人会清：先收掉死进程的
            private.sweep_stale_tmp(out)
            # EA-050：整库明文必须 0600。先写再 chmod 留一个 umask 权限（0644）的窗口，绝对路径
            # 落在共享目录时别的用户读得到；atomic_copy 的临时文件**建出时**就是 0600，且流式
            # 复制（几百 MB 的库不整读进内存），`out` 是符号链接时替换链接本身、不写穿到目标。
            private.atomic_copy(plain, out, mode=0o600)
        except OSError as exc:
            # 临时文件已由 `atomic_copy` 清理，这里不再删除可能已存在的旧目标 `out`。
            raise errors.MediaOutputError(
                f"写明文副本失败：{out}",
                hint=f"{exc}；请检查磁盘空间与 AGENT_WECHAT_HOME 的目录权限"
            ) from exc
        print(f"已导出明文: {out}")
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    from . import decrypt   # 惰性：同上
    """schema 探测：解密指定库，dump 全部表结构与样本行。微信升级后的第一站。"""
    acc = account.resolve_account(args.account)
    db = _db_under_storage(acc, args.db)
    if private.source_missing(db):
        print(f"库不存在: {db}", file=sys.stderr)
        return 1
    passphrase = keys.get_passphrase(acc)
    try:
        with decrypt.open_db(db, passphrase) as con:
            # 库里有非 UTF-8 的 TEXT 列，默认解码会直接抛异常；统一按 bytes 取，展示时再防御解码
            con.text_factory = bytes
            print(f"== {args.db} ==")
            for (name, sql) in con.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name"):
                name = _decode(name)
                sql = _decode(sql)
                # 解不成 str 的表名（非 UTF-8）拼不进下面的 SQL，也印不出来：跳过，不抛
                if not isinstance(name, str) or name.startswith("sqlite_"):
                    continue
                quoted = '"' + name.replace('"', '""') + '"'
                try:
                    n = con.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0]
                    cols, rows = [], []
                    if args.sample and n:
                        cols = [_decode(c[1])
                                for c in con.execute(f"PRAGMA table_info({quoted})")]
                        rows = con.execute(f"SELECT * FROM {quoted} LIMIT ?",
                                           (args.sample,)).fetchall()
                except sqlite3.Error as exc:
                    # 单张表读不了（例如依赖微信自带扩展的虚表）只跳过它，其余照常探测
                    print(f"\n--- {name} ---\n{sql}\n  读不出来：{type(exc).__name__}: {exc}")
                    continue
                print(f"\n--- {name}  ({n} 行) ---\n{sql}")
                for row in rows:
                    sample = {c: _shorten(_decode(v)) for c, v in zip(cols, row)}
                    print("  " + json.dumps(sample, ensure_ascii=False, default=str))
    except sqlite3.Error as exc:
        raise _unreadable_db(exc) from exc
    return 0


def _non_negative_int(text: str) -> int:
    """`inspect --sample` 的 argparse type：负数会变成 `LIMIT -1`，把每张表的全部行明文打出来。"""
    try:
        n = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"应为整数：{text}") from None
    if n < 0:
        raise argparse.ArgumentTypeError(f"不能为负数：{text}")
    return n


def _decode(v: object) -> object:
    """bytes 尽力解码为 str，失败保留 repr 摘要。"""
    if isinstance(v, bytes):
        try:
            return v.decode("utf-8")
        except UnicodeDecodeError:
            return v
    return v


def _shorten(v: object, limit: int = 80) -> str:
    if isinstance(v, bytes):
        return f"<{len(v)}B:{v[:16].hex()}...>" if len(v) > 16 else f"<{len(v)}B:{v.hex()}>"
    s = str(v)
    return s[:limit] + "…" if len(s) > limit else s


_CONTACTS_SHOWN = 200


def cmd_contacts(args: argparse.Namespace) -> int:
    from . import usecases
    # 多取一个只为知道后面还有没有：列满了不说，会被当成「就这些」
    found = usecases.contacts(query=args.query, limit=_CONTACTS_SHOWN + 1, account=args.account,
                              scope=UNRESTRICTED)
    for c in found[:_CONTACTS_SHOWN]:
        print(f"{chat_text.one_line(c['username']):<32} {c['kind']:<9} "
              f"{_display_name(c['display'])}")
    if len(found) > _CONTACTS_SHOWN:
        print(f"提示：只列了前 {_CONTACTS_SHOWN} 个，后面还有；换一个更具体的词再查", file=sys.stderr)
    return 0


def cmd_recent(args: argparse.Namespace) -> int:
    from . import usecases
    res = usecases.recent_messages(args.contact, limit=args.n, account=args.account,
                                   scope=UNRESTRICTED)
    if isinstance(res, usecases.NeedConfirm):
        return _need_confirm(args.contact, res)
    for m in res.messages:
        who = "我" if m.is_self else _display_name(m.sender_name or m.sender_id or "?")
        body = chat_text.one_line(m.content or m.media_hint)     # 先清洗再截断
        print(f"[{m.ts}] {who}: {_shorten(body, 200)}")
    _render_degradations(res.degraded)
    return 0


def _note_skipped(n: int) -> None:
    """「跳过 N 行（已排除）」走 stderr——与 `_render_degradations` 同一条出口：
    导出/回填**成功但有保留**（被 `purge --chat` 删掉的行仍在微信库里、被写入端挡下），
    不该污染 stdout（那是给人看的表，也是管道里机器可读的部分，spec §7）。

    量词是**行**、不是「条」：三个调用点写的是三张不同的表——`export` 写 messages +
    media_refs、`media rebuild-refs` 只写 media_refs、`appmsg rebuild` 只写 msg_parts——
    而后两条**一条 messages 都不写**，所以「只数消息条数」在那里根本无从谈起（回调拿不到）。
    说「条」会被读成消息条数，而它在后两条命令上恒不等于消息条数；说「行」三者都成立：
    就是被排除清单挡下、没写进库的行数。
    """
    _render_degradations([f"跳过 {n} 行（已排除）：已销毁会话的这些行不再写入索引"])


def cmd_export(args: argparse.Namespace) -> int:
    from . import usecases
    plan = usecases.export_plan(contact=args.contact, full=args.full, account=args.account,
                                scope=UNRESTRICTED)
    if isinstance(plan, usecases.NeedConfirm):
        return _need_confirm(args.contact, plan)

    # 在飞登记（`purge` 的闸门看得见它）与降级收集都在用例里：这里只打印
    res = usecases.export_now(plan, progress=_progress("  已写入 {} 行…"))
    if res.skipped:
        _note_skipped(res.skipped)
    print(f"完成：本轮 {res.rows} 行；索引总量 {res.counts}")
    _render_degradations(res.degraded)      # 降级走 stderr：成功但有保留（spec §7）
    return 0


def _gone_suffix(hit: dict) -> str:
    """命中行的行尾标注：索引里还留着、微信里已经删了（`source_deleted`，只在为真时有这个键）。"""
    from . import messages
    return f"（{chat_text.SOURCE_DELETED_NOTE}）" if hit.get(messages.SOURCE_DELETED) else ""


def _matched_suffix(hit: dict) -> str:
    """只在引用原文 / 转发子消息里命中时（`matched_in`）：行尾带上命中的那段，正文里没有这个词。"""
    from .appmsg import AUX_LABEL
    where = AUX_LABEL.get(hit.get("matched_in") or "")
    if not where:
        return ""
    text = chat_text.one_line(hit.get("matched_text"))
    return f"（命中{where}：{text[:60]}{'…' if len(text) > 60 else ''}）"


def _render_index_note(account: str | None) -> None:
    """0 命中时说明「为什么空」（索引没建 / 读不出 / 正在导出 / 该账号没导入 / 上次同步不完整）。

    判定与 MCP 同源（`usecases.index_state`）；真没有匹配时什么都不印。走 stderr，stdout 不变。
    命令名是 CLI 专属渲染：用例只给状态，文案里的命令由入口填。"""
    from . import usecases
    note = usecases.index_state(account).note(export="`agent-wechat export`",
                                              tasks="`agent-wechat doctor`")
    if note:
        print(f"提示：{note['hint']}", file=sys.stderr)


def cmd_search(args: argparse.Namespace) -> int:
    from . import usecases
    bounds = usecases.retrieve.LIMIT_HISTORY
    n = usecases.clamp_limit(args.n, bounds)
    probe = 1 if n < bounds[1] else 0        # 多取一条只为知道后面还有没有；到上限就探不了
    res = usecases.search_history(args.query, contact=args.contact, limit=n + probe,
                                  account=args.account, scope=UNRESTRICTED)
    if isinstance(res, usecases.NeedConfirm):
        return _need_confirm(args.contact, res)
    hits = res["hits"][:n]
    print(f"mode={res['mode']} total={len(hits)}")
    for h in hits:
        who = "我" if h["is_self"] else _display_name(h["sender_name"] or h["sender_id"] or "?")
        content = chat_text.one_line(h["content"])
        print(f"  [{h['ts']}] {chat_text.one_line(h['chat_id'])} {who}: {_shorten(content, 120)}"
              f"{_matched_suffix(h)}{_gone_suffix(h)}")
    _render_degradations(res["degraded"])
    if len(res["hits"]) > n:
        print("提示：后面还有，加大 -n 或缩小范围", file=sys.stderr)
    elif not probe and len(hits) == n:
        print(f"提示：-n 最多 {n}，可能还有；缩小范围再查", file=sys.stderr)
    if not hits:
        _render_index_note(args.account)
    return 0


def cmd_vector_build(args: argparse.Namespace) -> int:
    """构建向量索引。故意不解析当前账号：省略 --account 表示「全部账号」，
    与其它子命令（省略即当前登录账号）语义相反，别照抄 resolve_account。"""
    from . import usecases
    # 账号校验（与 MCP build_vector_index 同一份）与在飞登记都在用例里
    res = usecases.build_vectors_now(args.account, args.rebuild,
                                     progress=_progress("  已嵌入 {} 行…"))
    print(f"完成：本轮嵌入 {res['embedded_this_run']} 行，跳过 {res['skipped_this_run']} 行")
    return 0


def cmd_vector_status(args: argparse.Namespace) -> int:
    """向量索引新鲜度：模型、水位线、重嵌队列深度与失败次数，以及每个账号的近似索引（ANN）状态。
    只读，不建库、不加载扩展。"""
    import json

    from . import store, vector
    if not store.index_exists():
        # 只读诊断不许「看一次就建库」（与 `status` 同一条规矩）：没有索引就答零。
        info = {"model": vector.MODEL_ID, "embedded": 0, "skipped": 0,
                "watermark": {}, "pending": 0, "failed": 0, "max_attempts": 0,
                "by_reason": {},    # 键集与 `vector.freshness` 一致：有没有索引，形状不变
                "ann": {"usearch_installed": vector.usearch_installed(),
                        "min_vectors": vector.ANN_MIN_VECTORS, "accounts": {}}}
    else:
        with store.open_readonly() as con:
            try:
                info = vector.freshness(con, args.account)
            except sqlite3.Error as exc:     # `open_readonly` 只翻译连接段；垃圾库在查询段才露馅
                raise store.index_unavailable(exc) from exc
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_retrieve(args: argparse.Namespace) -> int:
    """统一检索（Phase 05）：关键词 / 语义 / RRF 融合，只输出证据片段。"""
    import json

    from . import usecases
    res = usecases.search_messages(args.query, contact=args.contact,
                                   account=args.account, after_ts=args.after,
                                   before_ts=args.before, limit=args.limit,
                                   mode=args.mode)
    if isinstance(res, usecases.NeedConfirm):
        return _need_confirm(args.contact, res)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if not res.get("hits"):
        _render_index_note(args.account)    # stderr：stdout 保持可被脚本直接 json 解析
    return 0


def cmd_context(args: argparse.Namespace) -> int:
    """第二阶段：按 msg_key 取完整原文与同会话上下文。"""
    import json

    from . import usecases
    res = usecases.message_context(args.msg_key, contact=args.contact,
                                   before=args.before, after=args.after,
                                   account=args.account)
    if isinstance(res, usecases.NeedConfirm):
        return _need_confirm(args.contact, res)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_derived(args: argparse.Namespace) -> int:
    import json

    from . import derived, usecases
    if args.derived_cmd == "status":
        res = derived.engine_status()
    elif args.derived_cmd == "ingest":
        res = derived.ingest(args.account, args.chat,
                             kinds=tuple(usecases.split_csv("--kinds", args.kinds) or ("ocr", "asr")),
                             limit=args.limit, force=args.force,
                             allow_all=args.all)
    elif args.derived_cmd == "list":
        res = derived.list_derived(args.account, chat=args.chat, kind=args.kind,
                                   status=args.status, limit=args.limit, scope=UNRESTRICTED)
    elif args.derived_cmd == "search":
        res = derived.search_derived(args.query, account=args.account,
                                     chat_id=args.chat, limit=args.limit,
                                     scope=UNRESTRICTED)
    elif args.derived_cmd == "show":
        res = derived.get_derived(args.derivation_id)
    elif args.derived_cmd == "edit":
        res = derived.edit_derived(args.derivation_id, args.text)
    else:
        res = derived.delete_derived(args.derivation_id, scope=UNRESTRICTED)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_memory(args: argparse.Namespace) -> int:
    import json

    from . import derived
    if args.memory_cmd == "add":
        res = derived.add_claim(args.account, args.text,
                                evidence=[k.strip() for k in args.evidence.split(",") if k.strip()],
                                chat_id=args.chat, note=args.note)
    elif args.memory_cmd == "list":
        res = derived.list_claims(args.account, status=args.status, limit=args.limit)
    elif args.memory_cmd == "show":
        res = derived.get_claim(args.claim_id)
    elif args.memory_cmd == "delete":
        # 与 show / confirm 同一口径：找不到就是错误（exit 1），不回 `{"deleted": false}` + 退 0
        # ——这是硬删除，id 打错时用户必须知道什么都没删。
        if not derived.delete_claim(args.claim_id):
            raise errors.DataNotFound(
                f"找不到主张 {args.claim_id}",
                hint="用 `agent-wechat memory list --account <账号>` 查看现有主张的 id")
        res = {"deleted": True}
    else:
        status = {"confirm": "confirmed", "retract": "retracted",
                  "dispute": "disputed"}[args.memory_cmd]
        res = derived.set_claim_status(args.claim_id, status,
                                       conflicts_with=args.conflicts_with,
                                       note=args.note)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_manual(args: argparse.Namespace) -> int:
    """人工数据（事实记忆、人工编辑 / 删除过的 OCR/ASR 文本、删除墓碑）的本地导出 / 校验 / 恢复。

    这些记录只存在于 index.db，微信源库里没有对应物，`purge --index` / `--all` 会永久删掉它们。
    备份文件 0600、带计数与 sha256，与 index.db 同级敏感；只在用户显式运行本命令时产生。
    """
    from . import retention
    table_labels = {t.name: t.label for t in retention.BACKUP_TABLES}
    if args.manual_cmd == "export":
        rep = retention.export_manual(args.file)
        print(f"已导出：{rep.path}（{rep.size:,} 字节，0600）")
        for name, n in rep.counts.items():
            print(f"  {table_labels[name]:<24} {n:>7,} 条")
        print(f"sha256：{rep.sha256}")
        print("该文件含你编辑过的文本与事实记忆，与 index.db 同级敏感；用完请自行妥善保管或删除。")
        try:
            inside = rep.path.resolve().is_relative_to(private.HOME_DIR.resolve())
        except OSError:
            inside = False
        if inside:
            print("⚠️ 备份落在数据目录内：`purge --all` 会把它连同数据目录一起删掉——"
                  "要长期保留请换到数据目录之外。", file=sys.stderr)
        return 0
    if args.manual_cmd == "verify":
        back = retention.load_backup(args.file)
        print(f"备份有效：{args.file}")
        import datetime as _dt
        made = (_dt.datetime.fromtimestamp(back.created_at).strftime("%Y-%m-%d %H:%M:%S")
                if back.created_at else "未知")
        print(f"  导出时间 {made}，导出时索引 schema v{back.schema_version or '未知'}")
        for name, n in back.counts.items():
            print(f"  {table_labels[name]:<24} {n:>7,} 条")
        print(f"sha256：{back.sha256}（已核对）")
        return 0
    rep = retention.import_manual(args.file)
    print(f"已恢复：{args.file}（sha256 {rep.sha256[:12]}… 已核对；重复导入是安全的）")
    labels = {"inserted": "新写入", "upgraded": "升级（机器识别→人工版本）", "identical": "已存在（相同）",
              "kept_existing": "保留现有（索引里已有不同的人工记录，未覆盖）",
              "skipped_excluded": "未恢复（属于已被 purge --chat 销毁的内容）",
              "skipped_orphan": "未恢复（证据对应的主张既不在备份里也不在索引里）",
              "retracted_for_purge": "证据已被销毁，按 retracted 恢复",
              "legacy_key_unresolved": "旧格式的键在索引里找不到对应消息，暂时用不上"}
    for name, stats in rep.tables.items():
        parts = "，".join(f"{labels[k]} {stats[k]:,}" for k in labels if stats.get(k))
        print(f"  {table_labels[name]:<24} {parts or '无记录'}")
    return 0


def cmd_ui(args: argparse.Namespace) -> int:
    from . import webui
    try:
        webui.serve(args.port, host=args.host, open_browser=args.open)
    except (OverflowError, OSError) as exc:
        # 端口非法（`-1` / `70000` → `OverflowError`）、无权限（<1024 → `PermissionError`）、
        # 已被占用（`OSError`）。三种此前都印整屏 traceback，破坏「项目错误 → 单行中文 +
        # 退出码 1」的约定（MCP 侧无此入口，故只在这里收口）。
        print(f"无法在端口 {args.port} 上启动工作台：{exc}", file=sys.stderr)
        return 1
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    """一次同步：环境检查 → 增量导出（含历史回看）→ 向量脏队列 → 健康快照。"""
    import json

    from . import sync
    res = sync.run_sync(args.account, full=args.full, skip_vector=args.skip_vector)
    if args.json:
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"{res.status}：账号 {res.account or '—'}，本轮写入 {res.exported} 行")
        vec = res.vector or {}
        if vec.get("embedded") is not None:
            print(f"  向量重嵌 {vec.get('embedded', 0)} 条")
        if res.skipped:
            _note_skipped(res.skipped)
        _render_degradations(res.degraded)
        if res.detail:
            print(f"详情：{res.detail}", file=sys.stderr)
        if res.hint:
            print(f"下一步：{res.hint}", file=sys.stderr)
    return 0 if res.ok else 1


def cmd_doctor(args: argparse.Namespace) -> int:
    """只读健康诊断（不建库、不联网）。"""
    import json

    from . import sync
    info = sync.diagnose(args.account)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_schedule(args: argparse.Namespace) -> int:
    """launchd 调度：只生成/安装/移除 plist，**从不调用 launchctl**。"""
    import json

    from . import sync
    if args.schedule_cmd == "print":
        print(sync.launchd_plist(account=args.account,
                                 interval_minutes=args.interval_minutes))
        return 0
    if args.schedule_cmd == "install":
        dest = sync.schedule_install(account=args.account,
                                     interval_minutes=args.interval_minutes)
        print(json.dumps({"installed": str(dest),
                          **sync.schedule_commands(args.account)},
                         ensure_ascii=False, indent=2))
        print("\n默认**未启用**：上面 enable 那条命令需要你自己执行。",
              file=sys.stderr)
        return 0
    removed = sync.schedule_uninstall()
    print(json.dumps({"removed": removed,
                      **sync.schedule_commands(args.account)},
                     ensure_ascii=False, indent=2))
    done = "文件已移除" if removed else "没有找到 plist 文件，什么都没删"
    print(f"\n{done}；若曾启用，请执行上面 disable 那条命令。", file=sys.stderr)
    return 0


def cmd_logs_clean(args: argparse.Namespace) -> int:
    """清理同步日志（默认只预览，加 --yes 才删）。"""
    import json

    from . import sync
    print(json.dumps(sync.clean_logs(yes=args.yes), ensure_ascii=False, indent=2))
    return 0


def cmd_semantic(args: argparse.Namespace) -> int:
    """语义检索。chat_id 原样打印（与 search 子命令一致），展示名只用于 MCP 的返回结构。"""
    from . import usecases, vector
    res = usecases.semantic_search(args.query, contact=args.contact, limit=args.n,
                                   account=args.account, max_distance=args.max_distance,
                                   scope=UNRESTRICTED)
    if isinstance(res, usecases.NeedConfirm):
        return _need_confirm(args.contact, res)
    print(f"mode={res['mode']} total={res['total']}")
    for h in res["hits"]:
        who = "我" if h["is_self"] else _display_name(h["sender"])
        content = chat_text.one_line(h["content"])
        print(f"  [{h['ts']}] {chat_text.one_line(h['chat_id'])} {who}: {_shorten(content, 120)}"
              f"  distance={h['distance']:.4f}{_gone_suffix(h)}")
    _render_degradations(res["degraded"])
    # 「后面还有没有」用例已经多取一条探过（`next_offset`），到 -n 上限时也探得出
    if res.get("next_offset") is not None:
        cap = usecases.LIMIT_SEMANTIC[1]
        advice = (f"-n 最多 {cap}，缩小范围再查" if len(res["hits"]) >= cap
                  else "加大 -n 或缩小范围")
        print(f"提示：后面还有，{advice}", file=sys.stderr)
    if not res["hits"]:
        _render_index_note(args.account)    # 先说「为什么空」，再接下面各条既有提示
    if res.get("hint") == vector.SEMANTIC_CHAT_EMPTY_HINT:
        # 限定会话却一个向量都没有：与「确实没有命中」分开说
        print(f"下一步：{res['hint']}（CLI：`agent-wechat export --contact …` 后"
              "`agent-wechat vector-build`）", file=sys.stderr)
    elif res.get("hint"):        # 候选全在默认距离上限之外
        print(f"提示：{res['hint']}", file=sys.stderr)
    if res.get("capped_hint"):   # 候选到了 sqlite-vec 的上限、过滤后仍不够 -n 条
        print(f"提示：{res['capped_hint']}", file=sys.stderr)
    return 0


def cmd_media_export(args: argparse.Namespace) -> int:
    from . import usecases
    kinds = usecases.split_csv("--kinds", args.kinds) or []
    months = usecases.split_csv("--months", args.months)
    res = usecases.media_export(args.chat, kinds=kinds, months=months,
                                out_dir=args.out, limit=args.limit, force=args.force,
                                account=args.account, with_cdn=args.with_cdn,
                                scope=UNRESTRICTED)
    if isinstance(res, usecases.NeedConfirm):
        return _need_confirm(args.chat, res)
    rep = res.report.to_dict()
    print(f"会话 {res.chat_id}")
    print(f"图片   ok={rep['image']['ok']}  skipped={rep['image']['skipped']}"
          f"  failed={rep['image']['failed']}  missing={rep['image']['missing']}")
    print(f"语音   ok={rep['voice']['ok']}  skipped={rep['voice']['skipped']}"
          f"  failed={rep['voice']['failed']}  raw_only={rep['voice']['raw_only']}"
          f"  decode_failed={rep['voice']['decode_failed']}")
    print(f"视频   ok={rep['video']['ok']}  skipped={rep['video']['skipped']}"
          f"  thumb={rep['video']['thumb']}  missing={rep['video']['missing']}")
    print(f"贴纸   ok={rep['sticker']['ok']}  skipped={rep['sticker']['skipped']}"
          f"  failed={rep['sticker']['failed']}  missing={rep['sticker']['missing']}")
    # remaining 是「未导出」而不是「续跑一定新增 N 个」：被上限挡下的条目里，续跑时
    # 仍会失败的（dat 读不出、blob is None）也计入，故只能说「还有 N 个未导出」。
    left = sum(rep[k]["remaining"] for k in ("image", "voice", "video", "sticker"))
    if rep["truncated"]:
        print(f"（达到 --limit 上限，还有 {left} 个未导出 —— 重跑同一条命令即可继续）")
    print(f"输出目录: {res.out_dir}")
    _render_degradations(res.report.degraded)
    return 0


def cmd_media_rebuild_refs(args: argparse.Namespace) -> int:
    from . import usecases
    degraded: list = []
    n = usecases.media_rebuild_refs(account=args.account,
                                    progress=_progress("  已回填 {} 条媒体引用…"),
                                    on_skipped=_note_skipped, on_degraded=degraded.extend)
    print(f"完成：media_refs 共 {n} 条")
    _render_degradations(degraded)          # stderr：跳过了读不了的分片等（成功但有保留）
    return 0


def cmd_appmsg_rebuild(args: argparse.Namespace) -> int:
    from . import usecases
    degraded: list = []
    res = usecases.appmsg_rebuild_parts(account=args.account,
                                        progress=_progress("  已回填 {} 条 appmsg…"),
                                        on_skipped=_note_skipped, on_degraded=degraded.extend)
    # 两组计数分母不同（见 usecases.appmsg_rebuild_parts 的 docstring）：`parts` 是本轮写入，
    # `resolved` / `unresolved` 是该账号整表。印出来时各自标清，免得被当同一个分母读。
    print(f"完成：本轮写入 msg_parts {res['parts']} 条；"
          f"该账号回指解析 {res['resolved']} / 未解析 {res['unresolved']}；"
          f"拒绝 {res['rejected']}；解不开 {res['malformed']}")
    _render_degradations(degraded)
    return 0


def cmd_extras_rebuild(args: argparse.Namespace) -> int:
    from . import usecases
    degraded: list = []
    res = usecases.msgextra_rebuild(account=args.account,
                                    progress=_progress("  已回填 {} 条位置/名片…"),
                                    on_skipped=_note_skipped, on_degraded=degraded.extend)
    # `empty` **不是** `extras` 的子集（它含被排除清单挡下的行，判据只有一处、在
    # `upsert_extras` 里，见 `msgextra_rebuild` 的 docstring），所以措辞写成并列的两句，
    # **不用「其中」**——那个词会把它读成包含关系。
    print(f"完成：本轮写入 msg_extras {res['extras']} 条；"
          f"扫到的位置/名片里 {res['empty']} 条没有可读字段")
    _render_degradations(degraded)
    return 0


def cmd_media_locate(args: argparse.Namespace) -> int:
    """按消息列出媒体归属。与 MCP get_message_media 同一个用例，只是渲染成人类可读。

    `--out` 只参与 `exported` 的判定（要与导出时用的那个一致）。**不写微信目录、不写
    `--out`、不联网**；但语音本体的判定要解密 `media_*.db`，快照只在 `~/.agent-wechat/tmp/`
    短暂存在（默认是密文，CLI 后端才有明文；用后即焚，见 SECURITY.md §4）。
    """
    from . import usecases
    keys = usecases.split_csv("--keys", args.keys)
    months = usecases.split_csv("--months", args.months)
    res = usecases.message_media(args.chat, keys=keys, months=months, limit=args.limit,
                                 cursor=args.cursor, out_dir=args.out, account=args.account,
                                 scope=UNRESTRICTED)
    if isinstance(res, usecases.NeedConfirm):
        return _need_confirm(args.chat, res)
    print(f"会话 {res.chat_id}    产物根 {res.out_dir}")
    for s in res.states:
        where = s.path or ""
        print(f"  [{s.status:10s}] {s.kind or '-':5s} {s.ts}  {where}")
    if res.unanswered:
        print(f"未答 {len(res.unanswered)} 个 key（不属于该会话、未导出、不在所选月份或已销毁）：")
        for k in res.unanswered:
            print(f"  [unanswered] {k}")
    c = res.counts
    print(f"汇总：exported={c['exported']} exportable={c['exportable']} "
          f"gone={c['gone']} none={c['none']}")
    # 池化的 counts 把本机可得率相差几个数量级的类别加在一起，看起来像「这个会话的媒体
    # 大多没了」；按 kind 拆开才看得出语音几乎全可导出、图片视频几乎全 gone。拆分由用例层
    # 派生（MCP 信封的 by_kind 读的就是同一份），`none` 态没有 kind，只进上面那行汇总。
    # 固定顺序（不是消息顺序）：两次运行、两次导出的输出可直接 diff
    for kind in ("image", "video", "voice", "sticker"):
        bucket = res.by_kind.get(kind)
        if not bucket:
            continue
        stats = " ".join(f"{st}={bucket.get(st, 0)}"
                         for st in ("exported", "exportable", "gone"))
        print(f"  按类型 {kind:5s} {stats}")
    if res.truncated:
        # 没有这行，「就这些」与「我在 --limit 处停了」分不出来：明细与计数只是答完的这些
        more = f"；加 --cursor {res.next_cursor} 续取" if res.next_cursor is not None else ""
        print(f"（达到 --limit 上限，已提前收手；以上计数只是答完的这些{more}）")
    if c["gone"]:
        # 主因先写：微信只为**近期（尚未导出）**的消息保留本体（MCP 工具描述与 TOOLS.md §11
        # 是同一套措辞）。先写次因（「微信已清理本体」）会把用户支去「修复」而不是去导历史。
        print("提示：gone 表示消息引用了媒体但本机找不到——微信只为近期（尚未导出）的消息"
              "保留本体，所以导出更多历史比「修复」有用。")
    if res.by_kind.get("sticker", {}).get("gone"):
        # 贴纸的 gone 与上面那句**不是一回事**（`chat_text.STICKER_GONE` 的注释是本条的
        # 依据）：它取不出来是微信侧存成加密格式、方案未破，与「本机有没有」无关——所以上面
        # 那句「导出更多历史比修复有用」对贴纸是句错话，必须单独说清。主语自己给，不搬
        # `STICKER_GONE`（那个常量是照 `[标签 · 措辞]` 槽位写的，单独用就没有先行词）。
        print("提示：贴纸的 gone 是「取不出来」而不是「本机找不到」——微信把它存成加密格式，"
              "解密方案未破，导出更多历史也拿不出来。")
    _render_degradations(res.degraded)       # stderr：成功但有保留，不污染 stdout（spec §7）
    return 0


def cmd_moments_export(args: argparse.Namespace) -> int:
    """朋友圈导出：默认零网络；--with-media 才下载远程媒体本体。"""
    from . import media, usecases
    months = usecases.split_csv("--months", args.months)
    res = usecases.moments_export(
        args.chat, months=months, with_media=args.with_media,
        limit=args.limit, out_dir=args.out, account=args.account, scope=UNRESTRICTED)
    if isinstance(res, usecases.NeedConfirm):
        return _need_confirm(args.chat, res)
    r = res.report
    print(f"已导出 {r.posts} 条动态（评论 {r.comments} / 点赞 {r.likes}）")
    if r.window:
        # 时间戳 0 = 「没解析出来」（`moments._ts` 的消毒结果），不是 1970 年。照直印
        # `month_of(0)` 会得到「覆盖：1970-01 ~ 1970-01」——一个凭空造出来的日期。
        lo = media.month_of(r.window[0]) if r.window[0] else "?"
        hi = media.month_of(r.window[1]) if r.window[1] else "?"
        print(f"覆盖：{lo} ~ {hi}（本次写进产物的动态；微信本地只缓存一部分，不是完整历史）")
    print(f"媒体：已下载 {r.media_downloaded} / 未下载 {r.media_not_downloaded}"
          f" / 失败 {r.media_failed}")
    print(f"评论表情/图片：已下载 {r.comment_media_downloaded}"
          f" / 未下载 {r.comment_media_not_downloaded} / 失败 {r.comment_media_failed}")
    if r.truncated:
        print(f"注意：触及 --limit，还有 {r.remaining} 条更早的动态没进来", file=sys.stderr)
    _render_degradations(r.degraded)
    print(f"产物：{res.out_dir}/index.html")
    return 0


def cmd_chat_export(args: argparse.Namespace) -> int:
    """会话时间线导出（HTML / Markdown）。产物路径逐条印出来 —— **印的是真正落盘的那些**，
    写失败的不会出现在列表里（`chatview.write` 的口径），故「缺少一行」本身就是信号。"""
    from . import usecases
    months = usecases.split_csv("--months", args.months)
    formats = tuple(usecases.split_csv("--format", args.format) or ())
    res = usecases.chat_export(args.chat, months=months, limit=args.limit,
                               formats=formats, out_dir=args.out, account=args.account,
                               scope=UNRESTRICTED)
    if isinstance(res, usecases.NeedConfirm):
        return _need_confirm(args.chat, res)
    kinds = "  ".join(f"{k}={v}" for k, v in sorted(res.counts.items()))
    print(f"会话 {res.chat_id}   {sum(res.counts.values())} 条   {kinds}")
    if res.truncated:
        # 终端这一行是**补充**，不是唯一出口：**产物顶部也会印**（`chat_html` / `chat_md`
        # 的 `_notice`，spec §4.5 明令「必须印在产物顶部」，`test_truncated_is_printed_at_the_top`
        # 两个模板各有一条）。这里再回一次终端，是因为用户可能只读了 stdout 里的产物路径、
        # 根本没打开产物。
        # **不要反过来读成「只回终端、产物里不印」**——产物里不印才是「用户会以为拿到的
        # 是全部」那个故障；本行的存在理由恰恰是**不要**发生它。（与 media export 同一口径。）
        print("注意：触及 --limit，只导了范围内最近的这些（可能还有更早的没进来）",
              file=sys.stderr)
    if res.unparsed or res.rejected:
        print(f"appmsg：解不开 {res.unparsed} 条，主动拒绝 {res.rejected} 条"
              "（明细见产物顶部）", file=sys.stderr)
    for f in res.files:
        print(f"产物：{f}")
    _render_degradations(res.degraded)
    # `chatview.write` 吞掉单文件的写失败、只回真正落盘的那些：少了哪种由用例算好（`missing`，
    # MCP 共用同一笔账），这里点名并退 1——否则全部写失败也是「零行产物 + exit 0」。
    missing = res.missing
    if missing:
        print(f"没写成：{', '.join(f'index.{m}' for m in missing)}"
              "（磁盘满 / 权限 / 只读挂载？）", file=sys.stderr)
        return 1
    return 0


def cmd_chat_index(args: argparse.Namespace) -> int:
    """列出已导出的会话，写 `{--out}/<账号目录>/index.html`。

    **一个产物都没有时不写空壳页面、也不是错误**：印一句提示、退出码 0 —— 用户只是还没
    导过任何会话。写一张 0 行的页面会把「还没导过」与「索引页坏了」弄得一模一样。
    降级说明这时也要印：旧布局的产物可能还在盘上，不提就像是丢了。
    """
    from . import usecases
    res = usecases.chat_index(out_dir=args.out, account=args.account)
    if res.file is None:
        print("没有已导出的会话；先运行 `chat export`")
    else:
        # 措辞刻意不用「已索引」：`chats` 数的是**磁盘上的产物**（含索引里查不到的那些，
        # 页面那一行自己写着「索引里没有这个会话」）——同一屏两句话的「索引」不能是两个意思。
        print(f"已导出的会话：{res.chats} 个")
        print(f"产物：{res.file}")
    _render_degradations(res.degraded)
    return 0


def _human_size(n: int) -> str:
    """十进制单位。spec §3 的表样就是十进制的：5.30 GB / 12 MB / 182 B。

    **不要用 1024 基底却标 GB**——那会印出 `4.94 GB`，与同屏 help 里的 5.3 GB 打架；
    而 `if i.size` 那种写法会让 182 B 走 MiB 分支印成 `0.0 MiB`，读起来像空文件。
    同一个文件在一次会话里出现三个不同数字，对一个靠数字帮用户判断该不该删的命令是实打实的伤害。

    下面两条规则都是为了「单位与数字相符」：
    · **舍入推进下一档时升档**——999,999 字节按 KB 档格式化是「1000 KB」，用户按单位读会
      以为它比 1 MB 小；999,999,999 印「1000.0 MB」，而真实值差 1 字节就到 1 GB。
    · **整数不印「.0」**——spec §3 的样例是 `12 MB` / `95 MB` / `182 B`，而 `5.30 GB`
      保留两位小数（它不整）。这是唯一能同时命中那五个样例的规则。
    """
    if n < 1000:
        return f"{n} B"
    for div, unit, prec in ((1000, "KB", 0), (1000**2, "MB", 1),
                            (1000**3, "GB", 2), (1000**4, "TB", 2)):
        if n < div * 1000 and round(n / div, prec) < 1000:
            scaled = n / div
            if scaled == int(scaled):
                return f"{int(scaled)} {unit}"
            return f"{scaled:.{prec}f} {unit}"
    return f"{n / 1000**4:.2f} TB"      # ≥999.995 TB：再往上的单位没有实际用途


def _exclusion_count() -> tuple[tuple[int, int] | None, str | None]:
    """排除清单（`exclusions.db`）的（消息条数，会话个数），以及**它到底读没读成**。**绝不抛**。

    返回 `(计数, 读不出来的原因)`，三种组合各有各的含义、**不许合并**（M-6）：
    · `(None, None)` —— 清单文件不在。这是**常态**：`store.connect()` 每次都会把它建出来，
      所以「空清单」与「没清单」对用户是同一件事——没有任何东西失效，不必出声；
    · `((n, m), None)` —— 读到 n 条消息、m 个会话（只记了销毁时刻的会话 n 里没有、m 里有）；
    · `(None, 原因)` —— **判不出来**（损坏 / 权限 / 被占）。它与上面那条正相反：用户此刻
      最需要知道的是「**无法确认排除还在不在生效**」——不说，`--index`/`--all` 两条路都会
      静默给出一个「看起来没问题」的输出。

    **刻意不走 `store.open()`**：那条路会 `private.ensure_home_dirs()` 再把整个索引 schema
    建出来，于是 `purge --index` 刚删掉的 index.db、`purge --all` 刚删掉的整个数据目录都会被
    原样重建——「已删除」当场变成假象，紧接着的 verify 还会把重建出来的 index.db 报成
    「计划内仍未删除」（实测：这两件事都发生了）。

    连接不在这里手搓：`exclusions.standalone()` 做的正是这件事（`:memory:` + 把清单文件
    ATTACH 成 `exclusions`，与生产同一个别名，所以 `exclusions.count` 那句 SQL 原样可用；
    缺失文件给内存空表、不在磁盘上落新文件），另外三处生产调用点是
    `cli._cmd_purge_excluded`（`--excluded`）、`purge.undo_chat`（`--undo`）、
    `usecases.purge_chat_targets`——同一条配方写两遍，迟早会漂成两种。
    （`purge.plan_chat` **不**在其中：它走 `purge._open_index()`，即 `store.open()`。）

    **「文件不在」仍先判一次**：`standalone()` 对缺失文件给的是空表，读出来是 0 条，于是
    `(None, None)` 会塌进 `((0, 0), None)`。两者在 `--index` 那条路上**不同义**——执行末尾
    「排除清单保留：N 条」判的是 `ex_count is not None`，把哨兵丢了就会对着一份不存在的
    清单说「保留 0 条、重建索引后仍生效」。
    """
    from . import exclusions, store, strictfs
    try:
        if not strictfs.exists(exclusions.path_for(store.DB_PATH)):   # 哨兵：缺失不是 0 条（见 docstring 末段）
            return None, None
        with exclusions.standalone(store.DB_PATH, readonly=True) as con:
            return (exclusions.count(con), exclusions.count_chats(con)), None
    except Exception as exc:
        return None, str(exc)   # 读不出来要报出来，但这句提示不该把销毁本身弄成失败


def _note_exclusion_unreadable(ex_error: str) -> None:
    """「排除清单读不出来」那**一句**（M-6）——计划表与 `--yes` 两条路共用。

    **读不出来与「没有清单」含义正相反**，所以只此一句、且必须单独说：后者是「没有任何
    东西失效」（`store.connect()` 每次都会把清单建出来，空清单是常态），前者是**无法确认
    排除还在不在生效**——它若失效，被删内容下次导出就会回来。合并或静默都会把用户此刻最
    需要知道的那件事丢掉。走 stderr：与 `_note_skipped` / `_render_degradations` 同一条
    「成功但有保留」的出口。
    """
    print(f"⚠️ 排除清单读不出来（{ex_error}）——无法确认它是否还在生效；"
          "它若失效，被删内容下次导出就会回来。", file=sys.stderr)


def cmd_purge(args: argparse.Namespace) -> int:
    """销毁本地产物。**默认 dry-run**：不带 --yes 只打印计划，一个字节不删。

    --all 的语义是「整个 HOME_DIR」（超集），不是具名范围的并集——这样才扫得掉
    `decrypt --out` 落在 HOME_DIR 下的散落明文（SECURITY.md §1 标为极高敏感）。
    """
    # 两个轴各自分派：`--excluded` 是一次全局查询、`--chat` 是「删哪个会话」，两者都不碰
    # 产物范围那份计划（`purge.plan()` 会枚举 HOME_DIR，而它们一个字节都不删）。
    # 分派放在 `from . import purge` 之前只是因为它用不上 purge——**不是**为了省冷启动：
    # `main()` 的 purge 校验分支早就 `from . import purge as _purge` 过了，purge→vector→
    # sqlite_vec 那条链在这个入口无论如何都已经拉起。
    if args.excluded:
        return _cmd_purge_excluded()

    from . import purge

    if args.chat:
        return _cmd_purge_chat(args)

    # 同样从产物表演绎，不手写第二份名单；`--<scope>` 这个约定由 tests/test_cli.py 的
    # test_every_named_scope_has_a_working_flag 逐条钉住。
    scopes = frozenset(s for s in (a.scope for a in purge.artifacts())
                       if s and getattr(args, s))
    plan = purge.plan(scopes, all_=args.all)

    # 排除清单的规模必须在**渲染与删除之前**取：`--all` 会把它连文件一起删掉（它已是产物
    # 之一），删完再读只剩 0 或「没有」——而这两处提示说的都是「失去了多少」（spec §4.1③）。
    # 提前到渲染前是因为 dry-run 也要印它：那是用户**唯一**能先看到后果的地方。
    ex_count = ex_error = None
    if args.index or args.all:
        ex_count, ex_error = _exclusion_count()

    if not args.yes:
        _render_plan(plan, ex_count, ex_error)
        return 0

    if plan.manual is not None:
        # 直接 `--yes`（没先看预览）也必须当场看见：这是数据销毁，会丢哪些人工记录、各多少条
        # （读不出来的印「未知」）。只提示、不拦：`--yes` 就是用户的明确授权；本命令既不替用户备份、
        # 也不留副本（备份只有用户显式运行 `manual export` 才产生）。
        from . import retention
        for line in retention.loss_lines(plan.manual):
            print(line, file=sys.stderr)
    if plan.gone is not None:
        # `--parts` / `--extras` 同理：直接 `--yes` 也要当场看见哪些消息重扫读不回来（只提示、不拦）。
        from . import retention
        for line in retention.source_gone_lines(plan.gone):
            print(line, file=sys.stderr)
    if ex_error is not None:
        # 必须印在**删除之前**：`--all` 正要把这份清单连文件一起清掉，那之后再说
        # 「读不出来」就分不清是哪种了（为什么单独一句见 `_note_exclusion_unreadable`）。
        _note_exclusion_unreadable(ex_error)

    report = purge.execute(plan)
    print(f"已删除 {len(report.removed)} 项，释放 {_human_size(report.freed)}。")
    if report.home_removed:
        # 这行是「目录本身也没了」的唯一出口：removed 数的是 HOME_DIR 的顶层条目，目录自身
        # 不在其中，空目录的 --all 会印「已删除 0 项，释放 0 B」；残留核查那边也只按路径判
        # 存活（`✅ 计划内路径已清空` 对「目录还在」与「目录没了」是同一句话）。
        print(f"数据目录本身已一并删除：{private.HOME_DIR.resolve()}")
    for p, err in report.failed:
        print(f"  ⚠️ 未能删除 {p}：{err}", file=sys.stderr)
    if plan.manual is not None:
        # 删后一句：index.db 真没了才说「已永久删除」（删失败时它还在，说「已删」就是假话）；
        # 数量是删前那份盘点，不是删后重读。
        from . import destroy, retention, store
        try:
            gone = not destroy.name_there(store.DB_PATH)
        except OSError:
            gone = False
        if gone and (note := retention.destroyed_summary(plan.manual)):
            print(note)
    if args.index or args.all:
        # 这两条是刻意响亮的：排除清单要么活过索引重建（--index），要么随全清一起没
        # ——后者意味着被删内容下次导出会回来，用户必须当场知道（spec §4.1③）。
        from . import exclusions as _ex
        from . import strictfs
        if args.all:
            # 两个前提，缺一个这句话就是假的：
            # · 条数不为 0——`store.connect()` 每次都会把清单文件建出来，所以「空清单」是
            #   常态（每个用过本工具的用户都有它），那时没有任何东西失效；
            # · 它**真的**没了——部分失败时清单可能活着，那时说「已随之删除」也是假话
            #   （它活着的话下面的残留核查会点名它）。
            # 计数只能是删之前那份，见 ex_count。
            # 父目录不可搜索时问不出在不在，就当它还在：状态提示绝不能把销毁本身弄成失败。
            try:
                gone = not strictfs.exists(_ex.path())
            except OSError:
                gone = False
            if ex_count and ex_count[1] and gone:
                print(f"排除清单已随之删除：{ex_count[0]} 条、{ex_count[1]} 个会话的排除失效，"
                      "被删内容下次导出会回来。")
            elif gone and ex_error is not None:
                # 清单真没了，而条数读不出来（上面那句 ⚠️ 已说过原因）。这一句说**结果**：
                # 条数缺了，但「它没了 ⇒ 被删内容会回来」这条后果照样成立，不能因为数不出
                # 条数就不说（M-6）。
                print("排除清单已随之删除（条数读不出来）——被删内容下次导出会回来。")
        elif ex_count is not None:
            print(f"排除清单保留：{ex_count[0]} 条、{ex_count[1]} 个会话（exclusions.db），"
                  "重建索引后仍生效。")
    # EA-029：退出码**读核查**，与会话轴（`_cmd_purge_chat` 的
    # `1 if report.failed or res.not_removed else 0`）同一条规则。此前只读 `report.failed`，
    # 于是「报告说删了 0 项、核查印 ❌、退出码 0」可以在同一份输出里并存——脚本只看退出码
    # 就会把一次什么都没删的销毁读成完成（spec §6 那张表要求「部分失败 → 1」）。
    # `--parts` 的 ANN 核查只查本次受影响的账号，不把别的账号的旧残留误报进来
    if any(i.artifact.kind == "table" and i.artifact.scope == "parts" for i in plan.items):
        res = purge.verify(plan, parts_accounts=report.parts_accounts)
    else:
        res = purge.verify(plan)
    _render_residue(res)
    return 1 if (report.failed or res.not_removed or res.rows_left) else 0


def _render_plan(plan: purge.PurgePlan, ex_count: tuple[int, int] | None,
                 ex_error: str | None) -> None:
    # ex_count / ex_error **必须由调用方给**（不给默认值）：它们为空时下面①那句会静默不印
    # ——spec §4.1③ 要求计划表把「不可重建：N 条、M 个会话的排除随之失效」印出来，而这条表是用户
    # 据以说 --yes 的唯一依据。一个能省掉参数的默认值，就是让那句在该印的时候消失的入口。
    print("将删除：")
    # 绝对目标必须先印：下面每行的路径都可能与用户以为的那个目录无关（AGENT_WECHAT_HOME
    # 被设成相对路径时全都相对当前工作目录；空值回落默认目录，见 private.HOME_DIR / EA-003），
    # 而「将删除：」这四个字是这张表唯一的上下文。
    print(f"目标目录：{private.HOME_DIR.resolve()}")
    for i in plan.items:
        # 目录现在也有整树体积（_item 走 destroy.tree_size），不再印「—」——那张表是用户据以说
        # --yes 的唯一依据，而「—」让最大的一项（media/，10 GB）看起来无事发生。
        size = _human_size(i.size) if i.exists else "—"
        if i.artifact.kind == "table" and i.exists:
            # 表产物（`--parts`）按行删、库文件留着：字节数说不清删掉多少，印行数
            size = f"{i.rows or 0:,} 行"
        mark = "" if i.exists else "（不存在）"
        # scope 为 None = 有拥有者但没有 CLI 开关（models/、tasks.json），只随 --all 一起删。
        # 印「all」与下面 loose 行第一列同形：那一列的含义本来就是「按哪个范围删得掉它」。
        print(f"  {i.artifact.scope or 'all':<7} {i.artifact.path}  {size:>10}  "
              f"{'敏感' if i.artifact.sensitive else '否':<4} {i.artifact.rebuild}{mark}")
    if any(i.artifact.scope in ("media", "moments") for i in plan.items):
        # 这两个范围一直是整棵树、跨所有账号删（产物按账号分目录后也一样）：表里只有一行路径，
        # 看不出会连别的账号和旧布局（归属不明）的产物一起删，要明说。
        print("  范围：全部账号（含旧布局产物）")
    for e in plan.loose:
        # 走到这里的一定是**没有拥有者**的条目：有拥有者的（含没有开关的 models/、
        # tasks.json）都被 plan() 排进了 items。所以敏感度写「未知」而不是留空——这张表里
        # 空着读起来是「已检查过、不要紧」，而真实含义是「没人认识它」，两者正相反。
        # 体积由 purge 侧算（目录走整树，见 _loose_entry）：CLI 不再自己量一遍，那是第二份来源。
        print(f"  {'all':<7} {e.path}  {_human_size(e.size):>10}  "
              f"{'未知':<4} 不属于任何已知产物")
    for q in plan.leftovers:
        print(f"  {'all':<7} {q}  {'—':>10}  {'敏感':<4} 上次 --all 中途被打断留下的改名目录")
    # 排除清单是**删了就不可重建**的独立文件，spec §4.1③ 要求计划表为它单列一句
    # （`index.db` 里不可重建的人工记录见下面的 `plan.manual`）。
    # 判据是 `Artifact.unrebuildable`——「不可重建」这条事实的结构化出处
    # （`purge.known_artifacts` 声明它），不是这里的文案、也不是按路径现推：文案是本函数
    # 渲染出来的东西，拿它当判据等于自己给自己出题。含不含天然分开了两条路：`--all`
    # 会清掉它、`--index` 不会（清单必须活过索引重建）。
    if any(i.artifact.unrebuildable for i in plan.items):
        if ex_error is not None:
            # 读不出来**不能**说成「0 条」——那是「一条都没被挡」的意思，与事实相反，而
            # 用户正是据这句话判断重导会不会把已删内容带回来（M-6）。
            _note_exclusion_unreadable(ex_error)
        elif ex_count and ex_count[1]:
            print(f"  不可重建：{ex_count[0]:,} 条、{ex_count[1]:,} 个会话的排除随之失效，"
                  "被删内容下次导出会回来")
        # 一个会话都没有或清单不在：不印。`store.connect()` 每次都会把清单文件建出来，空清单是
        # 常态（`cmd_purge` 的 --all 分支在删除后记着同一笔账）——「0 条失效」是噪音。
    if plan.manual is not None:
        # `--index` / `--all` 会删 index.db：这不是「重建索引」，而是销毁其中不可重建的人工记录。
        # 数量来自 `plan.manual`（与 `--yes` 执行用的是同一份计划）；读不出来的项印「未知」。
        from . import retention
        print()
        for line in retention.loss_lines(plan.manual):
            print(line)
        print("  三种行为的区别：")
        for line in retention.behavior_lines():
            print(line)
    if plan.gone is not None:
        from . import retention
        lines = retention.source_gone_lines(plan.gone)
        if lines:
            print()
            for line in lines:
                print(line)
    print("\n未删除任何文件。加 --yes 执行。")


def _tm_excluded_line(raw: str) -> str:
    """`tmutil isexcluded` 的原文 → **判定句**（EA-032）。

    这两格是残留核查里**唯一**直指「外置面 / 可恢复面」的字段，而 `[Included]` 与
    `[Excluded]` 对用户是同一类中性词——前者的意思是「删除前的明文可能还在备份里」。
    判定成文在这里（渲染层），`ResidueReport` 的字段语义不动。

    **认不出的形态一律原样印**：`_tmutil` 的「无法判定（…）」与「无输出」说的是「判不出来」，
    与「没有」正相反（见 `_tmutil` 的 docstring），不许被判定句吞掉。
    """
    if "[Included]" in raw:
        return f"⚠️ 数据目录在 Time Machine 范围内——删除前的明文可能还在备份里（{raw}）"
    if "[Excluded]" in raw:
        return f"已排除（{raw}）"
    return raw


def _snapshots_line(raw: str) -> str:
    """`tmutil listlocalsnapshots` 的原文 → **判定句**（EA-032）。

    **没有快照时它也会印一行表头**（`Snapshots for disk /:`），所以「非空」不是判据——
    要数的是 `com.apple.TimeMachine.*.local` 那几行。
    """
    snaps = [ln.strip() for ln in raw.splitlines()
             if ln.strip().startswith("com.apple.TimeMachine")]
    if snaps:
        return (f"⚠️ 存在 {len(snaps)} 个本地快照——它们可能含删除前的数据，"
                f"销毁不是不可逆")
    if raw.startswith("无法判定") or raw.startswith("无输出"):
        return raw
    return f"无（{raw.strip()}）" if raw.strip() else "无"


def _render_residue(rep: purge.ResidueReport) -> None:
    print("\n残留核查：")
    for p in rep.not_removed:
        print(f"  ❌ 计划内仍未删除：{p}")
    for desc in rep.rows_left:
        print(f"  ❌ 计划内仍未删除：{desc}")
    for p in rep.kept:
        print(f"  · 按范围保留 / 散落：{p}")
    for name, pids in rep.held.items():
        print(f"  ⚠️ {name} 仍被 pid {','.join(map(str, pids))} 持有"
              f"（空间要等该进程退出才释放）")
    for x in rep.tmp_leaks:
        print(f"  ⚠️ $TMPDIR 遗留：{x}")
    print(f"  Time Machine 排除：{_tm_excluded_line(rep.tm_excluded)}")
    print(f"  本地快照：{_snapshots_line(rep.snapshots)}")
    if not (rep.not_removed or rep.rows_left or rep.kept or rep.held or rep.tmp_leaks):
        print("  ✅ 计划内路径已清空，未发现残留")


def _render_degradations(degraded: Iterable[usecases.Degradation | dict | str]) -> None:
    """降级说明走 stderr：成功但有保留，不该污染 stdout（spec §7）。

    三种形状都要收：`recent` 给 `usecases.Degradation`（dataclass；只有 `drift=True`
    （缺省）才追加「结构不符」诊断——EA-095：非漂移成因不许印成漂移），search/semantic 给随信封走的 dict（`{"capability", "effect"}`，与 MCP 同一
    形状——它刻意不带表名，用户不需要知道），media 给 media.py 就地写好的整句 str
    （能力级降级的成文权在 core：无 ffmpeg、密钥不可用这些原因只有它自己知道）。
    """
    for d in degraded:
        if isinstance(d, dict):
            print(f"⚠️  {d['effect']}", file=sys.stderr)
        elif isinstance(d, str):
            print(f"⚠️  {d}", file=sys.stderr)
        else:
            suffix = f"（{d.db} 的 {d.table} 结构不符）" if getattr(d, "drift", True) else ""
            print(f"⚠️  {d.effect}{suffix}", file=sys.stderr)


# ---------- `purge --chat` / `--undo` / `--excluded` ----------

def _chat_export_dirs(plan: purge.ChatPlan) -> dict:
    """导出物目录 → (体积, 计划时是否存在)，**按目录去重**。

    导出物目录是账号级的（`media/<账号目录>/<md5>/`），各账号各一个；按目录去重只是兜底
    （同一账号的同一目录若被两条 entry 指到，逐条累加会算两遍——这一行是用户据以判断
    「删了能省多少」的唯一来源）。去重口径与核查侧的 `ChatResidue.export_dirs` 一致。
    """
    seen: dict = {}
    for e in plan.entries:
        seen.setdefault(e.export_dir, (e.export_size, e.export_exists))
    return seen


def _render_account_scope(accounts: list[str], other: tuple[str, ...], all_accounts: bool) -> None:
    """账号范围（01-C）：用户必须当场看见「这次动的是哪几个账号」，范围之外还有谁。"""
    if all_accounts:
        print(f"账号范围：**全部账号**（--all-accounts，{len(accounts)} 个：{'、'.join(accounts)}）")
    else:
        print(f"账号范围：仅 {'、'.join(accounts)}（--account 或当前登录账号）")
    if other:
        print(f"⚠️ 该会话在另外 {len(other)} 个账号里也有数据，**不在本次范围内、一个字节不动**："
              f"{'、'.join(other)}；要一并销毁请加 --all-accounts。")


def _render_chat_plan(plan: purge.ChatPlan, query: str, *, all_accounts: bool = False) -> None:
    from . import chat_copies, exclusions
    # 第一行印**解析真身**：这个项目栽过一次（61% 的会话按真名解析会静默落到裸 id），而销毁
    # 不可逆——用户必须当场看见删的是谁，且一个会话名可能对应多个账号的同一份副本。
    print(f"将删除（会话：{query} → {plan.entries[0].chat_id}）：")
    _render_account_scope([e.account for e in plan.entries], plan.other_accounts, all_accounts)
    for e in plan.entries:
        # 账号为空串 = 索引里没有任何账号有这个会话（`purge_chat_targets` 的「空集也回一条」，
        # 为的是这条会话的导出物仍进计划）。此时没有账号块可印，但下面的导出物那一行照常
        # ——它只取决于 chat_md5、与账号无关，而它恰恰是这一趟唯一要删的东西。
        if e.account:
            print(f"  账号 {e.account}")
            for key, (label, note) in chat_copies.LABELS.items():
                n = e.counts.get(key, 0)
                print(f"    {label:<12} {n:>7,} 条"
                      f"{'    ' + note if note and n else ''}")
            if e.destroyed_at is not None:
                print(f"    上次销毁于 {exclusions.when_text(e.destroyed_at)}")
                if e.older > 0:
                    print(f"    ⚠️ 索引里有 {e.older:,} 条消息早于那一刻：没删干净、又导回来了，"
                          "或是升级到 0.8.0 之前补同步进来的")
    for d, (size, exists) in _chat_export_dirs(plan).items():
        # 体积为 0 或「不存在」时印 —（与 _render_plan 同款）：0 B 会被读成「空目录」，
        # 而这里的事实是「这个目录根本不在」。
        print(f"  导出物  {d}   {_human_size(size) if exists else '—':>10}   "
              f"解密后的图/视频/语音，及可直接打开的 chat/index.html"
              f"{'' if exists else '（不存在）'}")
    for page in plan.index_pages:
        print(f"  总目录页  {page}   列着该会话，"
              + ("**是符号链接，不会删除**（删名字不删内容）——请自行处理"
                 if os.path.islink(page)
                 else "一并删除（重跑 `agent-wechat chat index` 即重建，不含已删会话）"))
    for d in plan.other_namespace_dirs:
        # 账号已不在微信目录、索引里也没有它：账号名无从得知，只知道目录；--all-accounts 授权后一并删除
        print(f"  其他账号目录  {d}   账号已不在本机微信目录与索引里（只剩磁盘上的导出物），"
              "--all-accounts 已授权，一并删除")
    legacy = [*plan.legacy_dirs, *([plan.legacy_index_page] if plan.legacy_index_page else [])]
    for d in legacy:
        # 旧布局（`media/<md5>/`）归属不明：只有跨账号授权才删，否则明说「没动」。
        print(f"  旧布局  {d}   归属账号不明（旧版按会话 md5 共享），"
              + ("--all-accounts 已授权，一并删除" if plan.cross_account
                 else "**不在本次范围内，不会删除**；确认只属于本次账号后可手工处理，"
                      "或加 --all-accounts 一并销毁"))
    planned = sum(e.tombstone for e in plan.entries)
    print(f"  随后永久排除：登记 {planned:,} 条消息，并记下销毁时刻。这个会话在那之前的消息都不再导入"
          "（包括还没导出过、还没同步到本机的），之后的新消息照常进索引")
    # 这段警告不是客套：`moments/` 是一份 HTML 装所有人，没有按会话切分的目录结构，删掉
    # 会话后那个人的动态与互动仍可能躺在里面——不说清楚，用户会以为清干净了（spec §3.1）。
    print("\n⚠️ 不在本范围内：朋友圈导出（moments/<账号目录>/ 是一份 HTML 装该账号所有人，不按会话分目录）"
          "——\n   那个人的动态与互动**仍可能留在其中**。")
    # 这一句是 spec §5.3 点名要求写进计划表的（原文：「另一侧无法阻止，所以计划表要写明：
    # 执行期间正在跑的导出任务会因写锁而失败」）。它说的是**本命令对别人做了什么**：
    # 计划与安全检查先只读完成，随后每条待删记录开始写墓碑之前才 `BEGIN IMMEDIATE` 取写锁
    # （SQLite 同时只允许一个写者），于是正在跑的 export 的下一批写入会等满 Python sqlite3
    # 的默认 timeout=5 秒，然后抛 `database is locked`。
    # 不查 tasks 注册表做提前拦截：它只覆盖本工具登记过的任务，而这里防的是**文件被持有**
    # 本身（非本工具进程也算）。唯一诚实的做法就是把它印在用户据以说 --yes 的那张表上。
    print("⚠️ 执行期间正在跑的导出任务会因写锁而失败——本命令在每条待删记录开始写墓碑之前"
          "取写锁，\n   同一时刻只有一个写者（计划与安全检查是只读的，先于写锁完成）；"
          "等导出跑完再执行，或让它下一轮重试。")
    print("删的是本工具的副本，不是微信里的记录（微信容器恒只读）。")


def _render_chat_reports(reports: tuple[purge.ChatReport, ...]) -> None:
    """执行结果**逐条**打出来：哪个账号删掉了哪些行、墓碑新写了多少、导出物删没删掉。"""
    from . import chat_copies
    print("\n已执行：")
    for r in reports:
        if r.account:      # 空串 = 索引侧无事可做（同 _render_chat_plan），不印空的账号块
            print(f"  账号 {r.account}")
            for key, (label, _) in chat_copies.LABELS.items():
                print(f"    {label:<12} {r.deleted.get(key, 0):>7,} 行已删除")
        # tombstone 是**本次真正新写进去的**条数（重跑同一个会话时为 0，幂等，spec §5.7）：
        # 「该会话当前被挡住多少条」是核查那一侧的事，这里混着说会让重跑看起来像又挡了一批。
        print(f"    本次新写入排除：{r.tombstone:,} 条")
        # 这一行是「删了但没删掉」的**唯一**出口（文件系统上看不出别的东西）：不说出来，
        # 报告就只剩一片 ✅，而东西还在。退出码也读它（见 _cmd_purge_chat）。
        print("    导出物已删除" if r.export_removed
              else "    ❌ 导出物未能删除（那个名字还在磁盘上）")


def _render_chat_residue(res: purge.ChatResidue) -> str:
    """核查结果的文案（展示归入口层：此前是 `ChatResidue.render()`，住在 core 里）。"""
    from . import exclusions
    lines = [f"  ❌ 计划内仍未删除：{x}" for x in res.leftover]
    lines += [f"  ❌ 导出目录仍在：{d}" for d in res.export_dirs]
    lines += [f"  ℹ️ 旧布局目录未动（归属不明，不在本次范围内）：{d}" for d in res.legacy_untouched]
    if res.tombstone_written < res.tombstone_expected:
        lines.append(
            f"  ❌ 不可逆性未建立：排除清单只有 {res.tombstone_written} 条，"
            f"本次应写 {res.tombstone_expected} 条——**被删内容下次导出会回来**")
    elif res.destroyed_at is None:
        lines.append("  ❌ 不可逆性未建立：没有记下销毁时刻——**被删内容下次导出会回来**")
    else:
        lines.append(f"  ✅ 排除清单：{res.tombstone_written} 条，销毁时刻 "
                     f"{exclusions.when_text(res.destroyed_at)}（不可逆性已建立）："
                     "那之前的消息不会再被导入，之后的新消息照常进来")
    return "\n".join(lines)


def _cmd_purge_excluded() -> int:
    """列出排除清单（按账号与会话分组：条数与销毁时刻）。**不打印会话名**——那要查索引，而这条命令可能在
    `purge --index` 之后跑、索引已经不在了（spec §3）。"""
    from . import exclusions, purge, store
    purge._check_home_is_sane(private.HOME_DIR)
    ex_path = exclusions.path_for(store.DB_PATH)
    verdict = private.container_verdict(ex_path)
    if verdict is True:
        raise errors.PurgeRefused(
            f"拒绝读取落在微信容器（或其上级目录）的排除清单：{ex_path}",
            hint="检查数据目录下的 exclusions.db 是否是指向微信容器的符号链接")
    if verdict is None:
        raise errors.PurgeRefused(
            f"无法确认排除清单是否落在微信容器内，拒绝读取：{ex_path}",
            hint="请先修正父目录权限后重试")
    try:
        with exclusions.standalone(store.DB_PATH, readonly=True) as con:
            rows = exclusions.by_chat(con)
            total, chats = exclusions.count(con), exclusions.count_chats(con)
    except (sqlite3.Error, OSError, errors.AgentWeChatError) as exc:
        # 读不出来**不能**报「0 条」：那是「一条都没被挡」的意思，与事实相反，而用户正是
        # 据这句话判断重导会不会把已删内容带回来。
        # Task 6：`exclusions.standalone()` 现在自己把读失败收成项目异常，故一并接住——
        # 否则这句用户唯一能读懂的话会被通用处理器的文案顶掉。
        raise errors.PurgeRefused(
            f"排除清单读不出来：{exc}",
            hint=f"检查 {exclusions.path()} 是否可读、是否损坏"
        ) from exc
    print(f"排除清单（{exclusions.path().resolve()}）：{total:,} 条，{chats:,} 个会话")
    for acct, md5, n, when in rows:
        print(f"  {acct}  {md5}  {n:,} 条  销毁于 {exclusions.when_text(when)}")
    return 0


def _cmd_purge_chat(args: argparse.Namespace) -> int:
    from . import exclusions, purge, store, usecases
    targets = usecases.purge_chat_targets(args.chat, account=args.account,
                                          all_accounts=args.all_accounts)
    if isinstance(targets, usecases.NeedConfirm):
        return _need_confirm(args.chat, targets)
    if not targets:
        # 契约：`purge_chat_targets` 对「索引里一条消息都没有」的会话也会回**一条**目标
        # （被选账号总在）。走到这里说明那条契约破了。
        # **不许退回「stderr 一句 + 退 0」**——那正是本轮修掉的缺陷形态：索引已重建、
        # `media/<md5>/` 还在盘上时，命令报「没有可删的东西」，而解密出的图/语音/HTML
        # 原封不动，还没有一个字说破。
        raise errors.PurgeRefused(
            f"解析不出会话「{args.chat}」的销毁目标",
            hint="索引与排除清单里都没有它——这不是预期形态，请报告这个形状")
    if args.undo:
        return _cmd_purge_chat_undo(targets, yes=args.yes, all_accounts=args.all_accounts)
    if not store.index_exists():
        # 索引库不在（`purge --index` 之后）+ 有墓碑 → targets 是「只剩墓碑」的那些账号。
        # 删除这条路会让 `execute_chat` 的 `store.open()` 把刚删掉的索引连 schema 建回来；
        # 而活消息一条都没有，本来就没有东西可删——说清楚，别默默重建。判定、清痕迹与核查
        # 在用例（`purge_chat_without_index`），这里只渲染与给退出码。
        res = usecases.purge_chat_without_index(targets, apply=args.yes,
                                                cross_account=args.all_accounts)
        done = args.yes and not res.blocked
        if res.destroyed_at is not None:
            tail = (f"；{'已记下销毁时刻' if done else '上次销毁于'} {exclusions.when_text(res.destroyed_at)}，"
                    "那之前的消息不会再被导入（要解除请加 --undo）。")
        elif res.no_home:
            tail = (("。没有建立排除" if done else "；加 --yes 也不会建立排除")
                    + "：数据目录还不存在，先运行一次 `agent-wechat bootstrap`。")
        elif res.left or res.unknown:
            tail = "。"                       # 导出物还在，`--yes` 会被挡住：不说它会记下什么
        else:
            tail = "；加 --yes 会记下销毁时刻，这个会话在那之前的消息不再导入。"
        print(f"索引库不在（{store.DB_PATH}）——没有活消息可删{tail}", file=sys.stderr)
        # **导出物与索引库无关**：它落在 `media/<会话md5>/` 下，索引库不在并不会让它消失。
        # 不说这句，用户会把「没有活消息可删」读成「这个会话在本工具里什么都不剩了」（M-3）。
        if res.legacy:
            print("旧布局目录（归属不明，不在本次范围内，未动）："
                  + "、".join(str(p) for p in res.legacy)
                  + "；确认后手工处理，或加 --all-accounts 一并纳入。", file=sys.stderr)
        if res.left:
            dirs = "、".join(str(p) for p in res.left)
            print(f"该会话的导出物仍在盘上：{dirs}——索引库不在，本命令不会动它；"
                  "要删它得先重跑 export 把索引建回来，或手工删除。", file=sys.stderr)
        if res.unknown:
            print(f"判不出导出物还在不在：{'、'.join(res.unknown)}", file=sys.stderr)
        if res.blocked:
            # `--yes` 要的是「删掉」，解密出的导出物原封不动时退 0 就是「stderr 一句 + 退 0」
            # 的缺陷形态（EA-029：部分失败退 1）。
            raise errors.PurgeRefused(
                "未删除任何文件：该会话的导出物还在盘上（或判不出来，见上）",
                hint=("先重跑 export 把索引建回来再 purge --chat，或手工删除那个目录" if res.left
                      else "按上面说的处理好，再重跑同一条命令"))
        if res.residue:
            print("核查：仍有指名该会话的痕迹：" + "；".join(res.residue), file=sys.stderr)
        return 0 if res.ok else 1
    plan = purge.plan_chat(targets, cross_account=args.all_accounts)
    _render_chat_plan(plan, args.chat, all_accounts=args.all_accounts)
    if not args.yes:
        print("\n未删除任何文件。加 --yes 执行。")
        return 0
    with purge.chat_claim() as own:
        reports = purge.execute_chat(plan, own_task=own)
        _render_chat_reports(reports)
        # 汇总。导出物**按目录去重**（见 _chat_export_dirs），且只数真删掉的那些——失败的那些
        # 仍占着磁盘，算进「已释放」就是谎报。索引那句必须点明文件不会变小（spec §5.7）：
        # vec0 只在整块清空时才回收空间，要真回收得 `purge --index` 或重跑 export。
        freed = {e.export_dir: e.export_size
                 for e, r in zip(plan.entries, reports) if r.export_removed}
        print(f"\n导出物 {_human_size(sum(freed.values()))} 已释放；"
              f"索引内 {sum(sum(r.deleted.values()) for r in reports):,} 行已删除"
              "（**索引文件不会因此变小**，要回收空间得 purge --index 或重跑 export）")
        res = purge.verify_chat(plan)
    print("\n核查：")
    print(_render_chat_residue(res))
    # 判据从「报告」与「核查」两侧各取一份。**今天前两项与后两项互为冗余**（实测：摘掉
    # `not res.export_still_there` 没有任何测试会红），不是四条独立判据——别按「四处缺一不可」
    # 记账。两份都留着是因为它们回答的是不同的问题：`export_removed` 是「这一条报了什么」，
    # `export_still_there` 是「核查看见了什么」，而 memo ③ 要的是「报告说没删掉 ⇒ 不许退 0」
    # 这条通道独立存在（它的判据是注入式的那条测试）。
    ok = (all(r.export_removed for r in reports) and res.tombstone_ok
          and not res.leftover and not res.export_still_there)
    return 0 if ok else 1


def _cmd_purge_chat_undo(targets: list[dict], *, yes: bool, all_accounts: bool = False) -> int:
    """撤销：从排除清单里移出该会话。**只删墓碑，不立刻恢复数据**——这句话必须印在输出里。

    没有它，`--undo` 会被读成「恢复」：用户撤销后当下看不到消息回来，会以为工具坏了
    （而它按设计工作：撤销只是放开拦截，spec §5.6）。恢复取决于水位线：`purge --chat`
    删掉了该会话的水位线与回看游标；若 purge 后没有新同步重新建立水位线，下一次普通 export
    会从 0 重扫该会话并带回旧消息；若水位线已被新同步建立，则旧消息要靠历史回看或
    `export --full` 才能回来。

    业务规则（逐账号数、逐账号删、commit）在 core 的 `purge.undo_chat`：它此前整个住在这里，
    而 plan/execute/verify 都由 `purge` 拥有——同一族的第四件事放在入口层，别的入口就复用它
    不到，且撤销是**唯一会写排除清单**的动作，更该与清单的读写端（`exclusions`）挨着。
    本函数只剩渲染与退出码。
    """
    from . import exclusions, purge
    per = purge.undo_chat(targets, apply=yes)
    n = sum(e.count for e in per)
    # 撤销的账号范围与销毁同一口径（同一个 `purge_chat_targets`）：只解除被选账号的墓碑
    _render_account_scope([e.account for e in per if e.account],
                          tuple(targets[0].get("other_accounts", ())) if targets else (),
                          all_accounts)
    if all(e.destroyed_at is None for e in per):
        print("没有可解除的排除：这个会话没有被销毁过（或已经解除）。")
        return 0
    print(f"将解除排除：{n} 条消息")
    for e in per:
        if e.account:      # 空串 = 索引里没有它、清单里也没有（同 _render_chat_plan）
            print(f"  {e.account}  {e.chat_md5}  {e.count} 条"
                  + ("" if e.destroyed_at is None
                     else f"  销毁于 {exclusions.when_text(e.destroyed_at)}"))
    print("⚠️ 这**不会**立刻把数据找回来——它只解除拦截。purge 删掉了该会话的水位线："
          "若之后没再同步过，下一次普通 `export` 会从 0 重扫该会话并带回旧消息；"
          "若 purge 后已同步新消息重建了水位线，旧消息要靠历史回看逐步回来，"
          "或重跑 `export --full`（那时它们不再被排除）。")
    if not yes:
        print("\n未做任何改动。加 --yes 执行。")
        return 0
    print(f"已解除 {n} 条排除，销毁时刻也已撤掉。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """全部子命令的参数声明（只声明，不解析、不分发）。`main` 解析并分发；
    `tests/test_cli_doc.py` 的默认值快照也读这一份。"""
    p = argparse.ArgumentParser(prog="agent-wechat",
                                description="macOS 微信聊天记录读取 + MCP Server（仅限本人已登录账号）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("status", help="查看登录态/账号/密钥缓存")
    sp.add_argument("--verify-keys", action="store_true", help="对每个库做 HMAC 校验（较慢）")
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("bootstrap", help="[需 sudo] 一次性引导：lldb 捕获 passphrase")
    sp.add_argument("--timeout", type=int, default=bootstrap.DEFAULT_TIMEOUT)
    sp.set_defaults(fn=cmd_bootstrap)

    sp = sub.add_parser("decrypt", help="解密指定库（调试用）")
    sp.add_argument("db", help="相对 db_storage 的路径，如 session/session.db")
    sp.add_argument("--out", help="输出路径（相对路径存于 ~/.agent-wechat/ 下；绝对路径按原样写入）；文件权限 0600；省略则做 quick_check")
    sp.add_argument("--account", help="目标账号目录名；省略用当前登录账号")
    sp.set_defaults(fn=cmd_decrypt)

    sp = sub.add_parser("inspect", help="解密并 dump 表结构（schema 探测）")
    sp.add_argument("db", help="相对 db_storage 的路径")
    sp.add_argument("--sample", type=_non_negative_int, default=2, help="每表样本行数（≥0，默认 2）")
    sp.add_argument("--account", help="目标账号目录名；省略用当前登录账号")
    sp.set_defaults(fn=cmd_inspect)

    sp = sub.add_parser("contacts", help="搜索联系人（解析口述名字）")
    sp.add_argument("query", nargs="?", default="")
    sp.add_argument("--account")
    sp.set_defaults(fn=cmd_contacts)

    sp = sub.add_parser("recent", help="读取某会话最近 N 条（实时解密）")
    sp.add_argument("contact")
    sp.add_argument("-n", type=int, default=50, help="返回条数（1-500，默认 50）")
    sp.add_argument("--account")
    sp.set_defaults(fn=cmd_recent)

    sp = sub.add_parser("export", help="全量/增量导出到本地检索库")
    sp.add_argument("--contact", help="仅导出该会话；省略则全量")
    sp.add_argument("--full", action="store_true", help="忽略水位线全量重扫")
    sp.add_argument("--account")
    sp.set_defaults(fn=cmd_export)

    sp = sub.add_parser("search", help="在本地检索库中全文检索")
    sp.add_argument("query")
    sp.add_argument("--contact")
    sp.add_argument("-n", type=int, default=20)
    sp.add_argument("--account")
    sp.set_defaults(fn=cmd_search)

    sp = sub.add_parser("vector-build", help="构建向量语义索引（本地嵌入，长任务）")
    sp.add_argument("--rebuild", action="store_true", help="先清空索引再全量重建")
    sp.add_argument("--account", help="仅索引该账号；省略则索引全部账号")
    sp.set_defaults(fn=cmd_vector_build)

    sp = sub.add_parser("vector-status", help="向量索引新鲜度：水位线 / 重嵌队列 / 失败次数 / 近似索引状态")
    sp.add_argument("--account", help="只看该账号；省略则全部账号")
    sp.set_defaults(fn=cmd_vector_status)

    sp = sub.add_parser("retrieve", help="统一检索：keyword / semantic / hybrid（只给片段）")
    sp.add_argument("query")
    sp.add_argument("--contact", help="限定会话（username 或展示名）")
    sp.add_argument("--after", type=int, default=None, help="起始 unix 秒（含）")
    sp.add_argument("--before", type=int, default=None, help="结束 unix 秒（不含）")
    sp.add_argument("--limit", type=int, default=20, help="返回条数（1-100）")
    sp.add_argument("--mode", default="hybrid", choices=RETRIEVAL_MODES)
    sp.add_argument("--account")
    sp.set_defaults(fn=cmd_retrieve)

    sp = sub.add_parser("context", help="按 msg_key 读取完整原文与同会话上下文")
    sp.add_argument("msg_key")
    sp.add_argument("--contact", help="校验 msg_key 属于该会话")
    sp.add_argument("--before", type=int, default=2, help="向前取几条（0-10）")
    sp.add_argument("--after", type=int, default=2, help="向后取几条（0-10）")
    sp.add_argument("--account")
    sp.set_defaults(fn=cmd_context)

    # Phase 06：本地多模态派生文本（离线引擎，不下载、不联网）
    sp = sub.add_parser("derived", help="本地 OCR/ASR 派生文本（查看/纠正/删除）")
    dsub = sp.add_subparsers(dest="derived_cmd", required=True)
    d = dsub.add_parser("ingest", help="对已导出的本机媒体跑本地识别")
    d.add_argument("--account", required=True)
    d.add_argument("--chat")
    d.add_argument("--kinds", default="ocr,asr")
    d.add_argument("--limit", type=int, default=50)
    d.add_argument("--force", action="store_true",
                   help="重新识别未编辑过的行（edited 永不覆盖）")
    d.add_argument("--all", action="store_true",
                   help="不限定会话（默认必须给 --chat，避免遍历全部联系人）")
    d.set_defaults(fn=cmd_derived)
    d = dsub.add_parser("status", help="本机 OCR/ASR 引擎可用性")
    d.set_defaults(fn=cmd_derived)
    d = dsub.add_parser("list", help="列派生文本")
    d.add_argument("--account", required=True)
    d.add_argument("--chat")
    d.add_argument("--kind", choices=("ocr", "asr"))
    d.add_argument("--status", choices=("auto", "edited", "deleted"))
    d.add_argument("--limit", type=int, default=100)
    d.set_defaults(fn=cmd_derived)
    d = dsub.add_parser("search", help="在派生文本里检索")
    d.add_argument("query")
    d.add_argument("--account", required=True)
    d.add_argument("--chat")
    d.add_argument("--limit", type=int, default=20)
    d.set_defaults(fn=cmd_derived)
    d = dsub.add_parser("show", help="看单条派生文本（引擎/来源/质量）")
    d.add_argument("derivation_id")
    d.set_defaults(fn=cmd_derived)
    d = dsub.add_parser("edit", help="纠正派生文本")
    d.add_argument("derivation_id")
    d.add_argument("--text", required=True)
    d.set_defaults(fn=cmd_derived)
    d = dsub.add_parser("delete", help="删除派生文本（留墓碑，重扫不复活）")
    d.add_argument("derivation_id")
    d.set_defaults(fn=cmd_derived)

    sp = sub.add_parser("memory", help="可核查的事实记忆（候选/确认/撤回/争议）")
    msub = sp.add_subparsers(dest="memory_cmd", required=True)
    m = msub.add_parser("add", help="新增候选主张（不会自动确认）")
    m.add_argument("--account", required=True)
    m.add_argument("--text", required=True)
    m.add_argument("--evidence", required=True, help="逗号分隔的 msg_key（≥1）")
    m.add_argument("--chat")
    m.add_argument("--note")
    m.set_defaults(fn=cmd_memory)
    for name in ("confirm", "retract", "dispute"):
        m = msub.add_parser(name, help={"confirm": "确认", "retract": "撤回",
                                        "dispute": "标记争议"}[name])
        m.add_argument("claim_id")
        m.add_argument("--conflicts-with")
        m.add_argument("--note")
        m.set_defaults(fn=cmd_memory)
    m = msub.add_parser("list", help="列主张")
    m.add_argument("--account", required=True)
    m.add_argument("--status", choices=("candidate", "confirmed", "retracted", "disputed"))
    m.add_argument("--limit", type=int, default=50)
    m.set_defaults(fn=cmd_memory)
    m = msub.add_parser("show", help="看单条主张与证据")
    m.add_argument("claim_id")
    m.set_defaults(fn=cmd_memory)
    m = msub.add_parser("delete", help="硬删除主张与证据")
    m.add_argument("claim_id")
    m.set_defaults(fn=cmd_memory)

    sp = sub.add_parser("manual", help="人工数据（事实记忆 / 编辑过的 OCR·ASR 文本 / 删除墓碑）的本地导出、校验与恢复")
    msp = sp.add_subparsers(dest="manual_cmd", required=True)
    one = msp.add_parser("export", help="导出到本地文件（0600，带计数与 sha256；不覆盖已有文件）")
    one.add_argument("file", help="目标文件路径（建议放在数据目录之外）")
    one.set_defaults(fn=cmd_manual)
    one = msp.add_parser("verify", help="只校验备份文件（格式 / 计数 / sha256），不碰索引")
    one.add_argument("file")
    one.set_defaults(fn=cmd_manual)
    one = msp.add_parser("import", help="把备份恢复进索引（幂等；不覆盖已有人工记录；尊重排除清单）")
    one.add_argument("file")
    one.set_defaults(fn=cmd_manual)

    sp = sub.add_parser("ui", help="本地只读工作台（仅 loopback，默认关闭）")
    sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--host", default="127.0.0.1", help="监听地址：127.0.0.1 或 ::1（只收 loopback）")
    sp.add_argument("--open", action="store_true", help="启动后打开浏览器")
    sp.set_defaults(fn=cmd_ui)

    sp = sub.add_parser("sync", help="一次同步：环境检查→增量导出（含回看）→向量脏队列")
    sp.add_argument("--account", help="只同步该账号；省略则同步当前登录账号")
    sp.add_argument("--full", action="store_true", help="忽略水位线全量重扫（分钟级）")
    sp.add_argument("--skip-vector", action="store_true", help="跳过向量阶段（只同步消息）")
    sp.add_argument("--json", action="store_true", help="输出 JSON（供 launchd/脚本使用）")
    sp.set_defaults(fn=cmd_sync)

    sp = sub.add_parser("doctor", help="只读健康诊断：索引版本/FTS/水位线/脏队列/权限/磁盘")
    sp.add_argument("--account", help="只看该账号的同步终态与脏队列")
    sp.set_defaults(fn=cmd_doctor)

    sp = sub.add_parser("schedule", help="launchd 调度：生成/安装/移除 plist（默认不启用）")
    ssp = sp.add_subparsers(dest="schedule_cmd", required=True)
    for name, helptext in (("print", "打印 plist（不落盘）"),
                           ("install", "写入 ~/Library/LaunchAgents（不加载）"),
                           ("uninstall", "移除 plist（不停止已加载的服务）")):
        one = ssp.add_parser(name, help=helptext)
        one.add_argument("--account")
        one.add_argument("--interval-minutes", type=int, default=360,
                         help="StartInterval 分钟数（默认 360，最小 5）")
        one.set_defaults(fn=cmd_schedule, schedule_cmd=name)

    sp = sub.add_parser("logs", help="同步日志清理")
    lsp = sp.add_subparsers(dest="logs_cmd", required=True)
    one = lsp.add_parser("clean", help="删除 sync.log 与 launchd 的 out/err 日志（默认预览，加 --yes 才删）")
    one.add_argument("--yes", action="store_true")
    one.set_defaults(fn=cmd_logs_clean)

    sp = sub.add_parser("semantic", help="语义检索（需先 vector-build）")
    sp.add_argument("query")
    sp.add_argument("--contact", help="仅检索该会话（username 或展示名）")
    sp.add_argument("-n", type=int, default=10)
    sp.add_argument("--account")
    sp.add_argument("--max-distance", type=float,
                    help="cosine 距离上限（0–2），更远的命中不输出；默认 0.45，传 2 不过滤")
    sp.set_defaults(fn=cmd_semantic)

    sp = sub.add_parser("purge", help="销毁本地产物（默认 dry-run，加 --yes 才真删）")
    sp.add_argument("--keys", action="store_true", help="密钥缓存 passphrase.json")
    sp.add_argument("--index", action="store_true",
                    help="本地检索库 index.db（含向量索引）。**数据销毁**：会连同人工编辑的 OCR/ASR 文本、"
                         "事实记忆等不可重建的记录一起删，先 `manual export` 备份；预览会列出数量")
    sp.add_argument("--parts", action="store_true",
                    help="index.db 里的 appmsg 原始 XML（msg_parts 表，按行删；`appmsg rebuild` 可重建）")
    sp.add_argument("--extras", action="store_true",
                    help="index.db 里的位置 / 名片载荷（msg_extras 表，按行删；`extras rebuild` 可重建）")
    sp.add_argument("--media", action="store_true",
                    help="媒体与聊天导出（HOME_DIR/media：解密后的图片/视频/语音，及 HTML/MD）；整棵树、全部账号，含旧布局")
    sp.add_argument("--moments", action="store_true",
                    help="朋友圈导出（HOME_DIR/moments）；整棵树、全部账号，含旧布局")
    sp.add_argument("--tmp", action="store_true", help="解密临时目录")
    sp.add_argument("--all", action="store_true",
                    help="整个 ~/.agent-wechat（含 models/ 与散落文件；全部账号，含旧布局），与具名范围互斥")
    sp.add_argument("--chat", metavar="会话",
                    help="按会话销毁（username 或展示名），这一刻之前的消息也不再导入；与具名范围互斥")
    sp.add_argument("--undo", action="store_true",
                    help="从排除清单里移出该会话（**不立刻恢复数据**；之后普通 export 通常可重扫回来，视水位线而定）")
    sp.add_argument("--excluded", action="store_true", help="列出排除清单：每个销毁过的会话有多少条、何时销毁")
    sp.add_argument("--account", help="与 --chat 同用：解析会话名的账号，**也是清理范围**——只清这个账号"
                                      "（省略＝当前登录的那个）")
    sp.add_argument("--all-accounts", action="store_true",
                    help="与 --chat 同用：跨账号清理——当前账号，加上索引 / 排除清单里持有该会话的全部账号，"
                         "连同旧布局（归属不明）的导出目录；缺省只清一个账号")
    sp.add_argument("--yes", action="store_true", help="真正执行删除")
    sp.set_defaults(fn=cmd_purge)

    sp = sub.add_parser("media", help="媒体导出（图片/语音/视频）")
    media_sub = sp.add_subparsers(dest="media_cmd", required=True)
    msp = media_sub.add_parser("export", help="导出某会话的媒体到本地目录")
    msp.add_argument("--chat", required=True, help="会话（名字或 username）")
    msp.add_argument("--kinds", default="image,voice,video",
                     help="逗号分隔：image,voice,video,sticker"
                          "（默认前三项；sticker 需配 --with-cdn 才取得到本体）")
    msp.add_argument("--months", default=None, help="逗号分隔的 YYYY-MM（默认不限）")
    msp.add_argument("--out", default=None, help="输出根（默认 ~/.agent-wechat/media/）；产物写在其下的 acct-<账号哈希>/ 里")
    msp.add_argument("--limit", type=int, default=2000, help="本次最多新增文件数（已存在的不计）")
    msp.add_argument("--force", action="store_true",
                     help="忽略已存在的产物，全部重做（默认跳过）")
    msp.add_argument("--with-cdn", action="store_true",
                     help="贴纸改从微信 CDN 取件（**默认关**：不加则一次网络请求都不发）。"
                          "**会把 filekey 以明文 http 发往腾讯 CDN**，见 SECURITY.md")
    msp.add_argument("--account")
    msp.set_defaults(fn=cmd_media_export)
    msp = media_sub.add_parser("locate", help="按消息列出媒体归属（不写微信目录、不写 --out、不联网）")
    msp.add_argument("--chat", required=True, help="会话（名字或 username）")
    msp.add_argument("--keys", default=None, help="逗号分隔的 msg_key（默认整个会话）")
    msp.add_argument("--months", default=None, help="逗号分隔的 YYYY-MM")
    msp.add_argument("--out", default=None, help="产物根（默认 ~/.agent-wechat/media/）；只读其下该账号的 acct-<账号哈希>/")
    msp.add_argument("--limit", type=int, default=200, help="最多回答几条（1-500）")
    msp.add_argument("--cursor", default=None,
                     help="翻页游标（上一页末尾提示的那一串，原样传入）")
    msp.add_argument("--account")
    msp.set_defaults(fn=cmd_media_locate)
    msp = media_sub.add_parser("rebuild-refs", help="全量重扫微信库回填 media_refs 索引")
    msp.add_argument("--account")
    msp.set_defaults(fn=cmd_media_rebuild_refs)

    sp = sub.add_parser("moments", help="朋友圈读取与导出")
    msp = sp.add_subparsers(dest="moments_cmd", required=True)
    esp = msp.add_parser("export", help="导出朋友圈为 HTML 时间线")
    esp.add_argument("--chat", help="按作者筛选（名字或 wxid；省略=不限作者，含自己的动态）")
    esp.add_argument("--months", help="逗号分隔的 YYYY-MM，限定月份")
    esp.add_argument("--with-media", action="store_true",
                     help="联网下载远程媒体本体（默认关闭，不联网；开启后本机媒体总量约 1.5 GiB，"
                          "其中本期新增约 0.62 GiB）")
    esp.add_argument("--out", help="输出根（默认 $AGENT_WECHAT_HOME/moments）；页面与媒体写在其下的 acct-<账号哈希>/ 里")
    esp.add_argument("--limit", type=int, default=2000, help="最多导出动态数（下界 1，无上界）")
    esp.add_argument("--account", help="账号目录名")
    esp.set_defaults(fn=cmd_moments_export)

    sp = sub.add_parser("chat", help="会话时间线导出（HTML / Markdown）")
    csp = sp.add_subparsers(dest="chat_cmd", required=True)
    esp = csp.add_parser("export", help="把某会话导成可读时间线（含媒体与引用）")
    esp.add_argument("--chat", required=True, help="会话（名字或 username）")
    esp.add_argument("--months", default=None, help="逗号分隔的 YYYY-MM（默认不限）")
    esp.add_argument("--limit", type=int, default=500,
                     help="最多导出范围内最近 N 条（默认 500）")
    esp.add_argument("--format", default="html,md", help="逗号分隔，html / md（默认两者）")
    # --out 必须与 media export 同根：产物在 {--out}/{ns}/{chat_md5}/chat/ 下，媒体以相对路径
    # 引用它**同级**的既有媒体树（{--out}/{ns}/{chat_md5}/image|voice|video/…，ns = acct-<账号哈希>）。
    esp.add_argument("--out", default=None,
                     help="输出根（默认 $AGENT_WECHAT_HOME/media，与 media export 同根）；产物写在其下的 acct-<账号哈希>/ 里")
    esp.add_argument("--account")
    esp.set_defaults(fn=cmd_chat_export)

    isp = csp.add_parser("index", help="列出已导出的会话，生成总目录页 {--out}/<账号目录>/index.html")
    # 与 `chat export` 同根：索引页链到的是**同一个 --out** 下的会话产物。
    isp.add_argument("--out", default=None,
                     help="输出根（默认 $AGENT_WECHAT_HOME/media，与 chat/media export 同根）；总目录页写在其下的 acct-<账号哈希>/ 里")
    isp.add_argument("--account")
    isp.set_defaults(fn=cmd_chat_index)

    sp = sub.add_parser("appmsg", help="appmsg 原始载荷（引用/链接/文件/转账…）")
    asp = sp.add_subparsers(dest="appmsg_cmd", required=True)
    rsp = asp.add_parser("rebuild", help="全量重扫微信库回填 msg_parts")
    rsp.add_argument("--account", default=None)
    rsp.set_defaults(fn=cmd_appmsg_rebuild)

    sp = sub.add_parser("extras", help="位置（48）/ 名片（42）的原始载荷")
    esp = sp.add_subparsers(dest="extras_cmd", required=True)
    xsp = esp.add_parser("rebuild", help="全量重扫微信库回填 msg_extras")
    xsp.add_argument("--account", default=None)
    xsp.set_defaults(fn=cmd_extras_rebuild)
    return p


def _check_purge_args(p: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """`purge` 的参数组合闸：违例一律 `p.error`（退 2）。"""
    # 名单**从产物表演绎**，不再手写第二遍：这里原是一份三元素的手写清单，加上
    # --media / --moments 之后它会判「没指定范围」——参数明明给了却报用法错。
    # 「范围名」在本模块此前有三处枚举（purge 那张表、cmd_purge 的 scopes 元组、这里），
    # 三份要手工同步的东西就是漂移的温床；现在只剩那张表一处。
    from . import purge as _purge
    names = list(dict.fromkeys(a.scope for a in _purge.artifacts() if a.scope))
    flags = " / ".join(f"--{s}" for s in names)
    named = any(getattr(args, s) for s in names)     # 开关缺失就是 AttributeError，响亮
    # 三条轴各自独立：`--excluded` 是全局查询、`--chat` 问「删哪个会话」、具名范围与
    # `--all` 问「删哪一类文件」。混着给一律退 2——`purge --chat X --media` 若被接受，
    # 用户以为只删了那个会话，实际把整棵 media/ 清空了（不可逆）。
    if args.account and not args.chat:
        p.error("--account 只与 --chat 同用（用来解析会话名并限定清理的账号），"
                "具名范围 / --all / --excluded 均作用于整个数据目录")
    if args.all_accounts and not args.chat:
        p.error("--all-accounts 只与 --chat 同用（跨账号清理某个会话）；"
                "具名范围 / --all 本来就覆盖全部账号")
    if args.excluded:
        # `--yes` 也是「其它 flag」（spec §3 的字面要求：与其它 flag 同给时退 2）：
        # 这条命令一次查询、什么都不改，带 `--yes` 只说明用户以为它会动手——那种误解
        # 必须当场停住，而不是安静地忽略一个「执行」开关（M-2）。
        if args.chat or args.undo or named or args.all or args.yes:
            p.error("--excluded 是全局查询，不能与其它参数同用")
    elif args.undo and not args.chat:
        # `--undo` 只对会话有意义。少了这一条，`purge --undo --media --yes` 会被当成
        # 一条普通的范围删除跑掉——`--undo` 毫无效果，而整棵 media/ 没了（不可逆）。
        p.error("--undo 只与 --chat 同用：它问的是「解除哪个会话的排除」，不是「删哪一类文件」")
    elif args.chat:
        if named or args.all:
            p.error("--chat 与具名范围/--all 互斥：它问的是「删哪个会话」，不是「删哪一类文件」")
    elif args.all and named:
        p.error(f"--all 不能与具名范围同时使用：{flags}")
    elif not args.all and not named:
        p.error(f"必须指定至少一个范围：{flags} / --all")


def _drop_closed_streams() -> bool:
    """读端已关的标准流改指 devnull（缓冲里剩的内容解释器退出时还会再写一次）。
    返回有没有这样的流。"""
    closed = False
    for stream in (sys.stdout, sys.stderr):
        if stream is None:      # 启动时就关着（`>&-`）：print 对它是空操作
            continue
        try:
            stream.flush()
        except OSError:
            os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())
            closed = True
    return closed


def main(argv: list[str] | None = None) -> None:
    p = build_parser()
    args = p.parse_args(argv)
    # 范围类参数给了**空串 / 全空白**一律退 2：它们在下游多处被 `if x:` 当成「没给」，于是
    # `export --contact ""` 扩大成全部会话、`purge --chat "" --media` 扩大成清空整棵 media/、
    # `vector-build --account ""` 扩大成全部账号。「不限」只能靠省略参数（或文档化的 `--all`）。
    for name in _SCOPE_ARGS:
        value = getattr(args, name, None)
        if isinstance(value, str) and not value.strip():
            p.error(f"--{name} 不能为空（不需要时省略该参数）")
    if args.cmd == "purge":
        _check_purge_args(p, args)
    try:
        # 非 UTF-8 的 argv 经 surrogateescape 变成孤立代理字符：在进任何命令之前一处拦下，
        # 免得它在 sqlite 绑定 / 打印处抛裸 UnicodeEncodeError（一整屏 traceback）
        errors.refuse_unencodable(vars(args))
        code = args.fn(args)
        if sys.stdout is not None:      # 启动时就关着（`>&-`）时是 None
            sys.stdout.flush()  # 在这里冲刷：读端已关时由下面接住，而不是解释器退出时抛
    except BrokenPipeError:     # `… | head` 读够就走：安静退出（141 = 128 + SIGPIPE）
        with contextlib.suppress(OSError):
            print()             # 大块输出失败后缓冲已空，光冲刷验不出读端关没关
        if not _drop_closed_streams():
            raise               # 自己的输出好好的：断的是别处的管道或套接字，照实报
        code = 141
    except KeyboardInterrupt:   # 长任务的收尾（在飞登记等）由各自的 finally 做
        _drop_closed_streams()  # Ctrl-C 同时发给整条管道，下游多半已经走了
        print("已中断", file=sys.stderr)
        code = 130
    except errors.ContactNotFound as exc:
        # 入口专属后缀：CLI 用户该用 `contacts`，而不是 MCP 的工具名 list_contacts
        # （USAGE.md §9「输出约定与错误提示」文档化的就是这一条）。
        print(f"{errors.redact(str(exc))}，请用 contacts 查询", file=sys.stderr)
        code = 1
    except errors.AgentWeChatError as exc:
        # 项目错误 → 单行中文（含 hint）打到 stderr，退出码 1。argparse 自己的
        # SystemExit(2) 在 parse_args 处先抛出，不经过这里，故参数错仍是 2。
        # EA-096：core 的 hint 只给中立动作；入口专属的命令名在此按**异常类型**追加
        # （与 ContactNotFound 的后缀同一处约定），保证印出来的命令在本入口可直接执行。
        text = errors.to_text(exc)
        if isinstance(exc, errors.IndexMissing):    # 锁/损坏不追加：那会诱导再起一个写入者
            text += "（CLI：`agent-wechat export`）"
        elif isinstance(exc, errors.VectorIndexEmpty):
            text += "（CLI：`agent-wechat vector-build`）"
        print(text, file=sys.stderr)
        code = 1
    raise SystemExit(code)
