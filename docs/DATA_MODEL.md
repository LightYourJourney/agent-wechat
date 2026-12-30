# DATA_MODEL — 数据与存储说明

> 本文档说明本地检索库的表结构、字段含义、索引设计、去重与增量策略，以及面向
> LLM 蒸馏的数据获取方式。微信侧原始库结构见 [schema-4.1.13.md](schema-4.1.13.md)。

## 1. 存储位置

```
~/.agent-wechat/            # 目录 0700（AGENT_WECHAT_HOME 可覆盖）
├── passphrase.json         # 密钥缓存（0600），按账号分键
├── passphrase.json.lock    # 缓存读-改-写的跨进程锁（空文件）；缓存损坏时另会留一份 passphrase.json.corrupt（同样装着密钥）；`purge --keys` 把缓存、`.corrupt`、这把锁与写缓存时被杀留下的 `passphrase.json*.tmp` 一起删
├── index.db                # 本地检索库（SQLite, WAL 模式，明文 + FileVault）
├── index.db-wal / -shm / -journal  # WAL 与回滚日志伴生文件
├── exclusions.db           # 排除清单：被销毁会话的墓碑；**删了就不可重建的独立文件**（见 §3、§9；`index.db` 里另有不可重建的人工记录，见 §15）
├── exclusions.db-wal / -shm / -journal # 排除清单也是 WAL（`-wal` 里可能有还没 checkpoint 的墓碑，与基库同样不可重建）
├── tasks.json              # 导出长任务的状态与进度（已结束的最多留 200 条、30 天；purge --chat 删掉指名该会话的已结束记录）
├── tasks.json.lock         # tasks.json 的跨进程锁（空文件）
├── tasks.json.unreadable   # 仅在 tasks.json 损坏时出现：坏文件的改名留底；它在时 purge 拒绝，确认无任务在跑后手工删除
├── sync.lock               # sync 的全局互斥锁（空文件）
├── derived.lock            # 本地 OCR/ASR 识别（derived ingest）的互斥锁（空文件）
├── vector_build.lock       # 向量构建的跨进程互斥锁（MCP build_vector_index / CLI vector-build / sync 向量阶段；空文件）
├── media/                  # 媒体导出产物（图片/语音 WAV/视频 + 会话 HTML/MD，0700，明文）。**按账号分目录**：`media/<账号目录>/<会话md5>/…`，`<账号目录>` = `acct-` + sha256("agent-wechat/artifact-account/v1\0" + 账号) 的前 16 位 hex（ADR-0004，唯一来源 `artifacts.py`）；旧版 `media/<会话md5>/` 归属不明，导出与定位只提示、不读不改，会删它的只有 `purge --media` / `--all` / `--chat … --all-accounts`
├── moments/                # 朋友圈导出产物（单文件 HTML + 媒体，0700，明文）：`moments/<账号目录>/index.html` + `media/…`；新页缺旧页的动态时，旧页留作 `index-<旧页写成的时间>.html`
├── models/                 # 向量模型缓存（fastembed，0700；首次构建索引时下载约 95 MB，之后离线）；语音识别默认也在这里找 whisper 模型 `ggml-base.bin`（自己放进来的，`purge --all` 一起删）
├── vector_ann/             # 全局语义检索的近似近邻索引（usearch，int8；0700）。每账号一份**主文件** `<md5(账号)>.usearch` / `.json`（元数据：格式 2、模型、维度、写成时的向量状态 token、向量数、文件字节数、sha256、gen / seq（增量的底子）、写入方式 full / consolidated 与时间——这个时间也是「上次合并」）与可选的**增量** `<md5>.delta.usearch` / `.delta.json`（增量格式 1：`base_gen` = 建在哪一份主文件上、墓碑 `tombstones` = 主文件写成之后变过的全部 rowid、其余字段同主文件）。主文件只在合并 / 整份重建时重写，平时只读 mmap；增量每次刷新从头建、只含墓碑里现存行的当前向量。向量数 ≥ 5 万的账号才有，由向量构建在末尾建 / 刷新；最近写的那一份的 token 对不上 `vector_state` 即过期不用，sha256 或条数对不上、增量的 `base_gen` 对不上主文件即作废；写到一半被杀留下的 `<…>.usearch.<pid>.tmp` 由下一次构建清掉（只清死 pid 的）；`purge --chat` 删该账号的（含增量）、`purge --parts` 删受辅助文本影响账号的、`purge --index` / `--all` 整个删
├── shard_hints.json.lock   # 翻页缓存读-改-写的跨进程锁（空文件；数据目录存在时才建）
├── shard_hints.json        # 翻页缓存：「这个分片里没有早于 X 的消息」按分片签名；每条含分片绝对路径、会话 md5、签名摘要与时间界，不存正文（0600；签名一变即作废，不是数据源；purge --chat 剔掉该会话的条目并递增 `epoch`——常驻进程见到 epoch 变了就丢弃自己还没存盘的条目，被删会话不会被写回；文件不在或读不出来时写空表 + 新 `epoch`（纳秒时间戳，任何进程都不可能记着）；数据目录不在或落在微信容器里时不保存、不重建目录；整个文件随 purge --all 删）
├── sync.log                # 同步日志（JSONL，只记计数：不写正文、密钥、媒体路径；见 sync.py）
├── sync.launchd.out.log    # launchd 定时同步的 stdout / stderr（schedule install 之后才会有）
├── sync.launchd.err.log
└── tmp/                    # 解密临时目录（默认只放密文快照；用后即焚）。有明文的三种情形：CLI 回退后端（单分片明文）、`decrypt --out`（整库明文，再复制到目标）、语音导出（解码中的 `v.silk` / `v.pcm`）
```

代码里的唯一清单是 `private.HOME_ENTRIES`：各模块经 `private.home_path(名字)` 取路径，`purge` 的产物表由它补全。
新增一个产物先在那里登记，再更新上面这张表。

## 2. messages 主表

```sql
CREATE TABLE messages (
    id          INTEGER PRIMARY KEY,      -- 本地自增，FTS 虚表的 rowid 引用
    msg_key     TEXT NOT NULL UNIQUE,     -- 去重主键，见 §4
    account     TEXT NOT NULL,            -- 所属账号（账号目录名）
    chat_md5    TEXT NOT NULL,            -- 微信 Msg_<md5> 表的 md5 部分
    chat_id     TEXT NOT NULL,            -- 会话名：wxid / xxx@chatroom / md5:xxx
    shard       TEXT NOT NULL,            -- 来源分片（message_N.db）
    local_id    INTEGER NOT NULL,         -- 分片内消息 id
    server_id   INTEGER,                  -- 预留字段：当前导出版本恒为 NULL
    ts          INTEGER NOT NULL,         -- unix 秒（源库里 create_time 为 NULL 的按 0 入库，与 msg_key 第五段同口径）
    msg_type    INTEGER NOT NULL,         -- 微信消息类型（掩码规则见 §5）
    sender_id   TEXT,                     -- 发送者 username（Name2Id 解析）
    sender_name TEXT,                     -- 导出时从内容前缀取的原值（群聊为 <sender> 原文）；
                                          -- 查询时优先用 display_names 名册覆盖，本列是
                                          -- join 不上时的兜底
    is_self     INTEGER NOT NULL DEFAULT 0,  -- 1 = 本人发送
    content     TEXT,                     -- 文本正文；非文本为 [image] 等提示；系统 / 撤回消息存原文，
                                          -- 整段是 XML 才是 [system] / [revoke]；正文解压失败存 [解压失败]
                                          -- **贴纸例外**：msg_type=47 时为可读标识
                                          -- [贴纸:名称] / [贴纸#md5前8位]，源 XML 无
                                          -- 合法 md5 时回落 [sticker]（见 §5）
    media_hint  TEXT,                     -- 非文本类型的提示串（系统 / 撤回为 NULL）；**贴纸恒为 [sticker]**
                                          -- （与上面那列分叉是刻意的，见 §5）
    exported_at INTEGER NOT NULL,         -- 入库时间
    source_gone_at INTEGER                -- v12：源库里已找不到这条的**首次发现**时间（unix 秒）；
                                          -- NULL = 未发现缺失。由迁移 v12 加在表尾（基础 DDL 不写它）
);
```

**`source_gone_at`（源库删除：标记，不删）**：微信里删掉或被缓存淘汰的消息**留在索引里**，照样被检索，
只是读路径据此标「微信里已删除」（MCP / JSON 里是 `source_deleted: true`，只在为真时出现）。
- **谁写**：导出管道（`reader.MessageReader.iter_all` → `store.mark_source_gone`）。每读完一段**完整的**
  local_id 区间——前向扫描的 `(水位线, ∞)`（`--full`、表重建、首次时即整表）、回看的
  `(游标, 本段最后一行]`（本段不足回看行数即读到表尾，同样不设上界）——就取索引里这段区间内尚未标记的行
  （`store.source_gone_candidates`，走 `idx_msg_src`），按 `(local_id, create_time)` 分批（每批 500 条）回源表查，查不到的标上。前向那段在扫描之前核对：同一份快照，先后结果一样，放在后面本轮刚写的行也会白查一遍。
- **不标**：分片文件不在、该会话表在这个分片里不在（分不清删了还是搬走了）、分片解不开或读到一半
  失败（那个分片本轮核对出的结果整批丢掉）。区间外的行不动。
  候选只取本轮取任何分片快照**之前**就已提交的行（`id` 不超过导出开头读的 `store.max_message_id`）：
  并发的导出之后写进来的行可能来自更新的快照（新消息，或微信删表重建后的新一代），这份快照里回查「找不到」
  不等于删了；它们留给下一轮核对。区间不设上界靠的就是这一条：被判的行都来自更早的源状态，这份快照里没有就是真没了。
- **清**：之后任何一次写入（前向或回看）又在源里读到同一 `msg_key`，`upsert_batch_counted` 当场置回 NULL。
- **只动这一列**：FTS 与重嵌触发器都不监听它，正文、向量、检索排序一概不变；已标记的行再被发现不刷新时间。
- 表重建时旧一代的键确实不在源里了，标上；新一代是另一批键，不标（判据详见 ARCHITECTURE.md §7）。

