# ADR-0004：导出产物按账号分目录，`artifacts.py` 是唯一的路径来源

- 状态：已接受（2026-12-20）
- 相关：[ADR-0001](0001-private-artifacts-module.md)、[docs/SECURITY.md](../SECURITY.md)、
  [docs/USAGE.md](../USAGE.md)「按会话销毁」、[docs/audit/quality-01bc-artifact-scope.md](../audit/quality-01bc-artifact-scope.md)

## 背景

会话产物此前落在 `{out_root}/{chat_md5}/chat/…`，媒体落在 `{out_root}/{chat_md5}/{kind}/{YYYY-MM}/…`，
会话总目录页是 `{out_root}/index.html`，朋友圈是 `moments/index.html` + `moments/media/…`。
`chat_md5 = md5(chat_id)` 与账号无关，朋友圈根下也没有账号维度。多账号用户（同一台 Mac 上登录过
两个微信号）如果两个账号里有同一个联系人：

- 先导出 A 的会话、再导出 B 的，`{chat_md5}/chat/index.html` / `index.md` 被后者原子覆盖（A 的正文丢了）；
- 图片 / 视频 / 语音 / 贴纸按源文件 stem 命名，同名文件被「已导出，跳过」误判为另一账号已经导出过，
  或被 `--force` 覆盖；`exported_path` 把 B 的产物报成 A 的 `exported`；
- 朋友圈 `index.html` 整页互相覆盖，评论表情 / 图片按 tid + 月份命名同样共享；
- `chat index` 总目录页混着两个账号的会话；
- `purge --chat` 的清理面（`media/<md5>/`）天然跨账号：删 A 的会话会连 B 的产物一起删。

## 决定

### 1. 账号命名空间

`artifacts.account_namespace(account)` = `"acct-" + sha256("agent-wechat/artifact-account/v1\0" + account)[:16]`
（16 个十六进制字符）。

- **稳定**：只取决于账号目录名（`wxid_…`，与 `msg_key` 第一段、`ChatContext.account` 同一口径），
  不含时间、随机数、数据目录位置；换机器 / 改 `--out` 不变。
- **不泄露多余信息**：导出目录常被打包、发给别人，目录名里不出现 wxid；带域前缀的哈希也不与
  `md5(chat_id)` 的目录名互相碰撞。
- **路径安全**：恒为 `acct-` + 小写 hex，不含分隔符 / `.` / 空白；不匹配 `chat_index.is_chat_dir`
  的 `[0-9a-f]+` 形态，因此旧布局的 32 位 hex 会话目录与新的账号目录**在名字上永不混淆**。
- 版本号 `v1` 写进哈希域：以后若需要换取法，新旧可以并存而不静默撞名。

### 2. 布局（唯一来源：`src/agent_wechat/artifacts.py`）

```
{out_root}/{ns}/index.html                         # chat index：该账号的会话总目录页
{out_root}/{ns}/{chat_md5}/chat/index.{html,md}    # 会话时间线
{out_root}/{ns}/{chat_md5}/{image,video,voice,sticker}/{YYYY-MM}/…
{moments_root}/{ns}/index.html                     # 朋友圈页
{moments_root}/{ns}/media/{kind}/{YYYY-MM}/…       # 朋友圈媒体（含评论表情 / 图片）
```

`out_root` 是用户给的 `--out`（缺省 `media.export_root()` / `moments.export_root()`）；
账号目录是它的**直接子目录**。`account_root(out_root, account)` 是唯一把「用户根」翻成「账号根」的函数，
所有写盘、探测、枚举、相对链接、purge 清单都经它——不得再自己拼 `{out_root}/{chat_md5}`。

账号目录之内的相对结构与此前逐字相同（`chat/index.html` 里的 `../image/…`、总目录页里的
`{md5}/chat/index.html`、朋友圈页里的 `media/…` 全是**账号根内的相对路径**），所以模板、相对链接
计算（`chat_text.media_src`）不需要改，整棵账号目录仍可搬走。

### 3. 旧布局（`{out_root}/{32 位 hex}/`、`{out_root}/index.html`、`moments/index.html` / `moments/media/`）

**归属不明，不猜**：旧目录里的文件无法判断出自哪个账号（这正是本 ADR 要修的缺陷）。因此：

- **读侧**：`exported_path` / 媒体状态 / 总目录页**只看新布局**，旧目录里的文件不会被报成某账号的 `exported`。
  发现旧目录时（`artifacts.legacy_chat_dir` / `legacy_notice`）在 `degraded` 里**提示一次**：目录名、
  「未读取、未修改、未删除」，以及手工归属的做法（确认属于账号 X 后
  `mv {out}/{md5} {out}/{ns}/`；命令里直接给出该账号的 `{ns}`）。
