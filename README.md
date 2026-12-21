# KStock Analyzer

跨资产（美股 / 加密 / 商品期货 / 外汇）规则化行情扫描与波段信号引擎。

当前进度：**步骤 1–2 最小骨架**——统一数据层 + 纯规则扫描打分，可离线测试、可对真实行情跑出信号。
后续再叠加看盘 UI、LLM 复核、告警推送与回测执行。

## 能做什么

```bash
# 列出各市场标的池
python -m kstock list

# 扫描商品期货（黄金/白银/原油/铜/天然气）
python -m kstock scan --market futures --detail

# 扫描全部市场，输出 JSON，并把可交易信号写进账本
python -m kstock scan --market all --format json --save
```

输出示例：

```
市场       标的         名称           方向         分数 状态                   价格           止损           止盈    RR
equity   META       Meta         做多       86.2 震荡             712.4600     674.0689     776.4453  1.67
equity   MSFT       Microsoft    做空       85.5 下降趋势           452.1500     475.3516     413.4807  1.67
futures  SI=F       COMEX 白银   做空       82.6 下降趋势            42.8800      45.4076      38.6674  1.67
```

## 快速开始

```bash
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"      # Windows
# source .venv/bin/activate && pip install -e ".[dev]"   # macOS / Linux

python -m kstock scan --market us --top 5 --detail
python -m pytest -q
```

可选：`pip install -e ".[mt5]"` 后可直接读 MT5 终端行情（仅 Windows）。

## 架构

```
kstock/
├── core/
│   ├── models.py        # 统一 Bar 结构、资产类别、Signal 数据模型
│   └── catalog.py       # 标的目录：市场分组 -> Instrument
├── adapters/            # 数据接入层，统一输出 normalize_ohlcv 后的表
│   ├── yahoo.py         # Yahoo chart API 直连（股票/期货/外汇/加密/指数）
│   ├── yfinance_adapter.py
│   ├── ccxt_adapter.py  # 加密全交易所，故障切换 + Yahoo 兜底
│   └── mt5_adapter.py   # MT5 终端行情（外汇/黄金/原油 CFD）
├── scan/
│   ├── factors.py       # EMA/RSI/ATR/ADX/MACD/唐奇安/量比/斜率/ATR 分位
│   ├── regime.py        # 上升趋势 / 下降趋势 / 震荡 / 高波动
│   ├── score.py         # 0~100 共振打分 + ATR 止损止盈
│   └── universe.py      # 扫描编排：单个标的失败不影响整体
├── config.py            # 配置加载与参数归一化
├── journal.py           # 信号账本（JSONL，供后续 T+N 跟踪）
└── cli.py               # kstock scan / list
config/default.yaml      # 扫描参数、打分权重、标的池
tests/                   # 28 个离线单测（合成行情，不依赖网络）
```

## 信号是怎么算出来的

1. **取数**：按标的 `source` 路由到对应适配器，统一成 `open/high/low/close/volume`。
2. **因子**：EMA20/50/200、RSI14、ATR14、ADX14、MACD、唐奇安 20 通道、量比、均线斜率、ATR 分位。
3. **Regime 判定**（顺序有意义）：
   - ADX ≥ 25 且均线多头 + 斜率为正 → `trend_up`
   - ADX ≥ 25 且均线空头 + 斜率为负 → `trend_down`
   - 无趋势但 ATR 分位 ≥ 0.85 → `high_vol`（禁止开仓）
   - 其余 → `range`（只在突破唐奇安通道时给方向）
4. **打分**：`trend 25 + momentum 15 + breakout 20 + volume 10 + macd 10 + regime 20`，权重在 `config/default.yaml` 可改。
5. **风控**：止损 = 入场 ± 1.5×ATR，止盈 = 入场 ± 2.5×ATR（RR≈1.67）；分数低于 `min_score` 自动降级为观望。

所有分数都由可复现的规则产生，**LLM 不参与打分**，后续只做复核与解释。

## 数据源与降级策略

| 市场 | 首选 | 降级 1 | 降级 2 |
|---|---|---|---|
| 美股 / 指数 | Yahoo chart API 直连 | yfinance 库 | — |
| 商品期货 | Yahoo（`GC=F`/`CL=F`…） | yfinance 库 | MT5（CFD） |
| 外汇 | Yahoo（`EURUSD=X`） | yfinance 库 | MT5 |
| 加密 | CCXT（binance→okx→bybit→kucoin） | Yahoo（`BTC-USD`） | — |

说明：Yahoo 直连只需 UA，不走 yfinance 的 crumb 流程，因此在被 429 限流的环境下依然可用；加密交易所不可达时自动切到 Yahoo 对应代码，保证扫描不中断（价格是 USD 计价，与 USDT 有极小价差）。

## 配置

`config/default.yaml` 可调：扫描周期与回看长度、各指标窗口、高波动分位阈值、ADX 趋势阈值、SL/TP 的 ATR 倍数、分数门槛、请求间隔（防限流）、打分权重、四个市场的标的池。

```bash
python -m kstock --config my.yaml scan --market crypto
```

## 已知限制

- 只支持 `1d / 4h / 1h / 30m / 15m`；4h 由 1h 重采样得到。
- 期货代理价与 MT5 的 CFD 报价存在价差，阈值需分别标定。
- 信号只做提示，不含仓位管理与组合约束；回测与执行在后续步骤接入 NautilusTrader。
- 行情源均为公开接口（非官方授权），仅适合自用与研究。

## 后续计划

1. 看盘 UI：KLineChart 主图 + 扫描表 + 信号卡
2. LLM 复核层：OpenAI 兼容抽象，只做解释与排雷
3. 告警：SMTP 邮件 / 企微 / QQ 推送 + 去重限流
4. T+N 公开账本：信号入场后 5/10/20 期表现跟踪
5. 回测与执行：NautilusTrader 为主引擎，freqtrade 作加密沙箱

## 免责声明

本项目仅用于技术研究与学习，不构成任何投资建议。任何策略在实盘前都应自行完成充分回测与风险评估。
