"""可扩展标的池：全市场清单拉取、本地缓存与分片。

配置里的四个市场（82 个标的）是人工挑选的核心池，看盘够用但不叫「全市场」。
这里补一层动态池：

- ``us_all``：纳斯达克官方 SymDir 清单（nasdaqlisted + otherlisted），约 6000+ 只美股/ETF；
- ``crypto_major``：加密主流币（内置榜单，按市值排序，36 个）；
- ``crypto_all``：交易所现货全量（币安 USDT 对，约 500 个，按 24h 成交额排序）；
- ``forex_all``：主要货币两两组合（16 种货币，含正反向共 240 个货币对，56 个直盘/主流交叉在前）。

全市场一次扫完会把界面拖死、也容易被行情源限流，所以统一按片扫描：
``slice_instruments`` 只切一片给扫描任务，界面用「扫下一片」推进。
清单缓存在 ``cache/universe``（已 gitignore），默认一天更新一次。
"""

from __future__ import annotations

import json
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable

from .models import AssetClass, DataUnavailable, Instrument

CACHE_DIR = Path(__file__).resolve().parents[2] / "cache" / "universe"

NASDAQ_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
OTHER_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"
_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

# 清单一天更新一次足够；股票池变化以「天」为单位
US_CACHE_TTL = 24 * 3600.0
# 单标的代码最长的合法长度（美股普通股/ETF 一般 ≤5 个字母）
MAX_SYMBOL_LEN = 5

DYNAMIC_MARKETS: tuple[str, ...] = ("us_all", "crypto_major", "crypto_all", "forex_all")

DYNAMIC_LABELS: dict[str, str] = {
    "us_all": "美股全市场",
    "crypto_major": "加密主流币",
    "crypto_all": "加密全市场",
    "forex_all": "外汇全组合",
}

DYNAMIC_ASSET_CLASS: dict[str, AssetClass] = {
    "us_all": AssetClass.EQUITY,
    "crypto_major": AssetClass.CRYPTO,
    "crypto_all": AssetClass.CRYPTO,
    "forex_all": AssetClass.FOREX,
}

# 加密主流币（内置榜单，顺序即大致市值顺序，可按需增删）
CRYPTO_MAJOR_ROWS: list[dict[str, str]] = [
    {"symbol": "BTC/USDT", "name": "比特币"},
    {"symbol": "ETH/USDT", "name": "以太坊"},
    {"symbol": "SOL/USDT", "name": "Solana"},
    {"symbol": "BNB/USDT", "name": "BNB"},
    {"symbol": "XRP/USDT", "name": "XRP"},
    {"symbol": "DOGE/USDT", "name": "狗狗币"},
    {"symbol": "ADA/USDT", "name": "Cardano"},
    {"symbol": "TRX/USDT", "name": "波场"},
    {"symbol": "AVAX/USDT", "name": "Avalanche"},
    {"symbol": "LINK/USDT", "name": "Chainlink"},
    {"symbol": "TON/USDT", "name": "Toncoin"},
    {"symbol": "DOT/USDT", "name": "Polkadot"},
    {"symbol": "SUI/USDT", "name": "Sui"},
    {"symbol": "LTC/USDT", "name": "莱特币"},
    {"symbol": "BCH/USDT", "name": "比特现金"},
    {"symbol": "NEAR/USDT", "name": "NEAR"},
    {"symbol": "APT/USDT", "name": "Aptos"},
    {"symbol": "ARB/USDT", "name": "Arbitrum"},
    {"symbol": "OP/USDT", "name": "Optimism"},
    {"symbol": "ATOM/USDT", "name": "Cosmos"},
    {"symbol": "FIL/USDT", "name": "Filecoin"},
    {"symbol": "ICP/USDT", "name": "ICP"},
    {"symbol": "XLM/USDT", "name": "恒星币"},
    {"symbol": "HBAR/USDT", "name": "Hedera"},
    {"symbol": "ETC/USDT", "name": "以太经典"},
    {"symbol": "RENDER/USDT", "name": "Render"},
    {"symbol": "INJ/USDT", "name": "Injective"},
    {"symbol": "TIA/USDT", "name": "Celestia"},
    {"symbol": "SEI/USDT", "name": "Sei"},
    {"symbol": "UNI/USDT", "name": "Uniswap"},
    {"symbol": "AAVE/USDT", "name": "Aave"},
    {"symbol": "MKR/USDT", "name": "Maker"},
    {"symbol": "LDO/USDT", "name": "Lido"},
    {"symbol": "ALGO/USDT", "name": "Algorand"},
    {"symbol": "VET/USDT", "name": "VeChain"},
    {"symbol": "PEPE/USDT", "name": "Pepe"},
]

