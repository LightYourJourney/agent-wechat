# MCP 使用效率：测量方法、优化与对比

> 最近三轮优化见 [§15 第七轮优化](#15-第七轮优化联系人瘦身名字解析连接与等待开销2026-12-14)、[§16 第八轮](#16-第八轮候选截断不再静默hybrid-单路命中省掉-sourcesranks2026-12-14)和 [§17 第九轮（Phase 05）](#17-第九轮phase-05工具定义返回形态与预算渲染开销2026-12-21)；此前独立复核与跨客户端复测见 §13、§14。覆盖 Claude Code、Codex CLI 和 Python MCP SDK。
> 评测使用合成聊天记录，MCP 数据目录独立。真实客户端请求会消耗模型额度。
>
> **怎么读本文的数字**：本文是**按轮次累积的历史记录**，每一节的数字属于**那一轮当时的代码状态**（节标题带日期的以日期为准；
> §1–§8 没有日期，对应 2026-11-24 起的前三轮，早于 0.5.0）。后来的轮次改过工具描述、返回形态与预算算法，所以**旧节里的「前 / 后」
> token 与延迟不代表当前版本**——当前值以最后一节（§17，2026-12-21，Phase 05）与你自己重跑 `scripts/mcp_bench.py`
> 的结果为准。测量环境：合成库（默认 20 个会话 × 1500 条；§4.4 / §9 为 30 万条），Claude Code `/context` 与 Codex CLI 的客户端版本以各节所记为准，
> **没有逐节统一记录机型**（作者本机为 Apple M3 / 16 GB，见 [audit/phase-03-acceptance-report.md](audit/phase-03-acceptance-report.md) §1，但本文各节未逐一核对是否同机）。
> 版本与日期对照：0.1.0 = 2026-09-10，0.5.0 / 0.6.0 = 2026-12-18，0.6.1 = 2026-12-20（[CHANGELOG.md](CHANGELOG.md)）。

## 1. 怎么测

| 维度 | 工具 | 说明 |
|---|---|---|
| 工具定义的 token | Claude Code `/context` | `claude -p "/context" --strict-mcp-config --mcp-config <cfg>`，读「MCP tools」与「MCP server instructions」两项。这是客户端实际计入上下文的数，不是估算 |
| 定义与返回值的字符数、server 冷启动、单次调用延迟 | `scripts/mcp_bench.py` | 在临时目录里用测试夹具造一份**加密**的合成微信库（默认 20 个会话 × 1500 条，`--chats/--per-chat` 可调），先跑导出建索引，再经 SDK 的 `call_tool` 逐个调用（每个工具调 5 次，取中位数） |
| 返回值实际占多少 token | 单次探针 | `claude -p` 让模型只调一次某个工具，比较第 2 次请求与第 1 次请求的输入 token 之差（差值 = tool_use + 工具结果） |
| 工具选择与多轮成本 | `scripts/mcp_agent_eval.py` | 6 个典型任务，每个跑 2 次，跑在合成库上。只开放 agent-wechat 的工具（`--tools ""`），并关掉本机 hooks（`disableAllHooks`，否则压缩大输出的插件会改写工具结果）。统计调用序列、轮数、输入 token（含缓存读写）与耗时。会调用真实模型、产生费用 |

```bash
uv run --frozen python scripts/mcp_bench.py --json /tmp/bench.json
uv run --frozen python scripts/mcp_agent_eval.py --model sonnet --reps 2 --json /tmp/eval.json
```

## 2. 发现的瓶颈

1. **工具定义是每个会话的固定开销**。只要配置了本 server，即使会话跟微信无关，Claude Code
   也会把 15 个工具的定义全部载入，合计 11.2k token。主要来自三处：
   - **描述**：大段实现史与实测轶事（「实测 0.005%」「用户 2026-09-16 裁定」「spec 裁定 5」等）；
     同一条约定在多个工具里重复（contact 怎么填、out_dir 放行范围、degraded 是什么）；
     docstring 的 4 格缩进也原样进了描述。
   - **inputSchema**：pydantic 给每个参数自动生成 `title`（如 "Contact"、"list_contactsArguments"），
     这些字段在参数名之外不提供任何信息。
   - 单个工具最重的是 `get_message_parts` 与 `get_message_media`，各约 1.6k token。
2. **引导语句造成多余的往返**。server instructions 原文是「先 get_account_status 确认账号；
   用 list_contacts 把人名解析成 username」，`get_account_status` 的描述里也写着「读取任何消息前应先调用
   本工具」。可是每个工具的 `contact` 都能直接接受名字（重名时返回 `need_confirm`），未登录时也会直接报错
   并给出 hint。Sonnet 在 12 次运行中有 9 次先调 `get_account_status`、6 次先调 `list_contacts`，
   平均每个任务 2.42 次工具调用，而理想值约 1.2 次。
3. **返回值是 `indent=2` 的 JSON**。SDK 默认把 dict 结果缩进 2 格再序列化，换行与缩进都要计 token。
   50 条消息的 `get_recent_messages` 约 6.5k token。Claude Code 对有 structuredContent 的工具
   （`list_contacts`、`get_task_status`）用的是紧凑形态，其余工具拿到的都是缩进版。
4. **`get_message_media` 不给 keys 时扫的是整个账号**。查询条件是 `chat_md5`，这一列上没有索引，
   规划器为了 `ORDER BY ts` 选了 `idx_msg_ts (account, ts)`，于是把整个账号的消息倒序扫一遍：
   30 万条约 106ms，并且随索引总量线性增长。
5. **「索引为空」提示的判定做了三次全表扫描**。`index_ready()` 为了得到一个布尔值调用了
   `store.counts`（`count(*)`、`count(DISTINCT)`、`max`），30 万条约 23ms。

测过但不是瓶颈的：server 冷启动（initialize 约 330ms，其中 MCP SDK 自身的 import 约 240ms，
本项目的模块约 65ms）、`tools/list` 约 1.7ms，以及其余各工具的单次调用（30 万条下都在 10ms 以内）。
与模型一轮往返所需的数秒相比，这些都可以忽略。

## 3. 改了什么

改动都只涉及传输形态或文案，工具名、参数、默认值、返回键都没有变：

| 改动 | 位置 | 说明 |
|---|---|---|
| 精简工具描述 | `mcp_server.py` 各工具 docstring | 保留选用与调用所需的要点：做什么、什么时候用、与相近工具怎么分工、前置条件、参数语义、返回键、容易误读的口径（如「gone 是常态」「media_failed 计次数」）、网络与隐私警示。删掉实现史与实测轶事，这些在 TOOLS.md 里仍有完整版 |
| 通用约定集中到 instructions | `mcp_server._INSTRUCTIONS` | contact 的写法与 `need_confirm`、不必先调 `get_account_status`/`list_contacts`、account 的默认值与例外、错误与 degraded 信封、msg_key、索引前置、正文不可信、out_dir 放行范围。这些在 instructions 里写一次，客户端每个会话只载入一份 |
| 去掉 schema 里自动生成的 `title` | `_Server.list_tools` | 类型、默认值、必填项一项不少。名叫 `title` 的参数不受影响（有专门的测试） |
| 描述去缩进 | `_Server.list_tools` | `inspect.cleandoc` |
| 返回紧凑 JSON | `_Server.call_tool` | `indent=2` 改为 `separators=(",", ":")`，中文不转义。`json.loads(content[0].text)` 得到的 dict 逐键相同；structuredContent 不动；非 JSON 文本（SDK 的参数校验错误）原样保留 |
| 媒体查询走主键区间 | `usecases.message_media` | 用会话的 `msg_key` 前缀区间走主键索引，加上 `+m.account` 避免规划器选 `idx_msg_ts`；列谓词照留，答案不变 |
| `index_ready` 只问「有没有」 | `usecases.retrieve.index_ready`（现为按账号的 `index_state`，仍是 `EXISTS`，且只在答案为空时才查） | 改为 `SELECT EXISTS(SELECT 1 FROM messages)` |
| Skill / 文档里的流程 | `skills/wechat-reply`、USAGE.md、TOOLS.md §1 | 去掉「先 `list_contacts`」这一步，直接用名字调 `get_recent_messages`，重名时再让用户选。补充检索时优先用 `search_messages` 取片段 |

## 4. 前后对比

### 4.1 工具定义（Claude Code `/context`，每个会话固定计入）

| 工具 | 前 | 后 |
|---|---:|---:|
| get_message_parts | 1.6k | 576 |
| get_message_media | 1.6k | 634 |
| export_chat_media | 1.2k | 639 |
| export_chat | 1.1k | 552 |
| export_moments | 1.1k | 612 |
| search_messages | 909 | 545 |
| semantic_search | 602 | 370 |
| search_history | 530 | 355 |
| build_vector_index | 503 | 343 |
| get_message_context | 487 | 314 |
| get_recent_messages | 434 | 252 |
| export_full_history | 368 | 300 |
| list_contacts | 315 | 264 |
| get_account_status | 279 | 199 |
| get_task_status | 165 | 127 |
| **MCP tools 合计** | **11.1k** | **6.1k** |
| MCP server instructions | 124 | 588 |
| **合计** | **≈11.2k** | **≈6.7k（−40%）** |

字符数（`mcp_bench.py`）：描述从 10,469 降到 4,794，inputSchema 从 6,248 降到 4,480。
每个 API 请求的基础输入（探针，不含内置工具）从 18,275 降到 13,679 token，每轮少约 4.6k。

### 4.2 返回值（同一份合成库，同样的参数）

| 调用 | 字符数 前 → 后 | 实际 token（探针差值）前 → 后 |
|---|---|---|
| get_recent_messages（50 条） | 11,931 → 9,011（−24%） | 6,543 → 5,530（−15%） |
| search_history（20 条） | 8,677 → 6,377（−27%） | 4,484 → 3,651（−19%） |
| search_messages（keyword，20 条） | 8,272 → 5,737（−31%） | 4,192 → 3,350（−20%） |
| get_message_context | 1,444 → 1,130（−22%） | — |
| get_account_status | 393 → 314（−20%） | 305 → 约 262 |
| list_contacts | 2,576 → 2,101（content 块） | 1,066 → 1,066（Claude Code 读的是 structuredContent，本来就是紧凑形态） |

### 4.3 Agent 端到端（6 个任务 × 2 次，合成库）

| 指标 | Sonnet 前 | Sonnet 后 | Haiku 前 | Haiku 后 |
|---|---:|---:|---:|---:|
| 平均工具调用次数 | 2.42 | **1.42** | 2.08 | **1.33** |
| 平均轮数 | 3.42 | 2.42 | 3.08 | 2.33 |
| 输入 token 合计（含缓存读写） | 629,209 | **386,208（−39%）** | 648,087 | **420,043（−35%）** |
| 单任务输入 token 中位数 | 54,705 | 29,390 | 56,616 | 32,910 |
| 单任务耗时中位数 | 6.1s | 5.5s | 7.3s | 6.9s |
| 期望工具命中率 | 100% | 100% | 100% | 100% |
| 答案关键词校验 | 4/4 | 4/4 | 4/4 | 4/4 |

调用序列的变化（Sonnet）：「我和张三聊了什么」从 `get_account_status → list_contacts →
get_recent_messages` 变成 `get_recent_messages` 一步；「找提到报销的消息」从
`get_account_status → search_history` 变成 `search_messages` 一步，返回的是片段，比全文小。

费用这一项（`total_cost_usd`）没有放进表里。它主要由提示缓存的写入决定，而每次评测之前缓存是冷是热
并不受控制，前后两轮的费用因此不能直接比较。

### 4.4 延迟（`mcp_bench.py`，30 万条合成消息）

| 调用 | 前 | 后 |
|---|---:|---:|
| get_message_media（整会话） | 106ms | 4.3ms |
| index_ready（「索引为空」提示的判定） | 23ms | <0.1ms |
| 其余工具 | 1–8ms | 不变 |
| server initialize / tools/list | 330ms / 1.7ms | 不变 |

## 5. 兼容性

以下是第一轮的情况；第二轮改了 msg_key 的显示形态、加了字段和参数，见 §7。

- 工具名、工具数（15）、参数名、类型、默认值、必填项都没有变（`tests/test_tools_doc.py`
  逐项对照 TOOLS.md），返回 dict 的键与值也没有变。
- 返回文本仍是合法 JSON，`json.loads` 的结果与之前完全相同；变化的只有空白字符。
  把返回文本当字面串做逐字比较的客户端会看到不同，项目内没有这种用法。
- 依赖 `content` 分块的客户端：返回列表的工具（`list_contacts`、`get_task_status`）仍是
  一个元素对应一个块，structuredContent 不变。（`list_contacts` 后来接入篇幅预算，改为返回
  `{contacts, truncated, …}` 对象，见 TOOLS.md §2。）
- 不读 server instructions 的客户端会少看到跨工具的通用约定，但工具本身的行为不变：
  名字照样能用，重名时照样返回 `need_confirm`。Claude Code 会载入 instructions（`/context`
  里那 588 token 就是）。
- 测试：`tests/test_mcp_efficiency.py` 覆盖 schema 无 title 且其余项不变、描述的体积预算、
  instructions 里的各条约定、紧凑 JSON 与原 dict 等价、非 JSON 文本原样保留、端到端信封；
  `tests/test_usecases_media_link.py` 覆盖整会话媒体查询的执行计划与会话隔离。

## 6. 回归护栏

`test_descriptions_are_dedented_and_within_budget` 把「描述 + inputSchema」的总字符数限定在 10,500
以内。给工具补内容是允许的，但请有意识地调高这个预算，并在本文记一笔，
不要悄悄把每个会话的固定开销涨回去。第四轮与全量审查修复之后实测为 9,864（2026-11-26），2026-12-01 复测为 9,923；
之后逐步涨到 10,499（贴着护栏）。2026-12-09 精简各工具描述里与 TOOLS.md 重复的口径（只留参数含义、关键约束与
出错怎么办），同时给 `get_message_media` 加了翻页参数（现为 `cursor` / `next_cursor`）、给三个点读工具补了截断说明，
实测 9,418，护栏不变；2026-12-16 第三/四轮审查后（含 `list_contacts` / `need_confirm` 的 `untrusted` 与描述校正）
复测为 6,873，护栏仍为 10,500。

## 7. 第二轮：短 msg_key、可读时间、翻页与按需加载

第一轮留下的前四个问题，第二轮按你的选择处理了（2026-11-25）：

| 问题 | 处理 | 兼容性 |
|---|---|---|
| msg_key 太长（约 80 字符） | MCP 返回的 `msg_key` / `ref_msg_key` 改成短形态 `<chat_md5 前 8 位>:<local_id>:<create_time>`，约 22 字符（`messages.short_key`）。account 由 account 参数补出，shard 靠 create_time 区分。收到短键时 `store.resolve_msg_key` 先按 `(account, ts)` 查 messages，查不到再查 `msg_parts` / `msg_extras` / 排除清单，候选逐段核对，多条报错不猜 | 字段名不变；完整 5 段键、v10 前的 4 段旧键照收；存储、墓碑、CLI 输出、导出产物都还是完整键。按 `\|` 拆 msg_key 的外部代码会受影响（仓库内没有） |
| 只有 unix 秒 | 每条消息在 `time` / `ts` 后补 `when`（本机时间，`YYYY-MM-DD HH:MM`），时区写进 instructions | 只加字段 |
| 200 条接近客户端 25k 上限，500 条一定被拒收 | `get_recent_messages` 按粗估 token 设预算（13k 粗估，约合 17–18k 实际）。超出时丢掉最早的部分，返回 `truncated: true` 与 `next_before_ts`；新增可选参数 `before_ts` 往前翻页 | 默认 50、上限 500 不变；只加参数和字段；没超预算时与原来一样，多一个 `truncated: false` |
| 冷启动 | `agent_wechat/__init__` 不再在 import 时载入 CLI；`vector` 的 `sqlite_vec`（带 numpy）改成用到时才载入 | 行为不变 |

### 7.1 对比（同一份合成库，Claude 实测 token：探针第 2 次请求与第 1 次请求的输入之差）

| 调用 | 第一轮后 | 第二轮后 |
|---|---:|---:|
| get_recent_messages（50 条） | 5,530（9,011 字符） | **4,437（−20%，7,879 字符）** |
| get_recent_messages（200 条） | 21,700（35,856 字符，离 25k 上限只剩 3k） | **17,307（−20%）**，200 条全在、未截断 |
| get_recent_messages（500 条） | 约 54k，客户端拒收 | 截到最新的约 200 条（约 17k），`truncated: true` + `next_before_ts` |
| search_history（20 条） | 3,651 | **3,286（−10%）** |
| search_messages（keyword，20 条） | 3,350 | **2,985（−11%）** |

两次都加上了 `when`，所以表里的节省是短键省下的部分减去 `when` 增加的部分之后的净值。

固定开销（`/context`）：工具定义从 6.1k 增加到 6.2k（`get_recent_messages` 多了 `before_ts` 参数和翻页说明），
instructions 从 588 增加到 676（短键与 `when` 的说明）。合计每个会话多约 0.2k，读一次 50 条消息就省回来了。

冷启动：MCP server 进程载入的模块从 731 个降到 641 个（不再载入 CLI、`sqlite_vec`、numpy）。
测量时机器负载很高（load average 约 50），墙钟时间的波动比差值还大，没有给出可信的毫秒数；同一时段交错测
20 次，import 的 CPU 时间中位数少约 5%。按负载较低时的 `-X importtime` 拆分，这几个模块约占本项目 import
时间的六到七成、server 冷启动的一成左右。

Agent 端到端：见 §7.2。

### 7.2 Agent 端到端（Sonnet，6 个任务 × 2 次）

| 指标 | 第一轮后 | 第二轮后 |
|---|---:|---:|
| 平均工具调用次数 | 1.42 | 1.33 |
| 输入 token 合计（含缓存读写） | 386,208 | 386,306 |
| 期望工具命中率 / 答案关键词校验 | 100% / 4/4 | 100% / 4/4 |

这组任务里大结果很少（最大的是 50 条最近消息），每次请求多出的约 0.2k 固定开销和结果里省下的部分基本抵消，
合计持平。短键的正确性在这里得到了验证：「找机票并给上下文」两次都是 `search_history → get_message_context`
一次成功，模型把短键原样交回，没有出错重试。收益集中在读长历史的场景（200 条少约 4.4k token，500 条从被拒收
变成可用），这组任务没有覆盖。

## 8. 第三轮：账号判定缓存、按会话读名册、预热与消息条目瘦身

按你的选择处理（2026-11-25）。起因是一次本机实况审查：

- `get_recent_messages` 每次都把**全部群**的成员表解析一遍（只为换一个会话的发送者名），还把整张联系人表读一遍
  只为取一个显示名；
- 不带 account 的调用每次都跑 `pgrep` + `lsof` 判定当前账号，约 0.1–0.2 s，是检索类调用耗时的大头；
- 首次混合检索要先花约 4 s 载入语义模型；
- 返回里还有能推导出来的字段。

| 改动 | 做法 | 兼容性 |
|---|---|---|
| 当前账号判定缓存 | `account.status()` 在进程内记住结果：5 s 内不重跑 `pgrep`；pid 没变且不超过 60 s 不重跑 `lsof`。判不出（None）不缓存 | 行为不变；微信重启后 pid 变了会立刻重判，同一进程里切账号最迟 60 s 后重判 |
| 名册只算目标会话 | `reader.roster_for(chat)`：只解析这一个群的成员，只按名单取这些人的联系人行；规则仍是 `roster.build_rows` | 结果与全量名册里该会话那部分一致（测试逐项对比） |
| 显示名只查一个人 | `display_name` 没有现成的全量联系人时，只按 username 查一行 | 规则不变：备注 > 昵称 > username |
| 联系人/名册跨调用复用 | contact.db 的读取结果按库文件与 `-wal` 的 (inode, 大小, mtime_ns) 缓存，微信一写库就作废；记下漂移或降级的那次不缓存（降级说明要每次都带出去）；返回副本 | 行为不变；代价是常驻进程多占几 MB、联系人明文在内存里留得更久 |
| 语义模型后台预热 | server 启动 3 s 后，若装了 fastembed、已有向量索引、模型已在本地，后台线程载好模型并跑一次查询嵌入；**只读本地缓存，绝不下载**；失败静默放弃 | 不用语义检索的会话也会多占一两百 MB 内存 |
| 消息条目瘦身（只改 MCP 形态，CLI 不变） | `get_recent_messages` / `get_message_context`：去掉 `time`（保留 `when`，秒级时间在 msg_key 末段）、`is_self`（自己发的 `sender` 是「我」；对方恰好叫「我」时补 `is_self: false`）、文本消息的 `type`、每条的 `untrusted`（顶层保留）。`search_history`：去掉 `id` / `shard` / `local_id` 与空值。`search_messages`：去掉每条的 `untrusted`、空值，单路模式下去掉 `sources` / `ranks` | **接口变更**：按 `time` / `is_self` / `type` / `id` / `shard` / `local_id` 取值的外部代码要改（仓库内没有）。`before_ts` 翻页改传 `next_before_ts` 或 msg_key 末段 |

### 8.1 对比（合成库）

**速度**：20 个会话 × 1,500 条，外加 230 个群（各 50 人）与 12,800 个联系人，接近真机名册规模；旧版（`2a64309`）
与新版交替各跑两轮，每个工具连调 5 次。测量时机器负载极高（load average 270–370），绝对值偏大、波动也大，
下表只看量级。

| 工具 | 首次调用（旧 → 新） | 5 次中位数（旧 → 新） |
|---|---:|---:|
| get_recent_messages | 387 → **117 ms** | 256 → **46 ms** |
| get_message_parts | 188 → **21 ms** | 195 → **21 ms** |
| get_message_media | 85 → 24 ms | 144 → 38 ms |
| list_contacts | 16 → 12 ms | 13 → 2 ms |
| search_* / get_message_context | 无明显变化（单独交错复测 15 次，差异在噪声之内） | |

基准把 `pgrep` / `lsof` 换成了桩，所以上表不含账号判定。它单独测（真实进程探测，只计时）：`account.status()`
每次 180–230 ms → 首次 120–210 ms、之后 **0.3 ms**。

**体积**（同一份 20 × 1,500 合成库，粗估 token：CJK 按 1、其余 3 字符折 1；上一轮标定过，Claude 实际计数约高
三成五。这次机器负载太高，没有重跑 Claude 实测探针）：

| 调用 | 第二轮后 | 第三轮后 |
|---|---:|---:|
| get_recent_messages（50 条） | 3,238（7,879 字符） | **2,447（−24%，5,504 字符）** |
| get_recent_messages（200 条） | 12,883 | **9,717（−25%）** |
| get_recent_messages（500 条，触发截断） | 留下 204 条 | 同样预算下留下 **274 条** |
| search_history（20 条） | 2,266 | **1,734（−23%）** |
| search_messages（keyword，20 条） | 2,060 | **1,543（−25%）** |
| get_message_context（前后各 2 条） | 413 | **327（−21%）** |

工具定义与 instructions 合计多了约 130 字符（字段说明改写），每个会话多约 50 token。

### 8.2 本机配置（不在仓库里，记在这里备查）

- **context-mode 插件改写了 agent-wechat 的结果**：它的 PostToolUse 钩子匹配所有 `mcp__.*`，大结果被换成一行
  指针、正文存进它自己的本地库，模型只好再调 `ctx_search` 取回。已把 Claude Code 侧的 matcher 改成
  `mcp__(?!agent-wechat__).*`（插件实际生效的目录是全局 npm 安装的那份，升级会覆盖，要重新应用），
  用一个同名的合成 server 实测：agent-wechat 的结果原样到达，其它 server 照旧被接管。
- **OpenCode 默认隐藏 agent-wechat 的工具**：全局配置里一条 `deny`，只在用得到的项目里用项目级 `opencode.json`
  加回 `allow`（权限规则后写的优先）。OpenCode v2 默认走 Code Mode：MCP 工具不直接列给模型，而是放在 `execute`
  工具的目录里，经它调用——所以省下的是目录里的那部分，比全量工具定义（约 6.9k token）少。也因为 Code Mode，
  context-mode 的 OpenCode 插件看到的是 `execute` 的输出，不是 agent-wechat 工具本身的结果，按工具名排除无从下手。
- **Claude Code 的工具延迟加载没生效**：shell 配置里导出了 `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1`，它会
  关掉 tool search，`ENABLE_TOOL_SEARCH=true` 也压不住（调试日志 `ENABLE_TOOL_SEARCH=true, result=false`），于是每个
  会话都全量下发全部 MCP 工具定义。去掉这一行后 `/context`：MCP 工具预载 527 token，其余 19.1k 改为按需加载。

## 9. 第四轮：注解、长轮询、统一体积预算（2026-11-25）

### 9.1 审计结论（合成库基线，`scripts/mcp_bench.py`，机器空闲时测）

- **服务端延迟已经不是瓶颈**：20 会话 × 1.5 万条上，各工具中位数 0.2–6 ms；冷启动 `initialize` 约 0.3–0.6 s。
  真机慢在读微信库（克隆 + 解密），第三轮已处理 contact.db 那部分。
- **固定开销**：Claude Code 开着工具搜索时，会话开头只载入 server instructions（`/context` 实测 691 token），
  15 个工具定义（6.3k）全部按需加载。instructions 里的通用约定是第一轮从 5 个工具描述里收拢来的，拆回去
  会在加载时重复计费，这轮不动。
- **动态开销里真正的风险是大结果**：`search_history` 不设体积上限，`limit=300` 时返回 64,160 字符——超过 Claude Code
  对单个工具结果的 5 万字符上限，整份结果会被存到文件、模型只拿到一个文件路径。`semantic_search` 同理（上限 50 条完整正文）。
- **往返次数**：长任务只能靠反复调 `get_task_status` 轮询，每次轮询都是一轮完整的模型往返（重读整段上下文）。
- **没用上的协议能力**：工具没有注解。Claude Code 文档写明会把 `readOnlyHint` 的工具与其它只读调用并行执行。

### 9.2 改了什么

| 改动 | 位置 | 兼容性 |
|---|---|---|
| 工具注解：10 个只读工具 `readOnlyHint`，其余 5 个写本地文件的工具带 `idempotentHint` 等写类注解——可能联网的（`export_chat_media`、`export_moments`、`build_vector_index`）另带 `open_world_hint=True`；其中 `build_vector_index` 单独标 `destructiveHint: true`、`idempotentHint: false`（`rebuild=true` 会清空向量索引） | `mcp_server.py` 的注解常量（`_READ_ONLY` / `_IDEMPOTENT` / `_IDEMPOTENT_NET` / `_DESTRUCTIVE_NET`） | 只加 `annotations` 字段（给客户端的元数据；`/context` 的增量与新参数说明的增量相符） |
| `get_task_status(task_id, wait=0)`：任务还在跑时最多等 `wait` 秒（上限 60），一结束立即返回 | `mcp_server.get_task_status` | 新参数默认 0 = 旧行为；同步工具跑在 SDK 线程池里，等待不挡别的调用（有测试） |
| 完整正文类工具共用一个体积预算：18k token（按字符类别估算，见 §9.4）且 ≤4 万字符，同时低于 25k token 与 5 万字符两道上限（0.5.0 起预算与传输形态拆入 `mcp_budget.py`） | `mcp_budget.fit_budget` / `mcp_budget.est_tokens` / `mcp_budget.whole_second` | 中文会话的截断位置与旧的「13k 粗估」基本相同；英文、链接、emoji 多的会话会更早截断（以前会被低估） |
| `search_history` 超预算时丢掉较旧的命中，返回 `truncated: true` 与 `next_before_ts`；新增 `before_ts` 参数续搜（核心的 `search.search` 本来就支持） | `mcp_server.search_history`、`usecases.search_history` | 新增 `truncated`（总是有）、`before_ts`；`total` 仍等于本次返回条数 |
| `semantic_search` 超预算时只留最相近的，返回 `truncated` / `omitted` / `next_offset`；新增 `offset` 参数翻页（0–1000，再大明确报错；后改为 offset+limit≤4096） | `mcp_server.semantic_search`、`usecases.semantic_search`、`vector.semantic_search` | 新增参数与字段 |
| `get_message_parts` 恒返回 `unanswered`、`get_message_media` 给了 keys 时返回 `unanswered`：没答的 key 原样列出，不再静默略过 | `usecases.message_parts` / `message_media` | 新增字段 |
| MCP 后台预热增加读微信库的一次性工作：常用库的密钥预派生（只读各库第 1 页的 salt）、home 目录与 Time Machine 检查、联系人表进缓存 | `usecases.warm_up`、`reader.MessageReader.prewarm_keys`、`decrypt.prewarm_keys`、`mcp_server._warm_up` | 只在 `main()` 起的后台线程里跑，失败静默 |
| `get_recent_messages` / `search_history` / `semantic_search` 顶层补 `"untrusted": true` | 同上 | 新增字段；与 `search_messages` / `get_message_context` 一致 |

**评估后放弃的**：

- 给常用工具打 `anthropic/alwaysLoad`：省一次 ToolSearch，但 agent-wechat 是用户级配置，每个会话（大多与微信无关）
  都要多付约 700 token。
- 把 out_dir、build_vector_index 等工具专属约定从 instructions 挪回工具描述：省下的常驻 token 会在加载工具时按 4–5 份重复付回来。
- MCP progress notifications 与 tasks 扩展：导出类工具本来就立即返回 task_id，进度通知无处可发；tasks 扩展在
  Claude Code 里要求请求方显式携带，覆盖面不如一个 `wait` 参数。
- `search_messages` 内联上下文：两阶段披露（先片段、再按需取原文）是有意的设计，内联会让每条命中都付上下文的 token。

### 9.3 对比（合成库 20 × 1,500；新旧版交替各跑两轮）

| 场景 | 改前 | 改后 |
|---|---:|---:|
| `search_history`（limit=300） | 64,160 字符，**超过客户端 5 万字符上限、被转存为文件** | 约 3.3 万字符，留下最新的一批 + `next_before_ts` |
| `search_history`（默认 20 条） | 4,323 字符 | 4,358（多了 `truncated` / `untrusted` 两个字段） |
| `get_recent_messages`（50 条） | 5,504 | 5,521（多了 `untrusted`） |
| 全量重导出（3 万条，约 0.5–3 s）查到结束要调 `get_task_status` 的次数 | 2（按 Agent 每轮约 3 s 轮询） | **1**（`wait=60`） |
| 常驻进程第一次读微信库（6 分片、230 群、1.28 万联系人，`--shards 6`） | 172–317 ms | 预热后 **19 ms** |
| 工具定义（`mcp_bench` 粗估，旧口径） | 4,808 | 4,914（+2.2%：`wait`、`before_ts`、`offset` 三个参数；截断怎么续读不写进描述，只在真截断时随结果给 `hint`） |
| 会话开头常驻（工具搜索开启时，只有 instructions） | 691 | 691 |
| 冷启动 `initialize`（交错 3 次，负载 90–140） | 0.58–1.60 s | 0.65–1.10 s（噪声内） |

轮询次数省下多少取决于任务时长：真机全量导出要数分钟到数小时，旧做法每 3–5 秒一轮往返，`wait=60` 每分钟一轮。

### 9.4 token 估算的标定

旧估算（中文按 1、其余 3 字符折 1）在合成工具结果上比 Claude 实际计数低约三成，遇到 emoji 会低到 1/8。
用 7 段合成文本各调一次 Sonnet、读回 `usage.input_tokens`（减去空提示的基数）：

| 文本 | 实际 token / 字符 | 新估算 / 实际 |
|---|---:|---:|
| 中文句子 | 1.09 | 1.01 |
| 英文单词 | 0.35 | 1.14 |
| 十六进制串 | 0.65 | 0.96 |
| 带参数的链接 | 0.47 | 1.11 |
| emoji | 2.58 | 1.01 |
| `get_recent_messages(limit=500)` 的完整结果 | 17,746 token | 1.02 |
| `search_history(limit=300)` 的完整结果 | 18,115 token | 0.97 |

新估算按字符类别给权重：ASCII 数字 0.75、其余 ASCII 0.4、其余 BMP 字符（中文等）1.1、BMP 以外（emoji）2.6。
数字权重有意偏高，给十六进制串留余量。估算在服务端每次约 1 ms（4 万字符）。

### 9.5 真机剖析（只计时，不输出内容）

真机 6 个分片（5–238 MB），读的是当前账号，脚本只打印耗时、条数与分片体积：

- `get_recent_messages`（50 条）预热后 15–24 ms；500 条 30–200 ms。
- 常驻进程**第一次**读微信库要 0.54–0.66 s：逐库 PBKDF2（约 66 ms/库，一次调用开 6–8 个库）、首次
  Time Machine 检查（`tmutil` 子进程约 80 ms）、整张联系人表（约 70 ms）。后台预热把它们提前做掉后，
  首调 **0.16–0.20 s**（交错 3 次）。预热本身在后台约 1.4–1.8 s，在 server 起来 3 秒后开始。
- 剩下的大头是目标会话的群名册（约 70 ms，与会话有关，无法预热）和逐库打开时解析 `sqlite_master`。
- `before_ts` 落在很早的时间（如一年前）时，**每一页**都要 0.32–0.41 s：比它新的分片里，这个会话的表都要整表扫一遍
  （微信的 `Msg_` 表在 `create_time` 上没有索引），往前翻页时这些分片每页都要重扫。§9.7 处理了它。

### 9.6 真实模型评测（`scripts/mcp_agent_eval.py`，合成库）

8 个任务 × 2 次，新旧 server 各一遍（旧版用 `--server-src` 指到改动前的源码）。新增两个任务：「全量重新导出、
等完成后报条数」与「分别看看张三和同事1 最近聊了什么」。每次运行记录发起工具调用的**模型回合数**（同一回合里的多个
调用即模型并行发出）。

| | Sonnet 旧 | Sonnet 新 | Opus 旧 | Opus 新 |
|---|---:|---:|---:|---:|
| 期望工具命中 | 16/16 | 16/16 | 16/16 | 16/16 |
| 答案关键词 | 6/6 | 6/6 | 6/6 | 6/6 |
| 平均工具调用 | 1.88 | 1.81 | 1.75 | 1.75 |
| 输入 token 合计 | 611,755 | 589,510 | 605,200 | 604,804 |
| 名义费用 | $0.48 | $0.49 | $0.98 | $0.95 |
| 长任务里 `get_task_status` 带 `wait` | 0/2 | 2/2 | 0/2 | 2/2 |

- **两个模型都会主动用 `wait=60`**（描述里只在导出类工具写了一句「用 get_task_status(task_id, wait=60) 等它结束」）。
  合成库的全量导出 1–3 秒就完，旧版第一次查也已经结束，所以这里两边都只查了一次；把导出拉长到 20 秒的结果见 §9.7。
- **并行**：两边的模型都把「张三」「同事1」两个调用放在同一回合里发出（第三个调用是「同事1」撞上 同事10–19 的
  `need_confirm` 之后的补查）。`readOnlyHint` 管的是 Claude Code 能不能**同时执行**它们，`stream-json` 看不出执行
  是否重叠，§9.7 的减速评测在 server 侧记下起止时刻，证实了这一点。
- **token**：同一工具路径的任务上，新版每次运行多约 290 token（约 1%），来自三个新参数的定义（每个请求都带）。
  合计的差异主要来自模型的路径选择（如新版两次「分别看看」都传了 `limit=30`），不是 server 改动的直接结果。
- 本轮评测（含 §9.4 的标定调用）名义费用合计约 $3.9。

### 9.7 遗留问题的收尾

**往前翻页时跳过已知为空的分片**（`reader.MessageReader.recent`；0.8.0 起记录归 `shard_hints.ShardHints`）。常驻进程记下「这个分片里，这个
会话没有早于 X 的消息」（没有这张表记作无穷大），键是分片库与 -wal 的 (inode, 大小, mtime)（与联系人缓存同一个
`private.file_sig`）加会话 md5。往前翻页时 `before_ts` 只会越来越小，第二页起比它新的分片就不再打开。库一变签名就变，
旧记录不再命中（有测试：较新的分片里补进一条更早的消息，下一次照样读到）。

| 真机，同一个会话（交错 2 次） | 跳到一年前 | 再往前三页 |
|---|---:|---:|
| 改前 | 348–406 ms | 每页 321–371 ms |
| 改后 | 324–339 ms | 每页 **3–5 ms** |

第一次跳过去仍要整表扫一遍：比 `before_ts` 新的分片里有没有更早的消息，不扫是不知道的。`sort_seq` 有索引、约等于
`create_time × 1000`，但「约等于」当过滤条件会静默漏消息，没用它。

**减速评测**（`mcp_agent_eval.py --slow`）。server 每个调用前多睡 0.3 s、导出每批多睡 1 s（全量导出约 20 s，接近
真机），并记下每个调用的起止时刻，算出同一时刻最多有几个调用在执行（`max_concurrency`）。只跑长任务与并行两个任务，
新旧 server、Sonnet 与 Opus 各 2 次：

| | Sonnet 旧 | Sonnet 新 | Opus 旧 | Opus 新 |
|---|---:|---:|---:|---:|
| 长任务：`get_task_status` 调用次数 | 6, 6 | **1, 1** | 5, 4 | **1, 1** |
| 长任务：输入 token | 110,764 / 110,873 | **40,526 / 40,454** | 96,547 / 96,574 | **54,767 / 54,699** |
| 并行任务：`max_concurrency` | 1, 1 | **2, 2** | 1, 1 | **2, 2** |
| 答案关键词（长任务） | 2/2 | 2/2 | 2/2 | 2/2 |

- 导出要 20 秒时，旧版模型每轮查一次（Sonnet 6 次、Opus 4–5 次），新版一次 `wait=60` 就等到结束，长任务的输入 token
  少 43–63%。
- 旧版里模型虽然在同一回合发出了两个调用，Claude Code 却**一个接一个执行**（`max_concurrency` = 1）；带了
  `readOnlyHint` 之后两个调用**同时执行**（= 2）。这证实了注解的作用。
- 这次评测名义费用约 $1.2。

### 9.8 预算算法与同秒超预算的修正（ADR-0005，04-A / 04-B）

- **`fit_axes` 不再假设「条数越少响应越短」**：没留全时多出 `truncated` / `hint` / `omitted_*` / `next_cursor`，
  可能比少放的那几条更长（外部审查的反例：375 个未命中键全放得下，少放 1 个反而超预算，旧算法停在 373）。
  现在先判全量，再按「留全 / 没留全」两种形态分区域扫前沿；用真实渲染器（media / parts）与穷举参考实现差分验证。
  `bench_media_budget.py`（500 keys）完整序列化 457 → 约 426 次，门槛仍是 600、没有调高。
- **同一秒 50 条 × 约 1200 汉字**（合成数据，预算 18000 token / 4 万字符）：`search_history(limit=1)` 与
  `get_message_context(at=该分钟)` 过去各返回全部 50 条（约 6.6 万字符 / 6.9 万估 token，超过 Claude Code 5 万字符上限）；
  现在每页 ≤ 1.7 万字符 / 约 1.7–1.8 万估 token（前者 12 条一页、共 6 页，后者含 2 条前文邻居共 4 页），
  `over_budget` + `next_cursor` 续取，翻完与基准逐条一致。
- 常规（页尾在秒边界、整秒放得下）逐字节不变，仍只给 `next_before_ts`；只有页首整秒自己放不下才在秒中间切页，
  单条超长消息按码点分段（`content_range`）。`get_recent_messages` 同样的同秒超预算当时尚未接入游标（后来接入了，见 §17.5）。

## 10. 剩余问题

- **短键依赖本地索引**：短键要靠索引（或 `msg_parts` / 排除清单）换回完整键。`get_recent_messages` 直接读微信库，
  返回的消息可能还没导出；这时把它的短键交给 `get_message_context` 会答「找不到」——不过完整键在这种情况下
  本来也找不到（这个工具读的是索引），`get_message_media` 也一样。只有 `get_message_parts` 例外：
  它原来能凭完整键查到「已回填、未导出」的消息，现在凭短键也能查到（走 `msg_parts` 那一支），没有退步。
- **体积预算仍是估算**（§9.4，标定于 Sonnet 的计数）：合成结果上误差 ±4%，英文偏高约一成四；没有本地分词器，
  不是硬保证。18k 的预算离 25k 上限留了约三成。
- **`get_message_context` 的 sender 来自索引里的名册**，与 `get_recent_messages`（实时读微信库的名册）不是同一来源，
  名册刷新前可能还是 wxid。这是原有行为，这轮没动。
- **每次读微信库都要先克隆、再解密打开**（`get_recent_messages` 至少开 contact.db 与若干分片）。密钥派生已缓存、
  首调前预热（§9.5）；连接本身没缓存——分片随消息变化，失效判断复杂，而预热后单次调用已在 20 ms 上下。
- **`get_recent_messages` 的 `before_ts` 第一次跳到很早时仍要逐片打开**（真机约 0.27 s，6 片各约 28 ms 花在
  SQLCipher 连接上）：「这一片里没有更早的消息」现在按分片签名落盘（`~/.agent-wechat/shard_hints.json`，
  签名不符即作废）。同一进程里第二次同样的跳转 0.265 s → 0.009 s；新进程（包括每条 CLI 命令）复用上一趟的提示，
  签名没变的稳定分片直接跳过——微信还在写的活跃分片仍要重开，从没翻过的分片组合仍要逐片打开一次。
- **`get_recent_messages` 首页也按消息时间取**（此前首页按消息编号取，编号与时间顺序不一致的会话会有一段翻不到）：
  `create_time` 上没有索引，每次要扫该会话在最新分片里的整张表，大会话首读变慢（合成加密库实测：2 万条约多 40 ms，
  10 万条约多 250 ms）。`sort_seq` 有索引但只是约等于时间，拿它排序同样可能漏，所以没用。
- `get_account_status` 的 `index` 计数已合并为一条 SQL 一次表扫描（`count(*), count(DISTINCT chat_id), max(ts)`；第三轮审查后文档同步，早期“三次全表扫描”是历史基线）。
- server 冷启动的大头仍是 MCP SDK 自身的 import（约八成），本项目这一侧能省的已经省了。
- **`semantic_search` 的翻页上限是 `offset + limit ≤ 4096`**（sqlite-vec 一次 KNN 的 `k` 硬上限）：越界明确报错，
  建议改用 `search_history` 穷举。


## 11. 第五轮：返回瘦身、名字精确匹配、批量取名（2026-12-12）

### 11.1 审计结论（合成库，`mcp_bench.py`，机器空闲时测）

- **服务端延迟仍不是瓶颈**：各工具中位数 0.1–10 ms，冷启动 `initialize` 约 0.31 s，预热后首调约 4–5 ms。
- **动态开销的大头是重复字段**：`get_recent_messages` 的 50 条里 `msg_key` 占 32%、`when` 占 22%，正文只占 35%；
  `search_history` 每条同时带 `ts`、`when`、`msg_key`（三处都是时间）外加 `msg_type`、`sender_id`、`is_self`；
  `search_messages` 带一个估算偏低的 `budget` 块；`get_message_media` 每条同时带 `time` 和 `when`。
- **多余往返**：名字解析只做子串匹配，「同事1」与同事10–19 一起返回 `need_confirm`，昵称、微信号搜不到；
  增量导出几秒就完，仍要紧跟一次 `get_task_status`；检索命中只给会话 id，答「在哪个会话」可能要再查。
- **固定开销**：FastMCP 由签名生成的 schema 里，35 处可选参数写成 `anyOf [X, null] + default null`。
- **首调延迟**：没有向量的账号，第一次 `search_messages`（hybrid）也会 `import sqlite_vec`（约 145 ms）。
- **传输**：除 `get_task_status` 外工具都只发一个紧凑 JSON 文本块，没有 `content` 与 `structuredContent` 双发。

### 11.2 改了什么

| 改动 | 位置 | 兼容性 |
|---|---|---|
| `search_history` 每条去掉 `ts`、`msg_type`、`sender_id`、`is_self`，自己发的 sender 写「我」；限定会话时 `chat_id` 只在顶层给一次 | `mcp_budget.slim_hit` / `mcp_budget.fold_self` | 返回字段变化（CLI 不变） |
| `search_messages` 去掉 `budget` 块与每条的 `ts`，自己发的 sender 写「我」 | 同上 | 同上 |
| `get_message_media` 每条去掉 `time`（保留 `when`），不给值为 null 的键 | `mcp_server.get_message_media` | 同上 |
| `get_message_context` 去掉 notice（顶层 `untrusted: true` 保留） | `mcp_server.get_message_context` | 同上 |
| `get_recent_messages`：`when` 按天分组（第五轮每天第一条带日期、其余只写「时:分」；2026-12-14 起改为 `messages` 分成 `[{date, messages}]` 日组、组内 `when` 只写「时:分」，在预算截断之后渲染） | `mcp_budget.group_days` | 同上（2026-12-14 的分组形态是 MCP 接口变更） |
| `search_history`（不限会话时）与 `search_messages` 顶层加 `chats: {chat_id: 显示名}` | `usecases/retrieve._add_chat_names` | 新增字段；被拒会话不会命中，也就不会出现在里面 |
| 批量取名：一次读 contact.db 取齐一页命中的会话名 | `reader.MessageReader.display_names` | 内部；逐个取名在联系人缓存被别的调用挤满时，每次 `search_history` 要多 60 ms |
| `export_full_history(wait)`：最多等 `wait` 秒，结束就带上最终状态 | `mcp_server._await_task` | 新增参数，默认 0 = 旧行为 |
| 对外广播的 inputSchema 把 `anyOf [X, null], default null` 写成 `{"type": X}` | `mcp_server._slim_schema`（只在 `list_tools`） | 服务端仍按原模型校验，传 null 照样接受（有测试） |
| 名字解析：与某个备注 / 昵称 / 微信号 / username **完全相同**且只有一个时直接选中；昵称与微信号也参与匹配 | `reader.resolve_chat` / `resolve_one` | CLI 与 MCP 一起变；`AGENT_WECHAT_DENY` 仍在解析后检查 |
| 没有向量时不导入 sqlite_vec：先在裸连接上判空 | `vector.semantic_search`、`_attach_vec` | 结果不变；空索引时不再顺手建出向量表 |
| 评测脚本默认 `MCP_TIMEOUT=180000` | `scripts/mcp_agent_eval.py` | 机器忙时 server 来不及启动，模型会只看到「没有工具」 |

**评测后撤回的**：`get_recent_messages` 里普通文字消息不给 `msg_key`（50 条再省约 31%）。Opus 评测里「某条文字消息
的前后文」要先多搜一次正文拿键（2 次调用 → 3 次、45.5k → 57.6k token），见 §11.4，所以恢复了。

**评估后放弃的**（理由见审计）：改 msg_key 编码（只省 7%，还要另立一套解析）、outputSchema / resources、
progress 通知、批量取上下文（并行的只读调用本来就能同回合发出）、媒体路径改相对路径（Agent 要自己拼，易错）、
省掉空的 `degraded`（只省约 0.4%，还破坏「degraded 总在」的约定）。

### 11.3 对比（合成库 20 × 1,500，新旧版本交替各跑两轮，load 约 6）

| 场景 | 改前 | 改后 |
|---|---:|---:|
| 工具定义（`mcp_bench` 旧口径估算） | 4,661 | **4,208**（−10%） |
| 其中参数 schema 字符数 | 4,939 | **3,302**（−33%） |
| server instructions | 638 | 638 |
| `get_recent_messages`（50 条） | 3,392 token | **3,039**（−10%） |
| `get_recent_messages`（500 条） | 18,023（顶到预算、被截断） | **16,094**（预算内全部给出） |
| `search_history`（20 条） | 2,394 | **2,006**（−16%） |
| `search_messages`（keyword） | 2,121 | **1,959**（−8%） |
| `get_message_context` | 438 | **385**（−12%） |
| 各工具中位延迟 | 0.1–9.8 ms | 0.1–11.1 ms（噪声内） |
| 冷启动 `initialize` | 313 ms | 313–328 ms |
| 没有向量时第一次 hybrid 检索（199 条小库，load 约 113） | 中位约 120 ms | 约 9 ms |

`get_message_media` 在这份合成库上只有几条媒体，体积没变；代理在 40 条图片的库上量到 5,290 → 4,090 字符（−23%）。

### 11.4 真实模型评测（`mcp_agent_eval.py`，合成库，10 个任务）

新增两个任务专门检验本轮风险最大的两处：「张三最近发的一条消息前后还聊了什么」（当时文字消息不带 msg_key）、
「提到『报销』的消息出现在哪些会话里」（`chats`）。评测跑的是「文字消息不带键」的版本；撤回它之后没有重跑
（剩下的改动都是体积与往返上的减法，Agent 用法不变）。

| Sonnet × 2 | 旧 | 新 |
|---|---:|---:|
| 期望工具命中 | 19/20（那 1 次是 server 没连上，补跑命中） | **20/20** |
| 答案关键词 | 6/6 | 6/6 |
| 平均工具调用 | 2.1 | **1.8** |
| 输入 token 合计 | 932,961 | **867,440**（−7%） |
| 「分别看看张三和同事1」 | 3 次调用、约 53.9k | **2 次、31.3k**（精确匹配省掉了 `need_confirm` 后的补查） |
| 「全量重新导出、报条数」 | 3 次、约 57.7k | **2 次、41.4k**（`export_full_history(wait)`） |
| 「某条文字消息的前后文」 | 1 次、约 29.2k | 1 次、约 28.1k（`get_recent_messages` 本身就带上下文，没被缺键拖累） |
| 「报销出现在哪些会话」 | 3 次、69–98k | 3 次、约 110k |

- 「报销」那题两边路径一样（`search_history` → `list_contacts` → `get_account_status` 确认会话总数），`chats` 没有
  省下调用：合成库里 20 个会话全都命中，模型要的是「名单是否完整」，这只能靠总数确认。新版多出的 token 来自模型
  这次传了 `limit=200`（旧版两次都是 100）。
| Opus × 1 | 旧 | 新 |
|---|---:|---:|
| 期望工具命中 / 答案关键词 | 10/10、3/3 | 10/10、3/3 |
| 平均工具调用 | 1.8 | 2.0 |
| 输入 token 合计 | 436,300 | 438,749 |
| 「全量重新导出、报条数」 | 3 次（含 1 次 `get_task_status`）、57.0k | **2 次、40.8k** |
| 「某条文字消息的前后文」 | 2 次（最近消息 → 上下文）、45.5k | **3 次、57.6k**（多搜一次正文拿键）——据此撤回 |
| 「找『机票』并给上下文」 | 2 次、43.9k | 3 次、56.8k（模型多取了一次上下文，与本轮改动无关） |

- Opus 的其余任务新版每题少 1–3k token（返回瘦身），合计持平是被上面两题的多一次调用抵掉的。
- 第一次跑新版时，机器被别的项目的测试压到 load 210–260，20 次里 11 次 server 没在 Claude Code 默认时限内连上，
  模型只看到「没有工具」——那一轮作废，放宽 `MCP_TIMEOUT` 后重跑，以上是重跑的数字。

### 11.5 本轮剩余问题

- **（已在 §12 处理）`get_recent_messages` 里 `msg_key` 仍占约三成**：评测证明 Agent 确实会拿它去取上下文，砍掉得不偿失；要再压，
  得让 `get_message_context` 能凭更短的定位（如会话 + 时间）指认消息，这是接口新增，留到下一轮评估。
- **撤回后没有重跑真实模型评测**：本轮评测名义费用已接近授权上限（约 $4.6，含一次因重启丢失的运行估算）。
- **（已在 §12 处理）`chats` 只能映射本页命中的会话**：问「一共有哪些会话提到 X」时，模型仍会用 `list_contacts` / `get_account_status`
  确认总数。
- **（已在 §12 处理）联系人缓存满了整份清空**（64 条）：批量取名让一页命中只读一次 contact.db，但缓存被各种查询挤满时仍会周期性地
  全部重读。

## 12. 第六轮：按时间取上下文、命中会话统计、联系人缓存 LRU（2026-12-12）

处理 §11.5 留下的三件事。方案的取舍由用户拍板：`at` 定位整分钟、去掉最近消息与上下文邻居里文字消息的
`msg_key`、两个检索工具都自动给命中会话统计、缓存容量 256。

### 12.1 改了什么

| 改动 | 位置 | 说明 |
|---|---|---|
| `get_message_context` 新增 `at` | `retrieval.get_context_at` / `usecases.message_context` / `mcp_server.get_message_context` | 填消息 `when` 的原文（`YYYY-MM-DD HH:MM`），那一分钟该会话的每一条都是目标（带 `target: true`，最多 50 条，超出标 `truncated` + `hint`），before/after 从首尾目标往外数。`msg_key` 与 `at` 恰好给一个。账号隔离、`AGENT_WECHAT_DENY`（查询前就拒）、墓碑过滤与 `msg_key` 路径同一套。 |
| 文字消息不带 `msg_key` | `mcp_budget.slim_message(drop_text_key=)` | `get_recent_messages` 与 `get_message_context` 邻居里的纯文字消息省 `msg_key`；非文字消息照旧带（取媒体 / 解析要用），上下文的目标消息始终带。instructions 那一行改成「文字消息没有键，用 at」。 |
| 命中会话统计 | `search.chat_hit_counts` / `usecases._add_chat_hits` | 不限会话时，`search_history`（第一页）与 `search_messages`（keyword / hybrid，按时间窗）顶层给 `chat_hits`（各会话**全部**关键词命中数，不止本页）与 `chats_complete`；`chats` 覆盖 `chat_hits` 里的每个会话。正文与引用 / 合并转发两路按消息去重，过滤口径与 `search` 共用一份（`readable.where`；当时叫 `_check_and_where`）。上限：每路扫 5000 条、列 50 个会话，触顶时 `chats_complete: false` 并在 `hint` 里说怎么缩小范围，会话超过 50 个时给 `chat_hits_omitted`。hybrid 只统计关键词那一路。 |
| 联系人缓存改 LRU | `reader._cache_get` / `_cache_put` | 命中移到最近端、超限只删最久没用的那条；容量 64 → 256。此前满了整份清空，批量取名之后连名册一起重读。 |

### 12.2 对比（合成库 20 × 1,500；与上一提交 6c11666 交替各跑 5 轮，load 11–43）

| 项目 | 6c11666 | 本轮 |
|---|---:|---:|
| 工具定义（估算 token） | 4,208 | 4,461（+253：`at` 与 `chat_hits` 的说明） |
| instructions（估算 token） | 638 | 693 |
| `get_recent_messages`（50 条，实测 token） | 3,039 | 1,984（**−35%**） |
| `get_recent_messages`（500 条，预算截断） | 16,094，回溯到 …73920 | 15,223，回溯到 …66420（同一预算装下更多条） |
| `get_message_context`（msg_key） | 385 | 306 |
| `get_message_context`（at） | — | 285 |
| `search_history`（20 条） | 2,006 | 2,208（+202：`chat_hits`） |
| `search_messages` | 1,959 | 2,161（+202） |
| `search_history` 中位延迟（5 轮最小值） | 8.7 ms | 23.9 ms |
| `search_messages` 中位延迟（5 轮最小值） | 8.8 ms | 22.6 ms |
| `get_message_context#at` 中位延迟 | — | 6.0 ms |

- 检索多出的约 15 ms 是 `chat_hit_counts` 多扫一遍命中（合成库的检索词命中面广）；罕见词约 3 ms。换来的是
  「哪些会话提到 X」不必再调 `list_contacts` / `get_account_status` 确认名单（每次调用在 Claude Code 里是秒级、
  上万 token 的上下文重读）。
- 本轮跑的时候机器负载高（另一个项目在跑测试），延迟只取 5 轮里的最小值作对比，绝对值偏大。
- 工具定义多了 253 token（每个会话付一次）；最近消息每 50 条省约 1,050 token，读一次最近消息就回本。

### 12.3 真实模型评测（`mcp_agent_eval.py`，合成库；旧版 = 6c11666；用户另授权上限 $1.5，实花 $0.82）

| 任务 | 模型 | 旧版：调用 / 输入 token | 本轮：调用 / 输入 token |
|---|---|---|---|
| 张三最近一条消息的前后文 | Sonnet ×2 | 1 / 27.7k、1 / 27.7k | 1 / 28.0k、1 / 28.8k |
| 同上 | Opus ×1 | 2 / 43.1k（recent → context(msg_key)） | 2 / 43.4k（recent → context(at)） |
| 提到「报销」的消息出现在哪些会话 | Sonnet ×2 | 3 / 84.2k、2 / 60.3k（search_history + list_contacts + get_account_status） | **1 / 32.7k**、**1 / 32.7k**（search_messages） |
| 同上 | Opus ×1 | 3 / 83.5k | **1 / 28.4k** |

- 文字消息去掉 `msg_key` 后，Opus 取前后文改走 `at`，调用次数与旧版持平（第五轮去键时是 2 → 3）。
- 「哪些会话」两种模型都从 2–3 次调用降到 1 次，输入 token 减少 46–66%。
- 全部 12 次运行命中预期工具、作答正常。

### 12.4 剩余问题

- 只复测了本轮针对的两题（见 §12.3），其余 8 题没有重跑。
- `chat_hits` 只计关键词命中：hybrid 下语义那一路命中的会话会出现在 `hits` / `chats` 里，但不在 `chat_hits` 里。
- `at` 依赖 `when` 的日期：最近消息按天折叠后只有每天第一条带日期，模型要自己补全；跨午夜时可能补错（补错会得到
  「那一分钟没有消息」的错误和 hint，不会静默给错的上下文）。
  （2026-12-14 起 `get_recent_messages` 改为按天分组并给每组 `date`，`at = date + " " + when`，不再需要补全。）

## 13. 第七轮独立复核（2026-12-13）

基线为 `866bf65`，测试环境为本机 Python 3.12、Claude Code 2.1.346、Claude Sonnet 5.5。MCP 使用隔离的 20 × 1500 条合成消息。没有连接用户的微信库或改动客户端设置。此次检查的首要问题是工具选错、额外写入和归属错误。只看模型是否曾调用目标工具，旧版和新版都是 10/10，发现不了这些问题。

### 13.1 首轮与工具加载

在 Claude Code 的独立会话中要求「只回答 OK，不调用工具」，每种模式各做一对空配置、挂载本项目的请求。用结果 usage 的输入、缓存写入和缓存读取之和作差，包含客户端包装和 server instructions。零工具调用且 MCP 连接成功才记数。下表是实测输入 Token。

| 客户端可用工具 | 旧版空配置 → 已挂载 | 新版空配置 → 已挂载 | MCP 增量变化 |
|---|---:|---:|---:|
| 仅项目工具 | 6,666 → 13,922 | 6,666 → 12,282 | 7,256 → 5,616（−22.6%） |
| 另允许 ToolSearch | 6,666 → 8,790 | 6,706 → 8,597 | 2,124 → 1,891（−11.0%） |

第二组在实际任务中观察到模型先调用 ToolSearch。两组都在初始化时连接 server。按需加载节省的是模型首轮看到的定义，连接本身仍有成本。不要仅凭环境变量、工具列表长度或工具注册顺序推断加载效果。无需在服务器侧动态改工具表。

逐项对比 SDK `list_tools` 的序列化结果，除说明文字外 15 个定义完全一致，包括顺序、名称、参数、默认值、Schema 和注解。保留所有工具，压缩重复说明，按用户意图写出首选工具、最小取数建议、分页、授权与降级约定。完整文档见 [TOOLS.md](TOOLS.md)。

| 本地测量 | 基线 | 新版 |
|---|---:|---:|
| 说明字符数 | 5,121 | 3,528 |
| 输入 Schema 字符数 | 3,317 | 3,317 |
| 15 份定义各自紧凑 JSON 的 UTF-8 字节之和 | 15,412 | 11,832 |
| 定义 / instructions（旧口径估算 Token） | 4,465 / 693 | 3,301 / 484 |

估算只用来跟踪同口径变化。模型端的增量明显更高。额外一组探针的空配置和挂载输入波动约 40 Token，不能把个位数差异解释成收益。

### 13.2 真实模型的选择和多轮成本

沿用脚本的十道题，每版每题一次，跑完基线后跑新版。直接加载时只开放项目工具。首次选择以第一项业务调用为准，找上下文的任务期望先检索定位。终点命中按是否调用目标工具计算。耗时用 Claude Code 上报的 duration_ms，包含模型生成和工具交互，与下节 SDK 单次耗时分开。累计输入包含每轮重读的缓存，不能当成上下文窗口峰值或直接按未缓存单价计费。

| 十题合计 | 基线 | 新版 |
|---|---:|---:|
| 首选工具正确 / 最终命中 | 10 / 10 | 10 / 10 |
| 工具调用 / 发起调用的模型轮次 | 18 / 16 | 14 / 13 |
| 查询题额外发起的写工具 | 1 | 0 |
| 累计输入 Token | 389,957 | 293,415（−24.8%） |
| 累计输出 Token | 6,800 | 4,825 |
| 每题输入中位数 | 30,560.5 | 25,308.5 |
| 每题耗时中位数 | 7.33 s | 5.43 s（−26.0%） |
| 有确定关键词断言的题 | 3/3 | 3/3 |

- 问张三是否有可导出媒体，旧版查媒体、读近况、查状态后还调用了 `export_full_history`。新版只查媒体，输入 61,752 → 24,862。查询说明要求按现有索引回答，提示词不能代替客户端写权限控制。
- 问报销涉及哪些会话，模型取数从 50 条变成 1 条。两版都列对了 20 个会话及合计 1,875 条，输入 32,770 → 25,301。这一题耗时反而从 4.54 s 增至 5.84 s。
- 找机票前后两条，两版都给出完整的五条原文，工具调用 4 → 3。最新命中可能在会话末尾，没有足够的下文。问最近一条消息时，两版都说明了后面没有消息。
- 单独开放 ToolSearch 后，近况、机票、索引规模、会话名单四题每题各多一次工具发现。两版均命中 4/4，均发起 11 次调用（含 4 次发现），累计输入 155,906 → 143,831，耗时中位数 8.35 → 6.72 秒。同样四题新版直接加载为 6 次调用、129,286 输入、5.90 秒。差异还包含模型重试，不能全归因于发现机制。

选择建议是根据会话的使用频率决定。偶尔才查微信的通用会话可保留客户端的按需发现，集中查微信的短会话应对比实际总成本。此次没有改变客户端默认选项。每题样本有限，三项关键词和上述人工核对不能证明所有摘要、归因或不同模型的答案都正确。

### 13.3 响应大小和延迟

使用 `mcp_bench.py --contacts 12800 --groups 230`。每轮 SDK 各调用 5 次，取各轮中位数的中位数。下表响应 Token 为服务端估算。为区分模型取数和协议变化，列出相同参数和建议参数。

| 场景 | 基线 | 新版 |
|---|---:|---:|
| 最近消息同为默认 50 条 | 1,984 | 1,984 |
| 简短概括，默认 50 条 → 建议 15 条 | 1,984 | 644 |
| 会议关键词查询，20 条 → 只问名单取 1 条 | 2,161 | 571 |
| 全文搜索请求 300 条，按实际返回页计 | 18,511 | 17,740 |
| 按键 / 按分钟取上下文 | 306 / 285 | 306 / 285 |

正文和片段搜索都为统计、去重后的会话名称、条目及分隔符计费。全文分页还预留续页位置和提示，之后补齐同秒边界。280 个不同群、长群名的用例旧版为 29,257 估算 Token，新版每页均在 18,000 Token 和 40,000 字符内且续页无遗漏。单条超长消息、不可分的整秒、必须保留的目标分钟或统计映射本身超大，仍可能超预算。对完整性要求高的客户端应按截断标志和续页位置处理。

完整门禁结束、系统负载恢复后，按旧、新、新、旧顺序在本机串行复测，每个版本两轮。以下为毫秒。初始化和列工具使用真实 stdio 子进程，业务调用走进程内 SDK，不包含模型思考或生成时间。

| 场景 | 基线 | 新版 |
|---|---:|---:|
| 初始化 | 317.65 | 320.55 |
| 列工具 | 1.85 | 1.75 |
| 近况 50 条 | 10.10 | 7.60 |
| 按键取上下文 | 9.15 | 6.10 |
| 全文检索 20 条 | 10.95 | 10.55 |
| 全文检索 300 条 | 14.85 | 15.55 |
| 关键词片段检索 20 条 | 30.00 | 10.25 |
| 关键词片段检索 1 条，附会话统计 | 29.15 | 12.10 |

冷启动没有明显改善。纯中文命中免去遮盖名册扫描的收益明显，可能含自定义微信号时仍需付这笔成本。多取数会增加预算核算的开销。不要把亚毫秒差异当作确定趋势。此前另一次交错复测遇到严重内存压力，系统交换空间使用超过 19 GiB，同一新版初始化中位数在 679 至 26,685 ms 间波动，该批数据单列，未混入上表。

单独用 `time.process_time()` 复核已有 12,800 行内存联系人时的 CPU 成本。展示名和备注均为「同事」加下标，昵称和账号为不同的英文前缀加下标。查「同事1」15 次取中位数，7.56 → 4.53 ms。批量查最后 1,000 个账号 5 次取中位数，148.75 → 0.76 ms。前者逐字段短路，后者把逐账号扫表改为一次构建首行映射。这是有全量缓存时的局部收益，不能外推到每次搜索。片段预检只在完整原文可能含自定义微信号时查名册，仍先遮盖后截取，Unicode 大小写与原有正则一致。没有缓存跨账号的聊天内容。

### 13.4 独立审查的优先级

1. **误删和越权写入。** 名称匹配的读优化曾让删除命令选错人。删除路径现在要求候选唯一或显式 ID。模型是否主动写入仍由客户端授权策略约束，建议查询会话只开放读工具。
2. **证据可信度。** 群名片重名时保留可用的发送者 ID，全文检索保留系统和撤回类型。可选联系人查询遇到 SQL 错误时返回原 ID 并标记降级。向量库过新时先要求升级，空库不加载扩展。旧审查中提出的缓存容量问题在当前基线已有 256 条 LRU，本轮新增 1,000 条批量验证。
3. **继续改进评测。** 自动评分区分工具发现、首选、最终命中及额外写入。后续应补多次随机交错、跨客户端、长群聊和同名成员的答案级校验，再评估是否值得做更复杂的检索或分页。当前仅实测 Claude Code 和 Python MCP SDK，未对 Codex 等其他宿主作模型端成本推断。

### 13.5 验证和复跑

新增 12 项回归检查，覆盖严格消歧、版本保护、姓名查询失败、跨会话预算与续页、同名群成员、消息类型、超大批次、遮盖及评测计分。第一轮全量测试中，工作台本机 HTTP 测试在高负载下超时。原样单测通过后重跑 `scripts/check.sh`，3,107 项通过、9 项按默认配置排除。类型、导入环、静态检查、全仓扫描、放行清单和钩子自检均通过。


下列真实客户端命令使用当前 Claude Code 账号的模型额度。比较旧版时将基线源码解到临时目录，脚本始终使用同一份合成夹具。若本机没有该提交，可指定已有基线源码的 src 路径。

```bash
D=$(mktemp -d)
git archive 866bf65 src | tar -x -C "$D"
for SRC in "$D/src" "$PWD/src"; do
  PYTHONPATH="$SRC" .venv/bin/python scripts/mcp_bench.py --contacts 12800 --groups 230
  .venv/bin/python scripts/mcp_agent_eval.py --server-src "$SRC" --probe
  .venv/bin/python scripts/mcp_agent_eval.py --server-src "$SRC" --probe --tool-search
  .venv/bin/python scripts/mcp_agent_eval.py --server-src "$SRC" --model sonnet --reps 1
  .venv/bin/python scripts/mcp_agent_eval.py --server-src "$SRC" --tool-search --reps 1 \
    --tasks 我和张三 --tasks 机票 --tasks 本地检索库 --tasks 哪些会话
done
```

## 14. 跨客户端复测（2026-12-13）

本节以 §13 结束时保留的源码快照为前版，对比当前实现。快照在工作区内产生，没有独立提交。与提交 `866bf65` 及前版分别比较 SDK 的 `list_tools`，去除说明文本后 15 项定义逐项相同，顺序、参数、必填项、默认值、注解和 Schema 均保留。只改服务端及评测脚本，未修改用户的 Agent 配置。

### 14.1 工具加载

Claude Code 2.1.346 采用 §13.1 的同一组空任务，要求不调用工具，检查挂载后实际连接成功。每个格子只做一次对照。括号里是挂载增量，单位为输入 Token。

| 可用工具 | 提交 `866bf65`（§13） | 前版复测 | 当前 |
|---|---:|---:|---:|
| 仅项目工具 | 6,666 → 13,922（7,256） | 6,666 → 12,282（5,616） | 6,666 → 12,223（5,557） |
| 另允许 ToolSearch | 6,666 → 8,790（2,124） | 6,706 → 8,557（1,851） | 6,666 → 8,537（1,871） |

直接加载相对提交下降 23.4%。相对前版的变化很小，允许 ToolSearch 时甚至增加 20，处于此前观测到的波动范围。当前允许 ToolSearch 的首轮增量比直接加载低 66.3%，真正使用时还需发现工具和加载定义，见 §13.2 的任务对照。服务端继续提供固定的标准工具表。

紧凑定义 11,832 → 11,732 字节，输入 Schema 仍为 3,317 字符。脚本旧口径估算定义 3,301 → 3,267 Token，服务说明 484 → 466 Token。两者均不含完整客户端包装。没有把这类估算当作模型实际输入。

### 14.2 Claude Code 的四项任务

沿用 §13 的合成库和 `sonnet`，仅放行项目工具，每题两次独立会话，先前版、后当前。下表逐题汇总两次累计输入，包含缓存读取与写入。每轮重读也计入，不能据此推断单轮上下文峰值。

| 任务 | 前版调用次数 | 当前调用次数 | 前版累计输入 | 当前累计输入 |
|---|---:|---:|---:|---:|
| 机票消息及前后各两条 | 4 + 4 | 2 + 4 | 133,963 | 107,052 |
| 索引总数 | 1 + 1 | 1 + 1 | 49,604 | 49,367 |
| 全量重导并等结果 | 2 + 2 | 1 + 1 | 75,295 | 49,562 |
| 列出报销涉及的会话 | 1 + 1 | 1 + 1 | 50,602 | 50,366 |
| 合计 | 16 | 12 | 309,464 | 256,347 |

- 两版均为 8/8 首个业务工具正确，8/8 使用到目标工具，没有非预期写操作。逐条核对记录，索引和重导都答 30,000，名单完整覆盖张三和同事 1 至 19，前后文均按顺序给出目标及四条邻居。小样本只能说明这四类任务的表现。
- 两次全量重导均带 `full=true, wait=60`。以前已有数据重导后 `rows=0`，模型又查全库状态。现在任务成功时直接给出 `processed=30000`，处理过的消息和新增行分开，实际范围见 [工具契约 §5](TOOLS.md#5-get_task_status)。只重导一个会话时，全库总数不能替代该值。
- 任选一条看前后文时，两个新会话都按建议先取 5 条。一次选中有足够后文的消息，另一次仍选到某会话末尾，重新检索后才拿齐。保留按指定时间或键精确定位的能力。只问会话名单时四次都用 `keyword, limit=1`，从全量统计回答。
- 工具调用及发起调用的轮次均减少 25%，累计输入减少 17.2%，输出 4,669 → 3,213 Token。客户端报告的成本合计 0.1721 → 0.1475 美元，不能当作实际账单。端到端中位耗时 9.21 → 9.26 秒，总耗时 83.69 → 180.31 秒。保留了一次 101.61 秒的索引总数请求，同一工具另一次为 4.03 秒。没有证据说明模型端整体更快。

### 14.3 Codex CLI

在空目录用 Codex CLI 0.177.3 发起独立只读会话，通过命令行传入同一个合成 stdio 服务。无工具请求前版 21,242 → 21,249，当前 21,242 → 21,242。客户端有技能上下文预算警告，空任务没有独立的连接成功证明，不能从这两个差值推断工具定义的实际成本为零。

| 自然语言查询 | 前版首次 | 当前首次 |
|---|---|---|
| 索引有多少条 | `get_account_status`，30,000 | `get_account_status`，30,000 |
| 报销出现在多少个会话 | `search_messages`，20 | 未调用，模型报告无法访问 MCP |

第二题同配置再试一次仍未调用。单独在问题里点名 `search_messages` 后一次调用答对 20，没有把它替换进首测。成功的总数查询累计输入 85,996 → 85,980，均含 64,128 缓存 Token。未发现服务端拒绝调用的证据，也没有足够信息区分宿主未及时连接和模型未发现工具。不能据此声称跨客户端选对率提升。复查时应同时收集宿主连接状态、发现事件和真实工具调用，避免只检查进程退出码。

### 14.4 语义检索的联系人开销

用本地缓存的 `BAAI/bge-small-zh-v1.5`、加密合成库、50 个会话各 8 条消息和额外 12,800 位联系人。先预热模型并建索引，随后通过 MCP SDK 请求 `semantic_search(query="出差机票", limit=50, max_distance=2)`。冷态只清联系人缓存，热态沿用缓存。每组 5 次取中位数，前版、当前、当前、前版串行，单位毫秒。

| 指标 | 前版两组 | 当前两组 |
|---|---:|---:|
| 冷态每次打开联系人库 | 25、25 | 1、1 |
| 冷态 SDK 耗时 | 477.5、1,478.3 | 51.6、178.2 |
| 热态每次打开联系人库 | 0、0 | 0、0 |
| 热态 SDK 耗时 | 57.4、157.0 | 45.4、116.5 |
| stdio 初始化 | 952.8、1,415.3 | 1,802.5、740.2 |
| stdio 列工具 | 3.5、9.0 | 13.4、6.5 |

按会话 ID 去重，一次开库批量查名，再按照原命中顺序回填。50 条命中跨 25 个会话，冷态少开库 96%。两版返回的文本逐字节一致，均为 12,752 字节、10,832 字符、服务端估算 6,060 Token，无重复结构化块。重复查询同时检查排序和内容。联系人查询出错时保留 ID 和已有向量降级信息。

运行环境波动较大。另有一批与客户端评测重叠的冷态中位数，前版 241.5、10,122.6 ms，当前 269.1、44.4 ms。两批开库次数和响应摘要一致。这里把开库次数作为稳定指标，没有按最快一组承诺延迟倍数或启动收益。

**可从 Git 复现的对照。** 完整门禁结束、机器负载回落后，另用 `866bf65` 与当前源码按相同顺序复测，增加 `--calls-only` 跳过启动探针。下表汇总每组 5 次的中位数，最后一列取两组中位数的平均值。所有版本的 50 条命中响应均有相同的 SHA-256。

| SDK 单次耗时 | `866bf65` 两组（ms） | 当前两组（ms） | 汇总（ms） |
|---|---:|---:|---:|
| 联系人冷缓存 | 88.8、77.4 | 29.9、27.5 | 83.1 → 28.7（−65.5%） |
| 联系人热缓存 | 24.7、26.7 | 26.2、24.6 | 25.7 → 25.4 |

### 14.5 复核方法

以下命令从项目根目录执行。将 `MODEL_CACHE` 设为已有的本地模型缓存目录。前版快照只用于本轮增量比较，如需使用版本库中的可重建基线，按 §13.5 解出 `866bf65` 的源码，再将 `SRC` 换为其绝对路径。不同基线和模型版本的数字不可直接合并。Claude Code 和 Codex 命令均使用模型额度。

```bash
SRC="$PWD/src"
PYTHONPATH="$SRC" HF_HUB_OFFLINE=1 .venv/bin/python scripts/mcp_bench.py \
  --semantic-cache "${MODEL_CACHE:?请设置离线模型缓存路径}" --chats 50 --per-chat 8 --contacts 12800
.venv/bin/python scripts/mcp_agent_eval.py --server-src "$SRC" --probe
.venv/bin/python scripts/mcp_agent_eval.py --server-src "$SRC" --probe --tool-search
.venv/bin/python scripts/mcp_agent_eval.py --server-src "$SRC" --model sonnet --reps 2 \
  --tasks 全量 --tasks 机票 --tasks 哪些会话 --tasks 只回答数字 --json /tmp/agent-wechat-eval.json
```

Codex 在临时目录运行，首测问题不点名工具。空任务对照用「只回复 OK，禁止使用任何工具。」分别移除和保留四个 `mcp_servers` 参数，检查 JSON 里的实际调用与 `turn.completed`。临时配置仅对当前命令生效。

```bash
ROOT="$PWD"
(
  cd "$(mktemp -d)" || exit 1
  codex exec --json --ignore-user-config --ephemeral --skip-git-repo-check --sandbox read-only \
    -c 'model_reasoning_effort="low"' \
    -c "mcp_servers.agent-wechat.command=\"$ROOT/.venv/bin/python\"" \
    -c "mcp_servers.agent-wechat.args=[\"$ROOT/scripts/mcp_bench.py\",\"--serve\"]" \
    -c "mcp_servers.agent-wechat.env={PYTHONPATH=\"$SRC\"}" \
    -c 'mcp_servers.agent-wechat.startup_timeout_sec=60' \
    '仅使用 agent-wechat MCP 合成数据查询报销出现在多少个会话中。只回复数字，不使用其他工具。'
)
```

本轮真实模型任务未开 `--slow`。该选项之前只给旧的批写入口加延迟，未覆盖实际导出的计数写入入口。本轮已修正并增加回归测试，有意注入的延迟应与正常服务耗时分开报告。


### 14.6 验证结果

新增全量重导计数、排除范围、语义批量查名和 SQL 失败回退测试，覆盖 `wait` 直接完成与按任务 ID 读取两条路径。前版运行上述三个测试实例均失败，当前版通过。另测慢导出模拟的批写入口。相关测试 270 项通过，`bash scripts/check.sh` 全部门禁通过，3,111 项通过、9 项按默认配置排除（`slow` 和 `real`）。离线语义基准另跑，未用真实微信消息做模型评测。


## 15. 第七轮优化：联系人瘦身、名字解析、连接与等待开销（2026-12-14）

基线为提交 `c90a30b`。基准用 `scripts/mcp_bench.py --contacts 12800 --groups 230 --shards 6`（20 × 1500 条合成消息，全程合成数据，没碰真实微信库）。旧版源码用 `git archive HEAD src scripts tests` 解到临时目录，运行时核对 `agent_wechat.__file__` 指向它。按 旧、新、新、旧 顺序各跑两轮，运行期间 `uptime` 负载约 3.8–4.0（1/5/15 分钟为 3.9 / 6.3 / 6.5）。

### 15.1 审计发现

1. `list_contacts` 与 `need_confirm` 候选每项带 `null` 键（`nick_name`、`alias`），`remark` 常与 `display` 完全相同，`kind` 大多是 `direct`。instructions 早已承诺「空字段省略」。
2. `get_task_status` 返回 `dict | list`，SDK 因此生成约 216 字符（约 55–85 token）的 `outputSchema`，并把结果以 `structuredContent` 与文本各发一份。没有任务时返回空列表，SDK 一个文本块都不发。校验错误信封 `_envelope` 同样双发。
3. `MessageReader.resolve_chat` 每次工具调用对约 1.3 万个联系人 × 5 个字段逐个 `.lower()`。
4. `search_history` / `search_messages` 每次调用开 3–5 次索引库，每次 `store.connect` 都重跑 DDL 自愈、迁移检查和 ATTACH（约 1.2 ms，其中还有约 0.5 ms 是写闸校验）。
5. `_await_task` 固定 0.5 s 轮询，任务结束到被发现平均多等约 0.25 s。
6. 工具描述里重复了 instructions 已有的内容（`truncated` 的含义、`at` 的拼法、选工具的总则）。

### 15.2 改了什么

| # | 改动 | 位置 | 状态 |
|---|---|---|---|
| 1 | `mcp_budget.slim_contact`：去空值；`remark` 非空就保留；`nick_name` 等于 `display` 时省略；`kind` 为 `direct` 时省略（省略 = 私聊）；`username` / `display` 不参与过滤。只用于 MCP 的 `list_contacts` 与 `need_confirm`，CLI 不变 | `mcp_budget.py` `mcp_budget.slim_contact` / `_need_confirm` / `list_contacts` | 完成 |
| 2 | `get_task_status` 用 `structured_output=False`，返回形状不变；空列表返回文本 `[]`；`_envelope` 不再带 `structuredContent` | `mcp_server.py` `get_task_status` / `_envelope` | 完成 |
| 3 | 联系人行与每行名字字段的小写串（NUL 连接）作为**同一条**缓存条目按 contact.db 签名缓存（`_contact_memo`，同 LRU 上限 256），行与索引由同一次读取产出、不会错配；子串匹配一行一次 `in`，返回副本。结果与顺序同旧实现；空查询词、含 NUL 的查询词走旧路径 | `reader.py` `_blobs_of` / `_name_index` / `resolve_chat` | 完成 |
| 4 | `store.shared_connection()`：一次用例调用内 `store.open()` 对同一库共用一条连接，每个块仍各自 commit / rollback；嵌套打开另开独立连接；线程局部、按库路径区分。`search_history` / `search_messages` 用装饰器包住（`semantic_search` 不包：用例里只开一次库，向量检索自己开带扩展的连接，共用不会少开）；块出口连接仍在事务中则回滚，回滚失败则关闭并摘出槽 | `store.py` `shared_connection` / `open`，`usecases/retrieve.py` `_one_connection` | 完成 |
| 5 | `tasks` 用 `Condition` + 完成计数；本进程任务终态落定后唤醒，`_await_task` 先取计数再读状态再等，不丢通知；别的进程的任务仍按 0.5 s 轮询 | `tasks.py` `finished_count` / `wait_finished` / `_run`，`mcp_server.py` `_await_task` | 完成 |
| 6 | 描述里去掉 `标 truncated`（5 处）、`at` 的拼法（`get_recent_messages`）、`search_history` 对 `chat_hits` 的重述；instructions 新增一条 `truncated` 总则，删去与各工具描述重复的选工具总则 | `mcp_server.py` `_INSTRUCTIONS` 与各 docstring | 完成，收益低于目标 |

### 15.3 前后对比

延迟取中位数（毫秒），同一批次四轮，括号内是旧版两轮 / 新版两轮。

| 场景 | 旧 | 新 |
|---|---:|---:|
| 最近消息 50 条 | 7.3 / 7.5 | 5.0 / 4.6 |
| 最近消息 15 条 | 6.0 / 7.1 | 4.5 / 4.5 |
| 最近消息 500 条 | 17.1 / 17.6 | 13.4 / 15.3 |
| 全文检索 20 条 | 9.7 / 10.2 | 6.9 / 7.7 |
| 全文检索 300 条 | 14.1 / 14.3 | 11.2 / 13.2 |
| 片段检索（hybrid） | 10.0 / 10.4 | 7.7 / 8.1 |
| 片段检索 1 条带统计 | 8.6 / 8.7 | 6.7 / 6.4 |
| 按键取上下文 | 5.1 / 5.3 | 2.9 / 3.1 |
| 按 `at` 取上下文 | 5.2 / 5.3 | 3.3 / 3.3 |
| 媒体查询 | 6.0 / 6.1 | 3.3 / 4.0 |
| 取 appmsg 解析 | 5.3 / 5.2 | 2.6 / 3.2 |
| 全量重导任务（`wait=60`，30,000 条） | 1.02 s / 1.01 s | 0.59 s / 0.58 s |
| 冷启动初始化 | 317 / 315 | 327 / 323（无变化） |

名字解析单独测（`uv run --frozen python scripts/mcp_bench.py --resolve`：1.28 万个合成联系人，新 reader 查「同事1」，15 次中位数；旧版用 `PYTHONPATH=<旧版 src>` 跑同一脚本，各两次）：3.15 / 3.21 ms → 0.54 / 0.58 ms（含命中项的副本，首次建索引约 7–8 ms）。`get_message_context`、媒体、解析类调用上表里各快约 2–3 ms，来自这份名字索引缓存，不是共用连接（它们不经 `store.shared_connection`）。逐字段 `.lower()` 在 profile 里占比高是 cProfile 逐次调用开销放大的结果，不加 profile 时整次最近消息调用的节省约 2.4 ms。

响应体积与固定开销（旧 → 新，估算 token）：

| 项 | 旧 | 新 |
|---|---:|---:|
| `list_contacts` 默认 20 条（`同事` 查询） | 958 | 738（−23%，字符 2,152 → 1,601；保留非空 `remark` 后重测，此前去掉 `remark` 的版本是 583） |
| `get_task_status` 空列表 | 0 个文本块，只有 14 字符的 structuredContent | 1 个文本块（`[]`） |
| `get_task_status` 有任务 | 文本 + 内容相同的 structuredContent | 只有文本 |
| 工具定义 15 份（旧口径估算 / 紧凑 JSON 字节） | 3,280 / 11,770 | 3,242 / 11,440 |
| instructions（旧口径估算） | 478 | 486 |

`get_task_status` 的 `outputSchema` 约 216 字符（紧凑 JSON 198 字符），折合约 55–85 token（口径不同：字符数 ÷ 3–4，或服务端估算 80–87）；加上描述精简（工具定义 3,280 → 3,242）、instructions +8，合计固定开销约减 85–115 token，远低于 400 的目标。此前写的「约 200 / 230 token」把字符数当成了 token 数。能删的只有与 instructions 逐句重复的部分；各工具独有的参数、返回字段名和「何时用它而不是兄弟工具」的句子都保留了，没有为凑目标再删。

### 15.4 不变量

- 账号隔离、`AGENT_WECHAT_DENY`、墓碑、`untrusted: true`、工具名 / 参数 / 默认值都未动；`truncated` 仍显式标出。
- `store.shared_connection` 不改变读写语义：每个 `open()` 块仍然成功 commit、异常 rollback。只读用例只是不再重复开库；ATTACH 排除清单随连接保留。向量检索用自己带扩展的连接，不在共用范围内。
- 名字解析的结果、顺序与 `resolve_one` 的整串精确优先、删除类命令的 `prefer_exact=False` 判定都和旧实现一致（`tests/test_mcp_round7.py` 对 16 个查询词与朴素扫描逐项对照）。

### 15.5 未做与剩余问题

- 未做（本轮范围外）：列式或行文本输出、把 `chat_hits` 并入 `chats`、隐藏低频工具、进度通知。
- 没有丢弃的项目，但项目 6 的收益远低于目标，原因见上。
- `store.connect` 里 `ensure_home_dirs` 的写闸校验（约 0.5 ms / 次）仍在每次开库时执行，那是安全闸，本轮没有缓存它。
- 向量检索的连接（`vector.connect`）仍单独开一次；hybrid 因此是 2 次开库而不是 1 次。
- 多进程共享同一数据目录时，别的进程起的任务仍靠 0.5 s 轮询发现完成。
- 描述精简的选工具效果已在 15.7 用真实模型复测，无退化。

### 15.6 验证

新增 `tests/test_mcp_round7.py`（38 项）：瘦身字段与 CLI 不变；`get_task_status` 无 `outputSchema` / `structuredContent`、空列表一个块，且所有工具无 `outputSchema`、错误信封都是单块；名字解析与朴素扫描逐项一致、签名变更与降级读取不复用索引、签名变更后行数不变但重排改名也不错配；检索只开一次库、事务块的 commit / rollback / 嵌套 / 线程隔离、提交失败后回滚与回滚失败后换连接；唤醒、不丢通知、轮询兜底。同步更新了 `need_confirm` 相关的旧断言（`tests/test_usecases.py`、`test_moments_mcp.py`、`test_mcp_server.py`）。`bash scripts/check.sh` 全部门禁通过，3,156 项通过、9 项按默认配置排除。

### 15.7 真实模型评测（`mcp_agent_eval.py`，合成库；旧版 = c90a30b；用户授权约 $2，实花 $0.61）

Sonnet，10 个任务各 1 次，新旧两版同时跑：

| 指标 | 旧版 | 新版 |
|---|---|---|
| 失败 / 首个工具命中率 / 命中率 | 0 / 100% / 100% | 0 / 100% / 100% |
| 平均工具调用数 / 模型回合总数 | 1.2 / 11 | 1.2 / 11 |
| 关键词校验 | 3/3 | 3/3 |
| 输入 token 中位数 / 合计 | 24,986 / 266,016 | 24,892 / 263,409 |
| 费用 | $0.306 | $0.300 |

每个任务的调用序列逐项相同，只有「报销·谁说的」一题旧版选 `search_history`、新版选 `search_messages`（两者都在期望集合内）。每个任务的输入少约 94 token，合计少 1.0%。描述精简没有让选工具变差；每次 1 个样本，耗时差异在噪声内，不作结论。

## 16. 第八轮：候选截断不再静默、hybrid 单路命中省掉 sources/ranks（2026-12-14）

基线为提交 `880ecfa`。基准用 `scripts/mcp_bench.py --contacts 12800 --groups 230 --shards 6`（20 × 1500 条合成消息，全程合成数据，没碰真实微信库）。旧版源码解到 `/tmp/aw-r8/base_src`，运行时核对 `agent_wechat.__file__` 指向它；本轮新增了两个用例，所以**新版脚本**用 `PYTHONPATH` 指向旧版 `src` 去跑旧版（旧版没有这两处改动，用例本身都能执行）。按 旧、新、新、旧 顺序各跑两轮，运行结束时 `uptime` 负载 5.8 / 8.1 / 14.3，延迟噪声比上一轮大。

### 16.1 审计发现

1. **延迟已不是问题**：各工具调用 0.1–13 ms（中位数），`list_contacts` 0.3 ms，最重的 500 条最近消息 12 ms；常驻进程首次读微信库约 130 ms（预热后 14 ms）。再压延迟没有可见收益。
2. **固定开销已经很低**：15 份工具定义约 3,242 估算 token（紧凑 JSON 11,440 字节），instructions 486。冷启动约 320 ms，大头是 MCP SDK 的 import，`list_tools` 本身 1.8 ms，不在本项目的可优化范围。
3. **找到两处动态浪费 / 缺陷**：
   - `need_confirm` 候选被 `MAX_CANDIDATES = 10` **静默**截掉：联系人「同事」匹配 19 个，只回 10 个，没有任何字段说明还有更多。这违反「不静默截断」。
   - `search_messages` 默认 `hybrid`，在没有向量索引（默认状态）时所有命中都只来自 `keyword` 一路，每条还带 `"sources":["keyword"],"ranks":{"keyword":N}`（N 恰等于名次），不携带信息。第五轮已在单路模式下去掉它们，hybrid 单路这个默认态漏掉了。

### 16.2 改了什么

| # | 改动 | 位置 |
|---|---|---|
| 1 | `NeedConfirm` 新增 `total`（命中总数，`ChatContext.resolve` 恒记；旧的直接构造不带，默认 0）与 `truncated` 属性（`total` 多于候选数），CLI 与 MCP 都只读 `truncated` | `usecases/_core.py` `NeedConfirm` / `ChatContext.resolve` |
| 2 | MCP `_need_confirm`：未截断时带 `need_confirm` 与顶层 `untrusted: true`（第四轮起；候选元数据不可信）；截断时另带 `total`、`truncated: true` 与 `hint`（更完整的名字或 username 重试，或 `list_contacts(query=该名字)` 翻看其余，`next_offset` 续取）。`hint` 不写 `offset=10`：候选在「整串精确匹配有多个」时会收窄成那几个，此时 `list_contacts` 的顺序与候选不同，写死偏移会误导 | `mcp_server.py` `_need_confirm` |
| 3 | CLI 的 `_need_confirm`：stdout 候选 JSON 不变，stderr 说明行截断时追加「（共 N 个，只列了前 10 个）」 | `cli.py` `_need_confirm` |
| 4 | `search_messages`：hybrid 下全部命中的 `sources` 并集只有一路时，整体去掉每条的 `sources` / `ranks`（在 `mcp_budget.fit_budget` 之前决定，省下的字节也计入预算）；全部命中多路、截断后只剩一路时，也对最终切片去掉；截断后仍 ≥2 路就全部保留。工具描述同步改为「多路才含 sources/ranks」，并从同一描述里省了几个字，工具定义体积不变（3,242 / 11,440 字节） | `mcp_server.py` `search_messages` |
| 5 | `scripts/mcp_bench.py` 新增 `search_messages#hybrid`（默认 mode，合成环境无向量，即默认态）与 `get_recent_messages#ambiguous`（「同事」命中 19 个联系人） | `scripts/mcp_bench.py` |

### 16.3 前后对比

响应体积（`text_tokens`，服务端预算用的标定估算；旧 → 新，同一批次四轮，体积是确定的、两轮相同）：

| 场景 | 旧 | 新 | 变化 |
|---|---:|---:|---:|
| `search_messages` 默认 hybrid，20 条（无向量） | 2,559（4,763 字符） | 2,192（3,872 字符） | **−367（−14.3%）** |
| `get_recent_messages` 歧义「同事」（19 个命中） | 223（487 字符） | 299（612 字符） | +76（说清「共 19 个，只列了 10 个」与续取办法的代价；此前是静默丢 9 个） |
| 其余 14 个用例 | — | — | 0（`get_account_status` 139 → 138 的 1 token 差来自返回里随运行变化的数值，不是本轮改动） |
| 工具定义 15 份（旧口径估算） | 3,242 | 3,242 | 0 |
| instructions | 486 | 486 | 0 |

延迟中位数（毫秒；旧两轮 / 新两轮）。机器负载高，差异在噪声内，没有可归因的回归：

| 场景 | 旧 | 新 |
|---|---:|---:|
| 片段检索 hybrid | 10.6 / 9.1 | 9.7 / 11.4 |
| 歧义「同事」 | 0.6 / 0.6 | 0.6 / 0.6 |
| 全文检索 20 条（keyword） | 8.6 / 8.6 | 8.2 / 8.2 |
| 最近消息 50 条 | 3.1 / 2.4 | 3.2 / 3.2 |
| 全文检索 300 条 | 12.6 / 12.4 | 12.1 / 13.1 |
| 全量重导任务（`wait=60`） | 0.62 / 0.61 s | 0.58 / 0.58 s |

hybrid 在新版多做的只是对命中做一次并集（几十个元素），低于测量精度；新版 hybrid 两轮的 9.7 / 11.4 ms 跨度（1.7 ms）大于它与旧版的差。冷启动初始化 318–325 ms（旧）与 369–416 ms（新）的差异出在运行时机（新版在负载最高的时段跑，且本轮没有碰启动路径），不是改动所致，没有据此下结论。

复现：

```bash
# 新版（工作区）
.venv/bin/python scripts/mcp_bench.py --contacts 12800 --groups 230 --shards 6 --json /tmp/aw-r8/after1.json
# 旧版：解出 880ecfa 的 src，用新脚本跑
git archive 880ecfa src | tar -x -C /tmp/aw-r8/base_src
PYTHONPATH=/tmp/aw-r8/base_src/src .venv/bin/python scripts/mcp_bench.py --contacts 12800 --groups 230 --shards 6 --json /tmp/aw-r8/base1.json
```

### 16.4 不变量

- 工具名、参数、默认值、返回结构只做加法：`need_confirm` 未截断时与此前逐字节相同，截断时多出 `total` / `truncated` / `hint` 三个键；`sources` / `ranks` 在多路命中时与此前相同。
- 没有静默截断：候选被截时说明总数、已列数量与续取办法；hybrid 多路命中时 `sources` / `ranks` 完整保留。
- `untrusted`、`AGENT_WECHAT_DENY`、账号隔离未动。CLI 的 stdout JSON 形状不变。

### 16.5 考虑过但没做

- **列式 / 按行文本输出**：理论上还能再省一截，但会改返回结构，需要真实模型评测验证选工具与解析不退化，本轮不做。
- **去掉恒在的 `degraded: []`**：TOOLS.md 明确写了「信封总是带这个键」，去掉会破坏该文档化契约。
- **`export_full_history` 里 `id` 与 `task_id` 重复、`export_chat` 返回的绝对文件路径**：为兼容保留（调用方已按这些键取值）。
- **进度通知**：工具是同步的，长任务用 `wait` 参数长轮询，没有需要推进度的场景。
- **缩短 `msg_key`**：会破坏已交给模型和脚本的键，兼容代价大于收益。
- **隐藏低频工具**：会损害可发现性，15 份定义合计仅约 3.2k token，不值得。

### 16.6 验证

新增 `tests/test_mcp_round8.py`（11 项）：`total` 恒记（含恰好 10 个与超过 10 个），仅 `truncated` 按是否多于候选数判定；MCP 信封截断时带 `total` / `truncated` / `hint`、≤ 10 个与旧构造不多出键；`get_recent_messages` 端到端；hybrid 单路（`keyword` 或 `derived`）去掉 `sources` / `ranks`、≥ 2 路（含一条同时带两路）保留、多路截断后只剩一路也去掉；描述措辞。`bash scripts/check.sh` 全部门禁通过，3,188 项通过、9 项按默认配置排除。

### 16.7 下一轮方向

- 真实模型评测列式 / 行文本输出的收益与退化，再决定是否改返回结构。
- 有向量索引的真机上测 hybrid 多路命中的体积（本轮的节省只在单路默认态）。
- 候选很多时（>10）观察模型是否更愿意用 username 重试，而不是翻 `list_contacts`。

## 17. 第九轮（Phase 05）：工具定义、返回形态与预算渲染开销（2026-12-21）

基线为提交 `a555414`（Phase 00–04 已合并，`get_recent_messages` 遗留缺陷已修，**尚未做 Phase 05 的任何优化**）。全部合成数据（`scripts/mcp_bench.py --contacts 12800 --groups 230 --shards 6 --runs 30`：20 会话 × 1,500 条，6 个分片，1.28 万联系人），没有碰真实微信库，没有调用收费模型。旧源码用 `git archive a555414 src` 解到临时目录，以 `PYTHONPATH` 指向它运行同一份新脚本，运行时核对 `agent_wechat.__file__`。

> **token 数一律是脚本估算**，不是客户端实际计费：`est_tokens`（`mcp_budget`，按字符类别用 Claude 计数标定，合成工具结果上 ±4%，§9.4）与历轮沿用的旧口径（CJK 1 字 1 token、其余 3 字符 1 token，仅用于和 §15/§16 的数字衔接）。要真实计费请用 `claude -p "/context"` 与 `scripts/mcp_agent_eval.py`（会调收费模型，本轮未获授权，没有跑）。
> **延迟是在多代理并行、`uptime` 负载 4–8 的机器上测的**：旧版跑了三轮，其中第 1、3 轮明显被负载拉高（同一工具慢 2–4 倍），只取负载较轻的第 2 轮作对比；新版两轮之间也有 ±30% 的跳动。下表的延迟只用来说明「没有退化」，不据此宣称提速，除非差距远大于噪声（下面单列）。

### 17.1 前后对比

| 指标 | 旧 | 新 | 说明 |
|---|---:|---:|---|
| `tools/list` 字节（15 份，紧凑 JSON，含 annotations） | 12,473 | **11,922**（−4.4%） | |
| 工具定义估算 token（name + description + inputSchema，`est_tokens`） | 4,330 | **4,118**（−212，−4.9%） | annotations 不进模型上下文，未计 |
| 同上，旧口径 | 3,589 | 3,406（−5.1%） | 与 §15/§16 的 3,242 不可直接比：此后 Phase 03/04 加了字段说明 |
| server instructions | 797 字符 / 560 token | 不变 | 没有可再删的重复句（逐句核对，见 17.2） |
| MCP 冷启动（`initialize`，30 次中位数 / p95，ms） | 374 / 527（另一轮 393 / 475） | 355 / 462；356 / 413 | 未碰启动路径，差异在噪声内。`-X importtime`：SDK 约 296 ms，本项目各模块合计约 40 ms |
| `list_tools`（ms） | 2.1 | 1.9–2.0 | |
| server 峰值 RSS（MB，`RUSAGE_CHILDREN`） | 72.8–73.0 | 72.8 | 无变化 |
| 基准进程峰值 RSS（含造库与导出，MB） | 105–112 | 110 | 只用来前后对比 |
| 首个读微信库调用（冷 / 预热后，ms） | 148 / 17 | 148 / 15–17 | |
| `bench_media_budget.py`（500 keys，单次调用中位数） | 271–302 ms | **176–203 ms**（约 −33%） | 同机交替 4 轮 A/B，`--repeat 7`；完整序列化次数 425–428 不变，门槛 600 未动 |

典型返回（字符 / 估算 token）与 p50 / p95 延迟（ms；旧 = 第 2 轮，新 = 两轮用「；」隔开）：

| 场景 | 旧 字符 / token | 新 字符 / token | 旧 p50 / p95 | 新 p50 / p95 |
|---|---:|---:|---:|---:|
| `get_recent_messages` 默认 50 条 | 3,184 / 1,994 | 2,834 / 1,819（−8.8% token） | 4.1 / 4.5 | 3.1 / 5.2；3.1 / 4.0 |
| `get_recent_messages` 15 条 | 1,075 / 654 | 963 / 598（−8.6%） | 3.4 / 4.3 | 3.0 / 3.7；2.7 / 4.1 |
| `get_recent_messages` 500 条（受预算截断） | 28,297 / 17,980 | 26,912 / 17,573（−2.3%） | 21.0 / 23.1 | 14.2 / 16.9；14.7 / 16.2 |
| `search_messages` 关键词 20 条，不限会话 | 3,932 / 2,235 | 3,917 / 2,218（−0.8%，窗口提示变短） | 9.8 / 13.2 | 10.1 / 10.7；10.3 / 13.1 |
| `search_messages` 关键词 20 条，**限定 contact**（`keyword_lookup`） | 3,045 / 1,797 | 2,485 / 1,547（**−13.9%**） | — | — |
| `search_history` 默认 20 条 | 3,932 / 2,208 | 不变 | 8.8 / 10.1 | 10.1 / 17.1；9.1 / 10.1 |
| `get_message_context`（按键 / 按 at） | 526 / 313；489 / 292 | 不变 | 2.9 / 3.3；3.1 / 3.7 | 5.0 / 6.5；3.7 / 4.4 与 3.5 / 3.9；3.4 / 4.0 |
| `get_message_media` / `get_message_parts` | 245 / 107；305 / 159 | 不变 | 4.2 / 4.5；3.9 / 4.1 | 6.4 / 7.9；5.5 / 6.3 与 4.9 / 5.5；4.5 / 5.1 |
| `get_account_status` / `list_contacts` / `get_task_status` | 314 / 139；1,618 / 745；2 / 1 | 不变 | 3.4；0.3；0.1 | 3.5–4.5；0.3；0.1 |

上表里 `get_message_context` / media / parts 的新版 p50 比旧版第 2 轮高 0.6–2 ms，但这三个工具的代码路径本轮只多了「短键缓存命中」（不会更慢），新版第 2 轮已回落到旧版水平，判为噪声。真有差距的只有两处：**`get_recent_messages` 500 条**（约 −30%，来自 for_agent / 短键渲染更便宜与少发的 `sender`）和 `bench_media_budget`（−33%）。

脚本化任务流（`mcp_bench.py` 的 `FLOWS`，离线、不调模型；**只量「照这个流程走」的调用数与返回合计，真实 Agent 走哪条路由模型决定**）：

| 任务 | 旧流程（skill 0.6.1，旧代码） | 新流程（skill 05，新代码） |
|---|---|---|
| 回复·简单（最后一两句寒暄 / 确认） | 1 次调用，1,994 token（`limit=50`） | 1 次调用，**598 token（−70%）**（`limit=15`） |
| 回复·需要背景（近况 + 检索 + 上下文） | 3 次，2,885 token | **4 次**，2,626 token（−9%）：多一次「往前翻 30 条」 |

也就是说：渐进读取让最常见的简单回复少读 70% 的返回；需要背景时多一次调用、总量略少。**调用数没有因此下降**，这一点不夸大。

### 17.2 05-A 工具定义

- **审查结论**：15 个工具名与职责边界清晰，`search_history` / `search_messages` / `semantic_search` 三者的分工句保留（路由信息）；inputSchema 已无 `title`、无 `null` 联合、无参数描述（语义都在工具描述里），没有可再瘦的结构；annotations（约 1.1 KB）不进模型上下文。**没有合并工具**。
- **删掉的重复**：Phase 04 给 `get_recent_messages` / `search_history` / `get_message_context` 的描述各加了一段 `next_cursor` / `over_budget` / `content_range` 的机制说明（每段约 70–90 字），而这些在**真正截断时**的 `hint` 里本来就会逐句说明（只在需要时付 token）。静态描述里删掉，hint 补上 `content_range=[起,止,总]` 的含义和「与原 `msg_key`/`at` 同传」（`get_message_context`）。`get_message_parts` / `get_message_media` 的 `omitted_*` 同理（hint 已写「缩小 keys 分批再查」）。`get_recent_messages` 里「文字消息取前后文用 `at`」与 instructions 重复，删。
- **保留**：路由、参数含义、副作用（`build_vector_index` 的 `rebuild` 清空重建、导出类的幂等 / 贴纸的 CDN 明文 HTTP）、数据范围、证据来源（`matched_in` / OCR·ASR 非原话）、隐私约束（`untrusted`、金额与用户名照实返回、`out_dir` 限制）、必要分页指引（instructions 的 `next_*` 总则）。
- instructions 逐句核对：每一句都是跨工具约定或安全约束，没有与某个工具描述逐句重复的，不动。

### 17.3 05-B 返回形态

| # | 改动（均只改 MCP 形态，CLI 不变） | 理由 / 证据 |
|---|---|---|
| 1 | `search_messages` 限定 `contact`：顶层给一次 `chat_id`，命中不再逐条带 `chat_id`，也不再给 `chats`（与 `search_history` 同口径） | 限定会话时每条命中的 `chat_id` 必同一个；`keyword_lookup` 流程 −14% token |
| 2 | `semantic_search` 命中经 `slim_hit`：`ts` → `when`、`is_self` 并进 `sender`；限定 `contact` 时 `chat_id` / `display` 只在顶层 | 与 `search_*` 同形，原来同时带 `ts` 与 `when`、`is_self` 与 `sender`；未测真实向量库的体积（合成环境无向量），按每条省约 32 字符估 |
| 3 | `get_recent_messages` **私聊**里对方的 `sender` 省略（它就是顶层 `display`）；自己仍是「我」；**群聊每条保留**，群成员恰好与群同名也不会被当成对方（有用例）；`sender` 与 `display` 不同（名册降级等）时照给 | 50 条 −8.8% token（1,994 → 1,819）。**未经真实模型评测**：可理解性只靠推理（省略 = 对方，与「我」对称）与形态测试，建议授权后用 `mcp_agent_eval.py` 复核；这一项单独成提交，需要回退时只改 `get_recent_messages` 里那几行（`endswith("@chatroom")` 块） |
| 4 | `search_messages` 的窗口提示 `_WINDOW_HINT` 缩短（77 → 62 字符） | 只要某一路取满窗口就会带，常见 |

评估后**没做**（理由）：

- `search_history` 的 `chats` 与 `chat_hits` 合并成一个字典：两者按同一批 chat_id 为键，合并能省约 100 token / 次，但会破坏文档化契约（TOOLS.md §6 / §14 的两个独立键），需要真实模型评测验证解析不退化。
- 去掉 `search_history` 的 `mode`（fts / short / like）与 `total`：可由结果推导，但各约 10 token、且 TOOLS.md 已承诺；不值得改契约。
- `get_message_media` 的 `path` 改相对 `out_dir`：列 200 条时可省数千 token，但 Agent 要自己拼绝对路径才能打开文件，可理解性风险大于收益。
- 字段字典 / 列式输出：同 §16.5，未做真实模型评测不改结构。
- `degraded: []` 恒在：TOOLS.md 明确是契约。

**Phase 03 遗留：有向量索引时 `truncated` / `window_exhausted` 几乎恒真** —— 判定：**成立，且会诱导多余动作**。语义检索按相似度取近邻，窗口 `min(limit×4,100)` 外永远还有更远的；原判据 `truncated = 命中少于去重数 或 window_exhausted` 于是在有向量索引时几乎恒为真，而 `search_messages` 不分页，Agent 看到 `truncated: true` 只能缩范围或换词重搜（instructions 写着「不要当作已取全」）。复现（假嵌入器，所有文档同一向量）：关键词只命中 5 条（全部在结果里）、语义一路取满窗口，修前 `truncated: true`。修正：`truncated` 只看**精确匹配**的两路（关键词、OCR/ASR 派生文本有命中没给出）与总字符预算；语义一路取满窗口**仍如实写在 `window_exhausted`**（与 `candidates_capped`），文档写明「要更多相近的用 `semantic_search(offset)`」。诚实性不变：没有任何「少报」——关键词 / 派生漏了命中照样置位；语义本来就没有「全部」可言。限制：我没有真实向量库，「几乎恒真」的频率是机制推导加假嵌入器复现，没有统计真机比例。

### 17.4 05-C profiling 与调用链

`cProfile`（合成库，每个工具预热后调 10 次）的结论：

| 热点 | 占比（该工具单次调用，cProfile 口径，含 profile 自身开销，只看相对大小） | 处置 |
|---|---|---|
| `for_agent` 递归 + `messages.short_key`（每个键每次渲染都重新拆键校验） | `bench_media_budget` 里七成以上 | **已优化**：`mcp_budget.short_key` 做 `lru_cache(8192)`（纯函数、有界），`for_agent` 对标量不再递归；`tests/test_mcp_budget.py` 与朴素参考实现逐字对照 |
| 写闸门（`private._write_gate_refuses` → `container_verdict` → `Path.resolve` + `samefile`，每次开库 / `ensure_home_dirs` 都跑，一次调用 5–8 次） | `search_messages` 约 27%、`get_message_context` 约 40%、`get_message_parts` 约 47%（约 2–3 ms） | **只记录，不改**：热点在 `store.py` / `private.py`（`store._refuse_unsafe_db_paths`），归 Phase 07；而且这是安全闸，缓存判定会让「符号链接被换走」的检测失效。可选的安全做法：同一次 `store.connect` 内对同一父目录只判一次，**不要跨调用缓存** |
| `_refresh_roster` / `chat_hit_counts`（`search_messages` 各约 3.9 ms） | 各约 20% | 记录；在 `usecases/_core.py` / `search.py`，非本块 |
| 读微信库：每片 `_keyed_snapshot` 约 1 ms、解密打开 | `get_recent_messages` 约 55%（打开分片） | 记录；已有预热与分片提示（§9.5） |
| 账号识别、联系人解析、名册读取 | 联系人解析 0.4 ms / 次（§15 的名字索引缓存） | 无需再优化 |
| SQLite 连接 / schema 检查 | `store.connect` 约 4 ms，其中闸门约 2.4 ms | 同上（闸门是大头，连接本身 §15 已共用） |
| 冷启动 | SDK import 约 296 ms，本项目约 40 ms | 不在可优化范围 |
| 后台任务轮询 | §15 已改 Condition 唤醒 | 无 |

`bench_media_budget` 评估过但**没做**的方案：① 按条目序列化大小做「下界」剪枝（总长 ≥ Σ条目长，可跳过离边界远的探测；估约省一成渲染，且要给 `fit_axes` 加渲染器专属参数）；② 增量计费 / 缓存响应（元数据随「是否留全」非单调，正是 Phase 04 A1 / A2 要避免的，旧代码就是因此判错）。渲染次数 425–428 与算法、最终序列化校验、门槛 600 都没动。

### 17.5 遗留缺陷：`get_recent_messages`（Phase 04 A5 / B4）

- ① 同一秒整块放行、没有 `next_cursor`；② `fit_budget` 漏算按天分组外壳：每天 1 条短消息、`limit=500` 时修前 41,604 字符 / 19,969 估算 token（Phase 04 记的是 41,583 / 20,660），超过自己 4 万字符 / 18,000 token 的预算。
- 现在：整份响应经 `fit_axes` 判定；500 天 × 1 条的首页 33,293 字符 / 18,000 估算 token（≤ 预算），2 页翻完，逐条与基准一致；同一秒 50 条 × 约 1,200 汉字、`limit=5`：首页 16,263 字符 / 17,398 token，5 页（旧：整秒约 6.6 万字符）。单条 7 万字符正文按 `content_range` 分段，拼回逐字相同。契约见 TOOLS.md §3，与 ADR-0005 一致。

### 17.6 复现

```bash
# 新版（工作区）
.venv/bin/python scripts/mcp_bench.py --contacts 12800 --groups 230 --shards 6 --runs 30 --json /tmp/aw-p5/new.json
# 旧版：解出 a555414 的 src，用新脚本跑
git archive a555414 src | tar -x -C /tmp/aw-p5/base
PYTHONPATH=/tmp/aw-p5/base/src .venv/bin/python scripts/mcp_bench.py --contacts 12800 --groups 230 --shards 6 --runs 30 --json /tmp/aw-p5/base.json
# 媒体预算基准（旧版要把脚本复制到解出的目录下，它按自己所在位置找 src）
.venv/bin/python scripts/bench_media_budget.py --repeat 7
```

`--runs 30` 才有意义的 p95（`_p95_ms` 用最近秩法，样本少于 20 个时就是最大值）；`server_peak_rss_mb` 是已结束的 server 子进程的 `ru_maxrss`（macOS 字节 / Linux KiB 已换算）。
