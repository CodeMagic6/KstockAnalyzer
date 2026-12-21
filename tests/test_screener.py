"""条件筛选器测试：数值条件、字符串条件、中文别名与非法表达式拒绝。"""

from __future__ import annotations

import pytest

from kstock.scan.screener import FIELDS, ScreenerError, evaluate_expression

ROWS = [
    {
        "symbol": "AAA",
        "kdj_k": 25.0,
        "volume_ratio": 2.5,
        "low20_break": 1.0,
        "phase": "breakout",
        "direction": "long",
        "score": 80.0,
    },
    {
        "symbol": "BBB",
        "kdj_k": 55.0,
        "volume_ratio": 1.0,
        "low20_break": 0.0,
        "phase": "trend",
        "direction": "short",
        "score": 70.0,
    },
]


def test_numeric_condition() -> None:
    result = evaluate_expression("kdj_k < 30 and volume_ratio > 2 and low20_break == 1", ROWS)
    assert [row["symbol"] for row in result] == ["AAA"]


def test_string_condition() -> None:
    result = evaluate_expression('phase == "trend" or direction == "long"', ROWS)
    assert [row["symbol"] for row in result] == ["AAA", "BBB"]


def test_chinese_alias() -> None:
    assert [row["symbol"] for row in evaluate_expression("量比 > 2", ROWS)] == ["AAA"]


def test_empty_expression_returns_all() -> None:
    assert len(evaluate_expression("   ", ROWS)) == 2


def test_fields_reference_not_empty() -> None:
    assert "kdj_k" in FIELDS and "volume_ratio" in FIELDS


@pytest.mark.parametrize(
    "expression",
    [
        "__import__('os').system('dir')",
        "open('x')",
        "pe < 20",
        "kdj_k <",
    ],
)
def test_rejects_invalid_expression(expression: str) -> None:
    with pytest.raises(ScreenerError):
        evaluate_expression(expression, ROWS)
