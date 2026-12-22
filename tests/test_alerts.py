"""告警推送测试：过滤、去重、失败处理与邮件内容，不发真实邮件。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from kstock import alerts as alerts_module
from kstock.alerts import (
    AlertMessage,
    EmailChannel,
    Notifier,
    ServerChanChannel,
    WebhookChannel,
    WeComChannel,
    build_message,
    build_notifier,
)


class FakeChannel:
    """记录被发出的消息，代替真实 SMTP。"""

    name = "fake"

    def __init__(self) -> None:
        self.messages: list[AlertMessage] = []

    def send(self, message: AlertMessage) -> None:
        self.messages.append(message)

    def describe(self) -> dict:
        return {"configured": True}


class BrokenChannel:
    name = "broken"

    def send(self, message: AlertMessage) -> None:
        raise RuntimeError("网络不通")

    def describe(self) -> dict:
        return {"configured": True}


def make_signal(
    symbol: str = "AAA",
    *,
    score: float = 80.0,
    direction: str = "long",
    timeframe: str = "1d",
    phase: str = "breakout",
    phase_label: str = "突破初期",
) -> dict:
    return {
        "symbol": symbol,
        "name": "测试标的",
        "asset_class": "equity",
        "timeframe": timeframe,
        "direction": direction,
        "score": score,
        "price": 100.0,
        "stop_loss": 95.0,
        "take_profit": 110.0,
        "risk_reward": 1.67,
        "regime": "trend_up",
        "adx": 30.0,
        "atr_pct": 0.02,
        "rsi": 55.0,
        "phase": phase,
        "phase_label": phase_label,
    }


def make_notifier(tmp_path, channels=None, **kwargs) -> Notifier:
    return Notifier(
        channels if channels is not None else [FakeChannel()],
        min_score=kwargs.pop("min_score", 70.0),
        dedupe_hours=kwargs.pop("dedupe_hours", 12.0),
        max_per_message=kwargs.pop("max_per_message", 20),
        state_path=tmp_path / "alert-state.json",
    )


def test_filter_skips_low_score_and_no_direction(tmp_path) -> None:
    notifier = make_notifier(tmp_path)
    signals = [
        make_signal("LOW", score=60.0),
        make_signal("NONE", direction="none"),
        make_signal("OK", score=85.0),
    ]
    fresh = notifier.filter_signals(signals)
    assert [s["symbol"] for s in fresh] == ["OK"]


def test_push_sends_once_within_dedupe_window(tmp_path) -> None:
    channel = FakeChannel()
    notifier = make_notifier(tmp_path, [channel])
    signals = [make_signal("AAA")]

    first = notifier.push(signals)
    assert first["sent"] == 1
    assert first["deduped"] == 0
    assert "已推送 1 条" in first["message"]

    second = notifier.push(signals)
    assert second["sent"] == 0
    assert second["deduped"] == 1
    assert len(channel.messages) == 1


def test_same_symbol_other_timeframe_is_new(tmp_path) -> None:
    channel = FakeChannel()
    notifier = make_notifier(tmp_path, [channel])
    notifier.push([make_signal("AAA", timeframe="1d")])
    result = notifier.push([make_signal("AAA", timeframe="1wk")])
    assert result["sent"] == 1
    assert len(channel.messages) == 2


def test_dedupe_window_expires(tmp_path) -> None:
    channel = FakeChannel()
    notifier = make_notifier(tmp_path, [channel])
    old = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    (tmp_path / "alert-state.json").write_text(
        json.dumps({"AAA|1d|long|breakout": old}), encoding="utf-8"
    )
    result = notifier.push([make_signal("AAA")])
    assert result["sent"] == 1


def test_broken_channel_keeps_signal_for_retry(tmp_path) -> None:
    channel = FakeChannel()
    notifier = make_notifier(tmp_path, [BrokenChannel(), channel])
    broken = notifier.push([make_signal("AAA")])
    # 一个渠道失败、另一个成功时仍算推送成功
    assert broken["sent"] == 1
    assert broken["channels"] == ["fake"]
    assert broken["errors"]

    only_broken = make_notifier(tmp_path, [BrokenChannel()])
    (tmp_path / "alert-state.json").unlink()
    failed = only_broken.push([make_signal("AAA")])
    assert failed["sent"] == 0
    assert "推送失败" in failed["message"]
    assert not (tmp_path / "alert-state.json").exists()  # 失败不写去重状态，下次还能重试


def test_max_per_message_throttles(tmp_path) -> None:
    channel = FakeChannel()
    notifier = make_notifier(tmp_path, [channel], max_per_message=3)
    signals = [make_signal(f"S{i}", score=90 - i) for i in range(5)]
    result = notifier.push(signals)
    assert result["sent"] == 3
    assert result["throttled"] == 2
    body = channel.messages[0].body
    assert "本次共 5 个" in body
    assert "S0" in body and "S2" in body
    assert "S4" not in body


def test_message_contains_actionable_fields() -> None:
    message = build_message([make_signal("SI=F", direction="short")], total=1, reason="扫描完成")
    assert message.subject == "[KStock] 1 个新信号 · 1d"
    assert "做空" in message.body
    assert "突破初期" in message.body
    assert "止损 95.00" in message.body
    assert "不构成投资建议" in message.body


def test_disabled_notifier_reports_hint(tmp_path) -> None:
    notifier = build_notifier({}, state_path=tmp_path / "state.json")
    assert notifier.enabled is False
    result = notifier.push([make_signal("AAA")])
    assert result["sent"] == 0
    assert "告警未启用" in result["message"]
    assert notifier.send_test()["sent"] == 0


def test_build_notifier_reads_email_config(tmp_path) -> None:
    config = {
        "alerts": {
            "enabled": True,
            "min_score": 75,
            "dedupe_hours": 6,
            "email": {
                "enabled": True,
                "smtp_host": "smtp.example.com",
                "smtp_port": 465,
                "username": "bot@example.com",
                "password": "secret",
                "to_addrs": ["me@example.com"],
            },
        }
    }
    notifier = build_notifier(config, state_path=tmp_path / "state.json")
    assert notifier.enabled is True
    assert notifier.min_score == 75.0
    assert notifier.dedupe_hours == 6.0
    info = notifier.describe()
    assert info["channels"][0]["name"] == "email"
    assert info["channels"][0]["to"] == ["me@example.com"]
    assert info["channels"][0]["configured"] is True


def test_email_channel_requires_config() -> None:
    channel = EmailChannel(smtp_host="")
    assert channel.configured is False
    with pytest.raises(RuntimeError):
        channel.send(AlertMessage(subject="x", body="y"))


def test_send_test_does_not_write_dedupe_state(tmp_path) -> None:
    channel = FakeChannel()
    notifier = make_notifier(tmp_path, [channel])
    result = notifier.send_test()
    assert result["sent"] == 1
    assert channel.messages[0].subject == "[KStock] 告警测试"
    assert not (tmp_path / "alert-state.json").exists()


def _patch_post(monkeypatch, response: str) -> list[dict]:
    calls: list[dict] = []

    def fake(url: str, *, json_body=None, form=None, timeout: float = 15.0) -> str:
        calls.append({"url": url, "json": json_body, "form": form})
        return response

    monkeypatch.setattr(alerts_module, "_http_post", fake)
    return calls


def test_wecom_channel_sends_markdown(monkeypatch) -> None:
    calls = _patch_post(monkeypatch, '{"errcode":0,"errmsg":"ok"}')
    channel = WeComChannel(webhook="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k")
    channel.send(AlertMessage(subject="[KStock] 1 个新信号", body="AAA 做多 80 分"))

    assert channel.configured is True
    assert calls[0]["url"].endswith("key=k")
    assert calls[0]["json"]["msgtype"] == "markdown"
    content = calls[0]["json"]["markdown"]["content"]
    assert "[KStock] 1 个新信号" in content and "AAA 做多 80 分" in content


def test_wecom_error_code_raises(monkeypatch) -> None:
    _patch_post(monkeypatch, '{"errcode":93000,"errmsg":"invalid webhook url"}')
    with pytest.raises(RuntimeError, match="93000"):
        WeComChannel(webhook="https://qyapi.weixin.qq.com/x").send(AlertMessage("s", "b"))


def test_serverchan_supports_both_key_styles(monkeypatch) -> None:
    calls = _patch_post(monkeypatch, '{"code":0,"message":""}')
    ServerChanChannel(send_key="SCT123abc").send(AlertMessage("标题", "正文"))
    assert calls[0]["url"] == "https://sctapi.ftqq.com/SCT123abc.send"
    assert calls[0]["form"] == {"title": "标题", "desp": "正文"}

    calls.clear()
    ServerChanChannel(send_key="sctp9876tTOKEN").send(AlertMessage("t", "d"))
    assert calls[0]["url"] == "https://9876.push.ft07.com/send/TOKEN.send"


def test_serverchan_error_code_raises(monkeypatch) -> None:
    _patch_post(monkeypatch, '{"code":40001,"message":"bad key"}')
    with pytest.raises(RuntimeError, match="40001"):
        ServerChanChannel(send_key="SCT1").send(AlertMessage("s", "b"))


def test_webhook_channel_payload(monkeypatch) -> None:
    calls = _patch_post(monkeypatch, "{}")
    WebhookChannel(url="http://127.0.0.1:9/hook").send(AlertMessage("标题", "正文"))
    body = calls[0]["json"]
    assert body["source"] == "kstock"
    assert body["title"] == "标题" and body["content"] == "正文"
    assert "sent_at" in body


def test_build_notifier_includes_enabled_channels(tmp_path) -> None:
    config = {
        "alerts": {
            "enabled": True,
            "wecom": {"enabled": True, "webhook": "https://wecom.example/x"},
            "serverchan": {"enabled": True, "send_key": "SCT1"},
            "webhook": {"enabled": True, "url": "http://127.0.0.1:9/hook"},
        }
    }
    notifier = build_notifier(config, state_path=tmp_path / "state.json")
    assert [channel.name for channel in notifier.channels] == ["wecom", "serverchan", "webhook"]
    info = notifier.describe()
    assert {item["name"] for item in info["channels"]} == {"wecom", "serverchan", "webhook"}
    assert all(item["configured"] for item in info["channels"])


def test_master_switch_off_keeps_channels_empty(tmp_path) -> None:
    config = {
        "alerts": {
            "enabled": False,
            "wecom": {"enabled": True, "webhook": "https://wecom.example/x"},
            "webhook": {"enabled": True, "url": "http://127.0.0.1:9/hook"},
        }
    }
    notifier = build_notifier(config, state_path=tmp_path / "state.json")
    assert notifier.enabled is False
    assert notifier.channels == []


def test_unconfigured_channel_is_skipped(tmp_path) -> None:
    config = {
        "alerts": {
            "enabled": True,
            "wecom": {"enabled": True, "webhook": "   "},
            "serverchan": {"enabled": False, "send_key": "SCT1"},
        }
    }
    notifier = build_notifier(config, state_path=tmp_path / "state.json")
    assert notifier.channels == []
