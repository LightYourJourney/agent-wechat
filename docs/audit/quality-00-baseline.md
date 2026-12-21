# 质量提升 Phase 00：全量基线审计

> 只读测量，不含任何代码改动。所有数字均来自本次实测，命令列在各表「测量命令」列。
> **计时仅供参考**：测量时本机有 5 个并行 worktree 代理在跑测试，`uptime` 负载均值 5.97 / 6.94 / 4.99；
> 绝对耗时偏高且有噪声，**确定性指标**（调用次数、字节数、计数）不受影响。

## 0. 环境

| 项 | 值 |
|---|---|
| 系统 | macOS（Darwin 27.3.0），arm64，Apple M3 |
| Python | 3.12.13（`.venv/bin/python`） |
| 分支 / HEAD | `fix/comprehensive-quality-improvement` / `fb34cbb257b8626d7f3a137c4902282ded57dbe3`（`git rev-parse HEAD`） |
| 版本号 | 0.6.1（`pyproject.toml`） |
| 数据安全 | 全程合成数据；`AGENT_WECHAT_HOME` 指向 `mktemp -d`（或 mcp_bench 自建临时目录）；未触碰 `~/.agent-wechat` 与微信容器 |

## 1. 代码规模

| 指标 | 数值 | 测量命令 |
|---|---|---|
| 生产模块（`src/agent_wechat` 下 `.py`，含 `usecases/` 7 个文件） | 46 个 / 28,918 行 | `find src/agent_wechat -name '*.py' \| xargs cat \| wc -l` |
| 函数总数 / >50 行 / >100 行 | 1,108 / 72 / 22 | `ast` 统计（`/tmp/qa/ast_fn.py`，含嵌套函数、方法） |
| 测试文件 | 163 个 `.py`（其中 `test_*.py` 156 个）/ 55,930 行 | `find tests -name '*.py'` |
| 测试用例 | 3,387 项收集（另 9 项按默认配置 deselect，共 3,396） | `.venv/bin/python -m pytest --collect-only -q tests/ \| tail -1` |
| 测试 : 生产代码行数比 | 约 1.93 : 1 | |
| `scripts/` | 15 个 `.py`/`.sh`，Python 共 2,621 行 | `wc -l scripts/*.py` |
| 文档（`docs/**/*.md`） | 23 个 / 9,156 行（含 ADR 3、audit 4、RELEASE_NOTES 4）；另有 README 219 行、CONTEXT 142 行 | `find docs -name '*.md'` |
| CI | `.github/workflows/ci.yml` 一个文件：完整依赖（跑 `scripts/check.sh`）+ 基础安装（无 `[semantic]`）两个 job | 读文件 |

## 2. 门禁结果（`scripts/check.sh` 完整门禁，由主代理在主目录后台跑，日志 `/tmp/qa/baseline-check.log`）

总墙钟 5:32.59（user 194 s / sys 46 s）。**在 5 个代理并行负载下测得，耗时不代表空闲机器**（脚本注释里空闲机器的参考值是 133–156 s）。

| 步骤 | 结论 | 关键输出 |
|---|---|---|
| ① import 环 | ✅ 通过 | 46 个模块；运行时顶层边 226、TYPE_CHECKING 边 16、函数内惰性边 27；`import mcp` 只在 `mcp_server.py` |
| ② vulture | ✅ 通过 | 基线 32 条、本次候选 32 条，无基线外新增 |
| ②′ ruff (F) | ✅ 通过 | `All checks passed!` |
| ②″ pyright | ✅ 通过 | 0 errors, 0 warnings, 0 informations |
| ③ pytest | ✅ 通过 | **3387 passed, 9 deselected in 324.17 s**（占总墙钟约 97%） |
| ⑥ 性能基准门槛 | ✅ 全部通过 | 6 个基准脚本均「检查通过」，明细见 §3 |
| ④ scan --all | ✅ 通过（成功时无输出，该步未列入失败清单） | |
| ④′ allowlist 校验 | ✅ 通过（同上） | |
| ⑤ 钩子自检 | ❌ **环境原因，非仓库缺陷** | `配置指错：core.hooksPath = '<仓库绝对路径>/security/hooks'（应为 security/hooks）` |

