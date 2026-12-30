# CHANGELOG

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 风格，
版本号语义为 0.x 阶段（API 可能变动）。

### 0.8.0：结构整理与全量审查（2026-12-29）

- 版本号 `0.7.0` → `0.8.0`，升级前先看 [RELEASE_NOTES_0.8.0.md](RELEASE_NOTES_0.8.0.md)：里面有一条要查自己索引的步骤。索引库格式不变，不需要重建索引或重新引导。
- **破坏性 / 可感知变更**：
  - `purge --chat` 挡的是**销毁那一刻之前的全部消息**（[ADR-0008](adr/0008-purge-blocks-by-time.md)）。此前只按消息键逐条认：重装微信、换电脑、
    迁移聊天记录之后旧消息换了编号，就被当成新消息导回来。现在换了编号的、当时还没导出过的都进不来；一条消息都没有的会话、索引库不在时也照样
    建立排除，可以先销毁、后导出（此前打勾说「不可逆性已建立」，其实什么都没挡）。以前销毁过的会话同样适用。代价：电脑离线时别人发来、
    销毁之后才同步到的消息也被挡掉，要它们就 `--undo`。计划表印上次销毁的时刻，旧内容回来过时印条数；`--excluded` 按账号与会话
    列出销毁时刻；`--all-accounts` 总把当前账号算在内。
- **修复**：
  - **两个进程同时用索引时，不再丢掉已提交的数据、不再弄坏索引库**（0.3.0 起一直有）。每次以写方式打开索引，末尾都会把库文件打开、改权限、
    再关掉，而 POSIX 锁按进程计：这一关，本进程在库文件上的锁全没了。之后只要有别的进程（MCP 检索、任何一条命令）打开又关掉索引，正在用的
    `-wal` 就会被当成没人用删掉：导出报成功却少了行，或者报 `database disk image is malformed`；`exclusions.db` 同样受影响，刚写下的排除记录
    没了，被 `purge --chat` 销毁的内容会随下次导出回来。现在按路径改权限，不再打开库文件。
    怎么查、怎么补见 [TROUBLESHOOTING §3.4](TROUBLESHOOTING.md)。
  - **语义检索不再向微软发遥测**（有语义检索以来一直有，与「嵌入与检索完全离线」的承诺相反）。嵌入用的 onnxruntime 官方包默认开着遥测，本工具没有关：
    一载入就在用户目录里建设备标识与待发队列，把机型、系统、运行时与模型的名称、次数、耗时、错误经 HTTPS 发出去（不含消息内容）。
    现在载入之前就关掉，标识、队列与上传线程都不建。以前会发什么、留下的文件在哪见 [SECURITY §1](SECURITY.md)。
  - `status` / `get_account_status` 在 `exclusions.db` 缺失时照报索引规模，不再整段报 0；会话数按 `chat_md5` 去重，
    同一会话的真名行与退化 id 行不再算成两个。
  - `sync` 的向量阶段读索引出错时记 `vector_unavailable`（消息已同步完、向量没成），不再把整轮记成 `failed`。
  - `chat export` 取「最近 N 条」时，两个分片里同一秒、同 `local_id` 的消息谁先谁后固定按 `msg_key` 定（ADR-0005 的全序），
    不再随入库顺序变。
  - `purge --chat md5:<hex>`（按退化 id 销毁）连同按真名存的群成员显示名与事实主张一起删。此前这两类行留在库里，
    主张的正文还在，核查却报干净。
  - `purge --chat` 的计划、报告与核查多两行：「重嵌队列」「重嵌失败记录」。这两张工作清单一直随会话删除，只是没有数出来。
  - `sync` 中途失败时，结果、`sync_state` 与 `sync.log` 都给出失败之前已经提交的行数和被排除清单挡下的行数，不再一律报 0。
    导出也一样：MCP 的任务记录带上失败之前的 `rows` / `skipped` / `degraded`，命令行 `export` 停下时说明已写入多少行。
    同一趟里还有消息库读不了的，失败时照样点名是哪个（此前只报让它停下的那个原因）。
  - 「上次同步没做完」只有一个判据，`doctor --account` 与 0 命中时的 `index_state` 共用。各种中途失败两边都认（此前 `doctor`
    只认跳过了消息库的那种）；向量阶段也失败、同时有消息库被跳过时 `index_state` 不再答「索引完好」；密钥缺失 / 失效也算没做完，
    不再盖掉上一轮跳过消息库的提示。成功的整账号导出把这些提示一并清掉。
  - `sync` 结果里的 `health.problems` 数的是本轮的问题，不再把上一轮的「同步不完整」算进来。
  - 读取与检索时索引读不了，只有一种文案「本地检索库不可用：…」（库在、主表还没建时是「本地索引还没有建好：…」），提示按成因给：被占用就叫人稍后重试，
    结构太旧或缺表就叫人重跑一次导出（此前 `context`、`derived search` 等会把这种库引去 `purge --index`）。此前按入口有五种说法，「检索失败：…」
    「派生数据读写失败：…」「派生文本检索失败：…」都并进来，工作台的「索引库不存在」改成「本地索引还不存在」。
    派生文本、事实记忆与 appmsg 回填写不进去时另外说清是哪件事（「派生数据写不进去：…」「派生识别读写索引失败：…」「appmsg 回填写不进去：…」），提示同一份。
  - 派生文本与事实记忆写入失败、派生文本检索失败时，报错里密钥形态的长串同样遮掉，不再原样带出（文件路径与 32 位的会话 md5 不是密钥，照常显示）。
  - `purge --all` 的计划不再把自家的锁、日志与损坏注册表的留底说成「不属于任何已知产物」；`tasks.json` 改标「敏感」
    （它记着导出过的会话 id）。数据目录里只剩 `tasks.json.unreadable` 时也认得是本工具的目录。
  - 翻页提示缓存的锁文件被换成符号链接时，往前翻页不再报错；那次只是不存提示。
  - `purge` 的具名范围与 `--all` 遇到自己还有第二个名字的符号链接时也拒绝，与 `--chat` 同一判据。此前放行：另一个名字、连同它记着的
    路径留在盘上，报告却说清干净了。
  - 数据目录、`media/` 或其中某个账号的目录放在外置盘上（是符号链接）而盘没插时，`purge` 不动手并说明原因。此前报「已删除」「已清空」、退 0，
    插回盘明文还在。目标现在不存在的链接一律按它指向哪里判，指到删除范围之外就拒绝。
  - 近似索引的目录 `vector_ann/` 进不去、或是断开的链接（外置盘没插）时，`purge --chat` 与 `--parts` 的核查照实报读不了，不再当成已经删干净；
    看得见之后重跑同一条命令会补删。
  - 刚启动、还没往前翻过页的 MCP server 不再把别处刚 `purge --chat` 的会话写回翻页提示缓存。
  - `purge --chat` 删完立即核查，两步之间不放别的写入者进来：同步恰好在中间跑完时，核查不再把它写回的进度行报成残留。
  - 引用消息里的 `svrid` 超出 64 位整数时，导出与 `appmsg rebuild` 不再每次都停在同一批；这类数字按「没有」处理。
  - 撤回一条引用、合并转发、链接、位置或图片之后，它原来的内容不再搜得到、不再出现在会话导出与 `get_message_parts` 里：写入撤回时
    在同一事务里删掉 `msg_parts` / `msg_extras` / `media_refs` 的对应行。升级前留下的旧行读取时就当作没有，由日常导出的历史回看逐轮清掉，
    `export --full` 一次清完。图片 / 语音此前识别出的文字也不再搜得到、不再列出，数据本身留着（`derived show <编号>` 仍取得到）。
  - 标签名极长的分享卡片不再把几十 KB 的消息渲染成几十 MB 的页面（路径超过 200 字的字段跳过）。
  - `chat export` 之前先刷新显示名：没做过检索的机器上，导出页的发送者不再是一串原始 id。
  - `chat index` 与 `moments export` 用同一个 `--out` 时不再互相覆盖总页，后跑的那个拒绝并说明。
  - `moments export` 换了筛选条件重导、或微信清掉本地缓存之后重导，上一页里的旧动态不再跟着消失：新页缺旧页的动态时，旧页先改名成
    同目录的 `index-<旧页写成的时间>.html`，并说明少了几条；新页没写成就把旧页改回来。新页已包含旧页的全部动态时不留，被读取范围滤掉的动态也不算少。
  - 消息里的双向控制字符不再能把导出页上紧跟着的主机名倒着显示；Markdown 导出里本人的「我」加粗，群昵称叫「我（自己）」的人与本人分得开。
  - 链接因为带登录凭据被去掉时，导出页印「链接带登录凭据，已略去」，`get_message_parts` 的 `link` 带 `url_withheld: true`；此前只剩标题，像是微信没给链接。
  - 目录里已有几千个文件时，每写一个文件少花约 4 ms（清理旧临时文件不再逐个建路径对象），大批导出图片更快。
  - 同时开着几个微信时不再把先启动的那个当成当前账号：几个都登录着时报「判不出」并说明原因，只有一个登录着时就用它。
    `bootstrap` 遇到不止一个微信直接拒绝，先只留要引导的那个。
  - `bootstrap` 接不上微信、或微信在等待期间整个退出时当场报错并给出原因，不再等满 5 分钟；数据目录不可用也在让你退出登录之前就说。
  - 微信数据目录里有一个进不去的目录时，`status`、读取与导出不再整条崩溃，只少那一个；点名它时说「账号目录进不去」，
    `purge --chat --all-accounts` 仍把它算进范围。
  - 没下完的 wxgf 图片转出的残图不再永久留着：微信下完后重跑 `media export` 会重新导出那一张，恰好在读与写之间下完的也一样。只导出过缩略图的图片，原图到了
    本机之后状态改答「尚未导出」、重跑 `media export` 会换上原图，不再一直是「已导出」；换上之前缩略图的路径照给，会话页照常显示它
    并注明有更清晰的。视频本体落在相邻月目录时不再先拿到当月的缩略图。
  - 用 sqlcipher 命令行后端时，微信库的坏页不再说成「密钥不匹配」、把人引去重新引导（进程内后端早已分开）。
  - 两个导出同时跑、ffmpeg 还在探测时，另一个不再把图片存成浏览器打不开的 `.wxgf`。
  - 密钥缓存里某个账号的条目形状不对时，保存别的账号之前先留一份 `passphrase.json.corrupt`，不再静默丢掉。
  - 命令行 `recent` / `search` / `semantic` 的正文被截短时以 `…` 结尾；`contacts` 超过 200 个时在 stderr 说明只列了前 200 个。
  - 命令行给人看的输出里一条记录只占一行：对方发来的换行、转义序列、双向控制符不再能在终端里伪造出「我」说的话、清屏或改剪贴板；
    名字读起来像「我」的人标「（不是本人）」。
  - `decrypt --out` 不再能覆盖数据目录里本工具自己的文件（`--out index.db` 曾把整个索引库连同人工记录换掉），也不再能换掉微信容器里的链接：
    容器的 `Data/` 下通常有几条指到外面的链接（例如 `Downloads`），`--out` 指着链接本身时，此前只看它指向哪就放行，会把链接换成明文库文件。
  - `search` / `semantic` 没给全时在 stderr 提示后面还有；`sync` 的文本输出补上被排除的行数与降级说明。
  - 输出接到 `head` 上不再印一屏 traceback（退出码 141），也不再因为没人看进度让长任务失败；Ctrl-C 只印「已中断」（130）。
  - `decrypt <库>` 完整性检查没过时退 1；`inspect` 遇到一张读不了的表只跳过它；`schedule uninstall` 没找到文件时照实说。
  - `chat index` 没有可列的会话时也提示旧布局产物还在盘上。
  - 几处提示补全：微信库结构对不上时给出能照抄的 `agent-wechat inspect <库>`；事实主张不能迁移时列全允许的迁移；
    同步被占用时的 `doctor` 带上 `--account`；会话导出缺 appmsg 内容时说清哪些回填也补不出来；复制微信库没有权限时提到「完全磁盘访问权限」；
    嵌入模型的缓存坏了时不再叫人删掉整个 `models/`（自己放的 `ggml-*.bin` 也在里面）；`moments export` 的覆盖范围说明只数写进产物的动态。
  - 微信库里没有时间的媒体按本机时区归月，与写盘的目录一致。此前写死 `1970-01`，UTC 以西的机器上对不上。
  - `export --full` 之后，微信里已经删掉的最新几条（或整段清空的会话）如实标「微信里已删除」。此前永久漏标，
    `purge --index` 的预览把这些只剩索引里还有的消息报成 0 条。
  - 全文索引与正文表对不上（库损坏后抢救、丢表）时，下一次导出真的会重建，引用 / 转发与 OCR/ASR 的检索表一样。此前提示说「重跑导出
    即可重建」却没有一条路径会做，一条撤回还会让之后每次导出都失败。
  - 只有 `exclusions.db` 坏了时报错点名它（「排除清单不可用：…」），不再说成索引库损坏、把人引去删 `index.db`：整份打不开的、
    坏在里面读到一半才报的都认，`purge --chat` 与语义检索也一样；`doctor` 也会查它。
  - 索引结构太旧、连逐行扫描都跑不了时，检索如实说「这次没有搜消息正文」，不再说「已退回逐行扫描」而给 0 条。
  - 第二次 `purge --chat` 同一个会话之后，两次之间记下的主张不再能从备份里复活。
  - 对没有向量的会话 `purge --chat` 不再作废整个账号的近似索引（里面还留着它撤回之前的向量时照旧作废）。
  - `purge --chat` 记下销毁时刻之后、删除那一步失败时，报错说明排除已经生效、重跑同一条命令会接着删，不再只说「删除未执行」。
  - `memory add --chat` 填了不存在的会话（展示名、打错的 id）时报错；此前主张照样落库，之后 `purge --chat` 找不到它、核查却通过。
  - `derived ingest --force` 从最久没重做的开始，重跑接着往下；此前每次都只重做最新的那 50 条。
  - `memory list` / `derived list` 的 `total` 是符合条件的总数，没列全时带 `truncated: true`；`derived search` 后面还有时也带上它。
  - `manual verify` / `manual import` 遇到坏备份（嵌套过深、编码不了的字符、超出范围的数字）只报一句中文；很早以前的备份（键不带时间）导入后
    搜得到、能确认，换不了的另计一个数。
  - 账号向量数 ≥ 5 万、近似索引又有增量（平时同步之后的常态）时，不限会话的语义检索不再静默漏掉第一轮候选之外的命中。此前增量很小，
    它取到的最远一条几乎总超过距离上限，检索误以为「已经看到那么远」就停了；传 `max_distance=2` 时次序也会错。
  - 按时间定位消息（`get_message_context` 的 `at`）认得夏令时回拨时重复的那一小时：两遍的消息都找得到，两遍都有时说明中间的没有列出。
  - 翻页游标带校验和：抄错一个字符当场报「cursor 无效」，不再悄悄换了位置或丢一条。标签改为 `h2.` / `m2.`，升级前的游标要从第一页重新翻。
  - `search_messages` / `retrieve` 的时间窗写反（起点晚于终点）时报错，不再答成 0 条。
  - 名册里自定义微信号很多、正文很长时，片段遮盖不再慢到与两者之积成正比。
  - MCP 工具收到不认识的参数名时报错并列出可用的参数名。此前静默丢掉：`contact` 写成 `chat` 的导出变成导出全部会话，
    `account` 写成 `acount` 的重建变成重建全部账号。
  - 磁盘恰好写满（可用 0 字节）时 `sync` 与识别任务如实报空间不足，不再当成「探测失败」放行、最后说成索引损坏；
    `doctor` 的 `disk.free_bytes` 读不出来时是 `null`。
  - `doctor --account` 写错账号时点名并列出已知账号，不再报一切正常；`schedule print` / `install` 先核对账号，间隔至多一年。
  - 数据目录、它的上级目录或微信目录进不去（权限）时，各命令给一行中文原因，不再印整屏 traceback，也不再说成「索引还不存在」「库不存在」
    「指向了微信容器」；`doctor` 把它记进 `problems`，其余照常诊断。`chat index` 有一个会话目录进不去时也报错，不再不出声地少列它。
  - 碰到进不去的目录或成环的符号链接时，各命令的判断不再随 Python 版本变。此前在 3.13 / 3.14 上，新版 `pathlib` 对这两种路径改答「没有」、不再报错，
    于是 `purge` 把读不了的文件说成「存在硬链接」，`chat index` 说「没有已导出的会话」，成环的链接照删不误。CI 从本版起也用 Python 3.14 跑全部用例。
  - `purge` 没给范围时，提示里每个开关只列一次。
  - Ctrl-C 打断 `sync` 之后，`doctor` 说「上次同步不完整：被中断」，不再编成「有消息库被跳过」。
  - 后台任务失败时，`get_task_status` 的 `error` 保留完整的恢复步骤，不再截在半句。
  - 工作台：检索没给全、0 命中时页面上有说明；发送者未知时显示 `?`；标准输出不是终端时也能立刻看到带令牌的链接；
    浏览器中止请求时终端不再刷 traceback。
  - MCP：server instructions 写明带 `next_*` 也表示没取全；`search_history` 的 `chats` 每页都有、`semantic_search` 没有命中时
    顶层不带 `chat_id`、群消息带 `sender_id`，三处工具说明改成实际行为。
- **架构**：
  - 读取范围（`AGENT_WECHAT_DENY`）收成一个值 `scope.ReadScope`，读取接口没传就按环境变量限制，只有显式传
    `UNRESTRICTED` 才不限（[ADR-0007](adr/0007-read-scope-defaults-to-restricted.md)）。删除 `retrieval.denied_chat_ids` /
    `ensure_allowed` 与 `deny=` / `exclude_chats=` 参数。命令行与 MCP 的行为、错误文案不变。
  - 「可读消息」的过滤条件（账号、会话两种 id、时间窗、读取范围、消息墓碑）只在 `readable.py` 拼一次，关键词与派生文本检索、
    时间线、上下文与会话导出都从它取（语义检索查向量表、`derived list` 查派生文本表，按各自的列滤同样几项）；删除 `search.chat_filter` / `not_tombstoned` / `tombstone_filter`。
  - 「一个会话在 `index.db` 的哪些表里」只在 `chat_copies.py` 登记一次，计数、删除、核查、给孤儿行立碑、退化 id 改回真名都遍历它；
    `tests/test_chat_copies.py` 对着真实 schema 逐表核对，加了表没登记就红。此前这份清单在 6 处各写一遍。
  - 一趟导出交回一份 `export.ExportResult`（新插入 / 挡下 / 处理过的行数、被跳过的消息库、撞上的漂移），MCP、CLI 与 `sync` 读同一份；
    `run_export` 的四个回调参数删除。「坏一个消息库就跳过、全坏才报错」只写在 `reader._skip_bad` 一处。
  - 打开索引按用途选入口：查询用 `store.reading()`（不建库、不迁移、错误统一翻译），「索引还不存在」由 `store.require_index()` 说。
    命令行、MCP 与工作台不再各自先判文件、各自套只读作用域；一次检索里共用的连接按打开方式分开，只读连接不会被当成迁移过的用。
  - 数据目录里有哪些产物只有一份清单 `private.HOME_ENTRIES`，路径一律走 `private.home_path`；六把跨进程文件锁共用 `private.file_lock`。
    别处自己拼路径或直接取 `flock`，`tests/test_home_manifest.py` 会红。
  - 「这个分片里没有更早的消息」的翻页提示从 `reader` 搬进 `shard_hints.ShardHints`：一个实例就是一个进程的记忆，五个模块级全局与两把锁
    收进实例，`purge` 不再从 `reader` 借函数。`shard_hints.json` 的格式不变。
  - 「删之前扫出删不干净的条目、删的时候不跟随链接、删完看名字还在不在」收进 `destroy.py`，按范围 / `--all` 与 `--chat` 两条销毁路径共用；
    此前各写一遍，判据已经有一处不一致（上面那条）。
  - 路径在不在、是什么，全包不再直接问 `pathlib`（它的答案随 Python 版本变）：销毁与写入闸门这类判不出来就要停下的问 `strictfs.py`，它判不出来就抛；
    进不去也算没有的问 `os.path`。绕过去的写法 `tests/test_strictfs.py` 会红。
- **测试**：6 条用例不再依赖本机时区。从 worktree 里 `git push` 时，门禁里的用例不再改到本仓库自己的 git 配置与索引
  （曾把 `core.bare` 改成 true，还写进一个假的提交身份）。

### 0.7.0：全面质量提升（2026-12-21）

- 版本号 `0.6.1` → `0.7.0`，发布说明与升级步骤见 [RELEASE_NOTES_0.7.0.md](RELEASE_NOTES_0.7.0.md)，各阶段审计报告见
  [docs/audit/quality-*.md](audit/)（总报告 [QUALITY_REVIEW_FINAL.md](audit/QUALITY_REVIEW_FINAL.md)）。

- **破坏性 / 可感知变更**：
  - 导出产物按账号分目录（[ADR-0004](adr/0004-account-scoped-artifacts.md)）：`{out}/acct-<哈希16位>/{chat_md5}/…`，朋友圈与会话总目录同理；
    旧布局不读、不改、不删，只在导出 / `status` 中提示，需手工迁移（INSTALL §8.2）。导出类结果的 `out_dir` 现为账号目录。
  - `purge --chat` 默认只清一个账号；跨账号须显式 `--all-accounts`；dry-run / `--yes` / `--undo` 同一范围。
  - 范围类参数的空串 / 全空白 / 空列表一律报错（CLI 退出码 2、WebUI 400、MCP error），不再被当作「不限」而扩大范围。
  - 检索：`truncated` 只表示命中没给全（片段截短改由 `snippet_clipped` 表示；语义一路「窗口外还有」只记 `window_exhausted` /
    `candidates_capped`）；`candidates` 是窗口内下界；OCR / ASR 命中带 `matched_in` 与片段前缀，人工校正另带 `corrected`。
  - 分页（[ADR-0005](adr/0005-same-second-pagination.md)）：`search_history` / `get_message_context` / `get_recent_messages` 同一秒或单条超预算时给复合游标
    `next_cursor`（+ `over_budget`、`content_range` 分段）；页尾在秒边界时仍给 `next_before_ts`；同秒内顺序固定为 `local_id` 降序。
  - 0 命中时 MCP 附 `index_state`（no_index / unavailable / building / account_not_imported / incomplete / imported）与提示，替代「本地索引为空」；
    `usecases.index_ready()` 删除。CLI 检索 0 命中时在 stderr 打印同源说明。
  - 返回值去重：限定 contact 时 `chat_id` 只在顶层；私聊里对方的 `sender`（等于会话显示名）省略；`semantic_search` 命中改用 `when` 与合并的 `sender`。
  - 任务注册表读不出时 `get_task_status` 报错（不再答空 / 未知任务），销毁类操作拒绝执行（fail closed）。
- **数据保护**：新增 `retention.py`（索引内数据分类与重建能力单一来源）；`purge --index` / `--all` 预览与直接执行列出会丢失的人工记录（读不出显示「未知」），
  `--parts` / `--extras` 提示源库已删、读不回的消息；全仓「删索引当修复」的提示改为 `errors.INDEX_REPAIR_HINT`；新增 `manual export / verify / import`。
- **正确性**：切号后写入 / 导出 / 重建 / 销毁前现探当前账号；检索候选窗口取满时不再误报「没截断」；FTS 失同步退回扫描并给降级说明；向量落后给 `semantic_stale`；
  `fit_axes` 不再假设单调（全量放得下时不再少给）；`get_recent_messages` 按整份序列化判定预算（含按天分组外壳）；进度上报写盘失败不再把已提交的长任务记为失败；
  `run_export` 起手读故障收口为项目异常；读不出名册时检索遮盖响亮失败（不再漏遮他人的自定义微信号）；用例层读索引被锁时不再提示「可能损坏」。
- **终审修复**（[A](audit/quality-10-review-a-fixes.md) / [B](audit/quality-10-review-b-fixes.md)）：`purge --chat` 拒绝删除落在微信容器内或经符号链接账号目录的会话目录；
  `manual import` 按销毁时刻判定（墓碑 `excluded_at` 对比消息 create_time / 主张 created_at），不复活被销毁的内容、也不丢销毁之后新建的人工数据；
  ANN 残留重跑可收敛；`--all-accounts` 按磁盘枚举 `media/acct-*/<会话>`；备份逐列类型校验、孤儿证据跳过计数；
  成功的整账号导出清掉 `index_state` 的 `incomplete`；`semantic_search` 整份响应按预算裁剪；目标分页时 hint 指向可执行的续读；
  游标篡改 / 偏移错位校验，`cursor=""` 视为未给；合成测试默认把微信账号目录根指向不存在的临时路径。
- **终审 C**（[报告](audit/quality-10-review-c-fixes.md)）：非销毁登记遇到损坏的 `tasks.json` 先改名留底为 `tasks.json.unreadable` 再建新表，不再直接覆写
  （别的进程的在飞记录不会被抹掉）；留底在时 `purge` 仍拒绝、`doctor` 报出；注册表读不出来时 `get_task_status` 只答本进程自己的任务；
  进度上报写失败不再丢 `skipped` / `degraded` / `processed`；显式 `--account` 不再清账号缓存；旧布局识别只认 32 位 hex 目录。
- **性能**：工具定义估算 token −4.9%；`bench_media_budget` 完整序列化 457 → 约 426 次、耗时约 −33%（门槛 600 未变）；`wechat-reply` 改渐进读取。
- **架构**（[ADR-0006](adr/0006-module-boundaries-phase06.md)）：`cli.main` 拆为 `build_parser` / `_check_purge_args` / `main`；预算取舍 `_fit_ordered`、回填排除 guard、用例层异常翻译各收成一处。
- **测试与 CI**：修复 4 处静默失效的断言；新增合成全流程 e2e、CLI / MCP / WebUI 一致性、固定种子性质测试；CI 新增 `package` 任务与
  `scripts/check_package.py`（版本一致性、`uv build`、包内容、隔离安装冒烟）。
- **文档**：README 重排；INSTALL 区分项目 venv / 全局工具 / MCP 运行环境，补兼容性矩阵、升级 / 卸载 / 备份恢复；新增 Issue / PR 模板；
  语义检索安装提示不再指向不存在的 PyPI 包。

### 0.6.1：sudo 引导修复（2026-12-20）

- 版本号 `0.6.0` → `0.6.1`。

- **修复**：`sudo … agent-wechat bootstrap` 在数据目录已存在时被属主闸门拒绝（「数据目录不归当前用户所有」）。属主闸门（`private._tighten_home_mode` / `_tighten_owned_fd`）此前只认 euid，sudo 下即 root；现在以 root 跑在 sudo 下时也认 sudo 发起者（`private.sudo_caller_uid`，`account._owner_uid` 改用同一判据），其余属主与非 root 进程照旧拒绝。
- **文档 / 提示**：引导命令由 `sudo uv run agent-wechat bootstrap`（会在仓库里建出 root 属主的 `.venv`）改为 `sudo PYTHONDONTWRITEBYTECODE=1 ~/.local/bin/agent-wechat bootstrap`（不让 root 留下 `__pycache__`）；INSTALL §2.1 全局安装改标为 bootstrap 必需，缺缓存提示补上 `uv tool install` 前置步骤；自定义数据目录的重跑提示同步。

### 0.6.0：架构深化·收起 usecases 包级查名 seam（2026-12-18）

- 版本号 `0.5.0` → `0.6.0`，发布说明见 [RELEASE_NOTES_0.6.0.md](RELEASE_NOTES_0.6.0.md)。

- **接口**：删除 `usecases._core` 的 `pkg_call` / `pkg_context` / `pkg_clamp_limit`；子模块互调改经定义模块属性（`_core.ChatContext` / `_core.clamp_limit` / `_core.collect_degradations` / `uc_media.message_media`），`build_vector_index` 直呼同模块 `start_vector_build`；`usecases/__init__.py` 保留公开重导出面，删除 `_decode_extra` / `_state_of` / `_voice_keys_for` 测试私有导出；删除 `usecases.media._voice_keys_for` 包装，`message_media` 直呼 core `media.voice_body_keys`。
- **测试**：移除 154 处包级 `monkeypatch.setattr(usecases, ...)` 与字符串/子模块形式，改搭合成数据（真实加密库 / `index.db` / 合成媒体文件）跑真实 core + usecases；不引入新的 core 行为替身（原故障注入保留）；删除两条纯包级查名机制测试。`scripts/bench_media_budget.py` 改合成索引 + `cProfile` 统计 `MessageMediaResult.head` 调用（门槛 ≤600，实测约 457 次）。
- 文档与版本：新增 `docs/adr/0003-usecases-module-seam.md` 与 `docs/RELEASE_NOTES_0.6.0.md`；更新 `CONTEXT.md`「入口用例」与 `ARCHITECTURE` / `README` / `CHANGELOG`；版本 `0.5.0` → `0.6.0`。

### 0.5.0：架构深化·MCP 响应预算与传输形态深 module（2026-12-18）

- **模块**：新增 `mcp_budget.py`，收拢预算常量 `OUTPUT_TOKEN_BUDGET` / `OUTPUT_CHAR_BUDGET`、估算 `token_centi` / `est_tokens`、裁剪 `fit_budget` / `whole_second` / `fit_axes` + `Axis` / `truncation_hint`，以及响应形态助手 `for_agent` / `when` / `compact_text` / `group_days` / `slim_message` / `slim_hit` / `slim_contact` / `fold_self`；`mcp_server.py` 不留旧名转发，调用点、测试与 `scripts/mcp_bench.py` 改向 `mcp_budget`。详见 [ADR-0002](adr/0002-response-budget-module.md) 与 [RELEASE_NOTES_0.5.0.md](RELEASE_NOTES_0.5.0.md)。
- **预算裁剪**：所有裁剪统一按最终发给 Agent 的形态（`for_agent` + 紧凑 JSON）度量；`get_message_media`（messages 3 / unanswered 1）与 `get_message_parts`（parts 3 / extras 2 / unanswered 1）改由 `fit_axes` 做权重和最大的多轴精确最优裁剪（并列按轴顺序优先，主内容至少 1 条），删除 parts 的手算 JSON 片段/前缀和与 media 自带 `_fits`。`bench_media_budget --check` 的完整序列化次数门槛 80 → 600（500 keys 实测约 458 次、约 160 ms；上一版二分约 21 次，更早逐条递减约 248 次）。
- **输出契约**：八个可截断工具恒带 `truncated: bool`；检索类 `total` 恒为本次返回条数；体积预算截断的 `hint` 统一以「结果过大，已截断：」开头，`get_recent_messages` / `search_messages` 截断时补充 `hint`，`semantic_search` 的翻页提示同步。
- 测试与文档：新增 `tests/test_mcp_budget.py` 直测估算/度量/两轴与三轴穷举对照/并列打破/最小保留；更新 `test_mcp_server.py` / `test_point_read_budget.py` / `test_eighth_round_perf_media.py` 等；`CONTEXT.md` 新增「篇幅预算」词条；新增 `docs/adr/0002-response-budget-module.md`、`docs/RELEASE_NOTES_0.5.0.md`；同步 `ARCHITECTURE` / `MCP_EFFICIENCY` / `TOOLS` / `README`；版本 `0.4.0` → `0.5.0`。

### 0.4.0：架构深化·私有产物安全深 module（2026-12-17）

