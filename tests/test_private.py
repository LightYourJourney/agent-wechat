"""private 的路径与私有产物原语契约测试。

C8 修正：`key_info_db` 的 docstring 写的是 `key_info.db`（明文 SQLite），实现却返回
`key_info.dat`——两个文件在真实目录里同时存在且语义不同（.dat 是每次登录重写的
单个 blob，.db 是带 -wal/-shm 的明文 SQLite）。以 docstring 为准修正为 `.db`。
"""
import os
import pathlib
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent_wechat import account, errors, private
from helpers import patch_atomic_failure

ACC = "wxid_testacct01_ab12"
BARE = "wxid_testacct01"


def test_key_info_db_points_at_dot_db():
    p = private.key_info_db(ACC)
    assert p.name == "key_info.db"
    assert p == private.XWECHAT_FILES / "all_users" / "login" / BARE / "key_info.db"
    assert p != private.key_info_dat(ACC)          # 与 app_data 的 .dat 不是同一份


def test_account_dirs_distinguishes_unreadable_from_absent(tmp_path, monkeypatch):
    """EA-002：`is_dir()` 把 OSError 静默吞成 `False`——「不可搜索/无权限」于是被当成
    「不存在」返回 `[]`（微信明明装着，工具报「没找到账号」）。判不出来 ≠ 不存在：
    前者抛项目异常（hint 指向完全磁盘访问权限），后者才是 `[]`。

    把 `_listdir_or_project_error` 换回 `is_dir()` 早退，第二条断言必红。
    """
    root = tmp_path / "xwechat_files"
    (root / ACC / "db_storage").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    assert private.account_dirs() == [ACC]

    monkeypatch.setattr(private, "XWECHAT_FILES", tmp_path / "nope")
    assert private.account_dirs() == []                  # 真不在 = 正常形态

    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    root.chmod(0o000)
    try:
        with pytest.raises(errors.HomeUnavailable) as ei:
            private.account_dirs()
        assert "完全磁盘访问权限" in (ei.value.hint or "")
    finally:
        root.chmod(0o700)                              # 别让 pytest 的清理失败


def test_shard_and_db_probes_distinguish_unreadable_from_absent(tmp_path, monkeypatch):
    """EA-002（另两个探针）：同一形状。判不出来 → 项目异常；真不在 → `[]`。"""
    db_root = tmp_path / "xwechat_files" / ACC / "db_storage"
    (db_root / "message").mkdir(parents=True)
    (db_root / "message" / "message_0.db").write_bytes(b"")
    (db_root / "contact").mkdir()
    (db_root / "contact" / "contact.db").write_bytes(b"")
    monkeypatch.setattr(private, "XWECHAT_FILES", tmp_path / "xwechat_files")

    assert [p.name for p in private.message_shards(ACC)] == ["message_0.db"]
    # `*/*.db` 覆盖 db_storage 下所有子目录：contact 与 message 两处都算
    assert private.all_dbs(ACC) == [db_root / "contact" / "contact.db",
                                db_root / "message" / "message_0.db"]

    monkeypatch.setattr(private, "XWECHAT_FILES", tmp_path / "missing")
    assert private.message_shards(ACC) == [] and private.all_dbs(ACC) == []

    monkeypatch.setattr(private, "XWECHAT_FILES", tmp_path / "xwechat_files")
    message_dir = db_root / "message"
    message_dir.chmod(0o000)
    try:
        with pytest.raises(errors.HomeUnavailable):
            private.message_shards(ACC)
    finally:
        message_dir.chmod(0o700)


