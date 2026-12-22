"""Yahoo Finance 行情接口（直连 chart API）。

不使用 yfinance 的 cookie/crumb 流程，因为它容易被限流（429）；
直连 v8/finance/chart 只需 UA，覆盖股票、期货、外汇、加密与指数。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

import pandas as pd

from ..core.models import DataUnavailable, normalize_ohlcv

_BASE_URL = "https://query1.finance.yahoo.com/v8/finance/chart/"
_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

# 请求周期 -> (Yahoo range, Yahoo interval)
_MAPPING: dict[str, tuple[str, str]] = {
    "1d": ("3y", "1d"),
    "4h": ("180d", "60m"),
    "1h": ("180d", "60m"),
    "30m": ("60d", "30m"),
    "15m": ("30d", "15m"),
    "1wk": ("10y", "1wk"),
    "1mo": ("max", "1mo"),
    "1y": ("max", "1mo"),  # 先取月线再重采样为年线
}


def supports(timeframe: str) -> bool:
    return timeframe in _MAPPING


def fetch_chart(
    symbol: str,
    timeframe: str,
    retries: int = 3,
    backoff_seconds: float = 1.5,
    timeout: int = 20,
) -> pd.DataFrame:
    """按周期拉取日线/小时线，失败自动重试并退避。"""
    if timeframe not in _MAPPING:
        raise DataUnavailable(f"Yahoo 不支持周期 {timeframe}，可选: {sorted(_MAPPING)}")

    range_, interval = _MAPPING[timeframe]
    url = (
        f"{_BASE_URL}{urllib.parse.quote(symbol)}"
        f"?range={range_}&interval={interval}&includePrePost=false"
    )

    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            request = urllib.request.Request(url, headers=_HEADERS)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
            return _parse_payload(payload, symbol, timeframe)
        except urllib.error.HTTPError as exc:
            last_error = exc
            # 429/5xx 属于临时失败，值得重试
            if exc.code not in (429, 500, 502, 503) or attempt == retries - 1:
                break
        except Exception as exc:  # 网络抖动、解析失败
            last_error = exc
            if attempt == retries - 1:
                break
        time.sleep(backoff_seconds * (attempt + 1))

    raise DataUnavailable(f"{symbol} 拉取失败: {last_error}")


def _parse_payload(payload: dict, symbol: str, timeframe: str) -> pd.DataFrame:
    chart = payload.get("chart") or {}
    if chart.get("error"):
        raise DataUnavailable(f"{symbol} 接口报错: {chart['error']}")

    results = chart.get("result") or []
    if not results:
        raise DataUnavailable(f"{symbol} 无行情数据（代码可能已失效）")

    result = results[0]
    timestamps = result.get("timestamp") or []
    quote = (result.get("indicators") or {}).get("quote") or []
    if not timestamps or not quote:
        raise DataUnavailable(f"{symbol} 行情为空")

    values = quote[0]
    frame = pd.DataFrame(
        {
            "open": values.get("open"),
            "high": values.get("high"),
            "low": values.get("low"),
            "close": values.get("close"),
            "volume": values.get("volume"),
        },
        index=pd.to_datetime(timestamps, unit="s", utc=True),
    )
    frame["volume"] = frame["volume"].fillna(0.0)
    frame = frame.dropna(subset=["close"])

    df = normalize_ohlcv(frame)
    # 外汇是 24 小时连续市场，没有真正的跳空；Yahoo 的日线 open 与当根 close 几乎相等
    # （实测实体 0.0125%，而日间涨跌有 0.25%），直接画会全是十字星、看着像美国线
    if symbol.upper().endswith("=X"):
        df = continuous_open(df)
    if timeframe == "4h":
        df = resample_timeframe(df, "4h")
    elif timeframe == "1y":
        df = resample_timeframe(df, "YE")
    return df


def continuous_open(df: pd.DataFrame) -> pd.DataFrame:
    """把 open 换成上一根收盘，让实体反映真实的涨跌。

    只在不正常时动手：实体中位数明显小于真实涨跌中位数（Yahoo 外汇日线的典型症状）才替换，
    4h / 周线这类本来就有正常实体的数据保持原样。
    """
    if len(df) < 3:
        return df
    body = (df["close"] - df["open"]).abs().median()
    move = df["close"].diff().abs().dropna().median()
    if move <= 0 or body * 4.0 > move:
        return df
    out = df.copy()
    out.iloc[1:, out.columns.get_loc("open")] = out["close"].iloc[:-1].to_numpy()
    return out


def resample_timeframe(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    resampled = df.resample(rule).agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    )
    return resampled.dropna(subset=["close"])
