"""LLM 复核层：让模型解释信号、指出风险，但不参与打分与方向。

规则引擎负责「可复现的判断」，模型只做三件事：
1. 用中文说清这条信号在讲什么（趋势/动量/突破/量能各自指向哪）；
2. 排雷：规则看不到的风险，比如假突破特征、数据缺口、单边拥挤、事件窗口；
3. 给出「要成立还需要确认什么」的检查清单。

明确约束（写进系统提示）：
- 不修改分数、方向、止损止盈，也不给目标价或收益承诺；
- 只基于传入的数据推理，缺数据就直说，不编造新闻与基本面；
- 界面点一次才调一次，结果按标的+周期+信号快照缓存，
  有效期按周期给（日线 4 小时、4 小时线 2 小时…），也可在界面点「重新复核」强制刷新。
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

LOGGER = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"

# 复核结果按周期给不同的有效期：周期越长，一根 K 线内的信息越稳定，可以复用更久
DEFAULT_CACHE_MINUTES_BY_TIMEFRAME: dict[str, float] = {
    "15m": 10.0,
    "30m": 20.0,
    "1h": 45.0,
    "4h": 120.0,
    "1d": 240.0,
    "1wk": 1440.0,
    "1mo": 2880.0,
    "1y": 4320.0,
}

SYSTEM_PROMPT = (
    "你是一名严格的行情复盘员。你会收到一条由规则引擎生成的交易信号，"
    "你的职责是复核与排雷，不是预测行情。\n"
    "硬性要求：\n"
    "1. 不要修改分数、方向、止损或止盈，也不要给目标价、仓位或收益承诺；\n"
    "2. 只根据给定数据推理，数据里没有的基本面、新闻、财报都不要编造；证据不足就直说；\n"
    "3. 用简体中文，按四段写：信号在讲什么 / 可能失效的情形 / 还要确认什么 / 一句话结论；\n"
    "4. 全文 300 字以内，不要用 Markdown 表格，不要复述所以数据，只讲关键矛盾。"
)

DIRECTION_LABEL = {"long": "做多", "short": "做空", "none": "观望"}
REGIME_LABEL = {
    "trend_up": "上升趋势",
    "trend_down": "下降趋势",
    "range": "震荡",
    "high_vol": "高波动",
}
PHASE_LABEL = {
    "base": "箱体整理",
    "breakout": "突破初期",
    "trend": "趋势中段",
    "extended": "趋势末段",
    "reversal": "潜在反转",
}


class LLMError(RuntimeError):
    """模型调用失败或未配置。"""


@dataclass
class Review:
    text: str
    model: str
    cached: bool = False
    tokens: int | None = None
    expires_in: float | None = None  # 缓存剩余有效秒数；None = 不缓存
    generated_at: str = ""  # 首次生成时间（本地时间，ISO 秒级）

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "model": self.model,
            "cached": self.cached,
            "tokens": self.tokens,
            "expires_in": self.expires_in,
            "generated_at": self.generated_at,
        }


class LLMReviewer:
    """OpenAI 兼容接口的复核客户端（/chat/completions）。"""

    def __init__(
        self,
        *,
        enabled: bool = False,
        base_url: str = DEFAULT_BASE_URL,
        model: str = DEFAULT_MODEL,
        api_key: str = "",
        temperature: float = 0.2,
        max_tokens: int = 700,
        timeout: float = 40.0,
        proxy: str = "",
        cache_minutes: float = 60.0,
        cache_minutes_by_timeframe: dict[str, float] | None = None,
        transport: Callable[[list[dict[str, str]]], dict[str, Any]] | None = None,
    ) -> None:
        self.enabled = bool(enabled and api_key)
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.model = model or DEFAULT_MODEL
        self.api_key = api_key
        self.temperature = float(temperature)
        self.max_tokens = int(max_tokens)
        self.timeout = float(timeout)
        self.proxy = proxy
        self.cache_seconds = max(0.0, float(cache_minutes) * 60.0)
        self.cache_minutes_by_timeframe = {
            str(key): float(value)
            for key, value in (cache_minutes_by_timeframe or DEFAULT_CACHE_MINUTES_BY_TIMEFRAME).items()
        }
        # 缓存存 (生成时间戳, 结果, 该条有效期秒数)
        self._cache: dict[str, tuple[float, Review, float]] = {}
        self._transport = transport or self._http_chat

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "model": self.model,
            "base_url": self.base_url,
            "reason": "" if self.enabled else "未配置 api_key：填 config/default.yaml 的 llm.api_key 或设环境变量 KSTOCK_LLM_API_KEY",
        }

    def review(self, signal: dict[str, Any], refresh: bool = False) -> Review:
        """复核一条信号；未启用或调用失败时抛 LLMError。

        默认走缓存：同一标的同周期同方向、分数与价格都没变时直接复用上次结果，
        refresh=True 强制重新调用（界面上的「重新复核」按钮）。
        """
        if not self.enabled:
            raise LLMError(self.status()["reason"])
        key = cache_key(signal)
        ttl = self._ttl_for(signal.get("timeframe"))
        if not refresh:
            hit = self._cache_get(key)
            if hit is not None:
                review, remaining = hit
                return Review(
                    text=review.text,
                    model=review.model,
                    cached=True,
                    tokens=review.tokens,
                    expires_in=remaining,
                    generated_at=review.generated_at,
                )

        messages = build_messages(signal)
        raw = self._transport(messages)
        review = Review(
            text=_extract_text(raw),
            model=self.model,
            cached=False,
            tokens=_extract_tokens(raw),
            expires_in=ttl or None,
            generated_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        )
        self._cache_put(key, review, ttl)
        return review

    def _ttl_for(self, timeframe: Any) -> float:
        """按周期取有效期；cache_minutes 设为 0 表示整体关缓存。"""
        if self.cache_seconds <= 0:
            return 0.0
        minutes = self.cache_minutes_by_timeframe.get(str(timeframe or ""))
        if minutes is None:
            minutes = self.cache_seconds / 60.0
        return max(0.0, float(minutes) * 60.0)

    def _cache_get(self, key: str) -> tuple[Review, float] | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        stamp, review, ttl = entry
        if ttl <= 0:
            return None
        age = time.time() - stamp
        if age < ttl:
            return review, ttl - age
        self._cache.pop(key, None)
        return None

    def _cache_put(self, key: str, review: Review, ttl: float) -> None:
        if ttl <= 0:
            return
        if len(self._cache) > 200:  # 简单上限，避免长跑后无限增长
            oldest = min(self._cache, key=lambda k: self._cache[k][0])
            self._cache.pop(oldest, None)
        self._cache[key] = (time.time(), review, ttl)

    def _http_chat(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        payload = json.dumps(
            {
                "model": self.model,
                "messages": messages,
                "temperature": self.temperature,
                "max_tokens": self.max_tokens,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        handlers = []
        if self.proxy:
            handlers.append(urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy}))
        opener = urllib.request.build_opener(*handlers)
        try:
            with opener.open(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "ignore")[:300]
            raise LLMError(f"接口返回 HTTP {exc.code}：{detail}") from exc
        except urllib.error.URLError as exc:
            raise LLMError(f"连接模型服务失败：{exc.reason}") from exc
        except (TimeoutError, json.JSONDecodeError) as exc:
            raise LLMError(f"调用模型失败：{exc}") from exc


def build_reviewer(config: dict[str, Any]) -> LLMReviewer:
    """按配置组装复核器；api_key 支持环境变量，避免明文写在配置里。"""
    llm = config.get("llm") or {}
    api_key = str(llm.get("api_key") or os.environ.get("KSTOCK_LLM_API_KEY") or "")
    return LLMReviewer(
        enabled=bool(llm.get("enabled")) and bool(api_key),
        base_url=str(llm.get("base_url") or DEFAULT_BASE_URL),
        model=str(llm.get("model") or DEFAULT_MODEL),
        api_key=api_key,
        temperature=float(llm.get("temperature", 0.2)),
        max_tokens=int(llm.get("max_tokens", 700)),
        timeout=float(llm.get("timeout", 40)),
        proxy=str(llm.get("proxy") or ""),
        cache_minutes=float(llm.get("cache_minutes", 60)),
        cache_minutes_by_timeframe=llm.get("cache_minutes_by_timeframe") or None,
    )


def cache_key(signal: dict[str, Any]) -> str:
    """同一标的同周期同方向的同一根信号复用结果；价格变了就是新信号。"""
    return "|".join(
        [
            str(signal.get("symbol") or ""),
            str(signal.get("timeframe") or ""),
            str(signal.get("direction") or ""),
            str(signal.get("phase") or ""),
            f"{float(signal.get('score') or 0):.1f}",
            f"{float(signal.get('price') or 0):.6g}",
        ]
    )


def build_messages(signal: dict[str, Any]) -> list[dict[str, str]]:
    """把信号整理成事实清单；只给数据，不给结论，免得模型顺着说。"""
    facts = format_facts(signal)
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": facts},
    ]


def format_facts(signal: dict[str, Any]) -> str:
    direction = DIRECTION_LABEL.get(str(signal.get("direction")), str(signal.get("direction")))
    phase = signal.get("phase_label") or PHASE_LABEL.get(str(signal.get("phase")), "—")
    regime = REGIME_LABEL.get(str(signal.get("regime")), str(signal.get("regime") or "—"))
    bar_bull = signal.get("bar_bull")
    try:
        bar_text = "—" if bar_bull is None else ("阳线" if float(bar_bull) >= 0.5 else "阴线")
    except (TypeError, ValueError):
        bar_text = "—"
    lines = [
        f"标的：{signal.get('symbol')}（{signal.get('name') or '未命名'}，{signal.get('asset_class') or '—'}）",
        f"周期：{signal.get('timeframe')}　方向：{direction}　共振分：{_num(signal.get('score'), 1)}",
        f"阶段：{phase}　阶段分：{_num(signal.get('phase_score'), 0)}　状态：{regime}",
        f"现价：{_price(signal.get('price'))}　止损：{_price(signal.get('stop_loss'))}　"
        f"止盈：{_price(signal.get('take_profit'))}　盈亏比：{_num(signal.get('risk_reward'), 2)}",
        f"ADX：{_num(signal.get('adx'), 1)}　RSI：{_num(signal.get('rsi'), 1)}　"
        f"ATR%：{_pct(signal.get('atr_pct'))}　量比：{_num(signal.get('volume_ratio'), 2)}",
        f"KDJ：K {_num(signal.get('kdj_k'), 1)} / D {_num(signal.get('kdj_d'), 1)} / J {_num(signal.get('kdj_j'), 1)}",
        f"近 5 根涨跌：{_pct(signal.get('chg_5'))}　近 20 根涨跌：{_pct(signal.get('chg_20'))}",
        f"距 52 周高：{_pct_point(signal.get('dist_high52'))}　距 52 周低：{_pct_point(signal.get('dist_low52'))}　"
        f"20 根新高/新低：{signal.get('high20_break')}/{signal.get('low20_break')}"
        "（收盘口径，0 表示这根没有创新高/新低，不是字段缺失）",
        f"近 N 根区间位置：{_pct(signal.get('range_pos'))}（0=贴近区间前低，1=贴近前高）　"
        f"短线乖离（相对 EMA 快线）：{_pct_signed(signal.get('bias_fast'))}",
        f"最后一根 K 线：{bar_text}　实体 {_pct(signal.get('body_ratio'))}　"
        f"下影 {_pct(signal.get('lower_wick'))}　上影 {_pct(signal.get('upper_wick'))}",
        f"摆动结构：{_structure_text(signal)}（只作参考，不参与打分）",
        f"高一级周期：{_mtf_text(signal)}",
    ]
    try:
        cluster_size = int(signal.get("cluster_size") or 0)
    except (TypeError, ValueError):
        cluster_size = 0
    if cluster_size >= 2:
        lines.append(
            f"同簇去重：同簇 {cluster_size} 只（同方向、日收益高相关），本条是阶段分最高的那只；"
            f"簇内成交额最大 {signal.get('cluster_leader') or '—'}（龙头）、"
            f"波动最大 {signal.get('cluster_volatile') or '—'}"
        )
    if signal.get("phase_note"):
        lines.append(f"规则对阶段的备注：{signal['phase_note']}")
    reasons = signal.get("reasons") or []
    if reasons:
        lines.append("规则给出的理由：")
        lines.extend(f"- {reason}" for reason in reasons)
    lines.append("请复核这条信号，指出它最可能在什么情况下失效，以及还需要确认哪些信息。")
    return "\n".join(lines)


def _extract_text(raw: dict[str, Any]) -> str:
    try:
        content = raw["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError(f"模型返回格式异常：{str(raw)[:200]}") from exc
    text = str(content or "").strip()
    if not text:
        raise LLMError("模型返回了空内容")
    return text


def _extract_tokens(raw: dict[str, Any]) -> int | None:
    usage = raw.get("usage") or {}
    value = usage.get("total_tokens")
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _num(value: Any, digits: int | None = None) -> str:
    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if digits is not None:
        return f"{number:.{digits}f}"
    if abs(number) >= 1000:
        return f"{number:,.2f}"
    if abs(number) >= 1:
        return f"{number:.2f}"
    return f"{number:.4f}"


def _price(value: Any) -> str:
    """价格保留 4 位，外汇/加密的小数差别才看得出来。"""
    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if abs(number) >= 1000:
        return f"{number:,.2f}"
    if abs(number) >= 1:
        return f"{number:.4f}"
    return f"{number:.5f}"


def _pct(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value) * 100:.2f}%"
    except (TypeError, ValueError):
        return "—"


def _structure_text(signal: dict[str, Any]) -> str:
    """摆动结构的一行摘要（只作参考，不参与打分）。"""
    parts: list[str] = []
    divergence = str(signal.get("divergence") or "none")
    if divergence == "rsi":
        parts.append("底背离（RSI）")
    elif divergence == "macd":
        parts.append("底背离（MACD）")
    try:
        if float(signal.get("failed_breakdown") or 0.0) >= 0.5:
            parts.append("跌破前低后收回（假破）")
        if float(signal.get("higher_low") or 0.0) >= 0.5:
            parts.append("摆动低点抬高")
    except (TypeError, ValueError):
        pass
    return "、".join(parts) if parts else "无明显结构信号"


def _mtf_text(signal: dict[str, Any]) -> str:
    """高一级周期方向的一行摘要（日线看周线，周线由日线重采样）。"""
    direction = str(signal.get("mtf_dir") or "none")
    label = str(signal.get("mtf_label") or "高周期")
    if direction == "up":
        text = f"{label} EMA20/50 多头排列"
    elif direction == "down":
        text = f"{label} EMA20/50 空头排列"
    else:
        return "无高周期数据（周期过长或历史太短），本项不参与判断"
    try:
        if float(signal.get("mtf_conflict") or 0.0) >= 0.5:
            text += "，与本单方向相反（逆风）"
        elif str(signal.get("direction") or "none") != "none":
            text += "，与本单方向一致（顺风）"
    except (TypeError, ValueError):
        pass
    return text


def _pct_signed(value: Any) -> str:
    """带正负号的小数百分比（乖离看方向）。"""
    if value is None:
        return "—"
    try:
        return f"{float(value) * 100:+.2f}%"
    except (TypeError, ValueError):
        return "—"


def _pct_point(value: Any) -> str:
    """已经是百分点的字段（dist_high52 / dist_low52）直接加 %。"""
    if value is None:
        return "—"
    try:
        return f"{float(value):.2f}%"
    except (TypeError, ValueError):
        return "—"
