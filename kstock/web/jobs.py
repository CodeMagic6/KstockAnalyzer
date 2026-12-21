"""扫描任务管理：在后台线程跑全市场扫描，界面轮询进度。

全市场 24 个标的串行拉行情要几十秒，同步 HTTP 请求会让界面一直转圈，
所以拆成「提交任务 + 轮询状态」，扫描过程中也能看到陆续产出的信号。
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from ..config import load_config, scan_params
from ..core.catalog import load_instruments
from ..core.models import Instrument, Signal
from ..scan import scan_market

LOGGER = logging.getLogger(__name__)


@dataclass
class ScanJob:
    market: str
    timeframe: str
    min_score: float | None = None
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = "running"  # running | done | error
    done: int = 0
    total: int = 0
    signals: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)
    message: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None

    @property
    def signature(self) -> tuple[str, str, float]:
        return (
            self.market,
            self.timeframe,
            -1.0 if self.min_score is None else round(float(self.min_score), 2),
        )

    def snapshot(self) -> dict[str, Any]:
        end = self.finished_at or time.time()
        return {
            "job_id": self.job_id,
            "status": self.status,
            "market": self.market,
            "timeframe": self.timeframe,
            "min_score": self.min_score,
            "done": self.done,
            "total": self.total,
            "signals": sorted(self.signals, key=lambda s: s["score"], reverse=True),
            "errors": list(self.errors),
            "message": self.message,
            "elapsed": round(end - self.started_at, 1),
            "finished_at": self.finished_at,
        }


class ScanJobManager:
    """同一时间只跑一个扫描；参数相同且未过期时直接复用上次结果。"""

    def __init__(self, ttl_seconds: float = 300.0) -> None:
        self.ttl = float(ttl_seconds)
        self._lock = threading.Lock()
        self._current: ScanJob | None = None
        self._latest: dict[tuple[str, str, float], ScanJob] = {}

    def _is_fresh(self, job: ScanJob) -> bool:
        return (
            job.status == "done"
            and job.finished_at is not None
            and time.time() - job.finished_at < self.ttl
        )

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
    ) -> dict[str, Any]:
        """提交扫描任务。refresh=False 时优先复用缓存或正在跑的任务。

        on_done 只在真正跑完一次扫描后触发（命中缓存不会触发），用于推送告警。
        """
        cfg = config or load_config()
        signature = (market, timeframe, -1.0 if min_score is None else round(float(min_score), 2))

        with self._lock:
            current = self._current
            if not refresh and current is not None:
                if current.status == "running" and current.signature == signature:
                    return current.snapshot()
                if current.signature == signature and self._is_fresh(current):
                    return current.snapshot()

            cached = self._latest.get(signature)
            if not refresh and cached is not None and self._is_fresh(cached):
                self._current = cached
                return cached.snapshot()

            job = ScanJob(market=market, timeframe=timeframe, min_score=min_score)
            try:
                job.total = len(load_instruments(cfg, market))
            except ValueError as exc:  # 市场分组写错
                job.status = "error"
                job.message = str(exc)
                job.finished_at = time.time()
                return job.snapshot()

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

            report = scan_market(
                market=job.market,
                timeframe=job.timeframe,
                config=scan_config,
                on_progress=on_progress,
            )
            with self._lock:
                job.signals = [s.to_dict() for s in report.sorted_signals()]
                job.errors = list(report.errors)
                job.total = len(report.signals) + len(report.errors)
                job.done = job.total
                job.status = "done"
                job.finished_at = time.time()
                self._latest[job.signature] = job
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

    def last_done(self) -> ScanJob | None:
        """取最近一次成功的扫描，供「写入账本」使用。"""
        with self._lock:
            job = self._current
            if job is not None and job.status == "done":
                return job
            return None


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
