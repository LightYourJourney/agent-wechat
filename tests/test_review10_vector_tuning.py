"""第十轮 code review 收尾（向量）：重嵌队列按长度成批嵌入、语义检索的默认距离上限、
同会话真名与 `md5:` 混存时的上文前缀。

与 test_review10_semantic.py 同一套夹具（真实 sqlite-vec + 假 embedder，全在 tmp）。
"""
from __future__ import annotations

from agent_wechat import store, vector

from helpers import mk_row
from test_review10_semantic import ACCT, CHAT_A, T0, MapEmbedder, env  # noqa: F401


class RecordingEmbedder(MapEmbedder):
    """记下每次 `embed` 收到的文本序列。"""

    def __init__(self, mapping=None):
        super().__init__(mapping)
        self.calls: list[list[str]] = []

    def embed(self, texts):
        self.calls.append(list(texts))
        return super().embed(texts)


def _stored(con, msg_id: int) -> list[float]:
    import struct
    blob = con.execute("SELECT embedding FROM vec_messages WHERE msg_rowid=?", (msg_id,)).fetchone()[0]
    return list(struct.unpack(f"{vector.DIM}f", blob))


# ================================================================ 1. 重嵌队列按长度成批嵌入

def test_reembed_queue_is_embedded_in_length_order_and_vectors_map_back(env):
    """重嵌队列（合并转发整批重投就是几百上千条长短不一的文档）此前按队列顺序原样送进嵌入器：
    8 条一个推理批，批内 padding 到最长那条，实测多花约两成 CPU。前向扫描早就按长度排了序。
    排序之后向量必须按原行配回去。"""
    texts = ["短一点", "这是一条明显长得多的消息正文，用来和短消息混在一起" * 3, "中等长度的一条消息",
             "又短", "再来一条非常非常长的消息正文内容" * 4, "一般般长的消息"]
    rows = [mk_row(ACCT, CHAT_A, i + 1, t, ts=T0 + i) for i, t in enumerate(texts)]
    store.upsert_batch(env, rows)
    emb = RecordingEmbedder()
    vector.build_index(embedder=emb)
    for r in rows:
        store.enqueue_reembed(env, r["msg_key"], reason="quote")    # 不级联，便于精确对照
    env.commit()
    emb.calls.clear()
    vector.build_index(embedder=emb)
    assert emb.calls, "应有一次重嵌"
    for call in emb.calls:
        assert [len(t) for t in call] == sorted(len(t) for t in call), "送进嵌入器前应按长度排序"
    for r in rows:
        mid = env.execute("SELECT id FROM messages WHERE msg_key=?", (r["msg_key"],)).fetchone()[0]
        want = emb._vec(r["content"])
        got = _stored(env, mid)
        assert max(abs(a - b) for a, b in zip(got, want)) < 1e-6, "向量配错了行"
