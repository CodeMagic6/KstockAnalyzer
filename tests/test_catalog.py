"""标的目录与数据规整测试。"""

from __future__ import annotations

import pandas as pd
import pytest

from kstock.core.catalog import (
    BUILTIN_UNIVERSE,
    available_markets,
    enabled_markets,
    futures_category,
    load_instruments,
    resolve_markets,
)
from kstock.core.models import AssetClass, DataUnavailable, Instrument, normalize_ohlcv


def test_resolve_markets_all() -> None:
    assert resolve_markets("all") == ["us", "futures", "forex", "crypto"]


def test_futures_switch_hides_market() -> None:
    """设置里关掉期货后：不再出现在市场列表、扫 all 时也不拉期货，直接点名期货会报错。"""
    closed = {"scan": {"enable_futures": False}}
    assert "futures" not in enabled_markets(closed)
    assert resolve_markets("all", closed) == ["us", "forex", "crypto"]
    assert "futures" not in available_markets(config=closed)
    with pytest.raises(ValueError):
        resolve_markets("futures", closed)
    # 其余市场不受影响，且默认（不写这个键）仍然包含期货
    assert "forex" in enabled_markets(closed)
    assert resolve_markets("all") == ["us", "futures", "forex", "crypto"]


def test_futures_category_filter() -> None:
    """只勾贵金属+能源时，期货池里不该出现棉花白糖；留空仍按全部处理。"""
    cfg = {"scan": {"futures_categories": ["metals", "energy"]}}
    picked = load_instruments(cfg, "futures")
    assert picked
    assert {futures_category(item.symbol) for item in picked} == {"metals", "energy"}
    symbols = {item.symbol for item in picked}
    assert "GC=F" in symbols and "CL=F" in symbols
    assert not symbols & {"CT=F", "SB=F", "KC=F", "LE=F"}

    # 扫「全部市场」时同样生效
    mixed = {item.symbol for item in load_instruments(cfg, "all")}
    assert "GC=F" in mixed and "CT=F" not in mixed
    # 空列表 = 全部（与告警阶段「留空=全部」的约定一致）
    assert len(load_instruments({"scan": {"futures_categories": []}}, "futures")) == len(
        load_instruments({"scan": {}}, "futures")
    )
    assert futures_category("XX=F") == "other"


def test_futures_switch_removes_from_scan_pool() -> None:
    closed = {"scan": {"enable_futures": False}}
    instruments = load_instruments(closed, "all")
    assert instruments and all(item.asset_class is not AssetClass.FUTURES for item in instruments)


def test_resolve_markets_invalid() -> None:
    with pytest.raises(ValueError):
        resolve_markets("hk")


def test_load_instruments_builtin() -> None:
    instruments = load_instruments({}, "all")
    total = sum(len(rows) for rows in BUILTIN_UNIVERSE.values())
    assert len(instruments) == total
    assert {i.asset_class for i in instruments} == {
        AssetClass.EQUITY,
        AssetClass.FUTURES,
        AssetClass.FOREX,
        AssetClass.CRYPTO,
    }


def test_crypto_defaults_to_ccxt() -> None:
    crypto = load_instruments({}, "crypto")
    assert all(item.source == "ccxt" for item in crypto if item.symbol in {"BTC/USDT", "ETH/USDT"})


def test_instrument_from_dict_defaults() -> None:
    instrument = Instrument.from_dict({"symbol": "AAPL"}, AssetClass.EQUITY)
    assert instrument.source == "yfinance"
    assert instrument.source_symbol == "AAPL"
    assert instrument.to_dict()["asset_class"] == "equity"


def test_normalize_ohlcv_handles_case_and_tz() -> None:
    raw = pd.DataFrame(
        {
            "Open": [1.0, 2.0],
            "High": [1.2, 2.2],
            "Low": [0.9, 1.9],
            "Close": [1.1, 2.1],
            "Volume": [10, 20],
        },
        index=pd.to_datetime(["2024-01-02 10:00", "2024-01-01 10:00"]).tz_localize("Asia/Shanghai"),
    )
    out = normalize_ohlcv(raw)
    assert list(out.columns) == ["open", "high", "low", "close", "volume"]
    assert out.index.is_monotonic_increasing
    assert out.index.tz is None


def test_normalize_ohlcv_rejects_empty() -> None:
    with pytest.raises(DataUnavailable):
        normalize_ohlcv(pd.DataFrame())
