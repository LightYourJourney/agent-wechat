# ADR-0005：同一秒 / 同一分钟超预算改用复合游标分页，单条超长消息可续读

- 状态：已接受（2026-12-20）
- 相关：[ADR-0002](0002-response-budget-module.md)（响应预算模块）、[CONTEXT.md](../../CONTEXT.md)「篇幅预算」、
  [docs/TOOLS.md](../TOOLS.md) §6 / §15、[docs/MCP_EFFICIENCY.md](../MCP_EFFICIENCY.md) §9

## 背景

`search_history` 与 `get_recent_messages` 靠 `before_ts`（不含上界的秒）翻页，为了「不重不漏」把每一页的
页尾扩到**整秒**（`mcp_budget.whole_second`，用例层 `whole_second=True` 把被 `limit` 切开的那一秒取全）；
`get_message_context(at=…)` 把那一**整分钟**的每一条都当目标，**目标必留**。两处都把「不重不漏」放在体积预算
之前，于是：

| 复现（合成数据，同一秒 50 条、每条约 1200 个汉字，默认预算 18000 token / 4 万字符） | 现状 |
|---|---|
| `search_history(limit=1)` | 返回全部 50 条，约 6.65 万字符 / 6.97 万估 token |
| `get_message_context(at=该分钟)` | 返回全部 50 条，约 6.56 万字符 / 6.88 万估 token |

6.6 万字符已超过 Claude Code 对单个工具结果的 5 万字符上限（整份被转存成文件，模型只拿到路径）。根因是边界
扩张**没有上界**：同秒密度越高、单条越长，响应越大，而 `before_ts` 一次只能退一整秒，没有比「秒」更细的位置。

## 决定

### 1. 位置与复合游标

- **位置**是时间线的全序键 `(ts, local_id, msg_key)`（与 `retrieval._neighbours` 已在用的排序一致：同秒
  同 local_id 的跨分片消息由完整键区分）。`search_history` 按位置**降序**读（新→旧），
  `get_message_context` 的目标按位置**升序**读（旧→新）。
- **复合游标** `next_cursor` 编码 `[ts, local_id, msg_key, offset]`（账号就是 `msg_key` 的第一段，解码时核对；`h1.` + base64url(JSON)，
  与 `get_message_media` 的 `m1.` 游标同一风格；0.8.0 起是 `h2.` / `m2.`，末尾带一段 crc32——游标要经模型原样
  抄回来，抄错一个字符多半仍解得出合法内容，只是换了位置）；语义是「**下一个要给的位置**（含）」，`offset` 是该条消息
  正文**已给出的字符数**（Unicode 码点，0 = 整条都还没给）。游标不是本工具编出来的形状、账号不符、
  类型不对一律报 `cursor 无效` 的参数错误，不抛裸异常。
- 新增参数 `cursor`：`search_history` 的 `cursor` **优先于** `before_ts`（游标已含位置，调用方沿用首页的 `before_ts` 也无妨，不为此报错）；`get_message_context` 的
  `cursor` 必须与首次调用**同一组** `msg_key` / `at`（游标位置须落在那条消息 / 那一分钟里，否则报参数错误）。

### 2. 常规情况保持 `before_ts`

页尾落在**秒边界**上时，行为与 0.6.1 完全相同：只给 `next_before_ts`，旧调用方式（只认
`next_before_ts`）照常工作。预算要切页时**先退到上一个秒边界**（只要这样仍能留下至少一条）；
**只有**页首那一整秒自己就放不下时，才在秒中间切并给 `next_cursor`。用例层仍把页尾那一秒取全
（`limit` 仍可被整秒超出，体积预算才是硬上界），这样 MCP 层才有完整的一秒可供按预算切分。

### 3. 单条超长消息可续读分段

页内第一条消息自己就超预算（或续读时剩余部分仍超预算）时，只给它正文的一段：条目带
`content_range: [起, 止, 总]`（码点偏移，`止 == 总` 即末段），`next_cursor` 的 `offset` 指向续读起点。
段边界取「整份响应刚好放得下的最大长度」（按最终序列化判定，含 JSON 转义与 hint），不拆代理对；
各段首尾相接即原文，无损。