**msg_type 常见值**（微信原始类型，已按低 32 位掩码）：
`1` 文本 · `3` 图片 · `34` 语音 · `43` 视频 ·
`47` 贴纸（表情）——`content` 是**可读标识** `[贴纸:名称]` 或 `[贴纸#md5前8位]`
（名称来自消息 XML 的 `<emoji>` 属性，取不到时用本机 `emoticon.db` 按 md5 反查，仍取不到
才回落短 ID；源 XML 里没有合法 md5 时 `content` 保持 `[sticker]`），`media_hint` **恒为
`[sticker]`**——两列分叉是刻意的 ·
`48` 位置 ·
`49` appmsg（引用/链接/文件/转账…；正文 XML 规范化后存 `msg_parts.raw_xml`，`content` 只存 `[appmsg: 标题]` 投影）·
`10000` 系统消息 · `10002` 撤回。

## 3. 索引设计

```sql
CREATE INDEX idx_msg_chat_ts ON messages(account, chat_id, ts);  -- 会话内时间序（最常用）
CREATE INDEX idx_msg_ts      ON messages(account, ts);           -- 全局时间线
CREATE INDEX idx_msg_chat_md5 ON messages(account, chat_md5, chat_id, ts);  -- 同一会话的真名与退化 id 两种行一起取
CREATE INDEX idx_msg_sender  ON messages(account, sender_id);    -- 预留、零消费者（照 server_id 先例）
CREATE INDEX idx_msg_src     ON messages(account, chat_md5, shard, local_id);  -- v12：按源表区间取行核对删除
```

**全文检索**（外部内容模式，不重复存正文）：

```sql
CREATE VIRTUAL TABLE messages_fts USING fts5(
    content, chat_id,
    content='messages', content_rowid='id',
    tokenize='trigram'        -- 中文无需词典的精确子串匹配
);
```

配三个触发器（AI/AD/AU）保持虚表与主表同步。**首次导出例外**：消息表为空、且导出整个账号时，会先删掉触发器
批量灌库，结束时整表 `rebuild` FTS 再装回触发器；进行中由 `fts_bulk_pending` 表标记，此期间
关键词检索退化为 LIKE（结果只含已入库的部分）。**选 trigram 的理由**：无词典、
天然支持中文子串与专名/人名匹配；代价是无法匹配 <3 字符的查询——由下面的短词索引补上
（schema v14；之前是 LIKE 全表扫描）。见 ARCHITECTURE.md §4。

**短词索引**（schema v14，1–2 字查询用；无内容表，不存第二份正文）：

```sql
CREATE VIRTUAL TABLE msg_short_fts USING fts5(
    tok, content='', detail=none, tokenize='ascii'
);
CREATE TABLE short_backfill (            -- 补建窗口：id ∈ (lo, hi] 的消息还没进索引
    id INTEGER PRIMARY KEY CHECK (id = 1),
    lo INTEGER NOT NULL DEFAULT 0,
    hi INTEGER NOT NULL DEFAULT 0
);
```

- **切分**：每条正文切成「每个单字 + 每对相邻双字」，词元写成那一两个字的 UTF-8 字节十六进制
  （`hex(substr(lower(content), k, 1|2))`）；查询词同样 `hex(lower(q))`，按词元精确匹配。
  **命中集合与 `content LIKE '%q%'` 逐条相同**：q 为 1–2 字时「是子串」⟺「是某个单字 / 相邻双字」；
  大小写用 SQLite 自己的 `lower()`（只折 ASCII，与 LIKE 同规则）；`length()` 与 LIKE 都在内嵌 NUL
  处停下，切分也只切到那里；十六进制让标点、空白、emoji 原样成为词元（直接用 unicode61 / ascii
  切正文会把它们当分隔符丢掉），UTF-8 前缀无歧义，单字与双字的词元不会撞车。
- **为什么切词写在 SQL 里**：无内容表删除时要交回与写入时一模一样的词元（FTS5 的 `'delete'` 命令），
  而触发器里只能跑 SQL——写入、改写、删除三条触发器与补建、查询共用一份表达式（`store._short_tokens`，
  按 64 字一块切，长正文也是线性的）。不用 `contentless_delete=1`：那种表的删除只记墓碑、不理
  secure-delete，被删正文的词元会留在段数据里（实测）。
- **维护**：三条触发器（`msg_short_ai` / `_ad` / `_au`，改写只认正文真的变了）跟随 `messages`，只管补建
  窗口之外的行；窗口之内的由补建负责——两边不越界，一行不会被索引两次，也不会对没索引过的行发
  `'delete'`。首次导出（FTS 批量路径）不拆这三条触发器，而是把窗口开成 `(0, ∞)`、收口时封顶到
  `max(id)`，导出收尾当场分批切词（整批比逐行触发快约 1/3）。迁移 v14 开了 FTS5 `secure-delete`
  （同 v8 / v13）：`purge --chat` 之后段数据里不留被删正文的单字 / 双字。
- **体积实测**（合成库，中文为主、平均 26 字 / 条，含 ASCII 词、标点、emoji）：10 万条 trigram
  `messages_fts` 27.6 MB、`msg_short_fts` 13.5 MB（含 docsize），约 **0.49 倍**；20 万条 54.6 MB 对
  26.3 MB（0.48）。按此比例，本机 156 MB 的 trigram 对应短词索引约 75 MB。
- **存量补建**：迁移 v14 只建表、开窗口 `(0, max(id)]`，**不在迁移里切词**（78 万条要一两分钟，会长时间
  持写锁）；导出 / 同步开始时分批补（`export.backfill_short`，每页 2000 行一个短写事务，窗口在写锁下
  重读；合成库实测约 13–15 秒 / 10 万条）。补完之前 1–2 字查询照旧 LIKE，`degraded` 里给「短词索引补建中
  （已补 N/M）」；补完自动切换。窗口已关时每次导出核一次账（索引行数 = 消息行数），对不上（表被删后
  由 ensure 建回、手工改库）就清空重补。进度见 `doctor` 的 `fts.short`（`ready` / `indexed` / `total`）。
- **删除**：任何删 `messages` 的路径都由触发器连带（`purge --chat` 的 `delete_chat`；`purge --index` /
  `--all` 删整个库文件）。全局不变量 `short_fts_orphans`（`_docsize` 里有、`messages` 里没有的行）进
  `purge --chat` 的计划与核查，正常恒为 0。
- **查询**：`search.search` 先数命中（数到 2 万为止），少于 2000 由索引驱动逐条回表，2000–2 万由时间索引
  从新到旧扫、索引命中做 IN 集合，≥2 万直接从新到旧逐行 LIKE 凑够 `limit` 即停（这么常见的字前几十行里就有；
  答案与索引逐条相同）。20 万行合成库不限会话：`search()` 全程 3–8 ms（v13 时 140–410 ms）。
- **辅助文本不建短词索引**：引用原文 / 转发子消息（`msg_aux_text`）只占消息的百分之几，1–2 字查询在
  它上面直接 LIKE（先扫辅助表、再按 `msg_key` 回表，毫秒级），不值得再多一套触发器与补建。

引用原文与合并转发的子消息正文不在 `content` 里，另有一张独立的辅助全文表 `msg_aux_fts`（同一个 trigram
分词器，schema v13，见下文 `msg_parts` 之后）；关键词检索两张表一起查。

向量表（`vec_messages` / `vec_chunks` / `vector_meta` / `vector_watermark` / `vector_state` / `vector_changes` / `vector_ann`）见
ARCHITECTURE.md §3.6，全在 `VECTOR_SCHEMA` 里（`vector.connect()` 每次 `CREATE … IF NOT EXISTS`）。
`vector_state(account, token, vectors)`：该账号的向量每增删 / 重嵌一次，同一事务里换一个随机 `token`，近似索引据此
判过期；`vectors` 是该账号当前的向量数（**含长转发的分段**，即 ANN 的条数；写向量时随增减、`purge --chat` 时扣掉
删的，构建末尾核对：各账号之和不等于两张向量表的总行数就整表重数），查询据它判断够不够 ANN 门槛；整库重建清空它。
`vector_meta.embedded` 仍是有向量的**消息**数（= `vec_messages` 的行数，空索引判据），分段不计入。
**vector scope v2**（第十轮复审，`vector.py` 的迁移，只补下面两张表、不动已有向量；v1 的索引在下一次
`vector.connect()` 时升级）：

- `vector_changes(seq AUTOINCREMENT, account, msg_rowid, op)`：向量变更日志（`op` = `add` / `del`；重嵌是先删后插，
  记两行）。`msg_rowid` 列存的是 ANN 的键：主向量是消息 rowid，长转发的分段是 `chunk_rowid`（v4，区间不相交）。
  写 `vec_messages` / `vec_chunks` 的地方都在同一事务里经 `store.record_vector_changes`（它同时换 token、调
  `vectors`），一次删掉大批向量的地方（`purge --chat`、`purge --parts`、按账号重建）改用 `store.reset_vector_changes`
  整段作废，整表重建在同一段脚本里直接清空；`test_semantic_search_ann.py` 的静态守卫两样都查。近似索引刷新成功后删掉已并入的那段
  （`seq ≤` 该代的 seq）；低于门槛、或没装 usearch 而积压已超出增量上限的账号整段清掉。
- `vector_ann(account, gen, seq, built_at, error, error_at)`：每账号 ANN 文件的「代」——`gen` 与**最近写的那一份**
  （有增量就是增量，否则主文件）元数据里的一致时，`seq` 之前的变更都已反映在主文件 + 增量里、之后的在日志里，
  两者合起来才能续；日志被整段作废时同一事务把 `gen` 置空（下一次只能整份重建）。`error` 是上次刷新失败的原因
  （已脱敏，≤300 字），成功即清。增量 / 墓碑在文件元数据里，表结构不变（没有新的 vector scope 版本）。

版本过新即拒：vector v2 起每处写向量都必须记日志，不记的旧版本程序打开 v2 的索引时向量功能直接报
「索引库版本过新」（关键词检索不受影响，main scope 另算）。

**vector scope v3**（第十轮 code review，纯数据、不改表）：合并转发的子消息进向量文档，升级时把
`msg_aux_text` 里 `kind = 'forwarded'` 且消息还在索引里的 key 以 `aux` 原因投进 `pending_reembed` 一次
（已在队列里的不动）。只认 v2 的上一版程序打开 v3 的索引时向量功能报「版本过新」。

