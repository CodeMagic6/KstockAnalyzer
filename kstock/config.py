"""配置加载：内置默认值 + 用户 YAML 覆盖。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "default.yaml"

DEFAULTS: dict[str, Any] = {
    "scan": {
        "timeframe": "1d",
        "lookback": 320,
        "ema_fast": 20,
        "ema_slow": 50,
        "ema_trend": 200,
        "rsi_window": 14,
        "atr_window": 14,
        "adx_window": 14,
        "donchian_window": 20,
        "volume_window": 20,
        "high_vol_percentile": 0.85,
        "adx_trend_threshold": 25.0,
        "sl_atr": 1.5,
        "tp_atr": 2.5,
        "min_score": 60.0,
        "request_interval": 0.8,
    },
    "weights": {
        "trend": 25,
        "momentum": 15,
        "breakout": 20,
        "volume": 10,
        "macd": 10,
        "regime": 20,
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """加载配置。不传 path 时先读内置 default.yaml，再叠加 DEFAULTS 兜底。"""
    config = dict(DEFAULTS)
    target = Path(path) if path else DEFAULT_CONFIG_PATH
    if target.exists():
        with open(target, "r", encoding="utf-8") as fh:
            file_config = yaml.safe_load(fh) or {}
        config = _deep_merge(config, file_config)
    if path:
        with open(Path(path), "r", encoding="utf-8") as fh:
            user_config = yaml.safe_load(fh) or {}
        config = _deep_merge(config, user_config)
    return config


def scan_params(config: dict[str, Any]) -> dict[str, Any]:
    """取出扫描参数并补齐类型。"""
    params = dict(DEFAULTS["scan"])
    params.update(config.get("scan") or {})
    int_keys = [
        "lookback",
        "ema_fast",
        "ema_slow",
        "ema_trend",
        "rsi_window",
        "atr_window",
        "adx_window",
        "donchian_window",
        "volume_window",
    ]
    for key in int_keys:
        params[key] = int(params[key])
    for key in (
        "high_vol_percentile",
        "adx_trend_threshold",
        "sl_atr",
        "tp_atr",
        "min_score",
        "request_interval",
    ):
        params[key] = float(params[key])
    return params


def score_weights(config: dict[str, Any]) -> dict[str, float]:
    """取出打权重，并归一化到总和 100。"""
    weights = dict(DEFAULTS["weights"])
    weights.update(config.get("weights") or {})
    weights = {k: float(v) for k, v in weights.items()}
    total = sum(weights.values()) or 1.0
    return {k: v * 100.0 / total for k, v in weights.items()}
