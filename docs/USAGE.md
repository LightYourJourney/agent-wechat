# USAGE — 使用指南

> 本文档面向使用者，覆盖典型场景与工作流：读取近期记录、生成回复建议、全量导出、
> 检索历史（关键词与语义）。工具参数与返回结构的完整说明见 [TOOLS.md](TOOLS.md)。

## 0. 两种使用方式

| 方式 | 适合 | 入口 |
|---|---|---|
| **Agent 对话** | 日常「帮我回复 XXX」 | Claude Code / Codex 中的 MCP 工具 |
| **命令行** | 脚本、探索、排障 | `uv run agent-wechat <子命令>` |

两者共享同一核心逻辑，结果一致。以下命令均省略前缀
`uv run --directory ~/agent-wechat`；若已做全局安装
（[INSTALL.md](INSTALL.md) §2.1，`uv tool install --editable`），则任何目录直接裸敲
`agent-wechat <子命令>` 即可。

## 1. 场景一：为某联系人生成回复建议（最常用）

**Agent 方式**（已装 `wechat-reply` Skill 时）——直接在 Claude Code 里说：

```
帮我回复 XXX
```

Agent 会直接调用 `get_recent_messages("XXX", limit=15)` 先读近期 15 条（够用就停；需要背景再用 `before_ts=next_before_ts` 往前翻，或按关键词检索）
（名字直接可用，重名时返回候选；未登录或密钥未就绪时工具直接报错给 hint，不必预先调 `get_account_status`）→ 生成 2-3 条不同风格的候选回复。
若「XXX」匹配多个联系人，Agent 会列出让**你**确认，不会猜。

**CLI 方式**：

```bash
# 1) 把口述名字解析成 username
agent-wechat contacts "小李"
# wxid_abc123def456    direct    小李（产品）

# 2) 实时读取最近 30 条（时间正序，"我"表示本人发送）
agent-wechat recent wxid_abc123def456 -n 30
# [1789045400] 我: 今晚一起吃饭吗
# [1789045521] 小李: 好啊，七点老地方？
```

> `recent -n` 的范围是 **1-500**（与 MCP 的 `get_recent_messages` 同一口径，超出按
> 500 处理；非正值按 1 处理）。`-n 1000` 只会返回最多 500 条。
> `recent` 按**消息时间**取最近的 N 条（首页也是；编号与时间顺序不一致的会话——补同步、历史迁移——
> 不会漏一段），代价是要扫该会话在最新分片里的整张表：大会话首读略慢（合成加密库实测 2 万条约多 40 ms，
> 10 万条约多 250 ms）。

把输出交给任何 LLM 即可生成回复建议；Skill 工作流中这一步由 Agent 自行完成。

## 2. 场景二：历史检索

> 前提：已完成一次全量导出（见场景三），检索查的是本地索引库。

```bash
agent-wechat search "周末爬山"                  # 全库检索
agent-wechat search "合同" --contact wxid_abc123def456   # 限定会话
```

返回（CLI 只打印时间、会话、发送者与正文前 120 字；`【】` 命中高亮只在 MCP `search_history` 命中的 `snip` 里）：

```
mode=fts total=2
  [1789045400] wxid_abc123def456 小李: 周末爬山的那天记得带水
```

> 发送者一列显示人名（群昵称优先，其次备注、昵称）；`is_self` 为布尔值（`retrieve` / `context` 的 JSON 原样给出），CLI 文本里本人消息显示为「我」。
> 名册来自索引库的 `display_names` 表——改完备注或群名片后**不需要重新导出**，
> 查询前会自动刷新（默认 900 秒一次）。
> `recent` / `search` / `semantic` 的输出中本人消息的发送者显示为 `我`。

> 微信升级改了库结构时，受影响的能力会降级并在 stderr 给出一行说明（如「显示名暂不可用」）；
> 需要人工对照结构时跑 `agent-wechat inspect`。

> 名册有 900 秒 TTL。若某次刷新恰好撞上 `contact.db` 的结构漂移，那份**不完整**的名册
> 照样写进索引库（有总比没有好），但**不记刷新时间**——于是下一次 `search` 会重新刷新、
> 再给一次降级说明，只要漂移还在，每次检索都会带着它（代价是每次检索多解密一次
> `contact.db`）。漂移消失后的第一次刷新恢复正常的 900 秒 TTL。`recent` 不走索引库，
> 每次调用都重新探测。

**分词规则**：≥3 个字符走 FTS5 trigram（精确子串，快）；1-2 个字符走短词索引（`mode=short`，
schema v14：单字 + 相邻双字，命中集合与逐行 LIKE 完全相同——ASCII 字母不分大小写、其它文字区分，
不跨空白，emoji 算一个字），不限 `--contact` 也是毫秒到几十毫秒。升级到 v14 后存量要在之后的导出 /
同步里分批补建，补完之前 1-2 字查询照旧逐行扫描（`mode=like`，较慢、结果完整），并提示「短词索引补建中
（已补 N/M）」；进度看 `agent-wechat doctor` 的 `fts.short`。
**大小写**：≥3 字照 FTS5 trigram 的 Unicode 简单折叠（`Ä`/`ä`、`Σ`/`σ`/`ς`、全角 `Ａ`/`ａ` 互配；`ß` 不等于 `ss`），
全文索引用不了时的逐行兜底（索引结构不完整、首次导出进行中）按同一口径；**1–2 字只折叠 ASCII 字母**
（`ä` 搜不到 `Ä`、`ａ` 搜不到 `Ａ`——要跨大小写搜这类字母请多给一个字凑够 3 字）。派生文本检索（`derived search`）同此口径。
关键词匹配消息**正文**（不匹配会话 id），也匹配**回复里被引用的原话**与**合并转发里的子消息**（第十轮；
只在那里命中时行尾带「（命中引用原文：…）」/「（命中转发记录：…）」，MCP 里是 `matched_in`，见 TOOLS.md §6）；
`search -n` 的上限是 **1000**（与 MCP `search_history` 的 `limit` 同，超出按 1000 处理）。

**Agent 方式**：「我和 XXX 聊过 XX 吗」→ Agent 调 `search_history(query, contact=...)`。

## 3. 场景三：全量导出（首次使用必做）

```bash
# 全部会话
agent-wechat export
# 完成后输出：完成：本轮 841584 行；索引总量 {'messages': 841584, 'chats': 772, ...}

# 仅导出某个会话
agent-wechat export --contact wxid_abc123def456

# 微信升级 / 索引疑似损坏后：忽略水位线全量重扫（幂等，不会产生重复行）
agent-wechat export --full
```

**特性**：

- **流式落库**：逐分片读取（进程内解密、明文不落盘；快照用后即焚），内存占用恒定，与库大小无关
- **幂等**：主键去重，重复导出不产生重复行
- **断点续传**：中断后直接重跑 `export`，从水位线继续
- **增量**：再次运行只导出新消息（秒级）——**前向判据是「分片内 `local_id` 有没有超过
  水位线」，不是内容比对**。
- **历史回看（Phase 02）**：每轮增量还会**重读**每个 `(分片, 会话)` 的一小段旧消息
  （默认 100 行/轮，可用环境变量 `AGENT_WECHAT_AUDIT_ROWS` 调成 1–10000 的整数；非法值
  会让增量导出直接报错，而不是静默回落默认），游标走到表尾绕回 0，于是整段历史在若干轮内被完整覆盖一遍。
  旧行被改写（编辑、或对方用同一个 `local_id` 覆盖正文）、或会话名后来才解析出来时，
  **下一轮覆盖到它就会修正** SQLite 与 FTS，并在 `pending_reembed` 里投递重嵌标记
  （供向量索引后续增量）。
  - **有界但非实时**：一轮只回看一小段（多解码约 7.7 万行，约全量的 9%）。想立刻确认
    某段历史，跑 `export --full`（分钟级，全量重扫；full 本身不做回看）。
  - **删除只标记、不删**：源库里某条消息真的没了（你在微信里删了，或被缓存淘汰），索引里那行
    **留着、照样检索得到**，但回看（或 `export --full`）读到它所在的那段区间时会标上「微信里已删除」：
    CLI `search` / `semantic` 在行尾加「（微信里已删除）」，`retrieve` / `context` 的 JSON 里带
    `"source_deleted": true`，`chat export` 的 HTML/MD 在那一条上标注，工作台的结果、证据与时间线
    同样标出。标记是保守的：只在确实读过的区间里、对打开成功的分片里还在的那张会话表核对；分片文件
    消失、分片解不开、会话表整张不在都**不标**（分不清是删了还是搬走了）——行留着，游标不推进。
    之后若又在微信里读到同一条（同一 `msg_key`），标记自动清掉。`recent` 读的是微信本身，没有这个标注。
  - `tests/test_reader_export_pipeline.py::
    test_rewrites_are_caught_by_the_audit_pass_but_not_by_forward_scan` 把这两半
    （前向看不见 / 回看能看见）都钉住了。

**规模参考（本机实测）**：约 500MB 加密源库、84.1 万条消息 / 772 个会话，
全量约 1.5-2 分钟；微信在线时的增量更新秒级完成。

## 4. 场景四：语义检索（关键词记不全时）

> 增量构建（不带 `--rebuild`）会先按水位线嵌入新消息，再消费 `pending_reembed` 脏队列：
> 历史改写只重嵌改动的那条 + 受上文前缀影响的后继。`agent-wechat vector-status` 可看
> 队列积压与失败次数，以及各账号近似索引的状态（`ann`：present / stale / missing / below_threshold /
> invalid，文件大小、上次写入时间与方式、上次失败的原因）。
>
> 前提：先做一次全量导出（见场景三），再建一次向量索引。索引读的是本地已导出的消息库，
> 不是实时微信数据——新消息要重新 `export`，再跑一次 `vector-build`（增量）才能检索到。

```bash
# 1) 构建本地向量索引（长任务，本机 CPU 推理；首次会下载约 95MB 模型文件）
agent-wechat vector-build
#   已嵌入 5120 行…
# 完成：本轮嵌入 812345 行，跳过 29239 行

# 2) 语义检索：按「意思」找，不要求原话一致
agent-wechat semantic "上次说的那个爬山的安排"
# mode=semantic total=3
#   [1789045400] wxid_abc123def456 小李: 周末爬山的安排定了吗  distance=0.1842

# 限定单个会话 / 调整返回条数（默认 10）
agent-wechat semantic "合同什么时候签" --contact 小李 -n 5
```

**与 `search` 的分工**：精确关键词、人名、专名用 `search`（FTS5 更快更准）；
**记不清原话**的模糊意图（「上次说的那个…」）用 `semantic`。两者索引互不影响，可同时使用。

**参数**：

| 参数 | 适用 | 说明 |
|---|---|---|
| `--account <wxid_xxx_hex4>` | 两者 | `vector-build` **省略时索引全部账号**——与其它子命令（省略即当前登录账号）相反；指定时按本地索引校验（索引里没有该账号的消息即报错）；`semantic` 省略即当前登录账号 |
| `--rebuild` | `vector-build` | 先清空索引再全量重嵌（换模型后必须，或索引异常时重建）；带 `--account` 时只清该账号，**换模型必须不带 `--account`** |
| `--contact 名字` | `semantic` | 限定单个会话（username 或展示名；重名会提示，不会猜） |
| `-n N` | `semantic` | 返回条数，默认 10 |
| `--max-distance D` | `semantic` | cosine 距离上限（0–2），更远的命中不输出；默认 0.45，传 2 不过滤 |

**特性**：

