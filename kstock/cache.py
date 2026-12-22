"""行情本地缓存：把拉到的 OHLCV 落盘成 parquet，重启或换标的池不用重新拉。

内存里只有 90 秒的 TTLCache，进程一重启（改配置、改代码）或者切到别的标的池，
全市场扫描就得重新打一遍行情源；盘上留一份，同一天内重复扫描基本不碰网络。

约定：

- 一个标的 + 一个周期一个文件：``<dir>/<symbol>_<timeframe>.parquet``，文件修改时间即抓取时间；
- 有效期按周期区分（`ttl_minutes`）：分钟级 30~120 分钟、日线 12 小时、周/月/年线 24 小时；
- 缓存里的根数不够本次要的 limit 时视为未命中（要更多历史就去拉）；
- 写文件先写临时文件再原子替换，避免扫描线程和 K 线图同时写同一个标的写坏；
- 读坏了（格式不认、文件被外部改坏）当作未命中，下一次抓取会覆盖它；
- ``bypass()`` 期间不读不写：界面上点「开始扫描」是强制刷新，要拿最新行情。
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pandas as pd

# 根目录：仓库下的 cache/candles（cache/ 已在 .gitignore 里）
DEFAULT_DIR = Path(__file__).resolve().parent.parent / "cache" / "candles"

# 各周期的默认有效期（分钟）：分钟线短、日线半天、更长周期一天
DEFAULT_TTL_MINUTES: dict[str, float] = {
    "15m": 30,
    "30m": 30,
    "1h": 60,
    "4h": 120,
    "1d": 720,
    "1wk": 1440,
    "1mo": 1440,
    "1y": 1440,
}
FALLBACK_TTL_MINUTES = 240.0

_LOCAL = threading.local()


@contextmanager
def bypass():
    """上下文内跳过本地缓存（强制刷新行情时用）。"""
    previous = getattr(_LOCAL, "skip", False)
    _LOCAL.skip = True
    try:
        yield
    finally:
        _LOCAL.skip = previous


def is_bypassed() -> bool:
    return bool(getattr(_LOCAL, "skip", False))


def _safe_name(symbol: str) -> str:
    """把 BTC/USDT、GC=F、^GSPC 这类代码变成安全的文件名。"""
    cleaned = "".join(char if char.isalnum() or char in "-._" else "-" for char in symbol)
    return cleaned.strip("-") or "unknown"


def path_for(symbol: str, timeframe: str, directory: str | Path | None = None) -> Path:
    base = Path(directory) if directory else DEFAULT_DIR
    return base / f"{_safe_name(symbol)}_{_safe_name(timeframe)}.parquet"


def ttl_for(timeframe: str, table: dict[str, Any] | None = None) -> float:
    source = table if isinstance(table, dict) and table else DEFAULT_TTL_MINUTES
    try:
        return float(source.get(timeframe, FALLBACK_TTL_MINUTES))
    except (TypeError, ValueError):
        return FALLBACK_TTL_MINUTES


def load(
    symbol: str,
    timeframe: str,
    limit: int,
    ttl_minutes: float,
    directory: str | Path | None = None,
) -> pd.DataFrame | None:
    """命中且未过期时返回行情（截到 limit 根），否则 None。"""
    path = path_for(symbol, timeframe, directory)
    try:
        fetched_at = path.stat().st_mtime
    except OSError:
        return None
    if ttl_minutes > 0 and fetched_at + ttl_minutes * 60 < time.time():
        return None
    try:
        frame = pd.read_parquet(path)
    except Exception:  # 文件坏了就当没缓存，下次抓取会覆盖
        return None
    if not isinstance(frame.index, pd.DatetimeIndex) or len(frame) < limit:
        return None
    return frame.tail(limit)


def store(
    symbol: str,
    timeframe: str,
    frame: pd.DataFrame,
    directory: str | Path | None = None,
) -> None:
    """原子写入 parquet；写失败不影响主流程（缓存只是加速）。"""
    if frame is None or frame.empty:
        return
    path = path_for(symbol, timeframe, directory)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp.parquet")
        frame.to_parquet(temp)
        os.replace(temp, path)
    except Exception:  # 磁盘满/权限不足/parquet 引擎缺失：静默降级为没有缓存
        return


def file_count(directory: str | Path | None = None) -> int:
    base = Path(directory) if directory else DEFAULT_DIR
    try:
        return sum(1 for _ in base.glob("*.parquet"))
    except OSError:
        return 0
