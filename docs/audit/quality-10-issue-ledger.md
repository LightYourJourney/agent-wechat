# 0.7.0 质量审计问题台账

总报告见 [QUALITY_REVIEW_FINAL.md](QUALITY_REVIEW_FINAL.md)。

范围：`docs/audit/quality-*.md` 全部阶段报告 + 终审 A / B 原始清单（不入库；修复报告见 quality-10-review-a-fixes.md、quality-10-review-b-fixes.md） + 终审 D 修复提交 `22277d4` + 主代理任务清单。
基线 `fb34cbb`（0.6.1），分支 `fix/comprehensive-quality-improvement`。

## 阅读说明

- **处理状态**只用六类：已复现并修复 / 已修复且原有实现已覆盖 / 无法复现 / 外部审查结论不成立 / 延期处理 / 需要真机验证。类别后带「（待核）」表示报告没有明说、归类是依据报告措辞做的最接近判断。
- **严重度**：只有终审 A/B 清单给了 P1/P2，其余阶段报告没有分级，写「—」。
- **提交**：报告正文给了哈希的照抄（Phase 04）；其余哈希来自 `git log` 对提交信息的核对，括号内是该阶段合并提交；无法对应到单个提交的写「见阶段合并提交」。
- **「已修复且原有实现已覆盖」**包含两种：原实现已正确、只补了测试；或只改了文档。纯文档改进（非缺陷）也归这类，并在问题栏注明「文档」。
- **报告内部前后不一致的两处，按最终结果归类并在备注里写明**：04-A5 / 04-B4 / 04-A6（Phase 04 记延期，已被 Phase 05 / 终审 B 修复）；07 剩余风险 #1 / #2（Phase 07 记未改，已被 `f14e77b` / `b871edf` 修复）。
- 终审 D 没有独立的原始清单文件，R-D 各行取自提交 `22277d4` 的提交信息与 diff。
- 表 A（基线 E-01…E-21）是汇总映射，表 B 是逐条细项，表 C 是基线 D-01…D-15 已记录债务。三表分别计数，不相加。

---

## 表 A：基线待验证问题（quality-00-baseline §7.1）→ 最终结论

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| E-01 | `purge --index/--all` 会永久丢人工数据，预览只讲向量重建；读失败可能报空；提示建议删索引；缺导出恢复 | — | 已复现并修复 | 见 01A-1…01A-8；拆库一项评估后不做（01A-7 延期） | a2d1ce3、16a1ab7（合并 3c1d068） |
| E-02 | 多账号同联系人导出产物按 chat_md5 共享、互相覆盖 | — | 已复现并修复 | 见 01B-1…01B-5；`tests/test_account_scoped_artifacts.py`；ADR-0004 | dbcc397（合并 a0ad36f） |
| E-03 | `purge --chat --account` 只用于解析，实际清理覆盖多账号 | — | 已复现并修复 | 见 01C-1；终审 A#1/#4/#5/#7 后续补强 | e0e76d7（合并 a0ad36f）、6d6523f |
| E-04 | `PID_TTL`/`ACCOUNT_TTL` 缓存导致切号后仍答旧账号；长任务需固定账号 | — | 已复现并修复 | 见 02-A1、02-A2；`tests/test_account_switch.py` | 8c90dc8（合并 5b1bec3） |
| E-05 | 空串 / 空列表扩大操作范围（含 `purge --chat "" --media --yes` 清空整棵 media） | — | 已复现并修复 | 见 02-B1；`tests/test_param_scope.py`（修前 31 例红） | 1675c96（合并 5b1bec3） |
| E-06 | `index_ready()` 只判整表，无法区分未导入 / 无匹配 / 不可用 / 构建中 / 不完整 | — | 已复现并修复 | 见 02-C1；`tests/test_index_state.py` | 667895b（合并 5b1bec3） |
| E-07 | WebUI 不使用后端 `current`，切号后账号显示与查询可能不一致 | — | 已复现并修复 | 见 02-D1；`tests/test_webui_default_account.py`（修前 10 例红） | fe76ce9（合并 5b1bec3） |
| E-08 | 101 条同词消息 `limit=100` 报 `truncated=false`，候选窗口去重数被当全库命中数 | — | 已复现并修复 | 见 03-A1…A5；`tests/test_retrieval_window.py` | 5856f71（合并 1d19e9b） |
| E-09 | 仅 OCR/ASR 命中时 MCP 去掉 sources，模型误认为聊天原文 | — | 已复现并修复 | 见 03-B1；`tests/test_retrieval_provenance.py` | 5856f71（合并 1d19e9b） |
| E-10 | FTS5/LIKE/短词一致性、Unicode 折叠、同秒排序、短键/完整键、ANN、清理后重建等一致性普查 | — | 已复现并修复 | 见 03-A5、03-C0…C10：发现并修 3 处（同秒排序、FTS 失同步、向量落后无提示），其余已覆盖；短键歧义延期 | 5856f71、b94e168（合并 1d19e9b） |
| E-11 | `fit_axes` 假设尺寸单调，375 个键放得下却只返回 373 个 | — | 已复现并修复 | 见 04-A1、04-A2；`tests/test_mcp_budget_fit_axes.py` | d9c3103（合并 6800563） |
| E-12 | 同一秒 50 条 × 1200 汉字超预算，缺同秒复合游标与单条分段 | — | 已复现并修复 | 见 04-B1…B4；`tests/test_mcp_same_second.py`；ADR-0005 | 2d27eee、03bc346（合并 6800563） |
| E-13 | 工具定义 / instructions 重复约定可精简 | — | 已复现并修复 | 见 05-A1（定义字节 12,473→11,922）；05-A2 不成立 | 8c22ac1（合并 7ceb91b） |
| E-14 | 返回值重复字段、空字段、可推导字段 | — | 已复现并修复 | 见 05-B1、B2、B4；05-B3 私聊省略 sender 未经真实模型评测（需要真机验证）；05-B5 评估后不做 | 8c22ac1（合并 7ceb91b） |
| E-15 | `bench_media_budget` 457 次整份渲染；账号识别 / 联系人解析 / 连接创建等重复调用 | — | 已复现并修复 | 见 05-C1（−33%，门槛 600 未动）；05-C2/C3 延期；05-C4/C5 不成立 | 380e0ca（合并 7ceb91b） |
| E-16 | `wechat-reply` skill 首次固定读 50 条 | — | 已复现并修复 | 见 05-D1（1,994→598 token，调用数未降） | 8c22ac1（合并 7ceb91b） |
| E-17 | 七个大模块的内聚 / 耦合 / 重复 / 长函数分析 | — | 已复现并修复 | 见 06-R1…R4（4 个重构）与 06-B*、06-N*（其余评估后不做 / 延期）；ADR-0006 | 457b68e、1a60413、3f761df、8db6864（合并 eb08936） |
| E-18 | SQLite / 任务 / 资源可靠性与故障注入 | — | 已复现并修复 | 见 07-D1…D3 修复；07-R1…T2 核对无缺陷；`tests/test_reliability_07.py` | 3768c7e、4dfece0、8e47aa1（合并 9b8aac1） |
| E-19 | 测试有效性 + 缺 Property/Differential/多账号/升级/中断恢复测试 + CI 缺打包门禁 | — | 已复现并修复 | 见 08-*；旧 schema 逐版本升级链做不了（08-T5 延期）；package job 未在真 runner 跑（08-C3 需要真机验证） | 见 08 各行（合并 fbc63d4） |
| E-20 | 文档与安装体验：README 层次、安装环境区分、升级/卸载/恢复、模板、兼容矩阵、历史数据标注、Issue #1 | — | 已修复且原有实现已覆盖 | 见 09-*（含 09-1 一处代码提示缺陷已修）；4.1.8 / 4.2.x 兼容性未验证（09-10/09-11 需要真机验证） | 3dfde32、688bbe5、d951836（合并 58cb379） |
| E-21 | 发布准备（0.7.0）与四个独立审查视角 | — | 已复现并修复 | 终审 A / B / D 已修（R-A、R-B、R-D）；终审 C 进行中、无报告（见剩余风险 §N-3） | 9403897、b284867；见 R-A/R-B/R-D |

---

## 表 B：阶段细项总表

### Phase 01-A 人工数据保护（quality-01a-data-retention.md）

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| 01A-1 | `purge --index` 预览只讲向量重建耗时，`--yes` 直接执行路径无人工记录提示 | — | 已复现并修复 | `tests/test_retention.py`（预览 / `--yes` 风险块与数量一致）；01a 报告「发现」#1 | a2d1ce3（合并 3c1d068） |
| 01A-2 | 不可重建 / 部分可重建数据没有盘点（另发现两类：源端已删消息、机器识别 OCR/ASR） | — | 已复现并修复 | `retention.CATALOG`；`test_every_index_table_is_classified`、`test_backup_columns_match_real_schema` | a2d1ce3（合并 3c1d068） |
| 01A-3 | 读取失败可能被报成 0（审查所疑） | — | 外部审查结论不成立（待核） | 报告原文「不成立于旧代码（旧代码没有盘点）」；新代码 `inventory` 三态（`None`=未知），变异验证 `None→0` 变红 | a2d1ce3（合并 3c1d068） |
| 01A-4 | 全仓 9 处异常提示建议「删索引当修复」（含 exclusions 提示） | — | 已复现并修复 | `errors.INDEX_REPAIR_HINT`；`tests/test_retention.py` 提示措辞守卫；三处留给 01-C 的函数在合并时收口 | 16a1ab7（合并 3c1d068、a0ad36f） |
| 01A-5 | 索引修复 / 重建 / 销毁三种行为未区分 | — | 已复现并修复 | `retention.BEHAVIORS` 进预览与 USAGE / DATA_MODEL | a2d1ce3（合并 3c1d068） |
| 01A-6 | 缺可验证的本地人工数据导出 / 恢复 | — | 已复现并修复 | `agent-wechat manual export/verify/import`；`tests/test_retention.py` 40 条 + 8 个变异全被杀 | a2d1ce3（合并 3c1d068） |
| 01A-7 | 是否把人工状态拆成独立库 | — | 延期处理 | 报告 §6「本轮不拆」，给出 4 条理由与重评条件（出现不经 purge 的丢失路径 / 人工表规模增长 / 需自动备份时另立 ADR） | 无代码改动 |
| 01A-8 | 01-C 范围函数里 3 处旧「先 purge --index」提示（`purge_chat_targets`、`plan_chat`、`verify_chat`） | — | 已复现并修复 | 合并时统一改 `INDEX_REPAIR_HINT`，删除 `test_retention.py::_PENDING` 豁免，守卫对全仓生效 | 见阶段合并提交（a0ad36f） |

