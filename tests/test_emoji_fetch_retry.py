"""评论表情 / 贴纸 CDN 取件：确定性失败（重定向被拒、404 等 4xx）不重试。

`fetch_cdn_bytes` 此前把它们与网络抖动一并归成 `FETCH_FAILED`，`_fetch_emoji` 于是对一个
已经 404 的表情照发 3 次请求、睡 4 秒；正文媒体那边的 `sns_media.fetch` 对 3xx 与普通 4xx
（408 / 429 除外）直接放弃。现在 `fetch_cdn_bytes` 另给一种结局 `FETCH_GONE`，表情不重试它。
"""
from __future__ import annotations

import io
import urllib.error

import pytest

from agent_wechat import media, sns_media

URL = "http://wxapp.tc.qq.com/x?filekey=deadbeef"


def _opener_raising(code: int, calls: list):
    class Op:
        def open(self, url, timeout=None):
            calls.append(url)
            raise urllib.error.HTTPError(url, code, "x", {}, io.BytesIO(b""))  # type: ignore[arg-type]
    return lambda: Op()


@pytest.mark.parametrize("code", [302, 403, 404, 410])
def test_cdn_fetch_reports_deterministic_http_failure_as_gone(monkeypatch, code):
    calls: list = []
    monkeypatch.setattr(media, "_cdn_opener", _opener_raising(code, calls))
    assert media.fetch_cdn_bytes(URL, "0" * 32) == (None, media.FETCH_GONE)


@pytest.mark.parametrize("code", [408, 429, 500, 503])
def test_cdn_fetch_keeps_retryable_http_failure_as_failed(monkeypatch, code):
    calls: list = []
    monkeypatch.setattr(media, "_cdn_opener", _opener_raising(code, calls))
    assert media.fetch_cdn_bytes(URL, "0" * 32) == (None, media.FETCH_FAILED)


@pytest.mark.parametrize("code", [302, 404])
def test_emoji_is_not_retried_after_a_deterministic_failure(monkeypatch, code):
    calls: list = []
    slept: list = []
    monkeypatch.setattr(media, "_cdn_opener", _opener_raising(code, calls))
    monkeypatch.setattr(sns_media.time, "sleep", slept.append)
    assert sns_media._fetch_emoji(URL, "0" * 32) == (None, media.FETCH_GONE)
    assert len(calls) == 1 and slept == [], (calls, slept)


def test_emoji_is_still_retried_after_a_server_error(monkeypatch):
    calls: list = []
    monkeypatch.setattr(media, "_cdn_opener", _opener_raising(503, calls))
    monkeypatch.setattr(sns_media.time, "sleep", lambda _s: None)
    assert sns_media._fetch_emoji(URL, "0" * 32) == (None, media.FETCH_FAILED)
    assert len(calls) == sns_media._EMOJI_ATTEMPTS
