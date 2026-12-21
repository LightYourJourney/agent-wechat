# 0.7.0 全面质量提升：最终报告

本轮按「全面修复、重构与性能优化计划」从 PHASE 00 执行到 PHASE 10。各阶段的发现、证据与测试结果见同目录
`quality-*.md`，逐条问题台账见 [quality-10-issue-ledger.md](quality-10-issue-ledger.md)。

全程只用合成数据与隔离临时目录。执行 PHASE 00–10 期间没有推送、没有创建 PR、没有合并到 `main`、没有打标签、没有发布；
全部完成后经用户明确授权，以 `--no-ff` 合并进 `main` 并推送 `origin/main`（`880df31`），未打标签、未发布到 PyPI。

## 1. 执行摘要

| 项 | 值 |
|---|---|
| 原始版本 | 0.6.1 |
| 当前版本 | 0.7.0（`pyproject.toml`、`agent_wechat.__version__`、`uv.lock` 一致，`scripts/check_package.py` 校验） |
| 基线提交 | `fb34cbb`（`main`） |
| 最终提交 | 分支 `fix/comprehensive-quality-improvement` 上最后一个代码提交 `aa503ce`；本报告随后提交，再以 `--no-ff` 合并进 `main` |
| 修改文件数 | 157（`fb34cbb` 到本报告提交，共 82 个提交） |
| 新增 / 删除行数 | +14,385 / −1,421 |
| 其中源码（`src/`） | 29 个文件，+2,969 / −733 |
| 其中测试（`tests/`） | 78 个文件，+7,032 / −371 |
| 测试用例 | 基线 3,387 → 当前 3,874（默认选择，不含 `slow` / `real`） |

**主要结果**

- **数据完整性**：新增 `retention.py`，把索引里哪些数据可以重建、哪些人工数据会永久丢失收成单一来源。`purge --index` / `--all`
  执行前列出会丢失的人工记录，新增 `manual export / verify / import` 备份与恢复；恢复时按销毁时刻判定，不复活已销毁的内容。
- **多账号隔离**：导出产物按账号分目录（ADR-0004）；`purge --chat` 默认只清一个账号；切号后的写入、导出、重建、销毁都会先重新探测当前账号；
  空参数不再被当作「不限」。
- **检索与 MCP 契约**：`truncated` 只表示命中没给全；同一秒或单条超预算时用复合游标续取（ADR-0005）；0 命中时附 `index_state`；
  `fit_axes` 不再假设单调；所有可截断工具都按最终序列化形态判定预算。
- **可靠性**：任务注册表读不出时 fail closed；进度写盘失败不再把已提交的任务记成失败；读侧故障与「真的为空」分开报告。
- **测试与 CI**：新增合成全流程 e2e 测试、CLI / MCP / WebUI 一致性测试、固定种子性质测试、文档相对链接测试；CI 新增 `package` 任务。
- **独立终审**：四路终审（A 数据完整性、B 检索与 MCP 契约、C 架构性能资源、D 测试文档发布）确认的 P1 全部修复，见 §2.2。

## 2. 问题处理清单

### 2.1 计数

台账把问题分成三张表。表 A 是基线待验证问题 E-01…E-21 到最终结论的映射，表 B 是各阶段与终审的逐条细项，
表 C 是基线已记录的债务 D-01…D-15。三张表分别计数，不相加。

| 状态 | 表 B 细项 | 表 C 基线债务 | 表 A 基线待验证 |
|---|---|---|---|
| 已复现并修复 | 92 | 0 | 20 |
| 已修复且原有实现已覆盖 | 50 | 1 | 1 |
| 无法复现 | 0 | 0 | 0 |
| 外部审查结论不成立 | 7 | 0 | 0 |
| 延期处理 | 21 | 14 | 0 |
| 需要真机验证 | 4 | 0 | 0 |

