"""T+N 跟踪的判定规则测试：用合成行情覆盖止盈/止损/同根双触/未到期。"""

from __future__ import annotations

import pandas as pd

from kstock.tracking import HORIZONS, evaluate_horizon, track_records


def make_bars(rows: list[tuple[float, float, float, float]], start: str = "2024-01-01") -> pd.DataFrame:
    """由 (开, 高, 低, 收) 序列构造行情，方便精确控制 high/low 触发。"""
    index = pd.date_range(start, periods=len(rows), freq="D")
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=index)
    df["volume"] = 1000.0
    return df


def make_record(
    symbol: str,
    direction: str,
    *,
    price: float = 100.0,
    stop_loss: float | None = 95.0,
    take_profit: float | None = 110.0,
    phase: str = "breakout",
    phase_label: str = "突破初期",
    asset_class: str = "equity",
    timeframe: str = "1d",
    created_at: str = "2023-12-31T00:00:00+00:00",
    atr: float = 2.0,
) -> dict:
    return {
        "symbol": symbol,
        "name": symbol,
        "asset_class": asset_class,
        "timeframe": timeframe,
        "direction": direction,
        "score": 80.0,
        "phase": phase,
        "phase_label": phase_label,
        "regime": "trend_up",
        "price": price,
        "stop_loss": stop_loss,
        "take_profit": take_profit,
        "atr": atr,
        "created_at": created_at,
    }


def test_long_take_profit_first() -> None:
    bars = make_bars(
        [
            (100, 112, 99, 110),
            (110, 111, 108, 109),
            (109, 110, 107, 108),
            (108, 109, 106, 107),
            (107, 108, 105, 106),
        ]
    )
    result = evaluate_horizon("long", 100.0, 95.0, 110.0, 2.0, bars, 5)
    assert result.status == "tp"
    assert result.exit_price == 110.0
    assert result.return_pct == 10.0
    assert result.mfe_pct == 12.0
    assert result.mae_pct == -1.0
    assert result.mfe_atr == 6.0  # 12% * 100 / ATR 2
    assert result.same_bar is False


def test_long_stop_loss_first() -> None:
    bars = make_bars(
        [
            (100, 101, 94, 96),
            (96, 111, 95, 110),
            (110, 112, 109, 111),
            (111, 113, 110, 112),
            (112, 114, 111, 113),
        ]
    )
    result = evaluate_horizon("long", 100.0, 95.0, 110.0, 2.0, bars, 5)
    assert result.status == "sl"
    assert result.return_pct == -5.0
    assert round(result.mfe_pct, 2) == 14.0


def test_same_bar_counts_stop_first() -> None:
    bars = make_bars([(100, 112, 94, 100)] * 5)
    result = evaluate_horizon("long", 100.0, 95.0, 110.0, 2.0, bars, 5)
    assert result.status == "sl"
    assert result.same_bar is True
    assert result.return_pct == -5.0


def test_short_side_is_mirrored() -> None:
    bars = make_bars(
        [
            (100, 101, 89, 90),
            (90, 92, 88, 89),
            (89, 91, 87, 88),
            (88, 90, 86, 87),
            (87, 89, 85, 86),
        ]
    )
    result = evaluate_horizon("short", 100.0, 105.0, 90.0, 2.0, bars, 5)
    assert result.status == "tp"
    assert result.return_pct == 10.0
    assert round(result.mfe_pct, 2) == 15.0  # 窗口内最低 85，最大有利波动 15%
    assert result.mae_pct == -1.0


def test_timeout_when_no_level_touched() -> None:
    bars = make_bars([(100, 101, 99, 100)] * 5)
    result = evaluate_horizon("long", 100.0, 95.0, 110.0, 2.0, bars, 5)
    assert result.status == "timeout"
    assert result.return_pct == 0.0
    assert result.bars == 5


def test_partial_bars_marked_open() -> None:
    bars = make_bars([(100, 101, 99, 100)] * 3)
    result = evaluate_horizon("long", 100.0, 95.0, 110.0, 2.0, bars, 5)
    assert result.status == "open"
    assert result.bars == 3


