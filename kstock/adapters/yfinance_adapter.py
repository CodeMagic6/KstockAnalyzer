"""yfinance 适配器：美股、期货（GC=F/CL=F 等）、外汇（EURUSD=X）与指数。

优先走 Yahoo 直连 chart API（稳定、不受 crumb 限流影响），
失败时再尝试 yfinance 官方库作为兜底。
"""

from __future__ import annotations

import pandas as pd

from ..core.models import DataUnavailable, Instrument, normalize_ohlcv
from . import yahoo


class YFinanceAdapter:
    name = "yfinance"

    def fetch_ohlcv(self, instrument: Instrument, timeframe: str, limit: int) -> pd.DataFrame:
        try:
            df = yahoo.fetch_chart(instrument.source_symbol, timeframe)
            return df.tail(limit)
        except DataUnavailable as first_error:
            # 代码失效/周期不支持：再走一遍 yfinance 库也还是同样的结果，白等一轮
            if first_error.kind in ("not_found", "unsupported"):
                raise
            fallback = self._try_library(instrument, timeframe, limit)
            if fallback is not None:
                return fallback
            raise DataUnavailable(
                f"{instrument.symbol}: {first_error}（yfinance 兜底同样失败）",
                kind=first_error.kind,
            ) from None

    @staticmethod
    def _try_library(instrument: Instrument, timeframe: str, limit: int) -> pd.DataFrame | None:
        """yfinance 库兜底；返回 None 表示也失败。"""
        try:
            import yfinance as yf

            period = {
                "1d": "3y",
                "4h": "180d",
                "1h": "180d",
                "30m": "60d",
                "15m": "30d",
                "1wk": "10y",
                "1mo": "max",
                "1y": "max",
            }[timeframe]
            interval = {
                "1d": "1d",
                "4h": "1h",
                "1h": "1h",
                "30m": "30m",
                "15m": "15m",
                "1wk": "1wk",
                "1mo": "1mo",
                "1y": "1mo",
            }[timeframe]
            raw = yf.Ticker(instrument.source_symbol).history(
                period=period, interval=interval, auto_adjust=False, actions=False
            )
            if raw is None or len(raw) == 0:
                return None
            df = normalize_ohlcv(raw)
            if timeframe == "4h":
                df = yahoo.resample_timeframe(df, "4h")
            elif timeframe == "1y":
                df = yahoo.resample_timeframe(df, "YE")
            return df.tail(limit)
        except Exception:
            return None