表 B 合计 174 条（含合并后两轴审查补记的 3 条延期，见 §2.4），其中 7 条、表 C 中 3 条标「（待核）」：报告没有明说结论，按措辞做了最接近的归类。「延期处理」的每一项都在台账里写了理由，其中仍与使用相关的列在 §8。

### 2.2 独立终审

| 审查 | 范围 | 结论 | 修复 |
|---|---|---|---|
| A 数据完整性与多账号隔离 | `fb34cbb..eb08936` | 7 条全部成立（3 条 P1、4 条 P2） | `f762fde`，报告 [quality-10-review-a-fixes.md](quality-10-review-a-fixes.md) |
| B 检索正确性与 MCP 契约 | `fb34cbb..eb08936` | 7 条 + 2 条存疑，全部成立（1 条 P1） | `cbef956`，报告 [quality-10-review-b-fixes.md](quality-10-review-b-fixes.md) |
| C 架构、性能与资源生命周期 | `4707fb2`（含 A / B 修复） | 无 P0 / P1；5 条 P2 + 1 处文档，全部成立 | `b837038`、`aa503ce`，报告 [quality-10-review-c-fixes.md](quality-10-review-c-fixes.md) |
| D 测试、文档与发布一致性 | 0.7.0 发版提交 | 打包离线构建、文档交叉引用、升级顺序、测试未隔离微信目录 | `22277d4`、`305bef1` |

### 2.4 合并后的两轴审查

**起点**：`fb34cbb..880df31`（0.7.0 合并进 `main` 之后）。两轴：Standards（对照仓库成文规范与 Fowler 坏味道）、
Spec（对照本轮计划原文）。

**结论**

- Standards 轴：成立 10 条（S1–S10），主要是 ADR-0004 §2 / ADR-0002 决定 1 / ARCHITECTURE §2 的规定被个别调用点绕开，
  外加几处「两份声明」（任务种类、备份表标签、`derived_text.status`）和一个潜在 `KeyError`。
- Spec 轴：4 条（P1–P4）——终报自相矛盾的一句话；`--out` 帮助仍写旧布局；`purge --media / --moments / --all`
  的范围（全部账号，含旧布局）在帮助与预览里都没说；计划要求但没做到的 3 项没有记台账（见下）。

**修复提交**（`main` 之上，按主题）：`a83a255`（产物路径统一经 `artifacts`，S1 / S8）、`62d8ff2`（分段裁剪归 `mcp_budget`
与 `mcp_server` 去重，S2 / S5）、`f25c717`（任务种类 / 备份表标签 / `derived` 状态各一份声明，S6 / S10）、
`0aca359`（`include_legacy` 改名 `cross_account`、`ChatPlan` 关键字构造、purge 帮助与预览说明范围、`--out` 帮助，S9 / P2 / P3）、
`012cf9f`（回归测试）；本节与 CONTEXT.md（S4 / S7）、台账表 B 的三行延期（P4）、文首「没有推送 / 合并」一句的改正（P1）在随后的文档提交里。

**补记的 3 条延期**（台账表 B「合并后两轴审查」一节，R-X#1…#3）：读库窗口无上界（04-B）、只读路径切号后最多 60 s 用旧账号（02-A）、
`index_state` 的 `building` / `incomplete` 只在 0 命中时附带（02-C）。三条都是计划原文要求、0.7.0 没有做到，计划之外没有新增承诺。

**未采纳项及理由**

- S3（CLI `_SCOPE_ARGS` 与 WebUI `_opt` 改调 `usecases.norm_text`）：语义不能完全一致。`norm_text` 返回**去空白后的值**
  且报错文案 / hint 与两个入口各自的不同（CLI 走 `p.error` 退出码 2 并带 `--name` 前缀，WebUI 的 400 体里 hint 是
  `不需要时省略 {name}`，没有 `norm_text` 末尾的括号）；强行改调要么改入口文案 / 退出码，要么在入口外再包一层
  try/except 把异常翻回原文案，比原来更绕。判定谓词只有 `not value.strip()` 一句，保留。
