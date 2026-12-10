"""前台导出（CLI export）经包查名调降级收集：在包上替换 `usecases.collect_degradations`
必须对 `export_now` 生效（`_core.pkg_call` 的约定），否则 CLI 路径与其它用例不一致。"""
from agent_wechat import export, usecases


def test_export_now_uses_the_package_level_collect_degradations(monkeypatch):
    marker = usecases.Degradation(capability="x", db="d", table="t", missing_columns=(), effect="y")

    def fake_run_export(account, *, chat_id, full, progress, on_reader, on_skipped):
        on_reader(object())
        return 0

    monkeypatch.setattr(export, "run_export", fake_run_export)
    monkeypatch.setattr(usecases, "collect_degradations", lambda r: [marker])
    plan = usecases.ExportPlan(account="acct", chat_id=None, full=False)
    res = usecases.export_now(plan, progress=lambda n: None, on_skipped=lambda n: None)
    assert res.degraded == (marker,)
