"""打分与信号生成：0~100 共振打分 + ATR 止损止盈。

分数只由可复现的规则产生，LLM 不参与打分（后续只做复核与解释）。
"""

from __future__ import annotations

from typing import Any

from ..core.models import Direction, Instrument, Regime, Signal
from .factors import Features
from .phase import PhaseResult
from .regime import RegimeResult


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _resolve_direction(features: Features, regime_result: RegimeResult) -> tuple[str, str]:
    """先按行情状态给方向，震荡市只在通道边界做突破。"""
    regime = regime_result.regime
    if regime == Regime.TREND_UP.value:
        return Direction.LONG.value, "上升趋势，顺势做多"
    if regime == Regime.TREND_DOWN.value:
        return Direction.SHORT.value, "下降趋势，顺势做空"
    if regime == Regime.HIGH_VOL.value:
        return Direction.NONE.value, "高波动状态，暂停开仓"

    if features.close >= features.donchian_upper:
        return Direction.LONG.value, "震荡市但收盘突破唐奇安上轨"
    if features.close <= features.donchian_lower:
        return Direction.SHORT.value, "震荡市但收盘跌破唐奇安下轨"
    return Direction.NONE.value, "震荡市且未触及通道边界"


def _trend_score(features: Features, direction: str) -> float:
    if direction == Direction.LONG.value:
        checks = [
            features.ema_fast > features.ema_slow,
            features.ema_slow > features.ema_trend,
            features.close > features.ema_fast,
        ]
    else:
        checks = [
            features.ema_fast < features.ema_slow,
            features.ema_slow < features.ema_trend,
            features.close < features.ema_fast,
        ]
    return sum(1 for ok in checks if ok) / len(checks)


def _momentum_score(features: Features, direction: str) -> float:
    rsi_value = features.rsi
    if direction == Direction.LONG.value:
        if rsi_value >= 80:
            return 0.25  # 过热，追高风险
        if rsi_value >= 55:
            return 1.0
        if rsi_value >= 50:
            return 0.7
        if rsi_value >= 45:
            return 0.35
        return 0.05
    if rsi_value <= 20:
        return 0.25
    if rsi_value <= 45:
        return 1.0
    if rsi_value <= 50:
        return 0.7
    if rsi_value <= 55:
        return 0.35
    return 0.05


def _breakout_score(features: Features, direction: str) -> float:
    channel = features.donchian_upper - features.donchian_lower
    if channel <= 0:
        return 0.5
    if direction == Direction.LONG.value:
        return _clamp((features.close - features.donchian_lower) / channel)
    return _clamp((features.donchian_upper - features.close) / channel)


def _volume_score(features: Features) -> float:
    return _clamp(features.volume_ratio / 1.5)


def _macd_score(features: Features, direction: str) -> float:
    if direction == Direction.LONG.value:
        return 1.0 if features.macd_hist > 0 else 0.15
    return 1.0 if features.macd_hist < 0 else 0.15


def _regime_score(regime_result: RegimeResult) -> float:
    if regime_result.is_trend:
        return 1.0
    if regime_result.regime == Regime.RANGE.value:
        return 0.4
    return 0.0


def _phase_risk(params: dict[str, Any], phase: PhaseResult | None) -> dict[str, float]:
    """按波段阶段取风控倍数；没配置的阶段回落到全局 sl_atr / tp_atr。"""
    table = params.get("phase_risk") or {}
    if not isinstance(table, dict):
        return {}
    value = table.get(phase.phase if phase is not None else "none")
    return value if isinstance(value, dict) else {}


def _nearest_structure(features: Features, direction: str, price: float) -> float | None:
    """离现价最近的一道结构位：做空取前低（20 根低点 / 52 周低点），做多取前高。"""
    levels: list[float] = []
    if direction == Direction.SHORT.value:
        candidates = (
            float(getattr(features, "level_low20", 0.0)),
            price * (1.0 - features.dist_low52 / 100.0) if features.dist_low52 > 0 else 0.0,
        )
        levels = [level for level in candidates if 0 < level < price]
        return max(levels) if levels else None
    if direction == Direction.LONG.value:
        candidates = (
            float(getattr(features, "level_high20", 0.0)),
            price * (1.0 + features.dist_high52 / 100.0) if features.dist_high52 > 0 else 0.0,
        )
        levels = [level for level in candidates if level > price]
        return min(levels) if levels else None
    return None


