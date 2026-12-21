"""CCXT 适配器：一套接口打通所有加密交易所。

按候选交易所顺序做故障切换，任何一家被墙/限流都能自动降级。
"""

from __future__ import annotations

import pandas as pd

from ..core.models import DataUnavailable, Instrument, normalize_ohlcv

# 候选交易所：按可用性依次尝试
_EXCHANGE_CANDIDATES = ("binance", "okx", "bybit", "kucoin")

# 本项目周期 -> ccxt 周期；年线用月线重采样
_CCXT_TIMEFRAMES: dict[str, str] = {
    "1wk": "1w",
    "1mo": "1M",
    "1y": "1M",
}


class CcxtAdapter:
    name = "ccxt"

    def __init__(self) -> None:
        self._exchange = None
        self._exchange_id: str | None = None
        self._exchange_failed = False

    def _get_exchange(self):
        if self._exchange is not None:
            return self._exchange
        if self._exchange_failed:
            # 已经确认全挂，后续标的直接走兜底，避免每个标的重试一遍浪费时间
            raise DataUnavailable("加密交易所均不可用（本次运行已跳过重试）")

        try:
            import ccxt
        except ImportError as exc:
            raise DataUnavailable("未安装 ccxt，请先 pip install ccxt") from exc

        errors: list[str] = []
        for exchange_id in _EXCHANGE_CANDIDATES:
            try:
                exchange = getattr(ccxt, exchange_id)({"enableRateLimit": True, "timeout": 8000})
                exchange.load_markets()
                self._exchange = exchange
                self._exchange_id = exchange_id
                return exchange
            except Exception as exc:  # 换下一家
                errors.append(f"{exchange_id}: {exc}")

        self._exchange_failed = True
        raise DataUnavailable("所有加密交易所均不可用: " + "; ".join(errors[:2]))

    def fetch_ohlcv(self, instrument: Instrument, timeframe: str, limit: int) -> pd.DataFrame:
        try:
            exchange = self._get_exchange()
        except DataUnavailable as exchange_error:
            # 交易所全挂时用 Yahoo 的 BTC-USD 等代码兜底，保证扫描不中断
            return self._yahoo_fallback(instrument, timeframe, limit, exchange_error)

        ccxt_timeframe = _CCXT_TIMEFRAMES.get(timeframe, timeframe)
        try:
            rows = exchange.fetch_ohlcv(
                instrument.source_symbol, timeframe=ccxt_timeframe, limit=limit
            )
        except Exception as exc:
            return self._yahoo_fallback(
                instrument, timeframe, limit, DataUnavailable(f"{self._exchange_id}: {exc}")
            )

        if not rows:
            raise DataUnavailable(f"{instrument.symbol} 无行情数据")

        df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
        df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
        df = df.set_index("ts")
        df = normalize_ohlcv(df)
        if timeframe == "1y":
            from . import yahoo

            df = yahoo.resample_timeframe(df, "YE")
        return df

    @staticmethod
    def _to_yahoo_symbol(symbol: str) -> str:
        """把交易所代码转成 Yahoo 代码：BTC/USDT -> BTC-USD。"""
        for quote in ("/USDT", "/USDC", "/BUSD", "/FDUSD", "/TUSD"):
            if symbol.upper().endswith(quote):
                return symbol[: -len(quote)] + "-USD"
        return symbol.replace("/", "-")

    @staticmethod
    def _yahoo_fallback(
        instrument: Instrument, timeframe: str, limit: int, cause: Exception
    ) -> pd.DataFrame:
        from . import yahoo

        fallback_symbol = CcxtAdapter._to_yahoo_symbol(instrument.source_symbol)
        try:
            df = yahoo.fetch_chart(fallback_symbol, timeframe)
            return df.tail(limit)
        except DataUnavailable as exc:
            raise DataUnavailable(
                f"{instrument.symbol} 交易所不可用（{cause}），Yahoo 兜底 {fallback_symbol} 也失败（{exc}）"
            ) from None
