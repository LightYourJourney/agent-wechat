# Phase 03 审计：检索正确性与证据可信度

范围：`retrieval.py`、`search.py`、`derived.search_derived`、`usecases/retrieve.py`（检索函数）、
`mcp_server.py` 的检索结果整形、`vector.semantic_search`。数据全部合成（tmp 目录），未碰真实数据。

## 一、发现

### 03-A 候选窗口截断（已复现并修复）

| # | 发现 | 证据 | 处置 |
|---|---|---|---|
| A1 | **窗口取满却报没截断**：101 条命中、`limit=100` → `total 100 / candidates 100 / truncated false`（`limit=99` 为 `99/100/true`），同时 `chat_hits` 合计 101 | `/tmp` 复现脚本在 fb34cbb 上输出 `99 99 100 True` / `100 100 100 False`；窗口 = `min(limit×4, 100)`，每路取满就停，没有手段证实窗口外还有 | 每路多取 1 条探窗口外；新增 `window_exhausted`（只在为真时出键）；`truncated = 实际返回 < 窗口内去重数 或 窗口取满`。语义、派生两路同样多取 1 条 |
| A2 | `candidates` 是窗口内去重数，字段名与文档容易被读成全库命中数 | 同上 | 字段名不变（向后兼容），docstring / TOOLS.md §14 / MCP 描述写明「窗口内已知数；窗口取满时只是下界，非全库命中数」；全库计数只有 `chat_hits`（只数关键词） |
| A3 | `truncated` 把「命中没给全」与「片段被截短」混成一个布尔，agent 无从分辨该翻页还是该取全文 | `tests/test_retrieval.py::test_a_clipped_last_snippet_counts_as_truncated` 固化了旧契约 | 拆开：`truncated` 只说命中没给全；片段被截短另有 `snippet_clipped`（只在为真时出键）。**这是一处语义收窄**，旧测试按新契约改写（提交信息已说明） |
| A4 | `semantic_search` 页取满后没有「是否有下一页」，`next_offset` 只在 MCP 体积预算截断时才有 | 代码阅读 + `test_semantic_search_gives_next_offset_exactly_when_a_next_page_exists` | `usecases.semantic_search` 多取 1 条，确认还有时给 `next_offset`（`offset+limit` 已到 4096 时不给）；MCP 预算截断时以实际留下条数为准（先 pop 用例给的值） |
| A5 | 同秒消息顺序：`ORDER BY m.ts DESC` 无并列键（FTS 稠密短路、LIKE、辅助文本三处），正文与辅助文本合并只按 ts | 恢复旧排序后 `test_the_dense_hit_shortcut_keeps_the_same_total_order_on_tied_seconds` 红（同秒内 id 次序错）；其余路径恰好碰巧一致，属潜伏缺陷 | 全部改 `ts DESC, id DESC`（短词索引本来就是），合并排序按 `(ts, id)`；`derived` 的 FTS/LIKE 也加 `rowid` 并列键 |

各维度（联系人、时间窗、多来源去重、引用/转发、降级、多账号、同秒、拒读会话）均写成参数化测试，条数取 0/1/19/20/21/99/100/101/500/5000，limit 取 1/20/21/99/100。其中 5000 条会走 FTS 稠密命中短路。

字段含义（`search_messages`，只在为真时出键的用 † 标注）：

| 字段 | 含义 |
|---|---|
| `total` | 实际返回条数 |
| `candidates` | 候选窗口内去重后已知命中数（`window_exhausted` 时为下界） |
| `truncated` | 命中没给全：多于 `limit` / 总字符预算用尽 / 窗口外还有 |
| `window_exhausted` † | 某一路取满窗口且窗口外确有命中（多取的 1 条证实）；关键词或派生一路取满时 `hint` 另指到 `search_history` 穷举 |
| `snippet_clipped` † | 有片段被截短（命中都在） |
| `candidates_capped` †（既有） | 语义一路补取到顶——「无法确认的剩余结果」 |
| 下一页 | `search_messages` 不分页（hint 指到 `search_history(before_ts)`）；`semantic_search` 用 `next_offset` |

### 03-B OCR/ASR 来源（已复现并修复）

- **B1**：仅 OCR/ASR 命中时 MCP 因「只剩一路」删掉 `sources`/`ranks`，结果与聊天原文无法区分
  （旧 `test_hybrid_single_non_keyword_route_also_dropped` 只断言了「没有 sources」，固化了这个缺口）。
- **修复**：派生命中恒带 `matched_in: "ocr" | "asr"`（沿用引用/转发的同名字段）；片段前缀 `[OCR] ` / `[语音转写] `；
  人工校正过（`status='edited'`）另带 `corrected: true`，前缀变 `[OCR·已人工校正] `。单路时 `sources`/`ranks` 仍省略
  （来源由 `matched_in` 表达）；普通文本命中不多任何字段（测试断言键集合恒为 `msg_key/chat_id/when/sender/snippet`）。
- **多来源**：片段来源优先级 关键词（正文/引用/转发）> 派生 > 语义正文。语义命中而正文只有 `[图片]` 占位、同时 OCR 命中时，
  片段取识别文本并标 OCR（此前给的是占位符）；关键词与 OCR 同时命中时取正文（真话），`sources` 如实列出两路。
- **隐私**：识别文本与校正文本走同一条「先遮盖整段再截取」路径；测试覆盖 wxid、手机号、`@chatroom`、名册里的自定义微信号。
- `derived.search_derived` 新增返回 `status`；单次上限 100 → 101（只为探窗口外）。

### 03-C 一致性审查

