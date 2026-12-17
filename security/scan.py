#!/usr/bin/env python3
"""扫描本仓库，找出「形状像本机真标识」的字符串。

三条硬约束：
  1. 纯标准库，且兼容 Python 3.9（钩子可能落到 /usr/bin/python3 = 3.9.6）
  2. **默认绝不打印命中值本身**——打印了，它自己就成了出口（spec §4.4）
  3. fail-closed：任何内部错误都非 0 退出，且与「发现泄漏」用不同退出码（spec §4.5）

**类型注解齐全**（docs/CONTRIBUTING.md §6），但注解**一律不得在运行时求值**：本文件要能在
3.9.6 上 import（上面第 1 条），而 `X | None` 这类写法在 3.9 的求值位置会抛 `TypeError`。
`from __future__ import annotations`（3.7+、纯标准库）把注解推迟成字符串，正好满足两边。
"""
from __future__ import annotations

import argparse
import codecs
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

EXIT_CLEAN = 0
EXIT_HITS = 1
EXIT_ERROR = 2

REPO_ROOT = Path(__file__).resolve().parent.parent
ALLOWLIST_PATH = REPO_ROOT / "security" / "allowlist.txt"

# [0-9a-f]{32} 刻意不在列：任何 md5 都长这样，仓库里有 2786 个 distinct（spec §4.2）。
#
# 路径形（spec §4.2 订正，2026-10-12）取的是**第一段**、不是整条路径——值稳定，指纹才稳。
# 两段结构性排除：`you`（仓库钦定的占位符，CONTRIBUTING §4；`daf9067` 实测有 28 处合法
# 命中——数字带树，别写成「今天」）与 `Shared`（macOS 系统目录，不是用户名）。排除只认
# **整段相等**——判据是 `(?!(?:you|Shared)\.*(?![A-Za-z0-9._-]))`，所以 `yours` / `you2`
# 照抓。拆开看：`\.*` 吃掉紧跟其后的那一串点，再要求后面的字符**不是**成分字符。
# **点串为什么在排除里、不算进成分**：成分不允许以点收尾（见下），所以跟在 `you` /
# `Shared` 后面的点**只可能是标点**（句末点或省略号）。两侧都不能少——只写「后面不接
# 成分字符」，一个句末点就让整段相等判据失效（占位符反被当成命中）；只写「点后必须没有
# 成分字符」，`you.x` / `you..x` 就被漏掉，而那是**另一个用户名**（点后面还有成分字符），
# 等于在 `you.*` 这个命名空间上失明。
# 字符集**刻意是 ASCII**：放宽成「非斜杠任意字符」会让文档描述脱敏规则用的记号
# `/Users/<用户名>` 自匹配，而它没有登记这条退路（只能去改写历史记录）。
# **不做大小写折叠**：折叠会拿 `/users/<id>` 这类 URL 片段换假阳性，同样没有退路。
# 末位**不能是点**（所以是 `*` + 一个不含点的收尾字符，而不是 `+`）：`/Users/<用户名>.`
# 这种句末标点若被吃进值，同一个用户名就会产出两个指纹（带点 / 不带点），与「命中的是
# 第一段」冲突。**不是「至少两个字符」**——1 个字符的用户名仍要命中。
PATTERNS = (
    ("wxid", re.compile(r"wxid_[A-Za-z0-9_-]{4,}")),
    ("chatroom", re.compile(r"[0-9]{6,}@chatroom")),
    ("phone", re.compile(r"1[3-9][0-9]{9}")),
    ("path", re.compile(
        r"/Users/(?!(?:you|Shared)\.*(?![A-Za-z0-9._-]))"
        r"[A-Za-z0-9._-]*[A-Za-z0-9_-]")),
)

SHAPE_LABEL = {"wxid": "wxid 形", "chatroom": "chatroom 形", "phone": "手机号形",
               "path": "本机路径形"}

# CONTRIBUTING §4 明文豁免的两个**功能性**本机配置：它们写的就是运行这台机器所需的
# 真实路径，且 JSON/TOML 不展开 `~`。豁免**按 (文件, 形状)**、不按文件——其余三种形状
# 在这两个文件里照扫（别让它们成为整份盲区）。也**不能**改用 allowlist.txt 登记：那等于
# 把真实用户名写进一个会被提交的文件，正是这条红线要拦的事。
PATH_EXEMPT_FILES = frozenset({".mcp.json", ".codex/config.toml"})

