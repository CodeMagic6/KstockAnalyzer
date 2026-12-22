"""界面设置读写测试：白名单、密钥保持、标的池解析与 local.yaml 覆盖。"""

from __future__ import annotations

import pytest
import yaml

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


def test_cache_switch_roundtrip(local_path) -> None:
    """行情缓存开关：写进 local.yaml 后能读回，视图里也带上。"""
    save_settings({"cache": {"enabled": False}})
    merged = load_config()
    assert merged["cache"]["enabled"] is False
    # 只关开关时，目录与有效期保持默认
    assert merged["cache"]["ttl_minutes"]["1d"] == DEFAULTS["cache"]["ttl_minutes"]["1d"]
    assert settings_view(merged)["cache"]["enabled"] is False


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
    # 潜在反转阶段有独立风控，且默认止损比全局更宽
    assert view["reversal"]["sl_atr"] == DEFAULTS["scan"]["phase_risk"]["reversal"]["sl_atr"]
    assert view["reversal"]["tp_atr"] == 3.0


def test_auto_push_flag_roundtrip(local_path) -> None:
    """总开关与「扫描完自动推送」是两个独立开关。"""
    assert DEFAULTS["alerts"]["auto_push"] is True
    save_settings({"alerts": {"enabled": True, "auto_push": False}})
    merged = load_config()
    assert merged["alerts"]["enabled"] is True
    assert merged["alerts"]["auto_push"] is False
    view = settings_view(merged)["alerts"]
    assert view["enabled"] is True and view["auto_push"] is False


def test_reversal_bar_confirm_roundtrip(local_path) -> None:
    """反转相关的两个开关：默认都关，能单独保存。"""
    assert DEFAULTS["scan"]["reversal_bar_confirm"] is False
    assert DEFAULTS["scan"]["reversal_both_sides"] is False
    save_settings({"scan": {"reversal_bar_confirm": True, "reversal_both_sides": True}})
    merged = load_config()
    assert merged["scan"]["reversal_bar_confirm"] is True
    assert merged["scan"]["reversal_both_sides"] is True
    assert settings_view(merged)["scan"]["reversal_both_sides"] is True


def test_alert_phase_filter_roundtrip(local_path) -> None:
    """告警只推选中阶段；留空表示全部。"""
    save_settings({"alerts": {"phases": ["reversal", "base"]}})
    merged = load_config()
    assert merged["alerts"]["phases"] == ["reversal", "base"]
    assert settings_view(merged)["alerts"]["phases"] == ["reversal", "base"]

    # 传空列表 = 取消过滤，回到全部
    save_settings({"alerts": {"phases": []}})
    assert load_config()["alerts"]["phases"] == []


def test_save_keeps_previous_version_as_backup(local_path) -> None:
    """保存前留一份 .bak，误覆盖时能回滚。"""
    save_settings({"scan": {"min_score": 66.0}})
    save_settings({"scan": {"min_score": 72.0}})
    backup = local_path.with_suffix(".yaml.bak")
    assert backup.exists()
    restored = yaml.safe_load(backup.read_text(encoding="utf-8"))
    assert restored["scan"]["min_score"] == 66.0


def test_unknown_keys_ignored(local_path) -> None:
    save_settings({"scan": {"lookback": 300, "evil": "rm -rf"}})
    merged = load_config()
    assert merged["scan"]["lookback"] == 300
    assert "evil" not in merged["scan"]
