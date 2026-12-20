"""密钥层：passphrase 缓存、PBKDF2 派生、HMAC 自验证。

背景（WeChat 4.1+，经 spike 与参考实现双重验证）：
- 密钥不在磁盘明文存在（key_info.db 的 blob 是被包裹的材料，spike 已排除全部低成本假设）
- passphrase（32 字节随机）只在登录时经 CCKeyDerivationPBKDF 计算一次，常驻内存
- 因此：bootstrap（lldb 断点捕获，需 sudo，一次性）→ 缓存到本文件 → 之后所有操作无特权

每库密钥派生与验证公式（已用对照实验验证真假两向）：
    salt    = db 文件前 16 字节
    enc_key = PBKDF2-HMAC-SHA512(passphrase, salt, 256000 轮, 32B)
    mac_salt= salt ⊕ 0x3A
    mac_key = PBKDF2-HMAC-SHA512(enc_key, mac_salt, 2 轮, 32B)
    期望 HMAC = HMAC-SHA512(mac_key, page1[16:4032] + 页号(小端uint32))
    实际 HMAC 存于 page1[4032:4096]
    页面布局: [salt 16][密文 4000][IV 16][HMAC 64]
"""
from __future__ import annotations

import hashlib
import contextlib
import fcntl
import hmac as hmac_mod
import json
import os
import pathlib
import struct
import time
from collections.abc import Iterator

from . import private
from .errors import HomeUnavailable, KeyNotFound

KDF_ITER = 256_000
FAST_KDF_ITER = 2
KEY_SZ = 32
PAGE_SZ = 4096
SALT_SZ = 16
RESERVE = 80          # IV(16) + HMAC-SHA512(64)
HMAC_SZ = 64

CACHE_FILE = private.HOME_DIR / "passphrase.json"


# ---------- 缓存 ----------

def _load_cache() -> dict:
    try:
        raw = json.loads(CACHE_FILE.read_text())
    except FileNotFoundError:
        return {"accounts": {}}          # 真的没有：首次使用
    except (json.JSONDecodeError, UnicodeDecodeError):
        # 缓存损坏（含不是合法 UTF-8：read_text 在 json 之前就抛）：与「没有」等价，重新 bootstrap 即可
        return {"accounts": {}}
    except OSError as exc:
        # 读不到 ≠ 不存在。当成「没有缓存」会让 status 印「缓存 ✗」，而真相是根本读不了
        # ——用户会照着去重新 bootstrap（那也会失败）。core 层只抛项目异常（errors.py 开篇）。
        raise HomeUnavailable(
            f"无法读取密钥缓存：{CACHE_FILE}",
            hint=f"{exc}；请检查 AGENT_WECHAT_HOME 指向的位置是否可用") from exc
    # EA-049：**形状**归约——「损坏」的完整定义不止「JSON 解不开」：根不是对象、`accounts`
     # 不是对象、条目不是对象（合法 JSON 全都过得了 json.loads）此前会在下游 `.get()`
    # 处裸抛 AttributeError（穿透两个适配层）。一律按「损坏 = 空缓存」处理，与既有分支同义。
    accounts = raw.get("accounts") if isinstance(raw, dict) else None
    if not isinstance(accounts, dict):
        return {"accounts": {}}
    return {"accounts": {k: v for k, v in accounts.items() if isinstance(v, dict)}}


def load_cached_hex(bare: str) -> str | None:
    entry = _load_cache()["accounts"].get(bare)
    if not isinstance(entry, dict):
        return None
    hexstr = entry.get("passphrase_hex")
    return hexstr if isinstance(hexstr, str) else None


