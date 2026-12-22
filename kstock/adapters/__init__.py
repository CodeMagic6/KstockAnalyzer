"""适配器路由：按 Instrument.source 选择数据源。"""

from __future__ import annotations

from ..core.models import DataUnavailable, Instrument
from .base import DataAdapter
from .cached import CachingAdapter
from .ccxt_adapter import CcxtAdapter
from .mt5_adapter import MT5Adapter
from .yfinance_adapter import YFinanceAdapter

_ADAPTERS: dict[str, DataAdapter] = {
    "yfinance": YFinanceAdapter(),
    "ccxt": CcxtAdapter(),
    "mt5": MT5Adapter(),
}
# 统一套一层本地 parquet 缓存：重启/换池不必重新拉，强制刷新时自动绕过
_CACHED: dict[str, CachingAdapter] = {
    name: CachingAdapter(adapter) for name, adapter in _ADAPTERS.items()
}


def get_adapter(instrument: Instrument) -> DataAdapter:
    try:
        return _CACHED[instrument.source]
    except KeyError:
        raise DataUnavailable(
            f"未知数据源 {instrument.source}，可用: {sorted(_ADAPTERS)}"
        ) from None
