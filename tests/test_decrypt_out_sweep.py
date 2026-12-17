"""`decrypt --out`：atomic_copy 的临时文件是整库明文，进程被强杀后残留无人清。下一次写同一个
`--out` 前先收掉死进程留下的 `<out>.<pid>.<tid>.tmp`（活进程的不碰）。全部用合成数据。"""
import pytest

from agent_wechat import account, cli, decrypt, keys, private


def test_decrypt_out_sweeps_stale_plaintext_tmp_of_dead_pids(tmp_path, monkeypatch):
    db = tmp_path / "message" / "message_0.db"
    db.parent.mkdir(parents=True)
    db.write_bytes(b"x")
    plain = tmp_path / "plain.db"
    plain.write_bytes(b"SECRET")
    monkeypatch.setattr(account, "resolve_account", lambda a: "wxid_testacct01_ab12")
    monkeypatch.setattr(private, "db_storage", lambda acc: db.parent)
    monkeypatch.setattr(keys, "get_passphrase", lambda acc: b"p" * 32)

    class _Ctx:
        def __enter__(self):
            return plain

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(decrypt, "decrypted", lambda d, pp: _Ctx())
    target = tmp_path / "out" / "m0.db"
    target.parent.mkdir()
    dead = target.with_name("m0.db.111.7.tmp")         # 上次被强杀时留下的整库明文
    live = target.with_name("m0.db.222.7.tmp")         # 另一个还活着的进程正在写
    for p in (dead, live):
        p.write_bytes(b"OLD-PLAINTEXT")
    monkeypatch.setattr(private, "pid_alive", lambda pid: pid == 222)
    with pytest.raises(SystemExit) as ei:
        cli.main(["decrypt", "message_0.db", "--out", str(target)])
    assert ei.value.code == 0
    assert target.read_bytes() == b"SECRET"
    assert not dead.exists() and live.exists()
