"""本地多模态派生文本与事实记忆（Phase 06）。

**只处理本机已有媒体、只调用本机引擎**：OCR 用 `tesseract`，ASR 用 `whisper-cli` +
用户自己准备的本地模型。**不下载模型、不联网、不上传任何图片/语音/文字**。
引擎缺失时明确报 `engine_unavailable`，不静默跳过、不伪装成功。

派生文本写 `derived_text`（按 `msg_key` 关联），**绝不覆盖 `messages.content`**。
用户在第二阶段看到的是原始消息；`derived_text` 只是可搜索的旁证。

删除语义：`delete` 清空正文并留 `derived_tombstone`；重扫遇到墓碑直接跳过——派生数据
不会因重扫复活。`purge --chat` 会连同派生文本、墓碑、事实证据一起删除，见 `store.delete_chat`。

事实记忆**不做自动抽取**：主张必须由调用方（Agent/用户）显式提交，初始状态恒为
`candidate`；只有用户能把它变成 `confirmed`。这样「模型候选」「用户确认」
「已撤回/有争议」三者在数据上真的分得开，而不是靠提示词约定。
"""
from __future__ import annotations

import contextlib
import os
from typing import Iterator
import pathlib
import shutil
import sqlite3
import subprocess
import time
import uuid

from . import (chat_copies, errors, exclusions, media, messages, private, readable, search, store,
               tasks)
from .scope import UNRESTRICTED, ReadScope, or_env

MAX_FILE_BYTES = 20 * 1024 * 1024
MIN_FREE_BYTES = 50 * 1024 * 1024
MAX_AUDIO_SECONDS = 600
MAX_BATCH = 50
ENGINE_TIMEOUT = 60
LOCK_NAME = "derived.lock"
KINDS = ("ocr", "asr")
# `derived_text.status` 的取值：这张表的写入（本模块）、备份校验与清单（`retention`）共用，
# 不各写一份裸字符串。`auto` 是机器识别的，`edited` / `deleted` 是人工的（纠正 / 删除）。
STATUS_AUTO, STATUS_EDITED, STATUS_DELETED = "auto", "edited", "deleted"
DERIVED_STATUSES = (STATUS_AUTO, STATUS_EDITED, STATUS_DELETED)
CLAIM_STATUSES = ("candidate", "confirmed", store.CLAIM_RETRACTED, "disputed")

# msg_type ↔ 派生种类 ↔ 媒体种类：**只有这一份映射**（矩阵/教程/离线路径都引用它）。
_KIND_BY_TYPE = {messages.TYPE_IMAGE: "ocr", messages.TYPE_VOICE: "asr"}
_MEDIA_KIND = {"ocr": "image", "asr": "voice"}

# 允许的状态迁移：candidate（模型/Agent 提出）→ 用户确认/撤回/标记争议；
# 撤回后用户可再次确认；争议最终要落到确认或撤回。任何状态都可以留在原状态。
_TRANSITIONS = {
    "candidate": {"confirmed", "retracted", "disputed"},
    "confirmed": {"retracted", "disputed"},
    "retracted": {"confirmed", "disputed"},
    "disputed": {"confirmed", "retracted"},
}

class TesseractOcr:
    """本机 `tesseract`。语言包按 `--list-langs` 实际有的选，不假设中文可用。"""

    name = "tesseract"

    def __init__(self) -> None:
        self._langs: str | None = None

    def available(self) -> bool:
        return shutil.which("tesseract") is not None

    def version(self) -> str | None:
        return _first_line(["tesseract", "--version"])

    def languages(self) -> str:
        if self._langs is None:
            out = _run(["tesseract", "--list-langs"])
            names = {line.strip() for line in (out or "").splitlines()[1:]}
            self._langs = "chi_sim+eng" if "chi_sim" in names else "eng"
        return self._langs

    def extract(self, path: pathlib.Path) -> tuple[str | None, float | None]:
        """TSV 输出同时给文字与逐词置信度；quality 是均值（0–1），没有词时为 None。"""
        out = _run(["tesseract", str(path), "stdout", "-l", self.languages(),
                    "tsv"])       # tesseract 的 TSV 是 configfile 参数，不是 --tsv
        if out is None:
            return None, None
        words: list[str] = []
        confs: list[float] = []
        for line in out.splitlines()[1:]:
            cols = line.split("\t")
            if len(cols) < 12:
                continue
            word = cols[11].strip()
            try:
                conf = float(cols[10])
            except ValueError:
                continue
            if word and conf >= 0:
                words.append(word)
                confs.append(conf)
        quality = round(sum(confs) / len(confs) / 100.0, 4) if confs else None
        return " ".join(words).strip(), quality


class WhisperCliAsr:
    """本机 `whisper-cli`（whisper.cpp）。**模型必须由用户事先放在本地**。"""

    name = "whisper-cli"

    def __init__(self, model: pathlib.Path | None = None) -> None:
        self.model = model or _default_whisper_model()

    def available(self) -> bool:
        return (shutil.which("whisper-cli") is not None
                and self.model is not None and os.path.exists(self.model))

    def version(self) -> str | None:
        return _first_line(["whisper-cli", "--help"])

    def extract(self, path: pathlib.Path) -> tuple[str | None, float | None]:
        out = _run(["whisper-cli", "-m", str(self.model), "-f", str(path),
                    "-l", "zh", "-nt"])
        if out is None:
            return None, None
        # whisper-cli 在没有语音时会打印 `[BLANK_AUDIO]` 之类的标记，保留原样。
        return out.strip(), None


