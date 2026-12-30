# CONTEXT：领域词表

本仓库代码与文档里反复出现的词，在此固定含义。**只解释「这个词指什么」**，不解释系统
怎么工作（那在 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)）。出处给到模块或文档，
便于按词索骥。

## 账号（account）
一个已登录微信账号的目录名，形如 `<微信号>_<hex4>`（默认微信号是 `wxid_xxx`，自己设过微信号的老账号是 `zhangsan_ab12` 这种；
须字母开头，且目录下有 `db_storage/`）。出处：`private.py`（`ACCOUNT_RE`）/ `account.py`，issue #1。

## 账号目录（artifact namespace）
导出产物里的账号级目录名 `acct-<16 位 hex>`（账号名的哈希，稳定、不含 wxid 明文）：`media/<账号目录>/<会话md5>/…`、
`moments/<账号目录>/…`。**与上面的「账号」（微信自己的数据目录名）不是一个东西。** 路径规则唯一来源 `artifacts.py`；
ADR-0004 之前的 `media/<会话md5>/` 等布局叫**旧布局产物**——归属不明，导出与定位只识别与提示、不读不改；只有 `purge --media` / `--moments` / `--all` 与 `purge --chat … --all-accounts` 会删。
出处：`artifacts.py`、[ADR-0004](docs/adr/0004-account-scoped-artifacts.md)。

## 索引状态（index_state）
检索类工具 / CLI 在 0 命中时按**账号**说明「为什么是 0」：`no_index`（索引还没建）、`account_not_imported`（该账号没导入，别的账号可能有）、
`building`（导出 / 同步在跑）、`incomplete`（上次同步没完整完成）、`unavailable`（索引读不出来）；`imported` 表示真没有匹配，不附说明。
MCP 与 CLI 同源（`usecases.index_state(account).note(…)`，只把命令名换成各自入口的）。出处：`usecases/retrieve.py`。

## 读取范围（read scope）
一次读取**不许看哪些会话**，来自环境变量 `AGENT_WECHAT_DENY`。按 `chat_md5` 判，所以同一会话的真名与退化 id 一起算。
调用方没说就按环境变量限制；命令行里不受限制的命令显式声明不限。**点名**读取被禁的会话会被拒，**由名字解析到**的按
「找不到联系人」答，不确认它存在。它是本地配置，不是安全边界。
_不要与排除清单混用_：读取范围只管返回什么，数据还在；排除清单记的是已经销毁、不许再进索引的消息。
（schema 迁移里的 `scope` 是另一回事：那是 `main` / `vector` / `exclusions` 三组各自编号的迁移。）
出处：`scope.py`、[ADR-0007](docs/adr/0007-read-scope-defaults-to-restricted.md)。

## 墓碑（tombstone）
本仓库有三种，互不相干：
- **消息墓碑**：`exclusions.excluded` 的一行，记着「这条消息被 `purge --chat` 销毁过，不许再进索引」。整份叫**排除清单**
  （`exclusions.db`）。读消息的查询一律不返回立了墓碑的行，即使它还没来得及从 `messages` 里删掉。出处：`exclusions.py`、`readable.py`。
  清单里每个销毁过的会话另有一行记着**销毁时刻**（见下），它不指任何一条消息，数「条」时不算。
- **派生墓碑**：`derived_tombstone` 的一行，记着「这条 OCR/ASR 被人删过，重扫不要写回来」。出处：`derived.py`。
- **近似索引里的墓碑**：主文件里作废的向量，见「近似索引」。

## 销毁时刻（destruction time）
一个（账号，会话）最近一次被 `purge --chat` 的时刻，本机时钟。这个会话里不晚于它的消息一律不再写进索引，认不认得出编号都一样；
之后的新消息照常进。`--undo` 把它与墓碑一起撤掉。`manual import` 用同一个时刻判一条人工数据是不是销毁之前的。
出处：`exclusions.destroyed_at`、[ADR-0008](docs/adr/0008-purge-blocks-by-time.md)。

