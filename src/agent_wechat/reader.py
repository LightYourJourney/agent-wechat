"""消息读取层：基于实测 schema（docs/schema-4.1.13.md）解码微信 4.1.13 库。

要点：
- 消息表 Msg_<md5(chat_username)>，每会话一张，跨分片按时间分区
- content: WCDB_CT=0 明文 / 4=zstd；群消息前缀 "<sender>:\n"
- local_type 需 & 0xffffffff；real_sender_id 经本库 Name2Id 解析
"""
from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import html
import json
import pathlib
import sqlite3
import threading
import time
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, asdict
from typing import Any

from . import (appmsg, decrypt, errors, keys, media, messages, msgextra,
                private, roster, schema, store)
from .errors import DataNotFound, DependencyMissing

try:
    import zstandard
    _HAS_ZSTD = True
except ImportError:  # pragma: no cover
    _HAS_ZSTD = False

# **每线程一个**解压器（Phase 03 验收发现）：`ZstdDecompressor` 不是线程安全的——同一个实例
# 派生的 decompressobj 共用底层 DCtx。此前是模块级单例，MCP 里后台线程跑导出、工具调用
# 并发读近期消息时，两边同时解码就会互相踩上下文：8 线程实测偶发「Data corruption detected」，
# 压得更紧时整个进程段错误（基线 97b78dc 同样复现，与解密后端无关）。
_ZSTD_LOCAL = threading.local()


def _zstd() -> zstandard.ZstdDecompressor | None:
    if not _HAS_ZSTD:
        return None
    d = getattr(_ZSTD_LOCAL, "d", None)
    if d is None:
        d = _ZSTD_LOCAL.d = zstandard.ZstdDecompressor()
    return d

# 类型词汇表的 owner 是 messages.py；此处转出以保持既有引用点可用。
TYPE_NAMES = messages.TYPE_NAMES

# 导出/回看读的列清单（含 packed_info_data 与 server_id 之外的两个媒体列）。
# 两处 SELECT 共用一个常量：列清单漂了，回看与前向会对同一条消息给出不同的 refs。
_EXPORT_COLUMNS = ("local_id, local_type, real_sender_id, create_time, "
                   "message_content, WCDB_CT_message_content, packed_info_data")


@dataclass
class Message:
    chat_id: str
    shard: str
    local_id: int
    ts: int
    msg_type: int
    type_name: str
    sender_id: str | None
    sender_name: str | None
    is_self: bool
    content: str | None
    media_hint: str | None
    sticker_md5: str | None = None   # 仅 msg_type=47 且 XML 里有合法 md5 时非空
    msg_key: str = ""          # 由 _read_rows 赋（需 account + chat_md5 + shard + local_id 四者齐备）

    def to_dict(self) -> dict:
        return asdict(self)


# `media_refs` 的一行：(msg_key, kind, file_key, extra)。前向扫描与回看共用（见 `_batched`）。
RefRow = tuple[str, str, str | None, str | None]
# 导出管道产出的一批：`(messages 行, media_refs 行, msg_parts 行)`——三者由调用方写进同一个事务
Batch = tuple[list[messages.MessageRow], list[RefRow], list[appmsg.Part]]

# 单条正文解压失败时的占位正文（见 `_decode_row`）。
UNDECODABLE = "[解压失败]"


def _decode_content(raw: bytes | str | None, ct_flag: int | None) -> str | None:
    """WCDB 压缩列解码：CT=0 明文，CT=4 zstd。"""
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw
    if ct_flag == 4:
        dctx = _zstd()
        if dctx is None:
            raise DependencyMissing("缺少 zstandard：uv add zstandard")
        try:
            # `decompressobj` 而不是 `decompress`：后者遇到头部不带内容长度的**合法**帧直接抛
            # 「could not determine content size」。代价是截断帧它只吐半截、**不抛**——所以
            # 还要看 `eof`：没有走到帧尾就是坏数据，不许把半截正文当正文静默入库。
            dobj = dctx.decompressobj()
            out = dobj.decompress(raw)
            if not dobj.eof:
                raise errors.DecryptError(
                    "消息正文解压失败（zstd 帧不完整：数据被截断）",
                    hint="该条消息在微信库里可能已损坏；等微信完成同步后重试，"
                         "仍失败请附带这条提示反馈")
            return out.decode("utf-8", "replace")
        except zstandard.ZstdError as exc:
            # core 只抛项目异常（ARCHITECTURE）：裸 ZstdError 会以 traceback 穿到入口。
            raise errors.DecryptError(
                f"消息正文解压失败（zstd）：{exc}",
                hint="该条消息在微信库里可能已损坏；等微信完成同步后重试，仍失败请附带此信息反馈"
            ) from exc
    return raw.decode("utf-8", "replace")


def _type_name(t: int) -> str:
    return TYPE_NAMES.get(t, f"type{t}")


def _media_hint(t: int, content: str | None) -> str | None:
    if t == messages.TYPE_TEXT or t in (messages.TYPE_SYSTEM, messages.TYPE_REVOKE):
        return None
    if t == messages.TYPE_APPMSG and content and "<title>" in content:
        raw = content.split("<title>", 1)[1].split("</title>", 1)[0].strip()
        # 这是 XML 的文本节点：CDATA 去壳（内容按字面），否则做实体反转义——此前
        # `Q&amp;A` 原样入库，FTS 搜「Q&A」搜不到、展示也带着 `&amp;`。不走
        # `appmsg.parse`：这里是逐行导出的热路径，为一个标题解析整段 XML 不划算。
        if raw.startswith("<![CDATA[") and raw.endswith("]]>"):
            title = raw[len("<![CDATA["):-len("]]>")].strip()
        else:
            title = html.unescape(raw)
        return messages.appmsg_hint(title)
    return f"[{_type_name(t)}]"


# 常驻的 MCP server 里跨工具调用复用 contact.db 的读取结果（联系人查询、单个会话的名册、
# 显示名）。签名是库文件与 -wal 的 (inode, 大小, mtime_ns)：微信一写库签名就变，整份作废。
# 只放一个账号；条目数设上限，按 LRU 淘汰（`items` 是普通 dict，靠插入序：命中时移到末尾，
# 超限时删最前面那条）。此前「满了整份清空」在检索批量取名之后会周期性地把名册也一起清掉。
_CONTACT_CACHE_MAX = 256
_contact_cache: dict[str, Any] = {"sig": None, "items": {}}
_contact_lock = threading.Lock()


def _cache_get(sig: tuple, key: tuple) -> tuple[bool, Any]:
    """取缓存（调用方持锁）：签名不符或没有返回 `(False, None)`；命中时把它移到最近使用的一端。"""
    items = _contact_cache["items"]
    if _contact_cache["sig"] != sig or key not in items:
        return False, None
    items[key] = items.pop(key)
    return True, items[key]


def _cache_put(sig: tuple, key: tuple, val: Any) -> None:
    """写缓存（调用方持锁）：签名变了先整份作废；超过上限淘汰最久没用的。"""
    if _contact_cache["sig"] != sig:
        _contact_cache["sig"], _contact_cache["items"] = sig, {}
    items = _contact_cache["items"]
    items.pop(key, None)
    items[key] = val
    while len(items) > _CONTACT_CACHE_MAX:
        del items[next(iter(items))]


def _file_sig(db: pathlib.Path) -> tuple:
    out: list[object] = [str(db)]
    for p in (db, db.with_name(db.name + "-wal")):
        try:
            st = p.stat()
            out.append((st.st_ino, st.st_size, st.st_mtime_ns))
        except OSError:
            out.append(None)
    return tuple(out)


# 常驻进程里记下「这个分片（按 _file_sig）里，这个会话没有早于 X 的消息」（没有这张表记 inf）。
# `recent` 往前翻页时 before_ts 只会越来越小，而微信的 Msg_ 表在 create_time 上没有索引：
# 不记的话，比 before_ts 新的分片每翻一页都要把这个会话的表整表扫一遍（真机一年前的一页约 0.6 s）。
# 库或 -wal 一变签名就变，旧记录自然不再命中。条目数设上限，满了清空。
_EMPTY_BEFORE_MAX = 4096
_empty_before: dict[tuple, float] = {}
_empty_lock = threading.Lock()

# 上面那张表只活在进程里：CLI 每条命令都是新进程，于是「第一次大幅往前翻」每次都要把比目标
# 新的分片逐个打开一遍（真机 6 片 × 约 28 ms）。把条目按**分片签名**落到 HOME 下的小文件，
# 下次启动读回来；签名不符（微信写过这个分片）的条目直接丢。每条存的是**分片的绝对路径**
# （读回来要靠它重算签名）、会话 md5、签名摘要与时间界，不存正文；文件 0600。会话 md5 与
# `media/<md5>/` 的目录名同级敏感，所以 `purge --chat` 会把该会话的条目剔掉（`forget_hints`），
# 整个文件也登记在 `purge.known_artifacts()` 里。读写失败、内容畸形一律忽略——它只是缓存，
# 不能影响读消息。
_HINTS_NAME = "shard_hints.json"
_HINTS_MAX = 512                 # 落盘条数（内存里仍是 _EMPTY_BEFORE_MAX）
_HINTS_SAVE_SECONDS = 30.0       # 首次立即写（CLI 跑完一条命令就退出），之后限流
_hints_loaded = False
_hints_lock = threading.Lock()
_hints_saved_at: float | None = None      # None = 本进程还没写过；首次**立即**写
# 已经在文件里的条目（读回来的、本进程写过的；键同 `_empty_before`，受 `_empty_lock` 保护）。
# `_save_hints` 只写**不在这里**的——也就是上次保存以来新学到的：常驻 MCP 进程的内存表里还留着
# 别的进程 `purge --chat`（`forget_hints`）刚从文件剔掉的会话，整张表并回去会让痕迹复活。
_hints_persisted: set[tuple] = set()
# purge 计数（文件里的 `epoch` 字段）：`forget_hints` 每剔一次就递增。这里记本进程上次读/写时看到的
# 那个值（连同文件路径——HOME 改指之后旧值不作数，按 0 算）。`_save_hints` 发现文件里的值变了，
# 说明期间别的进程 purge 过：本进程**未存盘**的条目可能正是被删会话的，整批丢掉不写回。
_hints_epoch: tuple[str, int] | None = None


def hints_path() -> pathlib.Path:
    """提示缓存文件。调用时求值：测试把 HOME_DIR 指到临时目录后要跟着走；`purge` 的产物清单
    也从这里取路径。"""
    return private.HOME_DIR / _HINTS_NAME


def hints_lock_file() -> pathlib.Path:
    """`forget_hints` 与 `_save_hints` 读-改-写互斥的锁文件（0 字节）。调用时求值，`purge` 的产物
    清单也从这里取路径。锁打在独立文件上而不是提示文件本身：`atomic_write` 每次都换 inode。"""
    return private.HOME_DIR / (_HINTS_NAME + ".lock")


