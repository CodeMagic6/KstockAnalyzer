"""命令行入口：kstock scan / kstock list。"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .config import load_config
from .core.catalog import available_markets, load_instruments
from .journal import append_signals
from .scan import ScanReport, scan_market

_DIRECTION_LABEL = {"long": "做多", "short": "做空", "none": "观望"}
_REGIME_LABEL = {
    "trend_up": "上升趋势",
    "trend_down": "下降趋势",
    "range": "震荡",
    "high_vol": "高波动",
}


def _print_table(report: ScanReport, top: int) -> None:
    header = (
        f"{'市场':<8} {'标的':<10} {'名称':<12} {'方向':<6} {'分数':>6} "
        f"{'状态':<10} {'价格':>12} {'止损':>12} {'止盈':>12} {'RR':>5}"
    )
    print(header)
    print("-" * 110)
    for signal in report.sorted_signals()[:top]:
        print(
            f"{signal.asset_class:<8} {signal.symbol:<10} {signal.name:<12} "
            f"{_DIRECTION_LABEL.get(signal.direction, signal.direction):<6} "
            f"{signal.score:>6.1f} "
            f"{_REGIME_LABEL.get(signal.regime, signal.regime):<10} "
            f"{signal.price:>12.4f} {signal.stop_loss:>12.4f} {signal.take_profit:>12.4f} "
            f"{signal.risk_reward:>5.2f}"
        )


def _print_detail(report: ScanReport) -> None:
    for signal in report.sorted_signals():
        if not signal.is_actionable:
            continue
        print(f"\n[{signal.symbol}] {signal.name} {signal.direction} 分数 {signal.score}")
        for reason in signal.reasons:
            print(f"  - {reason}")


def _cmd_scan(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    if args.min_score is not None:
        config.setdefault("scan", {})["min_score"] = args.min_score

    report = scan_market(market=args.market, timeframe=args.timeframe, config=config)

    if args.format == "json":
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        _print_table(report, args.top)
        if args.detail:
            _print_detail(report)
        print(
            f"\n扫描 {len(report.signals) + len(report.errors)} 个标的："
            f"成功 {len(report.signals)}，失败 {len(report.errors)}，"
            f"可交易信号 {len(report.actionable)}"
        )
        for error in report.errors:
            print(f"  ! {error['symbol']}: {error['error']}", file=sys.stderr)

    if args.save:
        path = append_signals(report.actionable)
        if path:
            print(f"\n已写入信号账本: {path}")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    for market in available_markets():
        instruments = load_instruments(config, market)
        symbols = ", ".join(item.symbol for item in instruments)
        print(f"{market:<8} {len(instruments):>2} 个标的: {symbols}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kstock", description="跨资产规则化扫描与信号引擎")
    parser.add_argument("--config", help="自定义 YAML 配置路径")

    sub = parser.add_subparsers(dest="command", required=True)

    scan = sub.add_parser("scan", help="扫描市场并输出信号")
    scan.add_argument("--market", default="all", help="us/futures/forex/crypto/all")
    scan.add_argument(
        "--timeframe",
        default=None,
        help="1d/4h/1h/30m/15m/1wk/1mo/1y（周线/月线/年线为更大级别波段）",
    )
    scan.add_argument("--top", type=int, default=20, help="表格展示条数")
    scan.add_argument("--min-score", type=float, default=None, help="覆盖配置里的分数门槛")
    scan.add_argument("--format", choices=["table", "json"], default="table")
    scan.add_argument("--detail", action="store_true", help="打印信号理由")
    scan.add_argument("--save", action="store_true", help="写入 journal 信号账本")
    scan.set_defaults(func=_cmd_scan)

    listing = sub.add_parser("list", help="列出各市场标的池")
    listing.set_defaults(func=_cmd_list)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    func: Any = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return 1
    return int(func(args))


if __name__ == "__main__":
    raise SystemExit(main())