- **断点续传**：中断 / 崩溃后直接重跑 `vector-build`（**不带 `--rebuild`**），从水位线继续
  （不重复嵌入）；`--rebuild` 会重置进度，中断后重跑要从头。**内容被改写（撤回/编辑）由
  `pending_reembed` 脏队列处理**——手动 `vector-build` 一次清空，`sync` 的向量阶段限时 60 秒（剩下的留给下一轮，见本节开头），
  不需要 `--rebuild`
- **进度**：每约 5120 行打印一次「已嵌入 N 行…」，结束打印本轮嵌入/跳过行数
- **本机闭环**：嵌入在本机 CPU 完成（fastembed + bge-small-zh-v1.5），聊天内容不外发
- **可选安装项**：需先 `uv sync --extra semantic`；没装时 `vector-build` / `semantic` 报「未安装语义检索组件」，`retrieve --mode hybrid` 只剩关键词和已有 OCR/ASR 派生文本两路（`degraded` 里说明语义检索不可用）
- **近似索引（ANN）**：某账号向量数 ≥ 5 万时，`vector-build` 结束前顺带为它建一份 usearch 近似索引
  （`~/.agent-wechat/vector_ann/`，int8 量化；同在 `[semantic]` 里），不加 `--contact` 的 `semantic` 先用它
  挑候选、再回 sqlite-vec 精确算距离，结果与精确检索相同、更快。向量有增删后它按过期处理（退回精确检索，
  stderr 印一行降级说明），下一次 `vector-build` / `sync` 自动刷新：变动不超过 5% 时只写一份小的增量文件
  （主文件不动、不载入内存，刷新时的内存只是增量）；超过 5%、或当天第一次构建时把增量合并进主文件（这时整份
  载入一次，63.5 万向量的主文件约 420 MB）；超过两成则整份重建（50 万向量约 4 分钟）。每个进程首次用它前
  核对文件的 sha256 与条数，坏了同样退回精确检索。向量数跌破 5 万（如 `purge --chat` 之后）就不再建、也不再
  提示。没有 ANN 时一切照旧。`vector-status` 的 `ann` 显示增量条数、墓碑数与上次合并时间
- **长的合并转发每一条子消息都搜得到**：转发消息的主向量只带子消息开头约 200 字，更长的转发另按子消息边界切成
  每段约 400 字、各一个向量；命中哪一段都只返回那条转发一次（距离取最近的那段）。`vector-build` 打印的行数、
  `vector-status` 的 `embedded` 按消息计，`ann.accounts.<账号>.vectors` 按向量计（含分段）。升级后第一次
  `vector-build` 会把存量的长转发重嵌一遍（本机 269 条，多出 510 个向量）

**已知限制**（细节见 TOOLS.md §7–§8）：

- 输出中的 `distance` 越小越相近；**默认只输出距离 ≤ 0.45 的**（真机抽样：相关的落在 0.26–0.42，明显无关的
  0.46–0.55）。一条都不够近时输出 `total=0`，stderr 印「提示：没有足够相近的结果…」；要看最近的 N 条不论远近，
  加 `--max-distance 2`。上限之内边缘的几条仍要自己看 `distance` 判断
- 一次最多看最相近的 4096 条候选（sqlite-vec 的上限），补取候选另有约 0.5 秒的耗时预算。已销毁消息等被
  过滤掉、到了上限或预算仍不够 N 条时，stderr 印「提示：…」（两种情形措辞不同）——这时限定 `--contact`
  能找到更多。翻页（MCP 的 `offset`）不重不漏：后补的候选只接在已有结果后面；机器忙时深页可能变短
- **增量运行**（不带 `--rebuild`）会自动回查每个会话水位线前的最近一条可嵌入消息作为「上文」前缀
  （不设条数上限，中间隔着多少图片/系统消息都找得到；旧库里同一会话真名与 `md5:` 混存时两种 id 一起找）
- `--contact` 传展示名时**重名/未命中会报错**（不猜，也不会静默返回空）；无法确定时先用
  `contacts` 取 username。能解析、但该会话**一个向量都没有**（还没导出、导出后还没
  `vector-build`，或没有可嵌入的文本）时返回 0 命中，并在 stderr 印「下一步：…」说明
  怎么补——与「确实没有命中」分得开

**Agent 方式**：Agent 调 MCP `build_vector_index`（长任务，用 `get_task_status` 查进度）与
`semantic_search(query, contact=...)`——与 CLI 同源，参数与返回结构见 TOOLS.md §7–§8。

## 5. 场景五：LLM 蒸馏准备

导出后的数据在 `~/.agent-wechat/index.db`（SQLite），每条消息含
`chat_id / sender_id / is_self / ts / msg_type / content` 结构化字段，可直接 SQL
取用或转 JSONL：

```bash
uv run python - <<'EOF'
import sqlite3, json
con = sqlite3.connect("file:/Users/you/.agent-wechat/index.db?mode=ro", uri=True)
con.row_factory = sqlite3.Row
rows = con.execute("""SELECT chat_id, sender_id, is_self, ts, content
                      FROM messages WHERE msg_type=1 ORDER BY chat_id, ts""")
with open("distill.jsonl", "w") as f:
    for r in rows:
        f.write(json.dumps(dict(r), ensure_ascii=False) + "\n")
EOF
```

> ⚠️ 蒸馏产物是明文聊天档案：注意存放位置与清理时机（见 SECURITY.md §4）。
> 未来的按对话窗口切片/分块蒸馏格式为规划中功能（见 CHANGELOG）。

## 6. 场景六：朋友圈导出

把本账号可见的朋友圈（动态正文、作者、时间、评论、点赞）导出为**单文件 HTML 时间线**，
双击即可离线阅读。**默认零网络**——不加 `--with-media` 时不发任何网络请求。

```bash
# 默认：全量、离线（媒体默认标「远程，未下载」；kind=other 的标「外部链接媒体」）
agent-wechat moments export
# 已导出 1981 条动态（评论 1349 / 点赞 1197）
# 覆盖：2013-02 ~ 2026-09（微信本地缓存窗口，非完整历史）
# 媒体：已下载 0 / 未下载 5304 / 失败 0
# 评论表情/图片：已下载 0 / 未下载 440 / 失败 0
# 产物：/Users/you/.agent-wechat/moments/index.html

# 限定月份（逗号分隔 YYYY-MM）；--chat 按**作者**筛选（名字或 wxid），不是「会话」
agent-wechat moments export --months 2026-01,2026-02 --chat 小李

# 联网下载媒体本体——本项目零网络红线上本次新增的显式例外
agent-wechat moments export --limit 5 --with-media
# 输出形状同上；媒体三桶（已下载 / 未下载 / 失败）的数值随当日缓存与服务端保留策略而变
```

> 上面两段注释里的是**示例输出**（取自 2026-09-22 本机实测；「评论表情/图片」那行取自 2026-12-01）。数字随微信本地缓存的增长
> 而变，**不要拿它当验收基线**——要核对请以自己机器上同一次运行的前后一致性为准。

**参数**：

| 参数 | 说明 |
|---|---|
| `--chat <名字\|wxid>` | 按**作者**筛选；省略 = **不限作者**（含自己的动态）。消歧三态（命中 / 多命中 / 未命中）与其它子命令一致 |
| `--months 2026-01,…` | 逗号分隔的 `YYYY-MM`，按动态时间过滤；省略不限 |
| `--with-media` | **默认关**。开启才向微信 CDN 下载并解密媒体本体；**本机媒体总量约 1.5 GiB，其中本期新增约 0.62 GiB**（小视频 / 视频号 / 视频封面这批内容此前是 0，见下方「产物与代价」） |
| `--out DIR` | 输出目录（默认 `$AGENT_WECHAT_HOME/moments`）；目录 0700、文件 0600 |
| `--limit N` | 动态条数上限（下界 1，无上界；默认 2000）；触顶时 stderr 多一行「注意：触及 --limit，还有 N 条更早的动态没进来」。截断按**时间倒序**留最新的那些 |

**产物与代价**：

- 产物是 `index.html`（单文件自包含，内联 CSS）+ `media/<类型>/<月份>/<名>.<ext>`，`<名>` 是
  「帖子主键 + 媒体 md5」的哈希（好友可以在帖子里填任意 md5，只按 md5 命名会让不同帖子共用一个文件）；
  升级前按 md5 命名的旧文件仍复用，但只在它的修改时间不早于帖子发布时间时才认。
  视频多一份**封面**，与本体**同目录**：`media/video/<月份>/<名>_thumb.jpg`（本体下载成功
  且封面也拿到时才落盘；落盘点在 `sns_media.resolve_post_media`）。封面**同样受 CDN 白名单约束**：宿主不在白名单的封面
  （真机 158/181 在 `vweixinthumb.tc.qq.com`）**静默跳过，一个计数器都不进**——既不算
  `media_failed`，也不算 `media_not_downloaded`（各桶只数 `p.media` 的成员，而**视频封面**
  不是——它由本体那条媒体派生，不在 `p.media` 里）。**别把两种封面混为一谈**：
  **视频号封面**由 `_finder_media` 产成一条 `AUTH_READY` 媒体、**是 `p.media` 的成员**，
  照常计进各桶（下载成功算 `media_downloaded`，宿主不在白名单算 `media_not_downloaded`）。
- **耗时与体积（本机实测，2026-09-22）**：1,981 条**离线**导出约 11 秒、HTML 约 0.9 MB
  （含外链 / 视频号块，会随卡片数增长）。`--with-media` 是**逐条顺序**下载（不并发），耗时
  随媒体数线性增长——实测 22 张约 17 秒。**本期起下载量多出约 0.62 GiB**（小视频 622.8 +
  type=7 10.5 MiB，两者均为**卡片声明值**而非实际落盘量；视频封面可达仅 23 张、实测单张
  27.9 KB，合计 <0.01 GiB；此前这批是 0）。**本机媒体总量约 1.5 GiB**。
  **重导时磁盘上已有的媒体（含视频封面）直接复用、不再请求**（算入「已下载」）：CDN 已清理或离线时，
  上次下好的图不会被降级成「远程，未下载」占位；只有磁盘上没有的才会下载（首次仍要下这么多）。
  下载只认 HTTP 200，响应体短于 `Content-Length`（连接中途断开）按失败重试，408 / 429 也重试，
  不会把半截文件当成功落盘。
- **默认不下载任何图片**：朋友圈媒体只有远程 URL；本机微信缓存的朋友圈图与动态对不上
  （文件名四种哈希变体全部 0 命中），所以不参与渲染。要新下图必须开 `--with-media`；但输出目录里
  **上次带 `--with-media` 已下好的产物**（含视频封面与评论表情 / 图片）不加开关重导时照样引用、算入「已下载」
  ——只做本地探测，不联网。
- **四类卡片**（本期起可读）：**外链**（正文里的链接，渲染成可点标题 + 主机名徽章；**只导出
  卡片自带元数据，不做预览抓取**，故仍是零网络——本机 178 条里混有 4 个垃圾推广域名，
  抓取会把本机 IP 暴露出去）、**视频号**（媒体在 `ContentObject/finderFeed` 下，解析昵称 /
  描述 / 时长并下载封面；**视频本体不下载**）、**小视频**（卡片 `type=15`，token 在 URL
  查询串里，下载视频本体）、**`type=7`**（卡片级 `ContentObject/type`，其媒体是 `type='2'`
  的无签名公开图，可直接下载）。