**vector scope v4**（第十轮 code review 收尾）：长合并转发的分段向量。

- `vec_chunks(chunk_rowid PK, embedding, acct_chat partition key, account, msg_rowid, ts)`（vec0，DDL 在
  `store.VEC_CHUNKS_DDL`，`VECTOR_SCHEMA` 在写连接上也建）：子消息拼起来（「 / 」相接）超过主向量那 200 字的转发，
  其余部分按子消息边界切成每段 ≤ 400 字（单条更长的硬切），每段一行。**不与 `vec_messages` 混存**——那边
  `msg_rowid = messages.id` 是回表、存活复查、孤儿核查共同依赖的不变量。`chunk_rowid = 2^62 + msg_rowid × 1024 + n`
  （`vector.chunk_key`，n ≥ 1）：确定性、与消息 rowid 和 ANN 合并补零的临时键（2^63 起）都不相交，所以直接当
  ANN 与变更日志的键；一条消息的分段恒是 1…N 连号整组写、整组删。不存 preview（分段文本只参与算向量）。
- 升级时把 `msg_aux_text` 里 `kind = 'forwarded'`、「原文长度 + 每个换行多 2 字」超过 200 的 key 以 `aux` 原因投进
  `pending_reembed` 一次（拼接后长度的上界，宽口径；已在队列里的不动）。只认 v3 的上一版程序重嵌 / 删除时不管分段，
  所以同样借「版本过新」挡住它们。
- `purge --chat` 按 `acct_chat` 分区键连带删分段，核查的 `vectors` 计数（含孤儿）两张表合计；按账号 / 整表重建一并清。

`display_names` 与 `roster_meta` 两张表由 `store.SCHEMA` 建
（`CREATE TABLE IF NOT EXISTS`，写连接上会跑；只读入口跳过自愈），无需迁移。

**媒体映射表 `media_refs`**（同一批 DDL 建，无迁移）：

```sql
CREATE TABLE IF NOT EXISTS media_refs (
    msg_key    TEXT PRIMARY KEY,   -- = messages.msg_key（account/chat_md5/ts 经 join 取回）
    media_kind TEXT NOT NULL,      -- 'image' | 'video' | 'sticker'
    file_key   TEXT,               -- 文件名哈希（dat / mp4 的文件名，不含扩展名）；
                                   -- **sticker 行放的是贴纸 md5**（它才是该 kind 的定位键）
    xml_md5    TEXT                -- XML 里的 md5（兜底留证，与文件名无关）
) WITHOUT ROWID;
```

- **`file_key` 的权威来源是 `Msg_` 表的 `packed_info_data` BLOB**：里面的 32-hex 就是
  attach / video 目录下的文件名。XML 的 `md5` 属性**实测不等于文件名**（0/19,832 命中），
  仅当 packed 缺失且它恰好是 32-hex 时充当兜底，同时留证备查。
- **语音不入此表**：语音文件由 `media_*.db` 的 `VoiceInfo(chat_name_id, create_time, local_id)`
  三元组直接命中，不需要按消息逐条建映射。
- **贴纸也不按上面那条 `file_key` 语义填**：`media_kind='sticker'` 的行把**贴纸 md5** 放在
  `file_key` 位（`xml_md5` 位留 `None`）——它不指向任何文件名，只是这个 kind 的身份键。
  它与图片/视频的 `file_key` 同列不同义，是刻意的。
  **这一类行现在有读路径了**（2026-09-23）：`media export --kinds sticker` 按它判定归属。
  四态判定（`_state_of`）里 `kind` 由 `msg_type` 判，不看这张表；状态只可能是 `gone` 或 `exported`，**永不 `exportable`**。
  `exported` 要靠这里的 md5 去探测产物，所以没有对应的行时，已经导出过的贴纸也报 `gone`。
- 填充两条路径：导出管道与消息写入**同事务**顺带 upsert；本次功能之前的存量历史用
  `agent-wechat media rebuild-refs` 全量重扫回填（幂等，不重写 `messages`）。
- **读路径**（`store.media_refs_by_keys` / `media_refs_by_chat` / `count_media_refs`；另有 OCR / ASR 的候选查询 `derived` 直接 LEFT JOIN 它取 `file_key`）：
  「按消息定位媒体」（`media locate` / `get_message_media` 的四态判定）按 msg_key 批量查；
  **视频导出的会话归属**按会话查（join `messages` 取 ts 与会话名）——视频树
  `msg/video/{月份}/` 没有会话维度，只有经此表才知道某条视频属于哪个会话（多会话归属由此成立）。
- `count_media_refs` **不 join `messages`**，按 `msg_key` 前缀计数（`account|` 或
  `account|chat_md5|`；`msg_key` 的形态保证前缀不会串到别的账号——wxid 里不可能有 `|`）。
  为什么必须不 join：**`media rebuild-refs` 只写 refs、不写 messages**，所以「一条 refs 都没有」
  与「refs 在、但那些会话的消息没进索引」是两种病（前者该重建索引，后者该**导出历史**），
  join 出来的 0 会把它们混成一种，并把用户支去跑一个修不好后者的命令。
- 图片与语音的**导出定位不查此表**：图片按 attach 树目录枚举、语音按 `media_*.db` 的
  `VoiceInfo` 三元组直接命中；图片导出只用它统计 `image.missing`（见 TOOLS §9）。

**位置 / 名片原始载荷表 `msg_extras`**（EA-041；与 `msg_parts` 同一批 DDL 建，无迁移）：

```sql
CREATE TABLE IF NOT EXISTS msg_extras (
    msg_key  TEXT PRIMARY KEY,      -- = messages.msg_key
    msg_type INTEGER NOT NULL,      -- 48 位置 / 42 名片（**原样记**，不猜语义）
    payload  BLOB NOT NULL          -- 规范化后的 XML，zlib 压缩（与 msg_parts.raw_xml 同款）
) WITHOUT ROWID;
```

- **存的是原始 XML，不是解析结果**（与 `msg_parts` 同一条不变量）：白名单与渲染都可以演进，
  重跑一次回填即可；权威只有微信库里那一份。
- **字段走白名单**（`msgextra._KEEP`）：只留阅读用得上的那几个（位置的 `x`/`y`/`label`/
  `poiname`/`poi*`…、名片的 `username`/`nickname`/`alias`…）。真机同族的 `antispamticket`
  （加好友凭据）、`brandHomeUrl`（最长 2,487 字符）等**不影响存盘**（XML 原样存），
  但**不进产物、不进信封**——认不出来的属性一律不往外走。
- **谁写它**：只有 CLI `agent-wechat extras rebuild`（`usecases.msgextra_rebuild`）。
  全量重扫微信库分片、**只写 `msg_extras`**；幂等。**`export` 不写这张表**——
  所以「回填之后新到微信」的位置/名片要重跑一次才有内容。
- **老库兼容**：它是随 SCHEMA 建的 `CREATE TABLE IF NOT EXISTS`，既有 `index.db` 在**下一次
  `connect()`** 时就有了它；`purge --chat` 那条不可逆路径在老库上实测跑得通（计数、删除、
  核查三处都按表名读，不对表数量做断言）。

**appmsg 原始载荷表 `msg_parts`**（同一批 DDL 建，无迁移）：

```sql
CREATE TABLE IF NOT EXISTS msg_parts (
    msg_key     TEXT PRIMARY KEY,      -- = messages.msg_key
    appmsg_type INTEGER NOT NULL,      -- <appmsg><type>（正文类别的数字投影）
    ref_svrid   INTEGER,               -- 引用类（57）的 <refermsg><svrid>
    ref_msg_key TEXT,                  -- 解析出的目标消息；解不到为 NULL（不是空串）
    raw_xml     BLOB NOT NULL          -- 规范化后的 appmsg XML，zlib 压缩
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_parts_ref ON msg_parts(ref_msg_key)
    WHERE ref_msg_key IS NOT NULL;
```

- **不变量：`raw_xml` 是 appmsg 正文的权威，其余三列都是它的投影。** 它们存在的唯一理由是
  「不必解压就能筛选与重解析」——`appmsg_type` 供按类型筛选，`ref_svrid` / `ref_msg_key`
  供回填时解析与呈现。与「`messages.content` 是消息的检索投影」同构：投影可以再算，权威
  只有一份。渲染与 `get_message_parts` 一律**从 `raw_xml` 解压后解析**，不拿投影当内容。
- `idx_parts_ref` 是建在 `ref_msg_key` 上的**部分索引**（`WHERE ref_msg_key IS NOT NULL`）。
  **当前所有读路径都按 `msg_key`（主键）取，还没有按目标反查的消费者**——索引在 DDL 里，
  但别把它读成「已经有按引用反查的功能」。
- **谁写它（两条路，同一份产出）**：
  1. **导出管道**（第十轮起）：`reader._export_piece` 对 type 49 的行把 `message_content` 解压后的**完整
     XML**（与回填同源，不是 `content` 里的标题占位）交给 `appmsg.to_part`，`export.run_export` 在**写
     `messages` 的同一事务**里写进这张表（前向扫描与回看都写）；被排除清单挡下的不写、计进跳过数。
  2. CLI `agent-wechat appmsg rebuild`（`usecases.appmsg_rebuild_parts`）：全量重扫微信原库分片，只写
     `msg_parts` 与它的辅助文本（见下）——不碰 `messages` / `messages_fts` / 水位线。幂等：重跑覆盖同一批
     `msg_key`。MCP 侧没有对应工具。
  两条路共用 `appmsg.to_part`：规范化、解析、`zlib` 压缩与辅助文本**口径一字不差**；被守卫拒绝 / 解不开的
  两边都不落库。差别只在 `ref_msg_key`：回指要一张账号级的 `server_id → msg_key` 表，只有回填那趟全量
  扫描建得出来，**导出写入的行恒为 NULL**；导出重写一行时 `ref_svrid` 没变就保留已解出的回指（不抹掉回填结果）。
- **覆盖范围**：导出写的是「导出读到的 appmsg」（新到的、`--full` 重扫的、回看到的），回填写的是「回填那一刻
  微信库里已有的 appmsg」（全部分片的 `Msg_%` 表，载荷为 NULL 的除外）。所以导出写 `msg_parts` 之前就进了
  索引的**历史** appmsg 要跑一次回填才有行；之后新到的导出即有。
