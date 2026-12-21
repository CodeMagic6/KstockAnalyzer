"""数据适配器统一接口。"""

from __future__ import annotations

from typing import Protocol

import pandas as pd

from ..core.models import Instrument


class DataAdapter(Protocol):
    """所有数据源都要实现的方法。返回值必须是 normalize_ohlcv 规整后的表。"""

    name: str

    def fetch_ohlcv(self, instrument: Instrument, timeframe: str, limit: int) -> pd.DataFrame:
        ...
