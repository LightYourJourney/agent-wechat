# TROUBLESHOOTING — 故障排查

> 本文档按"症状 → 原因 → 处置"组织。先跑 `agent-wechat status` 与
> `get_account_status`（MCP）看链路卡在哪一层，再对照本文。要提 issue 先读 §0。

## 0. 提 issue 前：收集脱敏诊断信息

**issue 是公开的**：不要贴聊天正文、联系人备注 / 昵称 / 群名、真实 wxid / 微信号、`@chatroom` 群 id、手机号、数据库密钥、
导出产物、带用户名的本机路径（同 [.github/SECURITY.md](../.github/SECURITY.md)）。下面这些命令的输出**默认就带**其中几样，贴之前必须过滤并**通读一遍**。

**要收集的**（都是只读命令；`status` / `doctor` 不会改任何东西）。zsh 默认把命令后面的 `# 说明` 也当参数：整段粘贴前先跑一次
`setopt interactivecomments`，或只抄 `#` 之前的部分（本仓库文档里的命令块都这样）：

```bash
command -v agent-wechat                                        # 用的是哪个环境：…/.local/bin = 全局工具；…/.venv/bin = 项目虚拟环境（INSTALL.md §2.2）
sw_vers -productVersion; uname -m                              # macOS 版本、芯片
defaults read /Applications/WeChat.app/Contents/Info CFBundleShortVersionString   # 微信版本（只读 Info.plist；也可在微信「关于微信」里看，完整版本号形如 4.1.13.63）
git -C ~/agent-wechat log --oneline -1                         # 你跑的代码版本（或 `agent-wechat` 的 pyproject 版本）
agent-wechat status                                            # 登录态 / 账号 / 密钥缓存（--verify-keys 另加 HMAC 校验，输出同样形状）
agent-wechat doctor                                            # 只读健康诊断，JSON；先看 `problems` 数组
```

**脱敏过滤**（macOS 的 `sed -E`；把输出都过一遍再贴）：

```bash
redact() {
  sed -E \
    -e "s#$HOME#~#g" \
    -e 's#(/Users|/private|/var|/Volumes|/tmp)/[^ ",)]*#<路径>#g' \
    -e 's#[A-Za-z][A-Za-z0-9_-]*_[0-9a-f]{4}#<账号目录>#g' \
    -e 's#acct-[0-9a-f]{16}#acct-<hash>#g' \
    -e 's#[0-9a-f]{32}#<md5>#g' \
    -e 's#[A-Za-z0-9_-]+@chatroom#<群>@chatroom#g'
}
{ agent-wechat status 2>&1; agent-wechat doctor 2>&1; } | redact
```

它把账号目录（`<微信号>_<hex4>`，含自定义微信号）、用户目录下的路径、32 位 hex（会话 md5 / 密钥形态）、群 id 都换成占位符。**它不是保证**：

- 自定义微信号 / 备注 / 群名若出现在**别的行**（例如 `status` 的「读取范围:」会**原样回显** `AGENT_WECHAT_DENY` 里写的展示名，「导出产物:」「索引库:」说明行）
  不一定被换掉——逐行读一遍，看到真名就手动涂掉；
- `doctor` 的 `problems` 文案可能带你的表名 / 库名（如 `message/message_N.db`，这类是文件名、不敏感）和计数，不带正文；
- 不要贴 `purge` 预览的完整输出（有路径与各类记录数量，必要时只贴报错那几行）；
- **账号识别问题（`本机账号: （无）`）**：贴 `status` 的「本机账号」那几行即可——「未识别的子目录」本来就只给形状（字母→`a`、数字→`0`），不含微信号；
- 日志 `~/.agent-wechat/sync.log` 只记计数不写正文，但仍先看一眼再贴。

要最小复现：用仓库测试里的合成夹具（`wxid_testacct01`、`/Users/you` 那套），不要用真实数据。

## 1. 引导（bootstrap）相关

### 1.1 `未找到微信进程`

引导到一半微信退出了。`open /Applications/WeChat.app` 并登录后重试（一开始就没开微信时，报的是下面 1.1b 那句）。

### 1.1b `无法确定当前登录账号，请先登录微信`

多半是微信没开、没登录，或刚打开还没进主窗口：打开并登录后重试。微信明明登录着、`status` 却显示 `本机账号: （无）` 时，
看它下面那行「微信数据目录 …」（MCP 看 `get_account_status` 的 `data_dir`）：

