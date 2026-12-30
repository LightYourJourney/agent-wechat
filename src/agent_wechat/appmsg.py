"""appmsg 载荷的规范化与解析。**纯函数、零 IO、不联网、不 import 项目模块之外的东西。**

三条规范化规则全部来自真机实测（spec §2.5），顺序不可换：

1. 剥群前缀 —— 判据是「首行非标签文本 + `:` + 紧跟 `<`」，**不是**按 `wxid_` 前缀。
   实测发送者有 `wxid_*` / 自定义微信号 / `@openim` 三类。
   **刻意不复用 `reader._decode_row` 的规则**：那条要求 `chat_id.endswith("@chatroom")`，
   会漏掉 md5 反查不到会话名的那几条群消息（实测 4 条）。两者的适用面不同——
   `reader` 那条服务于**通用消息内容**（不能假设载荷是 XML），本函数服务于**已知是 XML 的
   appmsg 载荷**，故可用更强的判据。**不要「顺手统一」这两处。**
2. 剥掉**全部** `<?xml … ?>` 声明 —— 实测 8,980 条无声明、11 条声明位置非法（嵌在 `<msg>`
   内部）。声明的唯一功能是编码，而载荷到这里已是 `str`（`reader._decode_content` 已完成）。
3. 按 XML 1.0 的合法码位剔除非法的数字字符引用。实测剩最后 1 条失败即此。
"""
from __future__ import annotations

import re
import urllib.parse
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass

from . import messages

# 群前缀：首行是不含 `<`/`>` 的短文本 + ":" + 换行，且**紧跟的必须是 `<?xml` 或 `<msg`**。
# 第三个条件是安全阀，**不能放宽成裸 `(?=<)`**：那样 `http://x:\n<msg/>` 这类载荷会被误剥。
# 收紧到这两种形态是实测许可的——244 种真实前缀全部落在它们之后，零漏剥。
# 失配是响亮的：真机可解析率会从 0.9999 崩到 0.33，由 test_appmsg_real.py 兜住。
_GROUP_PREFIX = re.compile(r"^[^\n<>]{1,64}:\n(?=<\?xml|<msg)")
# EA-001：量词**必须封顶**。`<?xml` 后跟长 run（没有 `>`）时，`[^>]*` 会在每个起点一路扫到
# 串尾 → `normalize` 对「长度 × `<?xml` 出现次数」平方增长（实测 320 KB = 15.6 s，且消息
# 内容是对手可控的）。封顶后同一份输入是毫秒级；4096 的上界远大于任何真实 XML 声明
# （模块头记的真机实测：8,980 条无声明、11 条声明位置非法——声明长度都在几十字节量级），且失配是响亮的（真机可解析率会崩）。
_XML_DECL = re.compile(r"<\?xml[^>]{0,4096}\?>")
# 非法的数字字符引用。**用数值判定，不要手写字符类**：手写版极易把合法的
# `&#10;`(LF) / `&#13;`(CR) 一起删掉（本计划初稿正是如此，而当时的断言恒真、抓不到），
# 或者随写法变化悄悄漏掉某个区间。XML 1.0 的合法码位是：
#   #x9 | #xA | #xD | [#x20-#xD7FF] | [#xE000-#xFFFD] | [#x10000-#x10FFFF]
# 落在区间外的一律剔除。实测全库只有 1 条命中此规则。
#
# 两个分组各自是一种**合法形状**，不要写成 `(x?)([0-9a-fA-F]+)`：那种写法配 `re.I` 会让
# `&#abc;` 匹配成「无 x 前缀 → 十进制」，`int('abc', 10)` 抛**裸 ValueError**。消息内容是对手
# 可控的（见 `is_dangerous` 的注释），任何人发一条就能让导出崩掉。形状不合法的引用
# （`&#abc;` / `&#;` / `&#xg;`）**既不匹配也不删除**——它们不是数值引用，删它们是越权，
# 留给 ET 判成 `malformed` 更诚实。
_CHARREF = re.compile(r"&#(?:[xX]([0-9a-fA-F]+)|([0-9]+));")
# 码位上限 0x10FFFF 的位数：十六进制 6 位、十进制 7 位（1114111）。去掉前导零后超过它的必然越界，
# 直接当非法引用删掉、**不交给 `int()`**——十进制 int 转换有 4300 位上限（Python 3.11+），
# `&#` 加六千个 `1` 会抛裸 `ValueError`，而 `normalize` 的调用方不止一处（`parse` / `msgextra.parse` /
# `reader.iter_extras_input`），让它自己不抛比每处各包一层 try 可靠。前导零不改变码位
# （`&#0000000065;` 就是 'A'），所以按去零后的位数判，不在正则里给量词封顶。
_CHARREF_MAX_DIGITS = {16: 6, 10: 7}


def _keep_charref(m: re.Match) -> str:
    base, digits = (16, m.group(1)) if m.group(1) else (10, m.group(2))
    digits = digits.lstrip("0") or "0"
    if len(digits) > _CHARREF_MAX_DIGITS[base]:
        return ""
    cp = int(digits, base)
    ok = (cp in (9, 10, 13) or 0x20 <= cp <= 0xD7FF
          or 0xE000 <= cp <= 0xFFFD or 0x10000 <= cp <= 0x10FFFF)
    return m.group(0) if ok else ""


def normalize(raw: str) -> str:
    """把微信原文规范成可交给 ET 解析的 `<msg>` 片段。

    对真机三类形态（无声明 / 声明在文首 / 声明嵌在 `<msg>` 内部）幂等；**声明排在群前缀
    之前时不幂等**——首轮剥掉声明后，群前缀才暴露出来，第二轮会再剥一次（EA-106）。
    生产链（导出 → 解析）不产生该形态；`test_normalize_is_a_fixed_point` 只对已规范化
    形态断言不动点。**对任意 `str` 不抛**（超长数值引用见 `_CHARREF_MAX_DIGITS`）。"""
    s = _GROUP_PREFIX.sub("", raw.lstrip())
    s = _XML_DECL.sub("", s)
    return _CHARREF.sub(_keep_charref, s).strip()


def is_dangerous(raw: str) -> bool:
    """是否含 DTD / 实体声明。

    **为什么必须挡**：消息内容是对手可控的（任何人可以给你发一条 appmsg），而
    `ET.fromstring` 会展开内部实体（billion laughs 可打挂进程）。
    实测 66,655 条真机 appmsg 里 `<!DOCTYPE` / `<!ENTITY` 出现 **0 次**，故零误伤。
    """
    return "<!DOCTYPE" in raw or "<!ENTITY" in raw


