# 质量提升 Phase 08：测试体系与 CI 完善

> 范围：测试有效性审查（全量静态扫描 + 一次动态探针 + 变异验证）、PLAN 列的 10 类测试补充、CI 与打包门禁。
> 不改 `src/` 生产代码（本阶段**没有**发现需要改生产代码的缺陷）。数据安全：全程合成数据、临时目录，未触碰
> `~/.agent-wechat` 与微信容器。
>
> **起点说明**：派发时说 worktree 已含 Phase 00–04、07，实际 worktree 停在 `fb34cbb`（0.6.1，未含那些合并）。
> 我在自己的 worktree 分支上 `git merge --ff-only fix/comprehensive-quality-improvement`（快进到 `f14e77b`，
> 无冲突、无丢弃）后才开工；a21a2b5 与 quality-01…07 报告都在这个基线里。

## 1. 测试有效性审查

**方法**（不是只抽样，而是对全部测试函数做机械扫描，再对命中项人工读代码）：

| 手段 | 范围 | 产出 |
|---|---|---|
| AST 静态扫描（断言形态、无断言、绝对耗时、`not …exists()`、未种子的 `random`、端口、`sleep`、同名 / 同体） | `tests/test_*.py` 全部，约 3,070 个测试函数（参数化展开后 3,666 个用例） | 下表 |
| **动态探针**：给 `monkeypatch.setattr` 加计数——只统计「在测试函数体内定义的桩函数」，用例通过后桩一次都没被调用就上报（= 被打桩的逻辑根本没走到） | 全量（前 81% 一次跑完，后 19% 因 `/tmp` 被清掉而重跑，见 §1.3） | 59 条，人工分类 |
| **变异验证**：对每个发现与每个新用例，改生产代码（临时、跑完立刻还原）看用例是否红 | 本阶段所有改动 / 新增 | 见各条 |

### 1.1 全量静态扫描结果（量化）

| 项 | 数量 | 结论 |
|---|---|---|
| 重复测试 | **2 对逐字相同**（`test_chat_html.py` / `test_chat_md.py` 里的 `test_sticker_label_is_chinese`、`test_sticker_gone_makes_no_local_presence_claim`：都只断言 `chat_text` 的常量，与 md/html 渲染无关）；另有 10 个跨文件同名但**函数体不同**的（两个渲染器的孪生用例等）——逐个看过，保留 | 已修：删 md 里的两条副本，保留 html 的 |
| 过度 mock | 每个测试平均 0.48 次 `monkeypatch.setattr/setitem`；≥5 次的 13 个、≥8 次的 2 个（都在 `test_private.py`，各带 5–6 条断言）；**没有**「≥5 次打桩且断言 ≤1 条」的用例 | 无需处理；真正的风险不是打桩多，而是「桩没触发」，见 §1.3 |
| 只验字段存在 | 所有断言都是存在性形态（`is not None` / `"k" in d` / 真值）的用例 15 个（占 0.5%），其余绝大多数是对内容的 `in` 判断 | 1 个确认偏弱并已加强（`test_search_still_works_when_roster_refresh_fails`，见 §1.2 ④）；其余 14 个断言的是具体字符串 / 文案，保留 |
| 没有断言语句的测试 | 13 个，**全部读过**：9 个是「不抛」契约（`refuse_mcp_out` 放行、`create_server` 接受回环地址、清扫容忍不可读目录…，被测函数失败时自己抛）、3 个靠 `_check` 辅助函数里的断言、1 个靠 `json.dumps` 抛错 | 1 个有「被测逻辑消失仍绿」风险，已加强（`test_a_failing_warm_up_is_swallowed`） |
| 绝对耗时断言 | 19 条断言 / 14 个用例（等待类 `mcp_round4/7`、`shape_round5`；ReDoS 线性类 `appmsg_value_filters`、`media`、`media_ffmpeg`；`bootstrap` / `decrypt_regressions` 的「不等满超时」） | 实测余量：12 个用例实际 ≤0.35 s 对上界 ≥1–5 s（≥3 倍到 100 倍）；最紧的两条是 `capture_stops_as_soon_as_lldb_exits_early`（3.03 s 对 6 s，**上界相对其 `timeout=8`**，3 s 来自实现里的固定等待而非 CPU）与 `read_capture_stops_after_the_settle_window`（3.01 s 对 10 s）。**不改**：全是「不等满超时 / 不是二次复杂度」的相对判据，改成更松就是降强度；记入风险（§5） |
| 可能随机失败 | 测试代码里**未种子的 `random.*`：0**；端口：只有 `create_server(host, 0)`（临时端口）；`time.sleep` 27 处（子进程挂起桩、`test_store` 为跨秒边界的 `sleep(1.1)`、几个 `tasks` 的毫秒级让出）；`test_properties.py` 的 6 个 hypothesis 用例默认**每次随机**（`max_examples=100, deadline=None`），失败时 hypothesis 会打印反例，但 CI 是一次性环境、不能回放 | 不改；hypothesis 是否 `derandomize` 是取舍，列入风险 |
| 与实现细节强绑定 | 没有做专门的量化（没有可靠的机械判据）。读过的 ~60 个用例（探针与变异过程中）里，绑定内部名的都是**有意的**接线断言（如 `test_default_opener_uses_allowlisted_redirect`，docstring 写明「断言的是接线」） | 未发现需改 |

