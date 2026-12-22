# KStock Analyzer

跨资产（美股 / 加密 / 商品期货 / 外汇）规则化行情扫描与波段信号引擎。

当前进度：**步骤 1–4**——统一数据层 + 规则化扫描打分 + CLI + 信号账本 + 中文看盘 Web 界面 +
T+N 纸面跟踪 + 邮件告警 + LLM 复核 + **全市场标的池（分片扫描）**。后续再叠加回测与执行。

## 能做什么

```bash
# 启动看盘界面（推荐，浏览器里点着看）
.\start_web.ps1                 # Windows，默认 http://127.0.0.1:8848
python -m kstock.web --open     # 跨平台等价写法

# 列出各市场标的池
python -m kstock list

# 扫描商品期货（黄金/白银/原油/铜/天然气）
python -m kstock scan --market futures --detail

# 扫描全部市场，输出 JSON，并把可交易信号写进账本
python -m kstock scan --market all --format json --save
```

看盘界面包含：全市场扫描表（分数/阶段/方向/状态/止损止盈，表头可点排序：降序→升序→还原）、
可点击的标的详情、自绘图表（蜡烛图 / 美国线 / 收盘线三选一，全局统一；EMA20/50/200 + 唐奇安通道 +
止损止盈线 + 成交量，支持滚轮缩放与拖动平移）、信号卡（分项打分、阶段依据与理由）、
市场/周期/最低分筛选与「只看起点」，一键写入信号账本与账本查看。

周期支持：`1d / 4h / 1h / 30m / 15m / 1wk / 1mo / 1y`（周线、月线、年线用于看更大级别波段）。
右侧图表有独立的周期下拉：只切换图表周期，不会触发重新扫描。
扫描结果按「市场 + 周期」缓存在页面里，切回来直接显示旧结果，只有点「开始扫描」或「强制刷新行情」才会重扫。

