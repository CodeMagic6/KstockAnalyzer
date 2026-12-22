"""统一数据模型。

所有数据适配器（yfinance / CCXT / MT5）都必须把行情规整成同一份 OHLCV 结构，
扫描层只依赖本模块，保证换数据源时上层逻辑零改动。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

import pandas as pd

OHLCV_COLUMNS = ["open", "high", "low", "close", "volume"]


class AssetClass(str, Enum):
    """资产类别。"""

    EQUITY = "equity"
    CRYPTO = "crypto"
    FUTURES = "futures"
    FOREX = "forex"


class Direction(str, Enum):
    """信号方向。"""

    LONG = "long"
    SHORT = "short"
    NONE = "none"


class Regime(str, Enum):
    """行情状态，决定启用哪套策略逻辑。"""

    TREND_UP = "trend_up"
    TREND_DOWN = "trend_down"
    RANGE = "range"
    HIGH_VOL = "high_vol"


class DataUnavailable(RuntimeError):
    """数据源不可用（未安装客户端、网络失败、标的无数据等）。

    kind 记录失败类型，扫描结果的 errors 里会带出来，方便区分「该重试」和「这个标的别要了」：

    - ``rate_limit``：限流（429），退避后重试；
    - ``upstream``：行情源 5xx，退避后重试；
    - ``network``：超时/连不上，退避后重试；
    - ``parse``：返回内容解析不了，别重试；
    - ``not_found``：代码失效/没有数据，别重试；
    - ``unsupported``：该数据源不支持这个周期，别重试。
    """

    def __init__(self, message: str = "", kind: str = "unknown") -> None:
        super().__init__(message)
        self.kind = kind

    @property
    def retryable(self) -> bool:
        return self.kind in ("rate_limit", "upstream", "network")


def normalize_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
    """把任意来源的行情表规整为统一结构。

    - 列名统一为 open/high/low/close/volume（小写）
    - 索引统一为无时区的 DatetimeIndex（UTC），升序且去重
    - 缺失 volume 补 0，丢弃 close 为空的行
    """
    if df is None or len(df) == 0:
        raise DataUnavailable("行情为空")

    out = df.copy()
    out.columns = [str(c).lower() for c in out.columns]

    missing = {"open", "high", "low", "close"} - set(out.columns)
    if missing:
        raise DataUnavailable(f"缺少必要列: {sorted(missing)}")
    if "volume" not in out.columns:
        out["volume"] = 0.0

    out = out[OHLCV_COLUMNS].astype("float64")

    idx = pd.to_datetime(out.index, utc=True)
    out.index = pd.DatetimeIndex(idx).tz_convert("UTC").tz_localize(None)
    out.index.name = "ts"

    out = out[~out.index.duplicated(keep="last")].sort_index()
    out = out.dropna(subset=["close"])
    if len(out) == 0:
        raise DataUnavailable("行情清洗后为空")
    return out


@dataclass(frozen=True)
class Instrument:
    """一个可扫描的标的。source 决定用哪个适配器取数。"""

    symbol: str
    name: str
    asset_class: AssetClass
    source: str  # yfinance | ccxt | mt5
    source_symbol: str  # 数据源侧的真实代码，如 AAPL / BTC/USDT / XAUUSD

    @classmethod
    def from_dict(cls, raw: dict[str, Any], asset_class: AssetClass) -> "Instrument":
        symbol = str(raw["symbol"])
        return cls(
            symbol=symbol,
            name=str(raw.get("name", symbol)),
            asset_class=asset_class,
            source=str(raw.get("source", "yfinance")),
            source_symbol=str(raw.get("source_symbol", symbol)),
        )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["asset_class"] = self.asset_class.value
        return data


@dataclass
class Signal:
    """扫描输出的单条信号。"""

    symbol: str
    name: str
    asset_class: str
    timeframe: str
    direction: str
    score: float
    price: float
    stop_loss: float
    take_profit: float
    risk_reward: float
    regime: str
    adx: float
    atr: float
    atr_pct: float
    rsi: float
    volume_ratio: float
    reasons: list[str] = field(default_factory=list)
    # 波段阶段：base(箱体) / breakout(突破初期) / trend(趋势中段) / extended(趋势末段) /
    # reversal(跌到区间下沿的潜在反转) / none
    phase: str = "none"
    phase_label: str = ""
    phase_score: float = 0.0
    phase_note: str = ""
    reversal_side: str = ""  # 反转方向：bottom=底部止跌，top=顶部滞涨
    # 多周期共振：高一级周期方向（日线看周线，周线由日线重采样）
    mtf_dir: str = "none"  # up / down / none
    mtf_label: str = ""  # 中文名：周线 / 4小时线
    mtf_conflict: float = 0.0  # 1=本单方向与高一级周期相反（逆风）
    # 同板块/高相关去重：同簇（含自己）条数；簇内成交额最大（龙头）与波动最大各一只
    cluster_size: int = 0
    cluster_leader: str = ""
    cluster_volatile: str = ""
    # 摆动结构（提示用，不参与打分）
    higher_low: float = 0.0
    divergence: str = "none"  # 底背离：rsi / macd / none
    failed_breakdown: float = 0.0
    swing_low: float = 0.0
    swing_high: float = 0.0
    # 筛选器可用的补充指标（写入信号，界面/条件筛选共用）
    kdj_k: float = 50.0
    kdj_d: float = 50.0
    kdj_j: float = 50.0
    chg_5: float = 0.0
    chg_20: float = 0.0
    dist_high52: float = 0.0
    dist_low52: float = 0.0
    high20_break: float = 0.0
    low20_break: float = 0.0
    range_pos: float = 0.5  # 近 N 根区间位置：0=贴近前低，1=贴近前高
    bias_fast: float = 0.0  # 现价相对 EMA 快线的乖离（小数，-0.11 = 低于 EMA20 11%）
    bar_bull: float = 0.5  # 最后一根：1=阳线，0=阴线
    body_ratio: float = 0.0  # 最后一根：实体 / 振幅
    lower_wick: float = 0.0  # 最后一根：下影 / 振幅
    upper_wick: float = 0.0  # 最后一根：上影 / 振幅
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )

    @property
    def is_actionable(self) -> bool:
        return self.direction != Direction.NONE.value

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in (
            "score",
            "price",
            "stop_loss",
            "take_profit",
            "risk_reward",
            "adx",
            "atr",
            "atr_pct",
            "rsi",
            "volume_ratio",
            "phase_score",
            "kdj_k",
            "kdj_d",
            "kdj_j",
            "chg_5",
            "chg_20",
            "dist_high52",
            "dist_low52",
            "high20_break",
            "low20_break",
            "range_pos",
            "bias_fast",
            "mtf_conflict",
            "bar_bull",
            "body_ratio",
            "lower_wick",
            "upper_wick",
        ):
            data[key] = round(float(data[key]), 4)
        return data
