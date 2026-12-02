"""朋友圈导出用例。"""
from __future__ import annotations

import dataclasses
import hashlib
import pathlib
import re
import time
from typing import TYPE_CHECKING

from .. import errors, media, paths
from ._core import NeedConfirm, in_flight, pkg_clamp_limit, pkg_context, validate_months
from .media import _resolve_out

if TYPE_CHECKING:
    from collections.abc import Callable

    from .. import moments

@dataclasses.dataclass
class MomentsExportResult:
    """moments_export 的成功返回（CLI 与 MCP 共用）。out_dir 由本用例赋值，入口不重算。"""
    out_dir: str
    report: "moments.MomentsReport"


@in_flight("moments_export")
def moments_export(contact: str | None = None, *, months: list[str] | None = None,
                   with_media: bool = False, limit: int = 500, out_dir: str | None = None,
                   account: str | None = None,
                   fetch: Callable[[moments.SnsMedia], bytes] | None = None,
                   deny: frozenset[str] = frozenset(),
                   ) -> "MomentsExportResult | NeedConfirm":
    """朋友圈导出用例：解析 →（可选）下载解密 → 渲染 HTML。

    `with_media=False`（默认）时**全程零网络**——这是零网络红线上本次新增的例外开关，
    默认必须关闭。`fetch` 仅作测试注入，生产调用方不传。

    `out_dir` 落在微信容器目录之内时**拒绝**（C-11）——在任何读取之前叫停。
    """
    if out_dir:
        paths.refuse_container_out(out_dir)
    # F1 的同族入口（review-T9 复验条件 3）：默认产物根在 HOME 下（`HOME_DIR/moments`），
    # 而本入口此前不过任何闸——相对 AGENT_WECHAT_HOME 下会经 `media.ensure_tree` 在 CWD 里
    # 建出整棵树（EA-003 的后果换了个入口）。同 `store.connect` / `keys.save_cached_hex` 的立场。
    paths.ensure_home_dirs()
    from .. import messages, moments, moments_html, retrieval, sns_media
    ctx = pkg_context(account)
    author = ctx.resolve_optional(contact)
    if isinstance(author, NeedConfirm):
        return author
    retrieval.ensure_allowed(author, deny)
    denied_md5 = {messages.chat_md5(c) for c in deny}
    validate_months(months)
    cap = pkg_clamp_limit(limit)          # 不再硬卡 2000
    do_fetch = fetch if fetch is not None else sns_media.fetch

    out_root = media.ensure_tree(
        _resolve_out(out_dir) if out_dir else moments.export_root())
    report = moments.MomentsReport()
    emoji_seen: dict[str, _EmojiOutcome] = {}     # 本次导出里各表情地址的取件结果（见 `_comment_emoji`）
    kept: list[moments.SnsPost] = []
    lo: int | None = None
    hi: int | None = None
    for p in moments.iter_posts(ctx.account, chat_filter=author, months=months,
                                report=report):
        if denied_md5 and p.username and messages.chat_md5(p.username) in denied_md5:
            continue
        if len(kept) >= cap:
            report.truncated = True
            report.remaining += 1
            continue                  # 只计数：**不得**再调 _resolve_media（它会联网）
        lo = p.create_time if lo is None else min(lo, p.create_time)
        hi = p.create_time if hi is None else max(hi, p.create_time)
        report.comments += sum(1 for c in p.comments if c.kind == moments.CMT_COMMENT)
        report.likes += sum(1 for c in p.comments if c.kind == moments.CMT_LIKE)
        kept.append(_resolve_comment_media(
            _resolve_media(p, out_root, report, with_media, do_fetch),
            out_root, report, with_media, do_fetch, emoji_seen))
    # 解析失败此前是**无声**的：`parse_post` 返回 None、`iter_posts` 直接 continue，既没有
    # 计数也没有说明。最坏情况下微信改了 XML 形状 → 每条动态都被丢掉 → 退出码 0、信封
    # `{"posts": 0, "degraded": []}`、HTML 写着「没有匹配的动态」，与「这个账号没有朋友圈」
    # **完全无法区分**。故这里补一条带条数的降级说明（CLI 走 stderr、MCP 走 degraded、
    # 产物页首的降级区也读它），并把同类问题合并成一条（50 条失败写 50 行同样的话是噪音）。
    if report.failed:
        report.degraded.append(f"{report.failed} 条动态解析失败（XML 结构不符，已跳过）")
    if report.media_garbage:
        report.degraded.append(
            f"{report.media_garbage} 条媒体解密后不是已知图片格式（未落盘）")
    if report.comment_media_garbage:
        report.degraded.append(
            f"{report.comment_media_garbage} 件评论表情/图片下载后不是已知图片格式（未落盘）")
    report.posts = len(kept)
    report.window = (lo, hi) if lo is not None and hi is not None else None
    report.out_dir = str(out_root)

    doc = moments_html.render(kept, report)
    index = out_root / "index.html"
    try:
        paths.atomic_write(index, doc.encode("utf-8"))   # 并发/中断不留半截页
    except OSError as exc:
        raise errors.MediaOutputError(f"写产物失败：{index}") from exc
    try:
        # 尽力而为（同 media._chmod_quiet / _save 的立场）：权限没收紧只是这一级没收紧，
        # 不该让「全部媒体都已下载完」之后的一次 chmod 失败把整次导出作废。
        index.chmod(0o600)
    except OSError:
        pass
    return MomentsExportResult(out_dir=str(out_root), report=report)