# 生成的依赖锁：内容是第三方包元数据，没有一处是本项目的。实测 `uv.lock` 单独贡献
# 47 个手机号形假阳性（52 个手机号值里的 47 个）。跳过它不是网开一面——那里面
# 本来就不可能有本项目流出的标识。**只跳过仓库根的 `uv.lock`**：任意子目录里的
# 同名文件不是这份生成的锁，照扫（按 `Path(rel).name` 判断会把 `foo/uv.lock` 一起吞掉）。
SKIP_NAMES = frozenset({"uv.lock"})

FIXTURE_KEYWORDS = ("test", "fake", "dummy", "sample", "example", "placeholder",
                    "abc", "123")

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_DIFF_HEADER = re.compile(r"^diff --git ")
# 二进制文件在 diff 里**没有 `---`/`+++` 头、也没有 hunk**（实测 git 2.55：新文件只给
# `Binary files /dev/null and b/<路径> differ`），所以它既进不了新增行、也不会被
# 那条「路径解析不出来」的存在性检查碰到——是一条**静默**路径。git 的这句是**人类消息**
# （非结构化 token），理论上随 locale 变；本机 git 无 gettext 目录，实测 zh_CN 下仍是英文。
_BINARY = re.compile(r"^Binary files .* and (.*) differ$")


class ScannerError(Exception):
    """扫描器自身出错——与「发现泄漏」是两回事（退出码 2 对 1）。"""


def fingerprint(value: str) -> str:
    """值的稳定不透明标识。用它代替值本身出现在输出里（spec §4.4）。"""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]


def hits_in_text(text: str) -> list[tuple[int, int, str, str]]:
    """→ [(start, end, shape, value)]，按出现位置排序。"""
    found = []
    for shape, pattern in PATTERNS:
        for m in pattern.finditer(text):
            found.append((m.start(), m.end(), shape, m.group(0)))
    found.sort()
    return found


def path_exempt(rel: str, shape: str) -> bool:
    """这一处 (文件, 形状) 是否豁免。**两个调用点都必须过它**（`scan_repo` / `--staged`）。

    2026-09-29 的 Critical 1 就是跳过规则只落在一处：`--all` 说干净、`--staged` 说
    47 个未登记。这条判据的测试也按那个教训写——两处任一漏掉都会红。
    """
    return shape == "path" and rel in PATH_EXEMPT_FILES


def path_hits(rel: str) -> list[tuple[str, int, str, str]]:
    """文件相对路径本身也过形状扫描（路径没有行号，记 0）。同样走 `path_exempt`。

    只扫文件内容会漏掉「把标识直接当文件名 / 目录名」的泄漏；`scan_repo()` 与
    `staged_added_lines()` 的新侧路径共用这一份判据。
    """
    return [(rel, 0, shape, value)
            for _start, _end, shape, value in hits_in_text(rel)
            if not path_exempt(rel, shape)]


HOOKS_PATH_VALUE = "security/hooks"
# 三个都必须**存在且有执行位**：`hooksPath` 指到目录上时，git 只跑可执行的那些，
# 执行位一丢就是**静默停用**（这条自检存在的全部理由）。
HOOK_NAMES = ("pre-commit", "commit-msg", "pre-push")


def _hooks_src() -> Path:
    """仓库侧的钩子源目录。**每次现算**，不用模块级常量——测试会 monkeypatch `REPO_ROOT`，
    模块级常量在建模块时就绑死了，跟不上。"""
    return REPO_ROOT / "security" / "hooks"


def _git_rc(*args: str) -> tuple[int, str]:
    """跑 git 并**返回退出码**。

    `_git()` 逢非 0 就抛，而 `core.hooksPath` 的「未设置」正是靠非 0 表达——那条判据要的
    就是退出码本身，所以它必须走这个薄封装（spec §4.3）。
    """
    exe = shutil.which("git")
    if exe is None:
        raise ScannerError("PATH 上找不到 git；本扫描器需要 git 来读仓库状态")
    try:
        r = subprocess.run([exe] + list(args), cwd=str(REPO_ROOT),
                           capture_output=True, text=True, timeout=120)
    except subprocess.SubprocessError as exc:
        raise ScannerError("git %s 跑不起来：%s" % (args[0], exc))
    return r.returncode, r.stdout


def _common_hooks_dir() -> Path:
    """共享 hooks 目录。

    `--git-common-dir` 在主树返回**相对串**（`.git`）、在 linked worktree 返回**绝对路径**；
    `Path` 对绝对右操作数是「右边的赢」，所以这一条写法同时覆盖两种形态（spec §4.3）。
    """
    rc, out = _git_rc("rev-parse", "--git-common-dir")
    if rc != 0:
        raise ScannerError("git rev-parse --git-common-dir 失败（退出码 %d）" % rc)
    return (REPO_ROOT / out.strip()).resolve() / "hooks"


