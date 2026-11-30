from __future__ import annotations

from pathlib import Path
from collections.abc import Callable
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from urllib.parse import urljoin
import json
import logging
import random
import re
import time

import httpx

from .models import SiteConfig


DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.7871.250 Safari/537.36",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}

RETRYABLE_STATUSES = {408, 425, 429, 500, 502, 503, 504}
CHALLENGE_MARKERS = (
    "cf-chl-",
    "captcha",
    "challenge-platform",
    "verify you are human",
    "人机验证",
)
# Cloudflare 的 JS 挑战/托管验证页会返回 200（不是 403/503），标题是固定的几句；
# 配合 cf 标记双重判定，避免误杀被 Bot Fight Mode 注入脚本的正常页面。
CHALLENGE_PAGE_TITLES = (
    "请稍候",
    "just a moment",
    "attention required",
    "checking your browser",
    "checking if the site connection is secure",
)
CHALLENGE_PAGE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
CHALLENGE_PAGE_MESSAGE = (
    "站点返回了人机验证页，已停止任务；请在浏览器完成验证后导出 Cookie 再继续。"
)


def is_challenge_page_200(head_html: str) -> bool:
    """识别返回 200 的 Cloudflare 挑战页：标题是挑战页固定文案，且带 cf 标记。"""
    match = CHALLENGE_PAGE_RE.search(head_html)
    if not match:
        return False
    title = match.group(1).strip().lower()
    if not any(marker in title for marker in CHALLENGE_PAGE_TITLES):
        return False
    lowered = head_html.lower()
    return any(marker in lowered for marker in ("cf-chl", "challenge-platform", "turnstile", "cdn-cgi/challenge"))


# 自动过验证钩子：clearance.install() 挂入，输入 (站点配置, 代理, 被拦的 URL)，
# 成功返回带 cf_clearance 的新 Cookie 字典；None 表示未挂接或求解失败
CHALLENGE_HOOK: Callable[[SiteConfig, str, str], dict[str, str] | None] | None = None
# 到期保活钩子：建客户端时调用，clearance 快到期就后台静默续期
CLEARANCE_MAINTAINER: Callable[[SiteConfig, str], None] | None = None

# cf_clearance 与求解时浏览器的 UA 绑定，求解成功后全局覆盖成那个 UA
_USER_AGENT_OVERRIDE = ""
# 长效来源：clearance.json 的读取器，每次建客户端都读最新值，
# 外部（如手动导入 Cookie 的工具）更新文件后不用重启进程
_USER_AGENT_PROVIDER: Callable[[], str] | None = None


def set_user_agent(ua: str) -> None:
    global _USER_AGENT_OVERRIDE
    _USER_AGENT_OVERRIDE = ua.strip()


def set_user_agent_provider(provider: Callable[[], str]) -> None:
    global _USER_AGENT_PROVIDER
    _USER_AGENT_PROVIDER = provider


def default_headers() -> dict[str, str]:
    headers = dict(DEFAULT_HEADERS)
    ua = _USER_AGENT_OVERRIDE
    if _USER_AGENT_PROVIDER is not None:
        try:
            ua = _USER_AGENT_PROVIDER() or ua
        except Exception:
            pass
    if ua:
        headers["User-Agent"] = ua
    return headers
NETSCAPE_HTTSONLY_PREFIX = "#HttpOnly_"
log = logging.getLogger(__name__)