**⑤ 说明（来自主代理补充）**：本会话创建子代理 git worktree 时，工具把 `.git/config` 的 `core.hooksPath` 从相对路径 `security/hooks` 改成了绝对路径；fb34cbb 推送时同一门禁全绿。主代理会在收尾时恢复 hooksPath。本报告撰写时 `git config core.hooksPath` 仍是绝对路径（`git config --show-origin` → `file:.git/config`），我没有改它。整体退出码 `exit=1` 仅由 ⑤ 造成。

## 3. 现有性能基准

`scripts/check_bench.py` 按小样本依次调用下列 6 个脚本的 `--check` 模式；`ann_bench.py` 与 `mcp_bench.py` 不在门禁里。

| 脚本 | 样本（门禁参数） | 门槛（`--check`） | 本次日志实测 | 备注 |
|---|---|---|---|---|
| `bench_search_dense.py` | 8000 行，repeat 1 | 新旧结果逐条一致；命中数与高亮正确；当前实现 **≤ 200 ms** | 旧路径 6.29 ms / 当前 6.52 ms，一致 | 小样本下稠密短路并无优势，门槛只守「不退化到秒级」 |
| `bench_media_budget.py` | 500 keys（250 命中 + 250 未命中），repeat 1 | `head` 调用 **≤ 600** 次；结果截断且保留 messages 前缀；无耗时门槛 | **457 次**，单次调用中位数 244.49 ms；形状 messages=38 / unanswered=249 / truncated | |
| `bench_export_full.py` | n=2000，repeat 1 | 结果一致；源库查询次数 **≤ ceil(候选/500)+2 = 7** | 旧逐行 2002 次 10.32 ms / 当前 **5 次** 1.01 ms | |
| `bench_chats_index.py` | 5000 行 / 50 会话，repeat 1 | 结果一致；执行计划命中 `idx_msg_chat_md5`；当前实现 **≤ 300 ms** | 旧 2.57 ms / 当前 2.14 ms；计划命中覆盖索引 | 另有 `USE TEMP B-TREE FOR ORDER BY` |
| `bench_vector_incremental.py` | 100 行，repeat 1 | 空增量返回值正确；vec0 整表 count **= 0** 次；`vector_meta.embedded` 一致 | 0 次；空增量 4.40 ms | 需 sqlite-vec，缺失则跳过 |
| `bench_cli_import.py` | repeat 1 | 重模块（sqlcipher3/decrypt/retrieval/vector/usecases/media）不进 `sys.modules`；导入 **≤ 120 ms** | 19.7 ms，无重模块 | |
| `ann_bench.py`（手动） | — | 无门槛、不属门禁 | 未跑 | 合成 50 万向量要数分钟，属调参工具 |

**单独跑 `bench_media_budget.py`**（`.venv/bin/python scripts/bench_media_budget.py`，默认 repeat 3，脚本无其它合成负载开关，默认即 500 keys 合成负载；总耗时 3.2 s）：

| 指标 | 实测 | 对照 |
|---|---|---|
| `MessageMediaResult.head` 调用次数（500 keys） | **457** | PLAN 引用的 CI 值约 458；上一版二分约 21、更早逐条递减约 248 |
| 单次调用耗时中位数 | **245.51 ms**（门禁内另一次 244.49 ms） | PLAN 引用的 CI 值约 325 ms；本机并行负载下 |
| 结果形状 | messages=38，unanswered=249，truncated=True，omitted_unanswered=1 | |

注：调用次数是确定性指标；耗时随机器与负载变化。

## 4. MCP 工具定义体积

**这是脚本估算，不是客户端（Claude Code / Codex）真实计费 token。** 估算口径：`mcp_budget.est_tokens`（按字符类别标定的服务端预算估算）；`mcp_bench.py` 另有一套老口径（CJK 1 字/token、ASCII 3 字符/token，偏低约三成），两者并列给出。

测量方式：在 `mktemp -d` 的 `AGENT_WECHAT_HOME` 下 `import agent_wechat.mcp_server`，`await server.list_tools()`，每个工具 `model_dump(mode="json", by_alias=True, exclude_none=True)` 后紧凑 JSON 序列化；以及 `scripts/mcp_bench.py` 的 `definitions()`。

