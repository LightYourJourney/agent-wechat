"""前台（在调用方线程里跑完、不起后台任务）的写盘编排：CLI `export` / `vector-build` 的任务登记
+ 执行，以及 `purge --chat` 在索引库不在时的那一支。

与 `export_history` / `start_vector_build`（后台任务，MCP 走那条）同在用例层：在飞登记、准入键、
计数口径只在这一层写，CLI 只剩参数编组、进度打印与渲染。
"""
from __future__ import annotations

import pathlib
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from .. import errors, export, reader, store, tasks, vector
from . import _core
from ._core import Degradation, ExportPlan, to_accounts
from .retrieve import ensure_indexed_account, settle_sync_state


@dataclass(frozen=True)
class ForegroundExport:
    rows: int                                  # 本轮写入的行数
    counts: dict                               # 写完后索引总量（`store.counts`）
    degraded: tuple[Degradation, ...]          # 导出用的 reader 上记下的漂移（spec §6）


def export_now(plan: ExportPlan, *, progress: Callable[[int], None],
               on_skipped: Callable[[int], None]) -> ForegroundExport:
    """同步跑一次导出。整个写盘期间占一条 `cli_export` 在飞记录（kind 与后台任务的 `export`
    不同，见 `tasks.claim`）：`purge` 的在飞闸门由此看得见它，有销毁在跑时这里拒绝入场。"""
    degraded: list[Degradation] = []
    used: list[reader.MessageReader] = []

    def note_reader(r: reader.MessageReader) -> None:
        used.append(r)
        degraded.extend(_core.collect_degradations(r))
    with tasks.claim("cli_export", account=plan.account, chat_id=plan.chat_id):
        n = export.run_export(plan.account, chat_id=plan.chat_id, full=plan.full,
                              progress=progress, on_reader=note_reader,
                              on_skipped=on_skipped)
        settle_sync_state(plan.account, chat_id=plan.chat_id,
                          skipped_shards=_core.skipped_shards(used))
        with store.open() as con:
            try:
                counts = store.counts(con)
            except (sqlite3.Error, OSError) as exc:
                raise store.index_unavailable(exc) from exc
    return ForegroundExport(rows=n, counts=counts, degraded=tuple(degraded))


def build_vectors_now(account: str | None, rebuild: bool, *,
                      progress: Callable[[int], None]) -> dict:
    """同步构建向量索引。account 省略 = **全部账号**（与其它用例相反，同 `build_vector_index`）；
    显式账号先校验索引里有没有它。占一条 `cli_vector` 在飞记录，理由同 `export_now`。"""
    account = _core.norm_text("account", account)      # 空串不是「全部账号」
    if account:
        ensure_indexed_account(account)
    elif not store.DB_PATH.exists():
        raise errors.IndexMissing("本地索引还不存在", hint="先导出聊天记录，再构建向量索引")
    with tasks.claim("cli_vector", account=account):
        return vector.build_index(accounts=to_accounts(account), rebuild=rebuild,
                                  progress=progress)


@dataclass(frozen=True)
class IndexlessChatPurge:
    """`purge --chat` 在索引库不在时（`purge --index` 之后）的判定与结果。

    活消息一条都没有，删除路线（`plan_chat` / `execute_chat`）又要开索引、会把刚删的 index.db
    连 schema 建回来，所以这一支**不删导出物**，只说清楚还剩什么、清能清的痕迹。"""
    left: tuple[pathlib.Path, ...]     # 仍在盘上的导出物（各账号的会话导出目录 / 总目录页；跨账号授权时含旧布局）
    unknown: tuple[str, ...]           # 判不出还在不在的（附原因）
    applied: bool                      # 是否 --yes
    residue: tuple[str, ...] = ()      # 清痕迹后核查仍在的（只在真的清过时有）
    # 旧布局（`media/<md5>/`，归属不明）里本会话的目录——**不在本次授权范围内**，只提示、不算阻塞
    legacy: tuple[pathlib.Path, ...] = ()

    @property
    def blocked(self) -> bool:
        """--yes 却删不了：导出物还在（或判不出来）。退 0 就是对着原封不动的明文报成功。"""
        return self.applied and bool(self.left or self.unknown)

    @property
    def ok(self) -> bool:
        return not self.blocked and not self.residue


def purge_chat_without_index(targets: Iterable[dict], *, apply: bool,
                             include_legacy: bool = False) -> IndexlessChatPurge:
    """判据全走 purge 的那一份（`chat_export_dir` / `name_there` / `index_page_listing`）：
    不跟随符号链接、不把 EACCES 吞成「不在」，入口不另写一套存活判据。

    只看**被选账号**（`targets` 的账号）的导出物；旧布局目录（归属不明）仅 `include_legacy`
    （= `--all-accounts`）才算在内，否则放进 `legacy` 提示。

    `apply` 且导出物都不在时，清掉任务注册表与翻页提示缓存里指名该会话的条目（USAGE「按会话
    销毁」承诺的两处痕迹；都不开索引，过与有索引时同一道在飞任务闸门），再按 `verify_chat`
    的口径重读一遍：`forget_chat_traces` 失败不抛，不核查就等于对着残留报成功。"""
    from .. import purge      # 惰性：只有这一支要它，别让每个 usecases 使用者都载入销毁模块
    targets = list(targets)
    chat_ids = [t["chat_id"] for t in targets]
    accounts = {t["account"] for t in targets}
    left: list[pathlib.Path] = []
    unknown: list[str] = []
    for t in targets:
        d = purge.chat_export_dir(t["account"], t["chat_id"])
        try:
            if purge.name_there(d):
                left.append(d)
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
        unknown.append(str(exc))
        legacy = []
    if include_legacy:
        left += legacy
        legacy = []
        # `--all-accounts`：已不在微信目录、索引里也没有行的账号，其导出目录只能从磁盘上找到
        try:
            left += purge.unlisted_namespace_dirs(
                chat_ids, (purge.chat_export_dir(t["account"], t["chat_id"]) for t in targets))
        except OSError as exc:
            unknown.append(f"导出目录根（{exc}）")
    res = IndexlessChatPurge(left=tuple(dict.fromkeys(left)),
                             unknown=tuple(dict.fromkeys(unknown)), applied=apply,
                             legacy=tuple(legacy))
    if not apply or res.blocked:
        return res
    purge.forget_chat_traces_gated(chat_ids, accounts)
    return IndexlessChatPurge(left=res.left, unknown=res.unknown, applied=True,
                              residue=tuple(purge.chat_trace_residue(chat_ids, accounts)),
                              legacy=res.legacy)