- **不存在**：微信数据不在 `~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/`。
  多半是微信版本与实测版本差得较远（见 §4），请附上 `ls ~/Library/Containers/com.tencent.xinWeChat/Data/Documents/`
  的输出提 issue。
- **存在，但没认出账号**：同一处会列出「未识别的子目录」——已知的非账号目录原名，其余只给形状
  （字母→`a`、数字→`0`、非 ASCII 字符→`?`，不含微信号本身），可以直接贴进 issue。账号目录须形如 `<微信号>_<hex4>`
  且其下有 `db_storage/`。
- 早期版本只认 `wxid_` 开头的目录，自己设过微信号的账号（目录形如 `zhangsan_1a2b`）会落到这里；
  已修复（issue #1），升级即可。

### 1.1c `同时开着 N 个微信，不知道该接哪一个`

开着多个微信（多开 / 副本）。只留要引导的那个再重跑。读取时同理：几个微信登录着不同账号就判不出当前账号，
只留一个微信，或用 `--account` 指定。

### 1.2 `未捕获到 passphrase`

按顺序检查：

1. **微信是否重签名**——签名被还原（微信自动升级后必然发生）时 lldb 无法 attach：

   ```bash
   codesign -dv --verbose=2 /Applications/WeChat.app 2>&1 | grep flags
   # 含 (runtime) 即 Hardened Runtime 仍开启 → 重跑：
   killall WeChat && sudo codesign --force --deep --sign - /Applications/WeChat.app
   open /Applications/WeChat.app && 重新登录后再 bootstrap
   ```

2. **是否在等待窗口内重新登录了**——passphrase 只在登录时派生一次，必须在
   bootstrap 的 5 分钟窗口内执行微信内「退出登录 → 重新登录」
3. lldb 是否可用：`which lldb`（无则 `xcode-select --install`）。bootstrap 以 `lldb -x` 启动、不读 `~/.lldbinit`，
   你自己 `.lldbinit` 里的断点不会再让读密钥的命令挂错地方

### 1.2b `lldb 在捕获完成前就退出了（多半是 attach 微信失败）：error: …`

lldb 接不上微信、或没等到断点就退出了，bootstrap 当场报错，不空等满 5 分钟；冒号后面是 lldb 自己的
`error:` 行（attach 失败的原因）。最常见的两种：没有以 `sudo` 运行，或微信签名已被还原——
按 1.2 第 1 点重签名后重跑。

### 1.2c `微信在捕获期间退出了`

等待期间整个微信退出了（Cmd+Q）。重新打开微信、重跑 bootstrap，这次在微信里点「退出登录」再重新登录。

### 1.3 `捕获值未通过任何库的 HMAC 校验（N 个库），拒绝落缓存`

捕获到了值但它不是数据库口令（登录过程会接连做好几次 32 字节口令的 PBKDF2，第一次命中的
不一定是）。新版会把**所有不同的命中**依次对当前账号的库校验、认出对的那个再落缓存，
终端会逐个打印「捕获到第 N 个候选值，校验中…」；收到过候选后 20 秒内再没有新命中就收手，
最多收 12 个。文案写「捕获到 N 个不同的候选值，均未通过…」时，先确认你退出登录后重新登录
的**就是**这次引导的账号（本机有多个账号时尤其要看），再重跑。仍连续失败说明该微信版本
的派生路径与预期不符——**属"因版本而异"情形**：以前引导成功过、还留着密钥缓存的，可用
`agent-wechat inspect <库>` 确认库本身可解（对照 [schema-4.1.13.md](schema-4.1.13.md)）；
验证公式到 `spike/probe_keyinfo.py` 复核。

### 1.3b `一个库都没能读到（N 个不可读）`

捕获本身成功了，但**一个库文件都没读到**——这与 1.3 是两回事（1.3 是读到了库、值不对）。
通常是权限：给终端「完全磁盘访问权限」（[INSTALL.md](INSTALL.md) §3.3）后重试，不要反复
重跑引导。若权限正常仍报此错，看权限位：`ls -l` 微信容器下的 `db_storage/*/*.db`。

### 1.4 `PermissionError: ~/.agent-wechat/passphrase.json`

bootstrap 以 sudo 运行导致缓存文件属主为 root（旧版本代码的问题，新代码会自动归还
属主）。修复：

```bash
sudo chown -R "$USER" ~/.agent-wechat
```

### 1.5 bootstrap 成功，但 `status` 显示 `缓存✗`

`~/.agent-wechat/` 被 `AGENT_WECHAT_HOME` 环境变量改过位置——确认 MCP 配置与终端里
该变量指向同一目录。

## 2. 读取 / 导出相关