| 指标 | 数值 |
|---|---|
| 工具数 | **15**（均无 `outputSchema`） |
| tools/list JSON 字节数（紧凑，UTF-8，15 个工具定义拼接） | **11,695 B**（8,888 字符）；mcp_bench 口径 11,679 B |
| 定义估算 token（`mcp_budget.est_tokens`，整份 JSON） | **≈ 4,564** |
| 定义估算 token（mcp_bench 老口径，name+description+inputSchema 之和） | 3,321 |
| description 合计 / inputSchema 合计 | 3,615 字符 / 3,317 字符 |
| server instructions | 791 字符 / 1,461 B；`est_tokens` ≈ 553（mcp_bench 老口径 486） |
| 每次连接的固定开销（定义 + instructions，`est_tokens` 口径） | ≈ 5,100 |

按单工具体积（紧凑 JSON 字节 / `est_tokens`）从大到小：

| 工具 | description 字符 | inputSchema 字符 | 字节 | est_tokens |
|---|---|---|---|---|
| search_messages | 451 | 280 | 1,244 | 483 |
| get_message_media | 340 | 259 | 1,045 | 405 |
| get_message_parts | 493 | 143 | 1,043 | 408 |
| export_chat_media | 262 | 352 | 974 | 381 |
| export_moments | 333 | 232 | 968 | 377 |
| search_history | 284 | 206 | 850 | 330 |
| export_chat | 246 | 254 | 836 | 327 |
| get_recent_messages | 249 | 182 | 793 | 309 |
| get_message_context | 172 | 241 | 710 | 278 |
| semantic_search | 218 | 248 | 709 | 284 |
| export_full_history | 154 | 168 | 632 | 248 |
| list_contacts | 142 | 179 | 590 | 231 |
| build_vector_index | 153 | 105 | 572 | 223 |
| get_account_status | 74 | 60 | 375 | 146 |
| get_task_status | 44 | 98 | 338 | 134 |

## 5. 典型工具响应体积（`mcp_bench.py` 合成数据）

命令：`.venv/bin/python scripts/mcp_bench.py --json /tmp/qa/baseline-mcp-bench.json`（默认 20 会话 × 1500 条 = 30,000 条合成消息；`mcp_bench` 自建临时 `AGENT_WECHAT_HOME`；脚本总耗时 5.5 s；合成导出 1.83 s）。每个调用重复 5 次取中位延迟。token 列是 `mcp_budget.est_tokens` 估算，**非真实计费**。合成库无向量索引，未测 `semantic_search`；默认 `mode=hybrid` 在此只有 keyword 一路。

| 调用 | 字符 | 字节 | est_tokens | 首次 ms | 中位 ms | truncated / total |
|---|---|---|---|---|---|---|
| get_account_status | 314 | 314 | 139 | 3.2 | 3.2 | — |
| list_contacts(query=同事) | 1,618 | 1,770 | 745 | 2.0 | 0.3 | false |
| get_recent_messages（默认） | 3,184 | 5,020 | 1,994 | 6.8 | 2.9 | false |
| get_recent_messages limit=15 | 1,075 | 1,633 | 654 | 2.6 | 2.3 | false |
| get_recent_messages 歧义联系人（19 候选） | 629 | 737 | 306 | 0.3 | 0.2 | true / 19 |
| search_history（默认） | 3,932 | 4,912 | 2,208 | 10.2 | 7.0 | false / 20 |
| search_messages（keyword，默认） | 3,821 | 4,801 | 2,161 | 7.2 | 7.5 | **true** / 20 |
| search_messages limit=1（overview） | 1,156 | 1,282 | 571 | 6.9 | 6.6 | true / 1 |
| search_messages（hybrid 默认） | 3,872 | 4,882 | 2,192 | 9.6 | 9.8 | true / 20 |
| get_message_context（msg_key） | 526 | 720 | 313 | 2.6 | 2.6 | false |
| get_message_context（at） | 489 | 683 | 292 | 3.7 | 2.6 | false |
| get_message_media | 245 | 245 | 106 | 3.4 | 3.5 | false |
| get_message_parts | 305 | 387 | 159 | 2.7 | 2.4 | false |
| get_task_status | 2 | 2 | 1 | 0.2 | 0.1 | — |
| get_recent_messages limit=500（超预算） | 23,487 | 37,719 | 14,922 | 7.2 | 7.1 | true |
| search_history limit=300（超预算） | 30,267 | 39,427 | 17,737 | 12.0 | 11.7 | true / 201 |

