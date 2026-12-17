# ADR-0003：收起 `usecases` 的包级查名 seam，测试改用合成数据

- 状态：已接受（2026-12-18）
- 相关：[CONTEXT.md](../../CONTEXT.md)「入口用例」、[docs/ARCHITECTURE.md](../ARCHITECTURE.md)、
  [docs/CONTRIBUTING.md](../CONTRIBUTING.md)

## 背景

2026-11-21 把 1804 行的 `usecases.py` 拆成 `usecases/` 子包后，包 `__init__.py` 仍是重导出面
（外部继续写 `usecases.xxx`），而子模块间调用直接 `from .xxx import name` 绑定的是 import 期
对象。测试长期用 `monkeypatch.setattr(usecases, "message_media", …)` / `ChatContext` 等 154 处
包级替身（另有字符串路径与 `pkg_context` 形式）替换用例函数；拆包后这些替换只改包属性、对
子模块里的局部名无效。当时的补丁是在 `_core` 里加三个包级查名助手：

- `pkg_call(name, *args, **kwargs)`：每次调用运行时 `import agent_wechat.usecases` 再
  `getattr`；
- `pkg_context(account)`：经包取 `ChatContext` 再构造；
- `pkg_clamp_limit(n, bounds)`：经包取 `clamp_limit`。

另外 `usecases/media.py` 有 `_voice_keys_for`「测试接缝」包装（生产就是 `media.voice_body_keys`），
`retrieve.build_vector_index` 也经包查 `start_vector_build`，`__init__.py` 还重导出了
`_decode_extra` / `_state_of` / `_voice_keys_for` 三个测试专用私有名。

这层 seam 不是任何真实变化点：它只为「测试打在包上」存在，让包路径成为隐含接口，模块边界、
类型检查与 vulture 都看不见真实调用图。

## 决定

1. **删除包级查名**：移除 `_core.pkg_call` / `pkg_context` / `pkg_clamp_limit`；原先经这三个
   助手与包查名完成的调用改经**定义模块的属性**（`_core.ChatContext(account)`、
   `_core.clamp_limit(...)`、`_core.collect_degradations(...)`、`uc_media.message_media(...)`；
   同模块内直接调用），`build_vector_index` 直接调用同模块的 `start_vector_build`。其余既有的
   跨子模块稳定助手（如 `_resolve_out` / `_decode_part` / `_refresh_roster`）仍按原导入方式，
   本次不重排。
2. **`usecases/__init__.py` 保留公开重导出面**（外部 `cli`/`mcp_server`/调用方仍写
   `usecases.xxx`）；删除 `_decode_extra` / `_state_of` / `_voice_keys_for` 三个测试专用私有
   重导出，直调测试改从定义子模块导入。
3. **删除 `_voice_keys_for` 包装**：`message_media` 调用点直接 `media.voice_body_keys(account)`；
   测试不再 patch 该函数，改用合成 `media_0.db`（加密 VoiceInfo 表 + 合成密钥缓存）走真实
   语音本体判定。
4. **测试不再打用例函数替身**：154 处 `monkeypatch.setattr(usecases, ...)` 与字符串/子模块形式
   全部移除；测试改搭合成数据（真实 sqlcipher 加密库 / `index.db` / 合成导出媒体文件）跑真实
   core + usecases。不为此引入新的 core 行为替身；仓内原有专门做故障注入的测试（os / 权限 /
   驱动错误）保持不变。删除两条只验证包级查名机制的测试
   （`test_patching_collect_degradations_at_package_level_reaches_chat_context` 与
   `test_foreground_pkg_call.py`）。
5. **基准同步**：`scripts/bench_media_budget.py` 不再 monkeypatch
   `mcp_server.usecases.message_media`，改为搭合成索引（250 条已导出媒体消息 + 250 条未命中
   key）调用真实 `mcp_server.get_message_media`，用 `cProfile` 统计 `MessageMediaResult.head`
   调用次数（门槛仍为 ≤600，实测约 457 次）。

## 后果

- **收益**：调用图显式、类型检查与静态分析可见；删除三个查名助手与 `_voice_keys_for` 包装；
  测试数据真实流经 core 与 usecases，不再有「包属性 patch 静默失效」类假绿。
- **代价 / 破坏性变更**：`usecases` 不再导出 `_decode_extra` / `_state_of` / `_voice_keys_for`；
  `usecases.media._voice_keys_for` 与 `_core.pkg_*` 删除；测试中按包属性替换用例函数不再生效
  （改从定义模块导入或改用合成数据）。测试文件改动面大（40+ 文件），行为断言尽量保持等价。
- **版本**：升 `0.6.0`，发布说明见 [RELEASE_NOTES_0.6.0.md](../RELEASE_NOTES_0.6.0.md)。

## 备选方案

- **保留包级查名但集中成依赖门面**：测试继续替身，seam 仍在且更重。
- **合并回单文件 `usecases.py`**：查名自然消失、测试 patch 面不变，但放弃 7 个子模块拆分。
- **测试 patch 迁到定义子模块**：改动最小，但仍是「用替身换掉用例行为」，未满足用真实数据
  覆盖用例路径的诉求。
- **构造函数/参数依赖注入**：每个用例签名带 `deps`，最显式但波及所有出入调用点，收益不成比例。
