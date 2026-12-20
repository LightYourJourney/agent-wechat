# PHASE 01 — 数据完整性与不可恢复数据保护（汇总）

基线：fb34cbb（0.6.1）。本阶段分两块并行实施，细节见两份分块报告：

- [quality-01a-data-retention.md](quality-01a-data-retention.md)：01-A 人工数据保护
- [quality-01bc-artifact-scope.md](quality-01bc-artifact-scope.md)：01-B 账号级产物定位、01-C 清理账号范围

## 结论

| 编号 | 外部审查结论 | 核实结果 | 处理 |
|---|---|---|---|
| 01-A | `purge --index` 预览只讲向量重建耗时，人工数据（人工 OCR/ASR、事实主张/证据、墓碑等）会被永久删除 | 成立 | 新增 `retention.py` 数据分类与重建能力单一来源；`purge --index/--all` 预览与 `--yes` 直接执行都列出会丢的人工记录种类与数量，读不出显示「未知」；区分索引修复 / 重建 / 销毁；全仓「删索引当修复」的提示改为 `errors.INDEX_REPAIR_HINT`；新增 `manual export / verify / import` |
| 01-A | 是否拆分人工状态与可重建索引 | 评估后本轮不拆 | 理由与重新评估条件见 01a 报告 §6 |
| 01-B | 双账号同联系人导出产物互相覆盖 | 成立（HTML/MD/媒体/朋友圈/总目录均复现） | ADR-0004：`artifacts.py` 唯一路径来源，`{out}/acct-<哈希16位>/{chat_md5}/…`；旧布局不读不改不删，只提示 |
| 01-C | `purge --chat --account` 只用于解析，实际清理覆盖所有账号 | 成立（问题在 `purge_chat_targets`） | 默认单账号；跨账号须显式 `--all-accounts`；dry-run / `--yes` / `--undo` 同一范围 |

合并时收口：01-A 留给 01-C 函数（`purge_chat_targets`、`plan_chat`、`execute_chat`、`verify_chat`）与
`usecases/chat._index_unavailable` 的旧「先 purge --index 删掉再重跑」提示统一改为 `errors.INDEX_REPAIR_HINT`，
`tests/test_retention.py` 的豁免清单删除，守卫测试对全仓生效。

## 验收覆盖

双账号同联系人、双账号同会话不同正文、多种导出格式交错、旧目录升级（只提示不迁移）、无索引但有历史产物、
含人工编辑的索引、已确认事实记忆、已删除派生文本、已有排除清单、预览与实际计划一致——均有合成数据回归测试
（`tests/test_retention.py`、`tests/test_account_scoped_artifacts.py` 及改写的 purge 测试）。
「迁移中断」不适用：本阶段未做存储迁移（未拆库、未自动搬旧产物）。

## 遗留

- 升级后旧布局导出在新位置不可见，重导会再写一份；没有自动迁移命令（不猜归属的代价），`status` 也尚未提示旧布局。
- `purge --parts` / `--extras` 对源库已删除的消息实际只能部分重建，预览未提示。
- `purge --media/--moments/--all` 仍按整棵树清理（跨账号），文档已写明。
