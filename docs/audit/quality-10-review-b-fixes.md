# quality-10：终审 B（检索正确性与 MCP 契约）问题修复

审查对象 `fb34cbb..eb08936`，清单与探针见终审 B 报告。每条先独立复现，成立的先写失败的回归测试
（`tests/test_final_review_b.py`，合成数据 + 假 embedder）、确认红的原因对，再修。

| # | 结论 | 处理 |
|---|---|---|
| 1 P1 `incomplete` 消不掉 | **成立**。`sync_state` 只由 `sync._record` 写；手动导出（`export_full_history` / CLI `export`）补齐后状态仍是 `partial` / 失败终态，hint「重跑导出」永远消不掉 | 成功的**整账号**导出收尾时清掉该账号「没干完」的同步终态（`usecases.settle_sync_state`，MCP 任务与 CLI 前台导出都接）；见下 |
| 2 hint 的 N 多 1 | **成立**（探测那一条的量漏进 `SEMANTIC_THRESHOLD_HINT`） | `vector.semantic_search` 新增 `page_size`，文案按调用方真正要的页大小；`usecases.semantic_search` 传 `lim` |
| 3 `semantic_search` 超预算 | **成立**（`fit_budget` 没传信封，`degraded` / `next_offset` / `hint` 等不在账里；7 条命中 + `semantic_stale` 实测 18002 估 token） | 改走 `fit_axes`，整份响应（含全部顶层字段）按最终序列化判定；第一条自身超预算时按码点切段（`content_range`），hint 指向 `get_message_context` 取全文。所有路径 ≤ 预算 |
| 4 `before` 邻居取不到 | **成立**：目标自身分页时续读页不给 `before`（`retrieve.py` 的 `before=0 if pos`），hint「缩小 before/after 重试」换不来前文 | 选**可执行的 hint**：目标分页时 hint 改为 `get_recent_messages(before_ts=目标时间)`（测试照做并取到前文）。不补 before 邻居——那要改续读页的分页契约与预算权重（目标轴 100 倍于邻居），hint 方案零契约变更 |
| 5 `at` 路径游标偏移不核对消息 | **成立**（游标指向不存在的键时，下一条消息被按偏移 20 切掉） | 偏移只在第一个目标的 `msg_key == pos.msg_key` 时生效，同 `search_history` / `recent_messages` |
| 6 `cursor=""` 被当无效 | **成立**，并查同类：`get_message_media` 的游标同样 | `recent_messages` / `search_history` / `message_context` / `message_media` 入口 `cursor = cursor or None` |
| 7 工具描述 | **成立** | 描述改为 `when、sender、content、msg_key、distance`，限定 contact 时 `chat_id`、`display` 在顶层 |
| 存疑：游标篡改 | **成立**（`local_id` 改 0 的游标静默 `total:0`） | `decode_cursor` 要求 `msg_key` 是合法键且其 `local_id` 与游标里的一致，否则 `cursor 无效`。**不绑定** query / contact：游标里不带它们，加字段会破坏旧游标格式；TOOLS.md 改成与行为一致（换参数用旧游标不报错，只是从该位置读，作用域由调用方负责） |
| 存疑：`_stale_note` 探针失败 | **成立** | 探针里的 `sqlite3.Error` 只是不出说明（返回 None），语义检索照常 |

## 第 1 条的设计

- `sync_state` 语义：**最近一次 `sync` 的终态**（含 `partial`：跳过的分片、`stats.skipped_shards`），唯一写入点是
  `sync._record`，`sync` 自己的 partial 记账不改动——它在导出**之后**写终态，本修复只在**导出成功**时删除
  `INCOMPLETE_STATUSES`（`partial/failed/source_unavailable/index_unavailable/disk_low/disk_error`，现收进
  `sync.INCOMPLETE_STATUSES`，`index_state` 与清除共用）里的那一行；`ok` / `no_new` / `vector_*` 原样保留。
- 清除条件：整账号导出（`chat_id is None`，增量或 `--full` 皆可）**且**本轮没有消息库被跳过
  （`reader.skipped_shards` 为空）。限定会话的导出不清（没读别的会话）；读不了的库仍在时保留。
- 清不掉（库忙等）不让导出失败，最坏提示多留一轮。
- hint 改为：「运行 {export}（不限定 contact / 会话）补齐，成功后这条提示即消失（仍有读不了的消息库时会保留，见 doctor）」。

## 已知遗留（未改）

- `sync_state.status` 为 `vector_unavailable` 且 `stats.skipped_shards` 非空时，`doctor` 报「上次同步不完整」，
  而 `index_state` 答 `imported`（`index_state` 只看状态字，不看 stats）。属另一处不一致，不在本清单内。
- `candidates_capped` 的判定仍把探测的那一条算进 `need`（与本次 hint 修复无关，基线行为）。
