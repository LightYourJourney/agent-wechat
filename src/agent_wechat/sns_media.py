"""朋友圈远程媒体：URL 构造 / 下载 / WX-ISAAC64 解密，以及导出时评论媒体的取件落盘。

**本模块是零网络红线上本次新增的显式例外**（spec §6）：只有 `fetch()` 会发请求，
且只连白名单内的微信 CDN 主机（`*.qpic.cn` / `*.video.qq.com` 后缀，外加**精确**主机
`wxapp.tc.qq.com`）；调用方默认不启用（`--with-media` / `with_media=True`）。
评论表情不走 `fetch()`，而是经 `media.fetch_cdn_bytes`（贴纸 CDN 那条例外）取件，见 `_comment_emoji`。
"""
from __future__ import annotations

import dataclasses
import hashlib
import http.client
import os
import pathlib
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import IO, TYPE_CHECKING

from . import artifacts, errors, media, moments

if TYPE_CHECKING:
    from collections.abc import Callable

MASK64 = (1 << 64) - 1
# 微信的黄金比例常量是 …7C13。公开实现（含 WeFlow 的 TS 移植）多用 …7C15，
# 一个字符之差会静默解出乱码而不是报错 —— 见 spec §2.8。
GOLDEN = 0x9E3779B97F4A7C13
VIDEO_HEAD = 128 * 1024
# 单件下载上限（字节）：响应体整个读进内存，视频不设上限能把进程撑爆。超了**明确报错**，
# 不截断、不落盘。贴纸 CDN 的同款上限见 `media.CDN_MAX_BYTES`。
MAX_FETCH_BYTES = 200 * 1024 * 1024
USER_AGENT = "MicroMessenger Client"
ALLOWED_SUFFIXES = (".qpic.cn", ".video.qq.com")
ALLOWED_HOSTS = ("wxapp.tc.qq.com",)
_SIZE_SEG = re.compile(r"/(?:150|200|480)$")


# 类型本体在 errors.py（spec §4.2：「加入 errors.py，契约与既有一致」），这里只做模块级别名：
# 两处各定义一份会产生两个互不相干的类，`except errors.SnsMediaError` 将抓不到本模块抛的异常。
SnsMediaError = errors.SnsMediaError