### Phase 01-B / 01-C 产物按账号分目录与清理范围（quality-01bc-artifact-scope.md）

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| 01B-1 | 会话 HTML/MD 被另一账号覆盖 | — | 已复现并修复 | `tests/test_account_scoped_artifacts.py::test_chat_export_of_the_same_contact_in_two_accounts_does_not_overwrite`（修前红） | dbcc397（合并 a0ad36f） |
| 01B-2 | 媒体（图 / 视频 / 语音 / 贴纸）共享目录，`already()` 把 B 的产物当 A 已导出 | — | 已复现并修复 | `test_media_export_of_two_accounts_writes_separate_files`、`test_media_status_only_sees_the_asking_accounts_exports` | dbcc397（合并 a0ad36f） |
| 01B-3 | 朋友圈页面与媒体无账号维度，互相覆盖 | — | 已复现并修复 | `test_moments_export_of_two_accounts_does_not_overwrite` | dbcc397（合并 a0ad36f） |
| 01B-4 | 会话总目录页混入其它账号的会话 | — | 已复现并修复 | `chat index` 按账号出页；`test_account_scoped_artifacts.py` 总目录页用例 | dbcc397（合并 a0ad36f） |
| 01B-5 | 旧布局产物的读 / 写 / 提示行为未定义 | — | 已复现并修复（待核） | 不读不改不删只提示：`test_legacy_dir_is_not_read_not_modified_and_is_announced`、`test_chat_index_and_moments_announce_legacy_and_never_touch_it`；无自动迁移（见剩余风险 §A-1） | dbcc397（合并 a0ad36f） |
| 01C-1 | `purge --chat --account` 只管解析，清理覆盖全部账号（不可逆） | — | 已复现并修复 | 默认单账号 / `--all-accounts`；`test_purge_chat_targets_are_scoped_to_one_account_unless_all_accounts_is_asked_for`、`test_undo_only_releases_the_selected_account`；原固化旧行为的用例已替换 | e0e76d7（合并 a0ad36f） |
| 01BC-X | 旧测试 / 夹具里「路径指向旧布局」导致断言空转（`bench_media_budget` 夹具与非单调复现用例） | — | 已复现并修复 | 报告 §「对现有测试的处理」逐个改到账号目录；夹具修复提交 | a21a2b5 |

### Phase 02 账号选择与操作范围（quality-02-account-scope.md）

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| 02-A1 | 切号后（pid 与账号目录列表不变）60 s 内仍答旧账号；微信退出后 5 s 内答旧 pid | — | 已复现并修复 | `tests/test_account_switch.py`（11 条）；写入 / 导出 / 销毁 / 核对账号前 `invalidate()` 现探 | 8c90dc8（合并 5b1bec3） |
| 02-A2 | 长任务需固定启动时账号 | — | 已修复且原有实现已覆盖 | 报告「原实现本来就如此，属补测试钉住」；`test_account_switch.py` | 8c90dc8（合并 5b1bec3） |
| 02-B1 | 空串 / 全空白 / 空列表被当「不限」而扩大范围（`export_plan`、`build_vector_index`、`months=[]`、CLI `purge --chat ""`、WebUI 空值等） | — | 已复现并修复 | `tests/test_param_scope.py`（41 条，修前 31 例红）；`_core.py` 的 `norm_text`/`need_text`/`split_csv`/`validate_months` | 1675c96（合并 5b1bec3） |
| 02-B2 | 报告列出的「不改」项：`list_contacts(query="")`、`chats(query="")`、`get_task_status("")` 空串等同省略；`keys=[]` 答零条；`before_ts=0` 是值 | — | 已修复且原有实现已覆盖 | 报告 §「不改的（有理由）」；`keys=[]` 与 `before_ts=0` 有固化测试；TOOLS.md 通用约定（文档） | 1675c96（合并 5b1bec3） |
| 02-C1 | `index_ready()` 只看整张 messages 表，账号 C 未导入时空答案无说明；不可读被当空 | — | 已复现并修复 | `tests/test_index_state.py`（15 条）；`usecases.index_state` 六态 | 667895b（合并 5b1bec3） |
| 02-D1 | WebUI 下拉框落在第一个账号，不使用 `current`，迟到响应无二次核对 | — | 已复现并修复 | `tests/test_webui_default_account.py`（11 条，修前 10 例红，node 跑真实页面脚本） | fe76ce9（合并 5b1bec3） |

### Phase 03 检索正确性（quality-03-retrieval.md）

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| 03-A1 | 窗口取满却报没截断：101 条 `limit=100` → `truncated=false` | — | 已复现并修复 | `tests/test_retrieval_window.py`（76 例，条数 0…5000 × limit 1…100）；fb34cbb 上复现输出 `99 99 100 True / 100 100 100 False` | 5856f71（合并 1d19e9b） |
| 03-A2 | `candidates` 是窗口内去重数，易被读成全库命中数 | — | 已复现并修复 | 字段名不变，docstring / TOOLS.md §14 / MCP 描述写明下界语义 | 5856f71（合并 1d19e9b） |
| 03-A3 | `truncated` 混了「命中没给全」与「片段被截短」 | — | 已复现并修复 | 新增 `snippet_clipped`；旧测试 `test_a_clipped_last_snippet_counts_as_truncated` 按新契约改写（语义收窄，见剩余风险 §03-1） | 5856f71（合并 1d19e9b） |
| 03-A4 | `semantic_search` 页取满后没有「是否有下一页」 | — | 已复现并修复 | `test_semantic_search_gives_next_offset_exactly_when_a_next_page_exists` | 5856f71（合并 1d19e9b） |
| 03-A5 | 同秒消息 `ORDER BY ts DESC` 无并列键，稠密短路曾真实乱序 | — | 已复现并修复 | `test_the_dense_hit_shortcut_keeps_the_same_total_order_on_tied_seconds`（恢复旧排序变红） | 5856f71（合并 1d19e9b） |
| 03-B1 | 仅 OCR/ASR 命中时无 sources/ranks，与聊天原文无法区分 | — | 已复现并修复 | `tests/test_retrieval_provenance.py`（11 例）；`matched_in` / `corrected` / 片段前缀；`test_mcp_round8.py` 补断言 | 5856f71（合并 1d19e9b） |
| 03-C0 | FTS5 / LIKE / 短词索引三条路径一致性 | — | 已修复且原有实现已覆盖 | `tests/test_retrieval_consistency.py` ~450 随机查询与独立判据逐条逐序一致（除 03-C1） | b94e168（合并 1d19e9b） |
| 03-C1 | FTS 索引失同步返回空集，而短词索引失同步退回逐行扫描（同词不同长度答案不同） | — | 已复现并修复 | `search.search` ≥3 字也退回逐行折叠扫描，`degraded` 说明；`test_store.py` 旧断言（空集）改写 | 5856f71（合并 1d19e9b） |
| 03-C2 | 导出后未建向量时语义检索搜不到新消息且无任何提示 | — | 已复现并修复 | `degraded: semantic_stale`；`test_retrieval_consistency.py` 向量落后提示 | b94e168（合并 1d19e9b） |
| 03-C3 | Unicode 与大小写折叠（Σσς、ßẞ、İ、全角、组合符） | — | 已修复且原有实现已覆盖 | 差分测试逐条一致，未发现缺陷 | 见阶段合并提交（1d19e9b） |
| 03-C4 | 短键 / 完整键：同会话两分片出现相同 `(local_id, ts)` 时短键歧义，agent 拿不到完整键可换 | — | 延期处理 | 报告「未改」，列入剩余风险 #2；测试固定为「报错不串号」；根治需改 `mcp_budget.for_agent` | 见阶段合并提交（1d19e9b） |
| 03-C5 | 跨分片定位 / 邻居连续性 | — | 已修复且原有实现已覆盖 | `get_context` 用 `(ts, local_id, msg_key)` 全序；一致性测试 | 见阶段合并提交（1d19e9b） |
| 03-C6 | `fuse` 去重与排序稳定性 | — | 已修复且原有实现已覆盖 | 固定种子随机循环：每键一次、分数=ΣRRF、并列确定 | 见阶段合并提交（1d19e9b） |
| 03-C7 | 源端缺失标记 `source_deleted` 三路都带 | — | 已修复且原有实现已覆盖 | 派生一路补了测试 | 见阶段合并提交（1d19e9b） |
| 03-C8 | ANN 与精确检索差异（ANN 命中不标「近似」） | — | 已修复且原有实现已覆盖 | 距离逐位相同、top-10 召回 ≥0.9；报告称属既有设计、TOOLS.md §8 已写明，未改 | 见阶段合并提交（1d19e9b） |
| 03-C9 | 已清理消息在向量重建 / 重导后是否复活 | — | 已修复且原有实现已覆盖 | 墓碑 → 删行 → 重建 → 重导：三路均不复活 | 见阶段合并提交（1d19e9b） |

