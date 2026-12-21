"""MT5 适配器：外汇、黄金、原油 CFD 的行情与后续执行入口。

MetaTrader5 只能在 Windows 且已登录终端时使用，因此延迟导入，
未安装/未启动时抛出 DataUnavailable 而不是让整个进程崩掉。
"""

from __future__ import annotations

import pandas as pd

from ..core.models import DataUnavailable, Instrument, normalize_ohlcv

_TIMEFRAME_ATTR = {
    "1d": "TIMEFRAME_D1",
    "4h": "TIMEFRAME_H4",
    "1h": "TIMEFRAME_H1",
    "30m": "TIMEFRAME_M30",
    "15m": "TIMEFRAME_M15",
}


class MT5Adapter:
    name = "mt5"

    def __init__(self) -> None:
        self._mt5 = None

    def _client(self):
        if self._mt5 is not None:
            return self._mt5
        try:
            import MetaTrader5 as mt5
        except ImportError as exc:
            raise DataUnavailable(
                "未安装 MetaTrader5，请先 pip install MetaTrader5（仅 Windows）"
            ) from exc
        if not mt5.initialize():
            raise DataUnavailable(f"MT5 终端初始化失败: {mt5.last_error()}")
        self._mt5 = mt5
        return mt5

    def fetch_ohlcv(self, instrument: Instrument, timeframe: str, limit: int) -> pd.DataFrame:
        if timeframe not in _TIMEFRAME_ATTR:
            raise DataUnavailable(f"MT5 不支持周期 {timeframe}")
        mt5 = self._client()
        tf = getattr(mt5, _TIMEFRAME_ATTR[timeframe])

        rates = mt5.copy_rates_from_pos(instrument.source_symbol, tf, 0, limit)
        if rates is None or len(rates) == 0:
            raise DataUnavailable(
                f"{instrument.source_symbol} 无行情，请检查终端是否已添加该品种: {mt5.last_error()}"
            )

        df = pd.DataFrame(rates)
        df["ts"] = pd.to_datetime(df["time"], unit="s", utc=True)
        df = df.set_index("ts")
        return normalize_ohlcv(df)
