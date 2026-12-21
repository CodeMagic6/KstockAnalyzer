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
