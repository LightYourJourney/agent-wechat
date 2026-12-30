"""前台（在调用方线程里跑完、不起后台任务）的写盘编排：CLI `export` / `vector-build` 的任务登记
+ 执行，以及 `purge --chat` 在索引库不在时的那一支。

与 `export_history` / `start_vector_build`（后台任务，MCP 走那条）同在用例层：在飞登记、准入键、
计数口径只在这一层写，CLI 只剩参数编组、进度打印与渲染。
"""
from __future__ import annotations

import pathlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace

from .. import destroy, errors, export, private, store, strictfs, tasks, vector
from . import _core
from . import chat as uc_chat
from ._core import Degradation, ExportPlan, to_accounts
from .retrieve import ensure_indexed_account


@dataclass(frozen=True)
class ForegroundExport:
    rows: int                                  # 本轮写入的行数
    counts: dict                               # 写完后索引总量（`store.counts`）
    degraded: tuple[Degradation, ...]          # 导出用的 reader 上记下的漂移（spec §6）
    skipped: int                               # 被排除清单挡下的行数


def export_now(plan: ExportPlan, *, progress: Callable[[int], None],
               out: export.ExportResult | None = None) -> ForegroundExport:
    """同步跑一次导出（`out` 见 `run_export_plan`）。整个写盘期间占一条 `cli_export` 在飞记录
    （kind 与后台任务的 `export` 不同，见 `tasks.claim`）：`purge` 的在飞闸门由此看得见它，
    有销毁在跑时这里拒绝入场。"""
    with tasks.claim("cli_export", account=plan.account, chat_id=plan.chat_id):
        res, degraded = uc_chat.run_export_plan(plan, progress=progress, out=out)
        with store.reading() as con:
            counts = store.counts(con)
    return ForegroundExport(rows=res.rows, counts=counts, degraded=degraded,
                            skipped=res.skipped)


def build_vectors_now(account: str | None, rebuild: bool, *,
                      progress: Callable[[int], None]) -> dict:
    """同步构建向量索引。account 省略 = **全部账号**（与其它用例相反，同 `build_vector_index`）；
    显式账号先校验索引里有没有它。占一条 `cli_vector` 在飞记录，理由同 `export_now`。"""
    account = _core.norm_text("account", account)      # 空串不是「全部账号」
    if account:
        ensure_indexed_account(account)
    else:
        store.require_index(hint="先导出聊天记录，再构建向量索引")
    with tasks.claim("cli_vector", account=account):
        return vector.build_index(accounts=to_accounts(account), rebuild=rebuild,
                                  progress=progress)


@dataclass(frozen=True)
class IndexlessChatPurge:
    """`purge --chat` 在索引库不在时（`purge --index` 之后）的判定与结果。

    活消息一条都没有，删除路线（`execute_chat`）又要以写方式开索引、会把刚删的 index.db
    连 schema 建回来，所以这一支**不删导出物**，只说清楚还剩什么、清能清的痕迹。"""
    left: tuple[pathlib.Path, ...]     # 仍在盘上的导出物（各账号的会话导出目录 / 总目录页；跨账号授权时含旧布局）
    unknown: tuple[str, ...]           # 判不出还在不在的（附原因）
    applied: bool                      # 是否 --yes
    residue: tuple[str, ...] = ()      # 清痕迹后核查仍在的（只在真的清过时有）
    # 旧布局（`media/<md5>/`，归属不明）里本会话的目录——**不在本次授权范围内**，只提示、不算阻塞
    legacy: tuple[pathlib.Path, ...] = ()
    # 真的清过时是这一次记下的销毁时刻（写完重读），否则（预览、被导出物挡住）是上一次的；None = 没有
    destroyed_at: int | None = None
    no_home: bool = False              # 数据目录还没建过：没有地方记销毁时刻，`--yes` 也不建立排除

    @property
    def blocked(self) -> bool:
        """--yes 却删不了：导出物还在（或判不出来）。退 0 就是对着原封不动的明文报成功。"""
        return self.applied and bool(self.left or self.unknown)

    @property
    def ok(self) -> bool:
        return not self.blocked and not self.residue


