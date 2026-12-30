"""翻页提示：某个消息分片里，某个会话没有早于 X 的消息（分片里没有它的表记 inf）。

`reader.recent` 往前翻页时 `before_ts` 只会越来越小，而微信的 `Msg_` 表在 `create_time` 上没有
索引：不记的话，比 `before_ts` 新的分片每翻一页都要把这个会话的表整表扫一遍（真机一年前的一页
约 0.6 s）。记录挂在分片签名（`private.file_sig`）上，库或 `-wal` 一变就自然不再命中。

只活在进程里不够：CLI 每条命令都是新进程，「第一次大幅往前翻」每次都要把比目标新的分片逐个
打开一遍（真机 6 片 × 约 28 ms）。所以条目按分片签名落到数据目录下的小文件，下次启动读回来。
每条存的是**分片的绝对路径**（读回来要靠它重算签名）、会话 md5、签名摘要与时间界，不存正文；
文件 0600。会话 md5 与 `media/<md5>/` 的目录名同级敏感，所以 `purge --chat` 会把该会话的条目
剔掉（`ShardHints.forget`），整个文件也登记在数据目录产物清单里。读写失败、内容畸形一律忽略——
它只是缓存，不能影响读消息。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import threading
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from . import errors, private

_EMPTY_BEFORE_MAX = 4096         # 内存条数，满了清空
_HINTS_MAX = 512                 # 落盘条数
_HINTS_SAVE_SECONDS = 30.0       # 首次立即写（CLI 跑完一条命令就退出），之后限流


def path() -> pathlib.Path:
    """提示缓存文件。调用时求值：测试把 HOME_DIR 指到临时目录后要跟着走；`purge` 的产物清单
    也从这里取路径。"""
    return private.home_path("shard_hints.json")


def lock_path() -> pathlib.Path:
    """`forget` 与 `flush` 读-改-写互斥的锁文件（0 字节）。调用时求值，`purge` 的产物清单也从
    这里取路径。"""
    return private.home_path("shard_hints.json.lock")


@contextlib.contextmanager
def _file_lock() -> Iterator[None]:
    """提示缓存读-改-写的跨进程互斥。**不建目录**：数据目录不在时 `open` 抛
    FileNotFoundError，由调用方当作「不存」处理——purge --all 之后不许把数据目录建回来。"""
    with private.file_lock(lock_path(), what="提示缓存锁"):
        yield


def _file_epoch(data: object) -> int:
    """文件里的 purge 计数；没有这个字段的旧文件（或值畸形）视为 0。"""
    e = data.get("epoch", 0) if isinstance(data, dict) else 0
    return e if isinstance(e, int) and not isinstance(e, bool) else 0


def _dir_writable() -> bool:
    """能不能落提示文件：数据目录在（不建它：purge --all 之后不许建回来），且不在微信容器里
    （`ensure_home_dirs` 的容器红线；读消息这条路径上没有别处会过那道闸）。"""
    return (os.path.isdir(private.HOME_DIR) and not private._write_gate_refuses(private.HOME_DIR)
            and not private._write_gate_refuses(lock_path()))


def _fresh_epoch() -> int:
    """一个任何进程都不可能记着的计数：纳秒时间戳（远大于逐次 +1 的旧计数）。"""
    return time.time_ns()


def _sig_digest(sig: tuple) -> str:
    """分片签名（路径 + 库与 -wal 的 inode/大小/mtime）的摘要：落盘用，读回时重算同一份来比。"""
    return hashlib.sha1(repr(sig).encode("utf-8", "surrogatepass")).hexdigest()


@dataclass(frozen=True)
class Look:
    key: tuple          # (看那一眼时的分片签名, 会话 md5)
    empty: bool         # 已知这片里没有早于 before 的消息：不必开库


class ShardHints:
    """一个进程的翻页提示记忆。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()             # 护着下面的内存状态；不持着它做 I/O
        self._below: dict[tuple, float] = {}
        # 已经在文件里的条目（读回来的、本进程写过的；键同 `_below`）。`flush` 只写**不在这里**
        # 的——也就是上次保存以来新学到的：常驻 MCP 进程的内存表里还留着别的进程 `purge --chat`
        # （`forget`）刚从文件剔掉的会话，整张表并回去会让痕迹复活。
        self._persisted: set[tuple] = set()
        self._loaded = False
        self._saved_at: float | None = None       # None = 本进程还没写过；首次**立即**写
        # purge 计数（文件里的 `epoch` 字段）：`forget` 每剔一次就递增。这里记本进程上次读/写时
        # 看到的那个值（连同文件路径——HOME 改指之后旧值不作数，按 0 算）。`flush` 发现文件里的值
        # 变了，说明期间别的进程 purge 过：本进程**未存盘**的条目可能正是被删会话的，整批丢掉不写回。
        self._epoch: tuple[str, int] | None = None

    def look(self, shard: pathlib.Path, md5: str, before: float) -> Look:
        """开库之前问一眼。`before` 是不含的时间上界，inf = 不限。返回的 `Look` 带着此刻的分片签名，
        读完交给 `learn`。

        首次先把落盘的条目连同 purge 计数读回来，不管 `before` 是什么：计数要早于本进程学到的一切。
        晚读的话，期间别的进程 purge 掉的会话会带着新计数被 `flush` 当成刚学到的写回去。"""
        self._load()
        key = (private.file_sig(shard), md5)
        with self._lock:
            return Look(key, self._below.get(key, float("-inf")) >= before)

    def learn(self, look: Look, below: float) -> None:
        """这片里没有早于 `below` 的消息（inf = 根本没有这个会话）。记在 `look.key` 那份签名上：
        读的期间分片变了，这条自然不再命中。"""
        with self._lock:
            if len(self._below) >= _EMPTY_BEFORE_MAX:
                self._below.clear()
                self._persisted.clear()
            # pop 再插：落盘时只留最后 _HINTS_MAX 条，最近用到的排到最后才不被截掉
            prev = self._below.pop(look.key, float("-inf"))
            self._below[look.key] = max(prev, below)
            self._persisted.discard(look.key)        # 新学到的（或加强了）：下次保存要写

    def _load(self) -> None:
        """把上次进程记下的「这片里没有更早的消息」读回来；签名不符的条目直接丢。

        **整段不许抛**：文件是别的进程写的、也可能被手工改过。`{"entries": null}`、条目里的路径
        带 NUL（`stat` 抛 `ValueError`）这类合法 JSON 会从 `recent()` 裸穿出去——缓存坏了
        就当没有缓存。"""
        with self._lock:
            if self._loaded:
                return
            self._loaded = True
        try:
            data = json.loads(path().read_text(encoding="utf-8"))
            self._epoch = (str(path()), _file_epoch(data))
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
                    sig = sigs[shard] = private.file_sig(pathlib.Path(shard))
                if sig[1] is None or _sig_digest(sig) != digest:
                    continue                 # 分片被微信写过 / 删了：这条不再可信
                with self._lock:
                    if len(self._below) >= _EMPTY_BEFORE_MAX:
                        return
                    key = (sig, md5)
                    prev = self._below.get(key, float("-inf"))
                    self._below[key] = max(prev, below)
                    if below >= prev:            # 内存里的就是文件里那条：不必再写
                        self._persisted.add(key)
        except Exception:                    # noqa: BLE001 —— 缓存读不出来 ≡ 没有缓存
            return

    def flush(self) -> None:
        """把内存里**上次保存以来新学到的**条目并回文件（限流；失败不影响读消息）。

        只写新条目、不写整张内存表：文件里已有的那些由文件自己说了算——别的进程剔掉的条目
        （`forget`）不许被本进程的旧内存表写回来（见 `_persisted`）。新条目本身也可能是被删会话的
        （purge 之后本进程才学到、还没存）：文件的 `epoch` 与本进程记的不同时整批丢掉。

        数据目录不在就不存（不 `ensure_home_dirs()`）：purge --all 之后不许把它建回来。读-改-写持
        `_file_lock`，与别的进程的 `forget` 互斥。"""
        now = time.monotonic()
        with self._lock:
            # 用 None 表示「还没写过」而不是拿 0 当哨兵：`monotonic()` 是开机时长，
            # 刚开机 30 秒内跑的那条 CLI 命令会被 30 秒限流误挡，提示一条都存不下来。
            if self._saved_at is not None and now - self._saved_at < _HINTS_SAVE_SECONDS:
                return
            items = [(k, v) for k, v in self._below.items()
                     if k not in self._persisted][-_HINTS_MAX:]
            if not items:
                return                       # 没有新学到的：不占掉限流窗口
            self._saved_at = now
        if not _dir_writable():
            return
        target = path()
        try:
            with _file_lock():
                try:
                    data = json.loads(target.read_text(encoding="utf-8"))
                    old = [e for e in data["entries"] if isinstance(e, list) and len(e) == 4]
                except FileNotFoundError:
                    data, old = None, []
                except (OSError, ValueError, KeyError, TypeError):
                    # 畸形：判不出期间有没有人 purge 过——未存盘的整批丢掉，文件改写成空表 +
                    # 新计数（同 `forget`），别的进程的未存盘条目也随之作废
                    self._drop_unsaved()
                    epoch = _fresh_epoch()
                    private.atomic_write(target, json.dumps(
                        {"version": 1, "epoch": epoch, "entries": []}).encode("utf-8"))
                    self._epoch = (str(target), epoch)
                    return
                epoch = _file_epoch(data)
                if epoch != self._known_epoch():
                    # 期间别的进程 purge 过：未存盘的整批丢掉（已在文件里的以文件为准），跟上新计数
                    self._drop_unsaved()
                    self._epoch = (str(target), epoch)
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
                private.atomic_write(target, json.dumps(
                    {"version": 1, "epoch": epoch, "entries": list(merged.values())[-_HINTS_MAX:]},
                    ensure_ascii=False).encode("utf-8"))
                self._epoch = (str(target), epoch)
        except (OSError, errors.AgentWeChatError):       # 后者：锁文件被闸门拒绝（符号链接、属主不对）
            return
        with self._lock:
            # 写入期间又被加强过的（值变了）留着下次写
            self._persisted.update(k for k, v in items if self._below.get(k) == v)

    def _drop_unsaved(self) -> None:
        with self._lock:
            for key in [k for k in self._below if k not in self._persisted]:
                del self._below[key]

    def _known_epoch(self) -> int:
        return self._epoch[1] if self._epoch is not None and self._epoch[0] == str(path()) else 0

    def forget(self, md5s: Iterable[str]) -> None:
        """把这些会话的条目从内存表与落盘文件里剔掉（`purge --chat` 用）。失败不抛：写不回去时
        整个删掉——它只是缓存，宁可丢掉全部提示也不留下被销毁会话的 md5。

        写回时 `epoch` 递增（即使没有条目可剔）：常驻进程内存里还没存盘的条目可能正是这些会话的，
        它们下次 `flush` 见到计数变了就整批丢掉（见 `_epoch`）。读-改-写持 `_file_lock`，与别的
        进程的 `flush` 互斥。文件不在或读不出来时写一个空表 + 新计数（`_fresh_epoch`）；数据目录
        不在就什么都不写（不建它）。"""
        gone = set(md5s)
        with self._lock:
            for key in [k for k in self._below if k[1] in gone]:
                del self._below[key]
                self._persisted.discard(key)
        target = path()
        if not _dir_writable():
            return                            # 数据目录不在：没有文件可剔，也不建它
        try:
            with _file_lock():
                try:
                    data = json.loads(target.read_text(encoding="utf-8"))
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
                private.atomic_write(target, json.dumps(
                    {"version": 1, "epoch": epoch, "entries": kept},
                    ensure_ascii=False).encode("utf-8"))
            # 本进程内存里这些会话的条目上面已经剔掉：跟上新计数，别把自己的其它未存盘条目也丢了
            self._epoch = (str(target), epoch)
        except FileNotFoundError:
            return
        except Exception:                    # noqa: BLE001 —— 写不回去：只剩整个删掉这一条路
            with contextlib.suppress(OSError):
                target.unlink(missing_ok=True)

    def chats(self) -> frozenset[str] | None:
        """落盘提示文件里出现的会话 md5（`purge --chat` 的核查用）。文件不在 → 空集；
        读不出来 → None。"""
        try:
            data = json.loads(path().read_text(encoding="utf-8"))
            return frozenset(e[1] for e in data["entries"]
                             if isinstance(e, list) and len(e) == 4 and isinstance(e[1], str))
        except FileNotFoundError:
            return frozenset()
        except Exception:                    # noqa: BLE001 —— 畸形 ≡ 判不出来
            return None


SHARED = ShardHints()            # 常驻进程里跨工具调用共用的那一份
