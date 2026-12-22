"""波段阶段识别：把「刚筑底/刚突破」和「趋势中段/趋势末段」区分开。

思路拼自三套公开做法（不引入新依赖，纯 pandas 重写）：

- Weinstein 阶段分析：均线走平、价格在箱体内震荡后放量突破 = 第 2 阶段起点；
- Minervini 趋势模板 / VCP：突破前波动收缩（ATR 压缩）、箱体振幅收窄；
- 趋势延伸度：价格偏离 EMA200 的 ATR 倍数过大、RSI 极值 = 趋势末段（追单风险高）。

本模块只回答「现在处在波段的哪个阶段」，不覆盖原有 regime 与共振打分。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from .factors import Features, atr as atr_series

PHASE_LABELS: dict[str, str] = {
    "base": "箱体整理",
    "breakout": "突破初期",
    "trend": "趋势中段",
    "extended": "趋势末段",
    "reversal": "潜在反转",
    "none": "无结构",
}


@dataclass
class PhaseResult:
    phase: str
    score: float  # 阶段分 0~100：越接近波段起点越高，越到末段越低
    note: str  # 一句话操作提示
    reasons: list[str] = field(default_factory=list)
    side: str = ""  # 反转方向：bottom=底部止跌，top=顶部滞涨（其它阶段为空）

    @property
    def label(self) -> str:
        return PHASE_LABELS.get(self.phase, self.phase)


def classify_phase(df: pd.DataFrame, features: Features, params: dict[str, Any]) -> PhaseResult:
    """判定波段阶段。数据不足时退化为趋势延伸度判断，不抛异常。"""
    close = features.close
    atr_value = float(features.atr or 0.0)
    window = int(params.get("base_window", 60))
    recent = int(params.get("breakout_recent", 5))
    base_range_pct = float(params.get("base_range_pct", 0.12))
    extended_atr = float(params.get("extended_atr", 6.0))
    rsi_extreme = float(params.get("extended_rsi", 78.0))

    box_high: float | None = None
    box_low: float | None = None
    box_tight = False
    box_flat = False
    base_atr_mult = float(params.get("base_atr_mult", 12.0))

    # 箱体不含最新一根，避免当前 K 线把箱体自己顶大
    if len(df) >= window + recent + 1:
        box = df.iloc[-(window + 1) : -1]
        box_high = float(box["high"].max())
        box_low = float(box["low"].min())
        span = box_high - box_low
        box_height = span / close if close else 1.0
        # 两条同时满足才算收敛：振幅占价格比例小，且振幅不超过 N 倍 ATR。
        # 只用价格比例会让外汇这类低波动品种永远「像箱体」（4% 的波动其实已经很大）。
        atr_ratio = span / atr_value if atr_value > 0 else float("inf")
        box_tight = box_height <= base_range_pct and atr_ratio <= base_atr_mult
        # 价格在箱体里横向走，而不是从箱顶单边跌到箱底
        first_close = float(box["close"].iloc[0])
        drift = abs(close - first_close) / span if span > 0 else 0.0
        box_flat = drift <= 0.6

    contraction = _is_contracting(df, params)
    extension = (close - features.ema_slow) / atr_value if atr_value > 0 else 0.0

    # 1) 刚刚突破箱体：波段起点
    if box_tight and box_high is not None and box_low is not None:
        recent_closes = df["close"].iloc[-recent:]
        broke_up = close > box_high and bool((recent_closes <= box_high).any())
        broke_down = close < box_low and bool((recent_closes >= box_low).any())
        if broke_up or broke_down:
            side = "上破" if broke_up else "下破"
            reasons = [
                f"{side}最近 {recent} 根内的 {window} 根箱体（{box_low:.4f} ~ {box_high:.4f}）"
            ]
            score = 90.0
            if features.volume_ratio >= 1.2:
                reasons.append(f"放量确认：量比 {features.volume_ratio:.2f}")
            if features.volume_ratio >= 1.5:
                score = 94.0
            if contraction:
                reasons.append("突破前 ATR 持续收缩（VCP 特征）")
                score = min(97.0, score + 2.0)
            return PhaseResult(
                phase="breakout",
                score=score,
                note=f"{side}箱体：波段起点，可等回踩箱体边界不破再进，止损放箱体另一侧",
                reasons=reasons,
            )

        # 2) 箱体内横向整理（不是单边走到箱底）：方向未定
        if not box_flat:
            # 箱体不横：说明是单边趋势刚走完一段，交给下面的趋势/末段判定
            pass
        else:
            span = box_high - box_low
            reasons = [
                f"{window} 根内振幅 {span / close * 100:.1f}% 且仅 {span / atr_value:.1f} 倍 ATR"
                f" 的收敛箱体（{box_low:.4f} ~ {box_high:.4f}）"
            ]
            if contraction:
                reasons.append("ATR 收缩，波动压缩中")
            if abs(extension) < 3:
                reasons.append(f"价格贴近 EMA{int(params.get('ema_slow', 50))}，未大幅偏离")
            return PhaseResult(
                phase="base",
                score=80.0 if contraction else 70.0,
                note="箱体整理：上下沿未破，等放量突破再动手，不提前猜方向",
                reasons=reasons,
            )

    # 2) 没有收敛箱体，但最近几根「首次」收在前 window 根极值之外：
    #    以前这类会被判成趋势中段，按「刚突破前高不算趋势」的口径应算突破初期。
    #    用收盘价做「前一根本身有没有创新高」的比较，连续新高的趋势不会误判成突破。
    if bool(params.get("breakout_standalone", True)):
        hit = _standalone_breakout(df, window, recent)
        if hit is not None:
            side, edge, offset, ratio = hit
            min_ratio = float(params.get("breakout_volume_ratio", 1.2))
            if ratio >= min_ratio:
                score = 82.0 if offset <= 2 else 76.0
                reasons = [f"{side} {offset} 根前的 {window} 根极值 {edge:.4f}（无箱体收敛，直接突破）"]
                if min_ratio > 0:
                    reasons.append(f"突破根量比 {ratio:.2f}（阈值 {min_ratio:g}）")
                if ratio >= 1.5:
                    score = min(88.0, score + 4.0)
                if side == "上破":
                    note = "上破前高：波段起点，可等回踩突破位不破再进，止损放突破位下方"
                else:
                    note = "下破前低：空头波段起点，可等反抽不过再进，止损放突破位上方"
                return PhaseResult(phase="breakout", score=score, note=note, reasons=reasons)

    # 2.5) 下跌趋势但已跌到区间下沿：动能基本耗尽，更容易反弹（实测后续 20 根平均 +2.45%、胜率 55.7%）
    range_pos = float(getattr(features, "range_pos", 0.5))
    reversal_pos = float(params.get("reversal_range_pos", 0.2))
    range_window = int(params.get("range_window", 120))
    # 最后一根 K 线的阴阳/实体只写进理由，不参与分类：分类只看价格位置。
    # 「只保留收阳的反转」是扫描层的筛选项（reversal_bar_confirm），不改阶段本身。
    bar_bull = float(getattr(features, "bar_bull", 0.5))
    bar_note = (
        f"最后一根{'收阳' if bar_bull >= 0.5 else '收阴'}"
        f"（实体 {float(getattr(features, 'body_ratio', 0.0)):.0%}）"
    )
    # 摆动结构只写进理由（实测不能提升期望，不作为入场触发）
    structure_note = ""
    divergence = str(getattr(features, "divergence", "none"))
    if divergence in ("rsi", "macd"):
        structure_note = f"出现底背离（{'RSI' if divergence == 'rsi' else 'MACD'}），结构有转好迹象"
    elif float(getattr(features, "failed_breakdown", 0.0)) >= 0.5:
        structure_note = "跌破前低后又被收回（假破），空头动能可能不足"
    elif float(getattr(features, "higher_low", 0.0)) >= 0.5:
        structure_note = "最近一个摆动低点抬高，下跌结构出现松动"
    if reversal_pos > 0 and features.ema_fast < features.ema_slow and range_pos <= reversal_pos:
        return PhaseResult(
            phase="reversal",
            score=42.0,
            note="潜在反转：已跌到区间下沿，别追空，等放量止跌或收复 EMA20 再评估",
            reasons=[
                f"均线仍是空头，但价格落在近 {range_window} 根区间的下沿（位置 {range_pos:.0%}，"
                f"阈值 {reversal_pos:.0%}）",
                "该位置历史上更容易出现反弹，继续追空的风险明显偏高",
                bar_note,
                *([structure_note] if structure_note else []),
            ],
            side="bottom",
        )

    # 2.6) 顶部镜像（可选）：多头涨到区间上沿，滞涨风险交给「潜在反转」而不是追多。
    #      默认关闭——实测多头贴上沿后续 20 根平均 +1.60%，多数是延续而非反转。
    if bool(params.get("reversal_both_sides", False)) and reversal_pos > 0:
        if features.ema_fast > features.ema_slow and range_pos >= 1.0 - reversal_pos:
            return PhaseResult(
                phase="reversal",
                score=42.0,
                note="潜在反转（顶部）：已涨到区间上沿，别追多，等放量滞涨或跌破 EMA20 再评估",
                reasons=[
                    f"均线仍多头，但价格落在近 {range_window} 根区间的上沿（位置 {range_pos:.0%}）",
                    "开启「顶部也判潜在反转」后，该位置按反转风险处理，不给做多方向",
                    bar_note,
                ],
                side="top",
            )

    # 3) 趋势已走一段：用「离 EMA200 的 ATR 倍数 + RSI 极值」判断是否到末段
    rsi_hot = features.rsi >= rsi_extreme or features.rsi <= 100.0 - rsi_extreme
    stretched = abs(extension) >= extended_atr
    if stretched or rsi_hot:
        reasons = []
        if stretched:
            reasons.append(
                f"价格偏离 EMA{int(params.get('ema_slow', 50))} 达 {extension:.1f} ATR"
                f"（阈值 {extended_atr:.0f}）"
            )
        if rsi_hot:
            reasons.append(f"RSI {features.rsi:.1f} 处于极值区")
        return PhaseResult(
            phase="extended",
            score=25.0,
            note="趋势末段：价格已远离均线，追单风险大，等回踩 EMA20/50 再评估",
            reasons=reasons,
        )

    if reversal_pos > 0 and features.ema_fast > features.ema_slow and range_pos <= reversal_pos:
        return PhaseResult(
            phase="trend",
            score=35.0,
            note="趋势已回落至区间下沿，趋势可能失效，等重新站上 EMA20 再评估",
            reasons=[
                f"均线仍多头，但价格已跌到近 {range_window} 根区间下沿（位置 {range_pos:.0%}）",
                "该位置后续表现历史上偏弱，不宜按「趋势中段」对待",
                bar_note,
            ],
        )

    return PhaseResult(
        phase="trend",
        score=55.0,
        note="趋势中段：方向明确但已走一段，仓位宜轻、止损跟紧",
        reasons=[f"价格偏离 EMA{int(params.get('ema_slow', 50))} {extension:.1f} ATR，尚未过度延伸"],
    )


def _standalone_breakout(
    df: pd.DataFrame, window: int, recent: int
) -> tuple[str, float, int, float] | None:
    """最近 N 根内「首次」收在前 window 根极值之外，返回（方向, 突破位, 根数, 突破根量比）。

    只认首次突破：前一根必须还在极值之内。这样一路连续新高的上升趋势不会被算成突破，
    而是留给趋势/末段判断；真正的箱体突破（已在上面的分支处理）也不会走到这里。
    """
    if len(df) < window + recent + 2:
        return None
    closes = df["close"].to_numpy(dtype=float)
    volumes = df["volume"].to_numpy(dtype=float)
    total = len(closes)
    for offset in range(1, recent + 1):
        index = total - offset
        level_high = float(closes[index - window : index].max())
        level_low = float(closes[index - window : index].min())
        prev_high = float(closes[index - window - 1 : index - 1].max())
        prev_low = float(closes[index - window - 1 : index - 1].min())
        broke_up = closes[index] > level_high and closes[index - 1] <= prev_high
        broke_down = closes[index] < level_low and closes[index - 1] >= prev_low
        if not (broke_up or broke_down):
            continue
        side, edge = ("上破", level_high) if broke_up else ("下破", level_low)
        # 最新一根必须还站在突破口之外，回抽回去就认为突破失败
        last = float(closes[-1])
        if broke_up and last <= edge:
            continue
        if broke_down and last >= edge:
            continue
        base_volume = float(volumes[index - window : index].mean() or 0.0)
        ratio = float(volumes[index] / base_volume) if base_volume > 0 else 0.0
        return side, float(edge), offset, ratio
    return None


def _is_contracting(df: pd.DataFrame, params: dict[str, Any]) -> bool:
    """最近 10 根的 ATR 是否明显低于此前 50 根（波动收缩）。"""
    values = atr_series(df, int(params.get("atr_window", 14))).dropna()
    if len(values) < 70:
        return False
    recent = float(values.tail(10).mean())
    prior = float(values.iloc[-70:-10].mean())
    return prior > 0 and recent < prior * 0.85