# ---------------------------------------------------------------- 解析层
#
# 输出形状：**不为每种类型建一个 dataclass**。4 类具名建模（引用 57 / 链接 5 / 文件 6 /
# 转账 2000），其余走 `title` + 点分路径字段表 —— 「每种都有专门呈现」是用户已认可的解释，
# 不是每种一个 bespoke 结构。
#
# **数字口径（订正）**：spec §2.2 那张表里的「27 种可辨识类型」数的是
# 「`<type>` 在**整篇文档**里出现过」，含 `<refermsg>` 里的**嵌套** `<type>`。
# **真机顶层只有 22 种**（`index.db` 的 `msg_parts.appmsg_type`，2026-09-17 实测 66,663 行、
# `count(distinct appmsg_type) == 22`）。同一个口径差也让 spec 的「57 = 53,472」与本机的
# 53,663 对不上。
# **实质成立、数字不成立**：「每种都有块」这一条照旧（那 22 种全都有 `title` + 字段表），
# 但**别再引用 27** —— 要么写 22，要么写明是哪个口径。
KIND_QUOTE = 57
KIND_LINK = 5
KIND_FILE = 6
KIND_FORWARD = 19
KIND_TRANSFER = 2000

# 含义已确认的类型名。**含义未确认的（4 / 62 / 87 / 36 / 2001…）不入表**，
# 由 `kind_name` 兜底成 `appmsg:{kind}` —— spec §10.1 明令不许猜。
KIND_NAMES = {
    KIND_QUOTE: "引用",
    KIND_LINK: "链接",
    KIND_FILE: "文件",
    KIND_FORWARD: "合并转发",
    33: "小程序",
    KIND_TRANSFER: "转账",
    51: "视频号",
    53: "接龙",
    8: "表情",
}

# 已具名建模的子树。**不跳过会让同一个值在具名块与字段表里各出现一遍**（tests 里有断言守）。
# `refermsg` 不在表里也要跳 —— 它是引用的载荷，在**所有** kind 下都不该进字段表。
_NAMED_SUBTREES = {
    KIND_QUOTE: ("refermsg",),
    KIND_FILE: ("appattach",),
    KIND_TRANSFER: ("wcpayinfo",),
}

# **内层 XML 载荷**：值是**一整段 XML 文本**，不是叶子标量，任何 kind 下都不进字段表。
#
# `refermsg`：引用的载荷，已由 `Quote` 具名建模（见上表）。
# `recorditem`：合并转发（19，以及带转发卡的 57 / 6 / 5 / 51 / 24 / 33 / 4 / 76 / 8）的
# **内层聊天记录**。实测它长得像 `<recordinfo><title>…</title><desc>…</desc>
# <datalist count="9">…`，是**转义后**嵌在外层 XML 里的第二份 XML（`&#x0A;` 这类实体
# 原样留着）。
#
# 为什么必须跳（spec §10.3 那条"实现期必须先按 §4.2 三步重测"的探针，**已重测、已裁定**）：
#   · 重测结果（本机 index.db，2026-09-17）：1,023 个 `recorditem`，**原样 `ET.fromstring`
#     就 100% 可解析**，套完 §4.2 三步仍是 1,023/1,023 —— spec §10.3 转述的「611 可解析 /
#     813 不可解析」在这份语料上**没有复现**，那 813 条不是规范化问题（假设被推翻）。
#   · 所以它该按 `refermsg` 的先例处理：**是载荷，不是叶子**，不进字段表。合并转发（19）的
#     子消息列表由 `_forward_children` 另行解析成 `AppMsg.children`（第十轮：白名单四项，
#     凭据/CDN/路径类子元素一个都不往外走）；其余 kind 上的 `recorditem` 仍只是跳过。
#   · 不跳的后果是**用户可见**的：字段值是一段原始 XML，实测中位 ~9.5 KB、最长 224,800
#     字符，含 `&#x0A;` 实体 —— 它同时进 HTML/Markdown 的字段表与 `get_message_parts` 的
#     MCP 信封。`test_recorditem_is_not_a_leaf_field` 钉住这条。
_INNER_XML_PAYLOADS = ("refermsg", "recorditem")
# `type` / `title` 自身已在 `AppMsg` 的具名字段里，不再重复进字段表。只跳**顶层**
# 这两个名字：更深处的同名叶子（如某个未具名子树里的 `<type>`）是该子树自己的数据。
_SELF_NAMES = ("type", "title")

# 已具名建模的**兄弟叶子**。跳子树挡不住它们：`url` / `des` 是 `appmsg` 的顶层叶子，
# 不在任何具名子树里，于是 kind=5 时 `Link(url=…, des=…)` 与 `fields` 里的
# `('url', …)` / `('des', …)` **逐字重复**（实测）。另三个具名块的字段都在各自子树内
# （`refermsg` / `appattach` / `wcpayinfo`），故只有 KIND_LINK 需要这张表。
_NAMED_LEAVES = {KIND_LINK: ("url", "des")}

# 实测 type 5 的 `aeskey` 91%、type 6 的 `aeskey` 100% 与 `fileuploadtoken` 90% —— 密钥与上传凭据。
# `fields` 会进 get_message_parts 的 MCP 信封，而 spec §7 与 Global Constraints 都明令
# token / key 不进信封。名字过滤之外再加一道**值**过滤：凭据也可能挂在名字干净的字段上
# （如 `iconurl` 带 `?token=`）。实测 27 类的字段名里未见误伤。
#
# 名字过滤**逐段**判，不只看末段：`<aeskey><value>…</value></aeskey>` 的末段是 `value`，
# 只锚末段会让**密钥值原样进字段表**（审阅发现、控制器复现，实测泄漏）。
#
# **后缀锚定**（与 `filekey` / `fileuploadtoken` 同理）。审查后补了会话/签名/票据类凭据，依据是
# 真机只计数核实（只看名字不看值）：URL 参数 `sessionid` 1206、`sign` 1101、`ranksessionid` 594、
# `signature` 193、`pass_ticket` 2、`password` 1…；字段 `ecsgift.appmsg_sign`、
# `finderLive.enterSessionId`。**`sign` 只认 `_sign` 后缀**：整段就叫 `sign` 的字段是个性签名
# （`photoaccountnamecard.sign` 1579 条）；URL 参数名正好是 `sign` 的另见 `_SECRET_PARAM_EXACT`。
# 不误伤（测试逐个列出）：`auth_icon*` / `authorUsername` / `designershared.*` / `designerid`
# （`sign` 在词中、不在尾）、`secretmsg.issecretmsg`（`secret` 不在尾）、`geoauth` / `author_share`。
#
# 第三轮审查（依据是**审查合成复现**，不是真机计数）补：`session_id`、`passwd`、`pwd`、`cookie`、
# `authorization`、`credential(s)`，并容忍凭据词后跟数字（`key1` / `token2`）。**都是后缀锚定**，
# 所以 `cookiecutter` / `pwdless` / `inside` 这类只含该词、不以它结尾的普通词不受影响。
# `sid` 太短，按后缀会误伤以 `sid` 结尾的普通词，只认**整名**（`^sid\d*$`，段或参数名恰好是它）。
_SECRET_SEG = re.compile(
    r"(?:(?:aeskey|passphrase|token|key|ticket|signatures?|sig|session_?id|password|passwd|pwd"
    r"|secret|_sign|cookie|authorization|credentials?)\d*|^sid\d*)$", re.I)
