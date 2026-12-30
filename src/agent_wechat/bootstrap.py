"""一次性引导：lldb 断点捕获 passphrase（唯一需要 sudo 的环节）。

原理（与 wcdb-key-tool 的已验证实现校准一致）：
- WeChat 4.1+ 登录时调用系统 CommonCrypto 的 CCKeyDerivationPBKDF 派生密钥
- 该符号是苹果公开系统函数，无需逆向微信二进制
- 在其上断点（条件：passwordLen == 32），从 password 指针寄存器读 32 字节
- passphrase 只在登录时计算一次 → 捕获期间用户需退出登录再重新登录
- 登录过程会接连派生好几次，**第一次命中的不一定是数据库口令**（真机上拿它校验当前账号的
  全部库都不过）：每次命中读完内存就 continue，把所有不同的 32 字节值依次交给校验，
  通过的那个才落缓存

风险与代价：
- 需先对微信 ad-hoc 重签名去掉 Hardened Runtime（否则 task_for_pid 被内核拒绝）：
      killall WeChat && sudo codesign --force --deep --sign - /Applications/WeChat.app
  微信每次升级都会还原签名，需重做。
- lldb 只在断点命中瞬间读内存并 continue，不修改微信行为、不碰网络；拿到匹配的口令（或
  超时 / 静默窗口到了）就结束 lldb（与超时路径同一条收尾，只向本次的进程组发信号）。
"""
from __future__ import annotations

import dataclasses
import os
import platform
import re
import select
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Callable

from . import account, keys, private
from .errors import CaptureError

# lldb 捕获脚本的临时文件前缀：核查端（purge 的 tmp_leaks 探测）从这里取值，别写第二份。
TMP_PREFIX = "awcap_"

DEFAULT_TIMEOUT = 300
# 收到过候选之后，这么久（秒）再没有新命中就收手，不等满 `--timeout`
SETTLE_SECONDS = 20.0
# 最多收这么多个不同的候选：每个都要做一轮 HMAC 校验（每个库一次 PBKDF2）
MAX_CANDIDATES = 12

_MIN_HEXDUMP_LINE = re.compile(r"\s*0x[0-9a-f]+:\s+((?:0x[0-9a-f]{2}\s*)+)$")
# 出现这两种行之后断点不会再命中，而 lldb 自己不退出（继续等 stdin）。要求行尾换行：
# 半行时原因还没写完。
_PROCESS_EXITED = re.compile(r"^Process \d+ exited[^\n]*\n", re.M)
_CAPTURE_OVER = re.compile(r"^(?:error: attach failed|Process \d+ exited)[^\n]*\n", re.M)


@dataclasses.dataclass(frozen=True)
class BootstrapProgress:
    """bootstrap 的进度事件。

    核心层不产生展示文案：kind + 结构化字段交入口层渲染（同序、逐字见
    `cli.cmd_bootstrap`）。为什么需要回调而不是只返回结果：前两条提示必须发生在
    lldb 捕获（最长 timeout 秒）**之前**，否则用户看不到「退出登录 → 重新登录」的
    指引；「同序」也要求 account 行先于 ✅ 行。
    """

    kind: str                       # "account" | "attach" | "hit" | "verified" | "warn"
    bare: str | None = None         # kind="account"
    pid: int | None = None          # kind="account"
    candidates: int = 0             # kind="hit"：这是第几个候选值（正在校验）
    ok_libs: int = 0                # kind="verified"
    total_libs: int = 0             # kind="verified"
    warning: str | None = None      # kind="warn"（EA-005：属主未归还等非致命降级）