def _hooks_path_config() -> str | None:
    """`core.hooksPath` 的值。**未设置返回 None**——与「显式空串」是两态（spec §4.3）。"""
    rc, out = _git_rc("config", "--get", "core.hooksPath")
    if rc != 0:
        return None
    return out.strip()


def _same_bytes(a: Path, b: Path) -> bool:
    """逐字节相同（不比 mtime、不比行数）。读不了就是不同。"""
    try:
        return hashlib.sha256(a.read_bytes()).digest() == hashlib.sha256(b.read_bytes()).digest()
    except OSError:
        return False


def check_hooks() -> int:
    """spec §4.3：五态 + 一条不改退出码的警告。→ 退出码。

    **按表序自上而下、先中者生效**——配置对而目录不存在时，diff 判据也会成立，先判 diff
    会把「机制已经静默归零」报成「未提交的本地改动」，把最危险的那态说轻了。
    """
    src = _hooks_src()
    common = _common_hooks_dir()
    value = _hooks_path_config()

    if value is None:
        ours = [n for n in HOOK_NAMES
                if (common / n).exists() and _same_bytes(common / n, src / n)]
        if len(ours) == len(HOOK_NAMES):
            print("旧机制在岗：钩子在共享 hooks 目录里（core.hooksPath 未设置），机制是活的")
            print("切到新机制：git config core.hooksPath %s，然后删掉那两个旧副本" % HOOKS_PATH_VALUE)
            return EXIT_HITS
        foreign = [n for n in HOOK_NAMES
                   if (common / n).exists() and not _same_bytes(common / n, src / n)]
        print("钩子未装：core.hooksPath 未设置，共享 hooks 目录里没有本项目钩子的完整副本")
        if ours:
            print("（共享 hooks 目录里有本项目的一份但不全：%s）" % "、".join(ours))
        if foreign:
            print("（%s 是同名但内容不同的文件——那是**别人的**钩子，别删）" % "、".join(foreign))
        print("装：git config core.hooksPath %s" % HOOKS_PATH_VALUE)
        return EXIT_HITS

    if value != HOOKS_PATH_VALUE:
        print("配置指错：core.hooksPath = %r（应为 %s）" % (value, HOOKS_PATH_VALUE))
        if value == "":
            print("（空串在 git 里是**显式停用钩子**，而且不会回落到共享 hooks 目录）")
        return EXIT_HITS

    if not src.is_dir():
        print("配置指错：core.hooksPath = %s，但目录不存在（%s）——**机制此刻是停的**"
              % (value, src))
        return EXIT_HITS

    problems = []
    for name in HOOK_NAMES:
        p = src / name
        # EA-067（种子 B1）：`os.access` 不查存在性——文件**缺了**时它也报「执行位丢了」，
        # 诊断与事实相反（同输出里「工作区与 HEAD 不一致」那行才是对的）。
        if not p.exists():
            problems.append("钩子文件缺失：security/hooks/" + name)
        elif not os.access(p, os.X_OK):
            problems.append("执行位丢了：security/hooks/" + name)
    rc, _ = _git_rc("diff", "--quiet", "HEAD", "--", "security/hooks")
    if rc != 0:
        problems.append("工作区与 HEAD 不一致（未提交的本地改动，或少了文件）")
    # EA-065：`diff --quiet` 只看 **tracked** 内容——`security/hooks/` 里多出一个未跟踪的
    # 钩子文件时它照样退 0。但 `hooksPath` 指到目录上，那个文件**是真的会生效的**，
    # 而「正常」这句会让用户以为机制与声明一致。
    rc_u, out_u = _git_rc("ls-files", "--others", "--exclude-standard", "--", "security/hooks")
    if rc_u == 0 and out_u.strip():
        problems.append("security/hooks/ 里有未跟踪的文件（git 不追踪，但 hooksPath 机制下会生效）：%s"
                        % "、".join(out_u.split()))
    if problems:
        for line in problems:
            print(line)
        return EXIT_HITS

    print("钩子正常：core.hooksPath = %s" % value)
    stale = [n for n in HOOK_NAMES if (common / n).exists()]
    if stale:
        print("⚠️ 共享 hooks 目录里还有同名文件（已被旁路，改它没用）：%s"
              % "、".join(stale), file=sys.stderr)
    return EXIT_CLEAN


def allowlistable(shape: str) -> bool:
    """这个形状的值能不能进豁免清单。只有路径形不能——清单的规矩是「只许放假值」，
    而路径形的值只能是真路径；登记它等于把真实用户名写进一个会被提交的文件。

    **这一条判据要卡住两侧**（只卡一侧等于没卡）：`allow_value` 卡「写」（前门），
    `unregistered_hits` 与 `verify_allowlist` 卡「读」（后门）。手抄一行进清单时，
    前门根本不在路上——后门那两侧才是「永不登记」这句话真正成立的地方。
    """
    return shape != "path"


