"""看盘 Web 服务：REST 接口 + 静态前端。

接口统一挂在 /api 下，前端是零依赖原生页面（K 线为 canvas 自绘），
所以即使外网 CDN 不可达，界面和图表依然完整可用。
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pandas as pd
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ..adapters import get_adapter
from ..alerts import build_notifier
from ..backtest import warmup_bars
from ..config import (
    load_config,
    save_settings,
    scan_params,
    score_weights,
    settings_view,
    timeframe_params,
)
from ..core.catalog import available_markets, load_instruments
from ..core.models import DataUnavailable, Instrument, Signal
from ..core.universe_source import DYNAMIC_MARKETS, describe_dynamic, lookup_instrument
from ..journal import append_signals, read_all_signals, read_signals
from ..llm import LLMError, build_reviewer
from ..scan import build_signal, classify, classify_phase, compute_features
from ..scan.factors import donchian, ema
from ..scan.screener import FIELDS, ScreenerError, evaluate_expression
from ..tracking import HORIZONS, track_records
from .cache import TTLCache
from .jobs import BacktestJobManager, ScanJobManager

VERSION = "0.3.0"
# 周期 -> 中文标签；周期越长，看的是更大的波段结构
TIMEFRAME_LABELS: dict[str, str] = {
    "1d": "日线",
    "4h": "4 小时",
    "1h": "1 小时",
    "30m": "30 分钟",
    "15m": "15 分钟",
    "1wk": "周线",
    "1mo": "月线",
    "1y": "年线",
}
TIMEFRAMES = list(TIMEFRAME_LABELS)
MARKET_LABEL = {"us": "美股", "futures": "商品期货", "forex": "外汇", "crypto": "加密"}
JOURNAL_DIR = Path(__file__).resolve().parents[2] / "journal"
STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_CHART_BARS = 800


class ScanRequest(BaseModel):
    market: str = "all"
    timeframe: str = "1d"
    min_score: float | None = None
    refresh: bool = False
    # 全市场分片：offset 起始下标，slice_size 每片大小（0 = 不分片）
    offset: int = 0
    slice_size: int = 0


class ScreenerRequest(BaseModel):
    expression: str = ""


class BacktestRequest(BaseModel):
    market: str = "all"
    timeframe: str = "1d"
    min_score: float | None = None
    max_hold: int = 20
    bars: int = 400
    step: int = 1
    offset: int = 0
    slice_size: int = 0


class SettingsRequest(BaseModel):
    """界面设置：只收白名单字段，写入 config/local.yaml。"""

    scan: dict[str, Any] | None = None
    phase_risk: dict[str, dict[str, float]] | None = None
    alerts: dict[str, Any] | None = None
    llm: dict[str, Any] | None = None
    universe: dict[str, list[str]] | None = None


class ReviewRequest(BaseModel):
    symbol: str
    timeframe: str = "1d"
    refresh: bool = False


def _clean(value: Any) -> Any:
    """把 NaN/inf 转成 None，避免前端 JSON.parse 失败。"""
    if value is None:
        return None
    number = float(value)
    if math.isnan(number) or math.isinf(number):
        return None
    return round(number, 6)


def _series(values: pd.Series) -> list[float | None]:
    return [_clean(v) for v in values.tolist()]


def _parse_horizons(raw: str | None) -> tuple[int, ...]:
    """解析持有期参数，如 "5,10,20"；非法或为空时回落到默认值。"""
    if not raw:
        return HORIZONS
    values = [int(part) for part in raw.split(",") if part.strip().isdigit()]
    return tuple(sorted({v for v in values if v > 0})) or HORIZONS


def create_app(config_path: str | None = None) -> FastAPI:
    config = load_config(config_path)
    params = scan_params(config)
    weights = score_weights(config)
    candles = TTLCache(ttl_seconds=90.0)
    # T+N 跟踪要拉整段历史，命中一次用久一点，避免每开一次抽屉就重扫全市场
    tracking_candles = TTLCache(ttl_seconds=600.0)
    # 扫描结果缓存不过期：切周期/切市场直接复用，只有「开始扫描/强制刷新」才重扫覆盖
    jobs = ScanJobManager(ttl_seconds=None)
    # 回测要拉更长的历史，缓存久一点，避免重复点「开始回测」反复打行情源
    backtest_candles = TTLCache(ttl_seconds=900.0)
    backtests = BacktestJobManager()
    notifier = build_notifier(config, state_path=JOURNAL_DIR / "alert-state.json")
    reviewer = build_reviewer(config)

    index: dict[str, Instrument] = {}
    for market in available_markets(config=config):
        for instrument in load_instruments(config, market):
            index.setdefault(instrument.symbol, instrument)

    def reload_config() -> None:
        """重新读配置并重建依赖，保存设置后立即生效，不用重启进程。

        这里用 nonlocal 重绑外层变量：所有接口都是 create_app 的闭包，
        重绑后它们读到的就是新配置，不必逐个改成可变的容器。
        """
        nonlocal config, params, weights, notifier, reviewer, index
        fresh = load_config(config_path)
        config = fresh
        params = scan_params(fresh)
        weights = score_weights(fresh)
        notifier = build_notifier(fresh, state_path=JOURNAL_DIR / "alert-state.json")
        reviewer = build_reviewer(fresh)
        rebuilt: dict[str, Instrument] = {}
        for market in available_markets(config=fresh):
            for instrument in load_instruments(fresh, market):
                rebuilt.setdefault(instrument.symbol, instrument)
        index = rebuilt
        # 阈值/标的池变了，旧行情缓存与新配置对不上，整盘作废
        candles.clear()
        tracking_candles.clear()
        backtest_candles.clear()

    app = FastAPI(title="KStock 看盘 API", version=VERSION)

    @app.middleware("http")
    async def no_store(request, call_next):  # noqa: ANN001 - 中间件签名固定
        response = await call_next(request)
        if request.url.path.startswith("/api"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": VERSION,
            "instruments": len(index),
            "timeframe": str(params["timeframe"]),
            "min_score": float(params["min_score"]),
            "build": "规则化扫描 · 无 LLM 参与打分",
            "dynamic_markets": list(DYNAMIC_MARKETS),
        }

    @app.get("/api/markets")
    def markets() -> dict[str, Any]:
        groups: list[dict[str, Any]] = []
        for market in available_markets(config=config):
            instruments = load_instruments(config, market)
            groups.append(
                {
                    "key": market,
                    "label": MARKET_LABEL.get(market, market),
                    "count": len(instruments),
                    "dynamic": False,
                    "instruments": [i.to_dict() for i in instruments],
                }
            )
        # 动态分组（全市场）只给数量与说明，不返回全部标的：6000+ 条塞给前端没必要，
        # 而且清单未缓存时这里绝不能联网，否则打开页面就卡住。
        groups.extend(describe_dynamic(config))
        return {
            "markets": groups,
            "timeframes": [
                {"key": key, "label": TIMEFRAME_LABELS[key]} for key in TIMEFRAMES
            ],
            "default_timeframe": str(params["timeframe"]),
            "default_min_score": float(params["min_score"]),
        }

    @app.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        """界面「设置」用：返回可编辑项的当前值（密钥只给「是否已填」）。"""
        return settings_view(config)

    @app.post("/api/settings")
    def post_settings(body: SettingsRequest) -> dict[str, Any]:
        """保存设置到 config/local.yaml，并立即热重载（不必重启服务）。"""
        payload = {key: value for key, value in body.model_dump().items() if value is not None}
        try:
            path = save_settings(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        reload_config()
        return {
            "saved": True,
            "path": str(path),
            "applied": True,
            "message": "已保存到 config/local.yaml 并立即生效（行情缓存已清空）",
        }

    @app.post("/api/scan")
    def start_scan(body: ScanRequest) -> dict[str, Any]:
        def push_alerts(job: Any) -> None:
            # 扫描跑完按配置决定是否自动推；auto_push 关掉时仍可手动推送
            alerts_cfg = config.get("alerts") or {}
            if not alerts_cfg.get("auto_push", True):
                return
            notifier.push(job.signals, reason=f"扫描完成 · {job.market} · {job.timeframe}")

        return jobs.start(
            market=body.market,
            timeframe=body.timeframe,
            min_score=body.min_score,
            refresh=body.refresh,
            config=config,
            on_done=push_alerts,
            offset=body.offset,
            slice_size=body.slice_size,
        )

    @app.get("/api/scan/status")
    def scan_status() -> dict[str, Any]:
        return jobs.status()

    @app.post("/api/backtest")
    def start_backtest(body: BacktestRequest) -> dict[str, Any]:
        """逐根回放历史行情做回测；慢，所以同样走「提交任务 + 轮询进度」。"""
        if body.timeframe not in TIMEFRAMES:
            raise HTTPException(status_code=400, detail=f"不支持的周期: {body.timeframe}")
        tf_params = timeframe_params(config, body.timeframe)
        bars = max(50, int(body.bars))
        # 回看 max_bars 根 + 指标预热 + 最长持有，才算得全
        limit = max(
            int(tf_params["lookback"]),
            bars + warmup_bars(tf_params) + int(body.max_hold) + 10,
        )

        def fetch(instrument: Instrument) -> pd.DataFrame:
            key = ("backtest", instrument.symbol, body.timeframe)
            return backtest_candles.get_or_set(
                key,
                lambda: get_adapter(instrument).fetch_ohlcv(
                    instrument, body.timeframe, limit
                ),
            )

        return backtests.start(
            market=body.market,
            timeframe=body.timeframe,
            config=config,
            fetch=fetch,
            min_score=body.min_score,
            max_hold=body.max_hold,
            bars=bars,
            step=body.step,
            offset=body.offset,
            slice_size=body.slice_size,
        )

    @app.get("/api/backtest/status")
    def backtest_status() -> dict[str, Any]:
        return backtests.status()

    @app.get("/api/fields")
    def screener_fields() -> dict[str, Any]:
        """筛选器可用字段与中文说明。"""
        return {"fields": [{"name": name, "desc": desc} for name, desc in FIELDS.items()]}

    @app.post("/api/screener")
    def screen(body: ScreenerRequest) -> dict[str, Any]:
        """对最近一次扫描结果做条件筛选，返回命中的标的代码。"""
        job = jobs.last_done()
        if job is None:
            raise HTTPException(status_code=409, detail="还没有完成的扫描，先扫描一次")
        try:
            matched = evaluate_expression(body.expression, job.signals)
        except ScreenerError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "expression": body.expression,
            "count": len(matched),
            "symbols": [row["symbol"] for row in matched],
        }

    @app.post("/api/journal/save")
    def journal_save() -> dict[str, Any]:
        job = jobs.last_done()
        if job is None:
            raise HTTPException(status_code=409, detail="还没有完成的扫描，先扫描一次")
        actionable = [s for s in job.signals if s["direction"] != "none"]
        if not actionable:
            return {"saved": 0, "path": None, "message": "本次扫描没有可交易信号"}
        path = append_signals([Signal(**s) for s in actionable])
        if path is None:
            return {"saved": 0, "path": None, "message": "没有新信号：今日账本已有相同记录（已去重）"}
        return {
            "saved": len(actionable),
            "path": str(path),
            "message": f"已写入 {len(actionable)} 条信号",
        }

    def load_full(symbol: str, timeframe: str) -> tuple[Instrument, pd.DataFrame, dict[str, Any]]:
        """取标的整段行情；K 线图与 AI 复核共用同一份缓存。"""
        instrument = index.get(symbol) or lookup_instrument(symbol, config)
        if instrument is None:
            raise HTTPException(
                status_code=404,
                detail=f"标的未在标的池中（也不在全市场清单缓存里）: {symbol}",
            )
        if timeframe not in TIMEFRAMES:
            raise HTTPException(status_code=400, detail=f"不支持的周期: {timeframe}")
        # 年线等长周期使用更短的均线窗口，参数按周期取
        tf_params = timeframe_params(config, timeframe)
        # 缓存整段行情（而不是截断后的），这样换 limit 不用重新拉数据
        full = candles.get_or_set(
            ("candles", instrument.symbol, timeframe),
            lambda: get_adapter(instrument).fetch_ohlcv(
                instrument, timeframe, int(tf_params["lookback"])
            ),
        )
        return instrument, full, tf_params

    def compute_signal(
        instrument: Instrument,
        full: pd.DataFrame,
        tf_params: dict[str, Any],
        timeframe: str,
    ) -> dict[str, Any]:
        """在完整历史上算因子与信号，避免 EMA200 因显示区间过短算不出来。"""
        features = compute_features(full, tf_params, timeframe)
        regime = classify(features, tf_params)
        phase = classify_phase(full, features, tf_params)
        return build_signal(
            instrument, features, regime, tf_params, weights, timeframe, phase=phase
        ).to_dict()

    @app.get("/api/candles")
    def candle_series(
        symbol: str = Query(..., description="标的代码，如 AAPL / GC=F / BTC/USDT"),
        timeframe: str = Query("1d"),
        limit: int = Query(260, ge=60, le=MAX_CHART_BARS),
    ) -> dict[str, Any]:
        # 行情源抽风（交易所全挂 + Yahoo SSL 抖动）时给明确的 503，
        # 而不是让前端拿到 500 再显示一句「加载失败」
        try:
            instrument, full, tf_params = load_full(symbol, timeframe)
        except DataUnavailable as exc:
            raise HTTPException(status_code=503, detail=f"行情暂时不可用：{exc}") from exc

        df = full.tail(limit)
        upper_full, lower_full = donchian(full, int(tf_params["donchian_window"]))
        ema_fast = ema(full["close"], int(tf_params["ema_fast"]))
        ema_slow = ema(full["close"], int(tf_params["ema_slow"]))
        ema_trend = ema(full["close"], int(tf_params["ema_trend"]))

        signal: dict[str, Any] | None = None
        warning = ""
        try:
            signal = compute_signal(instrument, full, tf_params, timeframe)
        except DataUnavailable as exc:
            warning = str(exc)

        return {
            "symbol": instrument.symbol,
            "name": instrument.name,
            "asset_class": instrument.asset_class.value,
            "source": instrument.source,
            "timeframe": timeframe,
            "bars": [
                {
                    "t": int(ts.value // 1_000_000),
                    "o": _clean(row.open),
                    "h": _clean(row.high),
                    "l": _clean(row.low),
                    "c": _clean(row.close),
                    "v": _clean(row.volume),
                }
                for ts, row in df.iterrows()
            ],
            "indicators": {
                f"ema{int(tf_params['ema_fast'])}": _series(ema_fast.tail(limit)),
                f"ema{int(tf_params['ema_slow'])}": _series(ema_slow.tail(limit)),
                f"ema{int(tf_params['ema_trend'])}": _series(ema_trend.tail(limit)),
                "donchian_upper": _series(upper_full.tail(limit)),
                "donchian_lower": _series(lower_full.tail(limit)),
            },
            "signal": signal,
            "warning": warning,
        }

    @app.get("/api/journal/dates")
    def journal_dates() -> dict[str, Any]:
        if not JOURNAL_DIR.exists():
            return {"dates": []}
        dates = sorted(
            (p.stem.replace("signals-", "") for p in JOURNAL_DIR.glob("signals-*.jsonl")),
            reverse=True,
        )
        return {"dates": dates}

    @app.get("/api/journal")
    def journal_records(date: str | None = None) -> dict[str, Any]:
        if not JOURNAL_DIR.exists():
            return {"records": [], "date": date}
        if date:
            path = JOURNAL_DIR / f"signals-{date}.jsonl"
        else:
            files = sorted(JOURNAL_DIR.glob("signals-*.jsonl"), reverse=True)
            if not files:
                return {"records": [], "date": None}
            path = files[0]
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"账本文件不存在: {path.name}")
        return {"records": read_signals(path), "date": path.stem.replace("signals-", "")}

    @app.get("/api/tracking")
    def tracking(
        date: str | None = None,
        refresh: bool = False,
        horizons: str | None = None,
    ) -> dict[str, Any]:
        """账本信号的 T+N 纸面跟踪：入场后 N 根 K 线的结果与分组胜率。"""
        wanted = _parse_horizons(horizons)
        if date and date != "all":
            path = JOURNAL_DIR / f"signals-{date}.jsonl"
            if not path.exists():
                raise HTTPException(status_code=404, detail=f"账本文件不存在: {path.name}")
            records = read_signals(path)
        else:
            records = read_all_signals(JOURNAL_DIR)
        records = [r for r in records if r.get("direction") in ("long", "short")]
        if not records:
            return {
                "horizons": list(wanted),
                "records": [],
                "stats": [],
                "summary": {"records": 0},
                "errors": [],
                "message": "账本里还没有可跟踪的信号：先扫描，再点「写入账本」",
            }

        def fetch(symbol: str, timeframe: str) -> pd.DataFrame:
            instrument = index.get(symbol) or lookup_instrument(symbol, config)
            if instrument is None:
                raise DataUnavailable(f"标的未在标的池中: {symbol}")
            tf = timeframe if timeframe in TIMEFRAMES else "1d"
            tf_params = timeframe_params(config, tf)
            key = ("track", symbol, tf)
            if refresh:
                tracking_candles.delete(key)
            return tracking_candles.get_or_set(
                key,
                lambda: get_adapter(instrument).fetch_ohlcv(
                    instrument, tf, int(tf_params["lookback"])
                ),
            )

        result = track_records(records, fetch, wanted)
        result["date"] = date or "all"
        return result

    @app.get("/api/alerts")
    def alerts_status() -> dict[str, Any]:
        """告警配置摘要（不含密码），供界面显示状态。"""
        return notifier.describe()

    @app.post("/api/alerts/test")
    def alerts_test() -> dict[str, Any]:
        """发一封测试邮件，不写去重状态。"""
        return notifier.send_test()

    @app.post("/api/alerts/push")
    def alerts_push() -> dict[str, Any]:
        """把最近一次扫描里达标的新信号手动推一次。"""
        job = jobs.last_done()
        if job is None:
            raise HTTPException(status_code=409, detail="还没有完成的扫描，先扫描一次")
        return notifier.push(job.signals, reason="手动推送")

    @app.get("/api/llm/status")
    def llm_status() -> dict[str, Any]:
        """LLM 复核是否可用（不返回密钥）。"""
        return reviewer.status()

    @app.post("/api/review")
    def review_signal(body: ReviewRequest) -> dict[str, Any]:
        """AI 复核：只解释信号与排雷，不改分数、方向与止损止盈。"""
        try:
            instrument, full, tf_params = load_full(body.symbol, body.timeframe)
            signal = compute_signal(instrument, full, tf_params, body.timeframe)
        except DataUnavailable as exc:
            raise HTTPException(status_code=422, detail=f"行情不足，无法复核：{exc}") from exc
        try:
            result = reviewer.review(signal, refresh=body.refresh)
        except LLMError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {
            "symbol": instrument.symbol,
            "name": instrument.name,
            "timeframe": body.timeframe,
            "signal": signal,
            "review": result.to_dict(),
        }

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    def home() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    return app


app = create_app()
