# 前几阶段遗留项（01 / 02 / 07）——四项核实与处理

基线：`f14e77b`（worktree 起点是 fb34cbb，已 fast-forward 到 f14e77b）（Phase 00–04、07 已合并）。每项先写失败测试、确认红的原因对，再修。

## 1. CLI 0 命中不说明 index_state —— 已复现并修复

- **现象**：MCP 的 `search_history` / `semantic_search` / `search_messages` 在 0 命中时按账号附
  `index_state` + `hint`；CLI 的 `search` / `semantic` / `retrieve` 同样 0 命中却什么都不说，
  分不清「真没有」与「该账号没导入 / 导出在跑 / 上次同步不完整」。
- **修复**：`cli._render_index_note(account)` 调同一个 `usecases.index_state(account).note(...)`
  （判定与文案模板同源，只把命令名换成 `agent-wechat export` / `agent-wechat doctor`），在 0 命中时打 `提示：…` 到
  **stderr**。有命中、或真没有匹配（`imported`）时不打印；stdout（含 `retrieve` 的 JSON）不变。
  `semantic` 里排在既有的距离上限 / 空会话提示之前（与 MCP「新 hint 在前」同序）。
- **未覆盖（有意）**：`recent` / `context` 不查索引；`media` / `appmsg` 类 CLI 输出不是「命中列表」。
  `no_index` 在 CLI 本就由 `_require_index_for_cli` 直接报 `IndexMissing`。
- **测试**：`tests/test_index_state.py` 新增 5 条（未导入账号、真没有匹配与有命中保持安静、building、
  retrieve 的 stdout 仍是干净 JSON、semantic 的提示顺序）。

## 2. `purge --parts` / `--extras` 不提示读不回来的消息 —— 已复现并修复

- **现象**：`retention.CATALOG` 的 `messages_source_gone`（`source_gone_at` 非空）归「只能部分重建」，但销毁提示
  只挂在 `--index` / `--all` 的 `plan.manual` 上；`--parts` / `--extras` 的预览与 `--yes` 一字不提。
- **修复**：`retention.inventory(only=…)`（只数指定类，不为一个类扫整套）与 `retention.source_gone_lines`
  （复用 CATALOG 的类与 `count` SQL，不另写）；`PurgePlan.gone` 只在 `parts` / `extras` 且不删整库时盘点；
  CLI 预览打印在计划之后，`--yes` 在删前打到 stderr。读不出来印「未知（…不要当作 0）」；为 0 不打扰；
  `--index` / `--all` 已有完整提示，不重复。
- **口径诚实**：数字是这类消息的**总数**（上限），不是「必有载荷行」的条数——文案没有声称更精确。
- **测试**：`tests/test_retention.py` 新增 6 条（两个范围的预览、`--yes` 删前、0 条不提示、未知、其它范围不带）。

## 3. `status` 不提示旧布局产物 —— 已实现

- `artifacts.legacy_artifact_count` / `legacy_status_notice`（只读、只数名字，复用 `legacy_chat_dirs` /
  `legacy_index_page` / `_name_there`；朋友圈两个旧名抽成 `_LEGACY_MOMENTS`，与 `legacy_moments_notice` 共用）。
- `usecases.artifact_notes()`：CLI `status` 以「导出产物:」行印出；MCP `get_account_status` 有话才出现
  `artifact_notes`（改动很小，复用同一函数）。文案「发现旧布局产物 N 处…见 ADR-0004 与 USAGE」，不带路径与目录名。
- **范围**：只看默认导出根（`media/`、`moments/`）；`--out` 指到别处的根仍只在导出时的 degraded 里提示。
- **测试**：`tests/test_status_legacy_artifacts.py` 5 条（含「status 不改动磁盘」「新布局不算旧」「MCP 信封无绝对路径」）。

## 4. purge 在飞任务闸门在注册表读不出时失明 —— **已复现**，改为 fail closed

- **复现**（修前，`tests/test_purge_registry_failclosed.py`）：注册表里有别的进程登记的 running 导出；
  `tasks.json` 写坏；`agent-wechat purge --parts --yes` 退 0、`msg_parts` 被清空，坏文件被换成只含 purge 自己记录的新表。
  机制有两处：① `tasks.claim("purge")` 在读不出时拿内存视图覆写坏文件（别的进程的记录随之消失，
  `purge.execute` 还把 claim 的任何异常都吞成「登记不进、照常删」）；② 闸门 `except Exception: running = []`
  （`execute` 与 `_refuse_if_running` 两处）。`running()` 本身读不出来时静默回内存视图，所以闸门看到的是空。
  （复现需要清空模块级内存视图，即一个刚启动的 purge 进程；长驻进程里残留的视图可能碰巧还看得见旧记录。）
- **修复**：
  - `tasks.registry_unreadable()`：`PurgeRefused` + 恢复步骤 hint（确认没有任务在跑 → `rm tasks.json` → 重跑）。
  - `tasks.running(strict=True)`：读不出来抛上面那个错；闸门两处改用它并删掉 `except Exception`。
  - `tasks.claim`：`kind in PURGE_KINDS` 且读不出来 → 拒绝，**不覆写坏文件**；`purge.execute` 对 `PurgeRefused`
    不再吞（写不动 `HomeUnavailable` 仍保持「没有互斥、照常删」）。
  - 缺失文件仍是空表（全新机器上的第一次 purge 不受影响）。
- **不变的**：非销毁类 `claim` / `start` 在坏文件上照旧重写修好；`running()` 默认、`status()`、`doctor` 行为不变。
- **旧测试**：`test_purge_chat_without_index_replaces_an_unreadable_registry` 钉的正是失明机制（claim 换掉坏表、退 0），
  删除并由新测试 `test_purge_chat_without_index_refuses_on_an_unreadable_registry` 取代；
  `test_purge.py::test_chat_purge_refuses_while_a_long_task_is_running` 的桩 `lambda:` 改成 `lambda **_:`（签名多了关键字参数，断言不变）。
- **代价与风险**：注册表一旦坏了，所有 purge 在手工 `rm tasks.json` 前都拒绝，包括 `purge --all`——这是按要求选择的取舍，
  hint 与 TROUBLESHOOTING §2.7 / USAGE 写明了恢复步骤。`purge --excluded` 不经注册表，不受影响。
  仍未覆盖：另一进程在 purge 通过闸门**之后**才登记的写入者，由既有的双向互斥（`_refuse_during_purge_locked`）负责，本次没动。

## 文档
`TOOLS.md`（空答案的 CLI 渲染、`artifact_notes`）、`USAGE.md`（`--parts/--extras` 的提示、旧布局 status、注册表读不出时的 purge）、
`TROUBLESHOOTING.md`（§3.1 CLI 提示、新增 §2.7）。未动 CHANGELOG / 版本号 / README。

## 验证（真实命令）
- `.venv/bin/python -m pytest tests/ -q`：**3689 passed, 9 deselected**（10 分 25 秒；其它代理并行在跑）。
  中途一次 `-x` 跑暴露 `test_reader_tasks_regressions.py::_home` 把 `tasks.json` 写成内容随意的桩（`"x"`）——现在算「读不出来」，
  改为合法的 `{}`（该测试验证的是「像数据目录」闸，与注册表内容无关）。
- `.venv/bin/ruff check --select F src spike`：All checks passed；`pyright`（cli / purge / tasks / artifacts / retention / usecases/chat）：0 errors；
  `scripts/check_import_cycles.py`：运行时无环。
