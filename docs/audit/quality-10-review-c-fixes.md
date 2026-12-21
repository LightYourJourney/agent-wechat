# quality-10：终审 C（任务注册表韧性与小项）问题修复

审查对象 `4707fb2`，清单与探针见终审 C 报告。每条先独立复现，成立的先写失败的回归测试
（`tests/test_final_review_c.py`，tmp 目录 + 合成数据）、确认红的原因对，再修。

| # | 结论 | 处理 |
|---|---|---|
| 1 P2 坏注册表被非销毁登记「修好」后抹掉别的进程的在飞任务，purge fail-closed 随即放行 | **成立**。`_persist_locked` 读不出盘时 `merged = dict(_tasks)` 整表覆写，B 的记录不可找回，`claim("purge_chat")` 随后放行 | 非销毁登记先把坏文件**改名留底**为 `tasks.json.unreadable`（0600）再只带本进程自己的记录落盘；留底在时 `running(strict=True)` 与销毁类 `claim` 继续拒绝，hint 列出实际存在的坏文件 / 留底与 `rm` 命令；`doctor` 报出留底。见下 |
| 2 P2 常驻进程里注册表读不出来时 status / running 用旧视图照答 | **成立**。`_load_locked` 读失败原样保留 `_tasks`，别的进程已退出的记录仍答 running | 读失败时内存视图只留 `pid == 本进程` 的记录；单条查询答不出别人的 → `HomeUnavailable`；**列表一律 `HomeUnavailable`**；`running()` 非 strict 只返回自己的 |
| 3 P2 `tasks.update` 吞写失败后一次性字段丢失 | **成立**。`skipped` / `degraded` / `processed` 只报一次，写失败后任务以干净 done 收尾 | 写失败的字段并进按任务的待补字典 `_pending`；下一次成功的 `update` 或 `_finish` 先补它们、再盖新值；`_finish` 自己写失败时并进 `_unsaved` 的终态补写 |
| 4 P2 `ChatContext(account, fresh=True)` 显式账号也清缓存 | **成立** | 只在 `account is None` 时 `invalidate()` |
| 5 P2 旧布局识别正则不限 32 位 | **成立**（`2024/`、`cafe/` 这类短 hex 名目录都会进提示；`photos/` 含非 hex 字符，修前也不匹配，测试一并钉住） | `artifacts._LEGACY_CHAT_DIR` 改 `[0-9a-f]{32}`；注释里「= chat_index.is_chat_dir」改为说明它更严 |
| 6 docstring：`retention.inventory`「纯只读」 | **成立** | 如实写成「不改库内容，但 WAL 库只读打开也可能留下 `-shm` / `-wal` 边车文件」；行为不变 |

## 第 1 条的设计

- 留底用 `os.replace`（同目录、原子）+ `os.chmod(0600, follow_symlinks=False)`；注册表本身由 `atomic_write` 以 0600 建出，
  数据目录 0700，所以留底沿用同一权限口径。改名 / 收紧失败 → `HomeUnavailable`，坏文件原样留着，**不退回覆写**。
  没用 `harden_file_family`：它以 `O_RDONLY` 打开，权限为 0 的坏文件（本条要覆盖的情形之一）打不开，且属主不符时抛
  `PrivateArtifactRefused`，会让一次本该成功的非销毁登记失败（Phase 07 D1 要求登记 / 进度写不因此失败）。
- 留底之后落盘只带 `pid == 本进程` 的内存记录：内存里别人的记录可能是旧视图，写回去等于伪造。别人的真实记录在留底里，
  不会被新表「假装知道」。
- 解除条件是**人**确认没有任务在跑后删除留底（TROUBLESHOOTING §2.7）：自动判断不了——留底里的任务是否还活着，
  正是读不出来的东西。
- 新旧留底并存时后者覆盖前者（同为读不出来的注册表）。
- 契约变更：`tests/test_purge_registry_failclosed.py::test_non_destructive_behaviour_is_unchanged_on_a_corrupt_registry`
  原来钉的是「claim 把坏文件修好」，现按新契约改写并更名为 `test_non_destructive_behaviour_on_a_corrupt_registry`：
  非销毁登记照旧成功、新表可用，**新增**断言坏文件原样留底、`running(strict=True)` 与销毁类 claim 在留底在时拒绝、
  删留底后恢复。弱的断言一条没删。
- 文档：`TROUBLESHOOTING.md` §2.7、`RELEASE_NOTES_0.7.0.md` 表格 tasks.json 一行、`DATA_MODEL.md` 数据目录清单、`CHANGELOG.md`。

## 第 2 条的设计

选「读失败只照答自己」而非「对旧视图跑 `_harvest`」：`_harvest` 看 pid 存活，B 的 pid 若被复用或 B 仍存活但记录早已不在盘上，
旧视图仍会答 running；只有放弃旧视图才对。**列表**也选一律报错：它回答的是「所有进程的任务」，只剩自己几条就是把
残缺的表当成完整的答——与 Phase 07 D2「不把故障答成空 / 未知」同一立场。代价：本进程有任务在跑、注册表坏掉时，
`get_task_status()`（不带 id）报「读不出来」，带 id 查自己的任务仍可用。

## 第 3 条的设计

`_pending` 与 `_unsaved` 分开：`_unsaved` 在 `_persist_locked` 里**覆盖**到合并结果上（终态必须赢），而进度字段要让
后到的值赢（`rows` 是绝对值，旧的 `rows=10` 不能盖掉后来成功写入的 `rows=20`）。所以待补字段在 `update` / `_finish`
里**先**并进记录、再盖本次字段，落盘成功后才清；终态写失败时由 `_stash_unsaved` 把它们并在终态下面一起进 `_unsaved`。

## 第 4、5 条

- 4：显式账号路径本来就不依赖探测结果，清缓存只会让别的并发调用白白重新探测。
- 5：`chat_index.is_chat_dir` 的 `[0-9a-f]+`（渲染侧）**未改**——本次只改清单指明的识别侧；两者的松紧差异记在遗留。

## 已知遗留（未改）

- `chat_index._CHAT_DIR` 仍是 `[0-9a-f]+`（枚举侧 / 渲染侧共用），与识别侧不再一致；会话目录名恒为 32 位 md5，改严无功能影响，但不在本清单内。
- 留底**没有**进 `purge.known_artifacts()`（该清单有条目数红线，且留底在时 `purge` 本就拒绝、到不了删除阶段；人工删除即可）。
- 留底只在 `purge` 与 `doctor` 处可见；长期不 purge 的用户会让 `tasks.json.unreadable` 一直留在数据目录（几 KB，0600）。
- 留底在时若另有进程再次把 `tasks.json` 写坏，新留底覆盖旧留底（两份都不可读，旧内容不再保留）。
- `ruff check --select F src tests` 在 `tests/` 里有本次之前就存在的告警（未触碰）；本次改动的文件与 `src` 均 0 告警，`pyright` 对改动文件 0 错误。
