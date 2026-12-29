"""bootstrap 的接口测试：hexdump 解析、两条早退路径、密钥不泄漏。

红线护栏：本文件的 autouse fixture 把 `bootstrap.subprocess` / `bootstrap.shutil`
换成桩，任何走到 Popen（lldb attach）/ pkill 的路径都会立刻 AssertionError——
**绝不 attach 真实微信进程**。所有测试都在 `AGENT_WECHAT_HOME` 临时目录下运行。
"""
from types import SimpleNamespace

import pytest

from agent_wechat import account, bootstrap, private
from agent_wechat.bootstrap import _parse_passphrases
from agent_wechat.errors import CaptureError, PrivateArtifactRefused

ACC = "wxid_testacct01_ab12"
BARE = "wxid_testacct01"
HEX = "deadbeef" * 8          # 64 字符 = 32 字节


@pytest.fixture(autouse=True)
def _forbid_real_process(monkeypatch):
    """红线：C8 测试不得真的起 lldb / pkill；which 默认视为缺失；pgrep 默认答「一个微信」。"""
    def _boom(*a, **k):
        raise AssertionError("C8 测试不得启动子进程（红线：绝不 attach 真实微信）")
    monkeypatch.setattr(bootstrap, "subprocess", SimpleNamespace(Popen=_boom, run=_boom))
    monkeypatch.setattr(bootstrap, "shutil", SimpleNamespace(which=lambda name: None))
    monkeypatch.setattr(account, "_run", lambda *a, **k: SimpleNamespace(stdout="4242\n"))


def _lldb_which(monkeypatch, path: str = "/usr/bin/lldb") -> None:
    monkeypatch.setattr(bootstrap, "shutil", SimpleNamespace(which=lambda name: path))


def _hexdump(hexstr: str, addr: str = "0x000000016f3d8a00", per_line: int = 16) -> str:
    """构造 lldb `memory read --format x` 的 hexdump 文本（17B/行是真实 16B/行的子集）。"""
    lines = []
    step = per_line * 2
    for i in range(0, len(hexstr), step):
        chunk = hexstr[i:i + step]
        bs = " ".join(f"0x{chunk[j:j + 2]}" for j in range(0, len(chunk), 2))
        lines.append(f"{addr}: {bs}")
    return "\n".join(lines)


# ---------- _parse_passphrase：纯解析 ----------

def test_parse_passphrase_single_line():
    assert _parse_passphrases(_hexdump(HEX)) == [HEX]


def test_parse_passphrase_accumulates_across_lines():
    """lldb 每行 16 字节；32 字节分两行，须跨行拼接。"""
    out = _hexdump(HEX, per_line=16)
    assert len(out.splitlines()) == 2
    assert _parse_passphrases(out) == [HEX]


def test_parse_passphrase_ignores_non_hexdump_lines():
    out = f"(lldb) memory read\n{_hexdump(HEX)}\n(lldb) continue\n"
    assert _parse_passphrases(out) == [HEX]


def test_parse_passphrase_truncated_returns_none():
    """不足 32 字节一律 None，绝不截短采用。"""
    assert _parse_passphrases(_hexdump(HEX[:62])) == []       # 31 字节
    assert _parse_passphrases(_hexdump(HEX[:32])) == []       # 16 字节


def test_parse_passphrase_incomplete_byte_at_line_end_returns_none():
    """末字节被截成 `0x1`：该行不匹配，少 1 字节 → None。"""
    line = "0x0: " + " ".join(f"0x{HEX[j:j + 2]}" for j in range(0, 62, 2)) + " 0x1"
    assert _parse_passphrases(line) == []


def test_parse_passphrase_no_match_returns_none():
    assert _parse_passphrases("") == []
    assert _parse_passphrases("no hexdump here\n") == []


def test_parse_passphrase_uppercase_hex_is_not_recognized():
    """固化现状（不变量）：正则只认小写 hex——不改成大小写不敏感。"""
    upper = HEX.upper()
    assert _parse_passphrases(_hexdump(upper)) == []


def test_parse_passphrase_uppercase_address_is_not_recognized():
    """固化现状：地址段同样只认小写 hex。"""
    assert _parse_passphrases(_hexdump(HEX, addr="0x000000016F3D8A00")) == []


