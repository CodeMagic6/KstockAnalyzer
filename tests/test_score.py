"""打分与信号生成测试。"""

from __future__ import annotations

import pytest

from kstock.core.models import AssetClass, Direction, Instrument
from kstock.scan.factors import Features
from kstock.scan.phase import PhaseResult
from kstock.scan.regime import classify
from kstock.scan.score import build_signal


def make_instrument() -> Instrument:
    return Instrument(
        symbol="TEST",
        name="测试标的",
        asset_class=AssetClass.EQUITY,
        source="yfinance",
        source_symbol="TEST",
    )


def make_features(**overrides: float) -> Features:
    base = dict(
        bars=320,
        close=110.0,
        ema_fast=108.0,
        ema_slow=104.0,
        ema_trend=98.0,
        rsi=62.0,
        atr=2.0,
        atr_pct=0.018,
        atr_percentile=0.5,
        adx=32.0,
        macd_hist=0.4,
        donchian_upper=111.0,
        donchian_lower=100.0,
        volume_ratio=1.6,
        slope=0.0009,
    )
    base.update(overrides)
    return Features(**base)


def run(features: Features, params: dict, weights: dict):
    return build_signal(
        make_instrument(), features, classify(features, params), params, weights, "1d"
    )


def test_long_signal_with_stops(params: dict, weights: dict) -> None:
    signal = run(make_features(), params, weights)
    assert signal.direction == Direction.LONG.value
    assert signal.stop_loss < signal.price < signal.take_profit
    assert signal.risk_reward > 1.0
    assert 0.0 <= signal.score <= 100.0


def test_short_signal_with_stops(params: dict, weights: dict) -> None:
    features = make_features(
        close=90.0,
        ema_fast=92.0,
        ema_slow=96.0,
        ema_trend=102.0,
        slope=-0.0009,
        macd_hist=-0.4,
        rsi=38.0,
        donchian_upper=104.0,
        donchian_lower=91.0,
    )
    signal = run(features, params, weights)
    assert signal.direction == Direction.SHORT.value
    assert signal.take_profit < signal.price < signal.stop_loss


def test_high_vol_blocks_entry(params: dict, weights: dict) -> None:
    features = make_features(
        adx=16.0,
        atr_percentile=0.95,
        ema_fast=100.0,
        ema_slow=101.0,
        slope=0.0,
    )
    signal = run(features, params, weights)
    assert signal.direction == Direction.NONE.value
    assert not signal.is_actionable


def test_low_score_is_downgraded(params: dict, weights: dict) -> None:
    """弱势对齐（趋势成立但动量/量能全无）应被分数门槛拦下。"""
    features = make_features(rsi=48.0, volume_ratio=0.3, macd_hist=-0.1, donchian_upper=120.0)
    strict_params = {**params, "min_score": 70.0}
    signal = run(features, strict_params, weights)
    assert signal.direction == Direction.NONE.value
    assert any("低于门槛" in reason for reason in signal.reasons)


def test_reasons_are_human_readable(params: dict, weights: dict) -> None:
    signal = run(make_features(), params, weights)
    assert len(signal.reasons) >= 3
    assert any("分项" in reason for reason in signal.reasons)


def test_extended_phase_penalizes_score(params: dict, weights: dict) -> None:
    """趋势末段要扣分并写进信号字段，避免在延伸末端追单。"""
    features = make_features()
    plain = run(features, params, weights)
    phase = PhaseResult(phase="extended", score=25.0, note="趋势末段，等回踩", reasons=["偏离过大"])
    signal = build_signal(
        make_instrument(),
        features,
        classify(features, params),
        params,
        weights,
        "1d",
        phase=phase,
    )

    assert signal.phase == "extended"
    assert signal.phase_label == "趋势末段"
    assert signal.score < plain.score
    assert signal.score == pytest.approx(plain.score * 0.85, rel=1e-2)
    assert any("趋势末段" in reason for reason in signal.reasons)


def test_reversal_phase_penalizes_score(params: dict, weights: dict) -> None:
    """潜在反转（跌到区间下沿）要重扣分，避免继续追空。"""
    features = make_features()
    plain = run(features, params, weights)
    phase = PhaseResult(
        phase="reversal", score=42.0, note="潜在反转：已跌到区间下沿", reasons=["区间位置 2%"]
    )
    signal = build_signal(
        make_instrument(),
        features,
        classify(features, params),
        params,
        weights,
        "1d",
        phase=phase,
    )

    assert signal.phase_label == "潜在反转"
    assert signal.score == pytest.approx(plain.score * 0.6, rel=1e-2)
    assert signal.direction == Direction.NONE.value
    assert any("潜在反转" in reason for reason in signal.reasons)


