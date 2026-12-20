# Phase 07：SQLite、任务与资源管理的可靠性

- 范围：连接生命周期、事务边界、WAL / 多进程、查询计划、schema 升级、中断恢复、FTS / 短词索引一致性、
  「库不可用」与「真的空」的区分；后台任务（复用、竞争、失败、恢复、异常结束、状态持久化失败、过期、互斥）；
  资源（fd、Connection、缓存、临时目录、线程、模型）。
- 基线：分支基于 `fb34cbb`（0.6.1），先快进到已合并 Phase 00 / 01-A / 02 / 03 / 04 的 `5b1bec3`；
  修改前全量 `pytest tests/` **3637 通过**（486 s）。
- 全部使用合成数据与临时数据目录（`AGENT_WECHAT_HOME=$(mktemp -d)` 或 `monkeypatch`）；没有读取
  `~/.agent-wechat`、微信容器或任何真实聊天数据。探针脚本在仓库之外（`/tmp/qa/p07/`），跑完已删临时目录。
- **一次越界要如实交代**：第一版泄漏探针里有一项「向量检索」用了默认的 `FastEmbedEmbedder`，缓存缺失时它按设计
  从公共源下载了嵌入模型（约 95 MB 公共资产，落在探针自己的临时数据目录里，已删除；没有发送任何聊天内容或
  个人数据）。这违反了「不联网」的约定，之后的探针一律用假嵌入器，没有再发生。

## 发现