def test_time_machine_excluded_queries_the_real_state(tmp_path, monkeypatch):
    """F2（T9 复审，P2）：EA-054 原修法记的是「上次 `addexclusion` 尝试的成败」——**进程内**
    状态，而 CLI 一次调用一个进程，唯一消费点 `status` 于是恒拿到 None（那行永不打印）；
    即便拿到，本机形态也是**假 ✗**（实测 addexclusion 对已存在目录需 ~11s > timeout=10）。
    改成只读查询 `tmutil isexcluded`：回答的是「**现在**排没排除」，与 purge 的核查同源。

    把函数换回「返回上次尝试的成败」本测试必红（它会返回 None）。
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(private.shutil, "which", lambda name: "/usr/bin/tmutil")
    seen = []
    monkeypatch.setattr(private.subprocess, "run", lambda argv, **kw: (
        seen.append(argv), SimpleNamespace(returncode=0, stdout="[Excluded] /tmp/x\n"))[1])

    # 真实形状：tmutil 的原文整段（含路径）——与 purge 的 `tmutil isexcluded` 核查同口径
    assert private.time_machine_excluded() == "[Excluded] /tmp/x"
    assert seen == [["tmutil", "isexcluded", str(home)]], "只读查询，参数是 isexcluded"

    # 三种「判不出来」：非零退出 / 探测抛错 / 没有 tmutil —— 一律 None，不许当成「没排除」
    monkeypatch.setattr(private.subprocess, "run",
                        lambda argv, **kw: SimpleNamespace(returncode=1, stdout=""))
    assert private.time_machine_excluded() is None
    monkeypatch.setattr(private.subprocess, "run",
                        lambda argv, **kw: (_ for _ in ()).throw(TimeoutError()))
    assert private.time_machine_excluded() is None
    monkeypatch.setattr(private.shutil, "which", lambda name: None)
    assert private.time_machine_excluded() is None

    # 目录还没建：谈不上排除（不查、不印）
    monkeypatch.setattr(private.shutil, "which", lambda name: "/usr/bin/tmutil")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "nope")
    assert private.time_machine_excluded() is None


def test_ensure_home_dirs_tries_the_exclusion_but_never_blocks(tmp_path, monkeypatch):
    """首次建目录仍是**唯一**的排除时机，所以那条 `addexclusion` 保留（尽力而为）；
    但它的成败不再当状态——失败不许挡住任何命令，也不该被报成「没排除」。"""
    home = tmp_path / "home"
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(private, "_tm_exclusion_checked", False)
    monkeypatch.setattr(private.shutil, "which", lambda name: "/usr/bin/tmutil")
    ran = []
    monkeypatch.setattr(private.subprocess, "run", lambda argv, **kw: ran.append(argv) or (
        SimpleNamespace(returncode=0, stdout=f"[Included] {home}\n")))
    private.ensure_home_dirs()
    assert ran == [["tmutil", "isexcluded", str(home)], ["tmutil", "addexclusion", str(home)]]
    assert home.is_dir()

    # 失败形态（超时）：照常返回，目录照旧可用
    monkeypatch.setattr(private, "_tm_exclusion_checked", False)

    def _boom(argv, **kw):
        raise TimeoutError("tmutil 卡住")
    monkeypatch.setattr(private.subprocess, "run", _boom)
    private.ensure_home_dirs()
    assert home.is_dir()

    # 没有 tmutil：便宜路径，连子进程都不起。**探针用「记录」而不是「抛」**——实现的
    # `except Exception: pass` 会把抛出来的 AssertionError 一起吞掉，那条断言就永远不红
    # （变异 M5 实测如此）。
    monkeypatch.setattr(private, "_tm_exclusion_checked", False)
    monkeypatch.setattr(private.shutil, "which", lambda name: None)
    calls = []
    monkeypatch.setattr(private.subprocess, "run", lambda *a, **k: calls.append(a))
    private.ensure_home_dirs()
    assert home.is_dir()
    assert calls == [], f"tmutil 都不在，不该起子进程：{calls}"


def test_ensure_home_dirs_skips_addexclusion_when_already_excluded(tmp_path, monkeypatch):
    """Phase 02：已 `[Excluded]` 就**不再** addexclusion——它对已排除目录实测要 ~11s，
    此前每个进程都付满 10s 超时（CLI 每次调用、MCP 每会话首次调用）。
    判不出来（isexcluded 非零退出）时照旧尝试排除：宁可慢，不漏排除。"""
    home = tmp_path / "home"
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(private, "_tm_exclusion_checked", False)
    monkeypatch.setattr(private.shutil, "which", lambda name: "/usr/bin/tmutil")
    ran = []
    monkeypatch.setattr(private.subprocess, "run", lambda argv, **kw: ran.append(argv) or (
        SimpleNamespace(returncode=0, stdout=f"[Excluded]  {home}\n")))
    private.ensure_home_dirs()
    assert ran == [["tmutil", "isexcluded", str(home)]], "已排除：只查不排"

    monkeypatch.setattr(private, "_tm_exclusion_checked", False)
    ran.clear()
    monkeypatch.setattr(private.subprocess, "run", lambda argv, **kw: ran.append(argv) or (
        SimpleNamespace(returncode=1, stdout="")))
    private.ensure_home_dirs()
    assert ran[-1] == ["tmutil", "addexclusion", str(home)], "判不出来：照旧尝试排除"


def test_all_dbs_does_not_swallow_a_subdirectory_eacces(tmp_path, monkeypatch):
    """F8（T9 复审，P3）：`all_dbs` 此前用 `root.glob("*/*.db")`——CPython 的 glob 在**某个
    子目录** scandir 失败时静默跳过它，于是「整个 message/ 读不出来」被报成「这个账号没有
    message 分片」（少报；并直接喂坏 EA-051 的 unreadable 计数与 `HMAC N/N` 的分母）。

    逐层列举、每层过同一个 helper：读不到仍是项目异常，真没有才是空列表（EA-002 的口径）。
    把实现换回 `root.glob("*/*.db")` 本测试必红。
    """
    db_root = tmp_path / "xwechat_files" / ACC / "db_storage"
    (db_root / "message").mkdir(parents=True)
    (db_root / "message" / "message_0.db").write_bytes(b"")
    (db_root / "contact").mkdir()
    (db_root / "contact" / "contact.db").write_bytes(b"")
    monkeypatch.setattr(private, "XWECHAT_FILES", tmp_path / "xwechat_files")
    assert len(private.all_dbs(ACC)) == 2

    (db_root / "message").chmod(0o000)
    try:
        with pytest.raises(errors.HomeUnavailable) as ei:
            private.all_dbs(ACC)
        assert "完全磁盘访问权限" in (ei.value.hint or "")
    finally:
        (db_root / "message").chmod(0o700)


def test_ensure_home_dirs_rejects_a_relative_home(tmp_path, monkeypatch):
    """EA-003：相对路径的 HOME_DIR 会让密钥缓存与明文索引落到**当前工作目录**——
    `ensure_home_dirs` 是路径的收口处，必须在这里拦下（项目异常 + hint）。"""
    monkeypatch.chdir(tmp_path)          # 相对路径关进 tmp——变异时也不许脏仓库 CWD
    monkeypatch.setattr(private, "HOME_DIR", pathlib.Path("relative/home"))
    with pytest.raises(errors.PrivateArtifactRefused) as ei:
        private.ensure_home_dirs()
    assert "绝对路径" in str(ei.value)
    assert not (tmp_path / "relative").exists(), "判据必须在 mkdir 之前拦住"


def test_agent_wechat_home_empty_uses_the_default():
    """EA-003：`AGENT_WECHAT_HOME=""` 曾被解析成当前目录（`Path("")` == `.`）。
    模块常量在 import 期求值，只能用子进程验（与条目测试建议一致）。"""
    import os
    import pathlib as _pl
    import subprocess
    import sys

    env = {**os.environ, "AGENT_WECHAT_HOME": ""}
    r = subprocess.run(
        [sys.executable, "-c",
         "import sys; sys.path.insert(0, 'src'); from agent_wechat import private;"
         "print(private.HOME_DIR)"],
        capture_output=True, text=True, env=env, cwd=str(_pl.Path.cwd()))
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == str(_pl.Path.home() / ".agent-wechat")


def test_ensure_home_dirs_raises_project_error_on_symlink_loop(tmp_path, monkeypatch):
    """AGENT_WECHAT_HOME 指向符号链接环时 mkdir 抛 FileExistsError——`exist_ok=True` 挡不住：
    CPython 的实现是 `except FileExistsError: if not exist_ok or not self.is_dir(): raise`，
    而 is_dir() 对环返回 False，于是原样抛出。

    不翻译的话它穿透适配层——CLI 那边是一整个 traceback，MCP 那边是「内部错误:
    FileExistsError: ...」（generic_payload 兜底，不带 hint）。而 errors.py 开篇那条契约是
    「core 只抛 AgentWeChatError 子类」。"""
    a = tmp_path / "a"; b = tmp_path / "b"
    a.symlink_to(b); b.symlink_to(a)
    monkeypatch.setattr(private, "HOME_DIR", a)
    with pytest.raises(errors.PrivateArtifactRefused) as ei:
        private.ensure_home_dirs()
    assert "不可用" in str(ei.value)


def test_every_home_dir_path_owner_goes_through_the_gate():
    """EA-003 的收口项（T16 之后补）：**模块级的 `HOME_DIR` 派生常量**（`private.home_path(…)`）
    ——那条路径的 owner——必须自己调用 `private.ensure_home_dirs()`。

    判据是「谁拥有这条路径，谁负责过闸」：owner 是唯一知道该往哪写的人。此前 `vector`
    （`HOME_DIR/models` 的 owner）不调它，只靠 `store.open()` **间接**过关——相对
    `AGENT_WECHAT_HOME` 那条确实会被拦住，但那是**传递性**保证：换一条不碰索引的入口，
    `MODEL_CACHE_DIR.mkdir()` 就会把模型落到进程的当前工作目录（EA-003 的原形态）。

    **豁免只有一个**：`private.py` 自己（闸门的实现与 `HOME_DIR` 的定义处）。零豁免表是刻意的
    ——名单一旦要维护，「新 owner 忘了登记」就重新变成可能，而这条护栏要防的正是那个。

    **它覆盖不到的面**（写清楚，免得被读成全覆盖）：就地调 `private.home_path("x")` 而**不**建
    模块常量的新写者。判据只认「模块级常量」这个形态——它是本仓四种 owner 的**共同**形态，
    而按行为驱动每个写入口成本高得多。
    """
    import ast
    import re

    def _calls_the_gate(path: pathlib.Path) -> bool:
        """**AST 判据，不是文本判据**：修前写的是 `"ensure_home_dirs()" not in f.read_text()`——
        于是**注释里提到它就通过**，把调用删掉照样绿（review-code 的 Standards 轴 #10 抓到；
        本仓记过 11 次的假护栏那一族）。本仓 `tests/test_errors.py` 同一批刚做过同样的
        「文本扫描 → AST」迁移，两处口径现在一致。
        """
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call):
                f = node.func
                name = (f.attr if isinstance(f, ast.Attribute)
                        else f.id if isinstance(f, ast.Name) else None)
                if name == "ensure_home_dirs":
                    return True
        return False

    root = pathlib.Path(private.__file__).parent
    owners = {}
    for f in sorted(root.glob("*.py")):
        m = re.search(r"^[A-Z_]+ = private\.(HOME_DIR\b|home_path\()", f.read_text(), re.M)
        if m:
            owners[f.name] = f
    # `private.py` 不在里面是对的：它**定义** `HOME_DIR`（`pathlib.Path(...)`），不是从它派生。
    assert set(owners) == {"keys.py", "store.py", "tasks.py", "vector.py"}, \
        f"owner 名单变了，先核一遍再改这条：{sorted(owners)}"
    missing = [n for n, f in owners.items() if not _calls_the_gate(f)]
    assert not missing, f"这些 owner 没过闸（它们的产物会落到当前工作目录）：{missing}"


def test_pid_alive_covers_every_verdict(monkeypatch):
    """B 阶段（T14）：`pid_alive` 是「孤儿任务收割」的判据（`tasks._harvest`）与解密清扫
    的判活判据，但**没有一条直接用例**——13 个变异体（含「删掉 `os.kill` 让一切 pid 都算活着」）
    在 `test_private.py` 下全绿。

    五种输入各钉一头：非 int / 非正数 → False；活进程 → True；已死 → False；
    权限不足（别人的进程）→ True；pid 溢出 C long → True（判不出来 ⇒ 保守算活着）。
    """
    import os
    import subprocess
    import sys

    for bad in ("123", None, 0, -1, True, 3.5):
        assert private.pid_alive(bad) is False, bad

    alive = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        assert private.pid_alive(alive.pid) is True
    finally:
        alive.wait()
    assert private.pid_alive(alive.pid) is False, "已退出的进程必须判死"

    monkeypatch.setattr(private.os, "kill",
                        lambda *a: (_ for _ in ()).throw(PermissionError(1, "not mine")))
    assert private.pid_alive(4242) is True, "PermissionError = 别人的进程 = 活着"

    monkeypatch.setattr(private.os, "kill",
                        lambda *a: (_ for _ in ()).throw(OverflowError("too big")))
    assert private.pid_alive(10 ** 20) is True, "OverflowError = 判不出来 = 保守算活着"

    monkeypatch.setattr(private.os, "kill",
                        lambda *a: (_ for _ in ()).throw(ProcessLookupError()))
    assert private.pid_alive(4242) is False

    monkeypatch.setattr(private.os, "kill", lambda *a: None)
    assert private.pid_alive(os.getpid()) is True


# ---------- B 复核后的真缺口（§5.4）：private ----------

def test_container_verdict_returns_none_when_it_cannot_resolve(tmp_path, monkeypatch):
    """容器路径解析不出来 ⇒ None（不是抛、也不是 False）——写闸门靠这个 None 判「别写」。"""
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    # 判据根是 bundle（`CONTAINER_DATA.parent`）：把它整体放进环里，
    # `container_bundle()` 才会解析失败。
    monkeypatch.setattr(private, "CONTAINER_DATA", loop / "Data")
    assert private.container_verdict(tmp_path / "x") is None


def test_container_verdict_treats_an_ancestor_as_inside(tmp_path, monkeypatch):
    """祖先链：`/` 这种「容器在它下面」的路径同样算「会写进容器」。"""
    monkeypatch.setattr(private, "CONTAINER_DATA", tmp_path / "Data")
    (tmp_path / "Data").mkdir()
    assert private.container_verdict(tmp_path) is True
    assert private.container_verdict("/") is True


def test_container_verdict_is_false_when_the_container_does_not_exist(
        tmp_path, monkeypatch):
    """容器不在 ⇒ 没有可写进去的东西（不是「判不出来」，是确定的 False）。"""
    monkeypatch.setattr(private, "CONTAINER_DATA", tmp_path / "nope" / "Data")
    assert private.container_verdict(tmp_path / "out") is False
    # 但**祖先**仍然是「会写进容器」——容器此刻不在不代表将来也不在
    assert private.container_verdict(tmp_path) is True


def test_ensure_home_dirs_works_when_the_container_is_absent(tmp_path, monkeypatch):
    """容器目录不存在时不许把它当成「解析失败」而拒绝写（`strict=False` 那处）。"""
    monkeypatch.setattr(private, "CONTAINER_DATA", tmp_path / "nope" / "Data")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "home")
    private.ensure_home_dirs()
    assert (tmp_path / "home").is_dir()


def test_ensure_home_dirs_names_the_unresolvable_guard(tmp_path, monkeypatch):
    """`_require_guard_resolvable()` 的那条文案是**误诊断防线**：符号链接环时要报
    「无法确认容器目录的位置」（不是「你把数据目录指进了容器」）。"""
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    # 同上：判据根是 bundle，环要套在 `CONTAINER_DATA.parent` 上。
    monkeypatch.setattr(private, "CONTAINER_DATA", loop / "Data")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "home")
    with pytest.raises(errors.PrivateArtifactRefused, match="无法确认容器目录的位置"):
        private.ensure_home_dirs()


def test_the_time_machine_exclusion_is_attempted_once_per_process(tmp_path, monkeypatch):
    """`_tm_exclusion_checked` 的默认值必须是 False，且置位后不再重复调用 tmutil。"""
    calls = []
    # 默认值本身也是契约：每进程一次（`_tm_exclusion_checked` 初值 False）
    probe = subprocess.run([sys.executable, "-c",
                            "import agent_wechat.private as p; print(p._tm_exclusion_checked)"],
                           capture_output=True, text=True)
    assert probe.stdout.strip() == "False", probe.stdout
    monkeypatch.setattr(private, "_tm_exclusion_checked", False)
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "home")
    monkeypatch.setattr(private.shutil, "which", lambda _n: "/usr/bin/tmutil")
    monkeypatch.setattr(private.subprocess, "run", lambda *a, **k: calls.append(a))
    private.ensure_home_dirs()
    private.ensure_home_dirs()
    assert len(calls) == 1, calls


def test_account_dirs_ignores_entries_that_are_not_accounts(tmp_path, monkeypatch):
    monkeypatch.setattr(private, "XWECHAT_FILES", tmp_path)
    (tmp_path / "wxid_testacct01_ab12" / "db_storage").mkdir(parents=True)
    (tmp_path / "not-an-account").mkdir()
    (tmp_path / "wxid_x").write_bytes(b"")          # 名字像但不是目录
    assert private.account_dirs() == ["wxid_testacct01_ab12"]


def test_account_dirs_accepts_custom_wechat_id(tmp_path, monkeypatch):
    """issue #1：设过微信号的账号，目录名不以 `wxid_` 开头（形如 `custom-id_ab12`）。
    只认 `wxid_` 时这类用户「本机账号：（无）」，后面所有命令都起不来。同级的非账号目录
    （all_users / Backup / WMPF）没有 `_hex4` 尾巴，仍不得混进来。"""
    monkeypatch.setattr(private, "XWECHAT_FILES", tmp_path)
    for name in ("wxid_testacct01_ab12", "custom-id_99_c0d1"):
        (tmp_path / name / "db_storage").mkdir(parents=True)
    for name in ("all_users", "Backup", "WMPF"):
        (tmp_path / name).mkdir()
    assert private.account_dirs() == ["custom-id_99_c0d1", "wxid_testacct01_ab12"]
    assert private.bare_wxid("custom-id_99_c0d1") == "custom-id_99"


def test_account_dirs_rejects_lookalikes_and_reports_their_shape(tmp_path, monkeypatch):
    """`_hex4` 尾巴挡不住 `Backup_2024` 这类同级目录（4 位数字也是 hex）；微信号也不会数字
    开头。账号目录另要求有 db_storage/。没认成账号的子目录供排障：已知名原样，其余只给形状。"""
    monkeypatch.setattr(private, "XWECHAT_FILES", tmp_path)
    (tmp_path / "custom-id_99_c0d1" / "db_storage").mkdir(parents=True)
    (tmp_path / "2024abc_ab12" / "db_storage").mkdir(parents=True)   # 数字开头
    for name in ("Backup_2024", "Backup", ".hidden"):
        (tmp_path / name).mkdir()
    assert private.account_dirs() == ["custom-id_99_c0d1"]
    assert private.unrecognized_dirs() == ["0000aaa_aa00", "Backup", "aaaaaa_0000"]

    monkeypatch.setattr(private, "XWECHAT_FILES", tmp_path / "nope")
    assert private.unrecognized_dirs() is None                         # 数据目录不存在


def test_pid_one_is_alive(tmp_path):
    """`pid <= 0` 的边界：1 是 init，必须是「活着」（`<= 1` 会把它判死）。"""
    assert private.pid_alive(1) is True


def test_pid_alive_sends_signal_zero_not_sighup(tmp_path):
    """`os.kill(pid, 0)` 的 `0` 是**探活**：只问「这个 pid 可达吗」，不投递任何信号。
    改成 `1` 就是 SIGHUP（终端断开）——一次「看它还活着吗」会真的挂断那个进程。
    返回值与原来一样恒为 True，所以只看返回值的用例**永远分不出**；这里让子进程装一个
    SIGHUP 处理器写标记文件：原版不该出现标记，变异版必然出现。"""
    import subprocess
    import sys
    import time

    marker = tmp_path / "hup"
    child = subprocess.Popen(
        [sys.executable, "-c",
         "import signal, sys, time\n"
         "def _hup(*a):\n"
         "    open(sys.argv[1], 'w').write('hup')\n"
         "    raise SystemExit(0)\n"
         "signal.signal(signal.SIGHUP, _hup)\n"
         "print('ready', flush=True)\n"
         "time.sleep(30)\n",
         str(marker)],
        stdout=subprocess.PIPE, text=True)
    stdout = child.stdout
    assert stdout is not None                 # PIPE 一定给，只为类型检查收窄
    try:
        assert stdout.readline().strip() == "ready"
        assert private.pid_alive(child.pid) is True
        time.sleep(0.2)                       # 投递是异步的：留一点时间
        assert not marker.exists(), "探活不许投递 SIGHUP"
    finally:
        child.kill()
        child.wait()
        stdout.close()


def test_time_machine_excluded_reports_none_when_it_cannot_tell(tmp_path, monkeypatch):
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "missing")
    assert private.time_machine_excluded() is None      # 目录还不存在

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(private.shutil, "which", lambda _n: "/usr/bin/tmutil")

    class _R:
        returncode = 1
        stdout = "[Excluded] /x\n"

    monkeypatch.setattr(private.subprocess, "run", lambda *a, **k: _R())
    assert private.time_machine_excluded() is None, "非零退出 ⇒ 判不出来"

    class _OK:
        returncode = 0
        stdout = "  [Excluded] /x  \n"

    seen = {}

    def _run(*a, **k):
        seen.update(k)
        return _OK()

    monkeypatch.setattr(private.subprocess, "run", _run)
    got = private.time_machine_excluded()
    assert got == "[Excluded] /x", got
    assert seen.get("text") is True, "`text=True` 被关掉会返回 bytes"


def test_an_existing_loose_data_dir_is_tightened_to_0700(tmp_path, monkeypatch):
    """`AGENT_WECHAT_HOME` 指向既有 0755 目录时也要收紧（`mkdir(mode=)` 只管新建）。"""
    home = tmp_path / "aw"
    home.mkdir(mode=0o755)
    home.chmod(0o755)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(private, "_tm_exclusion_checked", True)
    private.ensure_home_dirs()
    assert home.stat().st_mode & 0o777 == 0o700


def test_the_user_home_itself_is_rejected(tmp_path, monkeypatch):
    """数据目录就是 `$HOME` 本身（或其祖先）时拒绝：绝不把主目录当数据目录或收紧权限。"""
    tmp_path.chmod(0o755)
    monkeypatch.setattr(private.pathlib.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(private, "HOME_DIR", tmp_path)
    monkeypatch.setattr(private, "_tm_exclusion_checked", True)
    with pytest.raises(errors.PrivateArtifactRefused, match="用户主目录"):
        private.ensure_home_dirs()
    assert tmp_path.stat().st_mode & 0o777 == 0o755


def test_a_symlinked_data_dir_is_not_chmodded_through(tmp_path, monkeypatch):
    """`AGENT_WECHAT_HOME` 是符号链接时不许顺着链接改目标的权限（那不是我们的目录）。"""
    target = tmp_path / "shared"
    target.mkdir(mode=0o755)
    target.chmod(0o755)
    link = tmp_path / "aw"
    link.symlink_to(target)
    monkeypatch.setattr(private, "HOME_DIR", link)
    monkeypatch.setattr(private, "_tm_exclusion_checked", True)
    private.ensure_home_dirs()
    assert target.stat().st_mode & 0o777 == 0o755


def test_atomic_write_leaves_the_existing_file_untouched_on_failure(tmp_path, monkeypatch):
    """写到一半失败：正式文件名下仍是旧内容，同目录不留 tmp；成功时权限是 0600。"""
    import pathlib
    import stat as stat_mod

    dest = tmp_path / "f.bin"
    private.atomic_write(dest, b"old")
    assert stat_mod.S_IMODE(dest.stat().st_mode) == 0o600
    patch_atomic_failure(monkeypatch, lambda p: p.name.startswith("f.bin."),
                         exc=OSError(28, "No space left on device"), partial=True)
    with pytest.raises(OSError):
        private.atomic_write(dest, b"new content")
    assert dest.read_bytes() == b"old"
    assert [p.name for p in tmp_path.iterdir()] == ["f.bin"], "tmp 残骸没抹掉"


def test_atomic_write_flushes_the_data_before_the_rename(tmp_path, monkeypatch):
    """rename 不保证数据先落盘：断电后可能是「新名字、空内容」。换名之前必须对**临时文件**
    fsync 过。（断电本身测不了，这里钉的是顺序契约；去掉 fsync 本测试必红。）"""
    import os
    calls = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        calls.append(("fsync", fd))
        return real_fsync(fd)

    def replace(src, dst):
        calls.append(("replace", pathlib.Path(src).read_bytes()))
        return real_replace(src, dst)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    private.atomic_write(tmp_path / "f.bin", b"data")
    assert [c[0] for c in calls] == ["fsync", "replace"]
    assert calls[1][1] == b"data"


def test_pid_started_after_tells_a_reused_pid_from_the_original(tmp_path):
    """早于 ts 启动的进程（pytest 的父进程）→ False；刚起的进程对 10 分钟前的 ts → True；
    判不出来（pid 已不在）→ False（保守，同 `pid_alive`）。"""
    import os
    import time
    now = int(time.time())
    assert private.pid_started_after(os.getppid(), now) is False
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert private.pid_started_after(p.pid, now - 600) is True
    finally:
        p.kill()
        p.wait()
    assert private.pid_started_after(p.pid, now - 600) is False


def test_sweep_stale_tmp_only_reclaims_dead_pids(tmp_path, monkeypatch):
    dest = tmp_path / "passphrase.json"
    dead, live = tmp_path / "passphrase.json.111.tmp", tmp_path / "passphrase.json.222.tmp"
    other = tmp_path / "tasks.json.111.tmp"
    for p in (dead, live, other):
        p.write_text("x")
    monkeypatch.setattr(private, "pid_alive", lambda pid: pid == 222)
    private.sweep_stale_tmp(dest)
    assert not dead.exists() and live.exists() and other.exists()


def test_two_threads_writing_the_same_file_do_not_trip_over_each_other(tmp_path):
    """tmp 名此前只带 pid：同进程两个线程写同一目标（MCP 并发导出同一会话的媒体），一方的
    O_TRUNC / replace / 失败清理踩掉另一方的 tmp，成功的写被报成 FileNotFoundError。"""
    import threading
    dest, errs = tmp_path / "f.bin", []

    def write():
        try:
            private.atomic_write(dest, b"x" * 2_000_000)
        except OSError as exc:
            errs.append(exc)
    for _ in range(20):
        ts = [threading.Thread(target=write) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
    assert errs == []
    assert dest.read_bytes() == b"x" * 2_000_000
    assert [p.name for p in tmp_path.iterdir()] == ["f.bin"]


def test_sweep_stale_tmp_reads_the_pid_out_of_a_thread_qualified_name(tmp_path, monkeypatch):
    dest = tmp_path / "passphrase.json"
    dead, live = tmp_path / "passphrase.json.111.7.tmp", tmp_path / "passphrase.json.222.7.tmp"
    for p in (dead, live):
        p.write_text("x")
    monkeypatch.setattr(private, "pid_alive", lambda pid: pid == 222)
    private.sweep_stale_tmp(dest)
    assert not dead.exists() and live.exists()


def test_status_reuses_the_exclusion_state_ensure_home_dirs_just_read(tmp_path, monkeypatch):
    """`status` 此前对同一目录查两遍 `tmutil isexcluded`（`ensure_home_dirs` 一次、自己一次）。"""
    home = tmp_path / "home"
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(private, "_tm_exclusion_checked", False)
    monkeypatch.setattr(private.shutil, "which", lambda name: "/usr/bin/tmutil")
    ran = []
    monkeypatch.setattr(private.subprocess, "run", lambda argv, **kw: ran.append(argv) or (
        SimpleNamespace(returncode=0, stdout=f"[Excluded]  {home}\n")))
    private.ensure_home_dirs()
    assert private.time_machine_state() == f"[Excluded]  {home}"
    assert ran == [["tmutil", "isexcluded", str(home)]]


def test_status_queries_again_when_ensure_home_dirs_had_to_add_the_exclusion(tmp_path, monkeypatch):
    """刚跑过 addexclusion（结果可能没生效）就不复用那次的 `[Included]`：重查真实状态。"""
    home = tmp_path / "home"
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(private, "_tm_exclusion_checked", False)
    monkeypatch.setattr(private.shutil, "which", lambda name: "/usr/bin/tmutil")
    ran = []
    monkeypatch.setattr(private.subprocess, "run", lambda argv, **kw: ran.append(argv) or (
        SimpleNamespace(returncode=0, stdout=f"[Included] {home}\n")))
    private.ensure_home_dirs()
    private.time_machine_state()
    assert [a[1] for a in ran] == ["isexcluded", "addexclusion", "isexcluded"]


def test_db_files_are_0600_even_under_a_symlinked_loose_home(tmp_path, monkeypatch):
    """HOME 是符号链接且目标 0755 时（不 chmod 目标）：index.db / exclusions.db 及其 WAL/SHM
    回收紧到 0600，同机其他用户读不到明文页。"""
    from agent_wechat import exclusions, store
    target = tmp_path / "shared"
    target.mkdir(mode=0o755)
    target.chmod(0o755)
    link = tmp_path / "aw"
    link.symlink_to(target)
    monkeypatch.setattr(private, "HOME_DIR", link)
    monkeypatch.setattr(store, "DB_PATH", link / "index.db")
    monkeypatch.setattr(private, "_tm_exclusion_checked", True)
    with store.open():
        pass
    for p in (store.DB_PATH, exclusions.path_for(store.DB_PATH)):
        assert p.exists() and p.stat().st_mode & 0o777 == 0o600, p


def test_atomic_write_sweeps_a_dead_process_tmp_before_writing(tmp_path, monkeypatch):
    """所有 atomic_write/copy 都先清同目标的死进程残骸（SIGKILL 留下的明文 tmp 不会永久留存）。"""
    dest = tmp_path / "out.txt"
    stale = tmp_path / f"{dest.name}.424242.7.tmp"
    stale.write_text("half-written plaintext")
    monkeypatch.setattr(private, "pid_alive", lambda _pid: False)
    private.atomic_write(dest, b"new", mode=0o600)
    assert dest.read_bytes() == b"new" and not stale.exists()


# ================================================================ 私有产物原语：统一接口直测

def _mode(p: pathlib.Path) -> int:
    return p.stat().st_mode & 0o777


def test_harden_file_family_tightens_family_and_skips_missing(tmp_path):
    base = tmp_path / "index.db"
    family = (base, pathlib.Path(f"{base}-wal"), pathlib.Path(f"{base}-shm"),
              pathlib.Path(f"{base}-journal"))
    for f in family:
        f.write_bytes(b"x")
        f.chmod(0o644)
    private.harden_file_family(base, label="索引库")
    assert [_mode(f) for f in family] == [0o600] * 4
    # 缺失的基库不报错、也不建文件
    private.harden_file_family(tmp_path / "missing.db", label="排除清单")
    assert not (tmp_path / "missing.db").exists()


def test_harden_file_family_rejects_a_symlink_without_following(tmp_path):
    victim = tmp_path / "victim.db"
    victim.write_bytes(b"x")
    victim.chmod(0o644)
    link = tmp_path / "index.db"
    link.symlink_to(victim)
    with pytest.raises(errors.PrivateArtifactRefused, match="符号链接"):
        private.harden_file_family(link, label="索引库")
    assert _mode(victim) == 0o644


def test_harden_file_family_owner_mismatch_raises_private_refused(tmp_path, monkeypatch):
    base = tmp_path / "index.db"
    base.write_bytes(b"x")
    real_uid = os.geteuid()
    monkeypatch.setattr(private.os, "geteuid", lambda: real_uid + 1)
    with pytest.raises(errors.PrivateArtifactRefused, match="不归当前用户"):
        private.harden_file_family(base, label="索引库")


def test_harden_file_family_chmod_failure_raises_private_refused(tmp_path, monkeypatch):
    base = tmp_path / "index.db"
    base.write_bytes(b"x")

    def boom(_path, _mode, *, follow_symlinks):
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(private.os, "chmod", boom)
    with pytest.raises(errors.PrivateArtifactRefused, match="收紧到 0600") as ei:
        private.harden_file_family(base, label="排除清单")
    assert ei.value.hint


def test_harden_file_family_skips_a_wal_that_vanishes_after_the_check(tmp_path, monkeypatch):
    """看完属主、还没改权限时，别的连接关库把 `-wal` 删了：没有东西可暴露，照常往下收紧其余的。"""
    base = tmp_path / "index.db"
    wal, shm = pathlib.Path(f"{base}-wal"), pathlib.Path(f"{base}-shm")
    for f in (base, wal, shm):
        f.write_bytes(b"x")
        f.chmod(0o644)
    real = os.chmod

    def chmod(path, mode, **kw):
        if path == wal:
            wal.unlink()
        real(path, mode, **kw)

    monkeypatch.setattr(private.os, "chmod", chmod)
    private.harden_file_family(base, label="索引库")
    assert not wal.exists() and [_mode(base), _mode(shm)] == [0o600, 0o600]


def test_open_append_private_owner_mismatch_raises_private_refused(tmp_path, monkeypatch):
    p = tmp_path / "lock"
    real_uid = os.geteuid()
    monkeypatch.setattr(private.os, "geteuid", lambda: real_uid + 1)
    with pytest.raises(errors.PrivateArtifactRefused, match="不归当前用户"):
        private.open_append_private(p)
    assert not p.exists() or p.stat().st_size == 0


def test_open_append_private_rejects_symlink_with_private_refused(tmp_path):
    target = tmp_path / "victim"
    target.write_text("keep", encoding="utf-8")
    link = tmp_path / "link.lock"
    link.symlink_to(target)
    with pytest.raises(errors.PrivateArtifactRefused, match="符号链接"):
        private.open_append_private(link)
    assert target.read_text(encoding="utf-8") == "keep"


def test_ensure_tree_security_refusals_raise_private_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(private, "CONTAINER_DATA", tmp_path / "bundle" / "Data")
    out = tmp_path / "out"
    out.mkdir(mode=0o700)
    real_uid = os.geteuid()
    monkeypatch.setattr(private.os, "geteuid", lambda: real_uid + 1)
    with pytest.raises(errors.PrivateArtifactRefused, match="不归当前用户"):
        private.ensure_tree(out)


def test_ensure_tree_symlinked_component_raises_private_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(private, "CONTAINER_DATA", tmp_path / "bundle" / "Data")
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    (root / "link").symlink_to(other)
    with pytest.raises(errors.PrivateArtifactRefused, match="符号链接"):
        private.ensure_tree(root, "link")


def test_ensure_tree_illegal_part_stays_media_output_error(tmp_path, monkeypatch):
    monkeypatch.setattr(private, "CONTAINER_DATA", tmp_path / "bundle" / "Data")
    with pytest.raises(errors.MediaOutputError, match="非法输出路径段"):
        private.ensure_tree(tmp_path / "out", "..")


# ---------- sudo 下的属主闸门：数据目录属于 sudo 发起者时放行 ----------
# 回归：`sudo agent-wechat bootstrap` 以 root 运行，而 ~/.agent-wechat 早已由本人建好（属主 = SUDO_UID）。
# 属主闸门只认 euid（0）时整个引导在落缓存前被拒：「数据目录不归当前用户所有」。

def _as_sudo_root(monkeypatch, sudo_uid: int) -> None:
    monkeypatch.setattr(private.os, "geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_UID", str(sudo_uid))


def test_tighten_home_mode_accepts_sudo_caller_owned_dir(monkeypatch):
    private.HOME_DIR.mkdir(mode=0o700, parents=True)
    _as_sudo_root(monkeypatch, os.getuid())
    private._tighten_home_mode()


def test_tighten_home_mode_still_refuses_other_owner_under_sudo(monkeypatch):
    private.HOME_DIR.mkdir(mode=0o700, parents=True)
    _as_sudo_root(monkeypatch, os.getuid() + 1)
    with pytest.raises(errors.PrivateArtifactRefused, match="不归当前用户"):
        private._tighten_home_mode()


def test_tighten_home_mode_ignores_sudo_uid_when_not_root(monkeypatch):
    """不是 root 时 SUDO_UID 不算数（`sudo -u 别人` 的进程不能借发起者的身份放行）。"""
    private.HOME_DIR.mkdir(mode=0o700, parents=True)
    real_uid = os.geteuid()
    monkeypatch.setattr(private.os, "geteuid", lambda: real_uid + 1)
    monkeypatch.setenv("SUDO_UID", str(real_uid))
    with pytest.raises(errors.PrivateArtifactRefused, match="不归当前用户"):
        private._tighten_home_mode()


def test_open_append_private_accepts_sudo_caller_owned_file(tmp_path, monkeypatch):
    p = tmp_path / "lock"
    p.touch(mode=0o600)
    _as_sudo_root(monkeypatch, os.getuid())
    with private.open_append_private(p):
        pass


def test_open_append_private_still_refuses_other_owner_under_sudo(tmp_path, monkeypatch):
    p = tmp_path / "lock"
    p.touch(mode=0o600)
    _as_sudo_root(monkeypatch, os.getuid() + 1)
    with pytest.raises(errors.PrivateArtifactRefused, match="不归当前用户"):
        private.open_append_private(p)


def test_sweep_stale_tmp_does_not_build_a_path_per_directory_entry(tmp_path, monkeypatch):
    """每次原子写都走这里：目录里几千个文件时，逐个建 `Path` 比写文件本身还贵。"""
    dest = tmp_path / "f.bin"
    dead, other = tmp_path / "f.bin.111.tmp", tmp_path / "g.bin.111.tmp"
    for p in (dead, other):
        p.write_text("x")
    monkeypatch.setattr(private, "pid_alive", lambda pid: False)

    def no_iterdir(self):
        raise AssertionError("不该逐个建 Path")
    monkeypatch.setattr(pathlib.Path, "iterdir", no_iterdir)
    private.sweep_stale_tmp(dest)
    assert not dead.exists() and other.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root 无视权限位")
def test_one_unsearchable_account_dir_does_not_take_the_others_down(tmp_path, monkeypatch):
    """一个进不去的旧账号目录：它自己列进「未识别」（只给形状），健康账号照常可用。"""
    root = tmp_path / "xwechat_files"
    old = "wxid_testcontact02_cd34"
    for name in (ACC, old):
        (root / name / "db_storage").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    assert private.account_dirs() == [ACC, old]                 # 正对照
    assert private.unrecognized_dirs() == []
    (root / old).chmod(0o000)
    try:
        assert private.account_dirs() == [ACC]
        assert private.unrecognized_dirs() == ["aaaa_aaaaaaaaaaa00_aa00"]
        assert account.resolve_account(ACC) == ACC
    finally:
        (root / old).chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root 无视权限位")
def test_a_listable_but_unsearchable_data_root_is_still_unavailable(tmp_path, monkeypatch):
    """根目录读得出清单却进不去（缺 x 权限）同样是读不了，不能答成「没有账号」。"""
    root = tmp_path / "xwechat_files"
    (root / ACC / "db_storage").mkdir(parents=True)
    monkeypatch.setattr(private, "XWECHAT_FILES", root)
    root.chmod(0o600)
    try:
        for probe in (private.account_dirs, private.unrecognized_dirs):
            with pytest.raises(errors.HomeUnavailable):
                probe()
    finally:
        root.chmod(0o700)
