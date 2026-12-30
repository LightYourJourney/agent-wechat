# agent-wechat（WeChat History MCP）

> 一个运行在 macOS 上的 **本地 MCP 服务器 + 命令行**：读取**本机已登录的微信**的聊天记录，供
> Claude Code / Codex 等 Agent 调用——按联系人读取近期记录生成回复建议、全量导出到本地检索库做关键词 /
> 语义检索与分析、把朋友圈与会话导成可离线阅读的 HTML / Markdown。

**仅限本人在本机已登录的微信账号。** 本地索引与导出文件含聊天明文；接入 MCP 后，返回的消息会进入 Agent 会话，
使用云端模型时可能离开本机（见下文「数据与隐私边界」）。

解密自己的聊天数据库涉及合规争议——同类开源项目 chatlog 于 2025-10 被微信官方函件后删库。本仓库公开仅供阅读与审计，
**不构成对合规性的背书**，使用风险自负（可能违反《微信软件许可及服务协议》，包括账号受限）；不得用于获取他人数据。
详见 [SECURITY.md](docs/SECURITY.md) §5。

## 适用场景

- **回复建议**：把「帮我回复 XXX」交给 Agent，它读近期上下文后给出候选回复，替代手动截图聊天记录。
- **历史检索**：「我和 XXX 聊过 XX 吗」——本地全文检索；记不清原话时用语义检索。
- **分析与蒸馏**：全量导出为结构化数据，供本地分析对话风格、构建个人知识库。
- **留档**：把某个会话或朋友圈导成单文件 HTML / Markdown，搬走也能读。

## 核心功能

| 功能 | 说明 | 详情 |
|---|---|---|
| 登录态与多账号 | 检测微信是否运行 / 登录并识别当前账号（`pgrep` + `lsof`，无侵入）；账号数据、密钥缓存与导出产物都按账号隔离 | [FAQ](docs/FAQ.md) Q4 |
| 近期记录 | 按联系人实时解密读取最近 N 条（秒级），私聊 / 群聊都支持 | [USAGE](docs/USAGE.md) §1 |
| 全量导出 | 流式落库、幂等去重、断点续传、增量同步（含历史回看）；微信里已删的消息在索引里保留并标注 | [USAGE](docs/USAGE.md) §3 |
| 关键词检索 | SQLite FTS5 trigram（≥3 字）+ 短词索引（1–2 字），按联系人 / 时间窗过滤，命中带上下文 | [USAGE](docs/USAGE.md) §2 |
| 语义检索（可选） | 本地嵌入（fastembed + bge-small-zh-v1.5，聊天内容零外发）+ sqlite-vec；`hybrid` 模式融合关键词与语义 | [USAGE](docs/USAGE.md) §4 |
| 媒体导出与关联 | 图片（dat 解密）/ 语音（SILK→WAV）/ 视频；按消息回答「有没有媒体、在不在本机」（`none` / `exported` / `exportable` / `gone`）；贴纸可读标识，贴纸本体需显式联网开关 | [USAGE](docs/USAGE.md) §7 |
| 朋友圈导出 | 本账号可见的动态 / 评论 / 点赞 → 单文件 HTML 时间线；**只覆盖微信本地缓存窗口，不是完整历史**；默认零网络 | [USAGE](docs/USAGE.md) §6 |
| 会话时间线导出 | HTML / Markdown 双格式；appmsg（引用 / 链接 / 文件 / 转账）与合并转发结构化渲染 | [USAGE](docs/USAGE.md) §7 |
| 本地 OCR/ASR 与事实记忆 | 只用本机引擎识别已导出媒体；事实记忆可核查（候选 / 确认 / 撤回 / 争议） | [USAGE](docs/USAGE.md) §12 |
| 数据销毁与人工数据备份 | `purge` 按范围清理（默认 dry-run，预览列出会丢什么）；`manual export / import` 备份不可重建的人工记录 | [INSTALL](docs/INSTALL.md) §10 |
| Agent 集成 | MCP Server（15 个工具）+ Claude Code Skill（`wechat-reply`）+ 同源 CLI；可选的本地只读工作台（`agent-wechat ui`，默认关闭，仅 loopback） | [TOOLS](docs/TOOLS.md) |

