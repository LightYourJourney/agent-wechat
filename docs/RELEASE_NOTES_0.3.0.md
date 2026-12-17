# agent-wechat 0.3.0 发布说明

**发布日期**：2026-12-17
**基线**：`0.2.0rc1`（提交 `8a5febe`）→ `0.3.0`
**范围**：第八轮全量审查（安全 / 正确性 / 文档一致性）+ 架构与性能专项

## 安全与正确性（阶段 A）

- 只读入口（`store.readonly_scope()`）打开索引前同样过数据目录位置闸门（只校验、不建目录不改权限）；提示缓存写入前同闸门。
- `launchd` plist 增加 `Umask=0o077`；`schedule install` 预建/收紧 `sync.launchd.{out,err}.log` 为 `0600`。
- 索引库与排除清单文件族权限收紧改为 fail-closed（`O_NOFOLLOW`、属主校验、`fchmod` 失败翻 `IndexUnavailable`），可写 `exclusions.standalone()` 退出前同样收紧。
- `security/scan.py` 只跳过仓库根 `uv.lock`，并把文件相对路径纳入形状扫描。
- `contact.db` 缺失/解密失败/无权限时 `recent` / `chat export` 回落（发送者保留 wxid、显示名回落 chat_id）并记降级，不再整体失败。
- `purge --chat` 目标解析连接加载 sqlite-vec，向量表存在而扩展不可用时明确拒绝；旧 schema 索引在只读计划/核查/目标解析前给出可执行拒绝提示（`export --full` / `sync` 重建），不写库不迁移。
- `bootstrap` 的 `mkstemp` 失败、`paths.mcp_out_roots` 的 `expanduser` 失败翻译为项目异常；`tasks.status` 排序容忍非整数 `started_at`。
- `spike` 临时目录改为 `0700` 随机目录并保证 `finally` 清理。

## 性能与架构（阶段 B）

- **稠密 FTS 检索**：≥3 字高频词先限量探针，命中超阈值时沿时间索引只读最近消息窗口、按 `fts_fold` 过滤，再按 id 回 FTS 取 snippet；答案与旧路径逐条一致（50k 合成库 20% 命中 query limit=20：25.4 ms → 18.9 ms，数据越密收益越大）。
- **`get_message_media` 预算**：`keep` / `u_keep` 递减由逐条重序列化（O(n²)）改为二分查找（O(log n)）；500 keys 极端负载 248 次 → 21 次序列化，1070 ms → ≈10 ms，输出不变。
- **`export --full` 源库删除核对**：`MessageReader._source_gone` 由逐候选点查改为 500 条一批 `IN` 查询；5000 候选 5002 次 → 5–11 次查询，26 ms → 3 ms，语义不变。
- **会话选择器聚合**：`messages` 新增覆盖索引 `idx_msg_chat_md5(account, chat_md5, chat_id, ts)`，`chats_in_index` 走纯索引聚合（旧库下次写连接自动 `CREATE INDEX IF NOT EXISTS`，无需迁移）。
- **向量空增量构建**：无新消息 / 脏队列时不再对 `vec_messages` / `vec_chunks` 执行整表 `count(*)` 与无意义 meta 提交，沿用 `vector_meta.embedded` 与 `vector_state.vectors` 维护值；有变化/重建/失败记账仍走全量核对。
- **CLI 冷启动**：`MODES` 拆到轻量 `retrieval_modes.py`，`decrypt` 改为按命令惰性导入；`import agent_wechat.cli` 约 128 ms → 约 18 ms，不再加载 `sqlcipher3` / `retrieval` / `vector` / `usecases`。
- **基准与门槛**：新增 6 个独立合成基准脚本（`scripts/bench_*.py`，均支持 `--check`），由 `scripts/check_bench.py` 在 `scripts/check.sh` 第 ⑥ 步统一运行，进入 pre-push 门禁。
- **`spike/` 纳入门禁**：`ruff`（F 规则）与 `pyright`（basic）覆盖 `src` 与 `spike`；新增 `tests/test_spike_tools.py` 以合成数据测试 spike 纯函数；安全扫描继续覆盖 `spike/` 跟踪文件。

## 兼容性说明

- 索引 schema 版本仍为 v14；新增的覆盖索引在写连接打开时自动创建，旧索引库可直接使用。
- 外部接口（15 个 MCP 工具、CLI 命令与参数）保持向后兼容；本轮性能改动不改变输出形态与语义。
- `purge --chat` 在只读路径遇到旧 schema 会拒绝并提示先 `export --full` / `sync` 升级（此前会自动迁移旧库，现按第八轮裁定改为只读不迁移 + 明确重建提示）。
- 运行环境与依赖未变（Python ≥ 3.12；可选 `[semantic]`）。

## 验证

- 新增阶段 A 回归 `tests/test_eighth_round_review.py` 与阶段 B 性能/ spike 测试（`tests/test_eighth_round_perf_*.py`、`tests/test_spike_tools.py`）。
- 全量门禁 `bash scripts/check.sh`（含新增第 ⑥ 步性能基准门槛）通过。
