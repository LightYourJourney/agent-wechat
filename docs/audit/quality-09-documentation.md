# Phase 09：文档、安装与开源体验

- 基线：`fbc63d4`（Phase 08 已合并）；收尾前并入 `eb08936`（Phase 06，无冲突）。
- 全程合成数据与临时目录（`AGENT_WECHAT_HOME=$(mktemp -d)`、临时 `UV_TOOL_DIR`）；没有读写 `~/.agent-wechat` 或微信数据。
  **一处如实交代**：手工跑 `agent-wechat status` 时它列出了本机微信容器下的账号目录名（只读目录列举，没读任何数据库）；这些名字没有写进任何文件或提交。
- 本任务允许改 README；未改 CHANGELOG 与版本号。

## 1. 核对方法与结论

| 项 | 做法 | 结论 |
|---|---|---|
| 文档里的 CLI 示例 | 脚本截获 `argparse` 解析器，扫 README / CONTEXT / docs/*.md / skills / 模板里所有 `agent-wechat <子命令> --参数`，逐个对照 | 子命令与参数名**全部有效**（脚本自测过能报出假参数） |
| MCP 工具 / 参数 | `test_tools_doc.py`（已有门禁）+ 对照 `mcp_server.py` 签名核 README 示例 | 15 个工具，示例参数名一致 |
| 相对链接与锚点 | 脚本检查所有 md | 无断链（3 处 `…` 是原有的省略号文本，不是链接） |
| 安装行为 | 在**临时** `UV_TOOL_DIR` 实测 `uv tool install --editable`、重复安装、`--reinstall`、`[semantic]` 原地更新、`uninstall` | 见 §2 |
| 升级 / 迁移影响 | `git diff fb34cbb..HEAD` 对 `migrations.py` / `store.py` / `vector.py` / `exclusions.py` | **schema 未变**（main 14 / vector 4 / exclusions 1），无需重建索引 |
| `manual export/verify/import`、`purge --index` 预览 | 合成数据目录实跑 | 与文档一致 |
| pip 是否能装 | `curl pypi.org/pypi/agent-wechat/json` → 404 | **项目未发布到 PyPI** |

## 2. 发现与处理

**代码（仅提示文案，1 处缺陷）**
- `vector.SEMANTIC_HINT` 与 ANN 缺 usearch 提示建议 `pip install 'agent-wechat[semantic]'`——装不到；且只给项目目录的 `uv sync --extra semantic`。
  实测 `uv sync` 与 `uv tool install` 是**两套独立环境**（全局环境 `vector.installed=false`，`uv tool install --editable ".[semantic]"` 原地更新后为 `true`）。
  已改为两个环境各自的装法；新增 `test_the_semantic_hint_covers_both_environments_and_names_no_unpublished_package`，旧断言 `test_usearch_missing_notes_only_above_the_threshold`（钉的是 pip 文案）按新契约改写。
- 其它只写 `uv sync` 的提示（`sync.diagnose`、`store`、`usecases/memory`）在项目目录场景下准确，**未改**，文档（INSTALL §2.2）说明了全局环境的对应做法。

**实测得到的、文档此前没有的事实**
- 全局工具环境**不读 `uv.lock`**（实测 zstandard 解析为 0.26.0，锁文件是 0.25.0）；项目 `.venv` 严格按锁。
- `uv tool install --editable` 引用仓库源码目录：挪走 / 删除仓库后全局命令失效；改代码即时生效，只有依赖变了才需 `--reinstall`。
- `uv tool uninstall` 只删两个可执行文件，不碰数据目录。
- 解释器须支持 SQLite 扩展加载（CI 为此钉 uv 托管 CPython）。

**文档**
- INSTALL：新增 §2.2 四环境对照与自检命令、§4.1 兼容性矩阵、§6 MCP `command` 对照、§8 升级（通用步骤 + 降级 + 0.6.x→本轮）、§9 卸载、§10 数据位置 / 清理档位 / 备份恢复；§1「macOS 11+」改为未验证。
- README：按 定位 → 核心功能 → 支持平台 → 数据与隐私边界 → 快速开始 → Agent 示例 → 常用命令 → 文档导航 → 贡献与许可证 重排；
  模块逐个说明与目录树**移到** CONTRIBUTING §0（ARCHITECTURE §2 本就有模块详表）；贴纸 / 朋友圈等长单元格压缩为一行并指向 USAGE / FAQ / SECURITY（内容都仍在原文档）。
- CONTRIBUTING：新增 §0（欢迎什么 / 不接受外部 PR、读代码顺序、顶层目录、五分钟上手）。
- TROUBLESHOOTING：新增 §0 脱敏诊断（`redact` 过滤已在样例输出上实测；列出过滤不到的地方：`读取范围:` 回显展示名等）；§4、§5.3、§8、§9 补环境提示。
- FAQ：Q3 指向矩阵，新增 Q18–Q20；CONTEXT：更正账号名形态（issue #1：`<微信号>_<hex4>`），补「账号目录」「索引状态」词条。
- 社区：`.github/ISSUE_TEMPLATE/{bug_report,feature_request,compatibility}.yml` + `config.yml`（关闭空白 issue，指向私密漏洞报告 / 故障排查 / FAQ）、`PULL_REQUEST_TEMPLATE.md`（首段写明不接受外部 PR，其后是维护者自查清单，与 CONTRIBUTING 一致）；`.github/SECURITY.md` 指向脱敏说明。YAML 已用 PyYAML 解析验证。
- **历史性能数据标注**：USAGE / FAQ / TOOLS / MCP_EFFICIENCY 的「本机实测」数字标注版本、日期与环境。可核实的环境是 Apple M3 8 核 / 16 GB / APFS（audit/phase-00、phase-03）；
  「84 万条 1.5–2 分钟」实为 0.1.0（2026-09-10）数字，并并列更新的 Phase 03 数字（56 s，高负载下）。**没有改写任何历史结论**；MCP_EFFICIENCY §1–§8 无日期、各节未逐一核对机型，文档里如实写明。

**ARCHITECTURE 只改了两处明显过时的事实**（未动结构）：§3.8 朋友圈产物路径缺账号目录；§2 模块表补 `artifacts.py` 一行。

## 3. 0.6.x → 本轮的升级结论（来自代码核实，不是推测）

- **不需要重建索引 / 重导 / `vector-build --rebuild`**：`migrations.py` 在 `fb34cbb..HEAD` 无改动，三个 scope 版本不变。
- **需要手工归位的只有导出产物**（ADR-0004）：旧 `media/<md5>/`、`media/index.html`、`moments/index.html|media` 新版不读不改不删，在新版里「看不见」；INSTALL §8.2 给出账号目录的计算方法与 `mv` 步骤，并警告多账号共有的旧目录不要猜归属。
- `purge --chat` 默认只清一个账号（旧：全账号），脚本依赖旧行为要加 `--all-accounts`；`out_dir` 现为账号目录；`search_messages` 的 `truncated` / `snippet_clipped` / `window_exhausted` 语义、`next_cursor`、私聊省略 `sender` 已列表说明。
- 建议升级前 `manual export` 备份人工记录（可选，便宜）。

## 4. Issue #1（只读查看，未评论、未回复、未关闭）

- 状态 OPEN；标题「无法确定当前登录账号，请先登录微信」；反馈者环境：微信 **4.1.8**、macOS **26.5.1**，现象 `本机账号: （无）`。
  作者已回复两条（e43b1f5 修复、81be2f8 追加诊断），**反馈者之后没有回应**。
- 根因：账号目录识别只认 `wxid_` 开头；自定义微信号的目录形如 `zhangsan_1a2b`。
- 代码：`private.ACCOUNT_RE = ^[A-Za-z][A-Za-z0-9_-]*_[0-9a-f]{4}$` + `account_dirs` 另要求 `db_storage/`；`account.AccountStatus` 带 `data_dir_exists` / `unrecognized`；
  `cli.cmd_status` 在无账号时打印「微信数据目录…（未识别的子目录只给形状）」；MCP `get_account_status` 有 `data_dir` 诊断；e43b1f5 与 efa1881（自定义微信号联系人指名与片段遮盖）都在 **0.6.1**（`fb34cbb`）里。
- 回归测试：`tests/test_private.py`（自定义微信号目录，docstring 标 issue #1）、`tests/test_account.py`（lsof 识别）、`tests/test_cli.py`（`status` 的「未识别」输出）、`tests/test_usecases.py`（MCP 的 data_dir 诊断），均在全量里通过。
- **现状判断**：识别问题已修且有回归；4.1.8 能否 bootstrap / 解密 / 导出**没有任何反馈**，兼容性矩阵里如实标「仅一份用户报告，未验证」。

## 5. 兼容性矩阵的依据（INSTALL §4.1）

只写有依据的：微信 4.1.13.63（作者真机）；4.1.8（Issue #1，仅账号识别）；其它 4.1.x / 4.2+ 未验证；Apple Silicon（真机 M3 + CI `macos-15` arm64）；
Intel、macOS 11–14 未验证；Python 只有 3.12 经 CI；3.13+ 未验证；解密两个后端 + base-install / semantic 均有 CI。

## 6. 未解决 / 风险（交主代理）

1. **本机审查环境的微信是 4.2.1**（`defaults read … CFBundleShortVersionString`，只读 Info.plist）——与「真机验证 4.1.13.63」不同；
   文档把 4.2.x 标为未验证，没有声称兼容。若作者要支持 4.2，需另做验证。
2. `compatibility` / `enhancement` / `bug` 标签：issue 表单引用了它们，仓库里若没有 `compatibility` 标签 GitHub 会忽略该项（需要在仓库设置里建，我没有动远程）。
3. CHANGELOG 的「未发布」没有本轮（01–09）条目——按约定我没改，需 Phase 10 补；README 页脚仍写 `0.6.1`，并指向 INSTALL §8.2。
4. TROUBLESHOOTING §0 的 `redact` 是启发式过滤，**不是保证**（文档已写明要逐行通读）；自定义微信号出现在非账号目录形态的行里不会被换掉。
5. MCP_EFFICIENCY §1–§8 没有逐节的机型 / 客户端版本记录，只能声明「历史、以最新节为准」。
6. INSTALL §8.2 的 `mv` 步骤我没有对真实旧布局目录演练（不碰真实数据），账号目录名的计算用 `artifacts.account_namespace` 验证过（合成账号名）。
7. 提交钩子 / `check.sh --fast` 与密钥扫描通过；标签、GitHub 渲染效果（issue 表单）未在线上验证。

## 7. 验证

- 修改后全量：`.venv/bin/python -m pytest tests -q`（合并 `eb08936` 之后）——结果见回报。首轮（合并前、`-x`）曾在 `test_semantic_search_ann.py::test_usearch_missing_notes_only_above_the_threshold` 红（该用例钉旧 pip 文案，已按新契约改写）。
- `ruff check --select F src spike`：All checks passed；`pyright`：0 errors；`scripts/check_import_cycles.py`：运行时无环。
