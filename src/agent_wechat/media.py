"""媒体层：图片 dat 解密、语音 SILK、视频定位（spec: 2026-09-14-media-decrypt-design）。

算法事实全部来自本机实测（spec §2）与 WeFlow/WeFlowPP 的格式研究（Python 独立实现，
未复制任何上游代码）。密钥纯磁盘推导：kvcomm 文件名 code + md5(code+裸wxid)[:16]（ASCII）
+ dat 尾部统计 xorKey；**推导后必须用样本验证，不验证不交付**——样本**优先取 V2**（EA-020）：
  只有 V2 样本才验得到 aesKey（V0/V1 的解密输出与它无关，会让验证门空转、「第一个 code 就
  过」）。一个 V2 样本都没有时回落（xor 那半照验），并把 aesKey 标为**未验证**（→ degraded）。

红线：code/aesKey/xorKey 是推导材料，视同密钥——不进日志、错误消息、repr。
依赖方向（单向，不得反向）：**media 可以 import store；store 不得 import media**；本模块**不在顶层** import reader（reader 顶层可以 import 本模块）；唯一的反向使用是
贴纸回源里**函数内惰性** import `reader.MessageReader` 现取原始 XML（文档化的例外，
理由见 `sticker_cdn_urls`）。唯一的 store 调用点是视频导出的 refs 驱动归属
（`store.media_refs_by_chat` / `count_media_refs`）——视频树是账号级的，没有索引就无从知道
某条视频属于哪个会话（spec §4.7）。
"""
from __future__ import annotations

import base64
import binascii
import datetime
import hashlib
import os
import pathlib
import re
import selectors
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import http.client
import urllib.error
from collections.abc import Callable, Sequence
import urllib.request
from dataclasses import dataclass, field
from typing import IO, Literal

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from . import decrypt, errors, exclusions, messages, paths, store
from . import keys as keys_mod

# 可选依赖：缺 pilk 只意味着语音出原始 .slk（能力级降级），不是导入失败。
# 顶层 import（而非函数内）——`media.decrypt` 同理（Ruling 17）：测试要在调用前
# 就能 monkeypatch 掉它们，函数内 import 会让属性在调用前不存在。
try:
    import pilk
    _PILK = pilk
except ImportError:  # pragma: no cover
    _PILK = None

# ---------- 图片容器 ----------

V1_SIG = b"\x07\x08\x56\x31\x08\x07"
V2_SIG = b"\x07\x08\x56\x32\x08\x07"

MAGICS: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xd8\xff", "jpg"), (b"\x89PNG", "png"), (b"GIF8", "gif"),
    (b"RIFF", "webp"), (b"wxgf", "wxgf"),
)


def detect_ext(buf: bytes) -> str | None:
    for sig, ext in MAGICS:
        if buf.startswith(sig):
            return ext
    return None


def _pkcs7_strip(plain: bytes) -> bytes:
    """严格 PKCS#7：pad 越界或尾字节不全等都是密钥不对——抛 DecryptError，绝不返回乱明文。"""
    if not plain:
        raise errors.DecryptError("AES 段解密结果为空")
    pad = plain[-1]
    if not (0 < pad <= 16) or plain[-pad:] != bytes([pad]) * pad:
        raise errors.DecryptError("PKCS#7 校验失败（图片密钥很可能不匹配）")
    return plain[:-pad]


def _xor1(data: bytes, key: int) -> bytes:
    """单字节 XOR，走 `bytes.translate`（C 层查表）。此前逐字节纯 Python，10 MB dat 实测 1.95 s。"""
    return data.translate(bytes(i ^ key for i in range(256)))


def decrypt_dat(data: bytes, keys: MediaKeys) -> bytes:
    """dat 解密：V2 = 15B 头 + aligned(aesSize) AES-128-ECB 段 + 中段直通 + 末 xorSize XOR；
    V1 = 剥 6B 明文魔数后余下单字节 XOR；V0 = 全文件单字节 XOR。布局与恒等式见 spec §2.1。

    V2 的长度校验只覆盖 AES 段与 XOR 尾：中段直通部分没有长度字段，文件在中段被截断时这里
    **不会**抛（完整性由调用方 `image_complete` 验）。"""
    if data[:6] != V2_SIG:
        if data[:6] == V1_SIG:
            data = data[6:]        # V1 魔数明文存储：剥掉再 XOR，输出才是图片本体（乱前缀过不了 detect_ext）
        return _xor1(data, keys.xor_key)
    if len(data) < 15:
        raise errors.DecryptError("dat 文件不足 15 字节头")
    aes_size = int.from_bytes(data[6:10], "little")
    xor_size = int.from_bytes(data[10:14], "little")
    aligned = aes_size + (16 - aes_size % 16)      # 已对齐也 +16（整块 PKCS#7）
    payload = data[15:]
    if xor_size < 0 or aligned > len(payload) or xor_size > len(payload) - aligned:
        raise errors.DecryptError("dat 长度字段与文件大小不符（截断或损坏）")
    dec = Cipher(algorithms.AES(keys.aes_key_ascii), modes.ECB()).decryptor()
    plain = _pkcs7_strip(dec.update(payload[:aligned]) + dec.finalize())
    remaining = payload[aligned:]
    raw_len = len(remaining) - xor_size
    tail = _xor1(remaining[raw_len:], keys.xor_key)
    return plain + remaining[:raw_len] + tail


# ---------- 密钥推导 ----------

@dataclass(frozen=True, repr=False)
class MediaKeys:
    xor_key: int
    aes_key_ascii: bytes               # md5 hex 前 16 字符的 ASCII 字节（不是 hex 解码！）
    code: str
    aes_verified: bool                 # EA-020：验证门是否**真的**验过 aesKey（见 _scan_dats）

    def __repr__(self) -> str:         # 显式遮蔽：密钥与推导材料不进日志（全局红线）
        return "MediaKeys(***)"


_KVCOMM_SUBDIRS = ("app_data/net/kvcomm", "app_data/ilink/kvcomm")
_CODE_RE = re.compile(r"^key_(\d+)_")


def _kvcomm_codes() -> list[str]:
    """kvcomm 密钥码候选（Documents 与 Data 两级都试；去重保序）。

    目录读不了（权限/坏符号链接）只是**这一个**目录不可用：跳过它继续找别的目录——
    让裸 OSError 逃出去会击穿「core 只抛项目异常」的契约，而它想表达的降级语义本来
    就是能力级的（拿不到 code 会在验证阶段归到 MediaKeyError）。
    """
    codes: list[str] = []
    for base in (paths.CONTAINER, paths.CONTAINER.parent):
        for sub in _KVCOMM_SUBDIRS:
            d = base / sub
            if not d.is_dir():
                continue
            try:
                entries = list(d.iterdir())      # 先落地：生成器迭代中途也可能抛 OSError
            except OSError:
                continue
            for f in entries:
                m = _CODE_RE.match(f.name)
                if m and m.group(1) not in codes:
                    codes.append(m.group(1))
    # EA-020：`iterdir` 的顺序是文件系统的函数——不排序的话「哪个 code 先被试」不确定，
    # 而验证门在样本不是 V2 时**第一个 code 就会过**（错钥因此可能被放行）。
    return sorted(codes)


def _attach_dats(account: str) -> list[pathlib.Path]:
    """attach 树里的样本 dat（供 xorKey 统计与密钥验证；Ruling 16）。

    glob 是惰性的，**必须**经 `_safe_iter` 立即物化：否则目录读不了时，异常会从
    `_scan_dats` 的 for 里裸奔出 core 层（F10：原文引的 `_derive_xor_key` 已改名，
    `derive_keys` 也不再是 `next(iter(...))`）。
    读不了 = 没有样本，落回 derive_keys 既有的「无样本」MediaKeyError。
    """
    return _safe_iter(paths.XWECHAT_FILES / account / "msg/attach", "*/*/Img/*.dat")


# 验证门用的 V2 样本个数上限：只拿一个样本时，恰好是截断/损坏的 dat 会让所有 code 都解不开，
# 被误报成「密钥码不匹配」并关停全部图片导出；多取几个，任一个验证通过即放行。
_V2_SAMPLES = 5


def _scan_dats(dats: Sequence[pathlib.Path], limit: int = 200, v2_wanted: int = _V2_SAMPLES
               ) -> tuple[int | None, list[pathlib.Path]]:
    """扫样本 dat 一次，返回 `(xor_key, 至多 v2_wanted 个 V2 样本)`。

    - xor_key：**尾部两字节**（EA-086：不整文件读）b[-2]^0xFF == b[-1]^0xD9（JPEG EOI）
      取众数；≥4 个一致才认可。**尾部采样仍只看前 `limit` 个**。
    - V2 样本（EA-020）：验证门验的是「样本能解出已知魔数」，而**样本的格式决定了它
      验什么**——V0/V1 样本走纯 XOR 分支，输出与 `aes_key_ascii` 无关，于是「第一个 code
      就过」，错钥被放行（后续 V2 图只体现在 `image.failed` 涨）。挑出 V2 样本，验证门才
      真的验到 aesKey。同一次 open 里顺手读头 6 字节（不新增遍历）。头读不了的样本自然
      不算 V2 候选。
      前 `limit` 个里找不够 V2 时（前面全是旧格式）**继续顺序读其余 dat 的头 6 字节**（只读头、
      不读尾）直到找够，否则验证门会退化成只验 xorKey。
    """
    counts: dict[int, int] = {}
    v2_samples: list[pathlib.Path] = []
    scanned = 0
    for p in dats:
        tail_phase = scanned < limit
        if not tail_phase and len(v2_samples) >= v2_wanted:
            break
        tail = b""
        try:
            if p.stat().st_size < 8:
                continue
            with p.open("rb") as f:
                head = f.read(len(V2_SIG))
                if head == V2_SIG and len(v2_samples) < v2_wanted:
                    v2_samples.append(p)
                if tail_phase:
                    f.seek(-2, os.SEEK_END)
                    tail = f.read(2)
        except OSError:
            continue
        if tail_phase:
            if len(tail) == 2:            # F8：先判长度再索引（stat 与读之间的截断竞态）
                k = tail[0] ^ 0xFF
                if k == tail[1] ^ 0xD9:
                    counts[k] = counts.get(k, 0) + 1
            scanned += 1
    if not counts:
        return None, v2_samples
    k, n = max(counts.items(), key=lambda kv: kv[1])
    return (k if n >= 4 else None), v2_samples


def _is_v1(p: pathlib.Path) -> bool:
    """头 6 字节是 V1 魔数。读不了返回 False（交给调用方的读取路径去报）。"""
    try:
        with p.open("rb") as f:
            return f.read(len(V1_SIG)) == V1_SIG
    except OSError:
        return False


def derive_keys(account: str) -> MediaKeys:
    """推导并**验证**图片密钥。无 code / 无样本 / 验证不过 → MediaKeyError（能力级降级）。"""
    codes = _kvcomm_codes()
    dats = list(_attach_dats(account))        # EA-086：物化一次，两个消费者共用
    xor_key, v2_samples = _scan_dats(dats)
    # 样本选择（F10，T9 复审——上一版这段注释不实，说「排序让 V2 样本的选择也不依赖文件
    # 系统顺序」，而实际只对**回落**那半边排了序）：`dats` 保持 glob 顺序，**不排序**——
    # 排序在这里不可观测（`derive_keys` 不暴露「用了哪个样本」），只会给「哪个样本被选中」
    # 引入一份没有测试守护的行为变化。而「挑中哪几个 V2 样本」**不影响正确性**：任一个
    # V2 样本都能同等验到 aesKey（这正是这一门要验的东西）。回落取首个（glob 顺序）。
    # 回落**跳过 V1**（D16）：V1 布局未经真机样本确认，按它解不出魔数时会被误判成「密钥码
    # 不匹配」，MediaKeyError 连只需 XOR 的 V0 图一并关掉。头读不了的不算 V1——照旧入选，
    # 由下面的 read_bytes 归到「样本读不出来」。只剩 V1 时走「无可用样本」。
    fallback = None if v2_samples else next((p for p in dats if not _is_v1(p)), None)
    samples = v2_samples if v2_samples else ([fallback] if fallback is not None else [])
    if not samples:
        raise errors.MediaKeyError(
            "msg/attach 下没有可用的样本 dat（V1 格式未经样本确认、不作验证样本），图片密钥无从验证")
    if xor_key is None:
        raise errors.MediaKeyError("样本 dat 尾部统计不出一致的 xorKey")
    blobs: list[bytes] = []
    read_err: OSError | None = None
    for sample in samples:
        try:
            blobs.append(sample.read_bytes())
        except OSError as exc:
            # 读不了一个样本只是少一个验证手段；一个都读不了才没法验证、只能能力级降级。
            # 裸 OSError 逃出去会击穿 core 的错误契约（适配层翻译不了它）。
            read_err = read_err or exc
    if not blobs:
        raise errors.MediaKeyError(
            "验证用的样本 dat 读不出来，图片密钥无从验证",
            hint=f"{read_err}；图片解密不可用，语音/视频不受影响") from read_err
    if not codes:
        raise errors.MediaKeyError(
            "没有可用的 kvcomm 密钥码",
            hint="图片解密不可用；语音/视频不受影响。检查微信容器下 app_data/net/kvcomm "
                 "是否有 key_<数字>_… 文件（微信未登录过或刚更新时可能暂缺）")
    bare = paths.bare_wxid(account)
    for code in codes:
        keys = MediaKeys(
            xor_key=xor_key,
            aes_key_ascii=hashlib.md5((code + bare).encode()).hexdigest()[:16].encode("ascii"),
            code=code,
            aes_verified=bool(v2_samples))
        for blob in blobs:
            try:
                out = decrypt_dat(blob, keys)
            except errors.DecryptError:
                continue                  # 这个样本（可能截断/损坏）验不过，试下一个
            if detect_ext(out):
                return keys
    raise errors.MediaKeyError(
        "kvcomm 密钥码与账号不匹配（或样本 dat 损坏）",
        hint="图片解密不可用；语音/视频不受影响。若微信刚更新过可重试，或检查 kvcomm 目录")


# ---------- 定位 ----------

def month_of(ts: int) -> str:
    """时间戳 → 本地时区 YYYY-MM。微信按**本机本地月**建目录，用 UTC 会在月初/月末错位。
    源表 `create_time` 可为 NULL（与消息 ts 归 0 同口径），None 也落 1970-01 而不是裸 TypeError。"""
    try:
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m")
    except (TypeError, ValueError, OverflowError, OSError):
        return "1970-01"


def _shift_month(mon: str, delta: int) -> str:
    y, m = int(mon[:4]), int(mon[5:7])
    i = y * 12 + (m - 1) + delta
    return f"{i // 12:04d}-{i % 12 + 1:02d}"