def unregistered_hits(hits: list[tuple[str, int, str, str]],
                      allow: set[str]) -> list[tuple[str, int, str, str]]:
    """会被拦下的命中。路径形**不看清单**（见 allowlistable）——于是手抄进去的条目
    既不生效、又会被 --verify-allowlist 当死条目揪出来。

    **两个 `_run` 分支共用它**（`--staged`/`--text` 与默认）：规则只写一处，就不会再出现
    「默认视图看清单、`--staged` 不看」那种两条路各说各话——2026-09-29 的 Critical 1
    （跳过规则只落在 `scan_repo()` 一处）正是这个形状。
    """
    return [h for h in hits if not allowlistable(h[2]) or h[3] not in allow]


def _git(*args: str) -> str:
    exe = shutil.which("git")
    if exe is None:
        raise ScannerError("PATH 上找不到 git；本扫描器需要 git 来枚举文件与读取 diff")
    # EA-008 的残留洞（T5 复审 F1，P2）：`text=True` 会做**通用换行翻译**——diff 内容里的
    # 孤立 `\r` 在 `split("\n")` **之前**就变成了 `\n`，于是「内容里的 `\r` + `diff --git `」
    # 依旧能伪造头、静默漏扫（fail-open）。这里取字节、只按 UTF-8 解码，**不做换行翻译**。
    r = subprocess.run([exe] + list(args), cwd=str(REPO_ROOT),
                       capture_output=True, timeout=120)
    if r.returncode != 0:
        raise ScannerError("git %s 退出码 %d：%s"
                           % (args[0], r.returncode,
                              (r.stderr or b"").decode("utf-8", "replace").strip()[:200]))
    return (r.stdout or b"").decode("utf-8", "replace")


def _tracked_files() -> list[str]:
    """tracked 文件——正是「可能被提交」的那一面，.gitignore 天然生效。"""
    return [p for p in _git("ls-files", "-z").split("\0") if p]


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None          # 二进制 / 不可读：跳过，不算错误


def scan_repo() -> list[tuple[str, int, str, str]]:
    """→ [(relpath, lineno, shape, value)]。

    **只跳过 `security/allowlist.txt` 与仓库根 `SKIP_NAMES` 里的生成文件**：前者是
    「已批准的占位符」的注册表，扫它会让
    §4.3 的不变式 1（清单项必须在仓库里出现）**永远为真**——那是假护栏。
    文件相对路径本身也过 `hits_in_text` + `path_exempt`（行号 0）。

    另有一条**按 (文件, 形状)** 的豁免（`path_exempt`）：CONTRIBUTING §4 那两个
    功能性本机配置的路径形不报——它们的真实路径是运行这台机器所需，且没有
    「登记成假值」这条路（登记等于把真实用户名写进一个会被提交的文件）。
    注意它**不是**整份跳过：其余三种形状在那两个文件里照扫。

    **不跳过 scan.py 自身**：实测它不自匹配（`wxid_[A-Za-z0-9_-]{4,}` 这串字面量里
    `[` 不在字符类内，匹配不上；跑出来 0 命中）。多一条跳过规则等于白开一个洞——
    真标识粘进这个文件就没人管了。
    """
    skip = {ALLOWLIST_PATH.resolve()}
    out = []
    for rel in _tracked_files():
        if rel in SKIP_NAMES:
            continue
        path = REPO_ROOT / rel
        if path.resolve() in skip:
            continue
        # 文件相对路径本身也在扫描面里（例如把标识当文件名）；即使文件二进制 / 读不了，
        # 路径仍然会被报出。
        out.extend(path_hits(rel))
        text = _read(path)
        if text is None:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for _, _, shape, value in hits_in_text(line):
                if path_exempt(rel, shape):
                    continue
                out.append((rel, lineno, shape, value))
    return out


def collect_values() -> dict[str, dict]:
    """逐值汇总（spec §4.4 的 --values 视图）。

    返回的 value 只在内存里流转——任何出口都必须先过 fingerprint()。
    """
    agg = {}
    for rel, _lineno, shape, value in scan_repo():
        key = fingerprint(value)
        entry = agg.get(key)
        if entry is None:
            entry = {"value": value, "shape": shape, "dirs": set(), "count": 0}
            agg[key] = entry
        entry["dirs"].add(rel.split("/", 1)[0] if "/" in rel else ".")
        entry["count"] += 1
    return agg