- `usecases/memory.py` 的 `other_accounts` 复制进每个 dict（Data Clumps）：改返回类型牵动 CLI / purge / 测试，收益低。
- `usecases/foreground.py` 与 purge 的 `_live_index_pages` / `_export_roots` 重复：两处失败语义不同（无索引分支），合并需另立变更。
- `get_recent_messages` / `search_history` 的 `build` 同一判断链（Repeated Switches）：两处字段与续页语义有差异，抽象收益小于风险。
- `legacy_degraded` 借用 `Degradation`（Refused Bequest）：影响低，改类型会动 MCP 信封契约。
- `semantic_search` 改复用 `_fit_ordered`：后者含「页尾落在同一秒中间则退回秒边界」一步，语义命中没有时间序，
  复用只能传假的 ts 序列；只共用了切取步骤（`mcp_budget.cut_first_body`）。

### 2.3 P0 / P1 状态

本轮没有发现 P0。确认的 P1 全部修复并有回归测试：

| 来源 | 问题 | 回归测试 |
|---|---|---|
| 终审 A#1 | 账号目录是指向微信容器的符号链接时，`purge --chat` 会删进容器 | `tests/test_final_review_a.py` |
| 终审 A#2 | 备份后在微信删除、重导回不来、又没有墓碑的消息，`manual import` 会把人工数据带回来 | 同上 |
| 终审 A#3 | `manual import` 把销毁之后新建的合法主张与证据当作已销毁 | 同上 |
| 终审 B#1 | `index_state` 的 `incomplete` 在手动导出补齐后仍消不掉 | `tests/test_final_review_b.py` |

各阶段（01–09）报告里的缺陷没有分级，但都按「先写红测试、再修」处理，见各阶段报告与台账。

## 3. 架构变化

**新增模块**

- `artifacts.py`：导出产物定位的单一来源，负责账号命名空间 `acct-<sha256 前 16 位>`、会话目录和总目录页（ADR-0004）。
  被 7 个模块依赖，没有反向依赖。
- `retention.py`：索引内数据分类（`CATALOG`）、各类数据的重建能力、销毁预览，以及人工数据的导出、核对和导入。
  只有 `purge` 单向依赖它。

**职责调整（ADR-0006）**

- `cli.main`（370 行）拆成三部分：`build_parser` 负责参数声明，`_check_purge_args` 负责 purge 参数组合闸，`main` 负责分发与异常翻译。
- `mcp_server._fit_ordered` 收拢检索、上下文、最近消息三处「按序保留并给游标」的预算取舍。
- `store._upsert_unexcluded` 收拢三张回填表的「排除判据与写入同事务」，原来各表各抄一份。
- `usecases._core.index_unavailable` 统一用例层异常翻译：库被锁时提示稍后重试，其余情况提示修复步骤。
  原来四处各自写死「库可能损坏」。
- 删除 `usecases.index_ready()`，改由 `index_state()` 按账号区分 6 种状态。

**删除的重复逻辑**

- 全仓「删索引当修复」的提示统一改为 `errors.INDEX_REPAIR_HINT`。原来这类提示会诱导删除不可恢复的人工数据。
- 回填排除判据和用例层异常翻译各收成一处，见上。
- `fit_axes` 改成精确最优的分区域搜索。原来依赖单调性假设的二分在全量放得下时可能少给。

**依赖关系**：运行时 import 无环（`scripts/check_import_cycles.py` 门禁）；没有新增第三方依赖。

**新增 ADR**：[0004 账号分目录产物](../adr/0004-account-scoped-artifacts.md)、[0005 同秒分页游标](../adr/0005-same-second-pagination.md)、
[0006 Phase 06 模块边界](../adr/0006-module-boundaries-phase06.md)。

**兼容性影响**：见 §6 与 [RELEASE_NOTES_0.7.0.md](../RELEASE_NOTES_0.7.0.md)。