- **破坏性变更**：`agent_wechat.paths` 删除，改为 `agent_wechat.private`（路径常量与推导 + 容器/位置写闸门 + 私有文件族/目录树加固 + 原子写 + 追加原语同住一个 module，旧位置不留转发）；`errors.ContainerWriteRefused` / `errors.OutDirRefused` 删除，安全/策略拒绝统一抛 `errors.PrivateArtifactRefused`；`open_append_private` 补齐属主校验（`O_NOFOLLOW` + `fstat` 属主 + `fchmod 0600`）。详见 [ADR-0001](adr/0001-private-artifacts-module.md) 与 [RELEASE_NOTES_0.4.0.md](RELEASE_NOTES_0.4.0.md)。
- **收敛**：新增 `private.harden_file_family(base, *, label)`、`private.ensure_tree`、`private.safe_part`；删除 `store._harden_db_perms`、`exclusions._harden_file_family`、`sync._prepare_launchd_log`、`media.ensure_tree`；数据目录位置闸门的全部拒绝（含非绝对路径、根、系统目录、主目录或其祖先、非本工具目录、不是目录、不可读）与符号链接/属主/fchmod 失败一律抛 `PrivateArtifactRefused`；`mkdir`/`open` 等真写不动 I/O 失败与库损坏仍保持调用方原错误类。
- 测试与文档：`tests/test_paths.py` 重组为 `tests/test_private.py` 并补直测原语用例；`CONTEXT.md` 新增「私有产物」词条；新增 `docs/adr/0001-private-artifacts-module.md`、`docs/RELEASE_NOTES_0.4.0.md`；`ARCHITECTURE` / `SECURITY` / `CONTRIBUTING` / `README` 同步；版本号 `0.3.0` → `0.4.0`。

### 0.3.0：第八轮全量审查·阶段 B 与发布（2026-12-17）

- 版本号 `0.2.0rc1` → `0.3.0`，发布说明见 [RELEASE_NOTES_0.3.0.md](RELEASE_NOTES_0.3.0.md)。
- 性能：稠密 FTS 命中（≥3 字）限量探针 + 最新消息窗口扫描 + `fts_fold` 过滤 + 按 id 回 FTS 取 snippet（与旧路径结果/片段逐条一致）；`get_message_media` 预算递减改为二分（500 keys 序列化 248 → 21 次，约 1070 ms → 10 ms）；`export --full` 源删除回查按 500 条一批 `IN` 查询（5000 候选 5002 → 5 次）；`messages` 新增覆盖索引 `idx_msg_chat_md5(account, chat_md5, chat_id, ts)` 加速 `chats_in_index`（旧库写连接自动建）；向量空增量构建跳过 `vec_messages`/`vec_chunks` 整表 `count(*)` 与无意义 meta 提交；CLI 拆出轻量 `retrieval_modes.py` 并惰性导入 `decrypt`（`import agent_wechat.cli` 约 128 → 18 ms）。
- 基准与门禁：新增 6 个独立合成基准脚本 `scripts/bench_search_dense.py` / `bench_media_budget.py` / `bench_export_full.py` / `bench_chats_index.py` / `bench_vector_incremental.py` / `bench_cli_import.py`（均带 `--check`），`scripts/check_bench.py` 作为 `scripts/check.sh` 第 ⑥ 步运行。
- spike：`ruff`（F）与 `pyright`（basic）覆盖 `src` 与 `spike`，新增 `tests/test_spike_tools.py`（合成数据测试 spike 纯函数/清理逻辑），随默认 pytest 门禁运行。
- 文档：`CONTRIBUTING` / `SECURITY` 同步门禁步骤；新增 `docs/RELEASE_NOTES_0.3.0.md`；README 版本号与 docs 目录树更新。

### 第八轮全量审查·阶段 A（2026-12-17）

- 安全：只读入口（`store.readonly_scope()`）打开索引前同样过数据目录位置闸门（只校验、不建目录不改权限），提示缓存落盘前也过同一闸门；`launchd` plist 增加 `Umask=0o077`，`schedule install` 预先以 0600 创建/收紧两个 launchd 日志；索引库与排除清单文件族的权限收紧改为 fail-closed（`O_NOFOLLOW`、校验属主、`fchmod` 失败翻 `IndexUnavailable`），可写 `exclusions.standalone()` 退出前同样收紧文件族；`security/scan.py` 只跳过仓库根的 `uv.lock`，并扫描文件相对路径（`scan_repo` 与 diff 新侧路径）中的形状泄漏；`spike/phase03/acceptance.py` 改 0700 临时工作目录并保证 `finally` 清理，`spike/probe_keyinfo.py` 临时快照目录清理移入 `finally`。
- 正确性：`contact.db` 缺失/解密失败/无权限时 `recent` 与 `chat export` 回落（发送者保留 wxid、显示名回落 chat_id）并记降级，不再整体失败；`purge --chat` 目标解析连接加载 sqlite-vec，向量表存在而扩展加载失败时明确拒绝，孤儿向量账号不再漏删；`bootstrap` 的 `mkstemp` 失败与 `paths.mcp_out_roots` 的 `expanduser` 失败翻成项目异常；`tasks.status` 排序容忍非整数 `started_at`；`purge --chat` 只读路径（计划/核查/目标解析）遇旧 schema 提前以 `PurgeRefused` 拒绝并提示 `export --full` / `sync` 重建，不写库不迁移。
- 文档校正：`USAGE` / `FAQ` / `TROUBLESHOOTING` / `SECURITY` / `ARCHITECTURE` / `README` 同步 `is_self` 口径、五条重建路径、`doctor --account` 显示范围、`msg_extras` 值过滤、五个 `--out` 例外与 `spike/`、`docs/audit/` 说明。

### 第七轮全量审查（2026-12-17）

- 安全：`launchd_plist` / `schedule_install` 先过数据目录位置闸门与两个日志路径的容器写闸（`StandardOutPath` / `StandardErrorPath` 由 launchd 在进程启动前打开，绕得过 Python 写闸门）；`msgextra` 白名单属性的值补上 `appmsg` 字段表同一套凭据过滤（属性 / XML 标记、长 Base64 块）与 2000 字符上限；`chat_export` 的会话目录名改用 `messages.chat_md5` 派生并校验单段形态（索引列被改坏为 `../` 或绝对路径时不逃出导出根）；工作台 `/api/diagnostics` 的 `engines.*.error` 同样走 `_scrub_abs_paths`。
- 正确性：`purge --chat` 删除提交后 `vector.drop_ann` 抛 `ContainerWriteRefused`（非 OSError）不再中断后续导出物删除与核查；`vector.apply_dirty` 的失败记账与向量数不足分支的 `sqlite3.Error` / `OSError` 统一翻成 `IndexUnavailable`，`build_index` 外层同样接 `OSError`；`get_message_parts` 的 `unanswered` 受篇幅预算约束（超预算时截短并给 `omitted_unanswered` 与 `truncated`）；`media.ensure_tree` 返回解析后的绝对路径（`~` / 相对路径建出的目录与写入路径一致）。
- 行为：`chat index` 省略 `--account` 且微信未运行时回落索引里已有的账号（唯一一个就用，一个都没有按 md5 标签回落，多个账号报错并列出候选）；`purge --chat` 的计划（`plan_chat`）/ 核查（`verify_chat`）/ 目标解析（`purge_chat_targets`）与 `--undo` 预览改走只读作用域（不建 `exclusions.db`、不迁移、不改权限；只读 ATTACH WAL 库可能留下空的 `-wal` / `-shm` 辅助文件）。
- 文档校正：`TOOLS` / `SECURITY` / `USAGE` 改正 `chat index` 的缺索引回落与账号解析、互斥范围（含落在数据目录内的自定义 `--out`）；`USAGE` 补 `chat index` 只接受 `--out` / `--account`；`USAGE` 补 `purge --parts` 的受影响账号口径（含仅主向量受影响的账号）与 ANN 核查范围；`TOOLS` / `USAGE` / `CONTEXT` / `SECURITY` 的互斥任务 kind 名单补派生编辑 / 删除与事实记忆写操作；`USAGE` / `TOOLS` / `SECURITY` 同步 launchd 位置闸门、`get_message_parts` 的 `omitted_unanswered` 与 `extras` 值过滤；`DATA_MODEL` 补 `purge --parts` 删 ANN；`cli` / 测试注释对齐 `purge --chat` 写锁时机。

### 第六轮全量审查（2026-12-16）

- 安全：`AGENT_WECHAT_DENY` 下 `search_messages` 对显式输入的 username（大小写不敏感匹配）只用用户原样输入回显，且不刷新名册；`message_context` 跨拒读会话的 `msg_key` 按「不属于该联系人」/通用拒读文案报错，不回显被拒会话的规范 `chat_id`；`derived.delete_derived` 拒读文案同样不回显 `chat_id`；工作台错误脱敏补容器 bundle 根；LaunchAgent 安装 / 卸载对 `~/Library/LaunchAgents` 目录过容器写闸门（卸载也可删悬空符号链接）；数据目录标记补 `exclusions.db-journal`；`tasks._file_lock(create=False)` 不再重建被 purge 删掉的锁文件；`keys._cache_lock` 统一走 `open_append_private`（`O_NOFOLLOW|O_APPEND` + `0600` 收紧已有锁）。
- 正确性：向量嵌入推理 / 查询异常（含注入的 embedder）统一翻成 `VectorError`，构建与 hybrid 检索降级契约恢复；`extras rebuild` / `appmsg rebuild` 改为按批短事务提交并释放写锁（每批判据读与写入仍在 `BEGIN IMMEDIATE` 下，TEMP 表 `sid_map` 跨提交保留）；`get_message_media` 篇幅预算计入固定信封字段与 `unanswered`，超预算时截短 `unanswered` 并给 `omitted_unanswered` 与 `truncated`；`derived.add_claim` 证据存在性查询按 `store.KEYS_BATCH` 分批；`store.chats_in_index` 按 `chat_md5` 归并同一会话的真名与退化 `md5:<hex>` 形态，规范 id 优先真名；`purge --parts` 的 ANN 核查只查本次受影响账号，不再把别的账号早先留下的旧 ANN 残留误报成本次残留。
- 文档校正：索引库损坏 hint 与 `DATA_MODEL` / `USAGE` 的备份、文件族说明补 `-journal`；`USAGE` 改正 `purge --chat` 写锁（每条待删记录开始写墓碑前取 `BEGIN IMMEDIATE`）与名字选择规则（唯一候选且任一名字字段整串相等）；`FAQ` 的朋友圈评论表情命令改为 `moments export --with-media`；`TOOLS` 补 `get_message_media` 的 `omitted_unanswered`。

### 第五轮全量审查（2026-12-16）

- 安全：`purge --all` 与数据目录闸门要求顶层存在**真实普通文件**型标记（同名目录 / 符号链接不算；只剩 `media/`、`models/`、`tmp/` 等通用目录时拒绝整树删除）；`exclusions.standalone()` 统一检查文件族符号链接（含 `-journal`）与容器 fail-closed，只读调用以 `mode=ro`/`query_only` 打开（`--undo --yes` 才走可写）；索引库与排除清单文件族纳入 `-journal`；`AGENT_WECHAT_DENY` 下展示名 / 备注 / 昵称唯一解析到被拒会话时按 `ContactNotFound` 处理，显式 chat_id / username 仍 `ScopeDenied` 且只回显用户输入；同步日志与各锁文件改用 `O_NOFOLLOW|O_CREAT|O_APPEND` + `0600` 并收紧已有文件；工作台错误脱敏同时替换解析后的数据目录 / 微信根。
- 正确性：`media rebuild-refs` 每批提交释放写锁（排除判据与写入仍在同事务）；语音 `VoiceInfo.create_time` 为 NULL 时归 0（`month_of` 捕获 `TypeError`，`exported_path` 同步归一化）；派生候选与 `list_derived --chat` 覆盖真名与退化 `md5:<hex>` 两种形态；空账号 `purge --chat` 目标跳过向量状态 / ANN 处理；`chat index` 数据目录不可解析时翻成 `HomeUnavailable`。
- 优化：1–2 字检索跳过必然无命中的 trigram FTS，避免 FTS 结构不完整时跳过短词索引；`get_message_parts` 预算改为预序列化分段计分（避免 O(n²) 重复 `json.dumps`）；`list_contacts` 配置 DENY 时按有界窗口取数；`chat_export` 批量调用 `message_media` 复用已解析会话；文档门禁补硬限制常量与审计行数上界对账。
- 文档校正：`purge --chat --undo` 的恢复行为（水位线缺失时普通 export 重扫，否则靠历史回看或 `export --full`）同步到 CLI / USAGE / store 注释；FTS 自愈与 schema 迁移限定为写连接（只读入口跳过）；FAQ 补朋友圈评论表情的网络例外；USAGE 修正相对 `AGENT_WECHAT_HOME` 与 `purge --chat` 名字规则；TOOLS 补 `schema_notes` 在排除清单缺失时的口径；CONTRIBUTING 同步 pre-commit 实际步骤。

### 第四轮全量审查（2026-12-16）

- 安全：CDN 主机白名单（贴纸与朋友圈）先校验主机字符——拒绝 `%`、反斜杠、非 ASCII、控制字符/空白、首尾点与非法标签，封堵 `127.0.0.1%00.tc.qq.com` 之类绕过；`AGENT_WECHAT_HOME` 彻底收紧：拒绝用户主目录及其祖先，已有目录只认专属文件型产物（`media` / `tmp` 等通用目录名不再单独作凭据），属主不符或权限收紧失败即报错；索引库/排除清单文件族与 `HOME/tmp`、同步锁/日志、派生/向量/任务/密钥/提示缓存锁、模型缓存与近似索引目录在打开/写入前过容器写闸，数据库文件族拒绝符号链接、`_harden_db_perms` 用 `O_NOFOLLOW` 防跟随；`list_contacts` 与 `need_confirm` 顶层补 `untrusted: true`，并按 `AGENT_WECHAT_DENY` 过滤联系人/候选（候选全被拒按 `ContactNotFound` 处理）。
- 只读边界：CLI 只读查询（`search` / `retrieve` / `context` / `semantic` / `media locate` / `derived list|search|show` / `memory list|show` / `chat index`）统一进入 `store.readonly_scope()`，缺索引报 `IndexMissing`，不建库、不迁移、不补建 `exclusions.db`。
- 正确性：`chat index` 统计排除墓碑消息，索引库不存在时不再解析账号（按 md5 回落）；`purge --parts` 对只有主向量受影响的账号也换 ANN token；派生文本/记忆写入口（`edit_derived` / `delete_derived` / `add_claim` / `set_claim_status` / `delete_claim`）登记 `tasks.claim` 与销毁互斥；`appmsg rebuild` 事务体内裸 sqlite/OSError 统一翻 `IndexUnavailable`；`ensure_tree` 的根目录打开/关闭错误也翻为 `MediaOutputError`；FTS 批量首次导出被中断时降级文案区分「进行中」与「需重跑导出修复」。
- 优化：`store.resolve_msg_key_map` 批量短键按 `(local_id, create_time)` 建索引，不再逐行×整批重复 `split_key`；导出管道复用 `_decode_row` 的解压结果，图片/视频与 appmsg 不再二次 zstd 解压；`recent` 仅在确有贴纸时才读取/解密 `emoticon.db`。
- 文档校正：`TOOLS.md` §1 `schema_notes` 计数口径、§2/§3 `untrusted` 与 DENY 候选过滤、§11 临时写入说明、§14 `search_messages` 的 `msg_type`；`get_message_context` 平铺/完整日期描述；`MCP_EFFICIENCY.md` §6 `cursor` 参数名与当前描述体积；`SECURITY.md` / `USAGE.md` / `INSTALL.md` 同步新闸门与 CLI 只读口径。

### 第三轮全量审查（2026-12-16）

- 安全：非文本引用的内层 appmsg 标题过滤凭据/XML 形态并截到 500 字；`get_message_parts` 顶层补 `untrusted: true`；`AGENT_WECHAT_HOME` 拒绝系统/共享目录与已有无关非空目录；`_atomic` 改为持有 fd 写入并在换名前核对 inode，`media.ensure_tree` 改为 dir_fd 逐级建目录、校验属主并强制 0700；`purge --chat --undo`、`purge --excluded` 与 `logs clean` 补数据目录/容器位置闸门，`--undo --yes` 与在飞任务互斥；工作台派生删除补 `AGENT_WECHAT_DENY` 与可选 `account` 校验。
- 只读入口：MCP 六个只读工具与工作台 GET 进入 `store.readonly_scope()`——不建库、不补建 `exclusions.db`、不跑 schema 自愈/迁移、不改权限；`vector` 建表/迁移同样跳过，旧 schema 需先 export/sync 升级。
- 正确性：媒体/会话导出/按消息媒体与解析/检索区间在索引库缺失时不再静默建空库并谎报 0 条；`get_message_parts` 预算按实际输出计入固定字段与 `extras`，超预算分别给 `omitted_keys` / `omitted_extra_keys`；`get_message_context` 显式空 `contact` 不再跳过归属校验；省略 `account` 的向量构建（MCP/CLI）在索引不存在时报 `IndexMissing`；`chat index` 的自定义 `--out` 落在 `HOME_DIR` 内时也登记任务互斥；派生/记忆 CRUD 的裸 sqlite 错误统一翻成 `IndexUnavailable`；`purge --parts` 对只有主向量受影响的账号也作废 ANN；删除前在事务内强制确认 FTS `secure-delete`；CLI `media locate` 打印 `unanswered`。
- 优化：`chat_export` 全程复用一条共享索引连接（`store.shared_scope`，覆盖检索、parts/extras 与各批媒体探测）；`chat_index` 只把磁盘上实际存在的会话 `chat_md5` 分批传入 SQL，不再对整个账号做无谓的 `GROUP BY`。
- 文档校正：`purge` 重建代价文案、README 明文 HTTP 描述、`hybrid` 无向量时两路说明、`get_account_status` 计数单 SQL、FAQ 清理范围、`get_message_parts` 的 children / extras / untrusted 口径。

### 全量审查修复（2026-12-15）

- `recent` 的 `before_ts` 翻页与排序把源表 NULL `create_time` 按 0 处理（与 `_decode_row` 同口径），不再漏掉这些消息。
- `sync` 的终态写入留在任务登记与全局同步锁之内，避免与 `purge --all` / `--index` 竞态时把已删的索引库建回来或覆盖 `sync_state`。
- `media export` 只导图片时也以只读连接读 `media_refs` 计 `image.missing`（此前恒 0）；索引库不存在或读不了时记 0 并在 `degraded` 说明。
- `chat index` 在索引库不存在时不打开只读库、不重建 `index.db` / `exclusions.db`，回落 `md5:` 标签；同一会话同时有真名与退化 id 时标签优先真名。
- `get_message_parts` 未回填但已有位置/名片答案时不再提示 `appmsg rebuild`。
- `purge --chat` 一并删除该会话的导出水位线（`watermark`）与回看游标（`audit_cursor`）行并纳入核查计数；下次同步重扫该会话，旧行由墓碑挡住。全局的 `aux_backfill` 游标不动。
- PNG 完整性判定要求完整的 12 字节 IEND chunk；朋友圈下载忽略无法解析的 `Content-Length` 头；会话导出有媒体块时不再重复印 `[image]` 等占位文本；检索片段定位优先按查询词而非正文自带 `【…】`。
- 坏 zstd 帧在 `raw_contents` / 回填扫描里记为 `message_content` 降级（此前记为 `messages`）；派生文本 FTS 查询接住损坏库的 `DatabaseError`；位置/名片与 appmsg 回填用 `store.begin_immediate` 统一翻译锁错误。
- 两轴审查收尾：`search_messages` 抽出 `_routes` 去重判断；`tests/test_mcp_round8.py` 补恰好 10 个时 `total == 10` 断言与 CLI 截断提示用例；`docs/TOOLS.md` 补 `need_confirm` 截断的续取口径与 `next_offset`。
- 安全加固（第二轮审查）：`media.ensure_tree` 在建目录 / chmod 前拒绝解析后落进微信容器的根（覆盖默认 `media` / `moments` 或显式 `out_dir` 是容器符号链接）；`purge --chat` 在计划与执行前检查 `media/` 导出根不得解析进容器；索引库 / 排除清单文件族回收紧为 `0600`（符号链接的 HOME 目标为 0755 时也不暴露）；`atomic_write` / `atomic_copy` 写前清扫同目标的死进程 tmp；工作台 `/api/diagnostics` 对 `sync_state.error` 脱敏路径。
- 并发与错误契约（第二轮审查）：`derived.ingest` 先登记再拿文件锁、索引读写失败翻为 `IndexUnavailable`；`media_export` 先登记再碰数据目录 / 索引库；`store.open()` 异常路径回滚失败不掩盖原异常。
- 优化：`store.counts()` 三次全表扫描并成一次；`message_media` 只取用到的列并把 account 条件下推到 SQL；短 `msg_key` 批量解析（`store.resolve_msg_key_map`：短键按批查 messages，仅未命中的按会话 md5 前缀扫旁表，沿用逐键语义与歧义拒绝）；`search()` 与 `_body_match_rows()` 的正文选路（FTS / 短词索引 / LIKE 兜底）抽到共用 `_body_route`。
- 文档校正：`media/` 重建是「从本机重新导出、历史媒体可能已缺失」（不是联网重抓）；`export_chat` / `export_chat_media` 不同根时媒体块退回占位而不是死链。

### MCP 第八轮优化（2026-12-14）