- **`media_failed` 是常态而非错误**：微信服务端会清理老媒体，本期 **620 条可下载媒体里
  实测 58 条未落盘**（约一成，且 58 是上界）——对象早被清理，换一条也一样。单条失败只计数，
  不中断整次导出。下载到的 JPEG / PNG 没收尾（连接中途断开却没被长度校验发现）同样计失败、不落盘，下次重下。
  **它计的是失败次数而非媒体条数**（一条视频本体成功、封面失败时同时贡献
  `media_downloaded +1` 与 `media_failed +1`）；**白名单外的媒体不计失败**——它们落
  `media_not_downloaded`（「不去取」而非「取失败」）。
- **降级说明同类只写一条**（带条数，走 stderr），目前三个来源：「下载成功、但解密后不是
  已知图片格式」、「评论表情/图片下载后不是已知图片格式」、「动态 XML 解析失败被跳过」。后者在页首另有一行「解析失败 N 条」——
  没有它，「0 条动态」与「这个账号没有朋友圈」在产物里分不出来。
- **评论里的表情与图片**（「评论表情/图片」那行，按**件**计，三桶口径同正文媒体）：同受
  `--with-media` 开关，开了才下载、在评论正文后以图片渲染，落在 `media/comment_emoji/<月份>/` 与
  `media/comment_image/<月份>/`（文件名同样含帖子主键，重导时已有文件直接复用）；没下到的仍是占位
  ——表情 `[表情评论]`、图片 `[图片评论]`。图片评论与正文图片同一条下载路径；表情走贴纸 CDN 的
  同一个取件函数与白名单，**明文 HTTP、URL 带 `filekey`**，按 XML 的 `md5` 校验后才落盘
  （细节与代价见 [SECURITY.md](SECURITY.md)「零网络例外」第 2 条）。只有需解密地址的表情不猜解法、计失败。
- 回复（「A 回复 B」）里的 B 是**昵称**：微信的 XML 只带 B 的 wxid，昵称按 `username`
  在同一条动态的互动里反查；反查不到就只写「A：…」，不拿 wxid 顶替。
- **`window` 是微信本地缓存窗口，不是完整历史**：更早的动态不在本机。CLI 输出与产物
  页首都会如实标注。
- 生产环境里这一步**只读微信目录**：产物全部落在 `--out`；联网时只连微信 CDN——后缀
  `*.qpic.cn` / `*.video.qq.com`，加精确主机 `wxapp.tc.qq.com`（**不含子域**）；
  直连不走代理、只携带微信自己签发的 token，不含本机任何聊天 / 索引内容
  （见 SECURITY.md §1「零网络例外」）。

Agent 侧对应 MCP 工具 `export_moments`——参数与返回结构见 TOOLS.md §10。

## 7. 常用辅助命令

```bash
agent-wechat status                 # 登录态/账号/密钥缓存一览
agent-wechat status --verify-keys   # + 对每个库做 HMAC 校验（较慢）
agent-wechat contacts [词]          # 联系人模糊搜索（备注/昵称/微信号）
agent-wechat inspect session/session.db    # 解密并 dump 库结构（排障/适配用；--sample N 每表样本行数，≥0）
agent-wechat decrypt message/message_0.db --out m0.db   # 导出明文库（调试）
# ⚠️ --out 产物是持久明文库（~/.agent-wechat/m0.db），用后手动删除
```

### chat（会话时间线导出与索引页）

`media export` 搬的是媒体文件；`chat export` 产出的是**可读的会话正文**——appmsg（引用 /
链接 / 文件 / 转账）渲染成结构化块，媒体以相对路径引用**同级**的既有媒体树。

```bash
# 前提：先跑过一次 export（读的是本地索引库；新到的 appmsg 导出即有内容，升级前入库的历史
# 还需跑一次 `appmsg rebuild`），位置/名片的结构化块还需先 `extras rebuild`（都在下面「旁路表」那一节）
agent-wechat chat export --chat 小李
# 会话 wxid_abc123def456   58 条   appmsg=12 image=3 system=2 text=41
# 产物：/Users/you/.agent-wechat/media/<会话md5>/chat/index.html
# 产物：/Users/you/.agent-wechat/media/<会话md5>/chat/index.md

# 限定窗口、调条数上限、只出一种格式
agent-wechat chat export --chat 小李 --months 2026-08,2026-09 --limit 200 --format md

# 列出已导出的会话，生成索引页（{--out}/index.html）
agent-wechat chat index
# 已导出的会话：3 个
# 产物：/Users/you/.agent-wechat/media/index.html
```

`chat index` 与 `purge --chat` **互斥**（输出根落在数据目录内且已存在时——默认导出根，或落在
`$AGENT_WECHAT_HOME` 内的自定义 `--out`）：purge 会删总目录页与 `media/<md5>/`，
而本命令是「先枚举目录、再写页」——两边交错时被删的会话会留在索引页上（死链 + 旧条数）。
销毁进行中时 `chat index` 报错让你稍后重试；`chat index` 进行中时 `purge --chat` 拒绝执行。

`chat index` 只在索引库存在时查询会话名与条数（只读作用域，不建库、不迁移）：显式 `--account` 照常
校验账号目录存在；省略 `--account` 时先取当前登录账号，**微信未运行时回落索引里已有的账号**——唯一
一个就直接用，一个都没有按 `md5:{chat_md5}` 标签回落，多个账号报账号错误并列出候选。索引库不存在
（例如刚 `purge --index`）时不解析账号、不报错，按 `md5:{chat_md5}` 标签回落；一个已导出产物都没有时
保持零依赖。

**参数**（`chat index` 只接受 `--out` 与 `--account`，其余参数只属于 `chat export`）：

| 参数 | 说明 |
|---|---|
| `--chat` | 会话（username 或展示名；消歧同其它子命令）**必填** |
| `--months 2026-08,2026-09` | 必须是一段**升序且相邻月首尾相接**的窗口。非连续（`2026-08,2026-10`）只能取包络、会把 9 月静默带进来，反序会得到倒置（或退化成空区间）的窗口——两者都**报错**，不静默产出空产物；格式不符同理 |
| `--limit N` | 封顶窗口内**最近的** N 条，默认 500（触顶时 stderr 多一行提示，产物页首也印） |
| `--format html,md` | 逗号分隔，默认两种；未知格式或空串**报错**（「少写一个文件」与「格式名写错」不许长得一样） |
| `--out DIR` | 输出根，默认 `$AGENT_WECHAT_HOME/media`。**必须与 `media export` 用同一个**（见下） |
| `--account` | 同其它子命令 |

**约束一：`chat export` / `chat index` 的 `--out` 必须与 `media export` 用同一个根。**
产物在 `{--out}/{会话md5}/chat/` 下，媒体是以 `../image/…` 形式的**相对引用**指向**同级**的
`{--out}/{会话md5}/image|voice|video/`（也就是 `media export` 落的那棵树）。换个根，两个产物
照常生成、页面照常打开，**媒体块会退回 `exportable` / `gone` 占位**（不会出现打不开的
`<img>`，spec 裁定 13）——而 `gone` 的措辞读起来像「本机没有」，实际是「**这个根下**没有」。
两条命令必须同根是为了让媒体能**显示出来**，不是为了避免死链。索引页同理：
它用相对路径链到同一棵树下的会话产物，所以整棵产物目录可以整体拷到别处/别的机器。

**约束二：Markdown 与 HTML 不等价——三处固有损失（如实记，不假装一致；第 4 条已于
EA-037 代码收口，见下）：**

1. **语音 / 视频没有原生语法**：图片才有 `![]()`，音视频只能给链接（`[语音](…)`）；
2. **引用没有可点锚点**：HTML 侧是 `<a href="#…">` 可点跳，Markdown 降级成 blockquote，
   位置信息丢失（**被引用的原文照常出现**——它一直带在 appmsg 的 `refermsg` 里，渲染
   从不依赖回指成功）；
3. **字段表更朴素**：平铺成 `- 路径：值` 列表，没有 HTML 那份表格的列对齐；
4. ~~**Markdown 语法不转义**~~ **已收口（EA-037 + EA-034，2026-10-14）**：**所有用户内容**
   ——正文 / 昵称 / 转账字段 / appmsg 的标题、描述、引用正文、文件名、字段表 / 会话标题
   ——都做**硬转义**：行内结构字符（`\` `` ` `` `*` `_` `[` `]` `(` `)` `!` `|` `~`，外加 Obsidian 等渲染器的扩展语法
   字符 `%` `$`）在任何位置转义；`#` `>` `-` `+` `*` `=` 与 `1.` 只在**行首**——「行首」按 CommonMark 的算法算：
   最多 3 个空格（或凑不满 4 列的制表符）之后仍算行首；缩进满 4 列则是缩进代码块，把行首那
   一个空白字符写成实体（`&#32;` / `&#9;`）来打断它（只有空白的行不动——它本来就不是代码块）。
   行结束只认 `\n` / `\r` / `\r\n` 并统一成 `\n`。分档的理由：一律转义会把 `¥100.00` 弄成
   `¥100\.00`（渲染无差异、源却脏）。`&` 一律写成 `&amp;`：原文里形如 `&copy;` 的字样照字面显示（与 HTML
   导出一致），不会被渲染器解码成 `©`。**我们的措辞**（计数、时间、状态说明）不转义——它们
   由程序生成。
   appmsg 的链接另过**两道**守卫：URL 本身（`javascript:` 之类）与**目的地能不能原样写进
   `](…)`**（含 ASCII 控制字符与空格——换行也算——、DEL、`(` `)` `<` `>`、反斜杠、引号 `"` `'` 的 URL
   会让目的地在用户内容处提前结束、其后的
   `![](http://…)` 就落回正文变成真的图片引用；含 HTML 实体形态（`&sol;`、`&#47;` 等）的 URL
   也降级——CommonMark 会先解码实体，显示的主机与实际跳转可能不一致）。任一道不过就降级成可见的纯文本
   `[链接：…]`——URL 仍看得见，只是不可点。**第二道只在 `.md` 侧生效**（第一道两边共用）：
   `index.html` 没有 Markdown 语法，这类 URL 在那边照常可点。
   此前一条 `![](http://evil/x.png)` 的消息会在产物里变成**远程图片引用**（打开导出就会去
   打那个 URL），现在不是了。

**计数与降级**：

- 与其它命令一样，`--chat` 的会话消歧（以及标题里的人员名）要读 `contact.db`，因此**需要
  passphrase 缓存**（先 bootstrap）；缺缓存时整条命令失败并指向 bootstrap。
- CLI 印一行 `appmsg=12 image=3 …`（`kind=条数`）与每条**真正落盘**的产物路径——写失败的产物不进列表，
  另在 stderr 印「没写成：index.html …」并以退出码 1 结束。写失败时盘上上一次导出的同名产物**原样保留**
  （原子写，不留半截，也不删旧文件）。
- 导出过贴纸（`media export --kinds …,sticker --with-cdn`）时，产物里贴纸按图片显示。
- 合并转发（19）列出子消息（「发送人 · 时间：正文」，非文本子项是 `[图片]` 之类的占位；最多 200 条、
  每条 ≤500 字，超出时印一句说明）；头像、CDN、密钥、文件路径、链接 URL 一律不进产物。
- 范围内的消息比 `--limit` 多（`truncated`，确有更早的没导进来；恰好等于 `--limit` 时不算）与 appmsg 的 `unparsed`（解不开）/ `rejected`（载荷含 DTD /
  实体声明，我们主动拒绝）**各印两处**：stderr 一次、产物顶部一次——产物会离开这次会话，
  只回终端的话读产物的人看不到。