## 私有产物（private artifact）
本工具在数据目录 / 导出目标里创建或持有的本地文件与目录：`index.db`、`exclusions.db`、
`tasks.json`、`passphrase.json`、各类日志与锁、`tmp/`，以及 `media/` / `moments/` 等导出树。
它们只属于当前用户（以 root 跑在 sudo 下时为 sudo 发起者）：不得落进微信容器，不得经符号链接、属主不符或权限过宽的状态读写。
容器/位置写闸门、私有文件族与目录树的 0600/0700 加固、安全/策略拒绝的错误类
（`errors.PrivateArtifactRefused`）统一归 `private.py`。出处：`private.py`、
[docs/SECURITY.md](docs/SECURITY.md)、[ADR-0001](docs/adr/0001-private-artifacts-module.md)。

## 人工数据（manual data）
`index.db` 里无法从微信重导的记录：事实主张与证据（`fact_claim` / `fact_evidence`，含确认 / 撤回 / 争议状态与备注）、
人工编辑或删除过的 OCR/ASR 文本（`derived_text` 的 `edited` / `deleted` 行）与删除墓碑（`derived_tombstone`）。
「只能部分重建」另指微信里已删除、只剩索引里一份的消息与机器识别的 OCR/ASR。`purge --index` / `--all` 会永久删掉它们
（**数据销毁**，区别于**索引修复**与**索引重建**）；`manual export / verify / import` 提供本地导出与恢复。
唯一来源：`retention.py` 的 `CATALOG` / `BEHAVIORS`、[docs/DATA_MODEL.md](docs/DATA_MODEL.md) §15。

## 会话（chat_id）
一段对话的稳定标识：`wxid_*`（单聊）、`*@chatroom`（群）、`gh_*`（公众号）或
`filehelper`。出处：`reader.is_chat_id`。

## 退化会话 id（`md5:<hex>`）
会话名无法从 md5 反查时的占位 chat_id；其 hex 部分**就是** `Msg_<md5>` 的 md5，
故解析时不得再 md5 一次。出处：`messages.degraded_chat_id` / `messages.chat_md5`。

## 会话副本（chat copy）
一个会话留在 `index.db` 里的全部行：消息、向量、部件、派生文本、事实主张、水位线……每种副本在登记表里占一行，写明在哪张表、按哪一列认它、
计划里叫什么、删完之后会不会被合法重建。`purge --chat` 的计划、删除、核查与立碑都照它走；加了一张带会话标识的表却没登记，
`tests/test_chat_copies.py` 会红。导出目录、任务记录、翻页提示也指名会话，但不在 `index.db` 里，不算在内。
_不要与数据分类混用_：`retention.CATALOG` 回答「丢了能不能重建」，这里回答「这个会话在哪些表里」。
出处：`chat_copies.py`。

## 分片（shard）
微信侧的 `message/message_N.db`——同一会话的消息按时间分区散落在多个分片里，
每个分片的 `local_id` 独立从 1 计数。出处：`private.message_shards`、
[docs/schema-4.1.13.md](docs/schema-4.1.13.md)。

## 翻页提示（shard hint）
「这个分片里，这个会话没有早于 X 的消息」：往前翻页时据此跳过不必解密的分片。记在分片的签名上，微信一写那个分片就作废；
存在 `shard_hints.json`，只是缓存，丢了只会慢。它含会话 md5，所以 `purge --chat` 会剔掉该会话的条目。
_不要与水位线混用_：水位线说「处理到哪里」，丢了要重扫；翻页提示说「那里没有」，丢了结果不变。
出处：`shard_hints.py`（`ShardHints`，一个实例 = 一个进程的记忆）。

## msg_key
一行 messages 的去重主键（schema v10 起为五段）：`"<account>|<chat_md5>|<shard>|<local_id>|<create_time>"`
（追加 `create_time` 防微信删表重建撞键，兼容 v10 前的 4 段旧键与旧墓碑）。MCP 对外输出返回短键
`<chat_md5前8位>:<local_id>:<create_time>`，回传时短键/4 段/5 段均接受。出处：`messages.row_key` /
`messages.short_key`、[docs/DATA_MODEL.md](docs/DATA_MODEL.md) §4。

