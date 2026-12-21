# Phase 05：MCP token 与响应性能优化（05-A / 05-B / 05-C / 05-D + 遗留缺陷）

- 基线：`5b1bec3`（Phase 00/01-A/02/03/04 已合并，0.6.1）；测量基线 `a555414`（= 遗留缺陷修复后、Phase 05 优化前）。
- 全部合成数据（`mcp_bench.py` 自建加密合成库 / 测试夹具）；没有读取 `~/.agent-wechat`、微信容器或任何真实聊天数据；
  没有调用收费模型。**所有 token 数都是脚本估算**（`mcp_budget.est_tokens`，Claude 计数标定，合成结果上 ±4%），
  不是客户端实际计费 token。
- 详细数字、复现命令与「评估后没做」的清单见 [docs/MCP_EFFICIENCY.md §17](../MCP_EFFICIENCY.md)；本文件记发现与结论。

## 发现

| # | 结论 | 状态 | 证据 |
|---|---|---|---|
| L1 | `get_recent_messages` 同一秒整块放行，没有 `next_cursor` | **已复现并修复** | 同一秒 50 条 × 约 1,200 汉字：旧行为整秒一次给出（约 6.6 万字符，Phase 04 同数据）；现在 `limit=5` 首页 16,263 字符 / 17,398 估 token，5 页翻完，逐条与基准一致（`tests/test_mcp_recent_budget.py`） |
| L2 | `get_recent_messages` 的 `fit_budget` 漏算按天分组外壳 | **已复现并修复** | 每天 1 条短消息、`limit=500`：修前 41,604 字符 / 19,969 估 token（红的测试输出；Phase 04 记 41,583 / 20,660），超过自己的 4 万 / 18,000；修后整份响应经 `fit_axes` 判定，首页 33,293 字符 / 18,000 token，2 页翻完 |
| L3 | 单条超长正文在 `get_recent_messages` 里整条给出 | 已修复（同 L1 一并） | 7 万字符单条按 `content_range` 分段，拼回逐字相同；旧测试「宁可超预算也整条给」按 ADR-0005 改写 |
| A1 | 工具描述里 `next_cursor` / `over_budget` / `content_range` / `omitted_*` 的机制说明与截断时的运行期 `hint` 重复 | 已修复 | 静态描述删掉（每个会话固定付费），hint 补全含义；定义字节 12,473 → 11,922，估算 token 4,330 → 4,118 |
| A2 | instructions / inputSchema / 工具名 | 不成立（无可删） | instructions 逐句核对均为跨工具约定；schema 已无 title / null 联合 / 参数描述；未合并工具 |
| B1 | 限定 `contact` 的 `search_messages` 每条命中重复 `chat_id`，另给只有一项的 `chats` | 已修复 | 限定会话关键词检索流程 1,797 → 1,547 token（−13.9%） |
| B2 | `semantic_search` 命中同时带 `ts` 与 `when`、`is_self` 与 `sender`；限定会话时每条重复 `chat_id` / `display` | 已修复 | 形态测试；体积未测（合成环境无向量），按每条约 32 字符估 |
| B3 | `get_recent_messages` 私聊每条对方消息重复顶层 `display` | 已修复（**未经真实模型评测**） | 50 条 1,994 → 1,819 token（−8.8%）；群聊全保留，群成员与群同名有用例 |
| B4 | **Phase 03 遗留**：有向量索引时语义一路几乎恒取满窗口，`truncated` / `window_exhausted` 几乎恒真，诱导 Agent 缩范围 / 翻页 | **成立，已修**（`truncated` 不再计语义一路；`window_exhausted` 与 `candidates_capped` 如实保留） | 假嵌入器复现：关键词 5 条全在结果里，修前 `truncated: true`、修后 `false` 且 `window_exhausted: true`。**限制**：没有真实向量库，频率是机制推导，没有统计真机比例 |
| B5 | 去掉 `search_history` 的 `mode` / `total`、合并 `chats` 与 `chat_hits`、`path` 改相对、`degraded: []` 恒在 | **评估后不做** | 都要改文档化契约或牺牲可理解性，收益 ≤100 token；理由见 MCP_EFFICIENCY §17.3 |
| C1 | `bench_media_budget`（500 keys）预算判定每次整份渲染，`for_agent` + `short_key` 占七成以上 | 已优化 | 271–302 → 176–203 ms（同机交替 A/B 4 轮，−33%）；完整序列化 425–428 次不变；门槛 600 未动；`--check` 通过 |
| C2 | 写闸门（`private._write_gate_refuses` / `container_verdict`，每次开库 5–8 次）占 `search_messages` 约 27%、`get_message_context` 约 40%、`get_message_parts` 约 47%（约 2–3 ms，cProfile 相对口径） | **延期，只记录** | 热点在 `store.py` / `private.py`（Phase 07 归属）；这是安全闸，不应跨调用缓存判定。可选安全做法：同一次 `store.connect` 内同一父目录只判一次 |
| C3 | `_refresh_roster` / `chat_hit_counts` 各约 3.9 ms（`search_messages`）、读微信库每片约 1 ms | 延期，只记录 | `usecases/_core.py` / `search.py` / `reader.py`，非本块 |
| C4 | 冷启动 | 不成立（不可优化） | `-X importtime`：MCP SDK 约 296 ms，本项目模块合计约 40 ms；启动路径未改，355–393 ms 在噪声内 |
| C5 | 账号识别 / 联系人解析 / schema 检查 / 任务轮询 | 不成立（已优化过） | 联系人解析 0.4 ms / 次（§15 缓存）；任务轮询为 Condition 唤醒（§15） |
| D1 | `wechat-reply` 首次读 50 条 | 已改为渐进读取 | 简单回复 1,994 → 598 token（−70%，脚本化流程）；需要背景时多一次调用（3 → 4 次）、总量 −9%——**调用数没有下降** |