### 2.1 `KeyNotFound：账号 xxx 尚无 passphrase 缓存`

该账号未 bootstrap。**切换登录到该账号后**重跑一次 bootstrap（每个账号各自一次）。

### 2.2 `解密失败` / `sqlcipher 解密失败` / `读取微信库时页校验失败`

日常读取默认走**进程内** SQLCipher（`agent-wechat doctor` 的 `decrypt.backend` 为 `inproc`），
报错文案是「…: 解密失败（…）」；回退到 CLI 后端时是「sqlcipher 解密失败: …」。

1. 密钥失效：**修改微信密码**会使 passphrase 变化——重新 bootstrap
2. 单库损坏：`agent-wechat inspect <该库>` 复现（与日常读取同一个后端；加 `AGENT_WECHAT_DECRYPT=cli` 可换 CLI 后端对照）。
   **单个消息库解密失败只跳过该库**：其余库照常导出，被跳过的库水位线不推进、下一轮照常重读；
   CLI 的 `export` 在 stderr 印一行「⚠️ message/message_N.db 读不出来，已跳过该库，本轮其余库照常导出；下轮会重试」，
   `sync --json` 的 `degraded` 里有同一条（MCP 的导出任务记录同理）。同一个库反复出现在
   这里就是它坏了——先按第 1/4 点排除密钥与版本问题。**全部**消息库都解不开（典型是密钥失效）
   时仍整体报错，不会报成「成功导出 0 条」
3. 「读取微信库时页校验失败」：快照那一刻微信正在写，复制到的库前后不一致——**重试一次**即可
   （`sync` 本轮内会自动再试一次：整体失败时如此，只有个别库因此被跳过时也如此）；
   反复出现再按第 1 点核对密钥。报的是「库结构页读不出来（…；密钥校验通过）」或（CLI 后端）「整库导出失败（密钥校验通过）」时，第 1 页的 HMAC
   用这把密钥验得过，**密钥是对的**，不必重新 bootstrap：是后面的结构页损坏或快照撕裂（`sync`
   把它归为 `source_unavailable`）。重试一次即可，反复出现说明该库已损坏
4. 怀疑是进程内后端的问题：设 `AGENT_WECHAT_DECRYPT=cli` 强制回退到 sqlcipher CLI 对照
   （需要 `brew install sqlcipher`；CLI 版本过旧（< 4.x）时 `brew upgrade sqlcipher`）。
   两个后端结果不一致请附 `agent-wechat doctor` 输出反馈

### 2.3 导出中断 / 进程被杀

直接重跑 `agent-wechat export`——水位线与数据同事务提交，自动从断点续传；
已写入的行因幂等主键不会重复。怀疑索引损坏时先按 §3.4 查：库文件坏了要重建；没坏、只是少了消息，
才用 `export --full` 全量重扫补齐（幂等）。

### 2.4 导出结果比预期少

- 微信可能未把历史消息**漫游/同步**到本机（手机端更久远的数据本机可能没有——
  这是微信客户端行为，非本工具问题；在微信设置中检查"聊天记录迁移"）
- 某些会话从未在本机打开过：其表存在但无数据
- 用 `agent-wechat inspect message/message_N.db --sample 0 | grep -c '^--- Msg_'`
  对比源库表数量与 `index.db` 的 `watermark` 行数（仅有数据的表会计入）

### 2.5 导出时微信卡顿

快照默认走 APFS `clonefile`（写时复制，与文件大小无关，本机实测约 1 ms）；只有数据目录
不在 APFS 卷上（跨卷或非 APFS）才回退成整份复制，那时才占用数百 MB 的磁盘带宽。导出期间
正常使用微信即可。正常情况下快照是自洽的；微信重度写入的瞬间偶发不一致时，主库或 `-wal` 在拷贝
前后变了就整组重拍，最多 5 次（`SNAPSHOT_TRIES`）。仍在变的那个消息库本轮跳过（`sync` 记 `partial`、点名是哪个库），下一轮补上；
全部消息库都这样才以 `source_unavailable` 报错。重跑即可（详见 ARCHITECTURE.md §3.10 / §7 已知边界）。

### 2.6 `purge --chat --yes` 报「未删除任何文件：该会话的导出物还在盘上」（退出码 1）

索引库（`index.db`）不在，而 `media/<账号目录>/<会话md5>/` 导出物还在（或判不出来在不在）。删除路线要开索引，
会把刚删掉的索引库建回来，所以这时什么都不删。先重跑 `agent-wechat export` 把索引建回来再
`purge --chat`，或手工删除那个目录。

