"""`cli.build_parser()` 与 `main()` 的分工：声明一份、解析分发一份。

参数默认值快照在 `test_cli_doc.py`；这里只钉「main 用的就是 build_parser 返回的那份」
以及 purge 参数组合闸挪出 main 之后仍在解析之后、分发之前生效。
"""
import pytest

from agent_wechat import cli


def test_main_parses_with_build_parser(monkeypatch):
    seen = []
    real = cli.build_parser

    def spy():
        parser = real()
        seen.append(parser)
        return parser

    monkeypatch.setattr(cli, "build_parser", spy)
    with pytest.raises(SystemExit) as exc:
        cli.main(["purge"])               # 没给范围：闸在 dispatch 之前，退 2
    assert exc.value.code == 2
    assert len(seen) == 1


def test_build_parser_is_pure_declaration():
    """多次构建互不影响，且不触发分发（只返回 parser）。"""
    a, b = cli.build_parser(), cli.build_parser()
    assert a is not b
    ns = a.parse_args(["purge", "--index"])
    assert ns.fn is cli.cmd_purge and ns.index is True


@pytest.mark.parametrize("argv", [
    ["purge", "--excluded", "--yes"],
    ["purge", "--undo", "--index"],
    ["purge", "--chat", "x", "--index"],
    ["purge", "--all", "--index"],
    ["purge", "--account", "a", "--index"],
    ["purge", "--all-accounts", "--index"],
])
def test_purge_scope_conflicts_exit_2(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2
