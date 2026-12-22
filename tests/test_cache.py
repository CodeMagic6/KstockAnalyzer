"""行情本地缓存（parquet）测试：命中/过期/根数不够/坏文件/强制刷新。"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pandas as pd
import pytest

from kstock import cache
from kstock.adapters import cached as cached_module
from kstock.adapters.cached import CachingAdapter
from kstock.core.models import AssetClass, Instrument

INSTRUMENT = Instrument("TEST", "测试标的", AssetClass.EQUITY, "yfinance", "TEST")


def make_frame(rows: int = 120) -> pd.DataFrame:
    index = pd.date_range("2024-01-01", periods=rows, freq="D")
    close = pd.Series(range(100, 100 + rows), index=index, dtype="float64")
    return pd.DataFrame(
        {
            "open": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": pd.Series(1_000_000.0, index=index),
        }
    )


def test_roundtrip_keeps_rows_and_index(tmp_path: Path) -> None:
    frame = make_frame(120)
    cache.store("TEST", "1d", frame, tmp_path)
    loaded = cache.load("TEST", "1d", 100, ttl_minutes=60, directory=tmp_path)
    assert loaded is not None
    assert len(loaded) == 100  # 只取最后 limit 根
    assert list(loaded.columns) == ["open", "high", "low", "close", "volume"]
    assert loaded.index[-1] == frame.index[-1]


def test_expired_cache_is_a_miss(tmp_path: Path) -> None:
    cache.store("TEST", "1d", make_frame(), tmp_path)
    path = cache.path_for("TEST", "1d", tmp_path)
    old = time.time() - 8 * 3600
    os.utime(path, (old, old))
    assert cache.load("TEST", "1d", 100, ttl_minutes=60, directory=tmp_path) is None
    # ttl=0 表示永不过期
    assert cache.load("TEST", "1d", 100, ttl_minutes=0, directory=tmp_path) is not None


def test_short_history_is_a_miss(tmp_path: Path) -> None:
    """缓存里只有 120 根，要 800 根时不当命中，让调用方去拉更多。"""
    cache.store("TEST", "1d", make_frame(120), tmp_path)
    assert cache.load("TEST", "1d", 800, ttl_minutes=60, directory=tmp_path) is None


def test_corrupt_file_is_a_miss(tmp_path: Path) -> None:
    path = cache.path_for("TEST", "1d", tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not a parquet file")
    assert cache.load("TEST", "1d", 100, ttl_minutes=60, directory=tmp_path) is None


def test_symbol_with_slash_gets_safe_filename(tmp_path: Path) -> None:
    path = cache.path_for("BTC/USDT", "1h", tmp_path)
    assert path.name == "BTC-USDT_1h.parquet"


def test_ttl_defaults_by_timeframe() -> None:
    assert cache.ttl_for("1d") == 720
    assert cache.ttl_for("15m") == 30
    assert cache.ttl_for("3d") == cache.FALLBACK_TTL_MINUTES
    assert cache.ttl_for("1d", {"1d": 5}) == 5


class _FakeAdapter:
    name = "fake"

    def __init__(self) -> None:
        self.calls = 0

    def fetch_ohlcv(self, instrument: Instrument, timeframe: str, limit: int) -> pd.DataFrame:
        self.calls += 1
        return make_frame(max(limit, 10))


def _use_cache_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, enabled: bool = True) -> None:
    monkeypatch.setattr(
        cached_module,
        "load_config",
        lambda: {"cache": {"enabled": enabled, "dir": str(tmp_path)}},
    )
    # 缓存设置本身有 5 秒复用，测试里必须清掉，否则会读到上一个用例的目录
    monkeypatch.setattr(cached_module, "_options", {"at": 0.0, "value": None})


def test_adapter_hits_disk_on_second_call(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _use_cache_dir(monkeypatch, tmp_path)
    inner = _FakeAdapter()
    adapter = CachingAdapter(inner)

    first = adapter.fetch_ohlcv(INSTRUMENT, "1d", 100)
    second = adapter.fetch_ohlcv(INSTRUMENT, "1d", 100)

    assert inner.calls == 1
    assert len(first) == len(second) == 100


def test_bypass_forces_refetch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _use_cache_dir(monkeypatch, tmp_path)
    inner = _FakeAdapter()
    adapter = CachingAdapter(inner)
    adapter.fetch_ohlcv(INSTRUMENT, "1d", 100)

    with cache.bypass():
        adapter.fetch_ohlcv(INSTRUMENT, "1d", 100)

    assert inner.calls == 2


def test_disabled_cache_always_fetches(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _use_cache_dir(monkeypatch, tmp_path, enabled=False)
    inner = _FakeAdapter()
    adapter = CachingAdapter(inner)
    adapter.fetch_ohlcv(INSTRUMENT, "1d", 100)
    adapter.fetch_ohlcv(INSTRUMENT, "1d", 100)
    assert inner.calls == 2
    assert cache.file_count(tmp_path) == 0
