# Phase 04：MCP 响应预算算法修复（04-A / 04-B）

- 范围：`mcp_budget.fit_axes` / `fit_budget` 的正确性与预算口径；`search_history` / `get_message_context` 的同一秒、
  一整分钟与单条超长消息分页。设计见 [ADR-0005](../adr/0005-same-second-pagination.md)。
- 基线：`fb34cbb`（0.6.1）；全量 `pytest tests/` 基线 3387 通过。
- 全部合成数据；没有读取 `~/.agent-wechat`、微信容器或任何真实聊天数据。

## 发现

| # | 结论 | 状态 | 证据 |
|---|---|---|---|
| A1 | `fit_axes` 假设「条数越少越短」，没留全时多出的 `truncated` / `hint` / `omitted_*` / `next_cursor` 使长度不单调 | 已复现并修复 | 真实渲染器（`get_message_media`，366 个完整键 + 9 个短键）：全量 375 个放得下，少放 1 个更长、少放 2 个又更短，旧前缀扫描停在中间；`tests/test_mcp_budget_fit_axes.py::test_media_all_unanswered_keys_fit_when_dropping_one_would_not`（旧实现下红）。数字不是写死的：按渲染结果现算预算 |
| A2 | 不只是 unanswered 单轴：messages 轴（next_cursor）、parts 的 extras / unanswered 轴同类 | 已复现并修复 | 真实渲染器 + 穷举差分：旧实现 10 条红（含 `test_media_two_axes…`、`test_parts_three_axes…`） |
| A3 | `fit_budget`（前缀累计）口径 | 不成立（偏保守，不偏小） | 随机条目 / 随机会话名 / 多组预算，`fit_budget` 的结论对应的整份真实序列化从不超预算（`test_fit_budget_is_conservative_against_the_real_serialization`）。每条多算约 1–2 token（逐条向上取整 + 逗号），已写进 docstring |
| A4 | `fit_axes` 的估算是否覆盖全部实际发出的字段 | 不成立 | `fit_axes` 不估算：判据是 `render(counts)` 的**整份响应**经 `for_agent` + 紧凑 JSON 的长度与 `est_tokens`，和 `_Server.call_tool` 最终发出的文本同一形态（该处只做 `compact_text`）。两个调用方（media / parts）的 `_build` / `_render` 在 `fit_axes` 之后不再增删字段 |
| A5 | **`get_recent_messages` 的 `fit_budget` 漏算按天分组的外壳** | 已复现，**延期**（不在本块文件归属内） | 每天 1 条短消息、`limit=500`：`fit_budget` 留 500 条，按天分组后真实 41,583 字符 / 20,660 估 token，超过自己的 40,000 / 18,000 预算（仍低于 Claude Code 的 5 万字符 / 25k token）。每天一组的 `{"date":…,"messages":[…]}` 外壳（约 35 字符）未入账。建议：改用 `fit_axes` 对整份 `group_days` 渲染后判定，或把外壳按天计入 |
| A6 | `semantic_search` / `get_message_context`（旧）调 `fit_budget` 时没传 `envelope` | 部分处理 | `get_message_context` 已改为整份响应判定（见 B）；`semantic_search` 属另一块（Phase 03）的文件，未动，影响仅 `degraded` / `hint` / `next_offset` 约几百字符，被 30% 余量吸收 |
| A7 | 极端时间 / 内存 | 已核对 | 见下「复杂度」 |
| B1 | `search_history(limit=1)` 同一秒 50 条 × 约 1200 汉字返回全部 50 条 | 已复现并修复 | 旧代码 67,419 字符 / 69,987 估 token / 50 条（用户给的是 66,509 / 69,743，同量级）；现在首页 16,494 字符 / 16,956 估 token / 12 条，共 6 页 |
| B2 | `get_message_context(at=该分钟)` 同样 | 已复现并修复 | 旧代码 65,125 字符 / 68,471 估 token / 50 条；现在首页 17,278 字符 / 17,979 估 token / 14 条（含 2 条前文邻居），共 4 页 |
| B3 | 同一分钟目标 > 50 条时静默把后面的目标当 `after` 邻居 | 已修复（契约变化） | 现在每页最多 50 个目标，`next_cursor` 续取，不给 `after` 邻居 |
| B4 | `get_recent_messages` 同样的同秒超预算（`whole_second` 无条件整秒放行） | **延期** | 该工具与 `usecases/chat.py::_whole_second_page` 不在本块归属内；复合游标的编解码、全序与测试辅助已就绪，接入工作量小。`docs/TOOLS.md` §3 已如实注明「仍整秒给出」 |

