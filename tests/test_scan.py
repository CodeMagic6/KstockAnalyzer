"""扫描编排测试：用假适配器验证流程，不依赖网络。"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from kstock.core.models import DataUnavailable, Direction
from kstock.journal import append_signals, read_signals
from kstock.scan import universe as universe_module

CONFIG = {
    "universe": {
        "us": [
            {"symbol": "AAA", "name": "AAA", "source": "yfinance"},
            {"symbol": "BBB", "name": "BBB", "source": "yfinance"},
        ]
    },
    # 两个标的共用同一份行情时，日收益完全相关，默认会被同簇去重合并；
    # 这里关掉去重来验证「每个标的各自出信号」的流程，去重见下面的专门用例
    "scan": {"dedupe_correlated": False},
}


class FakeAdapter:
    def __init__(self, df: pd.DataFrame) -> None:
        self.df = df

    def fetch_ohlcv(self, instrument, timeframe: str, limit: int) -> pd.DataFrame:
        return self.df.tail(limit)


class BrokenAdapter:
    def fetch_ohlcv(self, instrument, timeframe: str, limit: int) -> pd.DataFrame:
        raise DataUnavailable("模拟失败")


class SymbolFramesAdapter:
    """按标的分发不同行情，用来对比「收阳 / 收阴」两个标的。"""

    def __init__(self, frames: dict[str, pd.DataFrame]) -> None:
        self.frames = frames

    def fetch_ohlcv(self, instrument, timeframe: str, limit: int) -> pd.DataFrame:
        return self.frames[instrument.symbol].tail(limit)


def _frame_from_closes(closes: np.ndarray) -> pd.DataFrame:
    index = pd.date_range("2023-01-02", periods=len(closes), freq="D")
    close = pd.Series(closes, index=index)
    open_ = close.shift(1).fillna(close.iloc[0])
    high = pd.concat([open_, close], axis=1).max(axis=1) * 1.002
    low = pd.concat([open_, close], axis=1).min(axis=1) * 0.998
    return pd.DataFrame(
        {
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": pd.Series(1_000_000.0, index=index),
        }
    )


def _downtrend_frame(*, bull_last: bool) -> pd.DataFrame:
    """单边下跌，最后一根默认收阴；bull_last=True 时改成收阳。"""
    rng = np.random.default_rng(5)
    steps = np.full(320, -0.004) + rng.normal(0.0, 0.001, 320)
    closes = 100.0 * np.cumprod(1.0 + steps)
    if bull_last:
        closes[-1] = closes[-2] * 1.01
    return _frame_from_closes(closes)


def _uptrend_frame(*, bear_last: bool) -> pd.DataFrame:
    """单边上涨、贴着区间上沿，最后一根默认收阳；bear_last=True 改成收阴。"""
    closes = 100.0 * np.cumprod(np.full(320, 1.004))
    if bear_last:
        closes[-1] = closes[-2] * 0.99
    return _frame_from_closes(closes)


def test_scan_market_produces_signal(monkeypatch, uptrend_df: pd.DataFrame) -> None:
    monkeypatch.setattr(universe_module, "get_adapter", lambda instrument: FakeAdapter(uptrend_df))
    report = universe_module.scan_market("us", "1d", CONFIG)

    assert len(report.signals) == 2
    assert all(s.timeframe == "1d" for s in report.signals)
    assert len(report.actionable) >= 1
    assert report.signals[0].direction == Direction.LONG.value


def test_scan_market_isolates_failures(monkeypatch) -> None:
    monkeypatch.setattr(
        universe_module, "get_adapter", lambda instrument: BrokenAdapter()
    )
    report = universe_module.scan_market("us", "1d", CONFIG)

    assert report.signals == []
    assert len(report.errors) == 2
    assert "模拟失败" in report.errors[0]["error"]


def test_report_json_serializable(monkeypatch, uptrend_df: pd.DataFrame) -> None:
    monkeypatch.setattr(universe_module, "get_adapter", lambda instrument: FakeAdapter(uptrend_df))
    report = universe_module.scan_market("us", "1d", CONFIG)
    payload = json.dumps(report.to_dict(), ensure_ascii=False)
    assert "signals" in payload and "errors" in payload


def test_reversal_bar_filter_hides_bearish_reversal(monkeypatch) -> None:
    """开关打开后：收阴的潜在反转不进扫描结果，收阳的保留；阶段分类不变。"""
    frames = {
        "BULL": _downtrend_frame(bull_last=True),
        "BEAR": _downtrend_frame(bull_last=False),
    }
    monkeypatch.setattr(
        universe_module, "get_adapter", lambda instrument: SymbolFramesAdapter(frames)
    )
    config = {
        "universe": {
            "us": [
                {"symbol": "BULL", "name": "BULL", "source": "yfinance"},
                {"symbol": "BEAR", "name": "BEAR", "source": "yfinance"},
            ]
        },
        "scan": {"max_workers": 1, "request_interval": 0},
    }

    off = universe_module.scan_market("us", "1d", config)
    assert {s.symbol for s in off.signals} == {"BULL", "BEAR"}
    assert all(s.phase == "reversal" for s in off.signals)

    on = universe_module.scan_market(
        "us", "1d", {**config, "scan": {**config["scan"], "reversal_bar_confirm": True}}
    )
    assert [s.symbol for s in on.signals] == ["BULL"]
    assert on.signals[0].phase == "reversal"


def test_top_reversal_filter_keeps_bearish_bar(monkeypatch) -> None:
    """顶部反转：开关打开后只留收阴的标的。"""
    frames = {
        "TOP_DOWN": _uptrend_frame(bear_last=True),
        "TOP_UP": _uptrend_frame(bear_last=False),
    }
    monkeypatch.setattr(
        universe_module, "get_adapter", lambda instrument: SymbolFramesAdapter(frames)
    )
    config = {
        "universe": {
            "us": [
                {"symbol": "TOP_DOWN", "name": "TOP_DOWN", "source": "yfinance"},
                {"symbol": "TOP_UP", "name": "TOP_UP", "source": "yfinance"},
            ]
        },
        "scan": {
            "max_workers": 1,
            "request_interval": 0,
            "reversal_both_sides": True,
            "reversal_bar_confirm": True,
        },
    }
    report = universe_module.scan_market("us", "1d", config)
    assert [s.symbol for s in report.signals] == ["TOP_DOWN"]
    assert report.signals[0].phase == "reversal"
    assert report.signals[0].reversal_side == "top"


def test_correlated_signals_are_deduped(monkeypatch, uptrend_df: pd.DataFrame) -> None:
    """两个标的共用同一份行情 = 同一笔赌注：默认只留一条，重复项单独记下来。"""
    monkeypatch.setattr(universe_module, "get_adapter", lambda instrument: FakeAdapter(uptrend_df))
    report = universe_module.scan_market("us", "1d", {**CONFIG, "scan": {"dedupe_correlated": True}})

    assert len(report.signals) == 1
    assert len(report.duplicates) == 1
    kept = report.signals[0]
    assert kept.cluster_size == 2
    assert kept.cluster_leader in {"AAA", "BBB"}
    assert report.duplicates[0]["dup_of"] == kept.symbol


def test_journal_roundtrip(monkeypatch, uptrend_df: pd.DataFrame, tmp_path: Path) -> None:
    monkeypatch.setattr(universe_module, "get_adapter", lambda instrument: FakeAdapter(uptrend_df))
    report = universe_module.scan_market("us", "1d", CONFIG)

    path = append_signals(report.actionable, directory=tmp_path)
    assert path is not None and path.exists()

    records = read_signals(path)
    assert len(records) == len(report.actionable)
    assert records[0]["symbol"] in {"AAA", "BBB"}


def test_journal_dedupes_same_signal(monkeypatch, uptrend_df: pd.DataFrame, tmp_path: Path) -> None:
    """同一天重复点「写入账本」不应灌进重复记录。"""
    monkeypatch.setattr(universe_module, "get_adapter", lambda instrument: FakeAdapter(uptrend_df))
    report = universe_module.scan_market("us", "1d", CONFIG)

    first = append_signals(report.actionable, directory=tmp_path)
    assert first is not None
    assert append_signals(report.actionable, directory=tmp_path) is None
    assert len(read_signals(first)) == len(report.actionable)