- 降级说明走 stderr（`⚠️` 前缀），并同时印在产物顶部（`降级：…`）：范围里有 N 条 appmsg 在 `msg_parts`
  里没有行（导出写它之前入库的历史；它们只显示 `[appmsg: 标题]`，跑 `appmsg rebuild`）、显示名降级（标题与
  发送者回落成原始标识）、媒体状态那一路的降级（如语音库读不到：尚未导出的语音按「本体不在本机」呈现）。
  范围内每条消息的媒体状态都会查到（按 500 条一批查全，不受 `--limit` 大小影响）。
- 索引页只列**磁盘上真有产物**、且目录名是十六进制会话 md5 的会话（别的目录不是本工具写的，跳过），页面带 CSP；索引里查不到的会话（导出之后重建过索引 / `purge --index`）
  印「条数未知（索引里没有这个会话）」——**不是「0 条」**；一个产物都没有时不写空壳页面，
  只印一句「没有已导出的会话；先运行 `chat export`」、退出码 0。

Agent 侧对应 MCP 工具 `export_chat`（参数与返回结构见 TOOLS.md §12）。

### appmsg（回填 appmsg 原始载荷）

`chat export` 里的 appmsg 结构化内容、MCP 的 `get_message_parts`、以及引用原文 / 合并转发子消息的
检索，读的都是本地索引库的 `msg_parts` 表（与它的检索投影 `msg_aux_text`，见 DATA_MODEL.md §3）。
**第十轮起 `export` 在写消息的同一事务里写这张表**（新到的、回看到的 appmsg 导出即有内容）；这条命令
留给**导出写它之前就进了索引的历史**，以及刷新引用回指（`ref_msg_key` 只有它解得出来）。重跑幂等：

```bash
agent-wechat appmsg rebuild
#   已回填 20000 条 appmsg…
# 完成：本轮写入 msg_parts 66663 条；该账号回指解析 53625 / 未解析 38；拒绝 0；解不开 0
```

- **要解密全部分片**（引用回指需要一张账号级的 `server_id → msg_key` 表，而被引用的原文大多
  是普通文本消息），所以与其它读微信库的命令一样**需要 passphrase 缓存**（先 bootstrap）。
  某个分片解不开时跳过该库、其余照常回填（与 `export` 同一策略，`extras rebuild` / `media rebuild-refs` 也是），
  跳过了哪个库印在 stderr（`⚠️  message/… 读不出来…`），退出码仍是 0；全部解不开才报错。有分片被跳过的那一轮，
  解不出的引用回指**保留上一轮的结果**（目标可能就在没读到的库里），不清空。
- **只写 `msg_parts` 与它的辅助检索文本**：不碰 `messages` / `messages_fts` / 水位线；引用原文变了的、
  已嵌过向量的消息进重嵌队列（向量本身由下一次 `vector-build` 重嵌）。
- **耗时与体积（本机实测）**：37.5–38.7 s、`index.db` **+232.8 MB**。
- **覆盖范围**：它扫的是**微信库**，覆盖「回填那一刻微信库里已有的 appmsg」（载荷为 NULL 的
  除外）。回填之后新到微信的 appmsg 由 `export` 写，不必再跑；**但导出写入的行没有回指**（`ref_msg_key`
  为空，HTML 里那条引用不可点跳，原文照常显示），要回指时再跑一次本命令。
- **升级到 schema v13 之后**，已有的 `msg_parts` 行由下一次 `export` 分批补进引用原文的检索表（每批一个
  短事务，补完即止；本机六万余行约十几秒），补完之前那部分引用原文搜不到；新写入的行当场可搜。
- **回指是快照**：`ref_msg_key` 取的是回填那一刻的答案。被引用的消息若**后来才**导出进索引，
  重跑一次 `appmsg rebuild` 即刷新（幂等）；它只影响「能否跳到原消息」，**被引用的原文不受
  影响**。
- 那一条输出里的两组计数**分母不同**，别并排当同一个读：`本轮写入` 是本轮扫描落库的条数；
  `回指解析 / 未解析` 是跑完后**该账号整张 `msg_parts` 表**里回指解出 / 没解出的条数。
- MCP 侧**没有**对应工具——回填是显式的一次性运维动作；范围里有缺内容的 appmsg 时 `export_chat` /
  `get_message_parts` 的信封会带 `degraded` 与 `hint` 指出这件事（TOOLS.md §12 / §13）。

`chat export` 里的**位置（48）/ 名片（42）**结构化块、以及 MCP `get_message_parts` 信封的
`extras` 键，读的是**另一张**旁路表 `msg_extras`，由这条命令回填（同样幂等、同样只写它
自己那张表）：

```bash
agent-wechat extras rebuild
#   已回填 202 条位置/名片…
# 完成：本轮写入 msg_extras 202 条；扫到的位置/名片里 0 条没有可读字段
```

- **为什么另起一条命令而不是并进 `export`**：与 `appmsg rebuild` / `media rebuild-refs`
  同一个理由——导出链每多写一张表，就多一个「导到一半留下半张表」的形态；而这三张旁路表
  都是可重算的，各自有一条显式入口更省事，历史行也借此可补（原始 XML 只在微信库里，
  导出时不解压 48/42）。
- **只写 `msg_extras`**：不碰 `messages` / FTS / 向量 / 水位线 / `msg_parts`。
- **字段是白名单**（只留 `x`/`y`/`label`/`poiname`… 与 `username`/`nickname`/`alias`…）：
  真机同族的 `antispamticket`（加好友凭据）、`brandHomeUrl`（最长 2,487 字符）等**原始 XML
  照常存进 `msg_extras`（可重跑重新解析）**，但不解析、不进产物与信封——认不出来的属性不进
  产物，少一个字段是看得见的缺失、多一个凭据不是。白名单属性的**值**另过同一套过滤：
  凭据参数、属性或 XML 标记、长 Base64 块（≥128 字符）以及超长值（>2000 字符）同样剔除。
- **没跑过这条命令时产物里什么都不印**（不是印「未知」）：这一族**没有** `msg_parts` 那种
  「回填过没有」的可判定状态（表空与「本来就没有位置/名片」在库里分不开），所以也不发降级
  公告——那样会在绝大多数会话上报假警。

### media（导出图片 / 语音 / 视频）

```bash
# 导出某会话的媒体（默认三类全导、不限月份；--limit 默认 2000，数的是本次**新增**的文件）
agent-wechat media export --chat 小李
# 会话 wxid_abc123def456
# 图片   ok=12  skipped=0  failed=1  missing=0
# 语音   ok=8  skipped=0  failed=0  raw_only=2  decode_failed=0
# 视频   ok=3  skipped=0  thumb=1  missing=0
# 贴纸   ok=0  skipped=0  failed=0  missing=0
# 输出目录: /Users/you/.agent-wechat/media

# 只导图片、限定月份、限制数量
agent-wechat media export --chat filehelper --kinds image --months 2026-09 --limit 50

# 导到别处（--out 是持久明文目录，用完自行清理；微信目录始终只读）
agent-wechat media export --chat 小李 --out /tmp/media-out

# 被 `purge --chat` 销毁过的会话会被拒绝（不把删掉的明文写回来）；确需导出先解除墓碑：
#   agent-wechat purge --chat 小李 --undo --yes

# 存量历史回填「消息 → 媒体文件」映射（全量重扫该账号分片，幂等；本机实测 22.6 秒）
agent-wechat media rebuild-refs
#   已回填 21880 条媒体引用…
# 完成：media_refs 共 43969 条
```

**产物与计数**：

- 产物落 `~/.agent-wechat/media/<会话md5>/<类型>/<月份>/`（目录 0700、文件 0600；
  `--out` 可改根目录）。CLI 只打印计数与「输出目录」，明细自行 `ls`
- **`--months` 的月份口径不统一**：语音、贴纸与视频按**消息时间**归月；**图片按微信源目录的月份**
  （源目录月可能与消息月差一个月）。`--kinds ""`（空串）报错、退出码 1
- **能导出的远少于会话里的媒体消息数**：微信按需下载并定期清理本地媒体，`missing` 大
  是常态而不是错误（本机实测：84.1 万条索引里 39,344 条图片消息，磁盘上只剩 198 个 dat）
- 计数含义：`failed` = 解密/未知格式/落盘失败，**以及图片解出后校验不过完整性的**
  （JPEG / PNG 按结构走到主图的结束标记 EOI / `IEND` 才算完整，之后跟的附加数据——如动态照片尾部——不影响；结构认不出时退回「结束标记落在末 64 字节内」；gif / webp 不校验。微信还在下载的半截图魔数照样对）——这类半截图不落盘、下次重试；
  wxgf 转码时 ffmpeg 报解码错误的也计入（不落盘、下次重试）；`raw_only` = pilk 缺失时导出的原始 `.slk` 数；
  `decode_failed` = pilk 在、但解码失败而存成 `.slk` 的数量（下次导出会重试转 WAV）；
  `thumb` = 视频本体不在（或顶层 box 链不完整：没走到文件尾、缺 moov、或末尾残片 ≥8 字节——按「微信还没下完」处理，
  下次本体完整了再升级）、回退缩略图的数量；`skipped` = 本次因产物**已存在**、或**本轮内
  重复**（同一个贴纸 md5 只取一次件；它出现在别的月份 / 会话时从本轮已取到的那份复制、计 `ok`，不再联网）而跳过的**文件**数（**按文件**计，不是消息条数）；`remaining` = 撞上 `--limit` 时还有多少个**未导出**
  （CLI 印的是四类之和）。`image.missing` 与视频同口径：有图片消息、本机却没有那个 dat 的图片数
  （同一张图只计一次；本机没有但产物已在的计入 `skipped`，产物名带 `_t` / `_h` / `_hd` / `_b` 后缀或在相邻月
  目录的也算），导出本身仍按目录枚举
- **`--limit` 只数本次新增**（已存在的产物不计），而且**只封顶写入、不封顶扫描**：撞顶后仍会
  扫完所有剩余条目（图片与视频是逐个 `stat` 产物路径；语音还要把每条 `voice_data` 从库里读出来）
  才返回——大语料上表现为「还在跑」，不是卡住。触及 `--limit` 时会多印
  一行「（达到 --limit 上限，还有 N 个未导出 —— 重跑同一条命令即可继续）」。这个 `N` 含
  续跑时**仍会失败**的那些条目（dat 读不出、本体不存在），故它不等于「续跑一定多出 N 个文件」。
- 重跑同一条命令会跳过已存在的产物、从断点向前推进；要把已存在的产物全部重做用 `--force`
  ——它**不**补缩略图：本体已在产物里的视频不会再生成 `{K}_thumb.jpg`。`--force` 也是**被中断的
  导出**所留残件的唯一出路：落盘失败时半成品会被清掉，但 SIGKILL / Ctrl-C 不抛异常、没有清理
  的机会。
- **图片密钥的验证**：取至多 5 个 V2 样本 dat，任一样本能解出已知图片魔数即放行（单个样本恰好截断/损坏不会
  拖垮整把密钥）；kvcomm 目录下没有可用密钥码时单独报「没有可用的 kvcomm 密钥码」（图片解密降级，语音/视频不受影响）
- **依赖的边界要分清**：媒体密钥推导本身不需要特权（图片密钥是纯磁盘推导的）；但与其他
  命令一样，`media export` 需要 passphrase 缓存——会话消歧要读 `contact.db`。缺缓存时
  命令**整体失败**（报错指向 bootstrap），不存在「只退图片、语音照常」的部分可用形态。
  缓存齐备后各能力才独立降级：语音要 pilk（缺失则出原始 `.slk`）、wxgf 图要 ffmpeg
  （缺失则存 `.wxgf` 原容器；装上 ffmpeg 后重跑会把已有的 `.wxgf` 重新转成 JPEG）。缺哪项只退哪项，降级说明走 stderr