### Phase 04 MCP 响应预算（quality-04-mcp-budget.md）

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| 04-A1 | `fit_axes` 假设条数越少越短，375 键放得下却停在中间 | — | 已复现并修复 | `tests/test_mcp_budget_fit_axes.py::test_media_all_unanswered_keys_fit_when_dropping_one_would_not`（旧实现红） | d9c3103 |
| 04-A2 | messages 轴 / parts 的 extras、unanswered 轴同类非单调 | — | 已复现并修复 | 穷举差分，旧实现 10 条红 | d9c3103 |
| 04-A3 | `fit_budget` 前缀累计口径是否偏小 | — | 外部审查结论不成立 | 报告「不成立（偏保守，不偏小）」；`test_fit_budget_is_conservative_against_the_real_serialization` | d9c3103 |
| 04-A4 | `fit_axes` 估算是否漏算实际发出的字段 | — | 外部审查结论不成立 | 报告「不成立」：判据是整份响应经 `for_agent` + 紧凑 JSON 的长度，与最终发出文本同形 | d9c3103 |
| 04-A5 | `get_recent_messages` 的 `fit_budget` 漏算按天分组外壳（41,583 字符 / 20,660 token） | — | 已复现并修复 | Phase 04 报告记「延期」；Phase 05 的 05-L2 已修，`tests/test_mcp_recent_budget.py` | a555414（合并 7ceb91b） |
| 04-A6 | `semantic_search` / 旧 `get_message_context` 的 `fit_budget` 没传 envelope | — | 已复现并修复 | Phase 04 报告记「部分处理」：context 已改整份判定；`semantic_search` 到终审 B#3 才改走 `fit_axes`（见 R-B#3） | d9c3103、1eda543 |
| 04-A7 | 极端时间 / 内存复杂度 | — | 已修复且原有实现已覆盖 | 报告「已核对」；`test_render_calls_*` 固定判定次数上界 | d9c3103 |
| 04-B1 | `search_history(limit=1)` 同一秒 50×1200 汉字返回全部 50 条（67k 字符） | — | 已复现并修复 | `tests/test_mcp_same_second.py`（14 条）；首页 16,494 字符 / 12 条 / 共 6 页 | 2d27eee（ADR 03bc346） |
| 04-B2 | `get_message_context(at=该分钟)` 同样超预算 | — | 已复现并修复 | 同上；首页 17,278 字符 / 14 条 / 共 4 页 | 2d27eee |
| 04-B3 | 同一分钟目标 >50 条时静默把后面的目标当 `after` 邻居 | — | 已复现并修复 | 契约变化：每页最多 50 目标，`next_cursor` 续取；`test_mcp_context_at` 旧用例按新契约改写 | 2d27eee |
| 04-B4 | `get_recent_messages` 同秒整秒放行超预算 | — | 已复现并修复 | Phase 04 报告记「延期」；Phase 05 的 05-L1 已修 | a555414（合并 7ceb91b） |

### Phase 05 MCP token 与响应性能（quality-05-mcp-performance.md）

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| 05-L1 | `get_recent_messages` 同一秒整块放行，无 `next_cursor` | — | 已复现并修复 | `tests/test_mcp_recent_budget.py`（14 条）；`limit=5` 首页 16,263 字符，5 页翻完 | a555414（合并 7ceb91b） |
| 05-L2 | `get_recent_messages` 的 `fit_budget` 漏算按天分组外壳 | — | 已复现并修复 | 修前 41,604 字符 > 40,000（红的测试输出）；修后首页 33,293 字符 / 18,000 token | a555414（合并 7ceb91b） |
| 05-L3 | 单条超长正文在 `get_recent_messages` 里整条给出 | — | 已复现并修复 | 7 万字符单条按 `content_range` 分段，拼回逐字相同；旧测试按 ADR-0005 改写 | a555414（合并 7ceb91b） |
| 05-A1 | 工具描述里 `next_cursor` / `over_budget` / `content_range` 说明与运行期 hint 重复 | — | 已复现并修复 | 定义字节 12,473→11,922，估算 token 4,330→4,118；`tests/test_mcp_shapes_p5.py` | 8c22ac1（合并 7ceb91b） |
| 05-A2 | instructions / inputSchema / 工具名是否可再精简 | — | 外部审查结论不成立 | 报告「不成立（无可删）」 | 见阶段合并提交（7ceb91b） |
| 05-B1 | 限定 contact 的 `search_messages` 每条命中重复 `chat_id`，另带单项 `chats` | — | 已复现并修复 | 流程 1,797→1,547 token（−13.9%） | 8c22ac1（合并 7ceb91b） |
| 05-B2 | `semantic_search` 命中同带 `ts` 与 `when`、`is_self` 与 `sender`，限定会话时重复 `chat_id` / `display` | — | 已复现并修复 | 形态测试；体积未测（合成环境无向量，按每条约 32 字符估） | 8c22ac1（合并 7ceb91b） |
| 05-B3 | `get_recent_messages` 私聊每条对方消息重复顶层 `display` / `sender` | — | 需要真机验证 | 报告「已修复（未经真实模型评测）」：50 条 1,994→1,819 token（−8.8%）；用户决定保留、不评测；回退只需删一个 `if` 块 | 8c22ac1（合并 7ceb91b） |
| 05-B4 | Phase 03 遗留：有向量索引时语义一路恒取满窗口，`truncated` 几乎恒真，诱导 Agent 缩范围 | — | 已复现并修复 | `tests/test_retrieval_semantic_truncated.py`（5 条，旧判据下红）；限制：无真实向量库，频率为机制推导 | 6603afa（合并 7ceb91b） |
| 05-B5 | 去掉 `mode` / `total`、合并 `chats` 与 `chat_hits`、`path` 改相对、`degraded: []` 恒在 | — | 延期处理（待核） | 报告「评估后不做」：要改文档化契约，收益 ≤100 token；MCP_EFFICIENCY §17.3 | 无代码改动 |
| 05-C1 | `bench_media_budget` 500 keys 预算判定每次整份渲染，`for_agent`+`short_key` 占七成 | — | 已复现并修复 | 271–302→176–203 ms（−33%，同机交替 A/B 4 轮）；完整序列化 425–428 次不变；`tests/test_mcp_budget.py` | 380e0ca（合并 7ceb91b） |
| 05-C2 | 写闸门 `_write_gate_refuses` / `container_verdict` 占 `search_messages` 约 27%、`get_message_parts` 约 47% | — | 延期处理 | 报告「延期，只记录」；Phase 06 §3 评估后仍不做（ADR-0006 §4：禁止跨调用缓存安全判定） | 无代码改动 |
| 05-C3 | `_refresh_roster` / `chat_hit_counts` 各约 3.9 ms，读微信库每片约 1 ms | — | 延期处理 | 报告「延期，只记录」（非本块文件） | 无代码改动 |
| 05-C4 | MCP 冷启动可优化 | — | 外部审查结论不成立 | 报告「不成立（不可优化）」：MCP SDK 约 296 ms，本项目约 40 ms | 无代码改动 |
| 05-C5 | 账号识别 / 联系人解析 / schema 检查 / 任务轮询重复调用 | — | 外部审查结论不成立 | 报告「不成立（已优化过）」：联系人解析 0.4 ms / 次，轮询为 Condition 唤醒 | 无代码改动 |
| 05-D1 | `wechat-reply` 首次固定读 50 条 | — | 已复现并修复 | 简单回复 1,994→598 token（−70%，脚本化流程）；需要背景时 3→4 次调用（调用数未降）；真实 Agent 路由未评测（见剩余风险 §05-2） | 8c22ac1（合并 7ceb91b） |

### Phase 06 架构与可维护性（quality-06-architecture.md）

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| 06-R1 | `cli.main` 370 行（305 行参数声明 + purge 闸 + 分发） | — | 已复现并修复 | 重构拆为 `build_parser` / `_check_purge_args` / `main`；57 个 parser `--help` sha256 前后相同；`tests/test_cli_build_parser.py` | 457b68e（合并 eb08936） |
| 06-R2 | `get_recent_messages` 与 `search_history` 各抄一份 9 行预算取舍逻辑 | — | 已复现并修复 | 收成 `mcp_server._fit_ordered`；MCP 相关 423 项通过 | 1a60413（合并 eb08936） |
| 06-R3 | `upsert_media_refs` / `upsert_extras` / `upsert_msg_parts` 三份「排除 guard + 写入同事务」骨架 | — | 已复现并修复 | 收成 `store._upsert_unexcluded`，SQL 一字不改 | 3f761df（合并 eb08936） |
| 06-R4 | usecases 四处手写「本地检索库不可用」异常构造 | — | 已复现并修复 | 收成 `usecases._core.index_unavailable`；`test_cli.py` 的 hint 字面量断言 4 条改为 1 条 | 8db6864（合并 eb08936） |
| 06-B1 | 候选边界 1：账号与会话身份 | — | 已修复且原有实现已覆盖 | 报告「不做：已有稳定边界」（`account.py` + `ChatIdentity` + `ChatContext`） | 无代码改动 |
| 06-B2 | 候选边界 2：产物定位 | — | 已修复且原有实现已覆盖 | 报告「不做（已完成）」：`artifacts.py` 即单一来源；两个 `name_there` 策略不同不能合并 | 无代码改动 |
| 06-B3 | 候选边界 3：数据保留与重建策略 | — | 已修复且原有实现已覆盖 | 报告「不做（已完成）」：`retention.py` | 无代码改动 |
| 06-B4 | 候选边界 4：检索结果与分页契约 | — | 已复现并修复 | 报告「做一部分」：抽 `_fit_ordered`（= 06-R2） | 1a60413（合并 eb08936） |
| 06-B5 | 候选边界 5：MCP 响应渲染（`NeedConfirm` 两行样板 12 处） | — | 延期处理（待核） | 报告「不做」：抽装饰器要改用例返回约定，收益 < 间接成本 | 无代码改动 |
| 06-B6 | 候选边界 6：索引连接与迁移（`store.connect` 搬家） | — | 延期处理（待核） | 报告「不做」：只换命名空间且 241 处 patch；ADR-0006 §3 | 无代码改动 |
| 06-B7 | 候选边界 7：`vector.py` 的 ANN 块拆分 | — | 延期处理 | 报告「不做（记前置条件）」：95 处测试引用，须同批改测试；ADR-0006 §2 | 无代码改动 |
| 06-B8 | 候选边界 8：媒体查询与导出（`media.py` 2,343 行） | — | 延期处理（待核） | 报告「不做」：隔离带价值大于体量，无重复规则；`_export_stickers` 212 行记延期 | 无代码改动 |
| 06-B9 | 候选边界 9：CLI 参数声明与渲染 | — | 已复现并修复 | 即 06-R1 | 457b68e（合并 eb08936） |
| 06-B10 | 候选边界 10：长任务状态 `tasks.py` | — | 已修复且原有实现已覆盖 | 报告「不做」：已「不认识具体任务」，purge 两处在飞闸文案不同不是重复 | 无代码改动 |
| 06-N1 | 入口策略 `deny=` 靠各入口显式传，忘传即绕过 `AGENT_WECHAT_DENY` | — | 延期处理 | 报告 §1.4 / §6：设计取舍，建议另立变更把「是否应用 deny」收进用例参数枚举（0.8.0 已修，见 E-r3） | 无代码改动 |
| 06-N2 | usecases 四处异常翻译不区分锁 / 损坏，库被锁时仍提示「索引库可能损坏」并带销毁类 hint | — | 已复现并修复 | Phase 06 报告记「未改」；之后修：`tests/test_usecases.py::test_usecase_index_unavailable_says_locked_not_corrupt_when_locked`（修前红） | 27c1ea2 |
| 06-N3 | 测试专用生产接口（`key_info_dat` / `key_info_db` / `store.get_watermark`） | — | 延期处理 | 报告「留给后续」：删除需同时改 vulture 基线与测试 | 无代码改动 |
| 06-N4 | `tests/test_cli_doc.py::_parser` 注释仍称 parser「内联在 main()」 | — | 延期处理 | 报告「属 Phase 08 范围，未改」；主代理任务清单里仍开着 | 无代码改动 |
| 06-N5 | 跨模块访问私有名 14 处（如 `reader` → `private._write_gate_refuses`、`cli` → `purge._check_home_is_sane`） | — | 延期处理 | 报告「不动；私有名调用记为风险」 | 无代码改动 |
| 06-N6 | 长函数 `_export_stickers` 212、`retrieval.search_messages` 185、`sync.run_sync` 184 | — | 延期处理 | 报告「没有重复规则可收，不为数字拆」 | 无代码改动 |
| 06-N7 | 写闸门同一次开库内去重（可证明等价的仅约 0.3 ms / 次） | — | 延期处理 | 报告 §3「评估后没做」：故障注入按「第 N 次命中」、TOCTOU 形状、收益太小；跨调用缓存一律禁止 | 无代码改动 |

