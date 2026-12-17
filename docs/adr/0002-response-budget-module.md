# ADR-0002：MCP 响应篇幅预算与传输形态收进 `mcp_budget.py` 深 module

- 状态：已接受（2026-12-18）
- 相关：[CONTEXT.md](../../CONTEXT.md)「篇幅预算」、[docs/MCP_EFFICIENCY.md](../MCP_EFFICIENCY.md) §9、
  [docs/TOOLS.md](../TOOLS.md)、[docs/ARCHITECTURE.md](../ARCHITECTURE.md)

## 背景

MCP 工具返回给 Agent 的结果有硬体积上限（约 18k token 且 ≤4 万字符，留在 Claude Code 单工具
25k token / 5 万字符上限之内）。此前预算与传输形态散在 `mcp_server.py` 里，并且裁剪有三套
实现：

- 通用 `_fit_budget` / `_est_tokens` / `_whole_second`（8 个工具调用）；
- `get_message_media` 的 `_fits(keep, u_keep)` 二分（先按 `res.head(keep)` 重算信封再整份序列化）；
- `get_message_parts` 的 `_fits(kp, ke, uk)` 手算 JSON 片段与前缀和（硬模拟序列化，并维护一套
  与真实输出并行的计费逻辑）。

前几轮审查连续修补同一类截断问题（unanswered 计入预算、parts 的 unanswered 预算、截断后
chat 名字收口等），每处都要同时改三份计费逻辑；传输形态助手（`_for_agent` / `_compact_text` /
`_group_days` / `_slim_*`）也与工具编排混在同一文件里。

## 决定

1. **新建 `src/agent_wechat/mcp_budget.py`**，拥有：
   - 预算常量 `OUTPUT_TOKEN_BUDGET = 18_000`、`OUTPUT_CHAR_BUDGET = 40_000`（唯一真相）；
   - 估算 `token_centi` / `est_tokens`（按字符类别的 0.01 token 整数权重）；
   - 裁剪 `fit_budget`（前缀累计）、`whole_second`（整秒边界）、`fit_axes` + `Axis`（多轴连续
     前缀的精确最优裁剪）、`truncation_hint`（统一截断提示，固定前缀「结果过大，已截断：」）；
   - 响应形态助手 `for_agent`、`when`、`compact_text`、`group_days`、`slim_message`、`slim_hit`、
     `slim_contact`、`fold_self`。
   工具定义 schema 瘦身（`_strip_titles` / `_slim_schema`）、参数校验与错误/确认信封
   （`_validation_text` / `_envelope` / `_guard` / `_needs_index` / `_need_confirm`）、
   `_msg_dict` 与 `_routes` 留在 `mcp_server.py`。`mcp_server` 不保留旧名转发，调用点、测试与
   `scripts/mcp_bench.py` 全部改向 `mcp_budget`。
2. **统一按最终序列化对象度量**：所有裁剪的可行性判定只用一件事——`for_agent(payload)` 经
   紧凑 JSON 序列化后的字符串长度与 `est_tokens`。删除 parts 的手算 JSON 片段/前缀和模拟，
   也删除 media 的 `_fits` 包装；`fit_axes(axes, render)` 接受「各轴保留条数 → 完整响应对象」
   的渲染回调，内部缓存判定结果并用二分 / 前沿扫描找最优。
3. **多轴按价值权重精确最优**：每个前缀轴有权重——主内容（parts / messages）3、辅助
   （extras）2、未答键（unanswered）1。目标为权重和最大；并列时按轴顺序依次优先保留更多前缀
   （主内容 > 辅助 > 未答）；主内容轴至少保留 1 条（即使单条超预算也照给），其余轴可为 0。
   - 2 轴（media）：Pareto 前沿扫描，判定次数 O(size0 + size1)；`bench_media_budget --check`
     的完整序列化次数门槛从 80 调整为 600（实测 500 keys 约 458 次；上一版 0.4.0 的二分查找
     约 21 次，更早的逐条递减实现约 248 次但语义只是贪心优先级）。
   - 3 轴（parts，各 ≤50 keys）：前两轴枚举 + 最后一轴二分，加上界剪枝与贪心初始解，保证精确最优。
4. **对外字段与文案统一**：八个会截断的工具（`list_contacts` / `get_recent_messages` /
   `search_history` / `semantic_search` / `search_messages` / `get_message_context` /
   `get_message_media` / `get_message_parts`）恒带 `truncated: bool`（未截断为 `false`）；
   检索类的 `total` 恒存在且等于本次返回条数；体积预算截断的 `hint` 统一以
   「结果过大，已截断：」开头。`omitted_keys` / `omitted_extra_keys` / `omitted_unanswered`
   等字段与续取字段保持不变。

## 后果

- **收益**：预算规则、估算、度量与形态调整集中在一处；media/parts 的裁剪都经过同一个
  `fit_axes` seam，消除前缀和模拟与真实序列化的分叉；media/parts 从「先保 messages/parts 的
  贪心顺序」变为可按价值权重跨轴置换的精确最优；`mcp_server.py` 回归纯工具编排与参数编组。
- **行为变化（破坏性/可感知）**：`get_message_media` / `get_message_parts` 在极端负载下的保留
  条目可能不同（例如 media 更少 messages 换更多 unanswered）；parts 不再固定「先减 extras
  再减 parts」；截断 `hint` 文本统一；`get_recent_messages` / `search_messages` 截断时新增
  `hint`；未截断的 `get_message_context` / `get_message_parts` / `search_messages` 现在也带
  `truncated: false`；`mcp_server` 不再暴露 `OUTPUT_*` / `_est_tokens` / `_fit_budget` / `_when` /
  `_slim_*` 等名字，导入方改从 `mcp_budget` 取。
- **性能**：media 的 2 轴精确搜索比上一版二分（约 21 次完整序列化）多做一些完整序列化（500 keys 极端负载
  `res.head` + 序列化约 458 次，单次调用约 160 ms，仍在门槛 600 内）；parts 的 3 轴精确搜索在
  50×3 合成负载上约 150 ms（未进门禁）。
- **版本**：升 `0.5.0`，发布说明见 [RELEASE_NOTES_0.5.0.md](../RELEASE_NOTES_0.5.0.md)。

## 备选方案

- **只在 `mcp_server.py` 内抽 helper**：改动最小，但预算代码与工具编排仍同文件、三套裁剪仍
  分散，无法把传输形态一起收进深 module。
- **按轴优先级分档贪心**：保持旧「先 messages/parts、再 extras、最后 unanswered」语义，判定
  次数仍 O(log n) 每轴；但权重只是档位顺序、不能跨轴置换，与「统一价值权重」的决定不符。
- **精确最优但保留前缀和/增量度量**：为 parts 维持手工 JSON 片段模拟以省重复序列化；接口更重
  且要长期保证与真实输出逐字节一致（正是本轮要消除的分叉）。本轮选择统一按最终序列化度量。
- **保留 `mcp_server` 旧名转发**：导入方不用改，但两套名字长期并存；本轮选择硬切并迁全部
  测试、脚本与文档。