## 修改

### 04-A（`d9c3103`）
- `mcp_budget.fit_axes` 重写：**先判全量**（权重全正，放得下即最优）；否则每轴只有「留全 / 没留全」两种形态，按形态
  把搜索空间分成至多 2^轴数 个区域；区域内元数据结构固定、可行性对各轴条数单调，用「倍增 + 二分」扫前沿
  （最后两轴）并枚举前面的轴，区域按上界排序，上界不超过已得最优即剪枝；返回前逐点用真实序列化复核。
  价值权重（3 / 2 / 1）与「轴序优先」的确定性 tie-break 不变；`Axis.weight` 必须为正。
- **单调性的论证**（区域内）：多省略一条只新增「省略键（短键，22 字符左右）/ 计数位数 / 游标」，而被省略的那一条
  自己的序列化至少含同一个 msg_key 外加其余字段，所以不更长。契约写进 `fit_axes` docstring；
  真实渲染器（media / parts）与模型渲染器都用穷举参考实现差分验证，不假设单调。
  **这是验证而非形式证明**：若某个渲染器的元数据增量比被省略条目更长，区域内最优可能丢失，但返回点一定可行
  （`consider` 逐点复核），最差退化为次优而不是超预算。
- `within_budget` 公开整份响应判据；`fit_budget` docstring 写明口径。
- `scripts/bench_media_budget.py` 文案更新；**门槛 600 未调高**。

### 04-B（`03bc346` ADR，`2d27eee` 实现）
- ADR-0005：位置全序 + 复合游标 + 契约（`truncated` / `over_budget` / `next_cursor` / `content_range`）。
- `usecases/retrieve.py`：`Position` / `encode_cursor` / `decode_cursor`（`h1.` + base64url JSON，含账号校验、值域校验，
  非法一律 `SearchInputError`）；`search_history(cursor=)`（`_history_page`：同秒内 `(local_id, msg_key)` 降序，
  游标起点之后整秒取全再接更早的秒）；`message_context(cursor=)`。
- `retrieval.get_context_at(resume=)`：从位置起取目标，续读页不给 `before`，触顶时不给 `after` 并返回 `next_anchor`。
- `mcp_server.search_history` / `get_message_context`：整份响应按 `fit_axes` 判定；秒边界仍 `next_before_ts`，页首整秒放不下才
  `next_cursor` + `over_budget`；单条正文超预算分段；目标轴权重 100 > 全部邻居（≤20）。
- 文档：TOOLS.md §6 / §15 / §3、MCP_EFFICIENCY.md §9.8、CONTEXT.md、工具描述与 instructions（各加一句）。

### 旧测试的契约调整（保留它们保护的性质）
- `test_mcp_paging_regressions::test_search_history_over_budget_within_one_second_does_not_loop`：改为跟着 `next_cursor` 翻完并逐页断言预算。
- `test_mcp_context_at::test_more_targets_than_the_cap_is_flagged_not_silent`：旧契约把后面的目标当 `after` 邻居，改为 `next_cursor` 续取。
- `test_store_retrieval_paging::test_context_keeps_same_second_neighbours_in_other_shards`：同秒同 `local_id` 跨分片按完整键排序的性质保留，改用 `resume` 逐个续取。
- `test_mcp_chat_hits` 两条：预算 600 → 800（600 时一条命中连同信封都放不下，第一条正文会被切段）。

## 复杂度（`fit_axes`）