### 2.7 `purge` 报「任务注册表读不出来」（退出码 1）

`~/.agent-wechat/tasks.json`（任务进度表）损坏或读不了。purge 要靠它确认没有导出 / 向量构建 / 同步在跑，
读不出来就**拒绝销毁、什么都不删**（不会把坏文件覆写掉）。恢复：

1. 确认没有任务在跑——关掉 MCP server，`pgrep -fl agent-wechat` 应当没有输出；
2. 删掉坏文件与它的留底（有哪个删哪个，报错里会列出实际存在的）：
   `rm ~/.agent-wechat/tasks.json ~/.agent-wechat/tasks.json.unreadable`（缺失按空表处理，丢的只是任务历史）；权限问题则先修权限；
3. 重跑同一条 `purge` 命令。

`agent-wechat doctor` 的 problems 里会列「任务注册表读不出来」，MCP 的 `get_task_status` 在同一情形下也会报读不出来
（只有本进程自己登记的任务还答得出来）。导出 / 同步等非销毁操作遇到坏文件会**先把它改名留底**为
`tasks.json.unreadable` 再建新表继续工作，不需要手工处理；但这一刻别的进程登记的在飞任务已经看不见了，
所以留底还在时 `purge` 仍然拒绝（doctor 也会提示），直到按上面的步骤确认没有任务在跑、删掉留底。

## 3. 检索相关

### 3.1 检索 0 命中，信封带 `index_state`

MCP 的检索类工具答 0 条时按**账号**说明原因（TOOLS.md「空答案」）：`account_not_imported`（该账号还没导入，
别的账号可能有）→ 先跑 `agent-wechat export --account …`（见 USAGE.md 场景三）；`building` → 等导出 / 同步完成；
`incomplete` → 最近一次同步没完整完成，跑 `agent-wechat doctor --account <账号>` 看原因，再重跑 `agent-wechat export`（**不带会话参数**；成功且没有消息库被跳过时这个状态即清除）；`unavailable` → 索引库读不出来，
按 §3.4 处理；`no_index` → 还没导出过，跑一次 `agent-wechat export`（通常直接报「本地索引还不存在」）。没有 `index_state` 的 0 命中是真的没有匹配。

CLI 的 `search` / `semantic` / `retrieve` 同样判定：0 命中且不是「真没有匹配」时，stderr 打一行 `提示：…`（原因同上，命令名是 CLI 的）；
有命中、或真没有匹配时不打印这一行（「后面还有」与降级说明另算），stdout 不变。

### 3.2 1-2 个字的查询很慢

1–2 字查询走短词索引 `msg_short_fts`（索引库 v14 起），平时是毫秒级。它用不了时才退回 LIKE 全表扫描：升级后还在补建、
整张是空的而消息表不空（失同步）、表结构不完整，或首次导出正在进行。看 `doctor` 的 `fts.short` 与 `problems`；补建和失同步都由下一次导出 / 同步修好，
在那之前**带上 `--contact`** 限定会话即可。`problems` 里说「行数不一致」而检索并不慢的，是索引缺了一部分：命中会少，同样由下一次导出 / 同步补齐。

### 3.3 搜不到刚收到的消息

索引是导出时刻的快照。重跑 `agent-wechat export`（增量，秒级）后再检索。

### 3.4 `本地检索库不可用：…`

索引库（`index.db`）文件在，但打不开或读不了。命令行、MCP 与工作台读取和检索时都是这一句，按冒号后面的原因处理（写不进去时的
「派生数据写不进去：…」、向量那一路的「语义检索读取索引失败：…」「向量索引库不可用：…」，冒号后面的原因与处理相同）：

- `database is locked` / `busy`：导出、同步或向量构建正在写，等它结束再试；
- `no such column`、`no such table`：索引是旧版本建的，或还没建好。跑一次 `agent-wechat export`，结构会自动补齐，不要为此 `purge --index`；
- `No space left on device`、`Permission denied`、`unable to open database file`：查磁盘空间，以及 `~/.agent-wechat/` 的属主与权限；
- `file is not a database`、`malformed`：库文件坏了。**先别删**：`agent-wechat manual export <文件>` 备份人工数据
  （事实记忆、纠正过的 OCR/ASR 文本，重导恢复不了），再 `purge --index` → `export` → `manual import <文件>`。
  连 `manual export` 也读不出来时，先把 `index.db` 连同 `-wal` / `-shm` 复制一份留底，用 `sqlite3` 的 `.recover` 试着抢救，
  确认救不回来再 `purge --index`。