def _killpg_quiet(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except OSError:
        pass                                       # 组里已经没人（或只剩僵尸）：这正是常态


def _terminate_capture(proc: subprocess.Popen) -> None:
    """收尾：**只向本次捕获的 lldb 进程组**发信号，任何路径都不按名字杀（EA-004）。

    组号就是 `proc.pid`：Popen 用 `start_new_session=True` 起，bash 是新会话的首进程
    （`test_capture_starts_its_own_session…` 钉住这一点）。**不用 `getpgid` 现查**——
    bash 一旦被回收（超时路径上 `_read_capture` 的 `poll()` 就会回收它）`getpgid` 必抛
    ESRCH，此前两轮都因此「不可用」，落到按名 `pkill -9 -x lldb`，一次普通的「没在时限内
    重新登录」就以 root 杀掉本机所有 lldb（含用户自己的调试会话）。

    bash 已退出 = lldb 已结束，但喂 stdin 的进程替换（`sleep`）可能还活着，补一刀 SIGKILL
    把它（以及「bash 被外力杀掉、lldb 成孤儿」的情形）一并收掉；还在跑就 SIGTERM → 等 3 s → SIGKILL → 再等 3 s，最后无论如何再对本组
    补一刀 SIGKILL。失败一律吞掉：清理是尽力而为，不因它把引导打挂（A 矩阵 73）。
    """
    pgid = proc.pid
    if proc.poll() is None:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            _killpg_quiet(pgid, sig)
            try:
                proc.wait(timeout=3)
                break                              # bash 退了：仍落到下面的最后一刀
            except Exception:                      # noqa: BLE001 — 兜底路径要吞遍所有失败
                continue
    # 最后一刀**无条件**：bash 收到 SIGTERM 退出不等于组里都退了——忽略 SIGTERM 的成员
    # （喂 stdin 的 `sleep`、孤儿 lldb）只有它收得掉。组里没人时的 ESRCH 由 `_killpg_quiet` 吞掉。
    _killpg_quiet(pgid, signal.SIGKILL)


def _read_capture(proc: subprocess.Popen, deadline: float,
                  on_hit: Callable[[str], bool] | None = None,
                  settle: float = SETTLE_SECONDS) -> tuple[list[str], str]:
    """读 lldb 的输出，边读边收集候选口令；返回 (候选, 原始输出)。

    `on_hit(候选)` 在每个**新**候选出现时调用，返回 True 表示「就是它」→ 立刻返回；
    返回 False（或没给回调）继续等后面的命中，直到 deadline、静默窗口 `settle` 秒内再没有
    新命中、或已收满 `MAX_CANDIDATES` 个（EA-052 的 deadline 语义不变）。

    用 `select` + `os.read` 而不是 `readline`：**半行**输入（lldb 的输出没有换行就停住）
    会让 `readline` 无限阻塞——deadline 只在两次 readline 之间被检查，整个引导因此可能
    远超 `timeout`。`os.read` 有多少读多少，循环每次都回到 deadline 判断。
    （`text=True` 只是给调用方方便；这里绕开 TextIOWrapper 直接读 fd。）

    attach 失败、或微信在捕获期间整个退出时，lldb 打印一行就停在那里等 stdin：读到这样的行
    （`_CAPTURE_OVER`）就返回。同一批里的候选先交给 `on_hit`。

    lldb 提前退出时管道等不到 EOF——喂 stdin 的 `sleep` 还占着
    stderr——所以读不到新数据时还要看进程是否已退出，退出了就立刻返回，不等满 deadline。
    """
    buf = ""
    hits: list[str] = []
    out = proc.stdout
    if out is None:                   # 只有不带 stdout=PIPE 起的进程才会这样：读不到就是没捕获
        return hits, buf
    last_hit = time.time()
    while time.time() < deadline:
        # 超时不许越过 deadline：固定 3.0 会让「300s 的 timeout」实际超到 303s，
        # 而按秒计的 deadline 承诺在这里就该是准的（EA-052 的测试钉住了这条）。
        new: list[str] = []
        try:
            r, _, _ = select.select([out], [], [], max(0.0, min(3.0, deadline - time.time())))
            if r:
                chunk = os.read(out.fileno(), 65536)
                if not chunk:
                    # 管道 EOF 后不可能再有数据，立即退出，避免 proc.poll() 暂未回收时 100% CPU 忙等
                    break
                buf += chunk.decode("utf-8", "replace")
                new = [h for h in _parse_passphrases(buf) if h not in hits]
            elif proc.poll() is not None:
                break                     # lldb 已退出且输出已读尽
        except OSError:
            break
        # 回调放在 try 之外：它要做 HMAC 校验，里面的 OSError 不该被读循环当成「管道断了」吞掉
        for hexstr in new:
            hits.append(hexstr)
            if on_hit is not None and on_hit(hexstr):
                return hits, buf
            last_hit = time.time()        # 校验是秒级的，不算进静默窗口
            if len(hits) >= MAX_CANDIDATES:
                return hits, buf
        if _CAPTURE_OVER.search(buf):
            break
        if hits and time.time() - last_hit >= settle:
            break
    return hits, buf


def _parse_passphrases(out: str) -> list[str]:
    """从 lldb `memory read --format x` 的 hexdump 里按出现顺序取出所有 32 字节候选（64 hex 字符）。

    连续的 hexdump 行算一段，每满 32 字节切一个（断点连续命中、输出紧挨着时也能分开）；
    不足 32 字节的尾巴不要（输出还没写完，等下一批补齐）；相同的值只算一次。
    """
    runs: list[list[str]] = []
    cur: list[str] = []
    for line in out.splitlines():
        m = _MIN_HEXDUMP_LINE.match(line)
        if m:
            cur += re.findall(r"0x([0-9a-f]{2})", m.group(1))
        elif cur:
            runs.append(cur)
            cur = []
    if cur:
        runs.append(cur)
    found: list[str] = []
    for run in runs:
        for i in range(0, len(run) - 31, 32):
            hexstr = "".join(run[i:i + 32])
            if hexstr not in found:
                found.append(hexstr)
    return found


def capture_passphrase_lldb(timeout: int = DEFAULT_TIMEOUT,
                            on_hit: Callable[[str], bool] | None = None) -> list[str]:
    """attach 微信并在 CCKeyDerivationPBKDF 断点等待重新登录触发。

    返回捕获到的**全部不同**候选（各 64 hex 字符，按出现顺序）。`on_hit` 见 `_read_capture`：
    调用方边收边校验，认出正确的就返回 True 提前收手。一个候选都没有就抛 CaptureError。"""
    if not shutil.which("lldb"):
        raise CaptureError("未检测到 lldb，请先: xcode-select --install")
    pids = account.wechat_pids()
    pid = pids[0] if pids else None
    if not pid:
        raise CaptureError("未找到微信进程，请先启动微信")

    is_arm = platform.machine() in ("arm64", "aarch64")
    pw_reg, len_reg = ("x1", "x2") if is_arm else ("rsi", "rdx")

    script = (
        "settings set target.preload-symbols false\n"
        f"process attach -p {pid}\n"
        f"breakpoint set -n CCKeyDerivationPBKDF -c '${len_reg} == 32'\n"
        # 不写断点编号：缺省挂到**最近设的**断点（lldb `help breakpoint command add`，本机实测：
        # 先有 1 号断点时照样挂到刚设的 2 号）。写死 1 时，用户 ~/.lldbinit 里设过断点就挂错，
        # 登录卡住、超时后误报「未捕获到 passphrase」。
        "breakpoint command add\n"
        f"memory read --size 1 --count 32 --format x ${pw_reg}\n"
        # 命中后继续跑：第一次命中的不一定是数据库口令，后面的命中也要收（结束由 Python 侧决定）
        "continue\n"
        "DONE\n"
        "process continue\n"
    )
    # 校验放在建临时文件**之前**：放在后面的话，抛错时刚写好的 lldb 脚本没人清理
    timeout = int(timeout)
    if timeout <= 0:
        raise CaptureError(f"timeout 必须为正整数（收到 {timeout}）")
    try:
        fd, sp = tempfile.mkstemp(suffix=".lldb", prefix=TMP_PREFIX)
    except OSError as exc:
        # mkstemp 失败时没有 fd / 文件可清理；裸 OSError（ENOSPC/EACCES 等）不许穿透 core 契约。
        raise CaptureError(
            "无法创建 lldb 捕获脚本的临时文件",
            hint=f"{exc}；请确认临时目录（$TMPDIR）可写、磁盘有空间后重试") from exc
    try:
        with os.fdopen(fd, "w") as f:
            f.write(script)
    except OSError as exc:
        # A 矩阵 134：写 lldb 脚本失败此前裸穿（ENOSPC/EACCES/EINTR）。
        try:
            os.unlink(sp)
        except OSError:
            pass
        raise CaptureError(
            f"无法写入 lldb 脚本：{sp}",
            hint=f"{exc}；请确认临时目录可写、磁盘有空间") from exc

    # cat 脚本后用 sleep 保活 stdin：lldb continue 是异步的，stdin EOF 会提前退出，
    # 等不到用户重新登录触发断点。走**进程替换**而不是管道：管道里 bash 要等 sleep 结束才退，
    # lldb 提前退出（attach 失败）就看不出来；进程替换下 lldb 一退 bash 就退（`_read_capture` 盯它）。
    # EA-004：起**独立进程组**（start_new_session）——收尾靠 killpg 精确命中本次的
    # bash→lldb 进程树，而不是按名字杀（见 _terminate_capture）。
    try:
        proc = subprocess.Popen(
            # 路径要 shell 转义：`TMPDIR` 含空格或 `;` 时，不转义的 cat 读不到脚本。
            # `-x`（--no-lldbinit）：不执行用户的 ~/.lldbinit——那里的断点、别名、stop-hook 都会
            # 干扰本脚本（断点编号错位即其一）。
            ["bash", "-c", f"TERM=dumb lldb -x < <(cat {shlex.quote(sp)}; sleep {timeout})"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            start_new_session=True)
    except BaseException as exc:
        # 任何异常（含 Ctrl-C）都先删脚本，否则 $TMPDIR 里留下 awcap_*.lldb。
        try:
            os.unlink(sp)
        except OSError:
            pass
        if not isinstance(exc, (OSError, subprocess.TimeoutExpired)):
            raise
        # A 矩阵 141/155：起不了 lldb 此前裸穿（找不到 bash / ENOSPC / EACCES / 超时）。
        raise CaptureError(
            f"无法启动 lldb 捕获进程：{exc}",
            hint="确认已安装 Xcode 命令行工具、且磁盘有空间后重试") from exc
    deadline = time.time() + timeout
    try:
        hits, buf = _read_capture(proc, deadline, on_hit)
    finally:
        _terminate_capture(proc)
        out_pipe = getattr(proc, "stdout", None)
        if out_pipe is not None:
            try:
                out_pipe.close()
            except OSError:
                pass
        try:
            os.unlink(sp)
        except OSError:
            pass

    if not hits and _PROCESS_EXITED.search(buf):
        raise CaptureError("微信在捕获期间退出了——请在微信里「退出登录」再重新登录，不要退出整个 App。")
    if not hits and time.time() < deadline:
        # `_read_capture` 没有候选时只在 attach 失败、lldb 已退出（或管道 EOF）时提前返回。
        # 只回显 lldb 的 error 行（attach 失败的原因），hexdump 片段不进消息。
        err = next((ln.strip() for ln in buf.splitlines() if ln.strip().startswith("error:")), "")
        raise CaptureError(f"lldb 在捕获完成前就退出了（多半是 attach 微信失败）{'：' + err if err else ''}。"
                           "请确认：以 sudo 运行；微信已重签名"
                           "（sudo codesign --force --deep --sign - /Applications/WeChat.app）")
    if not hits:
        raise CaptureError("未捕获到 passphrase。请确认：捕获期间已在微信内退出登录并重新登录；"
                           "微信已重签名（sudo codesign --force --deep --sign - /Applications/WeChat.app）")
    return hits


def bootstrap(timeout: int = DEFAULT_TIMEOUT,
              progress: Callable[[BootstrapProgress], None] | None = None) -> str:
    """完整引导：捕获 → 用账号的库做 HMAC 校验 → 通过才落缓存。返回裸 wxid。

    捕获到的每个候选都立刻对当前账号的库校验（见模块说明：第一个不一定对），通过的那个
    才落缓存，并在通过时停止捕获。进度经 progress 回调外发；本层不打印（用户可见输出归入口层）。
    """
    emit = progress or (lambda _ev: None)
    # 数据目录不可用要在用户退出登录之前说，而不是口令验过、落缓存时才拒绝。只检查、不建目录：
    # sudo 下中途放弃会留下 root 属主的目录
    private.refuse_unsafe_home_location()
    account.invalidate()                # 取密钥前现探：账号判错会拿别的账号的库当校验对象
    # 早于账号判定：几个微信各登录一个账号时判不出账号，但用户要做的是关掉多余的微信，不是登录
    running = len(account.wechat_pids())
    if running > 1:
        raise CaptureError(f"同时开着 {running} 个微信，不知道该接哪一个；引导前只留要引导的那个")
    st = account.status()
    if not st.logged_in:
        raise CaptureError("无法确定当前登录账号，请先登录微信")
    bare = private.bare_wxid(st.current)  # type: ignore[arg-type]

    emit(BootstrapProgress("account", bare=bare, pid=st.pid))
    emit(BootstrapProgress("attach"))

    won: dict = {}                                   # 通过校验的候选：{"hex", "results"}
    first: list[tuple[list[tuple[str, bool]], int]] = []   # 第一个候选的校验结果（失败时给诊断用）
    seen = 0

    def check(hexstr: str) -> bool:
        """True = 不必再等更多候选：这个通过了，或者**一个库都读不到**（换哪个候选都一样）。"""
        nonlocal seen
        seen += 1
        emit(BootstrapProgress("hit", candidates=seen))
        results, unreadable = keys.verify_passphrase(
            st.current, bytes.fromhex(hexstr))  # type: ignore[arg-type]
        if not first:
            first.append((results, unreadable))
        if any(good for _, good in results):
            won.update(hex=hexstr, results=results)
            return True
        return not results

    capture_passphrase_lldb(timeout, check)

    if not won:
        results, unreadable = first[0]
        total = len(results)
        if total == 0 and unreadable == 0:
            # F9（T9 复审）：库在盘上而一个 .db 都没有（账号刚登录还没同步过 / 目录刚迁移）
            # ——这不是权限问题，说成「（0 个不可读）」自相矛盾，还会把用户送去改系统设置。
            raise CaptureError(
                "账号目录下没有可解密的数据库——微信还没同步过？"
                "确认已登录并同步后再重试引导。")
        if total == 0:
            # EA-051：一个库都没读到 ≠ 捕获值不对——此前两者共用「重试捕获」的文案，
            # 用户会一遍遍重跑引导，而真问题是读不到库（权限/完全磁盘访问权限）。
            raise CaptureError(
                f"一个库都没能读到（{unreadable} 个不可读）——这通常是权限问题："
                "请给终端「完全磁盘访问权限」（见 INSTALL.md §3.3）后重试。")
        if seen > 1:
            raise CaptureError(
                f"捕获到 {seen} 个不同的候选值，均未通过任何库的 HMAC 校验（{total} 个库），"
                f"拒绝落缓存。请确认退出登录后重新登录的是账号 {bare}，然后重试。")
        raise CaptureError(f"捕获值未通过任何库的 HMAC 校验（{total} 个库），拒绝落缓存。"
                           "可能捕获了错误时刻的派生值，请重试。")
    results = won["results"]
    ok = [name for name, good in results if good]
    warn = keys.save_cached_hex(bare, won["hex"])
    emit(BootstrapProgress("verified", ok_libs=len(ok), total_libs=len(results)))
    if warn:
        # EA-005：属主未归还这类**非致命**降级——缓存已落盘（verified 行照报），
        # 但要让用户知道 sudo 之外可能读不到，而不是把整次引导判负。
        emit(BootstrapProgress("warn", warning=warn))
    return bare