def _deprivilege(path: pathlib.Path) -> str | None:
    """sudo 环境下把文件/目录属主归还给真实用户，否则缓存普通用户读不了。

    EA-005：失败**不抛**——此刻缓存已经以 0600 落盘（跑引导的这个身份读得了），属主未
    归还只是「sudo 之外读不到」的降级；返回一句给用户看的警告，由引导流程转达。
    """
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if not (uid and gid):
        return None
    if path.is_symlink():
        return f"跳过符号链接的属主归还（{path}）"
    try:
        os.chown(path, int(uid), int(gid))
    except (OSError, ValueError) as exc:
        return f"属主未归还（{path}）：{exc}——sudo 之外的用户可能读不到密钥缓存"
    return None


def lock_file() -> pathlib.Path:
    """缓存读-改-写的锁文件（空文件）。**调用时求值**：测试重定向 `CACHE_FILE` 后要跟着走；
    `purge` 的产物清单从这里取路径（路径的唯一来源是拥有它的模块）。"""
    return CACHE_FILE.with_name(CACHE_FILE.name + ".lock")


def corrupt_copy() -> pathlib.Path:
    """损坏缓存的留底副本。**它装着密钥**（与缓存同级敏感），`purge --keys` 要一并删。"""
    return CACHE_FILE.with_name(CACHE_FILE.name + ".corrupt")


def leftover_tmp_files() -> list[pathlib.Path]:
    """`atomic_write` 写缓存或 `.corrupt` 副本时被 SIGKILL 留下的半成品（`passphrase.json.<pid>.<tid>.tmp`
    / `passphrase.json.corrupt.<pid>.<tid>.tmp`）。**装着全部账号的密钥**，`purge --keys` 要一并删。
    调用时求值（同 `lock_file`）；目录读不了按「没有」答，删不删得掉由 purge 的核查去报。"""
    return sorted(CACHE_FILE.parent.glob(CACHE_FILE.name + ".*.tmp"))


@contextlib.contextmanager
def _cache_lock(lock_path: pathlib.Path) -> Iterator[None]:
    """缓存读-改-写的跨进程互斥：`flock` 打在单独的锁文件上（缓存本身每次被 `os.replace`
    换掉 inode，锁在它上面没有意义）。同进程的两个线程各开各的 fd，flock 照样互斥。"""
    private.refuse_container_write(lock_path, what="密钥缓存锁")
    with private.open_append_private(lock_path) as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)   # 关文件即释放；显式解锁与其它锁同一写法


def _corrupt_raw() -> bytes | None:
    """既有缓存**非空**却解析不出合法形状（`_load_cache` 会把它当空缓存）时返回原始字节，否则 None。"""
    try:
        data = CACHE_FILE.read_bytes()
    except OSError:
        return None
    if not data.strip():
        return None
    try:
        raw = json.loads(data)
    except ValueError:        # JSONDecodeError 与 UnicodeDecodeError 都是它的子类
        return data
    accounts = raw.get("accounts") if isinstance(raw, dict) else None
    return None if isinstance(accounts, dict) else data