0.3.0 到 0.7.0 有一个会弄坏 `index.db` 与 `exclusions.db` 的缺陷：导出、同步、向量构建或 `purge --chat` 正在写时，另一个进程（MCP 检索、
任何一条命令）打开又关掉索引，可能丢掉已提交的行，或者写坏库文件，而写的那一方照样报成功。0.8.0 修好了，但坏在库里的不会自己好。
从旧版本升级、又常常边写边查的，按顺序查一次：

1. `sqlite3 ~/.agent-wechat/index.db 'PRAGMA integrity_check;'`（macOS 自带的命令）结果是 `ok` 就是库文件没坏，否则按上面「库文件坏了」那条重建。
   用过 `purge --chat` 的，对 `exclusions.db` 也查一次，坏了按下面「排除清单不可用」那条处理。
2. 用过 `purge --chat` 的，先跑 `agent-wechat purge --excluded`（只读，按账号与会话列出还记着的销毁），再对每个销毁过的会话、**带上当时那个账号**
   预览一次 `agent-wechat purge --chat <会话> --account <账号目录名>`。印着「上次销毁于 …」、下面没说有更早的消息，就没事。
   说索引里有早于那一刻的消息（旧内容回来过），或者没有这一行、而你确定在这个账号里销毁过它（当时的排除记录没存住），加 `--yes` 再销毁一次
   （之后的新消息会一起清掉）。`--chat` 只看一个账号，省略 `--account` 就是当前登录的那个：在这个账号里从没销毁过的会话同样没有这一行，
   不确定就别加 `--yes`。要在下一步之前做：重新销毁过之后，旧内容就不会被全量重扫带回来。
3. 库文件没坏也可能少了消息：`agent-wechat export --full` 全量重扫一遍补齐，已有的不重复写。有几个账号就各跑一次（加 `--account <账号目录名>`）。

「本地索引还不存在」「本地索引还没有建好」是另一回事：还没导出过，跑一次 `agent-wechat export`。

**`排除清单不可用：…`** 说的是旁边的 `exclusions.db`，不是索引库：删 `index.db` 没有用，索引与只剩索引里还有的消息白丢。
先查权限与磁盘空间；文件真坏了也**别急着删**——删掉后被 `purge --chat` 销毁过的内容下次导出会回来。先复制留底，能抢救就用抢救出来的，
实在救不回来再删，删完**先**对那些会话重跑 `purge --chat <会话> --yes`，再导出。`doctor` 的 `problems` 里对应「排除清单读不出来」。

## 4. 版本适配（微信升级后）

**症状**：bootstrap HMAC 全失败 / `inspect` 报错 / 导出内容异常。

**背景**：本项目按微信 4.1.13.63 实测；微信升级后库结构、加密参数甚至密钥派生路径
都可能变化——**属"因版本而异"范畴，不要假设兼容**。哪些版本 / 系统 / 芯片 / Python 有依据、哪些**未验证**，
见 [INSTALL.md](INSTALL.md) §4.1 兼容性矩阵；你在新组合上跑通或没跑通，欢迎按 §0 脱敏后开 issue 补充。

**处置**：

1. 重签名微信（升级必然还原签名）→ 重新 bootstrap
2. `agent-wechat inspect session/session.db` 能否正常解密并列出表结构
3. 对比 [schema-4.1.13.md](schema-4.1.13.md) 找差异（表名/列名/压缩标记变化）
4. 仍失败 → 该版本可能改变了密钥机制，参考 `spike/probe_keyinfo.py` 的验证公式
   重新确认派生算法后再用

## 5. 环境与权限

### 5.1 `ls 微信容器目录` 报 `Operation not permitted`

给运行本工具的终端 App 开「完全磁盘访问权限」（系统设置 → 隐私与安全性）。

### 5.2 `status` 运行 30 秒才返回

旧版实现曾因 lsof DNS 解析卡 30 秒（已修复为 `lsof -n -P`）。若仍出现，检查是否
有第三方 shell 集成改写了 `lsof` 的调用方式。

### 5.3 MCP 工具在 Agent 中不可见

- Claude Code：确认 `.mcp.json` 中 `command` 的路径（直调形态，见 `.mcp.json.example`）或 `--directory`（`uv run` 形态）指向实际仓库；重启会话。
  全局形态的 `command` 要写 `agent-wechat-mcp` 的**绝对路径**（`~` 不展开）；仓库被挪走后 `--editable` 的全局命令会失效（INSTALL.md §2.2）
