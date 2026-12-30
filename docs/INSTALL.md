# INSTALL — 安装与配置指南

> 本文档说明环境要求、依赖安装（**项目虚拟环境 / 全局工具环境 / MCP 运行环境 / 可选语义检索依赖**
> 各是什么、怎么区分）、macOS 权限配置、微信版本与兼容性矩阵、接入 Claude Code / Codex 的 MCP 配置，
> 以及**升级、卸载、数据保留与恢复**。故障排查见 [TROUBLESHOOTING.md](TROUBLESHOOTING.md)。
>
> 目录：[1 环境要求](#1-环境要求) · [2 安装步骤](#2-安装步骤)（[2.1 全局命令](#21-全局命令bootstrap-必需)、[2.2 环境对照](#22-四个环境别混) ）·
> [3 macOS 权限](#3-macos-权限配置) · [4 微信版本与兼容性矩阵](#4-微信版本适配与兼容性矩阵) · [5 一次性引导](#5-一次性引导bootstrap) ·
> [6 MCP 配置](#6-mcp-配置) · [7 验证清单](#7-安装验证清单) · [8 升级](#8-升级) · [9 卸载](#9-卸载) · [10 数据位置、保留、备份与恢复](#10-数据位置保留备份与恢复)

## 1. 环境要求

| 项 | 要求 | 说明 |
|---|---|---|
| 操作系统 | macOS（Apple Silicon 实测） | **最低支持版本与 Intel 未验证**：此前文档写的「macOS 11+」没有测试依据；实际验证过什么见 §4.1 兼容性矩阵 |
| 微信 | **macOS 4.1.x**（实测版本 4.1.13.63） | 4.1+ 是硬性要求：该版本起密钥只以 passphrase 形式存在内存中，本项目按此路线实现。**其他 4.x 小版本路径/结构可能不同，需自行验证**（见 §4） |
| Python | ≥ 3.12（经 `uv` 自动管理）；CI 测 3.12 与 3.14 | 无需手动装 Python。解释器必须支持 SQLite 扩展加载（`sqlite-vec` 要用）：uv 管理的 CPython 满足，macOS 自带的 Python 不满足（CI 为此钉 `UV_PYTHON_PREFERENCE=only-managed`）。各版的验证情况见 §4.1 |
| uv | 较新版本（本轮文档核对用 0.13.12） | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| sqlcipher CLI | 4.x（`brew install sqlcipher`）——**可选** | 日常读取走进程内 SQLCipher（`sqlcipher3-wheels`，随 `uv sync` 安装，无需 brew）。只有 `decrypt --out`（导出整库明文）、`AGENT_WECHAT_DECRYPT=cli` 回退，以及 Python ≥ 3.15（该依赖尚无 wheel，自动回退）时才需要它；开发者跑测试也需要 |
| Xcode Command Line Tools | 提供 lldb | `xcode-select --install` |
| FileVault | **建议开启** | 本地索引库为明文，依赖全盘加密保护；代码不校验也不阻断，建议用 `fdesetup status` 确认（见 SECURITY.md） |

> 💡 检查环境：`csrutil status`（SIP 保持 enabled 即可，**不需要关闭 SIP**）；
> `fdesetup status`（FileVault）；`agent-wechat doctor`（含当前解密后端）。

## 2. 安装步骤

> zsh 默认把命令后面的 `# 说明` 也当参数：整段粘贴前先跑一次 `setopt interactivecomments`，或只抄 `#` 之前的部分（下文的命令块都这样）。

```bash
# 1) 获取代码（认准官方仓库，勿用来路不明的副本）
git clone https://github.com/LightYourJourney/agent-wechat.git ~/agent-wechat
cd ~/agent-wechat

# 2) 安装依赖（自动创建 .venv）
uv sync                      # 基础：读取 / 导出 / 关键词检索 / 媒体 / MCP
uv sync --extra semantic     # 另要语义检索（向量索引）时用这一条代替上一条

# 3) 验证 CLI 可用
uv run agent-wechat status
```

基础安装包含 `mcp`、`zstandard`、`sqlite-vec`、`cryptography` 和 `pilk`。
Python 3.12–3.14 还会安装 `sqlcipher3-wheels`，Python 3.15 及以上需要另装 sqlcipher CLI（见 §1）。

**语义检索是可选安装项 `[semantic]`**（`fastembed` 与近似索引用的 `usearch`，连同 onnxruntime / numpy 等约 130 MB；首次建索引再下载约 95 MB 模型）：不装时关键词检索照常，`semantic` 与 `hybrid` 的语义一路明确降级，`doctor` 的 `vector.installed` 会显示 `false`。注意 `uv sync` 是**精确同步**：装过 `[semantic]` 后再跑一次不带 `--extra semantic` 的 `uv sync` 会把它卸掉（`uv run` 不会）。语音为按需能力：缺 `pilk` 只降级。

> **`uv.lock` 里的下载源是清华镜像**（`pypi.tuna.tsinghua.edu.cn`）：它由作者本机的
> uv 配置生成，锁定文件因此记录了镜像 URL。**当你在中国大陆之外、或该镜像不可达**时，
> 可在本地副本显式改用 PyPI。
>
> ```bash
> uv sync --default-index https://pypi.org/simple
> ```
>
> 切换源可能改写 `uv.lock` 中的来源和解析结果，提交前请核对差异。需要按仓库原锁文件安装时使用
> `uv sync --frozen`，并确保能访问锁定的镜像或已有完整缓存。

### 2.1 全局命令（bootstrap 必需）

默认情况下 `agent-wechat` 只存在于项目 `.venv/bin/`，需经 `uv run` 前缀调用（见
[USAGE.md](USAGE.md) §0）。一次性引导（§5）用的就是这里装出的全局命令；它也让你在**任何目录**裸敲 `agent-wechat`：

```bash
uv tool install --python 3.12 --editable ~/agent-wechat   # 要语义检索：--editable "$HOME/agent-wechat[semantic]"
# 生成 ~/.local/bin/agent-wechat 与 agent-wechat-mcp；--editable 让「改代码 / git pull」即时生效
```

`~/.local/bin` 要在你的 `PATH` 里（`uv tool update-shell` 可帮你加；**sudo 的 PATH 里没有它**，所以 bootstrap 写全路径）。

> ⚠️ sudo 场景（bootstrap）写全路径：`sudo PYTHONDONTWRITEBYTECODE=1 ~/.local/bin/agent-wechat bootstrap`
> （`~/.local/bin` 不在 sudo 的 PATH 中；`PYTHONDONTWRITEBYTECODE=1` 防止 root 在仓库 `src/` 与工具环境里
> 留下 root 属主的 `__pycache__`）。不要用 `sudo uv run`：uv 会以 root 在仓库里
> 建 `.venv`，之后普通用户的 `uv run` / `uv sync` 写不进去（清理：`sudo rm -rf <仓库>/.venv`）。卸载见 §9。

### 2.2 四个环境，别混

`uv sync` 与 `uv tool install` 装的是**两套互相独立的 Python 环境**，各有各的依赖（含语义检索组件）；MCP 客户端
启动的又是配置里写的那一个命令。装了这边、调用那边，是「明明装了却报未安装语义检索组件」最常见的原因。

| | 装法 | 环境在哪 | 入口 | 依赖版本 | 语义检索（`[semantic]`）怎么装 |
|---|---|---|---|---|---|
| **项目虚拟环境** | `uv sync`（在仓库里） | `<仓库>/.venv` | `uv run agent-wechat …`，或直调 `<仓库>/.venv/bin/agent-wechat[-mcp]` | **严格按 `uv.lock`** | `uv sync --extra semantic`（注意 `uv sync` 是精确同步：之后再跑不带 `--extra` 的 `uv sync` 会把它卸掉；`uv run` 不会） |
| **全局工具环境** | `uv tool install --editable <仓库>` | `uv tool dir`（默认 `~/.local/share/uv/tools/agent-wechat`） | `~/.local/bin/agent-wechat`、`~/.local/bin/agent-wechat-mcp` | **不读 `uv.lock`**，按 `pyproject.toml` 的范围在安装时解析（核对时实测同一依赖比锁文件新一个小版本）；`--reinstall` 重新解析 | 重跑 `uv tool install --editable "<仓库>[semantic]"`（原地更新，不用先卸载） |
| **MCP 实际运行环境** | 不装东西，取决于 MCP 配置里的 `command`（§6） | 配置写 `.venv/bin/agent-wechat-mcp` 或 `uv … run agent-wechat-mcp` → 项目虚拟环境；写 `~/.local/bin/agent-wechat-mcp` → 全局工具环境 | 由 Claude Code / Codex 拉起，常驻 | 同上 | 装在**它用的那个环境**里，装完要**重启 MCP 客户端**（常驻进程不会热更新） |
| **semantic 可选依赖** | 见上两行 | 随所在环境 | — | `fastembed`、`usearch`（约 130 MB）；首次建索引再下载约 95 MB 模型到 `~/.agent-wechat/models` | 不装：关键词检索照常，`semantic` / `hybrid` 的语义一路明确降级 |

两个环境**共用同一个数据目录**（`~/.agent-wechat`，或 `AGENT_WECHAT_HOME`）——索引库、密钥缓存与导出产物不分环境，
所以「CLI 用全局命令、MCP 用项目 venv」可以同时存在，只是依赖要各装一份。

**怎么知道自己在用哪一个**：

```bash
command -v agent-wechat                  # 裸敲命令走的是哪个：…/.local/bin/agent-wechat = 全局工具环境
uv run which agent-wechat                # 在仓库里：<仓库>/.venv/bin/agent-wechat = 项目虚拟环境
agent-wechat doctor | grep -A8 '"vector"'  # "installed": true/false —— 这个环境里有没有 fastembed
```

MCP 那边看客户端配置里的 `command`（Claude Code：`claude mcp list` 或 `.mcp.json`；Codex：`~/.codex/config.toml`）。
`agent-wechat doctor` 的 `vector.installed` 与 `decrypt.backend` 只反映**当前这条命令所在环境**；MCP 里等价的信号是
`semantic_search` / `build_vector_index` 的报错与 `degraded`。

> 全局命令是 `--editable`：它引用的是**仓库目录里的源码**。把仓库挪走或删掉，`~/.local/bin/agent-wechat` 就失效
> （报找不到模块），重装即可；改代码 / `git pull` 则立即生效，只有**依赖**变了才需要重新安装（§8）。

## 3. macOS 权限配置

本项目**不需要**辅助功能（Accessibility）权限，**不需要**关闭 SIP。涉及的权限只有两项：

### 3.1 一次性 sudo（bootstrap 期间）

`bootstrap` 需要 sudo 运行（lldb attach 微信进程需要 `task_for_pid` 权限）。
这是整个项目**唯一**的特权环节，完成后所有日常操作（MCP、导出、检索）均为普通用户权限。

### 3.2 微信重签名（bootstrap 的前置步骤）

macOS 微信自带 Hardened Runtime，会阻止 lldb attach。需要做一次 ad-hoc 重签名去掉它：

```bash
killall WeChat
sudo codesign --force --deep --sign - /Applications/WeChat.app
open /Applications/WeChat.app   # 重启微信并登录
```

> ⚠️ 影响说明：重签名只改本机微信包的代码签名，不改动数据与聊天记录；微信每次
> **自动升级后签名会被还原**，届时 bootstrap 会失败，需重跑上面两行命令。

### 3.3 可能需要：给终端「完全磁盘访问权限」

微信容器目录（`~/Library/Containers/com.tencent.xinWeChat/...`）通常普通终端可直接读取。
若 `ls` 该目录报 `Operation not permitted`，在 系统设置 → 隐私与安全性 →
完全磁盘访问权限 中，为你运行本工具的终端 App（Terminal / iTerm / VS Code）开启权限。

## 4. 微信版本适配与兼容性矩阵

本项目按微信 **4.1.13.63** 实测实现。若你的微信是其他 4.1.x 小版本：

1. 库加密参数（SQLCipher 4：AES-256-CBC / PBKDF2-SHA512 / 256,000 轮 / 页 4096）在 4.1 家族
   一致的可能性高，但**需自行验证**；
2. 验证方法：

   ```bash
   # 跑一次 bootstrap；若 HMAC 校验通过 N/N 个库，说明密钥派生与库结构兼容
   sudo PYTHONDONTWRITEBYTECODE=1 ~/.local/bin/agent-wechat bootstrap
   ```

3. 若 HMAC 全部失败或 `inspect` 解密报错，说明库结构/加密参数有变化——
   用 `agent-wechat inspect <库名>` 对比 [schema-4.1.13.md](schema-4.1.13.md)
   找出差异点（schema 文档给出了每个表的完整 DDL）。

微信 4.0.x 及以下：密钥在内存中以 raw key 缓存（与 4.1+ 机制不同），本项目未实现该路线。

### 4.1 兼容性矩阵（只写有依据的；没验证过的标「未验证」）

| 维度 | 取值 | 状态 | 依据 |
|---|---|---|---|
| 微信（macOS） | 4.1.13.63 | ✅ 真机验证（引导 → 解密 → 导出 → 检索） | 作者本机，2026-09；[schema-4.1.13.md](schema-4.1.13.md)、`docs/audit/phase-0*.md` |
| 微信（macOS） | 4.1.8 | ⚠️ **仅有一份用户报告**：Issue #1 的反馈者用它，卡在账号识别（自定义微信号的目录名），该问题已修复（见 [TROUBLESHOOTING.md](TROUBLESHOOTING.md) §1.1b）；之后的 bootstrap / 解密 / 导出是否正常**没有反馈**，**未验证** | GitHub Issue #1；回归测试 `tests/test_account.py`、`tests/test_private.py`、`tests/test_cli.py` 里带「issue #1」的用例 |
| 微信（macOS） | 其他 4.1.x；4.2.x 及更新 | **未验证**（4.1.x 内密钥路线与库结构大概率同族，但没有逐版本验证；4.2+ 没有任何验证记录，不要假设兼容） | — |
| 微信 | 4.0.x 及以下 / Windows / Linux | ❌ 不支持 | 密钥形态不同，未实现 |
| 芯片 | Apple Silicon（arm64） | ✅ 真机（Apple M3 / 16 GB）；CI 的 `macos-15` 也是 arm64 | `docs/audit/phase-00-language-architecture-audit.md`、`.github/workflows/ci.yml` |
| 芯片 | Intel（x86_64） | **未验证**（没有 Intel 机器的测试记录；依赖的 wheel 是否齐全也没核对） | — |
| macOS | 作者本机的版本 | ✅ 真机验收（Phase 00–03）在作者本机进行，**当时的 macOS 版本报告里没记**；本轮质量审计（合成数据，不含真机）的环境是 Darwin 27.3.0（`docs/audit/quality-00-baseline.md`） | `docs/audit/phase-03-acceptance-report.md` |
| macOS | 26.5.1 | ⚠️ 只在 Issue #1 里出现（反馈者的系统），**未验证**到导出 | GitHub Issue #1 |
| macOS | CI：`macos-15`（合成数据测试，**不含**真实微信、lldb attach、bootstrap） | ✅ 自动化测试通过 | `.github/workflows/ci.yml` |
| macOS | 11 – 14 及其他版本 | **未验证**（此前文档写的「macOS 11+」没有测试依据） | — |
| Python | 3.12 | ✅ CI（`.python-version`、`uv.lock`）与 `scripts/check_package.py` 的隔离安装冒烟 | `.github/workflows/ci.yml` |
| Python | 3.14 | ✅ CI 用同一份 `uv.lock` 跑全部用例（0.8.0 起） | `.github/workflows/ci.yml` |
| Python | 3.13 | ⚠️ 不在 CI 里；0.8.0 发布前在作者本机跑过一遍全部用例 | — |
| Python | 3.15+ | **未验证**；`sqlcipher3-wheels` 不再安装，解密自动回退 `sqlcipher` CLI（需 `brew install sqlcipher`） | `pyproject.toml` 依赖注释 |
| 解密后端 | 进程内 `sqlcipher3-wheels`（默认） / `sqlcipher` CLI（回退，`AGENT_WECHAT_DECRYPT=cli`） | ✅ CI 两条路径都跑全部用例 | `.github/workflows/ci.yml` |
| 语义检索 | `[semantic]`（fastembed + usearch） | ✅ CI `gate` 装了；基础安装（不带它）由 `base-install` 任务单独验证 | `.github/workflows/ci.yml` |

要补充矩阵（你在别的微信 / macOS / 芯片组合上跑通或没跑通）：开 Issue，用「兼容性报告」一栏，附 §7 的验证清单结果与
[TROUBLESHOOTING.md](TROUBLESHOOTING.md) §0 的脱敏诊断输出（**不要**贴 wxid、路径、聊天内容）。

## 5. 一次性引导（bootstrap）

```bash
killall WeChat
sudo codesign --force --deep --sign - /Applications/WeChat.app
open /Applications/WeChat.app        # 然后在微信中登录
sudo PYTHONDONTWRITEBYTECODE=1 ~/.local/bin/agent-wechat bootstrap   # 需先完成 §2.1 的全局安装
# 命令启动后有 5 分钟窗口：在微信内 退出登录 → 重新登录（不要退出整个 App）
# 成功标志：✅ HMAC 校验通过 N/N 个库
```

开着不止一个微信（多开 / 副本）时先只留要引导的那个，否则命令会拒绝：不知道该接哪一个。

原理与风险说明见 [SECURITY.md](SECURITY.md)（§2 密钥如何获取）；多账号见
[FAQ.md](FAQ.md)（Q4）。

## 6. MCP 配置

MCP 服务器是一个由客户端（Claude Code / Codex）按配置里的 `command` 拉起、通过 stdio 通信的**常驻进程**。
**它跑在哪个环境里，取决于你在配置里写的 `command`**（环境对照见 §2.2）：

| `command` 写法 | 实际运行环境 | 依赖 | 语义检索 |
|---|---|---|---|
| `<仓库>/.venv/bin/agent-wechat-mcp`（模板 `.mcp.json.example`） | 项目虚拟环境 | `uv.lock`；改依赖后要 `uv sync` | `uv sync --extra semantic` |
| `uv --directory <仓库> run --frozen agent-wechat-mcp` | 项目虚拟环境（`uv run` 每次启动会校对环境；`--frozen` 不改锁文件） | 同上 | 同上（`uv run` 不会卸掉已装的 extras） |
| `/Users/you/.local/bin/agent-wechat-mcp`（写**绝对路径**：`~` 在 JSON / TOML 里不会被展开） | 全局工具环境 | `uv tool install` 时解析，不读 `uv.lock` | `uv tool install --editable "<仓库>[semantic]"` |

不管哪种：**装 / 升级依赖后要重启 MCP 客户端**（或在客户端里重连这个 server），常驻进程不会热加载；`env` 里的
`AGENT_WECHAT_HOME` 要与终端里的一致（否则 MCP 读的是另一个数据目录，表现为「CLI 能搜到、MCP 搜不到」）。
没有哪种需要 sudo——特权只出现在 §5 的引导。

### 6.1 Claude Code

**项目级**（推荐）：仓库根目录带的是模板 [.mcp.json.example](../.mcp.json.example)
（`.mcp.json` 写的是各人绝对路径，故不入库）：

```bash
cp .mcp.json.example .mcp.json      # 再把里面的 /Users/you 换成你的实际路径
```

模板里的形态是**直调** `.venv/bin/agent-wechat-mcp`；下面给的是等价的 `uv run` 写法
（两种形态都可用）：

```json
{
  "mcpServers": {
    "agent-wechat": {
      "command": "uv",
      "args": ["--directory", "/Users/you/agent-wechat", "run", "--frozen", "agent-wechat-mcp"],
      "env": { "AGENT_WECHAT_HOME": "/Users/you/.agent-wechat" }
    }
  }
}
```

> 把路径替换为你的实际仓库路径。Claude Code 在项目目录内启动时会自动加载
> 项目 `.mcp.json`；若要全局可用，把同样的块加入 `~/.claude.json` 的 `mcpServers`。

**可选 Skill**：复制 `skills` 目录中的 `wechat-reply` 到 `~/.claude/skills/`，
之后说「帮我回复 XXX」即可触发完整工作流（消歧 → 读记录 → 候选回复）。

### 6.2 Codex

项目级模板见仓库根 [.codex/config.toml.example](../.codex/config.toml.example)
（同样要先复制、再把 `/Users/you` 换成实际路径）。

全局则把下面这段追加到 `~/.codex/config.toml`：

```toml
[mcp_servers.agent-wechat]
command = "uv"
args = ["--directory", "/Users/you/agent-wechat", "run", "--frozen", "agent-wechat-mcp"]
startup_timeout_sec = 60

[mcp_servers.agent-wechat.env]
AGENT_WECHAT_HOME = "/Users/you/.agent-wechat"
```

### 6.3 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `AGENT_WECHAT_HOME` | `~/.agent-wechat` | 密钥缓存、索引库、临时文件的根目录（自动 0700）。必须是绝对路径，拒绝用户主目录及其祖先、系统 / 共享目录与微信容器；已有非空目录必须含本工具的真实普通文件型产物（如 `index.db` / `passphrase.json`；同名目录或符号链接不算），且须归当前用户（以 sudo 运行时为 sudo 发起者）所有、权限能收紧到 0700。sudo 默认不保留环境变量：自定义了它就要写成 `sudo AGENT_WECHAT_HOME=… PYTHONDONTWRITEBYTECODE=1 ~/.local/bin/agent-wechat bootstrap`，否则密钥写进默认目录、之后的命令找不到 |
| `AGENT_WECHAT_DENY` | 空 | 逗号分隔的 chat_id（按会话 md5 判）。MCP 侧约束**所有读会话内容的工具**（点名读取报错、检索里排除；`export_full_history` 只写本地索引，除了用展示名点名被拒会话按找不到处理之外不受约束，见 TOOLS.md「通用约定」）；CLI 只约束 `retrieve` / `context`，本地工作台（`ui`）也按它过滤 |
| `AGENT_WECHAT_MCP_OUT_ROOTS` | 空 | `:` 分隔的**绝对**路径；MCP 导出类工具的 `out_dir` 除数据目录外还允许落在这些目录之下（CLI 的 `--out` 不受它约束） |
| `AGENT_WECHAT_WHISPER_MODEL` | 自动探测本地模型 | Phase 06 的 ASR 模型路径；**只读本地文件，绝不下载** |
| `AGENT_WECHAT_AUDIT_ROWS` | `100` | 增量导出每轮在每个 `(分片, 会话)` 上**历史回看**的行数（1–10000 的整数）。调大则整段历史更快被覆盖一遍、每轮更慢；非法值（非整数、≤0、超上限）让增量导出直接报错，不静默回落默认（见 USAGE.md §3） |
| `AGENT_WECHAT_DECRYPT` | 空（进程内 sqlcipher3） | 设为 `cli` 时强制回退 sqlcipher 命令行后端（整库导出明文副本再只读打开；排障用，见 ARCHITECTURE.md §3.10） |

### 6.4 本地工作台（可选）

```bash
agent-wechat ui --port 8765        # 默认监听 127.0.0.1（--host ::1 支持 IPv6）；Ctrl-C 停止
agent-wechat ui --port 8765 --open # 顺便打开浏览器
```

- **默认关闭**：不装 launchd、不开机自启；只有这条命令会起服务。
- 用终端印出的带令牌链接（`http://127.0.0.1:<端口>/#token=…`）打开；不带令牌接口一律 401，链接别贴给别人（见 USAGE.md §13）。
- 页面显示聊天内容：仅本机使用，不要截图外传；浏览器不做缓存（`no-store`）。
- `--host` 只接受字面的 `127.0.0.1` 或 `::1`，其它地址（含 `127.0.0.2` 这类别的 loopback 地址）会被拒绝；`Host`/`Origin` 只认 `127.0.0.1` / `localhost` / `::1`。

## 7. 安装验证清单

```bash
agent-wechat status --verify-keys     # 未做 §2.1 的全局安装时前缀 `uv run`
agent-wechat doctor                   # 只读健康诊断（JSON）
```

- [ ] `微信运行: True`，`当前登录` 显示账号目录名
- [ ] 每个已引导账号显示 `缓存✓ HMAC N/N`（有库读不到时会追加「（另有 N 个库读不到）」）
- [ ] `备份排除: [Excluded] …`（`[Included]` 时手动 `tmutil addexclusion ~/.agent-wechat`；
      该行由只读查询得出，查不出来时不会出现）
- [ ] `agent-wechat recent filehelper -n 3` 返回真实消息
- [ ] `doctor` 里 `decrypt.backend` 是 `inproc`（`cli` 说明回退了：`sqlcipher3-wheels` 没装上，或你设了 `AGENT_WECHAT_DECRYPT=cli`）；
      要语义检索时 `vector.installed` 是 `true`——**注意它只说明运行 `doctor` 的这个环境**（§2.2）
- [ ] MCP 接入后在 Claude Code 里调用 `get_account_status` 返回 JSON

任一步失败 → [TROUBLESHOOTING.md](TROUBLESHOOTING.md)；要提 issue 先看那里的「§0 脱敏诊断信息」。

## 8. 升级

### 8.1 通用步骤

```bash
cd ~/agent-wechat && git pull
uv sync                                         # 项目虚拟环境（要语义检索：uv sync --extra semantic）
uv tool install --python 3.12 --editable ~/agent-wechat --reinstall   # 全局工具环境（要语义检索：路径换成 "$HOME/agent-wechat[semantic]"）
agent-wechat doctor                             # 看 schema / 问题清单
# 然后重启 MCP 客户端（或在客户端里重连 agent-wechat），让常驻进程换成新代码
```

- 项目没有发布到 PyPI，**只有 `git pull` 一条升级路径**（`pip install -U agent-wechat` 装不到）。
- `--editable` 的全局命令随 `git pull` 立即用上新代码；`--reinstall` 只在**依赖**变了时才有必要，但多跑无害。
  全局工具环境不读 `uv.lock`，依赖按安装时的最新兼容版本解析。
- 两个环境各升各的；只用其中一个时另一个可以不管（但别忘了 MCP 配置指向的是哪个）。
- **数据库会自动升级**：下一次**写**连接（`export` / `sync` 等）把 `index.db` 升到最新 schema，整次升级是一笔事务，失败整体回滚
  （[DATA_MODEL.md](DATA_MODEL.md) §10）；只读入口（MCP 检索、工作台）不升级，遇到旧库会提示先跑一次 `export` / `sync`；
  **库的版本比程序新时拒绝打开**（不要降级运行新库，见下）。
- **升级前备份人工数据**（可选但便宜）：`agent-wechat manual export ~/Documents/aw-manual-$(date +%F).json`（§10.2）。该命令 0.7.0 起才有：从 0.6.x 升级时在 `git pull` / 重装之后、做任何 `purge` 之前执行（升级本身不改 `index.db`）。
- 微信自己升级是另一回事：签名被还原、库结构可能变，见 [FAQ.md](FAQ.md) Q9。

**降级 / 回滚**：新版本升过的 `index.db` 不能被旧版本打开。要回退代码，先 `agent-wechat manual export` 备份人工数据，
`git checkout <旧版本>`，`purge --index`（预览会再次列出人工记录）后重跑 `export`，再 `manual import`（§10.3）。
导出产物目录（`media/`、`moments/`）不受 schema 影响。

### 8.2 0.6.x → 0.7.0

> 下面按「从代码核实的事实」写：对照了 `fb34cbb`（0.6.1）到当前的 `src/agent_wechat/migrations.py`、`store.py`、`vector.py`、
> `exclusions.py` 的改动，以及 [ADR-0004](adr/0004-account-scoped-artifacts.md)、[ADR-0005](adr/0005-same-second-pagination.md)
> 与 `docs/audit/quality-*.md`。

**① 需要重建索引吗？不需要。** 这一轮没有改任何 schema（`main` v14、`vector` v4、`exclusions` v1 不变），`migrations.py` 在
这段区间没有改动：**不用重新 `export`、不用 `vector-build --rebuild`、不用重启向量构建**，`index.db` / `exclusions.db` /
`vector_ann/` 原样继续用。检索的「同秒顺序」「窗口」等语义变化是读路径行为，不涉及已存数据。

**② 导出产物要手工归位（唯一需要你动手的一项）。** 导出产物改为**按账号分目录**（ADR-0004）：
`media/<账号目录>/<会话md5>/…`、`media/<账号目录>/index.html`、`moments/<账号目录>/index.html + media/…`，
`<账号目录>` = `acct-` + 账号名哈希的前 16 位十六进制。此前的布局（`media/<会话md5>/`、`media/index.html`、
`moments/index.html`、`moments/media/`）**归属不明——新版本不读、不改、不删它们**：

- 旧产物在新版里「看不见」：`media locate` / `get_message_media` 不会把旧目录里的文件当作已导出（会报 `exportable`），
  再导一次会在新位置写第二份（占双倍磁盘）。`status` 与 `get_account_status` 会提示「发现旧布局产物 N 处」，不列路径。
- 要保留并让新版认得：确认它们属于哪个账号后，**手工移入**该账号目录。账号目录名这样算出（`<账号目录名>` 取自 `agent-wechat status` 的「本机账号」）：

  ```bash
  ACCT=$(uv run python -c "from agent_wechat import artifacts; print(artifacts.account_namespace('<账号目录名>'))")
  mkdir -p -m 700 ~/.agent-wechat/media/$ACCT
  mv ~/.agent-wechat/media/<会话md5> ~/.agent-wechat/media/$ACCT/       # 逐个会话目录；旧的 media/index.html 不用搬，重跑 `chat index` 重新生成
  mkdir -p -m 700 ~/.agent-wechat/moments/$ACCT
  mv ~/.agent-wechat/moments/index.html ~/.agent-wechat/moments/media ~/.agent-wechat/moments/$ACCT/   # 朋友圈
  ```

  **只有一个账号、且确认旧产物都是它导的**才这样搬；两个账号有过同一联系人的旧目录**无法判断归属**（这正是改布局的原因：
  后导出的会覆盖先导出的），不要合并，宁可重新导出。自定义过 `--out` 的，把上面的 `~/.agent-wechat/media` 换成你的导出根。
- 不想保留：确认新位置的导出齐了后删掉旧目录即可（`purge --chat <会话> --all-accounts` 也会连旧布局目录一起清；
  `purge --media` / `--moments` / `--all` 本来就是整棵树）。
- 返回里的 `out_dir`（`export_chat_media`、`export_moments`、`message_media`）现在是**账号目录**，不是 `--out` 本身；
  靠 `out_dir == --out` 拼路径的脚本要改。

**③ `purge --chat` 默认只清一个账号。** 旧行为是把「索引 / 排除清单里持有该会话的**所有**账号」一并销毁（`--account` 只用来解析名字）；
现在缺省只清当前登录账号（或 `--account` 指定的那个），别的账号的同一会话「一个字节不动」，计划表会点名「另外 N 个账号也有数据」。
要跨账号：加 `--all-accounts`。预览与 `--yes` 范围一致，`--undo` 也只解除被选账号的墓碑。
**如果你有脚本依赖旧的全账号行为，要加 `--all-accounts`。**

**④ `purge --index` / `--all` 前多了人工数据盘点，并新增 `manual export / verify / import`。** 预览与 `--yes` 都会列出
会永久丢失的人工记录（事实记忆、人工编辑 / 删除过的 OCR/ASR 文本、删除墓碑、「微信里已删、只剩索引一份」的消息）与数量；
读不出来显示「未知」，不当 0。**销毁前自己备份**：`agent-wechat manual export <文件>`（§10.2）。`purge` 本身不替你备份、
也不留副本。注册表 `tasks.json` 读不出来时所有 purge 拒绝执行（fail closed，恢复步骤见 [TROUBLESHOOTING.md](TROUBLESHOOTING.md) §2.7）。

**⑤ 调用 MCP / 解析 JSON 的脚本与 Agent 提示词要留意的语义变化**（细节与字段表见 [TOOLS.md](TOOLS.md)）：

| 变化 | 影响 |
|---|---|
| `search_messages` 的 `truncated` 只说「命中没给全」；片段被截短另有 `snippet_clipped`；某一路取满窗口且窗口外确有命中时另有 `window_exhausted`（只在为真时出键） | 以前靠 `truncated` 判断「要不要取全文」的，改看 `snippet_clipped`；`candidates` 在 `window_exhausted` 时只是下界（TOOLS.md §14） |
| `semantic_search` 页取满且确有下一页时给 `next_offset` | 不再只在体积预算截断时才有 |
| 同一秒 / 同一分钟 / 单条消息自己就超预算时，`search_history` / `get_recent_messages` / `get_message_context` 返回 `next_cursor`（+ `over_budget`，单条超长另有 `content_range`），不再返回超大响应 | 只认 `next_before_ts` 的旧客户端在这种情形下会看到 `truncated: true` 而没有 `next_before_ts`——改传 `cursor=next_cursor`（ADR-0005）。常规（页尾在秒边界）仍是 `next_before_ts`，逐字节不变 |
| 检索结果同一秒内的顺序现在是确定的（`ts` 相同再按内部 id / `local_id` 降序） | 此前同秒内顺序依赖 SQL 并列，不确定 |
| `get_recent_messages` 私聊里对方的消息省略 `sender`（它就是顶层 `display`）；群聊每条保留 | 脚本别假设每条都有 `sender`（TOOLS.md §3） |
| 导出类返回的 `out_dir` 是账号目录；`get_account_status` 有旧布局产物时多出 `artifact_notes` | 见上 ② |
| CLI `search` / `semantic` / `retrieve` 在 0 命中时按账号往 stderr 打印索引状态说明（stdout 不变） | 解析 stdout 的脚本不受影响 |

### 8.3 0.7.x → 0.8.0

按 §8.1 升级即可：依赖没有变化，`--editable` 安装在 `git pull` 之后重连 MCP 就是新代码。

**① 不需要重建索引，也不需要重新引导。** 三个 schema 版本都没动（`main` v14、`vector` v4、`exclusions` v1），密钥缓存与导出产物的位置照旧。

**② 查一次索引。** 0.3.0 到 0.7.0 里，两个进程同时用索引（一边导出或同步、一边用 MCP 检索）时可能丢掉已提交的行、
甚至写坏库文件，写的那一方照样报成功。先查库文件：

```bash
sqlite3 ~/.agent-wechat/index.db 'PRAGMA integrity_check;'
```

结果是 `ok` 就往下走；不是的，先按 [TROUBLESHOOTING.md](TROUBLESHOOTING.md) §3.4 重建。

**③ 用过 `purge --chat` 的，在全量重扫之前看看排除记录还在不在。** 排除清单 `exclusions.db` 受同一个缺陷影响，也照 ② 查一次。再销毁一次会连同
那个会话的人工校正与事实主张一起删掉，动手之前先 `agent-wechat manual export <文件>` 备份。然后：

```bash
agent-wechat purge --excluded                                    # 只读：按账号与会话列出还记着的销毁
agent-wechat purge --chat <会话> --account <账号目录名>            # 预览：每个销毁过的会话各一次，带上当时那个账号
```

印着「上次销毁于 …」、没说索引里有更早的消息就没事。说索引里有更早的消息，或者没有「上次销毁于 …」、而你确定在**这个账号**里销毁过它，
加 `--yes` 再销毁一次（之后的新消息会一起清掉）。`--chat` 只看一个账号（省略 `--account` 就是当前登录的那个）：在这个账号里从没销毁过的会话
同样没有「上次销毁于 …」，不确定就别加 `--yes`。
用 `purge --chat md5:<hex>` 销毁过会话的，带上当时那个账号重跑一次同样的命令：此前按真名存的群成员显示名与事实主张会留下，核查却报干净。

**④ 全量重扫一遍**（幂等：少的补齐，已有的不重复写；有几个账号就各跑一次，加 `--account <账号目录名>`）：

```bash
agent-wechat export --full
```

这一遍还会顺带清掉升级前就撤回的消息原来的内容，并把微信里已删掉的最新几条标上「微信里已删除」。

**⑤ `purge --chat` 换了挡法**：从 0.8.0 起挡的是销毁那一刻之前的全部消息，不再只认消息编号。以前销毁过的会话同样适用：销毁之前的旧消息，
哪怕当时没导出过，以后也不会再进来（[ADR-0008](adr/0008-purge-blocks-by-time.md)）。

**⑥ 脚本与 Agent 要留意的变化**（全表见 [RELEASE_NOTES_0.8.0.md](RELEASE_NOTES_0.8.0.md)）：读取与检索时索引读不了，一律说「本地检索库不可用：…」；
`purge` 的计划表多两行、先后有调整；`derived list` / `memory list` 的 `total` 是符合条件的总数；MCP 工具收到不认识的参数名会报错；
翻页游标换了格式，升级前拿到的要从第一页重新翻；`decrypt <库>` 完整性检查没过时退 1，输出接到 `head` 上是 141，Ctrl-C 是 130。

**回退**：`git checkout 3ddd6a1` 后重连 MCP 即可。索引格式没有变，0.7.0 能直接读，不用走 §8.1 的「降级 / 回滚」。

## 9. 卸载

按这个顺序，数据最后删：

1. **停掉调用方**：从 Claude Code / Codex 的配置里删掉 `agent-wechat` 这一项（`claude mcp remove agent-wechat`，或编辑 `.mcp.json` /
   `~/.codex/config.toml`），退出客户端，确认没有残留进程：`pgrep -fl agent-wechat` 无输出。装过定时同步的：
   `agent-wechat schedule uninstall`（只删 plist，**不会**停止已加载的服务；先 `launchctl bootout gui/$(id -u)/com.agent-wechat.sync`
   或 `launchctl unload ~/Library/LaunchAgents/com.agent-wechat.sync.plist`）。
2. **按需备份**：要留的人工数据先 `agent-wechat manual export <文件>`（§10.2）。
3. **删数据**（可选，见 §10.1 各档范围）：`agent-wechat purge --all`（预览）→ `agent-wechat purge --all --yes`。它清掉整个数据目录
   （密钥缓存、索引库、`media/`、`moments/`、`models/`、`tmp/`……），**不会**清：你用 `--out` 写到数据目录之外的导出物、
   `manual export` 的备份文件、`$TMPDIR` 下 bootstrap 崩溃残留的 `awcap_*`（核查会报告，需手工删）。
   只想保留数据、仅卸程序时跳过这一步——数据目录与程序彼此独立。
4. **卸掉程序**：`uv tool uninstall agent-wechat`（删 `~/.local/bin/agent-wechat` 与 `agent-wechat-mcp`，不碰数据目录）；
   然后 `rm -rf ~/agent-wechat`（仓库与它的 `.venv`）。
5. **微信侧的改动**：§3.2 的 ad-hoc 重签名是你对微信 App 做的改动，本工具不会替你还原。微信每次自动升级都会还原官方签名；
   想立刻还原就重装 / 更新微信（本工具 `bootstrap` 之外没有任何地方再需要它）。
6. 若你手动加过 Time Machine 排除（`tmutil addexclusion ~/.agent-wechat`），目录删掉后排除随之消失；`purge --all` 删后核查会报告状态。

## 10. 数据位置、保留、备份与恢复

### 10.1 数据在哪、清理有哪几档

默认全部在 `~/.agent-wechat/`（`AGENT_WECHAT_HOME` 可改，目录 0700）；完整清单与权限见 [DATA_MODEL.md](DATA_MODEL.md) §1。
**微信容器目录从不被写入**。三类例外是你显式指定的 `--out DIR`（`media export` / `moments export` / `chat export` / `chat index`）与
`decrypt --out`：它们写到你指定的位置，**`purge` 与 Time Machine 排除都管不到**，用后自己删（[SECURITY.md](SECURITY.md) §1）。

| 你想做的 | 命令（都默认只预览，加 `--yes` 才删） | 删掉什么 | 能找回吗 |
|---|---|---|---|
| 清掉某个会话在本工具里的副本 | `purge --chat <会话> [--account A \| --all-accounts]` | 该会话的索引行 / 向量 / 载荷 / 派生文本与事实主张（无证据的转 `retracted`）/ 水位线 / `media/<账号目录>/<会话md5>/` 等；`msg_key` 与销毁时刻入排除清单 | 那一刻之前的消息不会随重导回来；`--undo` 只解除排除、不直接恢复数据。**缺省只清一个账号** |
| 清掉导出的媒体 / 朋友圈 | `purge --media` / `purge --moments` | 整棵 `media/` / `moments/`（含全部账号与旧布局） | 能从本机微信重新导出（历史媒体可能已被微信清理） |
| 清掉可重建的派生表 | `purge --parts` / `--extras` | `msg_parts` / `msg_extras` 的行 | `appmsg rebuild` / `extras rebuild`；**微信里已删的消息读不回来**（预览会提示条数） |
| 清掉密钥缓存 | `purge --keys` | `passphrase.json` 及其副本 | 重新 bootstrap（要 sudo + 在微信里重新登录） |
| 清掉临时目录 | `purge --tmp` | `tmp/` | 自动重建 |
| **销毁索引** | `purge --index` | 整个 `index.db`（含向量）——**连同人工记录一并永久删除** | 消息与向量可重导（≈1.5–2 分钟 + 向量约 2.5–3 小时，数字见下注）；**人工记录只能靠你事先 `manual export` 的备份** |
| 全清 | `purge --all` | 整个数据目录，含 `exclusions.db` 与密钥 | 同上；排除清单没了，被 `purge --chat` 删掉的内容下次导出会回来 |

> 重导耗时是历史测量，不是承诺：首次全量导出在作者本机（Apple M3 8 核 / 16 GB / APFS，微信 4.1.13.63）测得约 1.5–2 分钟（0.1.0，2026-09-10，84.1 万条）、
> 约 56 秒（Phase 03 验收，2026-11-24，77.7 万条，机器负载 load average 10–14）；向量全量构建约 2.5–3 小时（84 万条 → 68 万向量，2026-09-11 真机，含多次中断续跑）。
> 你的机器、微信数据量与版本不同，数字会不同。

**三种行为别混**：索引**修复**（`export` / `sync` 自动补齐结构，不丢数据）、索引**重建**（`export --full`、`vector-build --rebuild`、
`appmsg rebuild` 等，只重算可重建的部分，人工记录保留）、数据**销毁**（`purge --index` / `--all`，人工记录永久丢失）。
**索引报错时不要删 `index.db`**：错误提示给的是同一份修复指引——先别删 → 先 `manual export` → 确认后才销毁（`errors.INDEX_REPAIR_HINT`）。

### 10.2 备份什么（以及什么不用备份）

| 内容 | 要不要备份 | 怎么备 |
|---|---|---|
| **人工记录**：事实记忆、人工编辑 / 删除过的 OCR/ASR 文本、删除墓碑 | **要**（唯一无法从微信重导的一类；`index.db` 与 `exclusions.db` 之外没有第二份） | `agent-wechat manual export <文件>`（0600、不覆盖已有文件、写完回读校验）；`manual verify <文件>` 只校验、不碰索引。**备份文件放在数据目录之外**，它含你编辑过的文本，与 `index.db` 同级敏感 |
| `exclusions.db`（被 `purge --chat` 销毁会话的排除清单） | 要，**如果**你用过 `purge --chat`（它不在 `manual export` 里） | 关掉所有进程后拷贝 `exclusions.db` 连同 `-wal` / `-shm` / `-journal`；没拷它，只恢复 `index.db` 会让被销毁的会话在下次 `export --full` 时整批复活（[DATA_MODEL.md](DATA_MODEL.md) §9） |
| 消息索引（`index.db` 其余部分）与向量 | 不必：能从微信重导重建 | 整份拷贝 `index.db`（含 `-wal` 等）可省去重导时间，但它是**全部聊天明文**——放进云盘 / 同步目录就是泄露（[SECURITY.md](SECURITY.md) §4） |
| 密钥缓存 `passphrase.json` | **不建议备份** | 丢了重新 bootstrap 即可；备份它等于多留一份数据库口令 |
| 导出产物（`media/`、`moments/`、`--out` 目录） | 看需要：它们是明文且常能重新导出 | 同上；历史媒体可能已被微信清理，导出后才是唯一一份 |
| 模型缓存 `models/` | 不必 | 首次建向量索引会重新下载约 95 MB |

数据目录默认被排除出 Time Machine（`status` 的「备份排除」一行确认）；这意味着**系统备份不会替你保留上面任何东西**。

### 10.3 恢复

- **索引坏了 / 误删**：先看 [TROUBLESHOOTING.md](TROUBLESHOOTING.md) §3.4（索引读不了，怎么查、怎么救）与 §7（schema 迁移）。重建路径：`agent-wechat manual export` 能导出就先导出 →
  `purge --index`（销毁；预览核对数量）→ `agent-wechat export`（重建消息与全文索引）→ `agent-wechat manual import <文件>`（恢复人工记录）→
  要语义检索再 `vector-build`。
- **`manual import`**：先完整校验（格式 / 版本 / 表与列 / 值类型 / 计数 / sha256），不符**一行不写**；一个事务，失败整体回滚；幂等（重复导入只是 `identical`）；
  不覆盖现有人工记录（只把机器识别的 `auto` 升级成人工版本）；**尊重排除清单**——被 `purge --chat` 销毁的会话不会被备份带回。
  与 `purge` 互斥。
- **换电脑 / 重装系统**：不需要搬 `passphrase.json`——新机器上重新 bootstrap（密钥由当前账号的微信数据库派生）、重新 `export`；
  再 `manual import` 人工记录（和 `exclusions.db`，如果你备份了且需要）。
- **密钥缓存丢了 / 修改过微信密码**：重新 bootstrap（[TROUBLESHOOTING.md](TROUBLESHOOTING.md) §2.1 / FAQ Q10）。
- **想回到升级前的状态**：见 §8.1「降级 / 回滚」。
