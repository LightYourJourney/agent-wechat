"""02-A：当前账号缓存——切号、重启、判不出时的正确性，以及不因此丢掉缓存的性能。

场景用一个「假微信」驱动 `account._run`：`state` 里放 pid 与当前打开的账号目录，
pgrep / lsof 的桩输出由它生成，并数调用次数。账号目录列表固定（两个账号都已在本机），
这正是旧缓存拦不住的形态——账号目录列表没变、pid 没变，只是微信里换了账号。
"""
import subprocess
from types import SimpleNamespace

import pytest

from agent_wechat import account, errors, private, usecases

A = "wxid_testacct01_ab12"
B = "wxid_other2222_ab12"


class FakeWeChat:
    def __init__(self):
        self.pid: int | None = 4321
        self.open: list[str] = [A]          # lsof 里出现的账号目录（0 个 = 登录态不确定）
        self.extra: dict[int, list[str]] = {}       # 同时开着的其它主进程：pid → 它打开的账号目录
        self.calls: list[str] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv[0])
        procs = {self.pid: self.open, **self.extra} if self.pid else dict(self.extra)
        if argv[0] == "pgrep":
            return SimpleNamespace(stdout="".join(f"{pid}\n" for pid in procs))
        assert argv[0] == "lsof"
        asked = [int(x) for x in argv[argv.index("-p") + 1].split(",")]
        return SimpleNamespace(stdout="\n".join(
            f"WeChat {pid} u 12r REG 1,2 0 1 /x/xwechat_files/{a}/db_storage/m.db"
            for pid in asked for a in procs.get(pid, [])))


def fresh_status():
    account.invalidate()
    return account.status()


def fresh_resolve():
    account.invalidate()
    return account.resolve_account(None)


@pytest.fixture
def wx(monkeypatch):
    fake = FakeWeChat()
    monkeypatch.setattr(account, "_run", fake)
    monkeypatch.setattr(private, "account_dirs", lambda: [A, B])
    monkeypatch.setattr(private, "unrecognized_dirs", lambda: [])
    return fake


def test_same_pid_switch_is_seen_after_invalidate(wx):
    """修前：A→B（pid 与账号目录列表都没变）后，60 s 内一直答 A。invalidate 后的现探必须答 B。"""
    assert account.resolve_account(None) == A
    wx.open = [B]
    assert fresh_resolve() == B
    # 刷新会写回缓存：此后默认路径也不再答旧账号
    assert account.resolve_account(None) == B


def test_fresh_status_sees_wechat_quit_within_pid_ttl(wx):
    assert account.status().current == A
    wx.pid, wx.open = None, []
    st = fresh_status()
    assert (st.running, st.current) == (False, None)
    with pytest.raises(errors.AccountNotFound):
        fresh_resolve()


def test_fresh_status_sees_restart_with_other_account(wx):
    assert account.status().current == A
    wx.pid, wx.open = 9999, [B]
    st = fresh_status()
    assert (st.pid, st.current) == (9999, B)


def test_uncertain_login_is_not_guessed(wx):
    """lsof 同时见到两个账号（切号瞬间）：不猜；且不留下旧结论。"""
    assert account.resolve_account(None) == A
    wx.open = [A, B]
    with pytest.raises(errors.AccountNotFound):
        fresh_resolve()
    wx.open = []                                  # 登出、尚未登录
    with pytest.raises(errors.AccountNotFound):
        account.resolve_account(None)             # 默认路径也不得翻出旧缓存里的 A
    wx.open = [B]
    assert account.resolve_account(None) == B


# ---- 同时开着几个微信 ----

def test_two_processes_with_two_accounts_are_not_guessed(wx):
    wx.extra = {5555: [B]}
    st = account.status()
    assert (st.running, st.current, st.pid) == (True, None, 4321)
    with pytest.raises(errors.AccountNotFound) as ei:
        account.resolve_account(None)
    assert str(ei.value).startswith("微信未运行或无法确定当前登录账号")
    assert "几个微信" in str(ei.value)


@pytest.mark.parametrize("first_open", [[], ["wxid_testcontact02_cd34"]],
                         ids=["停在登录界面", "另一个容器里的副本微信"])
def test_the_only_logged_in_process_wins_even_if_started_later(wx, first_open):
    """先启动的那个没打开任何本机账号目录，后启动的登录着 B → 就是 B。"""
    wx.open = first_open
    wx.extra = {5555: [B]}
    st = account.status()
    assert (st.running, st.current) == (True, B)


@pytest.mark.parametrize("change", ["多开一个", "关掉一个"])
def test_a_change_in_the_set_of_processes_is_rejudged(wx, monkeypatch, change):
    """账号结论仍在有效期内，进程组变了就得重判。"""
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(account.time, "monotonic", lambda: clock.now)
    if change == "多开一个":
        before, after = ({}, A), ({5555: [B]}, None)
    else:
        before, after = ({5555: [B]}, None), ({}, A)
    wx.extra = before[0]
    assert account.status().current == before[1]
    wx.extra = after[0]
    clock.now += account.PID_TTL
    assert clock.now - 1000.0 < account.ACCOUNT_TTL
    assert account.status().current == after[1]


def test_explicit_account_never_probes(wx):
    assert account.resolve_account(A) == A
    assert wx.calls == []


def test_default_path_keeps_the_cache(wx):
    """不无依据地取消缓存：100 次默认查询只有一轮 pgrep + lsof。"""
    for _ in range(100):
        assert account.status().current == A
    assert wx.calls == ["pgrep", "lsof"]


def test_fresh_probe_costs_exactly_one_round(wx):
    for _ in range(3):
        fresh_status()
    assert wx.calls == ["pgrep", "lsof"] * 3


# ---- 重要操作入口：启动前确认账号，切号后不沿用缓存里的旧账号 ----

def test_export_plan_confirms_account_before_start(wx, monkeypatch):
    """修前：export_plan(account=None) 走缓存，切号后 60 s 内仍给出 A 的导出计划。"""
    assert account.resolve_account(None) == A          # 预热缓存（模拟之前的检索调用）
    wx.open = [B]
    plan = usecases.export_plan(contact=None, full=False, account=None)
    assert plan.account == B


def test_account_status_tool_refreshes_the_cache(wx):
    """get_account_status / `status` 是用户在核对账号：答的必须是此刻的，并把它写回缓存。"""
    assert account.resolve_account(None) == A
    wx.open = [B]
    assert usecases.account_status()["current_account"] == B
    assert account.resolve_account(None) == B


def test_long_task_keeps_the_account_it_started_with(wx, monkeypatch):
    """长任务启动时固定账号：启动后微信里切号，任务仍按启动时确认的账号跑。"""
    seen = {}
    started = {}

    def fake_start(kind, fn, **meta):
        started.update(meta, fn=fn)
        return "t1"

    monkeypatch.setattr(usecases.tasks, "start", fake_start)
    monkeypatch.setattr(usecases.tasks, "update", lambda *a, **k: None)
    monkeypatch.setattr(usecases.export, "run_export",
                        lambda acct, **k: seen.setdefault("account", acct)
                        and usecases.export.ExportResult())
    res = usecases.export_history(contact=None, full=False, account=None)
    assert res["task_id"] == "t1" and started["account"] == A
    wx.open = [B]                                      # 任务线程尚未跑时微信切号
    started["fn"]("t1")
    assert seen["account"] == A


def test_pgrep_and_lsof_failures_are_unknown_not_stale(wx, monkeypatch):
    assert account.status().current == A

    def boom(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 15)

    monkeypatch.setattr(account, "_run", boom)
    st = fresh_status()
    assert (st.running, st.current) == (False, None)