### 4. 字段与动作

- `truncated: true`：没取全（沿用，所有会截断的工具通用）。
- `over_budget: true`（只在为真时出现）：**同一秒 / 一整分钟目标 / 单条消息正文**这个本该整块给出的单元
  自己超出预算，已按游标分页或分段；此时必有 `next_cursor`，`hint` 点明「传 cursor=next_cursor 续取」
  （`search_history` 另点明「不要改用 before_ts，会漏掉本秒剩余」）。
- 页尾在秒边界时仍是 `next_before_ts`；两者**不同时给**。
- `get_message_context`：目标先于邻居（目标轴权重远大于邻居轴）；邻居按「离目标越近越优先」舍弃，
  舍弃数写进 hint（沿用）；续读页（带 `cursor`）不再给 `before` 邻居，`after` 邻居只在目标取尽的那一页给。
  一分钟内目标多于 50 条的旧上限不再「静默改成 after 邻居」，同样走 `next_cursor` 续取。
- 目标定位不丢：目标恒带 `target: true` 与 `msg_key`，续读页同样。

### 5. 上界与正确性

- 响应体积上界：每一页**最终序列化**（`for_agent` + 紧凑 JSON）满足 `est_tokens ≤ 18000` 且
  `len ≤ 40000`——判定用 `mcp_budget.fit_axes` 对整份响应渲染（含 `next_cursor` / hint / `content_range`），
  不是估算累加。唯一例外是固定信封（chats / degraded 等）自身超预算，这不由本 ADR 处理。
- 不重不漏：每页末尾的位置（秒边界或游标）与下一页起点逐条相接；测试用随机同秒聚集 + 随机长度逐页翻完，
  拼回的序列与基准逐条一致、段拼回原文逐字一致。
- 读取窗口有界：`search_history` 每页最多读「`limit` 条 + 页尾那一秒」；`get_message_context` 每页最多
  50 个目标 + 各 ≤10 个邻居；游标续读从游标位置起读，不会回头扩窗。

## 后果

- **兼容性**：旧调用（只用 `before_ts` / `next_before_ts`）在同秒不超预算时逐字节不变；同秒超预算时
  不再返回超大响应，而是给 `next_cursor`（新字段）。只认 `next_before_ts` 的旧客户端在这种情形下会看到
  `truncated: true` 而没有 `next_before_ts`——`hint` 与 instructions 已写明改传 `cursor`。
  这是有意的：旧行为的「整秒必给全」就是 6.6 万字符的成因。
- `mcp_budget.whole_second` 已删除：`get_recent_messages` 同样改用 `fit_axes` + 复合游标（Phase 05 遗留缺陷修复，
  `usecases.recent_messages(cursor=)`，位置全序同上；`docs/audit/quality-05-mcp-performance.md`）。
- 新增用例参数 `usecases.search_history(cursor=)` / `usecases.message_context(cursor=)` 与
  `retrieval.get_context_at(resume=)`；CLI 不变。
- 复合游标只对内（用例）编码解码，格式视为不透明、可演进；前缀留作版本，换格式时旧前缀直接按无效处理
  （游标只在一次翻页里有效，不留兼容）。

## 备选方案

- **只在整秒外加一道硬上限（截掉超出的、不给续取）**：满足体积上界，但静默丢消息，违背「不漏」。
- **只用 `before_ts`，把同秒的细分量放进 `next_before_ts` 的小数部分**：不改参数，但微信的 `ts` 是整秒、
  同秒顺序靠 `local_id`，小数部分得编码 `local_id` + 消息身份，既不直观也不可校验；且 `before_ts` 的值域校验
  （int64）与既有文档都要破例。
- **`limit` 严格生效（`limit=1` 只给 1 条，同秒其余全靠游标）**：最简单，但会让只认 `next_before_ts` 的旧调用方
  在**不超预算**的同秒场景下也漏数据；本方案只在预算逼迫时才切开一秒。
- **为 `get_message_context` 另做时间窗分页参数（`after_ts` / `limit`）**：与 `get_recent_messages` 重叠，
  且「目标定位」要靠两次调用拼；复合游标直接沿用同一组参数续读。
