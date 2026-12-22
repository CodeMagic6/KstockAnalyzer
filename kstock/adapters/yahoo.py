"""Yahoo Finance 行情接口（直连 chart API）。

不使用 yfinance 的 cookie/crumb 流程，因为它容易被限流（429）；
直连 v8/finance/chart 只需 UA，覆盖股票、期货、外汇、加密与指数。
"""

from __future__ import annotations

import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request

import pandas as pd

from ..core.models import DataUnavailable, normalize_ohlcv

_BASE_URL = "https://query1.finance.yahoo.com/v8/finance/chart/"
_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
MAX_BACKOFF_SECONDS = 20.0
MAX_RETRY_AFTER_SECONDS = 30.0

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

# 全历史模式的周期 -> interval。range=max 会被 Yahoo 静默降级成月线
# （实测 NVDA 只剩 336 根、AAPL 170 根），所以全历史必须显式给 period1/period2。
FULL_INTERVAL: dict[str, str] = {"1d": "1d", "1wk": "1wk", "1mo": "1mo"}
FULL_PERIOD = (0, 9999999999)


def supports(timeframe: str) -> bool:
    return timeframe in _MAPPING


def supports_full(timeframe: str) -> bool:
    return timeframe in FULL_INTERVAL


def _build_url(symbol: str, timeframe: str, full: bool) -> str:
    """拼 chart API 地址：默认按 range 取近端行情，full 走全历史区间。"""
    quoted = urllib.parse.quote(symbol)
    if full:
        interval = FULL_INTERVAL.get(timeframe)
        if interval is None:
            raise DataUnavailable(
                f"全历史模式只支持 {sorted(FULL_INTERVAL)}，当前 {timeframe}", kind="unsupported"
            )
        start, end = FULL_PERIOD
        return (
            f"{_BASE_URL}{quoted}"
            f"?period1={start}&period2={end}&interval={interval}&includePrePost=false"
        )
    if timeframe not in _MAPPING:
        raise DataUnavailable(
            f"Yahoo 不支持周期 {timeframe}，可选: {sorted(_MAPPING)}", kind="unsupported"
        )
    range_, interval = _MAPPING[timeframe]
    return f"{_BASE_URL}{quoted}?range={range_}&interval={interval}&includePrePost=false"


def fetch_chart(
    symbol: str,
    timeframe: str,
    retries: int = 4,
    backoff_seconds: float = 1.5,
    timeout: int = 20,
    full: bool = False,
) -> pd.DataFrame:
    """按周期拉取行情；限流/5xx/网络抖动按指数退避重试，其它错误直接抛。

    ``full=True`` 时改用 period1/period2 取该标的的全部历史（只支持日/周/月线），
    用于「全历史验证」这类一次取足、不做增量更新的场景。

    错误都带 kind（见 DataUnavailable）：只有 rate_limit / upstream / network 会重试，
    代码失效（not_found）或解析不了（parse）重试也没用，直接抛给上层记进 errors。
    限流时优先按响应的 Retry-After 等待，避免越重试越被封。
    """
    url = _build_url(symbol, timeframe, full)

    for attempt in range(retries):
        delay = min(MAX_BACKOFF_SECONDS, backoff_seconds * (2**attempt))
        try:
            request = urllib.request.Request(url, headers=_HEADERS)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
            return _parse_payload(payload, symbol, timeframe)
        except DataUnavailable:
            raise  # 解析层的失败（无数据、格式不对）重试没有意义
        except urllib.error.HTTPError as exc:
            error = _http_error(exc, symbol)
            if not error.retryable or attempt == retries - 1:
                raise error from None
            delay = _retry_after(exc, delay)
        except Exception as exc:  # 超时、连接被拒、DNS、半截 JSON
            error = DataUnavailable(f"{symbol} 拉取异常: {exc}", kind="network")
            if attempt == retries - 1:
                raise error from None
        # 加一点随机抖动，避免并发线程整齐地同时重试
        time.sleep(delay + random.uniform(0.0, 0.4))

    raise DataUnavailable(f"{symbol} 拉取失败（重试 {retries} 次）", kind="network")


def _http_error(exc: urllib.error.HTTPError, symbol: str) -> DataUnavailable:
    """按状态码分类：429/403 限流、5xx 上游故障、400/404 代码失效、其余当网络问题。"""
    code = int(exc.code)
    if code in (429, 403):
        kind = "rate_limit"
    elif code in (400, 404, 401):
        kind = "not_found"
    elif 500 <= code < 600:
        kind = "upstream"
    else:
        kind = "network"
    return DataUnavailable(f"{symbol} HTTP {code}: {exc.reason}", kind=kind)


def _retry_after(exc: urllib.error.HTTPError, fallback: float) -> float:
    """优先用响应头里的 Retry-After（秒），没有就用指数退避值。"""
    try:
        value = exc.headers.get("Retry-After") if exc.headers else None
        if value is None:
            return fallback
        seconds = float(str(value).strip())
        if seconds <= 0:
            return fallback
        return min(MAX_RETRY_AFTER_SECONDS, seconds)
    except (TypeError, ValueError, AttributeError):
        return fallback


def _parse_payload(payload: dict, symbol: str, timeframe: str) -> pd.DataFrame:
    chart = payload.get("chart") or {}
    if chart.get("error"):
        raise DataUnavailable(f"{symbol} 接口报错: {chart['error']}", kind="not_found")

    results = chart.get("result") or []
    if not results:
        raise DataUnavailable(f"{symbol} 无行情数据（代码可能已失效）", kind="not_found")

    result = results[0]
    timestamps = result.get("timestamp") or []
    quote = (result.get("indicators") or {}).get("quote") or []
    if not timestamps or not quote:
        raise DataUnavailable(f"{symbol} 行情为空", kind="not_found")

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