- 工具在、但提示「未安装语义检索组件」：依赖装进了**另一个环境**（项目 `.venv` 与 `uv tool` 的全局环境各自独立），到 MCP 配置实际用的那个环境里装，
  再重启客户端（INSTALL.md §2.2 / §6）
- CLI 能搜到、MCP 搜不到：两边的 `AGENT_WECHAT_HOME` 不一致（MCP 配置的 `env` 与终端环境变量），或账号不同——对比 `get_account_status` 与 `agent-wechat status`
- Codex：确认 `~/.codex/config.toml` 的 `[mcp_servers.agent-wechat]` 段无重复
- 手动验证 Server 本身：见 TOOLS.md 底部的 stdio 测试方法

## 6. 自检命令速查

```bash
uv run agent-wechat status --verify-keys      # 链路总检查（密钥级）
uv run pytest tests/ -q                       # 核心逻辑回归（不依赖真机）
agent-wechat inspect session/session.db       # 解密层 + schema 探测
agent-wechat recent filehelper -n 3           # 端到端读取
```

## 7. 本地索引库 schema 迁移（`SchemaMigrationError`）

本地库带版本表（`schema_version`），首次以**读写方式**连接旧库（`export` / `sync` 等写命令）时会自动升级
（当前最新为 `main v14`；各版内容见 `store.MIGRATIONS`）。只读入口（MCP 只读工具、工作台 GET、CLI 只读查询）
不迁移、不跑 schema 自愈，旧 schema 库需先跑一次 `export` 或 `sync`。迁移在**同一个库内的一笔事务**里完成，
失败即整条回滚、版本停在上一版。

| 现象 | 原因 | 处置 |
|---|---|---|
| `迁移失败：main vN（…）：database is locked` | 另一个进程正持写锁（导出 / 向量构建 / 另一个 MCP server） | 等它结束再重试；长任务用 MCP 的 `get_task_status` 查（`status` 不列任务） |
| `迁移失败：…：disk I/O error` / `No space left` | 磁盘满、只读卷、权限 | 修好磁盘/权限后重跑同一命令即可续 |
| `索引库版本过新：main 已到 vN，本程序只认到 vM` | 你降级运行了旧版程序 | 升级 `agent-wechat` 到匹配版本；或从备份恢复旧库。**不要**用旧版继续写 |
| `status` 印「索引库: 触发器 … 的库内文本与代码不一致」（MCP `get_account_status` 的 `schema_notes`） | 触发器是旧版本建的，或迁移之后被手工改过 | 只报不改库，重跑 `export` 也不会改它；通常不影响使用，以后重建索引时自然消除 |

**备份**：迁移前想留退路就拷 `index.db` 与 `exclusions.db`，各自连同 `-wal`/`-shm`/`-journal`（两个库都是 WAL；
或先确认没有进程开着库，`-wal` 已并回基库）。
迁移以加表、重建触发器为主；`main v5` 为给 `pending_reembed` 加列做过一次**表重建**
（建新表 → 搬数据 → 换名，同一笔事务）。通常不需要回退；最坏情况是
先 `manual export` 备份人工数据，再 `purge --index`（**数据销毁**，预览会列出将丢失的人工记录）后重跑 `export`（全量约 1.5–2 分钟），然后 `manual import` 恢复；需要语义检索再跑 `vector-build`（全量嵌入约 2.5–3 小时）。


## 8. 向量索引与重嵌队列

历史消息被改写后，变化先进 `pending_reembed`，由下一次 `vector-build` 消费。
`agent-wechat vector-status` 是唯一需要看的诊断（只读）：

