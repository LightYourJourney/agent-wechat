# Phase 02 — 账号选择与操作范围正确性（quality-02-account-scope）

基线：`fb34cbb`（0.6.1）。全部发现已复现并修复，没有「不成立」项；延期与剩余风险见末节。

## 发现与修复

### 02-A 当前账号缓存 — 已复现并修复

**复现**（`tests/test_account_switch.py`，假微信驱动 `account._run`）：两个账号目录都在本机、pid 不变，
A→B 切号后 `export_plan(account=None)` 与 `get_account_status` 仍答 A，直到 `ACCOUNT_TTL`（60 s）过期；
微信退出后 5 s 内（`PID_TTL`）仍答旧 pid。缓存键是 `(pid, 账号目录列表)`，**这两样在切号时都不变**，
所以不是调 TTL 能解决的——正确性不能押在「缓存恰好过期」上。

**方案**（不取消缓存，分两档）：
- 新增 `account.invalidate()`；`status()` / `resolve_account()` 签名不变（既有 ~40 处测试桩不受影响）。
- **写入 / 导出 / 重建 / 销毁 / 核对账号**启动前先 `invalidate()` 再判，结果写回缓存：
  `ChatContext(account, fresh=True)`（`export_plan`、`chat_export`、`chat_index`、`media_export`、
  `moments_export`、三个 rebuild、`purge_chat_targets`）、`account_status`（MCP `get_account_status`）、CLI `status`、
  `sync.run_sync`、`bootstrap`。
- 只读检索仍走缓存（最多滞后 60 s，文档化）。
- 微信不在跑时清掉旧结论；判不出（0 个或多个账号目录、lsof 超时）一律报错、不缓存、不猜。
- **长任务固定账号**：`export_history` 启动时由 `export_plan` 确认账号并放进 `plan.account`，线程内只用它；
  补了测试（启动后切号，任务仍按启动账号跑）——原实现本来就如此，属「补测试钉住」。

**性能对比**（`/tmp` 脚本，真起 `pgrep` / `lsof` 子进程，进程开着 230 个 fd；本机实测，每次 pgrep≈17 ms、lsof≈17 ms，真实微信进程的 lsof 更慢）：

| 场景（200 次 `status()`） | pgrep | lsof | 总耗时 | 每次 |
|---|---|---|---|---|
| 默认缓存（只读检索） | 1 | 1 | 34 ms | 0.17 ms |
| 取消全部缓存 | 200 | 200 | 6554 ms | 32.8 ms |
| 本方案：200 次读 + 每 40 次一次写入类现探 | 5 | 5 | 160 ms | 0.8 ms |

### 02-B 空串扩大操作范围 — 已复现并修复