条件筛选：输入 `kdj_k < 30 and volume_ratio > 2 and low20_break == 1` 这类表达式即可在扫描结果上二次筛选，
支持 `and / or / not`、比较与四则运算，字段见界面「字段说明」（共 26 个，含 KDJ、量比、破 20 根新低、距 52 周高低点等），
另有「超跌放量破新低 / 放量突破 / 强趋势回踩 / 接近 52 周新低 / 箱体+KDJ 超卖」常用条件。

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
python -m kstock.web --open          # 打开看盘界面
python -m pytest -q
```

可选：`pip install -e ".[mt5]"` 后可直接读 MT5 终端行情（仅 Windows）。

## 架构

```
kstock/
├── core/
│   ├── models.py        # 统一 Bar 结构、资产类别、Signal 数据模型
│   ├── catalog.py       # 标的目录：市场分组 -> Instrument
│   └── universe_source.py # 全市场标的池：纳斯达克清单拉取/缓存、加密与外汇组合、分片
├── adapters/            # 数据接入层，统一输出 normalize_ohlcv 后的表
│   ├── yahoo.py         # Yahoo chart API 直连（股票/期货/外汇/加密/指数）
│   ├── yfinance_adapter.py
│   ├── ccxt_adapter.py  # 加密全交易所，故障切换 + Yahoo 兜底
│   └── mt5_adapter.py   # MT5 终端行情（外汇/黄金/原油 CFD）
├── scan/
│   ├── factors.py       # EMA/RSI/ATR/ADX/MACD/KDJ/唐奇安/量比/斜率/ATR 分位/破位
│   ├── regime.py        # 上升趋势 / 下降趋势 / 震荡 / 高波动
│   ├── phase.py         # 波段阶段：箱体整理 / 突破初期 / 趋势中段 / 趋势末段
│   ├── screener.py      # 条件筛选表达式（AST 白名单求值）
│   ├── score.py         # 0~100 共振打分 + ATR 止损止盈（末段扣分）
│   └── universe.py      # 扫描编排：线程池并发，单个标的失败不影响整体
├── web/                 # 看盘服务（FastAPI + 零依赖前端）
│   ├── app.py           # REST 接口：扫描/K线/账本
│   ├── jobs.py          # 后台扫描任务与进度轮询
│   ├── cache.py         # 行情 TTL 缓存
│   ├── __main__.py      # python -m kstock.web
│   └── static/          # index.html / style.css / app.js（canvas 自绘 K 线）
├── config.py            # 配置加载与参数归一化
├── journal.py           # 信号账本（JSONL，供后续 T+N 跟踪）
└── cli.py               # kstock scan / list
config/default.yaml      # 扫描参数、打分权重、标的池
start_web.ps1            # Windows 一键启动看盘服务
tests/                   # 89 个离线单测（合成行情，不依赖网络）
```

## 看盘接口

服务默认监听 `127.0.0.1:8848`，接口都在 `/api` 下：

| 接口 | 说明 |
|---|---|
| `GET /api/health` | 健康检查与配置摘要 |
| `GET /api/markets` | 市场分组（核心池 + 全市场动态池）、标的池、可选周期 |
| `POST /api/scan` | 提交扫描任务（`market/timeframe/min_score/refresh`，全市场分组另加 `offset/slice_size` 分片），后台线程执行 |
| `GET /api/scan/status` | 扫描进度与已产出的信号 |
| `GET /api/candles` | 单标的 K 线 + 指标 + 信号（用于图表） |
| `GET /api/fields` | 条件筛选可用字段与说明 |
| `POST /api/screener` | 在最近一次扫描结果上按表达式筛选 |
| `GET /api/journal/dates` / `GET /api/journal` | 信号账本日期与记录 |
| `POST /api/journal/save` | 把最近一次扫描的可交易信号写入账本 |
| `GET /api/tracking` | 账本信号的 T+N 表现跟踪（`date=all` 或某天、`horizons=5,10,20`、`refresh=true` 重算） |
| `GET /api/alerts` | 告警配置摘要（不含密码） |
| `POST /api/alerts/test` | 发一封测试邮件 |
| `POST /api/alerts/push` | 把最近一次扫描里达标的新信号手动推一次 |
| `GET /api/llm/status` | LLM 复核是否可用（不返回密钥） |
| `POST /api/review` | 对某个标的当前信号做 AI 复核（`symbol` / `timeframe`） |

默认标的池 82 个（美股 36 / 期货 21 / 外汇 13 / 加密 12），可在 `config/default.yaml` 的 `universe` 里自行加行；
另有三个**动态全市场分组**（见下一节），界面下拉里带「分片」标记。
扫描按 `scan.max_workers`（默认 4）并发拉行情，全市场首轮约 1.5–2.5 分钟；
扫描拆成「提交任务 + 轮询进度」，表格边跑边填。行情有 90 秒 TTL 缓存，翻看同一标的不会重复请求。

## 全市场标的池（分片扫描）

核心池 82 个是人工挑的代表性品种，够看盘但不算全市场。界面市场下拉里新增三个动态分组，
由 `kstock/core/universe_source.py` 生成：

| 分组 | 来源 | 数量 |
|---|---|---|
| 美股全市场 `us_all` | 纳斯达克官方 SymDir 清单（`nasdaqlisted.txt` + `otherlisted.txt`） | 约 1.2 万（含 ETF/SPAC） |
| 加密主流币 `crypto_major` | 内置榜单（按市值排序） | 36 |
| 外汇全组合 `forex_all` | 8 种主要货币两两组合（含正反向） | 56 |

几个刻意的设计：

- **清单缓存**：美股清单写 `cache/universe/us_all.json`（已 gitignore），TTL 24 小时；
  联网失败时回落到旧缓存并给出 warning，连旧缓存都没有才报错，不会让整次扫描崩掉。
- **打开页面不联网**：`/api/markets` 对动态分组只返回数量与说明（未缓存时数量为 0），
  第一次扫描时才下载清单，避免打开界面就卡住。
- **按片扫描**：全市场一次扫完既慢又容易被限流，所以默认每片 100 个标的，
  界面点「扫下一片」推进；`POST /api/scan` 传 `offset` 与 `slice_size` 即可指定任意一段。
  每片结果单独缓存，切回已扫过的分片不会重扫。
- **代码清洗**：只保留纯字母、长度 ≤5 的代码，剔除测试代码与优先股/权证等带 `.`、`$` 的衍生代码；
  清单里那些 Yahoo 也查不到行情的代码会出现在「错误」区，不影响整片扫描。
- 动态池里的标的可以直接点开 K 线（`/api/candles` 会按代码反查缓存清单，不联网）。

## 信号是怎么算出来的

1. **取数**：按标的 `source` 路由到对应适配器，统一成 `open/high/low/close/volume`。
2. **因子**：EMA20/50/200、RSI14、ATR14、ADX14、MACD、唐奇安 20 通道、量比、均线斜率、ATR 分位。
3. **Regime 判定**（顺序有意义）：
   - ADX ≥ 25 且均线多头 + 斜率为正 → `trend_up`
   - ADX ≥ 25 且均线空头 + 斜率为负 → `trend_down`
   - 无趋势但 ATR 分位 ≥ 0.85 → `high_vol`（禁止开仓）
   - 其余 → `range`（只在突破唐奇安通道时给方向）
4. **打分**：`trend 25 + momentum 15 + breakout 20 + volume 10 + macd 10 + regime 20`，权重在 `config/default.yaml` 可改。
5. **波段阶段**（`scan/phase.py`，回答「这是起点还是末段」）：
   - `箱体整理`：60 根内振幅同时满足「≤ 现价的 12%」和「≤ 12 倍 ATR」，且价格在箱内横向走
     （只用价格比例会让外汇这类低波动品种永远像箱体，所以必须叠加 ATR 维度）→ 等突破，不猜方向；
   - `突破初期`：最近 5 根内放量突破/跌破箱体（突破前 ATR 收缩更佳）→ 波段起点；
   - `趋势中段`：趋势成立，但偏离 EMA50 的幅度 < 6 倍 ATR；
   - `趋势末段`：偏离 EMA50 ≥ 6 倍 ATR，或 RSI ≥ 78 / ≤ 22 → 共振分扣 15%，提示等回踩。
6. **风控**：止损 = 入场 ± 1.5×ATR，止盈 = 入场 ± 2.5×ATR（RR≈1.67）；分数低于 `min_score` 自动降级为观望。

所有分数都由可复现的规则产生，**LLM 不参与打分**，后续只做复核与解释。

## 分数、阶段、账本分别是什么

- **分数（0~100）= 多因子共振强度**，衡量「这个方向现在有多配合」（趋势排列、动量、突破位置、量能、MACD、regime），
  不是行情状态的可信度，也不是胜率。分数低于「最低分」门槛时信号自动降级为观望。
- **状态（regime）= 行情性质**，由 ADX / ATR 分位 / 均线斜率规则判定（上升趋势、下降趋势、震荡、高波动），
  高波动直接禁止开仓，震荡市只在通道边界给方向。
- **阶段（phase）+ 阶段分 = 波段位置**。分数高但阶段是「趋势末段」，说明共振很足但已经走远；
  阶段是「突破初期」、分数中等，往往才是波段起点。两者要一起看。
- **「状态」和「阶段」会给出不同角度，看起来像矛盾，其实是两层信息**：
  状态回答「行情是什么性质」（趋势 / 震荡 / 高波动），阶段回答「这波行情走到哪了」（箱体 / 刚突破 / 中段 / 末段）。
  比如「下降趋势 + 趋势中段」= 顺势做空、但别追；「下降趋势 + 趋势末段」= 趋势有但已远离 EMA50，等回踩；
  「下降趋势 + 突破初期」= 箱体刚向下破，是波段起点。
  如果出现「下降趋势 + 箱体整理」，说明价格在箱内但均线与 ADX 仍偏空——这时更该等突破方向，而不是猜。
- **最低分怎么填**：60 = 观察（默认，漏得少、噪音多），70 = 可做（推荐起点），80 = 强共振（信号少但质量高）。
  调高只影响「给不给方向」，不会改变分数的计算方式。
- **写入账本 = 把本次扫描里所有可交易信号（direction≠观望）追加到 `journal/signals-YYYYMMDD.jsonl`**，
  给后续 T+N 表现跟踪用；同一标的 + 周期 + 方向 + 阶段当天只记一条，重复点不会写重复数据。

## T+N 表现跟踪（账本抽屉 → T+N 表现跟踪）

账本只记录「当时怎么判断的」，T+N 跟踪补上「后来走成什么样」，用来验证「突破初期是不是真的比趋势末段强」。

- **持有期**：入场后 5 / 10 / 20 根 K 线，可切换查看；范围可选某一天或全部账本。
- **判定**（`kstock/tracking.py`，刻意保守）：
  - 用 K 线 `high/low` 判触发，不看收盘价，避免漏掉盘中已经止损；
  - 同一根 K 线既碰止盈又碰止损时，一律按**先止损**计；
  - 入场从信号当根的**下一根**开始算，信号当根自己的高低点不计入；
  - 入场后 K 线不足 N 根时按已有 K 线统计，标「进行中 x/N」；一根都没有则「待跟踪」。
- **每条记录**：结果（止盈 / 止损 / 未触发 / 进行中）、期末收益、最大有利波动（MFE）、最大不利波动（MAE），
  后两者在 ATR 单位下也可比（接口字段 `mfe_atr` / `mae_atr`），MFE/MAE 不会出现「有利为负」这种怪值。
- **分组胜率**：按阶段 / 方向 / 市场 / 周期分组，给出样本数、止盈命中率（止盈 ÷（止盈+止损））、平均收益、平均 MFE/MAE，首行是整体。
- 行情结果缓存 10 分钟；点「重新核算」强制重拉。当日刚写入的信号通常显示「待跟踪」，属于正常——需要后续 K 线走出来。

## 邮件告警

扫描完成后自动把「有方向且分数达标」的新信号推一封邮件，避免一直盯着界面。界面顶部「告警」按钮可以看配置状态、发测试邮件、手动推送本次扫描。

配置在 `config/default.yaml` 的 `alerts` 段，**改完需重启服务**：

```yaml
alerts:
  enabled: true            # 总开关
  min_score: 70            # 只推分数 ≥ 该值的信号
  dedupe_hours: 12         # 同一标的+周期+方向+阶段在该窗口内只推一次
  max_per_message: 20      # 单封邮件最多列多少条
  email:
    enabled: true
    smtp_host: smtp.qq.com
    smtp_port: 465
    use_ssl: true          # 465 用 true；587 改 false 走 STARTTLS
    starttls: true         # use_ssl 为 false 时才生效
    username: you@qq.com
    password: ""           # 邮箱授权码；留空则读环境变量 KSTOCK_SMTP_PASSWORD
    from_addr: ""          # 留空用 username
    to_addrs: ["me@example.com"]
