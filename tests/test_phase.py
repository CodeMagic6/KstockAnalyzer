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


def _trend_then_breakout(jump: float, last_volume: float) -> pd.DataFrame:
    """先上涨（box 不收敛），横盘一段，最后一根放量破前高：模拟「趋势里直接突破前高」。"""
    rng = np.random.default_rng(7)
    walk = 100.0 + np.cumsum(rng.normal(1.0, 0.6, 200))
    flat = walk[-1] + rng.normal(0.0, 0.3, 25)
    closes = np.concatenate([walk, flat, [flat[-1] * (1 + jump)]])
    frame = _frame(closes)
    volumes = np.full(len(closes), 1_000_000.0)
    volumes[-1] = last_volume
    frame["volume"] = pd.Series(volumes, index=frame.index)
    return frame


def test_standalone_breakout_detected(params: dict) -> None:
    """没有收敛箱体、首次收破前 60 根前高 → 判突破初期，而不是趋势中段。"""
    df = _trend_then_breakout(jump=0.06, last_volume=3_000_000.0)
    result = classify_phase(df, compute_features(df, params), params)
    assert result.phase == "breakout"
    assert any("无箱体收敛" in reason for reason in result.reasons)
    assert 70 <= result.score <= 88


def test_standalone_breakout_can_be_disabled(params: dict) -> None:
    off = {**params, "breakout_standalone": False}
    df = _trend_then_breakout(jump=0.06, last_volume=3_000_000.0)
    result = classify_phase(df, compute_features(df, off), off)
    assert result.phase != "breakout"


def test_continuous_new_high_is_not_breakout(params: dict) -> None:
    """一路连续新高属于趋势/末段，不是突破初期（前一根本身已在极值之外）。"""
    closes = 100.0 * np.cumprod(np.full(320, 1.012))
    df = _frame(closes)
    df["volume"] = pd.Series(np.full(len(closes), 3_000_000.0), index=df.index)
    result = classify_phase(df, compute_features(df, params), params)
    assert result.phase != "breakout"


def test_standalone_breakout_needs_volume(params: dict) -> None:
    """突破那根没有放量（量比 < 阈值）时不算独立突破。"""
    df = _trend_then_breakout(jump=0.06, last_volume=1_000_000.0)
    result = classify_phase(df, compute_features(df, params), params)
    assert result.phase != "breakout"


def test_low_volatility_downtrend_is_not_base(uptrend_df: pd.DataFrame, params: dict) -> None:
    """外汇式低波动单边下跌：60 根振幅按价格看很小，但按 ATR 看并不收敛，不能判成箱体。"""
    rng = np.random.default_rng(3)
    steps = np.full(320, -0.0005) + rng.normal(0.0, 0.0002, 320)
    df = _frame(100.0 * np.cumprod(1.0 + steps))

    result = classify_phase(df, compute_features(df, params), params)
    assert result.phase != "base"
    # 一路跌到区间下沿，按新口径算潜在反转（不再当趋势中段追空）
    assert result.phase in {"trend", "extended", "reversal"}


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


def test_downtrend_at_range_low_is_reversal(params: dict) -> None:
    """空头趋势但已跌到区间下沿：不该算趋势中段/末段，应判潜在反转。"""
    rng = np.random.default_rng(5)
    steps = np.full(320, -0.004) + rng.normal(0.0, 0.001, 320)
    df = _frame(100.0 * np.cumprod(1.0 + steps))
    features = compute_features(df, params)
    assert features.range_pos <= params["reversal_range_pos"]

    result = classify_phase(df, features, params)
    assert result.phase == "reversal"
    assert "潜在反转" in result.note
    assert any("下沿" in reason for reason in result.reasons)


def test_reversal_bar_switch_does_not_change_phase(params: dict) -> None:
    """「反转只留收阳」只是扫描层筛选，开关不能改变阶段分类。"""
    rng = np.random.default_rng(5)
    steps = np.full(320, -0.004) + rng.normal(0.0, 0.001, 320)
    df = _frame(100.0 * np.cumprod(1.0 + steps))

    off = classify_phase(df, compute_features(df, params), params)
    on_params = {**params, "reversal_bar_confirm": True}
    on = classify_phase(df, compute_features(df, on_params), on_params)

    assert off.phase == "reversal" and on.phase == "reversal"
    assert off.score == on.score
    # 分类不变，但理由里会写清最后一根的阴阳，方便判断为什么被筛选
    assert any("最后一根收阴" in reason for reason in on.reasons)


def test_top_reversal_is_optional(uptrend_df: pd.DataFrame, params: dict) -> None:
    """打开「顶部也判潜在反转」后，多头贴上沿判 reversal(top)；默认不做顶部反转。"""
    off = classify_phase(uptrend_df, compute_features(uptrend_df, params), params)
    assert off.phase != "reversal"

    on_params = {**params, "reversal_both_sides": True}
    on = classify_phase(uptrend_df, compute_features(uptrend_df, on_params), on_params)
    assert on.phase == "reversal"
    assert on.side == "top"
    assert "顶部" in on.note
    assert any("上沿" in reason for reason in on.reasons)


def test_structure_failed_breakdown(params: dict) -> None:
    """跌破前 20 根最低又收回 → 标记假破，并写进反转理由。"""
    rng = np.random.default_rng(7)
    base = 100.0 + rng.normal(0.0, 0.4, 286)
    closes = np.concatenate([base, np.array([97.0, 97.2, 100.6])])
    frame = _frame(closes)
    features = compute_features(frame, params)
    assert features.failed_breakdown == 1.0
    assert features.swing_low > 0.0


def test_structure_detects_divergence(params: dict) -> None:
    """第二个摆动低点更低、但 RSI/MACD 抬高 → 识别为底背离。"""
    closes = np.concatenate(
        [
            np.full(120, 120.0),
            np.linspace(120.0, 90.0, 60),
            np.linspace(90.0, 106.0, 30),
            np.linspace(106.0, 88.0, 50),
            np.array([89.0, 90.0, 91.0]),
        ]
    )
    features = compute_features(_frame(closes), params)
    assert features.divergence in ("rsi", "macd")


def test_uptrend_at_range_low_is_downgraded(params: dict) -> None:
    """均线仍多头但价格贴区间下沿：阶段分压低到趋势段下限，提示趋势可能失效。"""
    df = _frame(np.linspace(100.0, 110.0, 30))
    features = Features(
        bars=30,
        close=100.2,
        ema_fast=105.0,
        ema_slow=104.0,
        ema_trend=101.0,
        rsi=45.0,
        atr=1.0,
        atr_pct=0.01,
        atr_percentile=0.5,
        adx=22.0,
        macd_hist=-0.1,
        donchian_upper=110.0,
        donchian_lower=100.0,
        volume_ratio=1.0,
        slope=0.0005,
        range_pos=0.05,
    )
    result = classify_phase(df, features, params)
    assert result.phase == "trend"
    assert result.score < 40
    assert "下沿" in result.note
