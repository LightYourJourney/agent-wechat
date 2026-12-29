# ADR-0001：私有产物安全收进 `private.py` 深 module

- 状态：已接受（2026-12-17）
- 相关：[CONTEXT.md](../../CONTEXT.md)「私有产物」、[docs/SECURITY.md](../SECURITY.md)、
  [docs/ARCHITECTURE.md](../ARCHITECTURE.md)

## 背景

「本工具的私有产物」——`index.db`、`exclusions.db`、`tasks.json`、`passphrase.json`、日志与锁、
`tmp/`、导出目录树——共用同一组安全规则：不能落进微信容器、不能经符号链接、属主必须是当前用户、
权限必须收紧到 0600 / 0700（fail-closed）。

这些规则此前散在 `paths.py`、`store.py`、`exclusions.py`、`sync.py`、`media.py` 五个模块里：
`store._harden_db_perms` 与 `exclusions._harden_file_family` 近乎逐行同构，
`sync._prepare_launchd_log` 又重写了「O_NOFOLLOW + 属主 + fchmod 0600」，
`media.ensure_tree` 拥有另一套 fd 级 0700 目录树原语；写闸门调用点在 20+ 个模块共 55 处
（其中 31 处 `refuse_container_write`）。前几轮审查每轮都能发现漏过闸门的新产物，
规则改动也要在多份实现间同步。

## 决定

1. **新建 `src/agent_wechat/private.py`，删除 `paths.py`。** 私有产物的路径常量与推导
   （`HOME_DIR`、`CONTAINER_DATA`、`XWECHAT_FILES`、`container_bundle`、`account_dirs` 等）与
   全部文件系统安全原语同住一个 module：容器/位置写闸门、`harden_file_family(base, *, label)`、
   带属主校验的 `open_append_private`、`ensure_tree`（含 fd 级 0700 目录树原语）、`atomic_write` /
   `atomic_copy` / `sweep_stale_tmp`。所有调用点与测试改向 `private`，旧位置不留转发。
2. **统一错误类 `errors.PrivateArtifactRefused`。** 删除 `ContainerWriteRefused` 与 `OutDirRefused`。
   所有安全/策略拒绝——微信容器写闸门、MCP `out_dir` 放行范围、数据目录位置闸门的全部拒绝、
   符号链接、属主不符、`fchmod` 0600/0700 失败、`ensure_tree` 的安全拒绝——一律抛它。
   「真写不动」的 I/O 失败（`mkdir` / `open` 失败、磁盘满、非法路径段、`atomic_write` 的 `OSError`）
   仍抛调用方原有类（`MediaOutputError` / `HomeUnavailable` 等）；库损坏仍是 `IndexUnavailable`。
3. **`open_append_private` 补齐属主校验**，使所有私有产物原语同口径（`O_NOFOLLOW` + `fstat`
   属主校验 + `fchmod(0600)`）。

## 后果

- **收益**：规则只写一次；新增私有产物继承同一道 seam；安全测试可直接穿过 module 接口覆盖
  符号链接 / 属主 / 权限；删掉 `store._harden_db_perms`、`exclusions._harden_file_family`、
  `sync._prepare_launchd_log`、`media.ensure_tree` 四份重复实现。
- **代价 / 破坏性变更**：`agent_wechat.paths` 模块不再存在；`ContainerWriteRefused` /
  `OutDirRefused` 不再存在，外部按旧类名捕获的代码需改捕 `PrivateArtifactRefused`；
  `open_append_private` 对属主不符的日志/锁由原来的静默 `fchmod` 改为拒绝；
  `store.open()` / `exclusions.standalone()` 的符号链接/权限加固失败错误类从 `IndexUnavailable`
  变为 `PrivateArtifactRefused`；`sync.schedule_install` 的准备日志失败从 `HomeUnavailable`
  变为 `PrivateArtifactRefused`（符号链接/权限收紧）或保持 `HomeUnavailable`（`open` 的 I/O 失败）。
- **约束**：`private.py` 成为路径与安全规则的唯一真相，其它模块不得自行拼 `HOME_DIR` 派生或重写
  0600/0700 / `O_NOFOLLOW` / 属主校验逻辑。

## 修订（2026-12-29，0.8.0）

上面那条约束此前只写在这里，没有东西强制：12 个模块各自拼路径，「有哪些产物」在 `private` 与 `purge` 各有一份、已经对不上，
六把文件锁各写一遍。现在落实为：

- 数据目录顶层有哪些产物、叫什么名字、敏不敏感，唯一清单是 `private.HOME_ENTRIES`；路径一律由 `private.home_path(name)`
  给出，没登记的名字直接报错。`purge` 的产物表与「这是不是本工具的数据目录」的判断都由它推出。
- 跨进程文件锁只有 `private.file_lock` 一种写法（写闸门 → 开锁文件 → 取锁 → 解锁）；各锁只交代自己的路径、等不等、出错说什么。
- `tests/test_home_manifest.py` 扫源码：别处拼 `HOME_DIR / …`（命令行 `--out` 的相对路径除外）或直接用 `fcntl` 就红。
- 第 3 条的「`O_NOFOLLOW` 打开 → `fstat` → `fchmod`」不再用于数据库文件：POSIX 记录锁按进程计，关掉任何一个指向库文件的描述符，
  SQLite 的锁就全没了，两个进程同时用索引时会丢数据、写坏库。`harden_file_family` 改为按路径 `lstat` + 不跟随链接的 `chmod`；
  日志、锁文件与目录照旧按 fd 收紧。

## 备选方案

- **只统一错误类，不搬路径常量**：保留 `paths.py` 路径推导、仅把安全原语搬走或留在 `paths`。
  改动面小，但路径与安全仍分居两处，「私有产物」概念在代码里没有单一归属。
- **把 `ensure_tree` / `atomic_write` 留在原模块**：`media.ensure_tree`、`paths` 的原子写各自保留。
  只收敛了 `store` / `exclusions` 两份文件族加固，目录树与写入原语仍各有一套规则。
- **新模块 + `paths.py` 兼容门面**：保留旧名转发。看似平滑，实际长期存在两套入口，测试仍要
  维护两处 patch 面。本次选择直接硬切并同步全部引用与文档。