def save_cached_hex(bare: str, passphrase_hex: str) -> str | None:
    """写入密钥缓存。返回 None = 一切正常；否则是一句**给用户看的警告**（缓存已落盘）。

    EA-005：落盘的三个 IO 步骤此前全裸抛 OSError——core 只抛项目异常（errors.py 开篇
    那条契约），裸 OSError 会穿透两个适配层（CLI 一整个 traceback、MCP 落
    generic_payload）。文案沿用 `_load_cache` 同一句。
    """
    # F1（T9 复审）：目录的**建与判**都归 `private.ensure_home_dirs`——这里此前自建目录，
    # 于是 EA-003 的「必须是绝对路径」那道闸（长在 ensure_home_dirs 上）对**密钥缓存这条
    # 代价最高的写入路径**完全不起作用：AGENT_WECHAT_HOME 是相对值时 passphrase.json 照样
    # 落进进程 CWD。ensure_home_dirs 同时负责 mkdir（0700）与备份排除尝试。
    private.ensure_home_dirs()
    # 读整份 → 改本账号 → 整份写，三步之间没有锁时，两个并发的 bootstrap（不同账号）会各读各的、
    # 后写的盖掉先写的，丢一个账号的条目（要 sudo 重新引导 + 重新登录才能找回）。所以整个
    # 读-改-写在跨进程锁里做，**锁内重读**：拿到锁时看到的才是别人刚落盘的那份。
    lock_path = lock_file()
    try:
        with _cache_lock(lock_path):
            cache = _load_cache()
            cache.setdefault("accounts", {})[bare] = {
                "passphrase_hex": passphrase_hex, "captured_at": int(time.time()),
            }
            # `_load_cache` 把损坏文件当空缓存；紧接着整份覆盖就会静默丢掉其它账号。既有文件
            # 非空却解析不出来时，先留一份 `.corrupt`（0600，覆盖旧的），人还能从里面捞回密钥。
            if (bad := _corrupt_raw()) is not None:
                private.atomic_write(corrupt_copy(), bad)
            # **临时文件 + `os.replace`**：此前是 `CACHE_FILE.write_text` 原地截断再写，进程在中途
            # 被杀（SIGKILL / 断电）就留下半截 JSON——`_load_cache` 把它当「没有缓存」，**所有账号**
            # 的密钥一起丢，恢复要 sudo 重新引导 + 在微信里重新登录（全项目代价最高的一次恢复）。
            # 现在走 `private.atomic_write`（与任务注册表、媒体产物共用）：任何一步失败，盘上那份
            # 既有缓存都原样不动；临时文件以 0600 建出，任何中断都把它抹掉——它装着全部账号的
            # 密钥，sudo 下属主还是 root，留在盘上就没人清。崩溃（SIGKILL）留下的
            # `passphrase.json.<pid>.tmp` 同理，写之前顺手收掉。`.corrupt` 副本的残骸
            # （`passphrase.json.corrupt.<pid>.<tid>.tmp`）按缓存的名字认不出来，按副本的名字再扫一遍。
            private.sweep_stale_tmp(CACHE_FILE)
            private.sweep_stale_tmp(corrupt_copy())
            private.atomic_write(CACHE_FILE, json.dumps(cache, indent=2))
    except OSError as exc:
        raise HomeUnavailable(
            f"无法写入密钥缓存：{CACHE_FILE}",
            hint=f"{exc}；请检查 AGENT_WECHAT_HOME 指向的位置是否可用") from exc
    # 锁文件也要归还属主：sudo 下它是 root 建的 0600，不还的话之后普通用户保存缓存时打不开它
    side = [corrupt_copy()] if corrupt_copy().exists() else []
    warns = [w for w in (_deprivilege(CACHE_FILE), _deprivilege(lock_path),
                         *(_deprivilege(x) for x in side),
                         _deprivilege(private.HOME_DIR)) if w]
    return warns[0] if warns else None


# ---------- 派生与验证 ----------

def derive_key(passphrase: bytes, salt: bytes) -> bytes:
    """passphrase(32B) + 库 salt(16B) -> 该库专属 AES-256 密钥。"""
    return hashlib.pbkdf2_hmac("sha512", passphrase, salt, KDF_ITER, KEY_SZ)


def page1_hmac_ok(enc_key: bytes, page1: bytes, pgno: int = 1) -> bool:
    """用 enc_key 校验某库第 1 页的 HMAC。整个项目的真值判据。"""
    salt = page1[:SALT_SZ]
    mac_salt = bytes(b ^ 0x3A for b in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, FAST_KDF_ITER, KEY_SZ)
    hm = hmac_mod.new(mac_key, page1[SALT_SZ:PAGE_SZ - RESERVE + SALT_SZ], hashlib.sha512)
    hm.update(struct.pack("<I", pgno))
    return hmac_mod.compare_digest(hm.digest(), page1[PAGE_SZ - HMAC_SZ:])


