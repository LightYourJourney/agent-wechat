"""销毁与回填用例：按会话销毁目标、媒体引用/部件/位置名片的回填。"""
from __future__ import annotations

import contextlib
import sqlite3

from typing import TYPE_CHECKING

from .. import (appmsg, artifacts, chat_copies, errors, exclusions, media, messages, migrations,
                private, store, vector)
from ..scope import UNRESTRICTED
from . import _core
from ._core import NeedConfirm, in_flight

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from ._core import ChatContext, Degradation
from .media import _decode_extra


@contextlib.contextmanager
def _open_rebuild_index() -> Iterator[sqlite3.Connection]:
    """appmsg 回填的索引连接：事务体内裸 sqlite/OSError 统一翻成 IndexUnavailable（core 契约）。"""
    try:
        with store.open() as con:
            yield con
    except (sqlite3.Error, OSError) as exc:
        raise errors.IndexUnavailable(
            f"appmsg 回填写不进去：{errors.redact(str(exc))}",
            hint="检查索引库权限与磁盘空间；索引可能被占用或损坏，等其它写入结束后重试") from exc


def _report_degraded(ctx: ChatContext,
                     on_degraded: Callable[[tuple[Degradation, ...]], None] | None) -> None:
    """回填扫描里记下的降级（典型是跳过了读不了的分片）交给调用方，有才回调一次。

    三条回填命令都是「成功但有保留」：跳过一个分片照常落其余的、退出码 0，但少读了哪个库
    必须说出来——此前只记在 reader 上，CLI 照样只印「完成」。
    """
    if on_degraded is None:
        return
    found = _core.collect_degradations(ctx.reader)
    if found:
        on_degraded(found)


