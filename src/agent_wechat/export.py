"""导出管道：流式、幂等、断点续传。任务登记在 usecases 层，这里只有管道。"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence

from . import appmsg, reader, store


def run_export(acct: str, chat_id: str | None = None, full: bool = False,
               progress: Callable[[int], None] | None = None,
               on_reader: Callable[[reader.MessageReader], None] | None = None,
               on_skipped: Callable[[int], None] | None = None,
               _reader_factory: Callable[[str], reader.MessageReader] | None = None,
               audit_rows: int | None = None,
               on_partial: Callable[[int, int], None] | None = None, *,
               on_processed: Callable[[int], None] | None = None) -> int:
    """全量/增量导出。恒定内存：reader 流式产批 → store 批量幂等 upsert。

    **返回值 = 本次真正新插入的行数**（spec §5.4 的计数契约；已在索引里的行重读一遍不算——
    表重建判据触发的整会话重扫、`full` 重扫已有数据时都是如此）。加了排除清单之后
    「读到的行数」与「入库的行数」不再相等：被 `purge --chat` 删掉的那些仍在微信库里，
    每次全量重扫都会读到，而它们一条都不许入库。照旧返回读到的行数，CLI 印的
    「本轮 N 行」与索引总量的增量就对不上，MCP 的 agent 也会据此以为导入了 N 条。

    `on_reader`：跑完时回调一次，把这次导出**用到的那个 reader** 交给调用方。
    `username_pool` 是唯一按设计降级的能力（spec §6），而它的漂移只落在 reader 身上，
    这里的返回值又只有行数——没有这条通道，CLI 就看不到降级：用户只看到「导出成功」，
    索引里却静默躺着 `md5:<hex>` 会话（spec §7 要消灭的正是这个）。
    三个入口都接了：CLI 打到 stderr、MCP 写进任务记录的新键 `degraded`、`sync` 收进结果。

    `on_skipped`：有行被排除时回调一次，参数是本次跳过的**行数**。与 `on_reader` 同构——
    「成功但有保留」不该只体现在数字变小上（spec §7）。注意它是**跨表**的：
    被排除的消息行与属于它们的媒体引用行都计入，所以它 ≥ 被排除的消息行数。
    量词只能是「行」：`media rebuild-refs` / `appmsg rebuild` 那两个同款回调一条 `messages`
    都不写，说「条」会被读成消息条数（`cli._note_skipped` 记着同一笔账）。

    `on_processed`：成功时报告前向批次实际处理的消息行数，包括已存在的消息，不计被排除
    的消息、媒体引用、解析部件或历史回看。与仅计新增的返回值分开，供全量导出报告使用。

    `on_partial`：本次**失败**时回调一次 `(已入库行数, 已跳过行数)`，随后异常照常抛出；成功时
    不回调（两个数在返回值与 `on_skipped` 里）。失败时拿不到返回值、`on_skipped` 也不回调，
    而失败前那些批次已经连同水位线提交（`upsert_batch` 逐批提交）——重试不会再读到它们，
    不报出来就永远数不到（`sync` 的源侧重试靠它累加）。行数是**真正新插入**的行：`full` 重跑
    清水位线重扫整段时，失败那次已插入的行已在库里、不会再数一遍，所以行数照样累加；跳过数在
    `full` 下由调用方丢弃（重扫会把被排除的行再挡一遍、再报一次）。

    `_reader_factory`：测试用的桩入口（省略即 `reader.MessageReader`）。

    `audit_rows`（Phase 02）：每个 `(分片, 会话)` 本轮**回看**的行数上限，默认
    `store.audit_rows()`；`0` 关闭回看。回看是「旧消息被改写」的唯一发现途径——前向扫描
    只读 `local_id > 水位线`，改写在已扫过的区间里，永远不会被它看见。回看**不计入**返回
    的行数（那条契约是「本轮实际写入的新行」），它的效果是「把改动写回 messages + FTS，
    并在 `pending_reembed` 里投递重嵌标记」。

    源库删除（schema v12）：前向扫描与回看每读完一段完整区间，就把索引里这段区间内、源表里已经
    找不到的行标上 `source_gone_at`（**标记，不删**；判据见 `reader.MessageReader.iter_all`）；
    之后又在源里读到同一 msg_key 时由 `store.upsert_batch_counted` 清掉。

    appmsg（第十轮）：type 49 的行在**写 messages 的同一事务**里写 `msg_parts` 与辅助检索文本
    （`reader._export_piece` 产出，与 `appmsg rebuild` 同一个 `appmsg.to_part`）。被排除的 key
    一样不落库，计进跳过数（`on_skipped` 本来就是跨表的行数）。`ref_msg_key` 不在这里解：
    回指要账号级的 `server_id → msg_key` 表，只有 `appmsg rebuild` 那趟全量扫描建得出来。
    """
    r = (_reader_factory or reader.MessageReader)(acct)
    total = processed = 0
    skipped = 0
    try:
        with store.open() as con:
            if full and not chat_id:
                # 只重置本账号：run_export 只重导 acct，连带清掉别的账号的水位线会让
                # 它们白跑一次全量（upsert 幂等，不丢数据，但纯属浪费）
                try:
                    store.clear_export_watermarks(con, acct)
                    # 全量重扫 = 整段历史都看过了，回看游标也一起归零（否则会把同一段再走一遍）
                    store.clear_audit_cursors(con, acct)
                    con.commit()
                except (sqlite3.Error, OSError) as exc:
                    # A 矩阵 43：全量导出的水位线复位与提交统一收口为 IndexUnavailable
                    raise store.index_unavailable(exc) from exc
            resume = {} if full else None
            anchors: dict[tuple[str, str], int | None] = {}
            # `full` = 前向扫描已经读完整段历史，回看是纯重复（而游标刚被清零，不回看的话
            # 下一轮会从 0 重新走）。全量时不回看，也别读游标。
            audit_window = 0 if full else (store.audit_rows() if audit_rows is None else audit_rows)
            try:
                if resume is None:
                    resume = store.load_export_watermarks(con, acct)
                    anchors = store.load_export_anchors(con, acct)
                audit_cursors = store.load_audit_cursors(con, acct) if audit_window > 0 else {}
            except (sqlite3.Error, OSError) as exc:
                # 起手三次读的磁盘 I/O 错误 / 库页损坏此前裸穿 core（逐语句注入扫描发现）
                raise store.index_unavailable(exc) from exc
            def _audit_sink(rows: list, refs: list, parts: list) -> None:
                """回看批次：写法与前向一致，但**不计入** `total`（见 run_export 的契约）。"""
                if refs:
                    store.upsert_media_refs(con, refs)
                _write_parts(con, parts)
                store.upsert_batch(con, rows)

            # v13 之前写下的 msg_parts 还没有辅助检索文本：在导出开始前分批补完（每批一个短写事务，
            # 补完即不再扫）。放在这里而不是迁移里：迁移事务里逐行解压 + 解析会长时间持写锁。
            backfill_aux(con)
            # v14 之前的消息还没进短词索引（1–2 字查询）：同样分批补完，补完前检索退回 LIKE
            backfill_short(con)

            # 源库删除的候选只取**本轮取任何分片快照之前**就已提交的行（`id` 不超过此刻的 max）：
            # 并发的导出在这之后写进来的行可能来自更新的快照——表被删除重建时，新一代与本轮
            # 旧快照里的同号行 create_time 对不上，不收紧就会把活消息标成已删除。
            gone_max_id = store.max_message_id(con)
            last_reported = 0
            # 消息表为空（首次导出）时走 FTS 批量路径：拆触发器灌库、退出时一次 rebuild（成败都收口；
            # 进程被杀则由下次 `store.connect()` 按中断标记补做）。
            with store.fts_bulk(con, enabled=chat_id is None) as bulk:
                for rows, refs, parts in r.iter_all(chat_id=chat_id, resume=resume,
                                             audit_cursors=audit_cursors,
                                             audit_rows=audit_window,
                                             audit_sink=_audit_sink if audit_window > 0 else None,
                                             anchors=anchors,
                                             on_rebuilt=lambda shard, md5: store.reset_export_watermark(
                                                 con, acct, shard, md5),
                                             indexed_in=lambda shard, md5, lo, hi:
                                                 store.source_gone_candidates(con, acct, shard, md5, lo, hi,
                                                                              max_id=gone_max_id),
                                             on_source_gone=lambda shard, md5, gone: store.mark_source_gone(
                                                 con, acct, shard, md5, gone)):
                    if refs:
                        # 先写 refs，再 upsert_batch。refs 自己 BEGIN IMMEDIATE（判据的读也因此落在
                        # 写事务里，Task 4 fix1）；upsert_batch 复用同一事务并在尾部 commit——
                        # 两者同事务（spec §4.3），本批的读与写之间没有窗口。
                        skipped += store.upsert_media_refs(con, refs)
                    # appmsg 的 msg_parts（+ 辅助检索文本）同一事务：没有 refs 时由它开 IMMEDIATE
                    skipped += _write_parts(con, parts)
                    dropped, inserted = store.upsert_batch_counted(con, rows)
                    skipped += dropped
                    processed += len(rows) - dropped
                    # 只计真正新插入的：表重建判据触发的整会话重扫会把旧行原样再读一遍
                    total += inserted
                    if progress and total > last_reported and (
                            last_reported == 0 or total - last_reported >= 20_000):
                        last_reported = total
                        progress(total)
            if bulk:
                # 批量路径灌进来的行不逐行切词（见 `store.fts_bulk_begin`）：收口后当场分批补上，
                # 首次导出一结束 1–2 字检索就走索引
                backfill_short(con)

            # ---- 历史回看（Phase 02）----
            # 回看在同一次分片解密里完成（`iter_all` 的 audit_* 参数）：另开一趟会多付一次
            # 分片快照 + 全表扫描（CLI 回退后端下还是一次整库导出）。游标**最后统一落盘**——
            # 它必须晚于数据提交；中途失败就整批不推进，下一轮重看同一段（upsert 幂等）。
            if audit_window > 0:
                # 显式取属性：fake reader 忘了 `audit_marks` 时要响亮地红，而不是静默地
                # 永远不推进游标（那会让同一段历史被无限重读）。
                store.save_audit_cursors(con, acct, r.audit_marks)
    except Exception:
        # 失败前已提交的计数报给调用方（`on_partial`），异常照常抛出。
        if on_partial is not None:
            on_partial(total, skipped)
        raise
    if on_skipped is not None and skipped:
        on_skipped(skipped)
    if on_reader is not None:
        on_reader(r)
    if on_processed is not None:
        on_processed(processed)
    return total


def _write_parts(con: sqlite3.Connection, parts: Sequence[appmsg.Part]) -> int:
    """一批 appmsg 部件写进 msg_parts（+ 辅助检索文本），返回被排除清单挡下的行数。不 commit。"""
    if not parts:
        return 0
    return store.upsert_msg_parts(con, [p.row() for p in parts],
                                  aux={p.msg_key: p.aux for p in parts})


def backfill_short(con: sqlite3.Connection, *, batch: int = store.BATCH) -> int:
    """短词索引（v14）的存量补建：把补建窗口里的消息分批切进索引，返回本次切进去的行数。

    照 `backfill_aux` 的形状：每页一个短写事务（`store.short_backfill_step`，窗口在写锁下重读），
    进度与那一页的写入同一个事务提交；重复调用、中途被杀都安全，补完一次就不再扫（之后每次只核
    一次账）。切词在 SQL 里做（触发器只能跑 SQL，补建与它共用同一份表达式），所以不像 aux 那样
    「解析在锁外」——一页 2000 行持锁约零点几秒。
    """
    done = 0
    while n := store.short_backfill_step(con, batch):
        done += n
    return done


def backfill_aux(con: sqlite3.Connection, *, batch: int = store.BATCH) -> int:
    """v13 之前写下的 `msg_parts` 行补辅助检索文本（引用原文 / 转发子消息正文），返回本次处理的
    行数。**补完一次就不再扫**（进度在 `aux_backfill`）；重复调用、中途被杀都安全——按主键序
    逐页推进，进度与那一页的写入同一个事务提交。

    为什么分批、且解析在锁外：存量可能有几万行（本机 66,663 行），一次做完要逐行解压 + 解析，
    放进一个事务（或迁移）就是长时间持写锁——并发的检索、导出、`purge` 都要等。每页只在写入
    那一刻拿锁（`store.aux_backfill_apply` 在锁内复查这一页的 key 还在、载荷没被改写）。
    文本口径与新写入的行完全相同（`appmsg.parse_stored` → `appmsg.aux_text`）。
    """
    cursor = store.aux_backfill_cursor(con)
    done = 0
    while cursor is not None:
        page = store.aux_backfill_page(con, cursor, batch)
        want: dict[str, tuple[str, str] | None] = {}
        for key, blob in page:
            res = appmsg.parse_stored(blob)
            want[key] = appmsg.aux_text(res.appmsg) if res.appmsg is not None else None
        cursor = page[-1][0] if len(page) >= batch else None
        store.aux_backfill_apply(con, want, cursor, read=dict(page))
        done += len(page)
    return done