def read_page1(db: pathlib.Path) -> bytes | None:
    """直接读库文件前 4096 字节。纯文件读，不经 sqlite，绝不触发 -shm 写入。"""
    try:
        with open(db, "rb") as f:
            return f.read(PAGE_SZ)
    except OSError:
        return None


def verify_passphrase(account: str, passphrase: bytes, *,
                      dbs: list[pathlib.Path] | None = None
                      ) -> tuple[list[tuple[str, bool]], int]:
    """对账号的库逐个校验 passphrase。返回 ([(库名, 是否通过)], **读不到的库数**)。

    EA-051：读不到（`read_page1` → None：权限/完全磁盘访问权限/文件被截断）此前被静默
    `continue`——与「HMAC 不过」在结果里完全同形，于是引导在「一个库都没读到」时给出
    **错误诊断**（「重试捕获」而不是「读不到库」）。第二个返回值让调用方分开说。
    """
    targets = dbs if dbs is not None else private.all_dbs(account)
    out: list[tuple[str, bool]] = []
    unreadable = 0
    for db in targets:
        p1 = read_page1(db)
        if not p1 or len(p1) < PAGE_SZ:
            unreadable += 1
            continue
        ok = page1_hmac_ok(derive_key(passphrase, p1[:SALT_SZ]), p1)
        out.append((f"{db.parent.name}/{db.name}", ok))
    return out, unreadable


def decode_cached_hex(bare: str, hexstr: str) -> bytes:
    """把缓存里的 hex 解成 32 字节 passphrase——**唯一解码口**（EA-049 的加固面）。

    F7（T9 复审）：解码点此前有两处（本函数的调用者 `get_passphrase` 与 `cli.cmd_status`），
    EA-049 只加固了前者——`status --verify-keys` 于是自成一条裸抛路径：坏 hex → ValueError
    穿透 CLI（一整个 traceback，破「core 只抛项目异常」那条契约），长度不足的值 → 照印
    「缓存✓ HMAC 0/0」，把「缓存坏了」显示成「密钥不匹配」。收口到一处，两个消费点同语义。
    """
    try:
        raw = bytes.fromhex(hexstr)
    except ValueError as exc:
        # 非法 hex（手工编辑、旧版本写过、写坏）。与「没有缓存」分开说：重新 bootstrap 能修好它。
        raise KeyNotFound(
            f"账号 {bare} 的 passphrase 缓存损坏（不是合法 hex）。"
            "请重新运行一次性引导（bootstrap）修复") from exc
    if len(raw) != KEY_SZ:
        # **长度**判据——`bytes.fromhex("ab")` 是合法的（1 字节），只靠 fromhex 挡不住「短值」；
        # 而 passphrase 恒为 32 字节（KEY_SZ）。
        raise KeyNotFound(
            f"账号 {bare} 的 passphrase 缓存损坏（长度 {len(raw)} 字节，应为 {KEY_SZ}）。"
            "请重新运行一次性引导（bootstrap）修复")
    return raw


def get_passphrase(account: str) -> bytes:
    """取账号的 passphrase（裸 wxid 键）。无缓存则抛 KeyNotFound 并给出指引。"""
    bare = private.bare_wxid(account)
    hexstr = load_cached_hex(bare)
    if not hexstr:
        raise KeyNotFound(
            f"账号 {bare} 尚无 passphrase 缓存。请运行一次性引导：\n"
            f"  1. killall WeChat && sudo codesign --force --deep --sign - /Applications/WeChat.app\n"
            f"  2. 重启微信并登录 {bare}\n"
            f"  3. 未做过全局安装的先跑：uv tool install --editable <仓库路径>\n"
            f"  4. sudo PYTHONDONTWRITEBYTECODE=1 ~/.local/bin/agent-wechat bootstrap"
            f"   （期间在微信内退出登录再重新登录一次）")
    return decode_cached_hex(bare, hexstr)


