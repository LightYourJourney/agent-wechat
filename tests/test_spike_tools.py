"""spike/ 脚本里纯函数/辅助逻辑的合成数据测试（纳入默认门禁）。

不触碰真实微信目录与 ~/.agent-wechat：需要真实数据或原生扩展的函数不在这里调用；只测
快照复制、HMAC/KDF 辅助、统计解析、临时目录清理、WAL 头读取等可确定性验证的部分。
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SPIKE = ROOT / "spike"


def _load(rel: str, name: str):
    path = SPIKE / rel
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, mod)
    spec.loader.exec_module(mod)
    return mod


def test_probe_keyinfo_snapshot_copies_whole_triple(tmp_path):
    mod = _load("probe_keyinfo.py", "spike_probe_keyinfo")
    src = tmp_path / "message_0.db"
    src.write_bytes(b"db")
    pathlib.Path(str(src) + "-wal").write_bytes(b"wal")
    pathlib.Path(str(src) + "-shm").write_bytes(b"shm")
    td = tmp_path / "snap"
    td.mkdir()
    dst = mod.snapshot(src, td)
    assert dst == td / "message_0.db"
    assert dst.read_bytes() == b"db"
    assert pathlib.Path(str(dst) + "-wal").read_bytes() == b"wal"
    assert pathlib.Path(str(dst) + "-shm").read_bytes() == b"shm"


def test_probe_keyinfo_crypto_helpers_are_deterministic_and_reject_garbage():
    mod = _load("probe_keyinfo.py", "spike_probe_keyinfo")
    blob = bytes(range(128))
    slices = mod.window_slices(blob, 32)
    assert len(slices) == len(blob) - 32 + 1
    assert slices[0] == blob[:32] and slices[-1] == blob[-32:]
    assert mod.window_slices(b"short", 32) == []
    mk1 = mod.mac_key_for(b"k" * 32, b"s" * 16)
    mk2 = mod.mac_key_for(b"k" * 32, b"s" * 16)
    assert mk1 == mk2 and len(mk1) == mod.KEY_SZ
    garbage = b"\x11" * mod.PAGE_SZ
    assert mod.check_raw_key(b"x" * 32, garbage, garbage[:mod.SALT_SZ],
                             bytes(b ^ 0x3A for b in garbage[:mod.SALT_SZ])) is False
    assert mod.check_passphrase(b"not-the-key", garbage, garbage[:mod.SALT_SZ],
                                bytes(b ^ 0x3A for b in garbage[:mod.SALT_SZ])) is False


def test_acceptance_helpers_parse_time_and_tempdir_cleanup(tmp_path):
    mod = _load("phase03/acceptance.py", "spike_acceptance")
    parsed = mod._time_l("        1.25 real         0.50 user         0.25 sys\n"
                         "             123456  maximum resident set size\n")
    assert parsed == {"real": 1.25, "user": 0.5, "sys": 0.25, "rss_mb": 0.1} or (
        parsed["real"], parsed["user"], parsed["sys"]) == (1.25, 0.5, 0.25)
    assert mod._time_l("no metrics") == {}
    assert mod.med([1, 3, 2, 10]) == 2.5
    work = mod.make_work_dir()
    try:
        assert work.is_dir()
        assert (work.stat().st_mode & 0o777) == 0o700
        (work / "f").write_text("x")
        mod.WORK = work
        assert mod._work() == work
    finally:
        mod.cleanup_work_dir(work)
        mod.WORK = None
    assert not work.exists()
    mod.cleanup_work_dir(None)          # 安全空操作


def test_probe_snapshot_race_stat_reads_wal_header(tmp_path):
    mod = _load("probe_snapshot_race.py", "spike_snapshot_race")
    db = tmp_path / "message_0.db"
    db.write_bytes(b"x" * 10)
    wal = pathlib.Path(str(db) + "-wal")
    header = bytearray(32)
    header[16:24] = b"12345678"
    wal.write_bytes(bytes(header))
    st = mod._stat(db)
    assert st[0] == (10, db.stat().st_mtime_ns)
    assert st[1] == (32, wal.stat().st_mtime_ns)
    assert st[2] == b"12345678"
    missing = mod._stat(tmp_path / "nope.db")
    assert missing[0] is None and missing[1] is None and missing[2] is None


def test_phase03_probe_freezes_storage_and_reports_rss(monkeypatch):
    mod = _load("phase03/probe.py", "spike_probe")
    from agent_wechat import private
    real = private.db_storage
    frozen = "/tmp/synthetic-frozen-source"
    monkeypatch.setenv("AW_FROZEN", frozen)
    try:
        mod._freeze()
        assert private.db_storage("acct") == pathlib.Path(frozen)
    finally:
        private.db_storage = real
    assert mod._rss_mb() > 0
