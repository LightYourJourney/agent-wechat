# INSTALL — 安装与配置指南

> 本文档说明环境要求、依赖安装、macOS 权限配置、微信版本适配，以及接入
> Claude Code / Codex 的 MCP 配置方法。故障排查见 [TROUBLESHOOTING.md](TROUBLESHOOTING.md)。

## 1. 环境要求

| 项 | 要求 | 说明 |
|---|---|---|
| 操作系统 | macOS 11+ | Apple Silicon 与 Intel 均可（本项目在 Apple Silicon 实测） |
| 微信 | **macOS 4.1.x**（实测版本 4.1.13.63） | 4.1+ 是硬性要求：该版本起密钥只以 passphrase 形式存在内存中，本项目按此路线实现。**其他 4.x 小版本路径/结构可能不同，需自行验证**（见 §4） |
| Python | ≥ 3.12（经 `uv` 自动管理） | 无需手动装 Python |
| uv | 最新版 | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| sqlcipher CLI | 4.x（`brew install sqlcipher`）——**可选** | 日常读取走进程内 SQLCipher（`sqlcipher3-wheels`，随 `uv sync` 安装，无需 brew）。只有 `decrypt --out`（导出整库明文）、`AGENT_WECHAT_DECRYPT=cli` 回退，以及 Python ≥ 3.15（该依赖尚无 wheel，自动回退）时才需要它；开发者跑测试也需要 |
| Xcode Command Line Tools | 提供 lldb | `xcode-select --install` |
| FileVault | **建议开启** | 本地索引库为明文，依赖全盘加密保护；代码不校验也不阻断，建议用 `fdesetup status` 确认（见 SECURITY.md） |

> 💡 检查环境：`csrutil status`（SIP 保持 enabled 即可，**不需要关闭 SIP**）；
> `fdesetup status`（FileVault）；`agent-wechat doctor`（含当前解密后端）。

## 2. 安装步骤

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
uv tool install --editable ~/agent-wechat            # 要语义检索：--editable "$HOME/agent-wechat[semantic]"
# 生成 ~/.local/bin/agent-wechat 与 agent-wechat-mcp；--editable 改代码即时生效
```

> ⚠️ sudo 场景（bootstrap）写全路径：`sudo PYTHONDONTWRITEBYTECODE=1 ~/.local/bin/agent-wechat bootstrap`
> （`~/.local/bin` 不在 sudo 的 PATH 中；`PYTHONDONTWRITEBYTECODE=1` 防止 root 在仓库 `src/` 与工具环境里
> 留下 root 属主的 `__pycache__`）。不要用 `sudo uv run`：uv 会以 root 在仓库里
> 建 `.venv`，之后普通用户的 `uv run` / `uv sync` 写不进去（清理：`sudo rm -rf <仓库>/.venv`）。卸载：`uv tool uninstall agent-wechat`。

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

## 4. 微信版本适配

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

## 5. 一次性引导（bootstrap）

```bash
killall WeChat
sudo codesign --force --deep --sign - /Applications/WeChat.app
open /Applications/WeChat.app        # 然后在微信中登录
sudo PYTHONDONTWRITEBYTECODE=1 ~/.local/bin/agent-wechat bootstrap   # 需先完成 §2.1 的全局安装
# 命令启动后有 5 分钟窗口：在微信内 退出登录 → 重新登录
# 成功标志：✅ HMAC 校验通过 N/N 个库
```

原理与风险说明见 [SECURITY.md](SECURITY.md)（§2 密钥如何获取）；多账号见
[FAQ.md](FAQ.md)（Q4）。

## 6. MCP 配置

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
| `AGENT_WECHAT_DENY` | 空 | 逗号分隔的 chat_id（按会话 md5 判）。MCP 侧约束**所有读会话内容的工具**（点名读取报错、检索里排除；`export_full_history` 不受约束，见 TOOLS.md「通用约定」）；CLI 只约束 `retrieve` / `context`，本地工作台（`ui`）也按它过滤 |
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
uv run agent-wechat status --verify-keys
```

- [ ] `微信运行: True`，`当前登录` 显示账号目录名
- [ ] 每个已引导账号显示 `缓存✓ HMAC N/N`（有库读不到时会追加「（另有 N 个库读不到）」）
- [ ] `备份排除: [Excluded] …`（`[Included]` 时手动 `tmutil addexclusion ~/.agent-wechat`；
      该行由只读查询得出，查不出来时不会出现）
- [ ] `uv run agent-wechat recent filehelper -n 3` 返回真实消息
- [ ] MCP 接入后在 Claude Code 里调用 `get_account_status` 返回 JSON

任一步失败 → [TROUBLESHOOTING.md](TROUBLESHOOTING.md)。
