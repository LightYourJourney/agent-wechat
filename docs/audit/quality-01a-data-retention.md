# 01-A：索引销毁可能导致人工数据永久丢失

基线：fb34cbb（0.6.1）。范围：`purge --index` / `purge --all`、索引损坏类错误提示、人工数据的导出与恢复。

## 发现

| # | 外部审查结论 | 结论 | 证据 / 处理 |
|---|---|---|---|
| 1 | `index.db` 含人工数据，`purge --index` 预览只讲向量重建耗时 | **已复现并修复** | 修前 `Artifact("index", …, "重建 ≈2.5–3 小时（68 万向量）")` 是预览里 index 行的全部风险说明；`--yes` 直接执行路径没有任何关于人工记录的输出。修后预览与 `--yes` 都列出人工记录的种类与数量 |
| 2 | 不可重建 / 部分可重建数据没有盘点 | **已复现并修复** | 核实出的清单见下表；比审查列的多两类：「微信里已删除、只剩索引一份」的消息（`messages.source_gone_at`）与机器识别的 OCR/ASR（需 `media/` 原文件 + 引擎，只能部分重算） |
| 3 | 读取失败可能被报成 0 | **不成立于旧代码（旧代码没有盘点），新代码按「未知」设计并有测试** | `retention.inventory` 三态：文件不在 → `present=False`；表 / 列不在 → 0；任何 sqlite/OS 失败 → `None`（展示「未知」）。单项失败不连累别项；整库读不出全部未知并带原因。变异验证：把 `None` 改成 `0` 测试变红 |
| 4 | 异常提示建议删索引 | **已复现并修复** | 全仓 grep 到 9 处：`store.index_unavailable`、`search`（2）、`vector.connect`、`usecases/chat.py`（4）、`usecases/media.py`、`purge._item`、`usecases/memory.py`、`purge.plan_chat/verify_chat`、`exclusions.standalone`（建议删排除清单，同样会让已销毁内容复活）。除下面「剩余」三处外全部改为 `errors.INDEX_REPAIR_HINT`（单一文案：先别删 → `purge --index` 是数据销毁 → 先 `manual export` → 确认再销毁 → `manual import`）；结构不全只需重跑 `export`（`connect()` 的 CREATE IF NOT EXISTS 自愈），文案明说不要为此 purge |
| 5 | 三种行为没有区分 | **已修复** | `retention.BEHAVIORS`（索引修复 / 索引重建 / 数据销毁）进预览与 USAGE / DATA_MODEL |
| 6 | 缺可验证的本地导出恢复 | **已实现** | `agent-wechat manual export / verify / import`，见下 |

### 盘点（`retention.CATALOG`，单一事实源）

- **不可重建**：`fact_claim`（候选 / 已确认 / 争议 / 已撤回 + 备注子集）、`fact_evidence`、`derived_text` 的 `edited` 与 `deleted` 行、`derived_tombstone`。
- **只能部分重建**：`messages WHERE source_gone_at IS NOT NULL`（及连带的 parts / 辅助文本 / 向量）、`derived_text` 的 `auto` 行。
- **可重建**：其余全部表（消息与 FTS、载荷、向量、水位线 / 游标 / 同步终态 / 名册）。
- **另一个文件**：`exclusions.db`（不可重建；`--index` 不动，`--all` 删，原有逻辑保留）。
- 没有找到其他人工列：`display_names` 来自 `contact.db` 名册，`sync_state` 是诊断面，`media_refs` 可重扫。
- 门禁：`tests/test_retention.py::test_every_index_table_is_classified`（新表不分类就红）、`test_backup_columns_match_real_schema`（备份列与真实 schema 逐列对账）。

## 修改

- 新模块 `src/agent_wechat/retention.py`：分类目录、只读盘点（`mode=ro`）、预览 / 执行 / 删后汇总文案、人工数据导出 / 校验 / 恢复。
- `purge.py`：`PurgePlan.manual`（`--index` / `--all` 时盘点，预览与执行共用同一份计划）；index 行的重建代价不再把销毁说成重建；`_item` 的损坏提示。
- `cli.py`：`_render_plan` 追加盘点块与三种行为；`cmd_purge` 在 `--yes` 删前印同一块（stderr），删后在 index.db 确已不在时印「已永久删除的人工记录（删前盘点）」；新增 `manual` 子命令；`--index` 帮助文案。**只提示、不拦、不退出码变化**——`--yes` 是明确授权。
- `errors.py`：`INDEX_REPAIR_HINT`、`ManualBackupError`。
- 其他提示改文案：`store.py`、`search.py`、`vector.py`、`exclusions.py`、`usecases/chat.py`、`usecases/media.py`。
- 文档：USAGE §7（purge 风险块 + `manual` 一节）、§9；DATA_MODEL §9、§15（分类表、备份格式、不拆库结论）；SECURITY、FAQ、TROUBLESHOOTING、ARCHITECTURE、TOOLS、CONTEXT。

### 导出 / 恢复设计