| 现象 | 原因 | 处置 |
|---|---|---|
| `pending` 持续不降 | 没跑 `vector-build`（`sync` 每轮只消化 60 s），或有反复嵌入失败的行（`vector-status` 的 `failed` 与 `max_attempts`，只有计数） | 跑一次 `vector-build` 清空队列；又失败时原因就在它的报错里；`--rebuild` 不必要 |
| `failed` / `max_attempts` 升高 | 嵌入模型加载失败、维度不符 | 先修环境（模型缓存/依赖），再重跑；失败行在队列里等重试，不会丢 |
| 检索结果仍是旧语义 | 队列还没被消费 | 跑 `vector-build`（增量即可），再看 `pending` 归零 |
| `semantic_search` 报「索引由 … 构建，与当前模型 … 不一致」 | 索引由别的模型建的 | `vector-build --rebuild`（**不带 `--account`**；会清空队列，全量重嵌） |
| 模型缓存缺失时构建报错 | 首次使用需要本地模型 | `vector-build` 首次会下载约 95MB；离线环境请先准备好缓存 |
| 构建报「嵌入模型加载失败（模型缓存可能已损坏）」 | 模型文件损坏（下载中断、磁盘问题） | 删掉 `~/.agent-wechat/models/` 里除 `ggml-*.bin`（自己放的语音识别模型）以外的内容，联网重跑 `vector-build` 重新下载 |
| 构建报「向量索引正被另一条构建写入，本次未执行」 | MCP、CLI `vector-build` 与 `sync` 的向量阶段同一时刻只允许一个 | 等正在跑的那个结束再重试 |
| `degraded` 里有 `semantic_ann`：「全局语义检索没用上近似索引（…）」 | 向量数 ≥ 5 万的账号做不限会话的检索，近似索引没装（usearch）/ 还没建 / 已过期（建好之后向量有增删）/ 校验不符或条数对不上（文件损坏）/ 读不了 | 结果不受影响，只是慢；没装就在**该命令 / MCP 所用的环境**里装（项目 venv：`uv sync --extra semantic`；全局命令：`uv tool install --editable "<仓库>[semantic]"`，INSTALL.md §2.2），其余跑一次 `vector-build`（增量即可）刷新——变动不多时几秒就地增删，文件坏了自动整份重建 |
| `degraded` 里有 `semantic_stale`：「向量索引落后于消息库：N 条较新的消息还没有向量…」 | 导出之后没再构建向量（水位线之后还有没扫过的消息），或有内容变更还在重嵌队列里；这些消息关键词搜得到、语义搜不到 | 跑一次 `vector-build`（增量即可）；同步（sync）的向量阶段也会补 |
| `semantic_ann` 说明里有「近似索引上次构建失败：…」，或 `vector-status` 的 `ann.accounts.<账号>.error` | 上次构建末尾刷新近似索引失败（磁盘满、权限等），原因已脱敏记下 | 按原因修好（多半是数据目录的空间 / 权限）后再跑一次 `vector-build`；成功即清掉这条记录 |
| `vector-status` 的 `ann.accounts.<账号>.state` | `present` 可用；`stale` 向量变过、等下一次构建；`missing` 还没建；`below_threshold` 向量不到 5 万（不建，也不提示）；`invalid` 元数据坏 / 别的模型或格式 / 大小或 sha256 不对 | `stale` / `missing` / `invalid` 跑一次 `vector-build` 即可；`below_threshold` 不用管 |
| `semantic` 结果少于 N 条，带 `candidates_capped` / stderr「提示：…」 | 最相近的 4096 条候选（sqlite-vec 上限）大多被过滤掉了，或补取候选用满了约 0.5 秒的耗时预算（提示里说的是哪一种）；后者机器忙时更容易出现，深页可能比空闲时短 | 限定会话（`--contact`）；找原话用关键词检索。收窄时间窗没有用：时间在取回候选之后才滤 |
| MCP `semantic_search` 报「offset + limit 最大 4096」 | 想翻到 4096 名之后 | 一次 KNN 取不到那么远：限定会话后再翻，或改用关键词检索 |

## 9. 同步与健康诊断（`sync` / `doctor`）

`agent-wechat sync` 的状态码是**分流**用的，不是笼统的「失败」：

