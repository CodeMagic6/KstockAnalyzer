"""Yahoo 行情解析测试：外汇日线的「实体塌陷」修正、正常数据保护，以及限流重试与错误分类。"""

from __future__ import annotations

import json
import urllib.error

import pandas as pd
import pytest

from kstock.adapters import yahoo
from kstock.adapters.yahoo import _build_url, _parse_payload, continuous_open
from kstock.core.models import DataUnavailable


def test_full_history_url_uses_period_range() -> None:
    """全历史必须走 period1/period2：range=max 会被降级成月线，拿不到完整日线。"""
    url = _build_url("NVDA", "1d", full=True)
    assert "period1=0" in url and "period2=9999999999" in url and "interval=1d" in url
    assert "range=" not in url
    # 常规模式仍按 range 取近端行情
    assert "range=3y" in _build_url("NVDA", "1d", full=False)


def test_full_history_rejects_minute_timeframes() -> None:
    with pytest.raises(DataUnavailable):
        _build_url("NVDA", "1h", full=True)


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


class _Response:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试里别真的睡：退避与抖动都归零。"""
    monkeypatch.setattr(yahoo.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(yahoo, "random", type("R", (), {"uniform": staticmethod(lambda a, b: 0.0)}))


def test_rate_limit_is_retried_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    """429 属于临时失败：退避重试，第三次成功就正常返回。"""
    calls: list[str] = []
    payload = _payload(*_frames(5))

    def fake_urlopen(request: object, timeout: int = 0) -> _Response:
        calls.append("hit")
        if len(calls) < 3:
            raise urllib.error.HTTPError("u", 429, "Too Many Requests", None, None)
        return _Response(payload)

    _quiet(monkeypatch)
    monkeypatch.setattr(yahoo.urllib.request, "urlopen", fake_urlopen)

    frame = yahoo.fetch_chart("AAPL", "1d")
    assert len(calls) == 3
    assert not frame.empty


def test_not_found_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """404 是代码失效，重试四次只是浪费时间。"""
    calls: list[str] = []

    def fake_urlopen(request: object, timeout: int = 0) -> _Response:
        calls.append("hit")
        raise urllib.error.HTTPError("u", 404, "Not Found", None, None)

    _quiet(monkeypatch)
    monkeypatch.setattr(yahoo.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(DataUnavailable) as info:
        yahoo.fetch_chart("NOPE", "1d")
    assert info.value.kind == "not_found"
    assert info.value.retryable is False
    assert len(calls) == 1


def test_rate_limit_gives_up_with_classified_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """一直 429：重试到上限后抛出 rate_limit（可重试类型），不能被当成功吞掉。"""
    calls: list[str] = []

    def fake_urlopen(request: object, timeout: int = 0) -> _Response:
        calls.append("hit")
        raise urllib.error.HTTPError("u", 429, "Too Many Requests", None, None)

    _quiet(monkeypatch)
    monkeypatch.setattr(yahoo.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(DataUnavailable) as info:
        yahoo.fetch_chart("AAPL", "1d", retries=3)
    assert info.value.kind == "rate_limit"
    assert info.value.retryable is True
    assert len(calls) == 3


def test_retry_after_header_wins_over_backoff() -> None:
    exc = urllib.error.HTTPError("u", 429, "slow down", {"Retry-After": "12"}, None)
    assert yahoo._retry_after(exc, 1.5) == pytest.approx(12.0)
    assert yahoo._retry_after(urllib.error.HTTPError("u", 429, "x", {}, None), 3.0) == pytest.approx(3.0)


def test_unsupported_timeframe_is_classified() -> None:
    with pytest.raises(DataUnavailable) as info:
        yahoo.fetch_chart("AAPL", "2h")
    assert info.value.kind == "unsupported"
