# Quality 10：独立终审 A（数据完整性与多账号隔离）修复

审查对象 `fb34cbb..eb08936`；清单 7 条。每条先用复现脚本 / 最小用例独立核实，成立的先写红的回归测试
（`tests/test_final_review_a.py`，合成数据、全在 tmp），再修。全部 7 条成立。

| # | 级别 | 结论 | 修复 |
|---|------|------|------|
| 1 | P1 | 成立：`media/acct-x` 是指向微信容器的符号链接时，`purge --chat` 删进容器（复现：容器内文件被删） | `purge._check_export_dir_is_sane`：对每个待删会话目录调 `private.container_verdict`（True / None 都拒绝）+ 拒绝父级账号目录是符号链接；`plan_chat`、`_execute_chat_locked` 两处都查（执行侧在任何墓碑 / 删除之前）。**只补不放**：根闸门、`_escaping_links`、硬链接闸门原样 |
| 2 | P1 | 成立：单键判据让「备份后在微信删除、重导回不来、没有墓碑」的键复活（人工 OCR 正文回到 `derived_text` / `derived_fts`、证据回到 `fact_evidence`） | 见下「统一判据」 |
| 3 | P1 | 成立：整会话判据把销毁之后新建的合法主张（含其证据）全部当作已销毁 | 同上 |
| 4 | P2 | 成立：重跑计数全 0 不删 ANN，核查却无条件查残留，永久 ❌；零计数目标撞陈旧 ANN 被报成本次残留 | 执行侧条件改为 `any(counts) or ann_residue(...)`（`_ann_residue_left`，与核查同一个 `vector.ann_residue`） |
| 5 | P2 | 成立：`--all-accounts` 漏掉已不在微信目录、索引与排除清单里也没有的账号的导出目录，核查报干净；`Path.exists()` 吞悬空链接 / EACCES | 新增 `purge.unlisted_namespace_dirs`（枚举 `media/acct-*/<md5>`），`ChatPlan.other_namespace_dirs` 只在 `--all-accounts` 授权下进删除面、核查与（若列着该会话的）各自总目录页；计划表单列「其他账号目录」；无索引分支同步。`purge_chat_targets` 与 `plan_chat` 的存活判据改用 `name_there`，EACCES 翻成 `PurgeRefused` |
| 6 | P2 | 成立：整数 `chat_id` / `msg_key` → 裸 `AttributeError`；`counts` 多非数字键 → 裸 `ValueError`；字符串 `created_at` 通过校验；孤儿证据被写入 | `BackupTable.ints / nums`（与真实表列亲和性逐列对账的测试）；`counts` 只认已知四表且为整数（bool 不算）；导入时证据 `claim_id` 须在备份或索引中，否则 `skipped_orphan`（**跳过并计数而非整体报错**：避免已存在孤儿证据的旧索引导出的备份无法导入；`load_backup` 不查索引，故 `manual verify` 仍判有效，这是它「不碰索引」的定义） |
| 7 | P2（推断） | 成立：计划表印旧 `media/index.html`「不会删除」，核查 `legacy_untouched` 只含目录 | `verify_chat` 在非 `--all-accounts` 时重算旧总目录页，仍列着该会话且名字还在就并入 `legacy_untouched` |

## 统一判据（#2 + #3）

核实墓碑表字段：`exclusions.excluded(msg_key, account, chat_md5, excluded_at)`，`excluded_at` 是 `purge --chat` 写墓碑
时的 `time.time()`（秒）；`msg_key` 第 5 段是消息 create_time（秒），4 段旧键没有。审查建议的时间判据可行，原样采用，
实现于 `retention._Destroyed`（唯一实现，`import_manual` 的主张 / 证据 / 派生文本 / 派生墓碑 / 「证据全灭 → retracted」都走它）：

- 键有墓碑（含 4 段旧墓碑，沿用 `exclusions.is_excluded`）→ 已销毁；
- 否则该会话有墓碑（`exclusions.last_excluded_at`，与 `count_chat` / `remove_chat` 同一前缀谓词）且键的 create_time ≤ 该会话
  最晚 `excluded_at` → 已销毁；4 段旧键按已销毁处理；
- 主张：`chat_id` 非空且 `created_at` ≤ 该会话最晚销毁时刻 → 已销毁；
- 每会话销毁时刻在一次导入内只查一次（导入是单写事务、与 purge 互斥，墓碑不会变）。

两个性质都有测试：**被销毁的数据不会被带回**（`test_import_does_not_resurrect_…`、`test_import_respects_exclusions`、
`test_destroyed_judgement_boundaries` 的边界：create_time 恰等于销毁时刻算已销毁；4 段旧键）；**未被销毁的人工数据能恢复**
（`test_import_keeps_claims_and_derived_created_after_the_purge`：销毁之后新建的主张 / 证据 / 人工 OCR 恢复，同会话销毁之前的不恢复；
别的会话与没有墓碑的会话不受影响）。

已知取舍：判据依赖 `excluded_at` 与消息时间同一时钟。销毁之后才到、但 create_time 早于销毁时刻的消息（同步滞后）上的人工数据会
被当作已销毁而不恢复——取「宁可少恢复、不复活被销毁的内容」的保守侧；用户可 `purge --chat <会话> --undo` 解除墓碑后再导入。

## 复现脚本说明

`~/.cache/aw-qa/review-A-scripts/` 重跑：r1 / r2 / r3 / r4 / r5 转为符合预期。`r6_overskip.py` 的时间线是合成的（消息与主张的
时间在 2023，而 `purge` 写墓碑用的是真实当前时间），在新判据下它仍会判「销毁之后」不成立；回归测试里把 `excluded_at` 显式
定在消息与主张之间来表达真实时间线（`_set_purge_time`）。

## 改动

`src/agent_wechat/purge.py`、`retention.py`、`exclusions.py`（`last_excluded_at`）、`usecases/memory.py`、`usecases/foreground.py`、
`cli.py`（计划表一行、导入标签一条）；文档 USAGE / DATA_MODEL / SECURITY / ADR-0004（新增 §5 修订）/ quality-01bc 剩余风险 #2
（标记已修）；测试 `tests/test_final_review_a.py`（24 条）。

## 验证

- `.venv/bin/python -m pytest -q`（全量，最后一次编辑之后）：`3814 passed, 9 deselected`。
  中途一次全量红 1 条：`test_cli.py::test_purge_chat_reports_an_undeletable_export_dir_and_exits_1`——它固化了「计划侧走 `exists()`、
  悬空链接显示『不存在』」这条有意保留的不对称；我曾顺手把 `plan_chat` 的存活判据也改成 `name_there`，违背了该裁决，已撤回
  （只改 `purge_chat_targets` 的目标解析那一处，审查点名的就是它）。
- `.venv/bin/ruff check --select F src spike`：通过；`.venv/bin/pyright`（改过的 6 个 src 文件）：0 errors；
  `scripts/check_import_cycles.py`：运行时无环（`usecases/memory.py` 惰性 `from .. import purge`，计入「函数内惰性边」）。