# `url@md5` 是**未经消毒的 XML 属性**（好友发的动态就能携带它），而它会被直接当作产物文件名。
# `media._dest` 只做 `d / f"{stem}.{ext}"`，不做任何消毒——`md5="../../../../x"` 会把明文写出
# 产物根之外，`md5="/tmp/x"` 更会因 pathlib 丢弃左操作数而直接落在绝对路径上（已实测复现；
# 后者还会让 `relative_to` 抛 ValueError 穿透 core 层）。故走白名单：只有 32 位 hex 才认
# （真实数据 4899/5076 命中），其余一律回落到 URL 的 md5。
_HEX32 = re.compile(r"^[0-9a-fA-F]{32}\Z")


def _resolve_media(p: "moments.SnsPost", out_root: pathlib.Path,
                   report: "moments.MomentsReport", with_media: bool,
                   do_fetch: Callable[[moments.SnsMedia], bytes]) -> "moments.SnsPost":
    """逐条媒体决定「下载并落盘」还是「标注未下载」。单条失败只计数，不外抛。"""
    from .. import moments, sns_media
    out = []
    for m in p.media:
        if not with_media:
            report.media_not_downloaded += 1
            out.append(m)
            continue
        if sns_media.build_url(m) is None:
            # `build_url` 返回 None == 「本项目不去取」：无 url、kind 不在白名单内，
            # 或**宿主不在 CDN 白名单**。**理由不是「无 token」**——本期之后无 token
            # 只意味着 `AUTH_READY`（URL 已完整，照样可下）；实况照片落在这里是因为
            # `live_url` 不进下载路径。
            report.media_not_downloaded += 1
            out.append(m)
            continue
        try:
            raw = m.md5 or ""
            legacy = (raw if _HEX32.match(raw)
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
            saved = (_existing_artifact(out_root, m.kind, mon, stem)
                     or _existing_artifact(out_root, m.kind, mon, legacy,
                                           not_before=p.create_time))
            if saved is None:
                data = do_fetch(m)
                ext = _sniff_ext(data)
                if ext is None:
                    report.media_failed += 1
                    report.media_garbage += 1          # 降级说明在收尾处统一写一条
                    out.append(m)
                    continue
                if not media._image_complete(data, ext):
                    # 半截 JPEG/PNG（连接中途断开、CDN 给了不完整的体）魔数照样对：落盘后会被
                    # 上面的「已有产物」永久复用。算失败、不落盘，下次重下。视频不在此校验。
                    report.media_failed += 1
                    out.append(m)
                    continue
                saved = media.save_artifact(out_root, "media", m.kind, mon, stem, ext, data)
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
                cover = (_existing_artifact(out_root, m.kind, mon, f"{stem}_thumb", ("jpg",))
                         or _existing_artifact(out_root, m.kind, mon, f"{legacy}_thumb", ("jpg",),
                                               not_before=p.create_time))
                if cover is not None:
                    thumb_local = str(cover.relative_to(out_root))
                elif sns_media.build_url(tcover) is not None:
                    try:
                        cdata = do_fetch(tcover)
                        cext = _sniff_ext(cdata)
                        # 扩展名固定 jpg：`media._out_candidates("video", base)` 只声明了
                        # `_thumb.jpg`，判成 png/webp 会与声明不符（将来接 skip 探测时探不到）。
                        if cext != "jpg":
                            report.media_failed += 1
                            if cext is None:
                                report.media_garbage += 1
                        elif not media._image_complete(cdata, cext):
                            report.media_failed += 1           # 半截封面：同本体，不落盘
                        else:
                            csaved = media.save_artifact(out_root, "media", m.kind, mon,
                                                 f"{stem}_thumb", cext, cdata)
                            if csaved is None:
                                report.media_failed += 1
                            else:
                                thumb_local = str(csaved.relative_to(out_root))
                    except sns_media.SnsMediaError:
                        report.media_failed += 1
            out.append(dataclasses.replace(m, local=str(saved.relative_to(out_root)),
                                           thumb_local=thumb_local))
        except sns_media.SnsMediaError:
            report.media_failed += 1
            out.append(m)
    return dataclasses.replace(p, media=tuple(out))


# 评论媒体的落盘目录：`media/` 下与正文的 `image`/`video` 并列，各自一棵月份树。
_CMT_EMOJI, _CMT_IMAGE = "comment_emoji", "comment_image"
_IMG_EXTS = ("jpg", "png", "gif", "webp")        # `_sniff_ext` 去掉 mp4：评论里只认图


def _resolve_comment_media(p: "moments.SnsPost", out_root: pathlib.Path,
                           report: "moments.MomentsReport", with_media: bool,
                           do_fetch: Callable[[moments.SnsMedia], bytes],
                           emoji_seen: "dict[str, _EmojiOutcome]") -> "moments.SnsPost":
    """评论里的表情与图片：逐件「下载并落盘」或「标注未下载」，计进 `comment_media_*` 三桶
    （口径同正文媒体）。单件失败只计数、不外抛；没下到的由渲染层回落成占位。

    落盘名 = md5(帖子 tid + 种类 + 内容标识)：tid 来自 SnsTimeLine 主键、好友改不了，混进去
    防止两条动态的同名附件互相认领（理由同 `_resolve_media`）。月份取**动态**的发布时间——
    评论时间可能缺省成 0，而它只决定目录、不影响内容。
    """
    if not any(c.emojis or c.images for c in p.comments):
        return p
    mon = media.month_of(p.create_time)
    out = []
    for c in p.comments:
        if c.emojis or c.images:
            c = dataclasses.replace(
                c,
                emojis=tuple(_comment_emoji(e, p.tid, out_root, mon, report, with_media,
                                            emoji_seen) for e in c.emojis),
                images=tuple(_comment_image(m, p.tid, out_root, mon, report, with_media,
                                            do_fetch) for m in c.images))
        out.append(c)
    return dataclasses.replace(p, comments=tuple(out))


@dataclasses.dataclass(frozen=True)
class _EmojiOutcome:
    """一个表情地址在本次导出里的结局。`why`：`ok`（`saved` 是落盘的产物）/ `refused` / `garbage` /
    `failed`。只在内存里、随本次导出结束（地址里有 `filekey`，不落盘）。"""
    md5: str
    saved: pathlib.Path | None
    why: str


def _comment_emoji(e: "moments.SnsCommentEmoji", tid: str, out_root: pathlib.Path, mon: str,
                   report: "moments.MomentsReport", with_media: bool,
                   seen: "dict[str, _EmojiOutcome]") -> "moments.SnsCommentEmoji":
    """表情：走贴纸 CDN 同一个取件函数（`media._fetch_cdn_bytes`：同一白名单、直连、跨跳复查、
    200 MB 上限、按 md5 校验明文后才返回）。`url` 是明文图地址，不需要也不发送 `aes_key`。

    **同一地址一次导出只取一次件**（含重试，即至多 `_EMOJI_ATTEMPTS` 个请求）：地址明文带
    `filekey`（SECURITY.md），同一表情出现在几条评论 / 几条动态下时此前每次都重取（含重试）。
    `seen` 按地址记下本次的结局：成功的后来者从那份产物复制一份到自己的文件名（本地读写，不联网；
    落盘名仍含帖子主键，各落一份），失败 / 拒取的直接按同样的结局计数。地址相同而 md5 不同的
    （好友可控的 XML）不复用：那份内容已按前一个 md5 校验过，与这个 md5 必然不符——计失败、不请求。
    """
    if not with_media:
        report.comment_media_not_downloaded += 1
        return e
    if not e.url or not e.md5:
        # 没有明文地址（只剩要解密的 `encrypt_url`，解法未实测）或没有 md5（无从校验，
        # `_fetch_cdn_bytes` 也必然判不符）：表情确实在，只是取不到——算失败，不猜。
        report.comment_media_failed += 1
        return e
    stem = hashlib.md5(f"{tid}\0emoji\0{e.md5}".encode()).hexdigest()
    saved = _existing_artifact(out_root, _CMT_EMOJI, mon, stem, _IMG_EXTS)
    prior = seen.get(e.url)
    if saved is None and prior is not None:
        saved = _reuse_emoji(prior, e, out_root, mon, stem, report)
        if saved is None:
            return e
    elif saved is None:
        data, why = _fetch_emoji(e.url, e.md5)
        if data is None:
            seen[e.url] = _EmojiOutcome(e.md5, None, why)
            if why == "refused":          # 白名单外 / 畸形：一次请求都没发，「不去取」
                report.comment_media_not_downloaded += 1
            else:
                report.comment_media_failed += 1
            return e
        ext = _sniff_ext(data)
        if ext not in _IMG_EXTS:
            # md5 对上了但不是图（如 wxgf 封装）：浏览器显示不了，不落盘
            seen[e.url] = _EmojiOutcome(e.md5, None, "garbage")
            report.comment_media_failed += 1
            report.comment_media_garbage += 1     # 降级说明在收尾处统一写一条
            return e
        saved = media.save_artifact(out_root, "media", _CMT_EMOJI, mon, stem, ext, data)
        if saved is None:
            seen[e.url] = _EmojiOutcome(e.md5, None, "failed")
            report.comment_media_failed += 1
            return e
    if prior is None or prior.saved is None:
        seen[e.url] = _EmojiOutcome(e.md5, saved, "ok")
    report.comment_media_downloaded += 1
    return dataclasses.replace(e, local=str(saved.relative_to(out_root)))


def _reuse_emoji(prior: _EmojiOutcome, e: "moments.SnsCommentEmoji", out_root: pathlib.Path,
                 mon: str, stem: str, report: "moments.MomentsReport") -> pathlib.Path | None:
    """同一地址本次已经有过结局：照它计数，**不再请求**。成功的从那份产物复制到 `stem`；
    返回落盘路径，计不成的（失败 / 拒取 / md5 不同 / 复制失败）计数后返回 None。"""
    if prior.why == "refused":
        report.comment_media_not_downloaded += 1
        return None
    if prior.saved is None or prior.md5 != e.md5:
        report.comment_media_failed += 1
        if prior.why == "garbage" and prior.md5 == e.md5:
            report.comment_media_garbage += 1
        return None
    try:
        data = prior.saved.read_bytes()
    except OSError:
        report.comment_media_failed += 1
        return None
    saved = media.save_artifact(out_root, "media", _CMT_EMOJI, mon, stem,
                                prior.saved.suffix.lstrip("."), data)
    if saved is None:
        report.comment_media_failed += 1
    return saved


# 表情取件的重试口径对齐 `sns_media.fetch` 的默认值（3 次、间隔 2 秒、单次超时 20 秒），
# 两种评论媒体的失败率才可比。`_fetch_cdn_bytes` 本身只取一次。同一地址一次导出只走一遍这个
# 重试循环（`_comment_emoji` 的 `seen`），所以「同一 `filekey` 每次导出至多明文出网 3 次」。
_EMOJI_ATTEMPTS, _EMOJI_SLEEP, _EMOJI_TIMEOUT = 3, 2.0, 20.0


def _fetch_emoji(url: str, md5: str) -> tuple[bytes | None, str]:
    """`media._fetch_cdn_bytes` 加一层重试。只重试 `failed`（网络 / 状态码 / md5 不符，重下
    可能有用）；`refused`（白名单外，发请求前就拒）与 `too_large`（同一件重下还是这么大）是
    确定性结果，原样返回、不再外发请求。"""
    why = "failed"
    for i in range(_EMOJI_ATTEMPTS):
        data, why = media._fetch_cdn_bytes(url, md5, timeout=_EMOJI_TIMEOUT)
        if data is not None or why != "failed":
            return data, why
        if i < _EMOJI_ATTEMPTS - 1:
            time.sleep(_EMOJI_SLEEP)
    return None, why


def _comment_image(m: "moments.SnsMedia", tid: str, out_root: pathlib.Path, mon: str,
                   report: "moments.MomentsReport", with_media: bool,
                   do_fetch: Callable[[moments.SnsMedia], bytes]) -> "moments.SnsMedia":
    """图片评论：与正文图片同一路径与校验（`build_url` 判「不去取」→ `fetch` 下载解密 →
    魔数 + 收尾校验 → 原子落盘），只是落在 `comment_image` 目录。"""
    from .. import sns_media
    if not with_media or sns_media.build_url(m) is None:
        report.comment_media_not_downloaded += 1
        return m
    raw = m.md5 or ""
    # `md5` 同正文的 `url@md5`：好友可控、语义未实测（真机与明文 md5 对不上），只作标识、
    # 不作校验；不是 32 位 hex 就退回 URL 的 md5。
    ident = raw.lower() if _HEX32.match(raw) else hashlib.md5((m.url or "").encode()).hexdigest()
    stem = hashlib.md5(f"{tid}\0image\0{ident}".encode()).hexdigest()
    try:
        saved = _existing_artifact(out_root, _CMT_IMAGE, mon, stem, _IMG_EXTS)
        if saved is None:
            data = do_fetch(m)
            ext = _sniff_ext(data)
            if ext not in _IMG_EXTS:
                report.comment_media_failed += 1
                report.comment_media_garbage += 1
                return m
            if not media._image_complete(data, ext):
                report.comment_media_failed += 1      # 半截图：算失败、不落盘，下次重下
                return m
            saved = media.save_artifact(out_root, "media", _CMT_IMAGE, mon, stem, ext, data)
            if saved is None:
                report.comment_media_failed += 1
                return m
    except sns_media.SnsMediaError:
        report.comment_media_failed += 1
        return m
    report.comment_media_downloaded += 1
    return dataclasses.replace(m, local=str(saved.relative_to(out_root)))


def _existing_artifact(out_root: pathlib.Path, kind: str, mon: str, stem: str,
                       exts: tuple[str, ...] = ("jpg", "png", "gif", "webp", "mp4"),
                       *, not_before: int | None = None) -> pathlib.Path | None:
    """上次导出落下的产物（扩展名由当时下到的内容决定，故逐个探测 `_sniff_ext` 的全部取值）。

    路径经 `media._out_path` 拼（与 `save_artifact` 同源）；空文件不算已有。
    `not_before`（unix 秒）：给了时只认 `st_mtime` 不早于它的文件（两者都是 epoch 秒，与时区无关）。
    """
    for ext in exts:
        p = media._out_path(out_root, "media", kind, mon, stem, ext)
        try:
            st = p.stat() if p.is_file() else None
            if st is not None and st.st_size > 0 and (
                    not_before is None or st.st_mtime >= not_before):
                return p
        except OSError:
            continue
    return None


def _sniff_ext(data: bytes) -> str | None:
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