### 1.2 确认失效并已修复（与 a21a2b5 同类：测试绿，但不再测原场景）

每条都用**变异**复现了「旧用例不红、新用例红」。

① **`test_export_media_partial_write_is_unlinked`（tests/test_media.py）——查的是旧布局的路径**
`export_media` 自 ADR-0004 起写进 `{out}/{账号目录}/{cm}/…`，而用例的第二半仍查 `out / cm / … / beef.jpg`（直调 `save_artifact(out, …)`
才落在那里），所以「写失败不留半成品」在导出路径上**恒真**。变异：去掉 `private._atomic` 失败时 `tmp.unlink`，**旧用例仍绿，新用例红**。
修法：导出路径改查 `acct_root(out, account)/cm/image/2026-09` 下的 `beef.jpg*`（含临时文件），并在同一夹具里撤掉故障注入再导一次，断言产物恰好
落在被查「不存在」的位置（正对照）。

② **`test_decrypt_out_plaintext_never_exists_with_group_or_other_bits`（tests/test_cli.py）——观察点从不触发**
用例靠包住 `Path.chmod` 在每次 chmod 前扫目标目录；`atomic_copy` 建出时就是 0600、早已不调 `Path.chmod`，探针报告桩零次调用，`lax == []` 恒真。
修法：观察点换成 `os.fsync` / `os.replace` / `os.chmod` / `os.fchmod` 之前，并断言「确实扫到过含明文的文件」；新增**负对照**用例（把落盘换回「先按 umask 写、再 chmod」，
必须报出 `0o644`）。变异：`cmd_decrypt` 把 `mode=0o600` 改成 `0o644` → 新用例红（旧用例绿）。

③ **三个「注入故障只断言没抛 / 是 None」的用例补上触发证据**：`test_a_failing_warm_up_is_swallowed`（tests/test_mcp_round3.py，
被测的预热整段消失仍绿）、`test_current_account_timeout_returns_none`（tests/test_account.py）、`test_voice_body_keys_is_none_when_the_passphrase_is_unavailable`
（tests/test_media.py）。当前探针确认这三个桩**都被触发**，所以不是现存的空转，是防将来的。

④ **`test_search_still_works_when_roster_refresh_fails`（tests/test_reader_export_pipeline.py）**：没先建索引、只断言 `"hits" in res`，对空库本来就答空 hits。
现在先导出、桩里记触发次数、要求搜到「开会」那条群消息。变异（`_refresh_roster` 不再吞 `AgentWeChatError`）→ 红。

⑤ 删除两条逐字重复的用例（见 §1.1）。

