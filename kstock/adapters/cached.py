"""带本地 parquet 缓存的数据源包装：命中就直接读盘，没命中再请求并落盘。"""

from __future__ import annotations

import time
from typing import Any

import pandas as pd

from .. import cache
from ..config import load_config
from ..core.models import Instrument

OPTIONS_TTL_SECONDS = 5.0  # 缓存设置的复用时间：够热更新，又不至于每个标的都去读一遍 YAML
_options: dict[str, Any] = {"at": 0.0, "value": None}


class CachingAdapter:
    """把任意 DataAdapter 包一层磁盘缓存。

    每次抓取都读一次配置的话，全市场几千个标的就要读几千遍 YAML，
    所以设置本身也做 5 秒复用；界面上改「启用本地行情缓存」最多 5 秒后生效，不用重启服务。
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.name = getattr(inner, "name", "cached")

    def fetch_ohlcv(self, instrument: Instrument, timeframe: str, limit: int) -> pd.DataFrame:
        options = _cache_options()
        if not options["enabled"] or cache.is_bypassed():
            return self._inner.fetch_ohlcv(instrument, timeframe, limit)
        ttl = cache.ttl_for(timeframe, options["ttl_minutes"])
        hit = cache.load(instrument.symbol, timeframe, int(limit), ttl, options["dir"])
        if hit is not None:
            return hit
        frame = self._inner.fetch_ohlcv(instrument, timeframe, limit)
        cache.store(instrument.symbol, timeframe, frame, options["dir"])
        return frame


def _cache_options() -> dict[str, Any]:
    """从配置里取缓存设置，缺项回落默认值（结果复用几秒）。"""
    now = time.time()
    if _options["value"] is not None and now - float(_options["at"]) < OPTIONS_TTL_SECONDS:
        return _options["value"]
    try:
        section = load_config().get("cache") or {}
    except Exception:  # 配置文件坏了不该拖垮取数：退回默认（开启 + 默认目录）
        section = {}
    if not isinstance(section, dict):
        section = {}
    ttl_table = section.get("ttl_minutes")
    value = {
        "enabled": bool(section.get("enabled", True)),
        "dir": section.get("dir") or None,
        "ttl_minutes": ttl_table if isinstance(ttl_table, dict) else None,
    }
    _options.update({"at": now, "value": value})
    return value