def load_allowlist(path: str | Path | None = None) -> set[str]:
    """→ set(值)。`#` 起注释；第一个空白之前的 token 是值，其后是说明。

    文件不存在时返回空集：效果是「全部按未登记处理」，方向是 fail-closed（spec §4.3）。
    """
    path = Path(path) if path is not None else ALLOWLIST_PATH
    if not path.exists():
        return set()
    values = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            values.add(line.split()[0])
    return values


def allow_value(key: str) -> str:
    """把 fingerprint == key 的值写进豁免清单。返回写入的行（**调用方不得打印它**）。

    **为什么编号是 sha256[:8] 指纹，而不是递增序号**：序号会**随命中集合漂移**——
    你看了 `#7`，中间任何人改了任何文件（或者你刚 `--allow` 掉一条），转头
    `--allow 7` 指的可能已经是**另一个值**。指纹是值的函数、与集合无关，所以稳定。
    这正是 Review Focus 第 1 条要防的误用。（spec §4.4 里的 `--allow 7` 只是**示意**；
    它要求的是「不透明编号」，指纹满足。指纹本身不必抗暴力——豁免清单里本来就
    躺着值，它只是个界面把手。）
    """
    table = collect_values()
    if key not in table:
        # **不回显 key**：这是唯一可能拿到任意用户串的入口。有人把**值本身**粘进来时
        # （而不是指纹），回显就等于扫描器亲手把值打印到了 stdout/stderr（spec §4.4）。
        raise ScannerError(
            "这个编号不在命中表里——编号是值的 sha256 前 8 位小写十六进制"
            "（先跑 --values 看有哪些），**不要把值本身粘进来**。"
            "**若这个值只出现在提交信息里**（被 commit-msg 拦下的那种），它**不在清单的"
            "收录面内**（清单只收 tracked 文件内容）——登记了也会被 --verify-allowlist "
            "判成死条目；那种情况的出路是改提交信息（EA-009）")
    entry = table[key]
    if not allowlistable(entry["shape"]):
        # 前门这一处必须拦：登记一个真路径**不会**被 §4.3 的不变式 1 抓到——那个值仍在
        # 原文里命中，不算死条目。于是「钩子拦下 → 顺手 --allow」会把真路径合法化进一个
        # 会被提交的文件，正是这条红线要拦的事。
        # **但它只是前门**：手抄那一侧由 `unregistered_hits` 与 `verify_allowlist` 关
        # （见 allowlistable）——只关前门时，手抄一行照样豁免，而文档会宣称「永不登记」。
        raise ScannerError(
            "本机路径形不能登记进豁免清单——登记它等于把真实用户名写进一个会被提交的"
            "文件，且 §4.3 的不变式 1 查不出来。请改写那处文字：占位符一律用 "
            "/Users/you；CONTRIBUTING §4 的那两个功能性配置文件由扫描器按 (文件, 形状)"
            "豁免，不需要登记")
    line = "%s  %s · %d 字符 · --allow %s 登记" % (
        entry["value"], entry["shape"], len(entry["value"]), key)
    with ALLOWLIST_PATH.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    return line


def verify_allowlist() -> list[str]:
    """spec §4.3 不变式 1 → 死条目的指纹列表。

    判据是 scan_repo() 的产物；它**刻意跳过 allowlist.txt 自身**，否则清单里每一项
    都会「出现在仓库里」，这条不变式就成了永真断言。

    **清单文件不存在是错误（退出 2），不是「干净」**：`load_allowlist` 对缺失文件返回
    空集，那是「全部按未登记处理」的正确方向；但拿它来**校验**就变成了「一个条目都没
    校验过」却报 verified——删掉 / 改名清单会让这条不变式静默失效。
    """
    if not ALLOWLIST_PATH.exists():
        raise ScannerError("豁免清单 %s 不存在——「没有清单」不是「清单干净」"
                           % ALLOWLIST_PATH)
    # **只收可登记的形状**：路径形的值不算「在仓库里命中过」。否则手抄一行真路径进清单
    # 会被算成有效条目（不是死条目），而它对路径形本来就不生效（见 allowlistable）——
    # 于是 `--allow` 拒绝写、手抄又不报死条目，「永不登记」就只剩一句宣示。
    seen = {value for _, _, shape, value in scan_repo() if allowlistable(shape)}
    return sorted(fingerprint(v) for v in load_allowlist() - seen)


