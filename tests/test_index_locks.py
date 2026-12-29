"""收紧文件权限不许丢掉 SQLite 的锁。

POSIX 记录锁按进程计：本进程关掉任何一个指向库文件的描述符，SQLite 在这个文件上的锁就全没了（SQLite 自己的连接
会为此推迟关闭，别人打开的不会）。别的进程从此看不见这条活连接：关库时把正在用的 `-wal` 当成没人用删掉，或者
同时拿到写锁——已提交的数据静默丢失，或者索引页损坏。

锁在不在，只有别的进程看得见，所以前两组判据从子进程问；最后一条把日常流程走一遍，看有没有谁绕过 SQLite
去打开库文件。
"""
from __future__ import annotations

import pathlib
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent_wechat import cli, exclusions, export, purge, retention, store, usecases, vector
from test_e2e_synthetic_flow import A, B, FRIEND, world  # noqa: F401 —— world 是夹具

_OTHER_PROCESS = """
import sqlite3, sys
con = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)
try:
    for sql in sys.argv[2:]:
        rows = con.execute(sql).fetchall()
    print(rows)
except sqlite3.OperationalError as exc:
    print(exc)
finally:
    con.close()
"""


def _elsewhere(db, *sql: str) -> str:
    """另一个进程打开 `db`、依次执行、关掉；返回最后一条的结果或报错。"""
    return subprocess.run([sys.executable, "-c", _OTHER_PROCESS, str(db), *sql],
                          capture_output=True, text=True, check=True).stdout.strip()


def _open_and_close(how: str) -> None:
    """本进程再开一次、再关掉：常驻 MCP server 里导出线程写着库，别的工具调用就是这样来的。"""
    if how == "standalone":
        with exclusions.standalone(store.DB_PATH):
            pass
    else:
        {"store": store.connect, "vector": vector.connect}[how]().close()


@pytest.mark.parametrize("again", [None, "store", "vector", "standalone"])
@pytest.mark.parametrize("schema", ["main", "exclusions"])
def test_commits_survive_another_process_opening_and_closing(schema, again):
    """后来的进程关库时，若看不见这条活连接，会把 `-wal` 删掉：此后提交的都写进一个没有名字的文件。"""
    db = store.DB_PATH if schema == "main" else exclusions.path_for(store.DB_PATH)
    with store.open() as con:
        con.execute(f"CREATE TABLE {schema}.probe (x)")
        con.commit()
        if again:
            _open_and_close(again)
        assert _elsewhere(db, "SELECT count(*) FROM probe") == "[(0,)]"
        con.execute(f"INSERT INTO {schema}.probe VALUES (1)")
        con.commit()
        assert _elsewhere(db, "SELECT count(*) FROM probe") == "[(1,)]"


@pytest.mark.parametrize("again", ["store", "vector", "standalone"])
@pytest.mark.parametrize("schema", ["main", "exclusions"])
def test_another_connection_here_does_not_give_away_the_write_lock(schema, again):
    """写事务开着时本进程又开、关一条连接：别的进程仍拿不到写锁（两边都以为自己独占就会写坏索引页）。"""
    db = store.DB_PATH if schema == "main" else exclusions.path_for(store.DB_PATH)
    _open_and_close(again)                   # 头一次打开要建表、本来就要写锁；下面看的是平时的那种打开
    with store.open() as con:
        con.execute(f"CREATE TABLE {schema}.probe (x)")
        con.commit()
        con.execute("BEGIN")
        con.execute(f"INSERT INTO {schema}.probe VALUES (1)")
        assert _elsewhere(db, "BEGIN IMMEDIATE") == "database is locked"     # 对照：没有别的连接时挡得住
        _open_and_close(again)
        assert _elsewhere(db, "BEGIN IMMEDIATE") == "database is locked"
        con.rollback()
        assert _elsewhere(db, "BEGIN IMMEDIATE") == "[]"                     # 放开之后拿得到：子进程的判据是真的


_raw_opens: list[str] | None = None        # None = 没在看


def _audit(event: str, args: tuple) -> None:
    """`open` / `os.open` / `shutil.copy` 都触发这个事件，`sqlite3.connect` 触发的是另一个。"""
    if _raw_opens is not None and event == "open" and isinstance(args[0], str | pathlib.Path):
        name = pathlib.Path(args[0]).name
        if name.startswith(("index.db", "exclusions.db")):
            _raw_opens.append(name)


sys.addaudithook(_audit)                    # 审计钩子装上就卸不掉，不看的时候立即返回


def test_no_step_of_the_daily_flow_opens_the_database_files_directly(world, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr(purge, "_run",
                        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr=""))
    monkeypatch.setattr(sys.modules[__name__], "_raw_opens", [])
    assert export.run_export(A).rows and export.run_export(B).rows
    assert usecases.search_messages("预算", contact=FRIEND, account=A)["hits"]
    vector.connect().close()
    for argv in (["status"], ["doctor"], ["chat", "export", "--chat", FRIEND, "--account", A]):
        with pytest.raises(SystemExit) as done:
            cli.main(argv)
        assert done.value.code == 0, argv
    backup = world.tmp / "backup.json"
    retention.export_manual(backup)
    retention.import_manual(backup)
    plan = purge.plan_chat(usecases.purge_chat_targets(FRIEND, account=A))
    assert purge.execute_chat(plan)[0].deleted["messages"] and purge.verify_chat(plan).tombstone_ok
    purge.execute(purge.plan(frozenset({"index"})))
    assert not store.DB_PATH.exists() and capsys.readouterr().out
    assert _raw_opens == []
    exclusions.path_for(store.DB_PATH).open("rb").close()
    assert _raw_opens == ["exclusions.db"]                       # 对照：真有人打开时看得见