def test_chase_bias_is_flagged(params: dict, weights: dict) -> None:
    """顺势但短线乖离过大（离 EMA 快线 > 10%）：只提示追单风险，不改分数。"""
    features = make_features(
        close=90.0,
        ema_fast=92.0,
        ema_slow=96.0,
        ema_trend=102.0,
        slope=-0.0009,
        macd_hist=-0.4,
        rsi=38.0,
        donchian_upper=104.0,
        donchian_lower=91.0,
        bias_fast=-0.12,
    )
    plain = run(features, params, weights)
    phase = PhaseResult(phase="trend", score=55.0, note="趋势中段", reasons=["均线空头"])
    signal = build_signal(
        make_instrument(),
        features,
        classify(features, params),
        params,
        weights,
        "1d",
        phase=phase,
    )

    assert signal.direction == Direction.SHORT.value
    assert signal.score == pytest.approx(plain.score, rel=1e-2)
    assert any("追单提示" in reason for reason in signal.reasons)


def test_chase_bias_not_applied_to_breakout(params: dict, weights: dict) -> None:
    """突破初期的大乖离是突破本身，不该被追单扣分。"""
    features = make_features(
        close=90.0,
        ema_fast=92.0,
        ema_slow=96.0,
        ema_trend=102.0,
        slope=-0.0009,
        macd_hist=-0.4,
        rsi=38.0,
        donchian_upper=104.0,
        donchian_lower=91.0,
        bias_fast=-0.12,
    )
    plain = run(features, params, weights)
    phase = PhaseResult(phase="breakout", score=90.0, note="下破箱体", reasons=["下破"])
    signal = build_signal(
        make_instrument(),
        features,
        classify(features, params),
        params,
        weights,
        "1d",
        phase=phase,
    )

    assert signal.score == pytest.approx(plain.score, rel=1e-2)
    assert not any("乖离" in reason for reason in signal.reasons)


def test_chase_bias_limit_zero_disables_guard(params: dict, weights: dict) -> None:
    """阈值填 0 = 关闭追单扣分，不能被当成「任何负乖离都算过冲」。"""
    features = make_features(
        close=90.0,
        ema_fast=92.0,
        ema_slow=96.0,
        ema_trend=102.0,
        slope=-0.0009,
        macd_hist=-0.4,
        rsi=38.0,
        donchian_upper=104.0,
        donchian_lower=91.0,
        bias_fast=-0.12,
    )
    phase = PhaseResult(phase="trend", score=55.0, note="趋势中段", reasons=["均线空头"])
    signal = build_signal(
        make_instrument(),
        features,
        classify(features, params),
        {**params, "chase_bias_limit": 0.0},
        weights,
        "1d",
        phase=phase,
    )
    assert not any("乖离" in reason for reason in signal.reasons)


def test_take_profit_beyond_52w_low_is_flagged(params: dict, weights: dict) -> None:
    """止盈价落在 52 周低点之下：需要先破前低，理由里要提示空间存疑。"""
    features = make_features(
        close=90.0,
        ema_fast=92.0,
        ema_slow=96.0,
        ema_trend=102.0,
        slope=-0.0009,
        macd_hist=-0.4,
        rsi=38.0,
        donchian_upper=104.0,
        donchian_lower=91.0,
        dist_low52=3.0,
    )
    signal = run(features, params, weights)
    assert signal.direction == Direction.SHORT.value
    assert any("下方空间存疑" in reason for reason in signal.reasons)


def test_phase_risk_overrides_stops(params: dict, weights: dict) -> None:
    """趋势中段用更宽的 2.0/4.0 倍数（回测结论），而不是全局的 1.5/2.5。"""
    features = make_features()
    phase = PhaseResult(phase="trend", score=15.0, note="趋势中段", reasons=["均线多头排列"])
    signal = build_signal(
        make_instrument(),
        features,
        classify(features, params),
        params,
        weights,
        "1d",
        phase=phase,
    )
    assert signal.direction != "none"
    assert abs(signal.price - signal.stop_loss) == pytest.approx(2.0 * features.atr)
    assert abs(signal.take_profit - signal.price) == pytest.approx(4.0 * features.atr)
    assert any("本阶段风控" in reason for reason in signal.reasons)


def test_tp_structure_caps_below_previous_low(params: dict, weights: dict) -> None:
    """做空：ATR 目标压到前低之下时，止盈改到前低（较近者），盈亏比随之重算。"""
    features = make_features(
        close=90.0,
        ema_fast=92.0,
        ema_slow=96.0,
        ema_trend=102.0,
        slope=-0.0009,
        macd_hist=-0.4,
        rsi=38.0,
        donchian_upper=104.0,
        donchian_lower=91.0,
        level_low20=85.5,
        dist_low52=8.0,
    )
    plain = run(features, {**params, "tp_structure": False}, weights)
    assert plain.take_profit == pytest.approx(85.0)  # 2.5×ATR，落在这道前低之下

    capped = run(features, {**params, "tp_structure": True, "tp_structure_min_rr": 1.5}, weights)
    assert capped.take_profit == pytest.approx(85.5)
    assert capped.risk_reward == pytest.approx(1.5, abs=1e-2)
    assert any("止盈取结构位" in reason for reason in capped.reasons)


