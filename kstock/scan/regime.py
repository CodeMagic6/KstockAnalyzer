"""Regime 过滤：先判行情状态，再决定用趋势还是突破逻辑。

来源思路：HyperLiquid-Scanner 的 regime filter + 经典 ADX/ATR 判定。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..core.models import Regime
from .factors import Features


@dataclass
class RegimeResult:
    regime: str
    adx: float
    atr_pct: float
    atr_percentile: float
    slope: float
    reason: str

    @property
    def is_trend(self) -> bool:
        return self.regime in (Regime.TREND_UP.value, Regime.TREND_DOWN.value)


def classify(features: Features, params: dict[str, Any]) -> RegimeResult:
    """判定行情状态。

    顺序很重要：强趋势优先于高波动，因为“高波动 + 强趋势”依然可交易；
    只有无趋势但波动异常放大时才归为 high_vol 并禁止开仓。
    """
    adx_threshold = params["adx_trend_threshold"]
    high_vol_threshold = params["high_vol_percentile"]

    bullish = (
        features.close > features.ema_slow
        and features.ema_fast > features.ema_slow
        and features.slope > 0
    )
    bearish = (
        features.close < features.ema_slow
        and features.ema_fast < features.ema_slow
        and features.slope < 0
    )

    if features.adx >= adx_threshold and bullish:
        regime, reason = Regime.TREND_UP, f"ADX {features.adx:.1f} 且均线多头 + 斜率向上"
    elif features.adx >= adx_threshold and bearish:
        regime, reason = Regime.TREND_DOWN, f"ADX {features.adx:.1f} 且均线空头 + 斜率向下"
    elif features.atr_percentile >= high_vol_threshold:
        regime, reason = (
            Regime.HIGH_VOL,
            f"ATR 分位 {features.atr_percentile:.2f} 超过 {high_vol_threshold:.2f}",
        )
    else:
        regime, reason = (
            Regime.RANGE,
            f"ADX {features.adx:.1f} 低于 {adx_threshold:.0f}，趋势不足",
        )

    return RegimeResult(
        regime=regime.value,
        adx=features.adx,
        atr_pct=features.atr_pct,
        atr_percentile=features.atr_percentile,
        slope=features.slope,
        reason=reason,
    )
