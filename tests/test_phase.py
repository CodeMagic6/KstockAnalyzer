"""波段阶段识别测试：筑底、突破初期、趋势末段三条路径。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from kstock.scan.factors import Features, compute_features
from kstock.scan.phase import classify_phase


def _frame(closes: np.ndarray) -> pd.DataFrame:
    index = pd.date_range("2023-01-02", periods=len(closes), freq="D")
    close = pd.Series(np.asarray(closes, dtype="float64"), index=index)
    open_ = close.shift(1).fillna(close.iloc[0])
    body_high = pd.concat([open_, close], axis=1).max(axis=1)
    body_low = pd.concat([open_, close], axis=1).min(axis=1)
    return pd.DataFrame(
        {
            "open": open_,
            "high": body_high * 1.002,
            "low": body_low * 0.998,
            "close": close,
            "volume": pd.Series(1_000_000.0, index=index),
        }
    )


def _walk_then_base(jump: float, bars: int = 320, base_bars: int = 60) -> pd.DataFrame:
    """先随机游走，再横盘筑底；jump 给最后一根制造突破。"""
    rng = np.random.default_rng(11)
    walk = 100.0 + np.cumsum(rng.normal(0.0, 0.8, bars - base_bars))
    base = walk[-1] + rng.normal(0.0, 0.4, base_bars)
    base[-1] = base[-2] * (1 + jump)
    return _frame(np.concatenate([walk, base]))


def test_base_phase_detected(params: dict) -> None:
    df = _walk_then_base(jump=0.0)
    result = classify_phase(df, compute_features(df, params), params)
    assert result.phase == "base"
    assert result.score >= 60
    assert any("箱体" in reason for reason in result.reasons)


def test_breakout_phase_detected(params: dict) -> None:
    df = _walk_then_base(jump=0.06)
    result = classify_phase(df, compute_features(df, params), params)
    assert result.phase == "breakout"
    assert result.score >= 90
    assert any("上破" in reason for reason in result.reasons)


def test_extended_phase_on_mature_uptrend(uptrend_df: pd.DataFrame, params: dict) -> None:
    """已经涨了很久、远离 EMA200 的品种应判为趋势末段。"""
    result = classify_phase(uptrend_df, compute_features(uptrend_df, params), params)
    assert result.phase == "extended"
    assert result.score < 40


def test_low_volatility_downtrend_is_not_base(uptrend_df: pd.DataFrame, params: dict) -> None:
    """外汇式低波动单边下跌：60 根振幅按价格看很小，但按 ATR 看并不收敛，不能判成箱体。"""
    rng = np.random.default_rng(3)
    steps = np.full(320, -0.0005) + rng.normal(0.0, 0.0002, 320)
    df = _frame(100.0 * np.cumprod(1.0 + steps))

    result = classify_phase(df, compute_features(df, params), params)
    assert result.phase != "base"
    assert result.phase in {"trend", "extended"}


def test_phase_never_raises_on_short_history(params: dict) -> None:
    df = _frame(np.linspace(100.0, 110.0, 30))
    features = Features(
        bars=30,
        close=110.0,
        ema_fast=108.0,
        ema_slow=105.0,
        ema_trend=101.0,
        rsi=65.0,
        atr=1.0,
        atr_pct=0.01,
        atr_percentile=0.5,
        adx=28.0,
        macd_hist=0.2,
        donchian_upper=110.0,
        donchian_lower=102.0,
        volume_ratio=1.0,
        slope=0.0005,
    )
    result = classify_phase(df, features, params)
    assert result.phase in {"base", "breakout", "trend", "extended"}