> 规模与耗时参考（作者本机、特定版本）见 [USAGE](docs/USAGE.md) §3 与 [INSTALL](docs/INSTALL.md) §10.1，均标注了版本与测量环境；
> 它们是历史测量，不是承诺。

## 支持的平台与版本

| 项 | 状态 |
|---|---|
| macOS · Apple Silicon | ✅ 真机验证（Apple M3）；CI 在 `macos-15`（arm64）跑合成数据测试 |
| macOS · Intel / 具体 macOS 版本 | **未验证**（此前写的「macOS 11+」没有测试依据） |
| 微信 macOS **4.1.13.63** | ✅ 真机验证（2026-09） |
| 微信 4.1.8 | ⚠️ 仅有一份用户报告（Issue #1，账号识别问题已修复），后续步骤未验证 |
| 微信其他 4.1.x、4.2.x 及更新 | **未验证**，不要假设兼容 |
| 微信 4.0.x / 3.x / Windows / Linux | ❌ 不支持 |
| Python | ≥ 3.12，**只有 3.12 经 CI 测试**；3.13+ 未验证 |

完整矩阵与依据：[INSTALL.md §4.1](docs/INSTALL.md)。

## 数据与隐私边界

**数据放在哪**：默认全部在 `~/.agent-wechat/`（目录 0700，`AGENT_WECHAT_HOME` 可改）；微信容器**只读**，从不写入。

| 内容 | 位置 | 敏感度 |
|---|---|---|
| 数据库密钥（passphrase 缓存） | `passphrase.json`（0600） | 极高 |
| 聊天索引（**消息明文**、向量、人工记录） | `index.db`、`vector_ann/` | 极高 |
| 导出的媒体 / 会话 HTML·MD / 朋友圈 | `media/<账号目录>/…`、`moments/<账号目录>/…`（按账号分目录） | 极高 |
| 临时文件（库快照；语音转码时短暂有明文，用后即焚） | `tmp/` | 极高 |
| 排除清单、任务进度（会话标识与计数，不含正文） | `exclusions.db`、`tasks.json` | 中 |
| 向量模型缓存 | `models/` | 低 |
| 你用 `--out DIR` 指定的导出位置 | **数据目录之外**，`purge` 与 Time Machine 排除都管不到，用后自己删 | 极高 |

**什么会离开本机**：

1. **MCP 返回的消息会进入 Agent 会话。** 本工具自己不上传任何东西（MCP 走 stdio），但你用云端模型时，客户端可能把工具结果发往云端——
   这是最大的出口，也无法撤回。不想让某会话被读到：`AGENT_WECHAT_DENY`；不想让某类内容离开本机：不要调用会返回它的工具。
2. **三条按需发起的入站下载**（不上传任何聊天内容，默认关闭）：首次构建向量索引时下载约 95 MB 模型；`moments export --with-media` 下载
   朋友圈媒体（图片 / 视频走 HTTPS，**评论表情是明文 HTTP**）；`media export --with-cdn` 取贴纸本体（**明文 HTTP**）。后两条只连微信 CDN
   白名单，明文的那两种 URL 带 `filekey`。嵌入运行时 onnxruntime 自带的遥测 0.8.0 起关掉（之前没有关）。详见 [SECURITY.md](docs/SECURITY.md) §1。
3. **特权只出现一次**：`bootstrap`（lldb 读一次 passphrase，需 sudo 与微信重签名）；之后 MCP、导出、检索全部普通用户权限。

**清理有几档**（都默认只预览，加 `--yes` 才删）：`purge --chat <会话>`（只清**一个账号**里该会话的副本，跨账号要 `--all-accounts`）·
`--media` / `--moments`（导出产物）· `--parts` / `--extras`（可重建的载荷表）· `--keys`（密钥缓存）· `--index`（**销毁**索引，
会连人工记录一并永久删除）· `--all`（整个数据目录）。**销毁前先 `agent-wechat manual export <文件>` 备份人工记录。**
各档删什么、能否找回、怎么备份与恢复：[INSTALL.md §10](docs/INSTALL.md)。

## 快速开始