```

`kstock/alerts.py` 的实现要点：

- 渠道是可插拔的 `Channel`，目前只实现 SMTP 邮件；`wecom` / `serverchan` / `webhook` 只留了配置位，填了也不会推。
- 去重状态写 `journal/alert-state.json`，按标的方向去重，过期记录自动清理；
- 某条信号推送失败不会标记已推，下次还会重试；单个渠道失败不影响其他渠道；
- 推送失败只记日志、不影响扫描结果，界面会提示失败原因。

## LLM 复核层（可选）

图表右上角的「AI 复核」会把当前标的的信号交给模型，让它用中文说清**这条信号在讲什么、最可能在什么情况下失效、还要确认什么**。
模型**不参与打分**，也不能改方向与止损止盈——界面最后的判断仍来自规则引擎。

配置在 `config/default.yaml` 的 `llm` 段（改完需重启服务）：

```yaml
llm:
  enabled: true
  base_url: "https://api.openai.com/v1"   # 任意 OpenAI 兼容服务：DeepSeek / 通义 / 本地 vLLM 都行
  model: "gpt-4o-mini"
  api_key: ""            # 留空则读环境变量 KSTOCK_LLM_API_KEY
  temperature: 0.2
  max_tokens: 700
  timeout: 40
  proxy: ""              # 需要代理才能访问时填，如 http://127.0.0.1:7890
  cache_minutes: 60
