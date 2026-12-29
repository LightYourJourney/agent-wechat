"""02-B：「未提供 / None / 空串 / 全空白 / 空列表」必须分得清，错误参数不得扩大操作范围。

约定（集中在 `usecases._core.norm_text / split_csv / validate_months`）：
- `None`（或省略）= 没给，走该参数的默认；
- 空串、全空白、全是逗号的 CSV、空列表 = **错误**（`SearchInputError`），不当成「没给」——
  否则 `contact=""` 的导出会变成全部会话，`account=""` 的向量重建会变成全部账号；
- 「显式全部」只有各入口文档化的那几种写法（如 `purge --all`、`derived ingest --all`）。
"""
import pytest

from agent_wechat import account, cli, errors, private, reader, store, tasks, usecases, vector

BLANKS = ["", "   ", "\t\n"]


# ---------- 归一化函数本身 ----------

def test_norm_text_distinguishes_missing_from_blank():
    assert usecases.norm_text("contact", None) is None
    assert usecases.norm_text("contact", " 张三 ") == "张三"
    for blank in BLANKS:
        with pytest.raises(errors.SearchInputError) as ei:
            usecases.norm_text("contact", blank)
        assert "contact" in str(ei.value) and ei.value.hint


def test_split_csv_rules():
    assert usecases.split_csv("months", None) is None
    assert usecases.split_csv("months", "2026-01, 2026-02") == ["2026-01", "2026-02"]
    assert usecases.split_csv("kinds", "image,voice,") == ["image", "voice"]     # 多余的逗号照旧容忍
    for bad in ["", "  ", ",", " , ,"]:
        with pytest.raises(errors.SearchInputError):
            usecases.split_csv("months", bad)


def test_to_accounts_blank_is_error_not_all_accounts():
    assert usecases.to_accounts(None) is None
    assert usecases.to_accounts("A") == ["A"]
    for blank in BLANKS:
        with pytest.raises(errors.SearchInputError):
            usecases.to_accounts(blank)


def test_empty_months_list_is_error_not_unlimited():
    usecases.validate_months(None)
    usecases.validate_months(["2026-01"])
    with pytest.raises(errors.SearchInputError):
        usecases.validate_months([])


@pytest.mark.parametrize("blank", BLANKS)
def test_chat_context_blank_account_is_error_not_current(monkeypatch, blank):
    """`account=""` 此前经 `resolve_account` 的 `if account:` 悄悄变成「当前登录账号」。"""
    monkeypatch.setattr(account, "resolve_account", lambda a: "acct")
    with pytest.raises(errors.SearchInputError):
        usecases.ChatContext(blank)
    assert usecases.ChatContext(None).account == "acct"


def test_resolve_account_itself_rejects_blank():
    for blank in BLANKS:
        with pytest.raises(errors.AccountNotFound):
            account.resolve_account(blank)


# ---------- 用例层：错误参数不得走到写入 / 导出 / 重建 / 销毁 ----------

@pytest.fixture()
def guarded(monkeypatch, tmp_path):
    """任何会真的做事的出口都让它炸：错误参数应在它们之前被拦下。"""
    monkeypatch.setattr(account, "resolve_account", lambda a: "acct")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(private, "HOME_DIR", tmp_path / "home")

    def boom(name):
        def _f(*a, **k):
            raise AssertionError(f"错误参数不该走到 {name}")
        return _f

    class _Reader:
        def __init__(self, acct):
            pass

        def resolve_one(self, contact, *, prefer_exact=True):
            raise AssertionError(f"空 contact 不该走到解析：{contact!r}")
    monkeypatch.setattr(reader, "MessageReader", _Reader)
    monkeypatch.setattr(tasks, "start", boom("tasks.start"))
    monkeypatch.setattr(vector, "build_index", boom("vector.build_index"))
    monkeypatch.setattr(usecases.export, "run_export", boom("export.run_export"))
    return tmp_path


@pytest.mark.parametrize("blank", BLANKS)
def test_export_plan_blank_contact_is_error_not_all_chats(guarded, blank):
    """修前：`export_plan(contact="")` 得到 chat_id=None，导出扩大到全部会话。"""
    with pytest.raises(errors.SearchInputError):
        usecases.export_plan(contact=blank, full=True, account="A")


@pytest.mark.parametrize("blank", BLANKS)
def test_export_history_blank_contact_registers_no_task(guarded, blank):
    with pytest.raises(errors.SearchInputError):
        usecases.export_history(contact=blank, account="A")


def test_export_plan_none_contact_is_the_explicit_all_chats_form(guarded):
    plan = usecases.export_plan(contact=None, full=False, account="A")
    assert plan.chat_id is None and plan.account == "acct"


@pytest.mark.parametrize("blank", BLANKS)
def test_blank_account_never_becomes_all_accounts(guarded, blank):
    store.DB_PATH.touch()
    with pytest.raises(errors.SearchInputError):
        usecases.build_vector_index(blank, rebuild=True)
    with pytest.raises(errors.SearchInputError):
        usecases.build_vectors_now(blank, True, progress=lambda n: None)
    with pytest.raises(errors.SearchInputError):
        usecases.export_history(account=blank)


@pytest.mark.parametrize("blank", BLANKS)
def test_blank_contact_in_other_scoped_usecases(guarded, blank):
    with store.open():          # 索引得在：「索引不在」是第一个报出来的错
        pass
    for call in (
        lambda: usecases.search_history("词", contact=blank),
        lambda: usecases.search_messages("词", contact=blank),
        lambda: usecases.semantic_search("词", contact=blank),
        lambda: usecases.moments_export(blank),
        lambda: usecases.purge_chat_targets(blank),
        lambda: usecases.recent_messages(blank),
        lambda: usecases.media_export(blank, kinds=["image"]),
        lambda: usecases.chat_export(blank),
        lambda: usecases.message_media(blank),
        lambda: usecases.message_parts(blank, keys=["k"]),
    ):
        with pytest.raises(errors.SearchInputError):
            call()