| 项 | 结论 |
|---|---|
| FTS5 / LIKE / 短词索引一致 | 差分测试：~450 个随机查询（Σσς、ßẞ、İ、全角、组合符、BMP 外字符、LIKE 元字符）× 两种执行路径，与独立 Python 判据逐条逐序一致。**发现并修复 C1**（见下） |
| Unicode 与大小写折叠 | ≥3 字按 trigram 折叠（词尾 ς=σ、ẞ→ß、ß≠ss、İ 不动），1–2 字只折 ASCII；逐条一致，未发现缺陷 |
| 同秒确定性排序 | 见 A5；稠密短路曾真实乱序，已修；语义等距并列按 rowid 定序（测试固定） |
| 完整键与短键 | 往返、`get_context` 邻居连续片段（跨两个分片、ts 大量并列）均一致。**未改**：同会话两个分片出现相同 `(local_id, ts)` 时短键歧义，`resolve_msg_key` 报 `SearchInputError` 而不是猜（测试固定为「报错不串号」）；但 MCP 只输出短键，agent 拿不到完整键可换——源码注释称此情形「实际不会出现」，列入剩余风险 |
| 跨分片定位 | 同上，`get_context` 用 `(ts, local_id, msg_key)` 全序，跨分片邻居正确 |
| 去重与排序稳定 | `fuse` 固定种子随机循环：每键一次、分数 = ΣRRF、并列按 (ts 新→旧, msg_key)、重复调用结果相同 |
| 源端缺失标记 | 关键词/语义/派生三路都带 `source_deleted`（派生一路补了测试） |
| 向量未更新的降级提示 | **C2（新增）**：导出后没再构建向量时，新消息关键词搜得到、语义搜不到，却没有任何提示。`vector.semantic_search` 现在在水位线之后有未扫过的消息（数到 1000）或重嵌队列非空时给 `degraded: semantic_stale` |
| ANN 与精确检索 | 240 向量、ANN 门槛调到 40：ANN 候选经 sqlite-vec 精确重算，距离与精确检索逐位相同、升序，top-10 召回均值 ≥ 0.9（断言值；测试同时断言确实走了 ANN）。ANN 命中不标「近似」——属既有设计，TOOLS.md §8 已写明，未改 |
| 已清理消息在重建后 | 墓碑已提交而删行未提交 → 三路（含派生）都不返回；删行 + `rebuild=True` 重建向量 + 重新导出同一批行 → 仍不复活；清理后新到的消息照常可检索 |

- **C1（已修）**：FTS 索引失同步（索引空而消息表非空）时 `search.search` 返回空集并附说明，而短词索引失同步会退回逐行扫描——同一个词不同长度答案不同。
  现在 ≥3 字也退回逐行折叠扫描（命中与 trigram 逐条一致，`mode=like`，`degraded` 仍说明，措辞由「会漏掉全部结果」改为「已退回逐行扫描（结果完整，较慢）」）。
  `chat_hit_counts` 随之不再把这种情形标成不完整。旧 `test_store.py` 的断言（空集）按新契约改写。

## 二、修改文件

源码：`retrieval.py`、`search.py`、`derived.py`（仅 `search_derived` 与其上限常量）、`usecases/retrieve.py`（仅 `semantic_search`）、
`mcp_server.py`（`search_messages` / `semantic_search` 描述与 `next_offset` 的整形）、`vector.py`（`_stale_note` + `semantic_search` 末尾一处）。
未动 `index_ready`、`mcp_budget`。

文档：`docs/TOOLS.md`（§8 `next_offset` / `semantic_stale`、§6 降级说明、§14 条数与截断/OCR-ASR 来源）、
`docs/ARCHITECTURE.md`、`docs/TROUBLESHOOTING.md`。未改 CHANGELOG / README / 版本号（交给主代理统一写）。

测试：新增 `tests/test_retrieval_window.py`（77 例）、`tests/test_retrieval_provenance.py`（11 例）、
`tests/test_retrieval_consistency.py`（15 例）；改写 `test_retrieval.py`（片段截短）、`test_store.py`（FTS 失同步）、
`test_mcp_round8.py`（OCR 单路补断言）。

## 三、测试结果

- 整套：`.venv/bin/python -m pytest tests -q` → **3489 passed, 9 deselected（5 分 43 秒）**；之后只改了一处类型收窄与
  测试夹具里的占位 id，相关文件（检索/MCP/一致性共 142 例）重跑全绿。
- `ruff check --select F src spike`、`pyright`（改过的 6 个源文件）、`scripts/check_import_cycles.py` 均通过。
- 先红后绿的核对：A1 在旧代码上复现（输出见上）；A5 恢复旧排序后稠密短路用例变红；其余新契约用例在旧代码上
  因缺少字段而不可能通过（`window_exhausted` / `matched_in=ocr` / `semantic_stale` / `next_offset`）。

## 四、剩余风险

1. `truncated` 语义收窄（片段被截短不再置它）：依赖旧语义的外部调用方会少看到一个 `true`，改看 `snippet_clipped`。
2. 短键跨分片同 `(local_id, ts)` 歧义：agent 无完整键可换（见上）。概率极低，未改 `mcp_budget.for_agent`（不在本分块归属内）；
   若要根治，需在 `for_agent` 里让冲突的键保持完整形态。
3. FTS 失同步的逐行扫描在大库上较慢（与短词索引失同步同一代价，`degraded` 已提示）。
4. `semantic_stale` 的未扫描计数在水位线之后含将被跳过的非文本消息，数到 1000 为止，只说「落后了」，不是精确待嵌入数。
5. hybrid 下语义一路几乎总能取满窗口，`window_exhausted` 在有向量索引时常为 true；它只置标记，不触发穷举提示（提示只在关键词/派生一路取满时给）。