**复现**（`tests/test_param_scope.py`，修前 31 例红）。实际会扩大范围的位置：
`export_plan/export_history(contact="")`（→ 全部会话）、`build_vector_index/build_vectors_now/to_accounts(account="")`
（→ 全部账号，`rebuild=True` 即整库重建）、`ChatContext(account="")` 与 `resolve_account("")`（→ 悄悄用当前账号）、
`months=[]` / `--months ""`（→ 不限月份）、`search_*`/`semantic_search`/`moments_export(contact="")`（→ 不限会话/作者）、
CLI `purge --chat "" --media --yes`（`--chat` 因为空串被当成没给 → **清空整棵 media/**；`--chat "" --all --yes` 同理）、
`derived ingest --kinds ""`（→ 默认全部 kind）、WebUI `chat=` / `after=`（`parse_qs` 丢空值 + `or None` → 不限）。

**口径**（集中在 `usecases/_core.py`）：`None`/省略 = 没给；空串、全空白、全逗号、空列表 = `SearchInputError`
（`hint`：不需要时省略）；「显式全部」只有文档化的写法（省略参数、`purge --all`、`derived ingest --all`）。
`norm_text`（可选单值）、`need_text`（必填 contact）、`split_csv`（MCP 与 CLI 的逗号参数共用，原先 9 处手写拆分）、
`validate_months`（拒空列表）。参数错误在解析账号 / 读取 / 落盘**之前**拒绝（`moments_export` 不再先建目录）。
CLI `main()` 在 `parse_args` 后统一拒绝范围类 flag（`account/contact/chat/months/keys/kinds/kind/format`）的空串，退出码 2。
WebUI 用 `keep_blank_values` 解析，`_opt` / `_int` 对「给了却是空」返回 400。

**全仓盘点结果**

| 参数 | MCP | CLI | WebUI | usecases |
|---|---|---|---|---|
| contact / chat | 经 usecases | main() 统一拒空 + 用例 | `_opt` | `norm_text`/`need_text`，`resolve_optional` 拒空 |
| account | 经 usecases | main() + 用例 | `_account` 原本就拒空 | `ChatContext`、`to_accounts`、`account_status`、`timeline/chats`、`resolve_account` |
| months | `split_csv` | `split_csv` | — | `validate_months` 拒 `[]` |
| keys | `split_csv`（`""`→error） | 同左 | 单键 | `keys=[]` 保持原契约：答零条（不扩大，有测试固化） |
| kinds / format | `split_csv` | 同左 | — | `media_export` 原本拒空；`chatview.write` 原本拒空 |
| 时间范围 | — | — | `_int` 拒空 | `before_ts=0` 是**值**，全仓 `is not None` 判断，补测试 |
| 空 query | — | — | — | `search`/`retrieval`/`derived` 原本拒空 |

**不改的（有理由）**：`list_contacts(query="")`、`chats(query="")`、`get_task_status(task_id="")` 是有条数上限的只读列表入口，
空串等同省略（TOOLS.md 通用约定已写明）；`out_dir=""`（落默认根，产物路径部分归 Phase 01 代理）；
`reader/search/vector` 底层仍用 `if chat_id:`，但入口都已在它之前归一化，不可达。

### 02-C 按账号判索引状态 — 已复现并修复

**复现**（`tests/test_index_state.py`）：A、B 已导入、C 未导入，`search_history(account=C)` 得到 `total: 0` 且**没有任何提示**
（旧 `index_ready()` 看整张 `messages` 表，C 也算「有数据」）；索引不可读时旧代码返回 `False`，被当成「空」。

**修复**：`usecases.index_state(account) -> IndexState`（只读、不建库）：`no_index` / `unavailable`（带成因）/
`building`（该账号或不限账号的 export/cli_export/sync 在跑，带 task id）/ `account_not_imported`（带「另有 N 个账号」）/
`incomplete`（最近一次同步终态为 partial/failed/source_unavailable/index_unavailable/disk_*）/ `imported`。
MCP 在 `search_history`、`search_messages`、`semantic_search`、`get_message_media`、`get_message_parts` **答案为空时**附
`index_state` + `hint`（命令名由 MCP 填，已有 `hint` 不被覆盖）；真没有匹配时信封与旧版逐字相同。非空结果不多付一次查询。
旧 `index_ready()` 删除，测试改按新契约。TOOLS.md「空答案」表、USAGE / TROUBLESHOOTING / MCP_EFFICIENCY 同步。

### 02-D WebUI 默认账号 — 已复现并修复

**复现**（`tests/test_webui_default_account.py`，修前 10 例红）：`loadAccounts` 填充下拉框后从不使用 `current`，
下拉框落在列表第一个账号；渲染前不核对账号，只靠 `AbortController`。后端 `_account()` 本来就不做默认（显式必填），
所以「显示的账号 == 查询的账号」在请求侧成立，缺的是默认值与迟到响应的二次核对。

**修复**：`/api/status` 现探当前账号，给 `default_account` / `choose_account`（`current` 在本机账号里才采信；
确认不了而只有一个账号就是它；多账号而确认不了为 `null` + `choose_account=true`）。页面选中 `default_account`；
否则放「请选择账号」占位并在选定前不发任何请求；新增「查询账号」一行；每个请求发出时固定账号、渲染前 `stale()` 核对。
前端用 node 跑**真实页面脚本**测试（无 node 时跳过）。

## 提交

见 `git log fb34cbb..HEAD`：02-A 现探当前账号 / 02-B 空串范围 / 02-C 按账号索引状态 / 02-D 工作台默认账号 / 本报告与类型收尾。

## 测试结果

- `.venv/bin/python -m pytest tests/ -q` → **3465 passed, 9 deselected**（5 分 50 秒；类型收尾后又单独重跑相关 389 例通过）。
- 新增：`test_account_switch.py` 11、`test_param_scope.py` 41、`test_index_state.py` 15、`test_webui_default_account.py` 11。
- `ruff check --select F src spike` 通过；`pyright` 0 errors；`scripts/check_import_cycles.py` 无环；`scripts/check_vulture.py` 无基线外候选。
- 改旧测试：`test_usecases.py::test_index_ready_*` → `index_state` unavailable；`test_mcp_server.py::test_get_message_media_empty_index_carries_hint`
  （旧文案「本地索引为空」→ 新契约 `index_state=account_not_imported`，保留它保护的「空答案必须自证」性质）。

## 剩余风险 / 延期

1. 只读检索在同一微信进程内切号后最多 60 s 仍用旧账号（没有零成本的探测手段；libproc 直读 fd 需要新的原生调用路径，
   未在真机验证，不做）。要立刻确认先 `get_account_status` / `status`。
2. CLI 的 `search` / `retrieve` / `media locate` 未渲染 `index_state`（只有 MCP 渲染）；`IndexState.note(export=…, tasks=…)` 已留好 CLI 的命令名入口。
3. `building` / `incomplete` 只在 0 命中时提示；非空结果不标「索引正在更新」。
4. `incomplete` 只认同步终态（`sync_state`）；单独失败的 `export` 任务记录不参与判定。
5. 冲突提示：`mcp_server.py`（split_csv 的 6 处、`_index_note` 与 4 个 0 命中出口、`get_message_media` 的 `empty_note`）、
   `usecases/chat.py`（`chat_export` / `message_parts` 开头的归一化、`export_plan` 的 `fresh=True`）、`usecases/retrieve.py`（文件尾部替换 `index_ready`）。
