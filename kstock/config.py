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
        "max_workers": 4,  # 并发拉行情的线程数，1 = 串行
        # 波段阶段识别（phase.py）
        "base_window": 60,  # 箱体观察窗口（根）
        "base_range_pct": 0.12,  # 箱体振幅 / 现价 ≤ 该值才算收敛
        "base_atr_mult": 12.0,  # 箱体振幅 ≤ N 倍 ATR（外汇这类低波动必须看 ATR）
        "breakout_recent": 5,  # 最近 N 根内突破才算「刚突破」
        "extended_atr": 6.0,  # 偏离 EMA50 超过 N 倍 ATR 视为延伸
        "extended_rsi": 78.0,  # RSI 极值阈值（多空对称）
    },
    "timeframe_profiles": {
        # 年线样本太少，用更短的窗口，否则 EMA200 永远算不出来
        "1y": {
            "lookback": 1200,
            "ema_fast": 5,
            "ema_slow": 10,
            "ema_trend": 20,
            "donchian_window": 10,
            "volume_window": 10,
        }
    },
    "weights": {
        "trend": 25,
        "momentum": 15,
        "breakout": 20,
        "volume": 10,
        "macd": 10,
        "regime": 20,
    },
    # 告警推送：目前只实现邮件渠道，其余渠道仅保留配置位
    "alerts": {        "enabled": False,
        "min_score": 70.0,
        "dedupe_hours": 12.0,
        "max_per_message": 20,
        "email": {
            "enabled": False,
            "smtp_host": "",
            "smtp_port": 465,
            "use_ssl": True,
            "starttls": True,
            "username": "",
            "password": "",
            "from_addr": "",
            "to_addrs": [],
        },
    },
    # LLM 复核层：只解释与排雷，不参与打分
    "llm": {
        "enabled": False,
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "api_key": "",
        "temperature": 0.2,
        "max_tokens": 700,
        "timeout": 40,
        "proxy": "",
        "cache_minutes": 60,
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


def _normalize_scan_params(params: dict[str, Any]) -> dict[str, Any]:
    """补齐扫描参数类型，配置或周期档案里漏填时也能用。"""
    out = dict(params)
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
        "base_window",
        "breakout_recent",
        "max_workers",
    ]
    for key in int_keys:
        out[key] = int(out[key])
    for key in (
        "high_vol_percentile",
        "adx_trend_threshold",
        "sl_atr",
        "tp_atr",
        "min_score",
        "request_interval",
        "base_range_pct",
        "base_atr_mult",
        "extended_atr",
        "extended_rsi",
    ):
        out[key] = float(out[key])
    return out


def scan_params(config: dict[str, Any]) -> dict[str, Any]:
    """取出扫描参数并补齐类型。"""
    params = dict(DEFAULTS["scan"])
    params.update(config.get("scan") or {})
    return _normalize_scan_params(params)


def timeframe_params(config: dict[str, Any], timeframe: str) -> dict[str, Any]:
    """按周期取扫描参数。

    年线一根柱子覆盖一年，历史样本太少（多数品种只有 20~50 根），
    所以配置里给 1y 单独一组更短的均线窗口，否则连 EMA200 都凑不出来。
    """
    params = scan_params(config)
    profile = (config.get("timeframe_profiles") or {}).get(timeframe) or {}
    if not profile:
        return params
    return _normalize_scan_params({**params, **profile})


def score_weights(config: dict[str, Any]) -> dict[str, float]:
    """取出打权重，并归一化到总和 100。"""
    weights = dict(DEFAULTS["weights"])
    weights.update(config.get("weights") or {})
    weights = {k: float(v) for k, v in weights.items()}
    total = sum(weights.values()) or 1.0
    return {k: v * 100.0 / total for k, v in weights.items()}
