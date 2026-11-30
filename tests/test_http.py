from email.utils import format_datetime
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

from viewkey_batch.http import RateLimitedClient, _retry_after, load_cookies
from viewkey_batch.models import SiteConfig


def response_with_retry_after(value: str) -> httpx.Response:
    return httpx.Response(429, headers={"Retry-After": value})


def test_retry_after_seconds():
    assert _retry_after(response_with_retry_after("12")) == 12


def test_retry_after_http_date():
    future = datetime.now(timezone.utc) + timedelta(seconds=20)
    delay = _retry_after(response_with_retry_after(format_datetime(future)))
    assert delay is not None and 18 <= delay <= 20


def test_load_netscape_cookies(tmp_path):
    path = tmp_path / "cookies.txt"
    path.write_text(
        "# Netscape HTTP Cookie File\n.example.test\tTRUE\t/\tFALSE\t0\tsession\tTOKEN\n",
        encoding="utf-8",
    )
    assert load_cookies(path) == {"session": "TOKEN"}


def test_load_netscape_cookies_keeps_httponly(tmp_path):
    # #HttpOnly_ 前缀是 cookie 属性标记，不是注释，不能丢
    path = tmp_path / "cookies.txt"
    path.write_text(
        "# Netscape HTTP Cookie File\n"
        ".example.test\tTRUE\t/\tFALSE\t0\tplain\tA\n"
        "#HttpOnly_.example.test\tTRUE\t/\tTRUE\t0\tsession\tSECRET\n",
        encoding="utf-8",
    )
    assert load_cookies(path) == {"plain": "A", "session": "SECRET"}


def fast_config(**overrides):
    values = {
        "base_url": "https://example.test",
        "category_urls": {},
        "author_url": "/author/{author}",
        "request_interval": 0,
        "request_jitter": 0,
        "backoff_base": 0,
        "max_retries": 2,
    }
    values.update(overrides)
    return SiteConfig(**values)


@respx.mock
def test_rate_limited_client_retries_429():
    route = respx.get("https://example.test/list").mock(
        side_effect=[httpx.Response(429, headers={"Retry-After": "0"}), httpx.Response(200, text="ok")]
    )
    with RateLimitedClient(fast_config(), {}) as client:
        assert client.get("https://example.test/list").text == "ok"
    assert route.call_count == 2


@respx.mock
def test_rate_limited_client_stops_on_challenge():
    route = respx.get("https://example.test/list").mock(
        return_value=httpx.Response(503, text='<div id="cf-chl-widget">Captcha</div>')
    )
    with RateLimitedClient(fast_config(), {}) as client:
        with pytest.raises(RuntimeError, match="人机验证"):
            client.get("https://example.test/list")
    assert route.call_count == 1


@respx.mock
def test_rate_limited_client_allows_normal_pages_with_cf_beacon():
    # Cloudflare Bot Fight Mode 会向正常页面注入 challenge-platform 脚本，
    # 带 200 的普通页面不应被人机验证检测误杀
    route = respx.get("https://example.test/list").mock(
        return_value=httpx.Response(200, text='<script src="/cdn-cgi/challenge-platform/beacon.js"></script>ok')
    )
    with RateLimitedClient(fast_config(), {}) as client:
        response = client.get("https://example.test/list")
    assert response.status_code == 200
    assert route.call_count == 1


@respx.mock
def test_rate_limited_client_stops_on_200_challenge_page():
    """Cloudflare 托管验证页会返回 200（标题固定「请稍候…」），一样要当场叫停。

    漏检的话解析层拿不到视频地址，下载层会把验证页 HTML 当媒体拉下来，
    最后报成莫名其妙的「CDN 空响应」。
    """
    challenge_html = (
        "<html><head><title>请稍候…</title></head>"
        '<body><div class="challenge-platform">正在验证</div>'
        + "x" * 42000
        + "</body></html>"
    )
    route = respx.get("https://example.test/list").mock(
        return_value=httpx.Response(200, text=challenge_html)
    )
    with RateLimitedClient(fast_config(), {}) as client:
        with pytest.raises(RuntimeError, match="人机验证"):
            client.get("https://example.test/list")
    assert route.call_count == 1


@respx.mock
def test_rate_limited_client_allows_200_page_with_normal_title():
    # 正常页面标题不是挑战页文案，即使带着 cf 脚本也不能误杀
    route = respx.get("https://example.test/list").mock(
        return_value=httpx.Response(
            200,
            text='<html><head><title>最新视频 - example</title></head>'
            '<body><script src="/cdn-cgi/challenge-platform/beacon.js"></script>ok</body></html>',
        )
    )
    with RateLimitedClient(fast_config(), {}) as client:
        response = client.get("https://example.test/list")
    assert response.status_code == 200
    assert route.call_count == 1


@respx.mock
def test_challenge_triggers_auto_solve_and_retries_with_new_cookies(monkeypatch):
    """命中验证页时先调自动求解钩子，换上带 cf_clearance 的新会话重发当前请求。"""
    from viewkey_batch import http as http_module

    challenge = '<html><head><title>请稍候…</title></head><body><div class="cf-chl-widget">x</div></body></html>'
    respx.get("https://example.test/list").mock(
        side_effect=[httpx.Response(200, text=challenge), httpx.Response(200, text="real page")]
    )
    calls: list[str] = []

    def fake_hook(config, proxy, url):
        calls.append(url)
        return {"cf_clearance": "token123"}

    monkeypatch.setattr(http_module, "CHALLENGE_HOOK", fake_hook)
    with RateLimitedClient(fast_config(), {}) as client:
        response = client.get("https://example.test/list")

    assert response.text == "real page"
    assert calls == ["https://example.test/list"]
    assert "cf_clearance=token123" in client._client.headers.get("cookie", "") or \
        client._client.cookies.get("cf_clearance") == "token123"


@respx.mock
def test_challenge_raises_when_solve_fails(monkeypatch):
    """自动求解失败时保持原报错（提示手动导入 Cookie），不能静默吞掉。"""
    from viewkey_batch import http as http_module

    challenge = '<html><head><title>请稍候…</title></head><body><div class="cf-chl-widget">x</div></body></html>'
    respx.get("https://example.test/list").mock(return_value=httpx.Response(200, text=challenge))
    monkeypatch.setattr(http_module, "CHALLENGE_HOOK", lambda config, proxy, url: None)
    with RateLimitedClient(fast_config(), {}) as client:
        with pytest.raises(RuntimeError, match="人机验证"):
            client.get("https://example.test/list")
