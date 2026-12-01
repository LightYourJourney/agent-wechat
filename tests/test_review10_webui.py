"""第十轮：浏览器禁止站点存储时，需要重新打开链接的提示要说明原因（真实浏览器实测：
存储被禁时首次打开可用、刷新后令牌丢失——行为正确，但原提示只说「请用链接打开」，
用户会以为链接失效了）。"""
from agent_wechat import webui


def test_need_link_hint_explains_blocked_storage():
    js = webui._APP_JS
    assert "storageOk = false" in js
    assert "浏览器禁止了本站存储" in js
    # 两处存储访问都要记下「存储不可用」，漏一处提示就不准
    assert js.count("storageOk = false") == 2