- **陈旧规则（必须写进文档，不能只活在代码里）**：`ref_msg_key` 是**回填那一刻的快照**。
  回指是拿微信库全部分片的 `server_id` 解的，与目标进没进索引无关。解不出有三种情形：这一行是导出写的（恒为 NULL）、
  回填那一刻微信库里没有目标、目标所在的分片读不了被跳过（保留上一次解出的值）。不会自己变——**重跑 `appmsg rebuild`
  即刷新**（幂等；本机实测 37.5–38.7 s）。**渲染从不依赖回指成功**：被引用的原文一直带在
  `raw_xml` 的 `<refermsg><content>` 里，回指只决定「能不能跳到原消息」。
- **计数不 join `messages`**：`store.count_msg_parts` 按 `msg_key` 前缀计数，理由与
  `count_media_refs` 完全相同——`appmsg rebuild` 只写 `msg_parts`、不写 `messages`，
  join 出来的 0 会把「没回填」与「这些消息本来就没有可读内容」混成一种。它只回答「表里有没有这个
  账号的行」（`get_message_parts` 的账号级空答案）；「这批消息里哪些 appmsg 缺内容」按行判（索引说它是
  49、表里却没有），`chat export` 的降级与 `get_message_parts` 的 `not_backfilled` 都用后者。
- **规模（本机实测）**：66,663 行，`index.db` **+232.8 MB**（`raw_xml` 压缩存储；appmsg
  的 XML 一个字节都不进 `messages`）。
- 与 `media_refs` 的分工：那张表回答「媒体本体在不在、在哪」，这张表回答「appmsg 的内容是
  什么」。两者都以 `msg_key` 为主键，导出时顺带写、存量历史由显式的重建动作回填。

**辅助检索文本 `msg_aux_text` / `msg_aux_fts`**（schema v13）：

```sql
CREATE TABLE IF NOT EXISTS msg_aux_text (
    id      INTEGER PRIMARY KEY,              -- FTS rowid
    msg_key TEXT NOT NULL UNIQUE,             -- = msg_parts.msg_key
    kind    TEXT NOT NULL,                    -- quote | forwarded
    text    TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS msg_aux_fts USING fts5(text, tokenize='trigram');
-- 三条触发器（ai / au / ad）让 msg_aux_fts 跟随 msg_aux_text（形态同 derived_text / derived_fts）；
-- msg_parts_aux_ad：msg_parts 删一行，它的辅助文本一并删
CREATE TABLE IF NOT EXISTS aux_backfill (id INTEGER PRIMARY KEY CHECK (id = 1),
    last_key TEXT NOT NULL DEFAULT '', done INTEGER NOT NULL DEFAULT 0);
```

- **是 `msg_parts.raw_xml` 的检索投影**：引用（57）存 `Quote.content`，合并转发（19）存子消息正文逐条
  换行拼接（`ForwardItem.text`），单条上限 20,000 字。文本取自解析结果（`appmsg.aux_text`），与
  `get_message_parts` 对外给出的**是同一份过滤后的文字**——内层 XML 与其中的密钥 / CDN / 上传凭据一字
  不进（口径见 SECURITY.md §1）；唯一的差别是工具合成的类型占位（非文本引用的 `[image]`、`[链接] 标题`，
  转发子项的 `[图片]`）不入表，带标题的只留标题（`appmsg.strip_placeholder`，第十轮审查）。没有可索引
  文字的 appmsg（链接、转账、引用了一张图…）没有行。
- **写入**跟着 `store.upsert_msg_parts` 走（`aux=` 参数，导出与回填都传），与载荷**同一事务**；只改真的变了的行。
  这段文字（引用原文或转发记录）变了、没了，且这条消息已在 `messages` 里时，同一事务里投递一条 `pending_reembed`
  （原因 `aux`；已在队列里的不改原因）——不看向量水位线（与正文的 `msg_reembed_au` 同口径）：在途的构建可能已读过
  这一行、水位线还没走过它，只投水位线以内的会让它的旧向量永远留着。
- **删除**由 `msg_parts` 上的触发器连带：`purge --chat` / `purge --parts` / 任何删 `msg_parts` 的路径都不会
  漏掉它；`delete_chat` 另按 `msg_key` 前缀再删一遍（盖住触发器之外的孤儿），`chat_row_counts` 计 `aux` 与
  全局不变量 `aux_fts_orphans`（计划与核查都看得见）。`purge --parts` 的计划多一行这张表，并在同一事务里删掉
  全部 `vec_chunks`、把有辅助文本的消息投进重嵌队列（原因 `aux`），见 USAGE `purge --parts`。迁移 v13 给
  `msg_aux_fts` 开了 FTS5 `secure-delete`（同 v8；之后每次写连接还核一遍、缺就补，只读入口不补），被删的引用原文不留 trigram（SQLite < 3.42 除外）。
- **检索**：`search.search` 的关键词一路同时查它（同一组 WHERE：账号 / 会话 / 时间窗 / DENY / 墓碑），只在
  这里命中的 hit 带 `matched_in`；向量文档文本经 LEFT JOIN 取它：引用原文拼成「回复「…」：」，转发记录拼成「转发内容「…」」（`vector.doc_text`）。
- **存量补建**：迁移 v13 只建表并插一行进度（`done=0`），**不在迁移里逐行解析**（几万行解压 + 解析会长时间
  持写锁，而每次 `connect()` 都可能撞上迁移）。补建由 `export.backfill_aux` 在每次导出开始时做：按主键序
  每页 2000 行，解析在锁外、写入一页一个短写事务（写之前在锁内复查这一页的 key 还在 `msg_parts`、没立碑），
  进度与那一页同一笔提交；补完不再扫。中途被杀从断点续。`done` 记的是**推导口径的版本**
  （`store.AUX_BACKFILL_VERSION`）：`done = 版本` 补完、`done = -版本` 补到一半，其余（v13 写的 `0` / `1`、
  进度行不在）按旧口径从头重推一遍——口径变了（如第十轮审查去掉合成占位）不必加迁移，升级后第一次
  导出就把存量重推成新口径，只改真的变了的行、只为文字真的变了的投递重嵌。

**排除清单表 `excluded`**——**它在另一个库文件里**（`exclusions.db`，不是 `index.db`），
DDL 归 `exclusions.py` 的 `exclusions.SCHEMA`，由 `store.connect()` 把它 `ATTACH` 成
`exclusions`，一条连接就能同时读写两个库。`purge --chat` 分两次提交：先单独提交墓碑，再在第二个事务里补一遍墓碑
（盖住两次提交之间别人写进来的行）并删除：

```sql
CREATE TABLE IF NOT EXISTS exclusions.excluded (
    msg_key     TEXT PRIMARY KEY,   -- 与 messages.msg_key 逐字相同（v10 之前写下的是 4 段旧键）；会话级那一行只有前两段
    account     TEXT NOT NULL,      -- 从 msg_key 派生，存下来只为能建索引
    chat_md5    TEXT NOT NULL,      -- 同上
    excluded_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS exclusions.idx_excluded_chat ON excluded(account, chat_md5);
```

- 一行 = 一条「被用户明确要求销毁过」的消息；另外每个销毁过的（账号，会话）有**会话级的一行**：`msg_key` 只有前两段
  （`账号|会话md5|`），`excluded_at` 就是**销毁时刻**。**它是本工具唯一删了就不可重建的独立文件**（`index.db` 里的人工记录见 §15）：
  `index.db` 能重扫微信库重建、`media/` 能从本机重新导出（仅贴纸在显式开启 `--with-cdn` 时联网取件；历史媒体可能已被微信清理）、密钥能重新 bootstrap，而这张表没了，
  被删的会话会在下一次全量导出时**整批复活**（见 §9）。
- `account` / `chat_md5` 两列是 `msg_key` 前两段的投影，存下来只为能建上面那条索引：
  五条复活路径里的名册重建那条按 **`(account, chat_md5)` 整会话**判（逐条判要解析全表
  `msg_key`）。投影失真会让那条判据错拦或漏拦，所以**删除按前缀谓词**
  （`substr(msg_key, 1, ?) = ?`，与 `store.delete_chat` / `chat_row_counts` 同源），
  不把**删除**的正确性押在这两列忠实上——在删除这条路上它们只服务于查询性能。
  （名册那条判据仍读它们，所以「投影失真」在这里有两处后果：删除侧不再受影响，
  名册侧会**错拦或漏拦**——那是另一个消费者的账，别混起来读。）
- 写入端是 `purge --chat`：用 `INSERT … SELECT … FROM messages WHERE account=? AND
  (chat_md5=? OR chat_id IN (<真名>, md5:<hex>))` **从同一谓词派生**（真名与退化形态一并覆盖）（不是先在内存里读一个 `msg_key` 集合再照着写）；
  同一轮还会由 `exclusions.add_from_side_tables` 把该会话在 `msg_parts` / `media_refs` /
  `msg_extras` 里的**孤儿** `msg_key` 也写进清单（`messages` 里有的那些已由
  `add_from_messages` 写过，`OR IGNORE` 跳过）——不挡的话，下次回填命令会把刚删掉的
  载荷原样写回来。最后写会话级那一行，并把该会话**全部**行的 `excluded_at` 刷成这一次的时间（`exclusions.mark_chat`）：再次销毁时若没有新消息可立碑，
  时间停在上一次，两次之间记下的主张就会从备份里复活（§15「恢复时的『已销毁』判据」）。
- **写入侧的判据**（`exclusions.blocked_keys`；名册重建按上一条整会话判，其余四条复活路径都经过它）：键立过碑，或者所在会话销毁过、`create_time` 不晚于销毁时刻、
  `messages` 里又没有这个键，就不写。按时间挡的那一半管两种：重装微信、换电脑、迁移聊天记录之后换了编号的旧消息；销毁时还没导出过的旧消息。
  索引里已有的照常更新：0.8.0 之前销毁的会话，销毁之后补同步到的旧消息可能已经导进来了。0.8.0 之前写下的清单没有会话级那一行，
  换回旧版本再销毁也不会刷新它，所以销毁时刻一律取该会话最晚的 `excluded_at`（`exclusions.destroyed_at`）。理由与代价见 [ADR-0008](adr/0008-purge-blocks-by-time.md)。