def _first_line(argv: list[str]) -> str | None:
    try:
        res = subprocess.run(argv, capture_output=True, text=True, timeout=5,
                             check=False)
    except (OSError, UnicodeDecodeError, subprocess.SubprocessError):
        return None
    line = (res.stdout or res.stderr or "").strip().splitlines()
    return line[0].strip() if line else None


def _run(argv: list[str]) -> str | None:
    try:
        res = subprocess.run(argv, capture_output=True, text=True,
                             timeout=ENGINE_TIMEOUT, check=True)
        return res.stdout
    except (OSError, UnicodeDecodeError, subprocess.SubprocessError):
        return None


def _default_whisper_model() -> pathlib.Path | None:
    env = os.environ.get("AGENT_WECHAT_WHISPER_MODEL")
    if env:
        return pathlib.Path(env)
    for cand in ((private.home_path("models") / "ggml-base.bin",)
                 + private.whisper_model_candidates()):
        if os.path.exists(cand):
            return cand
    return None


def default_ocr() -> TesseractOcr:
    return TesseractOcr()


def default_asr() -> WhisperCliAsr:
    return WhisperCliAsr()


@contextlib.contextmanager
def _lock() -> Iterator[None]:
    private.ensure_home_dirs()
    with private.file_lock(
            private.home_path(LOCK_NAME), what="派生锁",
            unavailable=lambda exc: errors.HomeUnavailable(
                f"无法建立派生锁：{exc}", hint="检查 AGENT_WECHAT_HOME 的权限"),
            busy=lambda: errors.DerivedBusy("另一个派生任务正在运行", hint="等它结束再试")):
        yield


_UNWRITTEN = "派生数据写不进去"      # 写入失败的文案开头（事务体与提交段同一句）


def _commit(con: sqlite3.Connection) -> None:
    """提交派生/记忆写入；把裸 sqlite 错误翻成项目异常（core 契约）。"""
    try:
        con.commit()
    except (sqlite3.Error, OSError) as exc:
        raise store.index_unavailable(exc, what=_UNWRITTEN) from exc


@contextlib.contextmanager
def _writing_index() -> Iterator[sqlite3.Connection]:
    """派生/记忆**写入**的索引连接：事务体内裸 sqlite/OSError 同样翻成项目异常（core 契约）。
    只读的那些走 `store.reading()`。"""
    try:
        with store.open() as con:
            yield con
    except (sqlite3.Error, OSError) as exc:
        raise store.index_unavailable(exc, what=_UNWRITTEN) from exc


