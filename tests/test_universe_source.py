"""全市场数据源测试：清单解析、缓存 TTL、分片与动态分组。"""

from __future__ import annotations

import pytest

from kstock.core import universe_source
from kstock.core.catalog import load_instruments
from kstock.core.models import AssetClass, DataUnavailable, Instrument
from kstock.core.universe_source import (
    CRYPTO_MAJOR_ROWS,
    parse_us_listing,
    slice_instruments,
    us_universe,
)

NASDAQ_SAMPLE = """Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares
AAPL|Apple Inc. - Common Stock|Q|N|N|100|N|N
ABCD|Test Issue Corp - Common Stock|Q|Y|N|100|N|N
BRK.B|Berkshire Hathaway Inc. - Class B Common Stock|N|N|N|100|N|N
File Creation Time: 1222202600:00||||||||
"""

OTHER_SAMPLE = """ACT Symbol|Security Name|Exchange|CUSIP|ETF|Round Lot Size|Test Issue|NASDAQ Symbol
IBM|International Business Machines Corporation Common Stock|N|459200101|N|100|N|IBM
SPY|SPDR S&P 500 ETF Trust|P|78462F103|Y|100|N|SPY
"""


def _sample_rows() -> list[dict[str, str]]:
    return parse_us_listing(NASDAQ_SAMPLE, OTHER_SAMPLE)


def test_parse_us_listing_filters_and_merges() -> None:
    rows = _sample_rows()
    symbols = [row["symbol"] for row in rows]
    # 测试代码（Test Issue=Y）、带点的衍生代码（BRK.B）都要被剔除，表尾说明行不能当数据
    assert symbols == ["AAPL", "IBM", "SPY"]
    assert rows[0]["name"] == "Apple Inc."
    assert all(row["source"] == "yfinance" for row in rows)


def test_us_universe_fetches_and_caches(tmp_path) -> None:
    def fetcher(url: str) -> str:
        return NASDAQ_SAMPLE if "nasdaqlisted" in url else OTHER_SAMPLE

    rows, meta = us_universe(ttl_seconds=3600, cache_dir=tmp_path, fetcher=fetcher)
    assert meta["origin"] == "network"
    assert len(rows) == 3
    assert (tmp_path / "us_all.json").exists()

    def broken(url: str) -> str:  # 缓存新鲜时绝不能联网
        raise AssertionError(f"不应联网: {url}")

    rows2, meta2 = us_universe(ttl_seconds=3600, cache_dir=tmp_path, fetcher=broken)
    assert meta2["origin"] == "cache"
    assert [row["symbol"] for row in rows2] == ["AAPL", "IBM", "SPY"]


def test_us_universe_falls_back_to_stale_cache(tmp_path) -> None:
    universe_source.write_cache("us_all", _sample_rows(), tmp_path)

    def broken(url: str) -> str:
        raise OSError("网络不可达")

    rows, meta = us_universe(ttl_seconds=-1, cache_dir=tmp_path, fetcher=broken)
    assert meta["origin"] == "stale"
    assert meta["warning"]
    assert len(rows) == 3


def test_us_universe_without_cache_and_network_raises(tmp_path) -> None:
    def broken(url: str) -> str:
        raise OSError("网络不可达")

    with pytest.raises(DataUnavailable):
        us_universe(ttl_seconds=3600, cache_dir=tmp_path, fetcher=broken)


def test_slice_instruments() -> None:
    items = [
        Instrument(symbol=f"S{i}", name=f"S{i}", asset_class=AssetClass.EQUITY, source="yfinance", source_symbol=f"S{i}")
        for i in range(250)
    ]

    chunk, meta = slice_instruments(items, 100, 0)
    assert len(chunk) == 100 and meta["offset"] == 0
    assert meta["slice_count"] == 3 and meta["has_more"] is True

    chunk, meta = slice_instruments(items, 100, 200)
    assert len(chunk) == 50 and meta["has_more"] is False

    whole, meta = slice_instruments(items, 0, 0)  # 不分片
    assert len(whole) == 250 and meta["slice_count"] == 1 and meta["has_more"] is False


def test_slice_instruments_offsets_are_clamped() -> None:
    items = [
        Instrument(symbol=f"S{i}", name=f"S{i}", asset_class=AssetClass.EQUITY, source="yfinance", source_symbol=f"S{i}")
        for i in range(10)
    ]
    chunk, meta = slice_instruments(items, 5, 999)
    assert chunk == [] and meta["offset"] == 10 and meta["has_more"] is False