## 修改

提交（本地，未 push）：

1. `fix: get_recent_messages 接入复合游标并按最终序列化判定预算（含按天分组外壳）`——`usecases/chat.py`（`recent_messages(cursor=)`、`_fetch_recent`、`_whole_second_page` 带游标）、`usecases/_core.py`（`RecentMessages.offset`）、`mcp_server.py`、`mcp_budget.py`（删 `whole_second`）、ADR-0005 / TOOLS.md §3；新增 `tests/test_mcp_recent_budget.py`（14 条，含 6 个随机种子）。
2. `fix: 有向量索引时语义一路的「窗口外还有」不再让 truncated 恒真`——`retrieval.py`（`truncated` 判据 + 窗口提示）、`tests/test_retrieval_semantic_truncated.py`（5 条）、TOOLS.md §14。（`scripts/mcp_bench.py` 的 p95 / RSS 扩展也在这个提交里。）
3. `feat: 返回值去重复字段与工具描述瘦身（05-A / 05-B）`——`mcp_server.py` / `usecases/retrieve.py`、`skills/wechat-reply/SKILL.md`、`tests/test_mcp_shapes_p5.py`（4 条）、TOOLS.md §3 / §8 / §14。
4. `perf: 预算判定的整份渲染更便宜（短键缓存、for_agent 标量不下钻）`——`mcp_budget.py`、`tests/test_mcp_budget.py`。
5. `docs: CONTEXT/USAGE 同步复合游标与渐进读取；bench 增加脚本化任务流`——`scripts/mcp_bench.py`（`FLOWS`）。
6. 本报告与 MCP_EFFICIENCY §17。

旧测试的契约调整（保留它们保护的性质）：