其它：长任务（`wait=60`）0.31 s 完成，30,000 条处理；首次调用 cold 106.6 ms / warmed 4.4 ms。

观察（待 Phase 03 核实，**不是已确认缺陷**）：`search_messages` 默认调用在合成库上返回 `total=20` 且 `truncated=true`，而 `search_history` 同样的 20 条是 `truncated=false`——两者对「是否截断」的口径不同，与 PLAN 03-A 的怀疑方向一致。

未测（mcp_bench 只给中位延迟与首次延迟）：**p95 延迟、峰值 RSS**、单任务调用次数（`mcp_agent_eval.py` 需调用付费模型，未授权，未跑）。

## 6. MCP 冷启动

| 测量 | 命令 | 结果 |
|---|---|---|
| 进程级 import | `time -p .venv/bin/python -c "import agent_wechat.mcp_server"`，`AGENT_WECHAT_HOME=$(mktemp -d)`，3 次 | 0.35 / 0.36 / 0.35 s，**中位 0.35 s**（`time -p` 精度 10 ms） |
| 进程内 import 耗时 | `time.perf_counter()` 包住 import | 340 ms |
| stdio 端到端（mcp_bench，5 次中位） | 起 `agent-wechat-mcp` 子进程 → `initialize` → `list_tools` | initialize **325.5 ms**；list_tools 2.0 ms |

对比：`import agent_wechat.cli` 仅 19.7 ms（门禁基准）；MCP 入口 import 后已加载 37 个 `agent_wechat` 子模块（含 `media`、`vector`、`decrypt`、`retrieval`、`usecases/*`）与 `sqlcipher3`、`cryptography`、`pydantic`；`fastembed` / `numpy` / `onnxruntime` / `sqlite_vec` / `usearch` 在 import 时**未**加载。负载下测得，空闲机器应更低。

## 7. 已知问题清单

状态一律「待核实」：PLAN 中的发现来自外部审查，本阶段**未复现**。

### 7.1 PLAN.md 列出的外部审查发现