def _unquote_git_path(token: str) -> str:
    """还原 git 的引号 + C 风格转义（`"b/\346\226\207.txt"` → `b/文.txt`）。

    EA-010：git 对含空格/非 ASCII 的路径加引号，并把非 ASCII 字节写成**八进制转义**。
    只去引号不还原字节时，存在性检查拿到转义文本 → 合法提交被 `ScannerError` 拦下（退 2），
    报文却说「路径解析不出来」——其实它就在那儿。
    """
    token = token.strip()
    if len(token) >= 2 and token.startswith('"') and token.endswith('"'):
        body = token[1:-1]
        try:
            raw = codecs.escape_decode(body.encode("utf-8"))[0]
            return raw.decode("utf-8", "surrogateescape")
        except (ValueError, UnicodeDecodeError):
            return body                       # 解不开就按原样（宁可响亮，不猜）
    return token


def _b_side_path(token: str) -> str | None:
    """`b/<路径>` → `<路径>`；删除那一侧是 `/dev/null` → None。引号与转义交给上面那个。"""
    token = _unquote_git_path(token)
    if token == "/dev/null":
        return None
    return token[2:] if token.startswith("b/") else token


def staged_added_lines(diff_text: str | None = None) -> list[tuple[str, int, str]]:
    """→ [(relpath, lineno, text)]，**只含新增行**（spec §4.4：不必为文件旧账负责）。

    另外：新侧文件路径（`+++ b/...`）本身命中形状时也会产出一条 `(path, 0, path)`
    （行号 0 表示路径，不是某一行内容）；路径过 `path_exempt`，与内容同一判据。

    **`+++ ` 只在「本文件的第一个 hunk 之前」才算文件头。**

    订正（2026-09-29，Task 5 审阅）：原先只判「上一行是 `--- `」，**不够**——hunk 体内
    也允许出现恰好长得像头的内容行：旧侧内容 `-- x` 渲染成 `--- x`，新侧内容
    `++ /dev/null` 渲染成 `+++ /dev/null`，那一对会被误认成「文件被删」，于是**该文件
    后面所有行被静默跳过**而进程照样退 0。**这是 fail-open，且与本节「不静默跳过」的
    承诺直接矛盾。** 审阅者实测仓库今天没有这种相邻对（扫了 129 个文件、0 处命中），
    所以是**潜伏**而非现患——但一个「只在没有伪装输入时才对」的解析器不算 fail-closed。

    纯新增安全，但**理由不是「不匹配头」**（复审订正）：内容 `-- x` 渲染成 `+-- x`，
    以 `+` 开头、确实不匹配头；内容 `++ y` 渲染成 `+++ y`，它**确实匹配**
    `startswith("+++ ")`——只是那时已经在 hunk 体**之内**，`seen_hunk` 会把它挡在
    文件头分支外。**是新判据救了它，不是文本模式。**

    改判据：`--- `/`+++ ` 只可能出现在**文件头块**里，而文件头块一定在**第一个 `@@` 之前**。
    所以用 `seen_hunk`（每个 `diff --git` 重置），而不是「上一行长什么样」。

    **`SKIP_NAMES` 在这里也生效**（2026-09-29 终审 Critical 1）：跳过规则原先只在
    `scan_repo()` 里，于是 `--staged` 会拿 `uv.lock` 里 47 个 URL 十六进制摘要中的
    手机号形假阳性**拦下一次提交**，而文档给的解法**根本解不开**——`--allow` 走
    `collect_values()` → `scan_repo()`，那个文件在那儿被跳过，指纹进不了表，
    `--allow` 只会退出 2；手抄又会让 `--verify-allowlist` 永远红。工具自相矛盾：
    `--all` 说干净、`--staged` 说 47 个未登记。放在这里，所有调用方一并继承。

    **二进制文件会点名警告**（终审 Important 2）：不带 `--text` 时 git 对二进制不给
    `---`/`+++`、也不给 hunk，只给一行 `Binary files … differ`，于是它既没有可扫的行、
    也无从触发上面那条存在性检查——**不警告就是静默退 0**，与「装了但从没拦过」不可区分。
    只警告，**不改退出码**：二进制文件不构成泄漏证据。

    **`--text` 之后生产路径上这条路基本不再触发**（git 把二进制也按文本吐行），留下的
    判据是给 `diff_text=` 的字符串输入与老 git 形态的：那两种情况下二进制行仍然只有
    一行——没有它就静默放过。
    """
    # 钉死 diff 的输出形状，不让用户配置改写它：`diff.external` / `GIT_EXTERNAL_DIFF` 会让
    # 暂存行一行不出（静默退 0，fail-open）；`.gitattributes` 的 `-diff` 让文本按二进制只给
    # 一行；`diff.mnemonicPrefix` 把 `b/` 换成 `i/`，路径解析不出来、每次提交都被误拦。
    diff = (_git("diff", "--cached", "--unified=0", "--no-color", "--no-ext-diff",
                 "--no-textconv", "--text", "--src-prefix=a/", "--dst-prefix=b/")
            if diff_text is None else diff_text)
    out = []
    path = None
    lineno = 0
    seen_hunk = False
    # EA-008：**按 git 的语义切**（只认 `\n`）。`str.splitlines()` 认 10 个换行字符，
    # 文件内容里的那 9 个能把一条 git 行切成片段；片段恰好以 `diff --git ` 开头时会命中
    # 头分支，把该文件其余行静默丢弃（fail-open、退 0）。`\r` 留在行尾无害——
    # 四个形状的字符类都不含它。（不给 `_DIFF_HEADER` 加 `seen_hunk` 守卫：真 diff 里
    # 下一个文件的头就出现在上一个 hunk 之后，加了会把多文件 diff 的第二份头当内容。）
    for line in diff.split("\n"):
        if _DIFF_HEADER.match(line):
            path = None
            seen_hunk = False
            continue
        if not seen_hunk and line.startswith("+++ "):
            # EA-010：与二进制点名行共用 `_b_side_path`——引号 + 八进制转义都要还原。
            path = _b_side_path(line[4:])
            if path is not None:
                if path in SKIP_NAMES:
                    path = None       # 与 scan_repo() 同一条规则，别让两条路各说各话
                elif not (REPO_ROOT / path).exists():
                    raise ScannerError("diff 里的路径解析不出来：%r" % path)
                elif path_hits(path):
                    # 新侧文件路径本身也过形状扫描（经 path_exempt）；行号记 0 表示路径。
                    out.append((path, 0, path))
            continue
        if line.startswith("@@"):
            m = _HUNK.match(line)
            if m is None:
                raise ScannerError("看不懂的 hunk 头：%r" % line)
            seen_hunk = True
            lineno = int(m.group(1))
            continue
        m = _BINARY.match(line)
        if m is not None:
            # 带 `--text` 之后 git 不再产出这一行——但**输入不止来自 `_git`**（`diff_text=`
            # 是公开参数，测试与将来的调用方会喂字符串），而且真二进制经过 `--text` 现在
            # 会给出一堆可扫的正文行。两种形态都要如实说：没被检查的，点名；被当文本
            # 硬扫的，告知「命不命中的判据是它按 UTF-8 解码后的样子」。
            bpath = _b_side_path(m.group(1))
            if bpath is not None:
                print("scan: ⚠️ %s 是二进制文件——它**一行都没被检查**"
                      "（形状扫描只读得懂 UTF-8 文本），退出码不因它改变" % bpath,
                      file=sys.stderr)
            continue
        if path is None:
            continue
        if line.startswith("+"):
            out.append((path, lineno, line[1:]))
            lineno += 1
        elif line.startswith(" "):
            lineno += 1
    return out