### Phase 07 可靠性（quality-07-reliability.md）

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| 07-D1 | 进度上报写不进任务注册表会把已提交的 2.5–3 小时向量构建记成失败 | — | 已复现并修复 | `tests/test_reliability_07.py::test_a_transient_registry_write_failure_in_progress_does_not_fail_the_task`（修前红） | 3768c7e（合并 9b8aac1） |
| 07-D2 | 任务注册表读不出来被报成「空列表 / 未知任务」，轮询方会重起别进程在跑的导出 | — | 已复现并修复 | `tasks.status` 读不出且内存无记录时抛 `HomeUnavailable`；旧测试 `test_missing_or_corrupt_file_degrades_to_empty` 改成缺失=空表、损坏=报错 | 4dfece0（合并 9b8aac1） |
| 07-D3 | `export.run_export` 起手三次读遇 sqlite 故障裸 `OperationalError` 穿出 core | — | 已复现并修复 | `test_export_start_up_reads_raise_project_errors_not_raw_sqlite`（3 参数，修前红）；191 个注入点仅此 3 个裸异常 | 8e47aa1（合并 9b8aac1） |
| 07-M1 | 人工数据导入与 `purge` 双向互斥是否成立 | — | 已修复且原有实现已覆盖 | 成立，补回归：精确 `TaskBusy` / `PurgeRefused`、索引不写、同一备份可再导（`test_reliability_07.py`） | 34184cc（合并 9b8aac1） |
| 07-M2 | 人工数据导入 / 导出故障：不虚假成功、不留半截、可重试且幂等 | — | 已修复且原有实现已覆盖 | 成立，补回归：提交失败整体回滚、备份写一半 `ENOSPC` 不留文件；导入 57 点逐语句注入全项目异常 | 34184cc（合并 9b8aac1） |
| 07-R1 | Connection / fd / 线程泄漏 | — | 外部审查结论不成立 | 报告「不成立」：20 个操作各 5 次后仍开着的连接 0、fd 增量 0、线程增量 0 | 无代码改动 |
| 07-R2 | 长生命周期缓存无界增长 | — | 已修复且原有实现已覆盖 | 核对无需改；唯一无界 `vector._ANN_VERIFIED` 每年 < 0.4 MB，不处理 | 无代码改动 |
| 07-R3 | 临时目录 / 线程 / 模型资源清理 | — | 已修复且原有实现已覆盖 | 核对无需改（`finally` 清理、pid 判活清扫、daemon 线程、embedder 单例带锁） | 无代码改动 |
| 07-Q1 | 热查询计划（55 条真实热路径 SQL）是否有整表扫描 | — | 已修复且原有实现已覆盖 | 核对无需改：无对 `messages` 的非覆盖索引整表扫描 | 无代码改动 |
| 07-S1 | schema 升级（真实旧代码造 v2 / v7 库升到 v14） | — | 已修复且原有实现已覆盖 | 成立：500 行保留、FTS integrity 通过、触发器齐、再开 no-op | 无代码改动 |
| 07-S2 | 中断恢复（SIGKILL 向量构建 8 轮 + 逐语句注入） | — | 已修复且原有实现已覆盖 | 成立：向量数 = 水位线以下消息数 = `meta.embedded`，无 tmp 残留 | 无代码改动 |
| 07-S3 | FTS / 短词索引一致性（随机 300 步） | — | 已修复且原有实现已覆盖 | 成立：`integrity-check` 通过、19 个查询词与 LIKE 真值一致 | 无代码改动 |
| 07-S4 | 多进程访问与 WAL（7 s 写锁、9 进程同建库、3 进程并发导出、6 进程任务登记） | — | 已修复且原有实现已覆盖 | 成立：读即时成功，写者超时抛 `IndexUnavailable`，0 丢失。**0.8.0 订正**：没有覆盖「有进程关掉索引之后又有进程打开并写入」，那时会丢数据（收紧权限时开关库文件丢锁），已修 | 无代码改动 |
| 07-S5 | 「库不可用」与「真的空」的区分（12 入口 × 6 种损坏 + 63 点读侧注入） | — | 已修复且原有实现已覆盖 | 成立（有两条记录项，见剩余风险 §07-4、§07-10）；没有一次把故障答成空结果 | 无代码改动 |
| 07-T1 | 任务准入、复用、竞争、过期 | — | 已修复且原有实现已覆盖 | 成立：同目标复用、并发 `start` 一个赢、`_harvest` 按 pid / 启动时刻 / 24 h 心跳 | 无代码改动 |
| 07-T2 | 同步 / 导出 / 向量 / 清理之间互斥 | — | 已修复且原有实现已覆盖 | 成立（有一条记录项：`export` / `cli_export` / `sync` 彼此不互斥，3 进程并发数据面无损）；AST 枚举 `store.open` 全部调用点对照登记 | 无代码改动 |
| 07-X1 | 剩余风险 #1：`retrieval.custom_id_pattern` 读不了索引静默只遮本账号 id，可能漏遮他人自定义微信号 | — | 已复现并修复 | Phase 07 报告记「未改」；之后修（主代理任务清单：遮盖 fail-closed）：名册读不出来时检索遮盖响亮失败 | f14e77b |

### 前几阶段遗留项收口（quality-followups-01-02-07.md）

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| FU-1 | CLI `search` / `semantic` / `retrieve` 0 命中不说明 `index_state`（Phase 02 剩余风险 #2） | — | 已复现并修复 | `tests/test_index_state.py` 新增 5 条；提示打到 stderr，stdout 不变 | 37d061a（合并 884b309） |
| FU-2 | `purge --parts` / `--extras` 不提示读不回来的消息（Phase 01-A 剩余风险 #2） | — | 已复现并修复 | `tests/test_retention.py` 新增 6 条；数字是总数上限，文案不声称更精确 | fa00e0b（合并 884b309） |
| FU-3 | `status` 不提示旧布局产物（Phase 01-B/C 剩余风险 #6） | — | 已复现并修复 | `tests/test_status_legacy_artifacts.py` 5 条；只看默认导出根 | 92c910b（合并 884b309） |
| FU-4 | purge 在飞任务闸门在注册表读不出时失明（Phase 07 剩余风险 #2）：`tasks.json` 写坏时 `purge --parts --yes` 退 0 且坏文件被覆写 | — | 已复现并修复 | `tests/test_purge_registry_failclosed.py`（修前红）；fail closed，`running(strict=True)`；旧测试 `test_purge_chat_without_index_replaces_an_unreadable_registry` 换新 | b871edf（合并 884b309） |

