"""技术因子库：纯函数，输入 OHLCV，输出指标序列/标量，方便单测与复用。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
import pandas as pd

from ..core.models import DataUnavailable


def sma(series: pd.Series, window: int) -> pd.Series:
    return series.rolling(window, min_periods=window).mean()


def ema(series: pd.Series, window: int) -> pd.Series:
    return series.ewm(span=window, adjust=False, min_periods=window).mean()


def rsi(close: pd.Series, window: int = 14) -> pd.Series:
    """Wilder RSI。无下跌时取 100，完全横盘取 50，避免被 NaN 吞掉。"""
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1 / window, adjust=False, min_periods=window).mean()
    avg_loss = loss.ewm(alpha=1 / window, adjust=False, min_periods=window).mean()

    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    values = 100.0 - 100.0 / (1.0 + rs)
    values = values.mask((avg_loss <= 0.0) & (avg_gain > 0.0), 100.0)
    values = values.mask((avg_loss <= 0.0) & (avg_gain <= 0.0), 50.0)
    return values.fillna(50.0)


def true_range(df: pd.DataFrame) -> pd.Series:
    prev_close = df["close"].shift(1)
    ranges = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    )
    return ranges.max(axis=1)


def atr(df: pd.DataFrame, window: int = 14) -> pd.Series:
    return true_range(df).ewm(alpha=1 / window, adjust=False, min_periods=window).mean()


def adx(df: pd.DataFrame, window: int = 14) -> pd.Series:
    """Wilder ADX，衡量趋势强度（不判方向）。"""
    up_move = df["high"].diff()
    down_move = -df["low"].diff()
    plus_dm = pd.Series(
        np.where((up_move > down_move) & (up_move > 0), up_move, 0.0), index=df.index
    )
    minus_dm = pd.Series(
        np.where((down_move > up_move) & (down_move > 0), down_move, 0.0), index=df.index
    )

    atr_series = atr(df, window).replace(0.0, np.nan)
    plus_di = 100.0 * plus_dm.ewm(alpha=1 / window, adjust=False, min_periods=window).mean() / atr_series
    minus_di = 100.0 * minus_dm.ewm(alpha=1 / window, adjust=False, min_periods=window).mean() / atr_series

    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    return dx.ewm(alpha=1 / window, adjust=False, min_periods=window).mean()


def macd(
    close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9
) -> tuple[pd.Series, pd.Series]:
    macd_line = ema(close, fast) - ema(close, slow)
    signal_line = macd_line.ewm(span=signal, adjust=False).mean()
    return macd_line, macd_line - signal_line


def donchian(df: pd.DataFrame, window: int = 20) -> tuple[pd.Series, pd.Series]:
    """唐奇安通道：使用前 window 根（不含当前），避免当前价自我突破。"""
    upper = df["high"].rolling(window, min_periods=window).max().shift(1)
    lower = df["low"].rolling(window, min_periods=window).min().shift(1)
    return upper, lower


def volume_ratio(volume: pd.Series, window: int = 20) -> pd.Series:
    baseline = volume.rolling(window, min_periods=window).mean().replace(0.0, np.nan)
    return (volume / baseline).fillna(1.0)


def normalized_slope(series: pd.Series, window: int = 20) -> pd.Series:
    """归一化斜率：(今值 - N 根前值) / (N * N 根前值)，单位是“每根涨跌比例”。"""
    base = series.shift(window).replace(0.0, np.nan)
    return ((series - base) / (window * base)).fillna(0.0)


def percentile_rank(series: pd.Series, window: int = 252) -> float:
    """当前值在最近 window 根内的分位（0~1）。"""
    clean = series.dropna()
    if len(clean) == 0:
        return 0.5
    window_data = clean.tail(window)
    return float((window_data <= window_data.iloc[-1]).mean())


@dataclass
class Features:
    """单标的的最新因子快照。"""

    bars: int
    close: float
    ema_fast: float
    ema_slow: float
    ema_trend: float
    rsi: float
    atr: float
    atr_pct: float
    atr_percentile: float
    adx: float
    macd_hist: float
    donchian_upper: float
    donchian_lower: float
    volume_ratio: float
    slope: float

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_features(df: pd.DataFrame, params: dict[str, Any]) -> Features:
    """把 OHLCV 压成一行因子快照。数据不足时抛 DataUnavailable。"""
    needed = max(params["ema_trend"], params["donchian_window"], params["adx_window"]) + 5
    if len(df) < needed:
        raise DataUnavailable(f"K 线不足：需要至少 {needed} 根，实际 {len(df)} 根")

    close = df["close"]
    ema_fast = ema(close, params["ema_fast"])
    ema_slow = ema(close, params["ema_slow"])
    ema_trend = ema(close, params["ema_trend"])
    atr_series = atr(df, params["atr_window"])
    upper, lower = donchian(df, params["donchian_window"])
    _, macd_hist = macd(close)

    last = -1
    close_last = float(close.iloc[last])
    atr_last = float(atr_series.iloc[last])

    values = {
        "ema_fast": float(ema_fast.iloc[last]),
        "ema_slow": float(ema_slow.iloc[last]),
        "ema_trend": float(ema_trend.iloc[last]),
        "adx": float(adx(df, params["adx_window"]).iloc[last]),
        "donchian_upper": float(upper.iloc[last]),
        "donchian_lower": float(lower.iloc[last]),
    }
    if any(np.isnan(v) for v in values.values()) or np.isnan(atr_last):
        raise DataUnavailable("指标计算结果含空值，请增加 lookback")

    return Features(
        bars=len(df),
        close=close_last,
        ema_fast=values["ema_fast"],
        ema_slow=values["ema_slow"],
        ema_trend=values["ema_trend"],
        rsi=float(rsi(close, params["rsi_window"]).iloc[last]),
        atr=atr_last,
        atr_pct=atr_last / close_last if close_last else 0.0,
        atr_percentile=percentile_rank(atr_series / close),
        adx=values["adx"],
        macd_hist=float(macd_hist.iloc[last]),
        donchian_upper=values["donchian_upper"],
        donchian_lower=values["donchian_lower"],
        volume_ratio=float(volume_ratio(df["volume"], params["volume_window"]).iloc[last]),
        slope=float(
            normalized_slope(ema_slow, min(20, params["ema_slow"])).iloc[last]
        ),
    )