def text_hits(path: str | Path) -> list[tuple[str, int, str, str]]:
    """扫一个给定文件（用于 commit-msg 的提交信息）。→ [(relpath, lineno, shape, value)]"""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ScannerError("%s 不是合法 UTF-8——拒绝放行（fail-closed）" % p)
    except OSError as exc:
        raise ScannerError("读不了 %s：%s" % (p, exc))
    return [(str(p), n, shape, value)
            for n, line in enumerate(text.splitlines(), 1)
            for _, _, shape, value in hits_in_text(line)]


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="扫描形状像真机标识的字符串（绝不打印值）")
    ap.add_argument("--all", action="store_true",
                    help="扫全部 tracked 文件（逐处）——这是**默认行为**，本开关保留为显式别名")
    ap.add_argument("--values", action="store_true", help="逐值汇总（审查用，spec §4.6）")
    ap.add_argument("--show-values", action="store_true",
                    help="⚠️ 打印命中值本身——它会被写进你的会话记录，等于又开一个出口")
    ap.add_argument("--allow", metavar="指纹", help="按指纹把该值写进豁免清单（不打印值）")
    ap.add_argument("--verify-allowlist", action="store_true",
                    help="检查豁免清单里的死条目（spec §4.3 不变式 1）")
    ap.add_argument("--check-hooks", action="store_true",
                    help="检查提交拦截的安装状态（源入库 + core.hooksPath；spec §4.3 五态）")
    ap.add_argument("--staged", action="store_true", help="只扫暂存区的新增行（pre-commit 用）")
    ap.add_argument("--text", metavar="文件", help="扫一个给定文件（commit-msg 用）")
    return ap