- **贴纸要两个开关**：`sticker` 是合法值，但**默认不导**。要
  `--kinds image,voice,video,sticker --with-cdn`（两个都显式）才从腾讯 CDN 取件。
  **本机那份取不出来**——微信把它存成加密格式、解密方案未破（两轮 spike），
  而且实测是**缩略档**（同一 md5：16,016B vs CDN 原图 67,167B），所以即使破了也不等价。
  CDN 那条路**实测可用**（返回明文图片；2023 年的老贴纸凭据也仍然有效），
  代价是该请求**走明文 HTTP、携带 `filekey`**（见 SECURITY.md §1「零网络例外」第 3 条）。
  不给 `--with-cdn` 时**一次网络请求都不发**，贴纸全部计入 `sticker.missing`。
  贴纸的**可读标识**与开关无关，照常有（见 §9 的正文约定）

**`--chat` 消歧**（与 `search` / `recent` 同一套）：命中多个时候选 JSON 打到 stdout、
一行说明打到 stderr、退出码 1——**不会猜**，用 username 重试即可：

```bash
agent-wechat media export --chat 小李
# stdout: [{"username": "wxid_abc123def456", "display": "小李（产品）", "kind": "direct"}, …]
# stderr: 无法唯一解析「小李」；候选见 stdout 列表，请用 username 重试   （退出码 1）
```

`media rebuild-refs` 只回填 `media_refs` 索引（不重写 messages），是给**本次功能之前**
已导出的存量历史补映射用的；新导出会与消息同事务顺带写入，无需手动跑。它要解密全部分片，
因此同样需要 passphrase 缓存（先 bootstrap）。Agent 侧对应 MCP 工具 `export_chat_media`
（见 TOOLS.md §9；rebuild-refs 仅 CLI）。

### media locate（按消息列出媒体归属）

`media export` 是「按会话批量导出」；`media locate` 是反向的按需查询——**某条消息的媒体
在不在本机、在哪**。

**前提**：先跑过一次 `export`（见场景三）——它读的是本地检索库（`messages` + `media_refs`）。
索引里一条消息都没有时，答案是一份零（`汇总：exported=0 exportable=0 gone=0 none=0`），
MCP 侧的信封另带 `index_state` 与 `hint`（该账号没导入 / 导出在跑 / 索引不可用等，见 TOOLS.md「空答案」）——别把它当成「这个会话没有媒体」。

它只做路径探测与索引只读查询（索引不存在时直接报 `本地索引还不存在`，不建库、不迁移）：
**不写微信目录、不写 `--out`、不联网**。磁盘上只会有两类短暂临时快照：解析联系人名字要读
`contact.db`，**语音本体的判定**要解密 `media_*.db`；默认只有密文快照在 `~/.agent-wechat/tmp/`
（0700）短暂存在（CLI 回退时是明文），用后即焚（见 SECURITY.md §4）。

```bash
agent-wechat media locate --chat 小李
# 会话 wxid_abc123def456    产物根 /Users/you/.agent-wechat/media
#   [exported  ] image 1789046525  /Users/you/.agent-wechat/media/<会话md5>/image/2026-09/<md5>.jpg
#   [gone      ] image 1789045401
#   [gone      ] sticker 1789045900
#   [exportable] voice 1789046102
# 汇总：exported=1 exportable=19 gone=34 none=0
#   按类型 image exported=1 exportable=0 gone=22
#   按类型 video exported=0 exportable=0 gone=8
#   按类型 voice exported=0 exportable=19 gone=0
#   按类型 sticker exported=0 exportable=0 gone=4
# 提示：gone 表示消息引用了媒体但本机找不到——微信只为近期（尚未导出）的消息保留本体，所以导出更多历史比「修复」有用。
# 提示：贴纸的 gone 是「取不出来」而不是「本机找不到」——微信把它存成加密格式，解密方案未破，导出更多历史也拿不出来。

# 只看指定几条：--keys 是 msg_key 的逗号分隔列表（短键或完整键都收，从哪来见下）
agent-wechat media locate --chat 小李 --keys '9f2c1a0b:81234:1789046102,9f2c1a0b:81240:1789046300'
# 没答的 key（别的会话的、未导出、不在所选月份或已销毁）逐行标成 [unanswered]，不静默少答

# 限定月份，或调高条数上限（1-500，默认 200）
agent-wechat media locate --chat 小李 --months 2026-08,2026-09 --limit 500

# 达到 --limit 时末尾提示「加 --cursor <游标> 续取」：同一组参数原样加上它就接着往下答
# （从上一页最后一条之后接着答，两页之间新导入或删掉了消息也不重不漏）
agent-wechat media locate --chat 小李 --cursor m1.WzE3ODkwNDUwMDAsIm1lc3NhZ2VfMC5kYnw4MTIzNHwxNzg5MDQ1MDAwIl0
```

> **`--keys` 的 msg_key 从哪来**：MCP 工具的返回信封（`search_history` /
> `semantic_search` / `search_messages` 每条都带、`get_recent_messages` 只有非文本消息带，文字消息没有键，短键 `<会话前缀8位hex>:<local_id>:<create_time>`），
> 或 CLI `retrieve` / `context` 的 JSON 输出（完整键 `account|chat_md5|shard|local_id|create_time`）。
> CLI 的 `recent` / `search` / `semantic` 不打印它；只用 `--chat` 时不需要 key（它答该会话全部媒体类型的消息）。

**四态**（判定顺序严格按此序）：

| 状态 | 含义 |
|---|---|
| `none` | 不属于本功能覆盖的媒体类型：文件、位置、appmsg 等都归这里（按消息类型判，不依赖引用表）。**它不是「没有媒体」**。**贴纸不在此列**——它是有类型的媒体消息，见下。**只在显式给 `--keys` 时才可能非零**：不给 `--keys` 时 SQL 只取四类媒体消息，该计数恒为 0（上面示例里的 `none=0` 就是这么来的） |
| `exported` | 产物已在产物根下，行尾给出**绝对路径** |
| `exportable` | 有媒体、本体还在微信里，但还没导出到产物根。**贴纸永不产出这一态**（它没有产物可拿） |
| `gone` | 有媒体，但本机找不到（未导出，或微信已清理本体）。**贴纸的 `gone` 是另一回事：它说的是「取不出来」**——微信把贴纸存成加密格式、解密方案未破，**与本机有没有那份文件无关**，所以下面「导出更多历史比修复有用」那句对贴纸**不成立**，CLI 会另印一行说明 |

- **`gone` 是常态，不是错误**：微信只为**近期**消息保留媒体本体，而近期消息往往还没导出
  进本索引，能对上的极少。实测（2026-09-16）对索引内已有的消息：图片本体兑现率约
  **0.005%**、视频 **0**；语音相反——本体存在 `media_*.db` 里、微信不清理，**7,390 条
  100% 有**。所以 **`exportable` 在本机实质上是语音专属状态**，图片与视频几乎一律 `gone`。
  **贴纸不在这句话的范围里**：它全归 `gone`，但那不是因为微信清理过什么。
- **`exportable` 不保证视频本体可用**：视频只定位到缩略图时也算 `exportable`——本机只有
  一张 jpg，`mp4` 本体不在。逐条明细**不区分这一点**（缩略图标志不外露）。
- **「按类型」那几行要连着「汇总」一起看**：各类的本机可得率相差几个数量级，池化的
  「汇总」会把「语音几乎全可导出」与「图片视频与贴纸几乎全 `gone`」加成一个数字，读起来
  像「这个会话的媒体大多没了」；按 `image`/`video`/`voice`/`sticker` 拆开才是实情。
  `none` 态没有类型，只进「汇总」；某个类型一条都没有时**那一行根本不会印**
  （所以行数随会话而变，最多四行）。
- `--out` 要与导出时用的那个一致（默认 `~/.agent-wechat/media`），否则已导出的产物会被
  判成 `exportable` 而不是 `exported`。
- `--months` 在 SQL 里筛，所以 `--limit` 卡的是**命中月份**的条数；触顶时多印一行
  「（达到 --limit 上限，已提前收手；以上计数只是答完的这些）」——此时明细与计数都不是
  全量，可按 `--months` 分批重跑。
- 与其它 `media` 子命令一样需要 passphrase 缓存（会话消歧要读 `contact.db`）；`--chat`
  消歧同形（多命中时候选 JSON 打到 stdout、一行说明打到 stderr、退出码 1）。降级说明
  （如语音库读不到，此时**尚未导出**的语音一律按 `gone` 呈现）走 stderr。

Agent 侧对应 MCP 工具 `get_message_media`——同一个用例、同一套四态与 `by_kind`，
信封见 TOOLS.md §11。

### purge（销毁本地产物）

```bash
agent-wechat purge --index            # 预览：将删除哪些路径、体积、重建代价
agent-wechat purge --index --yes      # 执行
agent-wechat purge --keys --tmp --yes # 具名范围可任意组合
agent-wechat purge --media --yes      # 只删导出物（见下：它通常是这里最大的一项）
agent-wechat purge --all --yes        # 整个 ~/.agent-wechat（含 models/、tasks.json、散落文件）
```

> **`purge --index` / `--all` 是「数据销毁」，不是「索引重建」。** `index.db` 里除了能重导的消息与向量，
> 还有**无法从微信重导的人工记录**：事实记忆（`fact_claim` / `fact_evidence`，含确认 / 撤回 / 争议状态与备注）、
> 人工编辑或删除过的 OCR/ASR 文本与删除墓碑，以及「微信里已删除、只剩索引里这一份」的消息（分类全表见
> DATA_MODEL.md §15）。预览（不加 `--yes`）和直接 `--yes` **都会**先列出这些记录的种类与数量
> （读不出来的项印「未知」，**不是 0**；`index.db` 整库读不出来时全部按未知），并区分三种行为：
>
> | 行为 | 命令 | 对人工记录 |
> |---|---|---|
> | 索引修复 | `export` / `sync`（自动补齐结构、自愈触发器） | 不丢 |
> | 索引重建 | `export --full`、`vector-build --rebuild`、`appmsg rebuild`、`extras rebuild`、`media rebuild-refs` | 原样保留 |
> | 数据销毁 | `purge --index` / `purge --all` | **永久丢失** |
>
> 要保留人工记录：销毁**之前**先 `agent-wechat manual export <文件>`（见下一节），之后用
> `manual import` 恢复。`--yes` 是明确授权，命令只提示、不拦、**不替你备份，也不偷偷留副本**。
> 索引报「损坏 / 读不出来」时也先别 purge：错误提示会指向 `manual export`（读不出来它会如实说，
> 不会写出空备份冒充成功）。`exclusions.db` 另算：`purge --index` 不动它，`purge --all` 会删它。

七个具名范围：`--keys`（密钥缓存）、`--index`（检索库）、**`--parts`（appmsg 原始 XML）**、
**`--extras`（位置 / 名片载荷）**、**`--media`（媒体与聊天导出）**、**`--moments`（朋友圈导出）**、`--tmp`（解密临时目录）。