# 参数名**整名**就是它才算的凭据：`?sign=` 是签名，字段路径里整段的 `sign` 却是个性签名，
# 所以它不能进 `_SECRET_SEG`（那张表同时判字段路径段）。只在参数位上多这一个整名。
_SECRET_PARAM_EXACT = ("sign",)
# 字段**末段整名**就是它才算的凭据（大小写不敏感）。后缀规则会漏掉以普通词结尾的名字，
# 而下面的值规则也看不见它们：真机只计数核实（只看名字不看值）——61,479 条 appmsg 里
# `finderLive.byPassInfoString` 出现 4 次，值一律 12 字符，不含 `=` / sign / session /
# token / key，也不是长 Base64；它是视频号直播的进场凭据，只是名字以 `String` 结尾。
# **名单只收有计数依据的**：不是在猜「哪些单词像凭据」，是给已证实的漏网补一条整名。
_SECRET_NAMES_EXACT = frozenset({"bypassinfostring"})
# 分隔符集含 `;` 与 `,`：实测 `http://c/x;token=…` 在只有 `?`/`&` 时不被丢。
#
# **参数名复用 `_SECRET_SEG`，不另写一张备选表**：此前写的是
# `[?&;,](?:token|key|aeskey|passphrase)=`，要求参数名**紧跟分隔符**，于是
# `&filekey=` 里 `key=` 前面是 `file`，正则从 `f` 处断开而**整体放行**（实测：
# `?key=`/`&aeskey=`/`?token=` 拦得住，`&filekey=`/`?filekey=`/`&fileuploadtoken=`
# 全部漏）。把 `filekey` 补进备选表是打地鼠——下一类复合名照漏。
# 判「什么叫像密钥的名字」的规则全项目只应有**一份**，就是 `_SECRET_SEG`。
#
# 参数名字符集含 `-` 与 `.`：只认 `[A-Za-z0-9_]` 时 `?X-Amz-Security-Token=` /
# `?access-token=` / `&sig.token=` 会在 `-`/`.` 处断开、整体放行（实测）。
#
# 参数名也允许出现在**值开头**（`^`）：整个值就是一条裸查询串（`aeskey=…` / `token=…&x=1`）时
# 前面没有任何分隔符（审查合成复现，修前原样放行）。
_SECRET_PARAM = re.compile(r"(?:^|[?&;,#])([A-Za-z0-9_.\-]+)=")
# 同一判据的 **JSON 形态**：`"access_token":"…"` 没有 `=`，上面那条看不见（真机有 `recall_sign`
# 漏网）。只认字符串值：`"has_key": true` 这类布尔/数字不是凭据。引号前可带反斜杠——JSON 再被
# 包进 JSON 字符串时是 `\"token\":\"…\"`。参数名照旧交给 `_SECRET_SEG` / `_SECRET_PARAM_EXACT` 判。
_SECRET_JSON_KEY = re.compile(r'\\?"([A-Za-z0-9_.\-]+)\\?"\s*:\s*\\?"')
# 同一判据的**冒号形态**：`…;Recall_sign:XXXX;…`（不带引号、分号分隔；真机 `weappinfo.pagepath`、
# `webviewshared.publisherId` 各一条漏网）。**只认紧跟 `;` / `&` 的 `name:`**——行首、空白后的
# `token: xxx` 是正文里的「标签：内容」，不认（用户拍板的口径）。名字判据照旧同一份。
_SECRET_COLON_PARAM = re.compile(r"[;&]([A-Za-z0-9_.\-]+):")
# 百分号解码的最多轮数：`%253F` 这类双重（及三重）编码要解几轮才露出 `?token=`。
_UNQUOTE_ROUNDS = 3
# URL userinfo（`https://user:pw@host/…`）：口令直接写在 URL 里。`?` / `#` 也排除在外——
# 否则 `https://h:8080?email=a@b.com` 里查询串中的 `@` 会被当成 userinfo 的结尾（误伤）。
# 用户名段**排除 `:`**：两段字符集都含 `:` 时，`"://" + ":" * N`（无 `@`）要在用户名与口令间
# 逐个试分界点，O(N²) 回溯（实测 20 KB 值解析 16 s）。userinfo 以第一个 `:` 分界，口令里仍可有 `:`。
_URL_USERINFO = re.compile(r"://[^/@\s?#:]+:[^/@\s?#]*@")


def _has_credential_param(value: str) -> bool:
    """值里是否带着凭据：查询参数（`?filekey=…` / `;token=…` / 值开头的 `key=…`）或 URL userinfo。

    原值与**逐轮百分号解码**后的值任一命中即算：嵌套 URL 常被编码进另一个 URL 的参数里
    （`?u=https%3A%2F%2Fb.com%2F%3Ftoken%3D…`），不解码就看不见内层的 `token=`；只解一轮时
    双重编码的 `%253Ftoken%253D` 照样漏，所以解到不再变化为止，最多 `_UNQUOTE_ROUNDS` 轮。
    查询参数之外也认 JSON 形态的键（`"access_token":"…"`）与紧跟 `;` / `&` 的冒号形态
    （`;Recall_sign:…`），名字判据同一份。
    """
    v = value
    for _ in range(_UNQUOTE_ROUNDS + 1):        # 原值 + 最多 3 轮解码，每轮都判
        if _URL_USERINFO.search(v):
            return True
        if any(_SECRET_SEG.search(m.group(1)) or m.group(1).lower() in _SECRET_PARAM_EXACT
               for pat in (_SECRET_PARAM, _SECRET_JSON_KEY, _SECRET_COLON_PARAM)
               for m in pat.finditer(v)):
            return True
        decoded = urllib.parse.unquote(v)
        if decoded == v:
            break
        v = decoded
    return False


def _is_secret(path: str, value: str) -> bool:
    """该字段是否为密材 —— 名字**逐段**命中（或末段在整名名单里），或值里带凭据参数。"""
    segments = path.split(".")
    return (any(_SECRET_SEG.search(seg) for seg in segments)
            or segments[-1].lower() in _SECRET_NAMES_EXACT
            or _has_credential_param(value))


# 长 Base64 块：**形状规则，不是名字黑名单**。
#
# 为什么必须有这条：Base64 包裹让值闸门彻底失明——`emojiinfo` 名字干净（不以 key
# 结尾），值里 `&filekey=` 被编码成 `JmZpbGVrZXk9`，`_has_credential_param` 也看不见。
# 实测 505 条 type-8 表情 appmsg 中 393 条携带它，解码后是明文 CDN 地址。
# 逐个把 `emojiinfo`/`cdnthumburl` 加进黑名单是打地鼠——下一类载荷照漏。
#
# **阈值 128 是实测出来的，不是拍的**：须剔除的最小值 168（cdnthumburl）、须保留的
# 最大值 108（lastgmsgid）之间有 60 字符空档，128 落在正中。
#   · 剔除：cdnthumburl 168-202、cdnattachurl 168-178、coverinfo 188+、
#           platform_signature 452、emojiinfo 868-1492
#   · 保留：lastgmsgid 68-108、lastGMsgID 72-100、newaa.billno 96、thumbdatahash 64
# 真 URL 不受影响——`://` `?` `=` 不在 Base64 字母表内（实测 40,000 条 appmsg 里
# 1,606 个 `url` 字段零命中）。
#
# **限制改成数一律重测**：阈值两端的数据都在真机语料里，不要凭印象调。
_OPAQUE_MIN = 128
# 字母表并入 URL-safe 的 `-` `_`，且判形状前先去掉所有空白（MIME 每 76 字符折行、人为夹空格）：
# 只认无空白的标准字母表时，折行 / URL-safe 的同样载荷原样进字段表（审查合成复现）。阈值不变。
_OPAQUE_B64 = re.compile(r"^[A-Za-z0-9+/_\-]{%d,}={0,2}$" % _OPAQUE_MIN)


