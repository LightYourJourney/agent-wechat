"""朋友圈导出用例。"""
from __future__ import annotations

import dataclasses
import os
import pathlib
import time
from typing import TYPE_CHECKING

from .. import artifacts, errors, private, strictfs
from ..scope import ReadScope
from . import _core
from ._core import NeedConfirm, in_flight, validate_months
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
                   scope: ReadScope | None = None,
                   ) -> "MomentsExportResult | NeedConfirm":
    """朋友圈导出用例：解析 →（可选）下载解密 → 渲染 HTML。

    `with_media=False`（默认）时**全程零网络**——这是零网络红线上本次新增的例外开关，
    默认必须关闭。`fetch` 仅作测试注入，生产调用方不传。

    `out_dir` 落在微信容器目录之内时**拒绝**（C-11）——在任何读取之前叫停。
    """
    contact = _core.norm_text("contact", contact)
    validate_months(months)           # 先于任何落盘（`ensure_home_dirs` 会建目录）
    if out_dir:
        private.refuse_container_out(out_dir)
    # F1 的同族入口（review-T9 复验条件 3）：默认产物根在 HOME 下（`HOME_DIR/moments`），
    # 而本入口此前不过任何闸——相对 AGENT_WECHAT_HOME 下会经 `private.ensure_tree` 在 CWD 里
    # 建出整棵树（EA-003 的后果换了个入口）。同 `store.connect` / `keys.save_cached_hex` 的立场。
    private.ensure_home_dirs()
    from .. import moments, moments_html, sns_media
    ctx = _core.ChatContext(account, fresh=True, scope=scope)
    author = ctx.resolve_optional(contact)
    if isinstance(author, NeedConfirm):
        return author
    cap = _core.clamp_limit(limit)          # 不再硬卡 2000
    do_fetch = fetch if fetch is not None else sns_media.fetch

    base_root = private.ensure_tree(
        _resolve_out(out_dir) if out_dir else moments.export_root())
    # 账号根：页面与媒体都在 `{朋友圈根}/{ns}` 之下（ADR-0004），另一个账号的朋友圈页不会被覆盖
    out_root = artifacts.ensure_account_root(base_root, ctx.account)
    # 在取件之前拒绝：别下载完几百 MB 再说这一页写不得
    artifacts.refuse_other_page(artifacts.index_page_in(out_root), artifacts.MOMENTS_TITLE)
    report = moments.MomentsReport()
    if note := artifacts.legacy_moments_notice(base_root, ctx.account):
        report.degraded.append(note)
    emoji_seen: dict[str, sns_media.EmojiOutcome] = {}   # 本次导出里各表情地址的取件结果（见 `sns_media`）
    kept: list[moments.SnsPost] = []
    hidden: set[str] = set()                # 被读取范围滤掉的动态
    lo: int | None = None
    hi: int | None = None
    for p in moments.iter_posts(ctx.account, chat_filter=author, months=months,
                                report=report):
        if not ctx.scope.allows(p.username):
            hidden.add(p.tid)
            continue
        if ctx.scope.entries:
            p = _drop_denied_comments(p, ctx.scope)
        if len(kept) >= cap:
            report.truncated = True
            report.remaining += 1
            continue                  # 只计数：**不得**再调 resolve_post_media（它会联网）
        lo = p.create_time if lo is None else min(lo, p.create_time)
        hi = p.create_time if hi is None else max(hi, p.create_time)
        report.comments += sum(1 for c in p.comments if c.kind == moments.CMT_COMMENT)
        report.likes += sum(1 for c in p.comments if c.kind == moments.CMT_LIKE)
        kept.append(sns_media.resolve_comment_media(
            sns_media.resolve_post_media(p, out_root, report, with_media, do_fetch),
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
    index = artifacts.index_page_in(out_root)
    try:
        kept_note = _write_page(index, doc, {p.tid for p in kept} | hidden)
    except OSError as exc:
        raise errors.MediaOutputError(
            f"写产物失败：{index}", hint=f"{exc}；检查磁盘空间与目录权限后重跑") from exc
    try:
        # 文件级 0600 收尾尽力而为：目录树已由 ensure_tree 强制 0700/校验属主，这里不改
        # 目录；单文件 chmod 失败不该把「全部媒体都已下载完」的导出作废。
        index.chmod(0o600)
    except OSError:
        pass
    if kept_note:                   # 渲染之后才记：这句是说给这一次运行的，不进页面
        report.degraded.append(kept_note)
    return MomentsExportResult(out_dir=str(out_root), report=report)


def _write_page(index: pathlib.Path, doc: str, new_ids: set[str]) -> str | None:
    """写新页；新页缺旧页的动态时先把旧页改名留下，返回要告诉用户的一句话。新页没写成就把旧页改回来。"""
    kept = _old_page_to_keep(index, new_ids)
    if kept is not None:
        index.rename(kept[0])
    try:
        private.atomic_write(index, doc.encode("utf-8"))   # 并发/中断不留半截页
    except BaseException:
        if kept is not None:
            kept[0].rename(index)
        raise
    return kept[1] if kept is not None else None


def _old_page_to_keep(index: pathlib.Path, new_ids: set[str]) -> tuple[pathlib.Path, str] | None:
    """新页缺旧页的动态时，旧页要改成的名字（`index-<旧页写成的时间>.html`）与要告诉用户的一句话。

    页面每次整页重写，而微信本地只缓存一段朋友圈：换个筛选条件重导，上一页里的旧动态可能再也
    导不回来。已经在别的留下的页里的不算缺，不然窗口每滚动一次就多一页。旧页读不了、或是没带
    动态主键的旧版本页面，比不出缺了什么，也留下。

    `new_ids` 要连同被读取范围滤掉的那些：它们源里还在，为它们留下的旧页里正是被拒者的动态。
    """
    if not strictfs.exists(index):
        return None
    old_ids = _post_ids(index)
    lost: set[str] = set()
    if old_ids is not None:
        lost = old_ids - new_ids
        for page in index.parent.glob(f"{index.stem}-*{index.suffix}") if lost else ():
            lost -= _post_ids(page) or set()
        if not lost:
            return None
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(index.stat().st_mtime))
    target = index.with_stem(f"{index.stem}-{stamp}")
    n = 1
    while os.path.lexists(target):
        n += 1
        target = index.with_stem(f"{index.stem}-{stamp}-{n}")
    what = f"有 {len(lost)} 条动态这次没有" if lost else "比不出这次少了哪些动态"
    return target, f"上一次的页面{what}，已改名留在同一目录：{target.name}"


def _post_ids(page: pathlib.Path) -> set[str] | None:
    from .. import moments_html
    try:
        return moments_html.post_ids(page.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _drop_denied_comments(p: "moments.SnsPost", scope: ReadScope) -> "moments.SnsPost":
    """去掉被拒者的评论与点赞（连同其表情 / 图片评论——在取件之前去掉，被拒者的东西一件都不联网）。

    「A 回复 X」里 X 被拒：回复本身是 A 的，留下；但把 `ref_nickname` 清空，走解析层「被回复者
    昵称查不到」的同一条渲染路径（只显示「A：…」）。不换成占位符：「回复 [已屏蔽]」本身就泄露了
    「这里有个被拒的人参与过」。判据与作者过滤同一个（`ReadScope.allows`）。
    """
    kept = tuple(
        c if scope.allows(c.ref_username)
        else dataclasses.replace(c, ref_nickname=None, ref_username=None)
        for c in p.comments if scope.allows(c.username))
    return p if kept == p.comments else dataclasses.replace(p, comments=kept)

