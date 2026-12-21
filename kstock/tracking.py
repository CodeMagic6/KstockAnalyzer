"""T+N 纸面跟踪：把账本里的历史信号，按入场后 5/10/20 根 K 线复盘结果。

账本只记录「当时怎么判断的」，不记录后来走成什么样。这里补上后半段：
用同一标的、同一周期的后续 K 线，统计入场后 N 根内先打到止盈还是止损、
最大有利/不利波动多少、期末收益多少，再按阶段/方向/资产类别分组算胜率。
目的是回答一个问题：突破初期这类「起点信号」是不是真的比趋势末段更靠谱。

判定规则刻意保守：
- 用 K 线的 high/low 判触发，而不是收盘价，避免漏掉盘中已经止损的情况；
- 同一根 K 线既碰止盈又碰止损时，一律按「先止损」计，不给自己发糖；
- 入场后的 K 线不足 N 根时按已有 K 线统计，标记为进行中。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

import pandas as pd

HORIZONS: tuple[int, ...] = (5, 10, 20)
# 分组维度：阶段、方向、资产类别、周期
GROUP_DIMS: tuple[str, ...] = ("phase_label", "direction", "asset_class", "timeframe")
EVALUATED = ("tp", "sl", "open", "timeout")


@dataclass
class HorizonResult:
    """单条信号在某个持有期（N 根 K 线）内的结果。"""

    horizon: int
    bars: int  # 实际参与判定的入场后 K 线根数
    status: str  # tp | sl | timeout | open | pending | no_data | skip
    exit_price: float | None = None
    return_pct: float | None = None
    mfe_pct: float | None = None
    mae_pct: float | None = None
    mfe_atr: float | None = None
    mae_atr: float | None = None
    same_bar: bool = False  # 同根 K 线同时触及止盈与止损（按止损计）

    def to_dict(self) -> dict[str, Any]:
        return {
            "horizon": self.horizon,
            "bars": self.bars,
            "status": self.status,
            "exit_price": _round(self.exit_price, 6),
            "return_pct": _round(self.return_pct, 2),
            "mfe_pct": _round(self.mfe_pct, 2),
            "mae_pct": _round(self.mae_pct, 2),
            "mfe_atr": _round(self.mfe_atr, 2),
            "mae_atr": _round(self.mae_atr, 2),
            "same_bar": self.same_bar,
        }


def evaluate_horizon(
    direction: str,
    entry_price: float,
    stop_loss: float | None,
    take_profit: float | None,
    atr: float | None,
    window: pd.DataFrame,
    horizon: int,
) -> HorizonResult:
    """判定入场后 horizon 根内的结果；window 不含信号当根。"""
    bars = len(window)
    if direction not in ("long", "short"):
        return HorizonResult(horizon=horizon, bars=bars, status="skip")
    if bars == 0:
        return HorizonResult(horizon=horizon, bars=0, status="pending")

    long = direction == "long"
    highs = [float(v) for v in window["high"].tolist()]
    lows = [float(v) for v in window["low"].tolist()]

    status = "open" if bars < horizon else "timeout"
    exit_price = float(window["close"].iloc[-1])
    same_bar = False

    for high, low in zip(highs, lows):
        tp_hit = take_profit is not None and (
            high >= take_profit if long else low <= take_profit
        )
        sl_hit = stop_loss is not None and (
            low <= stop_loss if long else high >= stop_loss
        )
        if sl_hit:  # 同根都触及时按先止损算
            status = "sl"
            exit_price = float(stop_loss)
            same_bar = bool(tp_hit)
            break
        if tp_hit:
            status = "tp"
            exit_price = float(take_profit)
            break

    if long:
        best, worst = max(highs), min(lows)
        mfe = max(0.0, (best - entry_price) / entry_price * 100.0)
        mae = min(0.0, (worst - entry_price) / entry_price * 100.0)
    else:
        best, worst = min(lows), max(highs)
        mfe = max(0.0, (entry_price - best) / entry_price * 100.0)
        mae = min(0.0, (entry_price - worst) / entry_price * 100.0)
    return_pct = (exit_price - entry_price) / entry_price * 100.0
    if not long:
        return_pct = -return_pct

    atr_value = float(atr) if atr else 0.0
    if atr_value > 0:
        mfe_atr: float | None = mfe / 100.0 * entry_price / atr_value
        mae_atr: float | None = mae / 100.0 * entry_price / atr_value
    else:
        mfe_atr = mae_atr = None

    return HorizonResult(
        horizon=horizon,
        bars=bars,
        status=status,
        exit_price=exit_price,
        return_pct=return_pct,
        mfe_pct=mfe,
        mae_pct=mae,
        mfe_atr=mfe_atr,
        mae_atr=mae_atr,
        same_bar=same_bar,
    )


def track_records(
    records: Sequence[dict[str, Any]],
    fetch: Callable[[str, str], pd.DataFrame],
    horizons: Sequence[int] = HORIZONS,
) -> dict[str, Any]:
    """对账本记录做 T+N 复盘。

    fetch(symbol, timeframe) 返回该标的完整 K 线（含入场之后的数据），
    同一标的同周期只取一次；取不到的行情的记录标为 no_data 并列入 errors。
    """
    horizons = tuple(int(h) for h in horizons) or HORIZONS
    frames: dict[tuple[str, str], pd.DataFrame] = {}
    errors: list[dict[str, str]] = []
    failed: set[tuple[str, str]] = set()

    for record in records:
        symbol = str(record.get("symbol") or "")
        timeframe = str(record.get("timeframe") or "1d")
        key = (symbol, timeframe)
        if key in frames or key in failed:
            continue
        try:
            frames[key] = _normalize_bars(fetch(symbol, timeframe))
        except Exception as exc:  # 数据源失败是常态（超时/退市），单条失败不该中断整体统计
            failed.add(key)
            errors.append({"symbol": symbol, "timeframe": timeframe, "error": str(exc)})

    details = [
        _track_one(record, frames.get((str(record.get("symbol") or ""), str(record.get("timeframe") or "1d"))), horizons)
        for record in records
    ]

    return {
        "horizons": list(horizons),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "records": details,
        "stats": _build_stats(details, horizons),
        "summary": _summary(details),
        "errors": errors,
    }


def _track_one(
    record: dict[str, Any], bars: pd.DataFrame | None, horizons: Sequence[int]
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "symbol": record.get("symbol"),
        "name": record.get("name") or "",
        "asset_class": record.get("asset_class") or "",
        "timeframe": record.get("timeframe") or "1d",
        "direction": record.get("direction") or "none",
        "score": record.get("score"),
        "phase": record.get("phase") or "",
        "phase_label": record.get("phase_label") or record.get("phase") or "—",
        "regime": record.get("regime") or "",
        "created_at": record.get("created_at"),
        "entry_price": record.get("price"),
        "stop_loss": record.get("stop_loss"),
        "take_profit": record.get("take_profit"),
        "atr": record.get("atr"),
        "entry_time": None,
        "bars_after": 0,
        "status": "pending",
        "results": [],
    }

    def empty(kind: str) -> list[dict[str, Any]]:
        return [HorizonResult(horizon=h, bars=0, status=kind).to_dict() for h in horizons]

    if bars is None or len(bars) == 0:
        return {**base, "status": "no_data", "results": empty("no_data")}
    entry_price = base["entry_price"]
    if base["direction"] not in ("long", "short") or not entry_price:
        return {**base, "status": "skip", "results": empty("skip")}

    entry_index = _entry_index(bars.index, record.get("created_at"))
    if entry_index > 0:
        base["entry_time"] = bars.index[entry_index - 1].isoformat()

    forward = bars.iloc[entry_index:]
    base["bars_after"] = len(forward)
    base["results"] = [
        evaluate_horizon(
            direction=base["direction"],
            entry_price=float(entry_price),
            stop_loss=_to_float(base["stop_loss"]),
            take_profit=_to_float(base["take_profit"]),
            atr=_to_float(base["atr"]),
            window=forward.iloc[:horizon],
            horizon=horizon,
        ).to_dict()
        for horizon in horizons
    ]

    if len(forward) == 0:
        base["status"] = "pending"
    elif len(forward) >= max(horizons):
        base["status"] = "done"
    else:
        base["status"] = "running"
    return base


def _entry_index(index: pd.DatetimeIndex, created_at: Any) -> int:
    """信号生成时刻之后的第一根 K 线下标；信号比行情还新时返回 len(index)。

    用 side="right"：created_at 正好等于信号那根 K 线的时间戳时，从下一根开始算，
    否则会把信号当根自己的高低点算成入场后的波动。
    """
    if not len(index):
        return 0
    ts = _to_timestamp(created_at)
    if ts is None:
        return 0
    position = int(index.searchsorted(ts, side="right"))
    return min(max(position, 0), len(index))


def _build_stats(
    details: Sequence[dict[str, Any]], horizons: Sequence[int]
) -> list[dict[str, Any]]:
    """每个持有期输出一张分组统计表：整体 + 各分组维度。"""
    tables: list[dict[str, Any]] = []
    for horizon in horizons:
        buckets: dict[str, dict[str, list[dict[str, Any]]]] = {
            dim: {} for dim in GROUP_DIMS
        }
        overall: list[dict[str, Any]] = []
        for detail in details:
            result = _result_of(detail, horizon)
            if result is None:
                continue
            overall.append(result)
            for dim in GROUP_DIMS:
                key = str(detail.get(dim) or "—")
                buckets[dim].setdefault(key, []).append(result)
        tables.append(
            {
                "horizon": horizon,
                "overall": _aggregate(overall),
                "groups": {
                    dim: [
                        {"key": key, **_aggregate(items)}
                        for key, items in sorted(
                            buckets[dim].items(), key=lambda kv: -len(kv[1])
                        )
                    ]
                    for dim in GROUP_DIMS
                },
            }
        )
    return tables


def _result_of(detail: dict[str, Any], horizon: int) -> dict[str, Any] | None:
    for result in detail.get("results") or []:
        if result.get("horizon") == horizon:
            return result
    return None


def _aggregate(results: Sequence[dict[str, Any]]) -> dict[str, Any]:
    counts = {key: 0 for key in (*EVALUATED, "pending", "no_data", "skip")}
    returns: list[float] = []
    mfes: list[float] = []
    maes: list[float] = []
    for result in results:
        status = str(result.get("status"))
        counts[status] = counts.get(status, 0) + 1
        if status in EVALUATED:
            for bucket, key in ((returns, "return_pct"), (mfes, "mfe_pct"), (maes, "mae_pct")):
                value = result.get(key)
                if value is not None:
                    bucket.append(float(value))

    evaluated = sum(counts[key] for key in EVALUATED)
    decided = counts["tp"] + counts["sl"]
    wins = sum(1 for value in returns if value > 0)
    return {
        "count": len(results),
        "evaluated": evaluated,
        "decided": decided,
        "tp": counts["tp"],
        "sl": counts["sl"],
        "timeout": counts["timeout"],
        "open": counts["open"],
        "pending": counts["pending"] + counts["no_data"] + counts["skip"],
        "tp_rate": _round(counts["tp"] / decided * 100.0, 1) if decided else None,
        "win_rate": _round(wins / evaluated * 100.0, 1) if evaluated else None,
        "avg_return": _mean(returns),
        "avg_mfe": _mean(mfes),
        "avg_mae": _mean(maes),
    }


def _summary(details: Sequence[dict[str, Any]]) -> dict[str, int]:
    summary = {"records": len(details), "done": 0, "running": 0, "pending": 0, "no_data": 0, "skip": 0}
    for detail in details:
        status = str(detail.get("status"))
        summary[status] = summary.get(status, 0) + 1
    return summary


def _normalize_bars(df: pd.DataFrame) -> pd.DataFrame:
    """把行情索引统一成无时区的 UTC DatetimeIndex，便于和 created_at 对齐。"""
    if df is None or len(df) == 0:
        raise ValueError("行情为空")
    bars = df.copy()
    bars.index = pd.DatetimeIndex(pd.to_datetime(bars.index, utc=True)).tz_convert(None)
    return bars.sort_index()


def _to_timestamp(value: Any) -> pd.Timestamp | None:
    if value is None:
        return None
    try:
        ts = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    if ts is pd.NaT:
        return None
    if ts.tzinfo is not None:
        ts = ts.tz_convert("UTC").tz_localize(None)
    return ts


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number


def _mean(values: Sequence[float]) -> float | None:
    return _round(sum(values) / len(values), 2) if values else None


def _round(value: Any, digits: int) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None