```

实现要点（`kstock/llm.py`）：

- 只用标准库 `urllib` 调 `/chat/completions`，不引入额外 SDK；
- 系统提示里写死约束：不改分数/方向/目标价，不编造新闻与基本面，证据不足直说；
- 输入是结构化事实清单（分数、阶段、ADX、RSI、ATR%、量比、KDJ、涨跌幅、距 52 周高低、规则理由），
  百分比字段按真实量纲渲染（`chg_5` 是小数、`dist_high52` 已是百分点）；
- 结果按「标的+周期+方向+阶段+分数+价格」缓存，同一根信号重复点不重复花钱；
- 未配置密钥时接口返回明确提示，界面原样显示。

## 数据源与降级策略

| 市场 | 首选 | 降级 1 | 降级 2 |
|---|---|---|---|
| 美股 / 指数 | Yahoo chart API 直连 | yfinance 库 | — |
| 商品期货 | Yahoo（`GC=F`/`CL=F`…） | yfinance 库 | MT5（CFD） |
| 外汇 | Yahoo（`EURUSD=X`） | yfinance 库 | MT5 |
| 加密 | CCXT（binance→okx→bybit→kucoin） | Yahoo（`BTC-USD`） | — |

说明：Yahoo 直连只需 UA，不走 yfinance 的 crumb 流程，因此在被 429 限流的环境下依然可用；加密交易所不可达时自动切到 Yahoo 对应代码，保证扫描不中断（价格是 USD 计价，与 USDT 有极小价差）。

## 配置

`config/default.yaml` 可调：扫描周期与回看长度、各指标窗口、高波动分位阈值、ADX 趋势阈值、SL/TP 的 ATR 倍数、分数门槛、请求间隔（防限流）、打分权重、波段阶段阈值（箱体窗口/振幅/延伸倍数）、`timeframe_profiles`（按周期覆盖参数）、告警推送（`alerts`）、LLM 复核（`llm`）、四个市场的标的池。

```bash
python -m kstock --config my.yaml scan --market crypto
```

## 已知限制

- 全市场只覆盖美股（纳斯达克官方清单）与内置的加密主流币、外汇组合；A 股、港股、日股需要另接交易所清单。
  清单里的 SPAC/壳股在 Yahoo 上常常没有行情，会以「错误」形式出现在结果下方。
- 全市场按片扫描，每片 100 个标的、约 1 分钟；想更快可把 `scan.request_interval` 调小、
  `scan.max_workers` 调大（注意行情源限流）。
- 周期支持 `1d / 4h / 1h / 30m / 15m / 1wk / 1mo / 1y`；4h 由 1h 重采样、1y 由月线重采样得到。
  年线样本太少，配置里给 `1y` 单独一组短均线窗口（5/10/20），否则 EMA200 永远凑不出来。
- 月线/年线对上市时间短的标的（如新币）会因历史不足直接报「K 线不足」，属预期行为。
- 波段阶段是按规则识别的，不等于形态专家的人工判断；箱体阈值（60 根 / 12%）可按品种在配置里调。
- 期货代理价与 MT5 的 CFD 报价存在价差，阈值需分别标定。
- 信号只做提示，不含仓位管理与组合约束；回测与执行在后续步骤接入 NautilusTrader。
- 行情源均为公开接口（非官方授权），仅适合自用与研究。

## 后续计划

1. 更多告警渠道：企业微信机器人 / Server酱 / 通用 Webhook（配置位已留）
2. 回测与执行：NautilusTrader 为主引擎，freqtrade 作加密沙箱

## 免责声明

本项目仅用于技术研究与学习，不构成任何投资建议。任何策略在实盘前都应自行完成充分回测与风险评估。