`--parts` 删的是 `index.db` 里 `msg_parts` 表的**全部行**（所有账号；引用 / 链接 / 文件 / 转账的
完整 appmsg 载荷）与它的检索投影 `msg_aux_text`（引用原文 / 转发子消息正文，计划表里单列一行；删
`msg_parts` 时触发器也会连带它，辅助全文索引开了 `secure-delete`、不留 trigram；超过 5000 行时改为删完对辅助全文索引整份 optimize，同一事务），**库文件留着**——不必为了它连 68 万向量一起
`--index` 重建。辅助文本派生的向量同一事务里一并处理：长合并转发的**分段向量**（`vec_chunks`，每段都是
转发子消息正文的嵌入）全部删掉，带引用原文 / 转发记录的消息投进重嵌队列——它们的主向量留到下一次
`vector-build`（或 `sync` 的向量阶段）按不含引用 / 转发的文本重算；受影响账号（删到分段，或只有主向量
含引用 / 转发文本）的近似索引（`vector_ann/` 下该账号的文件）随之删掉，下一次构建整份重建（同 `purge --chat`）；
删不掉的记为失败（退 1），核查只核对这些受影响账号，把与当前向量对不上的近似索引文件列为残留。计划表的体积列印的是**行数**；删除前开 `secure_delete`、删后尽力截断 `-wal`
（同 `purge --chat`），释放量记 0（删行不缩小库文件）。要按会话删请用 `purge --chat`（它本就连
该会话的 `msg_parts` 与检索投影一起删）。删后重跑 `appmsg rebuild` 即可回填；之后的 `export` 也会把
新到与回看到的 appmsg 写回来。它按行删、
不删任何文件名，所以**不经**下文的 `lsof` 持有者闸门与符号链接闸门（`index.db` 被 MCP server
开着是常态），在飞长任务闸门照常生效；索引库不存在时什么都不做、也不会把库建出来。`--all`
删整个库文件，计划表里不再单列这一行。

`--extras` 是同一套机制，删的是 `msg_extras` 表的全部行（位置的坐标与地址、名片里的微信号，
`extras rebuild` 回填的那张表），删后重跑 `extras rebuild` 即可回填；与 `--parts` 互不牵连。

`--keys` 除了密钥缓存 `passphrase.json`，还会删 `passphrase.json.corrupt`（缓存损坏时留的底副本，
**含密钥**，与缓存同级敏感）与 `passphrase.json.lock`（空锁文件），以及写缓存时进程被杀留下的临时文件 `passphrase.json.*.tmp` /
`passphrase.json.corrupt.*.tmp`（**同样含密钥**，只在存在时列出）。翻页提示缓存 `shard_hints.json`
（存分片路径与会话 md5）没有具名范围，随 `--all` 删（`purge --chat` 只剔该会话的条目，见下）。

**默认 dry-run**，不加 `--yes` 一个字节都不删。`--all` 与具名范围互斥。

**表里那两列是判断依据，不是装饰**：`敏感` 与**重建代价**。`--media` 那一行通常最大——
它是解密后的图片/视频/语音，外加**在 Finder 里双击就能打开的**会话 HTML/Markdown；而
`--index` 要经本工具才读得懂。两者都标「敏感」，但重建代价差一个量级（前者要从本机微信库重新导出并
重新解密；历史媒体若已被微信清理则无法补回，后者 ≈2.5–3 小时）。

没有拥有者的条目（例如手工落在数据目录里的脚本）敏感度列写 **`未知`**——它的含义是
「没人认识它」，不是「已检查过、不要紧」，两者正相反。

**拒绝执行的七种情形**（**两个闸门的适用范围不同**：具名范围 / `--all` 跑 `lsof` 查
「谁持有待删产物」，**`purge --chat` 不跑它**——导出目录被别的进程持有时，它删得掉而空间要
等那个进程退出才释放；反过来，**在飞长任务**闸门是**所有 purge 路径**（具名范围、`--all`、`--chat`）
都有的。两个判据不能互换：`lsof` 只答得出「谁打开了这个文件」，常驻的 MCP server 也会被算进去，而
在飞任务闸门要知道的是「删除之后还有没有人把派生行写回来」）：
- 有进程正在使用待删产物（**仅具名范围 / `--all`**；否则 unlink 会「成功但空间不释放」）；
- 有长任务正在运行（**所有 purge 路径**：先在任务注册表里登记一条自己的 `purge` / `purge_chat`，再检查
  其它在跑的）——向量构建 / 导出是「先读消息、再写派生行」的
  两段式，删除落在那两段之间时，核查看不到还没写回的行、报 ✅，随后构建把 `vec_messages`
  写回来（`preview` 列就是被删正文的纯文本），孤儿向量永久留存。判据是任务注册表里
  `status == "running"` 的那批；同步执行的媒体导出（`media export` / `export_chat_media`）与会话导出
  （`chat export` / `export_chat`）在写盘期间也登记一条，`sync` 与 `derived ingest` 运行期间同样登记，
  CLI 的 `export`（kind `cli_export`）与 `vector-build`（kind `cli_vector`）、`chat index`（kind `chat_index`）、
  朋友圈导出（kind `moments_export`）、三个回填命令（`appmsg rebuild` / `extras rebuild` / `media rebuild-refs`，kind `rebuild`），
  以及派生编辑 / 删除与事实记忆写操作（`derived edit` / `derived delete` / `memory add` / `memory confirm|retract|dispute` / `memory delete`，
  kind `derived_edit` / `derived_delete` / `memory_add` / `memory_status` / `memory_delete`）也登记，都会挡住 purge。**不要用 `agent-wechat status` 判断**：那条命令印的是登录态、
  账号与密钥缓存，根本不列任务；只回最近 10 条的是 MCP 的 `get_task_status`。
  **这个互斥是双向的**：有销毁（`purge` 任一形态）在跑时，导出 / 同步 / 向量构建 / 媒体与会话导出 /
  `chat index` / 派生识别 / 派生编辑与删除 / 事实记忆写操作**拒绝开始**，报「正在销毁数据（purge…），本次操作没有开始」（MCP 返回 error + hint；
  `sync` 记为 `concurrent` 且不写终态——终态写在索引库里，正是 `purge --all` / `--index` 在删的东西）。
  只做 purge 查任务表这一半的话，purge 通过检查、开始删除之后才登记的导出照样会把产物写回去。
  `--all` 先把数据目录**原子改名**为同级的 `<数据目录名>.purging-<pid>-<时刻>` 再删：改名之前进场的写入者
  被 purge 记录拒绝，改名之后进场的写入者看到数据目录不在、建的是全新目录（purge 之后的正常数据），不会写进
  正在删的树、也不会让收尾失败。改名前后核对目录身份，期间数据目录被替换就改回去、一个字节都不删。中途被打断
  留下的改名目录，下次 `--all` 在计划表里列出并一并删除（删前同样要求「像数据目录」，不像就报失败、留给你确认），
  删后核查也把没删完的改名目录列为「计划内仍未删除」。改名失败（父目录不可写等）时退回原地删：任务注册表
  `tasks.json` 与它的锁文件**留到最后删**，删除期间那条 purge 记录一直在；被拒的 `sync`
  不在数据目录里留 `sync.lock`。数据目录是符号链接时，具名范围同样登记（只有 `--all` 本就拒绝链接目录）；
- 待删路径是符号链接。**文件型产物（`--keys`/`--index` 的目标）本身是链接时无条件拒绝**
  ——unlink 只删链接、目标必留存，核查会报「已清空」；**目录型产物（`--media`/`--moments`/
  `--tmp` 的目标）以及 `purge --chat` 的 `media/<会话md5>/` 走 rmtree，还会扫各自那棵树，
  只拒绝解析目标落在「本次删除的目录之外」（包括数据目录内的其它位置）或判不出来的链接**，
  目标落在本次一并删除的目录里的随整树一并删除；**`--all` 扫整棵数据目录，判据是目标落在
  `~/.agent-wechat` 之外（或判不出来）**，数据目录本身是链接也拒绝；
  （huggingface 的模型缓存里 `snapshots/*` 全是树内链接，故 `--all` 时 `models/` 照常可删；判据是
  「目标在删完之后还在不在」，不是「见到链接就拒」。）
  **有一处不提前拒绝的形态**：**目录本身**是符号链接、而它的目标**不存在**（悬空链接，删掉它
  不会留下东西）时，具名范围与 `--chat` 两条路都走到 `rmtree` 才失败——具名范围报「未能删除」进
  `report.failed`，`--chat` 则在删除与墓碑**提交之后**报「导出物未能删除（那个名字还在磁盘上）」
  并退 1。**别按「拒绝 vs 不拒绝」读**这一条。
- **待删路径存在硬链接**（同一个 inode 还有别的名字——`cp -l`、`rsync -H --link-dest` 的
  产物，或手工 `ln` 的「备份链接」）：`unlink`/`rmtree` 删的是**目录项**，另一个名字完全
  不受影响，而报告会印「已删除 N 项」、核查会印「✅ 计划内路径已清空」——用户以为销毁掉的
  明文在另一个路径下原样可读。判据是 `st_nlink > 1`（**只判文件**：目录的 `st_nlink` 是
  `2 + 子目录数`，天生 > 1），拒绝时点名**第一处**并给出总数。**这条判据只覆盖硬链接**：
  APFS 的写时复制克隆（`cp -c`）连 `nlink` 都不变，检测不到——那半靠人（见 SECURITY.md §4）。
- **请求了不存在的范围**（例如开关名与实现漂移）——响亮的拒绝，绝不静默空操作：一门用来
  销毁数据的命令报「已删除 0 项」并退 0 是最坏的一种假象；
- `AGENT_WECHAT_HOME` 指向不像数据目录的位置：相对路径（要求绝对路径，直接拒绝，不会按当前工作目录解析）、`/`、用户主目录及其祖先、
  系统或共享目录（`/tmp`、`/var`、`/etc`、`/Library`、`/System`、`/Applications`、`/usr`、`/bin`、`/sbin` 与
  `$TMPDIR` 根，其下的独立子目录不受影响）、微信容器及其上级。主目录、其祖先与系统目录按**目录身份**比
  （`samefile`），大小写变体（`/users/<你>`）与 `/System/Volumes/Data/...` 这类拼写同样拦住；**判不出来的同样拒绝**
  （fail-closed）：符号链接环、找不到用户主目录、父路径不可读而无从确认是否落在微信容器内——
  dry-run 与 `--yes` 两处都拦，绝不在这种路径上执行销毁。设了但为空时回落默认目录
  `~/.agent-wechat`（EA-003），不在此列。**每个具名范围拼出来的待删路径**也按同一判据（目录身份）再判一次：
  例如 `AGENT_WECHAT_HOME=/private` 时 `--tmp` 指向的就是系统的 `/private/tmp`，拒绝（提示带「（--tmp 的待删路径）」）。
  数据目录里指向主目录的符号链接（如 `<数据目录>/me -> ~`）不会被误判成「主目录的祖先」；`--all` 删除时
  不跟随符号链接（安全检查之后数据目录被换成链接，报失败、不删链接目标）；
- **`purge --all` 的目录看起来不是本工具的数据目录**：目录非空、顶层没有任何本工具的**真实普通文件**型标记（索引库 /
  密钥缓存 / 排除清单 / 任务表…；同名目录或符号链接不算）——拒绝（「看起来不是数据目录」，常见成因是 `AGENT_WECHAT_HOME`
  指错了），dry-run 也拒。空目录与正常数据目录不受影响；只剩 `media/` `models/` `tmp/` 这类通用目录也会拒绝，
  确需清理请用具名范围（`--media` / `--tmp` 等）或手工删除。

#### 按会话销毁（`purge --chat`）

销毁的**第二个轴**，与具名范围/`--all` **互斥**（后者问「删哪一类文件」，它问「删哪个会话」；
）：

```bash
agent-wechat purge --chat 小李             # 预览：将删哪些行、哪份导出物
agent-wechat purge --chat 小李 --yes       # 执行：删 + 写入永久排除
agent-wechat purge --chat 小李 --undo      # 预览：从排除清单里移出（**不立刻恢复数据**）
agent-wechat purge --chat 小李 --undo --yes
agent-wechat purge --excluded              # 列出排除清单的规模（按会话 md5 分组）
```