def purge_chat_targets(contact: str, account: str | None = None, *,
                       all_accounts: bool = False) -> list[dict] | NeedConfirm:
    """会话名 → 要清理的账号各一条 `{account, chat_id}`（EA-092：无 `chat_md5`）。

    **账号范围（01-C）**——`account` 与清理范围、联系人解析的关系：
    - 缺省 / `account=A`：联系人用当前账号 / A 的通讯录解析，清理范围**只有这一个账号**；
    - `all_accounts=True`：跨账号清理，范围是索引 / 排除清单里持有该会话的**全部**账号，加上磁盘上
      有该会话账号目录的账号；`account` 此时只决定用哪个账号的通讯录解析联系人名。
    范围之外也有该会话数据的账号，附在每条目标的 `other_accounts` 里（入口据此提示，不动它们）。
    此前 `--account` 只管联系人解析、清理却一律展开成「所有账号」，用户以为只动了一个账号。

    列表恒非空：被选账号总在（索引里没有它的行时各项计数为 0，但它的导出物目录照样进计划）；
    会话名解析不出会抛 `ContactNotFound`、有歧义会回 `NeedConfirm`，两者都不走这条路。

    `chat_md5` 在**函数内部**用它查排除清单（**`messages.chat_md5()`**，不是 `messages.md5_of()`——后者对退化形态
    （`md5:<hex>`，`degraded_chat_id` 的产物）会**再哈希一次**，得到一个错的 md5。
    错法是静默的——`media/<chat_md5>/` 指向不存在的目录、导出物删不掉，而核查会报
    「0 行、目录不存在」一片 ✅（spec §5.1 第 1 步、终审 D1）。返回给调用方的**不含**
    `chat_md5`（按 `purge_chat_targets` 的返回契约——消费者要 md5 自行派生，EA-092）。

    导出物目录是账号级的（`media/<账号目录>/<chat_md5>/`，ADR-0004），`chat_md5` 与账号无关
    只是它的下一级目录名。

    **`exclusions.excluded` 那一支不能省**：`--undo` 的存在理由就是「一次误删之后」
    （spec §5.6），而那时这个会话在 `messages` 里**一条都不剩**——只按 messages 找会话的话，
    撤销会拿到空清单、报一句「没有可删的东西」并退 0，墓碑原样留着，而用户以为已经撤销。
    这一支不会留下删不掉的残留：`--undo` 把这批墓碑删干净之后，这个账号下一次就不在并集里了。

    **`index.db` 不存在时一个字节都不许建**：`store.open()`（→ `store.connect()` →
    `executescript(SCHEMA)`）会把刚被 `purge --index` 删掉的索引连 schema 一起建回来，
    而 `--undo` 恰恰是紧跟销毁之后跑的那条命令——它会**静默撤销那次索引 purge**。
    索引库不在 ≡ 没有活消息（那一支本来就没有行可给），所以跳过它、只查排除清单即可；
    那一支走 `exclusions.standalone()`（`:memory:` + ATTACH），同样不落文件。
    """
    contact = _core.need_text("contact", contact)
    # 销毁不受读取范围限制：被禁读的会话必须仍能 `purge --chat`
    ctx = _core.ChatContext(account, fresh=True, scope=UNRESTRICTED)
    chat_id = ctx.resolve(contact, prefer_exact=False)
    if isinstance(chat_id, NeedConfirm):
        return chat_id
    md5 = messages.chat_md5(chat_id)
    try:
        if store.DB_PATH.exists():
            # 索引侧的账号来自**每一张**存会话副本的表（`store.accounts_holding_chat`）：只看
            # `messages` 会漏掉「消息没导过、`msg_parts` / `media_refs` / 名册里却有它」的账号
            # ——计划 0 条、核查 ✅，那些行原样留着。判据含退化 id（只剩 `md5:<hex>` 的账号）。
            # 只读作用域：解析销毁目标与 dry-run / `--undo` 预览同一口径，不建库、不迁移。
            with store.readonly_scope(), store.open() as con:
                version = migrations.version_if_table_exists(
                    con, scope=migrations.SCOPE_MAIN)
                if version < store.SCHEMA_VERSION:
                    # 只读路径不迁移旧库；缺新表时查询会以泛化的「读不出来」失败。提前拒绝，
                    # 给出唯一可执行动作（先让写路径升级 schema）。
                    raise errors.PurgeRefused(
                        f"索引库 schema 较旧（v{version}，本程序需要 v{store.SCHEMA_VERSION}）："
                        "销毁目标解析走只读路径，不自动迁移旧库",
                        hint="先运行 `agent-wechat export --full`（或 `agent-wechat sync`）"
                             "升级索引 schema，再重试本命令")
                if not vector.load(con) and any(
                        store.has_table(con, c.table) for c in chat_copies.COPIES
                        if c.by == "acct_chat"):
                    # 向量表在、扩展加载失败：`store.accounts_holding_chat` 对
                    # `_vec_exec` 的 PurgeRefused 是 suppress 的，静默跳过会让只在向量表里
                    # 有副本的账号漏出目标解析（计划 0 条、核查 ✅）。这里响亮拒绝。
                    raise errors.PurgeRefused(
                        "无法访问向量表：索引含向量数据，但 sqlite-vec 扩展加载失败",
                        hint="装过向量索引的库要 sqlite-vec 才能解析销毁目标：在本工具的仓库"
                             "目录重跑 `uv sync`（要语义检索时用 `uv sync --extra semantic`，"
                             "见 docs/INSTALL.md）后重试")
                accts = set(store.accounts_holding_chat(con, chat_id))
                accts |= {r[0] for r in con.execute(
                    "SELECT account FROM exclusions.excluded WHERE chat_md5=?", (md5,))}
            rows = [(a,) for a in sorted(accts)]
        else:
            with exclusions.standalone(store.DB_PATH, readonly=True) as con:
                rows = con.execute(
                    "SELECT account FROM exclusions.excluded WHERE chat_md5=? "
                    "ORDER BY account", (md5,)).fetchall()
    except (sqlite3.Error, OSError, errors.IndexUnavailable, errors.SchemaMigrationError) as exc:
        # 与 plan_chat 同一口径：读不了索引/清单时裸 sqlite3.Error 会一路逃到 CLI 的
        # `except AgentWeChatError` 之外，用户看到的是一整个 traceback 而不是一行拒绝。
        # EA-074 之后 `store.connect()` 会先翻一次（IndexUnavailable）——同样是「读不了」，
        # 在这里统一翻成销毁路径自己的 PurgeRefused，`__cause__` 取最深那层病因。
        raise errors.PurgeRefused(
            f"读不出会话「{contact}」的销毁目标：{exc}",
            hint="确认 index.db 可读、且没有别的进程正在写它（导出任务 / MCP server）；"
                 "库损坏（file is not a database 等）时：" + errors.INDEX_REPAIR_HINT
        ) from (exc.__cause__ or exc)
    # 磁盘上有该会话账号目录的账号也算「持有」：`purge --index` 之后索引里没有行，导出物仍在盘上
    held = {r[0] for r in rows}
    export_root = media.export_root()
    from .. import purge      # 惰性：与 `purge_chat_without_index` 同款，别让每个使用者都载入销毁模块
    try:
        for a in private.account_dirs():
            # 存活判据与删除 / 核查同一个（`name_there`）：悬空链接也算「在」，EACCES 不吞成「不在」
            if a not in held and purge.name_there(artifacts.chat_dir(export_root, a, md5)):
                held.add(a)
    except OSError as exc:
        raise errors.PurgeRefused(
            f"读不出会话「{contact}」的导出目录状态：{errors.redact(str(exc))}",
            hint="检查数据目录下 media/ 的权限后重试") from exc
    selected = (sorted(held) or [ctx.account]) if all_accounts else [ctx.account]
    others = tuple(a for a in sorted(held) if a not in selected)
    return [{"account": a, "chat_id": chat_id, "other_accounts": others} for a in selected]


