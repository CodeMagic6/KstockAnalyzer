r"""跨市场全历史策略验证：取数 → 质量闸门 → 逐根回放 → 统计 → 报告。

用法（仓库根目录下）：
    .\.venv\Scripts\python.exe scripts\validate_markets.py fetch              # 随机抽样（美股/加密各 100、外汇/期货全量）
    .\.venv\Scripts\python.exe scripts\validate_markets.py replay
    .\.venv\Scripts\python.exe scripts\validate_markets.py report
    # 追加「核心池」对比（default.yaml 里那 82 个标的）
    .\.venv\Scripts\python.exe scripts\validate_markets.py fetch --pool config
    .\.venv\Scripts\python.exe scripts\validate_markets.py replay --pool config
    .\.venv\Scripts\python.exe scripts\validate_markets.py report

口径（与仓库默认配置一致，验证时不调参）：
- 日线、全历史（period1/period2，不是 range —— range=max 会被 Yahoo 降级成月线）；
- 参数取 default.yaml + local.yaml 的 scan 段（用户实盘在看的同一套）；
- 成本按资产类别分档（美股 5bp / 期货 2bp / 外汇 1.5bp / 加密 10bp，单边）；
- 质量闸门：历史不足、零成交、仙股、单根异常跳空、整段无波动全部剔除。
中间结果落在 cache/validation/，行情快照落在 cache/full/，报告落在 reports/。
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
import urllib.request
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from kstock.adapters import yahoo
from kstock.backtest import replay_symbol
from kstock.config import load_config, score_weights, timeframe_params
from kstock.core.models import AssetClass, DataUnavailable, Instrument, normalize_ohlcv
from kstock.core.universe_source import (
    _CURRENCY_CN,
    _parse_delimited,
    _is_clean_symbol,
    OTHER_LISTED_URL,
    NASDAQ_LISTED_URL,
)

REPO = Path(__file__).resolve().parents[1]
CACHE_DIR = REPO / "cache" / "full"
STATE_DIR = REPO / "cache" / "validation"
REPORT_DIR = REPO / "reports"
SEED = 20261222
NEED_PER_MARKET = 100
MIN_BARS = 800  # 约 3 年日线：够 EMA200 预热，也有足够交易样本
FETCH_WORKERS = 4
CACHE_MAX_AGE = 7 * 86400

# Yahoo 上的期货连续合约代码（含贵金属/能源/农产品/利率/外汇期货），闸门会剔除失效的
FUTURES_CODES = [
    "ES", "NQ", "YM", "RTY", "MES", "MNQ", "MYM", "M2K",
    "GC", "SI", "PL", "PA", "HG", "MGC", "SIL",
    "CL", "BZ", "NG", "RB", "HO", "MCL",
    "ZC", "ZS", "ZW", "ZM", "ZL", "ZO", "KE", "SB", "KC", "CC", "CT", "OJ",
    "LE", "HE", "GF", "DC", "DY", "LB",
    "ZB", "ZF", "ZT", "ZN", "TN", "VX", "DX",
    "6E", "6B", "6J", "6A", "6C", "6S", "6N", "6M", "6L",
    "BTC", "ETH", "NIY",
]

# 质量闸门阈值（按资产类别的合理波动区间，目的只剔除坏数据，不筛行情风格）
JUMP_LIMIT = {"equity": 0.50, "crypto": 0.70, "forex": 0.20, "futures": 0.35}
MIN_PRICE = {"equity": 1.0, "crypto": 1e-4, "forex": 0.0, "futures": 0.0}


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


# ---------------------------------------------------------------- 取数 + 闸门


def _safe(symbol: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-._" else "-" for ch in symbol).strip("-")


def _cache_path(symbol: str) -> Path:
    return CACHE_DIR / f"{_safe(symbol)}.parquet"


def fetch_full(symbol: str) -> tuple[pd.DataFrame, str]:
    """全历史日线；盘上有 7 天内的 parquet 就直接复用（返回 origin 便于统计）。"""
    path = _cache_path(symbol)
    if path.exists() and time.time() - path.stat().st_mtime < CACHE_MAX_AGE:
        try:
            frame = pd.read_parquet(path)
            if len(frame):
                return frame, "cache"
        except Exception:
            pass
    frame = yahoo.fetch_chart(symbol, "1d", full=True)
    frame = normalize_ohlcv(frame)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp.parquet")
    frame.to_parquet(temp)
    temp.replace(path)
    return frame, "network"


def quality_check(frame: pd.DataFrame, asset: str) -> str:
    """通过返回空串，否则返回拒绝原因。"""
    if frame is None or frame.empty:
        return "无行情"
    if len(frame) < MIN_BARS:
        return f"历史不足({len(frame)}根)"
    required = ["open", "high", "low", "close"]
    if frame[required].isna().any().any():
        return "OHLC 含空值"
    close = frame["close"].astype(float)
    if (close <= 0).any():
        return "价格非正"
    if close.iloc[-1] < MIN_PRICE[asset]:
        return f"现价过低({close.iloc[-1]:.4g})"
    returns = close.pct_change().dropna()
    if len(returns) < 100:
        return "有效收益样本过少"
    if float(returns.std()) < 1e-6:
        return "整段无波动"
    jump = float(returns.abs().max())
    if jump > JUMP_LIMIT[asset]:
        return f"单根异常跳空({jump*100:.0f}%)"
    if asset in ("equity", "crypto"):
        volume = frame["volume"].astype(float)
        if float(volume.median()) <= 0:
            return "零成交"
    return ""


def build_candidates(pool_name: str = "sample") -> dict[str, list[dict[str, str]]]:
    """候选池：sample=随机抽样（美股/加密随机、外汇/期货全量），config=仓库默认标的池。"""
    if pool_name == "config":
        return _config_pools()
    rng = random.Random(SEED)
    pools: dict[str, list[dict[str, str]]] = {}

    us_rows = _us_rows()
    us = [
        {"symbol": row["symbol"], "yahoo": row["symbol"], "name": row.get("name") or row["symbol"]}
        for row in us_rows
    ]
    rng.shuffle(us)
    pools["us"] = us

    crypto = [
        {"symbol": f"{base}-USD", "yahoo": f"{base}-USD", "name": base}
        for base in _crypto_bases()
    ]
    rng.shuffle(crypto)
    pools["crypto"] = crypto

    codes = list(_CURRENCY_CN)
    forex = []
    for base in codes:
        for quote in codes:
            if base == quote:
                continue
            forex.append(
                {
                    "symbol": f"{base}{quote}=X",
                    "yahoo": f"{base}{quote}=X",
                    "name": f"{_CURRENCY_CN[base]}/{_CURRENCY_CN[quote]}",
                }
            )
    pools["forex"] = forex

    pools["futures"] = [
        {"symbol": f"{code}=F", "yahoo": f"{code}=F", "name": f"{code} 期货"}
        for code in FUTURES_CODES
    ]
    return pools


def _config_pools() -> dict[str, list[dict[str, str]]]:
    """仓库默认标的池（四个市场），用来对比「核心池」与「随机抽样」。"""
    universe = load_config().get("universe") or {}
    mapping = {"us": "us", "crypto": "crypto", "forex": "forex", "futures": "futures"}
    pools: dict[str, list[dict[str, str]]] = {}
    for market in mapping:
        rows = []
        for item in universe.get(market) or []:
            symbol = str(item.get("symbol") or "").strip()
            if not symbol:
                continue
            rows.append(
                {"symbol": symbol, "yahoo": _yahoo_symbol(market, symbol), "name": str(item.get("name") or symbol)}
            )
        pools[market] = rows
    return pools


def _yahoo_symbol(market: str, symbol: str) -> str:
    """加密的 ccxt 代码转 Yahoo 代码：BTC/USDT -> BTC-USD（其余市场原样）。"""
    if market != "crypto":
        return symbol
    for quote in ("/USDT", "/USDC", "/BUSD", "/FDUSD"):
        if symbol.upper().endswith(quote):
            return symbol[: -len(quote)] + "-USD"
    return symbol.replace("/", "-")


def _us_rows() -> list[dict[str, str]]:
    """纳斯达克官方清单（nasdaqlisted + otherlisted），带一天缓存。"""
    cache = STATE_DIR / "us_listing.json"
    if cache.exists() and time.time() - cache.stat().st_mtime < 86400:
        return json.loads(cache.read_text(encoding="utf-8"))["rows"]
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

    def get(url: str) -> str:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read().decode("utf-8", errors="replace")

    names: dict[str, str] = {}
    for url in (NASDAQ_LISTED_URL, OTHER_LISTED_URL):
        for row in _parse_delimited(get(url)):
            if (row.get("Test Issue") or "N").upper() == "Y":
                continue
            symbol = (row.get("Symbol") or row.get("ACT Symbol") or "").strip().upper()
            if not _is_clean_symbol(symbol):
                continue
            name = (row.get("Security Name") or symbol).split(" - ")[0].strip() or symbol
            names.setdefault(symbol, name)
    rows = [{"symbol": key, "name": value} for key, value in sorted(names.items())]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"fetched_at": time.time(), "rows": rows}, ensure_ascii=False), encoding="utf-8")
    return rows


def _crypto_bases() -> list[str]:
    """币安 USDT 现货对（剔除杠杆代币），转成 Yahoo 的 XXX-USD 代码。"""
    cache = STATE_DIR / "crypto_listing.json"
    if cache.exists() and time.time() - cache.stat().st_mtime < 86400:
        return json.loads(cache.read_text(encoding="utf-8"))["rows"]
    import ccxt

    exchange = ccxt.binance({"enableRateLimit": True, "timeout": 15000})
    markets = exchange.load_markets()
    skip_suffix = ("UP", "DOWN", "BULL", "BEAR", "3L", "3S", "5L", "5S")
    bases: list[str] = []
    for market in markets.values():
        if not (market.get("spot") and market.get("active")):
            continue
        if market.get("quote") != "USDT":
            continue
        base = str(market.get("base") or "").upper()
        if not base or base.endswith(skip_suffix):
            continue
        bases.append(base)
    bases = sorted(set(bases))
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"fetched_at": time.time(), "rows": bases}), encoding="utf-8")
    return bases


def stage_fetch(pool_name: str = "sample") -> None:
    """取数 + 闸门：美股/加密凑满 100 个通过的标的，外汇/期货跑全部可用代码。"""
    pools = build_candidates(pool_name)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    kept: dict[str, list[dict[str, Any]]] = {}
    rejected: list[dict[str, str]] = []
    assets = {"us": "equity", "crypto": "crypto", "forex": "forex", "futures": "futures"}

    for market, candidates in pools.items():
        asset = assets[market]
        want = NEED_PER_MARKET if market in ("us", "crypto") else len(candidates)
        ok: list[dict[str, Any]] = []
        cursor = 0
        log(f"{market}: 候选 {len(candidates)} 个，目标 {want}")
        while len(ok) < want and cursor < len(candidates):
            chunk = candidates[cursor : cursor + 20]
            cursor += len(chunk)
            with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
                frames = list(pool.map(lambda row: _try_fetch(row["yahoo"]), chunk))
            for row, (frame, error) in zip(chunk, frames):
                if error:
                    rejected.append({"market": market, "symbol": row["yahoo"], "reason": error})
                    continue
                reason = quality_check(frame, asset)
                if reason:
                    rejected.append({"market": market, "symbol": row["yahoo"], "reason": reason})
                    continue
                ok.append(
                    {
                        "market": market,
                        "symbol": row["symbol"],
                        "yahoo": row["yahoo"],
                        "name": row["name"],
                        "asset": asset,
                        "bars": int(len(frame)),
                        "first": frame.index[0].strftime("%Y-%m-%d"),
                        "last": frame.index[-1].strftime("%Y-%m-%d"),
                        "path": str(_cache_path(row["yahoo"])),
                    }
                )
            log(f"  {market}: 已通过 {len(ok)}/{want}（候选用掉 {cursor}，拒 {len(rejected)}）")

        kept[market] = ok[:want] if market in ("us", "crypto") else ok
        log(f"{market}: 通过 {len(kept[market])}，示例 {[item['symbol'] for item in kept[market][:5]]}")

    payload = {
        "seed": SEED,
        "pool": pool_name,
        "fetched_at": time.time(),
        "min_bars": MIN_BARS,
        "pools": kept,
        "rejected": rejected,
    }
    (STATE_DIR / f"pool_{pool_name}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    log(f"候选池已落盘：{sum(len(v) for v in kept.values())} 个标的，拒绝 {len(rejected)} 个")


def _try_fetch(symbol: str) -> tuple[pd.DataFrame | None, str]:
    try:
        frame, _ = fetch_full(symbol)
    except DataUnavailable as exc:
        return None, str(exc)
    except Exception as exc:  # 单标的异常不打断整池
        return None, f"未预期错误: {exc}"
    return frame, ""


# ---------------------------------------------------------------- 回放


_PARAMS: dict[str, Any] | None = None
_WEIGHTS: dict[str, float] | None = None


def _runtime() -> tuple[dict[str, Any], dict[str, float]]:
    global _PARAMS, _WEIGHTS
    if _PARAMS is None:
        config = load_config()
        _PARAMS = timeframe_params(config, "1d")
        _WEIGHTS = score_weights(config)
    return _PARAMS, _WEIGHTS


def _replay_one(item: dict[str, Any]) -> dict[str, Any]:
    params, weights = _runtime()
    try:
        frame = pd.read_parquet(item["path"])
        instrument = Instrument(
            item["symbol"], item["name"], AssetClass(item["asset"]), "yfinance", item["yahoo"]
        )
        trades = replay_symbol(
            instrument, frame, dict(params), weights, "1d", max_hold=20, step=1, max_bars=0
        )
        return {
            "market": item["market"],
            "symbol": item["symbol"],
            "asset": item["asset"],
            "bars": item["bars"],
            "first": item["first"],
            "last": item["last"],
            "trades": [trade.to_dict() for trade in trades],
            "buy_hold": _buy_hold(frame, params),
            "error": "",
        }
    except DataUnavailable as exc:
        return {"market": item["market"], "symbol": item["symbol"], "error": str(exc)}
    except Exception as exc:
        return {"market": item["market"], "symbol": item["symbol"], "error": f"未预期错误: {exc}"}


def _buy_hold(frame: pd.DataFrame, params: dict[str, Any]) -> float:
    """买入持有（预热期之后的第一根开盘 → 最后一根收盘）的累计收益，作为市场基准。"""
    start = int(params.get("ema_trend", 200))
    if len(frame) <= start + 5:
        return 0.0
    entry = float(frame["open"].iloc[start])
    last = float(frame["close"].iloc[-1])
    if entry <= 0:
        return 0.0
    return (last - entry) / entry * 100.0


def stage_replay(pool_name: str = "sample") -> None:
    pool = json.loads((STATE_DIR / f"pool_{pool_name}.json").read_text(encoding="utf-8"))
    items = []
    for market, rows in pool["pools"].items():
        cap = NEED_PER_MARKET if market in ("us", "crypto") else len(rows)
        items.extend(rows[:cap])
    log(f"开始回放 {len(items)} 个标的（多进程）")
    results: list[dict[str, Any]] = []
    started = time.time()
    with ProcessPoolExecutor(max_workers=6) as executor:
        for index, result in enumerate(executor.map(_replay_one, items), start=1):
            results.append(result)
            if index % 20 == 0 or index == len(items):
                elapsed = time.time() - started
                log(f"  进度 {index}/{len(items)}，已用 {elapsed/60:.1f} 分钟")
    payload = {
        "pool": pool_name,
        "params": _runtime()[0],
        "weights": _runtime()[1],
        "cost_bps": _runtime()[0].get("cost_bps"),
        "results": results,
    }
    (STATE_DIR / f"trades_{pool_name}.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    failed = [row for row in results if row.get("error")]
    log(f"回放完成：{len(results)} 个标的，失败 {len(failed)} 个，用时 {(time.time()-started)/60:.1f} 分钟")


# ---------------------------------------------------------------- 统计


def _closed(trades: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [trade for trade in trades if trade["exit_reason"] != "open"]


def _net(trade: dict[str, Any]) -> float:
    return float(trade["return_pct"]) - float(trade.get("cost_pct", 0.0))


def _max_drawdown(trades: list[dict[str, Any]]) -> float:
    equity, peak, worst = 1.0, 1.0, 0.0
    for trade in sorted(trades, key=lambda row: (row["exit_at"] or row["entry_at"])):
        equity += _net(trade) / 100.0
        peak = max(peak, equity)
        worst = max(worst, (peak - equity) / peak * 100.0)
    return worst


def _bootstrap_ci(values: list[float], rounds: int = 2000) -> tuple[float, float]:
    if len(values) < 30:
        return (float("nan"), float("nan"))
    rng = np.random.default_rng(SEED)
    data = np.asarray(values, dtype=float)
    means = [float(np.mean(rng.choice(data, size=len(data), replace=True))) for _ in range(rounds)]
    return (float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5)))


def _block(trades: list[dict[str, Any]]) -> dict[str, Any]:
    closed = _closed(trades)
    if not closed:
        return {
            "trades": len(trades), "closed": 0, "win_rate": None, "avg_gross": None,
            "avg_net": None, "median_net": None, "profit_factor_net": None,
            "max_drawdown_net": None, "total_net": None, "avg_bars": None, "ci": (None, None),
            "long_ratio": None,
        }
    nets = [_net(trade) for trade in closed]
    wins = [trade for trade in closed if trade["exit_reason"] == "tp" or (trade["exit_reason"] == "trail" and trade["return_pct"] > 0)]
    losses = [trade for trade in closed if trade["exit_reason"] == "sl" or (trade["exit_reason"] == "trail" and trade["return_pct"] <= 0)]
    gross_win = sum(value for value in nets if value > 0)
    gross_loss = abs(sum(value for value in nets if value < 0))
    low, high = _bootstrap_ci(nets)
    return {
        "trades": len(trades),
        "closed": len(closed),
        "win_rate": round(len(wins) / max(1, len(wins) + len(losses)) * 100.0, 2),
        "avg_gross": round(float(np.mean([t["return_pct"] for t in closed])), 2),
        "avg_net": round(float(np.mean(nets)), 2),
        "median_net": round(float(np.median(nets)), 2),
        "profit_factor_net": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "max_drawdown_net": round(_max_drawdown(closed), 2),
        "total_net": round(float(np.sum(nets)), 1),
        "avg_bars": round(float(np.mean([t["bars_held"] for t in closed])), 1),
        "ci": (round(low, 2), round(high, 2)),
        "long_ratio": round(sum(1 for t in closed if t["direction"] == "long") / len(closed) * 100.0, 1),
    }


def _load_trades(name: str) -> dict[str, Any] | None:
    path = STATE_DIR / f"trades_{name}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _market_blocks(results: list[dict[str, Any]], markets: list[str], label: dict[str, str]) -> dict[str, Any]:
    blocks: dict[str, Any] = {}
    for market in markets:
        selected = [row for row in results if row["market"] == market]
        trades = [trade for row in selected for trade in row["trades"]]
        block = _block(trades)
        block["symbols"] = len(selected)
        block["symbols_with_trades"] = sum(1 for row in selected if row["trades"])
        block["bars_total"] = sum(row["bars"] for row in selected)
        block["first"] = min((row["first"] for row in selected), default="—")
        block["buy_hold_median"] = (
            round(float(np.median([row.get("buy_hold", 0.0) for row in selected])), 1) if selected else None
        )
        block["label"] = label[market]
        blocks[market] = block
    return blocks


def stage_report() -> None:
    payload = json.loads((STATE_DIR / "trades_sample.json").read_text(encoding="utf-8"))
    baseline = _load_trades("config")
    results = payload["results"]
    ok = [row for row in results if not row.get("error")]
    failed = [row for row in results if row.get("error")]
    all_trades = [trade for row in ok for trade in row["trades"]]
    for trade in all_trades:
        trade["market"] = trade["asset_class"]
        trade["year"] = trade["entry_at"][:4]

    markets = ["us", "crypto", "forex", "futures"]
    label = {"us": "美股", "crypto": "加密", "forex": "外汇", "futures": "期货"}

    by_market = {}
    for market in markets:
        selected = [row for row in ok if row["market"] == market]
        trades = [trade for row in selected for trade in row["trades"]]
        block = _block(trades)
        block["symbols"] = len(selected)
        block["symbols_with_trades"] = sum(1 for row in selected if row["trades"])
        block["bars_total"] = sum(row["bars"] for row in selected)
        block["first"] = min((row["first"] for row in selected), default="—")
        block["buy_hold_median"] = round(
            float(np.median([row.get("buy_hold", 0.0) for row in selected])), 1
        ) if selected else None
        block["label"] = label[market]
        by_market[market] = block

    overall = _block(all_trades)
    overall["symbols"] = len(ok)

    base_blocks: dict[str, Any] = {}
    if baseline is not None:
        base_ok = [row for row in baseline["results"] if not row.get("error")]
        base_blocks = _market_blocks(base_ok, markets, label)

    by_year = {}
    for year in sorted({trade["year"] for trade in all_trades}):
        by_year[year] = _block([trade for trade in all_trades if trade["year"] == year])

    by_direction = {}
    for direction in ("long", "short"):
        by_direction[direction] = _block([t for t in all_trades if t["direction"] == direction])

    by_phase = {}
    for phase in sorted({t["phase_label"] for t in all_trades}):
        by_phase[phase] = _block([t for t in all_trades if t["phase_label"] == phase])

    # 单标的层面：净期望最高/最低，避免只看合并后的平均
    per_symbol = []
    for row in ok:
        block = _block(row["trades"])
        if block["closed"]:
            per_symbol.append(
                {
                    "market": row["market"],
                    "symbol": row["symbol"],
                    "bars": row["bars"],
                    "closed": block["closed"],
                    "win_rate": block["win_rate"],
                    "avg_net": block["avg_net"],
                    "total_net": block["total_net"],
                    "buy_hold": round(row.get("buy_hold", 0.0), 1),
                }
            )

    summary = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M"),
        "seed": SEED,
        "min_bars": MIN_BARS,
        "cost_bps": payload.get("cost_bps"),
        "overall": overall,
        "markets": by_market,
        "years": by_year,
        "directions": by_direction,
        "phases": by_phase,
        "symbols": len(ok),
        "failed": failed,
        "baseline": base_blocks,
    }
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    (REPORT_DIR / "validation_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    pd.DataFrame(per_symbol).sort_values("avg_net", ascending=False).to_csv(
        REPORT_DIR / "validation_symbols.csv", index=False, encoding="utf-8-sig"
    )
    pd.DataFrame(all_trades).to_csv(
        REPORT_DIR / "validation_trades.csv", index=False, encoding="utf-8-sig"
    )
    _write_html(summary, per_symbol, label)
    log(f"报告已生成：{REPORT_DIR}")


def _fmt(value: Any, digits: int = 2) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return "—"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _write_html(summary: dict[str, Any], per_symbol: list[dict[str, Any]], label: dict[str, str]) -> None:
    cost = summary.get("cost_bps") or {}
    market_rows = []
    for key, block in summary["markets"].items():
        low, high = block["ci"]
        market_rows.append(
            "<tr>"
            f"<td>{block['label']}</td><td>{block['symbols']}</td><td>{block['symbols_with_trades']}</td>"
            f"<td>{block['closed']}</td><td>{_fmt(block['win_rate'])}%</td>"
            f"<td>{_fmt(block['avg_gross'])}%</td><td><b>{_fmt(block['avg_net'])}%</b></td>"
            f"<td>{_fmt(block['profit_factor_net'])}</td><td>{_fmt(block['max_drawdown_net'])}%</td>"
            f"<td>[{_fmt(low)}, {_fmt(high)}]</td><td>{_fmt(block['buy_hold_median'],1)}%</td>"
            "</tr>"
        )
    year_rows = [
        "<tr>"
        f"<td>{year}</td><td>{block['closed']}</td><td>{_fmt(block['win_rate'])}%</td>"
        f"<td>{_fmt(block['avg_net'])}%</td><td>{_fmt(block['profit_factor_net'])}</td>"
        f"<td>[{_fmt(block['ci'][0])}, {_fmt(block['ci'][1])}]</td>"
        "</tr>"
        for year, block in summary["years"].items()
    ]
    phase_rows = [
        "<tr>"
        f"<td>{phase}</td><td>{block['closed']}</td><td>{_fmt(block['win_rate'])}%</td>"
        f"<td>{_fmt(block['avg_net'])}%</td><td>{_fmt(block['profit_factor_net'])}</td>"
        "</tr>"
        for phase, block in sorted(summary["phases"].items(), key=lambda kv: -(kv[1]["closed"] or 0))
    ]
    direction_rows = [
        "<tr>"
        f"<td>{'做多' if key == 'long' else '做空'}</td><td>{block['closed']}</td>"
        f"<td>{_fmt(block['win_rate'])}%</td><td>{_fmt(block['avg_net'])}%</td>"
        f"<td>{_fmt(block['profit_factor_net'])}</td>"
        "</tr>"
        for key, block in summary["directions"].items()
    ]
    compare_rows = []
    for key, block in summary.get("baseline", {}).items():
        sample_block = summary["markets"].get(key) or {}
        compare_rows.append(
            "<tr>"
            f"<td>{block['label']}</td>"
            f"<td>{block['symbols']}</td><td>{block['closed']}</td>"
            f"<td>{_fmt(block['avg_net'])}%</td><td>{_fmt(block['profit_factor_net'])}</td>"
            f"<td>{sample_block.get('symbols', '—')}</td><td>{sample_block.get('closed', '—')}</td>"
            f"<td><b>{_fmt(sample_block.get('avg_net'))}%</b></td>"
            f"<td>{_fmt(sample_block.get('profit_factor_net'))}</td>"
            "</tr>"
        )
    compare_card = ""
    if compare_rows:
        compare_card = (
            "<h2>核心池 vs 随机抽样</h2><div class=\"card\"><table>"
            "<tr><th rowspan=\"2\">市场</th><th colspan=\"4\">核心池（default.yaml 82 标的）</th>"
            "<th colspan=\"4\">随机抽样（本报告）</th></tr>"
            "<tr><th>标的</th><th>已了结</th><th>净利均值</th><th>净盈亏比</th>"
            "<th>标的</th><th>已了结</th><th>净利均值</th><th>净盈亏比</th></tr>"
            + "".join(compare_rows)
            + "</table><div class=\"meta\" style=\"margin-top:10px\">核心池是人工挑的大盘/主力品种，"
            "随机抽样代表「随便扫一个市场」的真实分布。两者差得越多，说明策略越依赖选品。</div></div>"
        )
    ranked = sorted(per_symbol, key=lambda row: row["avg_net"] or 0.0)
    losers = ranked[:10]
    winners = ranked[-10:][::-1]

    def symbol_rows(rows: Iterable[dict[str, Any]]) -> str:
        return "".join(
            "<tr>"
            f"<td>{row['symbol']}</td><td>{label[row['market']]}</td><td>{row['bars']}</td>"
            f"<td>{row['closed']}</td><td>{_fmt(row['win_rate'])}%</td>"
            f"<td>{_fmt(row['avg_net'])}%</td><td>{_fmt(row['total_net'],1)}%</td>"
            f"<td>{_fmt(row['buy_hold'],1)}%</td>"
            "</tr>"
            for row in rows
        )

    overall = summary["overall"]
    failed_note = (
        f"{len(summary['failed'])} 个标的回放失败，明细见 <code>cache/validation/trades_sample.json</code>"
        if summary["failed"]
        else "全部标的回放成功（0 个失败）"
    )
    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>跨市场全历史策略验证 · {summary['generated_at']}</title>
<style>
body{{font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;margin:0;padding:32px;background:#f7f8fa;color:#1f2329}}
h1{{font-size:24px;margin:0 0 6px}} h2{{font-size:17px;margin:28px 0 10px}}
.meta{{color:#6b7280;font-size:13px;line-height:1.9}}
.card{{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:18px 20px;margin:14px 0}}
table{{border-collapse:collapse;width:100%;font-size:13px}}
th,td{{padding:7px 10px;border-bottom:1px solid #eef0f3;text-align:right;white-space:nowrap}}
th:first-child,td:first-child{{text-align:left}}
th{{background:#f3f4f6;font-weight:600;color:#374151}}
b{{color:#0b6b3a}}
.warn{{color:#b45309}} .neg{{color:#b91c1c}}
ul{{margin:6px 0 0 18px;font-size:13px;color:#374151;line-height:1.8}}
code{{background:#f3f4f6;padding:1px 5px;border-radius:4px;font-size:12px}}
</style></head><body>
<h1>跨市场全历史策略验证</h1>
<div class="meta">
生成时间 {summary['generated_at']} · 抽样种子 <code>{summary['seed']}</code> ·
标的 {summary['symbols']} 个 · 成交 {overall['closed']} 笔（已了结）<br>
口径：日线全历史（period1/period2）· 参数默认值冻结 · 成本单边
美股 {cost.get('equity','—')}bp / 期货 {cost.get('futures','—')}bp / 外汇 {cost.get('forex','—')}bp / 加密 {cost.get('crypto','—')}bp
· 质量闸门：历史 ≥ {summary['min_bars']} 根、剔除仙股/零成交/单根异常跳空
</div>

<h2>分市场</h2>
<div class="card"><table>
<tr><th>市场</th><th>标的</th><th>有交易</th><th>已了结</th><th>胜率</th><th>毛利均值</th><th>净利均值</th>
<th>净盈亏比</th><th>净最大回撤</th><th>净期望 95%CI</th><th>买入持有中位</th></tr>
{''.join(market_rows)}
</table>
<div class="meta" style="margin-top:10px">净利均值已扣往返成本；CI 为按笔 bootstrap（2000 次）。买入持有中位=各标的「预热后首根开盘→最后一根收盘」累计收益的中位数，用来判断策略是否只是吃到了市场本身。「净最大回撤」是把所有成交按时间串成一条等额本金曲线后的回撤，笔数上万时会被放得很大，只适合横向比较，别当成账户回撤。</div>
</div>
{compare_card}

<h2>分年份（全市场合并）</h2>
<div class="card"><table>
<tr><th>年份</th><th>已了结</th><th>胜率</th><th>净利均值</th><th>净盈亏比</th><th>净期望 95%CI</th></tr>
{''.join(year_rows)}
</table></div>

<h2>分方向 / 分阶段</h2>
<div class="card"><table>
<tr><th>方向</th><th>已了结</th><th>胜率</th><th>净利均值</th><th>净盈亏比</th></tr>
{''.join(direction_rows)}
</table>
<table style="margin-top:14px">
<tr><th>波段阶段</th><th>已了结</th><th>胜率</th><th>净利均值</th><th>净盈亏比</th></tr>
{''.join(phase_rows)}
</table></div>

<h2>单标的净期望 · 最差 10 个</h2>
<div class="card"><table>
<tr><th>标的</th><th>市场</th><th>K线</th><th>已了结</th><th>胜率</th><th>净利均值</th><th>净合计</th><th>买入持有</th></tr>
{symbol_rows(losers)}
</table></div>

<h2>单标的净期望 · 最好 10 个</h2>
<div class="card"><table>
<tr><th>标的</th><th>市场</th><th>K线</th><th>已了结</th><th>胜率</th><th>净利均值</th><th>净合计</th><th>买入持有</th></tr>
{symbol_rows(winners)}
</table></div>

<h2>怎么看这份结果</h2>
<div class="card"><ul>
<li><b>广度</b>：四个市场用同一套参数、各自全历史回放，结论只对「市场类型」做区分，不按品种凑参数。</li>
<li><b>深度</b>：美股/加密从全市场清单里按固定种子随机抽，外汇/期货用 Yahoo 上全部可用代码（实际数量见表）。</li>
<li><b>成本</b>：净利均值 = 毛利均值 − 往返成本；若净期望 95%CI 跨 0，说明该市场在这批样本上不显著。</li>
<li><b>失效项</b>：{failed_note}；拒收标的与原因明细见 <code>cache/validation/pool_sample.json</code>。</li>
<li><b>复现</b>：<code>python scripts/validate_markets.py fetch &amp;&amp; ... replay &amp;&amp; ... report</code>（种子 {summary['seed']}，行情有 7 天 parquet 缓存）。</li>
</ul></div>
</body></html>"""
    (REPORT_DIR / "validation.html").write_text(html, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=["fetch", "replay", "report"])
    parser.add_argument("--pool", default="sample", choices=["sample", "config"])
    args = parser.parse_args()
    if args.stage == "fetch":
        stage_fetch(args.pool)
    elif args.stage == "replay":
        stage_replay(args.pool)
    else:
        stage_report()


if __name__ == "__main__":
    main()