| 状态 | 含义 | 处置 |
|---|---|---|
| `no_new` / `ok` | 没有/有新增 | 无需处理 |
| `partial` | 有消息分片读不了、被跳过（解不开，或页校验失败且本轮重试过一次仍失败），其余分片照常同步。**算成功**（`ok: true`、退出码 0），但 `detail`、`skipped_shards`、`sync_state` 与 `sync.log` 都点名是哪个库（`doctor` 需带 `--account <账号>` 才显示 `sync_state` 与 `problems` 里的这条）；被跳过的库水位线不动，恢复后下一轮补齐 | 偶发一次不用管（多是微信正在写）；每轮都出现就看是哪个库：页校验失败持续出现检查磁盘 / 该库是否损坏，「解不开」重新 bootstrap |
| `wechat_not_running` | 未给 `--account`，而微信没开、没登录，或同时开着几个微信、登着不同账号 | 登录微信（几个的只留一个），或显式给本机账号 |
| `key_missing` | 该账号没有 passphrase 缓存 | 完成一次性引导（需要 sudo，必须由人执行） |
| `account_not_found` | 显式 `--account` 指向不存在的目录 | 用 `status` 看已有账号，或省略该参数 |
| `key_invalid` | 解密失败（sqlcipher/密钥） | 重新 bootstrap；确认微信升级过 |
| `source_unavailable` | 微信数据目录/分片读不到（含快照复制失败；密钥校验通过但库页损坏也归这里） | 检查完整磁盘访问权限与容器路径；库页损坏时重试一次 |
| `index_unavailable` | 索引库打不开 / 迁移失败 | 打不开按 §3.4，迁移失败按 §7；`doctor` 的 schema 段与 `problems` 有原因 |
| `vector_unavailable` | 消息已同步，向量阶段失败（含**没装**可选组件 `[semantic]` 的情形）。同一轮还有消息库被跳过时 `detail` 一并点名，`doctor` 与 `index_state` 照样按「上次同步不完整」提示 | 没装语义检索组件时先装（装进**这条命令所在的环境**：项目 venv `uv sync --extra semantic`；全局命令 `uv tool install --editable "<仓库>[semantic]"`，见 INSTALL.md §2.2）；否则准备本地模型缓存后重跑 `vector-build` |
| `vector_busy` | 消息已同步；另一个向量构建（MCP `build_vector_index` / CLI `vector-build`）正持有构建锁，本轮跳过向量阶段。**算成功**（`ok: true`、退出码 0） | 不用处理，下一轮会补上；想立刻补就等那个构建结束后跑 `vector-build` |
| `disk_low` | 可用空间 < 200 MB | 清理磁盘 |
| `concurrent` | 另一个同步在跑（全局锁），或正在执行 `purge` | 等它结束；`doctor --account <账号>` 看 `sync_state`（本次不覆盖） |
| `disk_error` | 磁盘错误（EIO/ENOSPC 等） | 修磁盘/权限后重跑 |
| `failed` | 未预期异常（详情带类型） | 看 `detail` 后重跑；持续失败请报 issue |

`agent-wechat doctor` 只读、不建库：先看它的 `problems` 数组，再按上面的表处置。读不出来的项给 `null`（例如 `disk.free_bytes`、
数据目录进不去时的 `index.exists`、微信目录进不去时的 `wechat`），原因在 `problems` 里；`--account` 写错（本机目录与索引里都没有）时
`problems` 会列出已知的账号。同步被 Ctrl-C 打断过的，`doctor --account <账号>` 的 `problems` 说「上次同步不完整：被中断」，重跑一次即可。
`problems` 里出现「FTS 索引与消息表行数不一致」时，重跑一次导出即可重建（`export` / `sync` 每轮开头核账；引用 / 转发与 OCR/ASR 的检索表同样处理）；出现「首次导出的 FTS 批量
重建被中断」时不用管——那是上次导出中途被杀留下的标记，下一次以读写方式打开索引（`export` /
`sync` 等写命令）会自动补建（约每 10 万条 1 秒）；只读检索 / MCP 只读工具与 `doctor` 本身只读、
不修，只会在搜索降级说明里提示需重跑一次导出修复；出现「版本高于本程序」时必须升级程序，不要用旧版继续写库。
`fts.short` 是 1-2 字查询的短词索引（schema v14）：`ready: false` 是升级后存量还没补完，不算问题——
之后的导出 / 同步会分批补（`indexed` / `total` 是进度），补完之前 1-2 字检索逐行扫描、结果照样完整；
`problems` 里出现「短词索引与消息表行数不一致」时不用手修，下一次导出开始时会核账并清空重补。


## 10. 本地识别（`derived`）不产出文字

先跑 `agent-wechat derived status` 看引擎：

| 现象 | 原因 | 处置 |
|---|---|---|
| `ocr.available=false` | 没有 `tesseract` | 本机安装 tesseract（如 `brew install tesseract`，不需要 sudo；本工具不替你装） |
| 中文识别为空/乱码 | 只装了 `eng` 语言包 | 自行安装 `chi_sim.traineddata`；程序不会下载 |
| `asr.available=false` | 没有 `whisper-cli` 或没有模型 | 安装 whisper.cpp，并用 `AGENT_WECHAT_WHISPER_MODEL` 指向本地 `ggml-*.bin` |
| `skipped.media_not_exported` 很多 | 媒体还没导出 | 先 `agent-wechat media export` |
| `too_large` / `too_long` | 超过 20 MB / 600 s | 单条处理，或调大上限（改代码常量，非配置） |
| `DerivedBusy` | 另一个摄取在跑 | 等它结束 |
| 报「需要显式 --chat」 | 没有给会话 | 加 `--chat`，或明确 `--all` 跨会话 |
| 磁盘不足 50 MB | 派生要写索引库 | 清理磁盘后重跑 |