- **读取侧只按键判**：所有返回消息内容的查询（检索、时间线、上下文、语义、派生文本、事实记忆）都不返回立了碑的行，删除没做完时行还在也一样。
  另外读这份清单的有 `manual import`（§15）与 `purge --excluded`。

**一个会话在哪些表里**：唯一来源是 `chat_copies.COPIES`——每张表一行，写明按哪一列认这个会话（`msg_key` 前缀 /
`chat_md5` / `chat_id` / 向量分区键）、`purge --chat` 的计划里叫什么、删完之后会不会被新消息合法重建。计数、删除、核查、
给孤儿行立碑、把退化 id 改回真名都遍历它；`tests/test_chat_copies.py` 对着真实 schema 逐表核对，漏登记就红。

## 4. 去重主键与增量策略

### msg_key

```
msg_key = "<account>|<chat_md5>|<shard>|<local_id>|<create_time>"
例：wxid_testacct01_ab12|e5be5159…|message_0.db|103|1700000000
```

前四个字段缺一不可——实测发现（[schema-4.1.13.md](schema-4.1.13.md)）：

1. 微信 4.1 的消息**按会话分表**（`Msg_<md5(chat)>`），不同会话的 `local_id` 各自从 1 计数
2. 同一会话跨分片**按时间分区**，`local_id` 在每个分片里重复出现（指向不同消息）

第五段 `create_time`（源表的 `create_time`，即 `messages.ts`；schema v10 加入）防的是**表重建**：
微信若删掉再建 `Msg_<md5>`，`local_id` 从 1 重来，只有四段时新消息会撞上旧消息的键、覆盖它的
索引行。同一条消息的 `create_time` 不变，两代表里同 `local_id` 的消息几乎不可能同秒。

- **v10 迁移**把 `index.db` 里的键就地改写（`messages` 与各旁表、`derived_text.derivation_id`、
  `msg_parts.ref_msg_key`；`messages.id` 不变，向量与 FTS 不动）。没有消息行的旁表孤儿补不出第五段：
  其中 `msg_parts` / `media_refs` / `msg_extras`（回填命令按微信库写的缓存，消息日后导出时拿的是 5 段键，
  4 段那行再也对不上）由 **v11 删掉**——这部分消息导出后，重跑一次 `appmsg rebuild` /
  `media rebuild-refs` / `extras rebuild` 即补回；派生文本墓碑等其余孤儿保持 4 段，判据照认。
- **`exclusions.db` 不迁移**（被销毁的消息已不在索引里，补不出第五段）：判据把 4 段旧墓碑当前缀，
  挡住前四段相同的所有消息——宁可多挡，不让被删内容回来。新墓碑写 5 段（会话级那一行只有前两段，见 §3）。
- **旧键输入**：工具与 CLI 收到 4 段键时，库里恰好一条匹配就换成它的新键（结果里返回新键）；
  没有匹配按「找不到」；多条（表确实重建过）报参数错误，请重新检索拿新键。
- 导出的 HTML 锚点由整个键取哈希，升级后重新导出的页面锚点会变。
- **MCP 短键**：MCP 返回给 Agent 的 `msg_key` / `ref_msg_key` 是 `<chat_md5 前 8 位>:<local_id>:<create_time>`
  （约 22 字符，完整键约 80；`messages.short_key`），只是对外的显示形态，库里、墓碑、CLI 与导出产物都是完整键。
  account 由本次调用确定，create_time 通常能区分分片。同一秒、同一 `local_id` 的跨分片消息可能共用短键。收到短键时 `store.resolve_msg_key` 先按
  `(account, ts)` 走 `idx_msg_ts` 查 `messages`，查不到再在 `msg_parts` / `msg_extras` / 排除清单里按
  `account|<前缀>` 区间找（尚未导出但已回填的 appmsg、已被销毁的消息），候选逐段核对；恰好一条就换成它，
  多条报参数错误（请改用完整键）。

### 水位线（watermark）

```sql
CREATE TABLE watermark (
    account TEXT NOT NULL, shard TEXT NOT NULL, chat_md5 TEXT NOT NULL,
    max_local_id INTEGER NOT NULL DEFAULT 0,  -- 该 (账号,分片,会话) 已导到的最大 local_id
    updated_at INTEGER NOT NULL,
    anchor_ts INTEGER,             -- v10：max_local_id 那一行的 create_time（识别表重建）
    PRIMARY KEY (account, shard, chat_md5)
);
```

- **增量**：导出游标为 `WHERE local_id > max_local_id`（按 id 而非时间——同秒消息不会漏）
- **表重建识别**（v10）：每轮先看源表 `local_id = max_local_id` 那行——不在，或 `create_time`
  ≠ `anchor_ts`，就当表被重建过（或最新一条被删了）：该会话水位线归零、从头重扫（键含
  `create_time`，重扫幂等；重扫读到的旧行不计入 `rows`，只计新插入的行，同 `--full`）。`anchor_ts`
  为 NULL（v10 迁移时回填不到）不判。**例外（只删了最新一条）**：那行**不在**（不是对不上）、
  源表 max(local_id) ≥ 水位线、且抽查索引里一条更早的行（local_id 与 create_time）在源表里仍对得上，
  就不归零、不重扫——被删的那条标 `source_gone_at`，新消息照常增量；任一条不满足仍按重建处理。
- **断点续传**：水位线与消息写入在**同一事务**；任意时刻被杀，重跑自动从断点继续，
  最多重复处理一批（被幂等 upsert 吸收），不丢数据。只有把水位线**归零**的两处先单独提交（识别到表重建、`--full` 开始时）：
  崩在中间最坏是多扫一遍
- **销毁**：`purge --chat` 会删掉该会话的 watermark 行（按 `account` + `chat_md5`）；下次同步
  重扫该会话历史，不晚于销毁时刻的由排除清单挡住（§3），之后的照常进索引
- **幂等修正**：`ON CONFLICT(msg_key) DO UPDATE ... WHERE` `content` / `sender_name` /
  `msg_type` / `chat_id` 任一不同——重扫时只有这几列变化的行被更新（吸收撤回/编辑、
  发送者名与会话名的修正），无写放大。`chat_id` 有一条单向约束：退化名 `md5:<hex>`
  **只许修好、不许写坏**——库里已是真名时，退化的来行**整行都不写**（名字源读不出来的那一轮，
  群消息的 `<wxid>:\n` 前缀也剥不掉、`sender_name` 为空，正文同样不可信）
- **撤回**：微信把**同一行**就地改成系统消息（10000），`msg_key` 不变。写入时库里那一行已是系统 / 撤回消息的，
  同一事务里删掉它在 `msg_parts`（触发器连带 `msg_aux_text`）、`msg_extras`、`media_refs` 的行：撤回之后的库与撤回
  之后才第一次导入的库相同。升级前留下的旧行在被重读到之前，读取侧也当作没有；`export --full` 一次清完，
  日常增量靠历史回看逐轮清（§11，默认每会话每轮 100 行）。`derived_text`（图片 / 语音识别文本，可能含人工校正）留着，
  但检索与 `derived list` 不再给出；按编号 `derived show` 仍取得到，人工改过的照样进 `manual export`，`purge --chat` 照删

## 5. 数据解码规则（微信原始数据 → 本地字段）

| 微信原始形态 | 本地表示 |
|---|---|
| `WCDB_CT_message_content=4`（zstd 压缩） | 解压为 UTF-8 文本 |
| `WCDB_CT_message_content=0`（明文） | 直接 UTF-8 |
| `local_type` 高位含标志位（如 244813135921） | `& 0xffffffff` 取真实类型 |
| 群消息正文 `<sender_wxid>:\n<正文>` | 发送者先由 `real_sender_id` 解出；前缀与它相同就剥掉（存进 `sender_name`，展示时由 `display_names` 名册覆盖），解不出时才按前缀认。自己发的不带前缀，也不剥。系统消息里残留的 `<群 id>@chatroom:\n` 只剥掉、不当发送者 |
| 系统消息（10000）/ 撤回（10002） | 纯文本原样进 content；整段是 XML 才换成 `[system]` / `[revoke]`；`media_hint` 为 NULL |
| 非文本消息（图片/语音/appmsg XML…） | content = `[image]` / `[appmsg: 标题]` 等提示；**appmsg 的原始 XML 另存 `msg_parts.raw_xml`**（导出时写，见 §3），引用原文 / 合并转发子消息的过滤后文字另存 `msg_aux_text`（检索投影）；位置（48）/ 名片（42）的原始 XML 存 `msg_extras.payload`（`extras rebuild` 写，见 §3）；其余类型的原始载荷不入库 |
| 贴纸 `msg_type=47` 的 `<emoji>` XML | 解析**只保留两样**：`md5` 与名称——**原始 XML 不入库**（它满是凭据）。`content` = `[贴纸:名称]` / `[贴纸#md5前8位]`；名称先取 XML 的 `desc/emojiattr`，取不到再按 md5 查本机 `emoticon.db`（见 §7）；源 XML 无合法 md5 时不改 `content`，`media_hint` 与 `content` 都保持 `[sticker]`。解析器还会返回 `pack_id`（包归属），但**解析后即丢弃、不落库**——没有任何列存它 |
| `real_sender_id`（整数） | 经同库 `Name2Id` 表解析为 username |
| 表 md5 无法反查会话名 | `chat_id = "md5:<hash>"`（数据不丢，展示降级） |
| 图片 dat（V2：15B 头 + AES-128-ECB 段 + 不加密的中段 + XOR 尾段；V0 / V1：单字节 XOR） | `media export` 解密为明文图片，扩展名按解密后魔数判定（jpg/png/gif/webp/wxgf；有可用的 ffmpeg 时 wxgf 转成 jpg），落 `media/<账号目录>/<会话md5>/image/<月份>/`（按 `msg/attach/<md5(会话)>/<月份>/Img/` 目录枚举定位） |
| 语音 `VoiceInfo.voice_data`（明文 SILK，`\x02#!SILK_V3` 开头） | pilk 解码 + 自封 44B RIFF 头 → 24kHz 单声道 WAV；pilk 缺失或解码失败时存原始 `.slk`（`\x02` 前缀保留），下次再试 |
| 视频（`msg/video/{YYYY-MM}/{file_key}.mp4`，本身是明文，微信按需下载） | 按 `media_refs` 的 `file_key` 定位（先 `{file_key}.mp4` 后 `{file_key}_raw.mp4`，当月找不到看相邻月份）后复制为 `.mp4`；本体不在或还没下完时回退缩略图 `{file_key}_thumb.jpg`（视频树是账号级的，只能靠引用归属到会话；索引打不开时本次不导视频，并在 `degraded` 里说明） |

