"""扫描编排：取数 -> 因子 -> regime -> 打分，单个标的失败不影响整体。"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Callable

from ..adapters import get_adapter
from ..config import load_config, score_weights, timeframe_params
from ..core.catalog import load_instruments
from ..core.models import DataUnavailable, Instrument, Signal
from .factors import compute_features
from .phase import classify_phase
from .regime import classify
from .score import build_signal


@dataclass
class ScanReport:
    timeframe: str
    signals: list[Signal] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)

    @property
    def actionable(self) -> list[Signal]:
        return [s for s in self.signals if s.is_actionable]

    def sorted_signals(self) -> list[Signal]:
        return sorted(self.signals, key=lambda s: s.score, reverse=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "timeframe": self.timeframe,
            "signals": [s.to_dict() for s in self.sorted_signals()],
            "errors": self.errors,
        }


def scan_symbol(
    instrument: Instrument,
    timeframe: str,
    params: dict[str, Any],
    weights: dict[str, float],
) -> Signal:
    adapter = get_adapter(instrument)
    df = adapter.fetch_ohlcv(instrument, timeframe, params["lookback"])
    features = compute_features(df, params, timeframe)
    regime_result = classify(features, params)
    phase_result = classify_phase(df, features, params)
    return build_signal(
        instrument, features, regime_result, params, weights, timeframe, phase=phase_result
    )


def keep_signal(signal: Signal, params: dict[str, Any]) -> bool:
    """扫描结果层的过滤：开关打开时，潜在反转只留「顺着反转方向」的那根 K 线。

    - 底部反转（bottom）：只留收阳（止跌确认）
    - 顶部反转（top）：只留收阴（滞涨确认）
    只影响「显不显示」，不改阶段分类本身。
    """
    if not params.get("reversal_bar_confirm"):
        return True
    if signal.phase != "reversal":
        return True
    bullish = float(getattr(signal, "bar_bull", 0.5)) >= 0.5
    if getattr(signal, "reversal_side", "bottom") == "top":
        return not bullish
    return bullish


# 进度回调：(已完成数, 总数, 当前标的, 该标的的信号或 None)
ProgressCallback = Callable[[int, int, Instrument, Signal | None], None]


def scan_market(
    market: str = "all",
    timeframe: str | None = None,
    config: dict[str, Any] | None = None,
    on_progress: ProgressCallback | None = None,
    instruments: list[Instrument] | None = None,
) -> ScanReport:
    """按市场分组批量扫描；on_progress 用于界面展示实时进度。

    标的池变大后串行太慢，这里用线程池并发拉行情；
    max_workers=1 时退回串行，方便调试与确定性测试。
    instruments 不为空时直接扫这一批（全市场分片扫描用），不再按 market 重新解析。
    """
    cfg = config or load_config()
    tf = timeframe or str((cfg.get("scan") or {}).get("timeframe", "1d"))
    params = timeframe_params(cfg, tf)
    weights = score_weights(cfg)

    if instruments is None:
        instruments = load_instruments(cfg, market)
    total = len(instruments)
    report = ScanReport(timeframe=tf)
    interval = float(params.get("request_interval", 0.0))
    workers = max(1, min(int(params.get("max_workers", 4)), total or 1))

    signals_by_index: dict[int, Signal] = {}
    errors_by_index: dict[int, str] = {}
    done = 0

    def run_one(index: int, instrument: Instrument) -> tuple[int, Signal | None, str | None]:
        if index and interval > 0:
            # 错峰启动：把请求摊开在若干个 interval 上，避免同一瞬间打满行情源
            time.sleep(interval * (index % workers))
        try:
            return index, scan_symbol(instrument, tf, params, weights), None
        except DataUnavailable as exc:
            return index, None, str(exc)
        except Exception as exc:  # 兜底：任何单标的异常都不能中断全市场扫描
            return index, None, f"未预期错误: {exc}"

    def record(index: int, signal: Signal | None, error: str | None, completed: int) -> None:
        if signal is not None and not keep_signal(signal, params):
            # 被 K 线条件筛掉的潜在反转：不进结果，也不占进度表的一行
            signal = None
        if signal is not None:
            signals_by_index[index] = signal
        elif error is not None:
            errors_by_index[index] = error
        if on_progress is not None:
            on_progress(completed, total, instruments[index], signal)

    if workers == 1:
        for index, instrument in enumerate(instruments):
            _, signal, error = run_one(index, instrument)
            done += 1
            record(index, signal, error, done)
    else:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="scan") as pool:
            futures = [pool.submit(run_one, i, instr) for i, instr in enumerate(instruments)]
            for future in as_completed(futures):
                index, signal, error = future.result()
                done += 1
                record(index, signal, error, done)

    report.signals = [signals_by_index[i] for i in sorted(signals_by_index)]
    report.errors = [
        {"symbol": instruments[i].symbol, "error": errors_by_index[i]}
        for i in sorted(errors_by_index)
    ]
    return report