## 水位线（watermark）
「已处理到哪里」的游标。**本仓库有两个互不相干的东西，符号/表名都带限定词区分：**
- 导出水位线（export）：磁盘表 `watermark`，键 `(account, shard, chat_md5)` →
  `max_local_id`，增量导出按 `local_id > 水位线` 续扫。读写入口是
  `store.load_export_watermarks` / `store.clear_export_watermarks`（`export.py`
  不再手写裸 SQL）。出处：`store.py` / `export.py`。
- 向量水位线（vector）：磁盘表 `vector_watermark`，键 `(model_id, account)` →
  已嵌入的 `max(messages.id)`，增量嵌入按 `id > 水位线` 续跑。读写入口是
  `vector.py` 的 `_vector_watermark` / `_set_vector_watermark`。出处：`vector.py` /
  `store.VECTOR_SCHEMA`。

两张磁盘表的名字是冻结面（`~/.agent-wechat/index.db` 的真实数据），不随符号改名。
`store.get_watermark` 是导出侧的单键读取器（零生产调用，保留）。

## 快照三元组
`db` + `-wal` + `-shm` 三个文件一组的一致快照——WAL 模式下少了 `-wal` 会漏最新消息，
所以解密前必须整组拷贝。出处：`decrypt.py`、[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## 行契约（messages row）
本地 `index.db` 里一行 messages 的 14 个字段（不含库分配的 `id` 与 store 记账的
`exported_at`），含三条字符串哨兵（`md5:` 退化 id、`[appmsg: ...]` 提示、`[贴纸:名称]` / `[贴纸#短ID]` 显示串）的编解码。
出处：`messages.py`。

## 入口用例（usecases）
MCP 与 CLI 两个入口共享的一层：参数归一化、账号/会话解析、结果形状只在此实现一次。
`usecases/__init__.py` 是**对外重导出面**（`usecases.xxx`）；子模块之间互调经定义模块的属性
（`_core.ChatContext` / `uc_media.message_media` 等），没有包级查名 seam，测试用合成数据走真实
core + 用例而不从包上替换用例函数。
参数归一化的例外是有意的：`cursor` / `msg_key` / `at` 的空串按「没给」处理（模型常把不用的参数填成 `""`），
**不**适用 `norm_text`「空串是错误」的规则——那条只管 `contact` / `account` 这类会因空串而静默扩大范围的参数
（出处：`usecases/retrieve.py` 的 `search_history` / `message_context`）。出处：`usecases/__init__.py`、
[docs/adr/0003-usecases-module-seam.md](docs/adr/0003-usecases-module-seam.md)。

## 篇幅预算（response budget）
MCP 工具结果发给 Agent 前的体积上限：约 18k token（按字符类别估算）且 ≤4 万字符，按最终序列化
形态（短键 + 紧凑 JSON）判定。会截断的工具恒带 `truncated: bool`；超出时只保留各轴的连续前缀，
多轴场景按价值权重（主内容 3 / 辅助 2 / 未答 1）做精确最优分配，截断提示统一以
「结果过大，已截断：」开头。唯一归属：`mcp_budget.py`。出处：`mcp_budget.py`、
[docs/MCP_EFFICIENCY.md](docs/MCP_EFFICIENCY.md) §9、[ADR-0002](docs/adr/0002-response-budget-module.md)。

## 复合游标（composite cursor）
`search_history` / `get_message_context` / `get_recent_messages` 在同一秒、一整分钟的目标或单条消息正文超出篇幅预算时给的 `next_cursor`
（`h2.` 前缀，末尾带校验和）：编码时间线全序键 `(ts, local_id, msg_key)` 与这条消息正文已给出的字符数，语义是「下一个要给的位置
（含）」。页尾在秒边界时仍用 `next_before_ts`；游标只在页首整秒自己放不下（页带 `over_budget: true`）、
或 `get_message_context` 的 `at` 那一分钟多于 50 条时出现。
出处：`usecases/retrieve.py`（`Position` / `encode_cursor` / `decode_cursor`）、
[ADR-0005](docs/adr/0005-same-second-pagination.md)。

## 上文前缀
向量入库文本的确定性前缀，形如 `[2025-09-10 张三] 上文: … | 正文`——用前一条消息给
短消息补语义（增量续跑时会自动回查水位线前同会话最近一条可嵌入消息，不设条数上限；真名与 `md5:`
退化 id 两种形态都算）。
乱序入库的行（比同会话已见消息更早）按时间回查上文，它在时间上的后继投进重嵌队列。
出处：`vector.doc_text`、`vector._prev_text`、[docs/TOOLS.md](docs/TOOLS.md) §7。

## 分区键（partition key）
`vec_messages`（与 `vec_chunks`）的 `acct_chat` 列，`"{account}|{chat_md5}"`——把 KNN 扫描面缩到单会话；
构建与查询两侧共用，`purge --chat` 也按它删。出处：`messages.acct_chat`、`store.VECTOR_SCHEMA`。

## 分段向量（vec_chunks）
长合并转发在主向量（前缀 + 标题 + 子消息开头 200 字）之外多出的向量：其余子消息按子消息边界切成每段
≤ 400 字，每段一行（vector scope v4）。键 `chunk_rowid = vector.chunk_key(msg_rowid, n)` 落在 [2^62, 2^63)，
与消息 rowid 不相交，ANN 与变更日志直接用它；检索命中归到消息、每条只出现一次。出处：`vector.doc_texts` /
`vector.chunk_key`、`store.VEC_CHUNKS_DDL`。

## 媒体提示（appmsg 哨兵）
非文本消息的正文占位；appmsg 带标题时形如 `[appmsg: 标题]`，无标题为 `[appmsg]`。
出处：`messages.appmsg_hint` / `messages.has_appmsg_title`。

## 贴纸显示串
`msg_type=47` 的 `content`：有名 `[贴纸:名称]`，无名 `[贴纸#md5前8位]`（短 ID 让 LLM
分得清「同一贴纸发了 5 次」与「5 个不同贴纸」）；源 XML 无合法 md5 时保持 `[sticker]`。
**`media_hint` 不受影响，仍是 `[sticker]`**——两列语义不同。出处：
`messages.sticker_display`（唯一的**写入端**）、`messages.STICKER_PREFIX` /
`STICKER_ID_PREFIX`（两种形态的前缀，写与读共用）、`media.extract_sticker_ref`。
**没有「解析端」函数**：早先的 `is_sticker_display` / `sticker_name_of` 零生产调用，
2026-11-21 随代码一起删除——要判断一段 `content` 是不是贴纸显示串，直接用前缀常量比。

## 任务注册表（tasks）
长任务与互斥任务的内存记录 + `~/.agent-wechat/tasks.json` 持久化（通过独立锁文件 `tasks.json.lock`
每次操作跨进程重读合并写回，重启后 `get_task_status` 仍答得上来）。`rows` 有**两个写入方**：运行中
`tasks.update(rows=)` 写进度（导出是本轮新插入的行数，向量是已嵌入的行数；单调递增；**尽力而为**——注册表写不进去只丢这一次上报，不中止 runner、不把已提交的任务记成失败），跑完由 runner 返回值覆盖为终值。`_harvest()`
按 PID 存活（`pid_alive`）、进程启动时刻（防 PID 复用）与 24 小时心跳过期把死掉的 `running` 收割为
`failed`（无 `interrupted` 枚举值），不会误杀另一进程正在跑的任务。注册表文件读不出来（损坏 / 权限）时 `status()` 抛 `HomeUnavailable`，不答「空 / 未知任务」（文件缺失才是空表）。收尾写盘失败时终态（runner 成功就是 `done` 并保留 `rows`）先记在本进程内存里，
本进程下一次 `status()` / `running()`（`get_task_status` 走这里）、任何注册表写入或（常驻 MCP 进程）任何一次工具调用时补写落盘。**登记分两处**：读取 / 导出类用例（`export` / `vector` / `media_export` / `chat_export` /
`chat_index` / `moments_export` / `cli_export` / `cli_vector` / `rebuild`）由 usecases 登记（`tasks.start`、
`tasks.claim`、`_core.in_flight`）；销毁与写库类（`purge` / `purge_chat`、`sync`、`derived_*`、`memory_*`、
`manual_import`）在 core 内自登记（`tasks.claim`）——它们的登记必须与在飞闸门（purge 的互斥检查，与 `tasks.claim` 共用
`tasks.json` 的锁）同锁，并先于数据目录与索引库的首次触碰（「先登记、再碰」），放到入口层会在两者之间留出窗口，且 CLI / MCP / WebUI 各入口
都要各登记一遍。同步执行的写盘工作（`media_export` / `chat_export` / `moments_export` / `chat_index` /
`cli_export` / `cli_vector` / `rebuild` / `sync` / `derived_ingest` / `derived_edit` / `derived_delete` /
`memory_add` / `memory_status` / `memory_delete` / `manual_import`）经 `tasks.claim` 登记在飞记录，每 10 分钟自刷心跳（退出时删记录失败，就把 `done` / `failed` 终态记进上面那份内存待补写，不让常驻进程名下的 `running` 残留挡住销毁类 24 小时）；销毁类（`purge` /
`purge_chat`）与它们**双向互斥**——一方在跑时另一方拒绝开始。出处：`tasks.py`、`usecases/chat.py`、`usecases/retrieve.py`、`usecases/foreground.py`（`cli_export` / `cli_vector`）、`usecases/memory.py`（`rebuild`）、`usecases/moments.py`（`moments_export`）。

## 源库删除标记（source_gone）
索引里还留着、微信源库里已经找不到的消息。磁盘列 `messages.source_gone_at`（首次发现的时间，
`messages.SOURCE_GONE_COLUMN`），代码内部一律叫 `source_gone`（`store.source_gone_candidates` /
`store.mark_source_gone`、`reader.MessageReader._source_gone`、`on_source_gone`）；对外 JSON 键是
`source_deleted`（只在为真时出现，公开 API，不改名），显示文案「微信里已删除」。**只标记、不删**：
正文、FTS、向量、检索结果一概不变。出处：`messages.py` / `store.py` / `reader.py`、[docs/DATA_MODEL.md](docs/DATA_MODEL.md)。

## 短词索引（msg_short_fts）
1–2 字查询用的 FTS5 表（schema v14）：正文切成「每个单字 + 每对相邻双字」入索引，trigram 管不了
<3 字时不必再整表 LIKE；结果与 `content LIKE '%q%'` 相同。出处：`store.SHORT_FTS`。

## 辅助文本（msg_aux_text / msg_aux_fts）
不在 `messages.content` 里、但应能被关键词搜到的文字（schema v13）：`kind` 为 `quote`（引用原文）
或 `forwarded`（转发记录，合并转发的子消息正文）。合成的类型占位（如 `[image]` / `[图片]`）只作
显示、不进索引。出处：`store.AUX_TABLE`、`appmsg.AUX_LABEL` / `appmsg.strip_placeholder`。

## 近似索引（ANN）
全局语义检索的候选层：usearch 的 int8 HNSW，放在 `vector_ann/` 下，每账号一份**主文件**（平时只读 mmap）
加可选的**增量**（主文件写成之后变过的行的当前向量）与**墓碑**（这些行的 rowid：主文件里它们的旧向量不再算数）；
增量超过主文件的 5% 或每天第一次构建时**合并**回主文件（被删的槽位清零）。只在该账号向量数（含分段向量）≥ 5 万
（`ANN_MIN_VECTORS`）时建 / 用，距离仍回 sqlite-vec 精确重算。按 `vector_changes` 变更日志刷新，载入前核对
sha256 与向量条数；不可用时回落精确扫描，并带 `semantic_ann` 降级说明。出处：`vector.py`（`AnnSet`）。

## 重嵌队列（pending_reembed）
正文 / 发送者 / 类型变了、或上文前缀过时、需要重新嵌入的消息（`msg_key` 集合，触发器写入）。手动
向量构建一次清空；同步只花 `vector.DIRTY_SYNC_BUDGET_S`（60 秒）消费，剩下的留给下一轮。出处：
`store.PENDING_REEMBED_DDL` / `store.REEMBED_TRIGGER`、`vector.py`。