| # | 结论 | 状态 | 证据 |
|---|---|---|---|
| D1 | 进度上报写不进任务注册表，会把**已提交**的长任务记成失败 | **已复现并修复** | 合成 299 行 + 假嵌入器 + `start_vector_build`，注册表一次瞬时 `ENOSPC`：299 条向量与 `vector_meta.embedded=299` 都已提交，任务却是 `failed / rows=0 / error=任务注册表不可用`。向量重建要 2.5–3 小时，轮询方据此重建。导出末尾的 `on_skipped` / `on_processed` 上报同理。修：`tasks.update` 对 `HomeUnavailable` 丢弃本次上报（进度是绝对值、下次补上），终态仍走 `_finish` + `_unsaved`；`start` / `claim` 的登记写失败照旧抛、照旧回滚。`tests/test_reliability_07.py::test_a_transient_registry_write_failure_in_progress_does_not_fail_the_task`（修前红：runner 被第一次 `update` 打断） |
| D2 | 任务注册表**读不出来**被报成「空列表 / 未知任务」 | **已复现并修复** | 另一进程登记的任务、本进程读 `tasks.json` 失败（写坏 / `chmod 0`）：`tasks.status()` → `[]`，`status(id)` / MCP `get_task_status(id)` → 「未知任务」。轮询方会重起一个别的进程里正在跑的导出。修：`_load_locked` 返回磁盘读成功与否，`status` 在「读不出来且内存里没有要查的」时抛 `HomeUnavailable`（hint 说明下次登记会修好文件）；缺失文件仍是空表，内存里已有的记录照答，登记 / 终态 / 进度路径不变。旧测试 `test_missing_or_corrupt_file_degrades_to_empty` 把「坏文件 → `[]`」写成契约，固化的正是这个误报，已改成缺失 = 空表、损坏 = `HomeUnavailable`，保留「读路径不写盘、坏文件原样留着」 |
| D3 | `export.run_export` 起手三次读（水位线 / 锚点 / 回看游标）遇到 sqlite 故障时裸 `sqlite3.OperationalError` 穿出 core | **已复现并修复** | 逐语句故障注入（见下「注入扫描」）：191 个注入点里只有 3 个（语句 #111–113）是裸异常，其余都是项目异常。CLI 会打 traceback，同步会被归成泛化 `failed`。修：三次读包进与 `full` 分支同一个 `except (sqlite3.Error, OSError) → store.index_unavailable`；失败仍经外层 `on_partial` 回报。`test_export_start_up_reads_raise_project_errors_not_raw_sqlite`（3 个参数，修前红） |
| M1 | Phase 01-A 新增的人工数据导入（`manual_import`）与 `purge` 的双向互斥是否成立 | **成立，补回归** | 原有测试只有「导入被 purge 拒绝」一个方向且断言是裸 `AgentWeChatError`。新增：销毁在跑时导入抛精确的 `TaskBusy`（`purge` / `purge_chat` 两种）且索引一行不写、之后同一备份可导；导入写事务进行中，`purge.execute(--all)` 与 `purge.execute_chat` 都抛 `PurgeRefused`（文案含 `manual_import`）；导入成功 / 失败后在飞记录都释放 |
| M2 | 人工数据导入 / 导出的故障：不虚假成功、不留半截、可重试且幂等 | 成立，补回归 | 导入退出提交失败（注入 `disk I/O error`）→ `IndexUnavailable`、四张表一行不留、在飞记录释放；重试 `inserted=4`，再导全是 `identical`。备份写盘写一半 `ENOSPC` → `ManualBackupError`、目标与 tmp 都不留、重试成功。导入逐语句注入 57 点：全部项目异常、无半截写入、重跑收敛 |
| R1 | Connection / fd / 线程泄漏 | **不成立** | Python 3.12 的 sqlite3 没有 `ResourceWarning`，所以包装 `sqlite3.connect` 强引用全部连接，每个操作 5 次后统计仍开着的：20 个操作（`store.open` / 块内抛错 / 提交失败 / 嵌套 `shared_connection` / 打开损坏库 / 各检索 / `diagnose` / `index_state` / 向量构建与重建 / `tasks.start` / `claim` / 人工导出）**全为 0 条仍开**、fd 增量 0、线程增量 0 |
| R2 | 长生命周期缓存 | 核对，无需改 | `reader._empty_before` 有上限（`_EMPTY_BEFORE_MAX`）、联系人缓存有 LRU 测试、`decrypt._derive_cached` 上限 64。唯一无界的是 `vector._ANN_VERIFIED`（按 (路径, mtime, 大小) 缓存 sha256，每次 ANN 文件被替换多一条，约 250 字节），按每天 4 次增量同步算一年 < 0.4 MB，不处理 |
| R3 | 临时目录 / 线程 / 模型 | 核对，无需改 | 快照目录 `awdec-<pid>-*` 在 `finally` 清理、崩溃遗留靠 pid 判活清扫；`tasks.json` / ANN 的 tmp 名带 pid 并有清扫；`claim` 心跳线程在 `finally` 里 `stop.set()`；任务线程是 daemon；`default_embedder` 单例带锁，模型常驻进程内（MCP 首次语义检索后不卸载，这是既有取舍） |
| Q1 | 热查询的查询计划 | 核对，无需改 | 60,000 行 / 40 会话合成库，`ANALYZE` 后对 55 条真实热路径 SQL 跑 `EXPLAIN QUERY PLAN`（检索 5 类查询词 × 带 / 不带会话、时间窗、DENY；`chat_hit_counts`、`messages_in_range`、`get_context`、`message_page`、`chats_in_index`、水位线、重嵌队列、短词、辅助文本……）。**没有任何一条对 `messages` 做非覆盖索引的整表扫描**；SCAN 只出现在：FTS 虚表、1–2 字查询辅助文本一路对 `msg_aux_text` 的 `LIKE` 扫描（该表只有引用 / 转发的文字，本机约 6.6 万行量级）、`count(*)`（覆盖索引）、`purge` 预览 / 核查的按账号前缀 `substr(msg_key, …) = ?` 计数（侧表整表扫，侧表小）、`sync.diagnose` 的 FTS / 短词一致性自检。见「剩余风险」里的 O(N) 状态调用 |
| S1 | schema 升级 | 成立 | 用旧提交（`978aabe^`、`a9dbdfa`）的**真实旧代码**造出 v2 / v7 库（各 500 行），当前代码打开：升到 v14、500 行全在、FTS `integrity-check` 通过、触发器齐全、无漂移；短词索引补建 500 行后 1–2 字 / 3 字查询与 `LIKE` 真值逐条相同；再开是 no-op |
| S2 | 中断恢复 | 成立 | ① 真 SIGKILL 向量构建 8 轮（随机 0.2–2.5 s 后杀）：只有第 1 轮杀在构建中途（900 / 1500 已提交），其余轮构建已跑完；每轮 `向量数 == 水位线以下消息数 == vector_meta.embedded`，续跑 / 补跑得到 1500 / 1500，无 tmp 残留（中途被杀的覆盖面主要靠下面的逐语句注入）；② 逐语句注入扫描（下表）后「故障撤掉 → 重新打开 → 查不变量 → 重跑 → 收敛」 |
| S3 | FTS / 短词索引一致性 | 成立 | 随机 300 步（批量 upsert、改写正文、`purge --chat` 式删会话、随机删行；含 `ａｂｃ` / `ß` / `İ` / emoji / 换行）后：`messages_fts` `integrity-check` 通过、`docsize == messages`、短词 docsize 与消息数一致；19 个查询词的检索结果与 `LIKE` 真值集合相同（`bad 0`） |
| S4 | 多进程访问与 WAL | 成立 | ① 另一进程持 `BEGIN IMMEDIATE` 7 s：读（`store.open`、检索、只读检索、`diagnose`、`index_state`、人工导出）全部即时成功；写者 5.2 s 后抛 `IndexUnavailable`（hint「数据库被锁住」），不是裸 `database is locked`；② 9 进程同时对**全新**数据目录 `store.open()` × 25 轮 = 225 次全成功、`integrity_check ok`；③ 3 进程同时首次导出（有重叠行）× 8 轮：各自成功、新插入数之和恰为总行数、FTS 一致、触发器齐、批量标记已清；④ 6 进程各 25 次 `tasks.start` + `claim` + `update`（150 条记录）：全部落盘、0 丢失、终态全 `done` |
| S5 | 「库不可用」与「真的空」的区分 | 成立（有两条记录项） | 对 12 个读侧入口 × {缺库、0 字节、垃圾内容、截断、页损坏、无权限} 注入：缺库 → `IndexMissing`；垃圾 / 截断 / 页损坏 / 无权限 → `IndexUnavailable`（带成因）；0 字节库在只读入口报「结构不完整」降级或 `IndexMissing`。读侧逐语句注入 `disk I/O error`（`search` / 短词 / `chat_hit_counts` / `search_messages` / `timeline` / `chats` 共 63 点）：全部项目异常，**没有一次把故障答成空结果**；`diagnose` / `index_state` / `index_snapshot` 把故障报成 problems / `unavailable` / 说明行。记录项见「剩余风险」 |
| T1 | 任务准入、复用、竞争、过期 | 成立 | 同目标复用既有 id、不同目标不吸收、并发 `start` 只有一个赢（已有测试 + 上面 S4④）；`_harvest` 按 pid 存活 / 进程启动时刻 / 24 h 心跳；已结束记录按 200 条 / 30 天修剪、`running` 永不删 |
| T2 | 同步 / 导出 / 向量 / 清理之间的互斥 | 成立，有一条记录项 | 销毁类（`purge` / `purge_chat`）与**所有**经 `claim` / `start` 登记的写入者双向互斥，覆盖面包括 `manual_import`（M1）；用 AST 枚举了 `store.open` / `store.connect` 在 `src/` 里的全部调用点并对照登记：写入类入口（导出、同步、向量、媒体 / 会话导出、回填、`derived`、人工导入、会话目录页）都有登记，`timeline` / `chats` / `message_parts` / `message_media` / `search` 等是读路径、名册刷新在只读作用域内（未对每个读路径逐个证明其不写）。向量构建另有 `vector_build.lock`（flock，非阻塞，三个入口共用）。`export`（MCP）/ `cli_export` / `sync` 三者**彼此**不互斥——实测 3 进程并发导出数据面无损（S4③），只是重复劳动 |

