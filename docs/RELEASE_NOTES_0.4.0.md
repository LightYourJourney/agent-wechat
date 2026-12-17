# 0.4.0 发布说明（2026-12-17）

本版本是一次架构深化：把「私有产物」的路径常量与全部文件系统安全规则收进一个深 module
`private.py`，并统一安全/策略拒绝的错误类。完整决策见
[ADR-0001](adr/0001-private-artifacts-module.md)。

## 破坏性变更

- **`agent_wechat.paths` 已删除，改为 `agent_wechat.private`。**
  `private.py` 承接原 `paths.py` 的全部内容（路径常量与推导、容器/位置写闸门、原子写、
  私有追加），并新增 `harden_file_family(base, *, label)`、`ensure_tree`（从 `media.py` 迁入）、
  带属主校验的 `open_append_private`。旧位置不留转发；所有调用点与测试改向 `private`。
  外部代码如 `from agent_wechat import paths` 或 `monkeypatch.setattr(paths, ...)` 需改为 `private`。
- **`errors.ContainerWriteRefused` 与 `errors.OutDirRefused` 已删除**，合并为
  `errors.PrivateArtifactRefused`（仍是 `AgentWeChatError` 子类）。
  - 现在抛 `PrivateArtifactRefused` 的情形：微信容器写闸门（`refuse_container_write` /
    `refuse_container_out`）、MCP `out_dir` 放行范围与 `AGENT_WECHAT_MCP_OUT_ROOTS` 配置拒绝、
    数据目录位置闸门的全部拒绝（非绝对路径、根、系统/共享目录、用户主目录或其祖先、非本工具目录、
    不是目录、目录不可读）、符号链接、属主不符、`fchmod` 0600/0700 失败、`ensure_tree` 的同类安全拒绝。
  - 仍保持原错误类的情形：「真写不动」的 I/O 故障——`ensure_tree` 的 `mkdir` / 打开失败与非法路径段
    仍是 `MediaOutputError`；`ensure_home_dirs` 的 `mkdir` 失败等仍是 `HomeUnavailable`；
    索引库损坏/连接失败仍是 `IndexUnavailable`。
- **`open_append_private` 补齐属主校验**：`O_NOFOLLOW`、`fstat` 校验属主、`fchmod(0600)` 统一口径；
  属主不符 / 符号链接 / `fchmod` 失败抛 `PrivateArtifactRefused`（此前符号链接裸抛 `OSError`、属主不校验）。
- **内部重复实现已删除**：`store._harden_db_perms`、`exclusions._harden_file_family`、
  `sync._prepare_launchd_log`、`media.ensure_tree` 不再存在；索引库与排除清单的文件族加固改走
  `private.harden_file_family`，launchd 日志预建复用 `private.open_append_private`。

## 新增 / 迁移

- 新接口：`private.harden_file_family(base, *, label)`、`private.open_append_private`、
  `private.ensure_tree`、`private.safe_part`（供 `media` 的导出路径校验复用）。
- 领域词表 `CONTEXT.md` 新增「私有产物」词条；新增 `docs/adr/0001-private-artifacts-module.md`。
- 测试：`tests/test_paths.py` 重组为 `tests/test_private.py`，并新增针对合并后接口的直测用例
  （`harden_file_family` 缺文件/符号链接/属主/fchmod、`open_append_private` 新属主校验与符号链接、
  `ensure_tree` 的安全拒绝 vs I/O 故障归类）。
- 文档：`ARCHITECTURE` / `SECURITY` / `CONTRIBUTING` / `README` 同步模块名与职责。

## 文档索引

- [ADR-0001：私有产物安全收进 private.py 深 module](adr/0001-private-artifacts-module.md)
- [CHANGELOG](CHANGELOG.md)
