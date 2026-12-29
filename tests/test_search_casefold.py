"""第十轮收尾：≥3 字的 LIKE 兜底与 FTS5 trigram 同一套大小写折叠。

trigram（case_sensitive 0）按码位做 Unicode 简单折叠（Ä→ä、Σ / ς→σ、Ａ→ａ、ẞ→ß，ß 不展开成 ss、
İ 不动）；SQLite 的 LIKE 只折叠 ASCII。FTS 不可用时（索引结构不完整、首次导出批量灌库中）
≥3 字查询退回逐行扫描，此前用 LIKE，同一个词在两条路上命中不同。1–2 字（短词索引 + LIKE）
按用户决定保持只折叠 ASCII。

答案一律拿真 FTS 当场算（不手写期望表），再要求兜底路逐条一致。合成索引库；不碰真实数据目录。
"""
from __future__ import annotations

import contextlib

import pytest

from agent_wechat import derived, private, search, store

from helpers import mk_row
from test_derived import ACCT as D_ACCT
from test_derived import CHAT as D_CHAT
from test_derived import FakeAsr, FakeOcr, _env

ACCT = "acct_fold"

# (正文, 查询)：每对都是 FTS 与 ASCII-only LIKE 答案可能不同的地方，含 FTS「不折叠」的反例
PAIRS = [
    ("grüne ÄBC-Liste", "äbc"),          # 拉丁扩展：Ä → ä
    ("Ein äbc am Anfang", "ÄBC"),
    ("ΣΟΦΙΑ und mehr", "σοφ"),           # 希腊：Σ → σ
    ("ein λόγος hier", "ΓΟΣ"),           # 词尾 ς 也折叠成 σ（Python 的 lower 不这么做）
    ("全角ＡＢＣＤ字母", "ａｂｃ"),       # 全角拉丁：Ａ → ａ
    ("Straße 12", "STRAẞE"),             # 大写 ẞ → ß
    ("STRASSE 12", "straße"),            # ß 不展开成 ss：FTS 不命中
    ("İstanbul trip", "istanbul"),       # İ 不折叠：FTS 不命中
]


@pytest.fixture
def idx(tmp_path, monkeypatch):
    home = tmp_path / "aw-home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(private, "HOME_DIR", home)
    monkeypatch.setattr(store, "DB_PATH", home / "index.db")
    with store.open() as con:
        store.upsert_batch(con, [mk_row(ACCT, "bob", i + 1, text, ts=1_700_000_000 + i)
                                 for i, (text, _) in enumerate(PAIRS)])
    return home


def _break(home, monkeypatch, table: str):
    """删掉 FTS 表并让检索复用这条连接（同 test_regress_security_gates 的「结构不完整」做法）。"""
    con = store.connect(home / "index.db")
    con.execute(f"DROP TABLE {table}")
    con.commit()
    monkeypatch.setattr(store, "open", lambda *a: contextlib.nullcontext(con))
    return con


def _keys(res: dict) -> set[str]:
    return {h["msg_key"] for h in res["hits"]}


def test_like_fallback_folds_exactly_like_fts(idx, monkeypatch):
    queries = [q for _, q in PAIRS]
    fts = {q: search.search(q, account=ACCT) for q in queries}
    assert all(r["mode"] == "fts" for r in fts.values())
    # 先确认 FTS 的实际行为就是测试想覆盖的那几种：ß 不等于 ss、İ 不折叠
    hit = {q: {h["content"] for h in r["hits"]} for q, r in fts.items()}
    assert hit["äbc"] == hit["ÄBC"] == {"grüne ÄBC-Liste", "Ein äbc am Anfang"}
    assert hit["σοφ"] == {"ΣΟΦΙΑ und mehr"} and hit["ΓΟΣ"] == {"ein λόγος hier"}
    assert hit["ａｂｃ"] == {"全角ＡＢＣＤ字母"}
    assert hit["STRAẞE"] == hit["straße"] == {"Straße 12"}
    assert hit["istanbul"] == set()
    con = _break(idx, monkeypatch, "messages_fts")
    try:
        for q in queries:
            got = search.search(q, account=ACCT)
            assert got["mode"] == "like"
            assert _keys(got) == _keys(fts[q]), q
    finally:
        con.close()


def test_fold_matches_the_fts_tokenizer_codepoint_by_codepoint():
    """折叠函数逐码位等于 trigram 分词器的输出（大小写只出现在前两个平面；非字符 U+FFFE/FFFF
    在 SQLite 的 UTF-8 读取里换成 U+FFFD，同样照办）。"""
    import sqlite3
    con = sqlite3.connect(":memory:")
    con.execute("CREATE VIRTUAL TABLE t USING fts5(c, tokenize='trigram')")
    con.execute("CREATE VIRTUAL TABLE v USING fts5vocab(t, 'instance')")
    cps = [i for i in range(1, 0x20000) if not 0xD800 <= i <= 0xDFFF]
    con.executemany("INSERT INTO t(rowid, c) VALUES (?, ?)", [(i, chr(i) * 3) for i in cps])
    want = {doc: term[0] for term, doc in con.execute("SELECT term, doc FROM v")}
    assert all(search.fts_fold(chr(i)) == want[i] for i in cps)


def test_short_queries_keep_ascii_only_folding(idx):
    """1–2 字按用户决定只折叠 ASCII：`ä` 不命中正文里的 `Ä`（文档同此口径）。"""
    assert search.search("ä", account=ACCT)["total"] == 1      # 只有「Ein äbc」那条
    assert search.search("Ａ", account=ACCT)["total"] == 1     # 全角大写原样比对


def test_derived_like_fallback_folds_like_its_fts(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    derived.ingest(D_ACCT, D_CHAT, ocr=FakeOcr("grüne ÄBC Liste"), asr=FakeAsr())
    assert derived.search_derived("äbc", account=D_ACCT)["total"] == 1
    con = _break(store.DB_PATH.parent, monkeypatch, "derived_fts")
    try:
        assert derived.search_derived("äbc", account=D_ACCT)["total"] == 1
    finally:
        con.close()
