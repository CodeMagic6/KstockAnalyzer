"""测试公用数据：合成行情，保证离线可跑、无网络依赖。"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest

from kstock.config import DEFAULTS, scan_params, score_weights

PARAMS = scan_params({"scan": {}})
WEIGHTS = score_weights({"weights": {}})


def make_ohlcv(closes: np.ndarray, volume: float = 1_000_000.0) -> pd.DataFrame:
    """由收盘价序列构造合法 OHLCV 表。"""
    index = pd.date_range("2023-01-02", periods=len(closes), freq="D")
    close = pd.Series(np.asarray(closes, dtype="float64"), index=index)
    open_ = close.shift(1).fillna(close.iloc[0])
    body_high = pd.concat([open_, close], axis=1).max(axis=1)
    body_low = pd.concat([open_, close], axis=1).min(axis=1)
    return pd.DataFrame(
        {
            "open": open_,
            "high": body_high * 1.003,
            "low": body_low * 0.997,
            "close": close,
            "volume": pd.Series(volume, index=index),
        }
    )


@pytest.fixture(scope="session")
def params() -> dict[str, Any]:
    return dict(PARAMS)


@pytest.fixture(scope="session")
def weights() -> dict[str, float]:
    return dict(WEIGHTS)


@pytest.fixture(scope="session")
def uptrend_df() -> pd.DataFrame:
    rng = np.random.default_rng(42)
    steps = 1.004 + rng.normal(0.0, 0.0015, 320)
    return make_ohlcv(100.0 * np.cumprod(steps))


@pytest.fixture(scope="session")
def downtrend_df() -> pd.DataFrame:
    rng = np.random.default_rng(7)
    steps = 0.996 + rng.normal(0.0, 0.0015, 320)
    return make_ohlcv(100.0 * np.cumprod(steps))


@pytest.fixture(scope="session")
def choppy_df() -> pd.DataFrame:
    rng = np.random.default_rng(2024)
    closes = 100.0 + rng.normal(0.0, 0.6, 320)
    return make_ohlcv(closes)


@pytest.fixture(scope="session")
def defaults() -> dict[str, Any]:
    return DEFAULTS