_CURRENCY_CN: dict[str, str] = {
    # 前 8 个是直盘/主流交叉盘的主角，排在前面（切片时先扫流动性最好的）
    "USD": "美元",
    "EUR": "欧元",
    "JPY": "日元",
    "GBP": "英镑",
    "AUD": "澳元",
    "CAD": "加元",
    "CHF": "瑞郎",
    "NZD": "纽元",
    "SGD": "新加坡元",
    "HKD": "港币",
    "NOK": "挪威克朗",
    "SEK": "瑞典克朗",
    "DKK": "丹麦克朗",
    "MXN": "墨西哥比索",
    "ZAR": "南非兰特",
    "TRY": "土耳其里拉",
}
_MAJOR_CURRENCIES = ("USD", "EUR", "JPY", "GBP", "AUD", "CAD", "CHF", "NZD")

# 加密全市场：交易所现货清单的有效期与杠杆代币后缀（3L/5S/UP/DOWN 这些不是独立标的）
CRYPTO_CACHE_TTL = 24 * 3600.0
_LEVERAGED_SUFFIXES = ("UP", "DOWN", "BULL", "BEAR", "3L", "3S", "5L", "5S")
# 稳定币对（USDC/USDT 这类）成交额常年第一但几乎没有波动，扫描纯属浪费请求，直接不进池
_STABLE_BASES = frozenset(
    {"USDT", "USDC", "TUSD", "BUSD", "FDUSD", "USDP", "DAI", "USDD", "PYUSD",
     "RLUSD", "USDE", "USD1", "BFUSD", "XUSD", "USDS", "USYC", "EURC"}
)


def _is_clean_symbol(symbol: str) -> bool:
    """只保留纯字母代码：过滤优先股/权证（带 . - ^ / $ 后缀）与测试代码。"""
    if not symbol or len(symbol) > MAX_SYMBOL_LEN:
        return False
    return symbol.isalpha()


def _parse_delimited(text: str) -> list[dict[str, str]]:
    """解析纳斯达克 SymDir 的竖线分隔表；表尾的 File Creation Time 行直接丢弃。"""
    lines = [line.strip("\ufeff\r") for line in text.splitlines()]
    lines = [line for line in lines if line.strip()]
    if not lines:
        return []
    header = [cell.strip() for cell in lines[0].split("|")]
    rows: list[dict[str, str]] = []
    for line in lines[1:]:
        if line.startswith("File Creation Time"):
            break
        cells = line.split("|")
        if len(cells) != len(header):
            continue
        rows.append({key: value.strip() for key, value in zip(header, cells)})
    return rows


def parse_us_listing(nasdaq_text: str, other_text: str) -> list[dict[str, str]]:
    """把两份清单合并成标的行（代码去重、剔除测试代码与衍生代码）。"""
    names: dict[str, str] = {}
    for text in (nasdaq_text, other_text):
        for row in _parse_delimited(text):
            if row.get("Test Issue", "N").upper() == "Y":
                continue
            symbol = (row.get("Symbol") or row.get("ACT Symbol") or "").strip().upper()
            if not _is_clean_symbol(symbol):
                continue
            name = (row.get("Security Name") or symbol).strip()
            # "Apple Inc. - Common Stock" -> "Apple Inc."
            name = name.split(" - ")[0].strip() or symbol
            names.setdefault(symbol, name)
    return [
        {"symbol": symbol, "name": names[symbol], "source": "yfinance"}
        for symbol in sorted(names)
    ]