def _is_opaque_blob(value: str) -> bool:
    """该值是否为长 Base64 不透明块（对 LLM 无信息量，且可能藏着凭据）。"""
    compact = "".join(value.split())
    if not _OPAQUE_B64.match(compact):
        return False
    # 去空白后才成形的值多一道防线：含空白的纯字母串是一句话，不是 Base64（真 Base64 块
    # 128 字符以上几乎必含数字或 `+/_-`）。没有空白的值判据不变。
    return compact == value or any(not c.isalpha() for c in compact)


# 跨模块复用点（`msgextra` 的字段表过同一套过滤）：判据只应有**一份**——「什么叫像密钥的
# 名字」的规则全项目就是上面那个 `_SECRET_SEG`，形态规则（属性 / XML 标记）与长 Base64
# 块也各只有一份。给公开名而不是让别处 `import _is_secret`：私有名的跨模块使用在 grep 时
# 读不出「这是契约」。
is_secret = _is_secret
is_opaque_blob = _is_opaque_blob


@dataclass(frozen=True)
class Quote:
    """引用（type 57）的载荷 `refermsg`。"""

    svrid: int | None
    displayname: str | None
    content: str | None
    create_time: int | None
    from_usr: str | None


@dataclass(frozen=True)
class Link:
    """链接（type 5）。"""

    url: str | None
    title: str | None
    des: str | None
    url_withheld: bool = False     # 原本有链接、因带凭据被去掉（与「本来就没有」区分开）


@dataclass(frozen=True)
class FileRef:
    """文件（type 6）。"""

    title: str | None
    fileext: str | None
    totallen: int | None
    md5: str | None


@dataclass(frozen=True)
class Transfer:
    """转账 / 红包（type 2000）。字段名见 spec §2.9 的实测路径树（全部在 `/wcpayinfo` 之下）。

    `transaction_id` 对应源里的 `<transcationid>` —— **原库拼写少一个 `s`**。
    解析端读那个拼错的标签、对外用正确拼写，不要「顺手修正」源侧标签名。

    `paysubtype` 的中文语义**不猜**（实测无权威映射），原样呈现数字。
    """

    paysubtype: str | None
    amount_desc: str | None       # <feedesc>
    memo: str | None              # <pay_memo>，实测 93% 有
    payer: str | None             # <payer_username>，实测 61% 为空 —— 空是常态，不是异常
    receiver: str | None          # <receiver_username>
    transaction_id: str | None    # <transcationid>（原库拼写）
    transfer_id: str | None       # <transferid>
    begin_time: int | None        # <begintransfertime>
    effective_date: int | None    # <effectivedate>
    invalid_time: int | None      # <invalidtime>
    is_red_envelope: bool         # 由是否出现 <redenvelopetype> 判定（实测 19%）


@dataclass(frozen=True)
class ForwardItem:
    """合并转发（19）里的一条子消息。**只有这四项**：内层 `<dataitem>` 里的头像地址、
    `cdndataurl` / `cdndatakey` / `fullmd5`、本地文件路径、链接 URL 之类一律不建模、不往外走。

    `text`：文本子项（datatype 1）是 `<datadesc>` 原文（与引用的文本原文同一立场：用户正文
    不做值过滤）；其余给类型占位 `[图片]` / `[datatype:N]`，带标题的（链接 / 文件 / 嵌套的
    聊天记录）在占位后接标题。超过 `_FORWARD_TEXT_MAX` 字的截断并以 `…` 收尾（计数见
    `AppMsg.children_clipped`）。

    `sender` / `time` 同样对手可控：过一道与标题相同的凭据形态过滤（命中即为 None），超过
    `_FORWARD_META_MAX` 字的截断并以 `…` 收尾，同样计进 `children_clipped`。
    """

    sender: str | None      # <sourcename>：发送人的显示名（转发那一刻的快照）
    time: str | None        # <sourcetime>：可读时间串，原样（形态不统一，不猜时区、不转 unix 秒）
    datatype: int | None    # <dataitem datatype="…">
    text: str | None


@dataclass(frozen=True)
class AppMsg:
    kind: int
    title: str | None
    fields: tuple[tuple[str, str], ...]      # 未具名建模的叶子字段，(点分路径, 值)，保序
    quote: Quote | None                      # 仅 57
    link: Link | None                        # 仅 5
    file: FileRef | None                     # 仅 6
    transfer: Transfer | None                # 仅 2000
    # 仅 19：子消息列表（上限 `_FORWARD_MAX_ITEMS` 条，超出的条数记 `children_omitted`；
    # 正文 / 发送人 / 时间任一被截断的条数记 `children_clipped`）。内层解不开 / 被守卫拒绝时为空——外层照常可读。
    children: tuple[ForwardItem, ...] = ()
    children_omitted: int = 0
    children_clipped: int = 0


@dataclass(frozen=True)
class ParseResult:
    """`reason`：`None`=成功 / `'rejected'`=命中危险载荷守卫 / `'malformed'`=规范化后仍解不开。

    **两种失败必须分得开**：`None` 返回（`AppMsg | None`）无法区分「我们主动拒绝」与
    「解不开」，而 §5 要求分开计数（`rejected` / `unparsed`）。带上 `reason`，
    调用方的计数就不可能写错。

    `dropped_blobs`：被形状规则剔除的长 Base64 块数。**不许静默丢弃**——字段表少了几行
    时，调用方要能说出是「本来就没有」还是「按规则剔掉了」。
    """

    appmsg: AppMsg | None
    reason: str | None
    # 交给 `ET` 的那份规范化文本（成功时必然有，`rejected` 时没算过、为 None）。
    # 存在的理由：别让调用方再 `normalize` 一遍——回填要把正文存盘，重算一次既多跑一遍，
    # 又把「存盘形态」耦合到「`normalize` 幂等」这个隐含前提上。
    normalized: str | None = None
    # 默认 0 让 `rejected` / `malformed` 两条早退路径（`ParseResult(None, "…")`）无需改动：
    # 那两条根本没走到字段过滤。
    dropped_blobs: int = 0


def kind_name(kind: int) -> str:
    """类型的中文名。未确认的兜底成 `appmsg:{kind}`（镜像 `reader._type_name` 的形态）。"""
    return KIND_NAMES.get(kind, f"appmsg:{kind}")


