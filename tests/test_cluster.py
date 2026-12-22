"""同板块/高相关去重测试：簇怎么分、留哪条、龙头/波动最大怎么给。"""

from __future__ import annotations

import numpy as np

from kstock.core.models import AssetClass, Instrument, Signal
from kstock.scan.cluster import SymbolStats, correlation, dedupe_correlated


def make_signal(
    symbol: str,
    direction: str = "long",
    *,
    phase_score: float = 50.0,
    score: float = 70.0,
    atr_pct: float = 0.02,
) -> Signal:
    instrument = Instrument(symbol, symbol, AssetClass.EQUITY, "yfinance", symbol)
    return Signal(
        symbol=instrument.symbol,
        name=instrument.name,
        asset_class=instrument.asset_class.value,
        timeframe="1d",
        direction=direction,
        score=score,
        price=100.0,
        stop_loss=98.0,
        take_profit=104.0,
        risk_reward=2.0,
        regime="trend_up",
        adx=30.0,
        atr=2.0,
        atr_pct=atr_pct,
        rsi=60.0,
        volume_ratio=1.2,
        phase="trend",
        phase_score=phase_score,
    )


def series(seed: int, n: int = 80) -> list[float]:
    rng = np.random.default_rng(seed)
    return rng.normal(0.001, 0.01, n).tolist()


def test_correlation_needs_enough_overlap() -> None:
    """点数太少或没有波动时不算相关，避免几个点凑出 0.99。"""
    assert correlation([0.01, 0.02, 0.03], [0.01, 0.02, 0.03]) == 0.0
    flat = [0.0] * 40
    assert correlation(flat, series(1)) == 0.0


def test_correlated_cluster_keeps_best_phase_score() -> None:
    """同方向高度相关的三条只留阶段分最高的一条，其余进重复项。"""
    base = series(7)
    scaled = [value * 1.5 + 0.0001 for value in base]
    signals = [
        make_signal("AAA", phase_score=40.0),
        make_signal("BBB", phase_score=88.0, atr_pct=0.05),
        make_signal("CCC", phase_score=60.0),
    ]
    stats = {
        "AAA": SymbolStats(returns=base, turnover=3.0e8),
        "BBB": SymbolStats(returns=scaled, turnover=1.0e8),
        "CCC": SymbolStats(returns=base, turnover=5.0e8),
    }

    result = dedupe_correlated(signals, stats, threshold=0.8, window=60)

    assert [s.symbol for s in result.kept] == ["BBB"]
    assert result.kept[0].cluster_size == 3
    # 龙头看成交额（CCC 最大），波动最大看 ATR%（BBB 最大）
    assert result.kept[0].cluster_leader == "CCC"
    assert result.kept[0].cluster_volatile == "BBB"
    assert {item["symbol"] for item in result.duplicates} == {"AAA", "CCC"}
    assert all(item["dup_of"] == "BBB" for item in result.duplicates)
    assert any("同簇去重" in reason for reason in result.kept[0].reasons)
    assert result.clusters[0]["members"] == ["AAA", "BBB", "CCC"]


def test_uncorrelated_signals_are_all_kept() -> None:
    """相关性低于阈值：各留各的，不做任何合并。"""
    signals = [make_signal("AAA"), make_signal("BBB")]
    stats = {
        "AAA": SymbolStats(returns=series(1), turnover=1.0),
        "BBB": SymbolStats(returns=series(2), turnover=1.0),
    }
    result = dedupe_correlated(signals, stats, threshold=0.8)
    assert sorted(s.symbol for s in result.kept) == ["AAA", "BBB"]
    assert result.duplicates == []
    assert result.kept[0].cluster_size == 0


def test_opposite_directions_are_not_deduped() -> None:
    """高相关但方向相反（一头多一头空）是两笔赌注，不能合并。"""
    base = series(11)
    signals = [make_signal("AAA", "long"), make_signal("BBB", "short")]
    stats = {
        "AAA": SymbolStats(returns=base, turnover=1.0),
        "BBB": SymbolStats(returns=base, turnover=1.0),
    }
    result = dedupe_correlated(signals, stats, threshold=0.8)
    assert sorted(s.symbol for s in result.kept) == ["AAA", "BBB"]
    assert result.duplicates == []


def test_watch_only_signals_pass_through() -> None:
    """观望（无方向）的信号不参与去重，原样保留。"""
    base = series(3)
    signals = [make_signal("AAA", "none"), make_signal("BBB", "none")]
    stats = {
        "AAA": SymbolStats(returns=base, turnover=1.0),
        "BBB": SymbolStats(returns=base, turnover=1.0),
    }
    result = dedupe_correlated(signals, stats, threshold=0.8)
    assert sorted(s.symbol for s in result.kept) == ["AAA", "BBB"]
    assert result.duplicates == []