### 注入扫描（逐语句 `disk I/O error`）

做法：`sqlite3.connect(factory=Flaky)`，`Flaky` 重写 `execute` / `executemany` / `executescript` / `commit`，在第 N 个语句抛
`sqlite3.OperationalError("disk I/O error")`，N 从 1 扫到该流程的语句总数；每个注入点之后：撤掉故障 → 重新打开
（触发自愈）→ 查不变量 → 重跑 → 查收敛。

| 流程 | 注入点 | 结果 |
|---|---|---|
| `export.run_export`（首次导出，FTS 批量路径） | 188 | 修前 3 个裸 sqlite 异常（D3）；其余 185 个项目异常；**0 违例**（库 `integrity ok`、`FTS docsize == messages`、3 个 FTS 触发器在、批量标记已清）、重跑收敛到 900 行 |
| 同上，开回看窗口 / `full=True` / 两者 | 191 / 189 / 189 | 修后全部项目异常，0 违例 |
| `vector.build_index`（假嵌入器，260 行，小批小提交） | 116 | 62 `VectorError` + 24 `IndexUnavailable` + 19 `SchemaMigrationError` + 11 成功（ANN 刷新是尽力而为）；**0 裸异常、0 违例**（`向量数 == 水位线以下消息数`，`meta.embedded` 与向量数一致，重跑得 260 / 260 / `vector_state` 260） |
| `retention.import_manual` | 57 | 全部项目异常；任何失败后四张表都是 0 行（单事务原子）、在飞记录释放；重跑与首次结果一致 |
| 读侧：`search`（长词 / 短词）、`chat_hit_counts`、`search_messages`、`timeline`、`chats` | 63 | 全部项目异常，0 次虚假空结果 |
| 读侧：`diagnose` / `index_state` / `index_snapshot` | 47 | 不抛；故障被报成 problems / `unavailable` / 说明行；仅 2 点静默（见剩余风险 4） |

## 修改

- `src/agent_wechat/tasks.py`：`update` 进度上报尽力而为（D1）；`_load_locked` 返回读成功与否、`status` 在读不出来且无内存记录时抛
  `HomeUnavailable`（D2）。
