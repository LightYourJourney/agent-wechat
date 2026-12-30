"""登录态检测与账号识别。只读，绝不修改微信任何状态。

识别原理（本机已实测复现）：
1. 主进程：pgrep -x -u <uid> WeChat（精确进程名，天然排除 WeChatAppEx Helper 等子进程；
   限定当前用户——多用户 Mac 上别人的微信不算）。可能不止一个（多开 / 副本微信），全部要看
2. 当前登录账号：lsof -p <pid,…> 打开的 xwechat_files/<微信号>_<hex4> 目录——
   实测只出现当前登录账号（230 个 fd），未登录的历史账号不出现。
"""
from __future__ import annotations

import dataclasses
import os
import subprocess
import time
from collections.abc import Collection, Sequence

from . import private
from .errors import AccountNotFound

# 模块级可替换点：测试注入桩进程输出的唯一手段（同 keys.CACHE_FILE / private.XWECHAT_FILES）。
_run = subprocess.run


@dataclasses.dataclass
class AccountStatus:
    running: bool
    current: str | None        # 当前登录账号目录名（<微信号>_<hex4>），不确定时为 None
    accounts: list[str]        # 本机全部账号目录名
    pid: int | None            # 多个主进程时是第一个，只用来显示
    # 排障诊断（issue #1）：数据目录在不在、里面哪些子目录没认成账号（只给形状，见 private）
    data_dir_exists: bool = True
    unrecognized: list[str] = dataclasses.field(default_factory=list)

    @property
    def logged_in(self) -> bool:
        return self.current is not None


def _parse_pids(out: str) -> list[int]:
    """pgrep 输出 → pid 列表；非数字 token 忽略。"""
    return [int(x) for x in out.split() if x.strip().isdigit()]


def _owner_uid() -> int:
    """微信该属于谁：以 root 跑在 sudo 下是发起者（`SUDO_UID`，形状不对就不认），否则是当前用户。

    只在 euid 为 0 时认 `SUDO_UID`：`sudo -u <本人>` 由 root/他人发起时，`SUDO_UID` 是**发起者**，
    而当前进程已是本人——拿发起者的 uid 去 pgrep 会找不到本人的微信。"""
    caller = private.sudo_caller_uid()
    return os.getuid() if caller is None else caller


def wechat_pids() -> tuple[int, ...]:
    """全部微信主进程的 PID；未运行返回空元组。

    要全部而不是第一个：同时开着几个微信时，只看第一个会把它的账号当成当前账号，
    或因为它没登录而漏掉另一个。

    EA-052：pgrep 也要有超时——此前它没有 `timeout=`（系统卡顿时会一直挂住），
    与同文件的 lsof 调用（15s）不成体系。超时与「pgrep 报错」同义：判不出来当没有。

    `-u` 限定用户：不限时多用户 Mac 上可能取到别的用户的微信（其 lsof 也看不到本用户的账号目录）。
    """
    try:
        r = _run(["pgrep", "-x", "-u", str(_owner_uid()), "WeChat"],
                 capture_output=True, text=True, timeout=15)
    except (subprocess.TimeoutExpired, OSError):
        # A 矩阵：起不了子进程（ENOSPC/EACCES）与超时同义——判不出来当没有，
        # 这是只读探测，不该让「微信在不在跑」这个问题把命令打挂。
        return ()
    return tuple(_parse_pids(r.stdout))


def _parse_account_from_lsof(out: str, known: Collection[str] | None = None) -> str | None:
    """lsof 打开文件列表 → 唯一命中的账号目录名（<微信号>_<hex4>）；无/多命中返回 None。

    给了 `known`（本机账号目录）就只认其中的名字：形似账号的非账号目录不该造成多命中。
    """
    hits: set[str] = set()
    for line in out.splitlines():
        if "xwechat_files/" not in line:
            continue
        tail = line.split("xwechat_files/", 1)[1]
        name = tail.split("/", 1)[0]
        if private.ACCOUNT_RE.match(name) and (known is None or name in known):
            hits.add(name)
    return next(iter(hits)) if len(hits) == 1 else None


def current_account(pids: Sequence[int], known: Collection[str] | None = None) -> str | None:
    """lsof 判定当前登录账号。`pids` 的打开文件合起来看：非唯一命中（两个微信各登录一个账号、
    启动瞬间）视为不确定，不猜。"""
    try:
        r = _run(["lsof", "-n", "-P", "-p", ",".join(map(str, pids))],
                 capture_output=True, text=True, timeout=15)
    except (subprocess.TimeoutExpired, OSError):
        return None                    # 同上：探测失败=不确定，不是错误
    return _parse_account_from_lsof(r.stdout, known)


