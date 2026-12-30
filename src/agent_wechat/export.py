"""导出管道：流式、幂等、断点续传。任务登记在 usecases 层，这里只有管道。"""
from __future__ import annotations

import dataclasses
import sqlite3
from collections.abc import Callable, Sequence

from . import appmsg, errors, reader, store


@dataclasses.dataclass
class ExportResult:
    """一趟导出交回的全部结果。中途抛异常时，调用方传进来的那一份照样有效：已提交的部分。"""
    rows: int = 0                  # 真正新插入的消息行
    skipped: int = 0               # 被排除清单挡下的行（跨表：消息、媒体引用、部件都算）
    processed: int = 0             # 前向批次处理的消息行（含已存在的，不含被排除的、不含回看）
    skipped_shards: list[tuple[str, errors.DecryptError]] = dataclasses.field(default_factory=list)
    drift: list[errors.SchemaDrift] = dataclasses.field(default_factory=list)
    source_notes: list[tuple[str, str]] = dataclasses.field(default_factory=list)


def run_export(acct: str, chat_id: str | None = None, full: bool = False, *,
               progress: Callable[[int], None] | None = None,
               audit_rows: int | None = None,
               out: ExportResult | None = None,
               _reader_factory: Callable[[str], reader.MessageReader] | None = None
               ) -> ExportResult:
    """全量/增量导出。恒定内存：reader 流式产批 → store 批量幂等 upsert。

    结果写进 `out`（省略就新建），返回的就是它本身。三个计数在每批提交之后累加：导出中途抛
    异常时返回值拿不到，而失败前那些批次已经连同水位线提交——重试不会再读到它们，调用方只能
    从自己传进来的 `out` 里数到。`skipped_shards` / `drift` / `source_notes` 无论成败都从本趟
    的 reader 抄过来：降级只落在 reader 身上，不带出来用户只看到「导出成功」，索引里却静默
    躺着 `md5:<hex>` 会话（spec §7 要消灭的正是这个）。例外是一个消息库都没读成（抛
    `DecryptError`，见 `MessageReader._shards`）：那几样说的是「少了这几个、其余照常」，不成立。

    计数契约（spec §5.4）：

    - `rows` 只数**真正新插入**的行。已在索引里的行重读一遍不算——表重建判据触发的整会话
      重扫、`full` 重扫已有数据时都是如此；被 `purge --chat` 删掉的行仍在微信库里，每次全量
      重扫都会读到，而它们一条都不许入库。照「读到的行数」报的话，与索引总量的增量对不上，
      MCP 的 agent 也会据此以为导入了 N 条。
    - `skipped` 是被排除清单挡下的行数。「成功但有保留」不该只体现在数字变小上。它是
      **跨表**的：被排除的消息行与属于它们的媒体引用行、部件行都计入，所以它 ≥ 被排除的
      消息行数，量词只能是「行」（见 `cli._note_skipped`）。
    - `processed` 是前向批次实际处理的消息行数，包括已存在的消息，不计被排除的消息、媒体
      引用、解析部件或历史回看。全量导出报告用它：只数新增的话重扫一遍看起来什么都没做。

    `progress`：入参是已入库行数，首批与之后每 2 万行回调一次。

    `_reader_factory`：测试用的桩入口（省略即 `reader.MessageReader`）。

    `audit_rows`（Phase 02）：每个 `(分片, 会话)` 本轮**回看**的行数上限，默认
    `store.audit_rows()`；`0` 关闭回看。回看是「旧消息被改写」的唯一发现途径——前向扫描
    只读 `local_id > 水位线`，改写在已扫过的区间里，永远不会被它看见。回看**不计入**
    `rows`（那条契约是「本轮实际写入的新行」），它的效果是「把改动写回 messages + FTS，
    并在 `pending_reembed` 里投递重嵌标记」。

    源库删除（schema v12）：前向扫描与回看每读完一段完整区间，就把索引里这段区间内、源表里已经
    找不到的行标上 `source_gone_at`（**标记，不删**；判据见 `reader.MessageReader.iter_all`）；
    之后又在源里读到同一 msg_key 时由 `store.upsert_batch_counted` 清掉。

    appmsg（第十轮）：type 49 的行在**写 messages 的同一事务**里写 `msg_parts` 与辅助检索文本
    （`reader._export_piece` 产出，与 `appmsg rebuild` 同一个 `appmsg.to_part`）。被排除的 key
    一样不落库，计进 `skipped`。`ref_msg_key` 不在这里解：回指要账号级的
    `server_id → msg_key` 表，只有 `appmsg rebuild` 那趟全量扫描建得出来。
    """
    res = ExportResult() if out is None else out
    r = (_reader_factory or reader.MessageReader)(acct)
    nothing_read = False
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
                """回看批次：写法与前向一致，但**不计入**结果里的计数（见 run_export 的契约）。"""
                if refs:
                    store.upsert_media_refs(con, refs)
                _write_parts(con, parts)
                store.upsert_batch(con, rows)

            # 全文索引与正文表失同步（库损坏抢救、丢表）先重建：不修的话撤回那一行的触发器会对着
            # 残缺索引报错、整趟导出失败。限定会话的导出也做（对得上时只是几次计数）。
            store.repair_text_indexes(con)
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
                    held = 0                    # 本批挡下的行：连同本批一起提交了才算数
                    if refs:
                        # 先写 refs，再 upsert_batch。refs 自己 BEGIN IMMEDIATE（判据的读也因此落在
                        # 写事务里，Task 4 fix1）；upsert_batch 复用同一事务并在尾部 commit——
                        # 两者同事务（spec §4.3），本批的读与写之间没有窗口。
                        held += store.upsert_media_refs(con, refs)
                    # appmsg 的 msg_parts（+ 辅助检索文本）同一事务：没有 refs 时由它开 IMMEDIATE
                    held += _write_parts(con, parts)
                    dropped, inserted = store.upsert_batch_counted(con, rows)
                    res.skipped += held + dropped
                    res.processed += len(rows) - dropped
                    # 只计真正新插入的：表重建判据触发的整会话重扫会把旧行原样再读一遍
                    res.rows += inserted
                    if progress and res.rows > last_reported and (
                            last_reported == 0 or res.rows - last_reported >= 20_000):
                        last_reported = res.rows
                        progress(res.rows)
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
    except errors.DecryptError:
        nothing_read = True
        raise
    finally:
        if not nothing_read:
            # `getattr`：测试里的 reader 桩只建模各自用到的状态
            res.skipped_shards = list(getattr(r, "skipped_shards", ()))
            res.drift = list(getattr(r, "_drift", ()))
            res.source_notes = list(getattr(r, "_source_notes", ()))
    return res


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
