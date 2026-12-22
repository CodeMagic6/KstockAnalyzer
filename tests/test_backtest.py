"""回测引擎测试：因子口径一致、回放不变量与统计口径。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from kstock.backtest import (
    DEFAULT_COST_BPS,
    Trade,
    features_at,
    prepare,
    replay_symbol,
    round_trip_cost_pct,
    run_backtest,
    summarize,
    warmup_bars,
)
from kstock.config import scan_params, score_weights
from kstock.core.models import AssetClass, DataUnavailable, Instrument
from kstock.scan.factors import compute_features

PARAMS = scan_params({"scan": {}})
WEIGHTS = score_weights({"weights": {}})
INSTRUMENT = Instrument("TEST", "测试标的", AssetClass.EQUITY, "yfinance", "TEST")


def make_df(n: int = 650, seed: int = 7, drift: float = 1.002, vol: float = 0.012) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    index = pd.date_range("2021-01-01", periods=n, freq="D")
    close = pd.Series(100.0 * np.cumprod(drift + rng.normal(0.0, vol, n)), index=index)
    open_ = close.shift(1).fillna(close.iloc[0])
    high = pd.concat([open_, close], axis=1).max(axis=1) * (1.0 + vol)
    low = pd.concat([open_, close], axis=1).min(axis=1) * (1.0 - vol)
    return pd.DataFrame(
        {
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": pd.Series(1.0e6, index=index),
        }
    )


def _trade(return_pct: float, exit_reason: str, entry_at: str = "2021-01-01") -> Trade:
    return Trade(
        symbol="TEST",
        name="测试",
        asset_class="equity",
        timeframe="1d",
        direction="long",
        score=80.0,
        regime="trend_up",
        phase="trend",
        phase_label="趋势中段",
        entry_at=entry_at,
        entry_price=100.0,
        exit_at=entry_at,
        exit_price=100.0 * (1 + return_pct / 100.0),
        exit_reason=exit_reason,
        bars_held=5,
        return_pct=return_pct,
        mfe_pct=max(return_pct, 0.0),
        mae_pct=min(return_pct, 0.0),
        atr=1.0,
        atr_pct=0.01,
    )


def test_features_at_matches_compute_features() -> None:
    """向量化取值必须和「每根重算整个窗口」一致，否则回测会偏离看盘。

    EMA 是唯一例外：回测用整段历史算 EMA（数学上更准），看盘只用 trailing 320 根，
    所以 EMA50/EMA200 会有微小差异，这里按相对误差容忍。
    """
    df = make_df()
    bundle = prepare(df, PARAMS)
    for index in (320, 480, len(df) - 1):
        fast = features_at(df, bundle, index, PARAMS)
        slow = compute_features(df.iloc[max(0, index - 319) : index + 1], PARAMS)
        assert fast.close == pytest.approx(slow.close)
        assert fast.ema_fast == pytest.approx(slow.ema_fast, rel=1e-4)
        assert fast.ema_trend == pytest.approx(slow.ema_trend, rel=5e-3)
        assert fast.adx == pytest.approx(slow.adx, rel=1e-5, abs=1e-5)
        assert fast.rsi == pytest.approx(slow.rsi, rel=1e-5, abs=1e-5)
        assert fast.atr == pytest.approx(slow.atr, rel=1e-9)
        assert fast.atr_percentile == pytest.approx(slow.atr_percentile)
        assert fast.donchian_upper == pytest.approx(slow.donchian_upper)
        assert fast.dist_high52 == pytest.approx(slow.dist_high52)


def test_replay_trades_invariants() -> None:
    df = make_df(seed=11)
    trades = replay_symbol(
        INSTRUMENT, df, dict(PARAMS), WEIGHTS, "1d", max_hold=15, step=1, max_bars=400
    )
    assert trades, "趋势性随机行情应至少产生一笔成交"

    open_prices = {ts.strftime("%Y-%m-%d %H:%M"): float(v) for ts, v in df["open"].items()}
    previous_exit: str | None = None
    for trade in trades:
        assert trade.exit_reason in ("tp", "sl", "trail", "timeout", "open")
        assert 1 <= trade.bars_held <= 15
        # 入场必须落在 K 线开盘价上（第 i 根收盘出信号，第 i+1 根开盘入场）
        assert trade.entry_price == pytest.approx(open_prices[trade.entry_at])
        # 同一根既碰止盈又碰止损时按止损计，所以止盈单一定是正收益、止损单一定是负收益
        if trade.exit_reason == "tp":
            assert trade.return_pct > 0
        if trade.exit_reason == "sl":
            assert trade.return_pct < 0
        # MFE / MAE 都是「幅度」（正数），不该出现负的有利波动
        assert trade.mfe_pct >= 0 and trade.mae_pct >= 0
        # 不能有重叠持仓：上一笔平仓之后才允许下一笔入场
        if previous_exit is not None:
            assert trade.entry_at >= previous_exit
        previous_exit = trade.exit_at or trade.entry_at


def test_replay_requires_enough_bars() -> None:
    df = make_df(n=warmup_bars(PARAMS) + 1)
    with pytest.raises(DataUnavailable):
        replay_symbol(INSTRUMENT, df, dict(PARAMS), WEIGHTS, "1d")


def test_summarize_stats() -> None:
    trades = [
        _trade(5.0, "tp", "2021-01-01"),
        _trade(5.0, "tp", "2021-01-02"),
        _trade(-3.0, "sl", "2021-01-03"),
        _trade(1.0, "timeout", "2021-01-04"),
    ]
    summary = summarize(trades)["summary"]
    assert summary["trades"] == 4
    assert summary["closed"] == 4
    assert summary["tp"] == 2 and summary["sl"] == 1 and summary["timeout"] == 1
    # 胜率只看真正触发止盈/止损的单：2 / (2+1)
    assert summary["win_rate"] == pytest.approx(66.67, abs=0.01)
    assert summary["avg_return"] == pytest.approx(2.0)
    # 总盈利 5+5+1（到期那笔也是正收益）= 11，总亏损 3
    assert summary["profit_factor"] == pytest.approx(11.0 / 3.0, abs=0.01)
    # 等额本金曲线：1.05 -> 1.10 -> 1.07 -> 1.08，峰值 1.10，最大回撤 3/1.10
    assert summary["max_drawdown"] == pytest.approx(2.73, abs=0.01)


def test_stats_treats_trail_exit_by_pnl_sign() -> None:
    """跟踪止损的出场可盈可亏：按收益正负归类，但都算「打出来了」，进胜率分母。"""
    trades = [
        _trade(5.0, "tp", "2021-01-01"),
        _trade(2.0, "trail", "2021-01-02"),
        _trade(-1.5, "trail", "2021-01-03"),
        _trade(0.8, "timeout", "2021-01-04"),
    ]
    summary = summarize(trades)["summary"]
    assert summary["tp"] == 1 and summary["trail"] == 2 and summary["timeout"] == 1
    # 胜率 = 止盈 1 笔 + 盈利的跟踪止损 1 笔，除以 (1 + 2) 笔已了结的
    assert summary["win_rate"] == pytest.approx(66.67, abs=0.01)


def test_trail_mode_runs_trend_without_fixed_take_profit() -> None:
    """跟踪止损模式：不再有固定止盈出场，盈利够本后改用 EMA 跟踪（出现 trail 出场）。"""
    df = make_df(seed=11)
    off = replay_symbol(
        INSTRUMENT, df, {**PARAMS, "trail_mode": "off"}, WEIGHTS, "1d", max_hold=15, max_bars=400
    )
    on = replay_symbol(
        INSTRUMENT,
        df,
        {**PARAMS, "trail_mode": "ema", "trail_trigger_r": 1.0},
        WEIGHTS,
        "1d",
        max_hold=15,
        max_bars=400,
    )

    assert any(trade.exit_reason == "tp" for trade in off)
    assert not any(trade.exit_reason == "tp" for trade in on)
    assert any(trade.exit_reason == "trail" for trade in on)


def test_summarize_groups_by_phase_and_direction() -> None:
    trades = [_trade(5.0, "tp"), _trade(-3.0, "sl")]
    groups = summarize(trades)["groups"]
    assert set(groups) == {"phase_label", "direction", "asset_class"}
    assert groups["phase_label"][0]["group"] == "趋势中段"
    assert groups["direction"][0]["trades"] == 2


def test_round_trip_cost_follows_asset_class() -> None:
    """成本按资产类别分档，一笔单买卖各收一次（往返 ×2）。"""
    assert round_trip_cost_pct("equity", {}) == pytest.approx(0.10)  # 5bp × 2
    assert round_trip_cost_pct("crypto", {}) == pytest.approx(0.20)
    assert round_trip_cost_pct("forex", {}) == pytest.approx(0.03)
    # 数字覆盖所有市场，字典按类别覆盖，0 表示毛利口径
    assert round_trip_cost_pct("equity", {"cost_bps": 20}) == pytest.approx(0.40)
    assert round_trip_cost_pct("equity", {"cost_bps": {"equity": 1.0}}) == pytest.approx(0.02)
    assert round_trip_cost_pct("equity", {"cost_bps": 0}) == 0.0
    # 配置写坏了也不该炸：回落默认档
    assert round_trip_cost_pct("equity", {"cost_bps": "坏值"}) == pytest.approx(
        2 * DEFAULT_COST_BPS["equity"] / 100.0
    )


def test_replay_records_cost_and_net_stats() -> None:
    df = make_df(seed=11)
    trades = replay_symbol(INSTRUMENT, df, dict(PARAMS), WEIGHTS, "1d", max_hold=15, max_bars=400)
    assert trades
    # 美股单边 5bp → 每笔往返 0.1%，与出场方式无关
    assert all(trade.cost_pct == pytest.approx(0.10) for trade in trades)
    summary = summarize(trades)["summary"]
    assert summary["avg_net"] == pytest.approx(summary["avg_return"] - 0.10, abs=0.02)
    assert summary["profit_factor_net"] is not None
    assert summary["max_drawdown_net"] is not None


def test_zero_cost_keeps_net_equal_to_gross() -> None:
    df = make_df(seed=11)
    trades = replay_symbol(
        INSTRUMENT, df, {**PARAMS, "cost_bps": 0}, WEIGHTS, "1d", max_hold=15, max_bars=400
    )
    summary = summarize(trades)["summary"]
    assert summary["avg_net"] == pytest.approx(summary["avg_return"])
    assert summary["max_drawdown_net"] == pytest.approx(summary["max_drawdown"])


def test_run_backtest_collects_errors() -> None:
    good = make_df(seed=5)
    bad = make_df(n=30, seed=6)

    def fetch(instrument: Instrument) -> pd.DataFrame:
        if instrument.symbol == "BAD":
            return bad
        return good

    instruments = [
        Instrument("GOOD", "正常", AssetClass.EQUITY, "yfinance", "GOOD"),
        Instrument("BAD", "数据不足", AssetClass.EQUITY, "yfinance", "BAD"),
    ]
    result = run_backtest(
        instruments, fetch, "1d", dict(PARAMS), WEIGHTS, max_bars=200, on_progress=None
    )
    assert result["symbols"] == 2 and result["scanned"] == 1
    assert result["errors"][0]["symbol"] == "BAD"
    assert result["settings"]["max_bars"] == 200
    assert isinstance(result["trades"], list)