### 1.3 动态探针：「被打桩的逻辑没走到」

规则：用例**通过**，且测试函数体内定义并 `monkeypatch.setattr` 进去的函数 / lambda，在整条用例里从未被调用。
共上报 **59 条**（前 81%：51 条；后 19% 重跑：另 8 条，与前一段交界处重复 1 条已去掉），**人工逐条分类**：

- **真空转：1 条**——§1.2 ②（`watching_chmod`）。
- **有意的「不许被调用」桩（tripwire）**：绝大多数——`boom` / `_no_write` / `pytest.fail` 形态，被调用即红，没被调用就是通过的预期（如 `_no_pkill`、`getpgid` 桩、「离线不许联网」「不许重扫」「HMAC 失败不许落缓存」）。
- **冗余的防御性桩**：`tasks.update` 的 no-op、`getuid` 的 lambda（SUDO_UID 路径不会走到）、`display_name` 的 boom（批量取名走另一条）等。
- **接线对照里的桩**：`test_default_opener_ignores_proxies` 的 `getproxies` 桩只有在「被简化成 `build_opener()`」时才会被触发，当前代码不触发是正确的。
- 少数「spy 记录再断言没发生」的（`test_small_account_does_not_build_ann`）：被测回归一旦发生 spy 必被调用，不是空转。

注：探针脚本与第一次的全量输出放在 `/tmp/p08/`，**中途 `/tmp` 被外部清空**（`/tmp/qa` 也不在了），第一次跑到 81% 的原始输出随之丢失（上面的分类是在输出还在时做的）；
后 19%（`test_shard_skip…` 之后的文件）在 `~/.cache/p08/` 下重跑。探针是临时工具，**没有入库**（它会换掉 `pytest.MonkeyPatch.setattr`，不适合进门禁）。

### 1.4 同类「布局」失效的排查

`assert not (…).exists()` 共 202 处（约 120 个用例）。对其中**产物目录类**（媒体、聊天导出、朋友圈、purge 的导出目录，约 25 处）逐个核对路径构造：
核对结果：除 §1.2 ① 外，路径都经 `acct_root` / `artifacts.chat_dir` / 生产给出的 `res.out_dir` 构造，或有正对照（例如 moments 的
`_assert_confined` 同时断言「恰好存了 2 张 32 位 hex 名的 jpg」）。其余 ~175 处断言的是 `index.db` / `exclusions.db` / `HOME_DIR` / `tasks.json` 等**从未搬过家**的路径，
或是 `not X.exists() or not any(...)` 形态（接受目录不存在，对布局漂移不敏感但也不会假阳性）。

## 2. 补充的测试（PLAN 的 10 类）

