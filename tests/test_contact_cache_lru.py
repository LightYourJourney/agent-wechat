"""contact.db 读取缓存按 LRU 淘汰：满了只丢最久没用的那条，不再整份清空。"""
from agent_wechat import reader
from test_reader_export_pipeline import ACCT, env, wechat  # noqa: F401  （夹具）

SIG = ("contact.db", 1, 2, 3)


def test_full_cache_evicts_only_the_least_recently_used(monkeypatch):
    monkeypatch.setattr(reader, "_CONTACT_CACHE_MAX", 3)
    for k in ("a", "b", "c"):
        reader._cache_put(SIG, ("display", k), k.upper())
    assert reader._cache_get(SIG, ("display", "a")) == (True, "A")   # a 变成最近用过的
    reader._cache_put(SIG, ("display", "d"), "D")
    assert reader._cache_get(SIG, ("display", "b")) == (False, None)  # 被挤出去的只有 b
    for k in ("a", "c", "d"):
        assert reader._cache_get(SIG, ("display", k))[0]
    assert len(reader._contact_cache["items"]) == 3


def test_rewriting_a_key_refreshes_it_instead_of_growing(monkeypatch):
    monkeypatch.setattr(reader, "_CONTACT_CACHE_MAX", 2)
    reader._cache_put(SIG, ("roster",), [1])
    reader._cache_put(SIG, ("display", "x"), "X")
    reader._cache_put(SIG, ("roster",), [2])                 # 重写 = 最近使用
    reader._cache_put(SIG, ("display", "y"), "Y")
    assert reader._cache_get(SIG, ("roster",)) == (True, [2])
    assert reader._cache_get(SIG, ("display", "x")) == (False, None)


def test_a_new_signature_drops_everything():
    reader._cache_put(SIG, ("display", "a"), "A")
    new = ("contact.db", 1, 2, 4)                            # 微信写过库
    assert reader._cache_get(new, ("display", "a")) == (False, None)
    reader._cache_put(new, ("display", "b"), "B")
    assert list(reader._contact_cache["items"]) == [("display", "b")]


def test_a_batch_name_lookup_does_not_flush_the_roster(env):
    """批量取名超过容量时只挤掉最旧的名字，刚用过的名册还在（此前会整份清空）。"""
    r = reader.MessageReader(ACCT)
    r.roster()
    sig = reader._contact_cache["sig"]
    n = reader._CONTACT_CACHE_MAX
    for i in range(n + 10):
        reader._cache_put(sig, ("display", f"chat{i}"), f"c{i}")
        reader._cache_get(sig, ("roster",))                  # 名册一直在用
    assert reader._cache_get(sig, ("roster",))[0]
    assert len(reader._contact_cache["items"]) == n
