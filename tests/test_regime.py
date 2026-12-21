"""Regime 判定测试：直接构造因子快照，保证确定性。"""

from __future__ import annotations

from kstock.core.models import Regime
from kstock.scan.factors import Features
from kstock.scan.regime import classify


def make_features(**overrides: float) -> Features:
    base = dict(
        bars=320,
        close=110.0,
        ema_fast=108.0,
        ema_slow=104.0,
        ema_trend=98.0,
        rsi=62.0,
        atr=2.0,
        atr_pct=0.018,
        atr_percentile=0.5,
        adx=32.0,
        macd_hist=0.4,
        donchian_upper=112.0,
        donchian_lower=100.0,
        volume_ratio=1.3,
        slope=0.0009,
    )
    base.update(overrides)
    return Features(**base)


def test_trend_up(params: dict) -> None:
    result = classify(make_features(), params)
    assert result.regime == Regime.TREND_UP.value
    assert result.is_trend


def test_trend_down(params: dict) -> None:
    features = make_features(
        close=90.0,
        ema_fast=92.0,
        ema_slow=96.0,
        ema_trend=102.0,
        slope=-0.0009,
        macd_hist=-0.4,
    )
    result = classify(features, params)
    assert result.regime == Regime.TREND_DOWN.value


def test_range_when_adx_low(params: dict) -> None:
    result = classify(make_features(adx=15.0), params)
    assert result.regime == Regime.RANGE.value


def test_high_vol_when_atr_spikes(params: dict) -> None:
    features = make_features(
        adx=18.0,
        atr_percentile=0.95,
        ema_fast=100.0,
        ema_slow=101.0,
        close=100.5,
        slope=0.0,
    )
    result = classify(features, params)
    assert result.regime == Regime.HIGH_VOL.value


def test_strong_trend_beats_high_vol(params: dict) -> None:
    """高波动但强趋势时依然按趋势处理，不能错过主升浪。"""
    result = classify(make_features(atr_percentile=0.95), params)
    assert result.regime == Regime.TREND_UP.value