- 文件：JSON，`0600`，`private.atomic_write`（原子、不跟随符号链接），不覆盖已有文件，拒绝落进微信容器；含 `counts` 与 `sha256`（对 `{format, version, tables}` 规范化 JSON，同数据同校验和）；写完按导入同一套校验重读，读不回来删文件并报错。读不出索引则不写文件、提示先复制留底。
- 范围：四张人工表（`derived_text` 只含 `edited` / `deleted`）。`exclusions.db` 不进备份（保持独立文件；文档说明）。
- 恢复：先完整校验（格式 / 版本 / 表集合 / 列集合 / 值类型 / 非空列 / 状态取值 / 计数 / sha256），不符一行不写；一个 `BEGIN IMMEDIATE` 事务，失败整体回滚；幂等（第二次全是 identical）；不覆盖现有人工记录，只把 `auto` 升级成人工版本；**尊重排除清单**（被 `purge --chat` 销毁的会话不被备份带回；证据全被销毁的主张落成 `retracted`，与 `store.delete_chat` 同口径）；`tasks.claim("manual_import")` 与 purge 双向互斥。
- **销毁不留副本**：销毁路径不写任何备份；`test_destroy_does_not_leave_a_copy` 在 `--all` 后扫整个 tmp 树，找不到人工文本。备份只在用户显式 `manual export` 时产生。

## 是否拆库：**本轮不拆**

理由（证据在仓库里，不是推断）：
1. 跨库原子性已是已知痛点：`store.connect()` 的 docstring 记录了 index.db + exclusions.db 两个 WAL 文件的跨库提交不保证崩溃原子，purge 为此要「两段式 + 重派生」。再拆一个人工库，`purge --chat` 要在一个事务里同时改 messages / derived_* / fact_*，会把同样的问题扩到最核心的删除路径。
2. 人工表与消息表有大量同事务联动：`derived._insert` 的单语句排除 / 墓碑判据、`set_claim_status` 的证据 JOIN messages、`add_claim` 的证据校验、FTS 触发器（`derived_fts`）、`secure-delete` 配置。拆库后这些全部要改成跨库 ATTACH 查询。
3. 迁移要满足版本化 / 幂等 / 中断恢复 / 升级前检查 / 校验 / 回退 / 与排除清单兼容共七项，而收益只是把「`purge --index` 误删人工数据」变成「默认不删」——这个风险用盘点预览 + 删前提示 + 一键备份已经可以把「不知情的丢失」降到零；用户明确要销毁时，`--all` 仍然必须删人工库。
4. 没有找到「现有流程无意丢失人工数据」的证据：丢失只发生在用户显式 `purge --index` / `--all`，或照着错误提示去销毁——后者本分块已修。

何时重新评估：出现不经 purge 的丢失路径、人工表规模显著增长，或需要自动备份。届时应单独立 ADR。

## 测试

- `tests/test_retention.py`：40 条（分类门禁、盘点三态与单项失败、预览 / `--yes` 的风险块与数量一致、读不出显示未知、已有排除清单仍报「保留」、销毁后无副本、提示措辞、导出 0600 / 校验和 / 不覆盖 / 容器闸、往返、幂等、`auto` 升级与保留现状、排除清单尊重、证据被销毁、篡改 / 版本 / 多列 / 少行拒绝且不建库、整体回滚、与 purge 互斥、CLI）。
- 变异验证（8 个）全部被杀：计数失败改 0、去掉排除检查、去掉写入、去掉证据撤回、去掉 sha256 校验、去掉主张会话排除、升级条件放宽、备份范围放宽。（过程中发现并修了测试自己的一个缺陷：多个篡改用例共用同一文件名，sha256 变异曾存活。）
- 命令与结果见本文末「验证」。

## 剩余风险 / 延期

1. **三处旧提示未改**（属 01-C 的函数，按分工未动）：`usecases/memory.py::purge_chat_targets`（hint「库损坏时先 purge --index 删掉再重跑 export」）、`purge.py::plan_chat`、`purge.py::verify_chat` 各一处同样的说法。合并时改为 `errors.INDEX_REPAIR_HINT`，并删掉 `tests/test_retention.py::_PENDING` 的豁免。
2. `purge --parts` / `--extras` 删的是可重建载荷表，但对 `source_gone` 的消息，重扫读不到微信源，那部分载荷实际是「部分可重建」。本分块只处理 `--index` / `--all`，未在这两个范围的预览里加提示。
3. `purge --media` 的「导出物可能已缺失」原本就在计划表里，未改。
4. `retention.inventory` 对符号链接 / 容器位置的 index.db 只读读取（与销毁计划的闸门一致：真正删除前仍由 `execute` 拒绝）。
5. 备份不含 `exclusions.db`；`purge --all` 之后恢复备份不会恢复排除清单（被销毁会话的墓碑），符合「全清就该什么都不剩」。

## 验证

- `.venv/bin/python -m pytest tests -q`（全量，最后一次编辑之后）：`3427 passed, 9 deselected in 331.09s`。
  首轮全量曾有 2 条红：`test_cli.py::test_purge_dry_run_spells_out_the_unrebuildable_exclusion_count`（判据按「不可重建」四个字，预览现在合法出现它，改为判「条排除随之失效」并保留 `--index` 不得声称清单失效）、`test_errors.py::test_all_project_errors_share_one_base`（名册补 `ManualBackupError`）。
- `.venv/bin/ruff check --select F src spike`：通过。
- `.venv/bin/pyright src/agent_wechat/{retention,cli,purge}.py`：0 errors。
- `python scripts/check_import_cycles.py`：无环。`scripts/check_vulture.py`：无基线外候选（`Backup.created_at` / `schema_version` 由 `manual verify` 输出使用）。
- 提交钩子（`check.sh --fast` + 密钥扫描）均通过，未用 `--no-verify`。