## 6. 朋友圈数据源（sns.db）

朋友圈**不进本地检索库**：`moments export` 直接从微信的 `db_storage/sns/sns.db`
（sqlcipher，复用同一套 passphrase）读取，产出单文件 HTML 时间线（默认档；开 `--with-media`
后另写同级 `media/` 目录），不写 `index.db`。
产物落 `~/.agent-wechat/moments/<账号目录>/`（目录 0700、文件 0600）。

源头是一张表：

```sql
SnsTimeLine(tid, user_name, content, pack_info_buf)
```

`content` 是完整的 XML `<SnsDataItem><TimelineObject>…</TimelineObject><LocalExtraInfo>…`。
本机实测 1,923 行，全部可解析。

### XML 字段（`moments.parse_post` 读的就是这些）

| 路径 | 说明 |
|---|---|
| `TimelineObject/id` | 动态 id |
| `TimelineObject/username` | 作者 wxid |
| `LocalExtraInfo/nickname` | 作者昵称——**直接带在动态里，不需要 join 联系人** |
| `TimelineObject/createTime` | 时间戳（unix 秒） |
| `TimelineObject/contentDesc` | 动态正文（可空；本机 1,718/1,923 非空） |
| `TimelineObject/ContentObject/type` | `15` = 视频动态 |
| `ContentObject/mediaList/media` | 媒体引用；`media/type`：`2`=图片、`6`=视频、其余归「未分类」 |
| `media/url@token`、`@key`、`@md5`、`@enc_idx` | **属性，不是子元素**——只看元素文本会漏掉全部鉴权信息（踩过的坑）。**`@token` 不是「能不能下」的判据**：`type=15`（小视频）的 token 在 **URL 查询串**里，`type=7` **根本没有**；两者都判 `AUTH_READY`（URL 已完整，原样 GET） |
| `media/url`（**元素文本**） | URL 本体本身（上面那行是挂在它上面的鉴权属性） |
| `media/thumb`（**元素文本**） | 视频**封面**的 URL——`KIND_VIDEO` 的那条媒体据此另下一张 `{stem}_thumb.jpg`（本期新增，落盘在 `sns_media.resolve_post_media`，同样受白名单约束）。**与下面视频号的 `thumbUrl` 不是一回事**，别混 |
| `media/enc` | 加密标记与密钥：元素文本 `1` ⟺ 有 `enc@key`；`@key` 为 `'0'` 是「无密钥」哨兵（真机 312 次），按无密钥处理 |
| `media/videoDuration` | 视频时长（秒，可缺省） |
| `ContentObject/finderFeed/nickname`、`desc`、`mediaList/media/videoPlayDuration` | 视频号卡片的作者昵称 / 描述 / 时长。这类动态的 `ContentObject/mediaList` 多为空，媒体在 `finderFeed` 下 |
| `finderFeed/mediaList/media/thumbUrl` | 视频号**封面** → 当作一条 `AUTH_READY` 图片进 `media`（`<url>` 是视频本体，不取） |
| `ContentObject/contentUrl`、同级 `ContentObject/title` | 正文里的外链与其标题。`contentUrl` 是 `support.weixin.qq.com` 桩（「微信版本不支持此内容」）时不算外链 |
| `media/LivePhoto/liveMedia/url`、`enc@key` | 实况照片；**`live_url` / `live_key` 不进下载路径**（`build_url` / `resolve_post_media` 都不读），故本机不可下载。**理由不是「无 `token`」**——无 `token` 只意味着 `AUTH_READY` |
| `LocalExtraInfo/comment_user_list/user_comment` | 评论（`type=2`；带 `ref_username` 即「A 回复 B」，见下方⚠️） |
| `LocalExtraInfo/like_user_list/user_comment` | 点赞（`type=1`，只有昵称、无正文） |
| `LocalExtraInfo/with_user_list/user_comment` | `type=4`，与评论同归一类 |
| `user_comment/username` | 互动者 wxid——评论与点赞都读它；回复的 `ref_username` 也靠它在**同一条动态**里反查昵称 |
| `user_comment/content` | 评论正文（点赞没有；正文与下面两种附件**都没有**时渲染成 `[表情评论]` 占位——旧版 XML 没有附件列表） |
| `user_comment/emojilist/emojiinfo` | 评论表情：取 `md5`（明文 md5）与 `sns_emoji_data/url`（明文图地址，带 `filekey`）；`encrypt_url` / `aes_key` / `extern_url` 不取。有正文的评论也可能带表情 |
| `user_comment/imagelist/imageinfo` | 图片评论：`url` / `token` / `key` / `enc_idx` / `md5` 是**子元素**（正文 `<media>` 里是属性），取法同正文图片；`thumb_*` 不取 |
| `user_comment/create_time` | 互动时间（解析了，但当前无渲染消费点） |
| `user_comment/is_rich_text` | 是否富文本（同上，解析了但无消费点） |
| `SnsDataItem`（根） | 解析入口。⚠️ `<user_comment>` 挂在这个根下的 `LocalExtraInfo` 里，**不在** `TimelineObject` 内——取错根节点**不报错**，只会静默得 0 条互动 |

⚠️ **`<user_comment>` 在 `LocalExtraInfo` 下，不在 `TimelineObject` 内**：本机 2,450 条
互动全部落在 `comment_user_list`(1,289) / `like_user_list`(1,157) / `with_user_list`(4)，
`TimelineObject` 里一条都没有。解析时把根节点取错**不会报错**，只会静默得 0 条互动。

⚠️ **`ref_username` 是 wxid，不是昵称**（本机 183/183 条回复全是 `wxid_…`）。XML 里没有
回复方的昵称字段（`ref_*` 子元素只有 `ref_comment_id` / `ref_comment_64id` /
`ref_username`），所以 `moments._comments_of` 按 `username` 在**同一条动态**的
`<user_comment>` 里反查昵称（被回复者点过赞或评论过就查得到，本机 183/183 命中）；
查不到时 `ref_nickname` 为 `None`，渲染层据此省掉「回复 X」那段。

### 缓存窗口（产物必须如实标注的边界）

`createTime` 覆盖的只是微信**滚动缓存**的窗口，不是好友的完整历史：本机实测 1,923 条
覆盖 2013-02 ~ 2026-09，但密度极不均（2013–2023 多数月份仅 1–13 条，2026-01 单月 348 条）。
产物页首固定写明「微信本地只有一段缓存窗口，这不是完整历史」。

媒体**全部是远程的**：每个媒体项只有远程 URL，需联网下载并解密
（默认关闭，见 SECURITY.md §1「零网络例外」）。本机 `cache/*/Sns/Img/` 里的朋友圈缓存图
与聊天图同一把钥匙、可解，但**文件名与动态对不上**（与 `url@md5`、`thumb@md5`、
`media/id` 及 URL 的四种 md5 变体全部 0 命中），因此不参与导出。

## 7. 贴纸名字的数据源（emoticon.db）

贴纸**不进本地检索库的正文**（`content` 只是可读标识，见 §2、§5）。名字的来源有两个——
**逐条的**消息 XML 与**账号级的**本机 `emoticon/emoticon.db`（后者用得着时才读）：

```sql
-- kStoreEmoticonCaptionsTable：md5 → 中文名。**列名全部带尾下划线**（微信自己的命名）
SELECT md5_, caption_ FROM kStoreEmoticonCaptionsTable WHERE language_ = 'default';
```

- **优先级**：消息 XML 的 `desc` → XML 的 `emojiattr` → 本机这张表（按 md5 反查）
  → 回落短 ID `[贴纸#md5前8位]`。实测名称总覆盖率只有**约 9%**：根因是贴纸来自
  703 个不同表情包而本机只装了 5 个——微信只为**你主动添加**的包保留元数据。
  所以九成的贴纸只会显示短 ID，那是**如实呈现**，不是解析失败。
- `language_` 实测**全是 `'default'`**（925/925），与 XML 里 `desc` 的多语言结构
  （`zh_cn`）不是一回事，筛的时候按 `'default'` 精确筛。
- 与 `sns.db` 一样是**微信侧**的库（SQLCipher，同一套 `keys.py` 派生的 passphrase），
  不进 `~/.agent-wechat/`。它只用来取名字，**与贴纸文件解密无关**。
- **降级而非报错**：库缺失 / 结构漂移 / 解密失败一律返回空表，贴纸只是少个名字、
  回落短 ID，绝不因此中断导出。表结构实测另见 [schema-4.1.13.md](schema-4.1.13.md) §emoticon.db。

## 8. 面向 LLM 蒸馏的数据获取

导出后的每条消息已是结构化字段（会话/发送者/是否本人/时间/类型/正文）。
两种取用方式：

**MCP/CLI 即取即用**：`get_recent_messages`（近期上下文）、`search_history`
（按时间从新到旧召回；3 字及以上的查询带 snippet 高亮，1–2 字只有命中引用原文 / 转发记录时才有）。`shard`/`local_id` 是索引库里的上下文定位列；
MCP 返回短键 `msg_key`、去掉 `id`/`shard`/`local_id`（见 TOOLS.md「通用约定」与 §6）。

**批量转 JSONL**（按对话分块喂给 LLM）：

```python
import sqlite3, json, pathlib
db = pathlib.Path.home() / ".agent-wechat/index.db"   # sqlite URI 不展开 ~，须用绝对路径
con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
con.row_factory = sqlite3.Row
for chat, in con.execute("SELECT DISTINCT chat_id FROM messages"):
    rows = con.execute("""SELECT sender_id, is_self, ts, content FROM messages
                          WHERE chat_id=? AND msg_type=1 ORDER BY ts""", (chat,))
    # 此处依赖具体分块策略（按时间间隔切片等），见 USAGE.md §5 的最小脚本
```

