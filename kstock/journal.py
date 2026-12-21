"""信号账本：把每次扫描结果落盘为 JSONL，后续用于 T+N 公开跟踪。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .core.models import Signal

DEFAULT_DIR = "journal"


def append_signals(signals: list[Signal], directory: str | Path = DEFAULT_DIR) -> Path | None:
    """把信号追加写入当日账本，返回文件路径；无信号时返回 None。"""
    if not signals:
        return None

    dir_path = Path(directory)
    dir_path.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    path = dir_path / f"signals-{now:%Y%m%d}.jsonl"

    with path.open("a", encoding="utf-8") as fh:
        for signal in signals:
            fh.write(json.dumps(signal.to_dict(), ensure_ascii=False) + "\n")
    return path


def read_signals(path: str | Path) -> list[dict]:
    """读取账本（后续做 T+N 统计时使用）。"""
    records: list[dict] = []
    with open(Path(path), "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records