### Phase 08 测试体系与 CI（quality-08-testing.md）

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| 08-1 | 2 对逐字相同的重复测试（`test_chat_html.py` / `test_chat_md.py`） | — | 已复现并修复 | 删 md 里的两条副本，保留 html 的 | 37a61e6（合并 fbc63d4） |
| 08-2 | 过度 mock（每测试均 0.48 次打桩，≥8 次的 2 个） | — | 已修复且原有实现已覆盖 | 报告「无需处理」：无「≥5 次打桩且断言 ≤1 条」的用例 | 无代码改动 |
| 08-3 | 只验字段存在的用例（15 个，1 个确认偏弱：`test_search_still_works_when_roster_refresh_fails` 对空库恒真） | — | 已复现并修复 | 先导出、桩记触发次数、要求搜到「开会」；变异（不再吞 `AgentWeChatError`）变红；其余 14 个断言具体文案保留 | db7c141（合并 fbc63d4） |
| 08-4 | 无断言语句的测试 13 个（1 个有「被测逻辑消失仍绿」风险：`test_a_failing_warm_up_is_swallowed`） | — | 已复现并修复 | 加强该条；其余 12 个为「不抛」契约或靠辅助函数断言，保留 | 37a61e6（合并 fbc63d4） |
| 08-5 | 绝对耗时断言 19 条 / 14 个用例（最紧：3.03 s 对 6 s、3.01 s 对 10 s） | — | 延期处理 | 报告「不改」：全是相对判据，放松即降强度；记入风险 | 无代码改动 |
| 08-6 | `test_properties.py` 的 6 个 hypothesis 用例每次随机，CI 失败不可回放 | — | 延期处理 | 报告「未改」：是否 `derandomize` 是取舍 | 无代码改动 |
| 08-7 | 测试与实现细节强绑定 | — | 已修复且原有实现已覆盖 | 报告「未发现需改」：读过 ~60 个，绑定内部名的都是有意的接线断言 | 无代码改动 |
| 08-8 | `test_export_media_partial_write_is_unlinked` 查旧布局路径，导出路径上恒真 | — | 已复现并修复 | 变异（去掉 `tmp.unlink`）旧用例仍绿、新用例红；改查账号目录并加正对照 | 37a61e6（合并 fbc63d4） |
| 08-9 | `test_decrypt_out_plaintext_never_exists_with_group_or_other_bits` 观察点从不触发（`Path.chmod` 桩零调用） | — | 已复现并修复 | 观察点换 `os.fsync` / `os.replace` / `os.chmod`；新增负对照；变异（`0o600→0o644`）新用例红 | 37a61e6（合并 fbc63d4） |
| 08-10 | 三个「注入故障只断言没抛 / None」用例缺触发证据 | — | 已修复且原有实现已覆盖 | 探针确认三个桩当前都被触发，不是现存空转，补触发证据防将来 | 37a61e6（合并 fbc63d4） |
| 08-11 | 动态探针：「被打桩的逻辑没走到」59 条 | — | 已修复且原有实现已覆盖 | 人工分类：真空转 1 条（= 08-9），其余为 tripwire / 冗余防御桩 / 接线对照 | 无代码改动 |
| 08-12 | 同类「布局」失效排查（`assert not (…).exists()` 202 处，产物目录类约 25 处） | — | 已修复且原有实现已覆盖 | 除 08-8 外路径均经 `acct_root` / `artifacts.chat_dir` 或有正对照 | 无代码改动 |
| 08-T1 | 缺 Property-based 测试 | — | 已修复且原有实现已覆盖 | `tests/test_seeded_properties.py`（msg_key 往返、人工备份往返、增量≡全量、中断续跑，各 5 种子） | c57313a（合并 fbc63d4） |
| 08-T2 | 缺 Differential 测试（增量 ≡ 一次从零导出；CLI ≡ MCP ≡ WebUI） | — | 已修复且原有实现已覆盖 | `test_seeded_properties.py`、`tests/test_cli_mcp_consistency.py` | c57313a、db7c141（合并 fbc63d4） |
| 08-T3 | 缺跨模块集成测试 | — | 已修复且原有实现已覆盖 | `tests/test_e2e_synthetic_flow.py`（导入→检索→人工编辑→切号→增量→purge 预览→备份/销毁/重导/恢复） | 0a5934c（合并 fbc63d4） |
| 08-T4 | 缺多账号隔离测试 | — | 已修复且原有实现已覆盖 | e2e 双账号同联系人；`test_no_read_tool_leaks_the_other_accounts_messages`（8 个 MCP 读工具 × 双向） | 0a5934c（合并 fbc63d4） |
| 08-T5 | 缺旧 schema 逐版本升级链测试 | — | 延期处理 | 报告「无新增，做不了」：历史各版 DDL 无可复原来源；现有旧库升级保行、v5 / v9 专项仍在 | 无代码改动 |
| 08-T6 | 缺长任务中断恢复测试 | — | 已修复且原有实现已覆盖 | `test_an_export_killed_between_batches_resumes_to_the_same_index` | c57313a（合并 fbc63d4） |
| 08-T7 | 缺数据保全测试 | — | 已修复且原有实现已覆盖 | e2e 备份→销毁→重导→恢复；随机往返摘要逐字节相同、幂等 | 0a5934c（合并 fbc63d4） |
| 08-T8 | 缺 MCP 最终响应契约测试 | — | 已修复且原有实现已覆盖 | `test_cli_mcp_consistency.py`：7 个读工具单文本块、紧凑 JSON、预算内、无绝对路径；错误统一 `{error[,hint]}` | db7c141（合并 fbc63d4） |
| 08-T9 | 真实渲染器预算最优性测试 | — | 已修复且原有实现已覆盖 | 报告「无需新增」：`test_mcp_budget_fit_axes.py` 已对暴力枚举比较 | 无代码改动 |
| 08-C1 | CI 缺 wheel/sdist 构建、隔离安装冒烟、版本一致性、包内容检查 | — | 已复现并修复 | 新增 `package` job + `scripts/check_package.py`；`tests/test_check_package.py` 21 条证明门禁自己能红 | 15ef520（合并 fbc63d4） |
| 08-C2 | 性能门槛未区分确定性判据与受负载影响的墙钟判据 | — | 已修复且原有实现已覆盖 | 只标注（`check_bench.py` 文件头、CONTRIBUTING §3.1），数值未动（文档） | 15ef520（合并 fbc63d4） |
| 08-C3 | `package` job 未在真实 GitHub macos-15 runner 上跑过 | — | 需要真机验证 | 报告「无法在本机验证」：只验证了 YAML 可解析与同一条 `uv run …` 命令在本机通过 | 15ef520 |

### Phase 09 文档、安装与开源体验（quality-09-documentation.md）

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| 09-1 | `SEMANTIC_HINT` / ANN 缺 usearch 提示建议 `pip install 'agent-wechat[semantic]'`（未发布到 PyPI），且只给项目环境装法 | — | 已复现并修复 | `test_the_semantic_hint_covers_both_environments_and_names_no_unpublished_package`；旧断言 `test_usearch_missing_notes_only_above_the_threshold` 按新契约改写 | 3dfde32（合并 58cb379） |
| 09-2 | 其它只写 `uv sync` 的提示（`sync.diagnose`、`store`、`usecases/memory`） | — | 已修复且原有实现已覆盖 | 报告「项目目录场景下准确，未改」；INSTALL §2.2 补全局环境对应做法（文档） | 688bbe5（合并 58cb379） |
| 09-3 | README 信息层次（文档） | — | 已修复且原有实现已覆盖 | 按 定位→功能→平台→隐私→快速开始→示例→命令→导航 重排；模块说明移到 CONTRIBUTING §0 | d951836（合并 58cb379） |
| 09-4 | `uv sync` / `uv tool install` / 项目 venv / MCP 运行环境未区分（文档） | — | 已修复且原有实现已覆盖 | INSTALL §2.2 四环境对照；实测全局工具环境不读 `uv.lock`；editable 安装依赖仓库目录 | 688bbe5（合并 58cb379） |
| 09-5 | 缺升级 / 卸载 / 备份恢复说明（文档） | — | 已修复且原有实现已覆盖 | INSTALL §8 / §9 / §10；升级结论来自代码核实：schema 未变（main 14 / vector 4 / exclusions 1） | 688bbe5（合并 58cb379） |
| 09-6 | 缺 Issue / PR 模板、兼容性矩阵（文档） | — | 已修复且原有实现已覆盖 | `.github/ISSUE_TEMPLATE/*.yml`、`PULL_REQUEST_TEMPLATE.md`；INSTALL §4.1 矩阵只写有依据的 | 688bbe5（合并 58cb379） |
| 09-7 | 历史性能数据未标注版本与环境（文档） | — | 已修复且原有实现已覆盖 | USAGE / FAQ / TOOLS / MCP_EFFICIENCY 标版本、日期、环境；未改写历史结论；MCP_EFFICIENCY §1–§8 无机型记录（见剩余风险 §09-5） | d951836（合并 58cb379） |
| 09-8 | ARCHITECTURE 两处过时事实（朋友圈产物路径缺账号目录、模块表缺 `artifacts.py`） | — | 已修复且原有实现已覆盖 | 只改这两处（文档） | d951836（合并 58cb379） |
| 09-9 | GitHub Issue #1「无法确定当前登录账号」（微信 4.1.8，自定义微信号目录 `<号>_<hex4>`） | — | 已修复且原有实现已覆盖 | 修复 e43b1f5 / efa1881 已在 0.6.1；回归 `tests/test_private.py`、`test_account.py`、`test_cli.py`、`test_usecases.py` | e43b1f5（0.6.1，非本轮） |
| 09-10 | Issue #1 反馈者的 4.1.8 能否 bootstrap / 解密 / 导出无任何反馈 | — | 需要真机验证 | 兼容矩阵如实标「仅一份用户报告，未验证」 | 无代码改动 |
| 09-11 | 本机微信为 4.2.1，与「真机验证 4.1.13.63」不同；4.2.x 兼容性 | — | 需要真机验证 | 文档把 4.2.x 标为未验证，未声称兼容 | 无代码改动 |

### 终审 A（review-A.md；修复报告 quality-10-review-a-fixes.md）

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| R-A#1 | `purge --chat` 顺着 `media/acct-x` 符号链接删进微信容器（ADR-0004 加的 `{ns}` 层无闸门） | P1 | 已复现并修复 | `tests/test_final_review_a.py`（24 条，先红后绿）；`_check_export_dir_is_sane`，`plan_chat` 与 `_execute_chat_locked` 两处都查 | 6d6523f（合并 f762fde） |
| R-A#2 | manual import 按单键墓碑判「已销毁」，复活已销毁会话的人工 OCR 文本与证据 | P1 | 已复现并修复 | `retention._Destroyed` 统一时间判据；`test_import_does_not_resurrect_…`、`test_import_respects_exclusions`、`test_destroyed_judgement_boundaries` | 6d6523f（合并 f762fde） |
| R-A#3 | manual import 按整会话判，销毁之后新建的合法主张及证据被误杀 | P1 | 已复现并修复 | 同 R-A#2 的统一判据；`test_import_keeps_claims_and_derived_created_after_the_purge` | 6d6523f（合并 f762fde） |
| R-A#4 | `purge --chat` 的 ANN 残留重跑不收敛：重跑计数全 0 不删 ANN，核查永久 ❌；零计数目标撞陈旧 ANN 被报本次残留 | P2 | 已复现并修复 | `_ann_residue_left`，执行与核查同一个 `vector.ann_residue` 判据 | 6d6523f（合并 f762fde） |
| R-A#5 | `--all-accounts` 漏掉已不在微信目录且索引无行的账号导出目录，核查报干净；`Path.exists()` 吞悬空链接 / EACCES | P2 | 已复现并修复 | `purge.unlisted_namespace_dirs` 枚举 `media/acct-*/<md5>`；`purge_chat_targets` 存活判据改 `name_there`（同时撤回对 `plan_chat` 的同改，因 `test_purge_chat_reports_an_undeletable_export_dir_and_exits_1` 固化了有意的不对称） | 6d6523f（合并 f762fde） |
| R-A#6 | `manual verify` 判有效的文件，import 抛裸 `AttributeError` / `ValueError` 或写孤儿证据 | P2 | 已复现并修复 | `BackupTable.ints/nums`；`counts` 只认已知四表且为整数；孤儿证据 `skipped_orphan` | 6d6523f（合并 f762fde） |
| R-A#7 | 核查与计划对旧总目录页（`media/index.html`）不一致 | P2（推断） | 已复现并修复 | `verify_chat` 重算旧总目录页并入 `legacy_untouched` | 6d6523f（合并 f762fde） |