> 📌 按对话窗口自动切片（如 30 分钟静默切段）的蒸馏导出格式为**规划中功能**，
> 当前需按上述方式自行组织。非文本消息在 `messages` 里以提示占位（系统 / 撤回消息是原文），媒体本体不入 `index.db`
> ——需要本体时走 `agent-wechat media export`（见 USAGE.md §7），产物在 `~/.agent-wechat/media/`；
> appmsg（引用/链接/文件/转账）的结构化正文在 `msg_parts`（见 §3），要读成可读时间线走
> `agent-wechat chat export`（见 USAGE.md §7）。

## 9. 备份与销毁

- 备份：拷贝 `index.db` **与 `exclusions.db`**，两个都连同各自的 `-wal`/`-shm`/`-journal`（两个库都是 WAL，最新的写入可能还在 `-wal` 里；回滚日志窗口或崩溃残留也可能带 `-journal`；
  或先确认没有进程开着库——最后一条连接关闭时会把 `-wal` 并回基库）；`~/.agent-wechat/` 会自动尝试排除出
  Time Machine（用 `status` 的「备份排除」一行确认）。**`exclusions.db` 不能漏**：它是不可重建的**文件**（`index.db` 里另有不可重建的人工记录，见 §15），只恢复 `index.db` 的话，
  被销毁的会话会在下次 `export --full` 时**整批复活**——索引里没有墓碑可拦，而文件系统上看
  不出任何异常
- 销毁：`agent-wechat purge --all --yes`（密钥缓存与全部索引一并清除；微信源数据不受影响）。默认 dry-run，手工 `rm -rf ~/.agent-wechat` 仍是等价后备。**销毁会永久删掉 `index.db` 里的人工记录**（§15）；预览与直接 `--yes` 都会列出种类与数量，销毁前用 `manual export` 备份（USAGE.md §7「manual」）

## 10. Schema 版本与迁移

本地库带一张版本表（Phase 01 起）：

```sql
CREATE TABLE IF NOT EXISTS schema_version (
    scope      TEXT PRIMARY KEY,   -- 'main' | 'vector' | 'exclusions'
    version    INTEGER NOT NULL,
    applied_at INTEGER NOT NULL
) WITHOUT ROWID;
```

- **三个 scope**：`main`（`index.db` 主表，当前 **14**）、`vector`（向量表，当前 **4**：v2 补了 ANN 变更日志 `vector_changes` 与 `vector_ann`，v3 把合并转发投进重嵌队列，v4 加长转发分段向量 `vec_chunks`）、
  `exclusions`（在 `exclusions.db` 里，SQL 写作 `exclusions.schema_version`，当前 **1**）。
- **ensure 与 migrate 分工**：`CREATE … IF NOT EXISTS` 在**写连接**上照跑（缺对象就补建的自愈）；
  迁移只处理 `IF NOT EXISTS` **表达不了**的变更（改触发器体、加列、重建表），每条只跑一次。
  `store.readonly_scope()` 内的只读入口（MCP 只读工具、工作台 GET、CLI 只读查询）跳过这两步，
  只拒绝版本过新的库；旧 schema 库需先跑一次 `export` / `sync` 升级。
  版本迁移：`main v2` 把 FTS 三条触发器重建为代码里的最新定义（EA-077 的旧体漂移）；
  `main v3`（Phase 02）建立历史回看游标与重嵌队列（`audit_cursor` / `pending_reembed`）
  并重建重嵌触发器；`main v4`（Phase 03）新增重嵌失败账本 `reembed_failures`；
  `main v5`（Phase 03）给队列加 `reason` 列（表重建）；`main v6`（Phase 04）新增同步终态表 `sync_state`；`main v7`（Phase 06）新增派生文本（`derived_text` / `derived_tombstone` / `derived_fts`）与事实记忆（`fact_claim` / `fact_evidence`）；`main v8` 给 `messages_fts` / `derived_fts` 开 FTS5 `secure-delete`（删除时连倒排索引里的 trigram 一起抹掉；SQLite < 3.42 时为空迁移，只记版本）；`main v9` 换掉重嵌触发器，会话名（`chat_id`）变化不再入队（向量文本与向量行都不含它，此前自愈一次就整会话重嵌）。`main v10` 给 `msg_key` 追加第五段 `create_time` 并就地改写各表的键、`watermark` 加 `anchor_ts` 列（识别微信删表重建，见 §4）；`main v11` 删掉 v10 改不了的回填缓存孤儿（见 §4）；`main v12` 给 `messages` 加 `source_gone_at` 列（源库删除的标记，老行为 NULL，见 §2）并建 `idx_msg_src`。`main v13` 新建引用原文 / 合并转发子消息的检索投影 `msg_aux_text` + `msg_aux_fts`（含触发器、`msg_parts` 删除连带、FTS5 `secure-delete`）与存量补建进度 `aux_backfill`——存量不在迁移里补，由之后的导出分批补（见 §3）。`main v14` 新建 1–2 字查询的短词索引 `msg_short_fts`（无内容表，单字 + 相邻双字，含三条触发器与 FTS5 `secure-delete`）与补建窗口 `short_backfill`——存量同样不在迁移里切词，由导出 / 同步开始时分批补（见 §3「短词索引」）。
- **整次升级 = 一笔事务**：`BEGIN IMMEDIATE; <本次全部待执行迁移的 DDL>; <逐条写版本行>;
  COMMIT`。任一句失败整次回滚（版本停在升级前），抛 `SchemaMigrationError`；下次连接重做。
  已是最新的库走只读快路径，**不拿写锁**；重复执行是 no-op（`applied_at` 都不变）。
- **不假设跨库原子**：`index.db` 与 `exclusions.db` 是两个文件、两个都是 WAL，跨文件 COMMIT
  不保证崩溃原子；两个 scope 各自版本化，一个成功一个失败时下次连接接着做。
- **版本过新**：库的版本高于程序已知最新版时**拒绝打开**（不写库），提示升级程序或恢复备份
  ——降级运行新库会把未知结构改坏。
- **备份**：`schema_version` 随 `index.db` 一起备份；`exclusions.db` 里那张随排除清单备份。
- **`purge --index`** 删掉整个 `index.db`，版本表随之消失；重跑 `export` 时按新库初始化。


## 11. 历史回看与重嵌队列（Phase 02）

**`audit_cursor`**——每个 `(账号, 分片, 会话)` 已经**回看**到哪：

```sql
CREATE TABLE IF NOT EXISTS audit_cursor (
    account         TEXT NOT NULL,
    shard           TEXT NOT NULL,
    chat_md5        TEXT NOT NULL,
    audited_local_id INTEGER NOT NULL DEFAULT 0,
    updated_at      INTEGER NOT NULL,
    PRIMARY KEY (account, shard, chat_md5)
) WITHOUT ROWID;
```

它与导出水位线 `watermark` **分表分键、互不推进**：水位线问「新消息扫到哪」，游标问
「旧消息回看到哪」。每轮导出在每个会话上回看 `store.audit_rows()`（默认 100，环境变量 `AGENT_WECHAT_AUDIT_ROWS` 可调，只收 1–10000 的整数，写错时增量导出 / 同步报错，`--full` 不读它）行，
`--full` 已把整段读完，不回看并把游标清零；游标
走到表尾绕回 0——`ceil(行数 / 100)` 轮覆盖整段历史。游标**只在数据提交之后**才落盘
（先游标后数据会丢历史；反过来最坏只是重看一遍，upsert 幂等）。`purge --chat` 按
`account` + `chat_md5` 一并删掉该会话的 `audit_cursor` 行。
回看读过的那段区间同时用来核对源库删除（`messages.source_gone_at`，见 §2）：区间是
`(游标, 本段最后一行]`，本段不足回看行数时不设上界。

**`pending_reembed`**——内容/发送者/类型被改写、等待重嵌的消息：

```sql
CREATE TABLE IF NOT EXISTS pending_reembed (
    msg_key    TEXT PRIMARY KEY,
    changed_at INTEGER NOT NULL,
    reason     TEXT NOT NULL DEFAULT 'content'    -- main v5 起
) WITHOUT ROWID;
```

由触发器 `msg_reembed_au` 维护（`AFTER UPDATE OF content, sender_name, msg_type`，
`WHEN old IS NOT new`；会话名 `chat_id` 自 `main v9` 起不在内）：
它与消息行、FTS 索引在**同一笔事务**里更新。**它是集合不是日志**：同一条改十次也只有
一行，消费时读 `messages` 的当前内容。

**`reembed_failures`**——消费失败的重试信息（Phase 03）：

```sql
CREATE TABLE IF NOT EXISTS reembed_failures (
    msg_key        TEXT PRIMARY KEY,
    attempts       INTEGER NOT NULL,
    last_error     TEXT,
    last_attempt_at INTEGER NOT NULL
) WITHOUT ROWID;
```

消费成功时与队列行一起删；失败只累计次数与最近原因，队列行留在原处等下一轮——取下一批时
失败过的排在没失败过的后面（次数少的在前），不会一直占着队首。

`reason` 除触发器写的 `content` / `msg_type` / `sender` 外还有三种（v9 之前的库里还可能留着 `chat_id`）：`prefix`（自己没变、
上一条的正文变了，上文前缀过时）、`reused`（向量构建扫过之后被删、`id` 又被新消息复用的行——
前向扫描不会再看见它）与 `aux`（引用原文或转发记录变了、上文前缀不受影响；第十轮早先版本投的 `quote` 是它的同义值，
存量照样识别）。消费时 `prefix` / `quote` / `aux` 都不再级联到后继（`vector._NO_CASCADE_REASONS`）；已在队列里的行不会被级联降级成
`prefix`。前向扫描**开始之后**才进队列的行，即使 `id` 落在本轮刚嵌过的区间里也照常重嵌
（扫描读到的可能是改动之前的正文）；扫描前已在队列里的行，只有扫描嵌入的正文与当前正文一致才算本轮已嵌过
（比正文而非秒级 `changed_at`，同一秒内的第二次改写也会重嵌）。
`prefix` 还有第三个来源：前向扫描遇到**乱序入库**的行（比本会话已见的消息更早、却后入库）时，它自己的上文
按时间回查（与重嵌同口径），并把它在时间上**已嵌入**的后继以 `prefix` 投进队列。
`purge --chat` 会在删除事务里连这两张表一起清（它们是工作清单，不是用户数据），计划与报告里各占一行（「重嵌队列」「重嵌失败记录」）。
`vector.build_index` 按批（每批 64 条）消费：手动构建消费到队列清空，`sync` 里限时 60 s（至少一批），`rebuild=True` 清空队列（指定账号时只清该账号的向量、水位线与队列行；指定的账号覆盖向量侧出现的全部账号时
按整库重建处理）。`vector_meta.embedded` 在按账号清除的同一事务里按实际行数重算；`skipped` 是自上次整库重建以来的
累计值，按账号重建时先扣掉该账号原先的估计跳过数，免得重扫时再算一遍。