- 删的是**本工具的副本**——该会话在 `messages` / 向量 / `msg_parts` / `msg_extras` /
  `media_refs` / `display_names` / `derived_text`（OCR/ASR 派生文本）/ `derived_tombstone` 里的行、该会话的事实主张
  `fact_claim` 与证据 `fact_evidence`（证据被销毁后不再有证据的其它主张转 `retracted`）、`media/<会话md5>/` 整份导出物，以及任务注册表 `tasks.json` 里指名该
  会话的**已结束**任务记录（会话导出把会话 id 写进记录，最长留 30 天；核查会把还在的记录列为残留），以及翻页提示缓存
  `shard_hints.json` 里该会话的条目（其余条目保留；文件不在或读不出来时写一个空表并换一个新的
  `epoch`，常驻进程见到计数变了就丢掉未存盘的条目）；**不是微信里的记录**
  （微信容器恒只读）。账号按**每一张**存副本的表找：回填命令（`appmsg rebuild` /
  `media rebuild-refs` / 名册刷新）扫的是整个微信库，没导出过消息的账号也可能有这个会话的
  `msg_parts` / `media_refs` / 显示名——它们一并删掉，其中按 `msg_key` 存的那几张也进排除清单，
  回填不会写回来。
- 删除期间正在跑的 `media export` 会在写完最后一个文件后再判一次墓碑：这个会话被销毁了，
  就把它在默认导出根下的目录删掉并报错退出（自定义 `--out` 根只报错、不删）。
- **索引库不在、导出物还在时 `--yes` 什么都不删、退出码 1**：删除路线要开索引，会把刚删掉的 `index.db`
  建回来，所以这时明确失败（导出物在不在判不出来时同样如此；默认导出根的总目录页 `media/index.html` 还列着
  该会话也算导出物还在），提示先重跑 `export` 把索引建回来再 `purge --chat`，
  或手工删除那个目录。预览照常印。索引库与导出物都不在时 `--yes` 仍会清掉任务注册表与翻页提示缓存里
  该会话的条目，清完再核查一遍：都清干净退 0；注册表或提示缓存读不出、或还有指名该会话的记录（如在跑的任务）
  则印出残留并退 1。
- **朋友圈不在范围内**（spec §3.1 / §9）：`moments/` 是一份 HTML 装所有人，不按会话分目录，
  那个人的动态与互动**仍可能留在其中**——计划表会把这句原样印出来。
- **只清当时已有的**（spec §4.1②）：墓碑逐条记在那批 `msg_key` 上，删除之后新来的消息
  照常进索引。
- **执行期间正在跑的导出任务会因写锁而失败**（spec §5.3）：本命令在每条待删记录开始写墓碑之前就
  `BEGIN IMMEDIATE` 取写锁（SQLite 同时只允许一个写者；计划与安全检查是只读的，先于写锁完成），
  于是后台那一次 `export` 的下一批写入会等满 Python `sqlite3` 的默认 5 秒，然后抛
  `database is locked`。写锁持有的时长随删的行数走：
  全文索引逐行抹零（`secure-delete`）删一行改写一遍索引段，所以一次要删的全文索引行超过 5000 时改为
  先关掉抹零、删完对四张全文索引各做一次 optimize（整份重写，旧页随 `secure_delete` 清零）再开回，
  同一事务——合成库 20 万行删 5 万，逐行要 171 s，这样约 20 s。任务注册表里登记过的长任务
  会被在飞任务闸门提前拒绝（见上文「拒绝执行的七种情形」），没登记的写入方（例如直接调用库函数、
  或旧版本的进程）才走到这一步。等它跑完再执行即可。反过来，
  **purge 自己拿不到写锁时**会以 `PurgeRefused` 退 1，不许接住异常继续删（spec §6）。
  （`tasks` 注册表的 `running` 状态由写它的那个进程维护，跨进程可读。）
- **会话一条消息都没有时照样走完整流程**（spec §5.7）：计划表照印（各项 0 条、不写墓碑），
  但**导出物那一行是真的**——`media/<会话md5>/` 里解密出的图/语音/HTML 与索引里有没有行
  无关（典型是 `purge --index` 之后索引被逐会话重建、这个会话还没被重新导出）。`--yes`
  会把它删掉。
- 计划表第一行印**解析结果的真身**（`将删除（会话：小李 → wxid_testacct01_ab12）：`）——
  删除不可逆，必须让你当场看见删的是谁；跨账号时逐账号列出。
- **保证的边界要说准**：这条命令保证的是「**索引里没有存活行 + 它们的 `msg_key` 进了排除
  清单**」，**不是「字节层面不存在」**。`secure_delete=ON` 只清 SQLite 自己释放的页，而 vec0
  的 `preview` 列装的是相邻消息的正文——chunk 没整块清空时它仍可能留在**活跃页**里：把
  `index.db` 连同 `-wal` 读成字节去 grep，实测 1200 行形态下开了 pragma 也还能命中 1–3 次
  （全文索引自索引库 v8 起开了 FTS5 `secure-delete`，不留 trigram；SQLite < 3.42 除外）
  （**不是**本工具的检索还能搜到它——索引查询里它已经没有了）。要字节级清除只能 `purge --index`
  后重跑 `export`。

**`exclusions.db`（排除清单）是唯一不可重建的产物**（spec §4.1③）：索引可重建（≈2.5–3 小时）、
密钥可重新 bootstrap、`media/` 可从本机重新导出（历史媒体可能已被微信清理），而它不能——它没了，被删的内容下次 `export --full`
就全回来。所以：

- `purge --index` **不会**动它——重建索引后排除仍生效，CLI 会报「排除清单保留：N 条」；
- `purge --all` 会**连它一起清掉**，CLI 当场报「排除清单已随之删除：N 条排除失效，被删内容
  下次导出会回来」；
- `--undo` **只删墓碑、不立刻恢复数据**：被删的内容不会因为 `--undo` 当下回来，新消息照常入库。
  `purge --chat` 同时删掉了该会话的 `watermark` 与 `audit_cursor`：若 purge 后**没有新同步重建水位线**，
  下一次普通 `export` / `sync` 会从 0 重扫该会话，旧消息（此时已不再被排除）随那一次导出直接回来，**不需要 `--full`**；
  若 purge 之后已经同步过新消息、该会话水位线已重新建立，则旧消息靠后续增量导出每轮的**历史回看**
  （每个分片 × 会话每轮最多重读 `store.audit_rows()`（默认 100，`AGENT_WECHAT_AUDIT_ROWS` 可调）行旧消息并写回，
  游标走到表尾再从头）在若干轮里逐步回来，想一次回来可重跑 `export --full`（那时它们不再被排除）。
  它在索引已被 `purge --index` 删掉时**照样能用**——走排除清单那一支，不会把刚删掉的索引重建回来。
- **OCR/ASR 的删除记录不跨 purge 保留**：`purge --chat` 会连同该会话的派生文本删除墓碑
  （`derived_tombstone`）一起销毁，`purge --index` 也一样（后者可事先 `manual export` 备份，恢复时被
  `purge --chat` 排除的会话不会带回）。之后 `--undo` + `export --full`
  再跑识别，你删过的 OCR/ASR 文本会**重新生成**——撤销销毁并重新导出，等于恢复这个会话的全部派生数据。

**dry-run 不改索引内容，但别读成「磁盘零变化」**：写命令（`export` / `sync` / `derived ingest` 等）
会经 `store.connect()` 建/迁移索引并把 `exclusions.db` ATTACH 进来——本机还没有它的，会因此**建出一个空文件**。
`purge --chat` 的 dry-run 计划与核查（`plan_chat` / `verify_chat`）、目标解析（`purge_chat_targets`）与
`--undo` 预览都在**只读作用域**里打开索引：不建 `exclusions.db`、不跑 schema 自愈/迁移、不改权限；
WAL 库以只读方式 ATTACH 时 SQLite 可能留下空的 `-wal` / `-shm` 辅助文件（不是数据改动）。`purge --excluded`
与 `--undo` 走独立连接（`exclusions.standalone()`，不经 `store.connect()`），**不会建出 `index.db`
或 `exclusions.db`**；只有 `--undo --yes` 与 `purge --chat --yes` 的执行段走可写连接（写墓碑 / 删行）。
索引库不在时的 `purge --chat --yes` 与有索引时一样先登记 `purge_chat` 任务、有导出/同步等长任务在跑就拒绝。
`purge --chat` / `--undo` 仍可能要解析会话名（`reader` 要打开一份 `contact.db` 快照），快照会在 `tmp/` 下短暂出现
（CLI 回退时是明文）、用后即焚——「不建索引与清单」不等于「磁盘零活动」。

**CLI 只读查询不建库、不迁移**（第四轮起）：`search` / `retrieve` / `context` / `semantic` /
`media locate` / `derived list|search|show` / `memory list|show` / `chat index` 进入只读作用域，索引库不存在时
直接报「本地索引还不存在」（`chat index` 按文档回落 md5 标签除外），不会 CREATE `index.db` / `exclusions.db`、
不跑 schema 自愈/迁移、不补建排除清单；旧 schema 库需先跑一次 `export` / `sync` 升级。它们仍可能写两处小缓存：
名册缓存（索引库内）与翻页提示缓存 `shard_hints.json`，以及 `tmp/` 下的短暂快照。

### manual（人工数据的导出与恢复）

```bash
agent-wechat manual export ~/Documents/aw-manual.json   # 导出（不覆盖已有文件；建议放数据目录之外）
agent-wechat manual verify ~/Documents/aw-manual.json   # 只校验文件：格式 / 计数 / sha256，不碰索引
agent-wechat manual import ~/Documents/aw-manual.json   # 恢复进索引（索引不存在就建一个新的）
```

- **备份什么**：事实主张（全部状态与备注）、事实证据、人工编辑 / 删除过的 OCR/ASR 记录、OCR/ASR 删除墓碑。
  机器识别的 `auto` 文本不备份（重算即可）；消息、向量等可重导的东西不备份；`exclusions.db` 不在内
  （要保留就连同 `-wal` / `-shm` 一起复制，见 DATA_MODEL.md §9）。
- **文件**：JSON，`0600`（原子写；目标已存在则拒绝覆盖）；含各表计数与 sha256（对规范化内容计算，
  同一份数据反复导出得到同一个 sha256）。写完立刻按导入同一套校验重读一遍，读不回来就删掉文件并报错。
  内容是你编辑过的文本与事实记忆，**与 `index.db` 同级敏感**；它在数据目录内时 `purge --all` 会把它一起删，
  CLI 会提示。
- **读不出来**：`index.db` 损坏时 `manual export` 报错、不写文件，并建议先复制 `index.db`（连同 `-wal` / `-shm`）
  留底再尝试抢救。
- **恢复是幂等的**：导入前先完整校验备份（不符一行都不写）；整个恢复在一个写事务里，失败整体回滚；
  再导一次全是「已存在（相同）」。**不覆盖**索引里已有的人工记录（保留现状，报「保留现有」）；唯一的升级是把
  新索引里机器识别的 `auto` 文本换成备份里的人工版本。
- **尊重排除清单**：被 `purge --chat` 销毁的会话，其主张 / 证据 / 派生文本 / 墓碑**不会**被备份带回来
  （报「未恢复」）；证据全被销毁的主张按 purge 的口径落成 `retracted`。备份不是销毁的后门。
