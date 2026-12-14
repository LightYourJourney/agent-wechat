"""第十轮收尾（结构）：业务判断从入口 / 用例层挪回 core 之后的落点。

- 朋友圈正文媒体的取件落盘在 `sns_media.resolve_post_media`（此前是用例层私有的 `_resolve_media`）；
- 产物路径的纯计算 `media.out_path` 公开（`sns_media.existing_artifact` 跨模块用它）；
- 语义检索被体积预算截断后「下一页能不能给、提示说什么」由 `usecases.semantic_after_truncation` 答；
- `get_message_parts` 的「没回填」降级与提示由 `MessagePartsResult.degraded` / `.hint` 给出。
"""
from __future__ import annotations

import importlib

from agent_wechat import media, moments, sns_media, usecases


def test_post_media_resolution_lives_in_sns_media(tmp_path):
    uc_moments = importlib.import_module("agent_wechat.usecases.moments")
    assert not hasattr(uc_moments, "_resolve_media")
    m = moments.SnsMedia(kind=moments.KIND_IMAGE, url="https://shmmsns.qpic.cn/sns/u/1")
    p = moments.SnsPost(tid="T", post_id="P", username="u", nickname="n", create_time=1,
                        text=None, is_video_post=False, media=(m,), comments=())
    rep = moments.MomentsReport()

    def no_fetch(_m):
        raise AssertionError("with_media=False 不得联网")

    out = sns_media.resolve_post_media(p, tmp_path, rep, False, no_fetch)
    assert out.media == (m,) and rep.media_not_downloaded == 1


def test_out_path_is_public(tmp_path):
    assert not hasattr(media, "_out_path")
    assert media.out_path(tmp_path, "media", "image", "2025-01", "abc", "jpg") == \
        tmp_path / "media" / "image" / "2025-01" / "abc.jpg"


def test_semantic_next_page_decision_is_shared():
    win = usecases.SEMANTIC_WINDOW
    page = usecases.semantic_after_truncation(offset=0, shown=5, limit=10)
    assert page.next_offset == 5 and "next_offset" in page.hint
    edge = usecases.semantic_after_truncation(offset=win - 15, shown=5, limit=10)
    assert edge.next_offset == win - 10                       # 恰好到窗口：还能翻
    over = usecases.semantic_after_truncation(offset=win - 14, shown=5, limit=10)
    assert over.next_offset is None and "上限" in over.hint
    # limit 先按语义检索的区间夹紧再判（下一页照夹紧后的 limit 取）
    lo, hi = usecases.LIMIT_SEMANTIC
    assert usecases.semantic_after_truncation(offset=win - hi - 1, shown=1,
                                              limit=10 ** 9).next_offset == win - hi


def _parts(**kw) -> usecases.MessagePartsResult:
    base = dict(parts=(), unparsed=0, rejected=0, dropped_blobs=0, backfilled=True)
    return usecases.MessagePartsResult(**{**base, **kw})


def test_message_parts_degraded_and_hint_come_from_the_result():
    empty = _parts(backfilled=False)
    assert [d["capability"] for d in empty.degraded] == ["msg_parts"]
    assert "appmsg rebuild" in (empty.hint or "")
    late = _parts(not_backfilled=("k1", "k2"), unanswered=("k1", "k2", "k3"))
    assert len(late.degraded) == 1 and "2 条 appmsg" in late.degraded[0]["effect"]
    assert "appmsg rebuild" in (late.hint or "")
    ok = _parts(unanswered=("k3",))
    assert ok.degraded == () and ok.hint is None
    extras_only = _parts(backfilled=False, extras=(object(),))
    assert extras_only.hint is None, "只答了位置 / 名片时不该叫人去 appmsg rebuild"