@contextlib.contextmanager
def _hints_file_lock() -> Iterator[None]:
    """跨进程互斥（写法同 `tasks._file_lock`）。**不建目录**：数据目录不在时 `open` 抛
    FileNotFoundError，由调用方当作「不存」处理——purge --all 之后不许把数据目录建回来。"""
    private.refuse_container_write(hints_lock_file(), what="提示缓存锁")
    with private.open_append_private(hints_lock_file()) as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _file_epoch(data: object) -> int:
    """文件里的 purge 计数；没有这个字段的旧文件（或值畸形）视为 0。"""
    e = data.get("epoch", 0) if isinstance(data, dict) else 0
    return e if isinstance(e, int) and not isinstance(e, bool) else 0


def _hints_dir_writable() -> bool:
    """能不能落提示文件：数据目录在（不建它：purge --all 之后不许建回来），且不在微信容器里
    （`ensure_home_dirs` 的容器红线；读消息这条路径上没有别处会过那道闸）。"""
    return (private.HOME_DIR.is_dir() and not private._write_gate_refuses(private.HOME_DIR)
            and not private._write_gate_refuses(hints_lock_file()))


def _fresh_epoch() -> int:
    """一个任何进程都不可能记着的计数：纳秒时间戳（远大于逐次 +1 的旧计数）。"""
    return time.time_ns()


def _known_epoch() -> int:
    path = str(hints_path())
    return _hints_epoch[1] if _hints_epoch is not None and _hints_epoch[0] == path else 0


def hinted_chats() -> frozenset[str] | None:
    """落盘提示文件里出现的会话 md5（`purge --chat` 的核查用）。文件不在 → 空集；读不出来 → None。"""
    try:
        data = json.loads(hints_path().read_text(encoding="utf-8"))
        return frozenset(e[1] for e in data["entries"]
                         if isinstance(e, list) and len(e) == 4 and isinstance(e[1], str))
    except FileNotFoundError:
        return frozenset()
    except Exception:                    # noqa: BLE001 —— 畸形 ≡ 判不出来
        return None


def _sig_digest(sig: tuple) -> str:
    """分片签名（路径 + 库与 -wal 的 inode/大小/mtime）的摘要：落盘用，读回时重算同一份来比。"""
    return hashlib.sha1(repr(sig).encode("utf-8", "surrogatepass")).hexdigest()


def _load_hints() -> None:
    """把上次进程记下的「这片里没有更早的消息」读回来；签名不符的条目直接丢。

    **整段不许抛**：文件是别的进程写的、也可能被手工改过。`{"entries": null}`、条目里的路径
    带 NUL（`stat` 抛 `ValueError`）这类合法 JSON 此前会从 `recent()` 裸穿出去——缓存坏了
    就当没有缓存。"""
    global _hints_loaded
    with _hints_lock:
        if _hints_loaded:
            return
        _hints_loaded = True
    global _hints_epoch
    try:
        data = json.loads(hints_path().read_text(encoding="utf-8"))
        _hints_epoch = (str(hints_path()), _file_epoch(data))
        entries = data["entries"] if data.get("version") == 1 else []
        if not isinstance(entries, list):
            return
        sigs: dict[str, tuple] = {}
        for e in entries:
            if not isinstance(e, list) or len(e) != 4:
                continue
            shard, md5, digest, below = e
            if (not isinstance(shard, str) or not isinstance(md5, str)
                    or isinstance(below, bool)
                    or not (below is None or isinstance(below, int))):
                continue
            below = float("inf") if below is None else below  # null = 分片里根本没有这个会话
            sig = sigs.get(shard)
            if sig is None:
                sig = sigs[shard] = _file_sig(pathlib.Path(shard))
            if sig[1] is None or _sig_digest(sig) != digest:
                continue                 # 分片被微信写过 / 删了：这条不再可信
            with _empty_lock:
                if len(_empty_before) >= _EMPTY_BEFORE_MAX:
                    return
                key = (sig, md5)
                prev = _empty_before.get(key, float("-inf"))
                _empty_before[key] = max(prev, below)
                if below >= prev:            # 内存里的就是文件里那条：不必再写
                    _hints_persisted.add(key)
    except Exception:                    # noqa: BLE001 —— 缓存读不出来 ≡ 没有缓存
        return


def forget_hints(chat_md5s: Iterable[str]) -> None:
    """把这些会话的条目从内存表与落盘文件里剔掉（`purge --chat` 用）。失败不抛：写不回去时
    整个删掉——它只是缓存，宁可丢掉全部提示也不留下被销毁会话的 md5。

    写回时 `epoch` 递增（即使没有条目可剔）：常驻进程内存里还没存盘的条目可能正是这些会话的，
    它们下次 `_save_hints` 见到计数变了就整批丢掉（见 `_hints_epoch`）。读-改-写持
    `_hints_file_lock`，与别的进程的 `_save_hints` 互斥。文件不在或读不出来时写一个空表 +
    新计数（`_fresh_epoch`）；数据目录不在就什么都不写（不建它）。"""
    global _hints_epoch
    gone = set(chat_md5s)
    with _empty_lock:
        for key in [k for k in _empty_before if k[1] in gone]:
            del _empty_before[key]
            _hints_persisted.discard(key)
    path = hints_path()
    if not _hints_dir_writable():
        return                            # 数据目录不在：没有文件可剔，也不建它
    try:
        with _hints_file_lock():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                kept = [e for e in data["entries"]
                        if isinstance(e, list) and len(e) == 4 and e[1] not in gone]
                epoch = _file_epoch(data) + 1
            except FileNotFoundError:
                # 文件不在也要落一个新计数：否则别的进程存盘时读到「不在」= 计数 0，与它记着的
                # 初始值 0 相等，未存盘的、恰属被删会话的条目就被写回来
                kept, epoch = [], _fresh_epoch()
            except Exception:            # noqa: BLE001 —— 读不出来 / 畸形
                # 不删文件：删掉之后「文件不在」读作计数 0，记着 0 的常驻进程会把未存盘的、
                # 恰属被删会话的条目写回来。改写成空表 + 谁都没见过的计数（纳秒时间戳）。
                kept, epoch = [], _fresh_epoch()
            private.atomic_write(path, json.dumps(
                {"version": 1, "epoch": epoch, "entries": kept},
                ensure_ascii=False).encode("utf-8"))
        # 本进程内存里这些会话的条目上面已经剔掉：跟上新计数，别把自己的其它未存盘条目也丢了
        _hints_epoch = (str(path), epoch)
    except FileNotFoundError:
        return
    except Exception:                    # noqa: BLE001 —— 写不回去：只剩整个删掉这一条路
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def _save_hints() -> None:
    """把内存里**上次保存以来新学到的**条目并回文件（限流；失败不影响读消息）。

    只写新条目、不写整张内存表：文件里已有的那些由文件自己说了算——别的进程剔掉的条目
    （`forget_hints`）不许被本进程的旧内存表写回来（见 `_hints_persisted`）。新条目本身也可能
    是被删会话的（purge 之后本进程才学到、还没存）：文件的 `epoch` 与本进程记的不同时整批丢掉。

    数据目录不在就不存（不 `ensure_home_dirs()`）：purge --all 之后不许把它建回来。读-改-写持
    `_hints_file_lock`，与别的进程的 `forget_hints` 互斥。"""
    global _hints_saved_at, _hints_epoch
    now = time.monotonic()
    with _hints_lock:
        # 用 None 表示「还没写过」而不是拿 0 当哨兵：`monotonic()` 是开机时长，
        # 刚开机 30 秒内跑的那条 CLI 命令会被 30 秒限流误挡，提示一条都存不下来。
        if _hints_saved_at is not None and now - _hints_saved_at < _HINTS_SAVE_SECONDS:
            return
        _hints_saved_at = now
    with _empty_lock:
        items = [(k, v) for k, v in _empty_before.items()
                 if k not in _hints_persisted][-_HINTS_MAX:]
    if not items or not _hints_dir_writable():
        return
    path = hints_path()
    try:
        with _hints_file_lock():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                old = [e for e in data["entries"] if isinstance(e, list) and len(e) == 4]
            except FileNotFoundError:
                data, old = None, []
            except (OSError, ValueError, KeyError, TypeError):
                # 畸形：判不出期间有没有人 purge 过——未存盘的整批丢掉，文件改写成空表 +
                # 新计数（同 `forget_hints`），别的进程的未存盘条目也随之作废
                with _empty_lock:
                    for key in [k for k in _empty_before if k not in _hints_persisted]:
                        del _empty_before[key]
                epoch = _fresh_epoch()
                private.atomic_write(path, json.dumps(
                    {"version": 1, "epoch": epoch, "entries": []}).encode("utf-8"))
                _hints_epoch = (str(path), epoch)
                return
            epoch = _file_epoch(data)
            if epoch != _known_epoch():
                # 期间别的进程 purge 过：未存盘的整批丢掉（已在文件里的以文件为准），跟上新计数
                with _empty_lock:
                    for key in [k for k in _empty_before if k not in _hints_persisted]:
                        del _empty_before[key]
                _hints_epoch = (str(path), epoch)
                return
            # `below` 为 None 表示「这一片里根本没有该会话的表」（内存里是 inf）
            fresh = {(sig[0], md5): [sig[0], md5, _sig_digest(sig),
                                     None if below == float("inf") else int(below)]
                     for (sig, md5), below in items}
            merged: dict[tuple, list] = {(e[0], e[1]): e for e in old
                                         if isinstance(e[0], str) and isinstance(e[1], str)}
            for key, e in fresh.items():
                prev = merged.get(key)
                # 同一份分片（摘要相同）的两条提示取更强的那个；分片变过则直接换成新的
                if prev is not None and prev[2] == e[2] and isinstance(prev[3], (int, type(None))):
                    stronger = max(float("inf") if prev[3] is None else prev[3],
                                   float("inf") if e[3] is None else e[3])
                    e = [e[0], e[1], e[2], None if stronger == float("inf") else int(stronger)]
                merged[key] = e
            private.atomic_write(path, json.dumps(
                {"version": 1, "epoch": epoch, "entries": list(merged.values())[-_HINTS_MAX:]},
                ensure_ascii=False).encode("utf-8"))
            _hints_epoch = (str(path), epoch)
    except OSError:
        return
    with _empty_lock:
        # 写入期间又被加强过的（值变了）留着下次写
        _hints_persisted.update(k for k, v in items if _empty_before.get(k) == v)


# 按 username 精确取行时 TEXT 与 BLOB 两种存储类别都认：SQLite 里 TEXT 参数与 BLOB 值永不
# 相等，而 `text_factory = bytes` 读出来一律是 bytes，看不出微信存的是哪一种。
_ONE_NAME = "(?, ?)"


def _name_args(name: str) -> tuple[str, bytes]:
    return name, name.encode("utf-8")


def _s(v: object) -> str | None:
    if v is None:
        return None
    return v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)


