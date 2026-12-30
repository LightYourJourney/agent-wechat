# ADR-0006：Phase 06 模块边界评估——只收重复，不机械拆大模块

- 状态：已接受（2026-12-21）
- 相关：[docs/audit/quality-06-architecture.md](../audit/quality-06-architecture.md)（数据与逐项结论）、
  [ADR-0001](0001-private-artifacts-module.md)、[ADR-0003](0003-usecases-module-seam.md)

## 背景

`store.py` 2993 行、`vector.py` 2726 行、`media.py` 2343 行、`purge.py` 1948 行、`cli.py` 1858 行。
体量大不等于边界错：本轮实测 import 无环（运行时顶层边 248 条）、跨模块**私有名**引用只有 14 处，
重复的 6 行以上代码块只有 5 组。真正值得动的是少数几处「同一条规则抄了几份」。

## 决定

1. **只做能证明行为不变的去重**：`store._upsert_unexcluded`（三张按 msg_key 键控的回填表共用「排除判据与写入
   同事务」骨架）、`usecases._core.index_unavailable`（四处同文案的异常翻译）、`mcp_server._fit_ordered`
   （两处预算取舍）、`cli.build_parser` / `_check_purge_args`（把 370 行的 `main` 拆成声明 / 组合闸 / 分发）。
2. **不拆 `vector.py` 的 ANN 块（55 个函数、约 760 行）**：边界本身干净（只依赖 4 个非 ANN 名字、被 5 处调用），
   但 `tests/` 里有 95 处对 `vector.<ann 名>` / `monkeypatch` 字符串的引用（11 个文件），搬走后
   `monkeypatch.setattr(vector, "usearch_installed", …)` 这类打在旧模块上的替身会**静默失效**（ADR-0003 同款坑）。
   要拆须与测试改动同一批、在没有其它代理改 `tests/` 的窗口做；届时 ANN 模块不得反向 import `vector`。
3. **不把 `store.connect` / `open` / 迁移管理移出 `store`**：`store.DB_PATH` / `store.open` 被 65 个测试文件、
   241 处直接 patch，91 处生产调用；搬家只换命名空间、不降低复杂度。
4. **写闸门（`private._write_gate_refuses` / `container_verdict`）不做缓存、也不改求值次数**：每次开库 3 次
   闸门调用、每次约 0.5 ms（占 `store.open` 约 31%）。同一调用内可省的只有「路径解析两次、容器解析两次」
   （约 25%，≈0.3 ms/次开库）；而 `_write_gate_refuses` 的注释记录了「按第 N 次命中注入的故障桩」依赖求值次数
   （R2-A-008，P1）。收益不抵对最敏感的安全闸做行为等价证明的成本，**不做**；任何跨调用缓存安全判定一律禁止。
5. **用例层 `usecases.index_unavailable` 不换成 `store.index_unavailable`**：后者按「锁 / 缺表」挑不同 hint 与异常类，
   换过去会改变 CLI / MCP 的错误文案。是否统一属行为决定，留给单独的变更。

## 后果

- 去重后新增一张按 msg_key 键控的回填表，走 `_upsert_unexcluded` 就自带排除 guard。
- ANN 拆分、连接层搬家被明确记为「需要测试同批改动」的后续工作，下一位读者不必重新评估。

## 修订（2026-12-29，0.8.0）

- **第 5 条已单独裁定为统一**：读不了索引时只有一种文案「本地检索库不可用：…」（库在、主表还没建时是「本地索引还没有建好：…」），
  提示按成因挑，唯一来源是 `store.index_unavailable`；`exclusions.db` 坏了另说「排除清单不可用：…」（`exclusions.unavailable`；一条查询同时读两个库，SQLite 不说是哪个坏，报索引库坏了之前先问一次 `exclusions.damaged`）；第 1 条里提到的 `usecases._core.index_unavailable` 随之删除。写入失败用同一个函数、
  换文案开头（`what=`）。`semantic_search` 的 `VectorError` 不并进来：混合检索靠这个类型退回关键词。
- 第 3 条不变：`connect` / `open` / `open_readonly` 仍在 `store`、语义不动，只在其上加了查询用的 `store.reading()`。
