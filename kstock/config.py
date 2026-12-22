"""配置加载：内置默认值 + 用户 YAML 覆盖。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "default.yaml"
# 界面「设置」保存的覆盖项：只写这里，不动 default.yaml，方便回滚
USER_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "local.yaml"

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
        "breakout_standalone": True,  # 首次破位也算突破：没有收敛箱体时，首次收破前 N 根极值且放量也判突破初期
        "breakout_volume_ratio": 1.2,  # 独立突破要求的量能倍数（突破根量 / 前 N 根均量），0 = 不看量
        "extended_atr": 6.0,  # 偏离 EMA50 超过 N 倍 ATR 视为延伸
        "extended_rsi": 78.0,  # RSI 极值阈值（多空对称）
        "range_window": 120,  # 区间位置回看窗口（根）：现价在近 N 根高低点之间的位置
        "reversal_range_pos": 0.2,  # 跌到区间下沿该比例内（0.2 = 下 20%）视为潜在反转
        # 扫描结果筛选：潜在反转是否只保留「顺反转方向」的 K 线（底部收阳/顶部收阴）；默认关
        "reversal_bar_confirm": False,
        # 顶部镜像：多头涨到区间上沿是否也判「潜在反转」（强制观望）；默认关（实测多为延续）
        "reversal_both_sides": False,
        "chase_bias_limit": 0.10,  # 追单提示阈值：顺势方向离 EMA 快线超过该比例时在理由里标注（不扣分）
        # 多周期共振：日线方向与高一级周期（周线，由日线重采样得出）相反时的处理
        "mtf_filter": "off",  # off=不比较 / penalty=减分 / block=强制观望
        "mtf_penalty": 0.85,  # penalty 模式下逆风单的共振分系数
        # 同板块/高相关去重：日收益相关性聚簇，每簇只留阶段分最高的一条
        "dedupe_correlated": True,
        "dedupe_corr_threshold": 0.8,  # 相关系数 ≥ 该值算同一簇
        "dedupe_corr_window": 60,  # 用最近多少根日收益算相关性
        # 止盈按结构位：ATR 目标与前低/前高取较近者（避免目标压在前低下方/前高上方）
        "tp_structure": True,
        "tp_structure_min_rr": 1.5,  # 结构位近到盈亏比不足该值就退回 ATR 目标（0 = 不设门槛）
        # 出场规则：盈利达到 trail_trigger_r 倍风险后改用 EMA 快线跟踪止损、不设固定止盈
        # （回测：PF 1.29→1.42、平均 +0.73%→+0.93%、回撤 48.9%→43.4%）
        "trail_mode": "ema",  # ema=跟踪止损 / off=固定止盈止损
        "trail_trigger_r": 1.0,
        # 回测成本（单边，基点，1bp = 0.01%）：手续费 + 滑点合计，按资产类别分档。
        # 只影响净收益统计，不改出场判定；填 0 或不给 = 毛利口径
        "cost_bps": {"equity": 5.0, "futures": 2.0, "forex": 1.5, "crypto": 10.0},
        # 市场开关：不想看期货就关掉——「全部市场」扫描不再拉期货，市场下拉里也不出现期货分组
        "enable_futures": True,
        # 期货品种：只扫勾选的分类（index/metals/energy/grains/softs/livestock/rates/fx/other），
        # 留空 = 全部。只看贵金属和原油就把 softs/grains/livestock 去掉
        "futures_categories": [],
        # 按波段阶段覆盖风控倍数（回测结论：趋势段放宽止损后期望明显变好；
        # 突破初期放宽反而更差，所以保持原倍数不加成）
        "phase_risk": {
            "base": {"sl_atr": 1.5, "tp_atr": 2.5, "score_bonus": 0.0},
            "breakout": {"sl_atr": 1.5, "tp_atr": 2.5, "score_bonus": 0.0},
            "trend": {"sl_atr": 2.0, "tp_atr": 4.0, "score_bonus": 0.0},
            "extended": {"sl_atr": 2.0, "tp_atr": 4.0, "score_bonus": 0.0},
            "reversal": {"sl_atr": 2.0, "tp_atr": 3.0, "score_bonus": 0.0},
        },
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
    "alerts": {        "enabled": False,  # 总开关：关掉则自动推送、手动推送、测试全部不发
        # 扫描完是否自动推；关掉之后仍可在「告警」弹窗里手动推送与发测试
        "auto_push": True,
        "min_score": 70.0,
        "dedupe_hours": 12.0,
        "max_per_message": 20,
        # 只推这些阶段：base/breakout/trend/extended/reversal；空列表 = 全部
        "phases": [],
        # 邮件是否附带静态信号快照（自包含 HTML，双击用浏览器打开）
        "attach_snapshot": True,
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
    # 行情本地缓存（parquet 落盘）：重启或换标的池不用重新拉，全市场扫描很吃网络
    "cache": {
        "enabled": True,
        "dir": "",  # 空 = 仓库下的 cache/candles
        "ttl_minutes": {  # 各周期有效期（分钟），文件修改时间即抓取时间
            "15m": 30,
            "30m": 30,
            "1h": 60,
            "4h": 120,
            "1d": 720,
            "1wk": 1440,
            "1mo": 1440,
            "1y": 1440,
        },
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
    """加载配置。不传 path 时先读内置 default.yaml，再叠加界面保存的 local.yaml。

    local.yaml 是界面「设置」写出来的覆盖项，优先级高于 default.yaml，
    这样升级默认配置不会覆盖用户填过的 SMTP、密钥与阈值。
    """
    config = dict(DEFAULTS)
    target = Path(path) if path else DEFAULT_CONFIG_PATH
    if target.exists():
        with open(target, "r", encoding="utf-8") as fh:
            file_config = yaml.safe_load(fh) or {}
        config = _deep_merge(config, file_config)
    if path is None and USER_CONFIG_PATH.exists():
        with open(USER_CONFIG_PATH, "r", encoding="utf-8") as fh:
            user_local = yaml.safe_load(fh) or {}
        config = _deep_merge(config, user_local)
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
        "range_window",
        "max_workers",
        "dedupe_corr_window",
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
        "breakout_volume_ratio",
        "extended_atr",
        "extended_rsi",
        "reversal_range_pos",
        "chase_bias_limit",
        "mtf_penalty",
        "dedupe_corr_threshold",
        "tp_structure_min_rr",
        "trail_trigger_r",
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


# ---------------------------------------------------------------- 界面设置
# 只允许界面改这些字段，其余留在 YAML 里只读，避免把配置写坏
SETTINGS_SPEC: dict[str, dict[str, Any]] = {
    "scan": {
        "timeframe": str,
        "lookback": int,
        "min_score": float,
        "max_workers": int,
        "request_interval": float,
        "sl_atr": float,
        "tp_atr": float,
        "base_window": int,
        "base_range_pct": float,
        "base_atr_mult": float,
        "breakout_recent": int,
        "breakout_standalone": bool,
        "breakout_volume_ratio": float,
        "extended_atr": float,
        "extended_rsi": float,
        "range_window": int,
        "reversal_range_pos": float,
        "reversal_bar_confirm": bool,
        "reversal_both_sides": bool,
        "chase_bias_limit": float,
        "mtf_filter": str,
        "mtf_penalty": float,
        "dedupe_correlated": bool,
        "dedupe_corr_threshold": float,
        "dedupe_corr_window": int,
        "tp_structure": bool,
        "tp_structure_min_rr": float,
        "trail_mode": str,
        "trail_trigger_r": float,
        "enable_futures": bool,
        "futures_categories": list,
    },
    "alerts": {
        "enabled": bool,
        "auto_push": bool,
        "min_score": float,
        "dedupe_hours": float,
        "max_per_message": int,
        "phases": list,
        "attach_snapshot": bool,
    },
    "llm": {
        "enabled": bool,
        "base_url": str,
        "model": str,
        "temperature": float,
        "max_tokens": int,
        "proxy": str,
    },
    "cache": {
        "enabled": bool,
    },
}

EMAIL_SPEC: dict[str, Any] = {
    "enabled": bool,
    "smtp_host": str,
    "smtp_port": int,
    "use_ssl": bool,
    "starttls": bool,
    "username": str,
    "from_addr": str,
    "to_addrs": list,
}

# 按阶段风控：每个阶段三个数（止损/止盈 ATR 倍数 + 分数加成）
PHASE_RISK_SPEC: dict[str, dict[str, Any]] = {
    phase: {"sl_atr": float, "tp_atr": float, "score_bonus": float}
    for phase in ("base", "breakout", "trend", "extended", "reversal")
}

UNIVERSE_MARKETS: tuple[str, ...] = ("us", "futures", "forex", "crypto")
# 标的池默认数据源：加密走 ccxt，其余走 yfinance
DEFAULT_SOURCES: dict[str, str] = {
    "us": "yfinance",
    "futures": "yfinance",
    "forex": "yfinance",
    "crypto": "ccxt",
}
# 密钥类字段：界面留空表示「不修改」，不会被空字符串冲掉


def _coerce(value: Any, kind: Any, label: str) -> Any:
    """把界面传来的字符串转成配置需要的类型。"""
    if kind is bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        raise ValueError(f"{label} 需要一个开关值")
    if kind is int:
        try:
            return int(float(value))
        except (TypeError, ValueError):
            raise ValueError(f"{label} 需要一个整数") from None
    if kind is float:
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{label} 需要一个数字") from None
    if kind is list:
        if isinstance(value, str):
            return [part.strip() for part in value.replace(";", ",").split(",") if part.strip()]
        if isinstance(value, (list, tuple)):
            return [str(part).strip() for part in value if str(part).strip()]
        raise ValueError(f"{label} 需要一个列表")
    return str(value).strip()


def _parse_universe_lines(lines: Any) -> list[dict[str, str]]:
    """把「代码 名称」这类行解析成标的行；名称可以省略。"""
    rows: list[dict[str, str]] = []
    for raw in lines or []:
        text = str(raw).strip()
        if not text or text.startswith("#"):
            continue
        parts = text.split(None, 1)
        symbol = parts[0].strip()
        name = parts[1].strip() if len(parts) > 1 else symbol
        if symbol:
            rows.append({"symbol": symbol, "name": name or symbol})
    return rows


def _section_view(config: dict[str, Any], section: str, spec: dict[str, Any]) -> dict[str, Any]:
    current = config.get(section) or {}
    default = DEFAULTS[section]
    return {key: current.get(key, default.get(key)) for key in spec}


def settings_view(config: dict[str, Any]) -> dict[str, Any]:
    """界面「设置」需要的当前值；密钥只告诉有没有填，不返回明文。"""
    email = dict((config.get("alerts") or {}).get("email") or {})
    email_view = {key: email.get(key, DEFAULTS["alerts"]["email"].get(key)) for key in EMAIL_SPEC}
    email_view["password"] = ""
    email_view["has_password"] = bool(email.get("password"))

    defaults_risk = DEFAULTS["scan"]["phase_risk"]
    configured_risk = (config.get("scan") or {}).get("phase_risk") or {}
    phase_risk_view: dict[str, dict[str, float]] = {}
    for phase, spec in PHASE_RISK_SPEC.items():
        current = configured_risk.get(phase) or {}
        phase_risk_view[phase] = {
            key: float(current.get(key, defaults_risk[phase][key])) for key in spec
        }

    llm = dict(config.get("llm") or {})
    llm_view = _section_view(config, "llm", SETTINGS_SPEC["llm"])
    llm_view["api_key"] = ""
    llm_view["has_api_key"] = bool(llm.get("api_key"))

    configured = config.get("universe") or {}
    universe: dict[str, list[str]] = {}
    for market in UNIVERSE_MARKETS:
        lines: list[str] = []
        for item in configured.get(market) or []:
            symbol = str(item.get("symbol") or "").strip()
            if not symbol:
                continue
            name = str(item.get("name") or "").strip()
            lines.append(f"{symbol} {name}".strip() if name and name != symbol else symbol)
        universe[market] = lines

    return {
        "scan": _section_view(config, "scan", SETTINGS_SPEC["scan"]),
        "phase_risk": phase_risk_view,
        "alerts": {**_section_view(config, "alerts", SETTINGS_SPEC["alerts"]), "email": email_view},
        "llm": llm_view,
        "cache": _section_view(config, "cache", SETTINGS_SPEC["cache"]),
        "universe": universe,
        "config_path": str(USER_CONFIG_PATH),
        "saved_at": _saved_at(),
        "restart_required": False,
    }


def _saved_at() -> str:
    """local.yaml 最后修改时间，用来确认设置到底有没有落盘。"""
    try:
        stamp = USER_CONFIG_PATH.stat().st_mtime
    except OSError:
        return ""
    from datetime import datetime

    return datetime.fromtimestamp(stamp).astimezone().isoformat(timespec="seconds")


def save_settings(payload: dict[str, Any]) -> Path:
    """把界面设置合并写进 config/local.yaml（只收白名单字段）。"""
    clean: dict[str, Any] = {}
    for section, spec in SETTINGS_SPEC.items():
        values = payload.get(section) or {}
        if not isinstance(values, dict):
            raise ValueError(f"{section} 需要是一个对象")
        out: dict[str, Any] = {}
        for key, kind in spec.items():
            if key not in values:
                continue
            value = values[key]
            if value is None:
                continue
            # 数字/开关/列表收到空字符串时视为「没填」，字符串则允许清空
            if isinstance(value, str) and not value.strip() and kind in (int, float, bool, list):
                continue
            out[key] = _coerce(value, kind, key)
        if out:
            clean[section] = out

    alerts = payload.get("alerts") or {}
    email_values = alerts.get("email") if isinstance(alerts, dict) else None
    if isinstance(email_values, dict):
        email_out: dict[str, Any] = {}
        for key, kind in EMAIL_SPEC.items():
            if key not in email_values:
                continue
            value = email_values[key]
            if value is None:
                continue
            if isinstance(value, str) and not value.strip() and kind in (int, float, bool, list):
                continue
            email_out[key] = _coerce(value, kind, f"email.{key}")
        if email_out:
            clean.setdefault("alerts", {})["email"] = email_out

    # 按阶段风控（嵌套 dict，单独合并，允许只改其中一个阶段）
    phase_values = payload.get("phase_risk")
    if isinstance(phase_values, dict):
        phase_out: dict[str, Any] = {}
        for phase, spec in PHASE_RISK_SPEC.items():
            values = phase_values.get(phase)
            if not isinstance(values, dict):
                continue
            entry: dict[str, Any] = {}
            for key, kind in spec.items():
                if key not in values or values[key] is None:
                    continue
                if isinstance(values[key], str) and not values[key].strip():
                    continue
                entry[key] = _coerce(values[key], kind, f"phase_risk.{phase}.{key}")
            if entry:
                phase_out[phase] = entry
        if phase_out:
            clean.setdefault("scan", {})["phase_risk"] = phase_out

    # 密钥单独处理：留空 = 保持原值
    llm_values = payload.get("llm") or {}
    api_key = llm_values.get("api_key") if isinstance(llm_values, dict) else None
    if isinstance(api_key, str) and api_key.strip():
        clean.setdefault("llm", {})["api_key"] = api_key.strip()
    password = email_values.get("password") if isinstance(email_values, dict) else None
    if isinstance(password, str) and password.strip():
        clean.setdefault("alerts", {}).setdefault("email", {})["password"] = password.strip()

    universe = payload.get("universe")
    if isinstance(universe, dict) and universe:
        existing = (load_config().get("universe") or {})
        universe_out: dict[str, Any] = {}
        for market, lines in universe.items():
            if market not in UNIVERSE_MARKETS:
                raise ValueError(f"未知市场分组: {market}")
            sources = {
                str(item.get("symbol")): str(item.get("source") or DEFAULT_SOURCES.get(market, "yfinance"))
                for item in existing.get(market) or []
                if item.get("symbol")
            }
            universe_out[market] = [
                {
                    "symbol": row["symbol"],
                    "name": row["name"],
                    "source": sources.get(row["symbol"], DEFAULT_SOURCES.get(market, "yfinance")),
                }
                for row in _parse_universe_lines(lines)
            ]
        clean["universe"] = universe_out

    if not clean:
        raise ValueError("没有要保存的设置")

    existing_local: dict[str, Any] = {}
    if USER_CONFIG_PATH.exists():
        with open(USER_CONFIG_PATH, "r", encoding="utf-8") as fh:
            existing_local = yaml.safe_load(fh) or {}
        # 每次保存前留一份上一版，误覆盖/误清空时可以直接回滚
        backup = USER_CONFIG_PATH.with_suffix(".yaml.bak")
        try:
            backup.write_bytes(USER_CONFIG_PATH.read_bytes())
        except OSError:
            pass
    merged = _deep_merge(existing_local, clean)
    USER_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(USER_CONFIG_PATH, "w", encoding="utf-8") as fh:
        yaml.safe_dump(merged, fh, allow_unicode=True, sort_keys=False)
    return USER_CONFIG_PATH
