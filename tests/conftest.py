import pytest


@pytest.fixture(autouse=True)
def _no_real_challenge_hook(monkeypatch):
    """测试环境默认摘掉自动过验证钩子。

    web 模块导入时会安装真实钩子（会拉起浏览器、访问网络）；各测试若需要
    验证求解链路，自行 monkeypatch 一个假钩子即可。
    """
    from viewkey_batch import http as http_module

    monkeypatch.setattr(http_module, "CHALLENGE_HOOK", None)
    # 保活钩子会读真实文件并可能后台拉起浏览器，一并隔离
    monkeypatch.setattr(http_module, "CLEARANCE_MAINTAINER", None)
    # UA provider 会读真实的 downloads/clearance.json，同样隔离掉
    monkeypatch.setattr(http_module, "_USER_AGENT_PROVIDER", None)
    monkeypatch.setattr(http_module, "_USER_AGENT_OVERRIDE", "")

    # 镜像自动切换默认换成空操作，避免失败计数在无关测试里真改站点配置；
    # 专测切换的用例会指回 _AUTO_SWITCH_SITE_REAL
    from viewkey_batch import web as web_module

    monkeypatch.setattr(web_module, "_auto_switch_site", lambda: None)
    monkeypatch.setattr(web_module, "_last_site_switch_at", 0.0)
    web_module._site_fail_streak.clear()