@in_flight("rebuild")
def media_rebuild_refs(account: str | None = None,
                       progress: Callable[[int], None] | None = None,
                       on_skipped: Callable[[int], None] | None = None,
                       on_degraded: Callable[[tuple[Degradation, ...]], None] | None = None
                       ) -> int:
    """全量重扫微信库，只为存量历史回填 media_refs（spec §4.5）。幂等 upsert；
    **不写 messages**（消息内容不变，只有 refs 需要补）。分钟级，同步执行。

    **返回值只数未被排除的行**（计数契约，与 `export.run_export` 同款）：它是全量重扫，
    被 `purge --chat` 删掉的会话仍在微信库里，每次都会读到——`store.upsert_media_refs`
    把它们拦在写入端，这里据此把「读到的」与「入库的」分开计。
    `on_skipped`：有行被排除时回调一次，参数是本次跳过的**行数**（「成功但有保留」的出口）。
    `on_degraded`：扫描记下了降级（如跳过了读不了的分片）时回调一次（三条回填命令同款）。
    """
    ctx = _core.ChatContext(account, fresh=True)
    n = 0
    skipped = 0
    with store.open() as con:
        for _rows, refs, _parts in ctx.reader.iter_all():
            k = store.upsert_media_refs(con, refs)
            skipped += k
            n += len(refs) - k            # ← 计数契约：只数未被排除的
            # 每批提交一次：排除判据与批内写入已由 upsert_media_refs 放在同一事务里，提交后
            # 释放写锁，长回填不再整趟阻塞其它写者，WAL 也不会一路堆积。
            if con.in_transaction:
                try:
                    con.commit()
                except (sqlite3.Error, OSError) as exc:
                    raise store.index_unavailable(exc) from exc
            if progress and n and n % 20_000 < store.BATCH:
                progress(n)
    if on_skipped is not None and skipped:
        on_skipped(skipped)
    _report_degraded(ctx, on_degraded)
    return n