def is_chat_id(s: str) -> bool:
    """wxid / 群 / 公众号 / filehelper / 退化 md5:<hex> 形态可直接当会话 id 用，无需解析。"""
    if s.startswith(messages.MD5_PREFIX):
        tail = s[len(messages.MD5_PREFIX):]
        return bool(tail) and all(c in "0123456789abcdefABCDEF" for c in tail)
    return s.endswith("@chatroom") or s.startswith(("wxid_", "gh_", "filehelper"))


def _db_matches(pattern: str, rel: str) -> bool:
    """`"message/*.db"` 匹配 `"message/message_0.db"`；其余是精确匹配。"""
    if pattern.endswith("/*.db"):
        return rel.startswith(pattern[:-4]) and rel.endswith(".db")   # 留下 "message/"
    return pattern == rel


class MessageReader:
    """按账号读取消息。只读微信目录；解密副本用后即焚。"""

    def __init__(self, acct: str) -> None:
        self.acct = acct
        # passphrase **惰性**取（见 `passphrase`）：构造 reader 不碰密钥缓存。
        self._passphrase: bytes | None = None
        self.self_wxid = private.bare_wxid(acct)
        self._contacts_all: list[dict] | None = None   # 实例级缓存，见 _contacts_all_cached
        self._probed: set[tuple[str, str, str]] = set()   # (rel, capability, only or table)
        self._drifted: dict[tuple[str, str, str], errors.SchemaDrift] = {}
        self._drift: list[errors.SchemaDrift] = []        # 本次实例见过的漂移（T5 读）
        # 非漂移成因的源级降级（F2，T8 复审）：`_drift` 只装 SchemaDrift，而「文件在、
        # 解不开」是 DecryptError——不记的话会话名静默落 `md5:<hex>`，用户只知道名字丢了
        # 一些，不知道去修哪个库。`collect_degradations` 把两者合并成 degraded 条目。
        self._source_notes: list[tuple[str, str]] = []
        # 上一次 `iter_all` 的回看游标：{(shard, chat_md5): 下一个位置}。由导出在数据
        # 提交后落盘；在这里初始化，是为了让「fake reader 忘了它」变成响亮的
        # AttributeError，而不是静默地永远不推进游标。
        self.audit_marks: dict[tuple[str, str], int] = {}
        # 上一次 `iter_all` 跳过的分片：[(rel, 异常)]。`sync` 据异常类型判断要不要本轮内重试。
        self.skipped_shards: list[tuple[str, errors.DecryptError]] = []

    def _contacts_all_cached(self) -> list[dict]:
        """**全量**联系人（不带 `LIMIT`）。同一 reader 生命周期内只解密一次 contact.db
        （resolve_chat + display_name 常在同一次工具调用里先后执行）。

        **必须全量**：真机 contact 表 12,799 行，而 `resolve_chat` / `display_name` 都扫它。
        取前 5000 行（按 `remark, nick_name` 排序）会让窗口外的 **61%** 联系人按真名解析不出来
        ——`recent --contact X` / `search --contact X` / `chat export --chat X` 全线失效，
        展示名静默回落裸 id。与 `roster()` 同源同理由（见它那句「**不带 limit**」）。

        （原实现是 `contacts(limit=5000)`，而 docstring 已自称「全量」——名与实不符。）
        """
        if self._contacts_all is None:
            self._contacts_all = self.contacts(limit=None)   # **必须显式传 None**：不传就是默认 200
        return self._contacts_all

    def _contact_memo(self, key: tuple, compute: Callable[[], Any]) -> Any:
        """跨调用复用 contact.db 的读取结果（见模块级 `_contact_cache`）。

        这次计算里记下了漂移或源级降级的**不缓存**：降级说明挂在 reader 实例上，命中缓存的
        下一次调用拿不到它，名字静默回落 wxid 却没有 degraded——宁可再读一次库。
        """
        sig = _file_sig(private.db_storage(self.acct) / "contact/contact.db")
        with _contact_lock:
            hit, val = _cache_get(sig, key)
        if hit:
            return val
        notes = len(self._drift) + len(self._source_notes)
        val = compute()
        if len(self._drift) + len(self._source_notes) == notes:
            with _contact_lock:
                _cache_put(sig, key, val)
        return val

    @property
    def passphrase(self) -> bytes:
        """第一次真正要解密时才读密钥缓存。

        此前在 `__init__` 里读：构造 reader 就需要密钥，于是只碰本地索引的用例（contact 已是
        chat_id 的 `get_message_context`、工作台 `/api/media`、只为收降级而访问 `ctx.reader`）
        也得在每个调用方各自绕开构造——同一条规则守在 N 处，下一个调用方照漏。缓存不在时
        照旧抛 `KeyNotFound`，只是时机挪到首次 `_open`。
        """
        if self._passphrase is None:
            self._passphrase = keys.get_passphrase(self.acct)
        return self._passphrase

    @contextlib.contextmanager
    def _open(self, rel: str) -> Iterator[decrypt.ReadConnection]:
        db = private.db_storage(self.acct) / rel
        if not db.exists():
            raise DataNotFound(f"{db} 不存在")
        with decrypt.open_db(db, self.passphrase) as con:
            con.text_factory = bytes   # 库内 TEXT 含非 UTF-8 字节，统一按 bytes 取
            yield con

    def prewarm_keys(self) -> int:
        """预先派生会话、联系人、表情与各消息分片的密钥（见 `decrypt.prewarm_keys`）。"""
        ds = private.db_storage(self.acct)
        return decrypt.prewarm_keys([ds / "session" / "session.db", ds / "contact" / "contact.db",
                                     ds / "emoticon" / "emoticon.db",
                                     *private.message_shards(self.acct)], self.passphrase)

    def _check(self, capability: str, rel: str, con: decrypt.ReadConnection, *,
               table: str | None = None, only: str | None = None) -> None:
        """校验该能力在**这个库**上的声明，缺了抛 `SchemaDrift`。

        缓存键含表名：`Msg_*` 的真名是 md5，同一个 capability 在不同分片上对应不同的表。

        通配声明（`Msg_*`）的抽样规则：调用方先把该库里真实存在的匹配表名传进来
        （`table=`）；一条也没有时调用方**不该调这个方法**——那是「没有消息」而不是
        「结构漂移」（spec §4 的陷阱）。

        `only=` 只校验**这一张表**的声明：`roster` 要逐源降级（T4），没有它一次调用
        会走完该能力的全部声明、第一条漂移就抛，后面的源永远记不上（`chat_room` 与
        `contact` 物理无关，少一个仍有另一个）。

        **漂了也要按类型重抛（`_drifted`）**：结论是实例级缓存的，命中就静默放行的话，
        第二次调用会绕开 guard、撞上后面那条裸 SQL——抛的是 `sqlite3.OperationalError`
        而不是 `SchemaDrift`（同一个 reader 上第二次 `roster()` 就是这种形状）。
        """
        key = (rel, capability, only or table or "")
        if key in self._probed:
            return
        if key in self._drifted:               # 探过且漂了：重抛同一个漂移，不重新探
            raise self._drifted[key]
        for req in schema.CAPABILITIES[capability]:
            if not _db_matches(req.db, rel):
                continue                       # 这条声明属于另一个库
            if only is not None and req.table != only:
                continue                       # 只校验这一张表的声明（roster 逐源降级）
            # `table=` 只对**通配**声明有意义（`Msg_*` 的真名运行时才知道）；
            # 精确表名的声明用它自己的表名——否则探 chat_room 时会拿这个名字
            # 去探 name2id 的声明，得到的是无关的结论。
            effective = (table or req.table) if req.table.endswith("*") else req.table
            result = schema.probe(con, req, effective)
            if not result.ok:
                # 报 `effective` 而不是 `table or req.table`：`Name2Id` 缺了的时候
                # 后者会点名 `Msg_<md5>`——一张**存在**的表，用户会查错方向。
                drift = errors.SchemaDrift(capability, rel, effective,
                                           result.missing_columns)
                # 漂移单独存一份（不进 `_probed`，否则重抛那条分支永远走不到）——
                # 它同时也是缓存：同一个库里不必反复探。
                self._drifted[key] = drift
                self._record_drift(drift)
                raise drift
        self._probed.add(key)

    def _record_source_degrade(self, capability: str, rel: str) -> None:
        """记一条**非漂移**的源级降级（F2，T8 复审）。同一 `(capability, rel)` 只记一条。"""
        if (capability, rel) not in self._source_notes:
            self._source_notes.append((capability, rel))

    def _record_drift(self, drift: errors.SchemaDrift) -> None:
        """把漂移记进 `self._drift`（T5 读），**同一 `(capability, table)` 只记一条**。

        `_check` 的缓存键含 `rel`，而 `_drift` 的粒度是 `(capability, table)`：重抛那条
        路径不会再记一次，真正的重复来自多分片——`username_pool` 逐片探（每片一条
        `message/*.db` 声明），两片都缺 `Name2Id` 说的是同一件事，不去重用户就看到两行
        一样的降级说明（T5 的去重只是兜底，不该靠它兜）。
        """
        if not any(d.capability == drift.capability and d.table == drift.table
                   for d in self._drift):
            self._drift.append(drift)

    # ---------- 会话 / 联系人 ----------

    def username_pool(self) -> set[str]:
        """全部已知用户名（session + contact + 各分片 Name2Id），供 md5 反查。

        **降级的能力**：源之间彼此独立，缺一个仍有其余（spec §6）——漂移的那一支跳过，
        继续用剩下的。抛在这里等于让「少一个源」变成「什么都查不到」。
        """
        pool: set[str] = {self.self_wxid, "filehelper"}
        for rel, sql in (("session/session.db", "SELECT username FROM SessionTable"),
                         ("contact/contact.db", "SELECT username FROM name2id")):
            try:
                with self._open(rel) as con:
                    self._check("username_pool", rel, con)
                    pool |= {u.decode("utf-8", "replace")
                             for (u,) in con.execute(sql) if isinstance(u, bytes)}
            except (DataNotFound, errors.SchemaDrift):
                continue
            except errors.DecryptError:
                # EA-079 + F2（T8 复审）：纯名字源「文件在、**解不开**」（换钥/半截文件/
                # 损坏）→ 跳过（池子仍有其余源，解析不出的会话走既有的 `md5:<hex>` 回落），
                # 但**留一条降级记录**（非漂移成因）——否则这次降级对用户完全不可见。
                self._record_source_degrade("username_pool", rel)
                continue
        for shard in private.message_shards(self.acct):
            rel = f"message/{shard.name}"
            try:
                with self._open(rel) as con:
                    self._check("username_pool", rel, con)
                    pool |= {u.decode("utf-8", "replace")
                             for (u,) in con.execute("SELECT user_name FROM Name2Id")
                             if isinstance(u, bytes)}
            except (DataNotFound, errors.SchemaDrift):
                continue
            except errors.DecryptError:
                # 分片源解不开也跳过并记降级（第十轮）：此前这里照抛，理由是「跳过会让时间线静默
                # 出现空洞」——而读消息的路径各自还会打开这个分片：`iter_all` 跳过它并记一条
                # `messages` 降级（全部分片都坏时照抛），`recent` 等照常抛。在这里抛只会让
                # 「一个分片坏了」连带其余分片的导出一起中止。
                self._record_source_degrade("username_pool", rel)
                continue
        return pool

    def md5_map(self) -> dict[str, str]:
        """md5(chat_username) -> chat_username。"""
        return {messages.md5_of(u): u for u in self.username_pool()}

    def contacts(self, query: str | None = None, limit: int | None = 200) -> list[dict]:
        """联系人搜索：备注/昵称/微信号模糊匹配。

        `limit=None` → **不拼 `LIMIT`**（取全量）。`_contacts_all_cached` 用它：真机 contact 表
        有 12,799 行，而 `resolve_chat` / `display_name` 都扫这份数据——取窗口会让**窗口外的
        联系人按真名解析不出来**（实测窗口外抽 40 条，`resolve_one` 命中 0）。

        结果跨调用复用（`_contact_memo`，contact.db 一变就作废）；返回的是副本，调用方改了也
        不会污染缓存。
        """
        rows = self._contact_memo(("contacts", query or None, limit),
                                  lambda: self._contacts_uncached(query, limit))
        return [dict(r) for r in rows]

    def _contacts_uncached(self, query: str | None, limit: int | None) -> list[dict]:
        with self._open("contact/contact.db") as con:
            self._check("contacts", "contact/contact.db", con)
            sql = ("SELECT username, alias, remark, nick_name FROM contact "
                   "WHERE COALESCE(delete_flag,0)=0")
            args: list = []
            if query:
                escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                sql += (" AND (remark LIKE ? ESCAPE '\\' OR nick_name LIKE ? ESCAPE '\\'"
                        " OR alias LIKE ? ESCAPE '\\' OR username LIKE ? ESCAPE '\\')")
                args = [f"%{escaped}%"] * 4
            sql += " ORDER BY remark, nick_name"
            if limit is not None:            # None = 全量（见 docstring）
                sql += " LIMIT ?"
                args.append(limit)
            out = []
            for u, alias, remark, nick in con.execute(sql, args):
                u, remark, nick, alias = _s(u), _s(remark), _s(nick), _s(alias)
                if u is None:
                    continue                 # 没有 username 的行既不能解析也不能展示
                out.append({"username": u, "display": remark or nick or u,
                            "remark": remark, "nick_name": nick, "alias": alias,
                            "kind": ("group" if messages.is_group_chat(u)
                                     else "official" if u.startswith("gh_") else "direct")})
            return out

    _NAME_FIELDS = ("display", "remark", "nick_name", "alias", "username")

    @classmethod
    def _blobs_of(cls, rows: list[dict]) -> list[str]:
        """每行的名字字段（小写）用 NUL 连成一串：子串匹配一行只要一次 `in`，不必逐字段 `.lower()`。
        NUL 不会出现在名字里，所以不含 NUL 的查询词不可能跨字段误中。"""
        return ["\x00".join(v.lower() for f in cls._NAME_FIELDS if (v := c.get(f)))
                for c in rows]

    def _name_index(self) -> tuple[list[dict], list[str]]:
        """`(联系人行, 与行逐一对应的小写名字串)`，两者在同一份缓存条目里一起建、一起存。

        `resolve_chat` 每次工具调用都扫整份通讯录，真机 1.2 万行，逐行 `.lower()` 占了
        `get_recent_messages` 近八成时间。条目按 contact.db 签名缓存（`_contact_memo`，签名一变
        就作废），行与名字串由同一次 `build` 产出——不会出现「别的签名下读到的行」配「这个签名
        下建的名字串」；这次读取记过漂移或降级时 `_contact_memo` 不入跨调用缓存。
        """
        def build() -> tuple[list[dict], list[str]]:
            self._contacts_all = None                # 丢掉实例上可能在更早签名下读的那份，按当前签名重读
            rows = [dict(c) for c in self._contacts_all_cached()]   # 缓存条目自带一份，不与实例共用行对象
            return rows, self._blobs_of(rows)
        if self._drift or self._source_notes:        # 本实例已记过降级：不进跨调用缓存，也不读缓存
            return build()
        return self._contact_memo(("name_index",), build)

    def resolve_chat(self, name_or_id: str) -> list[dict]:
        """把口述名字解析成会话 id 候选（子串、忽略大小写；与 `contacts(query)` 同口径）。"""
        q = name_or_id.lower()
        if q and "\x00" not in q:
            rows, blobs = self._name_index()
            return [dict(c) for c, blob in zip(rows, blobs) if q in blob]   # 副本：不让调用方改到缓存
        rows = self._contacts_all_cached()
        # 没有预计算的名字串（空查询词、含 NUL）：逐字段短路，避免为每个联系人建小写列表和生成器。
        matches = []
        for c in rows:
            for field in self._NAME_FIELDS:
                if (value := c.get(field)) and q in value.lower():
                    matches.append(c)
                    break
        return matches

    def resolve_one(self, name_or_id: str, *, prefer_exact: bool = True) -> tuple[str | None, list[dict]]:
        """名字/ID → 唯一会话 id。返回 (chat_id, 候选列表)；唯一命中时 chat_id 非 None。

        子串命中里若**恰好一个**的某个名字（备注 / 昵称 / 微信号 / username / 展示名）与输入整串相等
        （同样忽略大小写），直接选它——「同事1」不必为「同事10」们再确认一轮；两个及以上整串相等
        才是真歧义，候选只列这几个。没有整串相等时按子串候选走。
        """
        if is_chat_id(name_or_id):
            return name_or_id, []
        cands = self.resolve_chat(name_or_id)
        if len(cands) <= 1:
            return (cands[0]["username"] if len(cands) == 1 else None), cands
        q = name_or_id.lower()
        exact = [c for c in cands if any(c.get(k) and c[k].lower() == q for k in self._NAME_FIELDS)]
        # 销毁操作只认显式 ID 或唯一候选，不能用昵称压过另一人的备注。
        if not prefer_exact:
            # 自定义 username（不以 wxid_ 开头）过不了 is_chat_id：整串等于 username 才算显式 ID，
            # 否则候选里给出的 username 重试也永远解析不出来。别人的名字也整串相等时仍算歧义。
            # 与上面的整串匹配同样忽略大小写；返回的是库里的规范 username，不是用户输入的写法。
            if len(exact) == 1 and exact[0]["username"].lower() == q:
                return exact[0]["username"], []
            return None, cands
        if len(exact) == 1:
            return exact[0]["username"], []
        return None, exact or cands

    def display_name(self, chat_id: str) -> str:
        """实例里已有全量联系人就直接查；没有就只读这一个人——真机全表 1.2 万行，为一个名字
        读一遍要约 0.5 s。规则与 `contacts()` 相同：备注 > 昵称 > username。"""
        if self._contacts_all is not None:
            return next((c["display"] for c in self._contacts_all
                         if c["username"] == chat_id), chat_id)
        return self._contact_memo(("display", chat_id), lambda: self._display_uncached(chat_id))

    def display_names(self, chat_ids: Iterable[str]) -> dict[str, str]:
        """批量版 `display_name`：缓存里没有的那些**一次**读 contact.db 取齐（逐个取每个都要开一次库，
        检索结果一页常跨十几个会话）。规则、缓存与漂移口径同 `display_name`。"""
        ids = list(dict.fromkeys(chat_ids))
        if len(ids) <= 1:
            return {c: self.display_name(c) for c in ids}
        if self._contacts_all is not None:
            # 与 display_name 同样取首行，一次扫描替代每个 ID 各扫一遍。
            names = {}
            for row in self._contacts_all:
                names.setdefault(row["username"], row["display"])
            return {c: names.get(c, c) for c in ids}
        sig = _file_sig(private.db_storage(self.acct) / "contact/contact.db")
        out: dict[str, str] = {}
        with _contact_lock:
            for c in ids:
                hit, name = _cache_get(sig, ("display", c))
                if hit:
                    out[c] = name
        missing = [c for c in ids if c not in out]
        if not missing:
            return out
        notes = len(self._drift) + len(self._source_notes)
        got = self._displays_uncached(missing)
        if len(self._drift) + len(self._source_notes) == notes:
            with _contact_lock:
                for c, name in got.items():
                    _cache_put(sig, ("display", c), name)
        out.update(got)
        return {c: out[c] for c in ids}

    def _displays_uncached(self, chat_ids: list[str]) -> dict[str, str]:
        found = {c: c for c in chat_ids}
        with self._open("contact/contact.db") as con:
            self._check("contacts", "contact/contact.db", con)
            for i in range(0, len(chat_ids), 400):          # 变量上限：每个名字占两个参数
                part = chat_ids[i:i + 400]
                marks = ",".join("?, ?" for _ in part)
                args = [a for c in part for a in _name_args(c)]
                for u, remark, nick in con.execute(
                        "SELECT username, remark, nick_name FROM contact "
                        f"WHERE COALESCE(delete_flag,0)=0 AND username IN ({marks})", args):
                    if (name := _s(u)) in found:
                        found[name] = _s(remark) or _s(nick) or name
        return found

    def _display_uncached(self, chat_id: str) -> str:
        with self._open("contact/contact.db") as con:
            self._check("contacts", "contact/contact.db", con)
            for u, remark, nick in con.execute(
                    "SELECT username, remark, nick_name FROM contact "
                    f"WHERE COALESCE(delete_flag,0)=0 AND username IN {_ONE_NAME}",
                    _name_args(chat_id)):
                if _s(u) == chat_id:
                    return _s(remark) or _s(nick) or chat_id
        return chat_id

    def roster(self) -> list[roster.RosterRow]:
        """本账号的显示名名册。**逐源降级**（spec §6）：`chat_room` 与 `contact` 在物理上
        无关，少一个仍有另一个——整体降级会把「还能给你群昵称」白白丢掉。

        漂移记进 `self._drift`（不抛），由调用方（usecases）决定怎么呈现。
        两次查询在同一次 contact.db 解密里完成，由 `_open` 管理生命周期。
        名册的**规则**不在这里——`roster.build_rows` 是全项目唯一那份。
        """
        return list(self._contact_memo(("roster",), lambda: self._roster_rows(None)))

    def roster_for(self, chat_id: str) -> list[roster.RosterRow]:
        """只算一个会话要用的名册行：这个群的成员（私聊就是对方一人）及其联系人信息。

        `recent` 只换一个会话的发送者名，却要解析全部群的成员表（真机 230 个群约 1.4 s）。
        结果是 `roster()` 里该会话那部分的超集，规则同为 `roster.build_rows`。
        """
        return list(self._contact_memo(("roster_for", chat_id), lambda: self._roster_rows(chat_id)))

    def _roster_rows(self, only_chat: str | None) -> list[roster.RosterRow]:
        groups: dict[str, list[tuple[str, str | None]]] = {}
        contacts: dict[str, tuple[str | None, str | None]] = {}
        with self._open("contact/contact.db") as con:
            # 源一：群成员与群昵称（`name2id` 被下一条 SQL 的 JOIN 用到，属同一个源）
            try:
                self._check("roster", "contact/contact.db", con, only="chat_room")
                self._check("roster", "contact/contact.db", con, only="name2id")
                # chat_room.id → name2id.rowid → 群 username（实测 3/3 相等，spec §2.1）
                sql = ("SELECT n.username, cr.ext_buffer FROM chat_room cr "
                       "JOIN name2id n ON n.rowid = cr.id")
                args: tuple = ()
                if only_chat is not None:
                    sql, args = sql + f" WHERE n.username IN {_ONE_NAME}", _name_args(only_chat)
                for username, blob in con.execute(sql, args):
                    chat_id = _s(username)
                    if chat_id:
                        groups[chat_id] = roster.parse_members(
                            blob if isinstance(blob, bytes) else None)
            except errors.SchemaDrift:
                pass                      # 群昵称不可用；私聊行仍可产出
            # 源二：全部联系人（私聊行 + 群成员的名字来源）
            try:
                self._check("roster", "contact/contact.db", con, only="contact")
                # **不带 limit**：真实 contact 表有 12,782 行——任何窗口都会让名册静默漏人
                # （spec §2.6；`_contacts_all_cached()` 当年取前 5000 行就是这么漏的）。
                # 只算一个会话时按名单精确取（对方本人 + 群成员），名单之外的人用不上。
                sql = ("SELECT username, remark, nick_name FROM contact "
                       "WHERE COALESCE(delete_flag,0)=0")
                args = ()
                if only_chat is not None:
                    names = {only_chat, *(k for ms in groups.values() for k, _ in ms if k)}
                    args = tuple(a for n in sorted(names) for a in _name_args(n))
                    sql += f" AND username IN ({','.join('?' * len(args))})"
                for u, remark, nick in con.execute(sql, args):
                    key = _s(u)
                    if key:
                        contacts[key] = (_s(remark), _s(nick))
            except errors.SchemaDrift:
                pass                      # 备注/昵称不可用；群昵称仍可产出
        return roster.build_rows(groups, contacts)

    def sticker_captions(self) -> dict[str, str]:
        """`md5 → 中文名`，来自 `emoticon/emoticon.db`。

        **降级的能力**（与 `roster()` 同一条理由）：库缺失、结构漂移、解密失败——
        一律返回空表，绝不抛。贴纸没有名字仍要能导出，只是回落短 ID。

        `language_` 实测**全是 `'default'`**（925/925），不是 `'zh_cn'`——这是微信
        自己的表，语言列名与 XML 里 `desc` 的多语言结构不是一回事。仍按
        `language_='default'` 精确筛：漏筛会把同一 md5 因未来多语言而重复计入。

        调用方**只需调一次**：925 行的载入成本很低，但导出循环里每批调一次是浪费。
        `iter_all` 那条路径由调用方在循环外取好再传下去（见 usecases）。
        """
        out: dict[str, str] = {}
        try:
            with self._open("emoticon/emoticon.db") as con:
                self._check("stickers", "emoticon/emoticon.db", con)
                for md5, caption in con.execute(
                        "SELECT md5_, caption_ FROM kStoreEmoticonCaptionsTable "
                        "WHERE language_='default'"):
                    k, v = _s(md5), _s(caption)
                    if k and v:
                        out[k.lower()] = v
        except (DataNotFound, errors.SchemaDrift, errors.AgentWeChatError, sqlite3.Error):
            return {}
        return out

    def _apply_roster(self, chat_id: str, msgs: list[Message]) -> list[Message]:
        """把发送者换成名册里的显示名。

        **只给 `recent` 用**。不要挂到 `_decode_row` 或 `iter_all` 上：那条路径的产物
        要写进索引库，而索引库侧是由查询时的 join 统一覆盖的——在这里换名会让新导出
        存名字、存量存 wxid，两边分道扬镳（spec §6、§7）。

        名册是**富化**：`contact.db` 缺失 / 解不开 / 没权限时回落原消息列表，不让整个
        `recent` 失败（与 `_display_or_id` 同一判据）。`SchemaDrift` 已由逐源 `_check`
        记进 `_drift`；其它源级失败记成 source note，随既有的 degraded 通道出去。
        """
        try:
            mapping = {(c, k): d for c, k, d in self.roster_for(chat_id)}
        except errors.SchemaDrift:
            return msgs
        except (errors.AgentWeChatError, sqlite3.Error):
            self._record_source_degrade("roster", "contact/contact.db")
            return msgs
        out: list[Message] = []
        for m in msgs:
            name = mapping.get((chat_id, m.sender_id or ""))
            out.append(dataclasses.replace(m, sender_name=name) if name else m)
        return out

    # ---------- 消息 ----------

    def _name2id(self, con: decrypt.ReadConnection) -> dict[int, str]:
        return {rowid: name for rowid, u in con.execute("SELECT rowid, user_name FROM Name2Id")
                if (name := _s(u)) is not None}

    def _shard_tables(self, con: decrypt.ReadConnection, chat_md5: str | None) -> list[str]:
        if chat_md5:
            return [f"Msg_{chat_md5}"] if con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (f"Msg_{chat_md5}",)).fetchone() else []
        return [r[0].decode() for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%' ORDER BY name")]

    def _decode_row(self, lid: int, ltype: int, sender: int | None, ts: int,
                    mc: bytes | str | None, ct: int | None, md5hex: str,
                    chat_map: Mapping[str, str], n2i: Mapping[int, str],
                    sticker_names: Mapping[str, str] | None = None,
                    shard: str = "") -> Message:
        """单行解码：压缩、类型掩码、群前缀、媒体提示。所有读取路径共用此函数。"""
        return self._decode_row_raw(lid, ltype, sender, ts, mc, ct, md5hex, chat_map, n2i,
                                    sticker_names=sticker_names, shard=shard)[0]

    def _decode_row_raw(self, lid: int, ltype: int, sender: int | None, ts: int,
                        mc: bytes | str | None, ct: int | None, md5hex: str,
                        chat_map: Mapping[str, str], n2i: Mapping[int, str],
                        sticker_names: Mapping[str, str] | None = None,
                        shard: str = "") -> tuple[Message, str | None]:
        """同 `_decode_row`，同时返回**解压后的原始文本**（未剥群前缀 / 未替换占位），
        让导出管道复用同一次 zstd 解压（图片/视频 XML 与 appmsg 载荷都从它取）。
        解压失败时原始文本为 None（`_decode_row` 已记过降级）。"""
        # 源表的 `create_time` 可空。`row_key` 把 NULL 记成 0，这里用同一口径：留着 None 的话
        # `messages.ts NOT NULL` 会让这一行每轮导出都失败（水位线推不过去），`recent` 的排序
        # 也会在 None 与 int 之间抛 TypeError。
        ts = int(ts) if ts is not None else 0
        chat_id = chat_map.get(md5hex) or messages.degraded_chat_id(md5hex)
        try:
            content = raw_content = _decode_content(mc, ct)
        except errors.DecryptError:
            # 一条坏帧只坏这一条：此前它让 `iter_all` 整轮中止（水位线推不过去，之后永远导不进）、
            # `recent` 整页失败。占位正文 + 一条源级降级，不静默。
            content = UNDECODABLE
            raw_content = None
            self._record_source_degrade("message_content", f"message/{shard}" if shard else "")
        t = ltype & 0xffffffff
        sender_u, sender_name = (n2i.get(sender) if sender is not None else None), None
        if messages.is_group_chat(chat_id) and content:
            head, sep, rest = content.partition(":\n")
            if sep and head and "\n" not in head:   # 群消息 "<X>:\n正文" 前缀
                if t == messages.TYPE_TEXT:
                    # 真机计数核实：自己发的群文本**全部不带**前缀，别人发的**全部带**且 head 恒等于
                    # Name2Id 解出的发送者。所以自己发的不剥（否则「提醒:\n明天开会」被拆成
                    # sender=提醒、正文被削）；解得出发送者时只在 head 等于它时剥；解不出才按 head 认。
                    if sender_u is None or (sender_u != self.self_wxid and head == sender_u):
                        sender_u, sender_name, content = head, head, rest
                elif head.endswith("@chatroom"):
                    # 非文本：head 是群 id 的**残留**前缀（实测 1,952 条，全是 10000），
                    # 只剥正文、**不当发送者**——head 是群 id，当成 sender 会污染 sender_id。
                    # 收窄到 @chatroom 形态是因为唯一的假阳性（群 appmsg 的标题自带 ":\n"）
                    # 其 head 是 XML：放成「非文本一律剥」会把那条的标题削掉（实测 1 条）。
                    # 剥掉后正文若整段是 XML，下面的兜底会把它换成占位符（R9）。
                    content = rest
        # 贴纸：`content` 变成可读串，`media_hint` **不动**（spec D5）。
        # XML 只在这里解一次——`iter_all` 走同一条路径，所以索引里的 content
        # 与实时 `recent` 是一致的，不会一个显示标识一个显示 `[sticker]`。
        sticker_md5 = None
        if t == messages.TYPE_STICKER:
            ref = media.extract_sticker_ref(t, content)
            if ref is not None:
                sticker_md5, name, _pack = ref
                name = name or (sticker_names or {}).get(sticker_md5)
                content = messages.sticker_display(sticker_md5, name)
        hint = _media_hint(t, content)
        if t == messages.TYPE_TEXT:
            body = content
        elif sticker_md5:
            # 贴纸的 content 已是显示串（上面那段），**不能用 hint**：hint 是类型标记，
            # 两列语义不同（spec D5）。没有合法 md5 时不走这支，回落下面的 `[sticker]`。
            body = content
        elif hint:
            body = hint
        else:
            # 非文本的正文若整段是 XML，一律给类型占位符，别把 XML 喂给上层。
            # **判据是 `"<"` 而不是 `"<?xml"`**：真机群 sysmsg 里带 `<?xml` 声明的只有 1 行，
            # 根直接是 `<sysmsg …>` 的有 1,960 行——只认声明会把多数派放过去（实测共 2,221 行）。
            # 这里只到得了 `hint is None` 的类型（10000/10002）；人类文本走上面那条分支，
            # 所以「有人粘了一段 HTML」「有人写 `<video>就能显示hdr`」那 18 行不受影响。
            body = (content if content and not content.startswith("<")
                    else f"[{_type_name(t)}]")
        return Message(chat_id=chat_id, shard="", local_id=lid, ts=ts,
                       msg_type=t, type_name=_type_name(t), sender_id=sender_u,
                       sender_name=sender_name, is_self=(sender_u == self.self_wxid),
                       content=body, media_hint=hint, sticker_md5=sticker_md5), raw_content

    def _read_rows(self, con: decrypt.ReadConnection, table: str, shard: str, md5hex: str,
                   chat_map: Mapping[str, str], n2i: Mapping[int, str],
                   order_desc: bool = False, limit: int | None = None,
                   sticker_names: Mapping[str, str] | None = None,
                   before_ts: int | None = None) -> list[Message]:
        sql = (f"SELECT local_id, local_type, real_sender_id, create_time, "
               f"message_content, WCDB_CT_message_content FROM '{table}'")
        params: tuple = ()
        desc = " DESC" if order_desc else ""
        # 一律按**时间**取（次键 local_id）。此前只有带 before_ts 的翻页按时间，首页按 local_id
        # （主键，只读 N 行）：local_id 与时间顺序不一致（历史迁移、补同步）时，首页会混进
        # 「编号新、时间旧」的行，续读位置被它拉到很早，时间夹在中间的消息从此翻不到——与
        # 「页与页不重复不漏」的承诺相反（合成复现：local_id 1–5 对应 ts 100–500、local_id 6 的
        # ts=50，limit=3 的首页是 6/4/5，下一页为空，1–3 永远读不到）。create_time 上没有索引，
        # 代价是每次扫该会话在这一分片里的整张表（合成加密库实测：2 万行约 +40 ms，10 万行约
        # +250 ms）；`sort_seq` 有索引但只是「约等于」时间，拿它排序同样可能漏。
        ts_expr = "COALESCE(create_time, 0)"    # 源表可空；与 `_decode_row` 把 NULL 记成 0 同口径
        if before_ts is not None:
            sql += f" WHERE {ts_expr} < ?"
            params = (int(before_ts),)
        sql += f" ORDER BY {ts_expr}{desc}, local_id{desc}"
        if limit:
            sql += f" LIMIT {int(limit)}"
        out = []
        for lid, ltype, sender, ts, mc, ct in con.execute(sql, params):
            m = self._decode_row(lid, ltype, sender, ts, mc, ct, md5hex, chat_map, n2i,
                                 sticker_names=sticker_names, shard=shard)
            m.shard = shard
            m.msg_key = messages.row_key(self.acct, md5hex, shard, m.local_id, m.ts)
            out.append(m)
        return out

    def recent(self, chat_id: str, limit: int = 50,
               before_ts: int | None = None) -> list[Message]:
        """某会话最近 N 条（时间正序）。分片按时间分区 → 从最新分片起查，够数即停。

        before_ts（unix 秒，不含）：只取它之前的消息——往前翻页用。
        """
        # EA-080：入口即早退，避免 limit <= 0 时不拼 SQL LIMIT 触发全表扫描与解码。
        if limit <= 0:
            return []
        md5hex = messages.chat_md5(chat_id)
        chat_map = {md5hex: chat_id}
        if before_ts is not None:
            _load_hints()                      # 上次进程记下的「这片里没有更早的」
        pieces: list[Message] = []
        learned = False                              # 这一趟有没有学到新的「这片是空的」
        bound = float("inf") if before_ts is None else before_ts
        for shard in reversed(private.message_shards(self.acct)):
            sig = (_file_sig(shard), md5hex)
            with _empty_lock:
                if _empty_before.get(sig, float("-inf")) >= bound:
                    continue        # 已知这一片里没有早于 bound 的消息：不必再开库
            got: list[Message] = []
            with self._open(f"message/{shard.name}") as con:
                tables = self._shard_tables(con, md5hex)
                if tables:          # 空 = 该会话在这分片里没有消息，**不是**漂移（spec §4）
                    self._check("messages", f"message/{shard.name}", con, table=tables[0])
                    # EA-017：Name2Id 只在这张表的行解码里用——挪进 `if`。无条件读它时，
                    # 「目标会话不在本分片」的分片（`tables` 为空）照样会去碰 Name2Id，
                    # 缺那张表的分片就抛裸 sqlite 错误（守卫白设）。
                    n2i = self._name2id(con)
                for table in tables:
                    got += self._read_rows(con, table, shard.name, md5hex, chat_map,
                                           n2i, order_desc=True, limit=limit,
                                           sticker_names=None, before_ts=before_ts)
            if not got:
                empty_below = bound if tables else float("inf")
                with _empty_lock:
                    if len(_empty_before) >= _EMPTY_BEFORE_MAX:
                        _empty_before.clear()
                        _hints_persisted.clear()
                    # pop 再插：落盘时只留最后 _HINTS_MAX 条，最近用到的排到最后才不被截掉
                    below0 = _empty_before.pop(sig, float("-inf"))
                    _empty_before[sig] = max(below0, empty_below)
                    _hints_persisted.discard(sig)        # 新学到的（或加强了）：下次保存要写
                learned = True
            pieces += got
            if len(pieces) >= limit:
                break
        # 只有真的读到贴纸才去解密 `emoticon.db`（无贴纸会话不再白付一次快照+解密）；
        # 名字只补 XML 没带名字的那些（content 仍是短 ID 形态的），与 `_decode_row` 同口径。
        if any(m.msg_type == messages.TYPE_STICKER and m.sticker_md5 for m in pieces):
            captions = self.sticker_captions()
            if captions:
                pieces = [
                    dataclasses.replace(
                        m, content=messages.sticker_display(m.sticker_md5, captions[m.sticker_md5]))
                    if (m.sticker_md5 in captions and
                        m.content == messages.sticker_display(m.sticker_md5, None))
                    else m
                    for m in pieces]
        # 一趟扫描学到的提示**一次写盘**：放到循环里逐片写的话，30 s 的限流会让这次跳转
        # 只存下第一片，其余几片下次还要重开（实测只落下 1/6 条，跨进程提速几乎为零）。
        if learned and before_ts is not None:
            _save_hints()
        # EA-016：排序键此前只有 `m.ts`——扫描是 `ORDER BY local_id DESC`（`order_desc=True`），
        # 稳定排序会让同秒的两条保持**降序**到达序（「后发的在前」），与「时间正序」的契约、
        # 与索引侧（`ORDER BY ts`）都不一致。加 `local_id` 作次键：先发的在前，且确定。
        pieces.sort(key=lambda m: (m.ts, m.local_id))
        # EA-080：`[-0:]` 是**全量**切片（`-0 == 0`）——`limit=0` 必须返回空列表，
        # 与 `if limit:` 的「0 = 不拼 LIMIT」在 SQL 侧的口径分开写清楚。
        if limit <= 0:
            return []
        return self._apply_roster(chat_id, pieces)[-limit:]

    def _export_piece(self, row: tuple, *, shard: str, md5hex: str,
                      chat_map: Mapping[str, str], n2i: Mapping[int, str],
                      sticker_names: Mapping[str, str] | None
                      ) -> tuple[messages.MessageRow, RefRow | None, appmsg.Part | None]:
        """一行源数据 → `(messages 行, media_ref 或 None, msg_parts 行或 None)`。

        **前向扫描与回看共用**：两条路径若各写一份 refs 提取，导出与回看对同一条
        消息会得出不同的 `media_refs`（贴纸那种「`file_key` 位放 md5」的约定尤其容易走偏）。

        appmsg（49）顺带产出 `msg_parts` 行（第十轮）：此前只有 `appmsg rebuild` 写这张表，回填之后
        新到的 appmsg 只能显示 `[appmsg: 标题]`。原文与回填同源——`message_content` 解压后的
        **完整** XML（`_decode_row` 产出的 content 只是标题占位），经同一个 `appmsg.to_part`
        规范化 / 解析 / 压缩；被守卫拒绝或解不开的不产出（同回填，两种都不落库）。
        """
        lid, ltype, sender, ts, mc, ct, packed = row
        m, raw = self._decode_row_raw(lid, ltype, sender, ts, mc, ct, md5hex, chat_map, n2i,
                                      sticker_names=sticker_names, shard=shard)
        ref = None
        if m.msg_type in (messages.TYPE_IMAGE, messages.TYPE_VIDEO):
            # 提取只用原始 XML（_decode_row 产出的 content 是 [image] 占位）；复用同一次解压。
            got = media.extract_media_ref(m.msg_type, raw, packed)
            if got:
                kind, fk, xm = got
                ref = (messages.row_key(self.acct, md5hex, shard, lid, m.ts), kind, fk, xm)
        elif m.sticker_md5:
            # 贴纸引用：`file_key` 位放 md5（它就是这个 kind 的定位键），`xml_md5` 位留 None。
            ref = (messages.row_key(self.acct, md5hex, shard, lid, m.ts),
                   "sticker", m.sticker_md5, None)
        part = None
        if m.msg_type == messages.TYPE_APPMSG and mc is not None and raw is not None:
            part = appmsg.to_part(messages.row_key(self.acct, md5hex, shard, lid, m.ts),
                                  raw)[1]
        return messages.make_row(
            account=self.acct, chat_md5=md5hex, chat_id=m.chat_id,
            shard=shard, local_id=m.local_id, ts=m.ts,
            msg_type=m.msg_type, sender_id=m.sender_id,
            sender_name=m.sender_name, is_self=1 if m.is_self else 0,
            content=m.content, media_hint=m.media_hint), ref, part

    def _batched(self, src_rows: Iterable[tuple], *, batch: int, shard: str, md5hex: str,
                 chat_map: Mapping[str, str], n2i: Mapping[int, str],
                 sticker_names: Mapping[str, str] | None
                 ) -> Iterator[Batch]:
        """源行 → `(messages 行批次, refs 批次, msg_parts 批次)`。**前向扫描与回看共用**：

        以前两条路径各写一份解码 + 分批循环，改一处忘另一处就会让「导出」与「回看」
        对同一条消息产出不同的 media_refs（贴纸的 `file_key` 位放 md5 尤其容易走偏）。
        """
        rows: list[messages.MessageRow] = []
        refs: list[RefRow] = []
        parts: list[appmsg.Part] = []
        for row in src_rows:
            out, ref, part = self._export_piece(
                row, shard=shard, md5hex=md5hex, chat_map=chat_map,
                n2i=n2i, sticker_names=sticker_names)
            if ref:
                refs.append(ref)
            if part:
                parts.append(part)
            rows.append(out)
            if len(rows) >= batch:
                yield rows, refs, parts
                rows, refs, parts = [], [], []
        if rows:
            yield rows, refs, parts

    def iter_all(self, chat_id: str | None = None,
                 resume: dict[tuple[str, str], int] | None = None,
                 batch: int | None = None, *,
                 audit_cursors: Mapping[tuple[str, str], int] | None = None,
                 audit_rows: int = 0,
                 audit_sink: Callable[[list, list, list], None] | None = None,
                 anchors: Mapping[tuple[str, str], int | None] | None = None,
                 on_rebuilt: Callable[[str, str], None] | None = None,
                 indexed_in: Callable[[str, str, int, int | None],
                                      Iterable[tuple[int, int]]] | None = None,
                 on_source_gone: Callable[[str, str, list[tuple[int, int]]], None] | None = None
                 ) -> Iterator[Batch]:
        """全量流式导出（生成器）。逐分片→逐表→按批 yield。

        resume: {(shard, chat_md5): 已导出的 max(local_id)}（来自 store.load_export_watermarks；
        local_id 是分片内序号，键必须含 shard）。
        `audit_cursors` / `audit_rows` / `audit_sink`（Phase 02）：在同一次分片解密里
        顺带回看每个 `(分片, 会话)` 的旧行，经 `audit_sink(rows, refs, parts)` 交给调用方——
        **不混进 yield**：`rows` 是「本轮新写入」的已发布计数契约，混进来会让每次增量都
        报出几万行。回看后的游标记在 `self.audit_marks`，由调用方在数据提交后落盘。
        `audit_sink is None` 时完全不回看（`audit_rows` 也就无所谓）。
        `anchors`（schema v10）：{(shard, chat_md5): 水位线那一行的 create_time}。源表里
        `local_id = 水位线` 的行**不在或 create_time 对不上** = 表被重建过（local_id 从 1 重来）
        或最新那条被删了：该会话从 0 重扫（键含 create_time，重扫幂等），并先调
        `on_rebuilt(shard, chat_md5)` 让调用方把旧水位线清掉——否则它按 max 单调不降，
        下一轮还会再判一次。锚点为 None（v10 之前的水位线）不判。
        **「只删了最新一条」的抽查**（给了 `indexed_in` 时）：锚点那行**不在**（不是在但对不上），
        且这份快照的 max(local_id) ≥ 水位线、并且索引里水位线下方最近的一条未标记行 `(local_id, create_time)`
        在源表里仍对得上——就判为水位线那条被删了、表没重建：不归零、不重扫，照常增量；被删的
        那条交给下面的源库删除核对（核对区间下界放宽到水位线那一行）。任一条不满足仍按表重建：
        表尾没越过水位线时分不清（表若不是自增主键，下一条新消息会复用被删的编号，`local_id > 水位线`
        的增量永远读不到它），索引里没有更早的行可抽查、或抽查对不上（重建后同号行的 create_time
        几乎必然不同），都宁可重扫一遍（幂等）。锚点那行在但 create_time 对不上不走抽查：
        同号换了一条消息，增量从水位线之后读会漏掉它。
        `indexed_in` / `on_source_gone`（schema v12，两个都给才启用）：源库删除的标记。每读完一段
        **完整的** local_id 区间——前向扫描的 `(起点, 表尾]`、回看的 `(游标, 本段最后一行]`
        （本段不足 `audit_rows` 行即读到了表尾）——就向调用方要索引里这段区间
        内尚未标记的行 `indexed_in(shard, chat_md5, lo, hi)`，分批回源表核对，源表里按
        `(local_id, create_time)` 找不到的经 `on_source_gone(shard, chat_md5, [(local_id, ts)])`
        交回去标记。保守判据（宁漏不错）：
        - 只核对**这个分片里存在的那张会话表**：分片文件不在、会话表不在（分不清被删还是分片
          轮换 / 搬迁）都不核对；
        - 分片解不开或读到一半失败（被跳过、记降级）：这个分片本轮核对出的结果**整批丢掉**——
          标记攒到分片读完才交出去；
        - 表重建（水位线归零重扫）：旧一代的键确实不在源里了，标上；新一代照常写入、不标；
        - 「表尾」是**这份快照**里该表的最大 local_id（与本轮开始时的水位线取大），不是索引里的：
          并发的另一个导出 / sync 从更新的快照写进来的行在快照之外，不核对。
        - 候选只该是本轮取快照之前就已提交的行（调用方的 `indexed_in` 负责，见
          `store.source_gone_candidates` 的 `max_id`）：并发的导出写进来的新一代（删表重建后
          local_id 从 1 重来）与这份旧快照里的同号行 create_time 对不上，同样不是删了。

        yield (rows, refs, parts)：rows 是 list[dict]，字段与 store.upsert_batch 对齐；refs 是
        [(msg_key, media_kind, file_key, xml_md5)]，与 store.upsert_media_refs 对齐——
        图片/视频消息顺带抽取（spec §4.3），贴纸消息带出 md5（`file_key` 位）；parts 是 appmsg 的
        `appmsg.Part`（`msg_parts` 行 + 辅助检索文本，第十轮），调用方得以把三者写进同一个事务。
        """
        batch = batch or store.BATCH
        resume = resume or {}
        # 本轮回看后的游标：{(shard, chat_md5): 下一个位置}。**只在调用方把对应数据
        # 提交之后**才该落盘（见 `store.save_audit_cursors`）；先游标后数据，崩在中间
        # 就是这段历史再也不会被回看。
        self.audit_marks = {}
        chat_map = self.md5_map()
        sticker_names = self.sticker_captions()   # **循环外取一次**（同 recent）
        want_md5 = messages.chat_md5(chat_id) if chat_id else None
        # 单个分片解不开 / 读到一半页校验失败（`DecryptError`，含 `SourceUnreadable`）：**跳过该库**，
        # 其余分片照常导出。此前一个坏库中止整轮，而它排在哪里、后面的库就永远进不来（重跑从水位线
        # 继续，却在同一个库上再失败一次）。跳过的库水位线不推进（失败前已提交的整批除外——那些批次
        # 的水位线本来就对），下一轮照常重读；`skipped_shards` 交给调用方（`sync` 据此决定本轮内要不要
        # 再试一次），同时记一条源级降级，CLI / MCP / sync 都看得到是哪个库。
        # **全部**分片都失败（典型是密钥失效）时按第一个错误原样抛：那不是「少了一个库」，
        # 而是什么都读不了——吞掉就成了「成功导出 0 条」。
        self.skipped_shards = []
        probe = indexed_in if on_source_gone is not None else None    # 两个都给才启用
        shards = private.message_shards(self.acct)
        for shard in shards:
            rel = f"message/{shard.name}"
            # 本分片核对出的「源里已没有」：分片整个读完才交出去（见 docstring 的保守判据）
            source_gone: list[tuple[str, list[tuple[int, int]]]] = []
            try:
                with self._open(rel) as con:
                    tables = self._shard_tables(con, want_md5)
                    if tables:          # 空 = 该分片里没有匹配的表，**不是**漂移（spec §4）
                        self._check("messages", f"message/{shard.name}", con, table=tables[0])
                        n2i = self._name2id(con)      # EA-017：只在有表可读时才碰它
                    for table in tables:
                        md5hex = table[4:]
                        # EA-112：不再逐表比对 want_md5——`_shard_tables(con, want_md5)` 已早退到
                        # 唯一那张表，这里再判一次是恒真分支（同一判据两处维护）。
                        start = resume.get((shard.name, md5hex), 0)
                        wm = start          # 本轮开始时读到的水位线（重建判定会把 start 清零）
                        anchor = (anchors or {}).get((shard.name, md5hex))
                        rebuilt = bool(start and anchor is not None
                                       and self._table_rebuilt(con, table, start, anchor))
                        # 只删了最新一条（见 docstring 的抽查）：不重扫，核对区间把水位线那行也带上
                        latest_gone = bool(rebuilt and indexed_in is not None
                                           and self._only_latest_gone(
                                               con, table, start,
                                               indexed_in(shard.name, md5hex, 0, start - 1)))
                        if latest_gone:
                            rebuilt = False
                        if rebuilt:
                            start = 0
                            if on_rebuilt is not None:
                                on_rebuilt(shard.name, md5hex)
                        # 核对区间的上界：**这份快照**的表尾，而不是索引的表尾。导出与 sync 互不排斥，
                        # 本轮取完快照之后，另一个导出可能从更新的快照写进 local_id 更大的行——它们
                        # 不在这份快照里，回查必然「找不到」，开到索引表尾就会被误标成已删除。
                        # 再与本轮开始时的水位线取大：水位线以内的行是更早的快照写下的（水位线在取
                        # 快照之前读），这份快照里没有就是真没了——表被删除重建（新一代编号更小）、
                        # 最新几条被删时，旧行照标。
                        tail = max(self._max_local_id(con, table), wm) if probe is not None else 0
                        if probe is not None:
                            # 前向扫描接下来读的是 `(start, 表尾]` 整段。核对放在扫描**之前**：同一份
                            # 快照，先后结果一样；放在之后的话，本轮刚写进去的行（首次导出就是整张表）
                            # 也成了候选，白做一遍回查。
                            lo = start - 1 if latest_gone else start
                            gone = self._source_gone(con, table,
                                                     probe(shard.name, md5hex, lo, tail))
                            if gone:
                                source_gone.append((md5hex, gone))
                        cur = con.execute(
                            f"SELECT {_EXPORT_COLUMNS} FROM '{table}' "
                            f"WHERE local_id > ? ORDER BY local_id", (start,))
                        yield from self._batched(
                            cur, batch=batch, shard=shard.name, md5hex=md5hex,
                            chat_map=chat_map, n2i=n2i, sticker_names=sticker_names)

                        if audit_sink is not None and audit_rows > 0:
                            # 回看与导出**共用同一次分片解密**：另开一趟会让每轮增量多付
                            # 一次分片快照与扫描（CLI 回退后端下是 500MB 量级的整库导出）。游标走到表尾
                            # （本段不足 audit_rows）就绕回 0，下一轮从头再走。
                            #
                            # 回看的行走 `audit_sink` 而**不**混进 yield：调用方要把「本轮
                            # 新写入的行」与「回看过的行」分开计数（`rows` 是已发布契约），
                            # 混在一起会让每次增量都报出几万行。
                            # 表重建过：旧游标是上一代的编号，回看也从头走
                            a_start = 0 if rebuilt else (audit_cursors or {}).get(
                                (shard.name, md5hex), 0)
                            got = con.execute(
                                f"SELECT {_EXPORT_COLUMNS} FROM '{table}' "
                                f"WHERE local_id > ? ORDER BY local_id LIMIT ?",
                                (a_start, int(audit_rows))).fetchall()
                            for a_rows, a_refs, a_parts in self._batched(
                                    got, batch=batch, shard=shard.name, md5hex=md5hex,
                                    chat_map=chat_map, n2i=n2i, sticker_names=sticker_names):
                                audit_sink(a_rows, a_refs, a_parts)
                            # 仅在 audit_sink 全部提交成功后推进游标，防止中途异常跳过未提交段
                            self.audit_marks[(shard.name, md5hex)] = (
                                0 if len(got) < audit_rows else int(got[-1][0]))
                            # 本段读过的区间：`(a_start, 最后一行]`；不足一段 = 读到了表尾，上界取快照
                            # 表尾（同前向核对，不开到索引表尾）。
                            # 前向扫描从 0 读过整表时（全量 / 重建 / 首次）上面已经核对过整段。
                            if probe is not None and start > 0:
                                hi = int(got[-1][0]) if len(got) >= audit_rows else tail
                                gone = self._source_gone(con, table,
                                                         probe(shard.name, md5hex, a_start, hi))
                                if gone:
                                    source_gone.append((md5hex, gone))
            except errors.DecryptError as exc:
                self.skipped_shards.append((rel, exc))
                self._record_source_degrade("message_shard", rel)
                continue
            if on_source_gone is not None:
                for md5hex, gone in source_gone:
                    on_source_gone(shard.name, md5hex, gone)
        if shards and len(self.skipped_shards) == len(shards):
            raise self.skipped_shards[0][1]

    @staticmethod
    def _max_local_id(con: decrypt.ReadConnection, table: str) -> int:
        row = con.execute(f"SELECT max(local_id) FROM '{table}'").fetchone()
        return int(row[0] or 0) if row else 0

    @staticmethod
    def _table_rebuilt(con: decrypt.ReadConnection, table: str, local_id: int,
                       anchor: int) -> bool:
        row = con.execute(f"SELECT create_time FROM '{table}' WHERE local_id = ?",
                          (local_id,)).fetchone()
        return row is None or int(row[0] or 0) != anchor

    def _only_latest_gone(self, con: decrypt.ReadConnection, table: str, watermark: int,
                          earlier: Iterable[tuple[int, int]]) -> bool:
        """锚点那行不在时，判它是不是「只删了最新一条」（判据见 `iter_all` 的 docstring）。

        `earlier` 是索引里水位线之前的未标记行，抽查其中**离水位线最近**的一条（local_id 最大）。
        抽最早那条的话，连删最新几条（源表 1..4 删 3、4）会判成「只删了一条」：只有水位线那行
        当轮被标，3 号要等回看游标绕回来（大会话可能几十天）。抽最近一条时它也被删了就对不上，
        退回整表重扫一次、当轮标全；对表重建的判别也更强（离水位线越近，重建后越不可能同号同秒）。
        取完即关（它可能是挂着游标的生成器）；只在锚点那行没了时才走到这里，逐行取一遍代价可接受。
        """
        if con.execute(f"SELECT 1 FROM '{table}' WHERE local_id = ?",
                       (watermark,)).fetchone() is not None:
            return False                    # 在但 create_time 对不上：同号换了一条消息
        if self._max_local_id(con, table) < watermark:
            return False
        it = iter(earlier)
        try:
            nearest = max(it, default=None)     # (local_id, ts)：按 local_id 取最大
        finally:
            close = getattr(it, "close", None)
            if close is not None:
                close()
        return nearest is not None and not self._table_rebuilt(con, table, *nearest)

    def _source_gone(self, con: decrypt.ReadConnection, table: str,
                     candidates: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
        """候选 `(local_id, ts)` 里源表已经没有的那些。

        按主键**分批**回查（每批至多 500 个参数，远低于 SQLite 的参数上限）：批内一条
        `WHERE local_id IN (?, …)` 取回存在的行及其 `create_time`，再对批内候选逐条比对。
        判据与逐条的 `_table_rebuilt` 相同：行不在，或在但 `int(create_time or 0)` 与候选
        `ts` 不同（同号不同秒是另一条消息）。不拿「本段读到的行」做集合差：前向扫描是流式的，
        攒下整表的键就破了恒定内存；分批同样只保留一批候选与结果行。
        `candidates` 由调用方从索引流式给出；若给的是生成器，用完或中途出错都会关闭它。
        """
        it = iter(candidates)
        gone: list[tuple[int, int]] = []
        batch_size = 500
        try:
            while True:
                batch: list[tuple[int, int]] = []
                for item in it:
                    batch.append(item)
                    if len(batch) >= batch_size:
                        break
                if not batch:
                    break
                lids = list(dict.fromkeys(lid for lid, _ in batch))
                marks = ",".join("?" * len(lids))
                rows = con.execute(
                    f"SELECT local_id, create_time FROM '{table}' "
                    f"WHERE local_id IN ({marks})", lids).fetchall()
                present: dict[int, int] = {}
                for row in rows:
                    # 与逐条 `fetchone()` 一致：同号多行（正常主键下不会）取第一行
                    present.setdefault(row[0], int(row[1] or 0))
                for lid, ts in batch:
                    if lid not in present or present[lid] != ts:
                        gone.append((lid, ts))
        finally:
            close = getattr(it, "close", None)
            if close is not None:
                close()
        return gone

    def raw_contents(self, shard: str, wanted: Iterable[tuple[str, int]]
                     ) -> dict[tuple[str, int], str | None]:
        """按 `(chat_md5, local_id)` 取**解压后的原始** `message_content`；分片只解密一次。

        给贴纸回源用（`media.sticker_cdn_urls`）：凭据在原始 XML 里，`_decode_row` 产出的
        `content` 已经是显示串。行不在 / 坏 zstd 帧 → 值为 None；分片打不开 / 表不在照常抛，
        由调用方按「分片读不出来」记账。原始 XML 只在返回值里存在，不落盘。
        """
        if not shard or "/" in shard or "\\" in shard or ".." in shard:
            raise errors.SearchInputError(f"非法的分片文件名：{shard}")
        rel = f"message/{shard}"
        out: dict[tuple[str, int], str | None] = {}
        with self._open(rel) as con:
            for chat_md5, local_id in wanted:
                if not chat_md5 or any(c not in "0123456789abcdefABCDEF" for c in chat_md5):
                    raise errors.SearchInputError(f"非法的会话 md5：{chat_md5}")
                table = f"Msg_{chat_md5.lower()}"
                row = con.execute(
                    f'SELECT message_content, WCDB_CT_message_content FROM "{table}" '
                    "WHERE local_id = ?", (local_id,)).fetchone()
                if not row:
                    out[(chat_md5, local_id)] = None
                    continue
                try:
                    out[(chat_md5, local_id)] = _decode_content(*row)
                except errors.DecryptError:
                    self._record_source_degrade("message_content", rel)
                    out[(chat_md5, local_id)] = None
        return out

    def iter_extras_input(self) -> Iterator[tuple[str, int, bytes]]:
        """为 `msg_extras` 回填供料：逐条 yield `(msg_key, msg_type, payload)`。

        `payload` 是 `appmsg.normalize` 规范化后、**zlib 压缩**的 XML（与
        `msg_parts.raw_xml` 同一存盘形态）——只对 48/42 解压，其余类型一层代价都不付。

        **不在这里判「有没有可读字段」**：那是 `usecases` 的事（它要用同一份
        `msgextra.parse` 同时产出「落库的字节」与「跑完后的计数」）。被判空
        （`msgextra.parse` 返回 None）的行**照样落库**：那一趟解压已经付过了，
        丢掉只会让下次重扫再解一遍；而「这条没有可读字段」本身也是结论。

        **刻意不调 `md5_map()`**（与 `iter_parts_input` 同一条理由）：产物里没有 chat_id。

        分片策略同 `iter_all`：单个分片解不开 / 读到一半失败就跳过、记源级降级、记进
        `skipped_shards`（已供出的行照常落库——回填是幂等 upsert），全部分片都失败才按第一个错误抛。
        """
        self.skipped_shards = []
        shards = private.message_shards(self.acct)
        for shard in shards:
            rel = f"message/{shard.name}"
            try:
                with self._open(rel) as con:
                    tables = self._shard_tables(con, None)
                    if tables:
                        self._check("messages", rel, con, table=tables[0])
                    for table in tables:
                        md5hex = table[4:]
                        for lid, ltype, ts, mc, ct in con.execute(
                                f"SELECT local_id, local_type, create_time, message_content, "
                                f"WCDB_CT_message_content FROM '{table}'"):
                            t = ltype & 0xffffffff
                            if t not in msgextra.KINDS or mc is None:
                                continue
                            try:
                                raw = _decode_content(mc, ct)
                            except errors.DecryptError:
                                self._record_source_degrade("message_content", rel)
                                continue
                            if not raw:
                                continue
                            yield (messages.row_key(self.acct, md5hex, shard.name, lid, ts), t,
                                   zlib.compress(appmsg.normalize(raw).encode(), 6))
            except errors.DecryptError as exc:
                self.skipped_shards.append((rel, exc))
                self._record_source_degrade("message_shard", rel)
        if shards and len(self.skipped_shards) == len(shards):
            raise self.skipped_shards[0][1]

    def iter_parts_input(self) -> Iterator[tuple[int | None, str, str | None]]:
        """为 msg_parts 回填供料：**全量扫描**，逐条 yield `(server_id, msg_key, appmsg_raw)`。

        `appmsg_raw` 仅在 `msg_type == 49` 时非 None —— 其余类型**不解压**，所以不付
        zstd 的代价（实测全量扫描 38 s，其中大头正是解压这 6 万余条 appmsg）。

        为什么是全量而不是只扫 appmsg：引用回指需要一张**账号级**的
        `server_id → msg_key` 表，而被引用的原文大多是普通文本消息。只扫 appmsg
        会让绝大部分 svrid 解析不出来。

        **刻意不调 `md5_map()`**（`iter_all` 要它，是因为 `_decode_row` 得反查会话名）：
        本方法的产物里没有 chat_id，调它只是白白把 session / contact 与各分片的
        Name2Id 全解一遍密。

        `server_id` 照原样带出，`0` 与 `NULL` 都可能（实测 15 个 0）——丢不丢是调用方
        的事：`sid_map` 的主键放不下「没有 server_id」这件事，两者都不该进去。

        分片策略同 `iter_all` / `iter_extras_input`：单个分片解不开就跳过、记降级，全坏才抛。
        """
        self.skipped_shards = []
        shards = private.message_shards(self.acct)
        for shard in shards:
            rel = f"message/{shard.name}"
            try:
                with self._open(rel) as con:
                    tables = self._shard_tables(con, None)
                    if tables:          # 空 = 该分片里没有匹配的表，**不是**漂移（spec §4）
                        self._check("messages", rel, con, table=tables[0])
                    for table in tables:
                        md5hex = table[4:]
                        for lid, ltype, sid, ts, mc, ct in con.execute(
                                f"SELECT local_id, local_type, server_id, create_time, "
                                f"message_content, WCDB_CT_message_content FROM '{table}'"):
                            if (ltype & 0xffffffff) == messages.TYPE_APPMSG and mc is not None:
                                try:
                                    raw = _decode_content(mc, ct)
                                except errors.DecryptError:
                                    self._record_source_degrade("message_content", rel)
                                    raw = None
                            else:
                                raw = None
                            yield (sid, messages.row_key(self.acct, md5hex, shard.name, lid, ts),
                                   raw)
            except errors.DecryptError as exc:
                self.skipped_shards.append((rel, exc))
                self._record_source_degrade("message_shard", rel)
        if shards and len(self.skipped_shards) == len(shards):
            raise self.skipped_shards[0][1]