def test_build_dynamic_crypto_and_forex() -> None:
    crypto = universe_source.build_dynamic({}, "crypto_major")
    assert len(crypto) == len(CRYPTO_MAJOR_ROWS)
    assert all(item.asset_class is AssetClass.CRYPTO for item in crypto)
    assert all(item.source == "ccxt" for item in crypto)

    forex = universe_source.build_dynamic({}, "forex_all")
    assert len(forex) == 240  # 16 种货币，含正反向
    assert any(item.symbol == "EURUSD=X" for item in forex)
    assert all(item.asset_class is AssetClass.FOREX for item in forex)
    # 主流直盘/交叉盘排在前面，冷门盘靠后（冷门里有约 20 个 Yahoo 没数据）
    assert forex[0].symbol == "USDEUR=X"
    assert all(item.symbol.endswith("=X") for item in forex)


def test_parse_crypto_markets_filters_and_sorts() -> None:
    markets = [
        {"symbol": "BTC/USDT", "base": "BTC", "quote": "USDT", "spot": True, "active": True, "quoteVolume": 900.0},
        {"symbol": "ETH/USDT", "base": "ETH", "quote": "USDT", "spot": True, "active": True, "quoteVolume": 1200.0},
        # 杠杆代币、非 USDT 计价、下架、合约，全部剔除
        {"symbol": "BTCUP/USDT", "base": "BTCUP", "quote": "USDT", "spot": True, "active": True, "quoteVolume": 10.0},
        {"symbol": "ETH3L/USDT", "base": "ETH3L", "quote": "USDT", "spot": True, "active": True, "quoteVolume": 10.0},
        {"symbol": "BTC/USDC", "base": "BTC", "quote": "USDC", "spot": True, "active": True, "quoteVolume": 5000.0},
        # 稳定币对成交额第一但没波动，进池只是浪费请求
        {"symbol": "USDC/USDT", "base": "USDC", "quote": "USDT", "spot": True, "active": True, "quoteVolume": 99999.0},
        {"symbol": "OLD/USDT", "base": "OLD", "quote": "USDT", "spot": True, "active": False, "quoteVolume": 800.0},
        {"symbol": "BTC/USDT:USDT", "base": "BTC", "quote": "USDT", "spot": False, "active": True, "quoteVolume": 9999.0},
    ]
    rows = universe_source.parse_crypto_markets(markets)
    # 按 24h 成交额从高到低，成交额高的先扫
    assert [row["symbol"] for row in rows] == ["ETH/USDT", "BTC/USDT"]
    assert rows[0]["source"] == "ccxt" and rows[0]["name"] == "ETH"


def test_crypto_all_universe_caches_listing(tmp_path) -> None:
    def provider() -> list[dict]:
        return [
            {"symbol": "SOL/USDT", "base": "SOL", "quote": "USDT", "spot": True, "active": True, "quoteVolume": 5.0}
        ]

    rows, meta = universe_source.crypto_all_universe(ttl_seconds=3600, cache_dir=tmp_path, provider=provider)
    assert meta["origin"] == "network" and [row["symbol"] for row in rows] == ["SOL/USDT"]
    assert (tmp_path / "crypto_all.json").exists()

    def broken() -> list[dict]:
        raise AssertionError("缓存新鲜时不应再连交易所")

    rows2, meta2 = universe_source.crypto_all_universe(ttl_seconds=3600, cache_dir=tmp_path, provider=broken)
    assert meta2["origin"] == "cache" and len(rows2) == 1


def test_unknown_dynamic_market_raises() -> None:
    with pytest.raises(ValueError):
        universe_source.build_dynamic({}, "hk_all")


def test_load_instruments_supports_dynamic(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(universe_source, "CACHE_DIR", tmp_path)
    universe_source.write_cache("us_all", _sample_rows(), tmp_path)

    instruments = load_instruments({}, "us_all")
    assert [item.symbol for item in instruments] == ["AAPL", "IBM", "SPY"]

    crypto = load_instruments({}, "crypto_major")
    assert len(crypto) == len(CRYPTO_MAJOR_ROWS)


def test_describe_dynamic_without_cache_does_not_network(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(universe_source, "CACHE_DIR", tmp_path)

    def broken(url: str) -> str:
        raise AssertionError(f"describe_dynamic 不应联网: {url}")

    monkeypatch.setattr(universe_source, "_http_get", broken)
    groups = {group["key"]: group for group in universe_source.describe_dynamic({})}
    assert groups["us_all"]["count"] == 0
    assert groups["us_all"]["dynamic"] is True
    assert groups["crypto_major"]["count"] == len(CRYPTO_MAJOR_ROWS)
    # 加密全市场没缓存时只报 0，不能顺手联网
    assert groups["crypto_all"]["count"] == 0 and groups["crypto_all"]["dynamic"] is True
    assert groups["forex_all"]["count"] == 240


def test_lookup_instrument_reads_cache(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(universe_source, "CACHE_DIR", tmp_path)
    universe_source.write_cache("us_all", _sample_rows(), tmp_path)

    found = universe_source.lookup_instrument("aapl")
    assert found is not None and found.symbol == "AAPL"
    assert found.asset_class is AssetClass.EQUITY

    assert universe_source.lookup_instrument("ZZZZ") is None