@in_flight("rebuild")
def msgextra_rebuild(account: str | None = None,
                     progress: Callable[[int], None] | None = None,
                     on_skipped: Callable[[int], None] | None = None,
                     on_degraded: Callable[[tuple[Degradation, ...]], None] | None = None
                     ) -> dict:
    """全量重扫微信库回填 `msg_extras`（EA-041）。幂等；**只写 msg_extras**——
    不碰 messages / FTS / 向量 / 水位线 / msg_parts。

    **为什么是一条独立命令而不是并进 `chat export`**：与 `appmsg rebuild` / `media
    rebuild-refs` 同一个理由（`cli.py` 那张「谁写谁」的表）——导出链每多写一张表，
    就多一个「导出到一半失败留下半张表」的形态；而这三张旁路表都是**可重算**的，
    让它们各自有一条显式的、幂等的回填入口更省事。历史行也借此可补（原始 XML 只在
    微信库里，导出时不解压 48/42）。

    计数的分母（与 `media_rebuild_refs` / `appmsg_rebuild_parts` 同款）：
      · `extras` = **实际落库**的条数（缓冲数 − 被排除清单挡下的）；被挡下的行一条都不落库
        ——本命令直接回微信库重扫，不拦的话 `purge --chat` 删掉的位置/名片载荷会重新长回来
        （spec §5.4 第 2 条）；
      · `empty` = **本轮扫到的** 48/42 里没有一个可读字段的条数——两种成因都算：载荷危险 /
        解不开 / 缺承载元素（`parse` 返回 None），或解得开但一个白名单属性都没命中
        （`fields` 为空元组）。它不是错误。
        **它含被排除清单挡下的那些行**（复审 T14 的 N8）：判据只有一处、在 `upsert_extras`
        里，要在这里把两者分开就得复刻那份判据——而重复的判据正是本模块一直在消的东西。
        所以它**不是 `extras` 的子集**，两个数别并排当包含关系读（`skipped` 单列）；
      · `skipped` = 被排除清单挡下的行数（`on_skipped` 有值时回调一次，「成功但有保留」的出口）。
    `on_degraded` 同 `media_rebuild_refs`。
    """
    ctx = _core.ChatContext(account, fresh=True)
    stored = empty = skipped = 0
    with store.open() as con:
        buf: list[tuple[str, int, bytes]] = []

        def flush() -> None:
            nonlocal skipped
            if buf:
                # 每批独立短事务：`upsert_extras` 在批内取 `BEGIN IMMEDIATE`，让排除判据的读
                # 与批内写入落在同一把写锁下；提交后立刻释放写锁，不在整趟扫描期间占着它。
                skipped += store.upsert_extras(con, buf)
                buf.clear()
                if con.in_transaction:
                    try:
                        con.commit()
                    except (sqlite3.Error, OSError) as exc:
                        raise store.index_unavailable(exc) from exc
                if progress:
                    # 报**实际落库**的数（与另两处同款）：报缓冲数会让进度条上的最后一个数
                    # 比完成行还大，两句话对不上。
                    progress(stored - skipped)

        for key, msg_type, payload in ctx.reader.iter_extras_input():
            # `empty` 的判据是「**没有一个可读字段**」，不是「parse 返回 None」——两者不等价：
            # 载荷解得开、承载元素也在，但一个白名单属性都没命中时 `Extra.fields` 是**空元组**，
            # 那正是「这条没有可读内容」的常态（真机 42 里有只带 `percard` 的名片）。
            # **走共享的那一份解码**（`_decode_extra`）：自己再写一遍 `zlib.decompress(...).decode()`
            # 已经漂过一次——那边是 `decode()`（严格），这边写成 `decode("utf-8", "ignore")`，
            # 同一个坏载荷在两个入口一个抛一个不抛（review-code 的 Standards 轴 #6）。
            extra = _decode_extra(msg_type, payload)
            if extra is None or not extra.fields:
                empty += 1
            buf.append((key, msg_type, payload))
            stored += 1
            if len(buf) >= store.BATCH:
                flush()
        flush()
    if on_skipped is not None and skipped:
        on_skipped(skipped)
    _report_degraded(ctx, on_degraded)
    return {"extras": stored - skipped, "empty": empty, "skipped": skipped}


