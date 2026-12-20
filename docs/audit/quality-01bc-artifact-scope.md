# 质量审计 PHASE 01-B / 01-C：产物按账号分目录；purge --chat 的账号范围

范围：计划 §四 的 01-B（多账号导出文件相互覆盖）与 01-C（清理操作的账号范围）。
设计决定见 [ADR-0004](../adr/0004-account-scoped-artifacts.md)。全部测试用合成数据。

## 发现

### 01-B-1 会话 HTML / MD 被另一账号覆盖 —— 已复现并修复
`chat_export` 写 `{out}/{chat_md5}/chat/index.{html,md}`，`chat_md5 = md5(chat_id)` 与账号无关。
复现（`tests/test_account_scoped_artifacts.py::test_chat_export_of_the_same_contact_in_two_accounts_does_not_overwrite`，
修复前红在「两个账号写到了同一个文件」）：A 先导、B 后导，两次的 `files` 是同一批路径，A 的正文被原子替换。
修复：产物落 `{out}/{acct-<16hex>}/{chat_md5}/chat/…`。交错格式（A html → B md → A md → B html）各自的文件里只有自己的正文。

### 01-B-2 媒体（图片/视频/语音/贴纸）共享目录 —— 已复现并修复
同一路径布局；`already()` 把 B 的同名产物当成「A 已导出」跳过（B 的图根本没写），`exported_path` 把一个账号的文件报成另一个账号的
`exported`。复现：`test_media_export_of_two_accounts_writes_separate_files`、`test_media_status_only_sees_the_asking_accounts_exports`。
修复：`export_media` 的 `_ExportState.out_root` 改为账号根；`exported_path(out_root, *, account, …)` 只在该账号目录里找。

### 01-B-3 朋友圈 —— 已复现并修复
`moments/index.html` 与 `moments/media/…` 没有账号维度，两账号导出互相覆盖整页。复现：`test_moments_export_of_two_accounts_does_not_overwrite`。
修复：页面与媒体（含评论表情 / 图片）落 `{moments}/{ns}/…`，`sns_media` 不用改（它只认传进来的根）。

### 01-B-4 会话总目录页混账号 —— 已修复
`chat index` 现在按账号出页 `{out}/{ns}/index.html`，枚举 `{out}/{ns}/*/chat/index.*`；另一账号的同名会话不混入、不覆盖。
没有任何账号目录时仍零依赖直接返回（不解析账号、不碰索引库）。

### 01-B-5 旧布局 —— 明确行为，不猜、不碰、要提示
- 读：`exported_path`、`message_media`、`chat index` 只看新布局；旧 `{out}/{32hex}/`、`{out}/index.html`、`moments/index.html|media` 不被当成任何账号的产物。
- 提示：`message_media` / `chat_export` / `chat index` 在 `degraded`（`capability=legacy_artifacts`）、`media export` / `moments export` 在报告 `degraded` 里提示一次；
  文案只带 md5 目录名，不带绝对路径，并给出手工归属命令 `mv <导出根>/<md5> <导出根>/<账号目录>/`（账号目录名直接给出）。
- 写：从不写、改、删旧目录（`test_legacy_dir_is_not_read_not_modified_and_is_announced`、`test_chat_index_and_moments_announce_legacy_and_never_touch_it`）。
- purge：见下。

### 01-C 清理范围 —— 已复现并修复（核实成立）
`usecases.purge_chat_targets` 只把 `--account` 交给 `ChatContext(account).resolve(...)` 解析联系人，随后取「索引 / 排除清单里持有该会话的**所有**账号」
各一条 target；`plan_chat` / `execute_chat` / `verify_chat` / `undo_chat` 都只忠实处理 targets，所以 `purge --chat X --account A` 会把账号 B 的行、
向量、墓碑、导出物也一并销毁（不可逆），用户以为只动了 A。原测试 `test_purge_chat_targets_fans_out_over_every_account_with_the_chat` 把这一行为固化为设计。

新语义（单一入口 `purge_chat_targets(contact, account, *, all_accounts=False)`，CLI `--all-accounts`）：

| | 联系人解析 | 清理范围 |
|---|---|---|
| 缺省 | 当前登录账号 | 仅当前账号 |
| `--account A` | A | 仅 A |
| `--all-accounts`（可与 `--account A` 同用，A 仅决定通讯录） | 当前 / A | 持有该会话的全部账号（索引、排除清单、磁盘上有账号目录的）+ 旧布局目录 |

- 范围之外的账号：每条 target 带 `other_accounts`，计划表点名「另外 N 个账号也有数据，不在本次范围内、一个字节不动；要一并销毁请加 --all-accounts」。
- dry-run 与 `--yes` 走同一条 `purge_chat_targets → plan_chat`，范围由构造一致；`--undo` 同一入口，只解除被选账号的墓碑（`test_undo_only_releases_the_selected_account`）。
- 任务注册表痕迹（`forget_chat_traces` / `chat_trace_residue`）按账号过滤：单账号清理不剔别的账号的任务记录，核查不把它们当残留。
- 旧布局目录（`media/<md5>`、`media/index.html`）：单账号清理**不删**，计划表单列「旧布局 … 不在本次范围内，不会删除」，核查以 ℹ️ 提示且不算失败；`--all-accounts` 才进删除面（含逃逸链接 / 硬链接闸门）。
- 不再回 `account=""` 的占位 target：被选账号恒存在，索引无行时各项计数为 0、导出物目录照样进计划；全 0 计数的账号不调 `drop_ann`（不无谓作废 ANN）。