def test_track_records_pending_without_future_bars() -> None:
    bars = make_bars([(100, 101, 99, 100)] * 3, start="2024-01-01")
    records = [make_record("AAA", "long", created_at="2024-02-01T00:00:00+00:00")]
    result = track_records(records, lambda symbol, tf: bars)
    detail = result["records"][0]
    assert detail["status"] == "pending"
    assert detail["bars_after"] == 0
    assert {r["status"] for r in detail["results"]} == {"pending"}


def test_entry_bar_alignment_skips_signal_day() -> None:
    rows = [(100, 101, 99, 100)] * 3 + [
        (100, 111, 99, 110),
        (110, 111, 109, 110),
        (110, 111, 109, 110),
    ]
    bars = make_bars(rows, start="2024-01-01")
    # 信号在 01-03 盘中生成，入场从 01-04 这根开始算
    records = [make_record("AAA", "long", created_at="2024-01-03T12:00:00+00:00")]
    result = track_records(records, lambda symbol, tf: bars, horizons=(5,))
    detail = result["records"][0]
    assert detail["entry_time"].startswith("2024-01-03")
    assert detail["bars_after"] == 3
    assert detail["results"][0]["status"] == "tp"
    assert detail["results"][0]["bars"] == 3
    assert detail["status"] == "running"


def test_signal_bar_itself_is_not_counted() -> None:
    rows = [(100, 120, 90, 100)] * 3 + [(100, 101, 99, 100)] * 2
    bars = make_bars(rows)
    # created_at 正好等于信号那根 K 线的时间戳，入场从下一根算起
    records = [make_record("AAA", "long", created_at="2024-01-03T00:00:00+00:00")]
    result = track_records(records, lambda symbol, tf: bars, horizons=(5,))
    detail = result["records"][0]
    assert detail["entry_time"].startswith("2024-01-03")
    assert detail["bars_after"] == 2
    assert detail["results"][0]["status"] == "open"


def test_excursions_are_clamped_to_zero() -> None:
    # 多单入场后一路下跌，最大有利波动应记 0，而不是负数
    bars = make_bars([(95, 96, 90, 91), (91, 92, 88, 89)])
    result = evaluate_horizon("long", 100.0, 80.0, 130.0, 2.0, bars, 5)
    assert result.mfe_pct == 0.0
    assert round(result.mae_pct, 2) == -12.0


def test_stats_group_by_phase_and_direction() -> None:
    win = make_bars([(100, 112, 99, 110)] * 6)
    lose = make_bars([(100, 101, 94, 96)] * 6)
    frames = {"WIN": win, "LOSE": lose}
    records = [
        make_record("WIN", "long", phase="breakout", phase_label="突破初期"),
        make_record("LOSE", "long", phase="extended", phase_label="趋势末段"),
    ]
    result = track_records(records, lambda symbol, tf: frames[symbol], horizons=(5,))
    table = result["stats"][0]
    assert table["horizon"] == 5
    assert table["overall"]["count"] == 2
    assert table["overall"]["decided"] == 2
    assert table["overall"]["tp"] == 1
    assert table["overall"]["sl"] == 1
    assert table["overall"]["tp_rate"] == 50.0
    assert table["overall"]["avg_return"] == 2.5  # (+10% -5%) / 2

    by_phase = {row["key"]: row for row in table["groups"]["phase_label"]}
    assert by_phase["突破初期"]["tp_rate"] == 100.0
    assert by_phase["趋势末段"]["tp_rate"] == 0.0
    assert by_phase["突破初期"]["avg_mfe"] == 12.0


def test_fetch_failure_marks_no_data() -> None:
    def boom(symbol: str, tf: str) -> pd.DataFrame:
        raise RuntimeError("数据源超时")

    records = [make_record("AAA", "long")]
    result = track_records(records, boom)
    assert result["records"][0]["status"] == "no_data"
    assert result["errors"][0]["symbol"] == "AAA"
    assert result["summary"]["no_data"] == 1


def test_default_horizons_are_five_ten_twenty() -> None:
    assert HORIZONS == (5, 10, 20)