| 编号 | Phase | 描述 | 状态 |
|---|---|---|---|
| E-01 | 01-A | `index.db` 含不可重建的人工数据（OCR/ASR 人工编辑、`fact_claim`/`fact_evidence`、确认/撤回/争议状态、备注、`derived_tombstone`）；`purge --index` 预览只描述向量重建耗时，`purge --all` 与直接执行路径风险提示同样缺失；读取失败可能误报为空；建议用户「删索引」的异常提示需普查；缺人工数据的可验证导出/恢复方案 | 待核实 |
| E-02 | 01-B | 多账号同联系人时 `media/<chat_md5>/chat/index.html` 等产物按 chat_md5 共享，后导出的账号覆盖先导出的（会话 HTML/MD、媒体、朋友圈、总目录、purge 计划与核查、旧产物兼容） | 待核实 |
| E-03 | 01-C | `purge_chat_targets` / `plan_chat` / `execute_chat` / `verify_chat` / `undo_chat`：`--account` 可能只参与联系人解析，实际清理范围仍覆盖多账号；dry-run 与 execute 的一致性、撤销范围、跨账号显式授权 | 待核实 |
| E-04 | 02-A | `account.py` 的 `PID_TTL=5` / `ACCOUNT_TTL=60`：同 PID、账号目录列表不变时切号后缓存可能继续返回旧账号；长任务启动后账号上下文需固定 | 待核实 |
| E-05 | 02-B | `export_plan(contact="", account=A)` 可能得到 `chat_id=None` 而扩大到全部会话；contact/account/keys/months/chat/kinds/format/时间范围的空串、全空白、空列表、None 语义需统一 | 待核实 |
| E-06 | 02-C | `index_ready()` 可能只判整个 messages 表有无数据；A、B 已导入而 C 未导入时无法区分「未导入 / 无匹配 / 索引不存在 / 不可用 / 构建中 / 不完整」 | 待核实 |
| E-07 | 02-D | WebUI 可能未使用后端返回的 `current`；切换账号需清结果并忽略旧请求，页面账号需与实际查询账号一致 | 待核实 |
| E-08 | 03-A | 101 条同关键词消息：`limit=99` → `total=99, candidates=100, truncated=true`；`limit=100` → `total=100, candidates=100, truncated=false`，而 `chat_hits` 合计 101；`MAX_LIMIT` / `CANDIDATE_FACTOR` / 候选窗口关系错误，候选窗口内去重数被当成全库命中数 | 待核实 |
| E-09 | 03-B | hybrid 全部命中同一路时 MCP 移除 `sources`/`ranks`，仅 OCR/ASR 命中时模型可能误认为聊天原文；需区分人工校正与自动识别 | 待核实 |
| E-10 | 03-C | FTS5/LIKE/短词索引一致性、Unicode 折叠、同秒排序确定性、短键/完整键、跨分片定位、ANN 与精确检索差异、已清理消息重建后行为等一致性普查 | 待核实 |
| E-11 | 04-A | `fit_axes` 假定尺寸单调：375 个未命中键（366 完整 + 9 短）全量 17,985 est_tokens 能放进 18,000 预算，374 个反而 18,012，373 个 17,993，算法可能只返回 373 个（截断时新增 hint / omitted_* / next_cursor 破坏单调性） | 待核实 |
| E-12 | 04-B | 同一秒 50 条 × 约 1200 汉字：`search_history(limit=1)` 返回 50 条约 66,509 字符 / 69,743 est_tokens，`get_message_context(at=分钟)` 约 65,575 字符 / 68,774 est_tokens，超过默认 18,000 token / 40,000 字符预算；缺同秒复合游标与单条超长分段续读 | 待核实 |
| E-13 | 05-A | 15 个工具的定义（名称/description/inputSchema/instructions）存在重复约定与可精简空间（基线见 §4：≈ 4,564 est_tokens + instructions ≈ 553） | 待核实（优化项） |
| E-14 | 05-B | 返回值重复字段、空字段、可推导字段、消息身份长度、联系人信息重复 | 待核实（优化项） |
| E-15 | 05-C | `bench_media_budget` 500 keys 约 457–458 次 `head` 完整重渲染（本次 457 / 245 ms）；账号识别、联系人解析、名册读取、连接创建、schema 检查等重复调用 | 待核实（优化项） |
| E-16 | 05-D | `skills/wechat-reply/SKILL.md` 首次读取固定 50 条，宜改渐进读取 | 待核实（优化项） |
| E-17 | 06 | 七个大模块（见 §8）内聚/耦合/重复 SQL/重复异常转换/超长函数/测试专用生产接口/历史兼容包装需分析 | 待核实 |
| E-18 | 07 | SQLite 连接/事务/WAL/多进程、后台任务（互斥、恢复、过期）、资源（FD、连接、线程池、模型加载、内存峰值）的可靠性与故障注入 | 待核实 |
| E-19 | 08 | 测试有效性（重复、过度 mock、绝对耗时断言、实现细节绑定）；缺 Property/Differential/多账号/旧 schema 升级/中断恢复测试；CI 缺 wheel/sdist 构建、隔离安装冒烟、版本一致性、打包内容检查 | 待核实 |
| E-20 | 09 | 文档与安装体验：README 信息层次、uv sync / uv tool install / 项目 venv / MCP 实际运行环境区分、升级/卸载/恢复说明、Issue/PR 模板、兼容性矩阵、历史性能数据需标注版本与环境、GitHub Issue #1 相关回归 | 待核实 |
| E-21 | 10 | 发布准备（建议目标 0.7.0，若布局/分页/清理语义有显著变化）、四个独立审查视角 | 待核实 |

### 7.2 通读文档后已记录的债务

