"""标的目录：把配置里的市场分组解析成 Instrument 列表。"""

from __future__ import annotations

from typing import Any

from . import universe_source
from .models import AssetClass, Instrument

# 市场分组 -> 资产类别
MARKET_ASSET_CLASS: dict[str, AssetClass] = {
    "us": AssetClass.EQUITY,
    "futures": AssetClass.FUTURES,
    "forex": AssetClass.FOREX,
    "crypto": AssetClass.CRYPTO,
}

# 配置文件缺失时的兜底标的池，保证开箱即用
BUILTIN_UNIVERSE: dict[str, list[dict[str, str]]] = {
    "us": [
        {"symbol": "AAPL", "name": "Apple"},
        {"symbol": "NVDA", "name": "NVIDIA"},
        {"symbol": "MSFT", "name": "Microsoft"},
        {"symbol": "AMZN", "name": "Amazon"},
        {"symbol": "META", "name": "Meta Platforms"},
        {"symbol": "GOOGL", "name": "Alphabet"},
        {"symbol": "TSLA", "name": "Tesla"},
        {"symbol": "AMD", "name": "AMD"},
    ],
    "futures": [
        {"symbol": "GC=F", "name": "COMEX 黄金"},
        {"symbol": "SI=F", "name": "COMEX 白银"},
        {"symbol": "CL=F", "name": "WTI 原油"},
        {"symbol": "BZ=F", "name": "布伦特原油"},
        {"symbol": "HG=F", "name": "COMEX 铜"},
        {"symbol": "NG=F", "name": "天然气"},
    ],
    "forex": [
        {"symbol": "EURUSD=X", "name": "欧元/美元"},
        {"symbol": "USDJPY=X", "name": "美元/日元"},
        {"symbol": "GBPUSD=X", "name": "英镑/美元"},
        {"symbol": "AUDUSD=X", "name": "澳元/美元"},
        {"symbol": "DX-Y.NYB", "name": "美元指数"},
    ],
    "crypto": [
        {"symbol": "BTC/USDT", "name": "比特币", "source": "ccxt"},
        {"symbol": "ETH/USDT", "name": "以太坊", "source": "ccxt"},
        {"symbol": "SOL/USDT", "name": "Solana", "source": "ccxt"},
        {"symbol": "BNB/USDT", "name": "BNB", "source": "ccxt"},
        {"symbol": "XRP/USDT", "name": "XRP", "source": "ccxt"},
    ],
}


def enabled_markets(config: dict[str, Any] | None = None) -> list[str]:
    """按设置里的市场开关过滤（目前只有期货可以关掉，不想看期货就关掉它）。

    关掉之后：「全部市场」扫描不再拉期货、市场下拉里也不再出现期货分组，
    已缓存的期货行情文件不受影响（再打开就能直接用）。
    """
    scan = (config or {}).get("scan") or {}
    markets = list(MARKET_ASSET_CLASS)
    if not bool(scan.get("enable_futures", True)):
        markets = [market for market in markets if market != "futures"]
    return markets


def available_markets(
    include_dynamic: bool = False, config: dict[str, Any] | None = None
) -> list[str]:
    """静态市场分组；include_dynamic=True 时带上全市场动态池（会联网/读缓存）。"""
    markets = enabled_markets(config)
    if include_dynamic:
        markets.extend(universe_source.DYNAMIC_MARKETS)
    return markets


def resolve_markets(market: str, config: dict[str, Any] | None = None) -> list[str]:
    """支持 all、单市场与动态分组，返回市场分组列表。"""
    key = market.strip().lower()
    if key == "all":
        return enabled_markets(config)
    if key in universe_source.DYNAMIC_MARKETS:
        return [key]
    if key not in MARKET_ASSET_CLASS:
        raise ValueError(
            f"未知市场分组: {market}，可选: all/{'/'.join(MARKET_ASSET_CLASS)}"
            f"/{'/'.join(universe_source.DYNAMIC_MARKETS)}"
        )
    if key not in enabled_markets(config):
        raise ValueError(f"市场分组 {key} 已在设置里关闭（设置 → 扫描 → 期货）")
    return [key]


def load_instruments(config: dict[str, Any], market: str) -> list[Instrument]:
    """按市场分组构建标的列表；配置缺失时回落到内置标的池。

    动态分组（美股全市场 / 加密主流币 / 外汇全组合）由 universe_source 提供，
    其中美股全市场要读清单缓存，无缓存且联网失败时抛 DataUnavailable。
    """
    key = market.strip().lower()
    if key in universe_source.DYNAMIC_MARKETS:
        return universe_source.build_dynamic(config, key)

    configured = config.get("universe") or {}
    instruments: list[Instrument] = []
    for group in resolve_markets(market, config):
        asset_class = MARKET_ASSET_CLASS[group]
        rows = configured.get(group) or BUILTIN_UNIVERSE.get(group, [])
        for row in rows:
            instruments.append(Instrument.from_dict(row, asset_class))
    return instruments
