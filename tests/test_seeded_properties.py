"""固定种子的随机属性 / 差分测试（Phase 08，不引入新依赖）。

`test_properties.py` 用 hypothesis 钉**纯函数**的全定义性；这里补两类它够不着的、要走真实
索引链路的性质，用 `random.Random(种子)` 做有限次循环——种子写死、失败可逐字复现，
**不依赖机器性能、不用墙钟、不开端口**：

- **增量 ≡ 全量（差分）**：同一份微信源数据，「分几次增量导出」与「一次从零导出」必须得到
  逐键相同的索引（键、正文、时间、发送方）。随机分批点、随机的同秒簇、随机的撤回 / 系统类型。
- **人工数据往返**：随机生成的事实主张（各状态、备注、证据）与人工校正过的 OCR 文本，
  `manual export` → 销毁索引 → 重导消息 → `manual import` 之后，备份摘要逐字节相同；
  再导一次仍相同（幂等）。
- **msg_key 往返**：`row_key` → `split_key` → `legacy_key` / `short_key` 对随机分量互逆。
"""
from __future__ import annotations

import random

import pytest

from agent_wechat import derived, export, messages, retention, store
from test_msg_key_v10 import ACCT, wx   # noqa: F401  (夹具)
from test_reader_export_pipeline import FRIEND, T0

SEEDS = (11, 23, 37, 59, 71)

_TYPES = (1, 1, 1, 1, 10000, 10002)             # 文本为主，掺系统 / 撤回
_WORDS = ("预算", "会议", "发票", "周五", "合同", "报价", "你好", "收到", "明天")


def _random_history(rng: random.Random, n: int) -> list[tuple[int, int, str]]:
    """n 条 (local_id, create_time, 正文)：local_id 递增，时间非降且常有同秒簇。"""
    rows, ts = [], T0
    for lid in range(1, n + 1):
        ts += rng.choice((0, 0, 1, 1, 2, 60))
        rows.append((lid, ts, "".join(rng.choice(_WORDS) for _ in range(rng.randint(1, 3)))
                     + f"#{lid}"))
    return rows


def _index_snapshot() -> list[tuple]:
    with store.open() as con:
        return [tuple(r) for r in con.execute(
            "SELECT msg_key, ts, content, msg_type, is_self FROM messages ORDER BY msg_key")]


@pytest.mark.parametrize("seed", SEEDS)
def test_incremental_export_equals_a_from_scratch_export(wx, tmp_path, monkeypatch, seed):  # noqa: F811
    rng = random.Random(seed)
    history = _random_history(rng, rng.randint(12, 30))
    cuts = sorted(rng.sample(range(1, len(history)), k=rng.randint(1, 3))) + [len(history)]

    incremental_db = tmp_path / "incremental.db"
    scratch_db = tmp_path / "scratch.db"

    monkeypatch.setattr(store, "DB_PATH", incremental_db)
    total_new = 0
    for cut in cuts:                                  # 微信里陆续来消息，每来一批导一次
        wx(history[:cut])
        total_new += export.run_export(ACCT).rows
    incremental = _index_snapshot()

    monkeypatch.setattr(store, "DB_PATH", scratch_db)  # 同一份最终源数据，一次导出
    assert export.run_export(ACCT).rows == len(history)
    scratch = _index_snapshot()

    assert total_new == len(history), f"seed={seed}: 增量各轮合计应恰好等于总条数（无重复、无遗漏）"
    assert incremental == scratch, f"seed={seed} cuts={cuts}"
    assert len(scratch) == len(history) > 0


