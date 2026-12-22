"""Yahoo 行情解析测试：外汇日线的「实体塌陷」修正与正常数据保护。"""

from __future__ import annotations

import pandas as pd
import pytest

from kstock.adapters.yahoo import _parse_payload, continuous_open


def _payload(opens: list[float], closes: list[float], highs=None, lows=None) -> dict:
    count = len(closes)
    highs = highs or [max(o, c) * 1.002 for o, c in zip(opens, closes)]
    lows = lows or [min(o, c) * 0.998 for o, c in zip(opens, closes)]
    return {
        "chart": {
            "error": None,
            "result": [
                {
                    "timestamp": [1_700_000_000 + i * 86_400 for i in range(count)],
                    "indicators": {
                        "quote": [
                            {
                                "open": opens,
                                "high": highs,
                                "low": lows,
                                "close": closes,
                                "volume": [0.0] * count,
                            }
                        ]
                    },
                }
            ],
        }
    }


def _frames(rows: int = 40, step: float = 0.002) -> tuple[list[float], list[float]]:
    closes = [1.10 * (1 + step * i) for i in range(rows)]
    return closes, closes


def test_forex_daily_open_becomes_previous_close() -> None:
    """Yahoo 外汇日线 open≈close 时，要用上一根收盘补出真实实体。"""
    closes, opens = _frames()
    df = _parse_payload(_payload(opens, closes), "EURUSD=X", "1d")

    # 第一根保留原始 open，其余等于上一根收盘
    assert df["open"].iloc[0] == pytest.approx(opens[0])
    assert list(df["open"].iloc[1:]) == pytest.approx(list(df["close"].iloc[:-1]))
    body = (df["close"] - df["open"]).abs().median()
    assert body > 0


def test_normal_bodies_are_left_alone() -> None:
    """实体本身已经反映涨跌（如加密 YYYY-MM-DD 走势）时不做替换。"""
    closes = [1.10 * (1 + 0.01 * i) for i in range(40)]
    opens = [c * 0.995 for c in closes]  # 每天实体约 0.5%，和真实涨跌同量级
    df = _parse_payload(_payload(opens, closes), "BTC-USD", "1d")
    assert list(df["open"]) == pytest.approx(opens)


def test_continuous_open_keeps_wide_body_data() -> None:
    index = pd.date_range("2024-01-01", periods=20, freq="D")
    close = pd.Series([100.0 + i for i in range(20)], index=index)
    open_ = pd.Series([95.0 + i for i in range(20)], index=index)
    frame = pd.DataFrame(
        {
            "open": open_,
            "high": close + 1,
            "low": open_ - 1,
            "close": close,
            "volume": 1.0,
        }
    )
    out = continuous_open(frame)
    assert list(out["open"]) == list(open_)
