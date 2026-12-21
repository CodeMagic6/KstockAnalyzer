"""扫描编排：取数 -> 因子 -> regime -> 打分，单个标的失败不影响整体。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from ..adapters import get_adapter
from ..config import load_config, scan_params, score_weights
from ..core.catalog import load_instruments
from ..core.models import DataUnavailable, Instrument, Signal
from .factors import compute_features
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
    features = compute_features(df, params)
    regime_result = classify(features, params)
    return build_signal(instrument, features, regime_result, params, weights, timeframe)


def scan_market(
    market: str = "all",
    timeframe: str | None = None,
    config: dict[str, Any] | None = None,
) -> ScanReport:
    """按市场分组批量扫描。"""
    cfg = config or load_config()
    params = scan_params(cfg)
    weights = score_weights(cfg)
    tf = timeframe or str(params["timeframe"])

    report = ScanReport(timeframe=tf)
    interval = float(params.get("request_interval", 0.0))
    for index, instrument in enumerate(load_instruments(cfg, market)):
        if index and interval > 0:
            time.sleep(interval)  # 主动降速，避免行情源限流
        try:
            report.signals.append(scan_symbol(instrument, tf, params, weights))
        except DataUnavailable as exc:
            report.errors.append({"symbol": instrument.symbol, "error": str(exc)})
        except Exception as exc:  # 兜底：任何单标的异常都不能中断全市场扫描
            report.errors.append({"symbol": instrument.symbol, "error": f"未预期错误: {exc}"})
    return report
