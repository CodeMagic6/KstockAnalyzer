"""信号账本：把每次扫描结果落盘为 JSONL，后续用于 T+N 公开跟踪。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .core.models import Signal

DEFAULT_DIR = "journal"


def append_signals(signals: list[Signal], directory: str | Path = DEFAULT_DIR) -> Path | None:
    """把信号追加写入当日账本，返回文件路径；无信号或全部重复时返回 None。

    同一标的同周期同方向的信号当天只记一次，避免重复点「写入账本」灌进重复记录。
    """
    if not signals:
        return None

    dir_path = Path(directory)
    dir_path.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    path = dir_path / f"signals-{now:%Y%m%d}.jsonl"

    existing: set[tuple] = set()
    if path.exists():
        for record in read_signals(path):
            existing.add(_dedupe_key(record))

    fresh = [s for s in signals if _dedupe_key(s.to_dict()) not in existing]
    if not fresh:
        return None

    with path.open("a", encoding="utf-8") as fh:
        for signal in fresh:
            fh.write(json.dumps(signal.to_dict(), ensure_ascii=False) + "\n")
    return path


def _dedupe_key(record: dict) -> tuple:
    """账本去重键：标的 + 周期 + 方向 + 阶段。"""
    return (
        record.get("symbol"),
        record.get("timeframe"),
        record.get("direction"),
        record.get("phase"),
    )


def read_all_signals(directory: str | Path = DEFAULT_DIR) -> list[dict]:
    """读取目录下所有账本（按日期升序），供 T+N 跟踪汇总历史信号用。"""
    dir_path = Path(directory)
    if not dir_path.exists():
        return []
    records: list[dict] = []
    for path in sorted(dir_path.glob("signals-*.jsonl")):
        records.extend(read_signals(path))
    return records


def read_signals(path: str | Path) -> list[dict]:
    """读取账本（后续做 T+N 统计时使用）。"""
    records: list[dict] = []
    with open(Path(path), "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records