- `test_mcp_paging_regressions::test_recent_over_budget_within_one_second_does_not_loop`：改为沿 `next_cursor` 翻完并逐页断言预算（旧契约：整秒一次给出）。
- `test_mcp_short_keys::test_next_before_ts_stops_on_a_whole_second_boundary`：预算切在同秒中间时退回上一个秒边界（旧契约：整秒留下、可超预算）。
- `test_mcp_short_keys::test_a_single_message_larger_than_the_budget_is_still_returned` → `..._is_split_into_segments`（旧契约：整条给出）。
- `test_retrieval_window::test_semantic_only_mode_also_reports_the_window_edge`：语义一路 `truncated=False`，仍断言 `window_exhausted=True`。
- `test_mcp_short_keys` / `test_mcp_context_at` / `test_mcp_round3` 三处：私聊对方的 `sender` 省略。
- `test_mcp_budget`：删 `test_whole_second_extends_boundary_second`（函数已无调用方，随之删除）。

## 测试结果（worktree 内，真实命令）

```
.venv/bin/python -m pytest tests/ -q                  # 3660 passed, 9 deselected in 452.42s（本块新增 24 条、删 1 条）
.venv/bin/python scripts/check_vulture.py             # 基线 32 条 | 本次候选 32 条，没有基线外的候选
.venv/bin/ruff check --no-cache src spike             # All checks passed!
PYRIGHT_PYTHON_IGNORE_WARNINGS=1 .venv/bin/python -m pyright   # 0 errors, 0 warnings
python3 scripts/check_import_cycles.py                # 运行时无环
.venv/bin/python scripts/check_bench.py               # 性能门槛全部通过
.venv/bin/python scripts/bench_media_budget.py --check # 425–428 次 ≤ 600，检查通过
```

红 → 绿：L2 在旧代码上红（41,604 字符 > 40,000，输出见上）；L1 / L3 的游标与分段用例在旧代码上因缺少 `cursor` 参数不可能通过；B4 两条用例在旧判据下红（`truncated` 为 `True`）。
未做变异扫描（`scripts/mutation_sweep.py`）。

## 剩余风险

1. **私聊省略 `sender` 未经真实模型评测**（B3）：这是本块唯一一项「Agent 怎么读」的改动，只做了推理与形态测试。建议在授权预算后用 `scripts/mcp_agent_eval.py` 复核（回复类任务）；要回退只需删 `get_recent_messages` 里那几行（`if not res.chat_id.endswith("@chatroom")` 块）与对应测试 / 文档。
2. **脚本化流程不是真实调用数**：`FLOWS` 只量「照流程走」的合计；真实 Agent 的路由、重试与是否照 skill 渐进读取，要靠真实评测。渐进读取在需要背景时多一次调用。
3. **延迟只能说「没有可测退化」**：测量时多代理并行，旧版三轮里两轮被负载拉高；只有 `bench_media_budget`（−33%）和 `get_recent_messages` 500 条（约 −30%）的差距明显大于噪声。
4. **`truncated` 语义再收窄一次**（B4）：依赖「语义一路窗口外还有也算 `truncated`」的外部调用方会少看到 `true`，改看 `window_exhausted`；这是 Phase 03 报告剩余风险 5 的落地。
5. **半个字形**：`content_range` 按码点分段，可能拆开 ZWJ emoji / 组合字符（沿用 ADR-0005 风险 3）。
6. **写闸门占 25–45% 的非 I/O 开销**（C2）：交 Phase 07 评估，别跨调用缓存。
7. **合并冲突提示**：`mcp_server.py`（`get_recent_messages`、`semantic_search`、`search_messages`、各描述与 hint 文案）、`usecases/chat.py`（`recent_messages` / `_whole_second_page`，另一个代理在改同文件的导出路径）、`usecases/_core.py`（`RecentMessages` 多一个字段）、`usecases/retrieve.py`（`search_messages` 的 `with_chats` 分支）、`retrieval.py`（`search_messages` 尾部 `truncated` 判据与 `_WINDOW_HINT`，Phase 03 文件）、`mcp_budget.py`（删 `whole_second`、加 `short_key`）、`docs/TOOLS.md` §3 / §8 / §14、`docs/adr/0005-…md` 的「后果」一条。