def _probe_audio_seconds(path: pathlib.Path) -> float | None:
    """音频时长（秒）。没有 ffprobe 就返回 None——**跳过时长检查，不假装知道**。"""
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=10, check=False)
        return float(res.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def engine_status(ocr: TesseractOcr | None = None,
                  asr: WhisperCliAsr | None = None) -> dict:
    ocr, asr = ocr or default_ocr(), asr or default_asr()
    out = {}
    for kind, eng in (("ocr", ocr), ("asr", asr)):
        try:
            out[kind] = {"name": eng.name, "available": bool(eng.available()),
                         "version": eng.version() if eng.available() else None}
        except Exception as exc:                       # noqa: BLE001 — 探测失败按不可用
            out[kind] = {"name": eng.name, "available": False, "error": str(exc)}
    return out


def _candidates(con: sqlite3.Connection, account: str, chat: str | None,
                wants: set[str], limit: int, *,
                force: bool = False,
                before: tuple[int, int, int, str] | None = None) -> list[sqlite3.Row]:
    """一页候选。不带 `force` 按新→旧；`force` 时先按上次识别的时间旧→新（没识别过的最前），
    否则每一轮都只重做最新的那一批，重跑永远接不下去。同一时间仍按新→旧。

    `before` 是上一页最后一行的 `(done_at, ts, local_id, msg_key)`：keyset 分页，下一页从它之后
    接着取——`msg_key` 是并列时的决胜键（不同分片的 local_id 可以相同）。`done_at` 不带 `force`
    时恒为 0。
    """
    where = ["m.account = ?"]
    args: list[object] = [account]
    wanted_types = []
    if "ocr" in wants:
        wanted_types.append(messages.TYPE_IMAGE)
    if "asr" in wants:
        wanted_types.append(messages.TYPE_VOICE)
    if not wanted_types:
        return []
    where.append(f"m.msg_type IN ({','.join('?' * len(wanted_types))})")
    args.extend(wanted_types)
    if chat:
        chat_sql, chat_args = readable.of_chat(con, account, chat)
        where.append(chat_sql)
        args.extend(chat_args)
    join, done_at = "", "0"
    if force:
        join = (" LEFT JOIN derived_text d ON d.derivation_id = m.msg_key ||"
                " CASE WHEN m.msg_type = ? THEN '|ocr' ELSE '|asr' END")
        done_at = "coalesce(d.created_at, -1)"
    else:
        # 已派生的消息**不再出现在候选里**：既让扫描能推进到更早的媒体，也保证
        # 用户纠正过的文本不会被下一次摄取覆盖（force 仍需逐行跳过 edited）。
        where.append(
            "NOT EXISTS (SELECT 1 FROM derived_text d WHERE d.msg_key = m.msg_key"
            " AND d.kind = CASE WHEN m.msg_type = ? THEN 'ocr' ELSE 'asr' END)")
        args.append(messages.TYPE_IMAGE)
    if before is not None:
        older = "(m.ts, m.local_id, m.msg_key) < (?, ?, ?)"
        if force:
            where.append(f"({done_at} > ? OR ({done_at} = ? AND {older}))")
            args.extend((before[0], before[0], *before[1:]))
        else:
            where.append(older)
            args.extend(before[1:])
    if force:
        args.insert(0, messages.TYPE_IMAGE)          # JOIN 里的占位符排在 WHERE 之前
    args.append(limit)
    return con.execute(
        "SELECT m.msg_key, m.account, m.chat_id, m.chat_md5, m.ts, m.local_id,"
        f" m.msg_type, r.file_key, {done_at} AS done_at FROM messages m"
        f" LEFT JOIN media_refs r ON r.msg_key = m.msg_key{join}"
        f" WHERE {' AND '.join(where)}"
        " ORDER BY done_at, m.ts DESC, m.local_id DESC, m.msg_key DESC LIMIT ?",
        args).fetchall()


def _paged_candidates(con: sqlite3.Connection, account: str, chat: str | None,
                      wants: set[str], page: int, *, force: bool) -> Iterator[sqlite3.Row]:
    """按页取候选直到取完（调用方处理满 limit 条就不再往下要）。

    此前只取最新的 `limit × 4` 条：本机没导出的媒体每轮都占满名额（它们不会被标记），
    于是每一轮都卡在同一批上，更早那些已导出的图永远轮不到。
    """
    before: tuple[int, int, int, str] | None = None
    while True:
        rows = _candidates(con, account, chat, wants, page, force=force, before=before)
        yield from rows
        if len(rows) < page:
            return
        last = rows[-1]
        before = (last["done_at"], last["ts"], last["local_id"], last["msg_key"])


def _kind_of(msg_type: int) -> str | None:
    return _KIND_BY_TYPE.get(msg_type)


def _media_path(row: sqlite3.Row, out_root: pathlib.Path) -> pathlib.Path | None:
    kind = _MEDIA_KIND.get(_kind_of(row["msg_type"]) or "", "")
    return media.exported_path(
        out_root, account=row["account"], chat_md5=row["chat_md5"], kind=kind, ts=row["ts"],
        file_key=row["file_key"], local_id=row["local_id"])


def _insert(con: sqlite3.Connection, *, row: sqlite3.Row, kind: str, text: str,
            engine: str, version: str | None, source: pathlib.Path,
            quality: float | None, now: int) -> bool:
    """写一条派生文本；**源消息已不在或已被排除时不写**，返回是否写入。

    判据与写入是**同一条语句**（`INSERT … SELECT … WHERE`）：识别引擎单条最长跑 60s，
    调引擎之前那次 `is_excluded` 管不到这段窗口。`ingest` 登记了任务、`purge --chat` 会避开它，
    但登记表可以被手工删掉（TROUBLESHOOTING §2.7），而漏判一次就是把已销毁图片的 OCR 正文写回来。
    """
    cur = con.execute(
        "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind,"
        " text, engine, engine_version, source, quality, status, created_at)"
        f" SELECT ?,?,?,?,?,?,?,?,?,?, '{STATUS_AUTO}', ?"
        " WHERE EXISTS (SELECT 1 FROM messages WHERE msg_key = ?)"
        " AND NOT EXISTS (SELECT 1 FROM exclusions.excluded WHERE msg_key IN (?, ?))"
        " AND NOT EXISTS (SELECT 1 FROM derived_tombstone WHERE msg_key IN (?, ?) AND kind = ?)"
        " ON CONFLICT(derivation_id) DO UPDATE SET"
        " text=excluded.text, engine=excluded.engine,"
        " engine_version=excluded.engine_version, source=excluded.source,"
        f" quality=excluded.quality, status='{STATUS_AUTO}', created_at=excluded.created_at"
        f" WHERE derived_text.status = '{STATUS_AUTO}'",
        (f"{row['msg_key']}|{kind}", row["msg_key"], row["account"], row["chat_id"],
         kind, text, engine, version, str(source), quality, now,
         row["msg_key"], row["msg_key"], messages.legacy_key(row["msg_key"]),
         row["msg_key"], messages.legacy_key(row["msg_key"]), kind))
    return cur.rowcount > 0


def _unwritten_reason(con: sqlite3.Connection, row: sqlite3.Row, kind: str) -> str:
    """`_insert` 没写进去时，**写完之后**回查当前状态，说清是哪一种。

    此前一律记成 `excluded`（「识别期间被销毁」）：识别期间用户编辑了 / 删除了这条派生文本
    同样会让写入不生效，却被报成销毁——与事实不符。优先级与 `_insert` 的语句同序：
    源消息没了 / 已立碑 = 销毁；其次派生墓碑 / 已删；最后 `edited`。
    """
    key = row["msg_key"]
    if (con.execute("SELECT 1 FROM messages WHERE msg_key=?", (key,)).fetchone() is None
            or exclusions.is_excluded(con, key)):
        return "excluded"
    st = con.execute("SELECT status FROM derived_text WHERE derivation_id=?",
                     (f"{key}|{kind}",)).fetchone()
    if (st is not None and st["status"] == STATUS_DELETED) or con.execute(
            "SELECT 1 FROM derived_tombstone WHERE msg_key IN (?, ?) AND kind=?",
            (key, messages.legacy_key(key), kind)).fetchone():
        return "deleted"
    if st is not None and st["status"] == STATUS_EDITED:
        return "edited"
    return "excluded"


def ingest(account: str, chat: str | None = None, *,
           kinds: tuple[str, ...] = ("ocr", "asr"), limit: int = MAX_BATCH,
           ocr: TesseractOcr | None = None, asr: WhisperCliAsr | None = None,
           force: bool = False, allow_all: bool = False,
           now: int | None = None,
           out_root: pathlib.Path | None = None) -> dict:
    """对本机**已导出的**媒体跑本地识别；缺什么就如实记什么。"""
    wants = set(kinds)
    if not wants or not wants <= set(KINDS):
        raise errors.DerivedInputError(
            f"kinds 只能是 {KINDS}", hint="用 --kinds ocr,asr 指定")
    limit = max(1, min(int(limit), MAX_BATCH))
    if chat is not None and not chat.strip():
        raise errors.DerivedInputError("--chat 不能为空", hint="传会话 id，跨会话处理请显式给 --all")
    if chat is None and not allow_all:
        raise errors.DerivedInputError(
            "需要显式 --chat（或 --all）",
            hint="按会话处理，避免无意中扫描全部联系人")
    ocr, asr = ocr or default_ocr(), asr or default_asr()
    engines = {"ocr": ocr, "asr": asr}
    out_root = out_root or media.export_root()
    result: dict = {"account": account, "chat": chat, "counts": {}, "engines": {},
                    "degraded": [], "skipped": {}}

    def hit(kind: str) -> None:
        result["counts"][kind] = result["counts"].get(kind, 0) + 1

    def skip(reason: str) -> None:
        result["skipped"][reason] = result["skipped"].get(reason, 0) + 1

    with tasks.claim("derived_ingest", account=account), _lock():
        free = store.free_bytes()
        # 探测失败（None）与 sync 同一口径放行：当成「磁盘满」会报出一句错话。
        if free is not None and free < MIN_FREE_BYTES:
            raise errors.HomeUnavailable(
                f"磁盘可用空间不足 {MIN_FREE_BYTES // (1024 * 1024)} MB，派生任务已停止",
                hint="清理磁盘后重试（识别结果要写索引库）")
        try:
            with store.open() as con:
                if con.execute("SELECT 1 FROM sqlite_master WHERE name='derived_text'"
                               ).fetchone() is None:
                    raise errors.DerivedInputError(
                        "派生表不存在（索引库版本过低）",
                        hint="用当前版本跑一次 `agent-wechat sync` 或导出，索引库会自动升级")
                for kind, eng in engines.items():
                    try:
                        available = bool(eng.available())
                        version = eng.version() if available else None
                    except Exception:                       # noqa: BLE001 — 探测失败按不可用
                        available, version = False, None
                    result["engines"][kind] = {
                        "name": eng.name, "available": available, "version": version}
                # `force` 按识别时间排：本轮重做过的行时间变成现在、会在后面的页里再出现一次
                redone: set[str] = set()
                for row in _paged_candidates(con, account, chat, wants, limit * 4, force=force):
                    if sum(result["counts"].values()) >= limit:
                        break
                    if row["msg_key"] in redone:
                        continue
                    kind = _kind_of(row["msg_type"])
                    if kind is None or kind not in wants:
                        continue
                    if con.execute("SELECT 1 FROM derived_tombstone"   # 含 v10 前的 4 段墓碑
                                   " WHERE msg_key IN (?, ?) AND kind=?",
                                   (row["msg_key"], messages.legacy_key(row["msg_key"]),
                                    kind)).fetchone():
                        skip("deleted")
                        continue
                    if exclusions.is_excluded(con, row["msg_key"]):
                        # purge 的排除清单同样管派生：被销毁的消息不得再派生（rescan 不复活）
                        skip("excluded")
                        continue
                    existing = con.execute(
                        "SELECT status FROM derived_text WHERE derivation_id=?",
                        (f"{row['msg_key']}|{kind}",)).fetchone()
                    if existing is not None and (existing["status"] in (STATUS_EDITED, STATUS_DELETED)
                                                 or not force):
                        # `--force` 重新识别的是**没编辑过**的行（auto）；用户纠正过的与删掉的永不覆盖
                        reason = {"edited": "edited", "deleted": "deleted"}.get(
                            existing["status"], "exists")
                        skip(reason)
                        continue
                    path = _media_path(row, out_root)
                    if path is None or not os.path.exists(path):
                        skip("media_not_exported")
                        continue
                    try:
                        size = path.stat().st_size
                    except OSError:
                        skip("media_unreadable")
                        continue
                    if size > MAX_FILE_BYTES:
                        skip("too_large")
                        continue
                    if kind == "asr":
                        secs = _probe_audio_seconds(path)
                        if secs is not None and secs > MAX_AUDIO_SECONDS:
                            skip("too_long")
                            continue
                    eng = engines[kind]
                    # 复用本批探测结果，避免每个文件都启动一次版本查询子进程。
                    info = result["engines"][kind]
                    if not info["available"]:
                        skip("engine_unavailable")
                        continue
                    try:
                        text, quality = eng.extract(path)
                    except Exception as exc:               # noqa: BLE001 — 引擎失败不打断整批
                        result["degraded"].append(f"{kind} 引擎调用失败：{type(exc).__name__}")
                        skip("engine_failed")
                        continue
                    if text is None:
                        skip("engine_failed")
                        continue
                    if not text.strip():
                        skip("empty_output")      # 白图/静音：不落空行
                        continue
                    written = _insert(con, row=row, kind=kind, text=text, engine=eng.name,
                                      version=info["version"], source=path, quality=quality,
                                      now=int(now if now is not None else time.time()))
                    _commit(con)
                    if written:
                        redone.add(row["msg_key"])
                        hit(kind)
                    else:
                        skip(_unwritten_reason(con, row, kind))

        except (sqlite3.Error, OSError) as exc:
            raise store.index_unavailable(exc, what="派生识别读写索引失败") from exc

    if result["skipped"].get("engine_unavailable"):
        result["degraded"].append(
            "有媒体因本地识别引擎不可用而被跳过（OCR 需 tesseract；"
            "ASR 需 whisper-cli + 本地模型）")
    return result


def list_derived(account: str, *, chat: str | None = None, kind: str | None = None,
                 status: str | None = None, limit: int = 100,
                 scope: ReadScope | None = None) -> dict:
    """`scope`：读取范围，省略 = 按 `AGENT_WECHAT_DENY`。点名不许读的会话直接拒；其余在 SQL 里
    排除——先 LIMIT 再滤的话，被拒会话占满窗口时结果变少、total 少报。"""
    scope = or_env(scope)
    if chat:
        scope.ensure(chat)
    limit = max(1, min(int(limit), 500))
    where = ["account = ?"]
    args: list[object] = [account]
    prefix_len = len(account) + 1 + 32 + 1
    # 按 `chat_md5` 判（同 `search_derived`）：派生表没有 chat_md5 列、`chat_id` 可能停在
    # 退化形态，而 msg_key 的前两段就是 `account|chat_md5|`——取它比 JOIN messages 好：
    # 源消息行不在的派生行也排除得掉。
    clause, denied = scope.sql(f"substr(msg_key, 1, {prefix_len})")
    if clause:
        where.append(clause)
        args.extend(f"{account}|{m}|" for m in denied)
    if chat:
        # 同上：按 msg_key 前缀（account|chat_md5|）判，覆盖真名与退化 `md5:<hex>`
        # 两种 chat_id 形态，且不依赖 messages 行仍存在。
        where.append(f"substr(msg_key, 1, {prefix_len}) = ?")
        args.append(f"{account}|{messages.chat_md5(chat)}|")
    if kind:
        where.append("kind = ?")
        args.append(kind)
    if status:
        where.append("status = ?")
        args.append(status)
    with store.reading() as con:
        # purge 先立碑再删行。派生表可能只有孤儿行，直接从 msg_key 还原旧键，不依赖 messages。
        con.create_function("aw_legacy_key", 1, messages.legacy_key, deterministic=True)
        where.append("NOT EXISTS (SELECT 1 FROM exclusions.excluded x"
                     " WHERE x.msg_key IN (d.msg_key, aw_legacy_key(d.msg_key)))")
        cond = f" FROM derived_text d WHERE {' AND '.join(where)} AND {readable.source_not_revoked('d')}"
        total = con.execute("SELECT count(*)" + cond, args).fetchone()[0]
        rows = con.execute(
            "SELECT derivation_id, msg_key, chat_id, kind, text, engine,"
            " engine_version, quality, status, created_at, edited_at"
            + cond + " ORDER BY created_at DESC LIMIT ?", (*args, limit)).fetchall()
    return _listing(total, [dict(r) for r in rows])


def _listing(total: int, items: list[dict]) -> dict:
    """清单的返回形状：`total` 是同条件下的总数；没给全才带 `truncated`。"""
    res = {"total": total, "items": items}
    if len(items) < total:
        res["truncated"] = True
    return res


def _get(con: sqlite3.Connection, derivation_id: str) -> sqlite3.Row:
    row = con.execute(
        "SELECT * FROM derived_text WHERE derivation_id=?", (derivation_id,)
    ).fetchone()
    key, _, kind = derivation_id.rpartition("|")
    kp = messages.split_key(key)
    if row is None and kp is not None and kp.create_time is None:
        # v10 前的 `{4 段旧键}|{kind}`：键唯一时换成新键再查一次
        new_key = store.resolve_msg_key(con, kp.account, key)
        row = con.execute("SELECT * FROM derived_text WHERE derivation_id=?",
                          (f"{new_key}|{kind}",)).fetchone()
    if row is None or exclusions.is_excluded(con, row["msg_key"]):
        raise errors.DataNotFound(
            f"找不到派生文本 {derivation_id}",
            hint="用 `agent-wechat derived list` 查看现有 derivation_id")
    return row


def _refuse_denied(scope: ReadScope, chat_id: str | None, what: str) -> None:
    """按编号取一条时的拒读。不用 `scope.ensure`：文案不回显 chat_id。"""
    if not scope.allows(chat_id):
        raise errors.ScopeDenied(
            f"该{what}所属会话不在读取范围内（AGENT_WECHAT_DENY）",
            hint="从 AGENT_WECHAT_DENY 里去掉它，或改用其它会话")


def get_derived(derivation_id: str, *, scope: ReadScope | None = None) -> dict:
    """单条派生文本（含 source/engine/quality，供 `derived show` 核对来源）。
    `scope`：读取范围，省略 = 按 `AGENT_WECHAT_DENY`。"""
    scope = or_env(scope)
    with store.reading() as con:
        row = _get(con, derivation_id)
    _refuse_denied(scope, row["chat_id"], "派生文本")
    return dict(row)


def edit_derived(derivation_id: str, text: str, *, now: int | None = None) -> dict:
    if not text or not text.strip():
        raise errors.DerivedInputError(
            "纠正后的文本不能为空", hint="要删除请用 `derived delete`")
    # 登记在飞记录：与 purge 双向互斥（销毁中途不许把派生文本写回来，反之有销毁在跑时拒绝写入）。
    with tasks.claim("derived_edit"), _writing_index() as con:
        store.begin_immediate(con)  # 读状态和写入串行，避免并发删除后又写回旧内容
        row = _get(con, derivation_id)
        if row["status"] == STATUS_DELETED:
            raise errors.DerivedInputError(
                "这条派生文本已被删除，不能编辑",
                hint="重新派生需要先清掉墓碑（`derived restore` 未提供，按设计不做）")
        con.execute(
            f"UPDATE derived_text SET text=?, status='{STATUS_EDITED}', edited_at=?"
            " WHERE derivation_id=?",
            (text, int(now if now is not None else time.time()), row["derivation_id"]))
        _commit(con)
    return {"derivation_id": row["derivation_id"], "status": STATUS_EDITED}


def delete_derived(derivation_id: str, *, now: int | None = None,
                   scope: ReadScope | None = None, account: str | None = None) -> dict:
    """清空正文、留墓碑。重扫不得复活。

    `scope`（省略 = 按 `AGENT_WECHAT_DENY`）不许读该派生所属会话时拒绝；`account` 非空时
    还要求行属于该账号（工作台显式账号校验）。"""
    scope = or_env(scope)
    stamp = int(now if now is not None else time.time())
    with tasks.claim("derived_delete"), _writing_index() as con:
        store.begin_immediate(con)  # 读状态和写入串行，避免并发删除后又写回旧内容
        row = _get(con, derivation_id)
        if account is not None and row["account"] != account:
            raise errors.DataNotFound(
                f"找不到派生文本 {derivation_id}",
                hint="用 `agent-wechat derived list` 查看现有 derivation_id")
        _refuse_denied(scope, row["chat_id"], "派生文本")
        con.execute(
            f"UPDATE derived_text SET text='', status='{STATUS_DELETED}', edited_at=?"
            " WHERE derivation_id=?", (stamp, row["derivation_id"]))
        con.execute(
            "INSERT INTO derived_tombstone(msg_key, kind, deleted_at)"
            " VALUES(?,?,?) ON CONFLICT(msg_key, kind) DO UPDATE SET"
            " deleted_at=excluded.deleted_at",
            (row["msg_key"], row["kind"], stamp))
        _commit(con)
    return {"derivation_id": row["derivation_id"], "status": STATUS_DELETED}


# 单次返回上限：统一检索的候选窗口最大 100，再多取 1 条只为探「窗口外还有没有」（`retrieval`）。
SEARCH_MAX_LIMIT = 101


def search_derived(query: str, *, account: str, chat_id: str | None = None,
                   after_ts: int | None = None, before_ts: int | None = None,
                   limit: int = 20, scope: ReadScope | None = None) -> dict:
    """在派生文本里检索，返回带 `msg_key` 的证据片段（供 retrieve 融合与 CLI 使用）。

    `scope` 同 `search.search`：省略 = 按 `AGENT_WECHAT_DENY`，在 SQL 里排除。
    `total` 是这次给出的条数；后面还有时带 `truncated`（多取一条探出来的）。"""
    if not query or not query.strip():
        raise errors.DerivedInputError("检索串不能为空")
    if "\x00" in query:
        raise errors.DerivedInputError("检索串不能包含 NUL 字符")
    search.check_text(query)                  # 孤立代理字符：同 `check_ts`，借 search 的闸
    search.check_ts("after_ts", after_ts)
    search.check_ts("before_ts", before_ts)
    limit = max(1, min(int(limit), SEARCH_MAX_LIMIT))
    # 投影与 JOIN 两路（FTS / LIKE）共用：此前各写一份，改一处就得记得改另一处。
    cols = ("SELECT d.derivation_id, d.msg_key, d.chat_id, d.kind, d.text, d.engine, d.status, m.ts,"
            f" {store.SENDER_EXPR} AS sender, m.is_self, m.sender_id, m.{messages.SOURCE_GONE_COLUMN}")
    joins = f" JOIN messages m ON m.msg_key = d.msg_key {store.SENDER_JOIN}"
    q_stripped = query.strip()
    with store.reading() as con:
        # 源消息已立碑（purge 两段式的中间态：墓碑已提交、删行未提交）也不返回，口径同 `search.search`。
        # 账号条件钉在 `d.account` 上：再带一个 `m.account = ?`，规划器会改从整个账号的消息表按时间
        # 倒扫。其余条件判**消息行**（派生表没有 chat_md5 列，它的 chat_id 还可能停在另一种形态）。
        cond, args = readable.where(
            con, account, scope=or_env(scope), chat_id=chat_id or None,
            after_ts=after_ts, before_ts=before_ts, account_col="d.account")
        # 撤回的图片 / 语音（那一行已被微信改成系统消息）识别出的文字不再搜得到，数据本身留着
        filt = (f"{cond} AND d.status != '{STATUS_DELETED}'"
                f" AND {readable.not_revoked()}")
        base = cols + " FROM derived_text d" + joins + " WHERE " + filt
        rows: list[sqlite3.Row] = []
        fts_failed = False
        if len(q_stripped) >= 3:
            try:
                rows = con.execute(
                    cols + " FROM derived_fts JOIN derived_text d"
                    " ON d.rowid = derived_fts.rowid" + joins
                    + " WHERE derived_fts MATCH ? AND " + filt
                    + " ORDER BY rank, d.rowid LIMIT ?",
                    (search.fts_phrase(q_stripped), *args, limit + 1)).fetchall()
            except sqlite3.DatabaseError as exc:
                # 只有「结构不完整」才是 FTS 不可用、可退 LIKE；`database is locked` 这类库侧
                # 运行时错误此前也被一并吞成「FTS 不可用」，真故障看起来像没搜到。接
                # `DatabaseError`：损坏库（malformed / not a database）不是 OperationalError。
                if not store.is_structural_error(exc):
                    raise
                rows = []
                fts_failed = True
        if not rows and (len(q_stripped) <= 2 or fts_failed):
            if len(q_stripped) >= 3:
                # FTS 用不了时的逐行兜底：大小写折叠与 trigram 一致（同 `search.search`）
                match, needle = search.folded_contains(con, "d.text"), search.fts_fold(q_stripped)
            else:
                # 转义 `%`/`_`：与 search.py 同立场——查询里的通配符不该被当语法。
                match = "d.text LIKE ? ESCAPE '\\'"
                needle = "%" + (q_stripped.replace("\\", "\\\\")
                                .replace("%", "\\%").replace("_", "\\_")) + "%"
            rows = con.execute(
                base + f" AND {match} ORDER BY m.ts DESC, d.rowid DESC LIMIT ?",
                (*args, needle, limit + 1)).fetchall()
    more, rows = len(rows) > limit, rows[:limit]
    # 原消息在微信里已删除时带 `source_deleted`：hybrid 的命中可能只来自这一路
    return {"total": len(rows), **({"truncated": True} if more else {}),
            "hits": [messages.take_source_deleted(
        {"derivation_id": r["derivation_id"], "msg_key": r["msg_key"],
         "chat_id": r["chat_id"], "ts": r["ts"], "sender": r["sender"] or "?",
         **messages.group_sender(r["chat_id"], r["sender_id"]),
         "kind": r["kind"], "text": r["text"], "engine": r["engine"], "status": r["status"],
         "content": r["text"], "is_self": bool(r["is_self"]), "media_hint": None,
         messages.SOURCE_GONE_COLUMN: r[messages.SOURCE_GONE_COLUMN]})
        for r in rows]}


# ---------------------------------------------------------------- 事实记忆

def _known_chat(con: sqlite3.Connection, account: str, chat_id: str) -> bool:
    """本账号认不认得这个会话：索引、名册（索引里可能只有退化的 `md5:<hex>` 形态），或排除清单。

    排除清单也算：销毁过、还没有新消息的会话在索引和名册里都没有了（名册重建按墓碑跳过它），
    但凭别处的证据记它的事是正当的，下一次 `purge --chat` 也照样认得出这条主张。
    """
    ident = messages.ChatIdentity.of(account, chat_id)
    return (con.execute(f"SELECT 1 FROM messages WHERE account=? AND {ident.messages_where} LIMIT 1",
                        ident.messages_args).fetchone() is not None
            or con.execute("SELECT 1 FROM display_names WHERE account=? AND chat_id=? LIMIT 1",
                           (account, chat_id)).fetchone() is not None
            or exclusions.destroyed_at(con, account, ident.md5) is not None)


def add_claim(account: str, claim: str, *, evidence: list[str],
              chat_id: str | None = None, note: str | None = None,
              now: int | None = None) -> dict:
    """新增一条**候选**主张（绝不自动变成 confirmed）。证据至少一条。"""
    if not claim or not claim.strip():
        raise errors.DerivedInputError("主张内容不能为空")
    if not evidence:
        raise errors.DerivedInputError(
            "事实记忆必须有原始证据", hint="给至少一个 msg_key（来自检索结果）")
    stamp = int(now if now is not None else time.time())
    with tasks.claim("memory_add"), _writing_index() as con:
        # v10 前的 4 段旧键唯一时换成新键；重复 key 去重（PK 冲突会逃出项目异常）
        evidence = store.resolve_msg_keys(con, account, evidence)
        # 证据判据与写入同一把写锁（同 `store.upsert_batch` 的立场）：判完、写之前 `purge --chat`
        # 若删完了证据所在的会话，主张与证据会落在已销毁的会话上，核查早已报过 ✅。
        store.begin_immediate(con)
        if excluded := exclusions.excluded_keys(con, evidence):
            raise errors.DataNotFound(
                f"证据 {next(iter(excluded))} 已被 purge 排除，不能作为事实记忆证据",
                hint="被 purge 的消息不能作为证据")
        rows = []
        for i in range(0, len(evidence), store.KEYS_BATCH):
            chunk = evidence[i:i + store.KEYS_BATCH]
            rows += con.execute(
                "SELECT msg_key, chat_id FROM messages WHERE msg_key IN ("
                + ",".join("?" * len(chunk)) + ") AND account=?",
                (*chunk, account)).fetchall()
        found = {r["msg_key"] for r in rows}
        missing = [k for k in evidence if k not in found]
        if missing:
            raise errors.DataNotFound(
                f"证据 {missing[0]} 不在本账号的索引里",
                hint="先用 retrieve 找到证据的 msg_key；被 purge 的消息不能作为证据")
        if chat_id and not _known_chat(con, account, chat_id):
            # 写错的会话 id 落进库里，`purge --chat` 那个会话时找不到这条主张，核查却通过
            raise errors.DerivedInputError(
                f"索引和名册里都没有这个会话：{chat_id}",
                hint="会话要填它的 username（wxid_…、…@chatroom 之类），不认备注名和昵称；"
                     "先用联系人查询找到它。没填错的话跑一次检索再试（名册超过 15 分钟没刷新时会重读）")
        chat_id = chat_id or rows[0]["chat_id"]
        claim_id = uuid.uuid4().hex
        con.execute(
            "INSERT INTO fact_claim(claim_id, account, chat_id, claim, status,"
            " note, created_at, updated_at) VALUES(?,?,?,?, 'candidate',?,?,?)",
            (claim_id, account, chat_id, claim.strip(), note, stamp, stamp))
        con.executemany(
            "INSERT INTO fact_evidence(claim_id, msg_key, role, created_at)"
            " VALUES(?,?, 'support', ?)",
            [(claim_id, k, stamp) for k in evidence])
        _commit(con)
    return get_claim(claim_id, scope=UNRESTRICTED)      # 回显刚写下的这一条


_CLAIM_ID_HINT = "用 `agent-wechat memory list --account <账号>` 查看现有主张的 id"


def get_claim(claim_id: str, *, scope: ReadScope | None = None) -> dict:
    """`scope`：读取范围，省略 = 按 `AGENT_WECHAT_DENY`。"""
    scope = or_env(scope)
    with store.reading() as con:
        row = con.execute("SELECT * FROM fact_claim WHERE claim_id=?",
                          (claim_id,)).fetchone()
        if row is None:
            raise errors.DataNotFound(f"找不到主张 {claim_id}", hint=_CLAIM_ID_HINT)
        _refuse_denied(scope, row["chat_id"], "主张")
        ev = con.execute(
            "SELECT msg_key, role FROM fact_evidence WHERE claim_id=?"
            " ORDER BY created_at", (claim_id,)).fetchall()
    out = dict(row)
    out["evidence"] = [{"msg_key": e["msg_key"], "role": e["role"]} for e in ev]
    return out


def set_claim_status(claim_id: str, status: str, *, conflicts_with: str | None = None,
                     note: str | None = None, now: int | None = None) -> dict:
    if status not in CLAIM_STATUSES:
        raise errors.DerivedInputError(
            f"未知状态：{status}", hint=f"可用：{', '.join(CLAIM_STATUSES)}")
    stamp = int(now if now is not None else time.time())
    with tasks.claim("memory_status"), _writing_index() as con:
        store.begin_immediate(con)  # 确认证据和迁移状态期间，purge 不能撤掉最后一条证据
        row = con.execute("SELECT status, account FROM fact_claim WHERE claim_id=?",
                          (claim_id,)).fetchone()
        if row is None:
            raise errors.DataNotFound(f"找不到主张 {claim_id}", hint=_CLAIM_ID_HINT)
        current = row["status"]
        if status != current and status not in _TRANSITIONS.get(current, set()):
            raise errors.DerivedInputError(
                f"不能从 {current} 迁到 {status}",
                hint="允许：" + "；".join(
                    f"{a}→{'/'.join(s for s in CLAIM_STATUSES if s in to)}"
                    for a, to in _TRANSITIONS.items()))
        if status in ("confirmed", "disputed"):
            # 两阶段销毁之间证据行尚在，只有同账号且未立碑的原始消息能支持主张。
            evidence = con.execute(
                "SELECT 1 FROM fact_evidence e JOIN messages m ON m.msg_key=e.msg_key"
                f" WHERE e.claim_id=? AND m.account=? AND {readable.not_tombstoned()} LIMIT 1",
                (claim_id, row["account"])).fetchone()
            if evidence is None:
                raise errors.DerivedInputError(
                    "该主张已无任何有效证据（可能已被 purge 销毁），不能恢复为有效状态",
                    hint="没有证据的主张只能保持 retracted 或删除")
        if conflicts_with:
            if conflicts_with == claim_id:
                raise errors.DerivedInputError("主张不能与自己冲突")
            if con.execute("SELECT 1 FROM fact_claim WHERE claim_id=? AND account=?",
                           (conflicts_with, row["account"])).fetchone() is None:
                raise errors.DataNotFound(f"冲突主张 {conflicts_with} 不存在", hint=_CLAIM_ID_HINT)
        con.execute(
            "UPDATE fact_claim SET status=?, conflicts_with=COALESCE(?, conflicts_with),"
            " note=COALESCE(?, note), updated_at=? WHERE claim_id=?",
            (status, conflicts_with, note, stamp, claim_id))
        _commit(con)
    return get_claim(claim_id, scope=UNRESTRICTED)      # 回显刚写下的这一条


def list_claims(account: str, *, status: str | None = None,
                limit: int = 50, scope: ReadScope | None = None) -> dict:
    """`scope`：读取范围，省略 = 按 `AGENT_WECHAT_DENY`；不许读的会话的主张不列、也不计入 `total`。"""
    limit = max(1, min(int(limit), 200))
    where = ["account = ?"]
    args: list[object] = [account]
    clause, denied = or_env(scope).sql("coalesce(aw_chat_md5(chat_id), '')")   # 没归到会话的照列
    if clause:
        where.append(clause)
        args.extend(denied)
    if status:
        if status not in CLAIM_STATUSES:
            raise errors.DerivedInputError(
                f"未知状态：{status}", hint=f"可用：{', '.join(CLAIM_STATUSES)}")
        where.append("status = ?")
        args.append(status)
    cond = " FROM fact_claim WHERE " + " AND ".join(where)
    with store.reading() as con:
        chat_copies.register(con)                       # aw_chat_md5
        total = con.execute("SELECT count(*)" + cond, args).fetchone()[0]
        rows = con.execute("SELECT *" + cond + " ORDER BY updated_at DESC LIMIT ?",
                           (*args, limit)).fetchall()
        ids = [r["claim_id"] for r in rows]
        ev: dict[str, list[str]] = {}
        if ids:
            for e in con.execute(
                    "SELECT claim_id, msg_key FROM fact_evidence WHERE claim_id IN ("
                    + ",".join("?" * len(ids)) + ") ORDER BY created_at", ids):
                ev.setdefault(e["claim_id"], []).append(e["msg_key"])
    return _listing(total, [dict(r, evidence=ev.get(r["claim_id"], [])) for r in rows])


def delete_claim(claim_id: str) -> bool:
    with tasks.claim("memory_delete"), _writing_index() as con:
        row = con.execute("SELECT 1 FROM fact_claim WHERE claim_id=?",
                          (claim_id,)).fetchone()
        if row is None:
            return False
        con.execute("DELETE FROM fact_evidence WHERE claim_id=?", (claim_id,))
        con.execute("DELETE FROM fact_claim WHERE claim_id=?", (claim_id,))
        _commit(con)
    return True