def _http_get(url: str, timeout: int = 25) -> str:
    request = urllib.request.Request(url, headers=_HEADERS)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


def _cache_file(name: str, cache_dir: Path | None = None) -> Path:
    return (cache_dir or CACHE_DIR) / f"{name}.json"


def read_cache(
    name: str, ttl_seconds: float | None = None, cache_dir: Path | None = None
) -> tuple[list[dict[str, str]], float] | None:
    """读缓存；给了 ttl 且已过期、或缓存损坏时返回 None。"""
    path = _cache_file(name, cache_dir)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        rows = payload.get("rows") or []
        fetched_at = float(payload.get("fetched_at") or 0.0)
    except (json.JSONDecodeError, OSError, TypeError, ValueError):
        return None
    if not rows:
        return None
    if ttl_seconds is not None and time.time() - fetched_at > ttl_seconds:
        return None
    return rows, fetched_at


def write_cache(name: str, rows: list[dict[str, str]], cache_dir: Path | None = None) -> Path:
    path = _cache_file(name, cache_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"fetched_at": time.time(), "count": len(rows), "rows": rows}
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def us_universe(
    ttl_seconds: float = US_CACHE_TTL,
    cache_dir: Path | None = None,
    fetcher: Callable[[str], str] | None = None,
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """美股全市场标的行 + 元信息。

    顺序：新鲜缓存 -> 联网拉取（写缓存）-> 过期缓存兜底；三者都没有才报错。
    联网失败不会让整次扫描失败，只是用旧缓存并带上 warning。
    """
    cached = read_cache("us_all", ttl_seconds, cache_dir)
    if cached is not None:
        rows, fetched_at = cached
        return rows, {"origin": "cache", "fetched_at": fetched_at, "count": len(rows), "warning": ""}

    stale = read_cache("us_all", None, cache_dir)
    fetch = fetcher or _http_get
    try:
        rows = parse_us_listing(fetch(NASDAQ_LISTED_URL), fetch(OTHER_LISTED_URL))
        if not rows:
            raise DataUnavailable("清单解析后为空")
    except Exception as exc:
        if stale is not None:
            rows, fetched_at = stale
            return rows, {
                "origin": "stale",
                "fetched_at": fetched_at,
                "count": len(rows),
                "warning": f"清单更新失败，使用本地旧缓存：{exc}",
            }
        raise DataUnavailable(f"全市场清单不可用（无缓存且联网失败）：{exc}") from None

    write_cache("us_all", rows, cache_dir)
    return rows, {"origin": "network", "fetched_at": time.time(), "count": len(rows), "warning": ""}


def crypto_major_universe() -> list[dict[str, str]]:
    return [{"symbol": row["symbol"], "name": row["name"], "source": "ccxt"} for row in CRYPTO_MAJOR_ROWS]


def parse_crypto_markets(markets: list[dict[str, Any]]) -> list[dict[str, str]]:
    """把交易所的现货清单过滤成 USDT 对，按 24h 成交额从高到低排。

    只保留：现货、在架、USDT 计价；剔除杠杆代币（BTCUP/DOWN、ETH3L…）、
    稳定币对（USDC/USDT 成交额大但没波动）与成交额拿不到的冷门对。
    """
    rows: dict[str, float] = {}
    for market in markets:
        if not (market.get("spot") and market.get("active")):
            continue
        if str(market.get("quote") or "").upper() != "USDT":
            continue
        base = str(market.get("base") or "").upper()
        if not base or base.endswith(_LEVERAGED_SUFFIXES) or base in _STABLE_BASES:
            continue
        try:
            volume = float(market.get("quoteVolume") or 0.0)
        except (TypeError, ValueError):
            volume = 0.0
        symbol = f"{base}/USDT"
        rows[symbol] = max(rows.get(symbol, 0.0), volume)
    ordered = sorted(rows.items(), key=lambda kv: (-kv[1], kv[0]))
    return [{"symbol": symbol, "name": symbol.split("/")[0], "source": "ccxt"} for symbol, _ in ordered]


def _exchange_markets() -> list[dict[str, Any]]:
    """连交易所拿现货清单（顺带带上 24 小时成交额，用来排序）。

    交易所按 binance → okx → bybit 依次尝试，与 CcxtAdapter 的候选一致；
    成交额拿不到不影响清单本身，只是排序退回字母序。
    """
    from ..adapters.ccxt_adapter import _EXCHANGE_CANDIDATES

    try:
        import ccxt
    except ImportError as exc:
        raise DataUnavailable("未安装 ccxt，请先 pip install ccxt") from exc

    errors: list[str] = []
    for exchange_id in _EXCHANGE_CANDIDATES:
        try:
            exchange = getattr(ccxt, exchange_id)({"enableRateLimit": True, "timeout": 12000})
            markets = exchange.load_markets()
            volumes: dict[str, float] = {}
            try:
                tickers = exchange.fetch_tickers()
                volumes = {
                    str(symbol): float((ticker or {}).get("quoteVolume") or 0.0)
                    for symbol, ticker in tickers.items()
                }
            except Exception:  # 拿不到成交额就按字母序，不影响能否扫描
                volumes = {}
        except Exception as exc:  # 换下一家交易所
            errors.append(f"{exchange_id}: {exc}")
            continue

        rows: list[dict[str, Any]] = []
        for symbol, market in markets.items():
            row = dict(market)
            row["quoteVolume"] = volumes.get(str(symbol), 0.0)
            rows.append(row)
        return rows

    raise DataUnavailable("加密交易所均不可用: " + "; ".join(errors[:2]))


def crypto_all_universe(
    ttl_seconds: float = CRYPTO_CACHE_TTL,
    cache_dir: Path | None = None,
    provider: Callable[[], list[dict[str, Any]]] | None = None,
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """加密现货全量清单 + 元信息（新鲜缓存 -> 联网 -> 过期缓存兜底）。"""
    cached = read_cache("crypto_all", ttl_seconds, cache_dir)
    if cached is not None:
        rows, fetched_at = cached
        return rows, {"origin": "cache", "fetched_at": fetched_at, "count": len(rows), "warning": ""}

    stale = read_cache("crypto_all", None, cache_dir)
    try:
        rows = parse_crypto_markets((provider or _exchange_markets)())
        if not rows:
            raise DataUnavailable("交易所清单解析后为空")
    except Exception as exc:
        if stale is not None:
            rows, fetched_at = stale
            return rows, {
                "origin": "stale",
                "fetched_at": fetched_at,
                "count": len(rows),
                "warning": f"清单更新失败，使用本地旧缓存：{exc}",
            }
        raise DataUnavailable(f"加密全市场清单不可用（无缓存且交易所不可达）：{exc}") from None

    write_cache("crypto_all", rows, cache_dir)
    return rows, {"origin": "network", "fetched_at": time.time(), "count": len(rows), "warning": ""}


def forex_all_universe() -> list[dict[str, str]]:
    """16 种货币两两组合：EURUSD=X 这类 Yahoo 代码，含正反向共 240 个。

    先排「两种都是主流货币」的直盘与主流交叉盘（56 个），再排冷门交叉盘——
    冷门盘里有约 20 个 Yahoo 没有数据，扫描时会以「无数据」进 errors，排在后面不挡主流程。
    """
    codes = list(_CURRENCY_CN)
    pairs: list[tuple[str, str]] = []
    for base in codes:
        for quote in codes:
            if base != quote:
                pairs.append((base, quote))
    pairs.sort(key=lambda pair: (0 if pair[0] in _MAJOR_CURRENCIES and pair[1] in _MAJOR_CURRENCIES else 1))
    return [
        {"symbol": f"{base}{quote}=X", "name": f"{_CURRENCY_CN[base]}/{_CURRENCY_CN[quote]}", "source": "yfinance"}
        for base, quote in pairs
    ]


def build_dynamic(config: dict[str, Any] | None = None, market: str = "us_all") -> list[Instrument]:
    """构建动态市场分组的标的列表。"""
    key = market.strip().lower()
    if key not in DYNAMIC_MARKETS:
        raise ValueError(f"未知动态市场分组: {market}，可选: {'/'.join(DYNAMIC_MARKETS)}")

    if key == "us_all":
        rows, _ = us_universe()
    elif key == "crypto_major":
        rows = crypto_major_universe()
    elif key == "crypto_all":
        rows, _ = crypto_all_universe()
    else:
        rows = forex_all_universe()

    asset_class = DYNAMIC_ASSET_CLASS[key]
    return [Instrument.from_dict(row, asset_class) for row in rows]


def describe_dynamic(config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """给界面用的动态分组描述：只读缓存，绝不联网，避免打开页面就卡住。"""
    groups: list[dict[str, Any]] = []
    for key in DYNAMIC_MARKETS:
        if key == "us_all":
            cached = read_cache("us_all", None)
            count = len(cached[0]) if cached else 0
            note = (
                f"清单已缓存 {count} 个标的"
                if cached
                else "尚未拉取清单，首次扫描会自动下载（约 6000 个标的）"
            )
            source = "纳斯达克 SymDir 清单"
        elif key == "crypto_major":
            count = len(CRYPTO_MAJOR_ROWS)
            note = f"内置榜单 {count} 个主流币"
            source = "CCXT（Yahoo 兜底）"
        elif key == "crypto_all":
            cached = read_cache("crypto_all", None)
            count = len(cached[0]) if cached else 0
            note = (
                f"清单已缓存 {count} 个 USDT 现货对"
                if cached
                else "尚未拉取清单，首次扫描会自动下载（约 500 个 USDT 现货对）"
            )
            source = "CCXT 交易所清单（Yahoo 兜底）"
        else:
            count = len(forex_all_universe())
            note = f"16 种货币两两组合 {count} 个货币对（约 20 个冷门交叉盘 Yahoo 无数据）"
            source = "Yahoo 外汇"

        groups.append(
            {
                "key": key,
                "label": DYNAMIC_LABELS[key],
                "count": count,
                "dynamic": True,
                "note": note,
                "source": source,
            }
        )
    return groups


def lookup_instrument(symbol: str, config: dict[str, Any] | None = None) -> Instrument | None:
    """按代码反查动态池里的标的（只读本地缓存，不联网）。"""
    target = symbol.strip().upper()
    for key in DYNAMIC_MARKETS:
        rows: Iterable[dict[str, str]]
        if key == "us_all":
            cached = read_cache("us_all", None)
            rows = cached[0] if cached else []
        elif key == "crypto_major":
            rows = crypto_major_universe()
        elif key == "crypto_all":
            cached = read_cache("crypto_all", None)
            rows = cached[0] if cached else []
        else:
            rows = forex_all_universe()
        for row in rows:
            if str(row["symbol"]).upper() == target:
                return Instrument.from_dict(row, DYNAMIC_ASSET_CLASS[key])
    return None


def slice_instruments(
    instruments: list[Instrument], size: int = 0, offset: int = 0
) -> tuple[list[Instrument], dict[str, Any]]:
    """按片切分标的池；size<=0 表示不分片。"""
    total = len(instruments)
    if size <= 0:
        return list(instruments), {
            "offset": 0,
            "slice_size": 0,  # 0 表示「没分片」，前端据此隐藏分片控件
            "total": total,
            "slice_count": 1,
            "has_more": False,
        }

    start = max(0, min(int(offset), total))
    chunk = list(instruments[start : start + int(size)])
    return chunk, {
        "offset": start,
        "slice_size": len(chunk),
        "total": total,
        "slice_count": max(1, -(-total // int(size))),
        "has_more": start + len(chunk) < total,
    }