def _to_int(value: str | None) -> int | None:
    """数字字段解析失败或超出 int64 给 `None`，**不抛**。

    超出 int64 的值绑进 SQLite 时抛裸 `OverflowError`，导出与回填每次都会停在同一批、
    水位线不前进。

    载荷对手可控：`<svrid>abc</svrid>` 不该让整批导出崩掉（与 T1 那条 `&#abc;` 的裸
    `ValueError` 同一个形状）。空是常态不是异常 —— 实测 `payer_username` 61% 为空。
    """
    if value is None:
        return None
    try:
        n = int(value)
    except ValueError:
        return None
    return n if -messages.INT64_MAX - 1 <= n <= messages.INT64_MAX else None


def _text(el: ET.Element | None, tag: str) -> str | None:
    return None if el is None else el.findtext(tag)


def _int(el: ET.Element | None, tag: str) -> int | None:
    return _to_int(_text(el, tag))


# 字段表的最大嵌套深度（相对 `<appmsg>`，直接子节点为 1）。真实 appmsg 远浅于此；更深的子树整棵
# 跳过。不设上限时载荷对手可控的 `<a><a><a>…` 会让下面逐层拼路径变成 O(n²)——深 5 万层、叶子
# 路径十几万字符（审查合成复现：8 万层 `parse` 2 秒多）。
_MAX_FIELD_DEPTH = 64
# 字段路径的最大字数，更长的子树同样整棵跳过（真实路径不到 100 字）。深度上限挡不住超长
# **标签名**：一个上万字的标签套几千个叶子，每个叶子各拼一遍完整路径，30 KB 的消息能渲出
# 几十 MB 的页面。
_MAX_FIELD_PATH = 200


def _leaf_fields(appmsg_el: ET.Element, kind: int) -> list[tuple[str, str]]:
    """未具名建模的叶子字段，(点分路径, 值)，文档序。

    **只收叶子**（无子元素）：非叶子的 `text` 只是标签间的空白，收进来是噪声。
    「只收叶子」**不够**——`recorditem` 本身就是叶子（它没有子元素，整段内层 XML 在
    `text` 里），所以还要显式跳过 `_INNER_XML_PAYLOADS`——**任何深度**都跳（它是内层 XML 载荷，
    不论包在几层容器里；只跳直接子节点时 `<x><recorditem>` 会漏进字段表）。
    `_NAMED_SUBTREES` / `_NAMED_LEAVES` / `_SELF_NAMES` 的语义就是「`<appmsg>` 顶层」，仍只在顶层生效。
    密材过滤不在这里做 —— 它还要看**值**，由 `parse` 统一过一道。
    """
    skip = set(_NAMED_SUBTREES.get(kind, ())) | set(_NAMED_LEAVES.get(kind, ()))
    out: list[tuple[str, str]] = []
    # 显式栈而不是递归：载荷对手可控，`<a><a><a>…` 一万层会把递归爆成 RecursionError，
    # 而 `parse` 的契约是「对任意 str 全定义、不抛」。push 时反序，pop 出来就是文档序。
    stack = [(c, c.tag, 1) for c in reversed(list(appmsg_el))
             if c.tag not in skip and c.tag not in _SELF_NAMES]
    while stack:
        el, path, depth = stack.pop()
        if (el.tag in _INNER_XML_PAYLOADS or depth > _MAX_FIELD_DEPTH
                or len(path) > _MAX_FIELD_PATH):
            continue
        kids = list(el)
        if kids:
            stack.extend((c, f"{path}.{c.tag}", depth + 1) for c in reversed(kids))
        else:
            out.append((path, el.text or ""))
    return out


# 引用原文开头可能夹着的不可见字符（BOM / 零宽空格 / 零宽连接符 / 词连接符）
_INVISIBLE = "\ufeff\u200b\u200c\u200d\u2060"
# 内层 XML 里的凭据**名字**（媒体密钥、CDN 地址、上传凭据）：`_SECRET_SEG` 的后缀规则认不出
# `cdnthumburl` 这类以普通词结尾的名字，在这里整名补上；外加 `authkey`（公众号链接的鉴权参数）。
_QUOTE_SECRET_MARKERS = ("aeskey", "cdnthumburl", "cdnmidimgurl", "cdnbigimgurl",
                         "cdnattachurl", "cdnurl", "fileuploadtoken", "filekey")
_FIELD_SECRET_MARKERS = _QUOTE_SECRET_MARKERS + ("authkey",)
# 叶子值 / 引用原文 / 转发子项里的凭据**形态**：属性或查询串的 `name=`（前面是值开头、空白、`<`、
# 引号或 `?&;,#`）与元素名 `<name` / `&lt;name`。叶子值可以是一段转义过的内层 XML
# （`<img aeskey="…" token="…"/>`），属性形态前面是空格 / 引号 / 制表符，`_SECRET_PARAM` 只认
# `?&;,#` 后的 `name=`，认不出来（审查合成复现）。抽出名字后交给同一份判据（`_SECRET_SEG` +
# 上面那几个整名；参数位另认 `_SECRET_PARAM_EXACT`）。**只看形态、不看子串**：此前任何位置出现
# 标记子串就整条丢，正文里提到「How to set AESKey in nginx」的卡片摘要、名叫「cdnurl 配置说明」
# 的转发标题都被误丢；而 `token="…"` / `sessionid="…"` 这类名字不在标记表里的属性形态反而漏了。
# 查询串形态（值开头或 `?&;,#` 后的 `name=`）单列：引用原文 / 转发子项是用户正文，查询串凭据
# 不对它做值过滤（`test_user_content_is_never_subject_to_the_value_filter`），只有字段表认它。
_SECRET_ATTR_NAME = re.compile(r"""[\s<"']([A-Za-z0-9_.\-]+)\s*=""")
_SECRET_QUERY_NAME = re.compile(r"(?:^|[?&;,#])([A-Za-z0-9_.\-]+)\s*=")
_SECRET_ELEM_NAME = re.compile(r"(?:<|&lt;)/?([A-Za-z0-9_.\-]+)(?=[\s/>]|&gt;)")


def _credential_name(name: str, *, param: bool) -> bool:
    low = name.lower()
    return (bool(_SECRET_SEG.search(name)) or low in _FIELD_SECRET_MARKERS
            or (param and low in _SECRET_PARAM_EXACT))


def _has_secret_marker(value: str, *, query: bool = True) -> bool:
    """值里有没有属性 / 元素名形态（`query=True` 时另加查询串形态）的凭据（判据见
    `_SECRET_ATTR_NAME` 的注释）。

    用于字段表（`query=True`）、引用原文与转发子项（`query=False`，经 `_xml_like`），
    以及 `msgextra` 的白名单属性（经公开别名 `has_secret_marker`）；`Link.url` 不走这道。"""
    attr = (_SECRET_ATTR_NAME, _SECRET_QUERY_NAME) if query else (_SECRET_ATTR_NAME,)
    return (any(_credential_name(m.group(1), param=True)
                for pat in attr for m in pat.finditer(value))
            or any(_credential_name(m.group(1), param=False)
                   for m in _SECRET_ELEM_NAME.finditer(value)))


has_secret_marker = _has_secret_marker