# 常驻的 MCP server 每次工具调用都要判一次当前账号（pgrep + lsof 约 0.1–0.2 s，检索类调用
# 的大头）。进程内短时缓存：PID_TTL 秒内连 pgrep 都不跑；这组 pid 没变且不超过 ACCOUNT_TTL 秒就
# 不重跑 lsof。只缓存确定的结果——判不出下次照常重判。
#
# **缓存只管省探测，不担保「此刻」**：同一 pid、账号目录列表也没变时（两个账号都早已在本机），
# 微信里 A→B 切号发现不了，要等 ACCOUNT_TTL 过期。所以正确性不押在 TTL 上，分两档：
# · 默认（只读检索）：容忍至多 ACCOUNT_TTL 秒的滞后，换来每次调用省掉一轮子进程；
# · 先 `invalidate()` 再判（写入 / 导出 / 重建 / 销毁 / 长任务启动 / 用户核对账号）：现探一轮，
#   结果写回缓存（别的调用随之更新）。长任务只在启动时探一次，之后带着这个账号走，
#   不再回头问「当前账号」。
# 用 `invalidate()` 而不是给 `status` / `resolve_account` 加参数：两者的签名不变，
# 测试桩与既有调用点不受影响。
PID_TTL = 5.0
ACCOUNT_TTL = 60.0
_pid_cache: tuple[float, tuple[int, ...]] | None = None
_account_cache: tuple[float, tuple[int, ...], tuple[str, ...], str] | None = None


def invalidate() -> None:
    """丢掉进程内的 pid / 账号缓存，下一次判定重新探测。"""
    global _pid_cache, _account_cache
    _pid_cache = _account_cache = None


def _cached_pids() -> tuple[int, ...]:
    global _pid_cache
    now = time.monotonic()
    if _pid_cache is not None and now - _pid_cache[0] < PID_TTL:
        return _pid_cache[1]
    pids = wechat_pids()
    # 只缓存确定的结果——一个都没有下次照常重判（与 `_cached_current` 同一契约）
    _pid_cache = (now, pids) if pids else None
    return pids


def _cached_current(pids: tuple[int, ...], accounts: list[str]) -> str | None:
    global _account_cache
    now, known = time.monotonic(), tuple(accounts)
    c = _account_cache
    if c is not None and c[1] == pids and c[2] == known and now - c[0] < ACCOUNT_TTL:
        return c[3]
    cur = current_account(pids, accounts)
    _account_cache = (now, pids, known, cur) if cur else None
    return cur


def status() -> AccountStatus:
    """登录态与当前账号（默认走进程内短时缓存；要现探先 `invalidate()`，见上方说明）。"""
    pids = _cached_pids()
    accounts = private.account_dirs()
    cur = _cached_current(pids, accounts) if pids else None
    if not pids:
        invalidate()                   # 微信不在跑：旧账号结论不得留到它重启之后
    unrecognized = private.unrecognized_dirs()
    return AccountStatus(running=bool(pids), current=cur, accounts=accounts,
                         pid=pids[0] if pids else None,
                         data_dir_exists=unrecognized is not None,
                         unrecognized=unrecognized or [])


def resolve_account(account: str | None) -> str:
    """把 None 解析成当前登录账号；显式指定但目录不存在时报错。

    判不出当前账号（微信没跑 / 登录中 / 同时见到多个账号，比如多开）就报错，不猜。
    会写盘、导出、重建、销毁的调用方先 `invalidate()`：启动前现探一次，不信缓存。"""
    if account is not None:
        if not account.strip():
            raise AccountNotFound("账号不能为空", hint="省略账号表示当前登录账号；要指定就给账号目录名")
        if account not in private.account_dirs():
            if account in private.locked_account_dirs():
                raise AccountNotFound(f"账号目录进不去: {account}",
                                      hint="检查它在微信数据目录里的权限（需要读 + 进入权限）后重试")
            raise AccountNotFound(f"账号目录不存在: {account}（已知: {private.account_dirs()}）")
        return account
    st = status()
    if not st.logged_in:
        raise AccountNotFound("微信未运行或无法确定当前登录账号（同时开着几个微信、登录着不同账号时"
                              "也判不出）；请先登录、只留一个微信，或用 --account 显式指定")
    return st.current  # type: ignore[return-value]
