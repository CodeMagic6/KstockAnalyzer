"""Web 层行为测试：设置保存后热重载（不重启进程），以及缓存清理。"""

from __future__ import annotations

import time

from kstock import config as config_module
from kstock.config import DEFAULTS, load_config, settings_view
from kstock.core.models import Instrument
from kstock.web import jobs as jobs_module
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


def test_scan_cache_reuse_and_force(monkeypatch) -> None:
    """切周期/切市场复用缓存；点「开始扫描」(refresh=True) 强制重扫并覆盖缓存。"""
    calls: list[int] = []

    class _Report:
        signals: list = []
        errors: list = []
        duplicates: list = []
        clusters: list = []

        def sorted_signals(self) -> list:
            return []

    monkeypatch.setattr(
        jobs_module,
        "load_instruments",
        lambda cfg, market: [
            Instrument(
                symbol="AAA", name="AAA", asset_class="us", source="yfinance", source_symbol="AAA"
            )
        ],
    )

    def fake_scan(**kwargs):
        calls.append(1)
        return _Report()

    monkeypatch.setattr(jobs_module, "scan_market", fake_scan)

    def wait(manager: "jobs_module.ScanJobManager") -> dict:
        deadline = time.time() + 5.0
        while time.time() < deadline:
            snapshot = manager.status()
            if snapshot["status"] != "running":
                return snapshot
            time.sleep(0.02)
        raise AssertionError("扫描任务超时")

    cfg = {"scan": dict(DEFAULTS["scan"])}
    manager = jobs_module.ScanJobManager()
    first = manager.start("us", "1d", config=cfg)
    wait(manager)
    assert first["cached"] is False and len(calls) == 1

    # 切周期再切回来：直接复用，不再拉行情
    again = manager.start("us", "1d", config=cfg)
    assert again["cached"] is True and again["cached_at"] is not None
    assert len(calls) == 1

    # 手动「开始扫描」：强制重扫，新结果覆盖缓存
    forced = manager.start("us", "1d", refresh=True, config=cfg)
    wait(manager)
    assert forced["cached"] is False and len(calls) == 2
    assert manager.start("us", "1d", config=cfg)["cached"] is True


def test_scan_cache_invalidated_by_settings(monkeypatch) -> None:
    """改了扫描参数，旧缓存不能冒充新结果。"""
    calls: list[int] = []

    class _Report:
        signals: list = []
        errors: list = []
        duplicates: list = []
        clusters: list = []

        def sorted_signals(self) -> list:
            return []

    monkeypatch.setattr(
        jobs_module,
        "load_instruments",
        lambda cfg, market: [
            Instrument(
                symbol="AAA", name="AAA", asset_class="us", source="yfinance", source_symbol="AAA"
            )
        ],
    )
    monkeypatch.setattr(jobs_module, "scan_market", lambda **kwargs: (calls.append(1), _Report())[1])

    manager = jobs_module.ScanJobManager()
    manager.start("us", "1d", config={"scan": dict(DEFAULTS["scan"])})
    while manager.status()["status"] == "running":
        time.sleep(0.02)
    manager.start("us", "1d", config={"scan": {**DEFAULTS["scan"], "range_window": 144}})
    while manager.status()["status"] == "running":
        time.sleep(0.02)
    assert len(calls) == 2


def test_cache_clear_drops_everything() -> None:
    """热重载会清空行情缓存，避免旧阈值下的结果被反复命中。"""
    candles = TTLCache(ttl_seconds=60.0)
    candles.get_or_set("AAPL", lambda: "bars")
    candles.get_or_set("GC=F", lambda: "bars")
    assert candles.stats()["entries"] == 2
    candles.clear()
    assert candles.stats()["entries"] == 0