def _xml_like(s: str) -> bool:
    """引用原文是不是一段（可能带群前缀、可能被再转义过的）XML 或带着凭据，而不是人写的字。

    形状：去掉开头空白与不可见字符、群前缀后，以 `<` / `&lt;` / `&amp;lt;` / 数字实体
    `&#60;` / `&#x3c;` 开头。内容：任何位置出现凭据形态（`_has_secret_marker`：`aeskey="…"` /
    `token=…` / `<aeskey>`）——「先堆几个字再接 XML」这类形状判不出的也挡住；只是提到
    `AESKey` 字样的正文不算。"""
    s = s.lstrip().lstrip(_INVISIBLE).lstrip()
    s = _GROUP_PREFIX.sub("", s).lstrip().lstrip(_INVISIBLE)
    low = s.lower()
    if low.startswith(("<", "&lt;", "&amp;lt;", "&#60;", "&#x3c;", "&#060;")):
        return True
    return _has_secret_marker(s, query=False)


def _quote_content(ref: ET.Element | None) -> str | None:
    """被引用消息的原文。**只有文本才原样给**，其余给类型占位。

    非文本消息的 `<content>` 是**一整段内层 XML**：图片带 `aeskey` / `cdnthumburl`，文件带
    `fileuploadtoken` / `?filekey=`（真机 47,972 条引用里 12k 条含 `aeskey`），而 `Quote`
    原样进 `get_message_parts` 的信封与 HTML / Markdown 引用块。占位与该消息自身的正文同形
    （`reader._media_hint`）：媒体给 `[image]` / `[voice]` …（`messages.TYPE_NAMES`），
    appmsg 给 `[类型名] 标题`（本模块 `kind_name`；内层 XML 走 `_parse_root`，危险载荷
    守卫照旧，解不开就是 `[appmsg]`）。

    文本（type 1）**一律原样**：`<1000…` 这种以 `<` 开头的也是人写的（真机实测），用户正文
    不做值过滤（见 `_link` 的 docstring）。系统提示（10000，如「引用内容已撤回」）与缺
    `<type>` 的旧形态按**形状**判：不像 XML 才原样给。
    """
    content = _text(ref, "content")
    t = _int(ref, "type")
    if t == messages.TYPE_TEXT:
        return content
    if t in (None, messages.TYPE_SYSTEM) and not _xml_like(content or ""):
        return content
    if t in (None, messages.TYPE_APPMSG):
        root = _parse_root(content or "")[0]
        inner = root.find("appmsg") if root is not None else None
        if inner is not None:
            kind = _to_int(inner.findtext("type"))
            title = (inner.findtext("title") or "").strip()
            # 内层标题与合并转发子项同属发送方可控文字：带查询串凭据（`?token=`）
            # 或 XML / 凭据标记时只留类型占位（同 `_forward_item`）；超长截断。
            if title and _credential_shaped(title):
                title = ""
            if title:
                title = _clip(title, _FORWARD_TEXT_MAX)[0]
            head = f"[{kind_name(-1 if kind is None else kind)}]"
            return f"{head} {title}" if title else head
        if t == messages.TYPE_APPMSG:
            return messages.APPMSG_NO_TITLE
    if t is None:
        return "[unknown]"
    return f"[{messages.TYPE_NAMES.get(t, f'type{t}')}]"     # 同 `reader._type_name` 的兜底


def _quote(appmsg_el: ET.Element) -> Quote:
    ref = appmsg_el.find("refermsg")
    return Quote(
        svrid=_int(ref, "svrid"),
        displayname=_text(ref, "displayname"),
        content=_quote_content(ref),
        create_time=_int(ref, "createtime"),
        from_usr=_text(ref, "fromusr"),
    )


def _link(appmsg_el: ET.Element) -> Link:
    """链接（type 5）。

    `url` 要过**值**过滤：同一个凭据走 `fields` 被丢掉、走 `Link` 却进信封（spec §4.5 的信封
    含 `link`），这种不一致本身就是缺陷。**只有 `url` 需要这道过滤**——`Quote` 的
    `displayname`/`from_usr` 与**文本**引用的 `content` 是被引用的**用户正文**，对它做值过滤会连
    用户内容一起丢（非文本引用的 `content` 是内层 XML、带凭据，由 `_quote_content` 换成类型占位，
    不是值过滤）；
    `FileRef.md5` 是内容指纹不是凭据；`Transfer` 没有凭据字段。**不要顺手扩大。**

    `des` / `title` **按设计免过滤**（EA-103 的显式豁免名单，此前只是「没被过滤」）：
    它们是卡片摘要 = 用户可见的内容，与 `Quote.content` 同类——对用户内容做值过滤是
    **静默丢正文**，比泄漏更难发现。真机实测 kind=5 全量 3,392 条里 `des`/`title` 命中
    凭据形态 **0** 条（「敞着但没走人的门」）；若未来真机出现带凭据的 `des`，回到审计
    条目 EA-103 的 (a) 方案重新评估（改用 `_has_credential_param` 拦下）。
    """
    url = appmsg_el.findtext("url")
    # 与 `fields` 的值过滤**同源**：同一个凭据走 fields 被丢、走 Link 却进信封，
    # 这种不一致本身就是缺陷（本函数 docstring 已言明，此处只是把函数换掉）。
    withheld = url is not None and _has_credential_param(url)
    return Link(url=None if withheld else url,
                title=appmsg_el.findtext("title"),
                des=appmsg_el.findtext("des"),
                url_withheld=withheld)


def _file(appmsg_el: ET.Element) -> FileRef:
    att = appmsg_el.find("appattach")
    return FileRef(
        title=appmsg_el.findtext("title"),
        fileext=_text(att, "fileext"),
        totallen=_int(att, "totallen"),
        md5=_text(att, "md5"),
    )


def _transfer(appmsg_el: ET.Element) -> Transfer:
    pay = appmsg_el.find("wcpayinfo")
    return Transfer(
        paysubtype=_text(pay, "paysubtype"),
        amount_desc=_text(pay, "feedesc"),
        memo=_text(pay, "pay_memo"),
        payer=_text(pay, "payer_username"),
        receiver=_text(pay, "receiver_username"),
        transaction_id=_text(pay, "transcationid"),      # 源侧拼写：少一个 s
        transfer_id=_text(pay, "transferid"),
        begin_time=_int(pay, "begintransfertime"),
        effective_date=_int(pay, "effectivedate"),
        invalid_time=_int(pay, "invalidtime"),
        is_red_envelope=pay is not None and pay.find("redenvelopetype") is not None,
    )


# 合并转发子项的类型名。**依据是公开的「聊天记录 / 收藏」格式**（datatype 1 文本、2 图片、
# 3 语音、4 视频、5 链接、6 位置、8 文件、17 嵌套的聊天记录），**未在本机做计数核实**——
# 名字只用于占位显示，认不出的一律 `[datatype:N]`，不猜（同 `KIND_NAMES` 的立场）。
_FORWARD_TYPE_TEXT = 1
_FORWARD_TYPE_NAMES = {2: "图片", 3: "语音", 4: "视频", 5: "链接", 6: "位置", 8: "文件",
                       17: "聊天记录"}