## 修改（要点）
- 新增 `src/agent_wechat/artifacts.py`（路径规则唯一来源：`account_namespace` / `account_root` / `chat_dir` / `index_page` / 旧布局识别与提示）、ADR-0004。
- `media.py`：`exported_path` 加 `account` 参数（实体 `_exported_in`），`export_media` 以账号根为 `_ExportState.out_root`，`_discard_if_purged_meanwhile` 删账号目录里的会话目录。
- `usecases/chat.py`（仅产物路径：`chat_export` 的 `view.out_dir`、`chat_index` 整个重写为按账号）、`usecases/media.py`、`usecases/moments.py`、`usecases/_core.py`（`legacy_degraded`）、`derived.py`（传 `account`，一行）。
- `purge.py`（只动 chat 相关：`ChatPlan.index_pages / legacy_dirs / legacy_index_page / include_legacy / other_accounts`、`chat_export_dir(account, chat_id)`、`index_page_listing(account, …)`、`plan_chat(…, include_legacy)`、`_remove_export_dir`、`verify_chat`、痕迹按账号）、`usecases/memory.py`、`usecases/foreground.py`、`cli.py`（`--all-accounts`、范围/旧布局渲染）。
- 文档：USAGE / TOOLS / DATA_MODEL / SECURITY / FAQ / TROUBLESHOOTING / ARCHITECTURE 同步。未改 CHANGELOG / 版本号 / README。

## 对现有测试的处理（新契约替换）
所有「`out / chat_md5 / …`」断言改为 `acct_root(out, account) / chat_md5 / …`（`tests/helpers.py::acct_root`），保留它们原有的保护点。替换的**设计性**用例：
- `test_purge_chat_targets_fans_out_over_every_account_with_the_chat`：固化了「`--account` 只管解析、清理跨账号」→ 改为 `…_are_scoped_to_one_account_unless_all_accounts_is_asked_for`。
- `test_plan_chat_shares_one_export_dir_across_accounts` / `test_purge_chat_plan_counts_a_shared_export_dir_once`：固化了「跨账号共享同一个 `media/<md5>/`」→ 改为每账号一个目录、各自计体积、单账号清理不动另一个。
- `test_chat_index_does_not_need_account_resolution_without_index`：账号目录需要账号才能定位 → 改为「显式账号 + 无索引仍回落 md5；没有账号目录时仍零依赖」。
- `test_chat_index_wechat_not_running_and_empty_index_falls_back_to_md5`：无账号可确定时现在报 `AccountNotFound`（提示 `--account`）；显式账号时仍回落 md5。
- `test_execute_chat_empty_account_does_not_drop_ann`：不再有 `account=""` target，判据改为「全 0 计数的账号不碰 ANN」。
- 按「静默通过」排查：`_export_one`（truncated 用例）、`test_a_purge_during_the_export_does_not_leave_media_behind`、sticker 过大用例等 `assert not path.exists()` 类断言，原本指向旧路径会空转为真，已逐个改到账号目录。
- `tests/cli_defaults.json` 快照更新（新增 `--all-accounts`）。

新增 `tests/test_account_scoped_artifacts.py`（18 条）：命名空间性质；HTML/MD 双账号、交错格式；总目录页；媒体状态与导出；朋友圈；旧布局不读不改要提示；purge 默认单账号 / `--all-accounts` / dry-run 一致 / undo 范围 / CLI 范围可见。

## 测试结果
- 基线（改动前）`pytest tests/ -q`：3384 passed（3 个 vulture 失败系新文件未接线时的中间态）。
- 改动后全量：`3399 passed, 2 failed`（`test_container_out_gate::…moments_export_writes_into_plain_tmp_dir` 与由它引起的 `test_b_mapping`）→ 修正后这两个及 `test_media / test_vulture_gate / test_regress_security_gates / test_core_layering` 单独重跑通过；新增测试文件 18 passed。
  最终全量结果见主代理汇总（本报告提交后再跑一次）。
- `ruff check --select F src spike`：All checks passed；`pyright`（改过的 src 文件）：0 errors；`scripts/check_import_cycles.py`：无环。

## 剩余风险 / 延期
1. **既有导出需手工归属**：升级后旧产物在新位置「看不见」（`message_media` 报 `exportable`，重导会再写一份、占双倍磁盘）；这是「不猜归属」的代价，提示里给了 `mv` 命令。
2. `--all-accounts` 只能映射到「索引 / 排除清单里持有、或 `XWECHAT_FILES` 下仍有账号目录」的账号；既不在索引也不在微信目录里的已卸载账号，其 `acct-…` 目录无法由名字反推（哈希单向），只能用 `purge --media`（整棵树）清。
3. `purge --media / --moments / --all` 仍是整棵树（天然含全部账号与旧布局），计划表文案未改（`--index/--all` 预览文案归另一代理）。
4. `MediaReport.out_dir` / `message_media.out_dir` / `export_moments.out_dir` 现在是**账号目录**（不是 `--out` 本身）；依赖「`out_dir == --out`」的外部脚本需要适配（TOOLS.md 已写）。
5. `chat index` 在「有账号目录、微信未运行、索引无账号、未给 `--account`」时报错（以前会按 md5 回落）。
6. `status` 未增加旧布局提示（只在导出 / 定位 / 总目录页 / 朋友圈路径上提示）；未提供自动迁移命令（刻意）。
7. 与其他分块的冲突面：`purge.py`（chat 区域）、`cli.py`（purge --chat 的渲染与 parser 的 `--account/--all-accounts` 行）、`usecases/chat.py`（`chat_index` 整段、`chat_export` 的 `view.out_dir` / degraded 两处）、`tests/cli_defaults.json`。
