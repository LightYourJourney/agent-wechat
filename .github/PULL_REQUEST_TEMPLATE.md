<!--
本仓库已公开，但【不接受外部 Pull Request】（docs/CONTRIBUTING.md）：它首先是作者的自用工具，
提交钩子、门禁基线与安全扫描都按单人维护设计，也不希望外部代码进入一个读取聊天明文与密钥的工具。
外部 PR 会被直接关闭、不做代码评审。

想改什么？请开 Issue（bug 报告 / 功能建议 / 兼容性报告），由维护者决定与实现：
https://github.com/LightYourJourney/agent-wechat/issues/new/choose
附材料前先脱敏：docs/TROUBLESHOOTING.md §0。安全问题走私密漏洞报告（.github/SECURITY.md），不要开 PR / issue。

下面的清单给仓库所有者与本地协作者自查用。
-->

## 改了什么、为什么

<!-- 动机优先（问题 / 原因 / 验证）。关联的 Issue / ADR / 审计报告： -->

## 自查清单

- [ ] 提交内容不含真实聊天内容、联系人 / 群名、真实 wxid / 微信号、密钥、导出产物；示例与测试只用合成值（`wxid_testacct01`、`/Users/you`）
- [ ] 测试只用临时目录与合成数据（`AGENT_WECHAT_HOME` 指向 tmp），没有读写真实 `~/.agent-wechat` 或微信容器
- [ ] 先写了复现问题的失败测试再修；涉及写入的功能补了幂等性测试；没有为过测试而削弱断言、调高门槛或放宽异常吞噬
- [ ] 行为 / 参数 / 默认值变化已同步文档（TOOLS / USAGE / DATA_MODEL / INSTALL / TROUBLESHOOTING），文档示例与真实 CLI / MCP 参数一致
- [ ] 数据布局或清理范围变化：已更新 INSTALL.md §8（升级）与 §10（数据与备份），并写了 ADR 或审计记录
- [ ] 没有新增网络出口；如有，已更新 docs/SECURITY.md §1 与 FAQ Q7，且默认关闭
- [ ] `bash scripts/check.sh` 全绿（提交钩子未用 `--no-verify` 绕过）；打包相关改动另跑 `python scripts/check_package.py`
- [ ] 没改版本号 / CHANGELOG（发布环节统一处理），或已说明为什么要改
