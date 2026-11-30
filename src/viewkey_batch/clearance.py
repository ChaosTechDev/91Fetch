"""Cloudflare 托管验证的自动过验证：反检测浏览器拿 cf_clearance 后回放。

实测结论（2026-11）：

- 站点对风控 IP 发的是 200 的托管验证页（Turnstile 复选框），纯 TLS 指纹伪装
  （curl_cffi）过不去；Scrapling 的 StealthyFetcher（Camoufox 反检测浏览器 +
  自动点 Turnstile）能自动通过；
- 拿到 ``cf_clearance`` 后，普通 httpx 请求带同一 UA + Cookie 即可正常访问，
  不需要浏览器常驻。clearance 与 UA 绑定：UA 用求解器自己生成的那个（实测
  强行指定别的 UA 会让验证卡死），通过 page_action 钩子读出，再全局覆盖
  到后续所有 httpx 请求上；
- clearance 会过期，过期后请求再次命中验证页，重新自动求解即可。

求解结果合并写回 cookies.txt（保留用户导入的登录 Cookie），UA 存到旁边的
clearance.json，一次求解全局生效。
"""

from __future__ import annotations

from pathlib import Path
import json
import logging
import shutil
import subprocess
import sys
import threading
import time

from .http import load_cookies, set_user_agent
from .models import SiteConfig

log = logging.getLogger(__name__)

# 全局只许一个求解在跑；其余线程等它完成后直接用新 Cookie
_solve_lock = threading.Lock()
_last_solve_at = 0.0
# 求解失败后至少间隔这么久才再试，避免 clearance 无效时每个请求都拉起浏览器
SOLVE_COOLDOWN_SECONDS = 90.0
SOLVE_TIMEOUT_MS = 90_000
# 超过这个时间就在后台提前续期，别等被拦了再让请求等 20~40 秒
CLEARANCE_REFRESH_SECONDS = 25 * 60
_maintain_thread: threading.Thread | None = None


def effective_proxy(proxy: str) -> str:
    """求解器要显式代理地址：优先用户配置，空则读系统/环境变量代理。"""
    from .http import system_proxy

    return proxy or system_proxy()


def solve_and_store(config: SiteConfig, proxy: str, cookies_path: Path, url: str = "") -> dict[str, str] | None:
    """过一次 Cloudflare 验证，把 cf_clearance 合并写回 cookies.txt。

    求解必须落在**被拦的那个 URL** 上：访问无挑战的首页时 Camoufox 只会带回
    缓存里的旧 clearance，回放照样 403（实测）。

    返回包含新 Cookie 的完整字典供调用方立刻换会话重试；失败返回 None，
    由调用方按原来的「请手动导入 Cookie」路径报错。
    """
    global _last_solve_at
    with _solve_lock:
        # 排队期间别的线程可能已经求解成功：文件更新过就直接用，不再开浏览器
        if _last_solve_at and time.time() - _last_solve_at < SOLVE_COOLDOWN_SECONDS:
            if cookies_path.exists():
                log.info("使用刚刚求解的 cf_clearance，不再重复拉起浏览器")
                return load_cookies(cookies_path)
            return None
        _last_solve_at = time.time()
        existing = load_cookies(cookies_path) if cookies_path.exists() else {}
        solved = _solve(config, proxy, url, existing)
        if not solved:
            return None
        cookies, ua = solved
        merged = dict(cookies)
        # 求解器是匿名浏览器，它带回的同名会话 Cookie（如 CLIPSHARE）是匿名的；
        # 除 cf_clearance 外一律以用户已有的为准，否则每过一次验证就丢一次登录态
        for name, value in existing.items():
            if name != "cf_clearance":
                merged[name] = value
        _write_netscape(cookies_path, merged, config.host)
        if ua:
            # clearance 与求解时浏览器的 UA 绑定，后续请求必须沿用同一个
            set_user_agent(ua)
            ua_path = _ua_path(cookies_path)
            tmp = ua_path.with_name(ua_path.name + ".tmp")
            tmp.write_text(
                json.dumps({"ua": ua, "solved_at": time.time()}, ensure_ascii=False),
                encoding="utf-8",
            )
            tmp.replace(ua_path)
        log.info("cf_clearance 已更新到 %s", cookies_path)
        return merged


def _ua_path(cookies_path: Path) -> Path:
    return cookies_path.with_name("clearance.json")