| # | 类别 | 已有（本阶段确认） | 本阶段新增 |
|---|---|---|---|
| 1 | Property-based | `test_properties.py`（6 个 hypothesis）、`test_short_index.py` 随机 1–2 字查询 | `test_seeded_properties.py`：固定种子随机循环——msg_key 往返（5 种子 × 200 随机键）、人工备份往返（5 种子）、增量≡全量（5 种子）、中断续跑（5 种子） |
| 2 | Differential | `test_differential.py`、`test_retrieval_consistency.py`（独立 oracle，4 条检索路径）、基准脚本的新旧对照 | 增量导出 ≡ 一次从零导出（逐键、正文、时间、发送方）；CLI ≡ MCP ≡ WebUI |
| 3 | 跨模块集成 | 各 `*_regressions` 多为两三个模块 | **`test_e2e_synthetic_flow.py`**：导入 → 检索 → 上下文 → 媒体关联 → 人工编辑（OCR/ASR 校正、事实记忆）→ 切号 → 再导 → 增量 → purge 预览（列出人工记录）→ 备份 / 销毁 / 重导 / 恢复；双账号同联系人。只桩 OCR/ASR 引擎、微信进程探测（沿用 `FakeWeChat`）、`purge._run` |
| 4 | 多账号隔离 | `test_account_scoped_artifacts.py`、`test_account_switch.py`、`test_vector_rebuild_accounts.py` | e2e 里 A/B 同联系人同文件键：检索、上下文、媒体状态、OCR 校正、事实记忆互不可见；`test_no_read_tool_leaks_the_other_accounts_messages`（8 个 MCP 读工具 × 双向）+ 「确实各自有数据」的反恒真对照 |
| 5 | 旧 schema 升级 | `test_migrations.py`（旧库升级保行、回滚、锁冲突、未来版本拒绝、v5 / v9 专项） | **无新增**——历史各版 DDL 在仓库里没有可复原的来源，做不了「逐版本升到最新」的链式用例；列入风险 |
| 6 | 长任务中断恢复 | `test_fault_injection.py`、`test_sync_audit.py`、`test_tasks.py`、`test_vector_dirty.py`、`test_reliability_07.py` | `test_an_export_killed_between_batches_resumes_to_the_same_index`：BATCH=3，在随机的第 N 批写入处以 `BaseException`「杀进程」，续跑只补缺的行，最终索引与不中断的导出逐行相同，再跑为空增量 |
| 7 | 数据保全 | `test_retention.py`、`test_purge*.py` | e2e 的备份→销毁→重导→恢复；随机往返的摘要逐字节相同、幂等 |
| 8 | MCP 最终响应契约 | 27 个文件走 `call_tool`，`test_mcp_efficiency` / `test_mcp_short_keys` 等 | `test_cli_mcp_consistency.py`：7 个读工具经 `server.call_tool` 的最终文本——单文本块、无 `structuredContent`、**紧凑 JSON**、预算内、无本机绝对路径；四类错误统一为 `{error[,hint]}`；发出的短键原样回传给 context / media 能取到同一条 |
| 9 | 真实渲染器预算最优性 | `test_mcp_budget_fit_axes.py`（`test_model_renderer_matches_bruteforce`、`test_media_two_axes_match_bruteforce_with_the_real_renderer`，对暴力枚举比较） | 无需新增（a21a2b5 已修过它的夹具） |
| 10 | CLI / MCP / WebUI 一致性 | `test_webui*.py` 各管各 | **`test_cli_mcp_consistency.py`**：search（`retrieve`↔`search_messages`、`search`↔`search_history`）、context（4 组 before/after）、export_plan（歧义候选集合相同且不动索引、未命中的入口专属提示、实际导出的逐键相同）、WebUI 的 `/api/search`·`/api/evidence`·`/api/media` ↔ MCP |

**变异验证**（均已还原，`git status` 干净）：媒体 `exported_path` 退回旧布局、purge 预览丢人工盘点、检索去掉账号过滤（两个不同用例各自变红）、
`edit_derived` 不落新文本、`import_manual` 不写行 / 写坏一列、前向扫描漏掉水位线后第一行、短键字段互换、CLI context 前后窗口对调、
MCP 丢一个邻居、MCP 最终文本改成缩进 JSON——全部被对应用例打红。

## 3. CI 与打包门禁

`.github/workflows/ci.yml`：**原有 `gate`（含回退后端 `AGENT_WECHAT_DECRYPT=cli` 的全量复跑）与 `base-install` 一字未动**，新增 `package` job（macos-15、
`uv run --no-project --python 3.12 python scripts/check_package.py`）。

`scripts/check_package.py`（本地与 CI 同一入口，退出码 0 通过 / 1 不通过 / 2 这一步没跑起来——缺 uv、Python < 3.11、构建失败，不当通过）：

