"""辅助文本存量补建与并发写者：锁外读到的载荷在写入前被改写了，就跳过那一行。

补建在锁外解析一页 `(msg_key, raw_xml)`，写入时才拿写锁。中间另一个写者（导出回看、`appmsg rebuild`）
可能已经换了这条载荷、并按新载荷写好了辅助文本——补建再按旧载荷写，就把新文本覆盖回旧的。

合成索引库，全在 tmp。
"""
from __future__ import annotations

import zlib

from agent_wechat import appmsg, export, store

from test_quote_aux_index import _aux, _seed_v12_parts, quote_xml


def test_backfill_skips_a_row_whose_payload_changed_after_the_read(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "index.db")
    stale_key, kept_key = _seed_v12_parts(2)
    new_blob = zlib.compress(appmsg.normalize(quote_xml("回", "改写之后的那句话")).encode(), 6)
    new_aux = appmsg.aux_text(appmsg.parse_stored(new_blob).appmsg)
    assert new_aux is not None
    real = appmsg.parse_stored
    fired = []

    def racing(blob):
        # 补建这一页已读完、正在锁外解析：另一个写者此刻改写第一条的载荷（连同它的辅助文本）
        if not fired:
            fired.append(1)
            with store.open() as other:
                store.upsert_msg_parts(other, [(stale_key, 57, None, None, new_blob)],
                                       aux={stale_key: new_aux})
        return real(blob)

    with store.open() as con:
        con.execute("UPDATE aux_backfill SET last_key = '', done = 0")
        con.commit()
        monkeypatch.setattr(appmsg, "parse_stored", racing)
        assert export.backfill_aux(con, batch=10) == 2
        aux = _aux(con)
        assert fired
        assert aux[stale_key] == new_aux, "载荷变了的行不许按旧载荷写回"
        assert "第2句被引用的话" in aux[kept_key][1], "载荷没变的行照常补"
        assert store.aux_backfill_cursor(con) is None