- `src/agent_wechat/export.py`：`run_export` 起手三次读的故障收口（D3）。
- `tests/test_reliability_07.py`（新，10 条）、`tests/test_tasks.py`（两条旧断言换成新契约，原因见提交信息）。
- `docs/TOOLS.md` §5、`CONTEXT.md`「任务注册表」：同步进度上报与注册表读不出来的语义。
- 没有动：`decrypt.py`（只读审查，未扩展任何密钥 / 解密能力）、`store.py` / `migrations.py` / `sync.py` / `vector.py` /
  `retention.py` 的运行代码（审查与注入扫描未发现需要改的地方）。

## 提交

见 `git log 5b1bec3..HEAD`（四个修复 / 测试提交 + 本报告）。

## 测试

- 修改前基线：`pytest tests/ -q` → 3637 passed（486 s）。
- 修改后：`.venv/bin/python -m pytest tests/ -q` → **3647 passed, 9 deselected**（388 s；3637 基线 + 本块新增 10 条）。
- `ruff check --select F src spike`：All checks passed；`pyright`（源码，`tasks.py` / `export.py`）0 错误；
  `scripts/check_import_cycles.py`：运行时无环。

## 剩余风险与未改动项（需要主代理知晓）

1. **`retrieval.custom_id_pattern`（`retrieval.py`，不在本块归属）读不了索引就静默只遮本账号自己的 id**：
   瞬时写锁 / 读错误期间，检索片段里别人的自定义微信号可能不被遮盖（正文检索本身稍后若成功就照常返回）。
   遮盖是隐私保护，「尽力而为」在这里偏向放行；建议改成读不了就不返回片段或在 `degraded` 里声明。**未改**。
2. **`tasks.running()` 在注册表读不出来时返回空（或内存视图）**：`purge` 的在飞闸门由此对「另一个进程里在跑的任务」失明，
   `usecases.index_state` 的 `building` 判断同理。`purge` 在代码里把这写成有意取舍（销毁不能被坏注册表永久挡住），
   `doctor` 会单独报「任务注册表读不出来」。D2 只改了 `status`（查询接口），没有改 `running()`——改成抛会让
   `index_state` 的 0 命中路径整体报错。**未改，建议在 purge 预览里加一行「注册表读不出来，无法确认没有在飞任务」**
   （`purge.py` 不在本块归属）。
3. **终态补写（`_unsaved`）只在本进程内存里**：登记写不进去、同时进程又在补写前被杀，磁盘上那条 `running` 会被收割成
   `failed(进程中断)`，哪怕工作其实做完了。双重故障才触发，文案如实（说的是「进程中断」）。
4. **`sync.diagnose` 读 schema 版本的单条 sqlite 错误被吞成 `version=None`、不进 problems**（注入扫描里 2 点）；
   后续语句若仍失败会被「索引库读取出错」报出，所以只有瞬时单次故障会静默。**未改**（`doctor` 的工作不是纠错）。
5. **O(N) 状态调用**：400,000 行 / 248 MB 合成库（同时有全量测试在跑，数字偏高）：`store.counts` ≈ 208 ms、
   `count(*) FROM messages` ≈ 355 ms、`index_snapshot` ≈ 105 ms、`diagnose` ≈ 320 ms，其余状态类调用毫秒级。
   按 78 万行线性推约翻倍；`get_account_status` 若被 agent 高频调用会有感。可改成读水位线 / 维护计数表，**未改**（无证据表明有人高频调用，且要加 schema）。
6. **`tasks.update` 只吞 `HomeUnavailable`**：`PrivateArtifactRefused`（数据目录被改指进容器等）仍会穿过 runner——那是安全闸，
   有意不吞。
7. **向量表首次创建的并发**：绕过 `_build_lock` 直接并发调 `vector.connect()` 会偶发 `Could not create '_info' shadow table:
   database disk image is malformed`（sqlite-vec 的 `CREATE VIRTUAL TABLE` 竞态，库不受损、`integrity_check ok`）。
   现有入口都在构建锁之内或只读，**不可达**，不改；以后若新增不经 `build_index` 的建表入口需要注意。
8. 没有显式 `wal_checkpoint` / `journal_size_limit`：最后一条连接关闭时 SQLite 自动合并并删除 `-wal`；MCP 常驻进程每次调用
   用短连接，没有观察到 WAL 滞留，不改。
9. 不属于本块、记在这里交主代理：`usecases/retrieve.py` / `usecases/chat.py` 里 runner 的进度回调现在即使注册表写不进去也不再中断
   任务（D1 在 `tasks.update` 一处解决，没有改那两个文件）。
10. `search.messages_in_range` 在**只读作用域 + 0 字节 index.db** 下抛裸 `sqlite3.OperationalError: no such table: messages`（其余读入口都报
    `IndexMissing` / 降级）。它只被 `usecases.chat_export` 调用，后者是读写作用域、`store.open()` 会先补建 schema，所以**不可达**，未改。