1. **版本一致性**：`pyproject.toml` == `agent_wechat.__version__`（AST 读，不 import）== `uv.lock` 里本包版本；`uv lock --check --offline`。
2. **构建**：`uv build`（sdist → 由 sdist 构建 wheel，所以 sdist 自足也被验证）。
3. **包内容**：wheel 的 48 个 `.py` 与 `src/agent_wechat/**` **逐字节相同**、无多余非 `.py`（本包没有需要随包分发的数据文件，已核对）；顶层只有 `agent_wechat/` 与 `dist-info/`；
   无 tests / docs / spike / scripts / security / 本机状态目录 / 数据库 / 密钥形文件 / `.pyc`；**构建机的仓库根与用户主目录绝对路径不得出现在任何文件里**；LICENSE（GPL）、METADATA
   （名称、版本、`Requires-Python`、`Provides-Extra: semantic`、五个核心依赖）、两个入口点齐全；sdist 白名单 = `PKG-INFO / pyproject.toml / README.md / LICENSE / .gitignore / src/agent_wechat/**`。
4. **隔离安装冒烟**：新 venv 只装这份 wheel；`HOME` 与 `AGENT_WECHAT_HOME` 都指向临时目录，在**非仓库目录**用 `python -I` 跑：`agent-wechat --help` 退出 0；导入的是 site-packages 里那份；
   `__version__` 与 pyproject 一致；`mcp_server` 注册**恰好** `docs/TOOLS.md` 的 15 个工具（脚本里的 `EXPECTED_TOOLS`，`tests/test_check_package.py` 会在它与源码漂移时红）；
   `agent-wechat-mcp` 在 stdin 关闭时干净退出（rc=0）；数据目录里没有被建出 `index.db`。

**本机真实运行**（`HTTPS_PROXY=… python scripts/check_package.py`，以及 CI 同款命令 `uv run --no-project --python 3.12 python scripts/check_package.py`）：**全部 ✅**——
版本三处 0.6.1；`uv build` 产出 `agent_wechat-0.6.1.tar.gz`（53 个文件）与 `agent_wechat-0.6.1-py3-none-any.whl`（53 个条目：48 个 `.py` + 5 个 dist-info）；约 3 s（uv 缓存热）。
`tests/test_check_package.py`（21 条）验证这个门禁**自己能红**：用源码树现拼合规 wheel / sdist，合规版通过；逐项破坏（tests/ 混入、少模块、模块被改、多模块、数据库、密钥缓存、pyc、构建机绝对路径、
入口点写错、缺 LICENSE、缺核心依赖、docs/ / .mcp.json 混入 sdist、版本不符、dist 里有两个 wheel）必须被点名，每一项都断言了具体的点名文本。

`scripts/check.sh` 全量门禁新增 ⑦（`check_package.py --skip-smoke`，前三步；第 4 步要联网装依赖，留给 CI 与手动）。**没有降低任何现有门槛**。

**确定性性能门槛 vs 受负载影响的统计指标**（`scripts/check_bench.py` 文件头、每个脚本的输出行、失败提示，以及 `docs/CONTRIBUTING.md` §3.1 都已标注；数值未动）：

| 脚本 | 确定性门槛（红了就是回归） | 墙钟门槛（受负载影响，红了先在空闲机器单独重跑） |
|---|---|---|
| `bench_search_dense` | 新旧结果逐条一致、命中与高亮正确 | 当前实现 ≤ 200 ms |
| `bench_media_budget` | `head` 调用 ≤ 600 次；结果截断且保留 messages 前缀 | — |
| `bench_export_full` | 结果一致；源库查询次数 ≤ ceil(候选/500)+2 | — |
| `bench_chats_index` | 结果一致；执行计划命中 `idx_msg_chat_md5` | 当前实现 ≤ 300 ms |
| `bench_vector_incremental` | 空增量 vec0 整表 count = 0 次；`vector_meta.embedded` 一致 | — |
| `bench_cli_import` | 重模块不进 `sys.modules` | 导入 ≤ 120 ms |

**无法在本机验证的**：`package` job 在 GitHub 的 macos-15 runner 上的实跑（只验证了 YAML 可解析、三个 job 俱在，以及同一条 `uv run --no-project …` 命令在本机通过）。

## 4. 测试结果（真实命令与输出摘要）