- **写侧**：绝不写、不改、不删旧目录；不自动迁移，不提供「按猜测搬家」的命令。
- **purge**：
  - `purge --chat`（默认只清**一个账号**）：旧目录**不进删除面**，计划与核查里单列一行
    「旧布局目录（归属不明，未纳入）」，核查不把它算残留失败，但明确打出；
  - `purge --chat --all-accounts`：旧目录进删除面——跨账号授权已经覆盖了「它可能属于任何账号」；
  - `purge --media` / `--moments` / `--all`：整棵 `media/` / `moments/` 树本来就是跨账号、含旧布局的，行为不变，
    计划表措辞写明「含全部账号与旧布局」。
- 用户手工把旧目录移进 `{ns}/` 之后，它就成为该账号的产物，之后所有读写 / purge 照常。

### 4. `purge --chat` 的账号范围（01-C）

此前 `--account` 只用于**联系人解析**；`purge_chat_targets` 随后取「索引里有该会话的**所有**账号」，
于是 `purge --chat 张三 --account A` 会把账号 B 的行、向量、墓碑和导出物也一起销毁（不可逆）。

新语义：

| 选项 | 联系人解析用 | 清理范围 |
|------|--------------|----------|
| 缺省 | 当前登录账号 | **仅当前账号** |
| `--account A` | 账号 A | **仅账号 A** |
| `--all-accounts`（可与 `--account A` 同用，A 只决定用哪个账号的通讯录解析联系人名） | 当前登录账号 / `A` | 索引 / 排除清单里持有该会话的**全部**账号，及在盘上有该会话账号目录的账号，外加旧布局目录 |

- 范围之外的账号**只提示、不动**：计划表末尾印「该会话在另外 N 个账号里也有数据（未纳入）：…；
  加 `--all-accounts` 一并销毁」。
- dry-run 与 `--yes` 走同一个 `purge_chat_targets` → `plan_chat`，范围由构造一致；`--undo`
  走同一个 `purge_chat_targets`，只解除被选账号的墓碑。
- `purge_chat_targets` 不再回 `account=""` 的占位目标：被选账号恒存在（解析联系人时已确定），
  账号在索引里没有行时 entry 的各项计数为 0，但它的账号目录 `{ns}/{md5}` 仍进计划。

### 5. 修订（独立终审 A，`docs/audit/quality-10-review-a-fixes.md`）

- **账号目录这一层要有闸门**：根与会话目录之间的 `{ns}/` 若是符号链接（尤其指进微信容器），`rmtree({ns}/{md5})` 会顺着它
  删进容器；原闸门只判 `media/` 根与会话目录自身及内部。补充：对每个待删会话目录调 `private.container_verdict`（True 与 None
  都拒绝），并拒绝 `{ns}/` 是符号链接；`plan_chat` 与 `_execute_chat_locked` 两处都查。只补不放。
- **`--all-accounts` 并入磁盘上的 `acct-*/{md5}`**：账号已不在微信目录、索引与排除清单里也没有它时（名字无法由哈希反推），
  直接从磁盘枚举（`ChatPlan.other_namespace_dirs`），同旧布局一样只在 `--all-accounts` 授权下进删除面与核查。

## 后果

- **收益**：同一联系人在不同账号下不再共享可变产物；第二次导出不会改另一账号的文件；
  purge 的单账号 / 跨账号边界可说清、可测试；路径推导只有一份。
- **破坏性变更**（0.6.x 的已有用户）：
  - 之前导出的产物在新布局下**看不到**——`media status` / `get_message_media` 对它们报 `exportable`，
    重新导出会在新位置再写一份（旧文件原样留着，占双倍磁盘直到用户自行清理 / 迁移）；
  - `chat index` 只列**该账号**目录下的会话；
  - `purge --chat` 缺省不再跨账号；`--all-accounts` 才是旧行为。
- **代价**：产物路径里多一层；旧产物需要手工归属。我们选择了「提示 + 用户确认」，因为自动归属在
  多账号机器上必然猜错一部分，而猜错的后果是把 A 的聊天记录当成 B 的展示或删除。

## 备选方案

- **按账号目录名明文分目录**（目录名直接用账号目录名）：可读，但把 wxid 写进可分享的目录名；否决。
- **把账号并进会话目录名**（`{md5(account|chat_id)}`）：每个会话一个新名字，`chat index` 无法按账号列出；
  purge 账号范围也只能靠逐会话计算；否决。
- **旧目录自动按「唯一账号」迁移**：单账号机器上看似安全，但「现在只有一个账号」不证明「旧文件是这个账号导的」
  （另一账号的索引可能早已 `purge --index`）；否决。
- **保持共享目录、在文件名里加账号前缀**：HTML / MD 要改名并改所有引用，且 purge 仍只能靠文件名过滤；否决。