通读范围：`docs/ARCHITECTURE.md`（§6 扩展性、§7 已知边界）、`docs/TROUBLESHOOTING.md`（目录与 §2.4–2.6）、`docs/audit/*.md`（phase-01 §6–7、phase-03 §4 / §7 / §9）、`docs/MCP_EFFICIENCY.md` §15.5、`docs/DATA_MODEL.md` 事实记忆限制、`docs/SECURITY.md` 扫描边界、CHANGELOG 开头。**没有逐字通读全部 9,156 行**，下表只含我实际读到的条目。

| 编号 | 来源 | 已记录债务 |
|---|---|---|
| D-01 | phase-03 §4 | `status` 每次查两次 `isexcluded`，可合并为一次，未修 |
| D-02 | phase-03 §7 ① | 向量构建未按 token 长度分桶（全量约 2–3 小时），预计还能快 1.5–2 倍 |
| D-03 | phase-03 §7 ② | CI 缺基础安装矩阵项——**现 ci.yml 已有无 `--all-extras` 的 job，状态需核实是否已闭环** |
| D-04 | phase-01 §6 / phase-03 §7 ③ | `sqlcipher3-wheels` 个人维护 fork 的供应链风险；建议预备自建 wheel 方案 |
| D-05 | phase-03 §7 ④ | MCP 并发读 8 路时峰值 RSS 234 MB、tmp 峰值 1.9 GB 密文快照；建议加小信号量 |
| D-06 | phase-03 §7 ⑤ | `sync` 页校验失败时可在本轮内自动重试一次（现需等下一轮） |
| D-07 | phase-03 §9「未改的」 | `--full` 重扫不走批量 FTS 路径（有意取舍）；缺 fastembed 报 `VectorError` 而非 `DependencyMissing`；损坏 `sns.db` 报 `DecryptError` 而非 `SchemaDrift` |
| D-08 | MCP_EFFICIENCY §15.5 | `ensure_home_dirs` 写闸校验（约 0.5 ms/次）每次开库执行；`vector.connect` 单独开库使 hybrid 为 2 次开库；多进程共享数据目录时别的进程起的任务靠 0.5 s 轮询发现完成；未做列式输出 / `chat_hits` 并入 `chats` / 隐藏低频工具 / 进度通知 |
| D-09 | ARCHITECTURE §7 | 回看有界非实时（默认 100 行/会话，完整覆盖一轮需 `ceil(行数/回看行数)` 次导出）；源库删除只标记不删，判据保守（宁漏不错）；同一消息被微信换 `local_id` 会出现旧键标已删、新键未标的两条；历史改写在下次 `vector-build` 前旧向量仍可检索到；语义检索距离上限 0.45 为经验值；5 万向量以下全局检索为暴力扫描；会话过滤按 `md5(chat_id)` 只认 canonical 用户名；换嵌入模型必须 `rebuild` |
| D-10 | ARCHITECTURE §6 | 按相册批量导出媒体未做；千万级规模需分库或 PostgreSQL；Markdown 导出有固有损失，不与 HTML 等价 |
| D-11 | DATA_MODEL（事实记忆） | `fact_claim` 无自动抽取；无同账号仍在索引的原始证据时主张不能 confirm/dispute；purge 后证据被清的主张自动转 `retracted` |
| D-12 | SECURITY.md | `security/scan.py` 扫不到自定义微信号/群名/备注/聊天片段；路径形有三条漏面（非 ASCII 用户名、小写 `/users/`、非 macOS 路径）；二进制/非 UTF-8 文件不被检查 |
| D-13 | TROUBLESHOOTING §2.6 | 索引库不在而导出物在时 `purge --chat --yes` 拒绝执行（需先重导出建索引或手删目录）——与 E-01/E-02 交叉 |
| D-14 | CHANGELOG 0.3.0 附近 | 「群聊发送者显示为 wxid（群昵称映射未实现）」是旧条目，ARCHITECTURE §6 现称群昵称已实现，**CHANGELOG 该条的时效性待核实** |
| D-15 | vulture 基线 | `security/gate-baseline.txt` 存量死代码候选 32 条（72 行含注释），未清理 |

## 8. 架构债务

七个大模块合计 14,181 行，占生产代码的 **49.0%**。

