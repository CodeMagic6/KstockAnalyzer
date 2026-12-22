"""技术因子库：纯函数，输入 OHLCV，输出指标序列/标量，方便单测与复用。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
import pandas as pd

from ..core.models import DataUnavailable


def sma(series: pd.Series, window: int) -> pd.Series:
    return series.rolling(window, min_periods=window).mean()


def ema(series: pd.Series, window: int) -> pd.Series:
    return series.ewm(span=window, adjust=False, min_periods=window).mean()


def rsi(close: pd.Series, window: int = 14) -> pd.Series:
    """Wilder RSI。无下跌时取 100，完全横盘取 50，避免被 NaN 吞掉。"""
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1 / window, adjust=False, min_periods=window).mean()
    avg_loss = loss.ewm(alpha=1 / window, adjust=False, min_periods=window).mean()

    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    values = 100.0 - 100.0 / (1.0 + rs)
    values = values.mask((avg_loss <= 0.0) & (avg_gain > 0.0), 100.0)
    values = values.mask((avg_loss <= 0.0) & (avg_gain <= 0.0), 50.0)
    return values.fillna(50.0)


def true_range(df: pd.DataFrame) -> pd.Series:
    prev_close = df["close"].shift(1)
    ranges = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    )
    return ranges.max(axis=1)


def atr(df: pd.DataFrame, window: int = 14) -> pd.Series:
    return true_range(df).ewm(alpha=1 / window, adjust=False, min_periods=window).mean()


def adx(df: pd.DataFrame, window: int = 14) -> pd.Series:
    """Wilder ADX，衡量趋势强度（不判方向）。"""
    up_move = df["high"].diff()
    down_move = -df["low"].diff()
    plus_dm = pd.Series(
        np.where((up_move > down_move) & (up_move > 0), up_move, 0.0), index=df.index
    )
    minus_dm = pd.Series(
        np.where((down_move > up_move) & (down_move > 0), down_move, 0.0), index=df.index
    )

    atr_series = atr(df, window).replace(0.0, np.nan)
    plus_di = 100.0 * plus_dm.ewm(alpha=1 / window, adjust=False, min_periods=window).mean() / atr_series
    minus_di = 100.0 * minus_dm.ewm(alpha=1 / window, adjust=False, min_periods=window).mean() / atr_series

    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    return dx.ewm(alpha=1 / window, adjust=False, min_periods=window).mean()


def macd(
    close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9
) -> tuple[pd.Series, pd.Series]:
    macd_line = ema(close, fast) - ema(close, slow)
    signal_line = macd_line.ewm(span=signal, adjust=False).mean()
    return macd_line, macd_line - signal_line


def donchian(df: pd.DataFrame, window: int = 20) -> tuple[pd.Series, pd.Series]:
    """唐奇安通道：使用前 window 根（不含当前），避免当前价自我突破。"""
    upper = df["high"].rolling(window, min_periods=window).max().shift(1)
    lower = df["low"].rolling(window, min_periods=window).min().shift(1)
    return upper, lower


def volume_ratio(volume: pd.Series, window: int = 20) -> pd.Series:
    baseline = volume.rolling(window, min_periods=window).mean().replace(0.0, np.nan)
    return (volume / baseline).fillna(1.0)


def normalized_slope(series: pd.Series, window: int = 20) -> pd.Series:
    """归一化斜率：(今值 - N 根前值) / (N * N 根前值)，单位是“每根涨跌比例”。"""
    base = series.shift(window).replace(0.0, np.nan)
    return ((series - base) / (window * base)).fillna(0.0)


def kdj(df: pd.DataFrame, window: int = 9) -> tuple[pd.Series, pd.Series, pd.Series]:
    """KDJ：RSV 做两次 1/3 平滑得到 K、D，J = 3K - 2D。A 股/加密货币常用。"""
    low_n = df["low"].rolling(window, min_periods=window).min()
    high_n = df["high"].rolling(window, min_periods=window).max()
    span = (high_n - low_n).replace(0.0, np.nan)
    rsv = ((df["close"] - low_n) / span * 100.0).fillna(50.0)
    k = rsv.ewm(alpha=1 / 3, adjust=False).mean()
    d = k.ewm(alpha=1 / 3, adjust=False).mean()
    return k, d, 3.0 * k - 2.0 * d


def percentile_rank(series: pd.Series, window: int = 252) -> float:
    """当前值在最近 window 根内的分位（0~1）。"""
    clean = series.dropna()
    if len(clean) == 0:
        return 0.5
    window_data = clean.tail(window)
    return float((window_data <= window_data.iloc[-1]).mean())


# 高一级周期：直接从当前周期重采样合成，不用再拉一份行情
HIGHER_RULES: dict[str, str] = {
    "15m": "1h",
    "30m": "4h",
    "1h": "4h",
    "4h": "1D",
    "1d": "W-FRI",  # 日线看周线
}
# 日线及以上的重采样规则：必须按「交易日」归桶。日线时间戳带开盘时刻（如 14:30），
# 直接用 14:30 去 resample("W-FRI") 会把周五那根推进下一周（桶边界在周五 00:00），
# 于是「本周收盘」实际取到了周四收盘，周线 EMA 一路错位——META 因此被错判成周线空头。
DAY_RULES = frozenset({"1D", "W-FRI"})
HIGHER_LABELS: dict[str, str] = {
    "15m": "小时线",
    "30m": "4小时线",
    "1h": "4小时线",
    "4h": "日线",
    "1d": "周线",
}


def higher_timeframe_bias(
    df: pd.DataFrame, timeframe: str | None, fast: int = 20, slow: int = 50
) -> tuple[pd.Series, str]:
    """重采样出高一级周期，返回（逐根对齐的方向 up/down/none，中文标签）。

    只认「已经收完」的高周期 K 线：低周期在周期中途看到的是上一根已收完的高周期，
    那根高周期收完的那一刻才用上它自己（此时它的收盘就是当前这根低周期的收盘，
    不存在未来数据）。所以日线在周三看到的是上周方向，周五收盘才用当周方向。

    对齐用的是高周期 K 线「实际收完的时间」（桶里最后一根低周期的时间戳），
    不是它的事件标签：日线带 14:30 这类时刻，标签是当晚/当周零点的日期，
    拿标签对齐会让「周五这根」永远晚一周才生效。
    """
    empty = pd.Series("none", index=df.index, dtype=object)
    rule = HIGHER_RULES.get(str(timeframe or ""))
    if not rule or not isinstance(df.index, pd.DatetimeIndex):
        return empty, ""
    label = HIGHER_LABELS.get(str(timeframe), "高周期")

    # 日线及以上按交易日归桶（丢掉 14:30 这类时刻），分钟线保持原时间戳
    if rule in DAY_RULES:
        keys = df.index.normalize()
    else:
        keys = df.index
    keys = pd.DatetimeIndex(keys)
    bars = df.set_axis(keys, axis=0).resample(rule).agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna(subset=["close"])
    if len(bars) < slow + 5:
        return empty, label

    direction = pd.Series(
        np.where(ema(bars["close"], fast) > ema(bars["close"], slow), "up", "down"),
        index=bars.index,
        dtype=object,
    )
    # 开局几根高周期均线还没站稳，标 none，免得用半成品方向去扣分
    direction.iloc[:slow] = "none"

    # 每根高周期 K 线「算数」的时间 = max(桶里最后一根低周期的时间戳, 桶标签)：
    # - 已收完的周：最后一根日线（周五 14:30）晚于标签（周五 00:00）→ 周五收盘就能用本周；
    # - 还没走完的周：最后一根日线早于标签 → 整周都不用，方向停在上周（不重绘）；
    # - 4h 看日线同理：盘中只看到上一根已收完的日线，当天最后一根 4h 才切到当天。
    last_ts = pd.Series(df.index, index=keys).groupby(pd.Grouper(freq=rule)).max()
    last_ts = last_ts.reindex(bars.index)
    ends = pd.concat([last_ts, pd.Series(bars.index, index=bars.index)], axis=1).max(axis=1)
    timed = pd.Series(direction.to_numpy(), index=pd.DatetimeIndex(ends), dtype=object)
    timed = timed[~timed.index.isna()]
    if timed.empty:
        return empty, label
    aligned = timed.reindex(timed.index.union(df.index)).sort_index().ffill().reindex(df.index)
    return aligned.fillna("none").astype(object), label


def _collapse_pivots(
    indices: list[int], values: np.ndarray, keep_min: bool, gap: int
) -> list[int]:
    """把挨在一起的摆动点合并成一个：平台/相等价位会产生连续「摆动点」，不合并会拿两个几乎同一位置的点做比较。"""
    merged: list[int] = []
    for i in indices:
        if merged and i - merged[-1] < gap:
            prev = merged[-1]
            better = values[i] < values[prev] if keep_min else values[i] > values[prev]
            if better:
                merged[-1] = i
            continue
        merged.append(i)
    return merged


def swing_points(
    low: pd.Series, high: pd.Series, window: int = 3
) -> tuple[list[int], list[int]]:
    """摆动点：前后各 window 根内的最低/最高点（只返回已确认的，避免未来函数）。"""
    lows, highs = low.to_numpy(), high.to_numpy()
    k = max(1, int(window))
    swing_lows = [
        i for i in range(k, len(lows) - k) if lows[i] == lows[i - k : i + k + 1].min()
    ]
    swing_highs = [
        i for i in range(k, len(highs) - k) if highs[i] == highs[i - k : i + k + 1].max()
    ]
    gap = k * 2
    return (
        _collapse_pivots(swing_lows, lows, keep_min=True, gap=gap),
        _collapse_pivots(swing_highs, highs, keep_min=False, gap=gap),
    )


@dataclass
class Features:
    """单标的的最新因子快照。"""

    bars: int
    close: float
    ema_fast: float
    ema_slow: float
    ema_trend: float
    rsi: float
    atr: float
    atr_pct: float
    atr_percentile: float
    adx: float
    macd_hist: float
    donchian_upper: float
    donchian_lower: float
    volume_ratio: float
    slope: float
    # 以下为筛选器（screener）会用到的补充指标，带默认值方便单测构造
    kdj_k: float = 50.0
    kdj_d: float = 50.0
    kdj_j: float = 50.0
    chg_5: float = 0.0  # 近 5 根涨跌幅（小数）
    chg_20: float = 0.0  # 近 20 根涨跌幅（小数）
    dist_high52: float = 0.0  # 距 52 周最高价百分比（正数=低于最高）
    dist_low52: float = 0.0  # 距 52 周最低价百分比（正数=高于最低）
    high20_break: float = 0.0  # 收盘创 20 根新高=1
    low20_break: float = 0.0  # 收盘破 20 根新低=1
    level_high20: float = 0.0  # 前 20 根最高价（不含当根），做多时的最近一道前高
    level_low20: float = 0.0  # 前 20 根最低价（不含当根），做空时的最近一道前低
    range_pos: float = 0.5  # 近 N 根区间位置：0=下沿（贴近前低），1=上沿（贴近前高）
    # 摆动结构（仅做提示与筛选，不参与打分：实测不能提升期望，见 README「结构信号」）
    higher_low: float = 0.0  # 最近两个摆动低点抬高=1
    divergence: str = "none"  # 底背离：rsi / macd / none
    failed_breakdown: float = 0.0  # 近 10 根内跌破前低又收回（假破）=1
    swing_low: float = 0.0  # 最近一个已确认摆动低点价格
    swing_high: float = 0.0  # 最近一个已确认摆动高点价格
    bias_fast: float = 0.0  # 现价相对 EMA 快线的乖离（小数，-0.11 = 低于 EMA20 11%）
    # 高一级周期方向（日线看周线，周线由日线重采样）：up / down / none
    mtf_dir: str = "none"
    mtf_label: str = ""  # 高一级周期的中文名：周线 / 4小时线 / 日线
    # 最后一根 K 线的形态：阴阳与影线占比（都是相对当根振幅的小数）
    bar_bull: float = 0.5  # 1=阳线（收>开），0=阴线
    body_ratio: float = 0.0  # 实体 / 振幅
    lower_wick: float = 0.0  # 下影 / 振幅
    upper_wick: float = 0.0  # 上影 / 振幅

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_features(
    df: pd.DataFrame, params: dict[str, Any], timeframe: str | None = None
) -> Features:
    """把 OHLCV 压成一行因子快照。数据不足时抛 DataUnavailable。"""
    needed = max(params["ema_trend"], params["donchian_window"], params["adx_window"]) + 5
    if len(df) < needed:
        raise DataUnavailable(f"K 线不足：需要至少 {needed} 根，实际 {len(df)} 根")

    close = df["close"]
    ema_fast = ema(close, params["ema_fast"])
    ema_slow = ema(close, params["ema_slow"])
    ema_trend = ema(close, params["ema_trend"])
    atr_series = atr(df, params["atr_window"])
    upper, lower = donchian(df, params["donchian_window"])
    _, macd_hist = macd(close)

    last = -1
    close_last = float(close.iloc[last])
    atr_last = float(atr_series.iloc[last])

    values = {
        "ema_fast": float(ema_fast.iloc[last]),
        "ema_slow": float(ema_slow.iloc[last]),
        "ema_trend": float(ema_trend.iloc[last]),
        "adx": float(adx(df, params["adx_window"]).iloc[last]),
        "donchian_upper": float(upper.iloc[last]),
        "donchian_lower": float(lower.iloc[last]),
    }
    if any(np.isnan(v) for v in values.values()) or np.isnan(atr_last):
        raise DataUnavailable("指标计算结果含空值，请增加 lookback")

    k_val, d_val, j_val = kdj(df)
    close_series = df["close"]
    close_last = float(close_series.iloc[-1])
    base_5 = float(close_series.iloc[-6]) if len(close_series) > 5 else close_last
    base_20 = float(close_series.iloc[-21]) if len(close_series) > 20 else close_last
    high_52 = float(df["high"].tail(252).max())
    low_52 = float(df["low"].tail(252).min())
    prev_high20 = float(df["high"].rolling(20, min_periods=20).max().shift(1).iloc[-1])
    prev_low20 = float(df["low"].rolling(20, min_periods=20).min().shift(1).iloc[-1])
    # 近 N 根区间位置：0 = 区间下沿（贴近前低），1 = 上沿（贴近前高）
    range_window = int(params.get("range_window", 120))
    tail = df.tail(max(20, range_window))
    range_high = float(tail["high"].max())
    range_low = float(tail["low"].min())
    span = range_high - range_low
    range_pos = (close_last - range_low) / span if span > 0 else 0.5

    # 摆动结构：最近两个已确认摆动低点 → 抬高/走低 + RSI/MACD 背离
    rsi_series = rsi(close, params["rsi_window"])
    swing_lows, swing_highs = swing_points(df["low"], df["high"], params.get("swing_window", 3))
    higher_low = lower_low = 0.0
    divergence = "none"
    if len(swing_lows) >= 2:
        first, second = swing_lows[-2], swing_lows[-1]
        if float(df["low"].iloc[second]) < float(df["low"].iloc[first]):
            lower_low = 1.0
            if float(rsi_series.iloc[second]) > float(rsi_series.iloc[first]) + 1.0:
                divergence = "rsi"
            elif float(macd_hist.iloc[second]) > float(macd_hist.iloc[first]):
                divergence = "macd"
        elif float(df["low"].iloc[second]) > float(df["low"].iloc[first]):
            higher_low = 1.0

    # 假破：近 10 根内收盘跌破前 20 根最低，随后 5 根内又收回该低点上方
    prev_low20_series = df["low"].rolling(20, min_periods=20).min().shift(1)
    failed_breakdown = 0.0
    for i in range(max(21, len(df) - 10), len(df) - 1):
        level = prev_low20_series.iloc[i]
        if pd.isna(level) or float(close.iloc[i]) >= float(level):
            continue
        if any(
            float(close.iloc[j]) > float(level)
            for j in range(i + 1, min(i + 6, len(df)))
        ):
            failed_breakdown = 1.0
            break
    # 最后一根 K 线的OHLC形态：判断是止跌阳线/滞涨阴线还是长影线
    last_open = float(df["open"].iloc[-1])
    last_high = float(df["high"].iloc[-1])
    last_low = float(df["low"].iloc[-1])
    bar_range = last_high - last_low
    bar_bull = 1.0 if close_last > last_open else 0.0
    if bar_range > 0:
        body_ratio = abs(close_last - last_open) / bar_range
        lower_wick = (min(last_open, close_last) - last_low) / bar_range
        upper_wick = (last_high - max(last_open, close_last)) / bar_range
    else:
        body_ratio = lower_wick = upper_wick = 0.0

    # 高一级周期方向：日线 -> 周线（重采样，只认已收完的周）
    mtf_series, mtf_label = higher_timeframe_bias(df, timeframe or params.get("timeframe"))

    return Features(
        bars=len(df),
        close=close_last,
        ema_fast=values["ema_fast"],
        ema_slow=values["ema_slow"],
        ema_trend=values["ema_trend"],
        rsi=float(rsi(close, params["rsi_window"]).iloc[last]),
        atr=atr_last,
        atr_pct=atr_last / close_last if close_last else 0.0,
        atr_percentile=percentile_rank(atr_series / close),
        adx=values["adx"],
        macd_hist=float(macd_hist.iloc[last]),
        donchian_upper=values["donchian_upper"],
        donchian_lower=values["donchian_lower"],
        volume_ratio=float(volume_ratio(df["volume"], params["volume_window"]).iloc[last]),
        slope=float(
            normalized_slope(ema_slow, min(20, params["ema_slow"])).iloc[last]
        ),
        kdj_k=float(k_val.iloc[-1]),
        kdj_d=float(d_val.iloc[-1]),
        kdj_j=float(j_val.iloc[-1]),
        chg_5=close_last / base_5 - 1.0 if base_5 else 0.0,
        chg_20=close_last / base_20 - 1.0 if base_20 else 0.0,
        dist_high52=(high_52 - close_last) / close_last * 100.0 if close_last else 0.0,
        dist_low52=(close_last - low_52) / close_last * 100.0 if close_last else 0.0,
        high20_break=1.0 if close_last >= prev_high20 else 0.0,
        low20_break=1.0 if close_last <= prev_low20 else 0.0,
        level_high20=prev_high20,
        level_low20=prev_low20,
        range_pos=max(0.0, min(1.0, range_pos)),
        bias_fast=close_last / values["ema_fast"] - 1.0 if values["ema_fast"] else 0.0,
        bar_bull=bar_bull,
        body_ratio=body_ratio,
        lower_wick=lower_wick,
        upper_wick=upper_wick,
        higher_low=higher_low,
        divergence=divergence,
        failed_breakdown=failed_breakdown,
        swing_low=float(df["low"].iloc[swing_lows[-1]]) if swing_lows else 0.0,
        swing_high=float(df["high"].iloc[swing_highs[-1]]) if swing_highs else 0.0,
        mtf_dir=str(mtf_series.iloc[-1]),
        mtf_label=mtf_label,
    )