### 终审 B（review-B.md；修复报告 quality-10-review-b-fixes.md）

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| R-B#1 | `index_state: incomplete` 的 hint「重跑导出」照做也消不掉（`sync_state` 只由 `sync._record` 写） | P1 | 已复现并修复 | `tests/test_final_review_b.py`；成功的整账号导出清掉该账号未完成的同步终态（`usecases.settle_sync_state`，`sync.INCOMPLETE_STATUSES` 共用） | bd85842（合并 cbef956） |
| R-B#2 | `semantic_search` 距离上限 hint 里 N 多 1（探测那一条漏进文案） | P2 | 已复现并修复 | `vector.semantic_search(page_size=)`；`test_final_review_b.py` | 1eda543（合并 cbef956） |
| R-B#3 | `semantic_search` 整份响应超 18,000 估 token（`fit_budget` 没传信封；实测 18,002 / 最坏 18,226） | P2 | 已复现并修复 | 改走 `fit_axes`，第一条自身超预算时按码点切段；`test_final_review_b.py` | 1eda543（合并 cbef956） |
| R-B#4 | `get_message_context` 目标自身分页时 `before` 邻居取不到，hint「缩小 before/after 重试」不可执行 | P2 | 已复现并修复 | 选可执行 hint：改指 `get_recent_messages(before_ts=目标时间)`（测试照做并取到前文）；未补 before 邻居 | 1eda543（合并 cbef956） |
| R-B#5 | `at` 路径游标偏移不核对 `msg_key`（下一条消息被按偏移切掉） | P2 | 已复现并修复 | 偏移只在第一个目标 `msg_key == pos.msg_key` 时生效，同 `search_history` / `recent_messages` | 1eda543（合并 cbef956） |
| R-B#6 | `cursor=""` 被当无效游标（同类：`get_message_media`） | P2 | 已复现并修复 | 四个入口 `cursor = cursor or None` | 1eda543（合并 cbef956） |
| R-B#7 | `semantic_search` 工具描述仍写 hits 含 `display`、`ts` | P2 | 已复现并修复 | 描述改为 `when、sender、content、msg_key、distance`；限定 contact 时 `chat_id`、`display` 在顶层 | 1eda543（合并 cbef956） |
| R-B#8 | 存疑：复合游标只校验账号前缀，`local_id` 改 0 的游标让 `search_history` 静默 `total:0` | —（存疑项） | 已复现并修复 | `decode_cursor` 要求 `msg_key` 合法且 `local_id` 一致，否则 `cursor 无效`；不绑定 query / contact（会破坏旧游标格式），TOOLS.md 改成与行为一致 | 1eda543（合并 cbef956） |
| R-B#9 | 存疑：`_stale_note` 探针失败会让整个语义一路不可用 | —（存疑项） | 已复现并修复 | 探针里 `sqlite3.Error` 只是不出说明，语义检索照常 | 1eda543（合并 cbef956） |

### 终审 D（提交 22277d4；无独立原始清单，取自提交信息）与测试隔离

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| R-D#1 | `check.sh` ⑦ 的 `uv build` 不带 `--offline`，离线时 pre-push 门禁变红，与「门禁不外联」矛盾 | — | 已复现并修复 | `check_package.py` 先 `--offline` 构建，失败才联网重试并明示；`check_package.py --skip-smoke` 通过，`test_check_package` 等 30 passed | 22277d4 |
| R-D#2 | 发布说明 / INSTALL 让人升级前跑 `manual export`，但 0.6.1 没有该命令 | — | 已复现并修复 | 文档改为「`git pull` / 重装之后、任何 `purge` 之前运行」（`RELEASE_NOTES_0.7.0.md`、`INSTALL.md`） | 22277d4 |
| R-D#3 | 发布说明称 `next_cursor` 已写进工具描述，实际只在 server instructions 与截断 hint | — | 已复现并修复 | 文档逐条改正（`RELEASE_NOTES_0.7.0.md`） | 22277d4 |
| R-D#4 | TOOLS.md「空答案先看 `index_state`」章节号错（§3 不带此字段、漏 §14） | — | 已复现并修复 | `TOOLS.md` 改为 §6、§8、§11、§13、§14；`test_tools_doc` 通过 | 22277d4 |
| R-D#5 | INSTALL §8.2 仍写「版本号待发布环节确定」 | — | 已复现并修复 | 删该句（`INSTALL.md`） | 22277d4 |
| R-D#6 | `tests/conftest.py` 没隔离 `private.XWECHAT_FILES`，枚举账号的用例会去列真实微信容器 | — | 已修复且原有实现已覆盖（待核） | 提交信息：「终审 D 核实：本轮新增测试实际未触碰，但缺少保护」；默认把 `XWECHAT_FILES` 指向 tmp 下不存在目录；全量 3791 passed | 305bef1 |
| R-D#7 | `semantic_search` 描述里的 `ts` 与实际字段不符 | — | 已复现并修复 | 提交信息「终审 B 修复一并处理」，即 R-B#7 | 1eda543 |
| R-D#8 | `QUALITY_REVIEW_FINAL.md` 悬空链接（RELEASE_NOTES / CHANGELOG 引用的终报尚未写出） | — | 已复现并修复 | 终报写出；新增 `tests/test_doc_links.py`（全仓 Markdown 相对链接必须存在），写出前红、写出后绿 | 随终报提交 |

---

### 终审 C（修复报告 quality-10-review-c-fixes.md）

| 编号 | 问题 | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| R-C#1 | 坏注册表被非销毁登记「修好」后抹掉别的进程的在飞任务，purge fail-closed 随即放行 | P2 | 已复现并修复 | `tests/test_final_review_c.py`；坏文件改名留底 `tasks.json.unreadable`，留底在时销毁类拒绝 | 7817986（合并 b837038） |
| R-C#2 | 常驻进程读不出注册表时拿旧视图照答，别的进程已结束的任务一直 running | P2 | 已复现并修复 | 同上；读失败只照答本进程记录，列表查询报故障 | 7817986（合并 b837038） |
| R-C#3 | `tasks.update` 吞写失败后一次性字段（skipped / degraded / processed）丢失 | P2 | 已复现并修复 | 同上；`_pending` 待补，下一次成功写出 | 7817986（合并 b837038） |
| R-C#4 | `ChatContext(account, fresh=True)` 显式账号也清账号缓存 | P2 | 已复现并修复 | 同上（探测桩不被调用） | 87d3028（合并 b837038） |
| R-C#5 | 旧布局识别正则不限 32 位，`2024/`、`cafe/` 被报成旧产物 | P2 | 已复现并修复 | 同上 | 87d3028（合并 b837038） |
| R-C#6 | `retention.inventory` docstring 称「纯只读」，实际只读连接会留 `-shm` / `-wal` | — | 已修复且原有实现已覆盖 | 文档修正，行为不变 | 87d3028（合并 b837038） |

### 合并后两轴审查（`fb34cbb..880df31`；Standards / Spec；细节见 QUALITY_REVIEW_FINAL.md §2.4）

这三行是 Spec 轴对照计划原文时发现的、**计划要求但 0.7.0 没有做到**的项，记为延期并写明理由与重评条件。

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| R-X#1（04-B） | 读库窗口无上界：`usecases/retrieve.py` 的 `everything = _core.clamp_limit(1 << 31)` 整秒补全一次读全该秒，续页重读；响应体积有上界、读库量没有。计划原文「不因单秒消息密度过高无限扩大读取窗口」 | — | 延期处理 | ADR-0005 §2 取舍：整秒补全是同秒不漏不重的前提；要给读库量设上界须让游标记「已读到该秒的第几条」并在窗口内分批读，改动游标语义。体积预算已兜住响应侧、读库量未设上界是已知缺口；重评条件：出现单秒数万条的数据，或读库耗时进入慢查询报告 | 无代码改动 |
| R-X#2（02-A） | 只读路径切号后最多 `ACCOUNT_TTL`（60 s）仍用旧账号（`account.py`）；写入 / 导出 / 重建 / 销毁前现探。计划原文「正确性不能依赖缓存恰好过期」——严格说不达标 | — | 延期处理 | 02-A1 已把写入 / 导出 / 销毁 / 核对账号前改为现探（`tests/test_account_switch.py`）；只读检索不探：彻底修需每次检索多 0.1–0.2 s 探测，与 Phase 05 的性能目标冲突。检索答错账号的后果是「读到旧账号的数据」而非写错，且显式 `account` 不受影响。重评条件：用户反馈切号后误读，或探测可降到毫秒级 | 无代码改动 |
| R-X#3（02-C） | `index_state` 的 `building` / `incomplete` 只在 0 命中时附带（`mcp_server.py` 的 `_with_index_note`）；有命中时 Agent 不知道结果可能不全 | — | 延期处理 | 02-C1 的契约是「空答案要说明原因」；有命中时附带会给每个检索结果增加常驻字段与一次状态查询，违背 Phase 05 压缩响应的目标。已在 QUALITY_REVIEW_FINAL §8 与 TOOLS.md 写明；重评条件：增量导出进行中被检索的场景成为常见用法，可只在 `building` / `incomplete` 为真时附带（不为 `imported` 付费） | 无代码改动 |

## 表 C：基线 D-01…D-15 已记录债务（quality-00-baseline §7.2）

后续各阶段报告对这些债务**大多没有再提及**，下表据此归为延期；与后续报告有交集的单独写明。