def load_cookies(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    content = path.read_text(encoding="utf-8")
    if content.lstrip().startswith("# Netscape HTTP Cookie File"):
        cookies: dict[str, str] = {}
        for line in content.splitlines():
            # HttpOnly cookie 在 Netscape 格式里以 #HttpOnly_ 开头，并不是注释
            if line.startswith(NETSCAPE_HTTSONLY_PREFIX):
                line = line[len(NETSCAPE_HTTSONLY_PREFIX):]
            elif not line or line.startswith("#"):
                continue
            fields = line.split("\t")
            if len(fields) >= 7:
                cookies[fields[5]] = fields[6]
        return cookies
    raw = json.loads(content)
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    return {str(item["name"]): str(item["value"]) for item in raw}


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
            return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


def system_proxy() -> str:
    """读系统/环境变量代理，环境变量与 Windows 注册表按协议合并。

    不能直接用 getproxies()：它发现任何环境变量就跳过注册表，而运行环境
    里可能混着与代理无关的变量（如 kimi_work_network），导致系统代理被
    静默丢掉。httpx 的 trust_env 同理只读环境变量，也覆盖不到。
    """
    import sys
    from urllib.request import getproxies_environment

    candidates = getproxies_environment()
    if sys.platform == "win32":
        try:
            from urllib.request import getproxies_registry

            for key, value in getproxies_registry().items():
                candidates.setdefault(key, value)
        except OSError:
            pass
    return candidates.get("https") or candidates.get("http") or ""


def make_httpx_client(config: SiteConfig, cookies: dict[str, str], proxy: str = "") -> httpx.Client:
    """按站点配置创建 httpx 客户端；proxy 为空时沿用系统/环境变量代理。"""
    options: dict = {
        "headers": default_headers(),
        "cookies": cookies,
        "timeout": httpx.Timeout(config.timeout),
        "follow_redirects": True,
        "http2": True,
    }
    proxy = proxy or system_proxy()
    if proxy:
        options["proxy"] = proxy
    try:
        return httpx.Client(**options)
    except ImportError as exc:  # httpx 的 SOCKS 支持需要 socksio
        raise RuntimeError(
            "当前代理是 SOCKS 协议，但缺少 socks 依赖；请改用 HTTP 代理（如 127.0.0.1:7897）"
            "或重新安装依赖（pip install \"httpx[socks]\"）"
        ) from exc
    except ValueError as exc:
        raise RuntimeError(f"代理地址无法使用：{exc}") from exc


class RateLimitedClient:
    """Session client with host-friendly pacing and bounded retry behavior."""

    def __init__(
        self,
        config: SiteConfig,
        cookies: dict[str, str],
        warmup: bool = False,
        proxy: str = "",
    ):
        self.config = config
        self.proxy = proxy
        self._last_request = 0.0
        self._client = make_httpx_client(config, cookies, proxy)
        self._warmup = warmup
        self._warmed = False
        if CLEARANCE_MAINTAINER is not None:
            try:
                CLEARANCE_MAINTAINER(config, proxy)
            except Exception:
                pass  # 保活是锦上添花，不能影响正常请求

    def __enter__(self) -> "RateLimitedClient":
        if self._warmup and not self._warmed:
            path = self.config.warmup_path or "/"
            response = self.get(urljoin(self.config.base_url, f"{path}?_vkb={time.time_ns()}"))
            response.raise_for_status()
            self._warmed = True
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _pace(self) -> None:
        target = self.config.request_interval + random.uniform(0, self.config.request_jitter)
        delay = target - (time.monotonic() - self._last_request)
        if delay > 0:
            time.sleep(delay)

    def get(self, url: str, headers: dict | None = None) -> httpx.Response:
        return self._request("GET", url, headers=headers)

    def post(self, url: str, data: dict | None = None, headers: dict | None = None) -> httpx.Response:
        return self._request("POST", url, data=data, headers=headers)

    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        last_error: Exception | None = None
        solved_once = False
        for attempt in range(self.config.max_retries + 1):
            self._pace()
            try:
                response = self._client.request(method, url, **kwargs)
                self._last_request = time.monotonic()
            except httpx.TransportError as exc:
                last_error = exc
                response = None

            # 403/503 按页面标记识别；200 的挑战页（Cloudflare JS 挑战/托管验证）
            # 标题固定，单独走 is_challenge_page_200，正常页面不会被误杀。
            challenged = False
            if response is not None and self.config.stop_on_challenge:
                if response.status_code in {403, 503}:
                    body_start = response.text[:200_000].lower()
                    challenged = any(marker in body_start for marker in CHALLENGE_MARKERS)
                elif response.status_code == 200:
                    challenged = is_challenge_page_200(response.text[:20_000])
            if challenged:
                # 先尝试自动过验证（反检测浏览器拿 cf_clearance），成功后换带新
                # Cookie 的会话重发当前请求；求解不可用/失败才要求手动导入 Cookie
                if not solved_once and CHALLENGE_HOOK is not None:
                    solved_once = True
                    try:
                        fresh = CHALLENGE_HOOK(self.config, self.proxy, url)
                    except Exception as exc:
                        log.warning("自动过验证异常：%s", str(exc)[:120])
                        fresh = None
                    if fresh:
                        self._client.close()
                        self._client = make_httpx_client(self.config, fresh, self.proxy)
                        continue
                raise RuntimeError(CHALLENGE_PAGE_MESSAGE)

            if response is not None and response.status_code not in RETRYABLE_STATUSES:
                return response

            if attempt >= self.config.max_retries:
                if response is not None:
                    response.raise_for_status()
                assert last_error is not None
                raise last_error

            server_delay = _retry_after(response) if response is not None else None
            delay = server_delay if server_delay is not None else self.config.backoff_base * (2**attempt)
            delay += random.uniform(0, self.config.request_jitter)
            status = response.status_code if response is not None else type(last_error).__name__
            log.warning("请求受限/失败 (%s)，%.1f 秒后重试 %d/%d", status, delay, attempt + 1, self.config.max_retries)
            time.sleep(delay)

        raise RuntimeError("unreachable")


def build_client(config: SiteConfig, cookies: dict[str, str], proxy: str = "", warmup: bool = True) -> RateLimitedClient:
    return RateLimitedClient(config, cookies, warmup=warmup, proxy=proxy)