## 4. 性能变化

**测量条件**

- 环境：Apple M3 / 16 GiB / macOS 27.3 / Python 3.12.13，两个版本的依赖版本一致。
- 机器不空闲（load average 约 3–4），毫秒级耗时有明显噪声。确定性指标更可靠：调用次数、查询次数、字节数、重模块是否加载。
- 数据：全部为合成数据。每条命令的 `HOME` / `AGENT_WECHAT_HOME` / `TMPDIR` 都指向 `mktemp` 空目录。
- 方法：基线在 `fb34cbb` 的分离工作树中运行它自带的脚本，当前版运行 HEAD 的脚本。
- token 口径：所有 token 都是 `mcp_budget.est_tokens` 的脚本估算，**不是客户端真实计费 token**。

| 指标 | 数据规模 | 样本 / 方法 | 基线 0.6.1 | 当前 0.7.0 | 变化 |
|---|---|---|---|---|---|
| 冷启动 `import agent_wechat.mcp_server` | 空数据目录 | 7 次，两版交错运行，丢弃 1 次预热，取中位数 | 345.4 ms | 351.3 ms | 持平（+1.7%，噪声内）|
| 冷启动 `import agent_wechat.cli` | 空数据目录 | 同上 | 33.8 ms | 33.7 ms | 持平 |
| 常驻内存（导入 MCP server 后的峰值 RSS） | 空数据目录 | `/usr/bin/time -l`，3 次取中位数 | 71.2 MiB | 71.5 MiB | 持平 |
| 峰值 RSS：`bench_search_dense` | 2 万行 | `--check` 1 次 | 43.9 MB | 43.9 MB | 持平 |
| 峰值 RSS：`bench_export_full` | 5,000 行 | 1 次 | 40.5 MB | 40.5 MB | 持平 |
| 峰值 RSS：`bench_media_budget` | 500 keys | 1 次 | 79.0 MB | 82.6 MB | +4.5%（`--check` 那次 +2.0%） |
| 全文检索（稠密 FTS 当前实现） | 2 万行，limit=20 | `--repeat 5`，取中位数 | 6.39 ms | 8.85 ms | 噪声内：同期旧路径参考项也 +19%，默认 repeat=3 时只差 +7%；两版结果逐条一致 |
| 会话列表（覆盖索引） | 2 万行 / 100 会话 | `--repeat 5` | 7.56 ms | 7.56 ms | 持平 |
| 增量导出（源删除回查） | 5,000 行 | `--repeat 5` | 3.20 ms / 11 次查询 | 2.61 ms / 11 次查询 | 查询次数不变，耗时在噪声内 |
| 向量空增量 | 200 条 | `--repeat 5` | 4.23 ms / vec0 整表 count 0 次 | 4.67 ms / 0 次 | 噪声内 |
| 媒体查询：预算判定序列化次数 | 500 keys | cProfile 计数 | 479 | 435（本机空闲时复测 395） | −9% ～ −18% |
| 媒体查询：单次工具调用耗时 | 500 keys | `--repeat 5`，取中位数 | 329.8 ms | 218.3 ms | −34%（两版返回形状不同，见注） |
| MCP 工具定义体积 | 15 个工具 | `tools/list` 紧凑 JSON | 11,695 B / ≈4,564 token | 11,989 B / ≈4,675 token | +2.5% / +2.4% |
| server instructions | — | 同上 | 1,461 B / ≈553 token | 1,481 B / ≈560 token | +1.3% |
| 每次连接的固定开销（工具定义加 instructions） | — | `est_tokens` | ≈5,117 | ≈5,235 | +2.3% |
| MCP 返回：`get_recent_messages`（默认参数） | 合成库 20 会话 × 1,500 条 | `scripts/mcp_bench.py` | 5,020 B / ≈1,673 token | 4,570 B / ≈1,523 token | −9.0% |
| MCP 返回：`get_recent_messages`（15 条） | 同上 | 同上 | 1,633 B | 1,489 B | −8.8% |
| MCP 返回：`search_messages` | 同上 | 同上 | 4,801 B | 4,951 B | +3.1%（新增 `matched_in` 等证据字段）|
| MCP 返回：`search_history` | 同上 | 同上 | 4,912 B | 4,912 B | 持平 |
| MCP 返回：`get_message_context` | 同上 | 同上 | 720 B | 720 B | 持平 |
| 预算算法（`fit_axes`） | 500 keys | 见媒体查询两行 | — | — | 没有函数级单独测量 |