| 编号 | 问题（一句话） | 严重度 | 处理状态 | 证据 / 回归测试 | 提交 |
|---|---|---|---|---|---|
| D-01 | `status` 每次查两次 `isexcluded`，可合并（phase-03 §4） | — | 延期处理 | 基线「未修」；后续阶段未触及。0.8.0 复核：已合并（`private.time_machine_state`） | 见阶段合并提交（无） |
| D-02 | 向量构建未按 token 长度分桶（全量约 2–3 小时，预计还能快 1.5–2 倍） | — | 延期处理 | 基线记录；后续阶段未触及 | 见阶段合并提交（无） |
| D-03 | CI 缺基础安装矩阵项 | — | 已修复且原有实现已覆盖（待核） | 基线自注「现 ci.yml 已有无 `--all-extras` 的 job，需核实」；Phase 08 报告：原有 `gate` 与 `base-install` 一字未动 | 见阶段合并提交（无） |
| D-04 | `sqlcipher3-wheels` 个人维护 fork 的供应链风险 | — | 延期处理 | 基线建议预备自建 wheel，后续阶段未触及 | 见阶段合并提交（无） |
| D-05 | MCP 并发读 8 路峰值 RSS 234 MB、tmp 峰值 1.9 GB 快照，建议加小信号量 | — | 延期处理 | 基线记录；Phase 05 的 `mcp_bench` 补了 RSS 测量但未加信号量。0.8.0 复核：已有（`decrypt.OPEN_DB_CONCURRENCY`） | 见阶段合并提交（无） |
| D-06 | `sync` 页校验失败可在本轮内自动重试一次 | — | 延期处理 | 基线记录；后续阶段未触及。0.8.0 复核：已做（`sync.SOURCE_RETRIES`） | 见阶段合并提交（无） |
| D-07 | `--full` 重扫不走批量 FTS（有意取舍）；缺 fastembed 报 `VectorError` 而非 `DependencyMissing`；损坏 `sns.db` 报 `DecryptError` 而非 `SchemaDrift` | — | 延期处理 | phase-03 §9「未改的」 | 见阶段合并提交（无） |
| D-08 | 写闸门每次开库校验、`vector.connect` 单独开库使 hybrid 2 次开库、轮询 0.5 s、未做列式输出等 | — | 延期处理 | MCP_EFFICIENCY §15.5；写闸门部分见 05-C2 / 06-N7 评估后仍不做 | 见阶段合并提交（无） |
| D-09 | ARCHITECTURE §7 已知边界（回看有界非实时、源库删除保守标记、换 `local_id` 双条、语义距离上限 0.45 经验值、5 万向量以下暴力扫描等） | — | 延期处理 | 基线记录；后续阶段未触及 | 见阶段合并提交（无） |
| D-10 | 按相册批量导出媒体未做；千万级规模需分库；Markdown 导出固有损失 | — | 延期处理 | ARCHITECTURE §6 | 见阶段合并提交（无） |
| D-11 | `fact_claim` 无自动抽取；无证据时主张不能 confirm/dispute；purge 后证据被清自动转 `retracted` | — | 延期处理 | DATA_MODEL；`retracted` 口径在 R-A#2/#3 中沿用 | 见阶段合并提交（无） |
| D-12 | `security/scan.py` 扫不到自定义微信号 / 群名 / 备注 / 聊天片段，路径形三条漏面，二进制 / 非 UTF-8 不检查 | — | 延期处理 | SECURITY.md | 见阶段合并提交（无） |
| D-13 | 索引库不在而导出物在时 `purge --chat --yes` 拒绝执行 | — | 延期处理（待核） | TROUBLESHOOTING §2.6；与 E-01/E-02 交叉。01-B/C 报告提到「无索引分支同步」「索引无行时导出物目录照样进计划」，是否已消除该拒绝未见明确结论 | 见阶段合并提交（无） |
| D-14 | CHANGELOG 0.3.0 附近「群聊发送者显示为 wxid」旧条目时效性 | — | 延期处理（待核） | 基线标「待核实」，后续阶段未提及 | 见阶段合并提交（无） |
| D-15 | vulture 基线存量死代码候选 32 条 | — | 延期处理 | Phase 06 / 08 复测仍为 基线 32 = 候选 32，未清理 | 见阶段合并提交（无） |

---

## 剩余风险 / 已知遗留 / 未执行项（去重，注明出处）

状态栏：**开放** = 仍然存在；**已闭环** = 阶段报告里列为风险、但已被后续提交修复（保留以免漏记）。

### A. 数据完整性与账号隔离（Phase 01 / 02 / 终审 A）

| # | 条目 | 状态 | 出处 |
|---|---|---|---|
| A-1 | 升级后旧布局导出在新位置不可见，重导会再写一份（双倍磁盘），没有自动迁移命令（刻意：不猜归属）；INSTALL §8.2 的 `mv` 步骤未对真实旧布局演练 | 开放 | 01 汇总「遗留」；01bc #1；09 #6 |
| A-2 | `purge --media / --moments / --all` 仍按整棵树清理（天然跨账号与旧布局；计划表印「范围：全部账号（含旧布局产物）」）；0.6.1 回退仍会整棵删除账号目录 | 开放 | 01 汇总「遗留」；01bc #3；`b284867` 发布说明更正 |
| A-3 | `MediaReport.out_dir` / `message_media.out_dir` / `export_moments.out_dir` 现在是账号目录而非 `--out` 本身，依赖旧语义的外部脚本需适配 | 开放 | 01bc #4 |
| A-4 | `chat index` 在「有账号目录、微信未运行、索引无账号、未给 `--account`」时报错（以前按 md5 回落） | 开放 | 01bc #5 |
| A-5 | 备份不含 `exclusions.db`；`purge --all` 之后恢复备份不恢复排除清单（有意） | 开放（设计取舍） | 01a #5 |
| A-6 | `retention.inventory` 对符号链接 / 容器位置的 `index.db` 只读读取（真正删除前仍由 `execute` 拒绝） | 开放（设计取舍） | 01a #4 |
| A-7 | 未拆库：重评条件为出现不经 purge 的丢失路径 / 人工表规模显著增长 / 需自动备份，届时另立 ADR | 开放 | 01a §6 |
| A-8 | manual import 判据依赖 `excluded_at` 与消息时间同一时钟：销毁之后才到、`create_time` 早于销毁时刻的消息（同步滞后）上的人工数据不恢复（保守侧；可 `purge --undo` 后再导入） | 开放（取舍） | 终审 A 修复报告 |
| A-9 | `manual verify` 不查索引，故含孤儿证据的备份仍判有效，导入时才 `skipped_orphan` | 开放（定义如此） | 终审 A 修复报告 #6 |
| A-10 | 只读检索在同一微信进程内切号后最多 60 s 仍用旧账号（要立刻确认先 `get_account_status` / `status`；libproc 直读未在真机验证） | 开放 | 02 #1 |
| A-11 | `index_state` 的 `building` / `incomplete` 只在 0 命中时提示；非空结果不标「索引正在更新」；`incomplete` 只认同步终态，单独失败的 `export` 任务不参与 | 开放 | 02 #3、#4 |
| A-12 | 注册表一旦坏了，所有 purge（含 `purge --all`）在手工 `rm tasks.json` 前都拒绝（有意取舍，hint 写明恢复步骤）；另一进程在 purge 通过闸门之后才登记的写入者靠既有双向互斥负责 | 开放（取舍） | followups #4 |
| A-13 | CLI `recent` / `context` 不查索引；`status` 的旧布局提示只看默认导出根（`--out` 到别处的根只在导出时提示）；`--parts/--extras` 提示的数字是总数上限 | 开放 | followups #1–#3 |
| A-14 | `sync_state.status=vector_unavailable` 且 `stats.skipped_shards` 非空时，`doctor` 报「上次同步不完整」而 `index_state` 答 `imported` | 已闭环（0.8.0：两边共用 `sync.is_incomplete`） | 终审 B 修复报告「已知遗留」 |
| A-15 | `purge --index` 对源端已删消息的 `--parts/--extras` 部分重建未在预览外提示 | 已闭环 | 01a #2 → FU-2 |
| A-16 | 三处旧「先 purge --index」提示（01-C 函数） | 已闭环 | 01a #1 → 01A-8 |
| A-17 | CLI 的 `search` / `retrieve` / `media locate` 未渲染 `index_state` | 已闭环（`media locate` 属另一类，仍不渲染） | 02 #2 → FU-1 |
| A-18 | `status` 未提示旧布局 | 已闭环 | 01bc #6 → FU-3 |
| A-19 | `--all-accounts` 漏掉不在索引也不在微信目录的账号导出目录 | 已闭环 | 01bc #2 → R-A#5 |

### B. 检索与 MCP 预算（Phase 03 / 04 / 05 / 终审 B）

| # | 条目 | 状态 | 出处 |
|---|---|---|---|
| B-1 | `truncated` 语义两次收窄（片段截短不再置它；语义一路取满窗口不再置它），依赖旧语义的外部调用方需改看 `snippet_clipped` / `window_exhausted` | 开放 | 03 #1；05 #4 |
| B-2 | 短键跨分片同 `(local_id, ts)` 歧义，agent 无完整键可换；根治需改 `mcp_budget.for_agent`（源码注释称概率极低） | 开放 | 03 #2 |
| B-3 | FTS 失同步的逐行扫描在大库上较慢（`degraded` 已提示） | 开放 | 03 #3 |
| B-4 | `semantic_stale` 的未扫描计数含将被跳过的非文本消息、数到 1000 封顶，不是精确待嵌入数 | 开放 | 03 #4 |
| B-5 | hybrid 下 `window_exhausted` 在有向量索引时常为 true，只置标记不触发穷举提示 | 开放 | 03 #5 |
| B-6 | `fit_axes` 区域内单调性是验证而非形式证明；新增渲染器要补穷举差分用例 | 开放 | 04 #2 |
| B-7 | `content_range` 分段按码点：不拆代理对，但可能拆开 ZWJ emoji / 组合字符，单段可能显示半个字形（拼回逐字无损） | 开放 | 04 #3；05 #5 |
| B-8 | 固定信封自身超预算（`degraded` / `chats` 极大）时每页最小量、页数很多（实际信封只有几百字符） | 开放 | 04 #4 |
| B-9 | 同一秒极密时 `_history_page` 取回该秒全部命中再切页，每次续页重取一次 | 开放 | 04 #5 |
| B-10 | `search_history` 同秒内顺序变为 `local_id`（再 `msg_key`）降序，此前是 SQL 并列顺序 | 开放（行为变化） | 04 #6 |
| B-11 | 有向量索引时 `truncated` / `window_exhausted` 的频率是机制推导，没有真机统计 | 开放 | 05 B4 限制 |
| B-12 | `candidates_capped` 的判定仍把探测的那一条算进 `need`（基线行为） | 开放 | 终审 B 修复报告「已知遗留」 |
| B-13 | `semantic_search` 体积未测（合成环境无向量索引、无本地模型缓存） | 开放（需真机） | 00 §9；05 B2 |
| B-14 | `get_recent_messages` 同秒超预算与分组外壳漏算 | 已闭环 | 04 #1 → 05-L1/L2 |