| 命令 | 结果 |
|---|---|
| `.venv/bin/python -m pytest tests/ -q`（基线 `f14e77b`，改动前） | **3666 passed, 9 deselected**，433.86 s |
| 同上（改动后，本阶段最终提交） | **3735 passed, 9 deselected**，486.78 s（+69 = 新增 e2e 1 + 一致性 28 + 随机性质 20 + 打包门禁 21 − 删除重复 2 + 负对照 1；本机同时有其它代理在跑，耗时仅供参考） |
| `.venv/bin/ruff check --select F src spike` / `ruff check --no-cache src spike` | All checks passed |
| `PYRIGHT_PYTHON_IGNORE_WARNINGS=1 .venv/bin/python -m pyright`（门禁口径） | 0 errors, 0 warnings |
| `.venv/bin/python scripts/check_import_cycles.py` | 48 个模块，运行时无环 |
| `.venv/bin/python scripts/check_vulture.py` | 基线 32 条、本次候选 32 条，无基线外新增 |
| `.venv/bin/python scripts/check_bench.py` | 性能门槛全部通过（门槛数值未动） |
| `.venv/bin/python security/scan.py --all` / `--verify-allowlist` | 通过（新测试用的合成 id 复用 allowlist 里已登记的，没有新增登记） |
| `python scripts/check_package.py`（含 `uv build` 与隔离冒烟） | ✅ 打包检查通过 |
| `.venv/bin/python -m pytest tests/test_e2e_synthetic_flow.py tests/test_cli_mcp_consistency.py tests/test_seeded_properties.py tests/test_check_package.py -q` | 69 passed（约 1 分钟） |

没有跑 `-m slow` / `-m real`，也没有跑完整的 `scripts/check.sh`（它会再跑一遍 8 分钟的 pytest；上表是把它的各步分开跑的）。

## 5. 剩余风险与未做项

- **旧 schema 逐版本升级链**：做不了——历史各版 DDL 没有可复原的来源（`store.SCHEMA` 是当前版，迁移是对它的增量）；现有的「旧库升级保行」「v5 / v9 专项」仍在。
- **hypothesis 默认随机**：`test_properties.py` 的 6 个用例每次跑的反例集不同，CI 失败时不可回放；若要可复现可加 `derandomize=True` 或固定 `@seed`，代价是探索面不再随运行增长。未改。
- **绝对耗时断言**里余量最小的两条（3 s 对 6 s、3 s 对 10 s）在极端负载下理论上可能误红；它们的下界来自实现里的固定等待而非 CPU，实测在负载均值 6–20 的机器上全量跑都过了。
- **动态探针不入库**：它替换了 `pytest.MonkeyPatch.setattr`，只适合一次性审查；之后新增的「桩从未触发」不会被门禁挡住（本阶段用「触发证据」断言覆盖了已知的三处，并在 CONTRIBUTING §3.1 写了约定）。
- `package` job 未在真实 GitHub runner 上跑过；`uv lock --check --offline` 在冷缓存下已在本机验证（`UV_CACHE_DIR` 指向空目录仍通过）。
- 没有发现需要改生产代码的缺陷。可能与其他分块冲突的文件：`tests/test_media.py`、`tests/test_cli.py`、`tests/test_reader_export_pipeline.py`、`tests/test_chat_md.py`（都是既有测试的就地修改，见 §1.2）、`scripts/check.sh`（新增 ⑦ 一行）、`docs/CONTRIBUTING.md`（§3 新增 3.1 / 3.2 小节）。

## 6. 提交

见 `git log fix/comprehensive-quality-improvement..HEAD`：

- `test: 跨模块合成用户全流程与 CLI / MCP / WebUI 一致性测试（Phase 08）`
- `test: 固定种子的随机差分与往返性质（…）`
- `ci: 增加 package 任务与 scripts/check_package.py（…），性能门槛分类标注`
- `test: 修复两处静默失效的断言并给「注入故障」用例补上触发证据，删除两条逐字重复的用例`
- `test: MCP 最终响应契约（经 server.call_tool）；补强「名册刷新失败不阻断检索」不再对空库恒真`
- `docs: Phase 08 测试体系审计报告与 CONTRIBUTING §3 补充`
