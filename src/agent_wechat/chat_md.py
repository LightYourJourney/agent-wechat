"""会话时间线的 Markdown 渲染。纯函数：`ChatView` → 字符串。

与 `chat_html.render` **逐一对应**：同一份 `ChatView`、同样的媒体相对路径契约、
同样的四个状态、同样的三个计数印在顶部，只是输出语法不同。不写文件、不联网、不查库。

**Markdown 的三处固有损失**（如实记在 `USAGE.md`，**不假装与 HTML 等价**）：
1. **语音 / 视频没有原生语法** —— 图片才有 `![]()`，音视频只能给链接（`[语音](…)`）；
2. **引用没有可点锚点** —— HTML 侧是 `<a href="#…">`，这里降级成 blockquote，
   位置信息丢失（**原文照常出现**，spec §2.6：渲染从不依赖回指成功）；
3. **字段表比 HTML 朴素** —— 平铺成 `- 路径：值` 列表，没有表格的列对齐。
（原先还有第 4 条「Markdown 语法不转义」——**已在 EA-037/EA-034 收口**，见下。）

**注入（EA-037，2026-10-14 收口）**：**用户内容**（正文 / 昵称 / 转账字段 / appmsg 的
标题、描述、引用正文、文件名、字段表 / 会话标题）一律走 `_esc_md` **硬转义**——行内结构
字符（`` ` `` `*` `_` `[` `]` `(` `)` `!` `|` `~`）在任何位置转义；`#` `>` `-` `+` `*` `=`
与 `1.` **只在行首**；行首 4 空格 / 制表符（缩进代码块）也转义。分档的理由：一律转义会把
`¥100.00` 弄成「`¥100` + 反斜杠 + `00`」（渲染无差异、源却脏）。**我们的措辞**（计数 / 时间 / 状态说明）
仍走 `_t`（只换 `&` / `<` / `>` 实体）——它们由程序生成，转义只会让产物难读。
「行首」按 CommonMark 的算法算（最多 3 空格 / 凑不满 4 列的制表符之后仍算行首），行结束只认
`\n` `\r` `\r\n` 并统一成 `\n`——两条都是复审实测出来的漏面，细节在 `_esc_md` 的 docstring。
appmsg 的链接过**两道**判据：`chat_text.url_is_safe`（与 HTML、朋友圈同一处，问 scheme/host
会不会骗人）与 `_md_dest_ok`（本模块独有，问这个串能不能原样写进 `](…)`）；任一道不过就
降级成可见纯文本。此前一条 `![](http://evil/x.png)` 的消息会变成**远程图片引用**，现在不是了
——换行 / 空格 / `)` 这几种形态是修轮 2 才堵上的（见 `_md_dest_ok`）。

**相对路径的契约（与 HTML 侧逐字一致）**：`view.out_dir` 是**本会话的媒体树根**
`{--out}/<账号目录>/{chat_md5}`，产物写在它的 `chat/` 子目录里，于是默认 `media_prefix=".."`
恰好回到那个根。传错层级不会报错，只会让引用静默断掉。

**与 `chat_html` 共用的措辞与纯函数全在 `chat_text`**（时间格式化、媒体相对路径、四态文案、
顶部提示的三句措辞）—— spec §4.3 的「语义一致」靠**单一来源**，不是两份互校的副本
（丙 R21 的教训）：改文案只改 `chat_text` 一处，两个产物同时变，分叉不可能悄悄发生。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import re

from . import appmsg, chat_text, msgextra

if TYPE_CHECKING:
    from .appmsg import AppMsg
    from .chatview import ChatView, ViewMsg
    from .usecases import MediaRefState


def _b(head: str, tail: str) -> str:
    """`chat_text` 的共享措辞 + **本模板的**加粗标记（措辞共享、标记不共享）。"""
    return f"**{head}**{tail}"


def _t(v: str | None) -> str:
    """**我们的措辞**：`&` / `<` / `>` 换实体，其余原样（见模块头的注入段）。

    `&` 必须**先**换：不换时原文 `a &amp; b &lt;tag&gt; &copy;` 渲染后被解码成 `a & b <tag> ©`，
    与 HTML 导出（`html.escape`）不一致。行首的 `&#32;` / `&#9;` 是 `_esc_md` 在本函数**之后**插的，
    不受影响；链接目的地不经本函数。"""
    return (v or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# Markdown 的**行内**结构字符（在任何位置都有语义）；反斜杠转义是 CommonMark 的正式做法。
# **不含 `.` `-` `+` `#` `>`**：它们只在**行首**才有结构义，一律转义会把 `¥100.00` 弄成
# `¥100\.00`（渲染无差异、源却脏了）——行首那一档在 `_esc_md` 里单独处理。
# `%` `$` 不是 CommonMark 的结构字符，但常见渲染器的扩展语法认它们：Obsidian 的 `%%…%%`
# 是注释（对方发一条 `%%`、隔几条再发一条，中间**别人的消息**就从预览里消失了），`$…$` 是
# 公式。二者都是 ASCII 标点，反斜杠转义在 CommonMark 里合法，渲染结果不变。
_MD_INLINE = "\\`*_[]()!|~%$"
_MD_LINE_START = "#>+-*="          # `=` 是 setext 标题（`标题\n===`）——复审实测的漏挡面


_OL_START = re.compile(r"\d+\.")          # 行首的 `1.` / `12.`（有序列表）

# CommonMark 的行结束：`\n` / `\r` / `\r\n`（**只有这三种**——`str.splitlines()` 还会按
# `\v` `\f` `\x1c` ` ` 切，那是 Python 的口径，不是规范的口径，会把一行内容劈成两行）。
_LINE_BREAK = re.compile(r"\r\n|\r|\n")

# Markdown 的**链接目的地**（`](…)`）在源码层面装不下的字符：ASCII 控制字符与空格
# （0x00..0x20）、DEL、反斜杠（会转义闭合括号）、引号以及 `(` `)` `<` `>`。
_MD_DEST_UNSAFE = frozenset(map(chr, range(0x21))) | frozenset("\x7f()<>\\\"'")
# 目的地里的 HTML 实体（`&sol;` / `&#47;` / `&#x2F;`）：CommonMark 渲染时会**解码**它们，
# 判据看到的却是未解码原串。取实体形态的超集（不查实体名表），宁可多退几条成纯文本。
_MD_DEST_ENTITY = re.compile(r"&#?[A-Za-z0-9]+;")


def _esc_md_inline(text: str | None) -> str:
    """单行槽位（标题 / 昵称 / 链接文字）：折叠换行避免劈裂标题、加粗或链接语法。"""
    return _esc_md(_LINE_BREAK.sub(" ", text or ""))

# 打断缩进代码块用的实体：把行首那**一个**空白字符写成实体（详见 `_esc_md` 的缩进档）。
_WS_ENTITY = {" ": "&#32;", "\t": "&#9;"}


def _md_dest_ok(url: str) -> bool:
    """这个 URL 能**原样**写进 `](…)` 吗——问的不是「它是不是一个安全的 URL」。

    安全与否是 `chat_text.url_is_safe` 的事（与 HTML 侧共用）；这里问的是「把它原样拼进
    目的地之后，**目的地在哪结束**还由我们说了算吗」。两者会分叉（载具是真的：appmsg 的 `<url>`
    值经 `appmsg.parse` 原样带出，凭据过滤不拦它），实测两条：
      · `)` 直接终止目的地，其后的 `![](http://evil/x)` 就落回正文，pandoc 的 gfm 与 commonmark
        **都**渲染出图。换行与空格同样会终止它——那两类 `url_is_safe` 已经先拒了，这里仍列着，
        本函数不靠调用次序成立；
      · CommonMark 会**解码**目的地里的 HTML 实体：`https://evil.example&sol;@mp.weixin.qq.com/s/abc`
        在 `url_is_safe` / `link_host` 眼里主机是 mp.weixin.qq.com，渲染后却是
        `https://evil.example/@…`（pandoc gfm / commonmark 实测）——含实体形态的一律判否。
        不用 `\\&` 转义：那依赖渲染器支持目的地里的反斜杠转义，且会改写所有带 `&` 的正常链接。

    **判据不进 `chat_text.url_is_safe`**：那边问的是 scheme/host 会不会骗人，而 `()` 在 URL 里
    合法且常见（`…/wiki/Foo_(bar)`），加进共用判据会让 HTML 侧也拒掉正常的维基链接。
    这里只决定「要不要把它做成**可点**链接」：判否就退成纯文本 `[链接：…]`——URL 仍看得见，
    只是不可点，与 HTML 侧不安全的那些同一个处置。
    """
    return (not any(ch in _MD_DEST_UNSAFE for ch in url) and not _MD_DEST_ENTITY.search(url)
            # 目的地是原样拼进去的、不过转义：带双向控制符的也退成纯文本（那条路会抹掉它们）
            and chat_text.scrub_controls(url) == url)


def _indent_width(line: str) -> int:
    """行首缩进的**列数**：制表符按 4 列制表位推进（CommonMark 的算法）。

    数「几个空格」会漏掉 `" \\t"` 这种混排——它凑满 4 列、在 gfm 下就是 `<pre><code>`（复验实测）。
    """
    col = 0
    for ch in line:
        if ch == " ":
            col += 1
        elif ch == "\t":
            col += 4 - col % 4
        else:
            break
    return col


def _esc_md(v: str | None) -> str:
    """**用户内容**的 Markdown 硬转义（EA-037）：正文 / 昵称 / 转账字段里的 Markdown
    元字符一律反斜杠转义。

    不转义的后果（审计实测，四条都会真的发生）：
      · `![](http://evil/x.png)` → 产物里成为**远程图片引用**：打开导出就会去打那个 URL；
      · `[点我](javascript:…)` → 可点链接；
      · 行首 `#` / `>` → **假标题 / 假引用块**（看着像我们生成的）；
      · 行首 `---` → 假分隔线。
     `&`/`<`/`>` 沿用实体转义（`_t`）——两者都成立，实体更保险（HTML 侧也安全）。

    分两档：**行内**字符（`` ` `` `*` `_` `[` `]` `(` `)` `!` `|` `~`）在任何位置都转义；
    **块级**标记（`#` `>` `-` `+` `*` `=` 与 `1.`）只在**行首**转义——但「行首」按 CommonMark
    的算法算：**最多 3 个空格**（或凑不满 4 列的制表符）之后仍算行首（复验实测
    `"   # 假标题"` 与 `"标题\\n ==="` 都真的成了结构）；缩进**满 4 列**则是缩进代码块，
    把行首那一个空白字符写成**实体**来打断它（见下面的缩进档）。

    行结束按规范只认 `\\n` / `\\r` / `\\r\\n`，并且**统一成 `\\n`**：只按 `\\n` 切行时
    `"abc\\r# 假标题"` 是一行、行首是 `abc`，而按规范切行的渲染器会看到一个真的 ATX 标题。
    """
    # R2-C-001：先把裸控制字符抹成 U+FFFD，再做行切分与全部转义——否则 `\x0c` 之类会
    # 混进「行首空白」的列宽计算，某些渲染器还会当场断行。
    out = []
    for line in _LINE_BREAK.split(_t(chat_text.scrub_controls(v))):
        lead = len(line) - len(line.lstrip(" \t"))     # 缩进=空白前缀（`_indent_width` 再折算列数）
        ol = _OL_START.match(line[lead:])              # `1` 与 `.` 都不在行内集合，转义不位移
        # 缩进代码块：**列数** ≥ 4（制表符按 4 列制表位推进）**且行内有内容**。空白行不算
        # ——CommonMark 的缩进代码块由非空白行组成，动它只会把前后两个段落并成一个（实测）。
        indented = _indent_width(line) >= 4 and bool(line.strip())
        line = "".join(("\\" + ch) if ch in _MD_INLINE else ch for ch in line)
        body = line[lead:]                             # 行内转义只插在缩进之后，前缀仍是原样
        # **块级那一档必须在行内转义之后、且判据落在转义后的行上**：`*` 既在行内集合、又在
        # 块级集合里，行内那一轮已经把它转义成 `\*`，此时 `body[0]` 是 `\`、不再命中块级集合
        # ——判据若落在原行上就会再插一个反斜杠，得到 `\\*`（两个）。`\` 自身在 `_MD_INLINE`
        # 里，这个顺序反过来也会踩到，实测踩过两次。
        if indented:
            # 打断缩进用的是**实体**，不是行首插反斜杠：`\` + 空白**不是** CommonMark 的合法
            # 转义（它只对 ASCII 标点生效），插进去的反斜杠会被原样渲染出来。首字符一旦变成
            # `&`，源级行首的缩进就是 0 列，不可能再是缩进代码块——**上下文无关**，判据不依赖
            # 前一行是什么。
            # 换掉反斜杠的理由是复审 2 用真实语料量出来的：400 条真实 appmsg 抽样里 57 条命中
            # 这一档，其中 **56 条是段落续行**（前一非空行是普通文本）——那个位置本来就不会成
            # 代码块，插反斜杠是**纯代价**；改实体之后这 56 条的渲染与 EA-037 之前**逐字相同**。
            line = _WS_ENTITY[line[0]] + line[1:]
        elif body[:1] and body[0] in _MD_LINE_START:
            line = line[:lead] + "\\" + body            # 转义插在标记**之前**，缩进留着
        elif ol:
            line = line[:lead] + body[:ol.end() - 1] + "\\." + body[ol.end():]
        out.append(line)
    return "\n".join(out)


def _media_block(m: MediaRefState, prefix: str, out_dir: str) -> str:
    """`MediaRefState` 四态 → Markdown。`none` 不印任何东西。"""
    kind = m.kind or ""
    label = chat_text.KIND_LABEL.get(kind, kind)
    src = chat_text.media_src(m.path, out_dir, prefix) if m.path else ""
    img = f"![{_t(label)}]({src})"
    if m.status == "exported":
        if not m.path:
            return "〔{}〕".format(_t(chat_text.INCONSISTENT_EXPORTED))
        if kind in ("image", "sticker"):    # 贴纸导出的就是图片，按图嵌入
            return img
        # 音视频没有原生语法（模块头的固有损失 1）：给链接。
        return f"[{_t(label) or '媒体'}]({src})"
    if m.status == "exportable":
        if m.path:                          # 图片已导出过低清那份
            return "{}〔{} · {}〕".format(img, _t(label), _t(chat_text.EXPORTABLE_SHARPER))
        return "〔{} · {}〕".format(_t(label), _t(chat_text.EXPORTABLE.get(kind, chat_text.EXPORTABLE_OTHER)))
    if m.status == "gone":
        why = chat_text.STICKER_GONE if kind == "sticker" else chat_text.GONE
        return "〔{} · {}〕".format(_t(label), _t(why))
    if m.status == "none":
        return ""
    return "〔{} · {}〕".format(_t(label), _t(chat_text.unknown_status_note(m.status)))


def _transfer_line(t: appmsg.Transfer) -> str:
    """转账 / 红包 → 一行可读字段。

    **字段清单、顺序与标签全在 `chat_text.transfer_fields`**（与 HTML 侧**同一份**，
    不是两份互校的副本）；本模板只加 Markdown 自己的行首 `- ` 与转义。
    """
    return "- " + _esc_md(" · ".join(chat_text.transfer_fields(t)))


def _extra_lines(x: msgextra.Extra) -> list[str]:
    """位置（48）/ 名片（42）→ 结构化块（EA-041）。

    形状与 `_appmsg_lines` 的字段表**故意一致**（标题行 + `- 名：值`）：在读者眼里它们是
    同一类东西，长得不一样只会让人以为漏了渲染。名与值都走 `_esc_md`——`label` 是地点的
    名字、`nickname` 是别人的昵称，**都是用户内容**。

    没有可读字段的形态（`fields` 为空元组）**要说出来**：空块读起来像渲染坏了。
    """
    out = [f"**{_t(msgextra.kind_name(x.kind))}**"]
    if x.fields:
        out += [f"- {_esc_md(k)}：{_esc_md(v)}" for k, v in x.fields]
    else:
        out.append(chat_text.EXTRA_NO_FIELDS)
    return out


def _appmsg_lines(a: AppMsg, ref_anchor: str | None) -> list[str]:
    """appmsg 的结构化呈现（具名块优先，其余叶子进列表）。"""
    head = _t(appmsg.kind_name(a.kind))
    if a.title:
        head += "：" + _esc_md_inline(a.title)
    out = [f"**{head}**"]
    if a.quote is not None:
        who = _esc_md_inline(a.quote.displayname) or chat_text.QUOTE_UNSIGNED
        # 多段引用逐行加 `> ` 前缀，防止空行让后半段脱离 blockquote 混成当前消息正文
        q_lines = _LINE_BREAK.split(_esc_md(a.quote.content))
        out.append(f"> **{who}**：{q_lines[0]}")
        for ql in q_lines[1:]:
            out.append(f"> {ql}" if ql else ">")
        if not ref_anchor:
            out.append(f"（{chat_text.QUOTE_UNRESOLVED}）")
    if a.link is not None:
        url, title = a.link.url, a.link.title or a.link.url
        if url:
            if chat_text.url_is_safe(url) and _md_dest_ok(url):
                # 主机徽章（同 HTML 侧）：锚文本可伪造，真实主机要印出来
                out.append(f"[{_esc_md_inline(title)}]({url})（{_esc_md_inline(chat_text.link_host(url))}）")
            else:
                out.append(f"[链接：{_esc_md_inline(url)}]")
        elif a.link.url_withheld:
            out.append(chat_text.URL_WITHHELD_NOTE)
        if a.link.des:
            out.append(_esc_md(a.link.des))
    if a.file is not None:
        line = chat_text.file_summary(a.file.title, a.file.fileext, a.file.totallen)
        if line:
            out.append("文件名：" + _esc_md_inline(line))
    if a.transfer is not None:
        out.append(_transfer_line(a.transfer))
    # 合并转发的子消息：每条一个 blockquote（多行逐行加 `> `，理由同引用块）
    for c in a.children:
        c_lines = _LINE_BREAK.split(_esc_md(c.text))
        out.append(f"> **{_esc_md_inline(chat_text.forward_head(c.sender, c.time))}**：{c_lines[0]}")
        out.extend(f"> {cl}" if cl else ">" for cl in c_lines[1:])
        out.append("")         # 空行隔开相邻两条，否则 Markdown 会把它们并成同一个 blockquote
    note = chat_text.forward_truncated_note(a.children_omitted, a.children_clipped)
    if note:
        out.append(f"（{_esc_md_inline(note)}）")
    for k, v in a.fields:
        out.append(f"- {_esc_md_inline(k)}：{_esc_md_inline(v)}")
    return out


def _message_lines(m: ViewMsg, prefix: str, out_dir: str) -> list[str]:
    """单条消息。`is_self` 决定「我（自己）」与「别人」的标题 —— 与 HTML 的
    `self` / `other` 同一件事（Markdown 没有对齐，只能用标记）。"""
    who = _esc_md_inline(chat_text.sender_label(m.is_self, m.sender))
    # 本人的「我」加粗：别人把昵称改成「我（自己）」时标题行仍分得开——昵称里的 `*` 会被转义，
    # 仿不出来
    if m.is_self:
        who = f"**{who}**"
    tag = "（自己）" if m.is_self else ""
    gone = f" · {chat_text.SOURCE_DELETED_NOTE}" if m.source_deleted else ""
    out = [f"## {who}{tag} · {chat_text.when(m.ts)} · {_t(m.kind)}{gone}", ""]
    # appmsg 的 `text` 是 `[appmsg: 标题]` 形态的提示，解析成功时与下面的结构化块逐字重复。
    # 位置/名片同理：`[location]` / `[type42]` 占位（`content` 契约不变）在结构化块出现时
    # 也是重复的一句，故一并收进同一个条件。
    block = _media_block(m.media, prefix, out_dir) if m.media is not None else ""
    if m.text and m.appmsg is None and m.extra is None and not block:
        out += [_esc_md(m.text), ""]
    if block:
        out += [block, ""]
    if m.appmsg is not None:
        out += _appmsg_lines(m.appmsg, m.ref_anchor) + [""]
    if m.extra is not None:
        out += _extra_lines(m.extra) + [""]
    return out


def _notice_lines(view: ChatView) -> list[str]:
    """页首说明区：三个计数与降级都必须落在**产物顶部**（spec §4.5）。

    三个计数的措辞全部来自 `chat_text`（与 `chat_html` 同源）：改一处，两个产物同时变。
    """
    rows = [f"- 共 {len(view.msgs)} 条 · 导出时间 {chat_text.when(view.generated_at)}"]
    if view.counts:
        rows.append("- 类型：" + " · ".join(f"{_t(k)} {v}"
                                         for k, v in sorted(view.counts.items())))
    if view.truncated:
        rows.append("- " + _b(*chat_text.TRUNCATED_NOTE))
    if view.unparsed:
        rows.append("- " + _b(*chat_text.unparsed_note(view.unparsed)))
    if view.rejected:
        # 与「解不开」分开印：那是我们主动拒绝，池化会让用户以为数据坏了（spec §5）。
        rows.append("- " + _b(*chat_text.rejected_note(view.rejected)))
    for d in view.degraded:
        rows.append("- 降级：" + _t(chat_text.degradation_text(d)))
    return rows


def render(view: ChatView, media_prefix: str = "..") -> str:
    """`ChatView` → Markdown 文档字符串。纯函数、零 IO、确定性（不读时钟）。"""
    # H1 是单行槽位：标题含换行时用 `_esc_md`，第二行会落到标题之外成了独立段落
    lines = [f"# 会话：{_esc_md_inline(view.title or view.chat_id)}", ""]
    lines += _notice_lines(view)
    lines.append("")
    if not view.msgs:
        lines += ["（没有匹配的消息。）", ""]
    for m in view.msgs:
        lines += _message_lines(m, media_prefix, view.out_dir)
    return "\n".join(lines).rstrip("\n") + "\n"