@pytest.mark.parametrize("seed", SEEDS)
def test_manual_backup_round_trips_through_a_destroyed_index(wx, tmp_path, monkeypatch, seed):  # noqa: F811
    rng = random.Random(seed)
    history = _random_history(rng, 10)
    wx(history)
    export.run_export(ACCT)
    with store.open() as con:
        msg_keys = [r[0] for r in con.execute(
            "SELECT msg_key FROM messages ORDER BY local_id")]

    made = []
    for i in range(rng.randint(2, 6)):                # 随机事实主张：各状态、各备注、1-3 条证据
        claim = derived.add_claim(ACCT, f"主张{i}-{rng.choice(_WORDS)}",
                                  evidence=rng.sample(msg_keys, k=rng.randint(1, 3)),
                                  chat_id=FRIEND, note=rng.choice((None, "备注", "核对过")))
        status = rng.choice(("candidate", "confirmed", "retracted"))
        if status != "candidate":
            derived.set_claim_status(claim["claim_id"], status)
        made.append((claim["claim_id"], status))
    with store.open() as con:                         # 人工校正过的 OCR 文本（引擎不在场，直接落一行）
        for k in rng.sample(msg_keys, k=rng.randint(1, 3)):
            con.execute(
                "INSERT INTO derived_text(derivation_id, msg_key, account, chat_id, kind, text,"
                " engine, status, created_at, edited_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (f"{k}|ocr", k, ACCT, FRIEND, "ocr", f"校正后{rng.choice(_WORDS)}", "fake",
                 "edited", T0, T0 + 1))
        con.commit()

    first = retention.export_manual(tmp_path / "b1.json")
    assert first.counts["fact_claim"] == len(made) and first.counts["derived_text"] >= 1

    for suffix in ("", "-wal", "-shm"):               # 销毁索引（人工记录随之消失）
        (store.DB_PATH.parent / (store.DB_PATH.name + suffix)).unlink(missing_ok=True)
    assert export.run_export(ACCT).rows == len(history)
    assert retention.export_manual(tmp_path / "empty.json").counts["fact_claim"] == 0

    retention.import_manual(tmp_path / "b1.json")
    second = retention.export_manual(tmp_path / "b2.json")
    assert second.sha256 == first.sha256, f"seed={seed}: 往返后人工数据摘要必须逐字节相同"
    assert second.counts == first.counts
    retention.import_manual(tmp_path / "b1.json")     # 再导一次：幂等
    assert retention.export_manual(tmp_path / "b3.json").sha256 == first.sha256


@pytest.mark.parametrize("seed", SEEDS)
def test_msg_key_round_trips_for_random_components(seed):
    rng = random.Random(seed)
    for _ in range(200):
        acct = f"wxid_{rng.randrange(10**6):06d}_{rng.randrange(16**4):04x}"
        cm = f"{rng.getrandbits(128):032x}"
        shard = f"message_{rng.randrange(8)}.db"
        lid, ts = rng.randrange(1, 10**7), rng.choice((0, rng.randrange(1, 2 * 10**9)))
        key = messages.row_key(acct, cm, shard, lid, ts)
        parts = messages.split_key(key)
        assert parts is not None
        assert (parts.account, parts.chat_md5, parts.shard, parts.local_id) == (acct, cm, shard, lid)
        assert parts.create_time == ts
        assert messages.legacy_key(key) == "|".join(key.split("|")[:4])
        assert key.startswith(messages.msg_key_prefix(acct, cm))
        short = messages.short_key(key)
        if ts:                                        # create_time 为 0 的键也可短化，但那是退化形态
            assert messages.split_short_key(short) == (cm[:messages.SHORT_KEY_PREFIX_LEN], lid, ts)
        assert messages.legacy_key(messages.legacy_key(key)) == messages.legacy_key(key)


class _Crash(BaseException):
    """进程被杀的替身：BaseException，不会被任何 `except Exception` 吞掉。"""


@pytest.mark.parametrize("seed", SEEDS)
def test_an_export_killed_between_batches_resumes_to_the_same_index(wx, tmp_path, monkeypatch, seed):  # noqa: F811
    """长任务中断恢复：把 BATCH 压到 3 条，在随机的第 N 次批量写入处「杀掉进程」；
    重跑（不带 `--full`）必须补齐剩下的，最终索引与一次不中断的导出逐行相同，且不重复入库。"""
    rng = random.Random(seed)
    history = _random_history(rng, rng.randint(10, 24))
    wx(history)
    monkeypatch.setattr(store, "BATCH", 3)

    clean_db, crashed_db = tmp_path / "clean.db", tmp_path / "crashed.db"
    monkeypatch.setattr(store, "DB_PATH", clean_db)
    assert export.run_export(ACCT).rows == len(history)
    clean = _index_snapshot()

    monkeypatch.setattr(store, "DB_PATH", crashed_db)
    real = store.upsert_batch_counted
    die_at, calls = rng.randint(2, 3), []

    def crash_on_nth(con, rows):
        calls.append(len(rows))
        if len(calls) == die_at:
            raise _Crash
        return real(con, rows)

    monkeypatch.setattr(store, "upsert_batch_counted", crash_on_nth)
    with pytest.raises(_Crash):
        export.run_export(ACCT)
    monkeypatch.setattr(store, "upsert_batch_counted", real)
    survived = len(_index_snapshot())
    assert 0 < survived < len(history), "崩溃点必须落在中途，否则本用例没有测到恢复"

    assert export.run_export(ACCT).rows == len(history) - survived, f"seed={seed}: 续跑只补缺的行"
    assert _index_snapshot() == clean
    assert export.run_export(ACCT).rows == 0, "续跑完成后再跑是空增量"