注：

- **工具定义变大**：Phase 05 精简描述后省了 4.9%，之后为复合游标、`index_state`、`semantic_search` 字段补了说明，净增约 2.4%。
  按当前实测值报告，不沿用 Phase 05 的数字。
- **媒体查询两版做的事不等价**：0.6.1 一页尽量塞满已命中消息，其余省略；0.7.0 改为复合游标分页，`next_cursor` 续取，
  没装下的未命中键全部列出。所以只能比较「同一预算下一次调用的开销」。返回体积受临时目录路径长度影响，换一个临时目录，返回形状会略有不同。
- **`get_recent_messages`（500 条）不能直接比**：0.6.1 返回 37,719 B 且截断；0.7.0 返回 44,334 B（≈14,778 token，仍在 18,000 的预算内）且未截断。
  两版返回条数不同，原因是 0.7.0 按整份序列化判预算，并修正了分组外壳的计入方式。
- **未测**：
  - 语义检索端到端：需要本地嵌入模型，本轮禁止联网下载。
  - `ann_bench.py`：合成 50 万向量要数分钟，没有列入本轮。
  - 典型任务的真实调用次数和真实计费 token。
  - 空闲机器上的绝对耗时。

## 5. 测试结果

以下都在本机（Apple M3 / macOS 27.3 / Python 3.12.13）对报告提交前的工作树运行，数据全部是合成数据。
`core.hooksPath` 已恢复为 `security/hooks`。

| 检查 | 命令 | 结果 |
|---|---|---|
| 完整门禁 | `bash scripts/check.sh` | **退出码 0**，「✅ 门禁通过」 |
| ① import 环 | 门禁内 `scripts/check_import_cycles.py` | 48 个模块，运行时顶层边 249 条，无环；`import mcp` 只在 `mcp_server.py` |
| ② vulture | 门禁内 `scripts/check_vulture.py` | 基线 32 条，本次候选 32 条，没有基线外新增 |
| ②′ ruff（F） | 门禁内 | All checks passed |
| ②″ pyright（basic） | 门禁内 | 0 errors, 0 warnings |
| ③ pytest 全量（含 CLI 文档契约 `test_cli_doc.py`、MCP 工具契约 `test_tools_doc.py`、文档链接 `test_doc_links.py`） | 门禁内 `python -m pytest`（`-m 'not slow and not real'`） | **3874 passed, 9 deselected in 420.93s** |
| ⑥ 合成性能基准 | 门禁内 `scripts/check_bench.py`（6 个 `bench_*.py --check`） | 全部通过；`bench_media_budget` 序列化 395 次（门槛 600 未调） |
| ④ 安全扫描 | 门禁内 `security/scan.py --all` | 通过 |
| ④′ allowlist 校验 | 门禁内 `security/scan.py --verify-allowlist` | 通过 |
| ⑤ hooks 自检 | 门禁内 `security/scan.py --check-hooks` | 通过 |
| ⑦ 打包（门禁内跳过冒烟） | `scripts/check_package.py --skip-smoke` | 通过 |
| wheel / sdist 构建与隔离安装冒烟 | `.venv/bin/python scripts/check_package.py` | **退出码 0**：三处版本一致 0.7.0；`uv lock --check` 一致；wheel 48 个 `.py` 与 `src/` 逐字节一致；sdist 53 个文件；隔离 venv 只装 wheel 后 `agent-wechat --help` 退出 0；MCP 注册 15 个工具与 `docs/TOOLS.md` 一致；`agent-wechat-mcp` 干净退出；冒烟没有建出索引库 |
| 基础依赖测试（不装 `[semantic]`） | `UV_PROJECT_ENVIRONMENT=<独立目录> uv sync --frozen` 后 `python -m pytest tests -q` | **退出码 0**：确认 fastembed 未安装；3806 passed, 68 skipped（需要 `[semantic]` 的用例）, 9 deselected in 406.67s |
| `git diff --check` | `git diff --check HEAD` | 退出码 0，无空白错误 |
| `git status` | — | 提交后工作区干净（见合并记录） |

