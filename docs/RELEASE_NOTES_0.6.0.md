# 0.6.0 发布说明（2026-12-18）

本版本收起 `usecases` 子包的包级查名 seam：内部互调改为经定义模块属性，测试全面改用合成数据
走真实 core + 用例。完整决策见 [ADR-0003](adr/0003-usecases-module-seam.md)。

## 模块与接口变更

- **删除包级查名助手**：`usecases._core` 的 `pkg_call` / `pkg_context` / `pkg_clamp_limit` 不再存在。
  子模块之间互调一律经定义模块属性（`_core.ChatContext`、`_core.clamp_limit`、
  `_core.collect_degradations`、`uc_media.message_media` 等）；同模块内直接调用；
  `build_vector_index` 直接调用同模块的 `start_vector_build`。
- **删除测试专用导出与包装**：`usecases/__init__.py` 保留公开重导出面，但不再导出
  `_decode_extra` / `_state_of` / `_voice_keys_for`；`usecases.media._voice_keys_for` 包装已删，
  `message_media` 直接调用 core `media.voice_body_keys(account)`。需要私有判据的测试改从
  `agent_wechat.usecases.media` 导入。
- **测试策略**：移除 154 处 `monkeypatch.setattr(usecases, ...)` 包级打桩及字符串/子模块形式，
  改搭合成数据（真实 sqlcipher 加密库、`index.db`、合成导出媒体文件）跑真实 core + usecases；
  不引入新的 core 行为替身，原有故障注入测试保持不变。删除两条纯包级查名机制测试
  （`test_patching_collect_degradations_at_package_level_reaches_chat_context` 与
  `test_foreground_pkg_call.py`）。
- **基准**：`scripts/bench_media_budget.py` 改为合成索引（250 条已导出媒体消息 + 250 条未命中
  key）调用真实 `mcp_server.get_message_media`，用 `cProfile` 统计 `MessageMediaResult.head`
  调用次数；门槛仍为 ≤600（本机实测约 457 次，耗时随机器负载约 0.35–1.5 s）。

## 文档与版本

- 新增 `docs/adr/0003-usecases-module-seam.md`；更新 `CONTEXT.md`「入口用例」词条与
  `docs/ARCHITECTURE.md` 用例层说明；同步 `README.md`、`CHANGELOG.md`；版本升 `0.6.0`
  （`pyproject.toml`、`__init__.py`、`uv.lock`）。