def test_moments_export_blank_contact_creates_nothing(guarded):
    with pytest.raises(errors.SearchInputError):
        usecases.moments_export("  ")
    assert not (guarded / "home" / "moments").exists()     # 没有建出导出树


@pytest.mark.parametrize("call", [
    lambda: usecases.media_rebuild_refs(account="  "),
    lambda: usecases.msgextra_rebuild(account=""),
    lambda: usecases.appmsg_rebuild_parts(account=" "),
])
def test_rebuilds_reject_blank_account(guarded, call):
    with pytest.raises(errors.SearchInputError):
        call()


def test_empty_list_months_kinds_are_errors(guarded):
    store.DB_PATH.touch()
    with pytest.raises(errors.SearchInputError):
        usecases.media_export("c", kinds=["image"], months=[])
    with pytest.raises(errors.SearchInputError):
        usecases.media_export("c", kinds=[])
    with pytest.raises(errors.SearchInputError):
        usecases.chat_export("c", months=[])
    with pytest.raises(errors.SearchInputError):
        usecases.moments_export("c", months=[])
    with pytest.raises(errors.SearchInputError):
        usecases.message_media("c", months=[])


def test_time_bounds_zero_is_a_value_not_missing(monkeypatch):
    """before_ts=0 是「0 之前」（空），不是「没给」：不得被 `or None` 之类吞成不限。"""
    seen = {}

    class _R:
        def __init__(self, acct):
            self._drift = []

        def resolve_one(self, contact, *, prefer_exact=True):
            return "wxid_t", []

        def recent(self, chat_id, limit=50, before_ts=None):
            seen["before_ts"] = before_ts
            return []

        def display_name(self, chat_id):
            return chat_id
    monkeypatch.setattr(account, "resolve_account", lambda a: "acct")
    monkeypatch.setattr(reader, "MessageReader", _R)
    usecases.recent_messages("张三", before_ts=0)
    assert seen["before_ts"] == 0


# ---------- CLI：参数解析 ----------

def _main(*argv):
    with pytest.raises(SystemExit) as ei:
        cli.main(list(argv))
    return ei.value.code


@pytest.mark.parametrize("blank", ["", "  "])
def test_cli_blank_contact_and_account_are_rejected(guarded, capsys, blank):
    for argv in (["export", "--contact", blank],
                 ["export", "--account", blank],
                 ["vector-build", "--account", blank],
                 ["search", "词", "--contact", blank]):
        assert _main(*argv) != 0, argv
    assert "不能为空" in capsys.readouterr().err


def test_cli_csv_flags_blank_is_error(guarded, capsys):
    store.DB_PATH.touch()
    for argv in (["media", "export", "--chat", "c", "--months", ""],
                 ["media", "export", "--chat", "c", "--kinds", ","],
                 ["media", "locate", "--chat", "c", "--keys", " "],
                 ["media", "locate", "--chat", "c", "--months", ","],
                 ["chat", "export", "--chat", "c", "--months", ""],
                 ["chat", "export", "--chat", "c", "--format", ""],
                 ["moments", "export", "--months", ""]):
        assert _main(*argv) not in (0, None), argv


def test_cli_purge_blank_chat_never_widens_to_named_scope_or_all(monkeypatch, capsys):
    """修前：`purge --chat "" --media --yes` 里 `--chat` 因为是空串被当成没给，
    变成「清空整棵 media/」；`--chat "" --all --yes` 变成整个数据目录。"""
    from agent_wechat import purge

    def boom(*a, **k):
        raise AssertionError("空 --chat 不该走到销毁")
    for name in ("plan", "execute", "plan_chat", "execute_chat"):
        monkeypatch.setattr(purge, name, boom, raising=False)
    for tail in (["--media"], ["--all"], ["--index"], []):
        code = _main("purge", "--chat", "", *tail, "--yes")
        assert code == 2, tail
    assert "--chat" in capsys.readouterr().err


def test_cli_derived_blank_kinds_and_chat(guarded):
    for argv in (["derived", "ingest", "--account", "a", "--chat", "c", "--kinds", ""],
                 ["derived", "list", "--account", "a", "--chat", " "],
                 ["derived", "search", "词", "--account", "a", "--chat", ""]):
        assert _main(*argv) not in (0, None), argv


# ---------- WebUI：空的范围参数不当成「不限」 ----------

from test_webui import ACCT as WEB_ACCT  # noqa: E402
from test_webui import _req, srv  # noqa: E402,F401


@pytest.mark.parametrize("path", [
    "/api/search?q=第&chat=",
    "/api/search?q=第&chat=%20%20",
    "/api/search?q=第&after=",
    "/api/search?q=第&before=%20",
    "/api/derived?chat=",
    "/api/derived?chat=%20",
    "/api/timeline?chat=wxid_friend01&msg_key=",
    "/api/timeline?chat=wxid_friend01&ts=",
])
def test_webui_blank_scope_params_are_400_not_unlimited(srv, path):
    """修前：`parse_qs` 丢掉空值、`or None` 再吞一次，`chat=` 的检索变成跨会话检索。"""
    res, raw = _req(srv, f"{path}&account={WEB_ACCT}")
    assert res.status == 400, raw


def test_webui_missing_scope_params_still_work(srv):
    res, _ = _req(srv, f"/api/search?q=第&account={WEB_ACCT}")
    assert res.status == 200