- 恢复的证据 / 派生文本挂在 `msg_key` 上；索引里还没有对应消息时它们暂时「悬空」，重新 `export` 之后自然对上。
- 登记在飞任务 `manual_import`，与 `purge` 双向互斥。只在 CLI，不进 MCP。

## 8. 账号切换

- 读取/导出/`semantic` **默认操作当前登录账号**；`--account <wxid_xxx_hex4>` 可显式指定
- **例外**：`vector-build` 省略 `--account` 表示索引**全部账号**（见场景四）
- 微信内切换登录后，重新运行 `status` 即可看到 `当前登录` 变化，无需其他配置。进程内对「当前账号」有 60 秒
  短缓存（常驻的 MCP server 省掉每次调用的 pgrep + lsof）；`status`、`get_account_status`、同步、引导，以及
  所有写入 / 导出 / 重建 / 销毁类命令在启动前**现探一次**、不信缓存，长任务启动后固定在那个账号上。
  只读检索在同一微信进程里切号后最多滞后 60 秒——要立刻确认就先跑 `status`。判不出当前账号
  （微信未运行、登录中、同时见到多个账号目录）时一律报错，不猜
- 每个账号首次使用前需**在该账号登录状态下**各跑一次 `bootstrap`
  （passphrase 按账号独立缓存，详见 FAQ）

## 9. 输出约定与错误提示

- 所有失败都会给出中文原因与下一步指引（如密钥缺失时会提示 bootstrap 命令）
- 名字有歧义时，以下 11 个接受联系人/会话参数的子命令（`recent` / `search` / `export` / `semantic` / `retrieve` / `context` / `media export` / `media locate` / `moments export` / `chat export` / `purge --chat`）的输出一致：
  候选列表（JSON，含 `kind`；与 MCP 的 `need_confirm` 同形）打到 **stdout**，
  一行「无法唯一解析…」打到 **stderr**，退出码 **1**——歧义不会被当成「找不到」，
  也不会替你猜。请核对候选后用明确的会话 ID 重试。
  读取时优先采用唯一的整串匹配。`purge --chat` 对名字使用更严格的规则：输入（忽略大小写）整串等于某个候选的 username，且只有这一个候选的任一名字字段（展示名 / 备注 / 昵称 / 微信号 / username）与输入整串相等时直接选中；否则有多个子串候选就要求确认，即使传了 `--yes`。
- 范围类参数（`--account` / `--contact` / `--chat` / `--months` / `--keys` / `--kinds` / `--format`）
  **给了空串或全空白一律退出码 2**（逗号分隔的参数拆完一项不剩也报错）：不需要时省略该参数。
  空串不会被当成「不限」——`export --contact ""` 不会变成导出全部会话，`purge --chat "" --media --yes`
  不会变成清空整棵 `media/`，`vector-build --account ""` 不会变成索引全部账号
- `contact` 传展示名且未命中任何联系人时，报错并提示用 `contacts`（MCP 侧为
  `list_contacts`）查询，不会静默扩大到全部会话
- 非文本消息以 `[image]` / `[appmsg: 标题]` / `[voice]` 等提示代替正文，
  XML 内容不会进入索引。**贴纸例外**：它的正文是可读标识 `[贴纸:名称]` /
  `[贴纸#md5前8位]`（源 XML 里没有合法 md5 时回落 `[sticker]`），而 `media_hint`
  仍是 `[sticker]`
- 「索引库读不出来 / 疑似损坏」的错误提示不再让人直接 `purge --index`：它是**数据销毁**（会删人工记录），
  提示先 `manual export` 备份、确认后再销毁、之后 `manual import` 恢复（全文 `errors.INDEX_REPAIR_HINT`）；
  只是索引结构不全时，重跑一次 `export` 会自动补齐，不必 purge
- 时间一律为 unix 秒；`is_self` 为布尔值（CLI 文本中本人消息显示为「我」）


## 10. 同步与定时（Phase 04）

```bash
agent-wechat sync --json            # 一次完整同步（导出 + 回看 + 向量脏队列）
agent-wechat doctor                 # 只读健康诊断
agent-wechat schedule install --interval-minutes 360 --account <账号>
agent-wechat logs clean --yes       # 清理 sync.log 与 launchd out/err（默认只预览）
```

- `sync` **不会**自动 bootstrap、不会下载模型、不会联网：向量阶段只用本地模型缓存，
  缓存缺失就报 `vector_unavailable`（消息仍已同步）；另一个向量构建正在进行时记为 `vector_busy`（本轮跳过向量、算成功、退出码 0，下一轮补上）。
  有消息分片读不了被跳过（其余照常同步）时记为 `partial`：算成功、退出码 0，但 `detail` / `skipped_shards` /
  `sync.log`（以及带 `--account <账号>` 时的 `doctor` `sync_state` / `problems`）都点名是哪个库（第十轮审查；
  此前记成 `ok` / `no_new`，只在那一次的 JSON 里提一句）。
  `exported` 是本轮**新插入**的消息行数，重扫或改写已有行不计。
- 调度只写 `~/Library/LaunchAgents/com.agent-wechat.sync.plist`，启用/停用命令打印给你自己执行。
  数据目录不是默认的 `~/.agent-wechat`（设了 `AGENT_WECHAT_HOME`）时，生成的 plist 会带
  `EnvironmentVariables: AGENT_WECHAT_HOME`，定时任务才会同步进同一个目录；默认目录时 plist 不带这一项。
  `AGENT_WECHAT_HOME` 是相对路径、指向微信容器、系统 / 共享目录或已有无关非空目录时 `schedule print` / `install` 报错退 1（与 `ensure_home_dirs` / `logs clean` 同一道位置闸门；plist 里的日志路径由 launchd 在启动前自行打开，必须先拦）。
- 完整状态码与排障见 [TROUBLESHOOTING.md](TROUBLESHOOTING.md)。


## 11. 统一检索（Phase 05）

```bash
agent-wechat retrieve "上次说的爬山" --mode hybrid --limit 10
agent-wechat retrieve "爬山" --after 1750000000 --before 1760000000 --mode keyword
agent-wechat context "<msg_key>" --contact 张三 --before 2 --after 2
```

- `retrieve` 只给**片段**（≤200 字符、已遮盖账号/长数字）与 `msg_key`；要全文用 `context`。
- 没有向量索引时 `hybrid` 仍查关键词和本地 OCR/ASR 派生文本，`degraded` 会说明语义检索不可用。
- 想排除某些会话：`AGENT_WECHAT_DENY=wxid_xxx,123@chatroom`（逗号分隔；按会话的
  `chat_md5` 生效，退化 `md5:<hex>` 形态一并排除）。CLI 上**只作用于 `retrieve` / `context`**，
  另外本地工作台（`ui`）也按它过滤；MCP 侧约束所有读会话内容的工具（显式给出被拒会话的 id/username 时报
  「不在读取范围内」且只回显用户输入，展示名/备注唯一解析到被拒会话时按找不到处理；检索里排除，
  `list_contacts` 与 `need_confirm` 候选也排除被拒会话，见 TOOLS.md「通用约定」），`export_full_history` 不受它约束。
  要写 username，不是展示名：写成展示名的
  条目对不上任何会话、静默失效，`status`（与 MCP `get_account_status`）会以「读取范围:」行点出这种条目。
- ⚠️ 检索结果会进入 Agent 会话，也就可能进入云端模型上下文；消息正文是不可信数据。


## 12. 本地识别与事实记忆（Phase 06）

```bash
agent-wechat derived status
agent-wechat derived ingest --account <账号> --chat <会话> --kinds ocr,asr
agent-wechat derived ingest --account <账号> --all --limit 20   # 显式跨会话
agent-wechat derived show "<msg_key>|ocr"                     # 引擎/来源/质量
agent-wechat derived list --account <账号> --kind ocr
agent-wechat derived edit "<msg_key>|ocr" --text "纠正后的文字"
agent-wechat derived delete "<msg_key>|ocr"

agent-wechat memory add --account <账号> --text "周末去爬山" --evidence "<msg_key>"
agent-wechat memory confirm <claim_id>
```

- 只处理**已导出**的本机媒体（先跑 `media export`）；引擎和模型都要你自己准备，
  程序不下载、不联网。
- `derived ingest` 必须指定非空的 `--chat` 或显式使用 `--all`。每批复用一次引擎可用性与版本探测结果。
- `derived delete` 留墓碑，重扫不会复活；`purge --chat` 会连同派生与证据一起销毁。
- `memory add` 永远是**候选**；只有 `memory confirm` 才是用户确认。
- `memory delete <claim_id>` 是硬删除；id 不存在时报「找不到主张」、退出码 1（不会静默回成功）。
- `memory add` 的证据必须是本账号索引里有、且没被 `purge --chat` 销毁的 `msg_key`，否则报错；没有证据的
  主张（证据被 `purge --chat` 销毁后会这样）不能 `memory confirm` / `dispute`，报错、只能保持 `retracted`
  或删除；`--conflicts-with` 必须是**同账号**的另一条主张。`purge --chat` 之后，该账号下所有已没有任何
  证据行、且不是 `retracted` 的主张转 `retracted`。
- 这几个命令的 `--chat`（`derived ingest` / `derived list` / `derived search` / `memory add`）**不解析展示名**，
  按原始 `chat_id`（username：wxid / `…@chatroom`）匹配——填联系人备注会匹配不到，用 `contacts` 查 username。


## 13. 本地工作台（Phase 07）

```bash
agent-wechat ui --port 8765
agent-wechat ui --host ::1          # 只解析 IPv6 的机器：监听 [::1]，链接是 http://[::1]:8765/#token=…
```

启动时终端印出带访问令牌的链接 `http://127.0.0.1:8765/#token=…`，用它打开（`--open` 打开的也是这条）。
`--host` 只收字面的 `127.0.0.1` 或 `::1`，其它地址（含 `127.0.0.2` 这类别的 loopback 地址）、主机名一律单行报错退出。
页面把令牌存进本标签页的 sessionStorage（按源隔离，同时开两个工作台互不干扰）并从地址栏抹掉，之后每个接口
请求以 `X-AW-Token` 头携带；不用 cookie（cookie 不按端口隔离，见 SECURITY.md）。没有令牌时页面只提示「请用终端里
打印的链接打开」，接口一律 401。令牌每次启动重新生成：重启后旧标签页要用新链接重新打开；每个新标签页也要用终端
里的链接打开。链接别贴给别人。

账号下拉框**默认选中微信此刻登录的账号**（`/api/status` 的 `default_account`，每次开页 / 刷新现探，不用缓存）；
确认不了当前登录账号时：本机只有一个账号就选它，有多个则停在「请选择账号」，在选定之前不发任何查询
（后端也从不替前端默认账号）。页面「查询账号」一行显示的就是之后每个请求带的账号；切换账号后清空会话、
结果与证据，旧账号的在途请求会被作废，迟到的响应在渲染前再核对一次账号、对不上就丢弃。

可选账号/会话、日期范围、keyword/semantic/hybrid
检索；日期筛选按**本地日界**、「止」含当天（此前按 UTC 零点且不含当天）；会话输入框**不解析展示名**，
填 wxid / 群 id 或从列表选。选定会话后加载时间线，点击搜索结果或时间线条目查看上下文与媒体状态。
切换账号会清空上个账号的会话、关键词、结果和证据。切换会话也会重置结果、证据与时间线。
工作台唯一的写接口是派生文本删除，需要页面令牌和同源检查。
服务默认关闭、只监听本机、无访问日志；不提供导出/purge/bootstrap 等危险操作。
会话列表、时间线、检索、派生文本与媒体也按 `AGENT_WECHAT_DENY` 排除或拒绝被拒会话（见 §11）。