## 12. 同步终态（Phase 04）

```sql
CREATE TABLE IF NOT EXISTS sync_state (
    account          TEXT PRIMARY KEY,
    last_started_at  INTEGER,
    last_finished_at INTEGER,
    last_status      TEXT,        -- ok|no_new|partial|vector_unavailable|key_missing|…（全部状态见 TROUBLESHOOTING.md §9）
    last_error       TEXT,
    stats_json       TEXT         -- 只含计数，不含正文/密钥/媒体路径
) WITHOUT ROWID;
```

由 `sync` 在终态写入（upsert）；账号判不出（`wechat_not_running`）、撞上另一个同步（`concurrent`）时不写。它记录的是**最近一次**同步，
不是历史；日志（`sync.log`，JSONL）才保留多条。读它的有 `doctor --account`（不带 `--account` 时不看这张表）、检索 0 命中时的
`index_state` 和工作台的诊断页。`purge --all` 会随整个数据目录一起清掉。
有消息分片读不了、被跳过时 `last_error` 点名是哪几个库、`stats_json` 带 `skipped_shards`（库的相对路径），日志那一行同样带
`skipped_shards`。中途失败的终态 `stats_json` 也有 `exported` / `skipped`（失败之前已经提交的那部分），那时已经知道读不了的库也照记；
一个库都没读成时不记（那不是跳过了几个，错误本身就是原因）。

**「上次没干完」只有一个判据**（`sync.is_incomplete`）：终态是 `partial` / `failed` / `key_missing` / `key_invalid` / `source_unavailable` /
`index_unavailable` / `disk_low` / `disk_error`，或者 `stats_json` 里有 `skipped_shards`（向量阶段也失败时状态记成 `vector_unavailable`，
跳过的库只留在这里）。
`doctor --account` 据此在 `problems` 里报「上次同步不完整」，0 命中时的 `index_state` 据此答 `incomplete`。下一次完整的同步之后消失；
一次成功、没有跳过任何库的**整账号**导出也会消除它：前一类终态整行删掉，后一类只去掉 `skipped_shards`（向量没建成仍是事实，状态保留）。


## 13. 派生文本（Phase 06）

OCR/ASR 结果只写 `derived_text`，**不覆盖 `messages.content`**：

- `derivation_id = f"{msg_key}|{kind}"`（确定性）；`kind ∈ {ocr, asr}`。
- 记录 `engine` / `engine_version` / `source`（本机媒体路径）/ `quality` / `created_at` / `edited_at`。
- `status`：`auto`（引擎产出）/ `edited`（用户改过）/ `deleted`（正文已清空）。
- `derived_tombstone(msg_key, kind, deleted_at)`：删除后重扫**不得复活**。它住在 `index.db` 里，随
  `purge --chat` / `purge --index` 一起销毁——撤销销毁并重新导出后，删过的派生文本会被重新识别出来。
- `purge --chat` 对原消息立碑后，派生列表、详情、编辑与检索立即排除该消息，兼容四段旧墓碑。
  编辑与删除在写事务内检查状态，防止并发编辑重新写回已删除的文字。
- `derived_fts`（trigram）由三条触发器跟随 `derived_text`，用于 `derived search` 和 `hybrid` 的第三路检索。

## 14. 事实记忆（Phase 06）

```sql
fact_claim(claim_id PK, account, chat_id, claim, status, conflicts_with, note,
           created_at, updated_at)
fact_evidence(claim_id, msg_key, role, created_at)   -- 至少一条
```

`status` 四态：`candidate`（Agent/用户提交，未经确认）/ `confirmed`（用户确认）/
`retracted`（撤回）/ `disputed`（有争议，`conflicts_with` 指向另一条 claim）。
**没有自动抽取**：新增恒为 `candidate`。`purge --chat` 删除同会话主张与证据；删除完成后，该账号下
**所有状态不是 `retracted`、且 `fact_evidence` 里已没有任何证据行的主张**（典型是证据在被销毁会话里的
其它会话主张）转 `retracted`（`note` 为空时写 `evidence_purged`，已有备注则保留）。当前限制：

- 新增时证据必须是本账号索引里存在、且没被 `purge` 排除的 `msg_key`，否则报错；
- 没有同账号、尚在索引且未立碑的原始消息作为证据时，主张不能 `confirm` / `dispute`（报错，只能保持 `retracted` 或删除）；
- `conflicts_with` 必须是**同账号**已有的另一条主张，不能指向自己。


> Phase 07 没有 schema 变更（当时为 main v7，当前最新为 v14）；工作台只读索引库，唯一写操作是派生文本删除。

## 15. 数据分类与重建能力（单一来源：`retention.py`）

`index.db` 不只有「导出就能重建的索引」。**分类的唯一来源是 `retention.CATALOG`**，`purge` 的预览与执行提示从它来。
`manual export` 的备份范围是另一张表 `retention.BACKUP_TABLES`，错误提示 `errors.INDEX_REPAIR_HINT` 是写死的一句话：
新增一类不可重建的数据时，这两处与本节要一起改。
`tests/test_retention.py` 钉住两件事：真实 schema 里每张表都在清单里分过类；备份表的列与真实 schema 逐列一致。

| 类别 | 内容（表 / 条件） | 重建能力 |
|---|---|---|
| **不可重建** | 事实主张 `fact_claim`（候选 / 已确认 / 争议 / 已撤回，含备注 `note`、`conflicts_with`） | 只在索引里；重导消息恢复不了 |
| | 事实证据 `fact_evidence` | 同上 |
| | 人工编辑过的 `derived_text`（`status='edited'`） | 重新识别只得到机器结果 |
| | 人工删除过的 `derived_text`（`status='deleted'`） | 只剩「用户删过」这个决定 |
| | `derived_tombstone` | 没了，重扫会让用户删过的识别结果复活 |
| **只能部分重建** | `messages` 中 `source_gone_at` 非空（微信里已删除、源库已无）及其连带的 `msg_parts` / 辅助文本 / 向量 | 重导读不到；只在索引里还有一份 |
| | 机器识别的 `derived_text`（`status='auto'`） | 可重算，但要 `media/` 里的原文件与本机引擎 |
| **可重建** | `messages` 及全文 / 短词索引（`messages_fts`、`msg_short_fts`、`short_backfill`）、`msg_parts` / `msg_extras` / `msg_aux_text`（含 `msg_aux_fts`、`aux_backfill`）/ `media_refs` | `export --full`、`appmsg rebuild`、`extras rebuild`、`media rebuild-refs` |
| | OCR / ASR 的检索索引 `derived_fts` | 由 `derived_text` 上的触发器维护；行数对不上时下一次导出重建 |
| | 向量与近似索引元数据（`vec_*`、`vector_*`、`pending_reembed`、`reembed_failures`） | `vector-build`（约 2.5–3 小时 / 68 万向量） |
| | 水位线 / 回看游标 / 同步终态 / 名册 / 批量灌库标记 / 版本表（`watermark`、`audit_cursor`、`sync_state`、`display_names`、`roster_meta`、`fts_bulk_pending`、`schema_version`） | 下一次导出 / 同步自动重建 |
| 另一个文件 | `exclusions.db`（被销毁会话的墓碑） | **不可重建**；`purge --index` 不动，`purge --all` 会删 |

**三种行为**（预览里印一次，`retention.BEHAVIORS`）：索引修复（`export` / `sync`，不丢）、索引重建（
`export --full` / `vector-build --rebuild` / `appmsg rebuild` / `extras rebuild` / `media rebuild-refs`，人工记录原样保留）、
数据销毁（`purge --index` / `--all`，人工记录永久丢失）。

**读不出来 ≠ 没有**：盘点（`retention.inventory`，只读 `mode=ro`）里，文件不在 = 没有记录可丢；表 / 列不在 = 该项 0；
任何读取失败 = 该项「未知」（`None`），单项失败不连累别的项，整库读不出时全部未知并带原因。

**备份文件格式**（`manual export`，`format: agent-wechat-manual-data`，`version: 1`）：
`{format, version, created_at, schema_version, counts, sha256, tables}`，`tables` 含 `fact_claim`、`fact_evidence`、
`derived_text`（只含 `edited` / `deleted`）、`derived_tombstone` 四张表的全部列；`sha256` 对
`{format, version, tables}` 的规范化 JSON（键排序、无空白、UTF-8）计算。校验按列类型认值（与表的列亲和性一致：
TEXT 列只能是字符串，INTEGER 列只能是 64 位整数，`derived_text.quality`（REAL）可为整数或有限的浮点；布尔、嵌套值一律拒绝），
`counts` 只认这四张表且值为整数。顶层 `created_at` 只用来给人看，转不成日期时按「未知」。

**旧备份里的 4 段键**（schema v10 之前导出的）在写入前换成库里的 5 段键（`derived_text.derivation_id` 里内嵌的那份一起换）；
会话销毁过的不换，按下面的判据处理。索引里找不到对应消息、对应不止一条、或对应的那条比记录还新
（会话表重建过，是同编号的另一条消息）时原样写入，另记一个数。

**恢复时的「已销毁」判据**（`retention._Destroyed`，唯一实现）：键本身有墓碑（含 4 段旧墓碑），或该会话有墓碑且
键的 create_time（第 5 段）≤ 该会话墓碑 `excluded_at` 的最大值；会话有墓碑而键是 4 段旧键（没有时间）时按已销毁处理；主张按
`created_at` 与同一时刻比。销毁之后新建的数据不受影响。证据的 `claim_id` 须在备份或索引中存在，否则不写。

**是否把人工状态拆成独立数据库**：评估后**本轮不拆**——理由与风险见 `docs/audit/quality-01a-data-retention.md`。
