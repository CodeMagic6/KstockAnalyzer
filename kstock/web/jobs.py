"""扫描任务管理：在后台线程跑全市场扫描，界面轮询进度。

全市场 24 个标的串行拉行情要几十秒，同步 HTTP 请求会让界面一直转圈，
所以拆成「提交任务 + 轮询状态」，扫描过程中也能看到陆续产出的信号。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, Callable

from .. import cache
from ..config import load_config, scan_params, score_weights, timeframe_params
from ..core.catalog import load_instruments
from ..core.models import DataUnavailable, Instrument, Signal
from ..core.universe_source import slice_instruments
from ..scan import scan_market

LOGGER = logging.getLogger(__name__)


@dataclass
class ScanJob:
    market: str
    timeframe: str
    min_score: float | None = None
    # 全市场分片：offset 为起始下标，slice_size 为本片大小（0 = 不分片）
    offset: int = 0
    slice_size: int = 0
    universe_total: int = 0
    slice_count: int = 1
    # 扫描参数指纹：设置一改，旧缓存自动失效
    settings_key: str = ""
    cached: bool = False  # 这份结果是被缓存复用的（不是这次现扫的）
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = "running"  # running | done | error
    done: int = 0
    total: int = 0
    signals: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)
    # 同板块/高相关去重：被收掉的重复项与簇结构（只用于界面说明，不进告警）
    duplicates: list[dict[str, Any]] = field(default_factory=list)
    clusters: list[dict[str, Any]] = field(default_factory=list)
    refresh: bool = False  # True = 强制刷新（扫描时绕过本地行情缓存）
    message: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    # 本片要扫的标的；不进 snapshot（前端只需要结果）
    instruments: list[Instrument] = field(default_factory=list, repr=False)

    @property
    def signature(self) -> tuple[str, str, float, int, int, str]:
        return (
            self.market,
            self.timeframe,
            -1.0 if self.min_score is None else round(float(self.min_score), 2),
            int(self.offset),
            int(self.slice_size),
            self.settings_key,
        )

    @property
    def has_more(self) -> bool:
        return self.offset + self.total < self.universe_total

    def snapshot(self) -> dict[str, Any]:
        end = self.finished_at or time.time()
        return {
            "job_id": self.job_id,
            "status": self.status,
            "market": self.market,
            "timeframe": self.timeframe,
            "min_score": self.min_score,
            "offset": self.offset,
            "slice_size": self.slice_size,
            "slice_count": self.slice_count,
            "universe_total": self.universe_total,
            "has_more": self.has_more,
            "done": self.done,
            "total": self.total,
            "signals": sorted(self.signals, key=lambda s: s["score"], reverse=True),
            "errors": list(self.errors),
            "duplicates": list(self.duplicates),
            "clusters": list(self.clusters),
            "message": self.message,
            "elapsed": round(end - self.started_at, 1),
            "finished_at": self.finished_at,
            "cached": self.cached,
            "cached_at": self.finished_at if self.cached else None,
        }


class ScanJobManager:
    """同一时间只跑一个扫描；参数相同且未过期时直接复用上次结果。

    缓存策略：
    - 默认不过期（ttl_seconds=None），看过的结果切周期/切市场回来直接复用；
    - 只有 refresh=True（界面「开始扫描」/「强制刷新行情」）才会重扫并覆盖缓存；
    - 缓存键带扫描参数指纹，改了设置自然失效，不会拿旧阈值的结果冒充新结果。
    """

    def __init__(self, ttl_seconds: float | None = None) -> None:
        self.ttl = None if ttl_seconds is None else float(ttl_seconds)
        self._lock = threading.Lock()
        self._current: ScanJob | None = None
        self._latest: dict[tuple[str, str, float, int, int, str], ScanJob] = {}

    def _is_fresh(self, job: ScanJob) -> bool:
        if job.status != "done" or job.finished_at is None:
            return False
        if self.ttl is None:
            return True
        return time.time() - job.finished_at < self.ttl

    def status(self) -> dict[str, Any]:
        with self._lock:
            if self._current is None:
                return {"status": "idle", "message": "尚未扫描"}
            return self._current.snapshot()

    def start(
        self,
        market: str,
        timeframe: str,
        min_score: float | None = None,
        refresh: bool = False,
        config: dict[str, Any] | None = None,
        on_done: Callable[["ScanJob"], None] | None = None,
        offset: int = 0,
        slice_size: int = 0,
    ) -> dict[str, Any]:
        """提交扫描任务。refresh=False 时优先复用缓存或正在跑的任务。

        on_done 只在真正跑完一次扫描后触发（命中缓存不会触发），用于推送告警。
        offset/slice_size 用于全市场分片：只扫标的池里的一小段，扫完点「扫下一片」推进。
        """
        cfg = config or load_config()
        settings_key = _settings_fingerprint(cfg, timeframe)
        signature = (
            market,
            timeframe,
            -1.0 if min_score is None else round(float(min_score), 2),
            max(0, int(offset)),
            max(0, int(slice_size)),
            settings_key,
        )

        with self._lock:
            current = self._current
            if not refresh and current is not None:
                if current.status == "running" and current.signature == signature:
                    return current.snapshot()
                if current.signature == signature and self._is_fresh(current):
                    current.cached = True
                    return current.snapshot()

            cached = self._latest.get(signature)
            if not refresh and cached is not None and self._is_fresh(cached):
                cached.cached = True
                self._current = cached
                return cached.snapshot()

            job = ScanJob(
                market=market,
                timeframe=timeframe,
                min_score=min_score,
                offset=max(0, int(offset)),
                slice_size=max(0, int(slice_size)),
                settings_key=settings_key,
                refresh=bool(refresh),
            )
            try:
                pool = load_instruments(cfg, market)
            except (ValueError, DataUnavailable) as exc:  # 市场分组写错 / 全市场清单拉不下来
                job.status = "error"
                job.message = str(exc)
                job.finished_at = time.time()
                return job.snapshot()

            job.instruments, meta = slice_instruments(pool, job.slice_size, job.offset)
            job.offset = meta["offset"]
            job.slice_size = meta["slice_size"]
            job.slice_count = meta["slice_count"]
            job.universe_total = meta["total"]
            job.total = len(job.instruments)

            self._current = job
            thread = threading.Thread(
                target=self._run,
                args=(job, cfg, on_done),
                name=f"scan-{job.job_id}",
                daemon=True,
            )
            thread.start()
            return job.snapshot()

    def _run(
        self,
        job: ScanJob,
        cfg: dict[str, Any],
        on_done: Callable[[ScanJob], None] | None = None,
    ) -> None:
        try:
            scan_config = _with_min_score(cfg, job.min_score)

            def on_progress(
                done: int, total: int, instrument: Instrument, signal: Signal | None
            ) -> None:
                with self._lock:
                    job.done = done
                    job.total = total
                    if signal is not None:
                        job.signals.append(signal.to_dict())

            # refresh=True（界面「开始扫描」）= 强制刷新：连本地 parquet 缓存也绕过
            with cache.bypass() if job.refresh else nullcontext():
                report = scan_market(
                    market=job.market,
                    timeframe=job.timeframe,
                    config=scan_config,
                    on_progress=on_progress,
                    instruments=job.instruments,
                )
            with self._lock:
                job.signals = [s.to_dict() for s in report.sorted_signals()]
                job.errors = list(report.errors)
                job.duplicates = list(report.duplicates)
                job.clusters = list(report.clusters)
                job.total = len(report.signals) + len(report.duplicates) + len(report.errors)
                job.done = job.total
                job.status = "done"
                job.finished_at = time.time()
                self._latest[job.signature] = job
                self._prune_latest()
            if on_done is not None:
                try:
                    on_done(job)
                except Exception as exc:  # 推送失败不该把已完成的扫描标成 error
                    LOGGER.warning("扫描完成回调失败: %s", exc)
        except Exception as exc:  # 任务级兜底，保证界面能拿到错误而不是一直转圈
            with self._lock:
                job.status = "error"
                job.message = f"扫描失败: {exc}"
                job.finished_at = time.time()

    def _prune_latest(self) -> None:
        """结果只留最近 12 份：改设置后旧指纹的缓存会堆起来，留一点就够。"""
        if len(self._latest) <= 12:
            return
        ordered = sorted(self._latest.items(), key=lambda item: item[1].finished_at or 0.0)
        for key, _ in ordered[: len(self._latest) - 12]:
            self._latest.pop(key, None)

    def last_done(self) -> ScanJob | None:
        """取最近一次成功的扫描，供「写入账本」使用。"""
        with self._lock:
            job = self._current
            if job is not None and job.status == "done":
                return job
            return None


def _settings_fingerprint(cfg: dict[str, Any], timeframe: str) -> str:
    """把影响扫描结果的参数压成短指纹，让「改了设置」自动换一份缓存。"""
    payload = {
        "params": timeframe_params(cfg, timeframe),
        "weights": score_weights(cfg),
        "universe": cfg.get("universe") or {},
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def _with_min_score(cfg: dict[str, Any], min_score: float | None) -> dict[str, Any]:
    """把界面上的分数门槛覆盖进配置，不改动原配置对象。"""
    if min_score is None:
        return cfg
    params = scan_params(cfg)
    if float(params["min_score"]) == float(min_score):
        return cfg
    merged = dict(cfg)
    merged["scan"] = {**(cfg.get("scan") or {}), "min_score": float(min_score)}
    return merged


@dataclass
class BacktestJob:
    """一次回测任务：逐标的回放历史，跑完才有结果。"""

    market: str
    timeframe: str
    min_score: float | None = None
    max_hold: int = 20
    bars: int = 400
    step: int = 1
    offset: int = 0
    slice_size: int = 0
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = "running"  # running | done | error
    done: int = 0
    total: int = 0
    result: dict[str, Any] | None = None
    message: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    # 本次要回放的标的；不进 snapshot
    instruments: list[Instrument] = field(default_factory=list, repr=False)

    def snapshot(self) -> dict[str, Any]:
        end = self.finished_at or time.time()
        return {
            "job_id": self.job_id,
            "status": self.status,
            "market": self.market,
            "timeframe": self.timeframe,
            "done": self.done,
            "total": self.total,
            "offset": self.offset,
            "slice_size": self.slice_size,
            "elapsed": round(end - self.started_at, 1),
            "settings": {
                "min_score": self.min_score,
                "max_hold": self.max_hold,
                "bars": self.bars,
                "step": self.step,
            },
            "result": self.result if self.status == "done" else None,
            "message": self.message,
        }


class BacktestJobManager:
    """同一时间只跑一个回测；扫描与回测互不影响。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current: BacktestJob | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            if self._current is None:
                return {"status": "idle", "message": "尚未回测"}
            return self._current.snapshot()

    def start(
        self,
        market: str,
        timeframe: str,
        config: dict[str, Any],
        fetch: Callable[[Instrument], Any],
        min_score: float | None = None,
        max_hold: int = 20,
        bars: int = 400,
        step: int = 1,
        offset: int = 0,
        slice_size: int = 0,
    ) -> dict[str, Any]:
        with self._lock:
            current = self._current
            if current is not None and current.status == "running":
                return current.snapshot()

            job = BacktestJob(
                market=market,
                timeframe=timeframe,
                min_score=min_score,
                max_hold=max(2, int(max_hold)),
                bars=max(50, int(bars)),
                step=max(1, int(step)),
                offset=max(0, int(offset)),
                slice_size=max(0, int(slice_size)),
            )
            try:
                pool = load_instruments(config, market)
            except (ValueError, DataUnavailable) as exc:
                job.status = "error"
                job.message = str(exc)
                job.finished_at = time.time()
                return job.snapshot()

            job.instruments = slice_instruments(pool, job.slice_size, job.offset)[0]
            job.total = len(job.instruments)
            self._current = job
            thread = threading.Thread(
                target=self._run,
                args=(job, config, fetch),
                name=f"backtest-{job.job_id}",
                daemon=True,
            )
            thread.start()
            return job.snapshot()

    def _run(
        self,
        job: BacktestJob,
        cfg: dict[str, Any],
        fetch: Callable[[Instrument], Any],
    ) -> None:
        try:
            from ..backtest import run_backtest

            def on_progress(done: int, total: int, symbol: str) -> None:
                with self._lock:
                    job.done = done
                    job.total = total

            result = run_backtest(
                job.instruments,
                fetch,
                job.timeframe,
                timeframe_params(cfg, job.timeframe),
                score_weights(cfg),
                min_score=job.min_score,
                max_hold=job.max_hold,
                step=job.step,
                max_bars=job.bars,
                on_progress=on_progress,
            )
            with self._lock:
                job.result = result
                job.done = job.total
                job.status = "done"
                job.finished_at = time.time()
        except Exception as exc:  # 任务级兜底，界面能拿到错误而不是一直转圈
            with self._lock:
                job.status = "error"
                job.message = f"回测失败: {exc}"
                job.finished_at = time.time()
