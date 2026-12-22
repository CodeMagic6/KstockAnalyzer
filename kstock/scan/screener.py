"""条件筛选器（screener）：用一行表达式对扫描结果做二次筛选。

支持类似 `kdj_k < 30 and volume_ratio > 2 and low20_break == 1` 的写法，
表达式在服务端用 AST 白名单求值，只允许比较/布尔/四则运算与白名单字段，
不会执行任意代码。字段说明见 FIELDS，界面会把它渲染成字段速查表。
"""

from __future__ import annotations

import ast
from typing import Any

# 字段 -> 中文说明（同时作为白名单，未列出的标识符一律拒绝）
FIELDS: dict[str, str] = {
    "price": "现价",
    "score": "共振分 0~100（方向配合度）",
    "phase_score": "阶段分 0~100（越接近波段起点越高）",
    "stop_loss": "止损价（观望信号等于现价）",
    "take_profit": "止盈价（观望信号等于现价）",
    "risk_reward": "盈亏比",
    "rsi": "RSI(14)",
    "adx": "ADX(14)，≥25 视为有趋势",
    "atr": "ATR(14) 绝对值",
    "atr_pct": "ATR / 现价（小数，0.02 = 2%）",
    "volume_ratio": "量比（相对 20 根均量）",
    "kdj_k": "KDJ 的 K 值",
    "kdj_d": "KDJ 的 D 值",
    "kdj_j": "KDJ 的 J 值（3K-2D）",
    "chg_5": "近 5 根涨跌幅（小数，0.03 = +3%）",
    "chg_20": "近 20 根涨跌幅（小数）",
    "dist_high52": "距 52 周最高价的百分比（正数=低于最高）",
    "dist_low52": "距 52 周最低价的百分比（正数=高于最低）",
    "high20_break": "收盘创 20 根新高：1 / 0",
    "low20_break": "收盘破 20 根新低：1 / 0",
    "range_pos": "近 N 根区间位置 0~1（0=区间下沿，1=上沿；N 默认 120）",
    "bias_fast": "现价相对 EMA 快线的乖离（小数，-0.11 = 低于 EMA20 11%）",
    "bar_bull": "最后一根 K 线：1=阳线，0=阴线",
    "body_ratio": "最后一根 K 线：实体 / 振幅（0~1）",
    "lower_wick": "最后一根 K 线：下影 / 振幅（0~1，越大越像下影 pinbar）",
    "upper_wick": "最后一根 K 线：上影 / 振幅（0~1）",
    "phase": '阶段：base / breakout / trend / extended / reversal',
    "reversal_side": "反转方向：bottom=底部止跌 / top=顶部滞涨（仅潜在反转有值）",
    "mtf_dir": "高一级周期方向：up / down / none（日线看周线，周线由日线重采样 EMA20/50）",
    "mtf_conflict": "本单方向与高一级周期相反（逆风单）=1；只标记，是否扣分看「逆风处理」设置",
    "cluster_size": "同簇（同方向高相关）条数，含自己；2 表示与别的标的被判为同一笔赌注",
    "cluster_leader": "同簇成交额最大（龙头）的代码",
    "cluster_volatile": "同簇 ATR% 最大（波动最大）的代码",
    "divergence": '底背离：rsi / macd / none（摆动低点走低但指标抬高）',
    "failed_breakdown": "近 10 根内跌破前低又收回（假破）=1",
    "higher_low": "最近两个摆动低点抬高=1",
    "regime": "状态：trend_up / trend_down / range / high_vol",
    "direction": "方向：long / short / none",
    "asset_class": "资产类别：equity / futures / forex / crypto",
    "symbol": "标的代码",
    "timeframe": "周期",
}

_ALLOWED_NODES = (
    ast.Expression,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.UnaryOp,
    ast.Not,
    ast.USub,
    ast.UAdd,
    ast.Compare,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.In,
    ast.NotIn,
    ast.Name,
    ast.Load,
    ast.Constant,
    ast.BinOp,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.Mod,
    ast.Tuple,
    ast.List,
)

# 可以直接写中文别名的常用字段，降低记忆成本
ALIASES: dict[str, str] = {
    "kdj": "kdj_k",
    "量比": "volume_ratio",
    "破新低": "low20_break",
    "破新高": "high20_break",
    "涨跌幅": "chg_20",
}


class ScreenerError(ValueError):
    """表达式非法。"""


def evaluate_expression(expression: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """返回满足条件的行；表达式为空时原样返回。"""
    text = (expression or "").strip()
    if not text:
        return rows

    tree = _parse(text)
    matched: list[dict[str, Any]] = []
    for row in rows:
        scope: dict[str, Any] = {key: row.get(key) for key in FIELDS}
        for alias, target in ALIASES.items():
            scope[alias] = row.get(target)
        try:
            if bool(eval(compile(tree, "<screener>", "eval"), {"__builtins__": {}}, scope)):  # noqa: S307 - 已用 AST 白名单限制
                matched.append(row)
        except (TypeError, ValueError, KeyError) as exc:
            raise ScreenerError(f"字段取值失败：{exc}") from exc
    return matched


def _parse(text: str) -> ast.Expression:
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise ScreenerError(f"表达式语法错误：{exc.msg}") from exc

    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            raise ScreenerError(f"不支持的写法：{type(node).__name__}（只允许比较、布尔与四则运算）")
        if isinstance(node, ast.Name):
            name = node.id
            if name in ALIASES or name in FIELDS:
                continue
            raise ScreenerError(f"未知字段：{name}，可用字段见「字段说明」")
    return tree
