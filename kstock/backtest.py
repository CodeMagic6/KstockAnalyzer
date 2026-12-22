"""轻量回测：把同一套规则在历史 K 线上逐根回放，回答「这套信号到底赚不赚钱」。

和 T+N 跟踪的区别：T+N 只复盘账本里「已经记下来」的信号，样本少且带选择偏差；
回测是对每个标的的历史从头走一遍，同一根 K 线只用一个仓位，给出胜率、盈亏比与最大回撤。

实现上刻意保持两件事：

- **规则不打折**：仍然调用 ``classify`` / ``classify_phase`` / ``build_signal``，
  与看盘界面里那套打分完全同源；只是把因子计算从「每根重算一整个窗口」改成
  「整段序列算一次，每根取对应位置」，否则一根 7ms 的回放根本跑不动全市场。
- **不吃未来数据**：第 i 根收盘出信号，第 i+1 根开盘入场；止损止盈用后续 K 线的
  high/low 判定，同一根既碰止盈又碰止损时按先止损计（和 T+N 跟踪一致）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

import numpy as np
import pandas as pd

from .core.models import DataUnavailable, Instrument
from .scan.factors import (
    Features,
    adx,
    atr,
    donchian,
    ema,
    higher_timeframe_bias,
    kdj,
    macd,
    normalized_slope,
    rsi,
    volume_ratio,
)
from .scan.phase import classify_phase
from .scan.regime import classify
from .scan.score import build_signal

EXIT_LABELS = {"tp": "止盈", "sl": "止损", "trail": "跟踪止损", "timeout": "到期平仓", "open": "未平仓"}
GROUP_DIMS = ("phase_label", "direction", "asset_class")

# 单边成本（基点，1bp = 0.01%）：手续费 + 滑点合计，按资产类别分档。
# 只影响「净收益」口径，不改出场判定；一笔单买卖各收一次，往返 ×2。
DEFAULT_COST_BPS: dict[str, float] = {
    "equity": 5.0,  # 美股：佣金接近零，主要是点差/滑点
    "futures": 2.0,  # 期货：手续费低、流动性最好
    "forex": 1.5,  # 外汇：主流货币对点差
    "crypto": 10.0,  # 加密：交易所手续费 + 明显滑点
}
FALLBACK_COST_BPS = 5.0


def round_trip_cost_pct(asset_class: str, params: dict[str, Any]) -> float:
    """往返成本占名义本金的比例（百分比）：买卖两侧各收一次单边成本。

    ``params["cost_bps"]`` 可以是数字（所有市场同一档）或 {资产类别: 基点} 表，
    缺项回落 ``DEFAULT_COST_BPS``；填 0 = 不计成本（毛利口径）。
    """
    table = params.get("cost_bps")
    if isinstance(table, dict) and table:
        raw: Any = table.get(asset_class, table.get("default", FALLBACK_COST_BPS))
    elif isinstance(table, (int, float)) and not isinstance(table, bool):
        raw = table
    else:
        raw = DEFAULT_COST_BPS.get(asset_class, FALLBACK_COST_BPS)
    try:
        bps = max(0.0, float(raw))
    except (TypeError, ValueError):
        bps = DEFAULT_COST_BPS.get(asset_class, FALLBACK_COST_BPS)
    return 2.0 * bps / 100.0



@dataclass
class Trade:
    """一笔成交（纸面）。"""

    symbol: str
    name: str
    asset_class: str
    timeframe: str
    direction: str
    score: float
    regime: str
    phase: str
    phase_label: str
    entry_at: str
    entry_price: float
    exit_at: str | None
    exit_price: float | None
    exit_reason: str  # tp | sl | trail | timeout | open
    bars_held: int
    return_pct: float
    mfe_pct: float
    mae_pct: float
    atr: float
    atr_pct: float
    cost_pct: float = 0.0  # 往返成本（百分比），净收益 = return_pct - cost_pct

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "asset_class": self.asset_class,
            "timeframe": self.timeframe,
            "direction": self.direction,
            "score": round(self.score, 2),
            "regime": self.regime,
            "phase": self.phase,
            "phase_label": self.phase_label,
            "entry_at": self.entry_at,
            "entry_price": round(self.entry_price, 6),
            "exit_at": self.exit_at,
            "exit_price": None if self.exit_price is None else round(self.exit_price, 6),
            "exit_reason": self.exit_reason,
            "bars_held": self.bars_held,
            "return_pct": round(self.return_pct, 2),
            "cost_pct": round(self.cost_pct, 3),
            "net_return_pct": round(self.return_pct - self.cost_pct, 2),
            "mfe_pct": round(self.mfe_pct, 2),
            "mae_pct": round(self.mae_pct, 2),
            "atr": round(self.atr, 6),
            "atr_pct": round(self.atr_pct * 100.0, 2),
        }


@dataclass
class SeriesBundle:
    """一次性算好的指标序列，回放时按位置取值。"""

    ema_fast: pd.Series
    ema_slow: pd.Series
    ema_trend: pd.Series
    rsi: pd.Series
    atr: pd.Series
    atr_pct: pd.Series
    adx: pd.Series
    macd_hist: pd.Series
    upper: pd.Series
    lower: pd.Series
    volume_ratio: pd.Series
    slope: pd.Series
    kdj_k: pd.Series
    kdj_d: pd.Series
    kdj_j: pd.Series
    mtf_dir: pd.Series  # 高一级周期方向（up/down/none），逐根对齐好直接用
    mtf_label: str = ""


def prepare(df: pd.DataFrame, params: dict[str, Any], timeframe: str = "1d") -> SeriesBundle:
    """把整段行情压成指标序列（全部因果计算，不含未来数据）。"""
    close = df["close"]
    ema_slow = ema(close, int(params["ema_slow"]))
    atr_series = atr(df, int(params["atr_window"]))
    upper, lower = donchian(df, int(params["donchian_window"]))
    _, macd_hist = macd(close)
    k_val, d_val, j_val = kdj(df)
    mtf_dir, mtf_label = higher_timeframe_bias(df, timeframe)
    return SeriesBundle(
        ema_fast=ema(close, int(params["ema_fast"])),
        ema_slow=ema_slow,
        ema_trend=ema(close, int(params["ema_trend"])),
        rsi=rsi(close, int(params["rsi_window"])),
        atr=atr_series,
        atr_pct=atr_series / close.replace(0.0, np.nan),
        adx=adx(df, int(params["adx_window"])),
        macd_hist=macd_hist,
        upper=upper,
        lower=lower,
        volume_ratio=volume_ratio(df["volume"], int(params["volume_window"])),
        slope=normalized_slope(ema_slow, min(20, int(params["ema_slow"]))),
        kdj_k=k_val,
        kdj_d=d_val,
        kdj_j=j_val,
        mtf_dir=mtf_dir,
        mtf_label=mtf_label,
    )


def _percentile_rank(values: pd.Series) -> float:
    clean = values.dropna()
    if len(clean) == 0:
        return 0.5
    return float((clean <= clean.iloc[-1]).mean())


def features_at(
    df: pd.DataFrame, bundle: SeriesBundle, index: int, params: dict[str, Any]
) -> Features:
    """第 index 根收盘时的因子快照（等价于 compute_features 只看到这根为止）。"""
    i = int(index)
    close = float(df["close"].iloc[i])
    atr_value = float(bundle.atr.iloc[i])
    if not np.isfinite(atr_value) or close <= 0:
        raise DataUnavailable("指标计算结果含空值，请增加回测根数")

    # 52 周高低、20 根前高前低：都用滚动窗口，避免看到未来
    hi_52 = float(df["high"].iloc[max(0, i - 251) : i + 1].max())
    lo_52 = float(df["low"].iloc[max(0, i - 251) : i + 1].min())
    prev_high20 = float(df["high"].iloc[max(0, i - 20) : i].max()) if i > 0 else close
    prev_low20 = float(df["low"].iloc[max(0, i - 20) : i].min()) if i > 0 else close
    base_5 = float(df["close"].iloc[i - 5]) if i >= 5 else close
    base_20 = float(df["close"].iloc[i - 20]) if i >= 20 else close
    # 区间位置：只看当前这根及之前 N 根，和 compute_features 口径一致
    range_window = int(params.get("range_window", 120))
    range_high = float(df["high"].iloc[max(0, i - range_window + 1) : i + 1].max())
    range_low = float(df["low"].iloc[max(0, i - range_window + 1) : i + 1].min())
    range_span = range_high - range_low
    range_pos = (close - range_low) / range_span if range_span > 0 else 0.5
    last_open = float(df["open"].iloc[i])
    bar_range = float(df["high"].iloc[i]) - float(df["low"].iloc[i])
    bar_bull = 1.0 if close > last_open else 0.0
    if bar_range > 0:
        body_ratio = abs(close - last_open) / bar_range
        lower_wick = (min(last_open, close) - float(df["low"].iloc[i])) / bar_range
        upper_wick = (float(df["high"].iloc[i]) - max(last_open, close)) / bar_range
    else:
        body_ratio = lower_wick = upper_wick = 0.0

    def value(series: pd.Series) -> float:
        return float(series.iloc[i])

    return Features(
        bars=i + 1,
        close=close,
        ema_fast=value(bundle.ema_fast),
        ema_slow=value(bundle.ema_slow),
        ema_trend=value(bundle.ema_trend),
        rsi=value(bundle.rsi),
        atr=atr_value,
        atr_pct=atr_value / close,
        atr_percentile=_percentile_rank(bundle.atr_pct.iloc[max(0, i - 251) : i + 1]),
        adx=value(bundle.adx),
        macd_hist=value(bundle.macd_hist),
        donchian_upper=value(bundle.upper),
        donchian_lower=value(bundle.lower),
        volume_ratio=value(bundle.volume_ratio),
        slope=value(bundle.slope),
        kdj_k=value(bundle.kdj_k),
        kdj_d=value(bundle.kdj_d),
        kdj_j=value(bundle.kdj_j),
        chg_5=close / base_5 - 1.0 if base_5 else 0.0,
        chg_20=close / base_20 - 1.0 if base_20 else 0.0,
        dist_high52=(hi_52 - close) / close * 100.0,
        dist_low52=(close - lo_52) / close * 100.0,
        high20_break=1.0 if close >= prev_high20 else 0.0,
        low20_break=1.0 if close <= prev_low20 else 0.0,
        level_high20=prev_high20,
        level_low20=prev_low20,
        range_pos=max(0.0, min(1.0, range_pos)),
        bias_fast=close / value(bundle.ema_fast) - 1.0 if value(bundle.ema_fast) else 0.0,
        bar_bull=bar_bull,
        body_ratio=body_ratio,
        lower_wick=lower_wick,
        upper_wick=upper_wick,
        mtf_dir=str(bundle.mtf_dir.iloc[i]),
        mtf_label=bundle.mtf_label,
    )


def _bar_time(df: pd.DataFrame, index: int) -> str:
    ts = df.index[int(index)]
    return ts.strftime("%Y-%m-%d %H:%M")


def warmup_bars(params: dict[str, Any]) -> int:
    """能算出全部指标所需的最少根数（与 compute_features 的校验保持一致）。"""
    return max(
        int(params["ema_trend"]),
        int(params["donchian_window"]),
        int(params["adx_window"]),
    ) + 5


def replay_symbol(
    instrument: Instrument,
    df: pd.DataFrame,
    params: dict[str, Any],
    weights: dict[str, float],
    timeframe: str,
    max_hold: int = 20,
    step: int = 1,
    max_bars: int = 0,
) -> list[Trade]:
    """单标的逐根回放；同一时间只持一个仓位，平掉之后才找下一次机会。"""
    warmup = warmup_bars(params)
    if len(df) <= warmup + 1:
        raise DataUnavailable(f"K 线不足：回测需要至少 {warmup + 2} 根，实际 {len(df)} 根")

    bundle = prepare(df, params, timeframe)
    n = len(df)
    start = warmup
    if max_bars > 0:
        start = max(start, n - max_bars - 1)

    lookback = int(params.get("lookback", 320))
    # 单笔往返成本：按资产类别取一档，整段回放固定不变
    cost_pct = round_trip_cost_pct(instrument.asset_class.value, params)
    # 出场规则：ema = 盈利到 trail_trigger_r 倍风险后改用 EMA 快线跟踪止损、不设固定止盈
    trail_mode = str(params.get("trail_mode", "off")).lower()
    trail_trigger = float(params.get("trail_trigger_r", 1.0))
    trades: list[Trade] = []
    position: dict[str, Any] | None = None
    i = start

    while i < n:
        if position is None:
            if i >= n - 1:
                break
            window = df.iloc[max(0, i - lookback + 1) : i + 1]
            try:
                features = features_at(df, bundle, i, params)
                regime_result = classify(features, params)
                phase_result = classify_phase(window, features, params)
            except DataUnavailable:
                i += step
                continue
            signal = build_signal(
                instrument, features, regime_result, params, weights, timeframe, phase=phase_result
            )
            if signal.direction != "none" and signal.score >= float(params["min_score"]):
                entry_index = i + 1
                entry_price = float(df["open"].iloc[entry_index])
                if not np.isfinite(entry_price) or entry_price <= 0:
                    entry_price = float(df["close"].iloc[i])
                position = {
                    "signal": signal,
                    "entry_index": entry_index,
                    "entry_price": entry_price,
                    "stop": float(signal.stop_loss),
                    "trailed": False,
                    "mfe": 0.0,
                    "mae": 0.0,
                }
                i = entry_index
                continue
            i += step
            continue

        # 持仓中：每根都检查止损止盈，同根双触按先止损计
        long = position["signal"].direction == "long"
        entry_price = float(position["entry_price"])
        stop = float(position["stop"])
        original_stop = float(position["signal"].stop_loss)
        # 跟踪止损模式下不设固定止盈（target 放到无穷远），让趋势单跑完
        if trail_mode == "ema":
            target = float("inf") if long else float("-inf")
        else:
            target = float(position["signal"].take_profit)
        high = float(df["high"].iloc[i])
        low = float(df["low"].iloc[i])
        close = float(df["close"].iloc[i])

        favorable = (high - entry_price) / entry_price * 100.0 if long else (entry_price - low) / entry_price * 100.0
        adverse = (entry_price - low) / entry_price * 100.0 if long else (high - entry_price) / entry_price * 100.0
        # 入场后一路有利（没回到入场价下方）时 MAE 应该记 0，不能变成负数
        position["mfe"] = max(position["mfe"], max(0.0, favorable))
        position["mae"] = max(position["mae"], max(0.0, adverse))

        # 盈利够本之后把止损跟到 EMA 快线上：只朝有利方向移动，不会往回退
        if trail_mode == "ema":
            risk = abs(entry_price - original_stop)
            gain = high - entry_price if long else entry_price - low
            ema_value = float(bundle.ema_fast.iloc[i])
            if risk > 0 and gain >= trail_trigger * risk and np.isfinite(ema_value):
                if long and ema_value > stop:
                    stop = ema_value
                elif not long and ema_value < stop:
                    stop = ema_value
                position["stop"] = stop
                if abs(stop - original_stop) > 1e-12:
                    position["trailed"] = True

        exit_price: float | None = None
        exit_reason = ""
        if long:
            if low <= stop:
                exit_price = stop
                exit_reason = "trail" if position["trailed"] else "sl"
            elif high >= target:
                exit_price, exit_reason = target, "tp"
        else:
            if high >= stop:
                exit_price = stop
                exit_reason = "trail" if position["trailed"] else "sl"
            elif low <= target:
                exit_price, exit_reason = target, "tp"

        bars_held = i - int(position["entry_index"]) + 1
        if exit_price is None and bars_held >= max_hold:
            exit_price, exit_reason = close, "timeout"

        if exit_price is None:
            i += 1
            continue

        signal = position["signal"]
        pnl = (exit_price - entry_price) / entry_price * 100.0
        if not long:
            pnl = -pnl
        trades.append(
            Trade(
                symbol=instrument.symbol,
                name=instrument.name,
                asset_class=instrument.asset_class.value,
                timeframe=timeframe,
                direction=signal.direction,
                score=float(signal.score),
                regime=signal.regime,
                phase=signal.phase,
                phase_label=signal.phase_label,
                entry_at=_bar_time(df, int(position["entry_index"])),
                entry_price=entry_price,
                exit_at=_bar_time(df, i),
                exit_price=float(exit_price),
                exit_reason=exit_reason,
                bars_held=bars_held,
                return_pct=pnl,
                mfe_pct=position["mfe"],
                mae_pct=position["mae"],
                atr=float(signal.atr),
                atr_pct=float(signal.atr_pct),
                cost_pct=cost_pct,
            )
        )
        position = None
        i += 1  # 平仓后从下一根重新找机会

    # 还没平掉的仓位也记下来，标成 open，避免「持仓中」被静默丢掉
    if position is not None:
        signal = position["signal"]
        last = n - 1
        entry_price = float(position["entry_price"])
        pnl = (float(df["close"].iloc[last]) - entry_price) / entry_price * 100.0
        if signal.direction != "long":
            pnl = -pnl
        trades.append(
            Trade(
                symbol=instrument.symbol,
                name=instrument.name,
                asset_class=instrument.asset_class.value,
                timeframe=timeframe,
                direction=signal.direction,
                score=float(signal.score),
                regime=signal.regime,
                phase=signal.phase,
                phase_label=signal.phase_label,
                entry_at=_bar_time(df, int(position["entry_index"])),
                entry_price=entry_price,
                exit_at=None,
                exit_price=None,
                exit_reason="open",
                bars_held=last - int(position["entry_index"]) + 1,
                return_pct=pnl,
                mfe_pct=position["mfe"],
                mae_pct=position["mae"],
                atr=float(signal.atr),
                atr_pct=float(signal.atr_pct),
                cost_pct=cost_pct,
            )
        )
    return trades


def _max_drawdown_pct(trades: list[Trade], net: bool = False) -> float:
    """等额本金曲线（每笔投入同样大小）上的最大回撤，百分比、正数。

    不做复利：不同标的的仓位本来就会重叠，按顺序复利会把「同时持仓」错误地串成
    一条单利链，几百笔之后净值被压到接近 0，回撤数字失去意义。
    """
    equity = 1.0
    peak = 1.0
    worst = 0.0
    for trade in sorted(trades, key=lambda t: t.exit_at or t.entry_at):
        value = trade.return_pct - trade.cost_pct if net else trade.return_pct
        equity += value / 100.0
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, (peak - equity) / peak * 100.0)
    return worst


def _stats(trades: list[Trade]) -> dict[str, Any]:
    closed = [t for t in trades if t.exit_reason in ("tp", "sl", "trail", "timeout")]
    if not closed:
        return {
            "trades": len(trades),
            "closed": 0,
            "tp": 0,
            "sl": 0,
            "trail": 0,
            "timeout": 0,
            "win_rate": None,
            "avg_return": None,
            "avg_win": None,
            "avg_loss": None,
            "expectancy": None,
            "profit_factor": None,
            "avg_bars": None,
            "max_drawdown": None,
            "avg_net": None,
            "profit_factor_net": None,
            "max_drawdown_net": None,
            "total_net": None,
        }
    # 跟踪止损的出场可盈可亏，按收益正负归类；到期平仓仍算「没打出来」，不进胜率分母
    wins = [t for t in closed if t.exit_reason == "tp" or (t.exit_reason == "trail" and t.return_pct > 0)]
    losses = [t for t in closed if t.exit_reason == "sl" or (t.exit_reason == "trail" and t.return_pct <= 0)]
    returns = [t.return_pct for t in closed]
    nets = [t.return_pct - t.cost_pct for t in closed]
    gross_win = sum(t.return_pct for t in closed if t.return_pct > 0)
    gross_loss = abs(sum(t.return_pct for t in closed if t.return_pct < 0))
    net_win = sum(value for value in nets if value > 0)
    net_loss = abs(sum(value for value in nets if value < 0))
    decided = len(wins) + len(losses)
    return {
        "trades": len(trades),
        "closed": len(closed),
        "tp": sum(1 for t in closed if t.exit_reason == "tp"),
        "sl": sum(1 for t in closed if t.exit_reason == "sl"),
        "trail": sum(1 for t in closed if t.exit_reason == "trail"),
        "timeout": sum(1 for t in closed if t.exit_reason == "timeout"),
        # 胜率只看真正触发止盈/止损（含跟踪止损）的单，到期平仓算「没打出来」，不进分母
        "win_rate": round(len(wins) / decided * 100.0, 2) if decided else None,
        "avg_return": round(float(np.mean(returns)), 2),
        "avg_win": round(float(np.mean([t.return_pct for t in wins])), 2) if wins else None,
        "avg_loss": round(float(np.mean([t.return_pct for t in losses])), 2) if losses else None,
        "expectancy": round(float(np.mean(returns)), 2),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "avg_bars": round(float(np.mean([t.bars_held for t in closed])), 1),
        "max_drawdown": round(_max_drawdown_pct(closed), 2),
        # 净收益口径：扣掉往返成本后的同一批成交（成本按资产类别分档，见 DEFAULT_COST_BPS）
        "avg_net": round(float(np.mean(nets)), 2),
        "profit_factor_net": round(net_win / net_loss, 2) if net_loss > 0 else None,
        "max_drawdown_net": round(_max_drawdown_pct(closed, net=True), 2),
        "total_net": round(float(np.sum(nets)), 2),
    }


def summarize(trades: list[Trade]) -> dict[str, Any]:
    """整体统计 + 按阶段/方向/市场分组的对比。"""
    groups: dict[str, list[dict[str, Any]]] = {}
    for dim in GROUP_DIMS:
        buckets: dict[str, list[Trade]] = {}
        for trade in trades:
            key = getattr(trade, dim) or "—"
            buckets.setdefault(str(key), []).append(trade)
        groups[dim] = [
            {"group": key, **_stats(items), "dim": dim}
            for key, items in sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        ]
    return {
        "summary": _stats(trades),
        "groups": groups,
        "exit_labels": EXIT_LABELS,
    }


def run_backtest(
    instruments: list[Instrument],
    fetch: Callable[[Instrument], pd.DataFrame],
    timeframe: str,
    params: dict[str, Any],
    weights: dict[str, float],
    min_score: float | None = None,
    max_hold: int = 20,
    step: int = 1,
    max_bars: int = 400,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """批量回测：单个标的失败只记错误，不影响整体统计。"""
    runtime = dict(params)
    if min_score is not None:
        runtime["min_score"] = float(min_score)

    trades: list[Trade] = []
    errors: list[dict[str, str]] = []
    total = len(instruments)
    for index, instrument in enumerate(instruments, start=1):
        try:
            df = fetch(instrument)
            trades.extend(
                replay_symbol(
                    instrument,
                    df,
                    runtime,
                    weights,
                    timeframe,
                    max_hold=max_hold,
                    step=max(1, int(step)),
                    max_bars=max_bars,
                )
            )
        except DataUnavailable as exc:
            errors.append({"symbol": instrument.symbol, "error": str(exc)})
        except Exception as exc:  # 单标的异常不能中断整体回测
            errors.append({"symbol": instrument.symbol, "error": f"未预期错误: {exc}"})
        if on_progress is not None:
            on_progress(index, total, instrument.symbol)

    result = summarize(trades)
    result.update(
        {
            "timeframe": timeframe,
            "symbols": total,
            "scanned": total - len(errors),
            "errors": errors,
            "trades": [t.to_dict() for t in sorted(trades, key=lambda t: t.entry_at, reverse=True)],
            "settings": {
                "min_score": float(runtime["min_score"]),
                "max_hold": int(max_hold),
                "step": max(1, int(step)),
                "max_bars": int(max_bars),
            },
        }
    )
    return result
