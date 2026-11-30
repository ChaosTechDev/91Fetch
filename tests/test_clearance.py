from pathlib import Path

from viewkey_batch.clearance import _write_netscape, effective_proxy, solve_and_store
from viewkey_batch.http import load_cookies
from viewkey_batch.models import SiteConfig


def config() -> SiteConfig:
    return SiteConfig(base_url="https://example.test", category_urls={}, author_url="")


def test_write_netscape_and_reload(tmp_path):
    path = tmp_path / "cookies.txt"
    _write_netscape(path, {"cf_clearance": "token", "session": "abc"}, "example.test")

    cookies = load_cookies(path)
    assert cookies == {"cf_clearance": "token", "session": "abc"}


def test_solve_and_store_preserves_user_cookies(tmp_path, monkeypatch):
    """自动求解只覆盖求解器带回的 Cookie，用户导入的登录 Cookie 必须保留。"""
    path = tmp_path / "cookies.txt"
    _write_netscape(path, {"PHPSESSID": "user-login", "cf_clearance": "old"}, "example.test")

    monkeypatch.setattr("viewkey_batch.clearance._last_solve_at", 0.0)
    monkeypatch.setattr(
        "viewkey_batch.clearance._solve",
        lambda config, proxy, url, existing: ({"cf_clearance": "new-token"}, "Mozilla/5.0 solver-ua"),
    )
    result = solve_and_store(config(), "http://127.0.0.1:7897", path)

    assert result == {"PHPSESSID": "user-login", "cf_clearance": "new-token"}
    assert load_cookies(path)["cf_clearance"] == "new-token"
    assert load_cookies(path)["PHPSESSID"] == "user-login"
    # clearance 与求解器 UA 绑定，UA 要覆盖到全局并落盘
    import json
    from viewkey_batch.http import default_headers, set_user_agent
    assert default_headers()["User-Agent"] == "Mozilla/5.0 solver-ua"
    assert json.loads((tmp_path / "clearance.json").read_text(encoding="utf-8"))["ua"] == "Mozilla/5.0 solver-ua"
    set_user_agent("")  # 别污染其他测试


def test_solve_and_store_returns_none_when_solver_fails(tmp_path, monkeypatch):
    monkeypatch.setattr("viewkey_batch.clearance._solve", lambda config, proxy, url, existing: None)
    monkeypatch.setattr("viewkey_batch.clearance._last_solve_at", 0.0)
    assert solve_and_store(config(), "", tmp_path / "cookies.txt") is None


def test_effective_proxy_falls_back_to_system(monkeypatch):
    assert effective_proxy("http://127.0.0.1:7897") == "http://127.0.0.1:7897"
    monkeypatch.setattr("viewkey_batch.http.system_proxy", lambda: "http://127.0.0.1:7890")
    assert effective_proxy("") == "http://127.0.0.1:7890"


def test_solver_receives_login_cookies_and_never_overwrites_session(tmp_path, monkeypatch):
    """求解器必须带着用户 Cookie 出发；它带回的匿名会话 Cookie 不能覆盖登录态。"""
    path = tmp_path / "cookies.txt"
    _write_netscape(path, {"CLIPSHARE": "logged-in", "cf_clearance": "old"}, "example.test")
    seen: dict[str, str] = {}

    def fake_solve(config, proxy, url, existing):
        seen.update(existing or {})
        return {"cf_clearance": "new", "CLIPSHARE": "anonymous"}, "ua-x"

    monkeypatch.setattr("viewkey_batch.clearance._solve", fake_solve)
    monkeypatch.setattr("viewkey_batch.clearance._last_solve_at", 0.0)
    result = solve_and_store(config(), "", path)

    assert seen["CLIPSHARE"] == "logged-in", "求解器应带着登录 Cookie 去验证"
    assert result["CLIPSHARE"] == "logged-in", "匿名会话绝不能覆盖登录会话"
    assert result["cf_clearance"] == "new"


def test_stale_clearance_triggers_background_refresh(tmp_path, monkeypatch):
    """到期的 clearance 会触发后台续期；新鲜的不会。"""
    import json
    import time
    from viewkey_batch import clearance

    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    (tmp_path / "clearance.json").write_text(
        json.dumps({"ua": "ua-x", "solved_at": time.time() - 3600}), encoding="utf-8"
    )
    calls: list[str] = []

    def fake_solve(config, proxy, path, url=""):
        calls.append("solve")

    monkeypatch.setattr(clearance, "solve_and_store", fake_solve)
    clearance.maybe_maintain(config(), "", cookies)
    clearance._maintain_thread.join(timeout=5)
    assert calls == ["solve"]

    # 刚求解过的文件不该再触发
    (tmp_path / "clearance.json").write_text(
        json.dumps({"ua": "ua-x", "solved_at": time.time()}), encoding="utf-8"
    )
    clearance.maybe_maintain(config(), "", cookies)
    assert calls == ["solve"]