# 上限：子项条数、单条正文字数、内层 XML 的字符数。真机实测内层最长 224,800 字符（见上面
# `_INNER_XML_PAYLOADS` 的注释）；1 MB 之外整段不解析（载荷对手可控，别让一条消息吃满内存）。
# 条数与字数超出的部分**计数**（`children_omitted` / `children_clipped`），不静默丢。
_FORWARD_MAX_ITEMS = 200
_FORWARD_TEXT_MAX = 500
# 发送人显示名与时间串的字数上限：真实的显示名十几个字、时间串二十来个字，对手可控的那一份
# 可以有几万字（会原样进 `get_message_parts` 与 HTML / Markdown 产物）
_FORWARD_META_MAX = 64
_FORWARD_MAX_XML = 1_000_000


def _credential_shaped(value: str) -> bool:
    """转发子项里对手可控的短字段（标题、发送人、时间）带不带凭据形态：查询串凭据参数
    （`?token=` / `&aeskey=` 一类，与 `Link.url` 同判据）或内层 XML / 凭据标记（同引用原文）。"""
    return _has_credential_param(value) or _xml_like(value)


def _forward_item(el: ET.Element) -> ForwardItem:
    """一条 `<dataitem>` → 白名单四项。非文本子项的标题、以及发送人 / 时间过一道凭据值过滤
    （用户可见的文字，但对手可控、可能带 `?token=` 一类），命中即丢（标题为空、另两项为 None）。"""
    dt = _to_int(el.get("datatype"))
    if dt == _FORWARD_TYPE_TEXT:
        text = el.findtext("datadesc")
    else:
        head = f"[{_FORWARD_TYPE_NAMES.get(dt, f'datatype:{dt}')}]" if dt is not None \
            else "[datatype:?]"
        title = (el.findtext("datatitle") or "").strip()
        if title and _credential_shaped(title):
            title = ""
        text = f"{head} {title}" if title else head
    sender, when = el.findtext("sourcename"), el.findtext("sourcetime")
    return ForwardItem(sender=None if sender and _credential_shaped(sender) else sender,
                       time=None if when and _credential_shaped(when) else when,
                       datatype=dt, text=text)


def _clip(value: str | None, cap: int) -> tuple[str | None, bool]:
    """超过 `cap` 字的截到 `cap` 字（末字换成 `…`），并报告截没截。"""
    if value is not None and len(value) > cap:
        return value[:cap - 1] + "…", True
    return value, False


def _forward_children(appmsg_el: ET.Element) -> tuple[tuple[ForwardItem, ...], int, int]:
    """合并转发（19）的内层 `<recorditem>` → `(子消息, 超出条数上限的条数, 正文被截断的条数)`。

    内层是**转义后**嵌进外层的第二份 XML（ET 解外层时已还原成文本）。它与外层一样对手可控，
    所以走同一个 `_parse_root`：规范化 + DTD/实体守卫（判两次）+ `ET.fromstring`，**不抛**；
    解不开 / 被拒 / 超长时返回空列表，外层的标题与字段表照常可读。
    只取 `<datalist>` 的直接子项、不递归嵌套的聊天记录（17 只给占位 + 标题）：递归会把一条消息
    的体积与深度交给对手。
    """
    inner = appmsg_el.findtext("recorditem")
    if not inner or len(inner) > _FORWARD_MAX_XML:
        return (), 0, 0
    root = _parse_root(inner)[0]
    datalist = root.find("datalist") if root is not None else None
    if datalist is None:
        return (), 0, 0
    items: list[ForwardItem] = []
    omitted = clipped = 0
    for el in datalist:                  # 直接子项：嵌套聊天记录里的 dataitem 不算
        if el.tag != "dataitem":
            continue
        if len(items) >= _FORWARD_MAX_ITEMS:
            omitted += 1
            continue
        item = _forward_item(el)
        text, cut_text = _clip(item.text, _FORWARD_TEXT_MAX)
        sender, cut_sender = _clip(item.sender, _FORWARD_META_MAX)
        when, cut_time = _clip(item.time, _FORWARD_META_MAX)
        if cut_text or cut_sender or cut_time:
            item = ForwardItem(sender, when, item.datatype, text)
            clipped += 1
        items.append(item)
    return tuple(items), omitted, clipped


def _parse_root(raw: str) -> tuple[ET.Element | None, str | None, str | None]:
    """规范化 + 危险载荷守卫 + `ET.fromstring`：`(root, reason, normalized)`，**不抛**。

    `parse` 与引用占位（`_quote_content` 解内层 XML 取标题）共用这一份，守卫不各写一遍。
    `is_dangerous` 判两次：原文一次，**交给解析器的那个串**再一次。只判原文是不够的——
    `normalize` 会删掉 `<?xml…?>` 与非法数值引用（`&#1;`），`<!DOC&#1;TYPE` 删完就是一个真的
    `<!DOCTYPE`：600 字节的一条消息实测展开成 500 万字符。
    """
    if is_dangerous(raw):
        return None, "rejected", None
    try:
        norm = normalize(raw)
        if is_dangerous(norm):
            return None, "rejected", None
        root = ET.fromstring(norm)
    except (ET.ParseError, ValueError):
        # `ValueError` 这一支是**防御性的**：它原先接住的是 `normalize` 自己的 `ValueError`
        # （`_keep_charref` 对超长十进制引用调 `int()` 撞上 4300 位上限，repro：
        # `parse("<msg>&#" + "1" * 6000 + ";</msg>")`）；现在 `normalize` 先按位数判越界、不再抛
        # （见 `_CHARREF_MAX_DIGITS`），这一支只剩兜底（理由见下）。
        #
        # **`ET.fromstring` 自己不抛 `ValueError`**：stdlib/expat 对带编码声明的 str 一律正常
        # 解析（实测 3.12/expat 对 `encoding="utf-8"` / `"gbk"` / `"nonsense-99"` 都不抛）；
        # 抛 `ValueError` 是 lxml 的行为，不是这里用的 `xml.etree`。多兜这个类型是失败方向上
        # 的取舍——「裸异常逃出 core 层」本仓库明令禁止。
        return None, "malformed", None
    return root, None, norm


def parse(raw: str) -> ParseResult:
    """把一条 appmsg 载荷解析成结构化数据。**对任意 `str` 全定义、不抛。**"""
    root, reason, norm = _parse_root(raw)
    if root is None:
        return ParseResult(None, reason)
    appmsg_el = root.find("appmsg")
    if appmsg_el is None:
        return ParseResult(None, "malformed")

    # 缺失或非数字一律 -1（`kind_name` 兜底成 `appmsg:-1`），不猜、不抛。
    kind = _to_int(appmsg_el.findtext("type"))
    if kind is None:
        kind = -1
    # 两道过滤**顺序固定**：先名字/值命中（`_is_secret`），再形状规则（`_is_opaque_blob`）。
    # 反过来的话，一个「名字像密钥的长 Base64」会被计进 dropped_blobs 而不是密材，
    # 计数就不再是「剔掉了几个不透明块」而是「剔掉了几样东西的混合」。
    fields: list[tuple[str, str]] = []
    dropped = 0
    for p, v in _leaf_fields(appmsg_el, kind):
        if _is_secret(p, v) or _has_secret_marker(v):
            continue
        if _is_opaque_blob(v):
            dropped += 1
            continue
        fields.append((p, v))
    children, omitted, clipped = (_forward_children(appmsg_el) if kind == KIND_FORWARD
                                  else ((), 0, 0))
    return ParseResult(
        AppMsg(
            kind=kind,
            title=appmsg_el.findtext("title"),
            fields=tuple(fields),
            quote=_quote(appmsg_el) if kind == KIND_QUOTE else None,
            link=_link(appmsg_el) if kind == KIND_LINK else None,
            file=_file(appmsg_el) if kind == KIND_FILE else None,
            transfer=_transfer(appmsg_el) if kind == KIND_TRANSFER else None,
            children=children,
            children_omitted=omitted,
            children_clipped=clipped,
        ),
        None,
        norm,
        dropped,
    )


