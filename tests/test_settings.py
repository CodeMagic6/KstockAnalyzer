"""界面设置读写测试：白名单、密钥保持、标的池解析与 local.yaml 覆盖。"""

from __future__ import annotations

import pytest

from kstock import config as config_module
from kstock.config import DEFAULTS, load_config, save_settings, settings_view


@pytest.fixture()
def local_path(monkeypatch, tmp_path):
    """把覆盖文件指到临时目录，避免污染仓库里的 config/local.yaml。"""
    path = tmp_path / "local.yaml"
    monkeypatch.setattr(config_module, "USER_CONFIG_PATH", path)
    return path


def test_save_then_load_overrides(local_path) -> None:
    save_settings({"scan": {"min_score": 72, "max_workers": 6, "lookback": "400"}})
    assert local_path.exists()
    merged = load_config()
    assert merged["scan"]["min_score"] == 72
    assert merged["scan"]["max_workers"] == 6
    # 字符串数字要能转成 int，没动的字段保持默认
    assert merged["scan"]["lookback"] == 400
    assert merged["scan"]["sl_atr"] == DEFAULTS["scan"]["sl_atr"]


def test_secret_kept_when_blank(local_path) -> None:
    save_settings({"llm": {"enabled": True, "api_key": "sk-secret"}})
    # 界面再次保存时密钥留空 = 不修改
    save_settings({"llm": {"enabled": True, "api_key": ""}})
    merged = load_config()
    assert merged["llm"]["api_key"] == "sk-secret"

    view = settings_view(merged)
    assert view["llm"]["api_key"] == ""
    assert view["llm"]["has_api_key"] is True


def test_email_settings(local_path) -> None:
    save_settings(
        {
            "alerts": {
                "enabled": True,
                "min_score": 75,
                "email": {
                    "enabled": True,
                    "smtp_host": "smtp.qq.com",
                    "smtp_port": "465",
                    "use_ssl": "true",
                    "to_addrs": "a@x.com, b@y.com",
                    "password": "pwd",
                },
            }
        }
    )
    merged = load_config()
    email = merged["alerts"]["email"]
    assert merged["alerts"]["enabled"] is True and merged["alerts"]["min_score"] == 75
    assert email["to_addrs"] == ["a@x.com", "b@y.com"]
    assert email["smtp_port"] == 465 and email["use_ssl"] is True

    view = settings_view(merged)["alerts"]["email"]
    assert view["has_password"] is True
    assert view["password"] == ""


def test_universe_lines_roundtrip(local_path) -> None:
    save_settings(
        {
            "universe": {
                "crypto": ["BTC/USDT 比特币", "ETH/USDT"],
                "us": ["AAPL Apple Inc."],
            }
        }
    )
    merged = load_config()
    crypto = merged["universe"]["crypto"]
    assert crypto[0] == {"symbol": "BTC/USDT", "name": "比特币", "source": "ccxt"}
    # 名称省略时用代码兜底，数据源按市场默认（加密 ccxt / 其余 yfinance）
    assert crypto[1]["name"] == "ETH/USDT" and crypto[1]["source"] == "ccxt"
    assert merged["universe"]["us"][0]["source"] == "yfinance"

    view = settings_view(merged)["universe"]
    assert "BTC/USDT 比特币" in view["crypto"]
    assert view["us"] == ["AAPL Apple Inc."]


def test_invalid_values_rejected(local_path) -> None:
    with pytest.raises(ValueError):
        save_settings({"scan": {"lookback": "abc"}})
    with pytest.raises(ValueError):
        save_settings({"universe": {"hk": ["0700"]}})
    with pytest.raises(ValueError):
        save_settings({})


def test_phase_risk_roundtrip(local_path) -> None:
    save_settings({"phase_risk": {"trend": {"sl_atr": 2.5, "tp_atr": 5.0, "score_bonus": 5}}})
    merged = load_config()
    assert merged["scan"]["phase_risk"]["trend"]["sl_atr"] == 2.5
    assert merged["scan"]["phase_risk"]["trend"]["tp_atr"] == 5.0
    assert merged["scan"]["phase_risk"]["trend"]["score_bonus"] == 5
    # 只改 trend，其它阶段保持默认
    assert merged["scan"]["phase_risk"]["base"]["sl_atr"] == DEFAULTS["scan"]["phase_risk"]["base"]["sl_atr"]

    view = settings_view(merged)["phase_risk"]
    assert view["trend"]["sl_atr"] == 2.5
    assert view["extended"]["tp_atr"] == DEFAULTS["scan"]["phase_risk"]["extended"]["tp_atr"]


def test_channel_settings_roundtrip(local_path) -> None:
    save_settings(
        {
            "alerts": {
                "enabled": True,
                "wecom": {"enabled": True, "webhook": "https://wecom.example/x"},
                "serverchan": {"enabled": True, "send_key": "SCT1"},
                "webhook": {"enabled": False, "url": "http://127.0.0.1:9/hook"},
            }
        }
    )
    merged = load_config()
    assert merged["alerts"]["wecom"]["webhook"] == "https://wecom.example/x"
    assert merged["alerts"]["serverchan"]["send_key"] == "SCT1"
    view = settings_view(merged)["channels"]
    assert view["wecom"]["configured"] is True
    assert view["webhook"]["url"] == "http://127.0.0.1:9/hook"
    # 留空不覆盖已有地址
    save_settings({"alerts": {"wecom": {"enabled": True, "webhook": ""}}})
    assert load_config()["alerts"]["wecom"]["webhook"] == "https://wecom.example/x"


def test_unknown_keys_ignored(local_path) -> None:
    save_settings({"scan": {"lookback": 300, "evil": "rm -rf"}})
    merged = load_config()
    assert merged["scan"]["lookback"] == 300
    assert "evil" not in merged["scan"]
