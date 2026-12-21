"""扫描编排测试：用假适配器验证流程，不依赖网络。"""

from __future__ import annotations

import json
from pathlib import Path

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
    }
}


class FakeAdapter:
    def __init__(self, df: pd.DataFrame) -> None:
        self.df = df

    def fetch_ohlcv(self, instrument, timeframe: str, limit: int) -> pd.DataFrame:
        return self.df.tail(limit)


class BrokenAdapter:
    def fetch_ohlcv(self, instrument, timeframe: str, limit: int) -> pd.DataFrame:
        raise DataUnavailable("模拟失败")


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