- **MCP 接口变更（仅加法）**：`need_confirm` 候选被截到前 10 个时不再静默：信封另带 `total`（命中总数）、`truncated: true` 与 `hint`（用更完整的名字或 username 重试，或 `list_contacts(query=该名字)` 翻看其余）；≤ 10 个时形状不变。CLI 的 stdout 候选列表不变，stderr 说明行截断时补「共 N 个，只列了前 10 个」。`usecases.NeedConfirm` 新增带默认值的 `total` 字段（`ChatContext.resolve` 恒记命中总数，仅 `truncated` 属性按是否多于候选数判定）。
- **MCP 接口变更**：`search_messages` 在 hybrid 下，若全部命中只来自同一路（没有向量索引的默认态，只有 keyword），不再给每条重复的 `sources` / `ranks`；出现 ≥ 2 路时仍全部保留。全部命中多路但被响应预算截断后只剩一路时，也对返回切片省略（`truncated: true`）。合成基准上默认 hybrid 20 条 2,559 → 2,192 估算 token（−14%）；歧义「同事」调用多 76 token（说清共 19 个、只列了 10 个）。工具定义体积不变。
- `scripts/mcp_bench.py` 新增 `search_messages#hybrid` 与 `get_recent_messages#ambiguous` 用例。审计结论：服务端延迟已在 0.1–13 ms，固定开销约 3.2k token，本轮只修这两处动态浪费 / 缺陷。详见 [MCP_EFFICIENCY.md §16](MCP_EFFICIENCY.md#16-第八轮候选截断不再静默hybrid-单路命中省掉-sourcesranks2026-12-14)。

### MCP 第七轮优化（2026-12-14）

- **MCP 接口变更**：`list_contacts` 的 `contacts` 与各工具 `need_confirm` 的候选只列有值的键，`nick_name` 与 `display` 相同时省略，`kind` 为 `direct` 时省略（没有 `kind` = 私聊）；`remark` 非空就保留（有没有备注是区分同名联系人的信息）；`username`、`display` 恒在。CLI 输出不变。默认 20 条的 `list_contacts` 约 958 → 738 估算 token（合成名册里每项都有备注，保留 `remark` 后比此前的 583 多一些）。
- **MCP 接口变更**：`get_task_status` 只发文本块，不再广播 `outputSchema`（约 216 字符，折合约 55–85 token，取决于估算口径）、不再附 `structuredContent`；没有任务时返回一个内容为 `[]` 的文本块（此前零块）。参数校验错误信封同样不带 `structuredContent`。
- 名字解析（`reader.resolve_chat`）的小写索引按 contact.db 签名缓存，真机规模的联系人表上每次约 3.2 → 0.55 ms（`scripts/mcp_bench.py --resolve`）；结果与顺序不变。联系人行与名字索引存在同一条缓存条目里，不会拿别的签名下读到的行去配索引。
- `search_history` / `search_messages` 一次调用内共用一条索引库连接（`store.shared_connection`），事务语义不变。`semantic_search` 没有套这层：它在用例里只开一次库（名册刷新），向量检索用自己带扩展的连接，共用不会少开。`get_message_context`、媒体与解析类调用在基准上各快约 2–3 ms，来自名字索引缓存（它们都要解析联系人名），与共用连接无关。
- `get_task_status(wait)` / `export_full_history(wait)` 在本进程的任务结束时立即返回（此前最多多等一个 0.5 s 轮询间隔）；全量重导基准 1.02 s → 0.59 s。
- 工具描述去掉与 server instructions 重复的 `truncated` 含义等说明，instructions 新增一条 `truncated` 总则，并删去原先的选工具总则「近况用 get_recent_messages，完整原文用 search_history。查命中会话用 search_messages(mode=keyword,limit=1) 看 chat_hits 和 chats_complete」——这些指引现在只在各工具自己的描述里（`get_recent_messages` 的「读近况」、`search_history` 的「完整原文」、`search_messages` 的「keyword、limit=1 列会话」及 `chat_hits` / `chats_complete`）。详见 [MCP_EFFICIENCY.md §15](MCP_EFFICIENCY.md#15-第七轮优化联系人瘦身名字解析连接与等待开销2026-12-14)。
- 复核后的修正：① 名字索引与它索引的联系人行放进同一条缓存条目，一起建、一起存（此前索引挂在读取时的签名下、行可能来自更早的签名，行数相同但重排改名时会错配）；`resolve_chat` 返回的是副本。② `store.shared_connection` 内的块出口若连接仍在事务中（提交失败而调用方吞掉异常，如 `_refresh_roster`）会回滚，回滚也失败则关掉并摘掉这条连接，未提交的写入不再漏进下一个块。③ `list_contacts` 保留非空 `remark`（见上）。④ 文档里 `outputSchema` 的体积、共用连接与名字索引各自的收益、`get_task_status` 空列表一行的标注都已更正。

### 修复（2026-12-14）

- `purge --chat`：用户名不带 `wxid_` 前缀、又是别的用户名子串时，输入完全相同的用户名也一直要求确认、删不掉，现已直接选中。
- `search_messages`：命中不再带原始 `sender_id`（多半是 wxid，绕过片段遮盖）；分辨同名群成员请用 `get_message_context`。
  `search_history` 仍保留群消息的 `sender_id`：它返回的本来就是未遮盖的完整原文，`sender_id` 不构成新披露，还能分辨同名群成员。
- **MCP 接口变更**：`get_recent_messages` 的 `messages` 改为按天分组的列表 `[{"date": "YYYY-MM-DD", "messages": [{"when": "HH:MM", …}]}]`，组内每条的 `when` 只写 `HH:MM`；`get_message_context` 的 `at` 用「组的 `date` + 空格 + 条目的 `when`」拼出。此前每天第一条带完整日期、其余只写 `HH:MM`，模型要自己猜后面几条的日期。`get_message_context` 的 `messages` 仍平铺、每条带完整日期。
- `search_history` / `search_messages`：`chats_complete=false` 时恒带 `chat_hits_omitted`；扫描触顶、总数未知时为 `null`（此前该键不出现，与「没有被截掉的会话」无法区分）。
- `purge --chat`：用户名整串匹配忽略大小写（输入 `zhangsan` 可选中 `ZhangSan`），解析结果是库里的规范 username。
- 内部整理：`store.SENDER_EXPR` / `SENDER_JOIN` / `begin_immediate`、`search.ASCII_FOLD` 改为公开名；追加 `hint` 统一走 `messages.append_hint`（`search_history` 的截断提示现在排在已有提示之后）；新增 `messages.is_group_chat` / `keeps_msg_type`。

### MCP 跨会话检索与全量导出（2026-12-13）

- 语义检索对当页会话批量取名。联系人 SQL 出错时返回会话 ID 和降级说明。
- 全量导出成功后新增 `processed`，直接报告本次处理的消息行数。`rows` 保持原有新增计数。补充任选消息时获取前后文的操作建议。
- 增加真实离线模型基准，修正慢导出模拟未覆盖实际写入批次的问题。详见[跨客户端复测](MCP_EFFICIENCY.md#14-跨客户端复测2026-12-13)。

### MCP 第七轮效率与兼容性审查（2026-12-13）

- 保留 15 个工具和全部参数，明确仅查询时的操作边界、按需取数和工具选择。新增 Claude Code 首轮输入探针与 ToolSearch 对照评测，见 [效率报告](MCP_EFFICIENCY.md#13-第七轮独立复核2026-12-13)。
- 检索响应预算计入会话名与命中统计。群聊保留可用的发送者标识，全文命中保留系统和撤回类型。联系人 SQL 查询失败时仍返回索引结果和降级说明。
- 向量索引先查版本再判空。片段仅在原文可能包含自定义微信号时读取遮盖名册。加快大通讯录名称匹配和批量取名。
- `purge --chat` 的名字匹配有多个候选时要求确认，避免将读取侧的唯一整串命中直接用于销毁。

### 依赖与构建（2026-12-13）

- 更新锁文件中的 certifi、filelock、opentelemetry-api、Pillow、PyJWT 和 urllib3。语义检索使用 fastembed 0.9.1 及同系列后续补丁版，以兼容 Pillow 13。
- 源码包仅包含根目录的 `pyproject.toml`，排除历史实验目录里的同名文件。

### 检索、工作台与任务可靠性修复（2026-12-13）

- 工作台切换账号或会话时清空旧数据并取消旧请求。会话选择器在 SQL 限条前排除拒读会话。
- 时间线的 `next_cursor` 新增 `msg_key`，仍接受旧游标。上下文与时间线用完整键区分同秒、同 `local_id` 的跨分片消息。
- 关键词短词和派生文本命中长消息时，证据片段从匹配处附近截取。混合检索的降级提示只说明不可用的来源。
- `chat_hits` 对正文和辅助文本去重后共用 5000 条上限。统计超限或索引失同步时返回 `chats_complete=false`。
- 会话销毁的排除记录生效后，媒体查询和派生文本列表、详情、编辑立即排除相应消息。确认或争议主张时检查原始证据仍有效。
- 派生编辑和删除在写事务内检查状态。`derived ingest` 拒绝空白会话，每批只检测一次引擎和版本。
- 后台任务或同步心跳线程启动失败时释放运行状态，允许重新执行。

### MCP 第六轮效率优化（2026-12-12）

实测见 docs/MCP_EFFICIENCY.md §12。只改 MCP 返回，CLI 输出不变。

**接口变化（MCP）**

- `get_message_context` 新增 `at`（消息 `when` 的原文，`YYYY-MM-DD HH:MM`）：定位那一分钟该会话的全部消息，与 `msg_key` 二选一；`msg_key` 变为可选。目标消息带 `target: true`。
- `get_recent_messages` 与 `get_message_context` 邻居里的纯文字消息不再带 `msg_key`（非文字消息照旧带）；最近消息 50 条约省 35% token。
- `search_history`（不限会话的第一页）与 `search_messages`（keyword / hybrid、不限会话）新增 `chat_hits`（各会话全部关键词命中数）与 `chats_complete`，`chats` 覆盖其中每个会话；统计不完整时给 `hint`，会话超过 50 个时给 `chat_hits_omitted`。

**行为变化**

- contact.db 读取缓存改为 LRU（容量 64 → 256），满了只淘汰最久没用的条目，不再整份清空。

### MCP 第五轮效率优化（2026-12-12）

审计、实测与真实模型评测见 docs/MCP_EFFICIENCY.md §11。只改 MCP 返回，CLI 输出不变。

**接口变化（MCP 返回字段）**

- `search_history`：每条去掉 `ts`、`msg_type`、`sender_id`、`is_self`，自己发的 sender 写「我」；限定会话时 `chat_id` 只在顶层给一次。
- `search_messages`：去掉 `budget` 块与每条的 `ts`，自己发的 sender 写「我」。
- `get_message_media`：每条去掉 `time`（保留 `when`），不再给值为 null 的键。
- `get_message_context`：去掉 notice，顶层 `untrusted: true` 保留。
- `get_recent_messages`：`when` 按天分组（每天第一条带日期，其余只写「时:分」）。
- `search_history`（不限会话时）与 `search_messages` 新增顶层 `chats`（会话 id → 显示名）。
- `export_full_history` 新增 `wait` 参数（默认 0 = 旧行为），几秒就完的导出一次调用就能拿到结果。
- 对外广播的参数 schema 精简（可选参数不再写成 `anyOf [X, null]`），服务端仍接受 null。

**行为变化**

- 名字解析：输入与某个备注 / 昵称 / 微信号 / username 完全相同且只有一个时直接选中，不再与包含它的名字一起要求确认；昵称与微信号也参与匹配。CLI 与 MCP 一起变，`AGENT_WECHAT_DENY` 照常生效。
- 没有向量的账号做 hybrid 检索时不再导入 sqlite_vec（首调约 120 ms → 9 ms）。
- 检索结果的会话名批量读取，一页命中只读一次 contact.db。

**效果（合成库）**：工具定义约 −10%（参数 schema −33%）；`get_recent_messages`（50 条）−10%、`search_history` −16%；名字精确匹配与导出 `wait` 各省一次调用。曾试过让普通文字消息不带 `msg_key`（再省约三成），Opus 评测显示取前后文要多一次调用，已撤回。

### 第二轮全项目审查修复（2026-12-10）

同样六路审查，并专门检查上一轮修复（8c33a53）有没有引入新问题。每个缺陷先写复现测试、在旧代码上确认失败再改。

**接口变化**

- `get_message_media` 改为游标翻页：参数 `offset` 换成 `cursor`，返回 `next_offset` 换成 `next_cursor`（CLI `media locate --offset` 换成 `--cursor`）。两页之间有新消息写入或旧消息被删时不再重复或漏条。
- `list_contacts` 接入篇幅预算：返回值从数组改为 `{contacts, truncated, next_offset?, hint?}` 对象，新增 `offset` 参数续取；`limit` 不设上限。
- `get_account_status` 提示 `AGENT_WECHAT_DENY` 里可能写错的条目时只报序号，不再把条目原文（可能是展示名）写进 MCP 返回；CLI `status` 仍在本机终端原样打印。

**存储与删除**

- `purge --chat` / `purge --parts` 一次要删的全文索引行超过 5000 时，改为关掉逐行抹零、删完对全文索引做一次 optimize（同一事务、删后字节级无残留），合成库 20 万行删 5 万从 171 s 降到约 20 s，写锁占用随之缩短；行数少时仍逐行抹零。
- 每条写连接默认 `PRAGMA secure_delete=FAST`：写入期间的页重排不再在活页未分配区留下旧内容副本（此前写入留下的要等页被重写）。
- `purge --parts` 删近似索引失败不再静默（记失败、退 1），核查也对照近似索引文件；卸掉 sqlite-vec 后做不了时提示怎么装回。

**检索与向量**

- 早期建的多账号库里，没有 `vector_state` 行但有向量的账号不再被误报「请先构建」。
- 向量构建在前向扫描阶段出错时，已提交账号的近似索引照样刷新再报错。
- 近似索引变更超过整份重建阈值时不再先把全部变更向量读进内存。

**读取与同步**

- `appmsg rebuild` 跳过解不开的分片时，不再把指向该分片的已解出引用回指清成空。
- `appmsg rebuild` / `extras rebuild` / `media rebuild-refs` 跳过分片时在 stderr 提示跳过了哪个库（退出码仍 0）。
- 最新几条在微信里被删、又来了新消息时，抽查取水位线下方最近一条已索引消息，连删多条会整会话重扫、当轮全部标「已删除」。
- appmsg 字段的凭据过滤改为识别 `name=` 属性 / 查询串形态与 `<name` 元素：`token` / `sessionid` / `pass_ticket` 等属性形态不再漏丢，正文里提到 AESKey 之类的普通文字不再误丢。
- bootstrap 收尾总会对抓取进程组补发 SIGKILL（与注释一致）。
- `doctor` 不带 `--account` 时 `key.cached` 按当前登录账号判断。

**媒体与朋友圈**

- 评论表情遇到重定向被拒或 408 / 429 以外的 4xx 不再重试 3 次。
- 贴纸同 md5 复制时，遇到「重试又没转成、保留旧 .wxgf」的结局不再覆盖后面月份已有的 `.wxgf`、也不再计 ok。
- `export_moments` 描述与注释跟上「不联网也复用已下好的媒体」。

**入口层**

- MCP 进程崩溃后新进程拿到同一个 pid 时，上一个进程留下的 running 任务记录按孤儿收割，不再吞掉新任务。
- 合法的自定义微信号只是还没导出过时，不再被报成「挡不住任何会话」。

**文档**：CDN 端口口径、parts 空答案的三种成因、重嵌队列 `reason` 取值、语义翻页上限、拒读会话在语义检索里如何占候选、朋友圈流程图等 9 处与代码对齐。

**已知残留**

- `purge --parts` 的核查对 `vector_state` 里所有账号核对近似索引文件：某账号上次近似索引刷新失败留下的过期文件也会被报成残留（退 1）。
- 此前写入在页未分配区留下的旧内容副本，要等那些页被重写或 `VACUUM` 才清掉。

### 全项目审查修复（2026-12-09）

六路并行审查（存储层、向量与检索、读取与同步、媒体与朋友圈、入口层、文档一致性）后的修复。每个缺陷先写复现测试、在旧代码上确认失败再改。

**检索与向量**

- `AGENT_WECHAT_DENY` 列了约 14 个以上会话时，精确语义检索整条报 sqlite-vec 的 `unable to use function MATCH`（限定会话检索、5 万向量以下账号的全局检索、近似索引过期时都会撞上）。现在限定会话时不下推拒读条件；全局时只下推本账号里确实存在的拒读会话，多于 8 个就取回后在 Python 里过滤，空位走原有补取。
- 当前账号没有向量、别的账号有时，全局语义检索不再静默返回空，按账号报空索引。
- 近似索引从校验到打开之间换了文件不再被载入（打开前后 stat 一致、且与校验时记下的摘要一致才用）。
- 重嵌队列出错时照样刷新近似索引再把错误报出去；失败过的行排到队尾，次数少的在前，不再永远占着队首。

**存储与销毁**

- `exclusions.db` 本来就和 `index.db` 一样是 WAL：注释与文档改正，备份说明要求连同 `-wal` / `-shm`（或先确认没有进程开着库），`purge --all` 把这两个文件列为已知产物。
- 四张全文索引表的 `secure-delete` 改为每次写连接时检查、缺了就补，不再只在升级那一刻按当时的 SQLite 版本开一次。
- 辅助文本补建在锁内连载荷一起复查，不再用旧载荷覆盖另一个导出刚写的新结果。
- `purge --parts` 一并清掉长转发分段向量（并整份作废近似索引），受影响消息投进重嵌队列按不含引用 / 转发的文本重算。
- 索引库坏掉时的各处提示改为 `agent-wechat purge --index` 后重跑导出，不再让人手删 `index.db`（会留下装着明文页的 `-wal` / `-shm`）。

**读取与同步**

- appmsg 里超长的数字字符引用不再抛裸 `ValueError`（以前会让 `extras rebuild` 每次都卡在同一条消息上）。
- appmsg 字段表里出现属性形态的凭据（如转义的 `<img aeskey="…">`）时整条丢弃。
- 上次同步的最新一条消息在微信里被删时，抽查一条更早的已索引消息仍对得上就只标「已删除」，不再整个会话从头重扫。
- `appmsg rebuild` / `extras rebuild` 遇到解不开的分片跳过并记降级，全坏才报错。
- `doctor --account` 的 `key.cached` 按账号判断。

**媒体与朋友圈**

- 朋友圈导出时，被拒联系人的评论、点赞、表情 / 图片评论一并去掉；「A 回复 X」里 X 被拒时不显示 X 的昵称。
- 统计 `image.missing` 改为每个（会话, 月份）目录只列一次再在内存里判断，合成数据（132 个月目录、1 万条引用）上 7.56 s → 0.11 s，结果不变。
- 同一个贴纸 md5 一次导出只请求一次，其余月份从本地复制。
- 不带 `--with-media` 重导朋友圈时复用已经下载好的媒体，不再变回「远程，未下载」占位（探测不联网）。

**CLI 与 MCP**

- 参数里有不成对的代理字符时，MCP 与 CLI 都返回项目统一的报错，不再出 SDK 通用错误或 traceback。
- `get_message_media` / `get_message_parts` / `get_message_context` 有了篇幅预算：超出时截断并标 `truncated`；`get_message_media` 新增 `offset` / `next_offset` 翻页（CLI `media locate --offset`），parts 返回 `omitted_keys`，context 保留目标那条从两头往里丢；keys 上限 media 500、parts 50。
- MCP 工具定义从 10,544 字符精简到 9,418，护栏 10,500 不变。
- 后台任务退出时删记录失败，终态记进内存待补写，不再留下挡住 `purge --chat` 24 小时的 `running`。
- `AGENT_WECHAT_DENY` 里既不像会话 id、索引里也查不到的条目（比如写成了展示名），`get_account_status` 与 `status` 会提示。
- `decrypt --out` 写入前清掉死进程留下的明文临时文件。
- `export`、`vector-build`、无索引时的 `purge --chat` 的编排逻辑移进 `usecases/foreground.py`，CLI 只做参数与渲染，行为与退出码不变。

**文档**

- 重嵌队列的消费口径（手动构建清空、`sync` 限时 60 s）、FAQ 的 appmsg 回填与 `image.missing`、TROUBLESHOOTING 的 1–2 字查询、DATA_MODEL 的 vector scope 版本、INSTALL 的 `usearch` 依赖、SECURITY 的 `secure-delete` 覆盖面与朋友圈拒读口径，都与代码对齐。

**未做 / 已知残留**

- 会话导出里 `usecases/media.py` 的四态判定仍逐条探测文件（每批最多 500 条），没有套用新的目录清单探测。
- 一条有 200 个子项的合并转发单独就可能超过 `get_message_parts` 的篇幅预算（预算至少留一条，不裁子项）。
- 嵌入失败按整批记账，与反复失败的那行同批的正常行会陪着一起记失败。
- `appmsg rebuild` / `extras rebuild` 跳过的分片只记降级，CLI 不点名是哪个库。

### 第十轮：遗留问题全量收尾（2026-12-02）

**同步与索引**

- 微信库里已删除的消息**只标记、不删**：回看与前向扫描读完一段 `local_id` 区间后，索引里有而源表查不到的行标 `source_gone_at`（schema v12），之后再读到就清掉标记；坏库、缺分片、缺表一律不标。检索、上下文、会话导出、CLI、web UI 显示「微信里已删除」，MCP 只在为真时带 `source_deleted: true`。
- 单个分片解密失败时跳过该库并在 `degraded` 里说明，全部失败才报错；同步遇到被跳过的库会重试。
- 回看行数可用 `AGENT_WECHAT_AUDIT_ROWS` 调整（1–10000），默认不变。
- 名册刷新撞上漂移时不再盖新时间戳，下次照常重刷。
- 1–2 字检索有了专门的短词索引（`msg_short_fts`，schema v14），结果与 LIKE 逐条一致；存量在导出 / 同步开头分批补建，补完之前仍走 LIKE，`degraded` 显示「短词索引补建中（已补 N/M）」，`doctor` 显示进度。
- 并发的导出 / 同步不再把对方刚写进来的新消息误标成「微信里已删除」：核对区间的上界改成本轮分片快照里该表的最大 `local_id`（与本轮开始时的水位线取大），此前开到索引的表尾，取完快照之后别的进程从更新的快照写进来的行回查不到，就被标上。
- 有分片被跳过的同步记为新状态 `partial`（算成功、退出码 0）：`detail` / `skipped_shards`、`sync_state`、`sync.log` 都点名是哪个库，`doctor` 的 `problems` 里有一条。此前记成 `ok` / `no_new`，只在那一次的 JSON 里提一句，持续坏着的库没人看得见。
- 辅助文本与短词索引的存量补建在库读不了时报「索引不可用」，不再漏出裸 sqlite 错误（它们在每次导出开头跑）。
- 检索串含孤立的代理字符（被截断的 emoji、非 UTF-8 的命令行参数）时按入参报错并给 hint，不再抛裸 `UnicodeEncodeError`（关键词检索、`search_messages` 的关键词 / 融合模式、`derived search`）。

**引用、合并转发与会话导出**

- 导出时直接写 `msg_parts`（与 `appmsg rebuild` 同一套解析），新到的 appmsg 不必再跑回填。
- 引用原文与合并转发的子消息正文进入辅助全文索引（`msg_aux_text` / `msg_aux_fts`，schema v13，secure-delete），关键词检索命中时标 `matched_in`；向量文档拼上引用原文并重新嵌入。
- 合并转发解析成子消息列表（安全解析、有条数上限并计截断，不输出凭据）。子项的发送人与时间串同样过凭据形态过滤、各限 64 字并计进 `children_clipped`（此前原样透出，几万字的发送人名会直接进信封与产物）。
- 工具合成的类型占位（被引用的图片的 `[image]`、`[链接] 标题` 的方括号头、转发子项的 `[图片]`）不再进辅助全文索引，带标题的只留标题：此前搜 `image` / `链接` 会命中每一条回复图片 / 链接的消息。新增 `appmsg.strip_placeholder`（纯占位返回空串）。已入库的占位行由导出开头的存量补建按新口径重推一遍（推导口径版本记在进度行里，不加迁移）。
- 引用原文变了时只要消息在索引里就投递重嵌（与正文同口径），不再只投向量水位线以内的：在途的构建读过、水位线还没走过的那条，旧引用向量此前会一直留着。
- 1–2 字只命中引用原文 / 转发子消息的检索结果也给 `snip`（`…前文【词】后文…`），此前为空，MCP 去掉 `matched_text` 后看不出命中在哪。
- `get_message_parts` 分得清「还没回填」和「不是 appmsg」。
- `chat export` 多取一条来判断 `truncated`，不再在恰好 N 条时误报；媒体状态分批问完，不再只答 500 条，媒体侧的降级会转述到信封里。语音库在一次会话导出里只读一次（此前每 500 条一批就重新快照、打开全部 `media_*.db`）。

**语义检索**

- 限定会话而该会话一个向量都没有时给 hint，不再与「没有命中」混同。
- 上文前缀与后继回查去掉 500 条上限，只看可嵌入的消息类型。
- 新增 `max_distance`（MCP `semantic_search` / CLI `semantic --max-distance`，cosine 距离 0–2）：更远的命中不返回；越界、NaN、非数字报错。`search_messages` 不接（融合按名次）。
- 时间窗、已销毁消息把候选滤得不够一页时，候选数翻倍重取（到 sqlite-vec 的 4096 上限为止），不再静默少给；到顶仍不够时返回 `candidates_capped: true` 与 `capped_hint`。`offset` 的上限从 1000 改为 `offset + limit ≤ 4096`，越界报错并说明这个上限。
- 向量数 ≥ 5 万的账号做不限会话的检索时，先用 usearch 的 int8 近似索引（`vector_ann/`，随 `[semantic]` 安装）挑候选，再回 sqlite-vec 精确算距离，返回的距离与精确检索相同。真机 63.5 万向量（20 条查询）：精确检索 p50 约 1.2 s，近似 + 重排 k=30 约 12 ms、k=150 约 53 ms，recall@10 0.985；近似索引文件约 400 MB，建一次约 90 s。近似索引由向量构建在末尾建 / 刷新，按 `vector_state` 的 token 判过期；缺失、过期、读不了或没装 usearch 时退回精确检索并在 `degraded` 里说明（`semantic_ann`）。`purge --chat` 删该账号的近似索引并核查残留，`purge --index` / `--all` 连目录一起删。
- 补取不再每轮从头来：前几轮回表、过滤、点查过的候选不再做一遍，补取另设约 0.5 秒的耗时预算（`REFETCH_BUDGET_S`），用满仍不够一页时同样返回 `candidates_capped`，`capped_hint` 说明是耗时到顶而不是 4096 到顶。此前窄时间窗的全局检索每翻一倍都从头逐条点查，6 万向量上从 0.06 s 涨到 2–5 s；合成 50 万向量、候选全被滤掉的最坏情形现在约 0.85 s 停下（不设预算、只靠复用时到 4096 要 3.7–5.5 s）。翻页一致：每轮新出现的候选按（距离, rowid）接在已有结果之后、前面的位置不动，各页走同一串批次（近似索引路径的候选数从固定的 30 起翻倍，精确 KNN 与第 k 名等距的几条留到下一轮整批进），预算只会让深页变短、不会重复或漏条。
- `purge --chat` 让账号向量数跌破 5 万后，全局检索不再永远提示「近似索引还没建」：`vector_state.vectors` 改为写向量时随增减（purge 扣掉删的）、构建末尾核对（之和对不上全表行数才整表重数），低于门槛不提示也不建。多账号里不到门槛的小账号此前每次构建都整份建一遍 HNSW 再扔掉，现在先数后建。
- 近似索引文件加 sha256 与条数校验：元数据记下写入时的 sha256 与向量数，每个进程首次载入前核对（同一份文件按路径、mtime、大小只算一次），对不上就退回精确检索并说明。此前同样大小、中段被改坏的文件能通过 `restore`，随后在 `search` 里段错误、整个进程退出。sha256 走硬件指令，400 MB 合成文件 0.18 s（blake2b 0.35 s）。
- 近似索引改为增量刷新：每处写向量都在同一事务里记变更日志（`vector_changes`，vector scope v2；静态测试守着六处写入点），刷新时把上次之后变过的向量就地 `remove` / `add` 进整份载入内存的现有索引，元数据记新 token、新 sha256 与 gen / seq；变过的超过两成、文件缺失或坏了、别的模型或格式时整份重建。合成 50 万向量：整份建 168 s，增量补 1000 条 2.2 s、再删掉 1.3 s。`purge --chat`、按账号 / 整表重建把该账号的日志整段作废（下一次整份重建）。v1 的索引在下一次打开时补两张表、不动已有向量；不记日志的旧版本程序打开 v2 的索引时向量功能报「版本过新」。
- 被杀掉的构建留下的 `<md5>.usearch.<pid>.tmp` 由下一次构建清掉（只清死 pid 的，复用 `paths.sweep_stale_tmp`）。刷新近似索引失败时原因（脱敏）记进 `vector_ann.error`，查询的降级说明与 `vector-status` 都显示它，下一次成功即清。
- `vector-status` 新增 `ann`：每账号的近似索引状态（present / stale / missing / below_threshold / invalid）、向量数、文件大小、上次写入的时间与方式、上次失败的原因。
- `search_messages` 的语义一路把 `candidates_capped` / `capped_hint` 与「该会话一个向量都没有」的 `hint` 带到顶层（`semantic` 与 `hybrid` 都带），不再与「没有更多命中」混同。
- 回复消息的向量文档不再拼本工具合成的引用占位：被引用的是图片等时（`[image]`）整段「回复「…」：」不拼，链接 / 文件只留标题，与关键词检索的辅助文本同一判据（`appmsg.strip_placeholder`）。
- 重嵌队列：手动 `vector-build` / `build_vector_index` 一次清空，`sync` 的向量阶段改为限时 60 秒（此前每轮固定最多 256 条，升级后约 4.3 万条引用重嵌要约 170 次同步才消化完）。真机副本：近似索引首次整建后，再同步 5 条新消息的构建走增量，全程 21 秒。

**媒体与朋友圈**

- 图片导出按消息清点，`image.missing` 有实数；贴纸回源后核对 md5。微信删掉 dat 之后重跑，产物名带 `_t` / `_h` / `_hd` / `_b` 后缀或在相邻月目录的那些计 `skipped`，不再多计成 `missing`。
- CDN 与朋友圈下载只放行 80/443 端口。
- 朋友圈的表情评论与图片评论下载并渲染（带重试，非图片计数）。同一个表情地址一次导出只取一次件（含重试，至多 3 个明文请求），结局按地址记住、后来者复用已下好的那份；此前同一表情在几条评论 / 动态下各取一遍（实测一次导出 9 个请求），超出 SECURITY.md 写的上界。
- wxgf 图从 HEVC 码流的 VPS 起读：此前从第一个 `00 00 00 01` 起读，而 wxgf 头部的整数字段里常有这串字节，ffmpeg 先读到一段假的 access unit 报 `missing picture`，真机约两成 wxgf 因此被判失败、每轮重试；改后真机 317 张全部无报错。无 ffmpeg 时「wxgf 图未转 JPEG」一次导出只提示一次（此前每个月份各一次）。
- bootstrap 起 lldb 时遇到非 OSError 的异常（含 Ctrl-C）也删掉临时脚本，不再在 `$TMPDIR` 留下 `awcap_*.lldb`。

**一次性引导（bootstrap）**

- 真机上 `bootstrap` 报「捕获值未通过任何库的 HMAC 校验（36 个库）」：旧版只取断点的**第一次命中**，而登录过程会接连做好几次 32 字节口令的 PBKDF2，第一次命中的不一定是当前账号的数据库口令。改为命中后只读内存并 continue，把所有不同的命中依次对当前账号的库校验（每个候选打印「捕获到第 N 个候选值，校验中…」），通过的才落缓存并停止捕获；收到过候选后 20 秒无新命中就收手，最多收 12 个；一个库都读不到时不再等更多候选。全部不通过时文案给出候选个数。

**code review 收尾**

- 合并转发的子消息也进向量文档（`转发内容「a / b」`，≤ 200 字），此前只有引用原文进，转发只能关键词检索。辅助文本（引用原文或转发记录）任一变了就以 `aux` 原因投递重嵌；vector scope v3 在升级时把存量转发消息投进重嵌队列一次，只认 v2 的上一版程序遇到它会拒绝向量操作。
- 近似索引文件同样大小、内容损坏、而向量没有增删时，构建不再跳过它：此前 token 对得上就判「完好」，查询侧退回精确检索并提示「重新构建即会重建」，而构建永远不重建。现在构建先验 sha256，不符就整份重建。
- 同一轮同步里分片被跳过、向量阶段也失败时，状态记 `vector_unavailable`（退出码 1），`doctor` 照样列出被跳过的库（此前只认 `partial`）。
- 近似索引不可用的原因改为结构化（`AnnReason`：出了什么事 / 怎么办），接「上次刷新失败」时不再从拼好的中文里拆前缀；ANN 状态、变更日志的 `op` 与 `matched_in` 的显示名改用具名常量。
- 朋友圈评论媒体（表情 / 图片的下载、重试、按地址去重、落盘）从用例层移到 `sns_media`（`resolve_comment_media`），一起传递的参数收成一个数据类；`media` 的 `fetch_cdn_bytes` / `image_complete` 改为公开，下载结局改用 `media.FETCH_*` 常量。行为不变。
- 微信删表重建撞上并发导出时不再把新一代的活消息标成「微信里已删除」：A 取快照时表还是旧一代，随后表被重建、B 从新快照写进新一代（local_id 从 1 重来），A 再核对时 B 刚写的行与 A 快照里同号旧行的 create_time 对不上，就被标上（前向与回看两条路都会中）。源库删除的候选现在只取本轮取任何分片快照之前就已提交的行（`id` 不超过导出开头的 `store.max_message_id`），之后写进来的留给下一轮。
- ≥3 字关键词检索在全文索引用不了时（索引结构不完整、首次导出批量灌库中）的逐行兜底改为与 FTS5 trigram 同一套大小写折叠：此前用 LIKE，只折叠 ASCII，`äbc` 走 FTS 命中「ÄBC」、走兜底就搜不到（希腊字母、全角拉丁同理）。折叠表在每个进程首次用到时向链接的 SQLite 现问（逐码位与分词器一致，含 `ς`→`σ`、`ẞ`→`ß`、`ß` 不展开），函数只注册在查询连接上，不进触发器与 schema；派生文本检索的兜底同样处理。1–2 字（短词索引 + LIKE）仍只折叠 ASCII，TOOLS / USAGE 写明了这条口径。
- 朋友圈正文媒体的取件落盘从用例层移到 `sns_media.resolve_post_media`（此前是 `usecases/moments.py` 私有的 `_resolve_media`），用例只剩编排；`media._out_path` 改为公开的 `media.out_path`（`sns_media.existing_artifact` 跨模块用它）。语义检索被 MCP 体积预算截断后「下一页能不能取、提示说什么」改由 `usecases.semantic_after_truncation` 回答，`get_message_parts` 的「没回填」降级与提示改由 `MessagePartsResult.degraded` / `.hint` 给出——MCP 只剩截断与渲染（CLI 的 `semantic` 不截断、不翻页，没有 `get_message_parts` 的对应命令，无须改动）。行为不变。
- 「微信里已删除」在代码里统一叫 `source_gone`（此前另有 `vanished` 一族）；对外的 `source_deleted` 键不变。`CONTEXT.md` 补上源库删除标记、短词索引、辅助文本、近似索引、重嵌队列五个词条。
- 重嵌队列的文档先按长度排序再送进嵌入器（前向扫描早就这么做）：推理批内 padding 到最长那条，合并转发整批重投时长短混杂，合成文本实测省约两成 CPU。真机报的「只重嵌 1,125 条却跑了 423 秒」在数据副本上复现不出代码热点：空闲时同样 963 条转发重投 + 增量刷新 ANN 共 32 秒，其中嵌入占八成；机器负载 100+（并行跑测试）时嵌入吞吐从约 40 条/秒跌到 3–10 条/秒，同一负载下改前 295 秒（ANN 刷新 14 秒、峰值 RSS 524 MB）、改后 94 秒（ANN 刷新 1.3 秒、362 MB），差额主要来自下面的增量 ANN 与排序。
- 语义检索有了默认距离上限：不传 `max_distance` 时只返回 cosine 距离 ≤ 0.45 的命中（`vector.DEFAULT_MAX_DISTANCE`；真机抽样相关查询的前 10 名在 0.26–0.42，明显无关的 0.46–0.55）。候选全在上限之外时返回空结果与 `hint`（「传 max_distance=2 可看全部最近的 N 条」）；显式 `max_distance`（0–2）覆盖它。`search_messages` 不接 `max_distance`（融合按名次），语义一路固定用同一上限，被丢光且最终没有命中时给改道 `semantic_search` 的 `hint`。CLI `semantic` 把这句印成「提示：」，不再一律接「先导出再构建」的建议。
- 旧索引里同一会话的行分裂成真名与 `md5:<hex>` 两种 `chat_id` 时，重嵌、续跑回查上文与找后继都两种 id 一起看（各查一次、走 `idx_msg_chat_ts`，取时间上更近的那条）：此前只看本行那一种，上一条在另一种 id 下就没有前缀、与全量构建不一致，改写也级联不到另一种 id 下的后继。没有混存的索引行为不变。USAGE / FAQ / ARCHITECTURE 里对应的「已知限制」删掉。
- 近似索引改为「主文件 + 小增量 + 墓碑」：此前每次增量刷新都把整份 ANN（真机 63.5 万向量约 420 MB）读进内存、就地增删、写回、再算两遍 sha256。现在主文件平时只读 mmap，刷新只按「主文件写成之后变过的行」（墓碑）的当前向量从头建一份小增量 `<md5>.delta.usearch`（元数据记墓碑与 `base_gen`，sha256 / 条数同样核对）；查询两边各取候选、丢掉主文件里的墓碑行，距离照旧回 sqlite-vec 重算，翻页一致与 0.5 秒补取预算不变。变过的超过主文件 5%（`ANN_DELTA_MAX_FRACTION`）或当天第一次构建时**合并**：主文件整份载入一次，删墓碑、并入增量，再把空出的槽位全部写成零向量并删掉——usearch 的 `remove` 只打删除标记，被删向量的 int8 字节原样留在文件里（新用例对保存的文件逐字节验证；补零后核实「槽位总数没变、一个空闲槽位不剩」，核实不了改整份重建）；超过两成照旧整份重建。主文件格式不变（不必为升级重建），`vector_ann` 表结构不变。`purge --chat` / `--index` / `--all` 连增量一并删并过残留核查；`vector-status` 的 `ann` 多了 `delta_vectors` / `delta_bytes` / `tombstones` / `consolidated_at`。SECURITY.md 写明被删 / 被重嵌消息的量化向量最多留到下一个自然日的第一次向量构建。合成 5.2 万向量上增量补 1000 条 0.45 s、再删掉 0.07 s（`scripts/ann_bench.py --incremental`）。
- 长的合并转发拆成多个向量，每一条子消息都能被语义检索到：此前文档只带子消息开头 200 字（bge-small 只看前 512 token），后面的只能关键词检索。主向量不变（前缀 + 标题 + 开头 200 字，`doc_text`），超出的部分按子消息边界切成每段 ≤ 400 字（单条更长的硬切），各嵌一个向量，存进新的 vec0 表 `vec_chunks`（vector scope v4）——不与 `vec_messages` 混存，那边 `msg_rowid = messages.id` 是回表、存活复查与孤儿核查共同依赖的不变量；分段的 `chunk_rowid = 2^62 + msg_rowid × 1024 + n`，与消息 rowid、ANN 合并补零的临时键（2^63 起）都不相交，直接当 ANN 与变更日志的键。精确与 ANN 两条路径都按消息去重（每条只出现一次、取最近的那段）；精确路径两张表各取前 k 名、只收不超过两边第 k 名的那段，一条转发的几十段占满分段表时翻页仍与一次取完相同。重嵌 / 删除一条消息时主向量与全部分段一起换 / 删、逐个键记变更日志；`purge --chat`、按账号 / 整表重建连带清，核查的 `vectors` 两张表合计；`vector_state.vectors` 含分段（ANN 条数），`vector_meta.embedded` 仍按消息。v4 升级时把存量的长转发投进重嵌队列一次——按「原文长度 + 每个换行多 2 字」挑（换行进文档时变成「 / 」），只按原文长度会漏掉 39 条。真机 963 条转发里 269 条有分段，共多出 510 个向量（单条最多 56 段）。只认 v3 的上一版程序遇到 v4 拒绝向量操作。

**清理与 web UI**

- `purge` 新增 `--parts`、`--extras` 具名范围；`purge --chat` 的计划与核查连带辅助检索表、短词索引。
- web UI 在浏览器禁止站点存储时说明原因：令牌只留在本页，刷新后要重新用终端里的链接打开。

**此前「已知限制」的更正**

下面这些条目写在更早的段落里，现在已经不成立：

- 「向量语义检索未启用」「群聊发送者显示为 wxid」「导出不含媒体文件本体」：早已实现。
- 「多次中断的向量构建 `skipped` 只统计最后一段」：续跑会累加。
- 「增量运行的上文前缀不连续」：续跑会回查上文。
- 「截断图如实导出不完整 JPEG」：判为不完整的计 `failed`，不落盘。
- 「`image.missing` 恒为 0」「`msg_parts` 没有 purge 具名范围（与 `moments/` 同命）」「引用原文搜不到」「回填之后新到的 appmsg 要重跑回填」「`get_message_parts` 三种空答案分不清」「`truncated` 在恰好 N 条时也为真」「媒体状态最多答 500 条」「合并转发不做专门建模」「能解析但没有向量的会话返回 0 命中且无提示」「语义检索没有相关性阈值」「全局检索是暴力扫描、无 ANN」：本轮已修。

### 第九轮：第八轮回归审查与遗留缺口（2026-12-01）

**上一轮修复引入或没修完的**

- 翻页提示在 `AGENT_WECHAT_HOME` 落在微信容器里时会写进容器（上一轮去掉建目录时连容器红线也绕过了）：写前补判。
- 提示文件不在、或读不出来时 `purge --chat` 不递增 `epoch`（文件被整个删掉 = 计数归 0），记着 0 的常驻进程会把被删会话的未存盘条目写回：改为写空表 + 新计数（纳秒时间戳）；存盘时遇到畸形文件同样重置、丢掉未存盘条目。
- 墓碑过滤在账号做过一次 `purge --chat` 后永久走慢路径：先按被清过的会话预筛，其余会话的行不再逐行查排除清单。
- 派生文本检索的墓碑探针在 `try` 之外，排除清单被锁 / 损坏时裸抛 sqlite 异常：翻成 `IndexUnavailable`。
- 图片结构判定在段 / chunk 长度越过文件尾时直接判半截，比改前更严：JPEG 在 SOS 之后越界退回尾部判据；PNG 越界时看末尾是否有完整的 IEND chunk。JPEG 熵数据扫描改为正则跳读（构造的 10 MB 图从 12 s 降到 0.1 s）。
- 视频完整性：末尾 1–7 字节残片放行，不再强求 `ftyp`（只要 `moov`）；账号级枚举里判不完整的视频不再从计数里消失（计 `missing` 或 `skipped`）。
- ffmpeg 存在但不带 HEVC 解码器时所有 wxgf 每轮都计失败：每进程探一次 `-decoders`，没有 hevc 就按「ffmpeg 不可用」处理（存原 `.wxgf` + 降级说明）。
- `msg_key` 的数字段带超长前导零（如 5000 个 `0`）时仍会因 `int()` 位数上限报内部错误：先去前导零再转换。
- index.db 存在但没有表时报普通的「检索库不可用」：改报 `IndexMissing`，MCP 照样附带 `export_full_history`。
- web UI：在已打开的标签页里粘贴新链接（服务重启后照提示做）不生效、令牌还留在地址栏——改为监听 `hashchange`；`#token=` 后面多了字符时只取合法前缀并照样抹掉地址栏；浏览器禁止站点存储时不再白屏，令牌留在本页内存。

**遗留缺口**

- `purge --all` 先把数据目录原子改名为同级 `<名>.purging-<pid>-<时刻>` 再删（核对目录身份，期间被替换就改回去）：改名之后进场的写入者建的是全新目录，不再让收尾报「删除失败」；中途被打断的改名目录下次 `--all` 一并删除（删前同样要求「像数据目录」），核查也会列出。
- 索引库不在时的 `purge --chat --yes` 也先登记 `purge_chat`、有长任务在跑就拒绝。
- 常驻 MCP 进程在每次工具调用时补写本进程未落盘的任务终态（失败静默、下次再试）；补写不再把 `purge --all` 刚删掉的数据目录建回来。
- MCP 参数类型错 / 缺必填参数改为返回 `{error, hint}` 信封（逐字段中文说明），不再是 SDK 自己的错误格式。
- bootstrap 打印密钥缓存的绝对路径；经 sudo 运行且缓存不在调用者主目录下时提醒 sudo 不传递自定义的 `AGENT_WECHAT_HOME`。
- 引用原文判定：类型缺失或系统提示的引用先去掉开头的零宽字符 / BOM，`&#60;` / `&#x3c;` 开头也算 XML，原文任何位置出现 `aeskey` / CDN 地址 / 上传凭据标记就给占位。
- `schedule install` 先校验再建目录，拒绝时不留空的 `LaunchAgents`；`/api/status` 去掉没人读的 `csrf_required_for_post`。
- 系统目录判定不跟随待删路径的末级链接：`HOME/tmp -> /tmp` 按「待删路径是符号链接」报，而不是「系统目录」。

### 第八轮全量审查修复（2026-12-01）

**上一轮修复引入的回归**

- 检索片段从命中处截取时会切开全角数字的手机号、漏出大半：改为先遮盖整条正文再截取。
- 工作台会话列表与常见词检索因墓碑过滤变慢约 10 倍：账号没有墓碑时不加这个过滤。
- 按账号 `rebuild` 在一个写事务里逐行删向量，大账号持写锁数分钟：指定账号覆盖全部账号时按整库重建；中途失败后向量计数不再停在旧值（检索会如实报「索引为空」）。
- 朋友圈旧文件名回退仍可被同 md5 的新帖子认领：旧文件只在修改时间不早于帖子发布时间时复用。
- 完整的 V2 图因结束标记后带附加数据被永久判失败：JPEG / PNG 改为按结构找主图结束标记（真机 1259 张里 3 张受影响，现全部正常）。
- `purge --all` 逐条删除时会跟随被换成符号链接的数据目录：改用不跟随链接的目录句柄删除；数据目录里指向主目录的符号链接不再让 purge 误拒。
- `sudo -u <本人>` 下找不到微信：只在 root 下才信 `SUDO_UID`。
- `build_vector_index(account=…)` 的账号校验改看本地索引（此前看微信账号目录，只拷了数据目录的机器上报账号不存在），CLI `vector-build --account` 同用这一校验。

**安全**

- appmsg 的 userinfo 正则对长串冒号二次回溯（20 KB 消息解析 16 秒）：改为线性。
- 凭据 `…;Recall_sign:…;` 形态（紧跟 `;` / `&` 的 `name:value`）按名字规则剔除。
- web UI 访问令牌不再放 cookie（cookie 不按端口隔离，本机其他账户可借别的端口拿到）：改为链接 `#token=`、存 sessionStorage、以 `X-AW-Token` 头携带；原 CSRF 头并入。
- `get_message_parts` 不再返回已立碑消息的内容（归进 `unanswered`）；web UI `/api/derived` 在 SQL 里排除 `AGENT_WECHAT_DENY` 会话（此前先截断后过滤）。
- `AGENT_WECHAT_HOME` 配成 `/private` 这类目录时，具名范围拼出的待删路径（如系统的 `/private/tmp`）同样按系统目录 / 主目录判据拒绝。

**正确性与健壮性**

- bootstrap 以 `lldb -x` 启动、断点命令不写死编号：用户 `~/.lldbinit` 里的断点不再让读密钥的命令挂错、误报「未捕获到 passphrase」。
- 「索引不可用」的 MCP 提示只在索引**还不存在**时追加导出命令（新错误类型 `IndexMissing`），被锁、损坏时不再诱导再起一个写入者。
- 任务实际成功、只是写结果失败时记为 `done` 并保留 `rows`（此前记 failed、rows=0）；未落盘的终态在下一次查询任务状态时补写，别的进程不再长时间看到 running。
- 翻页提示缓存加 `epoch` 与文件锁：`purge --chat` 删掉的条目不再被常驻进程写回；数据目录不在时不保存、不重建目录。
- 没有索引时 `purge --chat --yes` 清完核查，有残留退 1。
- sync 遇到另一个向量构建正在进行时记为新状态 `vector_busy`（算成功、退出码 0）。
- 导出与同步的 `rows` / `exported` 只计本轮**新插入**的行（重扫、改写已有行不计）。
- msg_key 数字段超出 int64 按「找不到」处理（此前内部错误、批量调用整体失败）；`get_message_context` 与工作台时间线在库损坏时给出重建提示。
- Markdown 导出转义用户原文里的 `&`，`&copy;` 之类照字面显示，与 HTML 导出一致。
- 向量：乱序入库的消息按时间取上文并把后继投进重嵌队列；退化 id 在嵌入期间被改成真名时后继照常重嵌。
- 媒体：派生图片密钥不再用格式未经确认的 V1 样本；wxgf 转码时 ffmpeg 报解码错误计 failed、下次重试；视频本体顶层 box 链不完整时按「还没下完」回退缩略图；朋友圈下载到的 JPEG / PNG 没收尾时计失败、不落盘。

**文档**

- 约 30 处与代码不符处对齐（锁文件清单、墓碑写入条件、视频与贴纸的降级、校验范围、`--rebuild --account`、`pgrep`、`decrypt --out`、模型缓存损坏、`purge --keys` 范围、嵌套反引号、MCP 参数校验错误不走 `{error, hint}` 等）。

### 第七轮全量审查修复（2026-12-01）

**安全**

- 引用（kind=57）的 `quote.content` 在被引用的是图片 / 语音 / 链接 / 文件等非文本消息时不再原样给出内层 XML（真机 1.2 万条引用里带 `aeskey`、CDN 地址、上传凭据），改为占位：appmsg 取内层标题（`[链接] 标题`），媒体给 `[image]` 等；`get_message_parts` 与会话导出页同此。
- appmsg 值过滤补上 JSON 形态的凭据（`"access_token":"…"`）与多重百分号编码的嵌套 URL（最多解 3 轮）。
- Markdown 导出里目标地址含 HTML 实体（`&sol;` 等）的链接降级为纯文本：CommonMark 会先解码实体，徽章上的主机与实际跳转可能不一致。
- MCP 导出类工具的 `out_dir` 写 `~/…` 时，放行检查与实际写入按同一方式展开 `~`（此前检查放行、却写进 server 当前目录下名为 `~` 的子目录）；容器判据也展开 `~`。
- `purge` 判「用户主目录 / 其祖先 / 系统目录」改为比目录身份：大小写变体与 `/System/Volumes/Data/...` 拼写不再绕过。
- `purge --keys` 同时删写缓存时被杀留下的 `passphrase.json*.tmp`（含密钥）。
- 已立墓碑的消息不再出现在工作台时间线、会话导出与会话列表里。
- `wechat_pid` 只找当前用户（sudo 下按 `SUDO_UID`）的微信进程。

**并发与数据完整性**

- `purge --all` 最后才删任务注册表，删除期间写入者一直被拒；被拒的 `sync` 不再在数据目录里留 `sync.lock`；数据目录是符号链接时具名范围同样登记。
- 向量构建加跨进程互斥（`vector_build.lock`）：MCP、CLI 与 sync 不再并发写向量表（此前会撞主键失败，与 rebuild 并发时还会永久漏嵌）。
- `build_vector_index(account=…, rebuild=true)` 与 CLI `vector-build --account … --rebuild` 只清该账号，不再清空所有账号的向量；MCP 指定的账号不存在时报错。
- 同一秒内第二次改写的消息会重嵌（此前被当成本轮已嵌过）。
- 任务终态写盘失败时，进程内保留终态并在下次成功写入时补写，不再卡在 running 最长 24 小时。
- `purge --chat` 剔掉的翻页提示条目不再被常驻 MCP 进程写回；无索引、无导出物时 `--yes` 也清任务记录与翻页提示。
- V2 图片中段被截断时不再当成功导出（此前之后每次都被跳过）。
- 朋友圈媒体文件名加入帖子主键，不同帖子带同一个 `md5` 属性时不再共用一个文件；旧文件名照常复用。
- 语音「本地有没有本体」的判定加入 `create_time`，跨分片同 `local_id` 不再误报可导。
- `media_refs_by_chat` 同时匹配会话的真名与退化 id，视频 / 贴纸不再静默少导。

**错误处理与正确性**

- 索引库损坏（`sqlite3.DatabaseError`）在检索里按损坏归类并给出重建提示，不再穿出裸异常。
- `hybrid` 检索的向量路遇到 schema 版本或索引不可用时降级为关键词，不再整次失败。
- 模型缓存文件损坏时报项目错误并提示删除缓存重下，不再打 traceback。
- 向量脏队列找后继改走 `idx_msg_chat_ts`，不再在写事务里扫整个账号。
- `get_recent_messages` 整秒补齐在取尽时不再多返回更早的消息。
- `search_messages` 的证据片段取自命中位置附近（先遮盖再截断），不再一律取正文开头。
- `schedule print` / `install` 在 `AGENT_WECHAT_HOME` 是相对路径时报错退 1。

**文档**

- TOOLS / DATA_MODEL / MCP_EFFICIENCY / ARCHITECTURE / SECURITY / USAGE / INSTALL / TROUBLESHOOTING 与 `security/README.md` 中与代码不符处对齐（注解范围、近期消息取序、语音转码明文例外、外部仓库装钩子的方法等）。

### 从头审查修复（2026-11-30）

**回归修复（上一节那次提交引入）**

- 装了向量索引的机器上 `purge --chat` 与 `--undo` 在解析目标时失败（「无法访问向量表」）：查孤儿向量那一支用的是没加载 sqlite-vec 的连接，现在接不到扩展就跳过这一支。
- 全量导出（索引非空）中途出错时，「正在批量灌库」的计数被减两次变成负数，常驻的 MCP 进程此后会把正常的首次灌库误判成中断。
- 测试隔离：密钥缓存与模型目录两个路径此前不在测试的隔离范围内，新加的 `purge --all` 用例把真实的 `~/.agent-wechat` 路径带进了销毁计划（只读了路径、没有删除），本机门禁因此变红。现在默认隔离，真机用例除外。
- `purge` 删到一半出 `OSError` 时不再在没有在飞登记的情况下整个重跑，改为单行报错（重跑同一条命令即可，幂等）。

**安全**

- appmsg 字段过滤（`get_message_parts` 与会话导出页）：
  - 内层 XML 载荷（`recorditem` / `refermsg`）在任何嵌套深度都不进字段表，此前只在第一层跳过；嵌套超过 64 层的子树整棵跳过。
  - 值规则补上：值开头的裸查询串（`key=…`）、URL 里的 `user:pass@`、百分号编码后才露出凭据参数的嵌套 URL。
  - 长 Base64 块判形状前去掉空白、字母表含 URL-safe 的 `-` `_`（此前中间夹一个换行就能绕过）。
  - 名字规则补上 `session_id`、`passwd`、`pwd`、`cookie`、`authorization`、`credential(s)`、整名的 `sid`，以及凭据词后跟数字的写法。
- `purge --all` 只删「看起来像数据目录」的目录：非空、里面没有任何本工具的文件型产物、且顶层不全是已知产物时拒绝（`AGENT_WECHAT_HOME` 误指到 `~/Documents` 这类目录时不再整个删掉），dry-run 也拒。
- `purge --keys` 同时删密钥缓存的留底副本 `passphrase.json.corrupt`（含密钥）与锁文件；`purge --chat` 同时剔掉翻页提示缓存里该会话的条目。
- 销毁与写入方的互斥补成双向：有销毁在跑时，导出、同步、向量构建、媒体与会话导出、`chat index`、派生识别拒绝开始（此前只有 purge 一方检查，它通过检查之后才开始的导出照样把产物写回去）。CLI 的 `export` 与 `vector-build` 现在也登记在飞任务。
- 三路检索（关键词、语义、派生文本）与 `get_message_context` 的前后文不再返回已立墓碑的消息（`purge --chat` 先落墓碑再删行，两步之间行还在）。
- 标了只读的六个检索类 MCP 工具在索引库不存在时返回 `{"error": "本地索引还不存在", "hint": "请先运行 export_full_history"}`，不再凭空建出索引库与排除清单。
- `build_vector_index` 的工具注解改为破坏性、非幂等（`rebuild=true` 会清空向量索引）。
- `status` 里不认识的目录只给形状时，非 ASCII 字符显示为 `?`（此前含中文的目录名会原样打出来）。

**正确性**

- `get_recent_messages` / `recent` 的首页也按消息时间取。此前首页按消息编号、后续页按时间：会话里有「编号新、时间旧」的消息（补同步、历史迁移）时，中间一段翻页翻不到。代价是每次要扫该会话在最新分片里的整张表（合成加密库实测：2 万条约多 40 ms，10 万条约多 250 ms）。
- 关键词检索只匹配正文：全文索引里还有会话 id 一列，此前搜恰好是某个会话 id 片段的词（3 字以上）会命中该会话的全部消息。
- 带会话过滤的关键词 / 派生检索、上下文与会话导出，把会话的两种 id 形态（真名与 `md5:<hex>`）一起算，此前只搜到与入参同形态的那一半。
- 向量重嵌：嵌入期间正文又被改时不再写入旧正文的向量、也不吞掉新的重嵌请求（留在队列，下一轮重嵌）。
- MCP `export_chat` 写盘失败不再回成功信封：一个格式都没写成返回 error；只写成一部分时多带 `missing` 与 `hint`。
- 朋友圈媒体：下载只认 HTTP 200，响应体短于 `Content-Length` 按失败重试（此前半截文件只要文件头对就当成功落盘），408 / 429 也重试；带媒体重导时复用磁盘上已有的文件（CDN 已清理或离线时不再把已下好的媒体降级成占位）。
- 图片导出：旧格式的图片解出后校验文件尾，微信还没下完的半截图计 `failed`、下次重试；密钥验证取至多 5 个样本，任一通过即放行，一个损坏的样本不再关停全部图片导出；没有密钥码时单独报错。
- 源库里时间为空的消息按时间 0 入库，不再让该会话的导出每轮卡在同一行。
- 本地工作台的日期筛选按本地日界、「止」含当天（此前按 UTC 零点且不含当天：起止选同一天必空）；`ui --host` 只接受 `127.0.0.1` 或 `::1`（`127.0.0.2` 之类此前能启动、但每个请求都被拒）。
- `schedule install`：数据目录不是默认值时，plist 带上 `AGENT_WECHAT_HOME`（此前定时任务会同步进默认目录）。
- `semantic_search` 截断时给的 `next_offset` 不再超过可翻页的上限；`search_history` 的 `limit` 上限 1000。
- 密钥缓存的读-改-写加跨进程锁，两个并发引导不再丢一个账号的条目；既有缓存损坏时先留底再覆盖。
- 同步执行的任务记录每 10 分钟刷新一次心跳，超过 24 小时的长操作不再被当成陈旧记录收割。
- 派生识别的跳过原因分开计（`edited` / `deleted` / `excluded`）；派生检索遇到库被锁等错误不再悄悄退到 LIKE，融合检索里派生一路不可用时降级并说明。
- 贴纸回源：某个会话表读不出来只影响该会话，不再把整个分片的贴纸判成取不到。

**报错**

- `vector-status`、`decrypt`、`inspect` 遇到损坏的库，`chat index` 遇到读不了的导出目录，MCP 的 `out_dir` 含非法字符，翻页提示缓存内容畸形：都是单行报错或直接忽略，不再抛 traceback / 「内部错误」。
- 月份参数的数字限 ASCII（全角数字此前能通过校验、却静默一条不中）。

**审查提出、有意保留的取舍**

- 当前账号判定在进程内缓存 60 秒：同一个微信进程里切换账号后，最多 60 秒内省略 `account` 的调用仍指向切换前的账号。
- `derived ingest` 不记「识别过但没有结果」：空白图、静音语音每次运行都会重新识别一遍，直到凑够 `--limit` 条成功或扫完。
- 排除清单文件存在但里面没有表（0 字节、半初始化）时，媒体导出与 `purge --excluded` / `--undo` 拒绝执行——判不出某个会话是否被销毁过就不放行。
- 回填命令、朋友圈导出与 CLI 的导出 / 向量构建现在也登记在飞任务；`purge --all` 在删掉任务表之后的那一小段里，新开始的写入方看不到它。
- 在 SQLite 低于 3.42 的环境里建的索引库，之后换到更新的 SQLite 也不会自动打开全文索引的 secure-delete（要重建索引）。
- 贴纸 CDN 下载只限主机名后缀与单件大小，不限端口、没有总时限；`get_message_parts` / `get_message_context` 没有体积预算。

### 审查修复（2026-11-28）

- **`AGENT_WECHAT_DENY` 再扩两处**：MCP 的 `export_moments` 受它约束（`contact` 指向被拒会话报错，不限作者时被拒作者的动态被跳过，不计入 `posts`）；
  本地工作台（`ui`）的会话列表、时间线、检索、派生文本与媒体也按它排除或拒绝。CLI 的 `moments export` 仍不受约束。
- **`purge` 所有路径都与在飞任务互斥**：具名范围、`--all`、`--chat` 都先登记自己、再检查别的 `running` 任务，有任务在跑就拒绝；
  `sync` 与 `derived ingest` 运行期间也登记在飞记录，会挡住 purge。此前只有 `purge --chat` 查任务注册表。
- **`purge` 拒绝把微信容器、系统/共享目录当数据目录**：`AGENT_WECHAT_HOME` 落在微信容器（或其上级）、`/tmp` / `/var` / `/etc` 等系统目录时，
  dry-run 与 `--yes` 都拒绝；判不出来（符号链接环、父路径不可读）同样拒绝。
- **`purge` 的符号链接按「本次删除的目录」判**：树内链接的目标落在本次删除范围之外（含数据目录里的其它位置）就拒绝，
  不再只看是否在 `~/.agent-wechat` 之外；`--all` 仍按整个数据目录判。
- **`purge --chat` 的核查不再把删除之后新到的消息算作残留**：会话已立碑时只数「墓碑里有、库里还在」的行。
- **`purge --account` 不带 `--chat` 报参数错**（退出码 2）：它只用来解析会话名，作用于整个数据目录的范围不接受它。
- **`media export --kinds ""` 报错**（退出码 1，MCP `export_chat_media` 同）：此前成功返回、四类计数全为 0。
- **`decrypt` / `inspect` 的 `--db` 不许越出账号的 `db_storage`**：绝对路径或 `..` 穿越报错，只填相对 `db_storage` 的路径（如 `message/message_0.db`）。
- **`memory add` 拒绝已被销毁的证据**（被 `purge --chat` 排除的 `msg_key` 报错）；**`memory confirm` / `dispute` 在主张已无证据时报错**
  （没有证据的主张只能保持 `retracted` 或删除）；`--conflicts-with` 必须是同账号的另一条主张。
- **定时同步的 plist 对特殊字符转义**：账号名、数据目录路径里带 `&` `<` 之类字符时，`schedule install` 生成的 plist 仍是合法 XML。

### 审查收尾（2026-11-27）

- **翻页不再重叠**：`get_recent_messages` / `search_history` 的每一页都以整秒为界——页尾那一秒哪怕只差一条也整块给出
  （可超 `limit`），`next_before_ts` 取本页最早一条的秒。下一页既不重复也不漏，客户端不用再按 `msg_key` 去重。
- **`chat index` 与 `purge --chat` 互斥**：两边各自先登记一条在飞任务记录、再检查对方（排除自己）。销毁进行中时重建索引页
  报错让你稍后重试；索引页重建进行时拒绝销毁。此前「枚举在删除之前、写页在删除之后」会把刚销毁的会话留在索引页上（死链 + 旧条数）。
- **视频号直播的进场凭据不再进 `get_message_parts` 的字段表**：`finderLive.byPassInfoString` 按末段整名剔除
  （真机只计数核实：61,479 条 appmsg 里出现 4 次，值一律 12 字符、不含 `=` / sign / session / token / key，后缀规则与值规则都看不见）。
- **`ui --host`**：可以监听 `::1`（只解析 IPv6 的机器），链接是 `http://[::1]:端口/?token=…`；`--host` 传主机名或非 loopback
  地址是单行报错 + 退出码 1，不再是 traceback。
- **往前大幅翻页跨进程提速**：「这个分片里没有更早的消息」按分片签名落到 `~/.agent-wechat/shard_hints.json`，签名一变即作废。
  同一进程里第二次同样的跳转 0.265 s → 0.009 s；新进程复用上一趟的提示，签名没变的稳定分片直接跳过
  （微信还在写的活跃分片仍要重开）。从没翻过的分片组合仍要逐片打开一次。

### 全量审查修复（2026-11-26）

**安全**

- `AGENT_WECHAT_DENY` 从只管 `search_messages` / `get_message_context` 扩到 MCP 所有读会话内容的工具：点名读取被拒会话报错，
  不限会话的检索在 SQL / KNN 里排除，按 `chat_md5` 判；CLI 仍只约束 `retrieve` / `context`，`export_full_history` 不受约束。
- 本地工作台加访问令牌：令牌只出现在终端打印的链接里，首次打开换成 HttpOnly / SameSite=Strict 的 cookie（`aw_token_<端口>`），
  没有它首页、静态资源与接口一律 403；`--open` 打开带令牌的链接；`::1` 现在能监听（IPv6 套接字）。
- appmsg 字段的凭据过滤补上 `ticket` / `signature(s)` / `sig` / `sessionid` / `password` / `secret` 后缀与 `_sign` 后缀；URL 参数名整名为
  `sign` 也算凭据，字段路径里整段叫 `sign` 的（个性签名）保留。
- 贴纸 CDN 与朋友圈媒体下载设 200 MB 单件上限（`media.CDN_MAX_BYTES` / `sns_media.MAX_FETCH_BYTES`）：超了贴纸计 `failed` 并带降级说明，
  朋友圈媒体报错，都不落半截文件。
- 会话总目录页（`chat index`）只列十六进制目录名，页面带 CSP。
- `purge --chat` 同时删掉 `tasks.json` 里指名该会话的已结束任务记录，残留核查也覆盖它。
- `inspect --sample` 拒绝负数（此前 `-1` 会把每张表的全部行明文打出来）。

**正确性**

- `get_recent_messages` 条数到 `limit` 时也返回 `next_before_ts`；同一秒的消息多到一页装不下时整秒给出（可超 `limit` 与体积预算），
  `next_before_ts` 取该秒，翻页不再原地打转。`search_history` 同样在条数到 `limit` 时给 `next_before_ts`、同一秒的命中整秒给出。`truncated` 仍只表示因体积预算丢了消息。
- `get_recent_messages` 的 `before_ts` 超出 int64 报输入错误（此前是内部错误）；带 `before_ts` 时按 `create_time` 取前 N 条。
- `get_message_context` 的消息条目带 `type`（口径同 `get_recent_messages`）；`contact` 归属按 `chat_md5` 校验，会话名退化成 `md5:` 时不再误报不属于。
- `semantic_search` 命中省略空值字段（与 `search_history` 同口径）。
- `export_moments` 拒绝 `out_dir` 时，`hint` 给的是朋友圈导出的默认根。
- 单条正文 zstd 坏帧以 `[解压失败]` 占位并记 `message_content` 降级，导出不再整轮中止。
- 群文本前缀只在发送者不是自己、且前缀等于解出的发送者时剥（自己发的「提醒:\n…」不再被拆成发送者）。
- 密钥校验通过但库结构页损坏时报源不可读（`sync` 归为 `source_unavailable`），不再提示重新引导。
- bootstrap 时 lldb 提前退出立即报「lldb 在捕获完成前就退出了」并带 lldb 的 `error:` 行，不再空等满超时。
- 贴纸导出后在会话 HTML / Markdown 里按图片显示；`.wxgf` 原容器在装了 ffmpeg 后重跑会重新转码。
- 会话导出写失败时不再删掉上一次导出的完好产物。
- `sync` 源侧失败重试时，导出条数与跳过条数按各次尝试累加（此前只记最后一次，可能把已导入的报成 `no_new`）；
  失败那次已提交 / 已跳过的条数由导出自己报上来（`--full` 重试会重扫全部，失败那次的计数不重复计）。
- `purge --chat` 的在飞任务闸门也挡住同步执行的媒体导出与会话导出（它们在写盘期间登记一条 `running` 记录，结束即删）；
  索引库不在时，默认导出根总目录页里还列着该会话也算残留。
- 读索引库、向量库与解密快照的 SQLite URI 统一做百分号转义：数据目录名含 `?` `#` `%` 空格时不再打开到别的路径、丢掉只读。
- `message_content` 降级有了自己的说明文案（「部分消息正文解压失败，以 [解压失败] 占位」）。

**CLI**

- `purge --chat --yes` 在索引库不存在、导出物还在（或判不出来）时什么都不删、退出码 1。
- `chat export` 有格式没写成时在 stderr 点名并退出码 1。
- `memory delete` 给不存在的 id 报「找不到主张」、退出码 1。
- `logs clean` 也删 launchd 的 out/err 日志。

**文档**

- 按代码核对并更正：schema 版本（main v11）、重嵌触发器列（v9 起不含 `chat_id`）、非文本 `type` 取值（appmsg 是 `type49`）、
  `search_messages` 的 `truncated` 含义、MCP 返回哪些字段仍为 null、语音判定时 `tmp/` 里默认只有密文快照、
  `get_recent_messages` 的延迟与 `get_task_status(wait=60)`、CLI 与 MCP 的 msg_key 形态、`media locate --keys` 示例与 key 的来源、
  `AGENT_WECHAT_HOME` 空值回落默认目录、Time Machine 排除要用 `status` 确认、CLI `search` 不打印高亮片段、`media export` 输出含贴纸行。

### MCP 使用效率 · 第四轮（2026-11-25）

逐项对比见 [MCP_EFFICIENCY.md](MCP_EFFICIENCY.md) §9。全部向后兼容（只加参数与字段）。

- 工具加 MCP 注解：只读工具 `readOnlyHint`（Claude Code 会并行执行它们），导出类 `idempotentHint`。
- `get_task_status` 新增 `wait`（秒，≤60）：任务还在跑时等到结束再返回，代替反复轮询。
- `search_history` 新增 `before_ts`；它与 `semantic_search` 改用和 `get_recent_messages` 同一个体积预算，超出时
  明确返回 `truncated`（以及 `next_before_ts` / `omitted`）。此前 `search_history(limit=300)` 在合成库上返回 6.4 万字符，
  超过 Claude Code 单个结果 5 万字符的上限、会被转存为文件。
- `get_recent_messages` / `search_history` / `semantic_search` 顶层补 `"untrusted": true`。
- 体积预算的 token 估算按字符类别加权、对 Claude 实际计数标定过（旧估算低约三成、emoji 低到 1/8）；预算改为
  18k token 且 ≤4 万字符。
- `semantic_search` 新增 `offset` 翻页，截断时返回 `next_offset`。
- `get_message_parts`（恒有）与 `get_message_media`（给了 keys 时）返回 `unanswered`：没答的 key 不再静默略过。
- MCP 后台预热增加密钥预派生、Time Machine 检查与联系人表缓存：真机常驻进程第一次读微信库 0.54–0.66 s → 0.16–0.20 s。
- `search_history` / `semantic_search` 截断时在结果里给一句 `hint` 说明怎么续读（不写进工具描述，只在真截断时付这几十个 token）。
- `scripts/mcp_bench.py` 新增大结果场景、长任务的「查到结束要调几次」、`--shards` 与首调计时；
  `scripts/mcp_agent_eval.py` 新增长任务与并行两个任务、模型回合数统计和 `--server-src`（新旧对比）。
  Sonnet / Opus 评测新旧版命中率都是 16/16，两个模型都会主动用 `wait=60`（MCP_EFFICIENCY.md §9.6）。
- `get_recent_messages` 往前翻页时跳过已知没有更早消息的分片（按分片库文件签名记，库一变即作废）：真机在一年前那段
  往前翻，每页 0.32–0.37 s → 3–5 ms。
- `mcp_agent_eval.py --slow`（server 减速并记录调用起止，`--tasks` 只跑部分任务）：导出 20 秒时旧版模型要轮询 4–6 次，
  新版 1 次，长任务输入 token 少 43–63%；带 `readOnlyHint` 后 Claude Code 真的同时执行两个只读调用
  （MCP_EFFICIENCY.md §9.7）。

### MCP 使用效率 · 第三轮（2026-11-25）

逐项对比见 [MCP_EFFICIENCY.md](MCP_EFFICIENCY.md) §8。

**变更**

- 当前账号判定（`pgrep` + `lsof`）在进程内短时缓存：5 s 内不重跑 `pgrep`，pid 不变且不超过 60 s 不重跑 `lsof`。
- `get_recent_messages` 换发送者名时只解析目标会话的名册，取显示名只查一个联系人；contact.db 的读取结果按库文件
  签名跨调用复用（微信一写库即作废，降级过的结果不缓存）。
- MCP server 启动后，若已有向量索引且模型在本地，后台预热嵌入模型（只读本地缓存，不下载）。
- **MCP 返回形态变更**（CLI 不变）：`get_recent_messages` / `get_message_context` 的消息条目去掉 `time`（保留
  `when`）、`is_self`（自己发的 `sender` 为「我」）、文本消息的 `type`、每条的 `untrusted`（顶层保留）；
  `search_history` 去掉 `id` / `shard` / `local_id` 与空值；`search_messages` 去掉每条的 `untrusted` 与空值，
  单路模式下去掉 `sources` / `ranks`。
- `scripts/mcp_bench.py` 新增 `--groups` / `--contacts`（名册规模）与 `--calls-only`，工具调用另报首次耗时。

合成库上：最近 50 条消息的返回小约 24%，检索结果小约 23–25%；接近真机名册规模时 `get_recent_messages` 首次
387 → 117 ms、之后 256 → 46 ms，账号判定之后每次约 0.3 ms。

### MCP 使用效率 · 第二轮（2026-11-25）

逐项对比见 [MCP_EFFICIENCY.md](MCP_EFFICIENCY.md) §7。

**变更**

- MCP 返回的 `msg_key` / `ref_msg_key` 改成短形态 `<chat_md5 前 8 位>:<local_id>:<create_time>`（约 22 字符，
  原来约 80）。所有接收 msg_key 的工具照收完整 5 段键与 v10 前的 4 段旧键；短键由 `store.resolve_msg_key`
  换回完整键，对应多条时报错不猜。存储、墓碑、CLI 输出与导出产物不变。
- 每条消息在 `time` / `ts` 后新增 `when`（本机时间，到分钟）；时区写在 server instructions 里。
- `get_recent_messages` 新增可选参数 `before_ts`（往前翻页）；返回按体积设预算，超出时留下最新的消息并给出
  `truncated: true` 与 `next_before_ts`，不再因为结果过大被客户端整个拒收。新增 `truncated` 字段。
- MCP server 冷启动不再载入 CLI 与 `sqlite_vec`/numpy（载入的模块 731 → 641）。

合成库上实测：50 条最近消息 5,530 → 4,437 token，200 条 21,700 → 17,307 token，检索结果小约一成。

### MCP 使用效率（2026-11-24）

测量方法、逐项对比与剩余问题见 [MCP_EFFICIENCY.md](MCP_EFFICIENCY.md)。工具名、参数与返回键都没有变。

**优化**

- 工具定义精简：描述只保留选用与调用所需的要点（实现史与实测轶事留在 TOOLS.md），跨工具约定集中到
  server instructions 写一次；inputSchema 去掉 pydantic 自动生成的 `title`；描述去缩进。
  Claude Code `/context` 实测每个会话的固定开销从约 11.2k token 降到约 6.7k。
- 不再引导 Agent「先 `get_account_status`、再 `list_contacts`」：contact 直接用名字，重名时返回
  `need_confirm`。合成库上 6 个典型任务的平均工具调用从 2.42 次降到 1.42 次（Sonnet），
  输入 token 合计减少 39%。`wechat-reply` Skill 与 USAGE.md 的流程同步修改。
- 返回文本由 `indent=2` 改为紧凑 JSON（中文不转义）：解析结果不变，常见检索结果小 20–30%。
- `get_message_media` 省略 keys 时按会话的 msg_key 前缀区间走主键索引，不再把整个账号扫一遍
  （30 万条下从 106ms 降到 4ms）；「索引为空」的判定改为 `EXISTS`，不再做三次全表扫描。
- 新增 `scripts/mcp_bench.py`（合成库上测定义体积、冷启动、延迟与返回体积）和
  `scripts/mcp_agent_eval.py`（`claude -p` 端到端评测），以及工具定义体积的回归护栏测试。

### issue #1 修复复审（2026-11-24）

**修复**

- 账号目录识别收紧：微信号须字母开头，且目录下要有 `db_storage/`。此前 `Backup_2024` 这类同级目录
  （4 位数字也是 hex）会被当成账号；它若出现在微信打开的文件里，lsof 判定会多命中，「当前登录」又认不出。
  lsof 判定现在只认本机账号目录里的名字。
- `get_account_status` 新增 `data_dir`（`path` / `exists` / `unrecognized`）：此前「为什么没认出账号」的
  诊断只有 CLI 有。`unrecognized` 列出没认成账号的子目录，已知名原样、其余只给形状（字母→a、数字→0）；
  `status` 印同一份，排障时不必再让用户手动 `ls`。
- 片段遮盖自定义微信号：不再遮 `weixin` / `filehelper` 等系统 username（正文里的普通词 `weixin` 此前被遮）；
  比对不分大小写；后面紧跟 `_` / `-` 也遮（此前 `zhangsan_备注` 原样露出）。
- 文档：TOOLS.md `current_account: null` 的成因说明与 CLI 对齐；TROUBLESHOOTING §1.1b 标题与实际输出一致。

### 账号目录不再只认 `wxid_` 开头（issue #1，2026-11-24）

**修复**

- 设过微信号的账号，数据目录名是 `<微信号>_<hex4>`，不以 `wxid_` 开头。此前账号识别只认 `wxid_`，
  这类用户 `status` 报「本机账号：（无）」，bootstrap 报「无法确定当前登录账号」，所有命令都起不来。
  现在账号目录按 `<微信号>_<hex4>` 识别（`all_users` / `Backup` / `WMPF` 等同级目录仍排除）。
- `status`：微信在运行却没认出账号时，不再说「未运行或启动中」；没有任何账号时多印一行，说明
  微信数据目录是不存在，还是存在但没认出账号目录。
- 按 username 指名自定义微信号的联系人：此前按子串匹配，`zhangsan` 会把 `zhangsan2` 一起带出来报
  歧义。现在整串等于某人的 username 即直接命中；只有另有人的展示名也整串等于它时才仍报歧义。
- `search_messages` 片段遮盖：自定义微信号此前原样出现在片段里（只按 `wxid_` 形状遮）。现在也遮
  本账号名册（`display_names`）里有的自定义微信号，按整词比对。

### code-review / simplify 收尾（schema v11，2026-11-24）

**修复**

- `decrypt.open_db` 的并发名额：同一线程里两个连接不按后开先关的顺序关闭时，嵌套计数卡在 1，这个线程此后不再占名额。改为递减计数。
- `chat export` 写完后复查墓碑时，索引读不了抛的是 `IndexUnavailable`，此前漏接：产物留在盘上、错误原样上抛。现在按销毁处理，删掉产物。
- 被 purge 的消息用 4 段旧键查上下文：此前答「找不到」，现在答「已被销毁」（旧键也认 5 段新墓碑）。
- 表重建时回看游标也归零（此前只归零了水位线）。
- **schema v11**：v10 改不了没有消息行的 `msg_parts` / `media_refs` / `msg_extras` 行（补不出第五段），它们再也对不上日后导出的 5 段键，只会把计数垫高。v11 删掉这些行；对应消息导出后重跑一次回填命令即可补回。

**整理**

- 墓碑判据收成一份 `exclusions.excluded_keys`。旧键解析加批量版 `store.resolve_msg_keys`。
  `split_key` 的 local_id 改用 `isdecimal` 严格判，贴纸定位复用它。
- 向量构建的存活复查每段只查一次；续跑时回查上文改为逐行取。
- TOOLS.md 的示例键改成 5 段。

### msg_key 追加 create_time：防微信删表重建撞键（schema v10，2026-11-24）

微信若删掉再建某个会话的 `Msg_<md5>` 表，`local_id` 从 1 重来。此前（合成库复现）：
- 新消息撞上旧消息的 `msg_key`，回看把新正文写到旧行上、`ts` 还是旧的；
- 导出水位线只增不减，重建后低于旧水位线的新消息永远不被增量导出。

**变更**

- `msg_key` 由 `account|chat_md5|shard|local_id` 改为 `…|local_id|create_time`。schema v10 就地改写
  `index.db` 的全部键（`messages` 与各旁表、`derivation_id`、`ref_msg_key`；`messages.id` 不变，向量与
  FTS 不动），无需重建索引。
- 水位线新增 `anchor_ts`：每轮比对源表水位线那一行，对不上就把该会话水位线归零重扫（重扫幂等）。
- `exclusions.db` 里 v10 之前的 4 段墓碑按前缀生效（挡住前四段相同的所有消息）；新墓碑写 5 段。
- 旧 4 段键输入（`get_message_context` / `get_message_parts` / `get_message_media` / 事实证据 /
  `derived` 的 `derivation_id`）：唯一时自动换成新键，多条时报参数错误。
- 已知限制：导出 HTML 的锚点随键变化；语音按 `(chat_md5, local_id)` 匹配 `VoiceInfo`、贴纸回源按
  `(chat_md5, local_id)` 取原文，重建过的表上仍可能取到另一代的那一行（源表侧没有可比的 create_time）。

### 审查遗留项收尾：导出页原子写、朋友圈 DTD、pid 复用、撤回后的 media_hint（2026-11-24）

都在合成数据上复现过（fsync 那条除外：断电测不了，只钉顺序），每条有回归测试（修复回退即红）。

**修复**

- **会话时间线、会话索引页、朋友圈的 `index.*` 直接写终路径**：写到一半被中断留下半截页，两次导出并发写同一文件会拼成一份。
  改走 `paths.atomic_write`。
- **朋友圈 XML 没有 DTD / 实体守卫**：一条 729 字节的动态解析出 50 万字符的正文。与 appmsg 同一道守卫，命中的动态按解析失败计（`counts.failed`）。
- **首次导出的 FTS 中断标记遇上 pid 复用**：写标记的进程被杀、pid 被一个更晚启动的进程占用时，标记一直被当成进行中，FTS 迟迟不重建。
  现在还比对进程启动时刻（`ps -o etime=`），晚于标记启动的进程不算。
- **撤回后 `media_hint` 不更新**：图片撤回成系统消息后，库里一直留着「[图片]」。`media_hint` 现在随 upsert 更新。
- **`bootstrap` 的 lldb 脚本路径没做 shell 转义**：`TMPDIR` 含空格或 `;` 时 `cat` 读不到脚本。
- **原子写换名前不 fsync**：断电后可能得到「新文件名、空内容」。现在换名前先 fsync 临时文件。

### 全量审查：DTD 守卫绕过、入参溢出、向量遗留项、并发上限、文档对齐（2026-11-24）

代码缺陷都在合成数据上复现过，每条有回归测试（修复回退即红）。

**修复**

- **DTD / 实体守卫可被绕过**：守卫只看原文，而规范化会删掉 `<?xml…?>` 与非法数值引用——
  `<!DOC&#1;TYPE` 删完就是真的 DTD，600 字节的一条 appmsg / 位置 / 名片消息展开成 500 万字符，
  写进导出产物与 MCP 返回。现在对交给解析器的那个串再判一次。
- **超出 int64 的时间戳 / limit 抛裸 `OverflowError`**（MCP 报「内部错误」、web 界面断连接）：
  时间窗超范围报 `SearchInputError`；「不封顶」的 limit 实际封顶在 2³¹−1。
- **web 界面 POST 非对象 JSON**（`[1]` / `1`）此前抛裸 `AttributeError`、连接断开：改回 400。
- **同进程两个线程写同一文件互相踩掉临时文件**（MCP 并发导出同一会话的媒体，成功的写被记成失败）：
  临时文件名带上线程号。
- **`chat export` 与 `purge --chat` 的竞态**：读完索引、写完产物之间会话被销毁，就删掉本次产物并报错
  （判据是本次读到的消息有没有墓碑，purge 之后新到的消息照常可导）。
- **首次向量构建中途被打断后 `sync` 永远跳过向量阶段**：`vector_meta.embedded` 改为随每批提交累加。
- **增量向量构建时每个会话本轮第一条不带上文前缀**：续跑时回查一次上一条。
- **会话名从 `md5:` 自愈成真名会把整个会话投进重嵌队列**：向量文本不含会话名，重嵌触发器不再因它触发
  （schema v9，只换触发器）。

**改进**

- 同时持有微信库快照的线程数上限 4（`decrypt.OPEN_DB_CONCURRENCY`），同一线程内的嵌套打开不占名额。
- `sync` 遇到源侧瞬时失败（页校验不过、快照期间主库被反复改写）在本轮内重试一次。
- `status` 复用 `ensure_home_dirs` 刚查到的备份排除状态，不再查两遍 `tmutil isexcluded`。
- CI 新增「基础安装」作业（不带 `[semantic]`）；桩 `fastembed.TextEmbedding` 的 6 条用例在没装它时跳过。
- 文档对齐代码：安装命令里 `~` 不展开、改写消息无需 `--rebuild`、schema 版本、快照克隆与重拍、
  FTS 首次批量路径、`msg_extras` 与 `extras rebuild` 的销毁面、`AGENT_WECHAT_DECRYPT`、外发例外条数、
  USAGE 重复章节号等；`__version__` 与 pyproject 一致（0.2.0rc1）。

### 数据完整性审查：快照撕裂、销毁残留、向量竞态（2026-11-24）

全部问题都在合成数据上复现过，每条有回归测试（修复回退即红）。

**修复**

- **快照撕裂会让增量导出静默跳过消息**：db / -wal / -shm 是逐个拷的，主库拷完、-wal 还没拷时
  微信若 checkpoint 并重启 WAL，快照读出来可能 `integrity_check` 通过、却中间缺几行而其后的行都在，
  水位线随即推过那段空洞。现在主库在三元组拷贝前后变了就整组重拍（最多 5 次，仍在变则报
  `source_unavailable`）；只有 -wal 变长不重拍。
- **`purge --chat` 漏删只有附属表副本的账号，且核查报 ✅**：账号此前只按 `messages` 找，而
  `appmsg rebuild` / `media rebuild-refs` / 名册刷新会给没导出过的会话写 `msg_parts` / `media_refs` /
  `display_names`。现在按每一张存副本的表找账号；按 `msg_key` 删掉的孤儿行也进排除清单，回填不再写回。
- **`purge --chat` 与并发写者的三处竞态**：向量重嵌队列的消费在写锁下复查消息仍在、未被排除
  （此前嵌入期间被删的会话会把向量写回）；`media export` 写完最后一个文件后再判一次墓碑，被销毁
  的会话删掉本次产物并报错；`memory add` 的证据判据与写入同一把写锁。
- **名字源读不出来的那一轮，回看会把好的群消息改坏**（chat_id 退化、发送者丢失、正文带 `<wxid>:` 前缀）：
  库里已是真名时，退化的来行整行都不写。
- **向量索引的三处静默偏差**：前向扫描期间被改写的行，此前被当成「本轮已嵌过」从队列作废，向量
  永远停在旧正文；嵌入期间被删、`id` 又被新消息复用的行此前永远不会被嵌入（现入队，原因 `reused`）；
  一条改写此前会级联重嵌整段会话之后的每一条（只因前缀进队列的行不再级联）。重嵌队列的推理也挪到了
  事务之外（此前带着写锁推理，并发导出要等满 busy timeout）。
- **`decrypt --out` 的整库明文先以 umask 权限落盘再 chmod**：改为建出即 0600 的临时文件 + 原子替换。

### Phase 03 验收：并发解码修复、首次导出 FTS 批量、APFS 克隆快照、语义检索改可选（2026-11-24）

依据 `docs/audit/phase-03-acceptance-report.md`（改动前 / 只含纯 Python 改动 / 改动后三套配置在同一份
冻结源上的对照）。

**行为变更**

- **修复：多线程同时解码消息正文会报「Data corruption detected」甚至段错误退出**。zstd 解压器此前是
  模块级单例，MCP 里后台导出线程与并发工具调用会互相踩它的上下文（改动前的版本同样复现）。现在每线程
  一个解压器。
- **首次导出更快**：消息表为空时拆掉 FTS 触发器灌库、最后一次 `rebuild`。中断标记与拆触发器同一事务
  持久化；进程被杀后，下次打开索引（任何检索 / 导出）自动补建，`doctor` 报告这一状态。已有数据的
  `--full` 重扫不走这条路（那时触发器几乎不触发，整表重建反而更慢）。导出进行中关键词检索改走
  逐行扫描（`degraded` 里说明），别的连接打开索引不会把拆掉的触发器建回来。
- **快照改用 APFS 克隆**（`clonefile(2)`，写时复制）：237 MB 分片从 120–470 ms 降到约 1 ms；
  跨卷或非 APFS 时自动回退普通复制。
- **语义检索改为可选安装项 `[semantic]`**：基础安装 179 MB → 37 MB。要语义检索：
  `uv sync --extra semantic`。不装时 `vector-build` / `semantic` 报「未安装语义检索组件」，
  `retrieve --mode hybrid` 只剩关键词一路并在 `degraded` 里说明（`--rebuild` 会在清空索引之前就拒绝）；
  `doctor` 新增 `vector.installed`，
  已建过向量索引却没装时列为问题。**升级注意**：已在用语义检索的，升级后要补一次
  `uv sync --extra semantic`（不带它的 `uv sync` 会把 fastembed 卸掉）。
- **页校验失败不再被 `sync` 归为 `key_invalid`**（叫人重新 bootstrap），改归 `source_unavailable`，
  下一轮自动重试。
- **`decrypt`（不带 `--out`）与 `inspect` 改走 `open_db`**：没装 brew sqlcipher 也能用；只有
  `decrypt --out` 仍需要 sqlcipher CLI。

### 性能：进程内解密、Time Machine 查询、嵌入批大小（2026-11-23）

依据 `docs/audit/` 的 Phase 00 审计与 Phase 01 原型对照（含一次 Rust/PyO3 对照实验：导出只快
<1%，**不引入 Rust**）。真实数据（约 78 万条消息）上的结果：

**行为变更**

- **读微信库改为进程内 SQLCipher**（新依赖 `sqlcipher3-wheels`）：快照不再整库导出成明文，查询
  只解密触及的页，**明文不落盘**。`recent` 从约 12 s 降到约 0.6 s（其中 10 s 是下一条的 tmutil），
  MCP 常驻进程里第二次起的调用中位 0.64 s → 0.18 s。两个后端在真机 36 个库 / 480 万行上逐字节一致。
  派生密钥按 (passphrase, salt) 进程内缓存。
- **保留 sqlcipher CLI 作为回退**：`AGENT_WECHAT_DECRYPT=cli` 强制回退；sqlcipher3 不可用（例如
  Python ≥ 3.15 还没有它的 wheel）时自动回退。`decrypt` / `inspect` 两个调试命令仍走 CLI（2026-11-24 起只剩 `decrypt --out`）。
  `brew install sqlcipher` 因此从必需变为可选。`agent-wechat doctor` 新增 `decrypt` 一项。
- **页校验失败**（快照那一刻微信正在写）现在可能在查询中途出现，报 `DecryptError`
  「读取微信库时页校验失败」——与 CLI 后端在导出那一步失败时的异常类型相同，重试即可。
- **不再每个进程卡 10 s**：此前每个进程都无条件 `tmutil addexclusion`，它对已排除的目录要 ~11 s、
  每次都撞满 10 s 超时。现在先 `tmutil isexcluded`（~0.05 s），已排除就跳过。
- **向量构建的推理批从 256 降到 8**（`vector.EMBED_BATCH`；flush 仍是 256 行）：此前整组 256 条被
  padding 到组内最长的一条。均匀 2% 抽样实测吞吐 14 → 86–94 条/s、峰值内存 6.0 GB → 0.4–0.5 GB；
  向量数值等价（余弦 ≥ 0.9999998），**已有索引不需要 rebuild**。

### 第二轮独立审查的修复（2026-11-23）

**行为变更**

- **`purge --chat` 之后，并发的向量构建与 `derived ingest` 不再把被删内容写回来**：两者都
  不登记任务，purge 的闸门看不见它们；此前嵌入或识别期间完成的销毁，会让被删会话的向量
  （preview 列是正文）和 OCR/ASR 文本写回索引。现在写入时在同一个写事务里复查源消息还在、
  未被排除；向量水位线也不再停在已删的最高 id 上（否则复用这段 id 的新消息永不嵌入）——封顶取
  **该账号**的最大 id：取全局最大时，水位线可能停在另一个账号的行上，那个账号之后被销毁，
  本账号复用那段 id 的新消息同样永不嵌入。
- **会话在某账号下只剩退化 id（`md5:<hex>`）时，`purge --chat` 也能找到它**：此前计划 0 条、
  核查报通过，正文原样留着。
- **`purge --chat` 在删除前逐条确认都已挡住**：此前核查判据是「本会话墓碑总数 ≥ 计划条数」，
  会被上一次 purge 的历史墓碑垫高。现在有任何一条没写进排除清单就拒绝删除（`PurgeRefused`）。
- **语音解码改在隔离子进程里做**：pilk 遇到坏数据会从 C 代码往 fd 1 打诊断，而 MCP 走 stdio
  ——JSON-RPC 流里会混进非 JSON 行；C 库崩溃或卡死也会拖垮整个服务。现在每次导出起一个
  `python -I` 子进程（单条 30s 超时，卡死只杀它）。
- **pilk 在、但解码失败的语音不再永久停在 `.slk`**：此前 `.slk` 被当成「已导出」跳过。现在单独
  计入 `voice.decode_failed`（新字段）并在 `degraded` 公告，下次导出重试转 WAV；`raw_only` 只数
  pilk 缺失的情形。重试又失败的那些不占 `--limit`（只在第一次存 `.slk` 时计数），否则最老的一批
  坏语音会每轮用光名额、后面的永远轮不到。
- **向量构建不再在嵌入期间持写锁**：此前一个提交周期（约 20 批 CPU 推理）全程持锁，并发的导出 /
  sync 等满 5s 就报 `database is locked`；贯穿整轮的扫描游标还会让构建自己在别人提交过之后
  拿不到锁。现在嵌入在事务外做、按页查询，攒够一批再开短事务写入。
- **媒体产物原子落盘**（临时文件 + 原子替换，与密钥缓存、任务注册表共用一个实现）：此前直接
  截断终路径再写，断电留下的半截文件会被「已导出」判据永久跳过；`--force` 重导时写失败，旧的
  好产物先被截断再被删掉。视频改为流式复制，不再整读进内存。
- **视频缩略图不再永久占位**：第一轮只有缩略图、之后本体下载到本机时，再次导出会补出 mp4
  （此前报 skipped，与 `get_message_media` 判的 exportable 自相矛盾）。同一视频被多条消息引用时
  只处理一次，`remaining` 不再多算。
- **输出路径含 `%d` 时 wxgf 转 JPEG 不再静默失败**：ffmpeg 改为把 JPEG 交回 stdout，由本进程落盘。
- **`derived ingest` 能越过没导出的媒体推进**：此前只看最新的 `limit × 4` 条候选，较新的媒体
  没导出时每轮都卡在同一批。`--force` 现在真的会重新识别没编辑过的行（此前一律跳过）。
- **两条媒体引用正则改为线性**：大量未闭合的 `<img ` / `<emoji ` 会让它们平方级回溯（256 KB 约 40s）。
- **全文索引开启 FTS5 `secure-delete`**（索引库迁移到 v8，SQLite ≥ 3.42）：`purge --chat` 之后
  被删正文的 trigram 不再留在索引段的活跃页里。
- **两个 HTML 产物加 CSP**：不许脚本、不许外联（远程图片也被挡）；本地图片 / 音频 / 视频不受影响
  （真 Chrome 在 file:// 下实测）。
- **聊天产物的链接旁印出真实主机**（HTML 与 Markdown）：锚文本是对方可控的标题，可以伪装成
  `mp.weixin.qq.com`。朋友圈产物一直有这枚徽章。
- **Markdown 产物转义 `%` 与 `$`**：Obsidian 的 `%%…%%` 注释能把中间几条消息从预览里藏起来，
  `$…$` 会被当成公式。源文件里普通的 `$` / `%` 会变成 `\$` / `\%`，渲染结果不变。
- **`doctor` 不再把没建向量索引时的重嵌队列报成积压**（那时它没有消费者，不是故障）。
- **`tasks.json` 有了保留策略**：已结束的任务最多留 200 条、且超过 30 天的清掉；运行中的永不删。
  此前只增不删。
- **依赖 `mcp` 加上界 `<3`**（锁定版本不变）：防止从 sdist 安装的用户被下一个大版本破坏。

### 独立技术审查的修复（2026-11-22）

**行为变更**

- **按会话的读取不再漏掉退化 `chat_id` 的行**：同一会话的行可能一部分停在 `md5:<hex>`
  （导出时名字源暂时读不出来），而检索 / 会话导出 / 时间线 / 上下文都按 `chat_id = ?`
  精确筛，这些行此前**静默**不可见。现在任一批写入解析出真名时，同会话其余退化行
  （含 `derived_text` 与 `fact_claim`）一并改成真名；反过来，名字源这一轮读不出时新写入的
  退化行，按库里该会话已知的真名修正。改名会照既有规则投递一次重嵌标记。
- **工作台 `/api/*` 的 GET 也要求 CSRF 令牌**（`X-AW-CSRF` 头，前端已自动带上）：此前任意
  网页都能跨站触发检索、语义检索的模型加载与诊断。直接用 curl 调工作台 API 的脚本需补这个头。
- **MCP 导出类工具的 `out_dir` 默认只放行数据目录之下**（`export_chat` / `export_chat_media` /
  `export_moments` / `get_message_media`）：`out_dir` 由 Agent 填，而聊天正文进得了 Agent 的
  上下文，一条消息就可能让明文落进同步盘。别处要在 `AGENT_WECHAT_MCP_OUT_ROOTS`（`:` 分隔的
  绝对路径）里显式放行，范围外报 `OutDirRefused`；CLI 的 `--out` 不变。**此前传外部 `out_dir` 的 MCP 用法会改为报错。**
- **`bootstrap` 收尾不再按名 `pkill -9 -x lldb`**：「没在时限内重新登录」那条路径上
  bash 已被回收，精确终止两轮都失败，于是以 root 身份杀掉本机所有 lldb（含 Xcode 调试会话）。
  现在任何路径都只向本次捕获的进程组发信号（组号即启动时的 pid）。
- **密钥缓存改为临时文件 + 原子替换**：此前原地截断再写，写到一半被杀会让所有账号的
  缓存一起作废（只能重新 sudo 引导）。
- **畸形输入不再抛裸异常**（随类型检查修正）：contact 表里 username 为 NULL 的行在联系人
  列表与名字解析里跳过；`inspect` 遇到解不成 UTF-8 的表名跳过。

### 整仓双轴审查的修复（2026-11-20）

整仓 Standards / Spec 两轴、四组并行审查之后的修复。只列**用户可见**的行为变更。

**行为变更**

- **被 `purge --chat` 销毁过的会话拒绝 `media export` / `export_chat_media`**：媒体按磁盘目录
  取件、不经排除清单，此前重导会把刚删掉的图片/语音明文从微信本机副本写回来。确需导出先
  `purge --chat <会话> --undo --yes`（代价：purge 之后新到的媒体也要先 undo）。
- **`get_account_status` / CLI `status` 的索引自检改为只读**：不再就地迁移索引库（旧版本库
  只提示「跑一次导出或 sync 会自动升级」），另一个进程持写锁时也不再等满 timeout 后
  把「忙」报成「库坏了」并建议删库。
- **`get_account_status` 校验显式给出的账号**：目录不存在时报错（附已知账号），与其它工具
  同一条通用约定。此前答 `key_ready: false`，会把人引向「重新 bootstrap」。
- **`purge --chat` 一并删除默认导出根的总目录页**（`media/index.html`，仅当它列着该会话）：
  此前 `media/<md5>/` 删掉后，那一页仍留着会话 id 与条数。重跑 `chat index` 即重建。
  该页是符号链接时**不删**（删名字不删内容），核查会把它报成残留；读不出来时拒绝并点名对象。
- **微信密钥改为首次解密时才读**：此前构造 reader 就要密钥，只读本地索引的路径要在每个
  调用方各自绕开；缓存不在时仍报同一个错，只是时机挪到第一次读微信库。
- **`AGENT_WECHAT_DENY` 下推到三路检索的取数查询**（关键词 SQL / 向量 KNN / 派生文本 SQL）：
  此前取回候选后才滤，被拒会话的命中会占满每路候选窗、把放行会话挤掉。
- **`AGENT_WECHAT_DENY` 现在也覆盖退化 `chat_id`**：同一会话在索引里可能同时是真名与
  `md5:<hex>` 两种形态，此前只比 `chat_id`，退化那一批照常出现在检索结果与
  `get_message_context` 里。

**修复**

- **工作台 `/api/media` 泄露本机绝对路径**：路径脱敏只认 `messages[].path`，而这条路由交来的
  是 `states[].path` 与 `out_dir`。现在两者都只剩文件名（只截绝对路径，相对逻辑路径不动），
  错误信封里的容器/数据目录前缀也换成末段。
- **工作台时间线换会话不重置**：换会话后沿用上一个会话的分页游标；现在换会话即从第一页重载。
- **contact 已是 chat_id 时不再要求微信密钥**：`get_message_context`（contact 必填）与工作台
  `/api/media` 此前一给 contact 就构造 reader、读 passphrase 缓存，缓存不在就失败。
- **`AGENT_WECHAT_DENY` 在截断之前生效**：此前先截到 `limit` 再滤，`limit=1` 时可能答 0 条；
  `candidates` 还把被拒会话的命中数了进去。
- **派生文本（OCR/ASR）检索与关键词检索同一语义**：此前原始串直接交给 FTS——`world hello`
  按 AND 命中、`hel*` 按前缀命中，`a-b` 语法错后静默改走 LIKE。
- **appmsg 凭据参数过滤**：参数名带 `-` / `.` 的（`X-Amz-Security-Token=`、`access-token=`、
  `sig.token=`）此前整体放行。
- **贴纸 CDN 取件只许 http/https**：此前只核主机后缀，`ftp://` / `file://` 也能走到 opener。
- **`scan --staged` 不受用户 git 配置影响**：`diff.external` 曾让暂存行一行不出（静默放行），
  `diff.mnemonicPrefix` 曾让每次提交都被误拦，`.gitattributes` 的 `-diff` 曾把文本当二进制跳过。
- **向量构建的写锁冲突**此前以英文 `database is locked` 裸异常逃出，`sync` 记成 `failed`；
  现在是带指引的 `VectorError`，`sync` 记为 `vector_unavailable`。
- **解密只读第 1 页取盐**：此前把整个分片读进内存再切。
- **appmsg 标题做 XML 解码**：`Q&amp;A` / CDATA 标题此前原样入库（FTS 搜不到）。头部不带
  内容长度的 zstd 帧现在能解；坏帧给项目异常而不是裸 `ZstdError`。
- **既有的数据目录收紧到 0700**：此前 `AGENT_WECHAT_HOME` 指向既有 0755 目录时不收紧
  （不碰 `$HOME` 及其祖先）。
- **MCP 导出任务带上表结构降级**：CLI `export` 打到 stderr 的那几条，现在也随
  `get_task_status` 的 `degraded` 返回；CLI `status` 也印出索引库自检说明（此前只有 MCP 有）。
- `doctor` 的在跑任务数与 `get_task_status` 用同一份收割判据（此前漏了 24h 陈旧兜底）。
- 补齐全部函数签名的类型注解（CONTRIBUTING §6）；`purge` 核查结果的文案移到 CLI 层
  （展示归入口层）。
- 派生任务的磁盘探测失败不再被报成「不足 50 MB」；`media export` / `moments export` 的
  相对 `--out` 先绝对化；`vector-status` 无索引时补齐 `by_reason` 键；`media export` 的
  视频缩略图也走同一个计数出口（此前绕过 `bump()`，不占 `--limit` 口径的进度）；
  `agent-wechat derived ingest --kinds "ocr, asr"` / `memory add --evidence "a, b"` 里的空格
  不再让取值报错。

**文档**

- 订正多处与代码不符的宣称（`TOOLS.md` 的 EA-057、msg_key 示例、分片失败时的水位线；
  `DATA_MODEL.md` 的 upsert 守卫与 `pending_reembed.reason`；`TROUBLESHOOTING.md` 的迁移版本；
  门禁耗时）。`SECURITY.md` 写明 `purge --chat` 不覆盖的一处（自定义 `--out` 根下的
  `chat index` 总目录页）。

### 公开发布后的修复（2026-10-30 ~ 11-01）

四轮审查（读改动对规范 / 验证文档宣称 / 深读实现 / 属性测试与 fuzz）之后的修复。
只列**用户可见**的行为变更。

**修复**

- **`purge --chat` 此前会漏删**：同一会话在索引里可能同时有真名与退化 `md5:<hex>` 两种
  `chat_id`，而计数、删除、写墓碑全按真名过滤——退化那批一条不中，核查却报 ✅，残留正文
  仍能被 `search` 命中。判据改为 `chat_md5` 与 `chat_id` 的并集。
- **`purge --chat` 新增在飞任务闸门**：有向量构建 / 导出在跑时拒绝执行（否则删除完成后
  构建会把派生行写回来）。具名范围 / `--all` 那条路的 `lsof` 闸门不变。
- **`semantic` / `semantic_search` 拒绝空查询**：此前空的 query 会退化成 k 条「最近邻」
  噪声并返回 `total > 0`。
- **`media export` 的 `sticker.missing` 口径扩大**：CDN 主机不在白名单、或 URL 畸形时
  计 `missing`（「不会去取」）而不是 `failed`（「联网了但没取到」）——后者会让用户以为
  重试有用。
- **`message_media` / `media locate` 的 `truncated` 不再误报**：key 数恰好等于 `limit` 时
  一条没丢，此前仍报「已截断」。
- **`--out` 指向符号链接环或超长路径时**给单行中文错误（此前是整屏 traceback）。
- **`sqlcipher` 调用加 300 秒超时**：此前卡住时会无限阻塞。
- **`schedule` 印出的「下一步」命令**此前带一个不存在的 `--json` 参数。

**其它**

- 新增 `tests/test_cli_doc.py`：CLI 参数默认值的快照门禁 + `USAGE.md` 里 5 处默认值的
  实时对账（文档改了而代码没改，或反之，都会红）。
- `pyproject.toml` 补齐 `classifiers` / `urls` / `keywords`。
- 语音解码的临时目录改为 `awvoice-<pid>-`，崩溃残留现在会被 `sweep_stale_tempdirs` 清掉
  （此前只认 `awdec-<pid>-`）。

### 工程基线 P07（进行中）

2026-10-29 起（**发布候选**）。本地可视化工作台与最终验收。

- **新 CLI `agent-wechat ui`**：stdlib 本地只读工作台；默认关闭、仅 loopback；
  Host/Origin 校验、CSRF 令牌、CSP、`no-store`、无访问日志、不服务文件系统。
  覆盖账号/会话、日期过滤、混合检索、时间线（游标分页）、证据核对、媒体状态、同步/诊断。
- **版本**：`0.1.0` → `0.2.0rc1`。
- **CI**：`.github/workflows/ci.yml`（合成/离线；2026-10-29 在 GitHub Actions 上实跑通过）。
- 无 schema 变更；15 个 MCP 工具契约不变；排除/purge/多账号测试继续全绿。

### 工程基线 P06（进行中）

2026-10-28 起。本地多模态派生与可验证记忆。

- **新 CLI `derived`**：对本机已导出的图片/语音跑本地 `tesseract` / `whisper-cli`；
  结果写 `derived_text`（含引擎、版本、来源、质量），**不覆盖原始消息**。
  支持查看、纠正、删除；删除留墓碑，重扫不复活；purge 连派生与证据一起清。
- **新 CLI `memory`**：主张 + 原始证据；四态 `candidate/confirmed/retracted/disputed`，
  新增恒为候选，**没有自动抽取**；证据被 purge 后无证据的主张自动转 retracted。
- **schema `main v7`**：五张新表。
- **检索**：`retrieve --mode hybrid` 增加第三路 derived（RRF 同权融合，按 msg_key 去重）；
  `keyword` 模式保持既有语义。
- 默认离线：不下载模型、不上传图片/语音/文字；引擎缺失如实报 `engine_unavailable`。

### 工程基线 P05（进行中）

2026-10-28 起。统一检索与两阶段披露。

- **新 MCP 工具 `search_messages`（第 14 个）与 CLI `retrieve`**：关键词 / 语义 /
  **RRF 融合**，按 `msg_key` 去重；支持时间窗与 `limit` 预算。**只返回片段**（≤200 字符，
  账号与长数字已遮盖），没有 `content`。
- **新 MCP 工具 `get_message_context`（第 15 个）与 CLI `context`**：按 `msg_key` 取完整
  正文与同会话上下文；被 purge 的消息拒绝返回。
- **降级明确**：无向量索引时 `hybrid` 退化成关键词、`semantic` 返回空 + `degraded`，不抛。
- **读取范围**：`AGENT_WECHAT_DENY` 在检索与上下文两处生效。
- **既有 `search_history` / `semantic_search` 行为不变**（只是内部多了可选时间参数）。

### 工程基线 P04（进行中）

2026-10-28 起。本地同步编排与健康诊断。

- **新 CLI `agent-wechat sync`**：一次跑完「环境检查 → 增量导出（含历史回看）→ 向量脏队列
  → 健康快照」，**全局**非阻塞锁；微信未运行 / 账号不存在 / 密钥缺失或失效 / 源不可读 /
  索引不可用 / 磁盘不足 / 并发 / 向量失败各有独立状态码；导出期的降级（名册漂移等）
  随结果上报。向量阶段固定只读模型缓存（不发网络请求）。
- **新 CLI `agent-wechat doctor`**：只读诊断——索引版本、FTS 一致性、水位线、回看游标、
  重嵌队列、任务、权限、磁盘、模型可用性；不建库、不联网。
- **新 CLI `agent-wechat schedule print|install|uninstall`**：生成/安装/移除 launchd plist，
  **从不调用 launchctl**、默认不启用（`RunAtLoad=false`）。
- **新 CLI `agent-wechat logs clean`**：同步日志只记计数，无正文/密钥/媒体路径；`--yes` 才删，
  连 launchd 的 out/err 一起清。
- **schema `main v6`**：新增 `sync_state`。

### 工程基线 P03（进行中）

2026-10-27 起。向量索引的脏队列消费。

- **历史改写会被增量构建局部修正**：`vector-build` / MCP `build_vector_index` 每轮消费
  `pending_reembed`（最多 4 批 × 64 条，记录原因 content/msg_type/sender/chat_id/prefix），
  只重嵌**改动的那一条**与因「上文前缀」依赖而过时的**后继**；发送者与消息类型的
  变化现在也会传播（此前只比正文与会话名）；向量写与队列删在同一事务，失败记账重试（`reembed_failures`）。
  **用户可见**：改一条旧消息后不必 `--rebuild`；不跑构建之前检索仍可能返回旧语义。
- **新 CLI `agent-wechat vector-status`**：只读显示模型、水位线、队列积压与失败次数
  （没有索引时不建库）。
- **schema `main v4`/`v5`**：新增 `reembed_failures`；队列加 `reason` 列；
  `purge --chat` 连队列/失败账本一起清。

### 工程基线 P02（进行中）

2026-10-27 起。增量导出的历史消息回看。

- **旧消息改写会被回看发现**：每轮增量在**同一次分片解密**里回看每个
  `(分片, 会话)` 的一小段旧行（默认 100 行），`audit_cursor` 走到表尾绕回 0。改写后的
  正文（编辑 / 同一 `local_id` 被覆盖）与恢复后的会话名会写回 SQLite 与 FTS，并在
  新表 `pending_reembed` 里投递重嵌标记（供 Phase 03）。
  **用户可见**：一次增量会比以前多解码约 7.7 万行（约全量的 9%，本机粗估 +8–11 s）；
  改写不再需要 `--full` 才能修正。`full=true` 时不做回看（前向扫描已读全量）。
  **仍然不是实时**：一轮只覆盖一小段，完整覆盖约 11 轮；`export --full` 是即时核对手段。
- **源库删除不传播**：索引只增改，不把「扫描不到」当成删除；分片暂时不可读时整次导出
  响亮失败，水位线与回看游标都不推进。
- **schema `main v3`**：新增 `audit_cursor` / `pending_reembed` 与触发器 `msg_reembed_au`
  （随首次连接自动升级）。

### 工程基线 P01（进行中）

2026-10-27 起。版本化 SQLite schema 迁移。

- **索引库带版本表**（`schema_version`，三个 scope：`main` / `vector` / `exclusions`）：
  旧库在**首次连接**时自动升级（当前 `main v2` = 对齐 FTS 触发器体）。整次升级是一笔事务
  （DDL 与版本行同进同出）：任一句失败整次回滚、下次连接重做；**库版本高于程序已知最新版时
  在 ensure 之前拒绝，一个字节都不写**；已是最新时只读版本行、不拿写锁。
  **用户可见**：升级一个旧 `index.db` 的第一次连接会写一次库（重建三条 FTS 触发器），
  数据与 FTS 内容不动。
- **向量 schema 单独版本化**：没装 sqlite-vec 的机器上基础检索照常工作；`rebuild=True`
  整表重建会重置该 scope 的版本行。

### 工程基线 P00（进行中）

2026-10-26 起。取证与首批收口。

- **容器写闸门再收口**（P00 R-00-1）：拒绝范围从 `…/com.tencent.xinWeChat/Data` 及其祖先
  扩为**整个容器 bundle** `…/com.tencent.xinWeChat`（含 `Data` 的兄弟目录）及其祖先。
  **用户可见**：`--out ~/Library/Containers/com.tencent.xinWeChat/<任意子目录>` 现在被拒
  （此前落在 `Data` 之外时放行，`Data/../x` 这类含 `..` 的写法同样放行）；`--out ~`、
  `--out ~/Library`、`--out /` 等祖先路径的行为不变。`AGENT_WECHAT_HOME` 同判据。
  `docs/SECURITY.md §3` 已同步为 bundle 口径。
- **测试层**（非用户可见）：`tests/conftest.py` 新增第五闸，测试期禁止起真实外部命令
  （此前矩阵格会真的执行 `tmutil`/`lsof`）；`real` 标记进入 `addopts` 排除，不再依赖
  「每个 real 测试都同时标了 slow」的约定。

### 代码审查 R2（进行中）

第二轮系统性审查（故障注入 A / 属性与差分 C / AST 变异 B）。用户可见的行为变更按批在此累积，收束时合并为正式条目：

- **写闸门不再 fail-open**（R2-A-008，P1）：`AGENT_WECHAT_HOME` / `--out` 指进微信容器
  时，路径解析失败（权限、EIO、代理对编码失败）此前会让闸门**放行**，数据目录因此可被
  建进容器；现在「判不出来 ⇒ 拒绝写」，符号链接环仍交给 `mkdir` 走既有的 `HomeUnavailable`
  文案（不改成「在容器里」的误诊断）。
- **密钥缓存不再被一次失败的写入删掉**（R2-A-005，P2）：写 `passphrase.json` 失败时保留
  既有缓存（除非它已经不能再解析为 JSON）。
- **会话导出不再留半截 `index.html`**（R2-A-009，P2）：某个格式写失败时删掉该文件，
  「没写成」与「盘上没有」保持一致。
- **转义不再放过裸控制字符**（R2-C-001）：`chat md` / `chat html` 的正文转义把除
  换行/制表外的 C0/C1 控制字符抹成 `U+FFFD`。

### 优化循环（进行中）

对全仓的持续改进（正确性／性能与资源／复杂度与可维护性／测试强度／文档一致性）。
用户可见的行为变更按批在此累积，循环收敛时合并为正式条目：

- **容器写闸门收口**（`--out` 与 `AGENT_WECHAT_HOME`，2026-10-18）：`--out` 的拒绝范围
  从 `…/Data/Documents` 扩为整个 `…/Data` 及其**全部祖先**（一路到 `/`，含 `/` 本身）；
  `AGENT_WECHAT_HOME` 指进同一范围时 `ensure_home_dirs` 拒绝（此前可把 `index.db`、
  密钥缓存、`tmp/` 与默认产物根整体落进微信容器）；`media export` 的默认产物根与
  任务注册表的终态落盘一并过闸。**用户可见**：`--out ~`、`--out ~/Library`、`--out /`
  等祖先路径现在被拒（按解析后的路径判，覆盖 `..`、符号链接与大小写变体）。
  **2026-10-26 起再扩为整个容器 bundle**（含 `Data` 的兄弟目录），见上方「工程基线 P00」。

### 工程质量审计修复期（进行中）

对全仓 123 条审计发现的修复。用户可见的行为变更按批
在此累积，修复期结束时合并为正式条目：

- **长任务注册表**（`export_full_history` / `build_vector_index` 共用）：同目标的重复请求
  复用既有 `task_id`（不再叠加第二个同目标任务）；任务记录新增 `pid` 与 `full` 字段；
  `running` 记录在下一次被读到且「pid 已消失**或**已超过 24 小时」时改判 `failed`；
  注册表每次操作重读磁盘、写入按记录合并——两个 MCP server 共享同一 `AGENT_WECHAT_HOME`
  时互相可见、且不再互相抹掉记录（此前长驻进程对另一进程的活任务答「未知任务」，写盘会
  把对方记录整表覆写）
- **检索**（`search_history` / CLI `search`）：空/全空白 query 被拒（此前退化成全表匹配）；
  `%` / `_` 按字面量处理；FTS 索引失同步时空结果会带说明与重建路径（不再静默 0 命中）；
  `get_account_status` 新增 `schema_notes` 自检说明（触发器体不一致 / 索引库读不出来，
  只报不改库）
- **只读诊断不再建库**：`get_account_status` / CLI `status` 在索引库或其排除清单缺失时
  不再凭空创建它们（此前跑一次 status 就会把 `purge --index` 删掉的索引建回来）
- **MCP `export_chat_media` / `export_moments` 补上 `out_dir` 参数**：描述里一直承诺、
  签名里一直没有（SDK 静默丢弃未知实参，「照描述传」会静默落到默认根——与 `export_chat`
  的自定义根组合即全死链）
- **销毁路径**（批 B7）：
  - `purge` 的**退出码读残留核查**（EA-029）：此前只读「删除时有没有报错」，于是
    「报告说删了 0 项、核查印 ❌、退出码 0」可以在同一份输出里并存——脚本只看退出码就会
    把一次什么都没删的销毁读成完成；会话轴那条路早就是这么做的，现在两条轴同一条规则。
    同源的一处：`_remove` 的存活判据从 `exists()` 收敛到 `name_there()`（悬空符号链接
    此前被当成「已删除」，报「已删除 0 项」）。
  - **硬链接闸门**（EA-030）：待删路径存在**同一个 inode 的另一个名字**时**拒绝**并点名
    第一处（给出总数）——`unlink`/`rmtree` 删的是目录项，另一个名字完全不受影响，而报告
    会印「已删除 N 项」、核查会印「✅ 计划内路径已清空」。**这条判据只覆盖硬链接**：
    APFS 的写时复制克隆（`cp -c`）连 `nlink` 都不变，检测不到（SECURITY.md §4 已申报）。
    两条轴（具名范围与会话销毁）都挂上了。
  - `--all` 对**文件型**产物的树内符号链接不再过度拒绝（EA-100）：此前一律拒绝，导致
    `purge --all` 在某些布局下**永久跑不起来**（spec 否掉了 `--force`），而它什么都没保护到。
    目标逃出树外的仍拒。
  - 残留核查的**外置面两格改成判定句**（EA-032）：`[Included]` 现在说「数据目录在
    Time Machine 范围内——删除前的明文可能还在备份里」，快照那格数出个数并告警
    （此前只印 tmutil 原文，而「没有快照」时它也会印一行表头）；「无法判定」照旧原样印。
  - `--all` 的「已删除 N 项」不再把**仍在盘上**的路径数进去（EA-098）；会话轴执行侧补上
    与产物轴同一道 `HOME_DIR` 理智闸门（EA-099）；`plan(home=…)` 这个零调用方的入参删掉
    （EA-031：它能让「计划给你看的树」与「实际删的树」分家）。
- **位置 / 名片的结构化载荷**（批 B10）：位置（48）与名片（42）消息此前在产物里只是一行
  `[location]` / `[type42]` 占位——原始 XML 在解码期即被丢弃，索引里也没有落点。现在有了一条
  与 `msg_parts` 同形的旁路表 `msg_extras`：`chat export` 的两个产物会为这类消息渲染
  **结构化字段块**（位置的 `x`/`y`/`label`/`poiname`…，名片的 `username`/`nickname`/`alias`…），
  MCP `get_message_parts` 信封多一个与 `parts` 平行的 `extras` 键。**需先跑一次
  `agent-wechat extras rebuild`**（幂等；与 `appmsg rebuild` 同款，**不随 export 自动生成**）；
  没跑过时产物里一行都不印。字段走**白名单**：`antispamticket`（加好友凭据）、
  `brandHomeUrl` / `biznamecardinfo`（官方号装修块）等一律不进产物。**`messages.content`
  的形态一个字节没改**（`[location]` 在索引里照旧，产物里被结构化块取代）。
- **渲染与解析**（批 B6）：
  - **Markdown 产物对用户内容做硬转义**（EA-037，行为变更）：**所有用户内容**（正文 / 昵称 / 转账字段 / appmsg 的标题、描述、
    引用正文、文件名、字段表 / 会话标题）里的 Markdown 元字符现在反斜杠转义（行内集合；
    `#` `>` `-` `+` `*` `=` `1.` 只在行首；行首缩进也转义）——此前一条
    `![](http://evil/x.png)` 的消息会在产物里变成**远程图片引用**（打开导出即发起请求）。
    **普通内容的渲染结果不变、产物源码变**（多了 `\`）；**结构类内容**（假标题 / 假列表 /
    假引用块 / 远程图片引用）的渲染结果**正是本次要改掉的东西**，它们从「被当结构解析」
    变回字面文本。补记两处边界（复审实测后收口）：**「行首」按 CommonMark 的算法算**——
    最多 3 个空格（或凑不满 4 列的制表符）之后仍算行首，此前只看第 0 列，`"   # 标题"` 与
    `"标题\n ==="` 都真的成了结构；**行结束只认 `\n` / `\r` / `\r\n` 并统一成 `\n`**（裸 CR
    在按规范切行的渲染器里也是行结束）。**缩进满 4 列的行**改为把行首那一个空白字符写成
    实体——不再成缩进代码块，也**不会**留下可见的 `\`（曾短暂用过「行首插反斜杠」，但
    `\` + 空白不是合法转义、反斜杠会渲染出来：400 条真实 appmsg 抽样里 57 条命中这一档，
    其中 56 条是段落续行、本来就不成代码块，那是纯代价）；只有空白的行不动
  - appmsg 链接块补上 **URL 守卫**（EA-034）：`javascript:` 等不再成为可点链接——判据与
    朋友圈模板共用一处（`chat_text.url_is_safe`），不安全的 URL 降级成可见的纯文本。
    修轮再加第二道**目的地**判据（`chat_md._md_dest_ok`）：URL 里含空格 / 换行 / 制表符 /
    `(` `)` `<` `>` 时**同样降级成纯文本**——这几种字符会让 `](…)` 在用户内容处提前结束，
    其后的 `![](http://…)` 就落回正文变成**真的图片引用**（两个 reader 实测）。代价：这类
    URL（典型是带括号的维基链接）在 `.md` 产物里不再可点（`index.html` 不受影响，
    那边没有 Markdown 语法）
  - `chat index` 现在列出**只有 Markdown 产物**的会话（EA-035；此前用 `--format md` 导出的
    会话整批不出现在索引页上）；名字链到存在的那份
  - 视频**缩略图**不再被当成「已导出」（EA-036；此前渲染成指向 jpg 的 `<video>`，坏播放器）
  - `<?xml` 后跟超长无 `>` 串时的**二次回溯**修掉（EA-001：320 KB 15.6s → 0.38s）
  - `recent` 的同秒消息改为按 `local_id` 定序（EA-016）；朋友圈解析边界补两处兜底
    （EA-033 的超长 `createTime`、EA-104/105 的异常面）
  - `chatview.write` 的 chmod 失败不再把**已落盘**的产物当成没写成（EA-109）；
    向量维度的失败面从循环中途的裸 sqlite 错误提前到首批落盘之前（EA-123）
- **向量索引**（批 B8）：
  - **`--rebuild` 中断后的恢复路径变了**（EA-043）：清表与重置进度现在是**同一笔事务**，
    重建进度由 `rebuild` **显式**重置（此前靠 DROP 顺手删）。用户可见的效果：中断的 rebuild
    之后**不带 `--rebuild` 重跑即可续跑**（改动前那条路会从 0 重来）；文档三处把「随时可停
    / 自动续传」限定为「不带 rebuild 的续跑」，`rebuild` 会重置进度这条写明（此前两句并列
    陈述，读者会以为 rebuild 也能续）
  - **增量嵌入永不重扫被改写的行**（EA-057，只补文档）：水位线只按消息 `id` 推进，同一条
    消息的内容被改写（撤回/编辑）不会再被扫到；需要时 `--rebuild` 全量重建（ARCHITECTURE
    §7 与 TOOLS/USAGE 都已写明）
  - 嵌入返回的向量条数不足时**报错**而不是静默截断（EA-059；文案指向「重跑即可续跑」，
    不是 `--rebuild`）
  - 模型缓存的**下载回退条件收紧**（EA-060）：只有「缓存缺失」才回退下载——判据是缓存目录
    本身（读不了 ⇒ 报错），因为真 fastembed 把缺缓存与坏缓存压成同一个 `ValueError`
  - **可选**：修复期不涉及迁移；`vector_watermark` 现在会随 rebuild 累积别的模型的行（几行
    文本、无读取方，见 EA-043）
- **媒体与 CDN**（批 B5）：
  - **崩溃后残留的分片明文会被自动清扫**（本批唯一的**破坏性**行为）：临时目录名现在带
    pid，每次运行（每进程第一次解密之前）清扫 `tmp/` 下**确定没有活进程持有**的
    `awdec-<pid>-*` 目录。判据是 `os.kill(pid, 0)`：**判不出来一律留着**（别人的进程、
    探测失败），非本工具形态的目录一律不碰。⚠️ **旧版本留下的 `awdec-*`（无 pid 段）不会被
    清**——那种形态判不出归属，需要手动 `rm -rf`；本机实测当前 `tmp/` 为空
  - **4xx 不再重试**：`404/410` 等确定性失败直接报「服务端已清理（HTTP 4xx）」，不再
    白等两次退避、也不再被包装成「下载失败（重试 3 次）」；解密失败同样不再重试（它与网络
    无关），根因不再被改写成网络错误。取舍：CDN 边缘的**暂态** 404 会丢掉一次可恢复的下载
  - **贴纸计数口径位移**：没有凭据 / 定位不了那一行 / 承载它的分片读不出来 → 从 `failed`
    改计 `missing`（`failed` 只留真正联网失败的）；分片级失败另在 `degraded` 里说明
    （与「本机没有凭据」区分）
  - 响应头说「加密」而 XML 没给密钥时不再静默返回密文（与请求前那条同族早退对称）
  - `counts[*].skipped` 的口径补上「**本轮内重复**」（同一个贴纸 md5 只取一次件）
  - 文档订正：SECURITY §1 例外 3 的目标域补全三个后缀与实测占比 + 端口既知代价
- **密钥与解密链**（批 B4）：
  - 引导的**诊断分叉**：`bootstrap` 在「一个库都没能读到」时改说权限问题（给「完全磁盘
    访问权限」指引），不再把它混进「捕获值未通过 HMAC 校验，请重试」——此前用户会一遍遍
    重跑 sudo 引导，而真问题是读不到库
  - `status --verify-keys` 的 `HMAC N/N` 后补「（另有 N 个库读不到）」；`status` 新增一行
    备份排除的**真实状态**（只读查询 `tmutil isexcluded`，与 purge 的核查同源；查不出来时
    不印——「判不出来」与「没排除」是两件事）——这条安全控制此前完全不可观测
  - 引导结束时的**非致命警告**（sudo 下属主未归还等）改为 `⚠️` 一行，不再把整次引导判负
  - `AGENT_WECHAT_HOME` 为空时回落默认目录（`Path("")` == `.` 会让密钥缓存落进当前工作
    目录）；相对路径直接拒绝并给 hint
  - 微信目录**不可搜索**（无完全磁盘访问权限）与「目录不存在」分开报错——此前一律报
    「没找到账号」
  - **图片密钥验证门修好一半**：样本优先取 V2 dat（V0/V1 样本的解密输出与 aesKey 无关，
    会让验证门空转、放行错钥）；kvcomm code 排序，去掉「哪把钥匙先被试」的文件系统依赖；
    一个 V2 样本都没有时回落现行为，但把 aesKey 标为**未验证**并在 `degraded` 里说明
  - `sqlcipher` 命令改走 stdin：派生密钥不再出现在进程命令行（`ps` 可见），错误文案相应
    从「Parse error in 3rd command line argument」变为「Parse error near line N」；
    解密失败的 stderr 不再预先截断（脱敏需要完整 64 位密钥形态才认得出）
  - 密钥缓存的**形状**损坏（合法 JSON 但根/条目不是对象）与 hex 长度不符一律按「缓存损坏」
    处理并指向重新 bootstrap——此前在前者上裸抛 `AttributeError`
  - `pgrep` 补超时（卡顿时不再挂住）；lldb 捕获的读循环不再被**半行**输出钉住；收尾只向
    本次捕获的进程组发信号，不再按名字 `pkill -9 -x lldb`（那会连坐用户自己的 lldb 会话）

- **`semantic_search` 不再因缺少密钥缓存整条失败**：展示名富化读不到名册时回落裸
  `chat_id`（与 `search_history` 同一条降级），此前 `purge --keys` 之后该工具 100% 报
  `KeyNotFound` 并把用户引向需要 sudo 的 bootstrap

### 架构深化重构（C1–C8 + 3 个缺陷修复）

内部重构为主。用户可见的变更**只有下列 10 处**：

- CLI `recent -n` 的上界与 MCP 对齐 **1-500**（原为无上限）
- `export_full_history` 的 `contact` 歧义从「误报成找不到」改为返回 `need_confirm`（候选含 kind）
- `list_contacts` / `search_history` 的 `limit` 补下界 1（原为原样透传，`-1` 会变成 SQLite 不限量）
- 错误路径不再杀死 MCP server：`SystemExit` 曾逃出工具处理器（微信未运行时调 5 个工具中的
  任意一个必现），现统一返回 `{"error"[, "hint"]}` 信封；`docs/TOOLS.md` 那句
  「工具不抛异常到传输层」由此由假变真
  （订正，EA-027：那次修复覆盖的是 `Exception` 面；`SystemExit` 由**另一条不变量**兜住
  ——core 任何模块都不抛它，`tests/test_errors.py::test_core_never_raises_systemexit`
  按 AST 钉住。TOOLS 的表述已同步收窄）
- **模型不一致**的错误现在带「：请改用 rebuild=True 重建」后缀与 hint——受影响的是
  MCP 的 `semantic_search` / `build_vector_index` 与 CLI 的 `semantic` / `vector-build`
  （原 `semantic_search` 的文案止于「不一致」，无后缀、无 hint）
- **全量导出**（`--full`）此前会清掉**其它账号**的导出水位线，令它们下次白跑一次全量；
  现只清目标账号
- 多账号 `vector-build` 的进度（`rows`）会随账号切换**倒退**；现为全局累计
- MCP `list_contacts` 的返回类型注解由 `list[dict]` 放宽为 `list[dict] | dict`——错误信封
  必须能过 SDK 的返回标注校验（原先只声明数组一种形状，出错即退化成 `UnexpectedToolError`，
  core 写好的中文修复指引到不了 agent）
- CLI 的错误路径统一：`decrypt` / `inspect` / 密钥缺失等此前把 Python traceback 直接抛给
  用户，现为单行中文 stderr + 退出码 1（上面第 4 条只覆盖了 MCP server 一侧）
- 长任务失败文案的长度上限落定为 **300 字**（`errors.redact` 的上限）；此前 `tasks` 侧另有
  一道 500 字切片，因排在 redact 之后执行而恒定不生效，已删除

同时修正：`paths.key_info_db` 此前返回 `.dat` 而非 docstring 所述的 `.db`。

打包面：`pyproject.toml` 未限定 sdist 收录范围，hatchling 默认按 VCS 跟踪面整棵工作树打包
——`uv build --sdist` 实测产出 55 个条目，含 `docs/`(13)、`tests/`(14)、`skills/`、`spike/`、
`.mcp.json`、`.codex/config.toml`。现用 `[tool.hatch.build.targets.sdist] include` 收窄到
`src/agent_wechat` + `pyproject.toml` + `README.md`（21 条），并已验证可从该 sdist 反向构建 wheel。

## [0.1.0] - 2026-09-10

首个可用版本。**仅限本机自用，勿公开分发**（见 SECURITY.md §5）。

### 新增

- **登录态检测**：`pgrep -x WeChat` + `lsof -n -P` 判定微信运行与当前登录账号（无侵入）
- **密钥引导（bootstrap）**：lldb 断点 `CCKeyDerivationPBKDF` 捕获 32 字节 passphrase；
  PBKDF2-SHA512(256,000 轮) 每库派生 + page1 HMAC-SHA512 自验证（公式经对照实验
  真假双向验证）；缓存按账号分键（0600）；引导后一切操作零特权
- **解密层**：db+wal+shm 三元组快照 → sqlcipher raw-key 导出；临时明文 0700 用后即焚
- **消息读取**：基于微信 4.1.13 实测 schema——`Msg_<md5>` 每会话一表、跨分片时间分区、
  WCDB zstd 压缩解码、`local_type` 掩码、群消息发送者前缀解析；近期读取按最新分片
  优先早停
- **全量导出**：流式批处理（恒定内存）、幂等主键 `(account, chat_md5, shard, local_id)`、
  水位线断点续传、导出与内容修正解耦的 upsert；本机实测 84.1 万条 / 772 会话
  约 1.5-2 分钟
- **本地检索**：SQLite + FTS5 trigram（≥3 字精确子串 + snippet 高亮），
  1-2 字自动 LIKE 兜底
- **MCP Server**：7 个工具（stdio）：`get_account_status` / `list_contacts` /
  `get_recent_messages` / `export_full_history` / `get_task_status` /
  `search_history` / `build_vector_index`（预留）
- **CLI**：status / bootstrap / decrypt / inspect / contacts / recent / export / search
- **集成**：Claude Code 项目级 `.mcp.json`；Codex `config.toml` 配置示例；
  `wechat-reply` Skill（回复建议工作流）
- **隐私控制**：只读微信目录（代码级保证）、Time Machine 排除、passphrase 0600、
  sudo 环境自动归还文件属主

### 已知限制
- 多次中断的向量构建（每次都从中断点续跑）完成后，`vector_meta.skipped` 只统计最后一段的跳过量
  （`embedded` 不受影响，始终是实时准确值）；`--rebuild` 一次性完成时两个计数都准确。
- 「上文」前缀取**上一条入索引消息**（媒体占位等不入索引的消息不计入），
  而非字面上的前一条消息。

- 向量语义检索未启用（`build_vector_index` 为占位，见 ARCHITECTURE.md §6）
- 群聊发送者显示为 wxid（群昵称映射未实现）
- 导出不含媒体文件本体（仅类型/元数据提示）
- 微信升级后需重签名 + 重新 bootstrap（见 TROUBLESHOOTING §4）

### 技术笔记

- 微信 4.1+ 内存中不再缓存 raw key（仅存登录时派生的 passphrase），旧的内存模式
  扫描路线在本版本上不可行
- `xwechat_files/all_users/login/<wxid>/key_info.db` 为明文 SQLite（56 行被包裹的
  密钥 blob）；经系统化 HMAC 验证排除纯文件解析路线（spike 脚本留档于 `spike/`）
- 同会话消息跨分片按时间分区且 `local_id` 各分片独立计数——去重键必须四元组

## [0.1.1] - 2026-09-10

文档评审（三路独立审查：代码准确性 / 一致性 / 编造与敏感承诺）后的修复。

### 修复

- **Time Machine 排除**：由"文档声称"变为代码保证——`ensure_home_dirs()` 首次调用时
  自动执行 `tmutil addexclusion ~/.agent-wechat`（幂等、失败静默，可 `tmutil isexcluded`
  验证）
- **search_history 账号隔离**：此前检索固定取索引首行账号的数据，多账号机器上会串号；
  现在 `search` 强制显式 `account` 过滤
- **search_history 联系人解析**：展示名现在真正可解析（经联系人消歧）；未命中返回
  `error`、命中多个返回 `need_confirm`，不再静默退化为全库检索
- **Skill 纳入仓库**：`skills/wechat-reply/SKILL.md` 随仓库分发，INSTALL 的安装指引
  现在可执行
- 文档修正：`decrypt --out` 持久明文例外已如实标注；get_account_status 返回结构、
  示例中本人消息的 sender、单库失败的中止行为、快照一致性边界、`server_id` 为预留
  字段、`tasks.json` 存储清单、失效锚点与伪命令等 12 处

## [未发布]

### 向量语义检索（semantic_search）

- 新增 `semantic_search` MCP 工具与 `agent-wechat semantic` CLI：本地语义检索，与 FTS5 关键词检索互补
- `build_vector_index` 由占位 stub 落地为完整实现：后台长任务 + 断点续跑；新增 `agent-wechat vector-build`
- 嵌入全程本机（fastembed + bge-small-zh-v1.5，无 torch），聊天内容零外发
- 新增依赖：fastembed、sqlite-vec（单文件索引内建 vec0 虚表）
- 既有 `search_history` / `search` 行为不变

### 已知限制（向量语义检索）

- 增量运行（省略 `--rebuild`）的上下文前缀不连续：`上文:` 前缀在同一轮运行内按会话累积，
  各会话本轮第一条被嵌入的消息没有前缀；需要完整上下文时用 `--rebuild` 全量重建
- 语义检索没有相关性阈值：KNN 恒返回最近的 `k` 条（无论距离多远），`distance`（cosine，
  越小越近）原样返回，由调用方判断可用性
- 全局（不限会话）检索是暴力扫描、无 ANN；能解析、但没有任何已入索引消息的会话返回
  0 命中且无提示，与「确实没有命中」不可区分（展示名须经 `contact` 解析，未命中 / 重名会报错）
- 索引由其它模型构建时必须 `--rebuild`，不会混用不同模型的向量

### 入口策略统一（C2）

- 抽出用例层 `usecases.py`：limit 归一化、contact 解析与结果形状只实现一次，
  `mcp_server.py` / `cli.py` 收缩为参数编组与渲染
- **行为变更**：`export_full_history`（与 CLI `export --contact`）遇到重名不再误报
  「找不到联系人」，而是返回含 `kind` 的 `need_confirm` 候选；未命中统一为
  「找不到联系人「XXX」，请用 list_contacts 查询」
- **行为变更**：CLI `recent -n` 上界对齐 MCP 的 500（此前 `-n 1000` 会返回 1000 条）
- CLI `recent` / `search` / `export` / `semantic` 的消歧输出统一：候选（含 `kind`）到
  stdout、一行说明到 stderr、退出码 1

### purge 命令

- 新增 `agent-wechat purge`，按范围销毁本地产物：`--keys` / `--index` / `--tmp` / `--all`
  （09-29 补上 `--media` 与 `--moments`，见下一节）
- 默认 dry-run，`--yes` 才执行；删完给出残留核查（计划内是否清空、按范围保留了哪些、
  仍有进程持有哪些文件、`$TMPDIR` 遗留的 `awcap_*`、Time Machine 排除状态、本地快照）
- 拒绝执行的三种情形：有进程持有待删产物；待删路径是符号链接——**文件型具名产物（`--keys`/
  `--index` 的目标）本身是链接时无条件拒绝**（`unlink` 只删链接、目标必留存，核查会报「已清空」）；
  **目录型具名产物（`--tmp` 的目标）与 `--all` 走 `rmtree`，还会扫各自那棵树，只拒绝解析目标
  落于 `~/.agent-wechat` 之外（或判不出来）的链接**——树内的随整树一并删除，huggingface_hub 的
  `models/` blob/snapshot 布局就是这种；`AGENT_WECHAT_HOME` 指向不像数据目录的位置（空值会被
  解析成当前目录，或指向 `/`、`~` 及其祖先）时，dry-run 与 `--yes` 两处都拒绝
  （更正，2026-11-26：自 EA-003 起空值已回落默认目录 `~/.agent-wechat`，只有相对路径才按当前目录解析；
  这条闸门现在拦的是相对路径）
- 只做 CLI，MCP 工具面不变

### purge：补上 `--media` / `--moments` 两个具名范围（**行为变更**）

09-13 的 purge 只认识三个范围，而 `media/` 与 `moments/` 是更晚落地的两类产物（09-15 /
09-16）。实测后果：`media/` 有 **10.22 GB**、489 个会话目录，内容是**解密后的**图片/视频/
语音（32,093 个文件）外加 5 份**用浏览器双击就能打开的**会话 HTML/Markdown——而它在计划表里
印成「（不属于任何具名范围）」，整行**没有敏感度、没有重建代价**，比同目录里 5.59 GB 的
`index.db` 还不可见。用户可见的变更：

- 新增 `--media` / `--moments` 两个开关，与既有三个可任意组合；`--all` 语义不变（超集）
- **目录型产物改显整树体积**（原为 inode 自身大小，渲染器只好一律印「—」）——修在源头
  `_item()`，于是计划表与 `--yes` 汇总行是同一个数字；代价是最大的一项不再看起来无事发生
- `models/` 与 `tasks.json` 从 loose 段移入 items 段，因此也拿到「敏感 / 重建代价」两列
  （此前只有一句「已知产物：…」）
- 真正无主的条目，敏感度列由**留白**改为 **`未知`**——留白读起来是「已检查过、不要紧」，
  而真实含义是「没人认识它」
- 请求一个不存在的范围改为**响亮拒绝**（`PurgeRefused`，退 1）。此前是静默空操作：印一张
  空表、报「已删除 0 项，释放 0 B」并退 0
- 内部：`Artifact.label` 字段删除（最后一个读者随 loose 分支一起消失，留着就是无人核对的
  第二份来源）；范围名此前在三处枚举，后两处（`cmd_purge` 的 scopes 元组与 `_build_parser`
  里手写的范围校验）已改为从产物表演绎；`media/` 与 `moments/` 的路径同理收敛到各模块的
  `export_root()`——它们此前在 5 处内联拼写

### 会话级销毁（`purge --chat` / `--undo` / `--excluded`）

销毁的**第二个轴**：按会话删，且删除必须**永久**。既有的五个具名范围只回答「删哪一类文件」，
`export --full` 一跑被删的就原样回来——那在「回收空间」的语义下正确，在**隐私**语义下不成立


- 新增 `agent-wechat purge --chat <会话> [--yes]`：删该会话在本工具里的副本——`messages`
  （FTS 由既有触发器跟随）、向量、`msg_parts`、`media_refs`、`display_names`，以及
  `media/<会话md5>/` 整份导出物；与具名范围 / `--all` **互斥**（退 2），默认 dry-run
- 新增排除清单 `~/.agent-wechat/exclusions.db`（新模块 `exclusions.py`）：墓碑**逐条**刻在被删
  那批 `msg_key` 上，由 `store.connect()` ATTACH 进索引连接，四个写入端（`upsert_batch` /
  `upsert_msg_parts` / `upsert_media_refs` / `replace_roster`）在**同一个写事务里**按它拦——
  于是 `export --full` / `appmsg rebuild` / `media rebuild-refs` / 名册重建（15 分钟一次自动
  发生）四条复活路径全部堵住，而删除之后新来的消息照常进索引
- 新增 `purge --chat <会话> --undo`：**只删墓碑，不恢复数据**——被删内容不会因此回来，只有
  将来的新消息能重新入库；要找回须重跑 `export --full`（那时它们不再被排除）。索引已被
  `purge --index` 删掉时照样可用
- 新增 `purge --excluded`：列出排除清单的规模，按会话 md5 分组（不查索引，故 `purge --index`
  之后也能跑）
- `exclusions.db` 是**唯一不可重建**的产物（索引 ≈2.5–3 小时、密钥要重 bootstrap、`media/`
  要从本机重新导出且历史媒体可能已被微信清理，它不能）：`purge --index` **不动它**，`purge --all` 会连它一起清——两种情况 CLI
  各印一句，后者明说「被删内容下次导出会回来」
- 两条顺序约束落在 `purge.execute_chat`：`PRAGMA secure_delete=ON` 在任何 DELETE 之前；墓碑
  **先落**（独立事务提交，成文理由是跨库事务在 WAL 下不保证崩溃中途的原子性）再删，且删除事务
  里从同一谓词重派生一次（`INSERT OR IGNORE`）
- rowid 复用陷阱（`messages.id` 无 AUTOINCREMENT）：删掉持有最大 id 的行后，新消息会拿到
  ≤ 向量水位线的 id、静默不被嵌入；`purge --chat` 在同一事务里把
  `vector_watermark.last_rowid` 降到 `min(水位线, 该账号 max(id))`
- **保证的边界**：是「索引里没有存活行 + 它们的 `msg_key` 进了排除清单」，**不是**「字节层面
  不存在」——`secure_delete` 只清 SQLite 自己释放的页，而 vec0 的 `preview` 列装的是相邻消息的
  正文，chunk 没整块清空时仍可能留在活跃页里。要字节级清除只能 `purge --index` 后重跑 `export`
- 边界：**朋友圈不在范围内**（`moments/` 是一份 HTML 装所有人，不按会话分目录），计划表会把这句
  原样印出来；只删本工具的副本，微信容器一个字节都不动
- 计划表另写明**「执行期间正在跑的导出任务会因写锁而失败」**——本命令先取写锁再读，另一侧拦不住
  （purge 是独立进程，`tasks` 注册表一读就把 running 误判成 failed），只能先说
- **会话一条消息都没有时照样走完整流程**：计划表各项 0 条、**不写墓碑**（边界是「只清当时已有的」），
  但 `media/<会话md5>/` 那一行是真的——它存不存在与索引里有没有行无关（典型是 `purge --index` 之后
  索引被逐会话重建、这个会话还没被重新导出），`--yes` 会把它删掉
- 计数诚实（`on_skipped` 契约）：导出 / 回填的返回值只数**实际入库**的行，被排除挡下的以一条
  降级（stderr）报出「跳过 N 行（已排除）……」——量词是**行**不是「条」：`media rebuild-refs`
  与 `appmsg rebuild` 一条 `messages` 都不写，回调拿不到消息条数
- **`rows` 的语义随之变了**（CLI 与 MCP 同源，有意为之，spec §5.4）：`export_full_history`
  完成后的任务 `rows` 读的就是上面那个返回值，于是从「**读到**多少行」变成「**写入**多少行」；
  CLI 侧同源的还有 `appmsg rebuild`——`parts` 报的是**落库**条数，被墓碑挡下的不再计进去。
  **MCP 面的承诺补在 `docs/TOOLS.md` §5**（两个 kind 的 `rows` 分开写清，并记上被排除挡下
  时随任务记录带回的 `skipped`），agent 若据 `rows` 判断导入了多少，读到的就是新口径
- 只做 CLI，MCP 工具面零变化

### 群成员显示名

- 群消息的「发送者」不再显示 wxid：索引库新增 `display_names` 名册表，查询时
  `LEFT JOIN` 并在 `COALESCE` 里回落存量值——**存量的 43.9 万行一个字都没改**
- 名册来源是 `contact.db`：群昵称取 `chat_room.ext_buffer` 的 protobuf（字段 f2，
  可选），依次回落备注、昵称、username
- 改完备注或群名片后**不需要重新导出**：查询前按 900 秒 TTL 自动刷新名册，
  刷新失败不阻断检索
- 实时路径（`recent`）走内存名册换名；`iter_all`（导出用）**保持产出 wxid**，
  由查询时 join 统一覆盖——新数据与存量因此不会分道扬镳
- MCP 的发送者渲染补上 `is_self` 判断，与 CLI 对齐

### 微信库结构漂移的处理

- 新增 `schema.py`：声明四个能力（`contacts` / `roster` / `messages` / `username_pool`）
  各自必需的表与列；`MessageReader` 打开库后用 `PRAGMA table_info` 探测（单表 0.017 ms，
  实例级缓存）
- 漂移时按能力处理：`contacts` / `messages` / `export` **报错**（唯一来源，降级会产生
  「没有这个人/没有消息」的假象）；`username_pool` 跳过读不到的源；`roster` **逐源降级**
  （群昵称与备注昵称物理无关，少一个仍有另一个）
- 降级时结果里带说明：CLI 走 stderr（不污染 stdout），MCP 信封加 `degraded` 键
- **不掩盖自家的 SQL bug**：探测只保声明过的列，SQL 引用了未声明的列时照旧崩
- `docs/schema-4.1.13.md` 补齐了 `contact.db` 的表结构（此前只有描述性列举）
- 已知限制：名册刷新若恰好撞上漂移，那份不完整的名册会被连同新的时间戳一起写进索引库，
  **触发刷新那一次**仍报降级，此后 900 秒内 `search` 静默（`degraded` 为空）；漂移不消失
  则每个 900 秒窗口都如此重复（详见 USAGE.md §2）

### 媒体解密与导出

- 新增 MCP 工具 `export_chat_media` 与 CLI `agent-wechat media export`：按会话导出三类媒体，
  产物落 `~/.agent-wechat/media/<会话md5>/<类型>/<月份>/`（目录 0700、文件 0600，微信目录仍只读）
- **图片**：dat 容器解密（V2 = 15B 头 + AES-128-ECB 段 + XOR 尾，V1/V0 见 spec §2.1）。
  密钥**纯磁盘推导**、无需特权：`code` 取自 kvcomm 文件名、`aesKey` = md5(code+裸wxid) 前 16 字符、
  `xorKey` 由样本 dat 尾部统计得出；推导结果**必须**用样本 dat 验证，不验证不交付
- **语音**：`media_*.db` 的 `VoiceInfo.voice_data`（明文 SILK）→ pilk 解码 → 24kHz 单声道 WAV
- **视频**：聊天视频本身是明文 mp4，直接复制（本体不在时回退缩略图）。会话归属见下文
  「视频导出改为按索引归属」——视频树 `msg/video/{月份}/` 本身没有会话维度
- 新增 CLI `media rebuild-refs`：全量重扫分片回填 `media_refs` 索引（幂等 upsert、
  **不重写 messages**），为本次新增之前的存量历史补上「消息 → 媒体文件」映射；
  新导出会与消息同事务顺带写入
- 新增依赖：**pilk**（SILK 解码，**GPL-3.0**——本仓库为个人自用、不公开分发，不受其
  传染性条款约束；若将来分发须重新评估）

> **更正（2026-10-29）**：本仓库已公开发布并以 **GPL-3.0** 授权——`pilk` 的传染性条款
> 现在**适用**，整仓的许可证正是据此选定。上面那条原样保留，作为当时的记录。

### 已知限制（媒体解密与导出）

- **`missing` 是常态、不是错误**：微信按需下载并定期清理本地媒体，磁盘上留下的只是历史的一小部分。
  本机实测：84.1 万条索引里有 39,344 条图片消息 / 4,626 条视频消息，而 attach 树里只有
  198 个 dat、0 个视频本体、30 张视频缩略图
- wxgf 图片（本机约占图片的 11%）需 **ffmpeg** 转首帧 JPEG；无 ffmpeg 时存 `.wxgf` 原容器
  并在 `degraded` 里说明（能力级降级，不影响其余导出）
- 朋友圈**不在本期枚举范围**：本地缓存图（本机 27 张，`cache/*/Sns/Img/`）与聊天图同一把钥匙、
  可解，但导出路径只枚举 `msg/attach/<会话md5>/` 与 `msg/video/`，不碰该目录；
  远程媒体需联网，另立设计
- 微信侧未下载完成的截断图解出来仍是不完整 JPEG——如实导出，不做修补
- `image.missing` 计数当前恒为 0（图片导出直接扫磁盘目录，不按消息逐条清点），
  为将来 `media_refs` 驱动的按消息导出预留

### 媒体与消息关联（`get_message_media` / `media locate`）

- 新增第 11 个 MCP 工具 `get_message_media` 与 CLI `agent-wechat media locate`：按消息回答
  「有没有媒体、什么类型、本机在不在、在哪」。`export_chat_media` 按会话批量导出且信封不回传
  文件清单，这里由调用方用 `keys` 收窄范围，所以逐条回传明细不会膨胀上下文
- **三处消息信封新增稳定标识 `msg_key`**：`get_recent_messages` / `search_history` /
  `semantic_search` 返回的消息统一带 `account|chat_md5|shard|local_id`（由消息的身份/位置
  字段派生，跨导出不变），用来把检索命中交给 `get_message_media` 指认消息。它与
  `search_history` 里既有的 `id`（`messages.id`，DB rowid，随重建变化）**不是一件事**——
  字段名之所以不叫 `id`，也因为那个名字在检索命中里已被占用
- 四态 `status`：`none`（不属于本功能覆盖的媒体类型——文件、位置、appmsg 等都归这里，
  **不是**「这条消息没有媒体」；**贴纸不在此列**，见下文「贴纸可读标识」；
  **只在给了 `keys` 时才可能非零**——省略 `keys` 时它恒为 0）/ `exported`
  （产物已在本机，`path` 是绝对路径）/ `exportable`（有媒体、本体还在微信里，未导出；
  **贴纸永不产出这一态**）/ `gone`（有媒体但本机找不到；**贴纸的 `gone` 说的是
  「取不出来」**，见下）。判定顺序严格按此序；信封另给 `counts` 汇总与 `by_kind` 拆分
  ——各类的本机可得率相差几个数量级，池化会把「语音几乎全可导出」与「图片视频与贴纸
  几乎全 gone」加成一个数字
- 索引为空（从未跑过 `export_full_history`）时，MCP 信封带 `hint` 说明——否则那份
  「`counts` 全 0 + `messages: []`」与「这个会话没有媒体消息」逐字节相同
- **`gone` 是常态、不是错误，且不是「微信把老媒体清理干净了」那种一次性事实**：微信只为
  **近期（尚未导出）**的消息保留媒体本体，所以对索引内已有的消息，图片本体兑现率约
  **0.005%**（2 / 39,307）、视频 **0**（/ 4,404）——导出更多历史会把那些消息带进索引，
  它们仍在的本体才可见。语音相反：本体存在 `media_*.db` 里、微信不清理，**7,390 条 100% 有
  本体**，因此 **`exportable` 在本机实质上是语音专属状态**
- `exportable` 只保证有可定位的**产物**：视频命中缩略图时也算（本机只有一张 jpg，`mp4`
  本体不在）——逐条明细不区分这一点。语音库读不到时降级，**尚未导出**的语音一律按 `gone`
  呈现（已导出的仍照实报 `exported`），不假装成 `exportable`
- **不写微信目录、不写 `out_dir`、不联网**：判定只做 `pathlib` 探测与索引只读查询——唯一的
  磁盘写入是**语音本体判定**要解密 `media_*.db`，明文只在 `tmp/`（0700）短暂存在、用后即焚
  （既有机制，见 SECURITY.md §4「临时文件」；零网络例外无需新增）

### 视频导出改为按索引归属（**行为变更**）

- **多会话导出视频从此成立**：`msg/video/{月份}/` 这棵树没有会话维度，此前只有「恰好一个
  会话」时才归属，多会话直接跳过并记 `degraded`（文案：视频为账号级枚举，无法归属具体会话）。
  现在按 `media_refs` 里每条视频消息的 `file_key` 逐个定位本体，任意会话数都能归属
- **新增对索引的依赖**：视频导出要查 `media_refs`（用例层打开索引库并交给导出）。**视频一条
  都导不出时不再是静默的 0 条**（此前直接按目录枚举），而是按成因分报三种情形——各自能做
  的动作不一样，混成一句话会把用户支去跑修不好的命令：
  1. 该账号一条视频引用都没有 → 索引建立在 `media_refs` 之前 → 跑 `agent-wechat media rebuild-refs`
  2. 请求的会话在索引里没有视频引用（该账号其它会话有）→ **无需修复**。注意这只说明「没有
     引用」，**不等于**这些会话确实没有视频消息——索引里本就有视频消息拿不到引用
     （实测 222 条），它们的会话会被归到这一条
  3. 请求的会话**有**引用、但它们的**消息**不在索引里 → 只有**导出这些会话的历史**有效
     （`export_full_history` / CLI `export` 会同时写入消息与媒体引用；`media rebuild-refs`
     **只写引用、不写消息**，对这种索引永远修不好）
- **视频导出不再有账号级兜底**：索引库打不开（损坏/不可读）时**本次不导视频**并如实降级——
  绝不退回旧的账号级枚举：那会把账号视频树里的**全部**文件写进本次请求的会话目录（错归属，
  比缺归属更坏）。其余类型（image/voice）照常导出
- **`video.missing` 的含义变了**：此前只数「已在磁盘的文件读不出来/写不下去」（本机通常为 0）；
  现在还会数「有视频消息但本机没有本体也没有缩略图」——微信按需下载并定期清理，本机实测
  4,626 条视频消息里只有 30 个文件还在。**几千的 `missing` 是如实回答，不是故障**；
  真正的故障看 `ok`/`thumb` 是否意外为 0
- 产物命名与落盘布局**不变**（`{out}/{会话md5}/video/{月}/{file_key}.mp4` /
  `{file_key}_raw.mp4` / `{file_key}_thumb.jpg`，目录 0700、文件 0600），既有产物不受影响
- 不导视频的调用（`kinds` 只含 image/voice）**不碰索引库**，行为与失败面完全不变

### 朋友圈读取与导出（moments export）

- 新增 MCP 工具 `export_moments` 与 CLI `agent-wechat moments export`：读取本账号可见的
  朋友圈动态（正文 / 作者 / 时间 / 评论 / 点赞），导出为**单文件自包含的 HTML 时间线**，
  双击即可离线阅读
- 数据源是微信的 `db_storage/sns/sns.db`（复用既有 passphrase 解密，不进 `index.db`）；
  产物落 `~/.agent-wechat/moments/`（目录 0700、文件 0600），微信目录仍只读
- **新增一条显式的「零网络」例外**：朋友圈的媒体全部是远程的，只有显式指定
  `--with-media`（CLI）/ `with_media=True`（MCP `export_moments`）时才联网下载并解密；
  **默认全程零网络，一个请求都不发**。联网时只连微信 CDN——后缀 `*.qpic.cn` /
  `*.video.qq.com`，**本期起另加精确主机 `wxapp.tc.qq.com`（不含子域）**，见下文与
  SECURITY.md §1——**直连不走代理**、只携带微信自己签发的 token
  （详见 SECURITY.md §1「零网络例外」）
- 产物页首如实标注**「这是微信本地缓存窗口，不是完整历史」**（本机实测 1,923 条覆盖
  2013-02 ~ 2026-09，且密度极不均）
- 三个新模块：`moments.py`（离线解析）、`sns_media.py`（当时唯一直接向微信 CDN 发请求的
  模块：URL 构造 →
  直连 → WX-ISAAC64 流解密，含域白名单与跨重定向校验）、`moments_html.py`（渲染）
- **`media_failed` 是常态而非错误**：微信服务端会清理老媒体，本期 620 条可下载媒体实测
  58 条未落盘（约一成，且 58 是上界）；单条媒体失败只计数，不中断整次导出
- **`--limit` 截断留下的是最新的动态**（此前按库里的扫描序截断，留住的是**碰运气的那一段**
  ——本机实测 `limit=2` 留在 2024-11-14/11-23，而真正最新的两条在 2026-09-13/09-14，
  `window` 也跟着报错）
- **解析失败不再无声**：MCP 信封的 `counts` 新增 `failed`（动态 XML 解析失败的条数，
  与 `media_failed` 无关），`degraded` 与产物页首各有一条说明。此前微信改了动态的 XML
  形状会得到「退出码 0 + 0 条动态 + 空降级」，与「这个账号没有朋友圈」逐字节相同
- 同类降级**只写一条并带条数**（此前每条「解密后不是已知图片格式」的媒体各写一行、且不带
  条数；纯网络失败则完全不写行）
- **回复显示昵称而不是 wxid**：微信的 `<ref_username>` 是 wxid（本机 183/183），此前被
  直接当昵称渲染成「小明 回复 wxid_abc123」；现按 `username` 在同一条动态的互动里反查
  昵称，反查不到则省略「回复 X」那段
- **联网加固**：媒体下载的第一跳与每一跳重定向都必须是 **https**（白名单此前只查
  host，`http://shmmsns.qpic.cn/…` 这样的同域明文跳转会被照常跟随，而请求带着 token）
- `sns.db` 里没有 `SnsTimeLine` 表（旧版微信）时抛 `SchemaDrift` 而不是裸
  `sqlite3.OperationalError`（此前 CLI 会印一整个 traceback）
- 本机的朋友圈缓存图（`cache/*/Sns/Img/`）与聊天图同一把钥匙、可解，但**文件名与动态
  对不上**（四种 md5 变体全部 0 命中），本周期不参与——默认产物是正文 + 评论 + 点赞 +
  媒体占位

### 已知限制（朋友圈）

- **缓存窗口**：只覆盖微信本地缓存的滚动窗口，更早的动态不在本机
- **远程媒体成功率受服务端保留策略影响**：本期 620 条可下载媒体实测 58 条未落盘（约一成，上界）
- **`content` 为空**的评论渲染 `[表情评论]` 占位（表情评论即落此支；判据是「空」而不是
  「是不是表情」），本体不下载；分享链接自带的第三方缩略图不是朋友圈
  媒体，不抓取
- 发布 / 删除动态、小程序卡片内嵌渲染均不做（微信目录恒只读）

### 会话时间线导出（appmsg 富文本，HTML / Markdown）

- 新增两个 MCP 工具：`export_chat`（§12）与 `get_message_parts`（§13）；工具面 11 → 13
- 新增三个 CLI 命令：`agent-wechat chat export`（某会话 → HTML / Markdown 时间线）、
  `chat index`（已导出会话的索引页）、`appmsg rebuild`（回填 appmsg 原始载荷）
- **appmsg 的原始 XML 首次落库**：索引库新增 `msg_parts` 表，`raw_xml` 是正文的**权威**，
  `appmsg_type` / `ref_svrid` / `ref_msg_key` 是它的**投影**（存在的唯一理由是「不必解压就能
  筛选与重解析」）。`messages.content` **一字未动**（仍是 `[appmsg: 标题]` 投影）——改它要
  重建 FTS + 向量两套索引
- **解析形态是本轮最大的一处实测**：群消息的 `<sender>:\n` 前缀**没有被剥掉**（`reader` 只对
  文本消息剥），`<?xml?>` 声明可能缺失。不做规范化，appmsg 的可解析率只有 **32.8%**；三步
  规范化后 **99.9985%**（66,655 / 66,656，**设计期普查的语料**）。**真机回填重扫实测
  `unparsed` = 0**（66,669 条，见 FAQ Q17）—— 两个分母不同时点，别并排当同一个读。若按
  「`content` 就是 XML」写实现，**2/3 的 appmsg 会静默消失**
- **四类具名建模**（引用 57 / 链接 5 / 文件 6 / 转账 2000），其余类型进 `fields`（点分路径）；
  含义未确认的类型回落成 `appmsg:<type>`，**不猜**。凭据类字段（`aeskey` / `token` / `key` /
  `passphrase`，名字或值里出现）**进不了信封**
- **危险载荷守卫**：含 `<!DOCTYPE` / `<!ENTITY` 的载荷在送进 XML 解析器**之前**直接拒绝
  （防 billion laughs）；与「解不开」**分开计数**（`rejected` / `unparsed`）。实测那两个串在
  全量 appmsg 里出现 0 次，故零误伤
- **回填 `msg_parts` 是显式的一次性动作**（`appmsg rebuild`，幂等）：**只写 `msg_parts`**，
  不碰 messages / FTS / 向量 / 水位线（本机回填前后逐表指纹相同）。本机实测 **37.5–38.7 s**、
  `index.db` **+232.8 MB**。MCP 侧**没有**对应工具
- **`ref_msg_key` 是快照**：被引用的消息若后来才导出进索引，重跑 `appmsg rebuild` 即刷新。
  渲染**从不依赖回指成功**——被引用的原文一直带在 `refermsg` 里，回指只决定「能不能跳」
- **两个模板的语义一致由单一来源保证**：`chat_text.py` 收拢措辞与纯函数（时间 / 相对路径 /
  四态文案），`ChatView` 是唯一数据源。Markdown 的**三处固有损失如实记在 USAGE.md**（第四处「语法不转义」已在 EA-037 收口），
  不假装与 HTML 等价
- **`chat export` / `chat index` 与 `media export` 必须用同一个 `--out`**：产物在
  `{--out}/{会话md5}/chat/` 下，媒体是 `../image/…` 形式的相对引用、指向**同级**的既有媒体树；
  用错根时媒体块退回 `exportable` / `gone` 占位（不会出现打不开的 `<img>`；`gone` 读作
  「这个根下没有」，spec 裁定 13）
- **`get_message_parts` 照实返回转账字段**（金额 / 备注 / 双方用户名 / 交易号）：与
  `search_history` 已在信封返回正文一致，**不为转账单开例外**——这是刻意的裁定，记明于
  SECURITY.md §1
- **`chat export --out DIR` 与既有 `media export --out` 同一类例外**：会把会话正文明文写到
  `~/.agent-wechat/` 之外，用后自行清理（SECURITY.md §1 的例外表）
- `--months` 必须是**升序且相邻月首尾相接**的一段窗口：非连续（`2026-08,2026-10`）只能取
  包络、会把中间的月份静默带进来，反序会得到倒置（或退化成空区间）的窗口——两者都**报错**，
  不静默产出空产物
- 新模块 6 个：`appmsg.py`（规范化 + 守卫 + 解析，纯函数）/ `chat_text.py`（两模板共享的
  措辞）/ `chatview.py`（`ChatView` 组装与落盘）/ `chat_html.py` / `chat_md.py`（两个纯模板）/
  `chat_index.py`（索引页）

### 已知限制（会话时间线导出）

- **引用原文仍搜不到**：`messages.content` 一字未动，`search` / `semantic` 检索不到被引用的
  原话。`raw_xml` 已在库里，日后补检索只需加一张独立 FTS 表
- 未回填 `msg_parts` 时 appmsg 只显示 `[appmsg: 标题]`（信封带 `degraded` + `hint` 指出，
  跑 `appmsg rebuild` 补齐）；**回填之后新到微信**的 appmsg 也要重跑回填才有内容——回填扫的是
  微信库、`export` **不写** `msg_parts`
- `get_message_parts` 少一个 key 时**三种空答案里信封只分得出第一种**（未回填，带
  `degraded` + `hint`）：另有「回填跑在它之前」与「这条本来就不是 appmsg」——**这两种彼此
  逐字节相同**且都不带 `degraded`
- `chat export` 只导**范围里最近的** N 条（`--limit`，默认 500）；`truncated` 的语义是
  「**可能**还有更早的没进来」——范围内恰好 N 条时它也为真
- 媒体状态最多答 500 条：**没覆盖到的消息在产物里没有媒体块**（信封的 `degraded` 给出
  「答了 N/M 条」）
- 合并转发（19）的内层 `<recorditem>` **不做专门建模**，也**不进 `fields`**：它是**内层 XML 载荷**
  （转义后嵌进来的第二份 XML），与 `refermsg` 同类，任何 kind 下都跳过。同层的可读摘录
  （`<des>`）照常留在字段表里。要看完整的子消息列表请读 `msg_parts.raw_xml`
- `msg_parts` **没有** `purge` 具名范围（既有缺口，与 `moments/` 同命）：只能 `purge --all`
  连带删

### media / moments 导出：`--limit` 新口径与 2000 硬顶放开（**行为变更**）

- **`media export --limit` 换了口径**：现在是「本次最多**新增**多少个文件」，产物已存在的会被
  跳过。于是 `ok` 只数**本次新写**的文件——改前每次都是全量重写，`ok` 当时是**本轮写下的
  产物文件数**（读起来像该会话的媒体总数，但不含微信已清理、导不出来的那些），现在只数本次
  新写的。重复调用同一条命令会从断点向前推进，不再每次都从头跑同一批
- **新增 `--force`**：忽略已存在的产物、全部重做（默认行为即上面那条）。它**不**是「修复缩略图」
  的开关：本体已在产物里的视频不会再生成 `{K}_thumb.jpg`
- **两处 2000 硬顶移除**：`media export` 与 `moments export` 的 `--limit` 此前被静默夹到 2000
  （`--limit 99999` 实际只导 2000），现在只保留下界 1；两处 CLI 帮助文案同步订正
- **新增 `skipped` / `remaining` 计数**：`export_chat_media` 的 `counts` 三个类目（`image` / `voice` /
  `video`）恒含两者；`export_moments` 的 `counts` **只带 `remaining`**——朋友圈每次全量重渲染，
  没有「产物已存在即跳过」这回事，故无 `skipped`。CLI 每类印 `skipped`，`remaining` 只在触及
  `--limit` 的那一行印（三类之和）。
  `skipped` 是本次因产物已存在而跳过的**文件**数（**按文件**计，不是消息条数）；`remaining` 是
  撞上 `--limit` 时还有多少个**未导出**——它含续跑时仍会失败的条目（dat 读不出、本体不存在），
  所以不等于「续跑一定多出这么多文件」
- **`moments export` 截断时报出条数**：原先只说「本次被截断」，现在多带「还有 N 条更早的动态
  没进来」
- **`media export --limit` 只封顶写入**：跳过判定排在 `--limit` 判定之前，撞顶后仍会扫完所有
  剩余条目才返回（图片与视频是逐个 `stat` 产物路径；语音还要把每条 `voice_data` 从库里读出来）。
  大语料上命令看起来「还在跑」，那是扫描不是卡住

### 朋友圈四类新卡片：外链 / 视频号 / 小视频 / type=7（**行为变更**）

- **四类此前读不到或取不到的卡片现在都能出**（四类缺口各自计数之和为 448，**去重后 446 张卡**
  ——有 2 张 `type=7` 卡同时带 `finderFeed`，在两类里各计了一次；约为初版立项陈述的
  206 张的 2.2 倍）：
  - **外链卡片**（178 条）：读 `ContentObject/contentUrl` 与同级 `title`，渲染成可读可点的链接。
    **零网络**——只导出卡片自带元数据，不做预览抓取（178 条里有 4 个垃圾推广域名，抓取会把
    本机 IP 暴露出去）；`support.weixin.qq.com` 的「微信版本不支持此内容」桩不算外链
  - **视频号卡片**（29 条）：媒体在 `ContentObject/finderFeed` 下而不在 `mediaList` 里，
    此前**根本没被解析**（不是「读到了没渲染」）。现解析昵称 / 描述 / 时长，并下载封面。
    **视频本体不下载**（29 条里只有 16 条带 token，其余 13 条形态未验）
  - **小视频 `type=15`**（180 条）：此前被「必须有 `url@token`」挡住——它的 token 在
    **URL 查询串**里，不在属性上。现判 `AUTH_READY`（URL 已完整，原样 GET）并下载视频本体
  - **`type=7`**（61 卡片 / 62 媒体）：无签名公开图，同样被 token 前置条件挡掉，现可下载
- **视频封面**：`KIND_VIDEO` 的媒体额外下载封面（落 `{stem}_thumb.jpg`）。封面是**加密**的，
  用的就是同一个 `media` 元素的 `enc@key`。封面**同样受 CDN 白名单约束**：宿主不在白名单的
  封面（真机 158/181 在 `vweixinthumb.tc.qq.com`）**静默跳过，不计任何计数器**——既不算
  `media_failed`，也不算 `media_not_downloaded`（与下面「白名单外的媒体改为『不去取』」那条
  **不同**：那条针对 `p.media` 的成员，而**视频封面**不是 `p.media` 成员——它由本体那条媒体
  派生、与本体同目录。**别推广到视频号封面**：那是 `_finder_media` 产出的一条 `p.media`
  成员，照常计进各桶）
- **`auth` 语义**：`AUTH_READY` = URL 已完整（自带签名或无签名公开），`build_url` 原样返回、
  只做 `http→https`，**不拼 `idx=1`、不做尺寸段归一**；`AUTH_SNS` = 老路径。
  **无 `token` 不再意味着「不可下载」**
- **联网白名单变了**（SECURITY.md §1 同步更新）：不再只判两个后缀，而是**后缀 `*.qpic.cn` /
  `*.video.qq.com`，加精确主机 `wxapp.tc.qq.com`（不含子域）**
- **白名单外的媒体改为「不去取」**：`build_url` 在有请求之前先判 host，不在白名单直接返回
  `None` → 落 `media_not_downloaded`，**不计 `media_failed`**（「不去取」不是「取失败」）。
  这同时修掉一处既有的账目错误：`mmsns.c2c.wechat.com`（34）+ `wx.qlogo.cn`（1）共 **35 条**
  媒体此前被记成「下载失败」，真相是「不去取」
- **`media_failed` 的语义澄清**：它计的是**失败次数**而非媒体条数——一条视频本体成功、
  封面失败时同时贡献 `media_downloaded +1` 与 `media_failed +1`

**已知代价**：

- **`--with-media` 变重了**：本期**新增约 0.62 GiB**（小视频 622.8 + type=7 10.5 MiB，两者
  均为**卡片声明值**而非实际落盘量；视频封面可达仅 23 张、实测单张 27.9 KB，合计 <0.01 GiB）。
  本机媒体**总量约 1.5 GiB**；此前 `--with-media` 对这批内容的下载量是 **0**
- **不做增量续跑**：`_resolve_media` 没有 `already()` 跳过，**每跑一次 `--with-media` 就要
  重下这么多**（0.62 GiB 是新增部分，既有内容照旧重下；用户裁决不在本期解决）
- **视频号的视频本体**与**外链预览抓取**不在本期范围（见上）

### 贴纸可读标识与两处凭据修复（**行为变更**）

**没有实现贴纸导出**——原因见本节末尾，那是本轮的结论而不是省略。

- **贴纸消息的正文从裸 `[sticker]` 变成可读标识**：`content` 为 `[贴纸:名称]`，名称取不到
  时为 `[贴纸#md5前8位]`。短 ID 让 LLM 分得清「同一贴纸发了 5 次」与「5 个不同贴纸」，
  这是零成本的现成对话信号。**`media_hint` 不变，仍是 `[sticker]`**——两列语义不同是刻意的
  （`content` 是「这条消息说什么」，`media_hint` 是「它是什么类型」）。
  名称来源与优先级：消息 XML 的 `desc` → XML 的 `emojiattr` → 本机
  `emoticon/emoticon.db` 按 md5 反查 → 回落短 ID。**实测名称覆盖率只有约 9%**
  （67,833 条 type-47 里绝大多数来自本机没安装的表情包），所以九成贴纸只显示短 ID，
  那是如实呈现而不是解析失败
- **贴纸不再是 `none`，`by_kind` 从三项变四项**（`image` / `video` / `voice` / `sticker`）：
  贴纸是**有类型**的媒体消息（`msg_type=47` 明确、身份 md5 100% 可得），
  `get_message_media` / `media locate` 现把它归入媒体四态。
  **它只可能答 `gone`，永不产出 `exportable`**：`exportable` 的文档语义是「有产物可拿、
  你还没导出」，而贴纸拿不出来——产出它就是谎报。**贴纸的 `gone` 也不等于「本机找不到」**：
  本机有没有那份文件（实测 38.3% 的消息有）与它取不取得出来无关，CLI 因此**另印一行**
  说明，不让通用的那句「导出更多历史比修复有用」把它盖过去
- 新增数据源 `emoticon/emoticon.db` 的 `kStoreEmoticonCaptionsTable`（贴纸 md5 → 中文名，
  925 行）。库缺失 / 结构漂移 / 解密失败一律**降级为空表**，贴纸只是回落短 ID，不中断导出
- **凭据修复（一）复合参数名**：`get_message_parts` 的 `fields` 此前按「参数名紧跟分隔符」
  匹配凭据，于是 `?key=` / `&aeskey=` 拦得住、而 **`&filekey=` / `&xsec_token=` 这类复合名
  整体放行**（`key=` 前面是 `file`，正则从 `f` 处断开）。现改成参数名**按同一份命名规则**
  判定，复合名一并拦下
- **凭据修复（二）长 Base64 不进字段表**：`emojiinfo` / `cdnthumburl` 这类字段名干净、
  凭据被 Base64 包住，两道名字/值规则都看不见（实测 505 条表情 appmsg 里 393 条携带，
  解码后是明文 CDN 地址）。现按**形状**剔除（≥128 个 Base64 字符的值），并以
  `dropped_blobs` 计数
- **`get_message_parts` 信封新增 `dropped_blobs`**（第三个计数）：它数的是**解析成功**的
  消息里被形状规则剔掉的长 Base64 块。**与 `unparsed` / `rejected` 不许并**——那两个说的是
  「读不出来」，这个是「按规则剔掉了」；字段表少几行时靠它区分「本来就没有」与「被剔掉了」
- **零网络例外没有增加**：本轮不新增任何联网代码，SECURITY.md 的两个例外维持不变

**已知限制（贴纸）**：

> **订正（2026-09-23）**：下面第 2 条「CDN 实测 0 响应」是**假阴性**，已推翻。
> 根因是探针用了裸 `urllib.request.urlopen`，而本机 macOS **系统代理**会被 Python 的
> `getproxies()` 装回来 ⇒ 请求全部超时。同机同 URL 改 `ProxyHandler({})` 直连后
> 0.2–0.3s 全部 HTTP 200。**别再引用「0 响应」这个结论，也别再去找「缺的那个签名参数」。**

- **贴纸导出的两条路，现状是「本机不行、CDN 行」**：
  1. **本机解密**：微信把贴纸存成加密格式，解密方案**未破**（两轮 spike，真机两向对照；
     见 spec 附录 C 与 E.4）。本机那 38.3% 的贴纸文件也是这份解不开的密文——
     而且**它是缩略档**（同一 md5：`Persist` 16,016B vs CDN 原图 67,167B），
     所以即使破了也不是等价替代；
  2. **CDN**：**可行**。`cdnurl` 返回**明文**图片（不需要 `aeskey`），2023 年的老贴纸
     `filekey` 也仍然有效。代价是**只能走明文 HTTP**、`filekey` 明文出网
     （见 SECURITY.md §1「零网络例外」第 3 条）。
  所以 `media export --kinds` 的合法值**现在含 `sticker`**，但**默认不导**：
  要 `kinds` 显式含 `sticker` **且** `with_cdn=true` 才取件。
  **本机有贴纸文件的比例（38.3%）不构成一条「有东西可导」的路**——别把它读成覆盖率
- 名称覆盖率约 9% 是硬上限（贴纸来自 703 个表情包而本机只装了 5 个），不是可修的缺陷
- ~~`media_refs` 里的 sticker 行**只写不读**~~ **（2026-09-23 订正：已有读路径）**：
  `media export --kinds sticker` 现在会消费它（归属按 `media_refs` 判定），
  `get_message_media` 的贴纸态仍然只由 `msg_type` + `exported_path` 判定

### 贴纸导出恢复（CDN 取件）

**用户可见的变更**：

- **贴纸可以导出成图片了**：`media export --chat X --kinds sticker --with-cdn`
  （MCP `export_chat_media(kinds="…,sticker", with_cdn=true)`）。**两个开关都要给**——
  `--kinds` 的默认值不含 `sticker`，`with_cdn` 默认关，两者都显式才发请求
- **新增零网络例外（第 3 条）**：贴纸 CDN 取件。**它走明文 HTTP**，是三个例外里唯一非加密传输的，
  请求 URL 携带该贴纸的 `filekey`（明文可见）。已在 SECURITY.md 详述，含「范围只实测过
  `vweixinf.tc.qq.com` 一个主机名」这条边界
- `media export` 多印一行「贴纸」计数（`ok` / `skipped` / `failed` / `missing`）；
  MCP 信封的 `counts` 多一个 `sticker` 键
- `get_message_media` 的贴纸态由「只可能 `gone`」变为「`gone` 或 `exported`」
  （导过之后就是 `exported`）——**仍然永不为 `exportable`**

**技术笔记**：

- **wxgf 贴纸会转成 JPEG**：全库实测 **0 个** wxgf 贴纸，所以这条分支本轮从未被真实数据走到——
  而它当时在贴纸侧**是漏的**（转码只接在图片分支上），遇到就会静默落一个 `file` 认不出、
  用户打不开的 `.wxgf`。已补成与图片分支同款：有 ffmpeg 转 JPEG，否则退回存原容器**并公告**。
  **它仍是零样本覆盖的路径**，只由合成夹具钉住。
- **载荷格式**：`cdnurl` 返回**明文**图片（4/4 实测：JPEG/PNG/GIF）；`encrypturl` 才是
  AES-128-CBC + PKCS#7、`key = IV = bytes.fromhex(aeskey)` 的那一份，**本设计不用它**
  （多握一把密钥、多一套解密，收益为零）。XML 的 `md5` 属性 = **明文对象**的 md5，
  下载后据此校验，不符即失败且**不落盘**
- **三个字段不可靠，禁止当判据**：`len`、`Content-Type`、`X-encflag` / `X-enclen`
  （后者对加密载荷也返回 0，与朋友圈可用的 `x-enc: 1` 不是一回事）
- **必须强制直连**（`ProxyHandler({})`）：裸 `urlopen` 会被 macOS 系统代理接管并超时
- **宿主白名单逐跳复查**：`*.tc.qq.com`（**订正，EA-023，2026-10-14**：事后按实测扩到
  三个后缀 `*.tc.qq.com` / `*.qpic.cn` / `*.wechat.com`，本条正文未动）。`sns_media` 那套不能复用——两个障碍是
  「贴纸 URL 是 http」与「`vweixinf` 不在其白名单里」，**不是**「域不对」
- **本机支线不建**：那份密文解不开、且是缩略档

### 群 sysmsg 的前缀残留与 XML 泄漏（**行为变更**）

**这是既有缺陷，不是本轮引入的**，但本轮把它修了——它是「凭据进信封」那一类里唯一还活着的一条。

- **带真实 `<aeskey>` 的那条系统消息不再落进 `messages.content`**：`reader._decode_row` 原本只在
  `msg_type == 1` 时剥群前缀 `"<X>:\n"`，而群里的 `sysmsg`（`msg_type=10000`）同样带这层前缀，
  于是兜底的 `content.startswith("<?xml")` 判据失配，整段 XML 原样入库。实测本机索引里
  **恰好 1 行**（一条群里的「邀请你加入了群聊」系统消息，正文含 **4 处 `aeskey`**）——
  `messages.content` 是 `get_recent_messages` / `search_history` 直接交给 LLM 的字段，
  还进 FTS，所以这是**凭据进了信封**，和 `raw_xml` 那条（从不进信封）不是一回事。该行现显示 `[system]`
- **顺带清掉群 sysmsg 正文里的群 id 前缀**：实测 **1,952 行**（全部 `msg_type=10000`）的
  `content` 是 `<群 id>@chatroom:\n你撤回了一条消息` 这种形态。现在前缀被剥掉。
  **爆炸半径实测是 1,952，不是 spec 原先写的 12,681**——12,681 是 `msg_type=10000` 的总数，
  真带前缀的只有 1,952
- **剥前缀的判据对非文本收窄到「head 以 `@chatroom` 结尾」，且绝不把它当发送者**：
  实测那 1,952 条的 head 都是 `<digits>@chatroom`，但**代码只判后缀**（不判数字形态）——
  这样将来出现别的群 id 形态也照样清得掉。之所以要收窄：本机有 1 条群 appmsg 的**标题自带**
  `":\n"`（一段带冒号换行的配置片段），放成「非文本一律剥」会把它削坏；而 head 是**群 id**，
  当发送者会污染 `sender_id`。文本那条路径一字未动
- **非文本整段 XML 一律换成类型占位符**：回落判据从 `startswith("<?xml")` 放宽到
  `startswith("<")`。原因——真机群 `sysmsg` 里带 `<?xml` 声明的只有 **1 行**，而根直接是
  `<sysmsg …>` 的有 **1,960 行**：只认声明会把多数派放过去，原始 XML 照样喂给上层。
  放宽后受影响共 **2,221 行**（全部 `msg_type=10000`）。这条判据只到得了 `hint is None`
  的类型（`10000` / `10002`），**人类文本走另一条分支**——实测 18 行以 `<` 开头的 `type=1`
  （有人粘了 HTML、有人写 `<video>就能显示hdr`）**原样保留**
- **两次重导的账要分清**：第一轮（16:31）写 5,640 行 = 988 新 + 4,652 改写，改写里
  **1,952** 是本条的前缀剥离、**2,700** 是贴纸名解析（`[贴纸#md5]` → `[贴纸:名字]`，
  由本分支更早的属性正则放宽带来，与本条无关）。第二轮（放宽判据后）再改 **2,221** 行。
  **两轮里 `msg_type=1` 都是一行未动**，与「文本路径没改」一致
- **已知代价**：向量索引是**水位线**式的（`messages.id > last_rowid`），改 `content` 不移动 `id`，
  所以这些行的 embedding **不会自动重算**。判为可接受（系统消息的语义检索价值低）；
  要抹平得跑 **`vector-build --rebuild`**（MCP `build_vector_index(rebuild=true)`）——
  不带 `--rebuild` 只增量追加水位线之后的行，对已存在的行**是 no-op**

### 标识外流拦截：扫描器与两个钩子、备份排除、`/tmp` 清理

本仓库的敏感数据（真机 wxid / 群 id / 聊天正文）**已经三次被提交进 git**：2026-09-13、
09-17、09-27（其中 09-17 那次随自动推送到达了远端；远端为私有仓库）。每次的处置都是
「事后清运 + 重写历史」，**下一轮又复发**——唯一反复复发的那条出口此前没有任何机制。
本轮补上自动层，并把「出口有哪些、各自有没有机制」写进 `SECURITY.md`（新增 §6「出口清单」，
原免责声明顺延为 §7）。

**用户可见的变更**：

- **新增 `security/scan.py`**：扫本仓库里形状像真机标识的字符串，起初只认三种**形状**
  ——`wxid_*`、`*@chatroom`、手机号（2026-10-12 补上第四种「本机路径」，见本文件末尾
  那一节）。默认逐处打印 `文件:行号 · 形状 · N 字符 · 未登记`，
  **绝不打印命中值本身**（打印了，它自己就成了新的出口）；要看值得显式加 `--show-values`，
  且会附带一句「它已进入你的会话记录」的警告。退出码三态：`0` 干净 / `1` 有未登记命中 /
  `2` 扫描器自身出错——**任何内部错误都非 0**（fail-closed，且与「发现泄漏」分开，
  免得扫描器坏掉被读成「没问题」）
- **两个 git 钩子，命中即拦**：`pre-commit` 走 `scan.py --staged`（只扫暂存区的**新增行**）、
  `commit-msg` 走 `scan.py --text <文件>`（**连提交信息一起扫**——2026-09-27 那次真标识就躺在
  提交信息里，只装 `pre-commit` 会漏掉这条已实际发生过的路径）。
  ~~**两个钩子都不入库**：装在该检出的**共享 hooks 目录**（`git rev-parse --git-common-dir`
  下的 `hooks/`，主检出与它的所有 worktree 共用），换 clone 或换机器要重装~~
  **（2026-10-13 订正：已改为「源入库 + `core.hooksPath`」——钩子源随仓库入库、`pull` 后
  立即生效、不需要重装；见本文件末尾新增的那一节）**；装法与理由见 `security/README.md`
- **豁免清单 `security/allowlist.txt`**：只许放**假值**（夹具里那类）。加条目走
  `scan.py --allow <指纹>`，**不要手抄**——手抄意味着你先把值读了出来；
  `--verify-allowlist` 检查死条目（在仓库里一次都没命中的条目）。`--values` 是逐值汇总视图
  （一次性审查归类用，值仍以指纹与「N 字符」呈现）
- **七项备份排除**：`~/.claude/projects`、`~/.claude/file-history`、`~/.claude/plans`、
  `~/.claude/history.jsonl`、`~/.claude/bash-commands.log`、`~/.claude/cost-tracker.log`、
  `~/.codex/sessions` 已 `tmutil addexclusion`。**这是「移出备份」，不是「清除」**——
  转录本身仍在盘上。`~/.claude/plugins`、`~/.claude/skills`、`~/.codex/plugins` 仍是
  `[Included]`：粒度判据是「承载对话内容的目录出备份，配置与插件照常备份」
- **`/tmp` 一次性清理**：删掉 6 条命中（5 条**别的项目**的 `osr_*` 快照 + 1 条本仓库会话的
  `tasks/*.output`），`wxid_` 与 `@chatroom` 两种形状复扫再无所获。**不改 `/private/tmp`
  的备份配置**（系统重启也会清）。注意 `grep` 在这棵树上以退出码 `2` 结束（有不可读的子
  路径），所以**结果是下界、不是穷尽**
- **文档**：`SECURITY.md` §1 补上此前未被文档化的那条出口——**MCP 信封的落点是磁盘上的
  会话转录**（`~/.claude/projects/*.jsonl`、`~/.codex/sessions/`），即同一条消息在本机
  至少有两份明文，且**已经发生、不可撤回**（删本机副本不撤回任何东西）；§4 存储控制表
  补「会话转录」一行；§5 边界补第 4 条（从本项目取数的仓库应装同一套提交拦截）

**边界：自动层只覆盖标识符形状，别把它当内容层**

- `scan.py` **扫不到**自定义微信号（alias）、群名、备注名、聊天正文片段、导出的时间线与
  媒体明文。**这不是实现遗漏，是形状扫描的原理边界**——能枚举的只有形状，枚举不了的是
  意义；内容那一层只能靠人工审查与位置控制
- ⚠️ **二进制 / 非 UTF-8 文件根本没有被检查**——与上一条是**两条不同的边界**：`--all`
  读不出 UTF-8 就跳过，`--staged` 对二进制文件一行都不扫（git 不为二进制给新增行），
  只在 stderr 点名警告（文件名，说明它没被检查）而**不改退出码**。上一条说的是「读了也
  未必看得懂」，这一条说的是**压根没读**——别把自动层读成「二进制也扫过一遍、干净」。
  同理，生成的依赖锁 `uv.lock` **整份跳过**（`--all` 与 `--staged` 同一条规则）：里面是
  第三方包元数据，实测单独贡献 47 处手机号形假阳性
- 同理，**验收判据不能写「扫描为 0」**：复查用的 `grep` 与 `/tmp` 的验收都只用 `wxid_*`
  与 `*@chatroom` 两种形状、**刻意不含手机号**——执行期实测，含手机号的那版在
  `/private/tmp` 单目录命中 **1000 个以上文件**（绝大多数落在别的项目 Rust 构建树的 UUID 段、
  浮点字面量、整数常量中间），而 `wxid_` 精确命中 6。**无条件的「扫描为 0」宣称的是一件
  照原样不可达的事**

### 扫描器补第四种形状：本机路径

CONTRIBUTING §4 那条「本机绝对路径不得入库」（示例与夹具用 `/Users/you`）此前**没有自动
层**——判据只写在人读的文档里。2026-10-12 一次全仓 grep 就查出 6 处 `/Users/<用户名>`。
现在它是第四种形状。

- **形状**：`/Users/<第一段>`，第一段不是 `you`（仓库钦定占位符，`daf9067` 实测仓库里有
  28 处合法命中）也不是 `Shared`（macOS 系统目录）。命中的是**第一段**（用户名）而不是
  整条路径——值稳定，指纹才稳
- **排除只认整段相等**：`yours` / `you2` / `Shared2` 照抓
- **字符集刻意是 ASCII**：文档描述脱敏规则用的记号 `/Users/<用户名>` 不自匹配——它出现在
  验收记录里，若判成命中，它没有登记这条退路，只能去改写
  历史记录。把字符类放宽成「非斜杠的任意字符」，测试会红
- **已知漏面（刻意留的，已写进 SECURITY.md 覆盖边界）**：非 ASCII 用户名不拦；
  也不做大小写折叠（小写的 `/users/…` 不拦）——折叠会拿 `/users/<id>` 这类 URL 片段换
  假阳性，而本形状**没有豁免清单这条退路**，假阳性只能靠改写文字消化
- **豁免走结构、不走清单**：`.mcp.json` 与 `.codex/config.toml`（CONTRIBUTING §4 的那两个
  功能性本机配置，写的就是真实路径）**按 (文件, 形状)** 豁免，且**只豁免路径形**——
  其余三种形状在那两个文件里照扫。**不能改用 `allowlist.txt` 登记**：清单的规矩是「只许放
  假值」，而这里要放的是真路径，登记等于把真实用户名写进一个会被提交的文件
- **`--allow` 对路径形直接拒绝（退出 2）**：登记一个真路径**不会**被 §4.3 的不变式 1 抓到
  （那个值仍在原文里命中，不算死条目），所以这层拒绝是唯一的自动守卫——缺了它，
  「钩子拦下 → 顺手 `--allow`」会把泄漏合法化且没有任何一层会报出来
- **口径与复算**（数字要能自己数出来，别只记结论）：候选模式 = `/Users/` 后接一段，
  `git grep -c -E '/Users/[A-Za-z0-9._-]+' <树>` 逐文件计数（全仓 tracked 文件，求和即候选
  行数）；候选行数按 **`you` 行 + `Shared` 行 + 真路径行**三段互斥拆开，**三段之和必须等于
  总数**。
  **改动前（`daf9067`）实测：32 行 = 28 行 `/Users/you` + 4 行真路径**（`Shared` 0 行），
  那 4 行真路径**全在那两个被豁免的文件里**——**最终形状不匹配前 28 行**（这正是要排除
  `you` 的原因）。该提交自己新增的文档与夹具又添了 9 行（`you` 段 28→36、`Shared` 段 0→1
  ——测试夹具里的那一行、真路径 4 行没变，32+9=41），故它落地后同口径复测 **41 行
  = 36 + 1 + 4** ⇒ `--all` 仍是 0 未登记命中，**豁免清单的条目一条没加**（本次只动了它的
  头部注释）
- 验收：七个变异各能红一条测试（两处豁免各漏一处、`--allow` 不拒、排除退化成前缀判据、
  加大小写折叠、字符类放宽、豁免改成按文件整份跳过）

### 提交钩子改为「源入库 + core.hooksPath」

- **钩子源随仓库入库**（`security/hooks/`，带执行位）：换 clone / 换机器不再需要照抄两个文件，
  跑一次 `git config core.hooksPath security/hooks` 即可；`git pull` 后**立即生效、不需要重装**
- **「装了但没执行位」在安装路径上消失**：执行位由 git 跟踪，旧机制那条「拷进去忘了 `chmod +x`、
  git 静默跳过」在拷贝这一步不复存在（**订正**：实测 git 2.56 会打一句 advice 提示；但**本地**
  `chmod -x` 仍会让 git 跳过它——自检会报出来，见 `security/README.md`）
- **新增 `security/scan.py --check-hooks`**：报安装状态的五态（未装 / 旧机制 / 配置指错 /
  本地改动 / 正常），外加一句「共享 hooks 目录里还有已被旁路的同名文件」的警告（不改退出码）
- **`.git/hooks/` 被整体旁路**：以后别往那儿放钩子（不会跑）
- 已知边界：自检是**拉取式**的（不主动跑就不说话）；Windows 上 `core.filemode=false` 会丢
  执行位，本项目 macOS-only

### 其他规划

- 蒸馏导出格式（按对话窗口切片的 JSONL）
- 定时增量同步