def month_bounds(months: list[str]) -> list[tuple[int, int]]:
    """月份 → [lo, hi) 的 unix 秒区间，用与 month_of 同一套本地时区规则。

    `month_of` 是 `datetime.fromtimestamp(ts).strftime("%Y-%m")`（**本地时区**），
    所以下界必须是本地时间的当月 1 日 00:00 —— 用 UTC 会让跨月边界错一天。
    月份串须已是 `YYYY-MM`（调用方校验格式后），本函数**不再校验形状**。

    **形状合不等于可表示**：调用方的 `MONTH_RE` 是纯形状判据，`9999-12` 与 `0000-01`
    都逐字符合规（四位年 + 合法月），但 `datetime` 的年是 1–9999，而上界还要算
    **下个月**的 1 号（`y + mo // 12`），于是
      · `0000-01` → `ValueError: year 0 is out of range`
      · `9999-12` → `ValueError: year 10000 is out of range`
    **边界是平台/时区相关的，别去预测它**：`.timestamp()` 走本地时区，UTC+ 的机器上
    `0001-01` 也会越界（本地 1 月 1 日 00:00 折回 UTC 就成了 year 0；本机实测如此），
    所以「年份须在 1–9998」只是一句**给用户的实用区间**，不是判据。判据就是这段
    `except`——**能表示与否由 `datetime` 说了算，不由我们猜**。
    裸 `ValueError` 会一路穿透到 CLI（traceback）与 MCP（「内部错误」），而
    `chat_export` / `USAGE.md` / `TOOLS.md` 对 `--months` 的宣称是「格式不符**一律报错**
    （返回 error）」——用户拿到的必须是一句带修复指引的中文，不是一个年份上界的 traceback。

    故**在这一处**把越界翻成 `SearchInputError`（`media` 自己的名字空间里原本就没有
    月份相关的错误类型，而这就是一条「入参不合法」）。四个调用点共用本函数，
    改这里 `media export` / `message_media` / `chat export` 一并变好。
    **不要在调用点各加一层 try**：那是同一段校验的四份副本，正是本分支立 `chat_text.py`
    要消掉的那类分叉（丙 R21）。
    """
    out: list[tuple[int, int]] = []
    for m in months:
        y, mo = int(m[:4]), int(m[5:7])
        try:
            lo = int(datetime.datetime(y, mo, 1).timestamp())
            hi = int(datetime.datetime(y + mo // 12, mo % 12 + 1, 1).timestamp())
        except (ValueError, OverflowError, OSError) as exc:
            raise errors.SearchInputError(
                f"月份 {m} 超出可表示的时间范围（年份须在 1–9998；"
                f"9999-12 的下个月已是 year 10000）") from exc
        out.append((lo, hi))
    return out


_SUFFIX_PRIORITY = ("_hd", "_h", "", "_b", "_t")


def resolve_image(account: str, chat_md5: str, ts: int, file_key: str) -> pathlib.Path | None:
    """消息 → dat 文件。月份按本地时区，miss 自动试相邻月；后缀 _hd/_h > 裸名 > _b/_t。"""
    mon = month_of(ts)
    for m in (mon, _shift_month(mon, -1), _shift_month(mon, 1)):
        d = paths.XWECHAT_FILES / account / "msg/attach" / chat_md5 / m / "Img"
        if not d.is_dir():
            continue
        for suf in _SUFFIX_PRIORITY:
            p = d / f"{file_key}{suf}.dat"
            if p.exists():
                return p
    return None


def _mp4_incomplete(p: pathlib.Path) -> bool:
    """视频本体**能读、且**顶层 box 链不完整（D19d）：从头按 box 头（4 字节大端 size + 4 字节
    type；size==1 时其后 8 字节是 largesize；size==0 表示延伸到文件尾）逐个跳，必须**恰好**
    走到文件长度（末尾不足一个 box 头的 1–7 个零碎字节放行），且见过 moov，否则不完整。
    只 seek 读各 box 头，不整文件读入。

    不要求首个 box 是 ftyp：老 QuickTime 文件是 `wide`+`mdat`+`moov`，没有 ftyp 也能播；
    尾部零碎字节同理——播放器都忽略它们，判成半截会让完整视频永远只导出缩略图。

    读不了返回 False（不在这里下结论）：「文件在但读不了」由复制那一步照旧计 missing（Ruling 9）。"""
    seen: set[bytes] = set()
    pos = 0
    try:
        with p.open("rb") as f:
            total = os.fstat(f.fileno()).st_size
            while pos < total:
                if total - pos < 8:
                    break                       # 放不下一个 box 头的零碎尾巴：不算残缺（见上）
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    return True
                size = int.from_bytes(hdr[:4], "big")
                seen.add(hdr[4:8])
                if size == 1:
                    large = f.read(8)
                    if len(large) < 8:
                        return True
                    size = int.from_bytes(large, "big")
                    if size < 16:
                        return True
                elif size == 0:
                    size = total - pos
                elif size < 8:
                    return True
                pos += size
    except OSError:
        return False
    return not (pos <= total and b"moov" in seen)      # pos < total 只可能来自上面的零碎尾巴


def resolve_video(account: str, ts: int, file_key: str) -> tuple[pathlib.Path, bool] | None:
    """消息 → 视频本体（明文 mp4）；miss 回退缩略图 → (路径, True)。

    本体的顶层 box 链不完整（微信还没下完）按「本体不在」处理（`_mp4_incomplete`）：
    回退缩略图，导出侧不会把半截视频当本体、被 `already(accept_thumb=False)` 永久占位。"""
    mon = month_of(ts)
    for m in (mon, _shift_month(mon, -1), _shift_month(mon, 1)):
        d = paths.XWECHAT_FILES / account / "msg/video" / m
        if not d.is_dir():
            continue
        for name in (f"{file_key}.mp4", f"{file_key}_raw.mp4"):
            p = d / name
            if p.exists() and not _mp4_incomplete(p):
                return (p, False)
        t = d / f"{file_key}_thumb.jpg"
        if t.exists():
            return (t, True)
    return None


def resolve_sticker(account: str, md5: str) -> tuple[pathlib.Path, bool] | None:
    """贴纸本体 → `(路径, 是否缩略图)`；本机没有 → None。

    目录布局实测（2026-09-22）：`business/emoticon/{Persist,Thumb}/<md5[:2]>/…`，
    **按 md5 内容寻址**——同一个 md5 只有一份。Thumb 的文件带 `.thumb` 后缀，
    Persist 的不带。

    `Persist` 优先：它是本体，`Thumb` 是缩略图（实测中位 16,016 B vs 4,880 B）。
    返回值第二位把这件事挑明，调用方**必须**把它透出去——与 video 命中缩略图时
    算 `exportable` 同一个理由：不能让「只有一张小图」看起来像「本体在」。

    **这里只做定位，不解密**（本机文件的加密方案两轮 spike 均未破，spec 附录 C/E.4）。
    唯一的调用方拿它判「本机有没有那份加密副本」，用于 `degraded` 文案。
    """
    root = paths.XWECHAT_FILES / account / "business/emoticon"
    p = root / "Persist" / md5[:2] / md5
    if p.is_file():
        return (p, False)
    t = root / "Thumb" / md5[:2] / f"{md5}.thumb"
    if t.is_file():
        return (t, True)
    return None


# ---------- 消息 → 媒体引用（media_refs 的数据源） ----------

# 实测（spec §2.6）：dat/mp4 文件名哈希在 packed_info_data 里（32-hex）；
# XML md5 与文件名**无关**（19,832 条 0 命中），只作 packed 缺失时的兜底记录。
_HEX32 = re.compile(r"[0-9a-fA-F]{32}")
# `[^<>]` 而不是 `[^>]`：后者遇到大量 `<img ` 且没有 `>` 的内容时，每个起点都一路扫到串尾
# （平方级：实测 256 KB 约 40s）。合法 XML 的属性值里不会出现裸 `<`，所以扫描在下一个 `<`
# 处就停——线性，且不像封顶那样会截断真实的长标签（贴纸 / 图片标签带好几段 CDN URL）。
_XML_MD5 = re.compile(r'<(?:img|videomsg)[^<>]*?\smd5="([0-9a-fA-F]{16,32})"')


def extract_media_ref(local_type: int, content: str | None,
                      packed: bytes | None) -> tuple[str, str, str | None] | None:
    """(kind, file_key, xml_md5)；非图片/视频或两处都没有 → None。纯函数。"""
    if local_type == messages.TYPE_IMAGE:
        kind = "image"
    elif local_type == messages.TYPE_VIDEO:
        kind = "video"
    else:
        return None
    file_key = xml_md5 = None
    if packed:
        m = _HEX32.search(packed.decode("latin-1", "ignore"))
        if m:
            file_key = m.group(0).lower()
    if content:
        m = _XML_MD5.search(content)
        if m:
            xml_md5 = m.group(1).lower()
    if file_key is None and xml_md5 is not None and len(xml_md5) == 32:
        file_key = xml_md5                # 兜底（现网命中率 0，仅防 packed 缺失）
    if file_key is None:
        return None
    return (kind, file_key, xml_md5)


# 贴纸 `<emoji>` 的属性取值。**用正则不用 XML 解析器**：与 extract_media_ref 对
# `<img>`/`<videomsg>` 的处理同一手法，且对畸形载荷更耐操——本函数契约是
# 「对任意 str 全定义、不抛」（载荷对手可控），解析器会抛。
# **属性与 `=` 之间的空白因消息而异，必须容忍**：实测最新 400 条贴纸里 **193 条**
# 把属性写成 `cdnurl = "…"` / `aeskey= "…"`，而且**同一个 XML 内还会混用**
# （`md5="…"` 紧写、`cdnurl = "…"` 带空格）。写死 `attr="` 会**静默漏掉 48%**——
# 2026-09-23 实测：`cdnurl` 与 `desc` 严格匹配 163/400、宽松 356/400。
# 这正是本仓库最贵的那类缺陷：夹具编码了想象中的形态，代码与测试互相印证，全绿而功能为零。
_ATTR_EQ = r'\s*=\s*'


def _emoji_attr_re(name: str, value: str = r'[^"]*') -> re.Pattern[str]:
    """`<emoji>` 上某个属性的取值。**唯一出处**——解析与 CDN 取件都从这里派生。

    `value` 是该属性的**取值形态**：只有 `md5` 需要收紧成 32-hex（`extract_sticker_ref`
    的契约要求非法 md5 一律返回 None，而通用 `[^"]*` 会把 `md5="short"` 也放进来）。
    """
    return re.compile(rf'<emoji\b[^<>]*?\s{re.escape(name)}{_ATTR_EQ}"({value})"')   # `[^<>]`：见 `_XML_MD5`


# **不要叫 `_HEX32`**：本模块已有一个同名的**编译后**正则（`extract_media_ref` 在用），
# 复用那个名字会把它遮蔽成一个字符串，静默打断 `extract_media_ref`（写完当场踩过一次）。
_HEX32_PAT = r'[0-9a-fA-F]{32}'

_STICKER_MD5 = _emoji_attr_re("md5", _HEX32_PAT)
_STICKER_ATTR = {a: _emoji_attr_re(a) for a in ("desc", "emojiattr", "productid")}
# 两种载荷形态**不一样**，这是本函数最容易写错的地方（自审实测：写错过一次，
# 三个真实夹具全部返回 None，整个名称特性会静默归零）：
#
#   desc      = `\x0a <len> <lang> \x12 <len> <text>` 的重复
#               例：`\n\x0f` + (`\n\x05zh_cn\x12\x06谢谢`) + (`\n\x05zh_tw\x12\x00`) + …
#   emojiattr = `\x0a <len> <text>`，**没有语言、也没有 \x12 分隔符**
#               例：`\n\x06谢谢`
#
# 所以匹配 `zh_cn` 必须锚在 `\x12` 上（它只在 desc 形态里出现），
# 而 emojiattr 走「整串找中文」的兜底。
_PROTO_ZHCN = re.compile(rb"zh_cn\x12(.)", re.S)
_CJK = re.compile(r"[一-鿿]+")


def _loc_of_msg_key(msg_key: str) -> tuple[str, str, int] | None:
    """`account|chat_md5|shard|local_id|create_time`（或 v10 前的 4 段）→
    `(chat_md5, shard, local_id)`；形状不合法 → None。

    EA-085：此前 `_locs` 只查「四段」，末段不是数字时 `int()` 裸抛 `ValueError`（core 层
    只抛项目异常）——坏索引会让整批贴纸导出崩。判据收在这里，坏键由调用方按 `failed` 归口。
    判据必须是 `isdecimal`（可 `int` 解析）而不是 `isdigit`——后者含 `²`/`⑦` 这类
    Numeric_Type=Digit 的字符，`int()` 照样抛（F5，T6 复审）。
    """
    kp = messages.split_key(msg_key)
    return None if kp is None else (kp.chat_md5, kp.shard, kp.local_id)


def _sticker_name(raw_b64: str | None) -> str | None:
    """`desc` / `emojiattr` 的 Base64 protobuf → 中文名。

    **任何一步失败都返回 None，绝不抛**：Base64 非法、protobuf 形状不符、没有中文——
    都只是「这一条拿不到名字」，不该把整条贴纸拖成 None。

    `desc` 取 `zh_cn` 那一块。**长度前缀按字节切，不是按字符**：「谢谢」是 2 字符 6 字节，
    按字符切会多吃 4 个字符。`zh_cn` 存在但为空（实测 zh_tw/default 可为空串）时同样
    落到兜底，**不要**顺手取「zh_cn 之后第一个中文」——那会拿到下一个语言块的文本。
    """
    if not raw_b64:
        return None
    try:
        blob = base64.b64decode(raw_b64 + "=" * (-len(raw_b64) % 4))
    except (binascii.Error, ValueError):
        return None
    m = _PROTO_ZHCN.search(blob)
    if m:
        seg = blob[m.end():m.end() + m.group(1)[0]]
        names = _CJK.findall(seg.decode("utf-8", "replace"))
        if names:
            return names[-1]
    # 兜底：emojiattr（无语言标注）与 zh_cn 为空的情形——取整串第一个中文串。
    names = _CJK.findall(blob.decode("utf-8", "replace"))
    return names[0] if names else None


def extract_sticker_ref(local_type: int, content: str | None
                        ) -> tuple[str, str | None, str | None] | None:
    """`(md5, name, pack_id)`；非 47 或 XML 里没有合法 md5 → None。**纯函数、不抛。**

    与 `extract_media_ref` 的分工：那个只认图片/视频（`TYPE_IMAGE`/`TYPE_VIDEO`），
    本函数只认贴纸（`TYPE_STICKER`）。两者互斥，调用方按 msg_type 择一。

    **只取三样东西，别的一律不要**：`md5`（文件定位与短 ID）、中文名（显示）、
    `pack_id`（包归属）。**注意 `pack_id` 只被返回、不被持久化**：调用方
    （`reader._decode_row`）把它解包成 `_pack` 后即丢弃，`messages` / `media_refs` /
    `msg_parts` 三张表都没有存它的列——别把它读成「已经记下了包归属」。
    XML 里还有 `cdnurl` / `aeskey` / `encrypturl` 等凭据，**它们绝不进入返回值**——
    贴纸 XML 不落库是凭据问题的结构性根治（spec §7.1），一旦把凭据带出去，那道防线就没了。
    """
    if local_type != messages.TYPE_STICKER or not content:
        return None
    m = _STICKER_MD5.search(content)
    if not m:
        return None
    md5 = m.group(1).lower()
    name = None
    for attr in ("desc", "emojiattr"):        # desc 优先：它是多语言的，更可能有 zh_cn
        a = _STICKER_ATTR[attr].search(content)
        if a and (name := _sticker_name(a.group(1))):
            break
    pk = _STICKER_ATTR["productid"].search(content)
    return (md5, name, pk.group(1) if pk else None)


# ---------- 导出 ----------

@dataclass
class Counts:
    ok: int = 0
    failed: int = 0
    missing: int = 0
    raw_only: int = 0      # voice 专属：pilk 缺失时导出原始 .slk 的数量
    decode_failed: int = 0  # voice 专属：pilk 在、但解码失败而存成 .slk 的数量（下次导出重试）
    thumb: int = 0         # video 专属：回退缩略图数量
    skipped: int = 0       # 本次因产物**已存在**或**本轮内重复**（EA-084：同一个贴纸 md5 只取一次件）而跳过的**文件**数（有本体的视频，其缩略图不再另写，故不另计）；不吃 --limit 预算
    remaining: int = 0     # 撞上 --limit 后本会导出的条数（只计数，不落盘）


@dataclass
class MediaReport:
    image: Counts = field(default_factory=Counts)
    voice: Counts = field(default_factory=Counts)
    video: Counts = field(default_factory=Counts)
    sticker: Counts = field(default_factory=Counts)
    degraded: list[str] = field(default_factory=list)
    truncated: bool = False
    out_dir: str = ""      # 实际使用的输出根（export_media 赋值；CLI/MCP 信封从这取，不重算）

    def to_dict(self) -> dict:
        return {"image": {"ok": self.image.ok, "failed": self.image.failed,
                          "missing": self.image.missing,
                          "skipped": self.image.skipped, "remaining": self.image.remaining},
                "voice": {"ok": self.voice.ok, "failed": self.voice.failed,
                          "raw_only": self.voice.raw_only,
                          "decode_failed": self.voice.decode_failed,
                          "skipped": self.voice.skipped, "remaining": self.voice.remaining},
                "video": {"ok": self.video.ok, "thumb": self.video.thumb,
                          "missing": self.video.missing,
                          "skipped": self.video.skipped, "remaining": self.video.remaining},
                "sticker": {"ok": self.sticker.ok, "failed": self.sticker.failed,
                            "missing": self.sticker.missing,
                            "skipped": self.sticker.skipped,
                            "remaining": self.sticker.remaining},
                "degraded": list(self.degraded), "truncated": self.truncated}


FFMPEG_CANDIDATES = ("ffmpeg", "/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg")
_ffmpeg_cache: str | None | Literal[False] = False    # False = 未探测


def _lacks_hevc(ff: str) -> bool:
    """`ffmpeg -decoders` 里确认**没有** HEVC 解码器 → True。探测本身失败（起不来/超时/
    退出码非 0）算「不知道」→ False：照旧去转码，不因一次探测失败就把转码能力整个关掉。"""
    try:
        r = subprocess.run([ff, "-hide_banner", "-decoders"], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    out = r.stdout if isinstance(r.stdout, bytes) else b""
    return r.returncode == 0 and b"hevc" not in out.lower()


def _find_ffmpeg() -> str | None:
    """探测一次并缓存：wxgf 转码是**可选**能力，找不到就退回存原容器，不算错误。

    没有 HEVC 解码器的 ffmpeg（精简编译）等同于没有：否则每个 wxgf 每轮都转码失败、计
    failed、永远重试，却没有任何降级提示。按「无 ffmpeg」处理后走原有路径——存原容器、
    报 degraded，`already()` 也把已存的 .wxgf 算作完成。"""
    global _ffmpeg_cache
    if _ffmpeg_cache is False:
        _ffmpeg_cache = None
        for c in FFMPEG_CANDIDATES:
            try:
                r = subprocess.run([c, "-version"], capture_output=True, timeout=10)
                if r.returncode == 0 and not _lacks_hevc(c):
                    _ffmpeg_cache = c
                    break
            except (OSError, subprocess.TimeoutExpired):
                continue
    return _ffmpeg_cache


def _wxgf_to_jpeg(data: bytes, dest: pathlib.Path) -> bool | None:
    """wxgf（HEVC 容器）→ 首帧 JPEG，原子落到 dest（必需：微信目录只读）。

    dest 由调用方算成 out_root 下的终路径。HEVC 流走 stdin、JPEG 走 **stdout**（`image2pipe`）
    交回本进程，再由 `paths.atomic_write` 以 0600 落盘：
    - 此前让 ffmpeg 直写 dest——路径里有 `%d` 时（`--out` 指向的目录名可以是任何东西）
      ffmpeg 把它当图像序列模板，转码静默失败；
    - ffmpeg 直写的文件权限跟 umask，本进程被杀后还会留下一个权限没收紧的明文图。
    全过程一个中间文件都不落——**绝不能**把临时文件写到微信数据目录里（那是本次导出的
    前置红线）。转不了（无 ffmpeg 或其不含 HEVC 解码器 / 找不到 HEVC 起始码 / 超时 / 落盘失败）→ False，调用方退回存
    .wxgf 原容器。**ffmpeg 报了解码错误**（退出码非 0，或 `-loglevel error` 下 stderr 有输出）→ None：
    调用方计 failed、不落盘、下次重试——流可能是半截的，产出的首帧不可信（第八轮用户选定照此处理）。
    第八轮实测的「约 1 成带 `missing picture in access unit`」来自从头部的假起始码起读，
    改从 VPS 起读后真机 317 张全部无报错（第十轮）。
    """
    ff = _find_ffmpeg()
    if ff is None:
        return False
    # 从 VPS（NAL 头 0x40 0x01）起读：wxgf 头的整数字段里常有 00 00 00 01，从第一个起始码喂
    # 进去 ffmpeg 会先读到一段假的 access unit 并报 missing picture（第十轮真机实测约两成）。
    i = data.find(b"\x00\x00\x00\x01\x40\x01")
    if i < 0:
        i = data.find(b"\x00\x00\x00\x01")
    if i < 0:
        return False
    try:
        r = subprocess.run([ff, "-loglevel", "error", "-f", "hevc", "-i", "pipe:0",
                            "-frames:v", "1", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"],
                           input=data[i:], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    jpeg = r.stdout if isinstance(r.stdout, bytes) else b""
    err = getattr(r, "stderr", b"")
    err = err if isinstance(err, bytes) else b""
    if r.returncode != 0 or err.strip():
        return None
    if not jpeg.startswith(b"\xff\xd8\xff"):
        return False
    try:
        paths.atomic_write(dest, jpeg)
    except OSError:
        # 落盘失败只能算「这次没转成」（Ruling 21）：裸 OSError 逃出去会击穿 core 的错误契约，
        # 而调用方对 False 的处置是完整的（回退存 .wxgf 容器）。atomic_write 失败不留残骸。
        return False
    return True


def _tighten_dir_fd(fd: int, path: pathlib.Path) -> None:
    """对已打开的目录 fd 校验属主并收紧到 0700；失败直接报 `MediaOutputError`。"""
    try:
        st = os.fstat(fd)
    except OSError as exc:
        raise errors.MediaOutputError(
            f"输出目录不可用：{path}",
            hint=f"{exc}；请检查该路径的权限与磁盘空间") from exc
    if st.st_uid != os.geteuid():
        raise errors.MediaOutputError(
            f"输出目录不属于当前用户：{path}",
            hint="用 --out 指向自己拥有的目录（共享目录或其他用户的目录不收）")
    try:
        os.fchmod(fd, 0o700)
    except OSError as exc:
        raise errors.MediaOutputError(
            f"输出目录权限无法收紧到 0700：{path}",
            hint=f"{exc}；请检查目录属主与权限，或改用自己拥有的目录") from exc


def _safe_part(part: str) -> str:
    """校验导出路径单段，拒绝空段、`.`/`..`、路径分隔符与 NUL，防止路径穿越。"""
    if not part or part in (".", "..") or "/" in part or "\\" in part or "\x00" in part:
        raise errors.MediaOutputError(f"非法输出路径段：{part!r}")
    return part


def export_root() -> pathlib.Path:
    """导出根：`--out` 省略时全部产物的落点（`HOME_DIR/media`）。

    **调用时求值，不做模块常量**——这不是风格问题：`purge` 的产物清单靠 monkeypatch
    `paths.HOME_DIR` 把路径重定向到临时目录（`tests/test_purge.py` 的红线 fixture），
    而 import 时绑定值的常量会让那条保护静默失效，后果是测试去删真实数据。
    同款先例：`store.db_paths()`、`decrypt.tmp_dir()`。

    存在的第二个理由：路径的唯一来源必须在拥有它的模块里。`purge.py` 与用例层
    各拼一遍 `HOME_DIR / "media"` 就是第二份来源——拥有者演进时它不会跟着演进。
    """
    return paths.HOME_DIR / "media"


def ensure_tree(root: pathlib.Path, *parts: str) -> pathlib.Path:
    """逐级建目录并**逐级收紧到 0700**，返回最终路径（Ruling 11 + 第三轮 fd 级加固）。

    **公开名**（原 `_ensure_tree`）：同一条「逐级 0700」现在也服务于**非媒体产物**
    （`chatview.write` 的会话时间线、`moments_export` 的 HTML），复制一份就是第二份真相。
    名字里的 `MediaOutputError` 因此涵盖非媒体产物——改名会波及既有消费点，不值当（裁定 11）。

    **fd 级实现**：从 `/` 起逐级 `mkdir(dir_fd=…)` + `open(O_DIRECTORY | O_NOFOLLOW, dir_fd=…)`，
    不对已经解析过的路径逐段重走，也不跟随任何一级符号链接；root 本身及以下每一级都校验
    属主是当前用户，`fchmod(0700)` 失败或属主不符直接抛 `MediaOutputError`（不再静默继续写）。
    中间级与 root 在同一次打开过程中收紧；既有的无关文件不动。

    mkdir / 打开 / 属主 / 权限失败 → MediaOutputError：输出根建不出来或权限收不紧的意思是
    整次导出不可用，裸 OSError 不得穿透 core 层的错误契约。
    """
    # 默认根（HOME/media 等）与子目录都可能是符号链接：解析后落进微信容器时必须在 mkdir/chmod
    # 之前拒绝（否则会经由链接在容器里建目录、改权限、写明文——只读红线）。
    paths.refuse_container_out(root)
    try:
        resolved = pathlib.Path(root).expanduser().resolve(strict=False)
    except (RuntimeError, ValueError) as exc:
        raise errors.MediaOutputError(
            f"输出路径解析不了（符号链接环？含 NUL？）：{root}",
            hint="换一个正常的目录重试（CLI 的 --out / MCP 的 out_dir）") from exc
    except OSError as exc:
        raise errors.MediaOutputError(
            f"输出路径不可用：{exc.strerror or type(exc).__name__}",
            hint="请检查该路径的权限与磁盘空间，或用 --out 指定一个可写目录") from exc
    safe_parts = tuple(_safe_part(part) for part in parts)
    full = resolved.joinpath(*safe_parts)
    components = full.parts[1:]                 # 去掉绝对路径的根 `/`
    root_depth = len(resolved.parts) - 1        # root 本身在 components 里的深度
    fd = -1
    try:
        try:
            fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        except OSError as exc:
            raise errors.MediaOutputError(
                f"无法打开根目录以创建输出目录：{full}",
                hint=f"{exc}；请检查文件描述符上限与系统状态") from exc
        for idx, name in enumerate(components, start=1):
            try:
                os.mkdir(name, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            except OSError as exc:
                raise errors.MediaOutputError(
                    f"输出目录不可用：{full}",
                    hint=f"{exc}；请检查该路径的权限与磁盘空间，或用 --out 指定一个可写目录"
                ) from exc
            try:
                nfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                raise errors.MediaOutputError(
                    f"输出目录越出目标根或含符号链接：{full}",
                    hint="改用不经过符号链接的输出目录") from exc
            old_fd, fd = fd, -1
            try:
                os.close(old_fd)
            except OSError as exc:
                try:
                    os.close(nfd)
                except OSError:
                    pass
                raise errors.MediaOutputError(
                    f"输出目录不可用：{full}",
                    hint=f"{exc}；请检查文件描述符上限与磁盘状态") from exc
            fd = nfd
            if idx >= root_depth:
                _tighten_dir_fd(fd, full)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass            # 收尾关闭失败不掩盖原异常
    return pathlib.Path(root).joinpath(*safe_parts)


def _safe_iter(d: pathlib.Path, pattern: str | None = None) -> list[pathlib.Path]:
    """枚举目录（或按 pattern glob）并**立即物化**；读不了返回 []（Ruling 12）。

    两个要点：`glob` 是惰性生成器——OSError 在**迭代时**才抛，所以「创建 + 物化」必须都在
    try 里，否则异常会从 for 循环裸奔出 core 层（与 Ruling 6 对 kvcomm 同一规矩）；一个目录
    读不了只意味着**这一个**目录没东西可导，不是整次导出失败，也不该加 degraded。
    """
    try:
        found = d.glob(pattern) if pattern else d.iterdir()
        return sorted(found)
    except OSError:
        return []


def out_path(out_root: pathlib.Path, cm: str, kind: str, mon: str,
             stem: str, ext: str) -> pathlib.Path:
    """导出终路径的**纯计算**——不建目录、不写盘、不 stat。"""
    for seg in (cm, kind, mon, stem):
        _safe_part(seg)
    if ext and (ext in (".", "..") or "/" in ext or "\\" in ext or "\x00" in ext):
        raise errors.MediaOutputError(f"非法输出扩展名：{ext!r}")
    return out_root / cm / kind / mon / f"{stem}.{ext}"


def _out_candidates(kind: str, base: str) -> tuple[tuple[str, str], ...]:
    """基准名 → 写盘可能落的 `(stem, ext)`，**顺序即优先级**（首个命中即用）。

    这是「一个基准名能落成哪些文件」的**唯一出处**：写侧（`export_media` 的跳过探测）、
    读侧（`exported_path`）都从它派生。分两份写就会出现「读侧说已导出、写侧说没有」
    那类静默 404。

    `base` 的口径按 kind 不同——就是三处调用点各自的实参：
      - `image`：源 dat 的 stem（`{file_key}{_hd|_h||_b|_t}`）。写盘**保留原 stem**，
        扩展名由**解密后的内容**决定，故扩展名全枚举。
      - `video`：`file_key`。写盘用**源文件**的 stem，真实语料里有 `{K}` / `{K}_raw`
        两个变体，无缝体时落 `{K}_thumb.jpg`。
      - `voice`：`{ts}_{local_id}`。pilk 可用写 `.wav`，缺失回退 `.slk`。
    """
    if kind == "image":
        return tuple((base, e) for e in _EXPORT_EXTS)
    if kind == "video":
        return ((base, "mp4"), (f"{base}_raw", "mp4"), (f"{base}_thumb", "jpg"))
    if kind == "voice":
        return ((base, "wav"), (base, "slk"))
    if kind == "sticker":
        # 源文件**没有扩展名**（`Persist/<md5>`），扩展名由**下载到的内容**决定，
        # 与 image 同一个理由，故扩展名全枚举、顺序照 MAGICS。
        return tuple((base, e) for e in _EXPORT_EXTS)
    raise ValueError(f"未知媒体类型: {kind}")


def _dest(out_root: pathlib.Path, cm: str, kind: str, mon: str,
          stem: str, ext: str) -> pathlib.Path:
    """导出终路径（`out_root/cm/kind/mon` 逐级 0700，含已存在的 out_root）。
    与 _save 共用：wxgf 转码要先拿路径才能直写。
    路径拼法取自 `out_path`（探测侧的同源对应物）。"""
    ensure_tree(out_root, cm, kind, mon)
    return out_path(out_root, cm, kind, mon, stem, ext)


def save_artifact(out_root: pathlib.Path, rel_dir: str, kind: str, mon: str,
                  stem: str, ext: str, data: bytes | pathlib.Path) -> pathlib.Path | None:
    """写一个导出文件（0600）。落盘失败（磁盘满/权限/只读挂载）返回 None（Ruling 20）——
    调用方按自己的口径计数（图片 failed / 视频 missing / 语音 failed），裸 OSError 不逃出 core。
    `data` 给路径时流式复制该文件（视频：不整读进内存）；源读不了同样返回 None。"""
    p = _dest(out_root, rel_dir, kind, mon, stem, ext)
    try:
        # 原子落盘（0600：导出的是明文媒体）。此前直接截断终路径再写：断电留下的半截文件会被
        # `already()` 当成品永久跳过；`force` 重导时写失败，旧的好产物先被截断再被删掉。
        if isinstance(data, pathlib.Path):
            paths.atomic_copy(data, p)
        else:
            paths.atomic_write(p, data)
    except OSError:
        return None
    return p


# 导出产物的扩展名白名单，**从 MAGICS 派生**而不是另抄一份——
# 本仓库已经有过 `sniff_ext` 与 MAGICS 重复的账（终审 Minor），不再添第二份。
_EXPORT_EXTS: tuple[str, ...] = tuple(dict.fromkeys(ext for _, ext in MAGICS))


def _month_window(ts: int) -> tuple[str, str, str]:
    """与 resolve_image / resolve_video 同一窗口、同一顺序（当月 → 上月 → 下月）。

    导出端写的是**源目录**的月名（`mon = month_dir.name`），而源目录可能比消息 ts 的
    月份早或晚一个月 —— 这正是 resolve_* 那两个 ±1 回退存在的理由。
    """
    mon = month_of(ts)
    return (mon, _shift_month(mon, -1), _shift_month(mon, 1))


def is_thumbnail(path: str | pathlib.Path) -> bool:
    """产物是不是**视频缩略图**（`{stem}_thumb.jpg`）——它不是视频本体（EA-036）。

    视频导出在本体拿不到时会回退缩略图，产物名是 `{本体 stem}_thumb.jpg`。判「已导出」时
    必须把它排除：渲染端会把 `exported` 的路径塞进 `<video src=…>`，而 jpg 不是视频源
    （浏览器里是黑框 + 不可播）。判据只看文件名——与写入端 `_out_candidates` 的 stem 变体
    同源，不需要再探一次磁盘。
    """
    return pathlib.Path(path).stem.endswith("_thumb")


def exported_path(out_root: pathlib.Path, *, chat_md5: str, kind: str, ts: int,
                  file_key: str | None = None,
                  local_id: int | None = None) -> pathlib.Path | None:
    """已导出产物的路径；没导出过返回 None。**纯探测，不建目录、不写盘。**

    布局与 `_dest` 同源：`{out_root}/{chat_md5}/{kind}/{YYYY-MM}/{stem}.{ext}`，
    而**月份窗口与候选名都按写盘方的原样**枚举（导出从不改名：写盘用的就是源文件的
    stem），月份外层、候选内层，首个命中即返回：
    - image: 月份 `_month_window(ts)`；`file_key` + `_SUFFIX_PRIORITY`（与 `resolve_image` 同序），扩展名逐个试 `_EXPORT_EXTS`
    - video: 月份 `_month_window(ts)`；`{K}.mp4` > `{K}_raw.mp4`（真实语料里的变体）> `{K}_thumb.jpg`（无缝体时落的就是它）
    - voice: 月份恒 `month_of(ts)`（写盘用的就是它，与消息 ts 同源，**无 ±1**）；
      stem=f"{ts}_{local_id}"，.wav 优先（pilk 缺失时落的是 .slk）
    - sticker: 月份恒 `month_of(ts)`（**同 voice，无 ±1**：贴纸的源 `business/emoticon/`
      不按月分区，写入月份就是我们自己的 `month_of(ts)`，套窗口会让探测去相邻月找
      永不可能存在的文件）；stem=`file_key`（就是 md5），扩展名逐个试 `_EXPORT_EXTS`

    参数不全（image/sticker 无 file_key / voice 无 local_id）→ None。
    """
    # 源 `create_time` 可为 NULL：导出侧与 messages 的 ts 一样归 0，探测必须用同一个值。
    ts = int(ts) if ts is not None else 0
    if kind == "voice":
        if local_id is None:
            return None
        months = (month_of(ts),)          # 语音写盘用的就是 month_of(create_time)，无需 ±1
        cands = _out_candidates(kind, f"{ts}_{local_id}")
    elif kind == "image":
        if file_key is None:
            return None
        months = _month_window(ts)
        # 与 resolve_image 的后缀优先级一致：写盘用的是**源文件**的 stem（`save_artifact(..., dat.stem, ...)`），
        # 而源文件可能是 K_hd.dat —— 只探裸 K 会漏掉真正存在的那份产物。
        cands = [c for suf in _SUFFIX_PRIORITY
                 for c in _out_candidates(kind, f"{file_key}{suf}")]
    elif kind == "video":
        if file_key is None:
            return None
        months = _month_window(ts)
        # 与 resolve_video / 视频导出分支一致：mp4 优先，_raw 变体次之，
        # 最后才是同一目录里的 _thumb.jpg（无缝体时导出写下的就是它）。
        cands = _out_candidates(kind, file_key)
    elif kind == "sticker":
        if file_key is None:                 # file_key 就是 md5，没有它无从定位
            return None
        # **月份只用 `month_of(ts)`，不用 `_month_window`**——见 `_month_window` 的注释：
        # 那个 ±1 回退是为「写盘月份取自按月分区的源目录」的 image/video 而设。
        # 贴纸的源不按月分区，写入月份就是我们自己的 `month_of(ts)`。
        # 套用窗口会让探测去相邻月找永不可能存在的文件。**voice 同此先例。**
        months = (month_of(ts),)
        cands = _out_candidates(kind, file_key)
    else:
        return None
    if kind == "video":
        # 视频类优先全月窗找本体（.mp4 / _raw.mp4），避免当月 _thumb.jpg 盖住相邻月已导出本体
        body_cands = tuple(c for c in cands if not c[0].endswith("_thumb"))
        thumb_cands = tuple(c for c in cands if c[0].endswith("_thumb"))
        for group in (body_cands, thumb_cands):
            for mon in months:
                for stem, ext in group:
                    try:
                        p = out_path(out_root, chat_md5, kind, mon, stem, ext)
                    except errors.MediaOutputError:
                        return None
                    if p.exists():
                        return p
        return None
    for mon in months:                     # 月份外层、候选内层 —— 与 resolve_* 的嵌套顺序一致
        for stem, ext in cands:
            try:
                p = out_path(out_root, chat_md5, kind, mon, stem, ext)
            except errors.MediaOutputError:
                return None
            if p.exists():
                return p
    return None


_REFS_NOTE_NAME = {"video": "视频", "sticker": "贴纸"}


def _refs_absence_note(kind: str, con: sqlite3.Connection, account: str,
                       chat_ids: Sequence[str], *,
                       empty_hint: str = "", history_clause: str = "") -> str | None:
    """「一条都没导出」的三种成因 + 「索引读不了」的降级文案（EA-089：视频/贴纸共用）。

    计数一律走**不 join messages** 的 `count_media_refs`——`media rebuild-refs` 只写 refs
    不写 messages，join 出来的空会把「refs 在但消息没进索引」混成「一条都没有」，把用户
    导向错误的修法（spec §4.7）。各 kind 的差异（额外可能性说明、历史导出指引里的命令名）
    **显式参数化**，不静默丢信息。
    """
    name = _REFS_NOTE_NAME[kind]
    try:
        if store.count_media_refs(con, account, kind=kind) == 0:
            return (f"{name}导出按 media_refs 索引归属：索引里这个账号一条{name}引用都没有"
                    f"（索引建立在 media_refs 之前{empty_hint}），本次未导出任何{name}。"
                    "请先运行 `media rebuild-refs` 补齐引用。")
        if store.count_media_refs(con, account, chat_ids=chat_ids, kind=kind):
            return (f"{name}导出按 media_refs 索引归属：本次请求的会话有{name}引用，"
                    f"但它们的消息不在索引里，本次未导出任何{name}。"
                    f"请先导出这些会话的历史{history_clause}")
        return (f"{name}导出按 media_refs 索引归属：本次请求的会话在索引里没有{name}引用，"
                f"本次未导出任何{name}（该账号其它会话有引用，说明索引可用）。")
    except (sqlite3.Error, OSError) as exc:
        return (f"{name}索引读不了（{errors.redact(str(exc))}），本次未导出任何{name}"
                f"（{name}按 media_refs 索引归属）")


def _refuse_purged(account: str, chat_ids: list[str]) -> None:
    """被 `purge --chat` 立过碑的会话拒绝重导媒体（SECURITY「不会因重导复活」）。

    媒体按磁盘目录与 `media_*.db` 取件、不经排除清单，放行就会把刚删掉的图片/语音明文从
    微信本机副本原样写回来。逐条过滤做不到（图片按目录枚举，没有 msg_key），所以按会话
    整体拦；代价是 purge 之后新到的媒体也要先 undo 才导得出。拦在本函数而不是用例层：
    `chat_ids` 是列表，哪个调用方都绕不过去。走 `standalone(store.DB_PATH)`：清单的位置
    必须与墓碑的**写入端**（`store.connect()` 的 ATTACH）用同一个推导——默认的
    `exclusions.path()` 在生产上恰好相等，但 `DB_PATH` 被重定向时两者会分叉，这道闸就会
    读到另一份（空的）清单而放行。清单文件不在时给内存空表，只读检查不落盘。
    """
    try:
        with exclusions.standalone(store.DB_PATH, readonly=True) as xcon:
            for chat_id in chat_ids:
                # `ScopeDenied` 不是 sqlite 错误，下面的 except 不收它——留在 try 里不必
                # 先把所有会话的条数查完再判。
                tombs = exclusions.count_chat(xcon, account, messages.chat_md5(chat_id))
                if tombs:
                    raise errors.ScopeDenied(
                        f"会话 {chat_id} 已被 purge --chat 销毁（排除清单 {tombs} 条），"
                        "拒绝重新导出它的媒体",
                        hint="确需导出：先 `agent-wechat purge --chat <会话> --undo --yes`"
                             " 解除墓碑")
    except (sqlite3.Error, OSError) as exc:
        # 清单读不出来（0 字节的文件、缺表、库损坏）就判不出「这个会话是不是被销毁过」——
        # 按 fail-closed 拒绝：放行的代价是把已删内容写回盘上，而这条闸存在的唯一理由就是
        # 不让它发生。裸 sqlite 异常不许穿出 core（`exclusions.standalone()` 只兜住
        # 连接/ATTACH，查询失败它兜不住）。
        raise errors.IndexUnavailable(
            f"排除清单读不出来，拒绝导出媒体：{errors.redact(str(exc))}",
            hint="检查数据目录下的 exclusions.db 是否可读；它损坏时可先 `purge --excluded` "
                 "看一眼，必要时删掉它并重跑一次导出重建（会丢失已销毁会话的墓碑）"
        ) from exc


def export_media(account: str, chat_ids: list[str], *, kinds: list[str],
                 months: list[str] | None = None, out_dir: pathlib.Path | None = None,
                 max_files: int = 2000, progress: Callable[[int], None] | None = None,
                 force: bool = False,
                 con: sqlite3.Connection | None = None,
                 with_cdn: bool = False) -> MediaReport:
    """按会话导出媒体。图片解密（MediaKeyError → 能力级降级不抛）；语音见 Task 3；视频明文复制
    （refs 驱动：给 `con` 时按 media_refs 归属，任意会话数都成立；`con=None` 时退回账号级枚举，
    只有恰好一个会话时可归属）。

    **调用方必须传 `con`**：默认的 `None` 会静默选中账号级枚举那条老路——多会话下它一条都不归属，
    单会话下它会把账号级视频树里的全部文件都算到该会话头上（错归属，不只是缺归属）。生产入口
    `usecases.media_export` 自己开索引库并传进来；`None` 只留给不走索引的直接调用方（回归网）。

    `with_cdn`（默认 False）：贴纸**本机那份是加密的**（两轮 spike 均未破，spec 附录 C/E.4），
    故只有显式打开它才从微信 CDN 取件。**不开则贴纸一条都不导、一次网络请求都不发**
    （`SECURITY.md` 的零网络承诺）。

    被 `purge --chat` 销毁过的会话**整体拒绝**（`ScopeDenied`），在任何取件与建目录之前。
    """
    _refuse_purged(account, chat_ids)
    report = MediaReport()
    out_root = ensure_tree(pathlib.Path(out_dir) if out_dir else export_root())
    report.out_dir = str(out_root)
    # 一次 stat 复核：ensure_tree 已强制收紧到 0700，这里兜住建树之后运行期间的权限变化；
    # 没验证到（目录被换掉 / 没权限）同样如实上报——只报一次、带路径，不按文件刷屏。
    try:
        loose = stat.S_IMODE(out_root.stat().st_mode) != 0o700
    except OSError:
        loose = True
    if loose:
        report.degraded.append(
            f"输出目录权限未能收紧到 0700（明文媒体可能被他人读到）：{out_root}")
    st = _ExportState(account, out_root, report, set(months) if months else None,
                      max_files, force, progress)
    # 四条 kind 分支各自成函数（此前是一个 64 复杂度的函数）：分支体原样搬过去，判据与
    # 计数收进 `_ExportState`，这里的顺序与条件与拆分前逐字对应。
    if "image" in kinds:
        _export_images(st, chat_ids)
        _count_missing_images(st, chat_ids, con)
    if "video" in kinds:
        _export_videos(st, chat_ids, con)
    if "voice" in kinds:
        if _PILK is None:
            report.degraded.append(
                "pilk 不可用：语音导出为原始 .slk（`uv add pilk` 后可转 WAV）")
        _export_voices(st, chat_ids)
    if "sticker" in kinds:
        _export_stickers(st, chat_ids, con=con, with_cdn=with_cdn)
    _discard_if_purged_meanwhile(account, chat_ids, out_root)
    return report


def _discard_if_purged_meanwhile(account: str, chat_ids: list[str], out_root: pathlib.Path) -> None:
    """导出**期间**被 `purge --chat` 销毁的会话：删掉它在默认导出根下的目录，然后拒绝。

    入口那道 `_refuse_purged` 只判一次，而导出要跑几分钟：purge 在中途删完 `media/<md5>/`、
    核查报 ✅ 之后，这边照样把剩下的明文媒体写回去。常规入口（`usecases.media_export`）现在会
    `tasks.claim("media_export")`，purge 的在飞闸门看得见它、两边互斥；本函数只兜 claim 够不着
    的边界：直接调用 `export_media`（不经用例层）、登记之前的窗口；另外它只在导出正常走完时才执行，
    异常退出的那一次它兜不到。这里在**最后一次写之后**逐会话再判一次——判到墓碑：purge 的 rmtree
    在它之前或之后都一样，那棵树里此刻的东西只可能是本次写的，删掉；判不到：本次的写全部早于
    墓碑，也就早于 purge 随后的 rmtree，由 purge 删。两种顺序都不留东西。
    自定义 `--out` 根不在 purge 的删除面里（SECURITY.md），那里只拒绝、不删。
    """
    gone = []
    for chat_id in chat_ids:
        try:
            _refuse_purged(account, [chat_id])
        except errors.ScopeDenied:
            gone.append(chat_id)
    if not gone:
        return
    if out_root.resolve() == export_root().resolve():
        for chat_id in gone:
            d = out_root / messages.chat_md5(chat_id)
            if not d.is_symlink():
                shutil.rmtree(d, ignore_errors=True)
    raise errors.ScopeDenied(
        f"导出期间会话 {gone[0]} 被 purge --chat 销毁，本次写出的媒体已作废"
        + (f"（另有 {len(gone) - 1} 个会话）" if len(gone) > 1 else ""),
        hint="确需导出：先 `agent-wechat purge --chat <会话> --undo --yes` 解除墓碑")


class _ExportState:
    """`export_media` 四条分支共用的状态与判据（拆那个 64 复杂度的函数时抽出来的）。

    只装**跨分支共享**的东西：输出根、报告、进度计数与三个判据。各分支自己的逻辑留在
    各自的 `_export_*` 里——把这个对象做成「什么都能干」的服务类会把复杂度换个地方藏。
    """

    def __init__(self, account: str, out_root: pathlib.Path, report: MediaReport,
                 want: set[str] | None, max_files: int, force: bool,
                 progress: Callable[[int], None] | None) -> None:
        self.account = account
        self.out_root = out_root
        self.report = report
        self.want = want
        self.max_files = max_files
        self.force = force
        self.progress = progress
        self.produced = 0

    def already(self, cm: str, kind: str, mon: str, base: str, *,
                accept_thumb: bool = True) -> bool:
        """目标文件已在 → 本轮跳过。**在解密之前判**——省掉的正是真正的开销。

        候选名与读侧 `exported_path` 同源（见 `_out_candidates`）：判定比读侧严格就会
        出现「读侧说已导出、写侧说没有」的漂移。
        `accept_thumb=False`：视频只认本体（mp4）——缩略图是本体不在时的**降级**产物，
        本体后来出现时必须能升级，不能被它永久占位。
        """
        if self.force:
            return False
        cands = _out_candidates(kind, base)
        if not accept_thumb:
            cands = tuple(c for c in cands if not c[0].endswith("_thumb"))
        if kind == "voice" and _PILK is not None:
            # pilk 在时 `.slk` 只是**解码失败**留下的回退产物，不算完成：每轮重试转 WAV
            # （pilk 升级后自动补回）。读侧（`exported_path`）照旧认 `.slk`——文件确实在那儿。
            cands = tuple(c for c in cands if c[1] != "slk")
        hit = next((e for s, e in cands
                    if out_path(self.out_root, cm, kind, mon, s, e).exists()), None)
        if hit == "wxgf" and _find_ffmpeg() is not None:
            # 与上面的 `.slk` 同一立场：`.wxgf` 是没转成 JPEG 时存的原容器（浏览器打不开），
            # 有 ffmpeg 时不算完成、每轮重试转码。没有 ffmpeg 时照旧算完成——重跑也只会再存
            # 一份同样的容器。`wxgf` 在候选里排最后（MAGICS 序），命中它说明没有别的产物。
            return False
        return hit is not None

    def full(self) -> bool:
        return self.produced >= self.max_files

    def bump(self) -> None:
        """计一个已落盘的媒体文件并报进度（Ruling 18：语音与图片/视频同一个口径——
        `max_files` 必须也管住语音，否则一个有几千条语音的会话会无视 `--limit`）。"""
        self.produced += 1
        if self.progress:
            self.progress(self.produced)


# 熵编码数据里第一个「真」标记：FF 后跟的不是 00（字节填充）、D0–D7（RSTn）、FF（填充）。
# 用正则在 C 层扫：逐个 FF 回到 Python 判断，构造的 10 MB 全 FF / FF00 图要十几秒。
_JPEG_ENTROPY_END = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")
_NOT_FF = re.compile(rb"[^\xff]")              # 标记前的填充 FF 同理，一次跳过整段


def _jpeg_walk(buf: bytes) -> bool | None:
    """按标记段走 JPEG 找**主图** EOI：找到 → True；走到数据尾还没找到（截断）→ False；
    结构认不出（该是标记处不是 FF、EOI 出现在任何 SOS 之前、SOS 之后的段长度越过文件尾等）
    → None，由调用方退回尾部判据。SOS 之后的段长度越界不判截断：熵编码数据里的坏字节（如
    `FF C4 7F FF`）会被当成带长度的段，改前的尾部判据认这种图，结构化判定不能比它更严。
    首个 SOS 之前的段越界仍判截断：那是文件头，截在 EXIF 缩略图之后时末 64 字节里恰有
    缩略图的 EOI，退回尾部判据会把半截图判完整。

    带长度的段整段跳过——EXIF 缩略图自带的 SOI/EOI 在 APP1 段内，不会被当成主图 EOI。
    SOS 之后是熵编码数据：FF00（字节填充）、FFD0–D7（RSTn）、FFFF（填充）都不是段边界，
    遇到别的标记才回到段循环（渐进式 JPEG 的多段 DHT/SOS 由此逐段走过）。"""
    n = len(buf)
    i = 2
    seen_sos = False
    while i < n:
        if buf[i] != 0xFF:
            return None
        m = _NOT_FF.search(buf, i)               # 标记前允许填充 FF
        if m is None:
            return False
        i = m.start()
        mk = buf[i]
        i += 1
        if mk == 0xD9:
            return True if seen_sos else None
        if mk == 0x01 or 0xD0 <= mk <= 0xD7:     # 无长度的独立标记
            continue
        if mk < 0xC0:                            # 00 / 02–BF 不是合法段标记：结构认不出
            return None
        if i + 2 > n:
            return False
        seg = int.from_bytes(buf[i:i + 2], "big")
        if seg < 2:
            return None
        i += seg
        if i > n:
            return None if seen_sos else False
        if mk == 0xDA:
            seen_sos = True
            m = _JPEG_ENTROPY_END.search(buf, i)
            if m is None:
                return False
            i = m.start()
    return False


# 完整的 IEND chunk：长度 0 + 类型 + 固定 CRC。任何合法 PNG 的结尾都是这 12 字节。
_PNG_IEND_CHUNK = b"\x00\x00\x00\x00IEND\xaeB`\x82"


def _png_walk(buf: bytes) -> bool | None:
    """按 chunk（4 字节长度 + 4 字节类型 + 数据 + 4 字节 CRC）走到 IEND：到了 → True；
    数据先耗尽（截断）→ False；长度超 2^31 或类型不是字母（结构认不出）→ None。

    chunk 长度越过文件尾时看末 64 字节里有没有**完整的** IEND chunk：长度字段坏了、IEND 仍在
    末尾的图改前的尾部判据认，不能更严；但只认 `IEND` 四个字节的话，截在 IDAT 里、数据恰含
    `IEND` 字节的半截图会被判完整——带上长度与 CRC 的 12 字节，IDAT 里碰巧出现的概率可忽略。"""
    n = len(buf)
    i = 8
    while i + 8 <= n:
        length = int.from_bytes(buf[i:i + 4], "big")
        kind = buf[i + 4:i + 8]
        if length > 0x7FFFFFFF or not kind.isalpha():
            return None
        if kind == b"IEND":
            # 长度 + 类型 + 固定 CRC 的 12 字节必须完整：截在 IEND 里只差几个字节也算截断
            return i + 12 <= n and buf[i:i + 12] == _PNG_IEND_CHUNK
        i += 12 + length
        if i > n:
            return _PNG_IEND_CHUNK in buf[-64:]
    return False


def image_complete(buf: bytes, ext: str) -> bool:
    """解出的图是否收了尾。**只对 JPEG/PNG 校验**，其它格式（gif/webp/wxgf）一律放行。

    结构化判定（D2）：JPEG 逐段走到主图 EOI、PNG 逐 chunk 走到 IEND，**之后跟什么不管**——
    真机 V2 样本里有主图 EOI 后附加另一张 JPEG 的完整图（只看末 64 字节会把它永久判失败）。
    结构认不出时退回旧的尾部判据（EOI / `IEND` 落在末 64 字节内），不比改前更严。"""
    if ext == "jpg":
        r = _jpeg_walk(buf)
        return r if r is not None else b"\xff\xd9" in buf[-64:]
    if ext == "png":
        r = _png_walk(buf)
        return r if r is not None else b"IEND" in buf[-64:]
    return True


def _export_images(st: _ExportState, chat_ids: list[str]) -> None:
    try:
        mk = derive_keys(st.account)
    except errors.MediaKeyError as exc:
        mk = None
        st.report.degraded.append(f"图片解密不可用：{exc}")
    if mk is not None:
        if not mk.aes_verified:
            # EA-020：样本里没有 V2 dat（3.x 遗留/迁移数据）——xor 那半照旧能用，
            # 但 aes 那半**没被验证过**。不公告的话用户看到的是「失败 N」而毫无线索，
            # 会去怀疑文件损坏或磁盘。
            st.report.degraded.append(
                "图片密钥只验了 xorKey（样本里没有 V2 dat，aesKey 未经验证）："
                "V2 图片可能解不开，失败会计入 image.failed")
        wxgf_warned = False      # once-flag：一次导出只说一次（此前按月重置，多月份时重复）
        for chat in chat_ids:
            cm = messages.chat_md5(chat)
            base = paths.XWECHAT_FILES / st.account / "msg/attach" / cm
            if not base.is_dir():
                continue
            for month_dir in _safe_iter(base):
                if not month_dir.is_dir():
                    continue
                mon = month_dir.name
                if st.want is not None and mon not in st.want:
                    continue
                img_dir = month_dir / "Img"
                if not img_dir.is_dir():
                    continue
                for dat in _safe_iter(img_dir, "*.dat"):
                    if st.already(cm, "image", mon, dat.stem):
                        st.report.image.skipped += 1
                        continue
                    if st.full():
                        st.report.truncated = True
                        st.report.image.remaining += 1
                        continue
                    try:
                        dat_bytes = dat.read_bytes()
                        buf = decrypt_dat(dat_bytes, mk)
                    except (errors.DecryptError, OSError):
                        # 后半是 Ruling 9：文件在但读不了（权限/导出中途被微信重写）算
                        # failed（导出失败），裸 OSError 不得逃出 core 层。
                        st.report.image.failed += 1
                        continue
                    ext = detect_ext(buf)
                    if ext is None:
                        st.report.image.failed += 1
                        continue
                    if not image_complete(buf, ext):
                        # 微信还在下载的半截图魔数照样对：当成功导出会被 `already()` 永久跳过。
                        # 算 failed、不落盘，下次重试。V0/V1（纯 XOR）没有长度字段可校验；
                        # V2 的头也只记 AES 段与 XOR 尾的长度，**中段直通部分被截断时
                        # `decrypt_dat` 不报错**（末 xorSize 字节被当成尾巴解出乱码），故同样要验。
                        st.report.image.failed += 1
                        continue
                    if ext == "wxgf":
                        # 转码成功时 jpeg 已原子落到 out_root 下的终路径（ffmpeg 出 stdout →
                        # `atomic_write`，见 `_wxgf_to_jpeg`）
                        converted = _wxgf_to_jpeg(
                            buf, _dest(st.out_root, cm, "image", mon, dat.stem, "jpg"))
                    else:
                        converted = False
                    if converted is None:
                        st.report.image.failed += 1     # ffmpeg 报了解码错误：不落盘、下次重试
                        continue
                    if not converted:
                        if ext == "wxgf" and not wxgf_warned:
                            st.report.degraded.append(
                                "wxgf 图未转 JPEG（无 ffmpeg 或转码失败），存原容器")
                            wxgf_warned = True
                        if (ext == "wxgf" and not st.force and out_path(
                                st.out_root, cm, "image", mon, dat.stem, "wxgf").exists()):
                            # 上一轮已存过原容器、这次重试又没转成：不重写、**不占 limit**
                            # （同语音 `.slk` 的重试，见 `_export_voice`）
                            st.report.image.skipped += 1
                            continue
                        if save_artifact(st.out_root, cm, "image", mon, dat.stem, ext, buf) is None:
                            st.report.image.failed += 1     # 落盘失败（Ruling 20）
                            continue
                    st.report.image.ok += 1
                    st.bump()


def _fold(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _listing(d: pathlib.Path) -> tuple[frozenset[str], frozenset[str]] | None:
    """目录 → (折叠后的文件名集合, 折叠后的 stem 集合)；目录不在 / 不是目录 → 两个空集；
    别的原因列不出来（权限等）→ None，由调用方退回逐个 stat。"""
    try:
        names = frozenset(_fold(n) for n in os.listdir(d))
    except (FileNotFoundError, NotADirectoryError):
        return frozenset(), frozenset()
    except OSError:
        return None
    return names, frozenset(n.rpartition(".")[0] for n in names if "." in n)


class _ImageProbe:
    """`_count_missing_images` 的批量探测：等价于逐条 `resolve_image(...) is not None` 与
    `exported_path(kind="image", ...) is not None`，但每个 (会话, 月份) 的源 `Img` 目录与产物
    目录各只 `listdir` 一次，候选名在内存里判。

    此前每条本机已不在的引用要 15 次 stat（源：3 个月 × 5 个后缀）+ 75 次（产物：再 × 5 个
    扩展名）；132 个月目录 × 1 万条引用的合成数据本机实测 7.6 s → 0.11 s（结论不变）。

    **结论必须与逐条 `exists()` 一致**（一致性测试在同一文件里）：
    - 名字比较前 NFC + casefold：macOS 默认卷大小写 / 规范化不敏感，`exists` 照样命中别的写法。
      在大小写敏感卷上这会多出假阳性，故**清单命中后再 `exists()` 复核**（断掉的符号链接也由
      这一步排除）；只有命中才付这次 stat。
    - `file_key` 非 ASCII 或不是安全路径段（含 `/`、`..` 等，`out_path` 会拒）→ 这一条退回原函数，
      不在折叠规则的边角上赌。
    - 列不出清单（权限等）→ 该目录退回逐个 `exists()`。
    只读、只活一趟：期间不写盘，清单不会过期。
    """

    def __init__(self, account: str, out_root: pathlib.Path) -> None:
        self.account = account
        self.out_root = out_root
        # (源/产物, 会话, 月) → (目录, 清单)。按字符串键缓存：每条引用现拼 Path 本身就是大头
        self._dirs: dict[tuple[bool, str, str],
                         tuple[pathlib.Path, tuple[frozenset[str], frozenset[str]] | None]] = {}

    def _list(self, out: bool, cm: str, m: str
              ) -> tuple[pathlib.Path, tuple[frozenset[str], frozenset[str]] | None]:
        k = (out, cm, m)
        if k not in self._dirs:
            d = (out_path(self.out_root, cm, "image", m, "x", "x").parent if out
                 else paths.XWECHAT_FILES / self.account / "msg/attach" / cm / m / "Img")
            self._dirs[k] = (d, _listing(d))
        return self._dirs[k]

    @staticmethod
    def _plain(file_key: str) -> bool:
        try:
            _safe_part(file_key)
        except errors.MediaOutputError:
            return False
        return file_key.isascii()

    def has_source(self, cm: str, ts: int, file_key: str) -> bool:
        if not self._plain(file_key):
            return resolve_image(self.account, cm, ts, file_key) is not None
        fk = _fold(file_key)
        for m in _month_window(ts):
            d, got = self._list(False, cm, m)
            for suf in _SUFFIX_PRIORITY:
                name = f"{file_key}{suf}.dat"
                if (got is None or f"{fk}{suf}.dat" in got[0]) and (d / name).exists():
                    return True
        return False

    def has_artifact(self, cm: str, ts: int, file_key: str) -> bool:
        if not self._plain(file_key):
            return exported_path(self.out_root, chat_md5=cm, kind="image", ts=ts,
                                 file_key=file_key) is not None
        fk = _fold(file_key)
        for m in _month_window(ts):
            d, got = self._list(True, cm, m)
            for suf in _SUFFIX_PRIORITY:
                if got is not None and f"{fk}{suf}" not in got[1]:
                    continue
                for stem, ext in _out_candidates("image", f"{file_key}{suf}"):
                    if ((got is None or _fold(f"{stem}.{ext}") in got[0])
                            and (d / f"{stem}.{ext}").exists()):
                        return True
        return False


def _count_missing_images(st: _ExportState, chat_ids: list[str],
                          con: sqlite3.Connection | None) -> None:
    """`image.missing`：消息引用了图片（`media_refs`）、本机却没有那个 dat。口径同视频。

    图片导出按**目录枚举**（`_export_images`）：它只看得见盘上有的文件，「微信已清理掉的那些」
    从来不进任何一个桶，于是 `image.missing` 恒为 0——用户看到「ok=12」读不出还有几百张已不在
    本机。这一趟只补这个数，不碰导出：本机有的（`resolve_image` 找得到，含相邻月）已由枚举
    那一趟计过 ok / failed / skipped；本机没有、但上一轮的产物还在的算 skipped（同视频）——
    产物按 `exported_path` 探（与写盘同源：源文件名带 `_t` / `_h` / `_hd` / `_b` 后缀、或落在相邻月
    目录的都认）；其余计 missing。同一张图被多条消息引用只计一次（产物按文件名落盘，同视频的 `seen`）。
    月份过滤同枚举。没有索引（`con=None`）就数不出来，保持 0——那时视频也无从归属。
    """
    if con is None:
        return
    try:
        refs = store.media_refs_by_chat(con, st.account, chat_ids, kind="image")
    except (sqlite3.Error, OSError) as exc:
        st.report.degraded.append(f"图片引用读不了（{errors.redact(str(exc))}），"
                                  "本机已不在的图片未计入 image.missing")
        return
    seen: set[tuple[str, str, str]] = set()
    probe = _ImageProbe(st.account, st.out_root)
    for chat in chat_ids:
        cm = messages.chat_md5(chat)
        for _msg_key, ts, file_key in refs.get(chat, ()):
            mon = month_of(ts)
            if st.want is not None and mon not in st.want:
                continue
            if (cm, mon, file_key) in seen:
                continue
            seen.add((cm, mon, file_key))
            if probe.has_source(cm, ts, file_key):
                continue
            # 不用 `st.already(cm, "image", mon, file_key)`：它只探消息月 + 裸 `file_key`，而图片产物名
            # 取源文件的 stem（`K_hd` 之类）、月份取源目录（可能差一个月），重跑时会把在盘上的产物报成 missing
            if not st.force and probe.has_artifact(cm, ts, file_key):
                st.report.image.skipped += 1
            else:
                st.report.image.missing += 1


def _export_videos(st: _ExportState, chat_ids: list[str],
                   con: sqlite3.Connection | None) -> None:
    # 两条路（spec §4.7）：
    # - 给了索引连接（`con`）→ **refs 驱动**：按每个会话的 video 消息取其 file_key，再用
    #   resolve_video 逐个定位本体。视频树是账号级的（`msg/video/{月}`，没有会话维度），
    #   只有经索引才知道某条视频属于哪个会话——多会话归属由此成立，产物落
    #   `out_root/{chat_md5}/video/{月}/`。
    # - 没给（`con=None`）→ 退回**账号级枚举**（下面的实现，本任务之前唯一的路）：整个调用
    #   只枚举一次，恰好一个会话时才归属；多会话无从归属——按会话循环会把同一批文件重复
    #   写进 N 个目录、计数翻 N 倍。用例层只在**索引打不开**时走到这里（并带一条 degraded
    #   公告）；tests/test_media.py 的 15 处直接调用是这条路的回归网。
    if con is not None:
        _export_videos_from_refs(st, chat_ids, con)
    else:
        # `con is None` 这一道不可省：refs 路径已经处理过的调用不该再落进账号级枚举
        # （否则同一批文件会被写两遍、计数翻倍）。
        _export_videos_by_account_scan(st, chat_ids, can_place=len(chat_ids) == 1)


def _export_videos_from_refs(st: _ExportState, chat_ids: list[str],
                            con: sqlite3.Connection) -> None:
    """refs 驱动：按 media_refs 归属（多会话都成立），产物落 `{chat_md5}/video/{月}/`。"""
    refs_by_chat: dict[str, list[tuple[str, int, str]]] = {}
    note: str | None = None
    try:
        refs_by_chat = store.media_refs_by_chat(con, st.account, chat_ids, kind="video")
        if not refs_by_chat:
            # 「一条都没导出」有三种成因，修法各不相同（spec §4.7），必须分开说：
            # 计数一律走**不 join messages** 的 count_media_refs——`media rebuild-refs`
            # 只写 refs 不写 messages，join 出来的空会把后两种混成一种，还会把用户
            # 导向错误的修法。
            # 三种成因（EA-089 抽成共用实现）：视频侧与抽取消前逐字一致；
            # 贴纸侧情形 1 与其余情形对齐（补了「本次未导出任何贴纸」一句，
            # 复审 F7b），语义不变。
            #   情形 1：该账号一条视频引用都没有（索引建在 media_refs 之前，或建时本机没有视频）；
            #   情形 3：这些会话**有**引用但 join 不出消息（rebuild-refs 写不出消息）；
            #   情形 2：引用在别处——这些会话确实没有视频引用（索引本身可用）。
            note = _refs_absence_note(
                "video", con, st.account, chat_ids,
                empty_hint="，或建索引时本机没有视频消息",
                history_clause="（`export_full_history` / CLI `export`）"
                               "——它同时写入消息与媒体引用。")
    except (sqlite3.Error, OSError) as exc:
        # 索引读不了 = 归属无从谈起：**如实降级**产出 0 条。裸 sqlite3.Error 逃出 core
        # 层会击穿错误契约，而静默返回 0 会把「索引坏了」说成「本机没有视频」。
        note = (f"视频索引读不了（{errors.redact(str(exc))}），本次未导出任何视频"
                "（视频按 media_refs 索引归属）")
    if note:
        st.report.degraded.append(note)
    seen: set[tuple[str, str, str]] = set()
    for chat in chat_ids:
        cm = messages.chat_md5(chat)
        for _msg_key, ts, file_key in refs_by_chat.get(chat, ()):
            mon = month_of(ts)
            if st.want is not None and mon not in st.want:
                continue                     # 月份外的条目本来就不导出，不算「因上限收手」
            # 同一个视频被多条消息引用（转发 / 重发）：产物是同一个文件，只处理一次——
            # 否则撞上限时每条引用各计一次 remaining，报的比真正还差的文件数多（贴纸同款）。
            if (cm, mon, file_key) in seen:
                st.report.video.skipped += 1
                continue
            seen.add((cm, mon, file_key))
            if st.already(cm, "video", mon, file_key, accept_thumb=False):
                st.report.video.skipped += 1
                continue
            got = None
            if st.already(cm, "video", mon, file_key):
                # 只有缩略图在：本体仍不在就维持现状；本体出现了就升级成 mp4（往下走）。
                got = resolve_video(st.account, ts, file_key)
                if got is None or got[1]:
                    st.report.video.skipped += 1
                    continue
            # 上限检查排在月份过滤之后（与语音同一个口径）：只有**本会导出**的条目
            # 被上限挡下，truncated 才成立；反过来的话 `--limit` 恰好用尽时会把一条
            # 本来就跳过的条目当成「已提前收手」，那是假话。
            if st.full():
                st.report.truncated = True
                st.report.video.remaining += 1
                continue
            got = got or resolve_video(st.account, ts, file_key)
            if got is None:
                st.report.video.missing += 1        # 有 ref 但本体不在磁盘（被清理）
                continue
            src, is_thumb = got
            # 名字逐字取自**源文件**（`{K}.mp4` / `{K}_raw.mp4` / `{K}_thumb.jpg`），与
            # 账号级枚举那条路一致：`media.exported_path` 正是按这三个名字探测的，改成
            # `{K}.jpg` 会让它找不到缩略图，机器上既有的产物也会被误报成「未导出」。
            if save_artifact(st.out_root, cm, "video", mon, src.stem, src.suffix[1:], src) is None:
                # 文件在、拿不到本体（Ruling 9）或落盘失败（Ruling 20）：同归口
                st.report.video.missing += 1
                continue
            if is_thumb:
                st.report.video.thumb += 1
            else:
                st.report.video.ok += 1
            st.bump()


def _export_videos_by_account_scan(st: _ExportState, chat_ids: list[str], *,
                                   can_place: bool) -> None:
    """账号级枚举：整个账号的 `msg/video` 只扫一次，只有单会话时能归属。"""
    if not can_place:
        st.report.degraded.append("视频为账号级枚举，无法归属具体会话；请逐个会话导出")
        return
    cm = messages.chat_md5(chat_ids[0])
    vbase = paths.XWECHAT_FILES / st.account / "msg/video"
    # 不在入口判 full()：此刻只是「上限已到」，还没看见任何条目——真要有视频被跳过，
    # 下面两个循环里的逐项检查会如实置位 truncated（此处置位会把「一个视频都没剩」
    # 也说成「已提前收手」）。
    if vbase.is_dir():
        for month_dir in _safe_iter(vbase):
            if not month_dir.is_dir():
                continue
            mon = month_dir.name
            if st.want is not None and mon not in st.want:
                continue
            # 本轮的「本体有着落」集合：不只是**写进盘的**，已存在的、被上限挡下的也算。
            # 缩略图的唯一意义是补没有本体的视频；本体有着落还写一份只是冗余文件、白吃
            # `--limit`。被上限挡下的必须一并记：它的本体已计进 remaining，这里不记的话
            # 同一视频的缩略图会再计一次，remaining 就比「真正还差的文件数」多报。
            # 缺失（读不到 / 写不出）**不记**：那时缩略图是唯一的退路，必须照写。
            mp4_stems = set()
            incomplete_stems: set[str] = set()
            thumb_stems: set[str] = set()
            for f in _safe_iter(month_dir, "*.mp4"):
                # 只认本体：先前只拿到缩略图的视频，本体出现后要能升级（见 `already`）
                if st.already(cm, "video", mon, f.stem, accept_thumb=False):
                    st.report.video.skipped += 1
                    mp4_stems.add(f.stem.removesuffix("_raw"))
                    continue
                if _mp4_incomplete(f):
                    # 本体不完整（微信还没下完）按「本体不在」处理：不记进 mp4_stems，
                    # 下面的缩略图照常补位；本体完整后下次再升级（同 `resolve_video`）。
                    # 连缩略图也没有的，循环后计 missing——不能从报告里凭空消失。
                    incomplete_stems.add(f.stem.removesuffix("_raw"))
                    continue
                if st.full():
                    st.report.truncated = True
                    st.report.video.remaining += 1
                    mp4_stems.add(f.stem.removesuffix("_raw"))
                    continue
                if save_artifact(st.out_root, cm, "video", mon, f.stem, "mp4", f) is None:
                    st.report.video.missing += 1    # 读不到本体（Ruling 9）/ 落盘失败（Ruling 20）同归口
                    continue
                mp4_stems.add(f.stem.removesuffix("_raw"))
                st.report.video.ok += 1
                st.bump()
            for f in _safe_iter(month_dir, "*_thumb.jpg"):
                thumb_stems.add(f.stem.removesuffix("_thumb"))
                if f.stem.removesuffix("_thumb") in mp4_stems:
                    continue               # 有本体的不再存缩略图
                # 基准名必须是**裸 file_key**：`_out_candidates` 的候选集是围绕它
                # 设计的（`{K}.mp4` / `{K}_raw.mp4` / `{K}_thumb.jpg`）。传 `{K}_thumb`
                # 会得到 `{K}_thumb_thumb.jpg` 这种永不存在的名字 —— 本行于是永不命中，
                # 缩略图每轮重写并吃 `--limit`（Task 3 落地后还会让 remaining 恒 >0）。
                if st.already(cm, "video", mon, f.stem.removesuffix("_thumb")):
                    st.report.video.skipped += 1
                    continue
                # 顺序有意义：先判「本来就不导出」再判上限。反过来的话，`--limit`
                # 恰好用尽时会把一条**本来就跳过**的缩略图当成「因上限跳过」，
                # truncated 就成了假话。
                if st.full():
                    st.report.truncated = True
                    st.report.video.remaining += 1
                    continue
                if save_artifact(st.out_root, cm, "video", mon, f.stem, "jpg", f) is None:
                    st.report.video.missing += 1    # 缩略图也拿不到 / 写不出来：同样的归口
                    continue
                st.report.video.thumb += 1
                st.bump()                # 缩略图同样占 limit、同样报进度
            # 本体半截、也没有缩略图可补位：与按消息那条路（`resolve_video` → None）同口径——
            # 上一轮落过的缩略图产物还在就算 skipped，否则计 missing。
            for stem in incomplete_stems - mp4_stems - thumb_stems:
                if st.already(cm, "video", mon, stem):
                    st.report.video.skipped += 1
                else:
                    st.report.video.missing += 1


def _wav_bytes(pcm: bytes, rate: int = 24000) -> bytes:
    """44 字节 RIFF 头 + 16-bit 单声道 PCM（Ruling 19：自己封头，不用 `silk_to_wav`——
    那个会在系统 TMPDIR 里留一份从不清理的中间明文 .pcm）。"""
    return (b"RIFF" + (36 + len(pcm)).to_bytes(4, "little") + b"WAVE"
            + b"fmt " + (16).to_bytes(4, "little")
            + (1).to_bytes(2, "little")                # PCM
            + (1).to_bytes(2, "little")                # 单声道
            + rate.to_bytes(4, "little")               # 24000
            + (rate * 2).to_bytes(4, "little")         # byte_rate = 48000
            + (2).to_bytes(2, "little")                # block_align = 2
            + (16).to_bytes(2, "little")               # bits_per_sample
            + b"data" + len(pcm).to_bytes(4, "little") + pcm)


def _voice_db_paths(account: str) -> list[pathlib.Path]:
    """语音库分片（`db_storage/message/media_*.db`）。走 `_safe_iter`：目录读不了 = 没有
    分片可导，不能让惰性 glob 的 OSError 逃出 core 层（同 Ruling 12/16 的规矩）。"""
    return _safe_iter(paths.db_storage(account) / "message", "media_*.db")


def voice_body_keys(account: str) -> frozenset[tuple[str, int, int]] | None:
    """本机**有本体**的语音消息集合：{(chat_md5, local_id, create_time)}。

    键里带 `create_time`：local_id 只在**一个消息分片内**唯一（msg_key 因此带分片与时间），
    只按 `(chat_md5, local_id)` 判，另一分片里同 local_id 而本机没有音频的语音也会被报
    exportable。`VoiceInfo.create_time` 与消息的 ts 同源（导出产物名 `{ts}_{local_id}` 与
    `exported_path` 的探测就靠这一点对上），调用方按 `row["ts"]` 比。

    判定依据是 VoiceInfo 行的存在 + voice_data 非空（实测 7,390 行 voice_data 全部非空）。
    本函数**不解码 SILK**，只读索引列，所以很轻。

    三个返回值的语义必须分清：
    - `frozenset()`：确定没有语音本体
    - 非空集合：这些 (chat, local_id, create_time) 有本体
    - `None`：**语音库读不到**（分片损坏/密钥缺失/HOME 建不出来）——调用方必须降级，
      不能把 None 当成空集合，否则「读不到」会被谎报成「本机没有」。

    与 `_export_voices_from` 同样只读 `media_*.db`；不碰微信的其它目录。
    """
    try:
        passphrase = keys_mod.get_passphrase(account)
    except errors.AgentWeChatError:
        return None
    out: set[tuple[str, int, int]] = set()
    for db in _voice_db_paths(account):
        try:
            with decrypt.open_db(db, passphrase) as con:
                con.text_factory = bytes
                n2i = {rid: (u.decode("utf-8", "replace")
                             if isinstance(u, bytes) else u)
                       for rid, u in con.execute("SELECT rowid, user_name FROM Name2Id")}
                for cid, lid, ts in con.execute(
                        "SELECT chat_name_id, local_id, COALESCE(create_time, 0) "
                        "FROM VoiceInfo WHERE voice_data IS NOT NULL"):
                    u = n2i.get(cid)
                    if u:
                        out.add((messages.md5_of(u), lid, ts))
        except (errors.AgentWeChatError, sqlite3.Error, OSError):
            # 与 _export_voices 同一口径：任一分片打不开 → 整体判为「读不到」，
            # 不做部分可信（半个集合会被上层当成完整事实）。
            return None
    return frozenset(out)


# ---------- 贴纸 CDN 取件（**本项目唯一为贴纸联网的路径**） ----------

# 贴纸 `cdnurl` 允许的主机。**按后缀收口**，不逐个列举 host——实测 3,683 个 URL 的分布是
# `vweixinf.tc.qq.com` 71% / `wxapp.tc.qq.com` 27% / `mmbiz.qpic.cn` 1.0% /
# `snsvideo.c2c.wechat.com` 0.1%（另有 0.1% 解析不出 host，一律拒）。
#
# **为什么这三个后缀可以放行**：`tc.qq.com` / `qpic.cn` / `wechat.com` 都是腾讯自有的
# CDN 域。本白名单防的是「把请求（带着用户的 IP 与 filekey）发到**攻击者控制**的主机」——
# 而贴纸 XML 是**发送方可影响**的（`cdnurl` 由对方的客户端写入），所以这道门必须有。
# 放行腾讯自有域**不增加攻击者的可达面**：最坏情况是请求打到腾讯的另一个子域，且带的是
# **攻击者自己的** filekey，没有任何用户数据外流。
#
# `qpic.cn` 与 `wxapp.tc.qq.com` 在 `sns_media` 的白名单里早有先例（朋友圈那条路）。
_CDN_ALLOWED = (".tc.qq.com", ".qpic.cn", ".wechat.com")


class _AllowlistedRedirect(urllib.request.HTTPRedirectHandler):
    """重定向目标必须**也在白名单内**——白名单只对第一跳成立等于没有白名单。

    与 `sns_media._AllowlistedRedirect` 同一手法，但**判据不同**，故**不能复用**。两个障碍：
    ① 贴纸 URL 的 scheme 是 **http**，被 `https_allowed` 的 scheme 那半条挡死；
    ② `vweixinf.tc.qq.com` 不在其白名单里（`wxapp.tc.qq.com` 在）。
    **不是「域不对」**——那是把理由说错了。本处的判据（`_cdn_url_allowed`）是 host 后缀
    + scheme ∈ {http, https}，**不强制 https**：那是既知代价（spec R10）——实测
    `vweixinf.tc.qq.com` 的证书对主机名无效，而另一个 host 的 https 未测，故当前一律用
    XML 给的 http。
    """

    def redirect_request(self, req: urllib.request.Request, fp: IO[bytes], code: int,
                         msg: str, headers: http.client.HTTPMessage,
                         newurl: str) -> urllib.request.Request | None:
        if not _cdn_url_allowed(newurl):
            return None
        # 禁止从 https 降级重定向到明文 http
        if req.full_url.lower().startswith("https://") and newurl.lower().startswith("http://"):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _cdn_url_allowed(url: str) -> bool:
    """首跳与每一跳重定向共用的判据：scheme 只许 http/https、host 在白名单后缀内、
    端口只许缺省或 80/443。

    只判 host 时，发送方写的 `ftp://x.tc.qq.com/…` / `file://x.tc.qq.com/…` 也能走到
    opener（默认 opener 带着 `FTPHandler` / `FileHandler`）——零网络例外只放行了 HTTP 取件。
    畸形 URL 走 `moments.split_url`（全项目那一份容错解析，返回 None）同样判「不放行」。

    端口（第十轮）：`cdnurl` 由发送方客户端写入，不约束端口时一条构造的 XML 就能让本机向
    白名单主机的任意端口发连接（端口探测）。实测 CDN 只用缺省端口，所以只放行缺省与 80/443。
    `parts.port` 对越界 / 非数字端口抛 `ValueError`（`urlsplit` 本身不抛）：判不出来一律不放行。
    """
    from . import moments           # 函数内导入：moments 在模块级依赖本模块
    parts = moments.split_url(url)
    if parts is None or parts.scheme not in ("http", "https"):
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    host = moments.safe_host(url)
    return host is not None and port in (None, 80, 443) and host.endswith(_CDN_ALLOWED)


def _cdn_opener() -> urllib.request.OpenerDirector:
    """强制直连的 opener。**不要「简化」成 `urllib.request.urlopen`。**

    本机 macOS 系统代理开着（`scutil --proxy` → 127.0.0.1:7897），Python 的 `getproxies()`
    在 macOS 上会读它 ⇒ 裸 urlopen 全部超时。**2026-09-22 那次「CDN 实测不通」的假结论
    就是这么来的**（spec 附录 E.3）。机制与理由见 `sns_media._default_opener` 的注释。
    """
    return urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                       _AllowlistedRedirect())


def sticker_cdn_urls(account: str, items: Sequence[tuple[str, str, int]]
                     ) -> tuple[dict[tuple[str, str, int], tuple[str, str]], str | None]:
    """批量回源：`({(chat_md5, shard, local_id): (url, expect_md5)}, note)`，取不到的键不出现。

    **note**（EA-021）：一次调用内**首个打不开的分片**的原因，全成功时为 `None`。此前那条
    `except Exception: continue` 把「整个分片读不出来」静默压成空字典——与「这一行不在分片
    里」在下游完全同形，而前者是能力级失败（分片损坏 / 密钥失效 / 结构漂移），本应公告
    （对照：语音侧同类失败**有**护栏且有用例）。文案与「本机没有凭据」区分开。

    **为什么必须批量**：回源要打开分片，每次 `reader._open` 都要快照 + 派生密钥；CLI 后端下
    更是一次**完整分片**的 sqlcipher_export（本机 `message_4.db` 有 **235 MB**）——
    逐条回源 = 每条贴纸解密一整个分片：实测 120 条跑过 120 秒仍未完成，导出几十条就不可用。
    **按分片分组、每个分片只开一次**是这条路径可用的前提，不是优化（进程内后端下代价小得多，
    但 CLI 回退路径仍在）。

    **凭据只在本函数的栈帧里存在**：`cdnurl`（`filekey` 在其查询串里）取出来交给返回值，
    不落盘、不进日志、不进信封（贴纸 XML 不落库是结构性根治，spec §7.1）。
    """
    from .reader import MessageReader      # 惰性：避开 reader↔media 的环（reader 顶层 import 本模块）
    out: dict[tuple[str, str, int], tuple[str, str]] = {}
    failed_shards: list[tuple[str, int]] = []
    failed_tables: list[tuple[str, str, int]] = []     # (分片, 会话 md5, 条目数)
    # 按分片分组：同一个 (shard) 只开一次
    by_shard: dict[str, list[tuple[str, int]]] = {}
    for chat_md5, shard, local_id in items:
        by_shard.setdefault(shard, []).append((chat_md5, local_id))
    for shard, wanted in by_shard.items():
        try:
            rows_by_group = [MessageReader(account).raw_contents(shard, wanted)]
        except Exception:                    # noqa: BLE001 —— 见 `fetch_cdn_bytes` 的说明（core 层只抛项目异常）
            # 整片读不出来，**也可能只是其中一个 `Msg_<md5>` 表不存在**（`raw_contents` 对缺表照抛）。
            # 为了不让一张坏表带走同一分片里所有会话的贴纸，退到按会话分组、逐组再取；常态（全部
            # 正常）仍是整片一次打开，批量的前提不变。逐组也全失败才按「整片读不出来」记账。
            by_chat: dict[str, list[tuple[str, int]]] = {}
            for chat_md5, local_id in wanted:
                by_chat.setdefault(chat_md5, []).append((chat_md5, local_id))
            rows_by_group = []
            bad: list[tuple[str, str, int]] = []
            for chat_md5, group in by_chat.items():
                try:
                    rows_by_group.append(MessageReader(account).raw_contents(shard, group))
                except Exception:            # noqa: BLE001 —— 同上
                    bad.append((shard, chat_md5, len(group)))
            if not rows_by_group:            # 每一组都失败：说明是分片本身的问题
                failed_shards.append((shard, len(wanted)))
                continue                     # 该分片整体取不到：这些键不出现在返回值里
            failed_tables.extend(bad)
        for rows in rows_by_group:
            for (chat_md5, local_id), xml in rows.items():
                if not xml:
                    continue
                # **必须与 `extract_sticker_ref` 用同一套正则**（`_emoji_attr_re`）：属性的空白
                # 形态因消息而异，写死 `attr="` 会漏掉 48%（实测：cdnurl 严格 163/400、宽松 356/400）。
                m, h = _emoji_attr_re("cdnurl").search(xml), _STICKER_MD5.search(xml)
                if not (m and h):
                    continue                 # 没凭据 → 这个键不出现 → **一次请求都不发**
                out[(chat_md5, shard, local_id)] = (m.group(1).replace("&amp;", "&"),
                                                    h.group(1).lower())
    parts: list[str] = []
    if failed_shards:
        n_keys = sum(n for _, n in failed_shards)
        # 文案（复审 N6）：不能写成「N 条贴纸查不到凭据——这与『没有凭据』不是一回事」——
        # 字面自相矛盾。要区分的是「**没法查**」与「查过了、确实没有」。计数单位是**回源条目**
        # （`(chat_md5, local_id)`，同一贴纸的多个候选各计一条），不是「条贴纸」。
        parts.append(f"{len(failed_shards)} 个消息分片读不出来（首个：{failed_shards[0][0]}），"
                     f"其中 {n_keys} 条回源条目无法查证是否有凭据"
                     "（分片损坏 / 密钥失效 / 结构漂移）——这与「查过了、确实没有凭据」不是一回事，"
                     "请先查库与密钥")
    if failed_tables:
        n_keys = sum(n for _, _, n in failed_tables)
        parts.append(f"{len(failed_tables)} 个会话表读不出来（首个：{failed_tables[0][0]} 的 "
                     f"Msg_{failed_tables[0][1][:8]}…，表缺失或损坏），"
                     f"其中 {n_keys} 条回源条目无法查证是否有凭据——这与「查过了、确实没有凭据」"
                     "不是一回事；同分片其余会话不受影响")
    note = "；".join(parts) or None
    return out, note


# CDN 单件下载上限（字节）。响应体整个读进内存，不设上限时一个恶意/异常的超大响应能把进程撑爆。
# 超了**整件作废**（`too_large`）：不截断、不落盘。朋友圈媒体的同款上限见 `sns_media.MAX_FETCH_BYTES`。
CDN_MAX_BYTES = 200 * 1024 * 1024

# `fetch_cdn_bytes` 第二项（`why`）的取值。评论表情在本次导出里的结局（`sns_media.EmojiOutcome.why`）
# 沿用同一套，外加 `FETCH_GARBAGE`（md5 对上了但内容不是图）。只在这里定义一次，各处按名比较。
# `FETCH_GONE`：联网了，但服务端给的是确定性拒绝（重定向被拒、408 / 429 以外的 4xx）——与
# `FETCH_FAILED` 同样计失败，只是重下也不会好，重试层（`sns_media._fetch_emoji`）不再重发。
FETCH_OK, FETCH_REFUSED, FETCH_FAILED, FETCH_TOO_LARGE, FETCH_GARBAGE, FETCH_GONE = (
    "ok", "refused", "failed", "too_large", "garbage", "gone")
# 4xx 里仍值得重试的：请求超时（408）与限流（429）。与 `sns_media._RETRYABLE_4XX` 同一口径。
_RETRYABLE_4XX = frozenset({408, 429})


def fetch_cdn_bytes(url: str, expect_md5: str, *, timeout: float = 15.0
                     ) -> tuple[bytes | None, str]:
    """取一次并校验。→ `(字节, FETCH_OK)` / `(None, FETCH_REFUSED)` / `(None, FETCH_FAILED)` /
    `(None, FETCH_GONE)`（重定向被拒、408 / 429 以外的 4xx）/ `(None, FETCH_TOO_LARGE)`
    （超 `CDN_MAX_BYTES`），**不抛**。

    第二项把「**不会去取**」与「联网了但没取到」分开：前者是白名单外或 URL 畸形，发请求之前
    就返回，重试**永远无效**；后者是网络/状态码/md5 不符，重试可能有用。两者混在一起记
    `failed` 时，微信一旦换到白名单外的新 CDN 域，用户看到的是「一片可重试的网络失败」，
    而实际重试一万次也不会成功。

    `expect_md5` 是 XML 的 `md5` 属性——实测它恒等于**明文对象**的 md5（spec 附录 E.1），
    故这是一次零成本的完整性校验：不符即失败、**绝不落盘**。它同时覆盖「下载内容不对」
    与「服务端换了内容」两种失败。**这也意味着 md5 缺失时不会下载**（spec §2.2 记其覆盖 100%）。
    """
    if not _cdn_url_allowed(url):
        # 白名单外 / 非 http(s) / 畸形 URL：一次请求都不发（跨跳由 handler 复查）
        return None, FETCH_REFUSED
    try:
        with _cdn_opener().open(url, timeout=timeout) as resp:
            if resp.status != 200:
                return None, FETCH_FAILED
            body = resp.read(CDN_MAX_BYTES + 1)     # 多读 1 字节才分得出「正好上限」与「超了」
    except urllib.error.HTTPError as exc:
        # 3xx 只会是 `_AllowlistedRedirect` 拒了跨跳；普通 4xx 是服务端已清理：重下也一样
        deterministic = 300 <= exc.code < 400 or (
            400 <= exc.code < 500 and exc.code not in _RETRYABLE_4XX)
        return None, FETCH_GONE if deterministic else FETCH_FAILED
    except Exception:                    # noqa: BLE001 —— 见下
        # **必须宽到 `Exception`**：`http.client.HTTPException`（`BadStatusLine` 等）与
        # `ssl.SSLError` 不是 `OSError` 的子类，按类型列举会漏；漏出去的异常违反
        # 「core 层只抛项目异常」的契约（`sns_media.fetch` 对网络调用同样是宽接）。
        # **不回显任何内容**：错误消息里可能带 `filekey`，连类型名都不带出去。
        return None, FETCH_FAILED
    if len(body) > CDN_MAX_BYTES:
        return None, FETCH_TOO_LARGE
    return (body, FETCH_OK) if hashlib.md5(body).hexdigest() == expect_md5 else (None, FETCH_FAILED)


def _export_stickers(st: _ExportState, chat_ids: list[str],
                     con: sqlite3.Connection | None, *,
                     with_cdn: bool = False) -> None:
    """贴纸：按 `media_refs` 归属 → **从 CDN 取明文图** → 落盘。

    **字节来源只有 CDN**：本机那份（`business/emoticon/`）是加密的，两轮 spike 均未破
    （spec 附录 C / E.4），且实测是**缩略档**（16KB vs 原图 67KB）⇒ 本机支线不建。
    `resolve_sticker` 只用来判「本机有没有那份加密副本」，供 `degraded` 文案说得准。

    **归属靠 `media_refs`，不靠枚举**（与视频同一条理由）：贴纸文件本身没有会话维度，
    账号级的 `business/emoticon/` 枚举会把别人的贴纸算到本次请求的会话头上。
    `con=None` 时**一条都不导**并如实降级——错归属比缺归属更坏。

    **三趟结构（性能要求，不是风格）**：① 摊平全部待办（归属、月份过滤、跳过判定都在
    这一趟做完）→ ② 按分片**一次性**回源（见 `sticker_cdn_urls`：逐条回源 = 逐条解密
    整个 235 MB 分片，实测逐条 120 条 >120 秒未完成、批量后 150 条 11.8 秒）
    → ③ 逐条取件 + 落盘。
    """
    if con is None:
        st.report.degraded.append("贴纸导出需要索引库（归属按 media_refs 判定）：本次未导出任何贴纸")
        return
    refs: dict[str, list[tuple[str, int, str]]] = {}
    note: str | None = None
    try:
        refs = store.media_refs_by_chat(con, st.account, chat_ids, kind="sticker")
        if not refs:
            # 与视频同款三分解（spec §4.7）：计数值走**不 join messages** 的 count_media_refs，
            # 否则「refs 在但消息没进索引」会被混成「一条都没有」，把用户导向错误的修法。
            note = _refs_absence_note(
                "sticker", con, st.account, chat_ids,
                history_clause="（它同时写入消息与媒体引用）。")
    except (sqlite3.Error, OSError) as exc:
        note = (f"贴纸索引读不了（{errors.redact(str(exc))}），本次未导出任何贴纸"
                "（贴纸按 media_refs 索引归属）")
    if note:
        st.report.degraded.append(note)
        return

    # ── 第一趟：按 `(cm, 月, md5)` **去重排队**，并保留该 md5 的**全部候选消息** ──
    #
    # **为什么去重**：产物按 md5 内容寻址，同一条贴纸被发 5 次只该取一次件。实测某会话
    # 265 条贴纸只有 **109 个不同 md5（重复 58%）**——不去重就白发 156 次请求，而这条路径的
    # 设计约束恰恰是「少发请求」（默认关、逐条可数）。**与 `already()` 是两回事**：那个查的是
    # 磁盘上已有的产物，管不了同一次运行内的重复。
    #
    # **为什么保留全部候选**：同一个 md5 的不同消息，XML 形态可能不同——实测有 7 个贴纸的
    # **首条消息没有 `cdnurl`**（商店表情包引用形态）而同 md5 的**另一条有**。只认首条会把
    # 可得件数从 104 压到 97。候选一起交给批量回源是**近乎零成本**的：分片已经解密，多的只是
    # 几次行查询。
    # **候选池按 `(会话, md5)` 收，与月份无关**：`cdnurl` 是按**贴纸**（md5）走的，
    # 与它哪个月发过没有关系。若只收同月的消息，某个贴纸「本月那条没有凭据、别月那条有」
    # 就会白白失败——实测某会话有 5 个正是这样（那 5 个的响应体与 md5 都完全正常）。
    all_keys: dict[tuple[str, str], list[str]] = {}
    for chat in chat_ids:
        cm = messages.chat_md5(chat)
        for msg_key, _ts, file_key in refs.get(chat, ()):
            if msg_key.count("|") in (3, 4):          # 4 段旧键 / 5 段（v10）
                all_keys.setdefault((cm, file_key), []).append(msg_key)

    order: list[tuple[str, str, str]] = []                  # (cm, mon, md5)，保序
    cands: dict[tuple[str, str, str], list[str]] = {}       # -> 候选 msg_key（跨月）
    for chat in chat_ids:
        cm = messages.chat_md5(chat)
        for msg_key, ts, file_key in refs.get(chat, ()):
            mon = month_of(ts)               # 与 exported_path 同源，见下方注释
            if st.want is not None and mon not in st.want:
                continue
            if st.already(cm, "sticker", mon, file_key):
                st.report.sticker.skipped += 1
                continue
            if msg_key.count("|") not in (3, 4):
                st.report.sticker.missing += 1  # EA-022：形状不对 = 定位不了那一行（一次请求都不会发）
                continue
            key = (cm, mon, file_key)
            if key in cands:
                st.report.sticker.skipped += 1  # 本轮已排过：同一个贴纸，落的是同一个文件
                continue
            cands[key] = all_keys[(cm, file_key)]
            order.append(key)
    if not order:
        return

    def _locs(keys: list[str]) -> list[tuple[str, str, int]]:
        out = []
        for k in keys:
            loc = _loc_of_msg_key(k)             # EA-085：形状校验收在一个可测的纯函数里
            if loc is not None:
                out.append(loc)
            # 定位不了的键**这里不计数**：`_locs` 一次导出要调两趟（摊平 + 取件前），在这里计
            # missing 会让一个坏键记成 2（不联网）/ 3（`--with-cdn`）。missing 按**贴纸**计，
            # 由下面「不联网 → len(order)」与「got is None」两处各计一次（EA-022 同支归口）。
        return out

    # 去重：候选跨月后同一个 msg_key 会出现在多个月份键里，重复的行查询是白费。
    all_locs = list(dict.fromkeys(loc for key in order for loc in _locs(cands[key])))

    if not with_cdn:
        # **默认零网络**：本机没有可用的明文来源，故如实计 missing。
        # 这里**不置 truncated / remaining**——不开开关时重跑同样导不出，
        # 把它们算进 remaining 会说「重跑即可继续」，那是假话。
        local_encrypted = sum(1 for key in order
                              if resolve_sticker(st.account, key[2]) is not None)
        st.report.sticker.missing += len(order)
        st.report.degraded.append(
            f"{len(order)} 个贴纸未导出：微信把贴纸存成加密格式、解密方案未破，"
            "本机那份是缩略档且取不出明文；加 `--with-cdn` 才从 CDN 取件（默认不联网）"
            + (f"（其中 {local_encrypted} 个本机有加密副本）" if local_encrypted else ""))
        return

    # ── 第二趟：按分片**一次性**回源（候选消息一并交出去） ──
    urls, shard_note = sticker_cdn_urls(st.account, all_locs)
    if shard_note:
        st.report.degraded.append(shard_note)       # EA-021：分片级失败必须公告（一次导出一条）


    # ── 第三趟：每个不同贴纸取一次件 + 落盘 ──
    wxgf_warned = False          # once-flag：一次导出只说一次（与图片分支同款）
    too_large = 0
    # 第一趟按 `(会话, 月, md5)` 排队，同一个 md5 出现在几个月 / 几个会话就排几次；而产物按 md5
    # 内容寻址，**一次导出只取一次件**（TOOLS §9）。这里按 md5 记下第一次的结局：落了盘的，后来者
    # 从那份产物复制到自己的 (会话, 月) 目录（本地读写，不联网）；没取到的按同样的结局计数。
    # `why` 取 `FETCH_*`；`saved` 只在落盘成功时有值。`kept_wxgf`：第一次是「重试又没转成、留了
    # 旧 .wxgf」那条 skipped 分支——后来者自己已有 .wxgf 的同样记 skipped，不复制、不占 limit。
    kept_wxgf = "kept_wxgf"
    outcome: dict[str, tuple[pathlib.Path | None, str]] = {}
    for cm, mon, md5 in order:
        if st.full():
            st.report.truncated = True
            st.report.sticker.remaining += 1
            continue
        if md5 in outcome:
            prior, prior_why = outcome[md5]
            if prior_why == kept_wxgf and out_path(
                    st.out_root, cm, "sticker", mon, md5, "wxgf").exists():
                st.report.sticker.skipped += 1      # 与下方那条 skipped 分支同一约定
                continue
            if prior is not None:
                if save_artifact(st.out_root, cm, "sticker", mon, md5,
                                 prior.suffix.lstrip("."), prior) is None:
                    st.report.sticker.failed += 1
                    continue
                st.report.sticker.ok += 1
                st.bump()
            elif prior_why == FETCH_REFUSED:
                st.report.sticker.missing += 1
            else:
                st.report.sticker.failed += 1
                if prior_why == FETCH_TOO_LARGE:
                    too_large += 1
            continue
        # 候选行 XML 里的 md5 必须**就是本贴纸**（第十轮）：回源按 `(会话, 分片, local_id)` 定位，
        # 而表重建后旧 msg_key 的 local_id 指向的是另一代的另一条消息——那一行若是别的贴纸，
        # 它的 cdnurl 取回来按它自己的 md5 校验照样通过，再以本贴纸的 md5 为名落盘（张冠李戴）。
        # 对不上就换下一个候选；全对不上按「没有可用凭据」计 missing（一次请求都不发）。
        got = next((urls[loc] for loc in _locs(cands[(cm, mon, md5)])
                    if loc in urls and urls[loc][1] == md5), None)
        if got is None:
            # EA-022：并进 `missing` 而不是 `failed`——**一次请求都没发**。两种成因（行不在
            # 分片里 / XML 无凭据）与「联网了但没取到」的用户动作完全不同，后者重试可能有用，
            # 前者重试无用、要查数据形态。文档口径（TOOLS §9）已同批改为与本行一致。
            st.report.sticker.missing += 1
            continue
        data, why = fetch_cdn_bytes(got[0], got[1])
        outcome[md5] = (None, why if data is None else FETCH_FAILED)   # 落盘成功处再改写
        if data is None:
            if why == FETCH_REFUSED:
                # 白名单外 / URL 畸形：**一次请求都没发**，重试永远无效。归 `missing`
                # （EA-022 那一族「不会去取」），而不是 `failed`（「联网了但没取到」）。
                st.report.sticker.missing += 1
            elif why == FETCH_TOO_LARGE:
                st.report.sticker.failed += 1
                too_large += 1
            else:
                st.report.sticker.failed += 1   # 联网了但没取到，**如实计失败**
            continue
        ext = detect_ext(data)
        if ext is None:
            # 认不出格式就当失败：乱码落盘比失败更坏（会被 already() 的跳过判定永久固化）。
            st.report.sticker.failed += 1
            continue
        # **wxgf 是容器、不是图片，直接落盘用户打不开**——与图片分支同一手法：
        # 有 ffmpeg 就转 JPEG（stdout → `atomic_write` 落终路径，不留半成品），没有/转码失败则
        # 退回存原容器**并公告**。
        # （这条分支在贴纸侧此前是漏的：全库实测 0 个 wxgf 贴纸，所以从未被走到——
        #   一旦遇到，产物会是 `file` 认不出、用户打不开的 .wxgf 而不报任何异常。）
        converted: bool | None = False
        if ext == "wxgf":
            converted = _wxgf_to_jpeg(data, _dest(st.out_root, cm, "sticker", mon, md5, "jpg"))
        if converted is None:
            st.report.sticker.failed += 1           # ffmpeg 报了解码错误（同图片分支）
            continue
        if not converted:
            if ext == "wxgf" and not wxgf_warned:
                st.report.degraded.append("wxgf 贴纸未转 JPEG（无 ffmpeg 或转码失败），存原容器")
                wxgf_warned = True
            prev = out_path(st.out_root, cm, "sticker", mon, md5, "wxgf")
            if ext == "wxgf" and not st.force and prev.exists():
                outcome[md5] = (prev, kept_wxgf)
                st.report.sticker.skipped += 1      # 重试又没转成：不重写、不占 limit（同图片分支）
                continue
            saved = save_artifact(st.out_root, cm, "sticker", mon, md5, ext, data)
            if saved is None:
                st.report.sticker.failed += 1
                continue
            outcome[md5] = (saved, FETCH_OK)
        else:
            outcome[md5] = (out_path(st.out_root, cm, "sticker", mon, md5, "jpg"), FETCH_OK)
        st.report.sticker.ok += 1
        st.bump()
    if too_large:
        st.report.degraded.append(
            f"{too_large} 个贴纸超过 {CDN_MAX_BYTES // (1 << 20)} MB 下载上限：已中止下载、未落盘（计入 failed）")


# 语音解码 worker 的源码：`sys.executable -I -c` 起一个**隔离子进程**跑 pilk。
# 两条理由（审查 P1-3）：① pilk 的 C 代码遇到坏数据直接往 **fd 1** 打字
# （`SKP_Silk_SDK_Decode returned -11`），而 MCP 走 stdio——那就是 JSON-RPC 的通道；
# 进程内 dup2 是进程级的，会吞掉并发写出的协议消息，所以只能换进程。② 它解析的是发送方
# 可控的数据，C 库崩溃或卡死不该拖垮整个服务。用 `-c` 而不是 `-m agent_wechat.…`：worker 只需要
# pilk，不必（也不该）把整个包导进来；`-I` 不读 PYTHON* 环境变量、不把 cwd 放进 sys.path。
_VOICE_WORKER_SRC = r"""
import os, sys
proto = os.fdopen(os.dup(1), "w", buffering=1)
os.dup2(2, 1)
try:
    import pilk
except Exception:
    proto.write("unavailable\n")
    sys.exit(0)
proto.write("ready\n")
for line in sys.stdin:
    src, dst = line.rstrip("\n").split("\t")
    try:
        pilk.decode(src, dst, 24000)
        proto.write("ok\n")
    except Exception:
        proto.write("err\n")
"""


class _VoiceWorker:
    """一次导出调用一个解码子进程（启动开销只付一次），坏数据只杀它不杀主进程。

    协议是行式的：父进程写 `<silk 路径>` TAB `<pcm 路径>`，子进程回 `ok` / `err`。两个路径都在
    父进程建的 `awvoice-<pid>-` 临时目录里（0700、可被清扫认领），明文不进管道。
    超时或子进程退出 → 这一条算解码失败、杀掉 worker，下一条按需重启。
    """

    TIMEOUT = 30.0

    def __init__(self) -> None:
        self._proc: subprocess.Popen[bytes] | None = None
        self._buf = b""
        self.unavailable = False          # 子进程里 import pilk 失败

    def __enter__(self) -> "_VoiceWorker":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _readline(self) -> str | None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return None
        fd = proc.stdout.fileno()
        deadline = time.monotonic() + self.TIMEOUT
        # 用 selectors（macOS 下走 kqueue）替代 select.select，避免长生命周期进程 fd >= 1024 抛 ValueError
        with selectors.DefaultSelector() as sel:
            sel.register(fd, selectors.EVENT_READ)
            while b"\n" not in self._buf:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return None
                if not sel.select(rem):
                    return None                       # 卡死
                chunk = os.read(fd, 4096)
                if not chunk:
                    return None                       # 崩溃 / 退出
                self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        return line.decode("ascii", "replace")

    def _start(self) -> bool:
        self._buf = b""
        try:
            self._proc = subprocess.Popen(
                [sys.executable, "-I", "-c", _VOICE_WORKER_SRC],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
            self._proc = None
            return False
        hello = self._readline()
        if hello == "ready":
            return True
        self.unavailable = hello == "unavailable"
        self.close()
        return False

    def decode(self, src: pathlib.Path, dst: pathlib.Path) -> bool:
        if self.unavailable or (self._proc is None and not self._start()):
            return False
        proc = self._proc
        if proc is None or proc.stdin is None:       # _start 成功即两者都在；只为类型收窄
            return False
        try:
            proc.stdin.write(f"{src}\t{dst}\n".encode())
            proc.stdin.flush()
        except OSError:
            self.close()
            return False
        resp = self._readline()
        if resp is None:
            self.close()
            return False
        return resp == "ok"

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _export_voices(st: _ExportState, chat_ids: list[str]) -> None:
    """语音：Name2Id rowid → VoiceInfo(chat_name_id, create_time) → pilk 解码 24kHz WAV。
    pilk 缺失 → 原始 .slk（微信原始形态，`\\x02` 前缀保留）。单库打不开则跳过该分片、
    在 report.degraded 里公告一次，不中断。解码在隔离子进程里做（见 `_VoiceWorker`）。

    每个分片都对**全部**请求会话查一遍 Name2Id（不在本分片里的自然跳过）——实测 media_0 与
    media_1 的 Name2Id 交集 13 人、其中 12 个会话**两分片都有语音**，所以「查到就把会话从待办
    里划掉」会在第一个分片后丢掉同一会话在其余分片的语音（Ruling 22）。
    """
    decrypt.ensure_home_dirs()           # 中间明文只落 HOME/tmp（0700、已排除 Time Machine）
    warned = False                       # 一次导出只说一次（wxgf_warned 同款 once-flag）
    # 输入 silk 与中间 pcm **都**只落在 HOME/tmp 的 0700 临时目录里，退出即清
    # （Ruling 19：silk_to_wav 会把中间明文 pcm 留在系统 TMPDIR 且不删）
    # 前缀**必须带 pid**：`decrypt.sweep_stale_tempdirs` 靠它判「持有者还在不在」。
    # 不带 pid 的目录在 SIGKILL / daemon 线程被丢弃时残留，且没有任何清扫路径
    # 能认领它（同一类明文残留，`awdec-` 那条早有兜底）。
    try:
        td_cm = tempfile.TemporaryDirectory(dir=decrypt.tmp_dir(),
                                            prefix=f"awvoice-{os.getpid()}-")
    except OSError as exc:
        st.report.degraded.append(
            f"语音临时目录创建失败（{errors.redact(str(exc))}），本次未导出语音")
        return
    with td_cm as td, _VoiceWorker() as worker:
        for db in _voice_db_paths(st.account):
            try:
                passphrase = keys_mod.get_passphrase(st.account)
                with decrypt.open_db(db, passphrase) as con:
                    con.text_factory = bytes
                    _export_voices_from(st, con, chat_ids, pathlib.Path(td), worker)
            except (errors.AgentWeChatError, sqlite3.Error, OSError) as exc:
                # 这个库打不开（漂移/密钥缺失/库读不了/HOME 的 tmp 建不出来）：跳过该分片，不中断。
                # OSError 那一支是 Ruling 23a：decrypt.open_db 建快照目录的 mkdtemp 直接抛
                # OSError（不包装），漏了它就带 traceback 冲出 core。
                # 但**跳过必须可见**：会话的语音全在这种分片里时 voice 计数为 0，没有这条说明
                # 就与「这个会话没有语音消息」不可区分（本功能其它能力级失败都会公告）。
                # 文案经 redact：DecryptError 可能带回 sqlcipher 回显的 `PRAGMA key` 原文。
                if not warned:
                    warned = True
                    st.report.degraded.append(
                        f"语音分片打不开（首个原因：{errors.redact(str(exc))}），该分片的语音未导出")
                continue
    if worker.unavailable:
        st.report.degraded.append("pilk 在解码子进程里导入失败：语音存为原始 .slk；"
                                 "`uv sync` 重装依赖后重新导出即可转成 WAV")
    elif st.report.voice.decode_failed:
        st.report.degraded.append(
            f"{st.report.voice.decode_failed} 条语音 pilk 解码失败，已存原始 .slk；下次导出会重试")


_MAX_PCM_BYTES = 50 * 1024 * 1024        # 24kHz 16-bit 单声道 ~17 分钟上限，防 SILK 解压炸弹


def _decode_voice(worker: _VoiceWorker, td: pathlib.Path, blob: bytes) -> bytes | None:
    """一条 silk → WAV 字节；失败返回 None。临时文件在 `td` 里逐条覆盖。"""
    tmp_silk, tmp_pcm = td / "v.silk", td / "v.pcm"
    try:
        tmp_pcm.unlink(missing_ok=True)   # 上一条的 pcm 不许被当成这一条的结果
        tmp_silk.write_bytes(blob)
        if worker.decode(tmp_silk, tmp_pcm) and tmp_pcm.exists():
            if tmp_pcm.stat().st_size > _MAX_PCM_BYTES:
                return None
            return _wav_bytes(tmp_pcm.read_bytes())
        return None
    except OSError:
        return None                       # 临时文件写读失败 = 这一条解不了，落 .slk 回退
    finally:
        for f in (tmp_silk, tmp_pcm):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass


def _export_voices_from(st: _ExportState, con: decrypt.ReadConnection,
                        chat_ids: list[str], td: pathlib.Path, worker: _VoiceWorker) -> None:
    name2id = {u.decode("utf-8", "replace") if isinstance(u, bytes) else u: rid
               for rid, u in con.execute("SELECT rowid, user_name FROM Name2Id")
               if u is not None}
    md52id = {messages.md5_of(u): rid for u, rid in name2id.items()}
    for chat in chat_ids:
        cm = messages.chat_md5(chat)
        rid = name2id.get(chat) if chat in name2id else md52id.get(cm)
        if rid is None:
            continue                     # 本分片没有它：别的分片可能还有（Ruling 22）
        for ts, lid, blob in con.execute(
                "SELECT COALESCE(create_time, 0), local_id, voice_data FROM VoiceInfo "
                "WHERE chat_name_id=? ORDER BY COALESCE(create_time, 0), local_id", (rid,)):
            mon = month_of(ts)
            if st.want is not None and mon not in st.want:
                continue                     # 月份外的条目本来就不导出，不算「因上限收手」
            if st.already(cm, "voice", mon, f"{ts}_{lid}"):
                st.report.voice.skipped += 1
                continue
            # 上限检查排在这两条之后：只有**本会导出**的条目被上限挡下，truncated 才成立。
            if st.full():
                st.report.truncated = True
                st.report.voice.remaining += 1
                continue
            if blob is None:
                st.report.voice.failed += 1
                continue
            wav_bytes = _decode_voice(worker, td, blob) if _PILK is not None else None
            if wav_bytes is not None:
                if save_artifact(st.out_root, cm, "voice", mon, f"{ts}_{lid}", "wav", wav_bytes) is None:
                    st.report.voice.failed += 1         # 落盘失败（Ruling 20）
                    continue
                st.report.voice.ok += 1
            elif (_PILK is not None and not st.force
                  and out_path(st.out_root, cm, "voice", mon, f"{ts}_{lid}", "slk").exists()):
                # 上一轮已存过 `.slk`、这次重试又失败：不重写、**不占 limit**——否则最老的
                # 一批坏语音每轮都把名额用光，后面的永远轮不到（truncated 恒真）。
                st.report.voice.decode_failed += 1
                continue
            else:
                if save_artifact(st.out_root, cm, "voice", mon, f"{ts}_{lid}", "slk", blob) is None:
                    st.report.voice.failed += 1
                    continue
                if _PILK is None:
                    st.report.voice.raw_only += 1
                else:
                    st.report.voice.decode_failed += 1
            st.bump()
