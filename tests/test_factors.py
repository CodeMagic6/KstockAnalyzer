"""因子库测试。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from kstock.core.models import DataUnavailable
from kstock.scan.factors import (
    adx,
    atr,
    compute_features,
    donchian,
    higher_timeframe_bias,
    percentile_rank,
    rsi,
)

import pytest


def test_rsi_bounded(uptrend_df: pd.DataFrame) -> None:
    values = rsi(uptrend_df["close"], 14).dropna()
    assert values.between(0.0, 100.0).all()
    assert values.iloc[-1] > 55  # 单边上涨应处于强势区


def test_atr_positive(uptrend_df: pd.DataFrame) -> None:
    values = atr(uptrend_df, 14).dropna()
    assert (values > 0).all()


def test_adx_bounded(downtrend_df: pd.DataFrame) -> None:
    values = adx(downtrend_df, 14).dropna()
    assert values.between(0.0, 100.0).all()
    assert values.iloc[-1] > 20  # 单边下跌趋势应较强


def test_donchian_excludes_current_bar(uptrend_df: pd.DataFrame) -> None:
    upper, lower = donchian(uptrend_df, 20)
    # 上轨 = 前 20 根最高价（shift 1，不含当根），避免当前价自我突破
    expected = uptrend_df["high"].rolling(20).max().shift(1).dropna()
    assert np.allclose(upper.dropna().values, expected.values)
    valid = upper.notna() & lower.notna()
    assert (upper[valid] > lower[valid]).all()


def test_percentile_rank_bounds() -> None:
    series = pd.Series(np.arange(100, dtype="float64"))
    assert percentile_rank(series) == pytest.approx(1.0)  # 末值最大 -> 分位 1
    assert percentile_rank(series * -1) < 0.05  # 末值最小 -> 分位接近 0
    assert percentile_rank(pd.Series(np.ones(10))) == pytest.approx(1.0)  # 全相等


def test_compute_features_uptrend(uptrend_df: pd.DataFrame, params: dict) -> None:
    features = compute_features(uptrend_df, params)
    assert features.bars == len(uptrend_df)
    assert features.ema_fast > features.ema_slow > features.ema_trend
    assert features.atr > 0
    assert features.atr_pct > 0
    assert features.donchian_upper > features.donchian_lower
    assert features.bias_fast > 0  # 单边上涨，现价站在 EMA20 之上
    assert features.bar_bull == 1.0  # 单边上涨，最后一根收阳
    assert 0.0 <= features.body_ratio <= 1.0
    assert features.lower_wick >= 0.0 and features.upper_wick >= 0.0
    # 实体 + 上下影 = 振幅
    assert features.body_ratio + features.lower_wick + features.upper_wick <= 1.0001


def _range_frame(closes: np.ndarray) -> pd.DataFrame:
    index = pd.date_range("2023-01-02", periods=len(closes), freq="D")
    close = pd.Series(np.asarray(closes, dtype="float64"), index=index)
    return pd.DataFrame(
        {
            "open": close.shift(1).fillna(close.iloc[0]),
            "high": close * 1.001,
            "low": close * 0.999,
            "close": close,
            "volume": pd.Series(1_000_000.0, index=index),
        }
    )


def test_range_pos_at_range_bottom_and_top(params: dict) -> None:
    """range_pos 衡量现价在近 N 根高低区间中的位置：贴前低≈0，贴前高≈1。"""
    window_params = {**params, "range_window": 60}
    ladder = np.linspace(80.0, 120.0, 60)
    flat = np.full(145, 100.0)

    bottom = _range_frame(np.concatenate([flat, ladder[:-1], [80.5]]))
    top = _range_frame(np.concatenate([flat, ladder[:-1], [119.5]]))

    assert compute_features(bottom, window_params).range_pos < 0.05
    assert compute_features(top, window_params).range_pos > 0.95


def test_compute_features_insufficient_data(params: dict) -> None:
    short_df = pd.DataFrame(
        {
            "open": [1.0] * 10,
            "high": [1.0] * 10,
            "low": [1.0] * 10,
            "close": [1.0] * 10,
            "volume": [1.0] * 10,
        },
        index=pd.date_range("2024-01-01", periods=10, freq="D"),
    )
    with pytest.raises(DataUnavailable):
        compute_features(short_df, params)


def _weekly_frame(weeks: int, step: float, tail: float | None = None) -> pd.DataFrame:
    """构造按周排列的日线：每周 5 个交易日（周一到周五），方便验证周线重采样。

    tail 给定时，最后再追加 3 天（当周还没收完）按该日涨跌幅走。
    """
    closes: list[float] = []
    price = 100.0
    for _ in range(weeks * 5):
        price *= step
        closes.append(price)
    if tail is not None:
        for _ in range(3):
            price *= tail
            closes.append(price)
    index = pd.bdate_range("2020-01-06", periods=len(closes))  # 2020-01-06 是周一
    close = pd.Series(np.asarray(closes, dtype="float64"), index=index)
    return pd.DataFrame(
        {
            "open": close.shift(1).fillna(close.iloc[0]),
            "high": close * 1.001,
            "low": close * 0.999,
            "close": close,
            "volume": pd.Series(1_000_000.0, index=index),
        }
    )


def test_higher_timeframe_bias_follows_weekly_ema() -> None:
    """周线由日线重采样：单边上涨给 up，单边下跌给 down，周期太长或太短给 none。"""
    up = _weekly_frame(80, 1.004)
    down = _weekly_frame(80, 0.996)
    assert higher_timeframe_bias(up, "1d")[0].iloc[-1] == "up"
    assert higher_timeframe_bias(down, "1d")[0].iloc[-1] == "down"
    # 历史不够（周线根数不足）或没有高一级周期时不猜方向
    assert higher_timeframe_bias(up.tail(200), "1d")[0].iloc[-1] == "none"
    assert higher_timeframe_bias(up, "1mo")[0].iloc[-1] == "none"


def test_higher_timeframe_bias_ignores_unfinished_week() -> None:
    """当周还没收完：方向必须停在上周，不能把本周的暴跌算进去。"""
    frame = _weekly_frame(80, 1.004, tail=0.90)
    bias, label = higher_timeframe_bias(frame, "1d")
    assert label == "周线"
    # 最后三天属于未收完的一周，用的仍是上周（收完的那周）的多头排列
    assert set(bias.iloc[-3:]) == {"up"}


def test_higher_timeframe_bias_counts_friday_into_its_own_week() -> None:
    """周五那根日线必须算进本周。

    日线时间戳带开盘时刻，直接拿 14:30 去 resample("W-FRI") 会把周五推到下一周
    （桶边界在周五 00:00），本周收盘实际取到周四收盘、方向整整晚一周——
    META 就是这样被错判成「周线空头排列」的。
    """
    closes: list[float] = []
    price = 100.0
    for week in range(80):
        price = 100.0 if week < 70 else 50.0  # 第 70 周直接腰斩，EMA20 当周就会跌破 EMA50
        for _ in range(5):
            closes.append(price)
    index = pd.bdate_range("2020-01-06", periods=len(closes)).tz_localize("UTC") + pd.Timedelta(
        hours=14, minutes=30  # 跟 Yahoo 日线一样带开盘时刻
    )
    close = pd.Series(np.asarray(closes, dtype="float64"), index=index)
    frame = pd.DataFrame(
        {
            "open": close.shift(1).fillna(close.iloc[0]),
            "high": close * 1.001,
            "low": close * 0.999,
            "close": close,
            "volume": pd.Series(1_000_000.0, index=index),
        }
    )

    bias, _ = higher_timeframe_bias(frame, "1d")
    drop_friday = frame.index[70 * 5 - 1]  # 腰斩那周的周五（收盘已腰斩）
    assert bias.loc[drop_friday] == "down", "周五收盘必须当周生效，不能拖到下周"
    assert bias.iloc[-1] == "down"