- 每次判定 = 一次完整响应渲染 + 序列化；判定结果按条数向量缓存（布尔），内存 O(判定次数)，不缓存响应。
- 2 轴（media，500 keys）：前沿扫描 O(size0 + size1)；`bench_media_budget --check`：**完整序列化 457 → 426 次**（三轮交替：旧 456–457，新 425–428），门槛 600 不变；
  单次调用约 240 ms（与旧版同量级；随机临时目录名影响数字类别，结果形状有小幅浮动，新版有一轮得到 `unanswered=250`（旧版同一输入只能 249））。
- 3 轴（parts，key 总数 ≤ 50）：枚举首轴 × 前沿扫描后两轴，O(size0 × (size1 + size2))；合成最坏（17/17/16）267 次，
  理论极端 50/50/50（不可达，总数 ≤ 50）2,554 次；`test_render_calls_*` 固定上界。
- `search_history` 一页：首个判定渲染整页（最多「页尾整秒」的命中数），之后倍增二分只渲染前缀，约 15 次渲染；
  `get_message_context` 约 100 次以内（测试上界 120）。

## 测试

- 新增 `tests/test_mcp_budget_fit_axes.py`（16 条）：真实渲染器复现 + 穷举差分（2 / 3 轴）+ 固定种子随机属性
  （预算、键长、path 长度、Unicode、emoji、JSON 转义、计数位数跨 9→10 / 99→100、空数组、完整恰好放下、少放反而更长）+ tie-break + 判定次数上界 + `fit_budget` 保守性。
- 新增 `tests/test_mcp_same_second.py`（14 条）：50×1200 复现（两个工具）、翻页逐条一致、单条 6–7 万字符分段（search_history / context 两种定位）、
  秒边界回退与 `before_ts` 旧流、游标入参错误与 DENY、随机同秒聚集（8 场景 × 两工具 × 随机预算 / limit / before / after）、渲染次数上界。
- 变异检查：04-A 把 `fit_axes` 换回旧实现，新文件 10 条红。

命令与结果（worktree 内）：

```
.venv/bin/python -m pytest tests/ -q                       # 见下方「最终结果」
.venv/bin/ruff check --select F src spike                  # All checks passed!
.venv/bin/python -m pyright                                # 0 errors（门禁范围 src + spike）
python3 scripts/check_import_cycles.py                     # ✅ 运行时无环
.venv/bin/python scripts/bench_media_budget.py --check     # 428 次 ≤ 600，检查通过
```

最终结果：`pytest tests/ -q` → **3417 passed, 9 deselected**（351 s；基线 3387）。

## 剩余风险

1. **`get_recent_messages`**：同秒超预算仍整秒放行（B4），按天分组外壳漏算（A5，实测 41.6k 字符 / 20.7k token）。
   两处都是同一类问题，建议后续用 `fit_axes` + 复合游标一并处理（`usecases/chat.py` / `mcp_server.get_recent_messages`）。
2. **区域内单调性是验证而非证明**（见上）；对新增渲染器要补穷举差分用例。
3. **分段按码点**：不拆代理对，但可能拆开 ZWJ emoji 序列 / 组合字符，单段显示可能出现半个字形；各段拼回逐字无损。
4. **固定信封自身超预算**（`degraded` / `chats` 极大）时，每页只能给最小量（极端时 1 个字符），页数会很多；实际数据里信封只有几百字符。
5. **同一秒极密**时 `_history_page` 仍会取回该秒全部命中再切页（体积受索引规模限制，旧版同样）；每次续页重取一次该秒。
6. **同秒顺序变化**：`search_history` 同秒内现在按 `local_id`（再 `msg_key`）降序，此前是 SQL 并列顺序（不确定）。
7. **合并冲突提示**：`retrieval.get_context_at`（Phase 03 归属文件，仅该函数）、`usecases/__init__.py` 的 `from .retrieve import …`
   那一行、`mcp_server.py` 中 `search_history`（紧邻 `semantic_search`）与 `get_message_context`（紧邻 `search_messages` 之后）、
   `_INSTRUCTIONS` 一句话、`mcp_budget.py` 的 `fit_axes` 之后部分。