def test_parse_passphrase_splits_a_contiguous_dump_every_32_bytes():
    """断点连续命中两次、输出紧挨着：每满 32 字节算一个候选，按出现顺序给全。"""
    long_hex = ("ab" * 32) + ("cd" * 32)          # 64 字节 = 两次命中
    assert _parse_passphrases(_hexdump(long_hex, per_line=16)) == ["ab" * 32, "cd" * 32]


def test_parse_passphrases_collects_every_distinct_hit_in_order():
    """第十轮：退出 / 重新登录时微信会接连派生好几次，第一次命中的不一定是当前账号的数据库
    口令（真机上 36 个库全部校验不过）。所有不同的命中都要给出来，重复的只算一次。"""
    other = "0123456789abcdef" * 4
    out = "\n".join([
        "Process 1 stopped", _hexdump(other), "Process 1 resuming",
        "Process 1 stopped", _hexdump(HEX), "Process 1 resuming",
        "Process 1 stopped", _hexdump(other), "Process 1 resuming",
    ])
    assert _parse_passphrases(out) == [other, HEX]


def test_parse_passphrases_waits_for_a_half_written_block():
    """最后一次命中的输出只到一半（不足 32 字节）：不算，等下一批数据补齐。"""
    other = "0123456789abcdef" * 4
    out = _hexdump(other) + "\nProcess 1 resuming\n" + _hexdump(HEX[:30])
    assert _parse_passphrases(out) == [other]


# ---------- capture_passphrase_lldb：两条早退路径（不触进程） ----------

def test_capture_missing_lldb_error_text_unchanged():
    with pytest.raises(CaptureError) as ei:
        bootstrap.capture_passphrase_lldb()
    assert str(ei.value) == "未检测到 lldb，请先: xcode-select --install"


def test_capture_wechat_not_found_error_text_unchanged(monkeypatch):
    _lldb_which(monkeypatch)
    monkeypatch.setattr(bootstrap.account, "wechat_pids", lambda: ())
    with pytest.raises(CaptureError) as ei:
        bootstrap.capture_passphrase_lldb()
    assert str(ei.value) == "未找到微信进程，请先启动微信"


def test_capture_pid_zero_treated_as_not_running(monkeypatch):
    """`if not pid` 的现状：0 同样视为未运行（不得到处拼 lldb 脚本）。"""
    _lldb_which(monkeypatch)
    monkeypatch.setattr(bootstrap.account, "wechat_pids", lambda: (0,))
    with pytest.raises(CaptureError) as ei:
        bootstrap.capture_passphrase_lldb()
    assert str(ei.value) == "未找到微信进程，请先启动微信"


# ---------- EA-004：收尾只向**本进程组**发信号 ----------

def _no_pkill(*a, **k):
    raise AssertionError("不许按名字 pkill——那会连坐用户自己的 lldb 会话")


class _FakeProc:
    def __init__(self, pid: int = 4242):
        self.pid = pid

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return None                 # 仍在运行（bash 还在等 sleep）


def test_terminate_capture_never_pkills_when_bash_was_already_reaped(monkeypatch):
    """超时路径：`_read_capture` 读到 EOF 时 `poll()` 已回收 bash。此后 `getpgid` 抛
    ESRCH、macOS 的 `killpg` 报 EPERM（真机实测）——此前两轮都失败，落到按名
    `pkill -9 -x lldb`，以 root 身份连坐本机所有 lldb。已回收就只对本组补一次 SIGKILL。
    """
    import signal as _signal

    class _Reaped(_FakeProc):
        def poll(self):
            return 0

    seen = []

    def _killpg(pgid, sig):
        seen.append((pgid, sig))
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(bootstrap.os, "killpg", _killpg)
    monkeypatch.setattr(bootstrap.os, "getpgid",
                        lambda pid: (_ for _ in ()).throw(ProcessLookupError(pid)))
    monkeypatch.setattr(bootstrap.subprocess, "run", _no_pkill)

    bootstrap._terminate_capture(_Reaped(pid=4242))
    assert seen == [(4242, _signal.SIGKILL)], seen