### C. 性能与 token（Phase 00 / 05）

| # | 条目 | 状态 | 出处 |
|---|---|---|---|
| C-1 | 私聊省略 `sender` / `display` 未经真实模型评测（唯一一项「Agent 怎么读」的改动）；建议授权预算后用 `scripts/mcp_agent_eval.py` 复核；用户决定保留、不评测；回退只需删 `get_recent_messages` 里的一个 `if` 块与对应测试 / 文档 | 开放（用户决定保留，不评测） | 05 #1 |
| C-2 | 脚本化流程（`FLOWS`）不是真实调用数：真实 Agent 的路由、重试与是否照 skill 渐进读取要靠真实评测；渐进读取在需要背景时多一次调用 | 开放（需真机） | 05 #2；00 §9 |
| C-3 | 延迟只能说「没有可测退化」：多代理并行测量，只有 `bench_media_budget`（−33%）和 `get_recent_messages` 500 条（约 −30%）明显大于噪声 | 开放 | 05 #3 |
| C-4 | 写闸门占 25–45% 非 I/O 开销，评估后不做（不得跨调用缓存安全判定） | 开放 | 05 #6；06 §3 |
| C-5 | 所有 token 数是脚本估算（`mcp_budget.est_tokens`，±4%），不是客户端实际计费 | 开放 | 00 §4；05 头注 |
| C-6 | 基线未测项：p95 延迟与峰值 RSS（05 已给 `mcp_bench` 加 p95 / RSS 扩展）、典型任务调用次数与 Agent 可理解性（需付费模型，未授权）、`ann_bench.py`、空闲机器耗时基线（全部计时在 5 代理并行负载下）、对 README / CONTEXT / src / tests 等的完整通读 | 开放（p95 / RSS 已部分闭环） | 00 §9 |
| C-7 | 05 未做变异扫描（`scripts/mutation_sweep.py`） | 开放 | 05 测试结果 |

### D. 可靠性与资源（Phase 07）

| # | 条目 | 状态 | 出处 |
|---|---|---|---|
| D-r1 | 终态补写 `_unsaved` 只在本进程内存里：登记写不进去且进程在补写前被杀，已做完的任务会被收割成 `failed(进程中断)` | 开放（双重故障才触发） | 07 #3 |
| D-r2 | `sync.diagnose` 读 schema 版本的单条 sqlite 错误被吞成 `version=None`、不进 problems（仅瞬时单次故障静默） | 开放 | 07 #4 |
| D-r3 | O(N) 状态调用：40 万行库 `store.counts` ≈208 ms、`count(*)` ≈355 ms、`index_snapshot` ≈105 ms、`diagnose` ≈320 ms；`get_account_status` 被高频调用会有感；可改读水位线 / 计数表，需加 schema | 开放 | 07 #5 |
| D-r4 | `tasks.update` 只吞 `HomeUnavailable`；`PrivateArtifactRefused` 仍穿过 runner（安全闸，有意） | 开放（设计取舍） | 07 #6 |
| D-r5 | 向量表首次创建并发绕过 `_build_lock` 会偶发 shadow table 错误（sqlite-vec 竞态）；现有入口不可达 | 开放（不可达） | 07 #7 |
| D-r6 | 只有 `purge` 删行之后有显式 `wal_checkpoint`，没有 `journal_size_limit`；未观察到 WAL 滞留 | 开放 | 07 #8 |
| D-r7 | `search.messages_in_range` 在只读作用域 + 0 字节 `index.db` 下抛裸 `sqlite3.OperationalError`；仅被读写作用域的 `chat_export` 调用，不可达 | 开放（不可达） | 07 #10 |
| D-r8 | `export` / `cli_export` / `sync` 三者彼此不互斥（3 进程并发数据面无损，只是重复劳动）；读路径名册刷新在只读作用域内，未对每个读路径逐个证明不写 | 开放 | 07 T2 |
| D-r9 | `purge` 在注册表读不出时静默的意图：仍有「写不动 `HomeUnavailable` 时没有互斥、照常删」的口径 | 开放（有意） | followups #4 |
| D-r10 | 07 探针曾因默认 `FastEmbedEmbedder` 联网下载 ~95 MB 公共嵌入模型（落在探针临时目录，已删；无聊天内容外发）；违反「不联网」约定，之后一律假嵌入器 | 已披露 | 07 头注；主代理任务清单（终报需提） |
| D-r11 | 07 剩余风险 #1：`custom_id_pattern` 读不了索引静默放行 | 已闭环 | 07 #1 → 07-X1 |
| D-r12 | 07 剩余风险 #2：`tasks.running()` 读不出时 purge 闸失明 | 已闭环 | 07 #2 → FU-4 |
| D-r13 | 07 剩余风险 #9：runner 进度回调在注册表写不进时不再中断任务 | 已闭环（由 07-D1 一处解决） | 07 #9 |

### E. 架构（Phase 06）

| # | 条目 | 状态 | 出处 |
|---|---|---|---|
| E-r1 | ANN 拆分、`store.connect` 搬家需与测试同批改动（95 / 241 处引用）；ADR-0006 | 开放 | 06 §6 |
| E-r2 | 长函数 `_export_stickers`（212）、`retrieval.search_messages`（189）、`sync.run_sync`（172）仍在 | 开放 | 06 §6 |
| E-r3 | `deny` 参数由各入口传入的隐含契约（MCP 9 个工具各自传，`search_messages` / `get_message_context` 在用例层自取，新工具漏传即绕过 `AGENT_WECHAT_DENY`）；建议另立变更 | 已闭环（0.8.0：读取范围收成 `scope.ReadScope`，没传就按环境变量限制；[ADR-0007](../adr/0007-read-scope-defaults-to-restricted.md)、`tests/test_scope.py`） | 06 §1.4 / §6；主代理任务清单 |
| E-r4 | 测试专用生产接口 `key_info_dat` / `key_info_db` / `store.get_watermark` 仍在；`shard_hints` → `private._write_gate_refuses` 等 13 处跨模块私有名 | 开放 | 06 §1.1 / §1.4 |
| E-r5 | `tests/test_cli_doc.py::_parser` 注释过时 | 开放 | 06 §1.4；主代理任务清单 |
| E-r6 | usecases 锁冲突仍提示「库可能损坏」 | 已闭环 | 06 §1.4 → 06-N2（27c1ea2） |

### F. 测试与 CI（Phase 08）

| # | 条目 | 状态 | 出处 |
|---|---|---|---|
| F-1 | 旧 schema 逐版本升级链：历史各版 DDL 没有可复原来源，做不了 | 开放 | 08 §5 |
| F-2 | `test_properties.py` 的 hypothesis 默认每次随机，CI 失败不可回放（可加 `derandomize=True` 或固定 `@seed`） | 开放 | 08 §5 |
| F-3 | 绝对耗时断言余量最小的两条（3 s 对 6 s、3 s 对 10 s）在极端负载下理论上可能误红 | 开放 | 08 §5 |
| F-4 | 动态探针（替换 `pytest.MonkeyPatch.setattr`）不入库，之后新增的「桩从未触发」不会被门禁挡住（CONTRIBUTING §3.1 写了约定） | 开放 | 08 §5 |
| F-5 | `package` job 未在真实 GitHub macos-15 runner 上跑过 | 开放（需真机 / 线上） | 08 §3、§5 |
| F-6 | 08 没跑 `-m slow` / `-m real`，也没跑完整 `scripts/check.sh`（拆分跑各步） | 开放 | 08 §4 |
| F-7 | 动态探针第一次全量输出随 `/tmp` 被外部清空而丢失（分类在输出还在时做过；后 19% 重跑） | 已披露 | 08 §1.3；主代理任务清单 |

### G. 文档与发布（Phase 09 / 10）

| # | 条目 | 状态 | 出处 |
|---|---|---|---|
| G-1 | 本机微信 4.2.1，与「真机验证 4.1.13.63」不同，4.2.x 标为未验证；Issue #1 的 4.1.8 能否 bootstrap / 解密 / 导出无反馈；Intel、macOS 11–14、Python 3.13+ 未验证 | 开放（需真机） | 09 #1、§4、§5 |
| G-2 | Issue 表单引用的 `compatibility` / `enhancement` / `bug` 标签需在 GitHub 仓库里存在（没有则被忽略）；标签与表单渲染未线上验证 | 开放 | 09 #2、#7 |
| G-3 | TROUBLESHOOTING §0 的 `redact` 是启发式过滤，不是保证（自定义微信号出现在非账号目录形态的行里不会被换掉） | 开放 | 09 #4 |
| G-4 | MCP_EFFICIENCY §1–§8 没有逐节机型 / 客户端版本记录，只能声明「历史、以最新节为准」 | 开放 | 09 #5 |
| G-5 | Phase 09 代理手工跑 `agent-wechat status` 时列出了本机微信容器下的账号目录名（只读目录列举，未开库，未写入任何文件）——违反「不读真实数据」约定，终报需如实披露 | 已披露 | 09 头注；主代理任务清单 |
| G-6 | 09 时 CHANGELOG「未发布」没有本轮条目、README 页脚仍写 0.6.1 | 已闭环（9403897 发布 0.7.0 与 CHANGELOG；4707fb2 补记终审） | 09 #3 |
| G-7 | `QUALITY_REVIEW_FINAL.md` 悬空链接（RELEASE_NOTES / CHANGELOG 已引用） | 已闭环（终报写出；`tests/test_doc_links.py` 守住全仓相对链接） | 22277d4 提交信息；git status |

## 计数

| 状态 | 表 B | 表 C | 表 A |
|---|---|---|---|
| 已复现并修复 | 92 | 0 | 20 |
| 已修复且原有实现已覆盖 | 50 | 1 | 1 |
| 无法复现 | 0 | 0 | 0 |
| 外部审查结论不成立 | 7 | 0 | 0 |
| 延期处理 | 21 | 14 | 0 |
| 需要真机验证 | 4 | 0 | 0 |
| 合计 | 174 | 15 | 21 |

标「（待核）」的行：表 B 7 行、表 C 3 行（报告未明说、按措辞做的最接近归类）。