def build_signal(
    instrument: Instrument,
    features: Features,
    regime_result: RegimeResult,
    params: dict[str, Any],
    weights: dict[str, float],
    timeframe: str,
    phase: PhaseResult | None = None,
) -> Signal:
    direction, reason = _resolve_direction(features, regime_result)
    reasons = [reason, regime_result.reason]

    components: dict[str, float] = {}
    if direction != Direction.NONE.value:
        components = {
            "trend": _trend_score(features, direction),
            "momentum": _momentum_score(features, direction),
            "breakout": _breakout_score(features, direction),
            "volume": _volume_score(features),
            "macd": _macd_score(features, direction),
            "regime": _regime_score(regime_result),
        }

    score = sum(weights.get(key, 0.0) * value for key, value in components.items())

    # 波段阶段：趋势末段要扣分并提示，避免在延伸末端追单
    if phase is not None:
        reasons.append(f"波段阶段：{phase.label}（阶段分 {phase.score:.0f}）")
        reasons.extend(f"阶段依据: {item}" for item in phase.reasons)
        if phase.phase == "reversal":
            # 已跌到区间下沿：继续追空的期望为负（实测该位置后续 20 根平均反弹 +2.45%），
            # 共振分按 6 折处理，通常会被门槛直接降到「观察」
            score *= 0.6
            reasons.append(f"潜在反转扣分 40%：{phase.note}")
        elif direction != Direction.NONE.value and phase.phase == "extended":
            score *= 0.85
            reasons.append(f"趋势末段扣分 15%：{phase.note}")
        elif direction != Direction.NONE.value:
            reasons.append(phase.note)

    # 多周期共振：日线方向与高一级周期（日线看周线）相反 = 逆风，按设置减分或强制观望。
    # 数据（36 个美股、2 年逐根回放）说明周线方向并不能单独区分单笔好坏：
    # 做多逆风 +1.18% / 顺风 +1.15%，做空逆风 +0.32% / 顺风 -0.43%，差别都在噪声里，
    # 所以本项默认关闭（off），只提供开关；打开后「强制观望」能明显压回撤（48%→33%）
    # 但那是少做单带来的，不能算作周线方向的预测力。
    mtf_mode = str(params.get("mtf_filter", "off")).lower()
    mtf_dir = str(getattr(features, "mtf_dir", "none"))
    mtf_label = str(getattr(features, "mtf_label", "")) or "高周期"
    mtf_conflict = 0.0
    if mtf_dir in ("up", "down") and direction != Direction.NONE.value:
        side_text = "多头" if mtf_dir == "up" else "空头"
        aligned = (direction == Direction.LONG.value) == (mtf_dir == "up")
        if aligned:
            if mtf_mode in ("penalty", "block"):
                reasons.append(f"多周期共振：{mtf_label}也是{side_text}排列，顺风")
        else:
            # 逆风标记与模式无关：即使不干预分数也如实写进字段，界面据此标黄
            mtf_conflict = 1.0
            if mtf_mode == "block":
                reasons.append(
                    f"多周期逆风：{mtf_label}是{side_text}排列，与本单方向相反，按设置强制观望"
                )
                direction = Direction.NONE.value
            elif mtf_mode == "penalty":
                mtf_penalty = float(params.get("mtf_penalty", 0.85))
                score *= mtf_penalty
                reasons.append(
                    f"多周期逆风：{mtf_label}是{side_text}排列，共振分 ×{mtf_penalty:g}"
                )

    # 追单风险提示：顺势方向但短线乖离过大（离 EMA20 太远）= 已过冲，追进去容易吃反弹。
    # 只做提示、不扣分：回测里扣 15% 对整体期望没有增益（781→779 笔，平均 0.70%→0.68%），
    # 说明这类信号本身并不系统性更差，但值得在理由里标出来让人/模型多看一眼。
    # 只对趋势中段/末段提示——突破初期的大乖离通常是突破本身。
    bias_limit = float(params.get("chase_bias_limit", 0.10))
    bias_fast = float(getattr(features, "bias_fast", 0.0))
    overextended = (direction == Direction.SHORT.value and bias_fast <= -bias_limit) or (
        direction == Direction.LONG.value and bias_fast >= bias_limit
    )
    if (
        bias_limit > 0
        and overextended
        and phase is not None
        and phase.phase in ("trend", "extended")
    ):
        reasons.append(
            f"追单提示：短线乖离 {bias_fast * 100:+.1f}%（阈值 ±{bias_limit * 100:.0f}%），"
            "已明显偏离 EMA 快线，注意超卖/超买反弹（本项不扣分）"
        )

    # 按阶段的风控倍数与分数加成：趋势中段/末段放宽止损后回测期望明显变好
    risk = _phase_risk(params, phase)
    sl_mult = float(risk.get("sl_atr", params["sl_atr"]))
    tp_mult = float(risk.get("tp_atr", params["tp_atr"]))
    threshold = float(params["min_score"]) + float(risk.get("score_bonus", 0.0))

    if direction != Direction.NONE.value and score < threshold:
        if threshold > float(params["min_score"]):
            reasons.append(
                f"分数 {score:.1f} 低于门槛 {threshold:.0f}"
                f"（本阶段要求加成 {threshold - float(params['min_score']):.0f}），降级为观察"
            )
        else:
            reasons.append(f"分数 {score:.1f} 低于门槛 {threshold:.0f}，降级为观察")
        direction = Direction.NONE.value

    if (
        phase is not None
        and phase.phase == "reversal"
        and direction != Direction.NONE.value
    ):
        # 即使分数仍过门槛也不给方向：本系统只有顺势入场，底部不追空、也不提前猜底
        reasons.append("潜在反转阶段只观察：不追空，也不提前猜底，等放量止跌或收复 EMA20")
        direction = Direction.NONE.value

    if (
        phase is not None
        and direction != Direction.NONE.value
        and (sl_mult != float(params["sl_atr"]) or tp_mult != float(params["tp_atr"]))
    ):
        reasons.append(f"本阶段风控：止损 {sl_mult:g}×ATR，止盈 {tp_mult:g}×ATR")

    # 分项解释，方便人工复核
    if components:
        reasons.append(
            "分项: "
            + " ".join(f"{k}={components[k]:.2f}" for k in ("trend", "momentum", "breakout", "volume", "macd", "regime"))
        )
        reasons.append(
            f"均线 EMA{params['ema_fast']}={features.ema_fast:.4f} "
            f"EMA{params['ema_slow']}={features.ema_slow:.4f} "
            f"EMA{params['ema_trend']}={features.ema_trend:.4f}"
        )
        reasons.append(
            f"RSI={features.rsi:.1f} ADX={features.adx:.1f} "
            f"量比={features.volume_ratio:.2f} ATR%={features.atr_pct * 100:.2f}%"
        )

    price = features.close
    if direction == Direction.LONG.value:
        stop_loss = price - sl_mult * features.atr
        take_profit = price + tp_mult * features.atr
        risk = price - stop_loss
    elif direction == Direction.SHORT.value:
        stop_loss = price + sl_mult * features.atr
        take_profit = price - tp_mult * features.atr
        risk = stop_loss - price
    else:
        stop_loss = price
        take_profit = price
        risk = 0.0

    reward = abs(take_profit - price)
    risk_reward = reward / risk if risk > 0 else 0.0

    # 结构位止盈：ATR 目标与前低/前高取较近者。
    # 做空时「前低」= 前 20 根低点与 52 周低点里离现价最近的那一道，做多反之。
    # 门槛 tp_structure_min_rr > 0 时，若结构位近到盈亏比不够，就退回 ATR 目标并提示。
    if bool(params.get("tp_structure", False)) and risk > 0:
        level = _nearest_structure(features, direction, price)
        beyond = (
            level is not None
            and (
                (direction == Direction.SHORT.value and level > take_profit)
                or (direction == Direction.LONG.value and level < take_profit)
            )
        )
        if beyond and level is not None:
            min_rr = float(params.get("tp_structure_min_rr", 0.0))
            side = "前低" if direction == Direction.SHORT.value else "前高"
            if min_rr <= 0 or abs(level - price) / risk >= min_rr:
                take_profit = level
                reward = abs(take_profit - price)
                risk_reward = reward / risk
                reasons.append(
                    f"止盈取结构位：{side} {level:.4f} 比 ATR 目标更近，"
                    f"改为在前{side[1]}附近止盈（盈亏比 {risk_reward:.2f}）"
                )
            else:
                reasons.append(
                    f"{side} {level:.4f} 离现价太近（按该位置止盈盈亏比不足 {min_rr:g}），"
                    "仍用 ATR 目标，但这一段空间要打折看"
                )

    # 出场规则提示：跟踪止损模式下止盈价只是参考，实际按 EMA 快线跟踪
    if direction != Direction.NONE.value and str(params.get("trail_mode", "off")).lower() == "ema":
        reasons.append(
            f"出场规则：盈利达到 {float(params.get('trail_trigger_r', 1.0)):g} 倍风险后改用 "
            f"EMA{int(params['ema_fast'])} 跟踪止损、不再设固定止盈（上面止盈价仅作参考）"
        )

    # 止盈空间：目标价越过 52 周极值等于要求先破前低/前高，实际达成概率会打折
    if direction == Direction.SHORT.value and features.dist_low52 > 0:
        low_52 = price * (1.0 - features.dist_low52 / 100.0)
        if take_profit < low_52:
            reasons.append(
                f"止盈 {take_profit:.4f} 落在 52 周低点 {low_52:.4f} 之下（需先破前低），"
                "下方空间存疑，可考虑用前低上方作为实际目标"
            )
    elif direction == Direction.LONG.value and features.dist_high52 > 0:
        high_52 = price * (1.0 + features.dist_high52 / 100.0)
        if take_profit > high_52:
            reasons.append(
                f"止盈 {take_profit:.4f} 落在 52 周高点 {high_52:.4f} 之上（需先破前高），"
                "上方空间存疑，可考虑用前高下方作为实际目标"
            )

    return Signal(
        symbol=instrument.symbol,
        name=instrument.name,
        asset_class=instrument.asset_class.value,
        timeframe=timeframe,
        direction=direction,
        score=round(score, 2),
        price=price,
        stop_loss=stop_loss,
        take_profit=take_profit,
        risk_reward=risk_reward,
        regime=regime_result.regime,
        adx=regime_result.adx,
        atr=features.atr,
        atr_pct=features.atr_pct,
        rsi=features.rsi,
        volume_ratio=features.volume_ratio,
        reasons=reasons,
        phase=phase.phase if phase else "none",
        phase_label=phase.label if phase else "",
        phase_score=phase.score if phase else 0.0,
        phase_note=phase.note if phase else "",
        reversal_side=phase.side if phase else "",
        mtf_dir=mtf_dir,
        mtf_label=mtf_label,
        mtf_conflict=mtf_conflict,
        kdj_k=features.kdj_k,
        kdj_d=features.kdj_d,
        kdj_j=features.kdj_j,
        chg_5=features.chg_5,
        chg_20=features.chg_20,
        dist_high52=features.dist_high52,
        dist_low52=features.dist_low52,
        high20_break=features.high20_break,
        low20_break=features.low20_break,
        range_pos=features.range_pos,
        bias_fast=features.bias_fast,
        bar_bull=features.bar_bull,
        body_ratio=features.body_ratio,
        lower_wick=features.lower_wick,
        upper_wick=features.upper_wick,
        higher_low=features.higher_low,
        divergence=features.divergence,
        failed_breakdown=features.failed_breakdown,
        swing_low=features.swing_low,
        swing_high=features.swing_high,
    )