def parse_stored(raw_xml: bytes) -> ParseResult:
    """解压 + 解析一条**已存盘**的 `msg_parts.raw_xml`。**对任意 bytes 全定义、不抛**：
    解压失败按 `malformed` 报（与「XML 解不开」同一类——调用方都把两者合计成 `unparsed`）。
    `usecases._decode_part` 与辅助文本的存量补建共用这一份解码口径。"""
    try:
        raw = zlib.decompress(raw_xml).decode("utf-8", "ignore")
    except zlib.error:
        return ParseResult(None, "malformed")
    return parse(raw)


# ---------------------------------------------------------------- 辅助检索文本（schema v13）
#
# 引用原文（57）与合并转发的子消息正文（19）不在 `messages.content` 里，关键词检索靠
# `msg_aux_text` / `msg_aux_fts` 这张独立的表补上。**入索引的只有下面这份文本**：
#   · 引用：`Quote.content`——即 `get_message_parts` 已经对外给出的那份（凭据形态的内层 XML
#     一字不进，见 `_quote_content` / `_xml_like`）；
#   · 合并转发：`ForwardItem.text` 逐条换行拼接（白名单四项里的正文那一项，见 `ForwardItem`）。
# 两者都从 `parse` 的结果取，所以与信封、HTML / Markdown 产物**同一个口径**：过滤改了，三处同变。
# **唯一的差别**：本模块合成的类型占位（非文本引用的 `[image]` / `[链接] 标题`，转发子项的
# `[图片]` / `[datatype:9]`）只是显示用的，不是谁写的字——不进索引（`strip_placeholder`）。否则搜
# `image` / `链接` 会命中每一条回复图片 / 链接的消息。占位后面接的**真实标题**（链接标题、文件名）
# 照留。产物与信封里照旧显示占位。
AUX_QUOTE = "quote"
AUX_FORWARDED = "forwarded"
# `matched_in` 取值的显示名（检索片段与 CLI 行尾标注共用）
AUX_LABEL = {AUX_QUOTE: "引用原文", AUX_FORWARDED: "转发记录"}
# 单条辅助文本的总长上限（字）：子消息 200 条 × 500 字的极端形态也不让一行 FTS 无限长。
AUX_TEXT_MAX = 20_000

# 本模块（及它借用的 `messages.TYPE_NAMES`）合成的类型占位头：`_quote_content` 的
# `[image]` / `[type10002]` / `[unknown]` / `[appmsg]` / `[链接]` / `[appmsg:62]`，`_forward_item` 的
# `[图片]` / `[datatype:9]` / `[datatype:?]`。名字表改了这里跟着变（从同几张表拼出来）。
_PLACEHOLDER = re.compile(
    r"\[(?:" + "|".join(map(re.escape, sorted(
        {*messages.TYPE_NAMES.values(), "unknown", "appmsg", *KIND_NAMES.values(),
         *_FORWARD_TYPE_NAMES.values()})))
    + r"|type-?\d+|appmsg:-?\d+|datatype:(?:-?\d+|\?))\](?: (?P<title>.*))?", re.S)


def strip_placeholder(text: str) -> str:
    """去掉合成的类型占位头：纯占位（`[image]` / `[图片]`）→ `''`；「占位头 + 一个空格 + 标题」
    （`[链接] 一篇文章`）→ 标题；其余原样返回。

    只按**形状**认，所以被引用的文本消息若一字不差就是 `[image]` 也会被当成占位（极少见，
    代价只是那条引用原文搜不到；被引用的那条消息本身照常可搜）。辅助检索文本与向量文档共用。
    """
    m = _PLACEHOLDER.fullmatch(text)
    return text if m is None else (m["title"] or "").strip()


def aux_text(a: AppMsg) -> tuple[str, str] | None:
    """一条 appmsg 的辅助检索文本 `(kind, text)`；没有可索引的文字时 `None`。合成占位不算文字
    （见上面的模块注释），带标题的只留标题。"""
    quoted = strip_placeholder(a.quote.content) if a.quote and a.quote.content else None
    if quoted and quoted.strip():
        return AUX_QUOTE, quoted[:AUX_TEXT_MAX]
    body = "\n".join(t for c in a.children
                     if c.text and (t := strip_placeholder(c.text)).strip())
    if body.strip():
        return AUX_FORWARDED, body[:AUX_TEXT_MAX]
    return None


@dataclass(frozen=True)
class Part:
    """`msg_parts` 的一行 + 它的辅助检索文本。**导出与 `appmsg rebuild` 共用这一份产出**
    （`to_part`）：规范化、解析、压缩与辅助文本的口径一字不差，两处只差 `ref_msg_key`——
    回指要一张账号级的 `server_id → msg_key` 表，只有回填那一趟全量扫描建得出来。"""

    msg_key: str
    kind: int
    ref_svrid: int | None
    raw_xml: bytes                       # 规范化后的 XML，zlib 压缩
    aux: tuple[str, str] | None

    def row(self) -> tuple[str, int, int | None, None, bytes]:
        """`store.upsert_msg_parts` 的五元组；`ref_msg_key` 位恒为 None（见类 docstring）。"""
        return (self.msg_key, self.kind, self.ref_svrid, None, self.raw_xml)


def to_part(msg_key: str, raw: str) -> tuple[str | None, Part | None]:
    """一条微信原文 → `(失败原因, Part)`：成功时原因为 None；`'rejected'` / `'malformed'` 时
    没有 Part（这两种**不落库**，与回填一直以来的口径相同）。"""
    res = parse(raw)
    if res.reason == "rejected":
        return "rejected", None
    if res.reason is not None or res.appmsg is None or res.normalized is None:
        # 后两条只为让类型收窄：成功（reason 为 None）时两者必有，见 ParseResult
        return "malformed", None
    # `quote` 仅 kind=57 才非 None；`svrid` 转不出 int 时 `_to_int` 已给 None（不抛），照样落库。
    # 正文用 `parse` 已经算出的规范化文本，**不再**调一次 `normalize`（见 ParseResult.normalized）。
    svrid = res.appmsg.quote.svrid if res.appmsg.quote else None
    return None, Part(msg_key, res.appmsg.kind, svrid,
                      zlib.compress(res.normalized.encode(), 6), aux_text(res.appmsg))
