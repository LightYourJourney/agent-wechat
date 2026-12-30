# ARCHITECTURE — 架构设计文档

> 本文档面向开发者：模块划分、数据流、关键设计决策与取舍、扩展性设计。
> 表结构细节见 [DATA_MODEL.md](DATA_MODEL.md)，微信库结构实测见
> [schema-4.1.13.md](schema-4.1.13.md)。

## 1. 总体原则

**一次性特权引导 → 之后完全无特权。**

获取密钥（bootstrap）是唯一需要 sudo 的环节，产出 passphrase 缓存；此后 MCP Server
常驻、全量导出、检索全部是普通用户权限下的**纯文件读取 + 本地计算**。这既满足最小
权限原则，也让 MCP Server 可以安全常驻。

另一条硬约束：**只读微信数据**。代码中不存在任何对微信容器目录的写路径；
默认一切产物落在 `~/.agent-wechat/`（0700）；五个 `--out` 例外见 SECURITY.md §1 与 §6。

## 2. 模块划分

```
src/agent_wechat/
├── private.py      私有产物：数据目录产物的唯一清单（`HOME_ENTRIES` / `home_path`）与账号目录解析 + 容器/位置写闸门 + 私有文件族/目录树加固（0600/0700）+ 原子写 + 文件锁（`file_lock`）（安全/策略拒绝抛 `PrivateArtifactRefused`）
├── artifacts.py    导出产物的账号级定位规则（`{out}/acct-<哈希>/{chat_md5}/…`，**唯一来源**，ADR-0004）；旧布局只识别、提示，不读不改不删
├── account.py      登录态检测：pgrep -x -u <当前用户> WeChat（全部主进程）+ lsof -n -P 判定当前账号
├── keys.py         passphrase 缓存、PBKDF2 派生、page1 HMAC 自验证
├── bootstrap.py    lldb 断点捕获 passphrase（唯一 sudo 环节）
├── decrypt.py      db+wal+shm 三元组快照 → 进程内 SQLCipher 只读连接（`open_db`；CLI 导出为回退）
├── errors.py       统一错误契约：core 只抛项目异常，适配层翻译成各自介质
├── messages.py     messages 行契约：列清单、行构造器、三条哨兵编解码（`md5:` 退化会话 id、
│                   `[appmsg: 标题]` 提示、`[贴纸:名称]` / `[贴纸#短ID]` 显示串）、类型词汇表
├── appmsg.py       appmsg 原始载荷：三步规范化 + 危险载荷守卫 + 解析（纯函数，不碰 IO）
├── roster.py       显示名规则：ext_buffer 的 protobuf 解析 + 群昵称/备注/昵称优先级（纯逻辑，不碰 IO）
├── schema.py       微信库结构声明：能力 × 必需表/列 + 探测（纯数据，不碰 IO）
├── reader.py       消息读取：表发现、内容解码、流式产出（按语义**解码消息内容**的唯一模块——`inspect` 也会读库，但它只 dump 结构与样例行；结构与探测声明在 schema.py）
├── shard_hints.py  翻页提示：某个分片里某个会话没有早于 X 的消息，往前翻页时不必再解密那一片（跨进程的小缓存；`purge --chat` 剔掉该会话的条目）
├── media.py        媒体导出：图片 dat 解密（密钥纯磁盘推导 + 样本验证）、语音 SILK→WAV、视频定位、**贴纸 CDN 取件（本项目唯一为贴纸联网的路径，默认关）**（唯一接触媒体容器与媒体密钥的模块；reader import 它抽 `media_refs`、并借 `extract_sticker_ref` 解析贴纸 XML 的**三个安全字段**，不反向**顶层** import；唯一的反向是 `media` 在贴纸回源一处**函数内惰性** import `reader` 现取原始 XML——为避开模块级环，见 `media.py` 模块头）
├── moments.py      朋友圈解析：sns.db 的 `TimelineObject` XML → 结构化动态（纯读取，不联网）
├── sns_media.py    朋友圈远程媒体：URL 构造 → 下载 → WX-ISAAC64 解密，及导出时正文媒体与评论表情 / 图片的取件落盘（朋友圈远程媒体：HTTPS、默认关；本项目三条零网络例外之一，均为入站下载、不上传任何内容——另两条是 `media.py` 的贴纸 CDN 取件（明文 HTTP）与首次建索引时的模型下载，见 SECURITY.md §1。隔离带）
├── moments_html.py 朋友圈渲染：单文件自包含 HTML 时间线（纯函数，不写文件、不联网）
├── chat_text.py    两个会话模板共享的措辞与纯函数（时间格式化 / 相对路径 / 媒体状态与降级文案）
├── chatview.py     会话时间线：`ChatView` 组装 + `write`（唯一决定产物布局的地方）
├── chat_html.py    会话时间线的 HTML 模板（纯函数，单文件自包含，不写文件、不联网）
├── chat_md.py      会话时间线的 Markdown 模板（纯函数；固有损失与**已收口的转义**见 USAGE.md §7）
├── chat_index.py   会话索引页的 HTML 模板（纯函数；枚举产物与查库在用例层）
├── export.py       导出管道：流式批处理 + 水位线续跑（任务登记归 usecases 层）
├── msgextra.py     位置（48）/ 名片（42）载荷的解析（与 appmsg 同一套规范化与守卫）
├── store.py        本地检索库：DDL、幂等 upsert、水位线、FTS 触发器
├── migrations.py   版本化 schema 迁移：版本表、按 scope 顺序执行、未来版本拒绝、失败回滚
│                   （只认 scope 与版本，不认识任何业务表——DDL 仍归各 owner）
├── search.py       检索路由：trigram FTS / 短词索引（1-2 字）/ LIKE 兜底
├── vector.py       向量索引与语义检索（唯一接触 fastembed、sqlite-vec 与 usearch 近似索引的隔离带；fastembed 与 usearch 是可选安装项 [semantic]）
├── tasks.py        长任务注册表：后台线程 + 进度落盘 + 中断回收（不认识任何具体任务）
├── usecases/       用例层（包）：两个入口共享的入口策略（参数归一化、账号/会话解析、结果形状）
│   ├── _core.py    共享底座：limit 归一化、结果类型、ChatContext、降级收集
│   ├── chat.py     账号状态 / 联系人 / 时间线 / 导出 / 会话导出与总目录页
│   ├── media.py    媒体导出、按消息查媒体状态、appmsg 部件解码
│   ├── memory.py   按会话销毁目标、回填（媒体引用 / 部件 / 位置名片）
│   ├── retrieve.py 检索、上下文、向量构建与长任务
│   ├── foreground.py 前台写盘编排：CLI export / vector-build 的登记 + 执行、无索引时的 purge --chat
│   └── moments.py  朋友圈导出
├── purge.py        数据销毁：清单 → 计划 → 执行 → 核查（只做 CLI，不进 MCP）
├── destroy.py      带闸门的目录销毁：删之前找出「删不干净」的条目（逃出去的链接、还有第二个名字的文件、读不了的子目录），
│                   不跟随链接地删，删完看名字还在不在。只认文件系统，`purge` 的两条路径共用
├── strictfs.py     对路径的提问（在不在、是不是目录 / 链接、解析到哪）：判不出来就抛，答案不随 Python 版本变。闸门只从这里问
├── retention.py    `index.db` 数据分类与重建能力（单一来源）、销毁前的人工记录盘点、
│                   人工数据的导出 / 校验 / 恢复（`manual`，CLI）
├── chat_copies.py  会话副本登记表：一个会话在 `index.db` 的哪些表里有行、按哪一列认它（计数、删除、核查、立碑、名字修补共用）
├── exclusions.py   被销毁会话的排除清单（`exclusions.db`：消息墓碑与每个会话的销毁时刻；**不可重建的独立文件**，
│                   由 `store.connect()` ATTACH 进来，写入端的拦截判据与写入同事务，ADR-0008）
├── webui.py       本地只读工作台（Phase 07）：stdlib HTTP + loopback/Host/访问令牌头/CSP；
│                   无文件服务、无访问日志、无遥测；只调用 core/usecases
├── derived.py     本地 OCR/ASR 派生文本与事实记忆（Phase 06）：只调用本机引擎、
│                   只处理已导出媒体；派生文本按 msg_key 关联、删除留墓碑
├── scope.py        读取范围（`AGENT_WECHAT_DENY`）：一个值，没传就按环境变量限制（ADR-0007）
├── readable.py     「可读消息」（`messages` 表）的 WHERE 只在这里拼：账号、会话（真名与退化 id）、时间窗、读取范围、消息墓碑，
│                   以及旁表（引用原文、识别文字、媒体引用…）取内容时「撤回了的不给」
├── retrieval.py   统一检索与两阶段披露（Phase 05）：keyword/semantic/RRF 融合、
│                   时间窗、片段预算与遮盖；全文由 context 二次读取
├── retrieval_modes.py 检索模式常量（`MODES`；轻量模块，避免 CLI 冷启动拉起重依赖）
├── sync.py        同步编排与只读诊断（Phase 04）：环境检查→导出→向量脏队列→健康快照；
│                   全局非阻塞锁；launchd plist 只生成不加载
├── mcp_budget.py   MCP 响应篇幅预算与传输形态（估算、fit_budget / fit_axes 权重裁剪、形态助手）
├── mcp_server.py   MCP 薄适配层（15 工具，只做参数编组与渲染）
└── cli.py          命令行入口（只做参数编组与渲染）
```

分层规则：**核心层不 import MCP SDK**；`mcp_server.py` 与 `cli.py` 是同一批核心函数
的两个入口，保证 Agent 与 CLI 行为一致、测试无需起 MCP。

入口策略只实现一次、放在 `usecases/`（包级重导出，外部仍写 `usecases.xxx`；原包级查名点改经定义模块属性，没有 `pkg_*` 查名 seam，见 ADR-0003）：每个工具一个用例函数，独占 limit 归一化
（下界一律 1，上界按 TOOLS.md 文档化的区间）、contact → chat_id 解析（歧义返回
`NeedConfirm` 候选、未命中抛 `ContactNotFound`）与结果形状；入口只负责参数编组与
渲染（MCP 翻成 `{"error"}/{"need_confirm"}` 信封，CLI 翻成 stdout/stderr + 退出码）。

## 3. 数据流

### 3.1 登录态检测（无侵入）

```
pgrep -x -u <uid> WeChat → 全部主进程 PID（uid：root 下取 SUDO_UID，否则当前用户）
lsof -n -P -p <PID,…> → 过滤 xwechat_files/<微信号>_<hex4> 目录 → 唯一命中 = 当前登录账号
```

未唯一命中（几个微信各登录一个账号 / 启动瞬间）时返回"不确定"而不是猜；开着几个微信、只有一个登录着时就是它。

### 3.2 密钥引导（一次性）

```
codesign 重签名微信（去 Hardened Runtime）
  → lldb attach，断点 CCKeyDerivationPBKDF（条件 passwordLen==32）
  → 用户在微信内重新登录触发派生 → 读寄存器得 32B passphrase
  → PBKDF2 派生各库密钥 → page1 HMAC-SHA512 校验（通过才落缓存）
  → ~/.agent-wechat/passphrase.json（0600，按账号分键）
```

为什么走这条路：微信 **4.1+ 不再在内存缓存 raw key**（只保留登录时算一次的
32 字节 passphrase），旧工具的内存模式扫描全部失效；而 macOS 微信的派生调用走
苹果公开系统符号 `CCKeyDerivationPBKDF`——断它不需要逆向微信二进制，是公开资料中
跨版本最稳的路线。我们曾系统排查过磁盘路线（`key_info.db` 明文库内 56 个被包裹的
blob，66,752 次 raw-key + 1,402 次 passphrase 候选全部未通过 HMAC 验证），确认
纯文件解析不可行，相关探索与探针留档于 `spike/`（`phase01/` 的 Rust/PyO3 原生解码对照基准，
带 README；`phase03/` 的验收探测；`probe_keyinfo.py` / `probe_snapshot_race.py` 等）。

### 3.3 近期读取（在线路径，亚秒级）

```
reader.recent(chat_id, limit)
  → md5(chat_id) 定位 Msg_<md5> 表
  → 分片按时间分区：从最新分片起，快照→进程内打开加密快照→按 create_time 倒取 N 条（次键 local_id），够数即停
    （只解密查询触及的页：237 MB 分片取 20 条约 12 ms，见 §3.10）
  → 解码（zstd / 类型掩码 / 群前缀）→ 时间正序返回
    （群文本的 `<发送者>:\n` 前缀只在发送者不是自己、且前缀等于 Name2Id 解出的发送者时剥，
     解不出发送者时才按前缀认；
     单条 zstd 坏帧以 `[解压失败]` 占位并记 `message_content` 降级，不让整页失败；
     带不带 before_ts 都按 create_time 取，首页也一样，编号与时间不一致时不漏）
```

### 3.4 全量导出（离线路径，长任务）

```
export.run_export
  → 逐分片：快照（db+wal+shm）→ 进程内 SQLCipher 打开（**一次**；明文不落盘）
  → 逐表（Msg_<md5>）两段读：
      ⓪ 锚点：源表 local_id = 水位线那行不在或 create_time 对不上 → 表被重建过，水位线归零重扫
         （那行不在、表尾已越过水位线、抽查一条更早的已索引行仍对得上 → 只是最新一条被删：标删除、不重扫）
      ① 前向：local_id > 导出水位线 → 新消息
      ② 回看：local_id > audit_cursor 的一小段旧行（默认 100 行/会话/轮）
  → 开始前：三张全文索引与各自正文表的行数对不上（库损坏后抢救、丢表）就按正文表重建（store.repair_text_indexes；
     对得上时只花几次计数）；v13 之前的 msg_parts 分批补辅助检索文本（export.backfill_aux；每页一个短写事务，补完即止）；
     v14 之前的消息分批切进短词索引（export.backfill_short；同样每页一个短写事务，补完后每轮只核一次账）
  → fetchmany(batch) 分批解码 → 批量幂等 upsert + 水位线推进（同一事务）
     同一事务里还写：media_refs（图片/视频/贴纸）与 msg_parts（appmsg 49：完整 XML 经 appmsg.to_part，
     与 `appmsg rebuild` 同一份产出）+ 它的检索投影 msg_aux_text（引用原文 / 转发子消息正文）
     首次导出（消息表为空）：先拆 3 条 FTS 触发器并落中断标记（同一事务），灌完一次 rebuild、
     恢复触发器、清标记（store.fts_bulk）。写路径的 store.connect() DDL 不含 FTS 触发器，最后由
     _ensure_fts_triggers 在写锁下判标记：灌库进行中不建；灌库已不在进行（进程被杀——含 pid
     已被一个晚于标记启动的进程复用——或本进程收口失败）当场补建；没有标记就照常补建缺的触发器。
     只读连接不跑这段修复（中断标记只通过降级说明提示重跑导出）。进行中的关键词检索改走 LIKE
     短词索引的 3 条触发器不拆：补建窗口开成 (0, ∞) 让它们停手，收口时封顶到 max(id)，导出收尾当场分批切词
  → 数据提交之后才推进 audit_cursor（回看游标；绕圈覆盖整段历史）
  → ①② 读完整的区间内，索引有、源表回查不到的行标 source_gone_at（标记不删；分片读完才落库，
     判据见 §7「源库删除：标记，不删」）；写入时源里读到的行清掉这个标记
  → 快照删除；进度写 tasks.json（进程重启后从该文件载入，遗留的 running 记为 failed）；
  中断后重跑自动续传
  → 交回一份 `ExportResult`：新插入 / 被排除清单挡下 / 处理过的行数、被跳过的消息库、撞上的漂移。计数边提交边写，
     中途抛错时调用方手里那一份仍是「已提交的部分」；MCP、CLI 与 sync 读的都是它
```

### 3.5 检索（本地索引）

```
search.search(query)
  → 正文：≥3 字符 FTS5 trigram MATCH（短语子串，snippet 高亮）；1-2 字符走短词索引 msg_short_fts
    （schema v14：单字 + 相邻双字的 UTF-8 十六进制词元，命中集合与 LIKE '%q%' 逐条相同；mode=short）——
    按命中量挑执行方式：少（<2000）由索引驱动回表；中由 (account, ts) 索引从新到旧扫、索引命中做 IN 集合；
    极多（≥2 万）直接从新到旧逐行 LIKE、凑够 limit 即停（答案相同，更便宜）。补建没完成 / 失同步 /
    结构不完整时退回 LIKE '%q%'（mode=like，degraded 里说明原因与进度）；≥3 字的 FTS 索引失同步（索引空而消息表非空）
    同样退回逐行折叠扫描（命中与 trigram 逐条一致），不返回空集
  → 辅助文本（schema v13）：msg_aux_fts（引用原文 / 合并转发子消息，同 trigram；1-2 字直接 LIKE——表小，
    先扫它再按 msg_key 回表），
    与正文同一组 WHERE（账号 / 会话 / 时间窗 / DENY / 墓碑）
  → 按 msg_key 去重（正文命中优先）、按时间从新到旧取前 limit；只在辅助文本命中的带 matched_in
```

### 3.6 语义检索（本地嵌入，手动触发）

```
vector.build_index(accounts, rebuild)       # 长任务，读的是已导出的本地 messages 表
  → 先拿数据目录下 vector_build.lock 的非阻塞 flock（MCP / CLI / sync 三个入口互斥；拿不到即抛 VectorBusy）
  → 按账号水位线（vector_watermark.last_rowid）续扫 messages
  → 逐条构造嵌入文本：`[日期 发送者] 上文: <上一条入索引消息的前 30 字>… | 正文`（确定性前缀）；
    回复消息的正文前拼 `回复「<引用原文前 60 字>」：`（LEFT JOIN msg_aux_text 的 quote；
    合成的类型占位 `[image]` / `[链接]`… 不进，纯占位整段不拼，带标题的只留标题——`appmsg.strip_placeholder`）；
    合并转发在标题后接 `转发内容「<子消息前 200 字>」`（同一个 LEFT JOIN 的 forwarded）
  → 长合并转发（子消息拼起来超过 200 字）另按子消息边界切成每段 ≤ 400 字的分段文档（`vector.doc_texts`），
    与主文档同批嵌入（vector scope v4）
  → fastembed（ONNX，CPU）批量嵌入 → vec0 虚表 vec_messages（cosine，512 维；`msg_rowid = messages.id`）；
    分段进另一张 vec0 表 vec_chunks（自己的 `chunk_rowid` ∈ [2^62, 2^63)，`msg_rowid` 列指回消息）
  → 每 COMMIT_ROWS 行提交（数据+水位线同事务）；rebuild 时先 DROP 再重建（指定账号时只删该账号的行；覆盖全部账号时照样 DROP）
  → 每处写 vec_messages / vec_chunks 都在同一事务里经 `store.record_vector_changes`：记变更日志 vector_changes
    （增 / 删了哪些键：主向量的 msg_rowid、分段的 chunk_rowid）、换 vector_state.token、调 vector_state.vectors
    （vector scope v2；静态测试守着）。重嵌 / 删除一条消息时它的主向量与全部分段一起换 / 删
  → 乱序入库的行（比本会话已见消息更早）按时间回查上文，并把时间上已嵌入的后继投进脏队列
  → 前向扫描之后消费 `pending_reembed` 脏队列（Phase 03）：每条只重嵌改动的那条，
    外加因「上文前缀」依赖而过时的**后继**；向量写与队列删同一事务，失败记账重试（失败过的排到队尾）；
    嵌入失败也照样走完下面的核对与近似索引刷新，再把错误报出去；
    手动构建清空队列，sync 按 `DIRTY_SYNC_BUDGET_S`（60 s）限时、至少消费一批

  → 构建末尾（同一把构建锁内）核对各账号向量数（含分段；各账号之和 = 两张向量表的总行数就信维护值，否则整表 GROUP BY 重数），
    再刷新本轮账号的近似索引（每账号「主文件 + 小增量 + 墓碑」）：低于 5 万删掉不建（不再先建后扔）；
    装了 usearch、文件完好、gen / seq 与 vector_ann 登记的一致时，在一个读快照里读 token、日志位置、
    「主文件写成之后变过的全部 rowid」（旧墓碑 ∪ 新日志，去重）与它们的当前向量，然后：
      · 变过的 ≤ 主文件条数的 5%（`ANN_DELTA_MAX_FRACTION`）且主文件是今天合并的：**只写增量**——主文件以 mmap
        打开（只用来数墓碑里有几条在它里面，核对 主文件 − 墓碑 + 增量 = vectors），按当前向量从头建一份小的
        int8 HNSW 写成 `<md5>.delta.usearch`，元数据记墓碑与 base_gen；主文件一个字节都不动。内存只是增量
      · 超过 5%，或今天第一次构建（主文件不是今天合并的）且有增量：**合并**——主文件整份读进内存（只这一次），
        remove 墓碑行、add 当前向量，再把空出来的槽位全部写成零向量并删掉（usearch 的 remove 只打删除标记、
        字节原样留在文件里；补零后核实「槽位总数没变且一个空闲槽位不剩」，核实不了改整份重建），条数须等于
        vectors，写回主文件、删掉增量
      · 超过两成（`ANN_INCREMENTAL_MAX_FRACTION`），或底子不能用（缺失 / 作废 / 校验不符 / 条数不对 / gen 对不上）：
        在一个读快照里读全部向量，整份建 int8 HNSW（M=16）
    临时文件落盘、算 sha256 后改名（主文件：撤元数据 → 删增量 → 换文件 → 放元数据；增量：撤增量元数据 → 换 →
    放），元数据记 token / sha256 / 条数 / gen / seq；写锁下核对 token 未变（变了 = purge 插进来，删掉文件）
    再登记 vector_ann 并裁掉已并入的日志。开头清掉死 pid 留下的临时文件。失败只是没有 ANN（原因脱敏记进
    vector_ann.error，查询与 vector-status 显示），不影响构建结果

vector.semantic_search(query, chat_id, limit, account, offset, max_distance)
  → 模型一致性检查（存在异模型 meta 行 → 报错，要求 rebuild）；offset+limit ≤ 4096、max_distance ∈ [0, 2]
    （不传 = 默认上限 0.45；候选全在上限之外 → 空结果 + hint）
  → query 侧加 BGE s2p 指令 → 候选：
      限定会话，或账号向量 < 5 万：sqlite-vec 精确 KNN（acct_chat partition key 约束；拒读会话只在全局时管，
        本账号里确有的不超过 8 个就下推 `!=`，多了取回后过滤——约束一多 sqlite-vec 0.1.9 会报错）
      不限会话且 ≥ 5 万：首次载入时核对主文件与增量的 sha256（每进程每份文件一次）与条数 → 主文件（mmap）
        与增量各取 k×2 个 rowid、丢掉主文件里的墓碑行（ef=256；k 从 30 起翻倍，与 offset / limit 无关）
        → 按主键逐条 `vec_distance_cosine` 回表精确重算距离
        （`IN (...)` 在 vec0 上是整表扫描；点查结果跨轮缓存）、按账号与拒读会话过滤、按距离排序
        → 只给距离不超过「各个还没取尽的来源这一轮取到的最远距离里最小的那个」的，更远的留到下一轮：增量很小，
          它取到的最远一个几乎总是很远，混着看会以为主文件也已经看到那么远、把没取到的近处命中丢掉
        （ANN 缺失 / 过期 / 校验不符 / 读不了 → 精确 KNN + degraded 说明）
  → 本轮**新出现**的候选按 msg_rowid 回查 messages 取正文，剔墓碑、时间窗、超过 max_distance 的，接在已有结果
    之后（前面的位置不动 ⇒ 翻页一致；精确 KNN 与第 k 名等距的几条留到下一轮整批进）
  → 不够一页且候选取满了：k 翻倍补取，直到够了 / 取尽 / 4096 / 补取用满 0.5 s；后两种仍不够 → candidates_capped
  → 截断到 offset..offset+limit，返回 distance（cosine）
```

嵌入文本里的「上文」前缀解决短消息语义（「好的」「在吗」）；增量续跑时会自动回查水位线前
同会话最近一条可嵌入消息（不设条数上限），无需为此全量 `rebuild`（见 §7）。

### 3.7 媒体导出（图片 / 语音 / 视频）

```
media.export_media(account, chat_ids, kinds, months, con)
  → 图片：kvcomm 文件名取 code + md5(code+裸wxid) + 样本 dat 尾部统计 xorKey → 样本 dat 验证
      → 解密 dat（V2 = AES-128-ECB 段 + XOR 尾）→ 明文图片落 media/<账号目录>/<会话md5>/image/<月份>/（路径规则唯一来源 `artifacts.py`，ADR-0004）
  → 语音：media_*.db 快照解密（HOME/tmp，用后即焚）→ VoiceInfo.voice_data（明文 SILK）
      → pilk 解 SILK（每次导出一个隔离子进程，带超时）→ 自封 44B 头的 24kHz 单声道 WAV
  → 视频：查 media_refs 取该会话的 file_key → 定位 msg/video/{月份}/ 下的明文 mp4
      （本体不在则回退缩略图 {file_key}_thumb.jpg）→ 复制
  → 产物一律落 ~/.agent-wechat/media/（0700、文件 0600）；微信目录始终只读
```

媒体密钥的推导不需要任何特权：`code` 来自 kvcomm 目录的文件名、`xorKey` 由样本 dat 尾部
统计得出，推导结果**必须**用样本 dat 解密验证——验证不过只是图片能力级降级，语音/视频不受影响。
「消息 → 文件名」映射（`media_refs`）由导出管道与消息同事务顺带写入，存量历史用
`media rebuild-refs` 全量回填（见 DATA_MODEL.md §3）。该表既供「按消息定位媒体」
（`media locate` / `get_message_media`）读，也供**视频导出的会话归属**读——视频树
`msg/video/{月份}/` 没有会话维度，多会话归属只能经此表成立；图片与语音的导出仍按磁盘
目录（attach 树 / `media_*.db`）枚举定位。

### 3.8 朋友圈读取与导出（离线默认，联网需显式开启）

```
moments.iter_posts(account, report=…)       # 复用 passphrase 解密 sns/sns.db（只读）
  → SnsTimeLine.content 的 TimelineObject XML → SnsPost（正文/媒体引用/评论/点赞）
  → 按 chat_filter（作者）与 months（本地月份）过滤，产出**最新在前**（createTime 降序）
       ↓ with_media=False（默认，零网络）
  → 未下载的媒体以占位说明标注：图片 / 视频标「远程，未下载」，`kind=other` 标「外部链接媒体」
    （纯本地探测 `out_dir` 里上次导出已下载的产物并引用，计 `media_downloaded`；探不到的才标占位）
       ↓ with_media=True（本次新增的联网例外）
  → sns_media.build_url → 直连（不走代理）微信 CDN 白名单（后缀 `*.qpic.cn` / `*.video.qq.com`
     + 精确主机 `wxapp.tc.qq.com`）→ WX-ISAAC64 解密
  → 正文媒体（含视频封面）：sns_media.resolve_post_media（探测上次产物 → 取件 → 魔数 / 完整性 → 落盘）
  → 评论表情 / 图片：sns_media.resolve_comment_media（表情走贴纸 CDN 的 media.fetch_cdn_bytes）
  → moments_html.render → 单文件 HTML 落 $AGENT_WECHAT_HOME/moments/<账号目录>/index.html（`--out` 可改；路径规则唯一来源 `artifacts.py`，ADR-0004）
```

产物页首固定标注「微信本地只有一段缓存窗口，这不是完整历史」——`createTime` 覆盖的只是
微信滚动缓存的窗口。单条媒体失败只计入**计数行**（解密后不是已知图片格式的那一类另进
降级区），不中断整次导出；单条动态解析失败同理（计入 `failed`），因为「XML 一条都读不懂」
与「这个账号没有朋友圈」必须分得开。

### 3.9 索引库 schema 升级（Phase 01）

`store.connect()` / `vector.connect()` 在**写路径连接**（不在 `store.readonly_scope()` 内）上分两步：
先跑整套 `CREATE … IF NOT EXISTS`（缺对象就补建的自愈），再按 scope 跑版本化迁移——后者只处理
`IF NOT EXISTS` **表达不了**的变更（改触发器体、加列、重建表），每条只执行一次。
只读入口（MCP 只读工具、工作台 GET、CLI 只读查询）在 `readonly_scope()` 里打开：跳过 ensure 自愈与迁移，
只校验版本不过新，旧 schema 库需先跑一次 `export` / `sync` 升级（撞上缺表缺列时报错就这么说，不把人引去 `purge --index`）。

打开索引**按用途选入口**，要不要建库、迁移、怎么翻译错误由入口决定，调用方不自己拼：

| 用途 | 入口 | 行为 |
|---|---|---|
| 查询 | `store.reading()` | 只读作用域里的 `open()`：不建库、不迁移（仍可写名册缓存）；块内的裸 `sqlite3.Error` / `OSError` 翻成「本地检索库不可用：…」 |
| 写入（导出、同步、派生与记忆写入、`manual import`、三条回填、带视频 / 贴纸的 `media export`、`purge --chat`）与 `chat export` | `store.open()` | 建库、自愈、迁移；成功提交、异常回滚。块内的裸错误由写入方翻译：默认与读取同一句，派生与记忆的写入、`appmsg` 回填另起开头（`store.index_unavailable(exc, what=…)`） |
| 诊断（`status` / `doctor` / `index_state` / `vector-status`）与几处旁路（只导图片的 `media export`、向量构建的账号预检、片段遮盖读名册） | `store.open_readonly()` | SQLite 只读打开，不 ATTACH 排除清单；块内的错误原样给调用方，好分清「忙」与「坏」 |
| 语义检索 | `store.connect()`（经 `vector`，函数整体在只读作用域里） | 要往连接里装 sqlite-vec，装不上会关掉这条连接，所以不借用共用连接 |

「索引还不存在」这一句由 `store.require_index()` 说（只看文件在不在，不打开）；六个读索引的查询里它排在账号、联系人的错误之前
（`chat export` 先解析账号与联系人）。
`store.shared_connection()` 期间按「库路径 + 是否只读作用域」共用连接，只读的那条不会被当成迁移过的可写连接用。

**库文件只经 SQLite 打开。** 可写连接末尾要把文件族收紧到 0600，`private.harden_file_family` 只按路径 `lstat` / `chmod`：
POSIX 记录锁按进程计，本进程 `open` 再 `close` 一次库文件，SQLite 在它上面的锁就全没了，别的进程关库时会把正在用的 `-wal` 删掉。
`tests/test_index_locks.py` 从另一个进程验锁还在，并把日常流程走一遍看有没有谁直接打开库文件。

版本表 `schema_version(scope, version, applied_at)`，scope = `main` / `vector` /
`exclusions`。整次升级 = 一笔 `BEGIN IMMEDIATE … COMMIT`（DDL 与版本行同事务）：失败整次
回滚、版本停在升级前、下次连接重做；已是最新时只读版本行、不拿写锁；库的版本**高于**
程序已知最新版时在 ensure 之前拒绝（一个对象都不写）。

**向量单独一个 scope**：`vec_messages` / `vec_chunks` 依赖 sqlite-vec 扩展，没装扩展的机器上 `main` /
`exclusions` 必须照常、基础检索必须可用。三个 scope 各自版本化，**不假设跨库原子**
（`index.db` 与 `exclusions.db` 是两个文件、两个都是 WAL——`store.connect()` 先 ATTACH 排除清单、再执行不带库名的
`PRAGMA journal_mode=WAL`，它作用于所有已 ATTACH 的库）。

细节见 [DATA_MODEL.md](DATA_MODEL.md) §10。

### 3.10 解密后端（Phase 02）

```
decrypt.open_db(db, passphrase)                     # reader / 语音 / 朋友圈的唯一入口
  → 快照 db+wal+shm 到 tmp/awdec-<pid>-*（0700；APFS clonefile 写时复制，跨卷/非 APFS 回退复制；
     三个文件逐个拷，主库或 -wal 在拷贝前后变了——微信在中间写过或 checkpoint 过——就整组重拍，最多 5 次）
  → 读 page1 的 salt → PBKDF2（进程内按 salt 缓存）
  → 默认：sqlcipher3 只读打开**加密快照**，查询只解密触及的页，明文不落盘
     回退：AGENT_WECHAT_DECRYPT=cli 或 sqlcipher3 不可用 → sqlcipher CLI 整库导出明文副本再只读打开
  → 退出：关连接、删快照（两个后端都一样）
```

- **连接契约是 `decrypt.ReadConnection`**（窄 Protocol：`execute` 返回可迭代 / fetchone / fetchall
  的结果、`text_factory` 可设）。`with con:`、`cursor()`、`row_factory = sqlite3.Row` 不在契约里，
  pyright 会在新调用方用到它们时报错。
- **两个后端读出的内容逐字节一致**：真机 36 个库 / 1,763 张表 / 480 万行核对过
  （`tests/test_decrypt_real.py`，`-m real`）。
- **异常口径不变**：sqlcipher3 的异常不是 `sqlite3.Error` 的子类，连接代理把它们翻成同名的
  `sqlite3` 异常；页 HMAC 校验失败（快照撕裂）翻成 `SourceUnreadable`（`DecryptError` 的子类，`sync` 据它本轮再试一次、
  记 `source_unavailable` 而不是 `key_invalid`）——CLI 后端在整库导出那一步就以同一个异常失败，进程内只是把它推迟到了查询中途。
- **不做运行期自动回退**：密钥不对时两个后端一样失败，静默重试只会多花一次整库导出、藏住真问题。
- 只有 `decrypt --out` 仍固定走 CLI 后端（它要的就是一份明文库文件）；`decrypt`（不带 `--out`，
  只做 `quick_check`）与 `inspect` 走 `open_db`。`sqlcipher` CLI 从「必需」降为「`decrypt --out`
  与回退时需要」。

## 4. 关键设计决策与取舍

| 决策 | 备选 | 理由 |
|---|---|---|
| LLDB 断点捕获（sudo 一次性） | 内存模式扫描（4.0 路线）/ 纯文件解析 | 4.1+ 内存无 raw key；文件路线已用 HMAC 验证排除（见 §3.2）；断系统符号跨微信版本最稳 |
| 每库独立 PBKDF2 派生 + raw-key 形式喂 sqlcipher | 把 passphrase 当字符串传给 CLI | passphrase 是任意 32 字节，作字符串有转义风险；raw-key（`PRAGMA key = "x'...'"`）与我们的派生公式闭环 |
| 进程内 SQLCipher 读加密快照（CLI 整库导出为回退） | 每次整库 `sqlcipher_export` 成明文 / 把热点改写成 Rust | 只解密触及的页：`recent` 12 s → 0.6 s（含 tmutil 修复）、明文不落盘；Rust 对照实验只能让导出快 <1%（热点本就在 C 里），见 docs/audit/ |
| 快照整个 db+wal+shm 三元组 | 直接只读打开源库 | 微信运行在 WAL 模式：不拷 -wal 会漏最新消息；只读打开 WAL 需要写 -shm，违反"零写入" |
| SQLite + FTS5（单文件） | PostgreSQL / 独立向量库 | 个人数据量级（百万条内）下零运维、单文件易备份/销毁；trigram 无需分词词典，对中文子串匹配和人名/专名表现稳 |
| 每会话一张表的全量枚举（不解析表名来源） | 只导出 session 列表中的会话 | Msg_ 表含历史会话；未解析 md5 的会话以 `md5:xxx` 为 id 仍完整导出，不丢数据 |
| 幂等 upsert（ON CONFLICT DO UPDATE） | INSERT OR IGNORE | 撤回/编辑后重扫能修正内容而非跳过 |
| 水位线与数据同事务 | 先写数据后改水位线 | 任意时刻被杀都一致：最多重复扫一批（幂等吸收），绝不丢数据。例外只有把水位线**归零**的两处：识别到表重建（`store.reset_export_watermark`）、`--full` 开始时（`store.clear_export_watermarks`）。它们先单独提交，崩在中间最坏是下一轮再从头扫一遍（键含 create_time，重扫幂等） |
| 导出与向量化解耦 | 导出时同时嵌入 | 嵌入是 CPU 密集长任务，与 I/O 管道耦合会互相拖累。已落地：`vector.py` 独立嵌入管道，手动/按需触发 |

**消息标识与定位**

索引、CLI 的 JSON 输出和导出产物使用完整键 `account|chat_md5|shard|local_id|create_time`。
重建索引可能改变 `messages.id`，按消息定位时应使用 `msg_key`。
MCP 文本结果使用短键 `<chat_md5 前 8 位>:<local_id>:<create_time>`，歧义时需提供完整键。

- `search_history`、`semantic_search`、`search_messages` 每条命中都带键。
- `get_recent_messages` 的文字消息与 `get_message_context` 的文字邻居省略键。用会话和
  `at`（补齐日期的本机时间，精确到分钟）定位后，目标消息均带键。详见 [TOOLS.md §15](TOOLS.md)。
- 工作台时间线和上下文按 `(ts, local_id, msg_key)` 排序。前两项在不同分片间可能重复，
  完整键用于确定先后顺序。工作台的 `next_cursor` 应整体回传。

## 5. 安全设计要点

- **自验证门**：任何密钥候选必须通过 page1 HMAC-SHA512 校验才被接受（唯一真值判据）；
  该公式经合成加密库对照实验做了真/假双向验证
- **缓存**：passphrase 文件 0600；目录 0700；不写日志、不进错误信息
- **临时文件**：默认后端只在 0700 目录放**密文**快照（明文不落盘）；CLI 回退
  才产生单分片明文，用后即焚（`decrypt --out` 则是显式持久写出整库明文，见 SECURITY.md §1）；语音导出与默认后端无关，会把 SILK 与中间 PCM 明文短暂写进 `tmp/awvoice-<pid>-*`，用后即焚、崩溃残留由 `sweep_stale_tempdirs` 清扫；`~/.agent-wechat/` 由代码在首次使用时
  自动加入 Time Machine 排除（先 `tmutil isexcluded` 查询，未排除才 `addexclusion`；失败需手动执行）；索引明文依赖
  FileVault
- **MCP 传输**：stdio，无网络端口

详见 [SECURITY.md](SECURITY.md)。

## 6. 扩展性设计

| 方向 | 现状 | 路径 |
|---|---|---|
| 向量语义检索 | 已实现：`vector.py`（fastembed 本地嵌入 + sqlite-vec KNN） | 逐条消息 + 确定性上下文前缀；`vec0` 表按 `account\|chat_md5` partition key 分片、`account` metadata 做账号隔离；水位线按 `messages.id` 续跑；导出与嵌入解耦（手动触发） |
| 1-2 字查询 | 已实现（schema v14）：短词索引 `msg_short_fts`（单字 + 相邻双字，无内容表、`detail=none`），体积约为 trigram 的 0.5 倍；20 万行合成库不限会话的 1–2 字查询（`search()` 全程）从 140–410 ms 降到 3–8 ms | 补建期间退回 LIKE；辅助文本（引用 / 转发）仍 LIKE（表小） |
| 更大规模（千万级） | 单文件 SQLite（百万级实测流畅） | 分库（按账号/年份）或迁移 PostgreSQL + pgvector |
| 媒体导出 | 已实现：`media.py`（图片 dat 解密 / 语音 SILK→WAV / 视频定位）+ `media_refs` 映射 | 按会话导出与存量回填已就绪；按相册批量导出未做 |
| 媒体与消息关联 | 已实现：CLI `media locate` / MCP `get_message_media` 按 `msg_key` 回答四态（`none` / `exported` / `exportable` / `gone`），信封另给 `counts` 与 `by_kind` 拆分（`image` / `video` / `voice` / `sticker` 四项） | 不写微信目录、不写 `out_dir`、不联网；判定做 `pathlib` 探测与索引只读查询，语音的本体判定要解密 `media_*.db`（默认只有密文快照在 `tmp/` 短暂存在，CLI 回退后端时才是明文，见 SECURITY.md §4）。`exportable` 在本机实质上是语音专属——图片/视频本体只为**近期（尚未导出）**的消息保留；**贴纸是第四类，只可能 `gone` 或 `exported`（永不 `exportable`）**，那个 `gone` 的语义是「取不出来」：微信把它存成加密格式、方案未破（且本机那份是缩略档），与「本机有没有」无关。**贴纸的字节来源是 CDN 取件**（`media export --kinds …sticker --with-cdn`），默认关，见 TOOLS.md §9 / §11 与 SECURITY.md §1「零网络例外」第 3 条 |
| 会话时间线导出（appmsg 富文本） | 已实现：`appmsg.py`（三步规范化 + 解析）+ `msg_parts` 原始载荷表 + `chatview.py`（`ChatView` 组装与落盘）+ `chat_html.py` / `chat_md.py`（两个纯模板，措辞共享在 `chat_text.py`）+ `chat_index.py`（索引页）；CLI `chat export` / `chat index` / `appmsg rebuild`，MCP `export_chat` / `get_message_parts` | appmsg（引用 / 链接 / 文件 / 转账）渲染成结构化块，媒体以相对路径引用**同级**的既有媒体树（`chat export` 的 `--out` 必须与 `media export` 同根）；`msg_parts` 由导出在写消息的同一事务里写（第十轮起），`appmsg rebuild` 补导出写它之前入库的历史并刷新回指，`extras rebuild` 补位置/名片的结构化载荷（都幂等）；合并转发（19）解析出子消息列表（白名单四项）；引用原文与转发子消息进辅助 FTS（`msg_aux_fts`）可检索；Markdown 有三处固有损失（第四处「语法不转义」已在 EA-037 收口），**不假装与 HTML 等价**（见 USAGE.md §7） |
| 朋友圈读取与导出 | 已实现：`moments.py`（离线解析 `sns.db`）+ `moments_html.py`（单文件 HTML）+ `sns_media.py`（远程媒体，默认关） | 远程媒体需联网——`--with-media` / `with_media=True` 显式开启，只连微信 CDN——后缀 `*.qpic.cn` / `*.video.qq.com`，加精确主机 `wxapp.tc.qq.com`（**不含子域**）；默认全程零网络；本地缓存图不参与（文件名与动态对不上）；发布 / 删除等写操作不做 |
| 群成员显示名 | 已实现：索引库存 `display_names` 名册，查询时 join；实时路径 `recent` 用内存名册 | 群昵称在 `contact.db` 的 `chat_room.ext_buffer`（protobuf，字段 f2，可选），回落 `contact.remark` / `nick_name` |
| 增量自动同步 | 已实现：CLI `agent-wechat sync`（环境检查 → 增量导出含回看 → 向量脏队列）与 `agent-wechat schedule install`（launchd plist，默认不启用、从不调用 `launchctl`） | 手工触发仍是 `export`（秒级）；调度只写 `~/Library/LaunchAgents/com.agent-wechat.sync.plist`，启用 / 停用由用户自己执行 |

## 7. 已知边界

- 微信升级可能改变库结构/加密参数 → 运行时按 `schema.py` 的声明清单探测（读 `PRAGMA
  table_info`，实例级缓存），受影响的能力降级并在结果里说明；`inspect` 仍是人工对照工具
- 读取期间微信重度使用时快照可能偶发不一致 → 主库或 `-wal` 在拷贝前后变了就整组重拍，最多 5 次
  （`SNAPSHOT_TRIES`，见 §3.10）；仍在变的那个消息库本轮跳过、下一轮补上（`sync` 本轮内先再试一次，仍不行记 `partial`、
  退出码 0），全部消息库都这样才报 `source_unavailable`。重跑即可
- `key_info.db` 明文库的存在说明微信本地留存了被包裹的密钥材料；若未来微信改为
  更强的包裹算法，LLDB 路线不受影响（它读的是内存中已解出的 passphrase）
- **增量嵌入的上下文前缀按会话回查**：增量运行从水位线续跑时，各会话本轮首条可嵌入消息会自动回查
  水位线前的上一条可嵌入消息（类型在 SQL 里先筛、走 `idx_msg_chat_ts`、不设条数上限；后继查找同理；
  旧库里同一会话真名与 `md5:` 混存时两种 id 各查一次取更近的），`rebuild` 主要用于换模型或整表重建
- **历史改写会修正 SQLite/FTS，并在下一次 `vector-build` 重嵌**：Phase 02 把改写投递到
  `pending_reembed`，Phase 03 在每次构建里消费它（手动构建清空为止，`sync` 限时 60 s）。**不是实时**：没跑
  `vector-build` 之前，旧向量仍在（检索可能返回旧语义），`vector-status` 会显示积压。
- **回看是有界、非实时的**：每轮只回看每个会话的一小段（默认 100 行，环境变量
  `AGENT_WECHAT_AUDIT_ROWS` 可调为 1–10000，非法值报错），游标绕圈；完整覆盖一轮约
  `ceil(行数/回看行数)` 次导出。要立即核对历史用 `export --full`。
- **源库删除：标记，不删**（schema v12）：微信里删掉或被缓存淘汰的消息**留在索引里、照样被检索出来**，
  但带上 `messages.source_gone_at`（首次发现的时间），读路径据此标「微信里已删除」（MCP 的
  `source_deleted: true`，只在为真时出现）。排序与是否返回都不因它改变。判据是保守的（宁漏不错）：
  - **只在确实读过的那段 local_id 区间里核对**：前向扫描读的 `(水位线, ∞)`（`--full`、表重建、首次
    导出时就是整张表）、回看读的 `(游标, 本段最后一行]`（本段不足回看行数 = 读到了表尾，同样不设上界）。
    不以快照里的表尾为上界：删掉的正是最新几条、或整段清空时，该标的行编号就在表尾之外；而 `--full` 先清掉了
    水位线，再没有别的东西记得它们存在过。并发的导出写进来的行由下面「只拿更早的行」那一条挡住。
    区间内索引里有、源表按 `(local_id, create_time)` 回查不到的才标；区间外一律不动——回看绕圈，
    删除最晚在 `ceil(行数/回看行数)` 轮后被发现，要立即核对用 `export --full`；
  - **只核对打开成功的分片里存在的那张会话表**：分片文件不在、会话表不在（分不清被删还是分片
    轮换 / 搬迁）都不标；分片解不开或读到一半失败（被跳过并记降级）时，该分片本轮核对出的结果
    整批丢掉（标记攒到分片读完才落库）；
  - **表重建**（水位线归零重扫）：旧一代的键确实不在源里了，标上；新一代照常写入、不标；
  - **只拿更早的行去问这份快照**：候选限于本轮取任何分片快照之前就已提交的行（`messages.id` 不超过
    导出开头读的 `store.max_message_id`）。并发的导出之后写进来的行可能来自更新的快照——删表重建后的
    新一代与旧快照里同号的行 create_time 对不上，回查「找不到」不等于删了，留给下一轮（第十轮收尾）；
  - **之后又在源里读到同一 `msg_key`**（前向或回看），写入时当场清掉标记；
  - 标的是键：同一条消息若被微信换了 `local_id`（例如重建时原样搬进新表），旧键标「已删除」、
    新键是一条未标记的新行——两条都在索引里。
- **语义检索的距离上限是经验值**：不传 `max_distance` 时只返回 cosine 距离 ≤ 0.45 的命中
  （`DEFAULT_MAX_DISTANCE`，取自真机抽样：相关 0.26–0.42、明显无关 0.46–0.55），候选全在上限之外时返回空结果
  与 `hint`；`search_messages` 的语义一路用同一上限。上限之内的边缘命中仍要按 `distance` 判断——它不是相关性判决
- **全局检索：5 万向量以下暴力扫描**：不限会话的 KNN 在向量数 < 5 万的账号上是暴力扫描（68 万行实测：热 ~0.6s /
  冷 ~2.6s，所以门槛以上改走 usearch ANN 取候选、精确重排）；ANN 缺失 / 过期 / 坏了时同样退回暴力扫描。
  单会话靠 `acct_chat` partition key 收窄扫描面
- **会话过滤按 `md5(chat_id)`**：只有 canonical 用户名（`wxid_*` / `*@chatroom` / `gh_*` /
  `filehelper`）能命中；能解析、但该会话分区里一个向量都没有（未导出 / 未构建 / 消息全被跳过）时
  返回 0 命中并带 `hint`（KNN 在非空分区上恒有结果，故「分区为空」可判），与「确实没有命中」
  分得开。展示名必须经 `contact` 参数解析
  （未命中 / 重名会显式报错，不会静默返回空）
- 索引由其它模型构建时必须 `rebuild`（不混用不同模型的向量）；换模型不会自动迁移
