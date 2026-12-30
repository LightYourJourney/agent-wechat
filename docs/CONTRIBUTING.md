# CONTRIBUTING — 贡献指南

> 本仓库已公开，但**不接受外部 Pull Request**——它首先是作者的自用工具，流程按单人开发
> 设计（合规背景见 [SECURITY.md](SECURITY.md) §5）。本文面向"未来的自己"与本地协作者。

## 0. 先看这个：能做什么、怎么快速上手

**欢迎的**：[Issue](https://github.com/LightYourJourney/agent-wechat/issues)——bug 报告、功能建议、兼容性报告（你在别的微信 / macOS / 芯片 / Python 组合上
跑通或没跑通，补进 [INSTALL.md](INSTALL.md) §4.1 兼容性矩阵）。模板在 `.github/ISSUE_TEMPLATE/`；**附材料前先脱敏**（怎么收集、怎么过滤见
[TROUBLESHOOTING.md](TROUBLESHOOTING.md) §0），安全问题走私密漏洞报告（[.github/SECURITY.md](../.github/SECURITY.md)）。

**不接受的**：外部 Pull Request。这不是对贡献者的态度问题，而是流程按单人开发设计（提交钩子、门禁基线、安全扫描都假设一个维护者），
也避免外部代码进入一个读取聊天明文与密钥的工具。`.github/PULL_REQUEST_TEMPLATE.md` 写的是同一条政策与维护者自己的提交清单；
需要改动的想法请开 Issue 讨论，由维护者实现。

**读代码的顺序**（15 分钟定位模块）：

| 你想知道 | 看哪里 |
|---|---|
| 这个词是什么意思（账号 / 会话 / 分片 / 水位线 / 用例…） | [CONTEXT.md](../CONTEXT.md) 领域词表 |
| 整体怎么分层、数据怎么流 | [ARCHITECTURE.md](ARCHITECTURE.md) §1（原则）、§2（**模块逐个说明**）、§3（数据流） |
| 为什么这么设计 | [docs/adr/](adr/)：0001 私有产物模块、0002 响应预算、0003 用例层接缝、0004 账号级产物目录、0005 同秒复合游标分页、0006 模块边界（Phase 06：哪些不拆、为什么）、0007 读取范围默认受限、0008 销毁按时间挡 |
| 表结构、重建能力、人工数据 | [DATA_MODEL.md](DATA_MODEL.md)（§15 分类的唯一来源是 `retention.py`） |
| 一个 MCP 工具的参数与返回 | [TOOLS.md](TOOLS.md)（`tests/test_tools_doc.py` 与 `mcp_server.py` 逐参数对账） |
| 一个 CLI 子命令的参数 | `cli.py`（Phase 06 起参数声明在 `build_parser()`；`tests/cli_defaults.json` 是默认值快照）；说明见 [USAGE.md](USAGE.md) |
| 某次质量审计查了什么、留了什么风险 | [audit/](audit/)（`quality-*.md` 是 0.6.1 之后的一轮；`phase-0*.md` 是更早的审计与验收） |

仓库顶层：

```
agent-wechat/
├── README.md  CONTEXT.md  LICENSE  pyproject.toml  uv.lock
├── .mcp.json.example  .codex/config.toml.example   MCP 配置模板（复制成 .mcp.json / config.toml 再改路径）
├── src/agent_wechat/   核心包——模块职责见 ARCHITECTURE.md §2；入口只有 cli.py 与 mcp_server.py，业务在核心模块与 usecases/
├── tests/              合成数据测试（不依赖真机、不联网）；真机层用 `slow` / `real` 标记，默认不跑
├── scripts/            门禁与评测：check.sh（单一门禁入口）、check_package.py、check_bench.py、mcp_bench.py、bench_*.py …
├── security/           提交前安全扫描（scan.py）、allowlist、git hooks
├── .github/            ci.yml、SECURITY.md、ISSUE_TEMPLATE/、PULL_REQUEST_TEMPLATE.md
├── skills/             随仓库分发的 Claude Code Skill（wechat-reply）
├── spike/              开发期探索与基准留档（一次性，不进发行包）
└── docs/               INSTALL / USAGE / TOOLS / ARCHITECTURE / DATA_MODEL / SECURITY / TROUBLESHOOTING / FAQ / MCP_EFFICIENCY /
                        CONTRIBUTING / CHANGELOG / RELEASE_NOTES_* / schema-4.1.13.md / adr/ / audit/
```

**五分钟跑起来**（本地协作者）：

```bash
git clone https://github.com/LightYourJourney/agent-wechat.git ~/agent-wechat && cd ~/agent-wechat
uv sync --all-extras                               # 含 [semantic]：门禁的类型检查要它；不带它跑测试也行（CI 的 `base-install` 任务就是基础安装跑全部用例，依赖 fastembed 的用例自动跳过）
git config core.hooksPath security/hooks           # 装提交拦截（§4）
uv run --frozen --no-sync pytest tests/ -q         # 默认全部是合成数据，无需微信
bash scripts/check.sh --fast                       # 结构检查 0.07 s；全量门禁 `bash scripts/check.sh`
```

测试用 `AGENT_WECHAT_HOME` 指到临时目录，**绝不读写真实的 `~/.agent-wechat` 或微信容器**；手工试命令时也这样：
`export AGENT_WECHAT_HOME=$(mktemp -d)`。

## 1. 开发环境

```bash
git clone https://github.com/LightYourJourney/agent-wechat.git ~/agent-wechat
cd ~/agent-wechat
uv sync --all-extras             # 运行时依赖 + 可选的语义检索组件（门禁的类型检查要它）；
                                 # dev 组（pytest 等，见 pyproject 的 [dependency-groups].dev）默认一并装
uv run --frozen --no-sync pytest tests/ -q  # 运行默认合成测试
```

默认测试使用临时目录和合成数据，需要支持 SQLite 扩展的 Python、sqlcipher CLI、本机回环端口和
进程状态查询权限。CI 采用 macOS 和 uv 管理的 Python。微信登录与真实账号数据只用于真机验证，
详见 [INSTALL.md](INSTALL.md)。

## 2. 架构约定（改代码前必读）

- **分层**：核心层不 import MCP SDK；`mcp_server.py`/`cli.py` 只是入口，业务逻辑
  一律放核心模块——保证 Agent 与 CLI 行为一致
- **只读红线**：任何代码不得写入微信容器目录。涉及微信路径的新功能，先自问：
  "这条路径在微信进程打开的文件列表里吗？"
- **单一 schema 认知点**：结构声明只在 `schema.py`（`CAPABILITIES`），读取与探测接入在
  `reader.py` 与 `media.py`（媒体侧直接读 `VoiceInfo`/`Name2Id` 与 kvcomm 文件名）；
  schema 变化改 `schema.py` 与 [schema-4.1.13.md](schema-4.1.13.md)
- **自验证门不可绕过**：任何密钥候选必须过 `keys.page1_hmac_ok`；禁止"看起来像就采用"
- **路径注入**：模块不硬编码 `Path.home()`，通过 `private.HOME_DIR`（可被环境变量覆盖）
  引用，保证可测试性
- **数据库文件只经 SQLite 打开**：`index.db` / `exclusions.db` 及其 `-wal` / `-shm` 不许 `open()`、不许复制，看大小、改权限按路径来。
  POSIX 锁按进程计，关掉任何一个指向库文件的描述符，本进程的 SQLite 锁就全没了，别的进程随后会删掉正在用的 `-wal`
  （`tests/test_index_locks.py`）

## 3. 测试策略

| 层 | 方式 |
|---|---|
| 路径/账号/store/search | 纯单测或合成数据（CI 可跑） |
| 解密/导出管道 | **合成加密库**（`tests/test_decrypt_pipeline.py`：用 sqlcipher 加密已知明文，验证快照→派生→解密→校验全链路，含错误密钥拒绝路径） |
| 密钥获取 / 真实 schema / 媒体内容 | **真机人工验证**（无法 mock）：跑 `status --verify-keys`、`inspect`、`recent`，按 [TROUBLESHOOTING.md](TROUBLESHOOTING.md) §6 自检 |
| 真机层（`slow` ＋ `real` 标记的用例） | `uv run pytest tests/ -m slow` **或** `uv run pytest tests/ -m real` ——两个入口都要能收全（EA-115：此前 `-m real` 漏掉 `test_vector_real.py`，两处口径分叉） |

新增功能时：先写能复现问题的测试，再修；涉及数据写入的功能必须补幂等性测试
（连续跑两次结果一致）。

### 3.1 跨模块、一致性与性质测试（Phase 08）

| 文件 | 钉的是什么 |
|---|---|
| `tests/test_e2e_synthetic_flow.py` | 双账号、同一联系人的**全流程**：导入 → 检索 → 上下文 → 媒体 → 人工编辑（OCR/ASR 校正、事实记忆）→ 切号 → 再导 → 增量 → purge 预览（必须列出人工记录）→ 备份 / 销毁 / 重导 / 恢复。夹具复用 `test_reader_export_pipeline` 的加密合成库 |
| `tests/test_cli_mcp_consistency.py` | 同一用例经 CLI（`cli.main`）、MCP（直调工具函数）、WebUI（`webui._route`）结果一致：search / context / export_plan（歧义、未命中、实际导出）/ 媒体；以及全部 MCP 读工具的双向账号隔离。**只比语义**（命中集合与顺序、正文、候选集合），不比各入口自己的包装字段 |
| `tests/test_seeded_properties.py` | 固定种子的随机循环（`random.Random(种子)`，不加新依赖）：增量导出 ≡ 一次全量导出、长任务中途被杀后续跑得到同一索引、人工备份经「销毁索引 → 重导 → 恢复」摘要不变、`msg_key` 往返。失败信息带 `seed=`，可逐字复现 |
| `tests/test_check_package.py` | 打包门禁（`scripts/check_package.py`）自己的红绿：合规的 wheel / sdist 通过，逐项破坏（混进 tests/、少模块、模块被改、数据库、绝对路径、入口点写错…）必须被点名 |

写新测试时的**有效性约定**（本轮审查发现过两类「绿但不再测原场景」的失效，见
[audit/quality-08-testing.md](audit/quality-08-testing.md)）：

- **「不存在」类断言必须有正对照**。`assert not path.exists()` 只有在「同一夹具撤掉故障 / 守卫后，产物恰好落在这个 path」时才有意义；
  产物布局变过一次（ADR-0004 的账号级目录），指向旧布局的「不存在」断言就恒真。路径一律由 `helpers.acct_root` / `artifacts.account_root` 构造，不要手拼 `out / cm`。
- **注入故障的用例要证明故障真的被触发**：桩里记一个标志、`faultkit` 的 `assert_fired()`，或断言只有故障路径才会有的结果。
  只断言「没抛 / 结果是 None / 是空」的用例，在被测逻辑整段消失时照样绿。
- **绝对耗时断言**只留「不等满超时」这一类（上界取超时的一个分数，并留出余量），不写「应在 N 毫秒内」；
  复杂度类用例（ReDoS）用大输入 + 宽松上界，红了先怀疑回归、再怀疑机器。
- **性能门槛分两类**（`scripts/check_bench.py` 文件头与输出里逐个标注）：**确定性**（结果等价、调用 / 查询次数、执行计划、`sys.modules`
  内容）红了就是回归，不要「重跑看看」；**墙钟**（`bench_search_dense` ≤200 ms、`bench_chats_index` ≤300 ms、`bench_cli_import` ≤120 ms）
  受机器负载影响，红了先在空闲机器上单独重跑该脚本，复现才是回归。**不得靠调高数值放行**。

### 3.2 CI 与本地门禁

`.github/workflows/ci.yml` 四个 job：`gate`（`scripts/check.sh` 全量门禁 + 回退后端 `AGENT_WECHAT_DECRYPT=cli` 重跑全部用例）、
`base-install`（不装 `[semantic]` 的基础安装跑全部用例）、`python-3-14`（同一份 `uv.lock`，用 Python 3.14 跑全部用例）、`package`（`python scripts/check_package.py`）。

`scripts/check_package.py` 本地同一入口，四步：① pyproject / `__version__` / `uv.lock` 版本一致且 `uv lock --check`；
② `uv build`（sdist → wheel）；③ 包内容（`src/agent_wechat/**/*.py` 一个不缺且与源码逐字节相同，没有 tests / docs / 数据库 /
密钥形文件 / 构建机绝对路径，入口点与元数据齐全，sdist 只含白名单）；④ 隔离 venv 只装这份 wheel：`agent-wechat --help`、
`agent-wechat-mcp` 在 stdin 关闭时干净退出、MCP 恰好注册 `docs/TOOLS.md` 里的 15 个工具。
退出码 0 通过 / 1 有检查不通过 / 2 这一步没跑起来（缺 uv、构建失败——不能当通过）。`scripts/check.sh` 全量门禁里带 `--skip-smoke` 的前三步
（④ 要联网装依赖，留给 CI 与手动运行）。增删 MCP 工具时同步改脚本里的 `EXPECTED_TOOLS`（`tests/test_check_package.py` 会在漂移时红）。

## 4. 提交规范

- 提交信息用中文祈使句概括变更，正文说明动机与验证方式（参考根提交格式）
- **提交前必须做敏感数据自查**：`git status` + 抽查新增文件，确认无真实聊天内容、
  无联系人样本、无密钥材料。`docs/` 下的 schema 探测原始输出（含真实数据）不得入库，
  只保留手工整理的纯结构文档
- **换 clone / 换机器、或怀疑机制时**，跑 `uv run python security/scan.py --check-hooks`：它报安装状态
  的五态（未装 / 旧机制 / 配置指错 / 本地改动 / 正常）。提交拦截是唯一反复复发过的出口，
  而它的失效可以是完全静默的
- **门禁的单一入口是 `scripts/check.sh`**（运行时 import 环 / vulture 候选集不超基线 / ruff（F 规则）/ pyright /
  `pytest` / 性能基准门槛 / `scan --all` / allowlist 校验（`scan --verify-allowlist`，④′）/ 钩子自检 / 打包内容与版本一致性；
  任一步失败即非 0 并指明是哪一步、哪一条）。
  `pre-commit` 跑 `--fast`（第①步，0.07 s）加 `security/scan.py --staged`（② 暂存区标识外流扫描），全量在 `pre-push`（本机实测 133–156 s，绝大部分是 pytest）。手工跑：`bash scripts/check.sh`
  （加 `--fast` 只做结构检查）。vulture 的基线在 `security/gate-baseline.txt`，
  **只许放存量条目**——新增候选要么修掉、要么走一次显式的基线更新（别在提交里顺手加行）
- **账号标识一律用占位符**：真实 wxid（本机账号目录名、联系人 username）不得入库，
  文档与测试统一用 `wxid_testacct01` / `wxid_abc123def456` 这类合成值；
  示例与测试夹具里的本机绝对路径同理，用 `/Users/you`，不要写真实用户名。
  本仓库不再入库两处**功能性本机配置**：`.mcp.json` 与 `.codex/config.toml`（`~` 在
  JSON/TOML 里不展开，写进去只能是绝对路径，故由 `.gitignore` 挡住，模板是同名
  `.example`）。扫描器对它们的路径形仍保留按 (文件, 形状) 的豁免，以防旧克隆把它们带回来。
  路径这条**有自动层**（2026-10-12 起，**在 macOS 形态上**）：`security/scan.py` 的路径形
  会拦下 `/Users/<第一段>`（第一段不是 `you` 也不是 `Shared`）——`/home/…` 与
  `C:\Users\…` 不在形状里，**不拦**；而且它**不进豁免清单**——`--allow` 拒绝登记路径，
  **手抄进去也不生效**（命中照拦，还会被 `--verify-allowlist` 判成死条目）；登记等于把
  真实用户名写进一个会被提交的文件
- 本仓库已公开，push 前确认提交拦截已装：`git config core.hooksPath security/hooks`
  （见 SECURITY.md §6 出口 #2）

## 5. 版本与文档同步

- 行为变更同步更新 [CHANGELOG.md](CHANGELOG.md) 与相关文档（TOOLS/USAGE/DATA_MODEL）
- 微信 schema 变化：更新 [schema-4.1.13.md](schema-4.1.13.md)（标注实测日期与微信版本），
  必要时在 CHANGELOG 的"技术笔记"记录新发现
- 实测数字（条数/耗时）变化时更新 README 与 USAGE 中的参考值，注明"本机实测"

## 6. 代码风格

- Python 3.12+，类型注解齐全，模块级 docstring 说明职责与关键不变量
- 注释密度向现有代码看齐：解释"为什么"，不复述"是什么"
- 读会话内容的新接口收 `scope: ReadScope | None = None`，没传就按 `AGENT_WECHAT_DENY` 限制
  （[ADR-0007](adr/0007-read-scope-defaults-to-restricted.md)）；用例层漏了这个参数，`tests/test_scope.py` 会红
- 不直接问 `Path.exists()` / `is_dir()` / `is_file()` / `is_symlink()`：碰到进不去的目录，它们的答案随 Python 版本变。判不出来要停下的用 `strictfs`
  （它会抛），进不去算没有的用 `os.path`；销毁与写入闸门所在的模块（`destroy` / `exclusions` / `private` / `purge` / `store` / `tasks`）只用
  `strictfs`，解析路径也用 `strictfs.resolve`。写错了 `tests/test_strictfs.py` 会红
- 错误信息一律中文并带下一步指引；用户可见输出不经由 print 散落在核心层
  （核心层抛异常/返回数据，展示归 CLI/MCP 层）