def test_terminate_capture_signals_only_its_own_process_group(monkeypatch):
    """EA-004：收尾此前无条件 `pkill -9 -x lldb`——按**名字**杀，会连坐用户自己的 lldb
    会话（或以其它身份开的）。现在 Popen 起独立会话，组号即 `proc.pid`，收尾只向它发
    SIGTERM，且**不许**退到按名 pkill。把首选改回 `pkill` 本测试的首条断言必红。

    `getpgid` 故意桩成「答别的组」：收尾不许现查组号（bash 被回收后它必抛 ESRCH）。
    """
    import signal as _signal

    seen = []
    monkeypatch.setattr(bootstrap.os, "getpgid", lambda pid: pid + 1)
    monkeypatch.setattr(bootstrap.os, "killpg", lambda pgid, sig: seen.append((pgid, sig)))

    monkeypatch.setattr(bootstrap.subprocess, "run", _no_pkill)

    bootstrap._terminate_capture(_FakeProc(pid=4242))
    assert seen == [(4242, _signal.SIGTERM), (4242, _signal.SIGKILL)], \
        "只向本进程组发信号：SIGTERM，bash 退出后再对本组补一刀 SIGKILL"


def test_terminate_capture_escalates_to_sigkill_when_wait_times_out(monkeypatch):
    """SIGTERM 后收不干净（wait 超时）才升级 SIGKILL——仍不走 pkill。

    `wait` 只超时**一次**：一直不返回的情形见下一条测试。
    """
    import signal as _signal

    seen = []
    monkeypatch.setattr(bootstrap.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(bootstrap.os, "killpg", lambda pgid, sig: seen.append(sig))

    import subprocess as _sub

    class _Stubborn(_FakeProc):
        calls = 0

        def wait(self, timeout=None):
            type(self).calls += 1
            if type(self).calls == 1:
                raise _sub.TimeoutExpired("lldb", timeout)   # 第一次收不干净
            return 0                                          # SIGKILL 之后收干净
    monkeypatch.setattr(bootstrap.subprocess, "run", _no_pkill)

    bootstrap._terminate_capture(_Stubborn(pid=7))
    assert seen == [_signal.SIGTERM, _signal.SIGKILL, _signal.SIGKILL], seen


def test_terminate_capture_always_ends_with_a_group_sigkill(monkeypatch):
    """docstring 承诺「最后无论如何再对本组补一刀 SIGKILL」。修前：SIGTERM 后 bash 一退出就
    return，组里忽略 SIGTERM 的进程（喂 stdin 的 `sleep`、孤儿 lldb）留下。最后一刀失败
    （组里已没人：ESRCH）照样吞掉。"""
    import signal as _signal

    seen = []

    def _killpg(pgid, sig):
        seen.append((pgid, sig))
        if sig == _signal.SIGKILL:
            raise ProcessLookupError(3, "No such process")
    monkeypatch.setattr(bootstrap.os, "killpg", _killpg)
    monkeypatch.setattr(bootstrap.subprocess, "run", _no_pkill)
    bootstrap._terminate_capture(_FakeProc(pid=4242))       # wait 立刻返回：bash 已退出
    assert seen[-1] == (4242, _signal.SIGKILL), seen


def test_terminate_capture_never_pkills_even_when_nothing_works(monkeypatch):
    """最坏情形：wait 永远超时（lldb 卡在不可中断态）、或 killpg 每次都失败。此前两者都
    落到按名 `pkill -9 -x lldb`（以 root 连坐本机所有 lldb）；现在最后一刀仍只打本组。"""
    import signal as _signal
    import subprocess as _sub

    monkeypatch.setattr(bootstrap.subprocess, "run", _no_pkill)

    class _Hung(_FakeProc):
        def wait(self, timeout=None):
            raise _sub.TimeoutExpired("lldb", timeout)
    seen = []
    monkeypatch.setattr(bootstrap.os, "killpg", lambda pgid, sig: seen.append((pgid, sig)))
    bootstrap._terminate_capture(_Hung(pid=7))
    assert seen == [(7, _signal.SIGTERM), (7, _signal.SIGKILL), (7, _signal.SIGKILL)], seen

    def _eperm(pgid, sig):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(bootstrap.os, "killpg", _eperm)
    bootstrap._terminate_capture(_FakeProc(pid=7))          # 不抛、不 pkill


def test_capture_starts_its_own_session_so_cleanup_cannot_hit_the_caller(monkeypatch):
    """EA-004 的另一半：没有 `start_new_session=True`，`killpg(os.getpgid(proc.pid))`
    命中的就是**调用者自己的进程组**（pytest / MCP server）——收尾会把自己的进程组杀掉。
    这条与上一条是一对：一条钉「向谁发」，一条钉「组是不是自己的」。
    """
    _lldb_which(monkeypatch)
    monkeypatch.setattr(bootstrap.account, "wechat_pids", lambda: (4242,))
    seen = {}

    import subprocess as _sub

    def fake_popen(argv, **kw):
        seen.update(kw)
        seen["argv"] = argv
        return SimpleNamespace()
    # autouse fixture 把整个 subprocess 换成了桩，这里换回带常量的桩
    monkeypatch.setattr(bootstrap, "subprocess", SimpleNamespace(
        Popen=fake_popen, PIPE=_sub.PIPE, STDOUT=_sub.STDOUT))
    monkeypatch.setattr(bootstrap, "_read_capture",
                        lambda proc, deadline, on_hit=None: ([HEX], _hexdump(HEX)))
    monkeypatch.setattr(bootstrap, "_terminate_capture", lambda proc: None)

    assert bootstrap.capture_passphrase_lldb(timeout=1) == [HEX]
    assert seen.get("start_new_session") is True
    assert "lldb" in seen["argv"][2] and "TERM=dumb" in seen["argv"][2]


def test_capture_script_path_survives_shell_metacharacters_in_tmpdir(monkeypatch, tmp_path):
    """`TMPDIR` 含空格 / `;` 时，未转义的 `cat {sp}` 被拆成几个词、读不到脚本（已复现：
    `cat: /tmp/…/a: No such file or directory`）。在 Popen 那一刻用真 bash 跑同一条命令
    （lldb 换成 cat、sleep 换成 true），读回的必须是脚本本身。"""
    import subprocess as _sub
    import tempfile as _tf
    odd = tmp_path / "a b;c"
    odd.mkdir()
    monkeypatch.setattr(_tf, "tempdir", str(odd))
    _lldb_which(monkeypatch)
    monkeypatch.setattr(bootstrap.account, "wechat_pids", lambda: (4242,))
    seen = {}

    def fake_popen(argv, **kw):
        cmd = argv[2].replace("TERM=dumb lldb -x", "cat").replace("sleep 1", "true")
        seen["out"] = _sub.run(["bash", "-c", cmd], capture_output=True, text=True)
        return SimpleNamespace()
    monkeypatch.setattr(bootstrap, "subprocess", SimpleNamespace(
        Popen=fake_popen, PIPE=_sub.PIPE, STDOUT=_sub.STDOUT))
    monkeypatch.setattr(bootstrap, "_read_capture",
                        lambda proc, deadline, on_hit=None: ([HEX], _hexdump(HEX)))
    monkeypatch.setattr(bootstrap, "_terminate_capture", lambda proc: None)

    assert bootstrap.capture_passphrase_lldb(timeout=1) == [HEX]
    assert seen["out"].returncode == 0, seen["out"].stderr
    assert "process attach -p 4242" in seen["out"].stdout


# ---------- EA-052：读循环的 deadline ----------

def _pipe_reader():
    import os as _os
    r, w = _os.pipe()
    return _os, r, w, _os.fdopen(r, "r")


def test_read_capture_returns_at_the_deadline_without_a_newline(monkeypatch):
    """EA-052：`readline` 只在两次调用**之间**检查 deadline——lldb 输出卡在**半行**
    （没有换行）时它一直阻塞，`--timeout` 因此形同虚设。`os.read` 有多少读多少。

    管道里先到的是**行内半行**（无换行）：`readline` 只要缓冲区里有半行就会一直阻塞到
    换行出现（2s 后），而 deadline 只在两次调用之间被检查——`--timeout` 因此形同虚设。
    `os.read` 有多少读多少，按时返回。

    切点必须落在**行内**：切在行边界上时 select 一响就有整行可读，readline 不会阻塞，
    这条测试就测不出东西（M-F 变异实测过）。
    """
    import threading
    import time as _time

    _os, _r, w, reader = _pipe_reader()
    proc = SimpleNamespace(stdout=reader, poll=lambda: None)
    full = _hexdump(HEX) + "\n"
    cut = 30                    # 行内切开：首批到的是「半行」
    gate = threading.Event()    # 断言跑完才放行第二批，测试因此总是 ~deadline 就结束

    def writer():
        try:
            _os.write(w, full[:cut].encode())
            gate.wait(timeout=5)          # 旧实现若卡在 readline，这里超时后照样放行 → 它红
            _os.write(w, full[cut:].encode())
        except OSError:
            pass                          # 读端已关：迟到的写没人在意
        finally:
            _os.close(w)

    th = threading.Thread(target=writer, daemon=True)
    th.start()
    t0 = _time.monotonic()
    hits, _buf = bootstrap._read_capture(proc, _time.time() + 0.3)
    elapsed = _time.monotonic() - t0
    gate.set()
    th.join(timeout=5)
    reader.close()

    assert hits == [], "deadline 之后才到齐的数据不算数"
    assert elapsed < 1.0, f"半行不许把读循环钉住（readline 会等到 2s 后），实际 {elapsed:.2f}s"


def test_read_capture_parses_a_complete_hexdump_promptly():
    """反例：到齐的输出必须立刻解析出来并返回，不许「一律等到 deadline」。"""
    import time as _time

    _os, _r, w, reader = _pipe_reader()
    proc = SimpleNamespace(stdout=reader, poll=lambda: None)
    _os.write(w, (_hexdump(HEX) + "\n").encode())

    t0 = _time.monotonic()
    hits, _buf = bootstrap._read_capture(proc, _time.time() + 5, on_hit=lambda h: True)
    elapsed = _time.monotonic() - t0
    reader.close()
    _os.close(w)

    assert hits == [HEX]
    assert elapsed < 1.0, f"回调说「就是它」就该立刻返回，实际 {elapsed:.2f}s"


def test_read_capture_keeps_listening_after_a_wrong_candidate(monkeypatch):
    """第一个候选没被接受：继续读，直到后面的候选被接受；两个候选都按出现顺序交给回调。"""
    import threading
    import time as _time

    _os, _r, w, reader = _pipe_reader()
    proc = SimpleNamespace(stdout=reader, poll=lambda: None)
    other = "0123456789abcdef" * 4
    seen: list[str] = []

    def on_hit(h):
        seen.append(h)
        return h == HEX

    def writer():
        _os.write(w, (_hexdump(other) + "\nresuming\n").encode())
        _time.sleep(0.3)
        _os.write(w, (_hexdump(HEX) + "\nresuming\n").encode())

    threading.Thread(target=writer, daemon=True).start()
    t0 = _time.monotonic()
    hits, _buf = bootstrap._read_capture(proc, _time.time() + 5, on_hit=on_hit)
    elapsed = _time.monotonic() - t0
    reader.close()
    _os.close(w)

    assert hits == seen == [other, HEX]
    assert elapsed < 2.0, f"收到被接受的候选就该返回，实际 {elapsed:.2f}s"


def test_read_capture_stops_after_the_settle_window_without_new_hits(monkeypatch):
    """收到过候选、之后一段时间再没有新命中：不等满 `--timeout`（默认 300 s），按静默窗口收手。"""
    import time as _time

    _os, _r, w, reader = _pipe_reader()
    proc = SimpleNamespace(stdout=reader, poll=lambda: None)
    _os.write(w, (_hexdump(HEX) + "\n").encode())

    t0 = _time.monotonic()
    hits, _buf = bootstrap._read_capture(proc, _time.time() + 30, on_hit=lambda h: False,
                                         settle=0.5)
    elapsed = _time.monotonic() - t0
    reader.close()
    _os.close(w)

    assert hits == [HEX]
    assert elapsed < 10, f"静默窗口 0.5 s 之后就该收手，实际 {elapsed:.2f}s"


def test_read_capture_caps_the_number_of_candidates():
    """断点被反复命中时不无限收：到上限就停（每个候选都要做一轮 HMAC 校验）。"""
    import os as _os
    import time as _time

    r, w = _os.pipe()
    reader = _os.fdopen(r, "r")
    proc = SimpleNamespace(stdout=reader, poll=lambda: None)
    many = [f"{i:02x}" * 32 for i in range(bootstrap.MAX_CANDIDATES + 5)]
    _os.write(w, ("\n".join(_hexdump(h) + "\nresuming" for h in many) + "\n").encode())
    hits, _buf = bootstrap._read_capture(proc, _time.time() + 5, on_hit=lambda h: False)
    reader.close()
    _os.close(w)
    assert hits == many[:bootstrap.MAX_CANDIDATES]


# ---------- bootstrap：进度事件与落缓存 ----------

def _fake_capture(hexes):
    """`capture_passphrase_lldb` 的桩：把候选按顺序交给 `on_hit`，回调返回 True 就停；
    返回已交出的候选（同真实现）。没有候选时与真实现一样抛 CaptureError。"""
    def capture(timeout, on_hit=None):
        capture.timeout = timeout
        seen = []
        for h in hexes:
            seen.append(h)
            if on_hit is not None and on_hit(h):
                break
        if not seen:
            raise CaptureError("未捕获到 passphrase。")
        return seen
    return capture


def _stub_pipeline(monkeypatch, *, verify_result, saved: dict, unreadable: int = 0,
                   hexes=(HEX,)):
    monkeypatch.setattr(bootstrap.account, "status",
                        lambda: SimpleNamespace(logged_in=True, current=ACC, pid=999))
    seen = {}

    capture = _fake_capture(list(hexes))
    monkeypatch.setattr(bootstrap, "capture_passphrase_lldb", capture)
    seen["capture"] = capture

    def verify(acct, pw):
        seen.setdefault("verified", []).append((acct, pw))
        seen["verify"] = (acct, pw)
        result = verify_result(pw) if callable(verify_result) else verify_result
        return result, unreadable      # EA-051：返回值多了「读不到的库数」

    monkeypatch.setattr(bootstrap.keys, "verify_passphrase", verify)
    monkeypatch.setattr(bootstrap.keys, "save_cached_hex",
                        lambda bare, h: saved.update(bare=bare, h=h))
    return seen


def test_bootstrap_returns_bare_and_emits_ordered_progress(monkeypatch):
    events = []
    saved: dict = {}
    seen = _stub_pipeline(monkeypatch, verify_result=[("m/a.db", True), ("m/b.db", False)],
                          saved=saved)
    bare = bootstrap.bootstrap(timeout=7, progress=events.append)

    assert bare == BARE
    assert seen["capture"].timeout == 7
    assert seen["verify"] == (ACC, bytes.fromhex(HEX))
    assert saved == {"bare": BARE, "h": HEX}
    assert [e.kind for e in events] == ["account", "attach", "hit", "verified"]
    assert (events[0].bare, events[0].pid) == (BARE, 999)
    assert events[2].candidates == 1
    assert (events[3].ok_libs, events[3].total_libs) == (1, 2)


def test_bootstrap_verifies_every_candidate_and_caches_the_one_that_matches(monkeypatch):
    """第十轮（真机：36 个库全不过）：退出 / 重新登录时微信接连派生几次，第一次命中的不一定
    是当前账号的数据库口令。每个候选都对当前账号的库校验，通过的才落缓存，并在通过时停止捕获。

    只取第一个候选（回到旧行为）本测试必红：保存的会是 WRONG 或根本不保存。
    """
    wrong = "0123456789abcdef" * 4
    later = "fedcba9876543210" * 4
    events = []
    saved: dict = {}
    seen = _stub_pipeline(
        monkeypatch, saved=saved, hexes=(wrong, HEX, later),
        verify_result=lambda pw: [("m/a.db", pw == bytes.fromhex(HEX))])
    assert bootstrap.bootstrap(timeout=7, progress=events.append) == BARE

    assert saved == {"bare": BARE, "h": HEX}
    assert [pw.hex() for _, pw in seen["verified"]] == [wrong, HEX], \
        "校验到匹配的就停，后面的候选不必再验"
    assert [e.kind for e in events] == ["account", "attach", "hit", "hit", "verified"]
    assert [e.candidates for e in events if e.kind == "hit"] == [1, 2]


def test_bootstrap_reports_how_many_candidates_failed(monkeypatch):
    """收到多个候选、都没过：文案说清个数（单个候选时仍是原文案，见下一条），而且不落缓存。"""
    wrong = "0123456789abcdef" * 4
    saved: dict = {}
    _stub_pipeline(monkeypatch, saved=saved, hexes=(wrong, HEX),
                   verify_result=[("m/a.db", False), ("m/b.db", False)])
    with pytest.raises(CaptureError) as ei:
        bootstrap.bootstrap()
    assert "2 个不同的候选值" in str(ei.value) and "2 个库" in str(ei.value), str(ei.value)
    assert saved == {}


def test_bootstrap_stops_listening_when_no_database_can_be_read(monkeypatch):
    """一个库都读不到：换哪个候选都一样，不必再等更多命中（也不必一个个验）。"""
    saved: dict = {}
    seen = _stub_pipeline(monkeypatch, saved=saved, hexes=(HEX, "0123456789abcdef" * 4),
                          verify_result=[], unreadable=3)
    with pytest.raises(CaptureError) as ei:
        bootstrap.bootstrap()
    assert "完全磁盘访问权限" in str(ei.value)
    assert len(seen["verified"]) == 1


def test_bootstrap_without_progress_is_silent_and_works(monkeypatch):
    saved: dict = {}
    _stub_pipeline(monkeypatch, verify_result=[("m/a.db", True)], saved=saved)
    assert bootstrap.bootstrap() == BARE


def test_unreadable_dbs_get_a_permission_diagnosis_not_a_retry(monkeypatch):
    """EA-051：**一个库都没读到**时不许说「捕获值未通过校验，请重试」。

    `verify_passphrase` 此前把「读不到」静默 `continue`，「一个库都读不到」与「读到了但
    全不过」在返回值里同形——于是真问题（权限/完全磁盘访问权限）被包装成「再试一次捕获」，
    用户会一遍遍重跑 sudo 引导。第二个返回值让两条诊断分开。

    把 `total == 0` 那条分支删掉（回落到统一文案）本测试必红。
    """
    monkeypatch.setattr(bootstrap.account, "status",
                        lambda: SimpleNamespace(logged_in=True, current=ACC, pid=999))
    monkeypatch.setattr(bootstrap, "capture_passphrase_lldb", _fake_capture([HEX]))
    monkeypatch.setattr(bootstrap.keys, "verify_passphrase", lambda a, p: ([], 3))
    _no_save(monkeypatch)

    with pytest.raises(CaptureError) as ei:
        bootstrap.bootstrap(timeout=1)
    msg = str(ei.value)
    assert "完全磁盘访问权限" in msg and "3 个不可读" in msg, msg
    assert "HMAC" not in msg, "读不到 ≠ 没过——不许给「重试捕获」的诊断"


def _no_save(monkeypatch):
    def boom(bare, h):
        raise AssertionError("一个库都没读到，不许落缓存")
    monkeypatch.setattr(bootstrap.keys, "save_cached_hex", boom)


def test_an_empty_account_reports_no_databases_not_a_permission_problem(monkeypatch):
    """F9（T9 复审，P4）：`unreadable == 0` 且 `total == 0` 时新文案自相矛盾——「一个库都没能
    读到（**0 个不可读**）」。库在盘上而一个 .db 都没有（账号刚登录还没同步、目录刚迁移）
    不是权限问题；说成权限会把用户送去改系统设置。

    删掉 `total == 0 and unreadable == 0` 那条分支本测试必红。
    """
    monkeypatch.setattr(bootstrap.account, "status",
                        lambda: SimpleNamespace(logged_in=True, current=ACC, pid=999))
    monkeypatch.setattr(bootstrap, "capture_passphrase_lldb", _fake_capture([HEX]))
    monkeypatch.setattr(bootstrap.keys, "verify_passphrase", lambda a, p: ([], 0))
    _no_save(monkeypatch)

    with pytest.raises(CaptureError) as ei:
        bootstrap.bootstrap(timeout=1)
    msg = str(ei.value)
    assert "0 个不可读" not in msg, msg
    assert "完全磁盘访问权限" not in msg, "「没有库」与「读不到库」是两件事"
    assert "没有" in msg, msg


def test_bootstrap_not_logged_in_error_text_unchanged(monkeypatch):
    monkeypatch.setattr(bootstrap.account, "status",
                        lambda: SimpleNamespace(logged_in=False, current=None, pid=None))
    with pytest.raises(CaptureError) as ei:
        bootstrap.bootstrap()
    assert str(ei.value) == "无法确定当前登录账号，请先登录微信"


@pytest.mark.parametrize("second_open", [["wxid_testcontact02_cd34"], []],
                         ids=["两个都登录着", "一个停在登录界面"])
def test_bootstrap_refuses_when_several_wechats_are_running(monkeypatch, second_open):
    """不知道该接哪一个：直接拒绝，不起 lldb。两个账号都登录着时，理由要说进程数，
    而不是笼统的「无法确定当前登录账号」。"""
    procs = {4242: [ACC], 5555: second_open}

    def fake_run(argv, **kwargs):
        if argv[0] == "pgrep":
            return SimpleNamespace(stdout="".join(f"{p}\n" for p in procs))
        asked = [int(x) for x in argv[argv.index("-p") + 1].split(",")]
        return SimpleNamespace(stdout="\n".join(
            f"WeChat {p} u 12r REG 1,2 0 1 /x/xwechat_files/{a}/db_storage/m.db"
            for p in asked for a in procs[p]))
    monkeypatch.setattr(account, "_run", fake_run)
    monkeypatch.setattr(private, "account_dirs", lambda: [ACC, "wxid_testcontact02_cd34"])
    monkeypatch.setattr(private, "unrecognized_dirs", lambda: [])
    captured: list[int] = []
    monkeypatch.setattr(bootstrap, "capture_passphrase_lldb",
                        lambda *a, **k: captured.append(1) or [])

    with pytest.raises(CaptureError) as ei:
        bootstrap.bootstrap(timeout=1)
    assert "同时开着 2 个微信" in str(ei.value)
    assert captured == []


def test_bootstrap_refuses_an_unusable_data_home_before_capturing(monkeypatch, tmp_path):
    """数据目录不可用要在用户退出登录之前就说，不是等口令验过、落缓存时才拒绝。"""
    home = tmp_path / "not-ours"
    home.mkdir()
    (home / ".DS_Store").write_bytes(b"")
    monkeypatch.setattr(private, "HOME_DIR", home)
    _stub_pipeline(monkeypatch, verify_result=[("m/a.db", True)], saved={})
    captured: list[int] = []
    monkeypatch.setattr(bootstrap, "capture_passphrase_lldb",
                        lambda *a, **k: captured.append(1) or [])

    with pytest.raises(PrivateArtifactRefused):
        bootstrap.bootstrap(timeout=1)
    assert captured == []
    assert [p.name for p in home.iterdir()] == [".DS_Store"]


# ---------- 负向断言：passphrase 明文字节不进错误信息与异常链 ----------

def test_hmac_failure_error_text_and_chain_never_leak_passphrase(monkeypatch):
    saved: dict = {}
    _stub_pipeline(monkeypatch, verify_result=[("m/a.db", False), ("m/b.db", False)],
                   saved=saved)

    def _no_write(*a, **k):
        raise AssertionError("HMAC 未通过时不得落缓存")

    monkeypatch.setattr(bootstrap.keys, "save_cached_hex", _no_write)

    with pytest.raises(CaptureError) as ei:
        bootstrap.bootstrap()
    exc = ei.value

    assert str(exc) == ("捕获值未通过任何库的 HMAC 校验（2 个库），拒绝落缓存。"
                        "可能捕获了错误时刻的派生值，请重试。")
    assert saved == {}

    raw = bytes.fromhex(HEX)
    # 明文形态（hex / 字节 repr / 前 4 字节片段）均不得出现
    blobs = (HEX, raw.hex(), repr(raw), raw.hex()[:8])
    texts: list[str] = []
    e: BaseException | None = exc
    while e is not None:
        texts += [str(e), repr(e.args)]
        e = e.__cause__ or e.__context__
    for blob in blobs:
        assert all(blob not in t for t in texts), f"泄漏: {blob!r}"


def test_a_failed_ownership_handback_is_emitted_as_a_warning(tmp_path, monkeypatch):
    """EA-005：`save_cached_hex` 返回的警告（属主未归还）必须经 emit 通道到用户面前——
    verified 行照报（缓存确实落盘了），另加一行 warn；不许把整次引导判负。"""
    _lldb_which(monkeypatch)
    monkeypatch.setattr(bootstrap.account, "status", lambda: SimpleNamespace(
        logged_in=True, current=ACC, pid=999))
    monkeypatch.setattr(bootstrap, "capture_passphrase_lldb", _fake_capture([HEX]))
    monkeypatch.setattr(bootstrap.keys, "verify_passphrase", lambda a, p: ([("db", True)], 0))
    monkeypatch.setattr(bootstrap.keys, "save_cached_hex",
                        lambda bare, h: "属主未归还（桩）：非 sudo 用户可能读不到密钥缓存")

    events = []
    assert bootstrap.bootstrap(timeout=1, progress=events.append) == BARE
    kinds = [e.kind for e in events]
    assert "verified" in kinds and "warn" in kinds, kinds
    warn = next(e for e in events if e.kind == "warn")
    assert "属主未归还" in warn.warning
