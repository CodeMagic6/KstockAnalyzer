"""LLM 复核层测试：提示词事实、缓存、错误映射，不发起真实网络请求。"""

from __future__ import annotations

import pytest

from kstock.llm import LLMError, LLMReviewer, build_reviewer, cache_key, format_facts


def make_signal(**overrides) -> dict:
    signal = {
        "symbol": "EURUSD=X",
        "name": "欧元/美元",
        "asset_class": "forex",
        "timeframe": "1d",
        "direction": "short",
        "score": 94.2,
        "price": 1.0731,
        "stop_loss": 1.0802,
        "take_profit": 1.0578,
        "risk_reward": 1.67,
        "regime": "trend_down",
        "adx": 52.1,
        "atr_pct": 0.0068,
        "rsi": 32.3,
        "volume_ratio": 1.0,
        "kdj_k": 18.0,
        "kdj_d": 25.0,
        "kdj_j": 4.0,
        "chg_5": -0.012,
        "chg_20": -0.045,
        "dist_high52": 3.2,
        "dist_low52": 12.5,
        "high20_break": 0.0,
        "low20_break": 1.0,
        "range_pos": 0.12,
        "bias_fast": -0.11,
        "phase": "trend",
        "phase_label": "趋势中段",
        "phase_score": 78.0,
        "phase_note": "趋势成立但偏离 EMA50 较大",
        "reasons": ["下降趋势，顺势做空", "ADX 52.1 且均线空头"],
    }
    signal.update(overrides)
    return signal


def fake_transport(content: str = "复核结果", tokens: int = 123):
    calls: list[list[dict[str, str]]] = []

    def transport(messages):
        calls.append(messages)
        return {"choices": [{"message": {"content": content}}], "usage": {"total_tokens": tokens}}

    transport.calls = calls  # type: ignore[attr-defined]
    return transport


def make_reviewer(transport=None, **kwargs) -> LLMReviewer:
    return LLMReviewer(
        enabled=True,
        api_key="test-key",
        model="test-model",
        transport=transport or fake_transport(),
        **kwargs,
    )


def test_disabled_without_key_reports_hint() -> None:
    reviewer = LLMReviewer(enabled=True, api_key="")
    assert reviewer.status()["enabled"] is False
    assert "KSTOCK_LLM_API_KEY" in reviewer.status()["reason"]
    with pytest.raises(LLMError):
        reviewer.review(make_signal())


def test_facts_contain_key_numbers() -> None:
    facts = format_facts(make_signal())
    assert "做空" in facts
    assert "趋势中段" in facts
    assert "下降趋势" in facts
    assert "止损：1.0802" in facts
    assert "近 5 根涨跌：-1.20%" in facts  # 小数转百分比
    assert "距 52 周高：3.20%" in facts  # 本就是百分点，不能再乘 100
    assert "320.00%" not in facts
    assert "ADX 52.1 且均线空头" in facts
    # 区间位置与短线乖离要进事实清单，模型才不会把「贴前低」误读成趋势中段
    assert "区间位置：12.00%" in facts
    assert "短线乖离（相对 EMA 快线）：-11.00%" in facts
    assert "不是字段缺失" in facts


def test_review_is_cached_per_signal_snapshot() -> None:
    transport = fake_transport()
    reviewer = make_reviewer(transport)
    signal = make_signal()
    first = reviewer.review(signal)
    second = reviewer.review(dict(signal))
    assert first.cached is False
    assert second.cached is True
    assert second.text == first.text
    assert len(transport.calls) == 1  # type: ignore[attr-defined]
    assert first.tokens == 123


def test_cache_key_changes_with_price_and_direction() -> None:
    base = cache_key(make_signal())
    assert base != cache_key(make_signal(price=1.0800))
    assert base != cache_key(make_signal(direction="long"))

    transport = fake_transport()
    reviewer = make_reviewer(transport)
    reviewer.review(make_signal())
    reviewer.review(make_signal(price=1.0800))
    assert len(transport.calls) == 2  # type: ignore[attr-defined]


def test_malformed_response_raises() -> None:
    reviewer = make_reviewer(transport=lambda messages: {"choices": []})
    with pytest.raises(LLMError):
        reviewer.review(make_signal())


def test_empty_content_raises() -> None:
    reviewer = make_reviewer(transport=lambda messages: {"choices": [{"message": {"content": "  "}}]})
    with pytest.raises(LLMError):
        reviewer.review(make_signal())


def test_transport_error_propagates() -> None:
    def boom(messages):
        raise LLMError("接口返回 HTTP 401：invalid api key")

    reviewer = make_reviewer(transport=boom)
    with pytest.raises(LLMError, match="401"):
        reviewer.review(make_signal())


def test_cache_disabled_when_minutes_zero() -> None:
    transport = fake_transport()
    reviewer = make_reviewer(transport, cache_minutes=0)
    reviewer.review(make_signal())
    reviewer.review(make_signal())
    assert len(transport.calls) == 2  # type: ignore[attr-defined]


def test_cache_ttl_follows_timeframe() -> None:
    """日线缓存 4 小时、15 分钟线只缓存 10 分钟，长周期不用重复花钱。"""
    transport = fake_transport()
    reviewer = make_reviewer(transport)

    daily = reviewer.review(make_signal(timeframe="1d"))
    assert daily.cached is False
    assert daily.expires_in == pytest.approx(240 * 60, rel=0.01)
    assert daily.generated_at

    hit = reviewer.review(make_signal(timeframe="1d"))
    assert hit.cached is True
    assert hit.expires_in is not None and hit.expires_in < 240 * 60

    quick = reviewer.review(make_signal(timeframe="15m"))
    assert quick.expires_in == pytest.approx(10 * 60, rel=0.01)
    assert len(transport.calls) == 2  # type: ignore[attr-defined]


def test_refresh_forces_new_call() -> None:
    transport = fake_transport()
    reviewer = make_reviewer(transport)
    reviewer.review(make_signal())
    refreshed = reviewer.review(make_signal(), refresh=True)
    assert refreshed.cached is False
    assert len(transport.calls) == 2  # type: ignore[attr-defined]
    # 强制刷新后，再点一次仍然走缓存
    assert reviewer.review(make_signal()).cached is True
    assert len(transport.calls) == 2  # type: ignore[attr-defined]


def test_review_payload_includes_cache_meta() -> None:
    transport = fake_transport()
    reviewer = make_reviewer(transport)
    payload = reviewer.review(make_signal()).to_dict()
    assert payload["cached"] is False
    assert payload["expires_in"] and payload["generated_at"]
    assert payload["model"] and payload["text"]


def test_build_reviewer_reads_env_key(monkeypatch) -> None:
    monkeypatch.setenv("KSTOCK_LLM_API_KEY", "env-key")
    reviewer = build_reviewer({"llm": {"enabled": True, "model": "deepseek-chat"}})
    assert reviewer.enabled is True
    assert reviewer.model == "deepseek-chat"


def test_build_reviewer_disabled_by_default() -> None:
    reviewer = build_reviewer({})
    assert reviewer.enabled is False