**终审 C 修复合并前**，修复代理在其工作区跑的全量测试：3873 passed, 9 deselected in 398.94s。

**未执行的检查**

| 检查 | 未执行原因 | 影响范围 | 替代验证 | 剩余风险 |
|---|---|---|---|---|
| `-m slow` | 需要真实 fastembed 模型；本轮禁止联网下载 | 真实嵌入模型下的语义检索、向量构建 | 假嵌入器覆盖同一代码路径；`bench_vector_incremental` | 模型版本差异导致的行为变化没有覆盖 |
| `-m real` | 需要本机真实微信数据 | 真实账号的解密、导出、检索 | 合成全流程 e2e 测试 `test_e2e_synthetic_flow.py` | 微信版本或格式变化没有覆盖 |
| GitHub Actions（`gate` / `base-install` / `package`） | 没有推送前不会触发 | CI 环境（macos-15 runner） | 本机按同样命令跑了完整门禁、基础依赖测试和打包检查 | runner 环境差异 |
| 真实模型评测（`scripts/mcp_agent_eval.py`） | 需要付费模型；用户决定不评测 | 私聊省略 `sender` 对 Agent 理解的影响 | 无 | 见 §8 |
| 「CLI 回退后端」单独测试 | 仓库没有单独的回退后端测试入口；回退路径（如 `contact.db` 缺失时回落）的用例都在默认 pytest 里 | — | 包含在 ③ | — |

## 6. 数据迁移与兼容性

- **是否需要迁移**：索引不需要迁移。`index.db` 的 schema 与 0.6.1 相同（`SCHEMA_VERSION` 14，`migrations.py` 本轮没有改动），
  `passphrase.json` 格式不变，不需要重新引导。
- **可能受影响的数据**：
  - 旧布局的导出产物 `media/<会话md5>/`、`media/index.html`、`moments/`：0.7.0 不读、不改、不删，`status` 和导出时会提示。
    再次导出会写到 `media/acct-<…>/`，可能多占一份磁盘。
  - 依赖旧 `truncated` 语义、`out_dir` 指向导出根的外部脚本需要适配。
  - 任务注册表 `tasks.json` 损坏时，`purge` 会拒绝执行。
- **是否需要重建索引**：不需要。
- **如何安全升级**（[INSTALL §8.2](../INSTALL.md)）：
  1. 停掉 MCP server、导出和向量构建。
  2. `git pull`，重装全局工具。
  3. **在做任何 `purge` 之前**运行 `agent-wechat manual export <文件>`，再运行 `agent-wechat manual verify <文件>`。
  4. 确认旧产物属于哪个账号后再手工迁移；归属不明时不要合并。
- **如何回退**：
  1. `git checkout fb34cbb` 后 `uv tool install --editable --reinstall <仓库>`，然后重连 MCP。
  2. 回退后，0.6.1 可直接读取 0.7.0 写过的索引，但不认识 `manual export` 生成的备份文件。
  3. 0.6.1 不会读取 `acct-*` 目录，但它的 `purge --media` / `--moments` / `--all` 仍会连同整棵树删除这些目录。

## 7. Rust V2 准备情况