@in_flight("rebuild")
def appmsg_rebuild_parts(account: str | None = None,
                         progress: Callable[[int], None] | None = None,
                         on_skipped: Callable[[int], None] | None = None,
                         on_degraded: Callable[[tuple[Degradation, ...]], None] | None = None
                         ) -> dict:
    """全量重扫微信库回填 msg_parts（spec §4.1）。幂等；**只写 msg_parts 与它的辅助检索文本**
    （`msg_aux_text`，v13：引用原文 / 合并转发子消息正文）——不碰 messages / messages_fts / 水位线。
    引用原文变了的、已嵌过向量的消息会进重嵌队列（`store.upsert_msg_parts`），向量本身不动。

    第十轮起**导出也写 msg_parts**（`export.run_export`，同一个 `appmsg.to_part`）：本命令留给
    存量历史（导出写 msg_parts 之前就进了索引的 appmsg），以及刷新引用回指（`ref_msg_key`）
    ——回指只有这趟账号级全量扫描解得出来。

    两阶段，因为引用可以跨分片（实测分片内命中 99.86% 是下界）：
      1. 一边把 server_id→msg_key 灌进 TEMP TABLE，一边把 appmsg 攒批写 msg_parts
      2. 一条 SQL 解析回指

    实测整次 37.5–38.7 s；同轮 `index.db` 增长 +232.8 MB（本机实测）。

    计数口径（**两组不同的分母**，别并排当同一个读）：
      - `parts` / `rejected` / `malformed` = **本轮**的条数（`parts` 是成功解析**且真的
        落库**的条数——解析失败的不计，被排除清单挡下的也不计：缓冲时计数减去 `skipped`
        就是它；所以它**不等于**「扫到的 appmsg 条数」）；
      - `resolved` / `unresolved` = 跑完后**该账号整张 `msg_parts` 表**里 `ref_svrid`
        非空的行中，回指解出来 / 没解出来的行数（同一个谓词 ⇒ 两者之和恒等于该谓词下的
        引用行数）。删改后再跑一次，这组随整表变化，而 `parts` 只反映本轮。

    `skipped` 是新增的键（既有键一个不动）：被排除清单挡下、**没落库**的行数——
    `appmsg rebuild` 直接回微信库重扫，被 `purge --chat` 删掉的会话每次都会读到，
    不拦的话它们的原始载荷（`raw_xml` 里是完整正文）会重新长回来（spec §5.4 第 2 条）。
    它不是第三个分母：`skipped ⊆ 缓冲时计的数`，而 `parts` 报的就是那个差
    （**实际落库**的条数——与 `run_export` / `media_rebuild_refs` 的返回值同款口径：
    三处都只数真正写进库的那些）。`on_skipped`：有行被排除时
    回调一次（与 `media_rebuild_refs` / `run_export` 同款，「成功但有保留」的出口）。
    `on_degraded` 同 `media_rebuild_refs`。
    """
    ctx = _core.ChatContext(account, fresh=True)
    prefix = f"{ctx.account}|"
    parts = rejected = malformed = 0
    skipped = 0
    with _open_rebuild_index() as con:
        con.execute("CREATE TEMP TABLE sid_map("
                    "server_id INTEGER PRIMARY KEY, msg_key TEXT NOT NULL)")
        sid_buf: list[tuple[int, str]] = []
        part_buf: list[appmsg.Part] = []

        def flush(wrote_parts: bool) -> None:
            """把两批攒下的行落库。**同一批里一起写**：`sid_map` 与 `msg_parts` 都只是
            缓冲，谁先落都不影响结果（阶段 2 在全部扫完之后才跑）。

            每批独立提交：写 `msg_parts` 前先取 `BEGIN IMMEDIATE`，让排除判据的读与批内
            写入在同一把写锁下（TEMP 表的 INSERT 若先开出一个 deferred 事务，
            `upsert_msg_parts` 里的 guard 就不会触发——窗口里落下的墓碑会被本批绕过）；
            提交后立刻释放写锁，不让整趟扫描阻塞其它写者。TEMP 表内容跨提交保留。"""
            nonlocal skipped
            try:
                if part_buf and not con.in_transaction:
                    store.begin_immediate(con)
                if sid_buf:
                    # `OR IGNORE`：`server_id` 实测全局唯一（846,785 个、重复 0 次），但那是
                    # 上一次测量的结论，而消息还在不断进来。真撞上重复时**静默保留第一条映射**
                    # ——即退化成一个错引用（引用解到先出现的那条），而**不是**以裸
                    # IntegrityError 崩掉整次回填。这正是它被判 Minor 而非 Important 的原因：
                    # 错的是稀有情形下的一个引用，不是进程的存亡。
                    con.executemany("INSERT OR IGNORE INTO sid_map VALUES (?,?)", sid_buf)
                    sid_buf.clear()
                if part_buf:
                    # 辅助检索文本（引用原文 / 转发子消息正文）与载荷同一句写入：同一批 key 的旧辅助
                    # 文本按本轮解析结果替换（没有的就删），被排除清单挡下的两样都不写
                    skipped += store.upsert_msg_parts(
                        con, [p.row() for p in part_buf], aux={p.msg_key: p.aux for p in part_buf})
                    part_buf.clear()
                if con.in_transaction:
                    con.commit()
            except (sqlite3.Error, OSError) as exc:
                if con.in_transaction:
                    con.rollback()
                raise store.index_unavailable(exc) from exc
            if wrote_parts and progress:
                # 进度报的也是**实际落库**的数（与 `run_export` / `media_rebuild_refs` 同款）：
                # 报缓冲数会让进度条上的最后一个数比完成行还大，两句话对不上。
                progress(parts - skipped)

        for sid, key, raw in ctx.reader.iter_parts_input():
            # `if sid` 一次挡掉两种「没有 server_id」：NULL 与 0（实测 15 个 0）。
            # 它们是哨兵而不是可用标识，进 sid_map 会让 `ref_svrid=0` 的引用被错解。
            if sid:
                sid_buf.append((sid, key))
            if raw is not None:
                # 解析 / 规范化 / 压缩 / 辅助文本走 `appmsg.to_part`——导出管道（`reader._export_piece`）
                # 写 msg_parts 用的是同一个函数，两条写入路径的存盘形态一字不差
                reason, part = appmsg.to_part(key, raw)
                if reason == "rejected":
                    rejected += 1
                elif part is None:
                    malformed += 1
                else:
                    part_buf.append(part)
                    parts += 1
            if len(sid_buf) >= store.BATCH or len(part_buf) >= store.BATCH:
                flush(bool(part_buf))
        flush(False)

        # 阶段 2：一条 SQL 解析回指。**按账号前缀限定**——sid_map 只装了本账号的
        # server_id，不限定的话别的账号里恰好同号的引用会被接到本账号的消息上。
        # 前缀比对而非 LIKE：wxid 里含 `_`，LIKE 的 `_` 是单字符通配符（同
        # `count_msg_parts`）。
        #
        # **有分片被跳过时，查不到的保留原值**：被跳过分片里的 server_id 进不了 sid_map，
        # 「查不到」不再等于「目标不在了」——整表 SET 成子查询会把指向那个分片的回指（含上一轮
        # 已解出的）全清成 NULL。所有分片都读到时照旧：查不到就是目标确实不在了，清成 NULL
        # （回指是回填那一刻的快照）。`getattr`：测试里的 reader 桩不一定建模这份状态。
        lookup = "(SELECT msg_key FROM sid_map WHERE server_id = msg_parts.ref_svrid)"
        if getattr(ctx.reader, "skipped_shards", None):
            lookup = f"COALESCE({lookup}, ref_msg_key)"
        store.begin_immediate(con)
        con.execute(
            f"UPDATE msg_parts SET ref_msg_key = {lookup} "
            "WHERE ref_svrid IS NOT NULL AND substr(msg_key, 1, ?) = ?",
            (len(prefix), prefix))
        # 计数从**表的状态**算（而不是 UPDATE 的 changes）：与上面那条 UPDATE 同谓词，
        # 所以 `resolved + unresolved` 恒等于该谓词下 `ref_svrid` 非空的行数（和不变）。
        # **但它是整表的**：上一次回填留下的行照样被算进来——这正是它与 `parts` 分母不同的
        # 地方，别把两者当成同一次扫描的两个视角。
        refs, resolved = (
            con.execute("SELECT count(*), count(ref_msg_key) FROM msg_parts "
                        "WHERE ref_svrid IS NOT NULL AND substr(msg_key, 1, ?) = ?",
                        (len(prefix), prefix)).fetchone())
        con.commit()
    if on_skipped is not None and skipped:
        on_skipped(skipped)
    _report_degraded(ctx, on_degraded)
    # `parts` 报的是**实际落库**的条数（缓冲数 − 被排除挡下的），与另两处（`run_export` /
    # `media_rebuild_refs` 的返回值）同一口径：CLI 那句「本轮写入 msg_parts N 条」印的就是它，
    # 报缓冲数会让用户被告知写入了 N 条而实际一条没写（终审 I-3）。
    return {"parts": parts - skipped, "resolved": resolved, "unresolved": refs - resolved,
            "rejected": rejected, "malformed": malformed, "skipped": skipped}
