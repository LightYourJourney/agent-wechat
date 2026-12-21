# 0.7.0 发布说明（2026-12-21）

本版本是一次全面质量提升：修复数据完整性、多账号隔离、检索与 MCP 响应契约上的缺陷，补强测试与 CI，重写安装与升级文档。
各阶段的发现、证据与测试结果见 [docs/audit/quality-*.md](audit/)，总报告见 [QUALITY_REVIEW_FINAL.md](audit/QUALITY_REVIEW_FINAL.md)，
逐条变更见 [CHANGELOG](CHANGELOG.md) 的 0.7.0 一节。

## 升级时请先做

1. **备份人工数据**（本版新命令，0.6.1 里没有）：在 `git pull` / 重装之后、做任何 `purge` 之前运行
   `agent-wechat manual export <文件>`，再 `agent-wechat manual verify <文件>`。升级本身不改 `index.db`，这个顺序是安全的。
   人工编辑的 OCR / ASR 文本、事实主张与证据、删除墓碑只存在于 `index.db`，重导消息恢复不了。
2. 停掉正在运行的 MCP server / 导出 / 向量构建（重装全局工具后需要重连 MCP）。

## 需要知道的变化

| 变化 | 影响 | 你要做什么 |
|---|---|---|
| 导出产物按账号分目录（ADR-0004） | 旧的 `media/<会话md5>/`、`media/index.html`、`moments/` 产物不再被读取或判为「已导出」，再次导出会写到 `media/acct-<…>/…`（可能多占一份磁盘） | 确认旧产物属于哪个账号后按 [INSTALL §8.2](INSTALL.md) 手工 `mv`；归属不明时不要合并。`status` 会提示旧布局产物数量 |
| `purge --chat` 默认单账号 | 以前会清掉所有账号里的该会话，现在只清当前 / `--account` 指定的账号 | 需要跨账号时显式加 `--all-accounts` |
| 空参数报错 | `--chat ""`、`contact=""`、`months=[]` 等不再被当作「不限」 | 脚本里不要传空串表示「全部」，直接省略参数 |
| 检索 `truncated` 语义收窄 | 片段截短不再置 `truncated`（看 `snippet_clipped`）；语义一路取满窗口不再置 `truncated`（看 `window_exhausted`） | 依赖旧语义的脚本改看新字段 |
| 复合游标分页（ADR-0005） | 同一秒消息过多或单条超长时，返回 `next_cursor` 而不是一次给全 | Agent 按 `next_cursor` 续取（server instructions 与截断时的 `hint` 已说明）；页尾在秒边界时 `next_before_ts` 照旧 |
| 0 命中说明 `index_state` | 替代「本地索引为空」提示 | 无 |
| 任务注册表损坏时销毁类操作拒绝执行 | `tasks.json` 损坏后 `purge` 会拒绝，直到手工处理 | 按提示确认没有任务在跑后删除 `tasks.json` 与留底 `tasks.json.unreadable`（非销毁操作遇到坏文件会把它改名留底、不再直接覆写；留底在时 `purge` 同样拒绝）再重试（TROUBLESHOOTING §2.7） |

## 索引与数据迁移

- **不需要重建索引**：`index.db` 的 schema 与 0.6.1 相同（`migrations.py` 本版无改动），升级后直接可用。
- **不需要重新引导**：密钥缓存 `passphrase.json` 格式未变。
- 导出产物不做自动迁移（不猜归属，见上表）。

## 回退到 0.6.1

- `index.db` schema 未变，0.6.1 可直接读取本版写过的索引；`manual export` 生成的备份文件 0.6.1 不认识，但不会被它修改。
- 本版写出的 `media/acct-*/`、`moments/acct-*/` 目录 0.6.1 不会读取（`purge --media` / `--moments` / `--all` 仍会连同整棵树删除）；回退后它会按旧布局重新导出。
- 回退方式：`git checkout fb34cbb`（0.6.1 的提交；仓库没有打 0.6.x 标签）后 `uv tool install --editable --reinstall <仓库>` 并重连 MCP。

## 已知限制

见 [QUALITY_REVIEW_FINAL.md](audit/QUALITY_REVIEW_FINAL.md) 的「剩余风险」。其中与日常使用最相关的：
旧布局产物需手工迁移；`purge --media` / `--moments` / `--all` 仍按整棵树（跨账号）清理；私聊省略 `sender` 的改动未做真实模型评测（决定保留）。