本轮不开始 Rust 重写。以下结论来自本轮的合成测量与各阶段剖析。

**当前 Python 实现剩余的性能瓶颈**

- **MCP 冷启动约 350 ms**，其中 MCP SDK 导入约 296 ms，本项目模块合计约 40 ms（Phase 05 `-X importtime`）。
  这部分换语言才能消除，或者改用常驻进程。
- **预算判定靠反复整份序列化**：500 keys 的媒体查询约 400 次 `for_agent` 加紧凑 JSON，占单次调用的大头。
  算法已经精确最优，进一步优化要靠增量尺寸计算，或者换一门序列化更便宜的语言。
- **大库上的 O(N) 状态与逐行扫描**：40 万行时状态类调用约 100–350 ms；FTS 失同步时退回逐行扫描。
- **写闸门**：每次开库要做 5–8 次路径检查，占非 I/O 开销的 25%–45%。评估后不改，因为这是安全边界。
- **解密与导出**：SQLCipher 页解密和消息解析（protobuf / zstd）受 I/O 和 C 扩展约束，Python 层开销已经较小。
- **向量构建**：耗时由嵌入模型决定，与实现语言无关。

**值得未来迁移的模块**

- 读源与导出管线：`reader` 和 `export` 中的解析与批量写入。
- 检索的扫描回退路径：`search` / `retrieval`。
- 媒体定位与文件扫描：`media.py` 中与密钥无关的部分。
- 预算序列化热路径：`mcp_budget.for_agent`、`within_budget`。

**应继续复用的逻辑**

数据分类与保留策略（`retention.CATALOG`）、账号与产物命名空间（`artifacts`）、复合游标格式（ADR-0005）、
错误与提示文案（`errors`），以及 MCP 工具契约与 `docs/TOOLS.md`。新实现应当按这些规范对齐，不要重新设计。

**可作为跨语言行为契约的测试**

- 以合成数据驱动、只断言外部可见行为的测试：
  - `tests/test_e2e_synthetic_flow.py`、`test_cli_mcp_consistency.py`、`test_webui_e2e.py`
  - `test_retrieval_consistency.py`
  - `test_mcp_budget.py`、`test_mcp_budget_fit_axes.py`，含穷举参考实现对照
  - `test_media_cursor_paging.py`、`test_point_read_budget.py`、`test_mcp_recent_budget.py`
  - `test_retention.py`、`test_final_review_a.py`、`test_final_review_b.py`
  - `test_seeded_properties.py`、`test_properties.py`
  - `test_tools_doc.py`、`test_cli_doc.py`：文档与实现一致
- 这些测试目前通过 Python API 调用。跨语言复用需要先把输入夹具和期望输出抽成数据文件，作为后续工作。

**Rust POC 应采用的基准**

- **性能**：`scripts/bench_*.py` 六个合成基准沿用同一数据规模与 `--check` 门槛，外加 `scripts/mcp_bench.py` 的返回字节和延迟、
  冷启动与峰值 RSS。以本报告 §4 的 0.7.0 数据为基线，在空闲机器上重测后再比较。
- **正确性**：
  - 上列契约测试全部通过。
  - 检索结果与 Python 版逐条一致（`bench_search_dense` 已有新旧结果对照的做法）。
  - 预算裁剪结果与穷举参考一致。
  - 游标可在两种实现之间互相续读。

## 8. 剩余风险

以下是尚未验证或未解决的问题。逐条出处见台账末尾「剩余风险」一节。

**数据与账号**

- 旧布局导出产物需要手工迁移，没有自动迁移命令；INSTALL §8.2 的 `mv` 步骤没有在真实旧布局上演练过。
- `purge --media` / `--moments` / `--all` 仍按整棵树清理，跨账号，也包括旧布局。
- `manual import` 的「已销毁」判据依赖时钟：销毁之后才同步到、但发送时间早于销毁时刻的消息，其上的人工数据不会恢复。
  这是保守取舍；可以先用 `purge --chat <会话> --undo` 解除墓碑再导入。
