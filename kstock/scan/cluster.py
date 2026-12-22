"""同板块 / 高相关去重：把「同一笔赌注」的多个信号收成一条。

问题：5 个半导体同时给多单，本质上是一个仓位而不是五个——全部进告警会让人误以为
机会很多，实际是把同一份风险重复下注了五次。

做法（不引入新依赖）：

- 用各标的最近 N 根**日收益**算两两相关系数（只看扫描当时的数据，不用未来）；
- 相关性 ≥ 阈值就连边，连通分量即为一「簇」（允许 A~B、B~C 传递成 A/B/C 一簇）；
- 只在**同方向**之间去重：一只做多一只做空即使高相关，也是两笔不同的赌注；
- 每簇只留**阶段分最高**的一条（同分再看共振分），其余标成重复项，附上簇内
  「成交额最大的（龙头）」与「ATR% 最大的（波动最大）」各一只，方便对照。

局限：不同交易日历（加密 7×24 vs 美股工作日）只能按长度尾部对齐，
跨市场的高相关本来就少，这里不做日历对齐——同市场内部（绝大多数场景）不存在这个问题。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ..core.models import Direction, Signal

MIN_OVERLAP = 20  # 少于 20 根日收益不算相关：几个点也能凑出 0.99，没有意义
TURNOVER_WINDOW = 20  # 「龙头」按近 20 根日均成交额（收盘价 × 成交量）排


@dataclass
class SymbolStats:
    """去重需要的行情侧统计。"""

    returns: list[float] = field(default_factory=list)  # 最近 N 根日收益（按时间正序）
    turnover: float = 0.0  # 近 20 根日均成交额，用作「龙头」的代理


@dataclass
class DedupeResult:
    kept: list[Signal]
    duplicates: list[dict[str, Any]]
    clusters: list[dict[str, Any]]


def correlation(a: list[float], b: list[float]) -> float:
    """两段日收益的相关系数；长度不足或没有波动时给 0（当作不相关）。"""
    n = min(len(a), len(b))
    if n < MIN_OVERLAP:
        return 0.0
    x = np.asarray(a[-n:], dtype=float)
    y = np.asarray(b[-n:], dtype=float)
    if not np.isfinite(x).all() or not np.isfinite(y).all():
        return 0.0
    if x.std() == 0 or y.std() == 0:
        return 0.0
    return float(np.corrcoef(x, y)[0, 1])


def _group(symbols: list[str], returns: dict[str, list[float]], threshold: float) -> list[list[str]]:
    """并查集聚类：相关系数 ≥ 阈值的连成同一簇。"""
    parent = {symbol: symbol for symbol in symbols}

    def find(item: str) -> str:
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    for i, first in enumerate(symbols):
        for second in symbols[i + 1 :]:
            if first not in returns or second not in returns:
                continue
            if correlation(returns[first], returns[second]) < threshold:
                continue
            root_a, root_b = find(first), find(second)
            if root_a != root_b:
                parent[root_a] = root_b

    buckets: dict[str, list[str]] = {}
    for symbol in symbols:
        buckets.setdefault(find(symbol), []).append(symbol)
    return list(buckets.values())


def dedupe_correlated(
    signals: list[Signal],
    stats: dict[str, SymbolStats],
    threshold: float = 0.8,
    window: int = 60,
) -> DedupeResult:
    """同方向、高相关的信号每簇只留阶段分最高的一条。"""
    by_symbol = {signal.symbol: signal for signal in signals}
    returns = {symbol: item.returns for symbol, item in stats.items()}
    keep: set[str] = set()
    duplicates: list[dict[str, Any]] = []
    clusters: list[dict[str, Any]] = []

    for direction in (Direction.LONG.value, Direction.SHORT.value):
        members = [s for s in signals if s.direction == direction]
        if len(members) < 2:
            keep.update(s.symbol for s in members)
            continue
        for group in _group([s.symbol for s in members], returns, threshold):
            if len(group) < 2:
                keep.add(group[0])
                continue
            chosen = max(
                (by_symbol[name] for name in group), key=lambda s: (s.phase_score, s.score)
            )
            leader = max(group, key=lambda name: stats[name].turnover if name in stats else 0.0)
            volatile = max(
                (by_symbol[name] for name in group), key=lambda s: s.atr_pct
            ).symbol
            peers = sorted(name for name in group if name != chosen.symbol)

            chosen.cluster_size = len(group)
            chosen.cluster_leader = leader
            chosen.cluster_volatile = volatile
            chosen.reasons.append(
                f"同簇去重：与 {'、'.join(peers)} 的日收益相关性 ≥ {threshold:g}"
                f"（近 {window} 根），同一笔赌注只留阶段分最高的一条；"
                f"簇内成交额最大 {leader}（龙头）、波动最大 {volatile}"
            )
            keep.add(chosen.symbol)
            for peer in peers:
                duplicates.append(
                    {
                        "symbol": peer,
                        "name": by_symbol[peer].name,
                        "direction": direction,
                        "score": by_symbol[peer].score,
                        "phase_score": by_symbol[peer].phase_score,
                        "dup_of": chosen.symbol,
                    }
                )
            clusters.append(
                {
                    "kept": chosen.symbol,
                    "members": sorted(group),
                    "direction": direction,
                    "leader": leader,
                    "volatile": volatile,
                }
            )

    # 没方向的信号不参与去重，原样保留
    keep.update(s.symbol for s in signals if s.direction not in (Direction.LONG.value, Direction.SHORT.value))
    ordered = [s for s in signals if s.symbol in keep]
    return DedupeResult(kept=ordered, duplicates=duplicates, clusters=clusters)