| 模块 | 行数 | 函数数 | 最长 5 个函数（行数，`ast` 的 end_lineno − lineno + 1） |
|---|---|---|---|
| `store.py` | 2,995 | 96 | `chat_row_counts` 119；`connect` 96；`_delete_chat_rows` 93；`resolve_msg_key_map` 81；`upsert_batch_counted` 63 |
| `vector.py` | 2,699 | 122 | `apply_dirty` 182；`_build_account` 171；`semantic_search` 168；`_build_index_locked` 95；`FastEmbedEmbedder._ensure` 60 |
| `media.py` | 2,323 | 78 | `_export_stickers` 212；`_export_images` 82；`_export_videos_by_account_scan` 79；`_export_videos_from_refs` 77；`sticker_cdn_urls` 76 |
| `purge.py` | 1,849 | 61 | `_execute_chat_locked` 172；`_execute_locked` 163；`known_artifacts` 69；`undo_chat` 67；`plan` 65 |
| `cli.py` | 1,679 | 62 | `main` 341；`cmd_purge` 87；`_cmd_purge_chat` 67；`cmd_media_locate` 56；`cmd_status` 51 |
| `reader.py` | 1,582 | 67 | `MessageReader.iter_all` 168；`MessageReader.recent` 73；`_save_hints` 72；`MessageReader._decode_row_raw` 70；`MessageReader.iter_parts_input` 48 |
| `private.py` | 1,054 | 50 | `ensure_tree` 84；`container_verdict` 70；`refuse_unsafe_home_location` 49；`ensure_home_dirs` 40；`harden_file_family` 38 |

全仓最长 10 个函数：`cli.main` 341、`media._export_stickers` 212、`sync.run_sync` 183、`vector.apply_dirty` 182、`usecases/chat.chat_export` 178、`sync.diagnose` 175、`purge._execute_chat_locked` 172、`vector._build_account` 171、`vector.semantic_search` 168、`reader.MessageReader.iter_all` 168。

其余较大模块（供 Phase 06 参考）：`usecases/chat.py` 911、`appmsg.py` 883、`derived.py` 849、`mcp_server.py` 780、`sns_media.py` 747、`sync.py` 735、`search.py` 705、`webui.py` 694。

依赖图事实：运行时无环（§2 ①），顶层边 226 条；`import mcp` 仅限 `mcp_server.py`；已有 3 份 ADR（私有产物、响应预算、usecases seam）。

## 9. 未测到 / 未做的项

| 项 | 原因 |
|---|---|
| p95 延迟、峰值 RSS | `mcp_bench.py` 只输出首次与中位延迟，不测 RSS；未另写测量脚本（本阶段不改代码） |
| 典型任务调用次数、Agent 可理解性 | 需 `mcp_agent_eval.py` 调真实模型（付费），未获授权 |
| `semantic_search` 响应体积 | 合成库无向量索引；`--semantic-cache` 需本地已下载模型缓存，未提供 |
| `ann_bench.py` | 手动工具，合成 50 万向量需数分钟，且会与并行代理争用磁盘 |
| 空闲机器上的耗时基线 | 全部计时在 5 代理并行负载下，只可参考 |
| 对 README / CONTEXT / src / tests / security / spike / 各 ADR 的完整通读 | 本阶段按任务要求聚焦基线数字与已记录债务，只读了 §7.2 所列文档段落与相关脚本；数据流、msg_key 契约、schema 迁移等深入理解留给各 Phase 按需进行 |
| E-01 ~ E-21 的复现 | 属各自 Phase 的工作，本阶段只登记 |

## 10. 复现命令

```
git rev-parse HEAD; grep -m1 '^version' pyproject.toml
.venv/bin/python -m pytest --collect-only -q tests/ | tail -1
.venv/bin/python scripts/bench_media_budget.py
AGENT_WECHAT_HOME=$(mktemp -d) .venv/bin/python -c "import agent_wechat.mcp_server"   # 重复 3 次
.venv/bin/python scripts/mcp_bench.py --json /tmp/qa/baseline-mcp-bench.json
# 函数长度：/tmp/qa/ast_fn.py（ast 遍历 src/agent_wechat，含嵌套与方法）
# 门禁：scripts/check.sh 由主代理另跑，日志 /tmp/qa/baseline-check.log
```