前置条件（macOS + 微信 4.1.x，完整说明见 [INSTALL.md](docs/INSTALL.md)）：[uv](https://docs.astral.sh/uv/)、Xcode Command Line Tools（lldb）。
zsh 默认把命令后面的 `# 说明` 也当参数：整段粘贴前先跑一次 `setopt interactivecomments`，或只抄 `#` 之前的部分。

```bash
# 1. 安装——两条命令装的是两套独立的环境（INSTALL.md §2.2）
git clone https://github.com/LightYourJourney/agent-wechat.git ~/agent-wechat && cd ~/agent-wechat
uv sync                                                    # 项目虚拟环境（.mcp.json 模板用它）
uv tool install --python 3.12 --editable ~/agent-wechat    # 全局命令 ~/.local/bin/agent-wechat（bootstrap 必需）

# 2. 一次性引导（仅首次 / 微信升级后；需 sudo，期间要在微信里重新登录一次）
killall WeChat
sudo codesign --force --deep --sign - /Applications/WeChat.app
open /Applications/WeChat.app        # 然后在微信中登录
sudo PYTHONDONTWRITEBYTECODE=1 ~/.local/bin/agent-wechat bootstrap   # 别用 sudo uv run（会建出 root 属主的 .venv）
#    启动后 5 分钟内：微信内 退出登录 → 重新登录，触发密钥捕获

# 3. 验证
agent-wechat status --verify-keys     # 期望：每个已引导账号 缓存✓ HMAC N/N
agent-wechat recent filehelper -n 5   # 实时读取

# 4. 导出并检索
agent-wechat export                   # 全量导出（首次分钟级；之后增量秒级）
agent-wechat search "关键词"
```

> 全局命令不在 `PATH` 里时：`uv tool update-shell`，或在仓库里改用 `uv run agent-wechat …`。
> 本文与 [USAGE.md](docs/USAGE.md) 的命令都省略了前缀。

**可选：语义检索**（组件约 130 MB；首次建索引再下载约 95 MB 本地模型，之后离线）。依赖要装进**你实际运行的那个环境**：

```bash
uv sync --extra semantic                                            # 项目虚拟环境
uv tool install --python 3.12 --editable "$HOME/agent-wechat[semantic]"   # 全局工具环境（原地更新）
agent-wechat vector-build && agent-wechat semantic "上次说的那个爬山的安排"
```

## 接入 Agent 与使用示例

MCP 配置（Claude Code 项目级模板 [`.mcp.json.example`](.mcp.json.example)，Codex 模板 [`.codex/config.toml.example`](.codex/config.toml.example)）：

```bash
cp .mcp.json.example .mcp.json      # 再把里面的 /Users/you 换成你的实际路径
```

`command` 指向哪个环境，MCP 就跑在哪个环境（项目 `.venv`、`uv run`、全局工具三种写法对照见 [INSTALL.md §6](docs/INSTALL.md)）。
可选 Skill：把 `skills/wechat-reply` 复制到 `~/.claude/skills/`。

对 Agent 这样说，它会这样调工具（名字可直接用，重名时返回候选让你确认，不会猜；工具参数全表见 [TOOLS.md](docs/TOOLS.md)）：

| 你说 | Agent 调用 |
|---|---|
| 「帮我回复小李」 | `get_recent_messages(contact="小李", limit=15)` → 给出 2–3 条候选回复；不够再用 `before_ts=next_before_ts` 往前翻 |
| 「我和小李聊过周末爬山吗」 | `search_history(query="周末爬山", contact="小李")`（精确关键词）；记不清原话用 `semantic_search(query="上次说的爬山的安排")` |
| 「把这条消息前后的对话给我」 | 命中里的 `msg_key` → `get_message_context(contact, msg_key=…)` |
| 「导出全部聊天记录」 | `export_full_history()`（长任务）→ 用 `get_task_status(task_id, wait=…)` 查进度 |
| 「把和小李的聊天导成 HTML」 | `export_chat(contact="小李")`；媒体用 `export_chat_media`，朋友圈用 `export_moments` |

返回里的 `truncated: true` 表示**没取全**，按 `next_before_ts` / `next_offset` / `next_cursor` 续取，不要当作已取全。

## 常用命令

```bash
agent-wechat status [--verify-keys]          # 登录态 / 账号 / 密钥缓存
agent-wechat doctor                          # 只读健康诊断（JSON；先看 problems）
agent-wechat contacts "小李"                  # 把口述名字解析成 username
agent-wechat recent <联系人> -n 30            # 实时读最近 N 条（1–500）
agent-wechat export [--contact X] [--full]   # 导出（增量 / 单会话 / 忽略水位线全量重扫）
agent-wechat search "关键词" [--contact X]    # 关键词检索；语义检索：semantic / vector-build
agent-wechat sync [--json]                   # 一次完整同步（导出 + 回看 + 向量脏队列），可配 launchd（schedule）
agent-wechat media export --chat X           # 媒体导出；media locate 按消息查媒体归属
agent-wechat chat export --chat X            # 会话时间线（HTML / Markdown）；moments export 导出朋友圈
agent-wechat manual export <文件>             # 备份人工记录（事实记忆 / 编辑过的 OCR·ASR / 墓碑）
agent-wechat purge --chat X [--yes]          # 销毁某会话的本地副本（默认只预览）
agent-wechat ui --port 8765                  # 本地只读工作台（默认关闭）
```

全部子命令与参数：`agent-wechat --help`、[USAGE.md](docs/USAGE.md)。

## 文档导航

| 我想… | 看 |
|---|---|
| 装好并跑通；选对安装方式；升级 / 卸载 / 备份 / 恢复；兼容性矩阵 | [INSTALL.md](docs/INSTALL.md) |
| 按场景用（回复建议、检索、导出、朋友圈、媒体、purge、manual、同步） | [USAGE.md](docs/USAGE.md) |
| 查某个 MCP 工具的参数、返回、错误 | [TOOLS.md](docs/TOOLS.md) |
| 出问题了；要提 issue（怎么脱敏） | [TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)（§0 脱敏诊断）· [FAQ.md](docs/FAQ.md) |
| 数据去向、密钥、合规风险、出口清单 | [SECURITY.md](docs/SECURITY.md) |
| 表结构、存储位置、去重与增量、数据分类与重建能力 | [DATA_MODEL.md](docs/DATA_MODEL.md) |
| 模块划分、数据流、设计取舍 | [ARCHITECTURE.md](docs/ARCHITECTURE.md) · [docs/adr/](docs/adr/)（决策记录）· [CONTEXT.md](CONTEXT.md)（领域词表） |
| MCP 的上下文占用与延迟（含历史测量与方法） | [MCP_EFFICIENCY.md](docs/MCP_EFFICIENCY.md) |
| 微信库结构实测记录 | [schema-4.1.13.md](docs/schema-4.1.13.md) |
| 审计与验收报告、版本记录 | [docs/audit/](docs/audit/) · [CHANGELOG.md](docs/CHANGELOG.md) · `docs/RELEASE_NOTES_*.md` |

## 贡献与许可证

- **Issue 欢迎**：bug 报告、功能建议、兼容性报告（模板在 `.github/ISSUE_TEMPLATE/`；附材料前先按
  [TROUBLESHOOTING §0](docs/TROUBLESHOOTING.md) 脱敏）。安全问题走 GitHub 私密漏洞报告（[.github/SECURITY.md](.github/SECURITY.md)）。
- **不接受外部 Pull Request**：这是作者的自用工具，流程按单人开发设计（理由与本地协作者的上手指南见 [CONTRIBUTING.md](docs/CONTRIBUTING.md)）。
- 本项目以 **GNU General Public License v3.0** 发布，全文见 [LICENSE](LICENSE)（`pilk`——SILK 语音解码——本身是 GPL-3.0，与本项目许可证兼容）。
  Copyright (C) 2026 Yanjin Li

> **免责声明**：本项目通过读取本机微信进程内存（仅一次、断点瞬间）获取本人账号的数据库密钥，并解密本人设备上的聊天数据库。
> 此行为可能违反《微信软件许可及服务协议》，且"规避技术保护措施"的法律定性存在争议。使用本项目的一切后果由使用者自行承担，
> 包括但不限于账号受限。开发者不对任何人因使用本项目而遭受的损失负责。请勿用于读取他人账号数据或任何商业用途。

版本：`0.8.0`（`pyproject.toml`，发布说明见 [RELEASE_NOTES_0.8.0.md](docs/RELEASE_NOTES_0.8.0.md)）。从 0.7.x 升级见 [INSTALL.md §8.3](docs/INSTALL.md)（升级后要查一次索引）；
从 0.6.x 升级先看同一份的 §8.2（导出产物布局、`purge --chat` 范围、人工数据备份等）。
