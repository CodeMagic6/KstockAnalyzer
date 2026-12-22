"""Web 层行为测试：设置保存后热重载（不重启进程），以及缓存清理。"""

from __future__ import annotations

from kstock import config as config_module
from kstock.config import load_config, settings_view
from kstock.web.app import SettingsRequest, create_app
from kstock.web.cache import TTLCache


def _handlers(app) -> dict:
    """取路由处理函数：静态目录是 Mount，没有 endpoint，跳过。"""
    return {
        route.path: route.endpoint
        for route in app.routes
        if getattr(route, "endpoint", None) is not None
    }


def test_settings_apply_immediately(tmp_path, monkeypatch) -> None:
    """保存设置后 /api/health 立刻返回新阈值，不需要重启服务。"""
    monkeypatch.setattr(config_module, "USER_CONFIG_PATH", tmp_path / "local.yaml")
    router = _handlers(create_app())

    before = router["/api/health"]()["min_score"]
    router["/api/settings"](SettingsRequest(scan={"min_score": 55.0}))
    after = router["/api/health"]()["min_score"]

    assert before != 55.0
    assert after == 55.0
    assert (tmp_path / "local.yaml").exists()


def test_settings_restart_flag_is_false(tmp_path, monkeypatch) -> None:
    """设置已支持热重载，视图不再提示重启。"""
    monkeypatch.setattr(config_module, "USER_CONFIG_PATH", tmp_path / "local.yaml")
    create_app()
    assert settings_view(load_config())["restart_required"] is False


def test_cache_clear_drops_everything() -> None:
    """热重载会清空行情缓存，避免旧阈值下的结果被反复命中。"""
    candles = TTLCache(ttl_seconds=60.0)
    candles.get_or_set("AAPL", lambda: "bars")
    candles.get_or_set("GC=F", lambda: "bars")
    assert candles.stats()["entries"] == 2
    candles.clear()
    assert candles.stats()["entries"] == 0