def _report_unregistered(hits: list[tuple[str, int, str, str]], allow: set[str],
                         args: argparse.Namespace) -> int:
    """「命中汇报 + `--show-values` 警告 + 退出码」三件事（EA-044：两条路径此前各写一份）。

    行为逐字节不变；抽它的理由不是行数，而是**改一处即漂移**（改 `--staged` 那条忘了改
    默认全扫那条，输出就会分叉，而既有断言只覆盖各自那一半）。
    """
    unregistered = unregistered_hits(hits, allow)
    for rel, lineno, shape, value in unregistered:
        shown = value if args.show_values else "%d 字符" % len(value)
        print("%s:%d  %s · %s · 未登记" % (rel, lineno, SHAPE_LABEL[shape], shown))
    if args.show_values and unregistered:
        print("⚠️ 上面打印了命中值本身——它已进入你的会话记录。", file=sys.stderr)
    return EXIT_HITS if unregistered else EXIT_CLEAN


def _run(args: argparse.Namespace) -> int:
    """各模式的分派。**整个函数体就是那条 fail-closed 边界**（`main` 那层只作兜底）。

    边界只此一处，所以新加分支**不可能**漏掉它——不必再靠「每次记得抄三行 except」。
    """
    try:
        if args.verify_allowlist:
            dead = verify_allowlist()
            if dead:
                for key in dead:
                    print("死条目 #%s——它在仓库里一次都没命中，请从豁免清单删掉" % key)
                return EXIT_HITS
            return EXIT_CLEAN

        if args.check_hooks:
            return check_hooks()

        if args.allow:
            allow_value(args.allow)
            print("已登记 #%s 到 security/allowlist.txt" % args.allow)
            return EXIT_CLEAN

        if args.values:
            table = collect_values()
            allow = load_allowlist()      # 读文件，在边界之内（本函数整个函数体就是边界）
            for key in sorted(table, key=lambda k: (table[k]["shape"], k)):
                e = table[key]
                low = e["value"].lower()
                fixture = "是" if any(w in low for w in FIXTURE_KEYWORDS) else "否"
                # 不可登记的形状**不看清单**（见 allowlistable）：显示「已登记」而命中
                # 照样被拦是假话，显示「未登记」则在暗示「登记一下就好了」——同样做不到。
                if allowlistable(e["shape"]):
                    state = "已登记" if e["value"] in allow else "未登记"
                else:
                    state = "不可登记"
                print("#%s  %s · %d 字符 · 出现于 %s · %d 次 · 夹具关键词：%s · %s"
                      % (key, SHAPE_LABEL[e["shape"]], len(e["value"]),
                         "、".join(sorted(e["dirs"])), e["count"], fixture, state))
            return EXIT_HITS if table else EXIT_CLEAN

        if args.staged or args.text:
            if args.text:
                hits = text_hits(args.text)
            else:
                added = staged_added_lines()          # 只取一次：两次调用可能看到不同状态
                if any(rel == "security/allowlist.txt" for rel, _n, _t in added):
                    print("scan: ⚠️ 你在修改豁免清单——请确认新增的是**占位符**而不是真值",
                          file=sys.stderr)
                hits = [(rel, n, shape, value)
                        for rel, n, text in added
                        for _, _, shape, value in hits_in_text(text)
                        if not path_exempt(rel, shape)]
            allow = load_allowlist()      # 读文件，在边界之内（同上）
            return _report_unregistered(hits, allow, args)

        hits = scan_repo()
        allow = load_allowlist()          # 读文件，在边界之内
        return _report_unregistered(hits, allow, args)
    except Exception as exc:      # 唯一的函数级边界：任何分支的异常都从这里退 2
        print("scan: 扫描器出错：%s" % exc, file=sys.stderr)
        return EXIT_ERROR


def main(argv: list[str] | None = None) -> int:
    """薄壳：**任何**逃出 `_run` 的异常都以 `EXIT_ERROR` 退出。

    **边界分两层**（订正，2026-10-12，终局评审）：`_run` 那层包住它**整个函数体**，
    是主边界——新加分支**不可能忘**带边界，这比「每个分支各写一个 `except`」更强；
    这里只作兜底。此前这层的 docstring 说各分支保留自己的 `except` 是因为「消息更
    具体」，实测那六处消息**逐字相同**（现只剩 `_run` 与 `main` 各一处：**并成两处，
    六处里没有一句是不同的**），那条理由在代码里不成立。

    兜底防的仍是「新加一个分支时忘了把读文件/调外部命令的那步放进边界」——
    那个坑在本计划里已经出现过三次。

    `parse_args` 故意留在 `try` **之外**：参数错误应当照常以 argparse 自己的
    退出码结束，不该被误报成「扫描器出错」。（`SystemExit` 不是 `Exception`
    的子类，即使放进去也穿透，但放外面读起来更清楚。）
    """
    args = _build_parser().parse_args(argv)
    try:
        return _run(args)
    except Exception as exc:      # 顶层 fail-closed 边界正是宽泛捕获的位置
        print("scan: 扫描器出错：%s" % exc, file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