def _solve(
    config: SiteConfig,
    proxy: str,
    url: str = "",
    existing: dict[str, str] | None = None,
) -> tuple[dict[str, str], str] | None:
    try:
        from scrapling.fetchers import StealthyFetcher
    except ImportError:
        log.warning("未安装 scrapling，无法自动过验证（pip install \"scrapling[all]\"）")
        return None
    url = url or config.base_url.rstrip("/") + "/"
    captured = {"ua": ""}

    def capture_ua(page) -> None:
        try:
            captured["ua"] = page.evaluate("navigator.userAgent")
        except Exception:
            pass

    options = {
        "solve_cloudflare": True,
        "timeout": SOLVE_TIMEOUT_MS,
        "headless": True,
        "page_action": capture_ua,
    }
    if existing:
        # 带着用户的登录 Cookie 求解：验证页过后拿到的仍是登录态页面，
        # 求解器返回的会话也不会把登录态冲掉
        options["cookies"] = [
            {"name": name, "value": value, "domain": config.host, "path": "/"}
            for name, value in existing.items()
            if name != "cf_clearance"
        ]
    effective = effective_proxy(proxy)
    if effective:
        options["proxy"] = effective
    log.info("检测到 Cloudflare 验证，正在自动过验证（约 20~40 秒）…")
    try:
        response = StealthyFetcher.fetch(url, **options)
    except Exception as exc:
        message = str(exc)
        if "Executable" in message or "browser" in message.lower():
            if _install_browser():
                try:
                    response = StealthyFetcher.fetch(url, **options)
                except Exception as exc2:
                    log.warning("自动过验证失败：%s", str(exc2)[:160])
                    return None
            else:
                log.warning("自动过验证失败：%s", message[:160])
                return None
        else:
            log.warning("自动过验证失败：%s", message[:160])
            return None
    cookies = {c["name"]: c["value"] for c in response.cookies}
    if "cf_clearance" not in cookies:
        log.warning("求解完成但未拿到 cf_clearance，可能验证未通过")
        return None
    return cookies, captured["ua"]


def _install_browser() -> bool:
    """首次使用时补装 Camoufox 浏览器组件（scrapling install）。"""
    script = Path(sys.executable).with_name("scrapling.exe" if sys.platform == "win32" else "scrapling")
    if not script.exists():
        script = Path(shutil.which("scrapling") or "")
    if not script.exists():
        return False
    log.info("首次自动过验证，需要下载浏览器组件（约 100~200 MB）…")
    try:
        result = subprocess.run([str(script), "install"], capture_output=True, timeout=900)
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _write_netscape(path: Path, cookies: dict[str, str], host: str) -> None:
    """合并后的 Cookie 统一按站点域名写 Netscape 文件，导入的登录 Cookie 原样保留。"""
    domain = host if host.startswith(".") else f".{host}"
    expires = int(time.time()) + 180 * 86400
    lines = ["# Netscape HTTP Cookie File", "# 自动过验证会更新 cf_clearance，其余 Cookie 保留"]
    for name, value in cookies.items():
        lines.append(f"{domain}\tTRUE\t/\tTRUE\t{expires}\t{name}\t{value}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(path)


def _is_stale(cookies_path: Path) -> bool:
    """clearance 是否到了该提前续期的时间（以 clearance.json 里的求解时间为准）。"""
    try:
        data = json.loads(_ua_path(cookies_path).read_text(encoding="utf-8"))
        solved_at = float(data.get("solved_at") or 0)
    except (OSError, ValueError):
        return False
    return bool(solved_at) and time.time() - solved_at > CLEARANCE_REFRESH_SECONDS


def maybe_maintain(config: SiteConfig, proxy: str, cookies_path: Path) -> None:
    """clearance 快到期时后台静默续期；当前请求不等它，被拦了还有按需求解兜底。"""
    global _maintain_thread
    if not cookies_path.exists() or not _is_stale(cookies_path):
        return
    if _maintain_thread is not None and _maintain_thread.is_alive():
        return
    log.info("cf_clearance 快到期，后台提前续期…")

    def worker() -> None:
        try:
            solve_and_store(config, proxy, cookies_path)
        except Exception as exc:
            log.warning("后台续期失败：%s", str(exc)[:120])

    _maintain_thread = threading.Thread(target=worker, daemon=True, name="viewkey-clearance-refresh")
    _maintain_thread.start()


def install(cookies_path: Path) -> None:
    """把自动过验证挂到 http 层的挑战检测上（web / cli 各自用 cookies 路径安装一次）。"""
    from . import http

    def hook(config: SiteConfig, proxy: str, url: str = "") -> dict[str, str] | None:
        return solve_and_store(config, proxy, cookies_path, url)

    http.CHALLENGE_HOOK = hook
    # 每次建客户端时顺手做一次到期检查，需要续期就后台进行
    http.CLEARANCE_MAINTAINER = lambda config, proxy: maybe_maintain(config, proxy, cookies_path)

    # UA 每次建客户端时从 clearance.json 读最新值：外部导入 Cookie 后
    # 同步改了文件就立即生效，不用重启进程
    def ua_provider() -> str:
        try:
            return json.loads(_ua_path(cookies_path).read_text(encoding="utf-8")).get("ua", "")
        except (OSError, ValueError):
            return ""

    http.set_user_agent_provider(ua_provider)
    if ua_provider():
        http.set_user_agent(ua_provider())