class WxIsaac64:
    """微信的 ISAAC-64 变体。除常量外与经典 ISAAC-64 一致：

    两轮 randinit（第二轮加 mm）、`i & 3` 四种移位、**降序取池**、64 位字按**大端**输出。
    种子是密钥材料，`__repr__` 恒隐藏。
    """

    __slots__ = ("_mm", "_aa", "_bb", "_cc", "_rsl", "_cnt")

    def __init__(self, seed: int) -> None:
        self._mm = [0] * 256
        self._aa = self._bb = self._cc = 0
        self._rsl = [0] * 256
        self._rsl[0] = seed & MASK64
        self._init()
        self._cnt = 256

    def __repr__(self) -> str:
        return "WxIsaac64(***)"

    @staticmethod
    def _mix(s: list[int]) -> list[int]:
        a, b, c, d, e, f, g, h = s
        a = (a - e) & MASK64; f ^= (h >> 9);            h = (h + a) & MASK64
        b = (b - f) & MASK64; g ^= ((a << 9) & MASK64); a = (a + b) & MASK64
        c = (c - g) & MASK64; h ^= (b >> 23);           b = (b + c) & MASK64
        d = (d - h) & MASK64; a ^= ((c << 15) & MASK64); c = (c + d) & MASK64
        e = (e - a) & MASK64; b ^= (d >> 14);           d = (d + e) & MASK64
        f = (f - b) & MASK64; c ^= ((e << 20) & MASK64); e = (e + f) & MASK64
        g = (g - c) & MASK64; d ^= (f >> 17);           f = (f + g) & MASK64
        h = (h - d) & MASK64; e ^= ((g << 14) & MASK64); g = (g + h) & MASK64
        return [a, b, c, d, e, f, g, h]

    def _init(self) -> None:
        s = [GOLDEN] * 8
        for _ in range(4):
            s = self._mix(s)
        for i in range(0, 256, 8):
            s = [(s[j] + self._rsl[i + j]) & MASK64 for j in range(8)]
            s = self._mix(s)
            self._mm[i:i + 8] = s
        for i in range(0, 256, 8):
            s = [(s[j] + self._mm[i + j]) & MASK64 for j in range(8)]
            s = self._mix(s)
            self._mm[i:i + 8] = s
        self._gen()

    def _gen(self) -> None:
        # 热路径（5 MB 图要跑 2560 轮）：状态放局部变量、`i & 3` 的四种移位按步长 4 展开。
        # 运算与经典写法逐步相同，输出逐字节一致（test_media_export_regressions 用旧实现对拍）。
        mm, rsl, m = self._mm, self._rsl, MASK64
        cc = (self._cc + 1) & m
        bb = (self._bb + cc) & m
        aa = self._aa
        for i in range(0, 256, 4):
            x = mm[i]
            aa = (mm[(i + 128) & 255] + ((aa ^ ((aa << 21) & m)) ^ m)) & m
            y = (mm[(x >> 3) & 255] + aa + bb) & m
            mm[i] = y
            bb = (mm[(y >> 11) & 255] + x) & m
            rsl[i] = bb
            x = mm[i + 1]
            aa = (mm[(i + 129) & 255] + (aa ^ (aa >> 5))) & m
            y = (mm[(x >> 3) & 255] + aa + bb) & m
            mm[i + 1] = y
            bb = (mm[(y >> 11) & 255] + x) & m
            rsl[i + 1] = bb
            x = mm[i + 2]
            aa = (mm[(i + 130) & 255] + (aa ^ ((aa << 12) & m))) & m
            y = (mm[(x >> 3) & 255] + aa + bb) & m
            mm[i + 2] = y
            bb = (mm[(y >> 11) & 255] + x) & m
            rsl[i + 2] = bb
            x = mm[i + 3]
            aa = (mm[(i + 131) & 255] + (aa ^ (aa >> 33))) & m
            y = (mm[(x >> 3) & 255] + aa + bb) & m
            mm[i + 3] = y
            bb = (mm[(y >> 11) & 255] + x) & m
            rsl[i + 3] = bb
        self._aa, self._bb, self._cc = aa, bb, cc

    def keystream(self, size: int) -> bytes:
        out = bytearray()
        while len(out) < size:
            if self._cnt == 0:
                self._gen()
                self._cnt = 256
            # 降序取池：一次取走本池还剩的、且够用的那几个字（按字消耗，与逐字取同一口径）
            take = min(self._cnt, -(-(size - len(out)) // 8))
            top = self._cnt
            self._cnt -= take
            out += struct.pack(f">{take}Q", *self._rsl[self._cnt:top][::-1])
        return bytes(out[:size])


def build_url(m: moments.SnsMedia) -> str | None:
    """构造**可下载**的 URL。返回 `None` == 「本项目不会去取它」（不计失败）。

    返回 `None` 有四个出口：无 `url`、kind 不在白名单内、老路径（`AUTH_SNS`）无 `token`、
    或宿主不在白名单内（最后这条是**两个分支共用的收口**，`AUTH_READY` 也照样落 `None`）。
    调用方按此标注，不要猜。
    老路径（`AUTH_SNS`）才拼 `token`/`idx=1`，并把图片 URL 末段尺寸标识改 `/0`（`_SIZE_SEG`）。
    视频的 token 必须放在参数**最前**（实测视频 URL 自带 10 个查询参数，位置错了服务端不认）。
    """
    if not m.url or m.kind not in (moments.KIND_IMAGE, moments.KIND_VIDEO):
        # 白名单而非黑名单：KIND_OTHER（type 3/4/0）语义未实测，图片分支（尺寸段改 /0）
        # 与视频分支（token 前置）对它都是猜测；将来新增的 kind 也会落到这里，
        # 而不是静默走图片分支构造出看似可下载的 URL。宁可标为不可下载，也不猜形态。
        return None

    if m.auth == moments.AUTH_READY:
        # 原样返回，只做 http→https。**不拼 idx=1、不做尺寸段归一**：实测 type=7 的路径
        # 尾段本就是 /0，视频号 thumbUrl 的路径无尺寸段——加工是多余的，还会让签名失效。
        # 沿用既有的 `.replace`（不是新 helper）以与 AUTH_SNS 分支同形：它只替换**小写**
        # `http://`，`HTTP://…` 原样过关，而 urllib 会把 scheme 归一成小写。这一跳由
        # `fetch` 里的 `https_allowed` 挡住（判据与重定向的每一跳共用）。
        out = re.sub(r"^http://", "https://", m.url, count=1)
    else:
        if not m.token:
            return None
        url = re.sub(r"^http://", "https://", m.url, count=1)
        tok = urllib.parse.quote(m.token, safe="")
        if m.kind == moments.KIND_VIDEO:
            head, sep, query = url.partition("?")
            extra = f"&{query}" if sep else ""
            out = f"{head}?token={tok}&idx=1{extra}"
        else:
            head, sep, query = url.partition("?")
            url = _SIZE_SEG.sub("/0", head) + (sep + query if sep else "")
            out = f"{url}{'&' if '?' in url else '?'}token={tok}&idx=1"

    # 宿主不在白名单 → 「不去取」。不这样收口，usecases 会把它计进 media_failed
    # （fetch 的 host_allowed 在重试循环之前抛），而真相是「不去取」。
    return out if host_allowed(out) else None


def host_allowed(url: str) -> bool:
    """只允许白名单内主机——防止恶意 XML 把请求引向任意主机。

    **只判 host、不判 scheme**：完整判据是 `https_allowed`。两者分开只为让「域不对」与
    「域对但 scheme 不对」在错误文案里分得开。

    后缀匹配（`.qpic.cn` / `.video.qq.com`）覆盖全部子域；`ALLOWED_HOSTS` 是**精确相等**，
    **不含子域**（spike 只验过 `wxapp.tc.qq.com` 本身）。判据用 `moments.safe_host`：
    裸 `urlsplit` 对畸形输入抛 `ValueError`，会逃出 core。
    """
    host = moments.safe_host(url)
    if host is None:
        return False
    return host in ALLOWED_HOSTS or any(host.endswith(sfx) for sfx in ALLOWED_SUFFIXES)


def https_allowed(url: str) -> bool:
    """白名单内主机 **且** https——第一跳与每一跳重定向共用这个判据。

    域对了但 scheme 不对同样是洞：只查 host 时，`*.qpic.cn` 上一个 302 到
    `http://shmmsns.qpic.cn/…`（**同一个域**）会被照常跟随，第二跳是明文，
    而这条请求带着 token。
    """
    s = moments.split_url(url)
    if s is None or s.scheme != "https":
        return False
    # 端口（第十轮）：URL 来自好友可控的 XML，不约束端口就能让本机向白名单主机的任意端口发连接
    # （端口探测）。只放行缺省与 80/443；`s.port` 对越界 / 非数字端口抛 ValueError：判不出来不放行。
    # 与贴纸那条（`media._cdn_url_allowed`）同一判据。
    try:
        port = s.port
    except ValueError:
        return False
    return port in (None, 80, 443) and host_allowed(url)


def decrypt_stream(data: bytes, key: str, *, video: bool = False) -> bytes:
    """`x-enc: 1` 的响应体 → 明文。视频只解前 128KB（其后本就是明文）。"""
    try:
        seed = int(key)
    except (TypeError, ValueError):
        raise SnsMediaError("媒体密钥不是数字，无法解密") from None   # 不回显 key
    n = min(len(data), VIDEO_HEAD) if video else len(data)
    if n <= 0:
        return data
    ks = WxIsaac64(seed).keystream(n)
    # 整段当大整数异或（C 层），此前逐字节 zip，5 MB 朋友圈图实测 4.2 s
    plain = (int.from_bytes(data[:n], "big") ^ int.from_bytes(ks, "big")).to_bytes(n, "big")
    return plain + data[n:]


class _AllowlistedRedirect(urllib.request.HTTPRedirectHandler):
    """重定向目标必须**也在白名单内**——白名单只对第一跳成立等于没有白名单。

    urllib 默认跟随重定向、且没人复查 `resp.geturl()`：`*.qpic.cn` 上一个 302
    就能把请求（带着 token）带去任意主机。目标不在白名单时返回 `None`，
    urllib 会因此抛 `HTTPError`，落进 `fetch` 既有的重试/包装路径
    （消息只含类型名，不会把攻击者指定的主机回显出去）。
    """

    def redirect_request(self, req: urllib.request.Request, fp: IO[bytes], code: int,
                         msg: str, headers: http.client.HTTPMessage,
                         newurl: str) -> urllib.request.Request | None:
        if not https_allowed(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# 4xx 里仍值得重试的：限流（429）与请求超时（408）。其余 4xx 是「服务端已清理」，重试无用。
_RETRYABLE_4XX = frozenset({408, 429})


class _UnexpectedStatus(Exception):
    """响应不是 200（如 204 / 206）。只有类型名会进错误消息，所以不带 URL。"""


def _default_opener() -> urllib.request.OpenerDirector:
    """**强制直连**（不读 `http_proxy` 等环境变量）+ **跨跳域白名单**。

    直连的机制不是「空 ProxyHandler 生效」：`ProxyHandler({})` 因为 `proxies` 为空
    而**不暴露任何 `*_open` 方法**，于是 `OpenerDirector.add_handler` 末尾的
    `if added:` 为假、这个 handler 被**静默丢弃**；与此同时，传了 handler 又让
    `build_opener` **跳过安装默认的 `ProxyHandler(getproxies())`**。
    净效果 = 完全没有代理处理 = 直连。
    所以：**不要「简化」成 `build_opener()`** —— 那会静默把环境代理装回来。
    实测本机 `http_proxy=http://127.0.0.1:7897`：直连 6/6 成功（0.2–0.3s），走代理反复超时。

    第二个 handler 是 `_AllowlistedRedirect`：`build_opener` 见到它会**跳过**安装
    默认的 `HTTPRedirectHandler`（后者会无条件跟随重定向）。域白名单必须**跨跳成立**，
    否则 `host_allowed` 只管得住第一跳。
    """
    return urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                       _AllowlistedRedirect())


def fetch(m: moments.SnsMedia, *, timeout: float = 20.0, attempts: int = 3,
          sleep: float = 2.0,
          opener: urllib.request.OpenerDirector | None = None) -> bytes:
    """下载并解密一条媒体，返回明文。失败重试 `attempts` 次后抛 `SnsMediaError`。

    异常消息**只含类型名**，绝不回显 URL / token / key。

    **已知边界（EA-056，2026-10-14 审计）**：「只解前 128KB」的判据是 `kind`（`video=`），
    而**视频封面复用 `kind=video`**——封面大于 128KB 且整份加密时会被静默截断成坏图。修法
    （给封面那条调用传 `video=False`）**需要一行真机证据**（封面 >128KB 且整份加密）才该动，
    否则是无根据的猜测；本批按条目的「先别改」处置，边界留在这里。

    注意 `x-enc: 1` 只说明「响应体是加密的」，**不代表解出来的是有效媒体**：
    密钥错误或越界时 `decrypt_stream` 会静默产出乱码而非抛错，调用方须自行嗅探校验。

    解密判据取「响应头 `x-enc` **或** XML `<enc>` 文本」——两个信号都不完备：
    `type=15` 的响应没有 `x-enc` 头却确实是密文，而 `type=1/54/3` 的 XML 文本是 `'0'`
    却要靠响应头决定。
    """
    url = build_url(m)
    if url is None:
        raise SnsMediaError("该媒体无法下载：没有 url/token、宿主不在微信 CDN 白名单内，或媒体类型不支持")
    if not host_allowed(url):
        host = moments.safe_host(url) or "?"
        raise SnsMediaError(f"拒绝非微信 CDN 域名：{host}")
    if not https_allowed(url):
        # 域已在上一行确认过，走到这里的唯一可能就是 scheme 不对。第一跳同样卡 scheme：
        # `build_url` 只替换**小写**的 `http://`，`HTTP://shmmsns.qpic.cn/…` 原样过关，
        # 而 urllib 会把 scheme 归一成小写——域名白名单对此无感，于是第一跳走明文、
        # token 跟着明文出去。判据与重定向的每一跳共用同一个 `https_allowed`。
        raise SnsMediaError("拒绝非 https 的媒体地址")
    if m.encrypted and not m.key:
        # XML 自相矛盾：`<enc>` 文本是 '1'（声明已加密）却没有 `enc@key`。真机 5087 个
        # media 零例外，且那 312 个 `'0'` 哨兵全是 `<enc>0</enc>`——这里本不该触发，
        # 一旦触发就是微信改了形态，必须**出声**。
        # 不能放行：原先靠 `if m.key and (...)` 短路成「返回密文」，落盘后 `sniff_ext`
        # 判不出来，最终报成「解密后不是已知图片格式」——与「密钥错」「密钥缺失」混为
        # 一谈，排查会被引向错方向。
        # 放在重试循环**之前**：判据只看 XML、与响应无关，请求回来也解不开；放进循环
        # 还会被 `except Exception` 吞掉重试，三次后只剩「下载失败（重试 3 次）」，
        # 真正的原因反而丢了。
        raise SnsMediaError("媒体已加密但 XML 未给出密钥（enc@key 缺失）")

    op = opener if opener is not None else _default_opener()
    last: Exception | None = None
    for i in range(max(1, attempts)):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
            with op.open(req, timeout=timeout) as resp:
                # 测试桩可能没有 `status`；真实响应一定有。
                status = getattr(resp, "status", 200)
                raw = resp.read(MAX_FETCH_BYTES + 1)    # 多读 1 字节才分得出「正好上限」与「超了」
                enc = str(resp.headers.get("x-enc") or "").strip()
                declared = str(resp.headers.get("Content-Length") or "").strip()
                chunked = "chunked" in str(resp.headers.get("Transfer-Encoding") or "").lower()
        except SnsMediaError:
            raise
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                # `_AllowlistedRedirect` 拒绝跨跳后 urllib 抛 3xx HTTPError：确定性拒绝，不重复重试外发 token
                raise SnsMediaError(
                    f"拒绝非白名单或非 https 重定向（HTTPError {exc.code}），不再重试") from None
            if 400 <= exc.code < 500 and exc.code not in _RETRYABLE_4XX:
                raise SnsMediaError(
                    f"服务端已清理（HTTP {exc.code}），不再重试：该媒体已不可取") from None
            last = exc
        except Exception as exc:                       # 网络异常种类多，统一重试
            last = exc
        else:
            if len(raw) > MAX_FETCH_BYTES:
                # 确定性失败（同一条媒体重下还是这么大），放在重试面之外；调用方拿不到字节，
                # 自然不会落半截文件。
                raise SnsMediaError(
                    f"媒体超过 {MAX_FETCH_BYTES // (1 << 20)} MB 下载上限，已中止、未保存")
            # 只认 200，且（有 `Content-Length`、非 chunked 时）体长必须等于它：204 / 206 不是整份媒体；
            # 连接中途断开时 `read` 不抛、只返回半截体，魔数对就会被当成功落盘（审查合成复现）。
            # 两者都按**可重试**失败——下次也许就是整份。
            bad: Exception | None = None
            try:
                declared_len = (int(declared) if declared and declared.isascii()
                                and declared.isdigit() else None)
            except ValueError:                 # 超长数字串（int 转换上限）：按无此头处理
                declared_len = None
            if status != 200:
                bad = _UnexpectedStatus(status)
            elif declared_len is not None and not chunked and len(raw) != declared_len:
                bad = http.client.IncompleteRead(raw, declared_len - len(raw))
            if bad is not None:
                last = bad
                if i < attempts - 1:
                    time.sleep(sleep)
                continue
            # 解密放在重试面**之外**（EA-007）：它只依赖响应体与 XML、与网络无关。此前它在
            # `try` 内，任何解密失败（如 `key` 不是数字）都被宽 `except` 吞掉重试三次，最后
            # 只剩「下载失败（重试 3 次）」——真正的原因反而丢了（同上方 `m.encrypted and not m.key` 那条早退的理由）。
            # 两个加密信号都不完备，**取或才完备**（真机 5087 个 media 零例外）：
            #   · 响应头 `x-enc: 1` —— type=1/54/3（4775 条）靠它
            #   · XML `<enc>` 文本 '1' —— type=15（180 条）**没有** `x-enc` 头，靠它
            # 只信头会静默存下密文；只信 XML 会漏掉老路径。
            if enc == "1" or m.encrypted:
                if not m.key:
                    # EA-055：头说加密而 XML 没给密钥——此前靠 `if m.key and (...)` 短路成
                    # 「返回密文」，落盘是坏图、归因指向「解密后不是已知格式」，与请求**前**
                    # 那条同族早退（`m.encrypted and not m.key`）不对称：同一族信号只有一半出声。
                    raise SnsMediaError(
                        "媒体已加密（x-enc=1）但 XML 未给出密钥（enc@key 缺失）")
                return decrypt_stream(raw, m.key,
                                      video=(m.kind == moments.KIND_VIDEO))
            return raw
        if i < attempts - 1:
            time.sleep(sleep)
    raise SnsMediaError(f"下载失败（重试 {attempts} 次）：{type(last).__name__}")


# ── 导出落盘：产物探测、魔数、评论媒体 ─────────────────────────────────────────────
# 以下由 `usecases.moments_export` 编排调用：正文媒体（`resolve_post_media`）与评论媒体
# （`resolve_comment_media`）共用产物探测与魔数判定；两者的取件、重试、落盘全在本模块。

# `url@md5` 是**未经消毒的 XML 属性**（好友发的动态就能携带它），而它会被直接当作产物文件名。
# `media._dest` 只做 `d / f"{stem}.{ext}"`，不做任何消毒——`md5="../../../../x"` 会把明文写出
# 产物根之外，`md5="/tmp/x"` 更会因 pathlib 丢弃左操作数而直接落在绝对路径上（已实测复现；
# 后者还会让 `relative_to` 抛 ValueError 穿透 core 层）。故走白名单：只有 32 位 hex 才认
# （真实数据 4899/5076 命中），其余一律回落到 URL 的 md5。
HEX32 = re.compile(r"^[0-9a-fA-F]{32}\Z")


def existing_artifact(out_root: pathlib.Path, kind: str, mon: str, stem: str,
                      exts: tuple[str, ...] = ("jpg", "png", "gif", "webp", "mp4"),
                      *, not_before: int | None = None) -> pathlib.Path | None:
    """上次导出落下的产物（扩展名由当时下到的内容决定，故逐个探测 `sniff_ext` 的全部取值）。

    路径经 `media.out_path` 拼（与 `save_artifact` 同源）；空文件不算已有。
    `not_before`（unix 秒）：给了时只认 `st_mtime` 不早于它的文件（两者都是 epoch 秒，与时区无关）。
    """
    for ext in exts:
        p = media.out_path(out_root, artifacts.MOMENTS_MEDIA_DIR, kind, mon, stem, ext)
        try:
            st = p.stat() if os.path.isfile(p) else None
            if st is not None and st.st_size > 0 and (
                    not_before is None or st.st_mtime >= not_before):
                return p
        except OSError:
            continue
    return None


def sniff_ext(data: bytes) -> str | None:
    """按魔数判扩展名——解密成功但内容非图片时返回 None（spec §5）。"""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[4:8] == b"ftyp":
        return "mp4"
    return None


def resolve_post_media(p: moments.SnsPost, out_root: pathlib.Path,
                       report: moments.MomentsReport, with_media: bool,
                       do_fetch: Callable[[moments.SnsMedia], bytes]) -> moments.SnsPost:
    """正文媒体：逐条决定「下载并落盘」还是「标注未下载」，计进 `media_*` 各桶。单条失败只计数，
    不外抛。由 `usecases.moments_export` 逐条动态调用。

    `with_media=False` 时一个请求都不发，但**照样探测上次导出落下的产物**（纯本地 stat）并引用
    它、计 `media_downloaded`——此前不联网就直接跳过，重导一次页面里已下好的图全变回占位。
    只是探不到时不下载，计 `media_not_downloaded`。"""
    out = []
    for m in p.media:
        if build_url(m) is None:
            # `build_url` 返回 None == 「本项目不去取」：无 url、kind 不在白名单内，
            # 或**宿主不在 CDN 白名单**。**理由不是「无 token」**——本期之后无 token
            # 只意味着 `AUTH_READY`（URL 已完整，照样可下）；实况照片落在这里是因为
            # `live_url` 不进下载路径。
            report.media_not_downloaded += 1
            out.append(m)
            continue
        try:
            raw = m.md5 or ""
            legacy = (raw if HEX32.match(raw)
                      else hashlib.md5((m.url or "").encode()).hexdigest())
            # 落盘名再混入动态的 tid：`url@md5` 是好友可控的属性，单用它时两条同 kind 同月同 md5
            # 的媒体共用一个文件，后处理的那条命中「已有产物」、`local` 指向别人的图（下载侧对
            # md5 不做内容校验——它的语义未经实测，且多数媒体是加密下发的）。tid 来自 SnsTimeLine
            # 主键、不在 XML 里，好友改不了；仍是 32 位 hex，路径白名单的立场不变。
            stem = hashlib.md5(f"{p.tid}\0{legacy}".encode()).hexdigest()
            mon = media.month_of(p.create_time)
            # 先按最终落盘名探测上次导出的产物，在就直接用、不发请求：此前无条件重下，CDN 已清理或
            # 离线时磁盘上明明有上次下好的文件，新的 index.html 却全降级成「远程，未下载」占位。
            # 下载失败时的「回填」同理：没有产物才会走到下载，所以探测放在下载**之前**一处就够。
            # 新名探不到再探旧名（`legacy`，本次修复前的命名）：不认旧名的话升级后全部历史媒体
            # 要重下，CDN 已清理的那些更会丢掉引用。代价是**升级前**已撞名的旧产物仍按旧口径复用；
            # 新下载只写新名，不再产生新的撞名文件。旧名只认 mtime 不早于帖子发布时间的
            # （`not_before`）：早于发布的文件不可能是这条帖子下的，升级后新发的帖子填同一个
            # md5 时不得认领它。
            saved = (existing_artifact(out_root, m.kind, mon, stem)
                     or existing_artifact(out_root, m.kind, mon, legacy,
                                           not_before=p.create_time))
            if saved is None and not with_media:
                report.media_not_downloaded += 1       # 不联网：本地没有就不取
                out.append(m)
                continue
            if saved is None:
                data = do_fetch(m)
                ext = sniff_ext(data)
                if ext is None:
                    report.media_failed += 1
                    report.media_garbage += 1          # 降级说明在收尾处统一写一条
                    out.append(m)
                    continue
                if not media.image_complete(data, ext):
                    # 半截 JPEG/PNG（连接中途断开、CDN 给了不完整的体）魔数照样对：落盘后会被
                    # 上面的「已有产物」永久复用。算失败、不落盘，下次重下。视频不在此校验。
                    report.media_failed += 1
                    out.append(m)
                    continue
                saved = media.save_artifact(out_root, artifacts.MOMENTS_MEDIA_DIR, m.kind, mon, stem, ext, data)
                if saved is None:
                    report.media_failed += 1
                    out.append(m)
                    continue
            report.media_downloaded += 1

            # 封面。只在 KIND_VIDEO 且 AUTH_READY 时下——实测 181 条视频媒体全是 AUTH_READY。
            # 白名单外的封面（真机上 158/181 在 vweixinthumb.tc.qq.com，证书名不匹配）会由
            # `build_url` 拦下——**静默跳过，一个计数器都不加**（`media_not_downloaded` 只对
            # `p.media` 的成员累加，封面不是）。Task 10 的 A4 恒等式正建立在这个认识上。
            thumb_local = None
            if m.kind == moments.KIND_VIDEO and m.thumb and m.auth == moments.AUTH_READY:
                # `key`/`encrypted` **必须一起带过去**：小视频封面是**加密**的，且用的就是
                # 同一个 media 元素的 `enc@key`（真机实测 d1a867dd → ffd8ffe0）。
                # 清掉它们会把能拿到的封面全变成乱码。临时对象让 fetch 的职责不变。
                tcover = dataclasses.replace(m, url=m.thumb)
                cover = (existing_artifact(out_root, m.kind, mon, f"{stem}_thumb", ("jpg",))
                         or existing_artifact(out_root, m.kind, mon, f"{legacy}_thumb",
                                               ("jpg",), not_before=p.create_time))
                if cover is not None:
                    thumb_local = str(cover.relative_to(out_root))
                elif with_media and build_url(tcover) is not None:
                    try:
                        cdata = do_fetch(tcover)
                        cext = sniff_ext(cdata)
                        # 扩展名固定 jpg：`media._out_candidates("video", base)` 只声明了
                        # `_thumb.jpg`，判成 png/webp 会与声明不符（将来接 skip 探测时探不到）。
                        if cext != "jpg":
                            report.media_failed += 1
                            if cext is None:
                                report.media_garbage += 1
                        elif not media.image_complete(cdata, cext):
                            report.media_failed += 1           # 半截封面：同本体，不落盘
                        else:
                            csaved = media.save_artifact(
                                out_root, artifacts.MOMENTS_MEDIA_DIR, m.kind, mon,
                                f"{stem}_thumb", cext, cdata)
                            if csaved is None:
                                report.media_failed += 1
                            else:
                                thumb_local = str(csaved.relative_to(out_root))
                    except SnsMediaError:
                        report.media_failed += 1
            out.append(dataclasses.replace(m, local=str(saved.relative_to(out_root)),
                                           thumb_local=thumb_local))
        except SnsMediaError:
            report.media_failed += 1
            out.append(m)
    return dataclasses.replace(p, media=tuple(out))


# 评论媒体的落盘目录：`media/` 下与正文的 `image`/`video` 并列，各自一棵月份树。
_CMT_EMOJI, _CMT_IMAGE = "comment_emoji", "comment_image"
_IMG_EXTS = ("jpg", "png", "gif", "webp")        # `sniff_ext` 去掉 mp4：评论里只认图


@dataclasses.dataclass(frozen=True)
class _CommentCtx:
    """一条动态的评论媒体共用的落盘上下文：`out_root` 产物根、`mon` 月份目录（取**动态**的
    发布时间）、`tid` 混进落盘名的帖子主键、`report` 计数去处、`with_media=False` 时一件不取。"""
    out_root: pathlib.Path
    mon: str
    tid: str
    report: moments.MomentsReport
    with_media: bool


def resolve_comment_media(p: moments.SnsPost, out_root: pathlib.Path,
                          report: moments.MomentsReport, with_media: bool,
                          do_fetch: Callable[[moments.SnsMedia], bytes],
                          emoji_seen: dict[str, EmojiOutcome]) -> moments.SnsPost:
    """评论里的表情与图片：逐件「下载并落盘」或「标注未下载」，计进 `comment_media_*` 三桶
    （口径同正文媒体）。单件失败只计数、不外抛；没下到的由渲染层回落成占位。

    落盘名 = md5(帖子 tid + 种类 + 内容标识)：tid 来自 SnsTimeLine 主键、好友改不了，混进去
    防止两条动态的同名附件互相认领（理由同 `resolve_post_media`）。月份取**动态**的发布时间——
    评论时间可能缺省成 0，而它只决定目录、不影响内容。

    `emoji_seen` 由调用方在一次导出内共用（见 `_comment_emoji`）。
    """
    if not any(c.emojis or c.images for c in p.comments):
        return p
    ctx = _CommentCtx(out_root, media.month_of(p.create_time), p.tid, report, with_media)
    out = []
    for c in p.comments:
        if c.emojis or c.images:
            c = dataclasses.replace(
                c,
                emojis=tuple(_comment_emoji(e, ctx, emoji_seen) for e in c.emojis),
                images=tuple(_comment_image(m, ctx, do_fetch) for m in c.images))
        out.append(c)
    return dataclasses.replace(p, comments=tuple(out))


@dataclasses.dataclass(frozen=True)
class EmojiOutcome:
    """一个表情地址在本次导出里的结局。`why`：`media.FETCH_OK`（`saved` 是落盘的产物）/
    `FETCH_REFUSED` / `FETCH_GARBAGE` / `FETCH_GONE` / `FETCH_FAILED`。只在内存里、随本次导出
    结束（地址里有 `filekey`，不落盘）。"""
    md5: str
    saved: pathlib.Path | None
    why: str


def _emoji_stem(ctx: _CommentCtx, md5: str) -> str:
    return hashlib.md5(f"{ctx.tid}\0emoji\0{md5}".encode()).hexdigest()


def _comment_emoji(e: moments.SnsCommentEmoji, ctx: _CommentCtx,
                   seen: dict[str, EmojiOutcome]) -> moments.SnsCommentEmoji:
    """表情：走贴纸 CDN 同一个取件函数（`media.fetch_cdn_bytes`：同一白名单、直连、跨跳复查、
    200 MB 上限、按 md5 校验明文后才返回）。`url` 是明文图地址，不需要也不发送 `aes_key`。

    **同一地址一次导出只取一次件**（含重试，即至多 `_EMOJI_ATTEMPTS` 个请求）：地址明文带
    `filekey`（SECURITY.md），同一表情出现在几条评论 / 几条动态下时此前每次都重取（含重试）。
    `seen` 按地址记下本次的结局：成功的后来者从那份产物复制一份到自己的文件名（本地读写，不联网；
    落盘名仍含帖子主键，各落一份），失败 / 拒取的直接按同样的结局计数。地址相同而 md5 不同的
    （好友可控的 XML）不复用：那份内容已按前一个 md5 校验过，与这个 md5 必然不符——计失败、不请求。
    """
    report = ctx.report
    if not ctx.with_media:
        # 不联网：只认上次导出落下的那份（纯本地探测），没有就标未下载
        saved = (existing_artifact(ctx.out_root, _CMT_EMOJI, ctx.mon, _emoji_stem(ctx, e.md5),
                                   _IMG_EXTS) if e.md5 else None)
        if saved is None:
            report.comment_media_not_downloaded += 1
            return e
        report.comment_media_downloaded += 1
        return dataclasses.replace(e, local=str(saved.relative_to(ctx.out_root)))
    if not e.url or not e.md5:
        # 没有明文地址（只剩要解密的 `encrypt_url`，解法未实测）或没有 md5（无从校验，
        # `fetch_cdn_bytes` 也必然判不符）：表情确实在，只是取不到——算失败，不猜。
        report.comment_media_failed += 1
        return e
    stem = _emoji_stem(ctx, e.md5)
    saved = existing_artifact(ctx.out_root, _CMT_EMOJI, ctx.mon, stem, _IMG_EXTS)
    prior = seen.get(e.url)
    if saved is None and prior is not None:
        saved = _reuse_emoji(prior, e, ctx, stem)
        if saved is None:
            return e
    elif saved is None:
        data, why = _fetch_emoji(e.url, e.md5)
        if data is None:
            seen[e.url] = EmojiOutcome(e.md5, None, why)
            if why == media.FETCH_REFUSED:     # 白名单外 / 畸形：一次请求都没发，「不去取」
                report.comment_media_not_downloaded += 1
            else:
                report.comment_media_failed += 1
            return e
        ext = sniff_ext(data)
        if ext not in _IMG_EXTS:
            # md5 对上了但不是图（如 wxgf 封装）：浏览器显示不了，不落盘
            seen[e.url] = EmojiOutcome(e.md5, None, media.FETCH_GARBAGE)
            report.comment_media_failed += 1
            report.comment_media_garbage += 1     # 降级说明在收尾处统一写一条
            return e
        saved = media.save_artifact(ctx.out_root, artifacts.MOMENTS_MEDIA_DIR, _CMT_EMOJI, ctx.mon, stem, ext, data)
        if saved is None:
            seen[e.url] = EmojiOutcome(e.md5, None, media.FETCH_FAILED)
            report.comment_media_failed += 1
            return e
    if prior is None or prior.saved is None:
        seen[e.url] = EmojiOutcome(e.md5, saved, media.FETCH_OK)
    report.comment_media_downloaded += 1
    return dataclasses.replace(e, local=str(saved.relative_to(ctx.out_root)))


def _reuse_emoji(prior: EmojiOutcome, e: moments.SnsCommentEmoji, ctx: _CommentCtx,
                 stem: str) -> pathlib.Path | None:
    """同一地址本次已经有过结局：照它计数，**不再请求**。成功的从那份产物复制到 `stem`；
    返回落盘路径，计不成的（失败 / 拒取 / md5 不同 / 复制失败）计数后返回 None。"""
    report = ctx.report
    if prior.why == media.FETCH_REFUSED:
        report.comment_media_not_downloaded += 1
        return None
    if prior.saved is None or prior.md5 != e.md5:
        report.comment_media_failed += 1
        if prior.why == media.FETCH_GARBAGE and prior.md5 == e.md5:
            report.comment_media_garbage += 1
        return None
    try:
        data = prior.saved.read_bytes()
    except OSError:
        report.comment_media_failed += 1
        return None
    saved = media.save_artifact(ctx.out_root, artifacts.MOMENTS_MEDIA_DIR, _CMT_EMOJI, ctx.mon,
                                stem, prior.saved.suffix.lstrip("."), data)
    if saved is None:
        report.comment_media_failed += 1
    return saved


# 表情取件的重试口径对齐 `fetch` 的默认值（3 次、间隔 2 秒、单次超时 20 秒），
# 两种评论媒体的失败率才可比。`media.fetch_cdn_bytes` 本身只取一次。同一地址一次导出只走一遍这个
# 重试循环（`_comment_emoji` 的 `seen`），所以「同一 `filekey` 每次导出至多明文出网 3 次」。
_EMOJI_ATTEMPTS, _EMOJI_SLEEP, _EMOJI_TIMEOUT = 3, 2.0, 20.0


def _fetch_emoji(url: str, md5: str) -> tuple[bytes | None, str]:
    """`media.fetch_cdn_bytes` 加一层重试。只重试 `FETCH_FAILED`（网络 / 5xx / 408 / 429 / md5 不符，
    重下可能有用）；`FETCH_REFUSED`（白名单外，发请求前就拒）、`FETCH_GONE`（重定向被拒 / 其余 4xx，
    与 `fetch` 同一口径）与 `FETCH_TOO_LARGE`（同一件重下还是这么大）是确定性结果，原样返回、
    不再外发请求。"""
    why = media.FETCH_FAILED
    for i in range(_EMOJI_ATTEMPTS):
        data, why = media.fetch_cdn_bytes(url, md5, timeout=_EMOJI_TIMEOUT)
        if data is not None or why != media.FETCH_FAILED:
            return data, why
        if i < _EMOJI_ATTEMPTS - 1:
            time.sleep(_EMOJI_SLEEP)
    return None, why


def _comment_image(m: moments.SnsMedia, ctx: _CommentCtx,
                   do_fetch: Callable[[moments.SnsMedia], bytes]) -> moments.SnsMedia:
    """图片评论：与正文图片同一路径与校验（`build_url` 判「不去取」→ `fetch` 下载解密 →
    魔数 + 收尾校验 → 原子落盘），只是落在 `comment_image` 目录。"""
    report = ctx.report
    if build_url(m) is None:
        report.comment_media_not_downloaded += 1
        return m
    raw = m.md5 or ""
    # `md5` 同正文的 `url@md5`：好友可控、语义未实测（真机与明文 md5 对不上），只作标识、
    # 不作校验；不是 32 位 hex 就退回 URL 的 md5。
    ident = raw.lower() if HEX32.match(raw) else hashlib.md5((m.url or "").encode()).hexdigest()
    stem = hashlib.md5(f"{ctx.tid}\0image\0{ident}".encode()).hexdigest()
    try:
        saved = existing_artifact(ctx.out_root, _CMT_IMAGE, ctx.mon, stem, _IMG_EXTS)
        if saved is None and not ctx.with_media:
            report.comment_media_not_downloaded += 1   # 不联网：本地没有就不取（同正文）
            return m
        if saved is None:
            data = do_fetch(m)
            ext = sniff_ext(data)
            if ext not in _IMG_EXTS:
                report.comment_media_failed += 1
                report.comment_media_garbage += 1
                return m
            if not media.image_complete(data, ext):
                report.comment_media_failed += 1      # 半截图：算失败、不落盘，下次重下
                return m
            saved = media.save_artifact(ctx.out_root, artifacts.MOMENTS_MEDIA_DIR, _CMT_IMAGE, ctx.mon, stem, ext, data)
            if saved is None:
                report.comment_media_failed += 1
                return m
    except SnsMediaError:
        report.comment_media_failed += 1
        return m
    report.comment_media_downloaded += 1
    return dataclasses.replace(m, local=str(saved.relative_to(ctx.out_root)))
