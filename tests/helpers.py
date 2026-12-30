"""测试夹具：一行 messages（经 messages.make_row 构造，与行契约同形）。

此前 tests/test_vector.py 与 tests/test_reader_export_pipeline.py 各有一份 mk_row，
字段默认值还不一致（sender_id 一份是 chat、一份是 "wxid_a"）。现收敛到本处：
参数序以调用点更多的 test_vector 那版为准 (acct, chat, lid, content, *)，
原 reader 那版的第 3 个位置参数 shard 改为关键字参数。
"""
import contextlib
import hashlib
import importlib.util
import shutil
import sqlite3
import types

import pytest

from agent_wechat import artifacts, exclusions, messages


def patch_atomic_failure(monkeypatch, match, *, exc, partial: bool = False):
    """让 `private._atomic` 的 fd 写入失败（替代旧的 `Path.write_bytes` 打桩）。

    `match(path: Path) -> bool` 按临时文件路径筛选；`exc` 是异常实例或异常工厂；
    `partial=True` 先写一半再抛（模拟磁盘写满留下半截）。
    """
    import fcntl
    import os
    import pathlib

    real_fdopen = os.fdopen

    def _fd_path(fd):
        try:
            buf = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024)
            raw = buf.split(b"\0", 1)[0]
            if raw:
                return pathlib.Path(raw.decode())
        except (AttributeError, OSError):
            pass
        try:
            return pathlib.Path(os.readlink(f"/dev/fd/{fd}"))
        except OSError:
            return pathlib.Path("<unknown>")

    class _Failing:
        def __init__(self, real, error, write_partial):
            self._real, self._error, self._write_partial = real, error, write_partial

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._real.close()
            return False

        def write(self, data):
            if self._write_partial:
                self._real.write(data[: len(data) // 2])
                self._real.flush()
            raise self._error

        def flush(self):
            return self._real.flush()

        def fileno(self):
            return self._real.fileno()

        def close(self):
            return self._real.close()

    def fake_fdopen(fd, *a, **kw):
        path = _fd_path(fd)
        if not match(path):
            return real_fdopen(fd, *a, **kw)
        real = real_fdopen(fd, *a, **kw)
        return _Failing(real, exc() if callable(exc) else exc, partial)

    monkeypatch.setattr(os, "fdopen", fake_fdopen)


def destroy_clock(monkeypatch, at: int) -> None:
    """把 `exclusions` 看到的时钟拨到夹具的时间轴上：此后立的碑、记的销毁时刻都是 `at`，
    `create_time` 晚于它的键是销毁之后的新消息。"""
    monkeypatch.setattr(exclusions, "time", types.SimpleNamespace(time=lambda: at))


def disk_free(monkeypatch, free: int | None) -> None:
    """桩磁盘可用空间；None = 探测本身失败。"""
    def usage(_path):
        if free is None:
            raise OSError("statvfs failed")
        return types.SimpleNamespace(total=1 << 40, used=0, free=free)
    monkeypatch.setattr(shutil, "disk_usage", usage)


T0 = 1700000000

# 要真实 usearch（可选依赖 [semantic]）的近似索引用例：基础安装（CI 的 base-install job）里没有它，
# 这些用例跳过而不是失败。只查元数据、不导入，与 vector.usearch_installed() 同一判据。
requires_usearch = pytest.mark.skipif(importlib.util.find_spec("usearch") is None,
                                      reason="未装可选依赖 usearch（uv sync --extra semantic）")


def mk_row(acct, chat, lid, content, *, shard="message_0.db", ts=T0, msg_type=1,
           is_self=0, sender_id=None, sender_name=None, media_hint=None):
    return messages.make_row(
        account=acct, chat_md5=hashlib.md5(chat.encode()).hexdigest(), chat_id=chat,
        shard=shard, local_id=lid, ts=ts, msg_type=msg_type, sender_id=sender_id,
        sender_name=sender_name, is_self=is_self, content=content,
        media_hint=media_hint)


# ---------- chat_room.ext_buffer 的 protobuf 构造 ----------
# 字段号来自实测（spec §2.2）：f1 repeated = 成员；成员内 f1 = username，f2 = 群昵称（可选）。

def varint(n: int) -> bytes:
    """protobuf varint 编码。名字短不代表协议短——长度字段本身也是 varint。"""
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def ld(field: int, payload: bytes) -> bytes:
    """length-delimited 字段（wire type 2）。"""
    return varint(field << 3 | 2) + varint(len(payload)) + payload


def member(username: str, nick: str | None = None) -> bytes:
    """ext_buffer 里的一个成员条目。nick 为 None 表示没设群名片（真实数据里很常见）。"""
    inner = ld(1, username.encode())
    if nick is not None:
        inner += ld(2, nick.encode())
    return ld(1, inner)


def ext_buffer(*members: bytes) -> bytes:
    """把一个群的成员拼成 ext_buffer，末尾附上实测见到的两个群级字段（f3/f4）。"""
    return b"".join(members) + varint(3 << 3 | 0) + varint(10001) \
        + varint(4 << 3 | 0) + varint(10001)


# ---------- decrypt.open_db 的明文直通桩 ----------

@contextlib.contextmanager
def plain_open_db(db_path, passphrase):
    """`decrypt.open_db` 的直通桩：合成库本来就是明文，直接只读打开它（与 CLI 后端
    `open_plain` 同样的 `mode=ro`），退出时关闭——与真 `open_db`「调用方不必 close」同契约。"""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        yield con
    finally:
        con.close()


def flat_days(groups):
    """`get_recent_messages` 的按天分组 `messages`（`[{date, messages}]`）→ 平铺列表，
    每条的 `when` 还原成完整的「YYYY-MM-DD HH:MM」。断言分组形态本身的用例不要用它。"""
    return [{**m, "when": f"{g['date']} {m['when']}"} if "when" in m else m
            for g in groups for m in g["messages"]]


def acct_root(out, account="wxid_testacct01_ab12"):
    """账号根 `{out}/{账号目录}`（ADR-0004）：导出产物按账号分目录后，测试里「`out / cm / …`」
    一律写成 `acct_root(out, account) / cm / …`。默认账号是各媒体测试夹具共用的那个。"""
    return artifacts.account_root(out, account)
