# 0.5.0 发布说明（2026-12-18）

本版本把 MCP 响应的篇幅预算与传输形态收进新的深 module `mcp_budget.py`，并统一按最终序列化
对象度量、按价值权重做多轴精确最优裁剪。完整决策见
[ADR-0002](adr/0002-response-budget-module.md)。

## 模块与导入面变更

- 新增 `agent_wechat.mcp_budget`，承接：
  - 预算常量 `OUTPUT_TOKEN_BUDGET`（18 000）、`OUTPUT_CHAR_BUDGET`（40 000）与估算
    `token_centi` / `est_tokens`；
  - 裁剪原语 `fit_budget`、`whole_second`、`fit_axes` / `Axis`（多轴连续前缀的权重精确最优裁剪）、
    `truncation_hint`（统一截断提示）；
  - 响应形态助手 `for_agent`、`when`、`compact_text`、`group_days`、`slim_message`、`slim_hit`、
    `slim_contact`、`fold_self`。
- `mcp_server.py` 不再定义或转发这些名字；工具定义侧的 `_strip_titles` / `_slim_schema`、参数校验与
  错误/确认信封（`_validation_text` / `_envelope` / `_guard` / `_needs_index` / `_need_confirm`）留在
  入口层。测试、`scripts/mcp_bench.py` 已改向 `mcp_budget`。

## 行为变化

- **统一度量**：`get_message_media` 与 `get_message_parts` 改由 `fit_axes` 按「最终发给 Agent 的
  紧凑 JSON + `for_agent` 形态」判定并裁剪；删除 parts 的手算 JSON 片段/前缀和与 media 的自带
  `_fits` 包装。
- **权重精确最优**：多轴前缀按价值权重分配——主内容（parts / messages）3、辅助（extras）2、
  未答键（unanswered）1；目标权重和最大，并列依次优先主内容 → 辅助 → 未答；主内容至少保留
  1 条。极端负载下保留条目可能与旧贪心顺序不同（例如 media 会少留几条 messages 以多留大量
  unanswered；parts 的 extras / parts / unanswered 不再按固定顺序递减）。
- **截断字段恒存在**：`list_contacts` / `get_recent_messages` / `search_history` /
  `semantic_search` / `search_messages` / `get_message_context` / `get_message_media` /
  `get_message_parts` 恒带 `truncated: bool`（未截断为 `false`）；检索类（`search_history` /
  `semantic_search` / `search_messages`）的 `total` 恒存在且等于本次返回条数。
- **提示统一**：体积预算截断的 `hint` 以「结果过大，已截断：」开头；`get_recent_messages` 与
  `search_messages` 截断时补上可执行续取/缩小范围的 `hint`；`semantic_search` 的翻页/上限提示同步
  改为统一前缀。`omitted_keys` / `omitted_extra_keys` / `omitted_unanswered` 与续取字段不变。
- **性能门槛**：`scripts/bench_media_budget.py --check` 的完整序列化次数门槛从 80 调整为 600
  （两轴 Pareto 前沿扫描 O(size0 + size1)，500 keys 实测约 458 次、约 160 ms）；上一版 0.4.0
  的二分查找约 21 次、更早的逐条递减实现约 248 次，但语义只是贪心优先级而非权重最优。

## 测试与文档

- 新增 `tests/test_mcp_budget.py`：估算可加性、统一序列化度量、两轴/三轴与穷举最优逐一比对、
  并列打破与最小保留、统一提示前缀与形态助手。
- `tests/test_mcp_server.py` 与预算相关测试同步新字段/文案；`scripts/mcp_bench.py` 改引
  `mcp_budget`；`bench_media_budget.py` 更新阈值与说明。
- 新增 `docs/adr/0002-response-budget-module.md`；`CONTEXT.md` 新增「篇幅预算」词条；同步
  `docs/ARCHITECTURE.md`、`docs/MCP_EFFICIENCY.md`、`docs/TOOLS.md`、`README.md`、`CHANGELOG.md`；
  版本号 `0.4.0` → `0.5.0`。