def test_tp_structure_too_close_keeps_atr_target(params: dict, weights: dict) -> None:
    """前低离现价太近（按它止盈盈亏比不够）时不做结构位止盈，只提示空间要打折。"""
    features = make_features(
        close=90.0,
        ema_fast=92.0,
        ema_slow=96.0,
        ema_trend=102.0,
        slope=-0.0009,
        macd_hist=-0.4,
        rsi=38.0,
        donchian_upper=104.0,
        donchian_lower=91.0,
        level_low20=89.0,
        dist_low52=8.0,
    )
    signal = run(features, {**params, "tp_structure": True, "tp_structure_min_rr": 1.5}, weights)
    assert signal.take_profit == pytest.approx(85.0)
    assert any("离现价太近" in reason for reason in signal.reasons)


def test_tp_structure_caps_long_above_previous_high(params: dict, weights: dict) -> None:
    """做多：ATR 目标越过前高时，止盈改到前高。"""
    features = make_features(level_high20=114.5, dist_high52=30.0)
    plain = run(features, {**params, "tp_structure": False}, weights)
    assert plain.take_profit == pytest.approx(115.0)  # 110 + 2.5×2，越过前高 114.5

    capped = run(features, {**params, "tp_structure": True, "tp_structure_min_rr": 1.5}, weights)
    assert capped.take_profit == pytest.approx(114.5)  # 距现价正好 1.5 倍风险，仍接受
    assert any("止盈取结构位" in reason for reason in capped.reasons)


def test_phase_score_bonus_raises_threshold(params: dict, weights: dict) -> None:
    """阶段分数加成会把偏弱的信号拦下来，并在理由里写清加成。"""
    strict = {**params, "phase_risk": {"base": {"score_bonus": 45.0}}}
    features = make_features(rsi=48.0, volume_ratio=0.3, macd_hist=-0.1, donchian_upper=120.0)
    phase = PhaseResult(phase="base", score=10.0, note="箱体整理", reasons=[])
    signal = build_signal(
        make_instrument(),
        features,
        classify(features, strict),
        strict,
        weights,
        "1d",
        phase=phase,
    )
    assert signal.direction == Direction.NONE.value
    assert any("加成" in reason for reason in signal.reasons)


def test_mtf_off_keeps_score(params: dict, weights: dict) -> None:
    """默认关闭时不比较、不扣分：只把「逆风」如实写进字段，供界面标黄。"""
    features = make_features(mtf_dir="down", mtf_label="周线")
    signal = run(features, params, weights)
    assert signal.direction == Direction.LONG.value
    assert signal.score == pytest.approx(run(make_features(), params, weights).score)
    assert signal.mtf_dir == "down"
    assert signal.mtf_conflict == 1.0
    assert not any("多周期逆风" in reason for reason in signal.reasons)


def test_mtf_penalty_discounts_counter_trend(params: dict, weights: dict) -> None:
    """日线做多但周线空头排列：减分模式按系数打折，并记录逆风标记。"""
    features = make_features(mtf_dir="down", mtf_label="周线")
    plain = run(features, {**params, "mtf_filter": "off"}, weights)
    signal = run(features, {**params, "mtf_filter": "penalty", "mtf_penalty": 0.85}, weights)
    assert signal.direction == Direction.LONG.value
    assert signal.score == pytest.approx(plain.score * 0.85, rel=1e-2)
    assert signal.mtf_conflict == 1.0
    assert signal.mtf_label == "周线"
    assert any("多周期逆风" in reason for reason in signal.reasons)


def test_mtf_block_forces_watch(params: dict, weights: dict) -> None:
    """强制观望模式：逆风单直接不给方向。"""
    features = make_features(mtf_dir="down", mtf_label="周线")
    signal = run(features, {**params, "mtf_filter": "block"}, weights)
    assert signal.direction == Direction.NONE.value
    assert signal.mtf_conflict == 1.0
    assert any("强制观望" in reason for reason in signal.reasons)


def test_mtf_aligned_is_not_penalized(params: dict, weights: dict) -> None:
    """周线与日线同向：不加也不减，只写一条顺风理由。"""
    features = make_features(mtf_dir="up", mtf_label="周线")
    plain = run(features, {**params, "mtf_filter": "off"}, weights)
    signal = run(features, {**params, "mtf_filter": "penalty"}, weights)
    assert signal.score == pytest.approx(plain.score)
    assert signal.mtf_conflict == 0.0
    assert any("顺风" in reason for reason in signal.reasons)