- 人工数据备份不包含排除清单 `exclusions.db`。
- 只读检索在切号后最多 60 秒内仍使用旧账号。
- `index_state` 的 `building` / `incomplete` 只在 0 命中时提示。
- `sync_state` 为 `vector_unavailable` 且有跳过的分片时，`doctor` 报「上次同步不完整」，而 `index_state` 答 `imported`，两者口径不一致。
- 任务注册表损坏时所有 `purge` 都会拒绝执行；非销毁登记会把坏文件改名留底为 `tasks.json.unreadable`，留底在时 `purge` 继续拒绝，
  要在确认没有任务在跑后手工删除（TROUBLESHOOTING §2.7）。留底在时，不带 `task_id` 的 `get_task_status` 也会报「读不出来」。
- `purge` 一律拒绝经符号链接的账号目录，包括用户有意设置的链接。

**检索与 MCP 契约**

- `AGENT_WECHAT_DENY` 由各 MCP 入口显式传入，新增工具时漏传就会绕过。这是设计风险，建议另立变更把它收进用例参数。
- 游标不绑定 query 或 contact：换了参数再用旧游标不会报错，只会从游标位置继续读。`docs/TOOLS.md` 已写明。
- 私聊省略对方 `sender` 的改动没有经过真实模型评测。用户决定保留该改动、不做评测；如果 Agent 在私聊里认错说话人，
  回退只需删掉 `get_recent_messages` 里的一个 `if` 块及对应测试与文档。
- `semantic_search` 的返回体积没有实测，因为合成环境没有向量模型。
- `candidates_capped` 的判定仍把探测用的那一条算进去，这是基线行为。
- 分段按码点切分，可能拆开 ZWJ emoji；同一秒消息极密时，每次续页都会重取该秒。
- `fit_axes` 区域内的单调性有随机数据和穷举对照的测试验证，但没有形式证明。

**可靠性与架构**

- `export` / `cli export` / `sync` 之间没有互斥。
- 没有显式 `wal_checkpoint`。
- 终态补写只保存在本进程内存里。
- 14 处跨模块私有名引用和若干长函数仍在，见 Phase 06 报告。
- `chat_index` 渲染侧的会话目录名判断仍是 `[0-9a-f]+`，比旧布局识别侧（32 位）宽；会话目录名恒为 32 位 md5，暂无功能影响。
- `vector.py` 的 ANN 拆分、`store.connect` 搬家都需要和测试同批改，本轮没有做。

**测试与 CI**

- 旧 schema 的逐版本升级链没有测试，因为仓库里没有历史 DDL。
- `package` CI 任务没有在真实 GitHub runner 上跑过，只在本机跑了 `scripts/check_package.py`。
- `test_properties.py` 的 hypothesis 用例每次随机，失败无法回放；有两条绝对耗时断言余量较小。
- 没有运行 `-m slow` / `-m real` 测试，因为它们需要真实账号或真实数据。

**兼容性**

- 微信 4.2.1、4.1.8，Intel Mac，macOS 11–14，Python 3.13+ 都没有验证。
- Issue 模板引用的 `compatibility` 等标签需要在 GitHub 仓库里先建好。

**执行过程披露**

- Phase 07 的一次探针下载了约 95 MB 的公共嵌入模型，用来确认依赖能否加载。没有任何聊天内容外发，模型已删除。
- Phase 09 的子代理在本机运行了 `agent-wechat status`，终审 D 的子代理运行了 0.6.1 的同类命令，输出列出了本机微信账号目录名。
  两次都只读列目录，没有打开数据库，也没有写入任何文件，但违反了「不读真实数据」的约定。
  之后在 `tests/conftest.py` 里默认把微信账号目录根指向不存在的临时路径（`305bef1`）。
- 执行中途 `/tmp` 被外部清空，一次动态探针的全量输出丢失，已重跑。