def purge_chat_without_index(targets: Iterable[dict], *, apply: bool,
                             cross_account: bool = False) -> IndexlessChatPurge:
    """判据与 `purge` 同一份（`chat_export_dir` / `index_page_listing` 与 `destroy.name_there`）：
    不跟随符号链接、不把 EACCES 吞成「不在」，入口不另写一套存活判据。

    只看**被选账号**（`targets` 的账号）的导出物；旧布局目录（归属不明）仅 `cross_account`
    （= `--all-accounts`）才算在内，否则放进 `legacy` 提示。

    `apply` 且导出物都不在时，记下销毁时刻（此后那之前的消息不再导入），清掉任务注册表与翻页
    提示缓存里指名该会话的条目（USAGE「按会话销毁」承诺的两处痕迹；都不开索引，过与有索引时
    同一道在飞任务闸门），再按 `verify_chat` 的口径重读一遍：`forget_chat_traces` 失败不抛，
    不核查就等于对着残留报成功。"""
    from .. import purge      # 惰性：只有这一支要它，别让每个 usecases 使用者都载入销毁模块
    purge._check_home_is_sane(private.HOME_DIR)      # 与有索引时同一道闸：数据目录不对，预览也拒绝
    targets = list(targets)
    chat_ids = [t["chat_id"] for t in targets]
    accounts = {t["account"] for t in targets}
    left: list[pathlib.Path] = []
    unknown: list[str] = []
    try:
        purge.check_export_root()
    except errors.PurgeRefused as exc:
        unknown.append(errors.to_text(exc))
    else:
        for t in targets:
            d = purge.chat_export_dir(t["account"], t["chat_id"])
            try:
                purge.refuse_broken_link(d.parent, "账号的导出目录")
                if destroy.name_there(d):
                    left.append(d)
            except errors.PurgeRefused as exc:
                unknown.append(errors.to_text(exc))
            except OSError as exc:
                unknown.append(f"{d}（{exc}）")
    # 总目录页（`media/<账号目录>/index.html`）里该会话那一行也是导出物：会话 id 与条数还在上面
    try:
        for account in dict.fromkeys(t["account"] for t in targets):
            page = purge.index_page_listing(
                account, (t["chat_id"] for t in targets if t["account"] == account))
            if page is not None:
                left.append(page)
        legacy = list(purge.legacy_export_dirs(chat_ids))
        legacy_page = purge.legacy_index_page_listing(chat_ids)
        if legacy_page is not None:
            legacy.append(legacy_page)
    except errors.PurgeRefused as exc:
        unknown.append(errors.to_text(exc))
        legacy = []
    if cross_account:
        left += legacy
        legacy = []
        # `--all-accounts`：已不在微信目录、索引里也没有行的账号，其导出目录只能从磁盘上找到
        try:
            left += purge.unlisted_namespace_dirs(
                chat_ids, (purge.chat_export_dir(t["account"], t["chat_id"]) for t in targets))
        except errors.PurgeRefused as exc:
            unknown.append(errors.to_text(exc))
        except OSError as exc:
            unknown.append(f"导出目录根（{exc}）")
    res = IndexlessChatPurge(left=tuple(dict.fromkeys(left)),
                             unknown=tuple(dict.fromkeys(unknown)), applied=apply,
                             legacy=tuple(legacy), no_home=not strictfs.is_dir(private.HOME_DIR))
    if apply and not res.blocked:
        purge.destroy_chat_without_index(targets)
        res = replace(res, residue=tuple(purge.chat_trace_residue(chat_ids, accounts)))
    return replace(res, destroyed_at=purge.chat_destroyed_at(targets))
