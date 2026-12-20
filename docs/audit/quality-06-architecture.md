# Phase 06：架构与可维护性分析与重构

- 基线：`884b309`（Phase 00–05、07 与遗留收口已合并，0.6.1）；收尾前并入 `fbc63d4`（Phase 08）。
- 全程合成数据；未读取 `~/.agent-wechat` 与微信容器。
- 方法：`ast` 统计函数长度、`scripts/check_import_cycles.py` 的边分类、`vulture`、自写的 6 行 / 4 行滑窗重复探测、
  对 `tests/` 的引用计数。统计脚本不入库（一次性）。

## 1. 分析

### 1.1 总体数据（改前）

| 指标 | 数值 |
|---|---|
| 生产代码 | 48 模块 / 约 30.8k 行（`src/agent_wechat` 含 `usecases/`） |
| 函数 | 1,181 个；>50 行 78 个；>100 行 23 个 |
| import 边 | 运行时顶层 248、TYPE_CHECKING 16、函数内惰性 29；**无环** |
| 扇入最高 | errors 32、private 25、messages 19、store 18、appmsg 14 |
| 扇出最高 | usecases.chat 23、purge 16、usecases/* 12、reader 11、mcp_server 10 |
| 跨模块访问私有名（AST，不含注释） | **14 处**：`usecases.media._decode_part/_decode_extra/_resolve_out`（兄弟包内）、`search._runtime_failure/_is_structural`（derived）、`private._write_gate_refuses`（reader）、`private._is_home_marker_entry`（purge）、`purge._check_home_is_sane`（cli）、`_core._display_or_id/_refresh_roster` |
| ≥6 行的重复块（滑窗） | 5 组，均为琐碎（`if not rows:`、`resolve_account` 两行等）；4 行窗口 45 组，多数是 try/except 骨架 |
| vulture 基线 | 32 条，其中真「无生产调用」的只有 `private.key_info_dat` / `key_info_db`（注明留档）、`store.get_watermark`（CONTEXT.md 注明保留）、`private.in_wechat_container`（`container_verdict` 的薄壳，7 处注释/脚本引用，4 个测试文件使用）；其余为 MCP 装饰器 / HTTP handler 等误报 |

最长函数（改前）：`cli.main` 370、`media._export_stickers` 212、`retrieval.search_messages` 185、`sync.run_sync` 184、
`usecases.chat.chat_export` 183、`vector.apply_dirty` 182、`sync.diagnose` 175、`vector._build_account` 171。

### 1.2 逐模块评估

| 模块（行） | 内聚 | 耦合 / 隐含契约 | 结论 |
|---|---|---|---|
| `store.py`（2,995） | 93 个顶层定义，混了 DDL/常量（约 800 行）、连接与文件族闸（约 370）、FTS 批灌（约 230）、四类 upsert、短词索引、水位线、向量变更队列、会话行统计与删除（约 350）、名册。**混杂但调用方已按函数名消费**，不存在跨模块私有名引用（仅 `store._vec_exec` 在注释里） | 18 个模块依赖；65 个测试文件 241 处 patch `store.DB_PATH`。真问题是**重复的业务规则**：三张按 msg_key 键控的回填表各抄一份「排除判据与写入同事务」 | 去重（§2.3）；不搬家（ADR-0006 §3） |
| `vector.py`（2,726） | 嵌入/构建（约 1,400）、查询（`semantic_search` 169 行）、ANN 维护（55 个函数 / 763 行，28%）三块。ANN 块只依赖 4 个非 ANN 名字（`_commit/_date/_vec_tables/_vector_watermark`），被 5 处调用 | 测试里 95 处引用 ANN 名字（11 个文件），含 monkeypatch 字符串 | 边界清楚但**不拆**：搬走会让打在 `vector` 上的替身静默失效；须与测试同批改（ADR-0006 §2） |
| `media.py`（2,343） | 密钥与解密、媒体定位、export 各 kind、贴纸 CDN（`_export_stickers` 212 行）、语音。「唯一接触媒体容器与密钥」是其隔离带价值 | 6 处跨模块私有名（`sns_media` 取 `_cdn_url_allowed/_dest/_out_candidates`，注释已说明）；与 `reader` 的惰性反向边已文档化 | 不拆；`_export_stickers` 过长记为延期 |
| `purge.py`（1,948） | plan → execute → verify 三段，另有按会话销毁（`_execute_chat_locked` 158 行）。`name_there` 与 `artifacts._name_there` **名字像、策略不同**（前者读不了就抛，后者按「在」报），不是重复 | 仅 2 个模块 import 它；`cli → purge._check_home_is_sane` 一处私有名 | 不动 |
| `cli.py`（1,847） | `main` 370 行 = 305 行参数声明 + 36 行 purge 组合闸 + 分发与异常翻译；测试为读 parser 要截获 `parse_args` | 14 条惰性 import 是冷启动设计（`bench_cli_import` 守门） | 拆分（§2.1） |
| `reader.py`（1,582） | `MessageReader`、提示缓存、解码三块；`iter_all` 168 行 | `private._write_gate_refuses` 被 reader 直接调用（2 处，私有名） | 不动；私有名调用记为风险 |
| `private.py`（1,054） | 路径常量、位置闸、`container_verdict`、私有文件族加固、原子写。安全闸集中是**优点** | 写闸门每次开库 3 次（见 §2.4） | 不动 |
| `artifacts.py`（169） | 产物定位单一来源（ADR-0004），纯计算 | 被 7 个模块依赖，无反向边 | 已是目标形态 |
| `retention.py`（573） | 数据分类与重建能力单一来源 + 人工数据导出恢复 | 与 `purge` 单向 | 已是目标形态 |

### 1.3 PLAN 列的 10 个候选边界

| # | 候选 | 现状 | 决定 | 理由 |
|---|---|---|---|---|
| 1 | 账号与会话身份 | `account.py` + `messages.ChatIdentity` + `usecases._core.ChatContext` | **不做** | 已有稳定边界；调用点按 `ChatContext` 消费 |
| 2 | 产物定位 | `artifacts.py` | **不做**（已完成） | `purge.chat_export_dir` 已是对它的薄封装；两个 `name_there` 策略不同，合并会改变 fail 语义 |
| 3 | 数据保留与重建策略 | `retention.py` | **不做**（已完成） | `CATALOG/BEHAVIORS` 单一来源 |
| 4 | 检索结果与分页契约 | `usecases.retrieve.Position/encode_cursor` + `mcp_server` 渲染 | **做一部分** | 抽 `_fit_ordered`（§2.2）；`next_cursor`/`over_budget` 各分支文案不同，不再抽象 |
| 5 | MCP 响应渲染 | `mcp_budget.py`（392）+ `mcp_server.py`（953） | **不做** | `NeedConfirm` 两行样板 12 处，抽成装饰器要改用例返回约定，收益 < 间接成本 |
| 6 | 索引连接与迁移 | `store.connect/open` + `migrations.py` | **不做** | 迁移已独立；`connect` 搬家只换命名空间（241 处 patch），ADR-0006 §3 |
| 7 | 向量构建 / 查询 / ANN | `vector.py` | **不做（记前置条件）** | ADR-0006 §2：95 处测试引用，须同批改测试 |
| 8 | 媒体查询与导出 | `usecases/media.py` + `media.py` + `store` 的 media_refs | **不做** | 隔离带价值大于体量；无重复规则 |
| 9 | CLI 参数声明与结果渲染 | `cli.py` | **做**（§2.1） | 只拆声明 / 校验 / 分发；结果渲染仍随各 `cmd_*`，不引框架 |
| 10 | 长任务状态 | `tasks.py` | **不做** | 已「不认识具体任务」；purge 两处「在飞任务闸」文案不同，不是重复 |

### 1.4 其它观察（未改）

- **入口策略靠调用方记得传**：MCP 9 个工具各自 `deny=retrieval.denied_chat_ids()`，`search_messages` / `get_message_context`
  由用例内部取；CLI 不传。忘传即绕过 `AGENT_WECHAT_DENY`。这是设计取舍而非本轮重构目标，建议另立变更把
  「是否应用 deny」收进用例参数的显式枚举。
- **`usecases` 四处异常翻译未走 `store.index_unavailable`**：后者区分锁 / 缺表（hint 与类型不同），用例层固定写「库可能损坏」。
  锁冲突时用例层的提示是误导性的；统一会改错误文案，已记入 ADR-0006 §5，未改。
- 测试专用生产接口：`key_info_dat` / `key_info_db` / `store.get_watermark` 仅测试使用，且文档写明保留；
  删除需同时改 vulture 基线与测试，留给后续。
- `tests/test_cli_doc.py::_parser` 的注释仍称 parser「内联在 `main()`」，现可直接 `cli.build_parser()`；
  该文件属 Phase 08 范围，未改。

## 2. 实施的重构（4 个，各自独立提交）

### 2.1 `cli.main` → `build_parser` / `_check_purge_args` / `main`
- 改前 `main` 370 行；改后 `build_parser` 306 行（纯声明，无分支）、`_check_purge_args` 36 行、`main` 35 行。
- 没有做「数据驱动」：argparse 声明本身就是数据，再套一层表只增加间接。
- 证据：57 个 parser（含二级子命令）的 `--help` 文本改前改后 sha256 相同；`tests/cli_defaults.json` 快照不变；
  新增 `tests/test_cli_build_parser.py`（main 确实经 `build_parser`、purge 6 种冲突组合仍退 2）。

### 2.2 `mcp_server._fit_ordered`
- `get_recent_messages` 与 `search_history` 各抄了一份 9 行的取舍逻辑（整份按序列化取最长前缀 → 同秒中间退回秒边界 → 起点那条超预算才切正文），ADR-0005 的「不重不漏」靠两份同步。现在一份。
- 证据：`tests/test_mcp_*.py` + `test_moments_mcp` + `test_store_mcp_adapter` 423 项通过。

### 2.3 `store._upsert_unexcluded`
- `upsert_media_refs` / `upsert_extras` / `upsert_msg_parts` 三份相同骨架（空表提前返回、无事务就 `BEGIN IMMEDIATE`、
  排除判据、写入、`index_unavailable` 翻译）。这是 spec §5.4 的**数据销毁不得复活**规则，原先新增一张回填表要记得抄第四份。
  现在 guard 只在一处；`msg_parts` 的辅助文本写入经 `after` 回调留在同一事务、同一 try 内。SQL 一字不改。
- 注意：`upsert_batch_counted`（messages 本体，带水位线与 inserted 计数）形状不同，未并入。

### 2.4 `usecases._core.index_unavailable`
- 四处手写的 `IndexUnavailable("本地检索库不可用：…", hint="索引库可能损坏；" + INDEX_REPAIR_HINT)`（`chat.py` 三处含一个本地 helper、`media.py` 一处）合成一份；文案逐字不变。

## 3. 评估后**没做**：写闸门同一次开库内去重

- 实测（合成 HOME，300 次 `store.open`）：每次开库 4.8 ms，其中写闸门调用 3 次 × 约 0.5 ms ≈ 1.5 ms（31%）；
  每次闸门 4 次 `Path.resolve`、16 次 `os.path.samefile`（祖先链）。
- 同一调用内**可证明等价**的只有两项重复：`_write_gate_refuses` 先 `resolve(p)` 再进 `container_verdict` 又 `resolve(p)`；
  `_require_guard_resolvable` 与 `container_verdict` 各 `resolve` 一次容器路径。合计约占闸门 25%（≈0.3 ms / 次开库）。
- 不做的理由：① 源码注释（R2-A-008，P1）记录过故障桩按「第 N 次命中」注入，改求值次数会改变故障注入覆盖的位置；
  ② 兄弟路径（db 与 exclusions.db）共享祖先遍历的结果需要证明符号链接 / 大小写不敏感卷下等价，且 TOCTOU 窗口形状改变；
  ③ 收益 0.3 ms 量级，对 MCP 单次调用 7–10 ms 不构成瓶颈。**跨调用缓存安全判定一律禁止**（ADR-0006 §4）。

## 4. 前后对比

| 指标 | 改前 | 改后 |
|---|---|---|
| 最长函数 | `cli.main` 370 行 | `cli.build_parser` 306 行（无分支）；`main` 35 行 |
| 函数数 / >50 行 / >100 行 | 1,181 / 78 / 23 | 1,185 / 78 / 23（拆出的函数各自 ≤306 行，>100 的仍是 `build_parser` 一个，原 `main` 消失，其余不变） |
| 生产代码总行数（含 `usecases/`） | 30,805 | 30,815（+10：新增文档注释与 helper） |
| 「排除 guard + 写入同事务」骨架（store） | 3 份 | 1 份 |
| 预算取舍三步逻辑（mcp_server） | 2 份 | 1 份 |
| 「本地检索库不可用」手写异常构造（usecases） | 4 份 | 1 份 |
| import 边（运行时 / TYPE_CHECKING / 惰性） | 248 / 16 / 29 | 248 / 16 / 29（无新增边、无环） |
| vulture | 基线 32 / 候选 32 | 32 / 32 |

## 5. 测试

| 阶段 | 命令 | 结果 |
|---|---|---|
| 改前（884b309） | `.venv/bin/python -m pytest tests/ -q` | 3712 passed, 9 deselected（468 s，并行负载下） |
| 并入 Phase 08 + 四个重构后 | 同上 | 3788 passed, 1 failed, 9 deselected（386 s）；失败项是 `test_cli.py::test_core_index_hints_name_no_entry_specific_commands`，它断言 usecases 里有 4 条 hint 字面量——即被 §2.4 去重掉的那份重复。断言改为 1 条（保留「不带入口专属命令名」性质）后 `test_cli.py` 130 项通过 |
| 静态 | `ruff check --select F src spike` / `pyright src spike` / `check_import_cycles.py` / `check_vulture.py` | All checks passed / 0 errors / 无环（248·16·29） / 基线 32 = 候选 32 |

各重构提交前另跑了相关子集：cli 144 项、MCP 423 项（见各提交信息）。

## 6. 剩余风险与后续

- ANN 拆分、`store.connect` 搬家需与测试同批改动（ADR-0006）。
- `_export_stickers`（212 行）、`retrieval.search_messages`（185）、`sync.run_sync`（184）仍是长函数，没有重复规则可收，不为数字拆。
- `deny` 参数由各入口传入的隐含契约（§1.4）建议另立变更。
