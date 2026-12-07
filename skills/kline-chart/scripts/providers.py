"""
providers.py — 04-forex 外汇与美元指数多源 K 线适配器。

四层架构（Phase 1 落盘）：
  - L1 实时报价 (/api/tick): Swissquote 瑞讯银行 BBO (真实 Bid/Ask/Spread) + 东方财富 push2 兜底 (DXY / USDCNH)
  - L2 历史 K 线主源: Yahoo Finance (覆盖 G7 + DXY + USDCNH，支持 1h 自动重采样 4h，10 分钟长缓存)
  - L2 历史 K 线兜底/备源: 东方财富 push2his (国内直连免代理) + Twelve Data (可选 TWELVEDATA_API_KEY，600s 缓存)
  - 离线 CSV: 支持本地任意 OHLCV CSV 读取

仅依赖 Python 标准库与可选 requests（无 requests 时自动回退 urllib.request）。
"""
from __future__ import annotations

import csv
import json
import math
import os
import re
import statistics
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    import requests
except ImportError:
    requests = None  # type: ignore[assignment]

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

VALID_PROVIDERS = {"fx", "yahoo", "eastmoney", "sina", "twelvedata", "csv"}
VALID_INTERVALS = {"1m", "2m", "5m", "15m", "30m", "1h", "4h", "1d", "1wk", "1mo"}
INTRADAY_INTERVALS = {"1m", "2m", "5m", "15m", "30m", "1h", "4h"}
VALID_RANGES = {"auto", "1d", "5d", "1mo", "3mo", "6mo", "1y", "2y", "5y", "10y", "ytd", "max"}

DEFAULT_RANGE_BY_INTERVAL = {
    "1m": "1d",
    "2m": "5d",
    "5m": "5d",
    "15m": "5d",
    "30m": "5d",
    "1h": "1mo",
    "4h": "3mo",
    "1d": "1y",
    "1wk": "5y",
    "1mo": "max",
}

YAHOO_HOSTS = [
    "https://query1.finance.yahoo.com",
    "https://query2.finance.yahoo.com",
]
SWISSQUOTE_BBO_URL = "https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument"
EASTMONEY_KLINE_URLS = [
    "http://push2his.eastmoney.com/api/qt/stock/kline/get",
    "https://push2his.eastmoney.com/api/qt/stock/kline/get",
]
EASTMONEY_QUOTE_URLS = [
    "http://push2.eastmoney.com/api/qt/stock/get",
    "https://push2.eastmoney.com/api/qt/stock/get",
]
SINA_DAY_KLINE_URL = "https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/var=/NewForexService.getDayKLine"
SINA_MIN_KLINE_URL = "https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/var=/NewForexService.getMinKline"
SINA_HQ_URL = "https://hq.sinajs.cn/list="
OKX_C2C_URL = "https://www.okx.com/v3/c2c/tradingOrders/books"
OKX_TICKER_URL = "https://www.okx.com/api/v5/market/ticker"
OKX_CANDLES_URL = "https://www.okx.com/api/v5/market/candles"
BINANCE_C2C_HOSTS = [
    "https://www.binance.info",
    "https://www.binance.com",
]
BINANCE_P2P_URLS = [
    "https://www.binance.info/bapi/c2c/v2/friendly/c2c/adv/search",
    "https://c2c.binance.com/bapi/c2c/v2/friendly/c2c/adv/search",
    "https://p2p.binance.com/bapi/c2c/v2/friendly/c2c/adv/search",
]
BINANCE_SKILL_UA = "binance-wallet/1.0.0 (Skill)"
TWELVEDATA_URL = "https://api.twelvedata.com/time_series"

_CN_TZ = timezone(timedelta(hours=8))

# ── 核心标的池映射表 ──────────────────────────────────────────────────────────

_FX_UNIVERSE: dict[str, dict[str, Any]] = {
    "DXY": {
        "base": "DXY",
        "quote": "USD",
        "yahoo": "DX-Y.NYB",
        "yahoo_alt": None,
        "eastmoney": "100.UDI",
        "sina": "DINIW",
        "twelvedata": "DXY",
        "swissquote": None,  # Swissquote 无 DXY，走新浪 / 东财 / Yahoo
        "display_name": "美元指数 (DXY)",
        "decimals": 3,
        "pip_size": 0.01,
        "currency": "USD",
    },
    "EURUSD": {
        "base": "EUR",
        "quote": "USD",
        "yahoo": "EURUSD=X",
        "yahoo_alt": None,
        "eastmoney": "119.EURUSD",
        "sina": "fx_seurusd",
        "twelvedata": "EUR/USD",
        "swissquote": ("EUR", "USD"),
        "display_name": "欧元/美元 (EURUSD)",
        "decimals": 5,
        "pip_size": 0.0001,
        "currency": "USD",
    },
    "USDJPY": {
        "base": "USD",
        "quote": "JPY",
        "yahoo": "USDJPY=X",
        "yahoo_alt": None,
        "eastmoney": "119.USDJPY",
        "sina": "fx_susdjpy",
        "twelvedata": "USD/JPY",
        "swissquote": ("USD", "JPY"),
        "display_name": "美元/日元 (USDJPY)",
        "decimals": 3,
        "pip_size": 0.01,
        "currency": "JPY",
    },
    "GBPUSD": {
        "base": "GBP",
        "quote": "USD",
        "yahoo": "GBPUSD=X",
        "yahoo_alt": None,
        "eastmoney": "119.GBPUSD",
        "sina": "fx_sgbpusd",
        "twelvedata": "GBP/USD",
        "swissquote": ("GBP", "USD"),
        "display_name": "英镑/美元 (GBPUSD)",
        "decimals": 5,
        "pip_size": 0.0001,
        "currency": "USD",
    },
    "AUDUSD": {
        "base": "AUD",
        "quote": "USD",
        "yahoo": "AUDUSD=X",
        "yahoo_alt": None,
        "eastmoney": "119.AUDUSD",
        "sina": "fx_saudusd",
        "twelvedata": "AUD/USD",
        "swissquote": ("AUD", "USD"),
        "display_name": "澳元/美元 (AUDUSD)",
        "decimals": 5,
        "pip_size": 0.0001,
        "currency": "USD",
    },
    "USDCAD": {
        "base": "USD",
        "quote": "CAD",
        "yahoo": "USDCAD=X",
        "yahoo_alt": None,
        "eastmoney": "119.USDCAD",
        "sina": "fx_susdcad",
        "twelvedata": "USD/CAD",
        "swissquote": ("USD", "CAD"),
        "display_name": "美元/加元 (USDCAD)",
        "decimals": 5,
        "pip_size": 0.0001,
        "currency": "CAD",
    },
    "USDCHF": {
        "base": "USD",
        "quote": "CHF",
        "yahoo": "USDCHF=X",
        "yahoo_alt": None,
        "eastmoney": "119.USDCHF",
        "sina": "fx_susdchf",
        "twelvedata": "USD/CHF",
        "swissquote": ("USD", "CHF"),
        "display_name": "美元/瑞郎 (USDCHF)",
        "decimals": 5,
        "pip_size": 0.0001,
        "currency": "CHF",
    },
    "USDCNH": {
        "base": "USD",
        "quote": "CNH",
        "yahoo": "CNH=X",
        "yahoo_alt": "USDCNH=X",
        "eastmoney": "133.USDCNH",
        "sina": "fx_susdcnh",
        "twelvedata": "USD/CNH",
        "swissquote": None,  # Swissquote 公开接口对 USD/CNH 易超时，默认走新浪 / 东财
        "prefer_history": "sina_em",  # Yahoo CNH=X 日线仅返回单根，优先用新浪 / 东财
        "display_name": "美元/离岸人民币 (USDCNH)",
        "decimals": 4,
        "pip_size": 0.0001,
        "currency": "CNH",
    },
    "USDCNY": {
        "base": "USD",
        "quote": "CNY",
        "yahoo": "CNY=X",
        "yahoo_alt": "USDCNY=X",
        "eastmoney": None,
        "sina": "fx_susdcny",
        "twelvedata": "USD/CNY",
        "swissquote": None,
        "prefer_history": "sina_yh",  # 新浪含 1994 至今完整日线及分时
        "display_name": "美元/在岸人民币 (USDCNY)",
        "decimals": 4,
        "pip_size": 0.0001,
        "currency": "CNY",
    },
    "AUDJPY": {
        "base": "AUD",
        "quote": "JPY",
        "yahoo": "AUDJPY=X",
        "yahoo_alt": None,
        "eastmoney": "119.AUDJPY",
        "sina": "fx_saudjpy",
        "twelvedata": "AUD/JPY",
        "swissquote": ("AUD", "JPY"),
        "display_name": "澳元/日元 (AUDJPY)",
        "decimals": 3,
        "pip_size": 0.01,
        "currency": "JPY",
    },
}

_FX_ALIASES: dict[str, str] = {
    "DXY": "DXY",
    "DX-Y.NYB": "DXY",
    "UDI": "DXY",
    "100.UDI": "DXY",
    "DOLLARIDXUSD": "DXY",
    "CNH=X": "USDCNH",
    "USDCNH=X": "USDCNH",
    "133.USDCNH": "USDCNH",
    "USD/CNH": "USDCNH",
    "CNY=X": "USDCNY",
    "USDCNY=X": "USDCNY",
    "USD/CNY": "USDCNY",
}

_BUCKET_SECONDS = {
    "1m": 60,
    "2m": 120,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
}

# ── 动静分离缓存（10 分钟历史底图 + 5 秒实时 Tick + 东财冷却） ─────────────────

_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str, str, str, str], tuple[float, dict[str, Any]]] = {}
_HIST_CACHE: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}
_TICK_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_TD_CACHE: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}

CACHE_TTL_SECONDS = 3.0
HIST_CACHE_TTL_SECONDS = 600.0
TICK_CACHE_TTL_SECONDS = 5.0
TD_CACHE_TTL_SECONDS = 600.0

_EM_COOLDOWN_UNTIL = 0.0
_EM_COOLDOWN_SECONDS = 120.0
_EM_QUOTE_COOLDOWN_UNTIL = 0.0
_EM_QUOTE_COOLDOWN_SECONDS = 60.0
_HOST_TRUST_ENV_PREF: dict[str, bool] = {}
_YAHOO_PREFERRED_HOST: str | None = None
_USD_STRENGTH_CACHE: tuple[float, dict[str, Any]] | None = None
USD_STRENGTH_TTL_SECONDS = 15.0
_C2C_CACHE: tuple[float, dict[str, Any]] | None = None
C2C_CACHE_TTL_SECONDS = 30.0
_BN_METHODS_CACHE: tuple[float, dict[str, str]] | None = None
_BN_PREFERRED_HOST: str | None = None


def _http_request_text(
    method: str,
    url: str,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 6,
    direct: bool = False,
    encoding: str | None = None,
) -> str:
    hdrs = {"User-Agent": USER_AGENT, "Accept": "*/*", "Connection": "close"}
    if headers:
        hdrs.update(headers)
    if requests is not None:
        host = urllib.parse.urlparse(url).netloc
        if direct:
            attempts = [False]
        else:
            pref = _HOST_TRUST_ENV_PREF.get(host)
            attempts = [pref, not pref] if pref is not None else [True, False]
        last_exc: Exception | None = None
        for trust_env in attempts:
            try:
                with requests.Session() as sess:
                    sess.trust_env = trust_env
                    resp = sess.request(
                        method,
                        url,
                        params=params,
                        json=json_body,
                        headers=hdrs,
                        timeout=timeout,
                    )
                    resp.raise_for_status()
                    if not direct:
                        _HOST_TRUST_ENV_PREF[host] = trust_env
                    if encoding:
                        resp.encoding = encoding
                    return resp.text
            except (requests.exceptions.ProxyError, requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
                last_exc = exc
                continue
        if last_exc is not None:
            raise last_exc
    qs = urllib.parse.urlencode(params or {})
    full_url = f"{url}?{qs}" if qs else url
    data_bytes = None
    if json_body is not None:
        data_bytes = json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(full_url, data=data_bytes, headers=hdrs, method=method)
    dec_enc = encoding or "utf-8"
    if direct:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            return resp.read().decode(dec_enc, errors="replace")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode(dec_enc, errors="replace")


def _http_get_text(
    url: str,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 5,
    direct: bool = False,
    encoding: str | None = None,
) -> str:
    return _http_request_text("GET", url, params=params, headers=headers, timeout=timeout, direct=direct, encoding=encoding)


def _http_post_json(
    url: str,
    json_body: dict[str, Any],
    headers: dict[str, str] | None = None,
    timeout: int = 6,
    direct: bool = False,
) -> dict[str, Any] | list[Any]:
    hdrs = {"Accept": "application/json", "Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    return json.loads(_http_request_text("POST", url, json_body=json_body, headers=hdrs, timeout=timeout, direct=direct))


def _http_get_json(
    url: str,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 5,
    direct: bool = False,
) -> dict[str, Any] | list[Any]:
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    return json.loads(_http_get_text(url, params=params, headers=hdrs, timeout=timeout, direct=direct))


def resolve_range(interval: str, range_str: str | None) -> str:
    if not range_str or range_str == "auto":
        return DEFAULT_RANGE_BY_INTERVAL.get(interval, "1y")
    return range_str


def _is_finite(v: Any) -> bool:
    if v is None or v == "":
        return False
    try:
        return math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


def _sanitize_bars(raw_bars: list[dict[str, Any]], is_intraday: bool, decimals: int = 5) -> list[dict[str, Any]]:
    """过滤缺失值、修正高低价包络、按时间严格升序排列并去重。"""
    dedup: dict[str | int, dict[str, Any]] = {}
    for row in raw_bars:
        ts = row.get("ts")
        o, h, l, c = row.get("open"), row.get("high"), row.get("low"), row.get("close")
        if ts is None or not (_is_finite(o) and _is_finite(h) and _is_finite(l) and _is_finite(c)):
            continue
        ts_int = int(ts)
        vol_raw = row.get("volume")
        vol = float(vol_raw) if _is_finite(vol_raw) and float(vol_raw) >= 0 else 0.0

        o_f, h_f, l_f, c_f = float(o), float(h), float(l), float(c)
        h_f = max(h_f, o_f, c_f)
        l_f = min(l_f, o_f, c_f)

        if is_intraday:
            time_key: str | int = ts_int
        else:
            time_key = row.get("date_str") or datetime.fromtimestamp(ts_int, tz=timezone.utc).strftime("%Y-%m-%d")

        existing = dedup.get(time_key)
        if existing is None or ts_int >= existing["_ts"]:
            dedup[time_key] = {
                "_ts": ts_int,
                "time": time_key,
                "open": round(o_f, decimals),
                "high": round(h_f, decimals),
                "low": round(l_f, decimals),
                "close": round(c_f, decimals),
                "volume": vol,
            }

    bars = sorted(dedup.values(), key=lambda x: x["_ts"])
    for b in bars:
        b.pop("_ts", None)
    return bars


def _resample_intraday_bars(bars: list[dict[str, Any]], bucket_sec: int, decimals: int = 5) -> list[dict[str, Any]]:
    buckets: dict[int, dict[str, Any]] = {}
    for b in bars:
        ts = int(b["time"])
        b_ts = (ts // bucket_sec) * bucket_sec
        cur = buckets.get(b_ts)
        if cur is None:
            buckets[b_ts] = {
                "ts": b_ts,
                "open": b["open"],
                "high": b["high"],
                "low": b["low"],
                "close": b["close"],
                "volume": b.get("volume", 0.0),
            }
        else:
            cur["high"] = max(float(cur["high"]), float(b["high"]))
            cur["low"] = min(float(cur["low"]), float(b["low"]))
            cur["close"] = b["close"]
            cur["volume"] = float(cur["volume"]) + float(b.get("volume", 0.0))
    return _sanitize_bars(list(buckets.values()), is_intraday=True, decimals=decimals)


# ── 外汇代码标准化与路由 ──────────────────────────────────────────────────────

def _canonicalize_fx_symbol(symbol: str) -> str:
    s = symbol.strip().upper()
    if s in _FX_ALIASES:
        return _FX_ALIASES[s]
    if s in _FX_UNIVERSE:
        return s
    if re.fullmatch(r"\d+\.\w+", s):
        _, code = s.split(".", 1)
        if code in _FX_ALIASES:
            return _FX_ALIASES[code]
        if code in _FX_UNIVERSE:
            return code
    cleaned = s
    if cleaned.endswith("=X"):
        cleaned = cleaned[:-2]
    cleaned = cleaned.replace("/", "").replace("-", "").replace("_", "")
    if cleaned in _FX_ALIASES:
        return _FX_ALIASES[cleaned]
    if cleaned in _FX_UNIVERSE:
        return cleaned
    return s


def _resolve_fx_spec(symbol: str) -> dict[str, Any] | None:
    canon = _canonicalize_fx_symbol(symbol)
    if canon in _FX_UNIVERSE:
        spec = dict(_FX_UNIVERSE[canon])
        spec["code"] = canon
        return spec

    if re.fullmatch(r"[A-Z]{6}", canon):
        base, quote = canon[:3], canon[3:]
        is_jpy = quote == "JPY"
        is_cnh = quote in ("CNH", "CNY")
        return {
            "code": canon,
            "base": base,
            "quote": quote,
            "yahoo": f"{canon}=X",
            "yahoo_alt": None,
            "eastmoney": f"{'133' if is_cnh else '119'}.{canon}",
            "twelvedata": f"{base}/{quote}",
            "swissquote": None if is_cnh else (base, quote),
            "display_name": f"{base}/{quote}",
            "decimals": 3 if is_jpy else (4 if is_cnh else 5),
            "pip_size": 0.01 if is_jpy else 0.0001,
            "currency": quote,
        }
    return None


def parse_symbol(
    raw_symbol: str,
    explicit_provider: str | None = None,
    default_provider: str = "fx",
) -> tuple[str, str]:
    """解析 ``provider:SYMBOL`` 或根据代码特征自动推断外汇数据源。"""
    s = raw_symbol.strip()
    if not s:
        raise ValueError("标的代码不能为空")

    if ":" in s:
        prefix, rest = s.split(":", 1)
        p_low = prefix.strip().lower()
        if p_low in VALID_PROVIDERS:
            sym_val = rest.strip() if p_low == "csv" else rest.strip().upper()
            if explicit_provider and explicit_provider not in ("", "auto"):
                return explicit_provider.lower(), sym_val
            return p_low, sym_val

    if explicit_provider and explicit_provider not in ("", "auto"):
        p_low = explicit_provider.strip().lower()
        if p_low not in VALID_PROVIDERS:
            raise ValueError(f"不支持的数据源 '{explicit_provider}'，可选: {sorted(VALID_PROVIDERS)}")
        return p_low, s if p_low == "csv" else s.upper()

    if Path(s).suffix.lower() == ".csv":
        return "csv", s

    spec = _resolve_fx_spec(s)
    if spec is not None:
        return default_provider, spec["code"]

    return default_provider, s.upper()


# ── 1. Yahoo Finance 适配器（L2 历史 K 线主源） ───────────────────────────────

def _fetch_yahoo_single(
    yahoo_sym: str,
    interval: str,
    resolved_range: str,
    decimals: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    global _YAHOO_PREFERRED_HOST

    encoded_sym = urllib.parse.quote(yahoo_sym, safe="")
    data: dict[str, Any] | None = None
    last_err: Exception | None = None

    hosts = list(YAHOO_HOSTS)
    if _YAHOO_PREFERRED_HOST in hosts:
        hosts.remove(_YAHOO_PREFERRED_HOST)
        hosts.insert(0, _YAHOO_PREFERRED_HOST)

    for host in hosts:
        url = f"{host}/v8/finance/chart/{encoded_sym}"
        try:
            raw = _http_get_json(
                url,
                params={"interval": interval, "range": resolved_range, "includePrePost": "false"},
                timeout=6,
            )
            if isinstance(raw, dict):
                _YAHOO_PREFERRED_HOST = host
                data = raw
                break
        except Exception as exc:
            last_err = exc

    if data is None:
        raise RuntimeError(f"请求 Yahoo Finance 失败 ({yahoo_sym}): {last_err}")

    chart = data.get("chart") or {}
    if chart.get("error"):
        err_desc = chart["error"].get("description") or str(chart["error"])
        raise RuntimeError(f"Yahoo Finance 返回错误 ({yahoo_sym}): {err_desc}")

    results = chart.get("result") or []
    if not results:
        raise RuntimeError(f"Yahoo Finance 未返回 {yahoo_sym} 的数据")

    res = results[0]
    meta = res.get("meta") or {}
    timestamps = res.get("timestamp") or []
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    opens, highs, lows, closes, volumes = (
        q.get("open") or [],
        q.get("high") or [],
        q.get("low") or [],
        q.get("close") or [],
        q.get("volume") or [],
    )

    raw_bars = [
        {
            "ts": ts,
            "open": opens[i] if i < len(opens) else None,
            "high": highs[i] if i < len(highs) else None,
            "low": lows[i] if i < len(lows) else None,
            "close": closes[i] if i < len(closes) else None,
            "volume": volumes[i] if i < len(volumes) else 0,
        }
        for i, ts in enumerate(timestamps)
    ]

    is_intraday = interval in INTRADAY_INTERVALS
    bars = _sanitize_bars(raw_bars, is_intraday=is_intraday, decimals=decimals)
    if is_intraday and bars and interval in _BUCKET_SECONDS:
        bars = _resample_intraday_bars(bars, _BUCKET_SECONDS[interval], decimals=decimals)
    if not bars:
        raise RuntimeError(f"Yahoo Finance 在 {yahoo_sym} ({interval}/{resolved_range}) 下无有效 K 线")
    return meta, bars


def fetch_yahoo_ohlcv(symbol: str, interval: str = "1h", range_str: str | None = "auto") -> dict[str, Any]:
    if interval not in VALID_INTERVALS:
        raise ValueError(f"Yahoo Finance 不支持周期 '{interval}'")

    spec = _resolve_fx_spec(symbol)
    decimals = spec["decimals"] if spec else 5
    candidates: list[str] = []
    if spec:
        candidates.append(spec["yahoo"])
        if spec.get("yahoo_alt"):
            candidates.append(spec["yahoo_alt"])
    else:
        candidates.append(symbol.strip().upper())

    resolved_range = resolve_range(interval, range_str)
    # Yahoo 不原生支持 4h，自动拉取 1h 后本地聚合为 4h
    fetch_iv = "1h" if interval == "4h" else interval
    fetch_range = resolved_range
    if interval == "4h" and resolved_range in ("1d", "5d"):
        fetch_range = "1mo"

    meta: dict[str, Any] | None = None
    bars: list[dict[str, Any]] = []
    last_err: Exception | None = None

    for y_sym in candidates:
        try:
            meta, bars = _fetch_yahoo_single(y_sym, fetch_iv, fetch_range, decimals=decimals)
            break
        except Exception as exc:
            last_err = exc

    if meta is None:
        raise RuntimeError(f"Yahoo Finance 拉取 {symbol} 失败: {last_err}")

    if interval == "4h":
        bars = _resample_intraday_bars(bars, 14400, decimals=decimals)
        if not bars:
            raise RuntimeError(f"Yahoo Finance 重采样 4h 失败 ({symbol})")

    is_intraday = interval in INTRADAY_INTERVALS
    reg_price = meta.get("regularMarketPrice")
    last_price = round(float(reg_price), decimals) if _is_finite(reg_price) else bars[-1]["close"]
    prev_raw = meta.get("chartPreviousClose") or meta.get("previousClose")
    prev_close = round(float(prev_raw), decimals) if _is_finite(prev_raw) else bars[0]["open"]

    clean_code = spec["code"] if spec else meta.get("symbol", symbol)
    display_name = spec["display_name"] if spec else (meta.get("shortName") or meta.get("symbol", symbol))
    currency = spec["currency"] if spec else meta.get("currency", "USD")

    return {
        "provider": "yahoo",
        "symbol": clean_code,
        "display_name": display_name,
        "currency": currency,
        "exchange": "FX",
        "decimals": decimals,
        "pip_size": spec["pip_size"] if spec else 0.0001,
        "interval": interval,
        "range": range_str or "auto",
        "resolved_range": resolved_range,
        "is_intraday": is_intraday,
        "last_price": last_price,
        "prev_close": prev_close,
        "bars": bars,
        "source": "yahoo(1h->4h)" if interval == "4h" else "yahoo",
    }


# ── 2. 东方财富 Eastmoney 适配器（L1/L2 国内直连兜底 + DXY / USDCNH） ────────

_EM_KLT_MAP = {
    "1m": "1",
    "5m": "5",
    "15m": "15",
    "30m": "30",
    "1h": "60",
    "4h": "60",  # 通过 1h 重采样生成 4h
    "1d": "101",
    "1wk": "102",
    "1mo": "103",
}

_EM_RANGE_LMT = {
    "1d": 240,
    "5d": 320,
    "1mo": 400,
    "3mo": 500,
    "6mo": 500,
    "1y": 500,
    "2y": 600,
    "5y": 1300,
    "10y": 2600,
    "ytd": 300,
    "max": 2600,
}


def _to_eastmoney_fx_secid(symbol: str) -> tuple[str, str, str, int, float, str]:
    spec = _resolve_fx_spec(symbol)
    if spec:
        if not spec.get("eastmoney"):
            raise ValueError(f"东方财富适配器不支持 {spec['code']}")
        return (
            spec["eastmoney"],
            spec["code"],
            spec["currency"],
            spec["decimals"],
            spec["pip_size"],
            spec["display_name"],
        )
    s = symbol.strip().upper()
    if re.fullmatch(r"\d+\.\w+", s):
        _, code = s.split(".", 1)
        return s, code, "USD", 4, 0.0001, code
    raise ValueError(f"东方财富外汇适配器无法识别代码 '{symbol}'，请使用如 EURUSD、USDJPY、USDCNH 或 DXY")


def fetch_eastmoney_ohlcv(
    symbol: str,
    interval: str = "1h",
    range_str: str | None = "auto",
) -> dict[str, Any]:
    global _EM_COOLDOWN_UNTIL

    if interval not in _EM_KLT_MAP:
        raise ValueError(f"东方财富接口不支持周期 '{interval}'，可选: {sorted(_EM_KLT_MAP)}")
    if time.time() < _EM_COOLDOWN_UNTIL:
        raise RuntimeError("东方财富接口处于冷却期")

    secid, clean_code, currency, decimals, pip_size, display_name = _to_eastmoney_fx_secid(symbol)
    resolved_range = resolve_range(interval, range_str)
    lmt = _EM_RANGE_LMT.get(resolved_range, 300)
    if interval == "4h":
        lmt = max(lmt, 480)

    em_params = {
        "secid": secid,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58",
        "klt": _EM_KLT_MAP[interval],
        "fqt": "0",
        "end": "20500101",
        "lmt": str(lmt),
    }
    em_headers = {"Referer": "https://quote.eastmoney.com/", "Accept": "*/*"}

    raw: dict[str, Any] | list[Any] | None = None
    last_err: Exception | None = None
    for em_url in EASTMONEY_KLINE_URLS:
        try:
            raw = _http_get_json(em_url, params=em_params, headers=em_headers, timeout=8, direct=True)
            if isinstance(raw, dict) and raw.get("data"):
                break
        except Exception as exc:
            last_err = exc

    if raw is None or not isinstance(raw, dict) or not raw.get("data"):
        _EM_COOLDOWN_UNTIL = time.time() + _EM_COOLDOWN_SECONDS
        raise RuntimeError(f"请求东方财富外汇行情失败 ({symbol}, secid={secid}): {last_err}")

    d = raw["data"]
    klines = d.get("klines") or []
    is_intraday = interval in INTRADAY_INTERVALS
    raw_bars: list[dict[str, Any]] = []

    for line in klines:
        parts = line.split(",")
        if len(parts) < 6:
            continue
        dt_str = parts[0].strip()
        if len(dt_str) > 10:
            dt = datetime.strptime(dt_str[:16], "%Y-%m-%d %H:%M").replace(tzinfo=_CN_TZ)
            ts = int(dt.timestamp())
            date_str = dt.strftime("%Y-%m-%d")
        else:
            dt = datetime.strptime(dt_str[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            ts = int(dt.timestamp())
            date_str = dt_str[:10]

        raw_bars.append(
            {
                "ts": ts,
                "date_str": date_str,
                "open": parts[1],
                "close": parts[2],
                "high": parts[3],
                "low": parts[4],
                "volume": parts[5],
            }
        )

    bars = _sanitize_bars(raw_bars, is_intraday=is_intraday, decimals=decimals)
    if interval == "4h" and bars:
        bars = _resample_intraday_bars(bars, 14400, decimals=decimals)
    if not bars:
        raise RuntimeError(f"东方财富在 {symbol} ({interval}) 下无有效 K 线")

    pre_k = d.get("preKPrice")
    prev_close = round(float(pre_k), decimals) if _is_finite(pre_k) and float(pre_k) > 0 else bars[0]["open"]

    return {
        "provider": "eastmoney",
        "symbol": clean_code,
        "display_name": display_name,
        "currency": currency,
        "exchange": "FX",
        "decimals": decimals,
        "pip_size": pip_size,
        "interval": interval,
        "range": range_str or "auto",
        "resolved_range": resolved_range,
        "is_intraday": is_intraday,
        "last_price": bars[-1]["close"],
        "prev_close": prev_close,
        "bars": bars,
        "source": "eastmoney(1h->4h)" if interval == "4h" else "eastmoney(push2his)",
    }


def fetch_eastmoney_snapshot(symbol: str) -> dict[str, Any]:
    """拉取东方财富实时报价（优先 push2 快照，断开/冷却时自动降级 push2his 1 分钟线）。"""
    global _EM_QUOTE_COOLDOWN_UNTIL

    secid, clean_code, _, decimals, pip_size, _ = _to_eastmoney_fx_secid(symbol)
    cache_key = f"em:{secid}"
    now = time.time()
    with _CACHE_LOCK:
        cached = _TICK_CACHE.get(cache_key)
        if cached and (now - cached[0]) < TICK_CACHE_TTL_SECONDS:
            return cached[1]

    if now >= _EM_QUOTE_COOLDOWN_UNTIL:
        em_params = {"secid": secid, "fields": "f43,f57,f58,f59,f60"}
        em_headers = {"Referer": "https://quote.eastmoney.com/", "Accept": "*/*"}
        raw: dict[str, Any] | list[Any] | None = None
        for em_url in EASTMONEY_QUOTE_URLS:
            try:
                raw = _http_get_json(em_url, params=em_params, headers=em_headers, timeout=5, direct=True)
                if isinstance(raw, dict) and isinstance(raw.get("data"), dict):
                    break
            except Exception:
                raw = None

        if isinstance(raw, dict) and isinstance(raw.get("data"), dict):
            d = raw["data"]
            f43 = d.get("f43")
            if _is_finite(f43) and float(f43) > 0:
                scale_pow = int(d.get("f59")) if _is_finite(d.get("f59")) else decimals
                scale = 10 ** max(scale_pow, 0)
                mid = round(float(f43) / scale, decimals)
                out = {
                    "symbol": clean_code,
                    "bid": None,
                    "ask": None,
                    "mid": mid,
                    "spread": None,
                    "spread_pips": None,
                    "pip_size": pip_size,
                    "decimals": decimals,
                    "profile": "spot",
                    "ts": int(time.time()),
                    "source": "eastmoney(push2)",
                }
                with _CACHE_LOCK:
                    _TICK_CACHE[cache_key] = (now, out)
                return out
        _EM_QUOTE_COOLDOWN_UNTIL = time.time() + _EM_QUOTE_COOLDOWN_SECONDS

    # push2 断连或冷却时，降级到更稳定的 push2his 1m 末根收盘价
    kl = fetch_eastmoney_ohlcv(clean_code, interval="1m", range_str="1d")
    last_bar = kl["bars"][-1]
    out = {
        "symbol": clean_code,
        "bid": None,
        "ask": None,
        "mid": round(float(last_bar["close"]), decimals),
        "spread": None,
        "spread_pips": None,
        "pip_size": pip_size,
        "decimals": decimals,
        "profile": "spot",
        "ts": int(last_bar["time"]) if isinstance(last_bar["time"], int) else int(time.time()),
        "source": "eastmoney(push2his-1m)",
    }
    with _CACHE_LOCK:
        _TICK_CACHE[cache_key] = (now, out)
    return out


# ── 2.5 新浪财经外汇适配器（国内直连免代理，含人民币/日元/美元指数长历史） ────

_SINA_DAILY_COUNT = {
    "1d": 20,
    "5d": 30,
    "1mo": 30,
    "3mo": 90,
    "6mo": 180,
    "1y": 265,
    "2y": 530,
    "5y": 1300,
    "10y": 2600,
    "ytd": 265,
    "max": 5000,
}

_SINA_SCALE_MAP = {
    "5m": "5",
    "15m": "15",
    "30m": "30",
    "1h": "60",
    "4h": "60",
}


def _to_sina_fx_symbol(symbol: str) -> tuple[str, str, str, int, float, str]:
    spec = _resolve_fx_spec(symbol)
    if spec:
        sina_sym = spec.get("sina") or f"fx_s{spec['code'].lower()}"
        return (
            sina_sym,
            spec["code"],
            spec["currency"],
            spec["decimals"],
            spec["pip_size"],
            spec["display_name"],
        )
    s = symbol.strip()
    return s, s.upper(), "USD", 4, 0.0001, s.upper()


def _group_daily_bars(bars: list[dict[str, Any]], interval: str) -> list[dict[str, Any]]:
    if interval not in ("1wk", "1mo") or not bars:
        return bars
    grouped: dict[str, dict[str, Any]] = {}
    for b in bars:
        dt = datetime.strptime(str(b["time"]), "%Y-%m-%d")
        g_key = f"{dt.isocalendar()[0]}-W{dt.isocalendar()[1]:02d}" if interval == "1wk" else str(b["time"])[:7]
        cur = grouped.get(g_key)
        if cur is None:
            grouped[g_key] = dict(b)
        else:
            cur["time"] = b["time"]
            cur["high"] = max(cur["high"], b["high"])
            cur["low"] = min(cur["low"], b["low"])
            cur["close"] = b["close"]
            cur["volume"] += b["volume"]
    return list(grouped.values())


def fetch_sina_fx_ohlcv(symbol: str, interval: str = "1d", range_str: str | None = "auto") -> dict[str, Any]:
    """拉取新浪财经外汇历史日线或日内分时 K 线（免 Key、国内直连）。"""
    sina_sym, clean_code, currency, decimals, pip_size, display_name = _to_sina_fx_symbol(symbol)
    resolved_range = resolve_range(interval, range_str)
    sina_headers = {"Referer": "https://finance.sina.com.cn/"}

    if interval in ("1d", "1wk", "1mo"):
        text = _http_get_text(
            SINA_DAY_KLINE_URL,
            params={"symbol": sina_sym},
            headers=sina_headers,
            timeout=6,
            direct=True,
        )
        q1, q2 = text.find('"'), text.rfind('"')
        if q1 < 0 or q2 <= q1:
            raise RuntimeError(f"新浪外汇日线返回为空 ({sina_sym})")
        rows = [r for r in text[q1 + 1 : q2].split("|") if r.strip()]
        raw_bars: list[dict[str, Any]] = []
        # 新浪 getDayKLine 字段顺序: date, open, low, high, close
        for r in rows:
            parts = [p.strip() for p in r.split(",")]
            if len(parts) < 5 or not parts[0]:
                continue
            dt_str = parts[0][:10]
            try:
                ts = int(datetime.strptime(dt_str, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
            except ValueError:
                continue
            raw_bars.append(
                {
                    "ts": ts,
                    "date_str": dt_str,
                    "open": parts[1],
                    "low": parts[2],
                    "high": parts[3],
                    "close": parts[4],
                    "volume": 0.0,
                }
            )
        bars = _sanitize_bars(raw_bars, is_intraday=False, decimals=decimals)
        limit_n = _SINA_DAILY_COUNT.get(resolved_range, 265)
        if len(bars) > limit_n:
            bars = bars[-limit_n:]
        if interval in ("1wk", "1mo"):
            bars = _group_daily_bars(bars, interval)
        is_intraday = False
    elif interval in _SINA_SCALE_MAP:
        scale = _SINA_SCALE_MAP[interval]
        scale_sec = int(scale) * 60
        datalen = 480 if interval == "4h" else min(_EM_RANGE_LMT.get(resolved_range, 240), 500)
        text = _http_get_text(
            SINA_MIN_KLINE_URL,
            params={"symbol": sina_sym, "scale": scale, "datalen": str(datalen)},
            headers=sina_headers,
            timeout=6,
            direct=True,
        )
        p1, p2 = text.find("["), text.rfind("]")
        if p1 < 0 or p2 <= p1:
            raise RuntimeError(f"新浪外汇分时不支持或返回为空 ({sina_sym})")
        rows = json.loads(text[p1 : p2 + 1])
        raw_bars = []
        for row in rows:
            dt_str = str(row.get("d", "")).strip()
            if not dt_str:
                continue
            try:
                # 新浪 getMinKline 的 d 为 UTC+8 的 K 线结束时间，减去周期秒数对齐为起始 UTC 秒
                end_ts = int(datetime.strptime(dt_str[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=_CN_TZ).timestamp())
                ts = end_ts - scale_sec
            except ValueError:
                continue
            raw_bars.append(
                {
                    "ts": ts,
                    "open": row.get("o"),
                    "high": row.get("h"),
                    "low": row.get("l"),
                    "close": row.get("c"),
                    "volume": 0.0,
                }
            )
        bars = _sanitize_bars(raw_bars, is_intraday=True, decimals=decimals)
        if interval == "4h" and bars:
            bars = _resample_intraday_bars(bars, 14400, decimals=decimals)
        is_intraday = True
    else:
        raise ValueError(f"新浪外汇接口不支持周期 '{interval}'")

    if not bars:
        raise RuntimeError(f"新浪外汇在 {sina_sym} ({interval}) 下无有效 K 线")

    return {
        "provider": "sina",
        "symbol": clean_code,
        "display_name": display_name,
        "currency": currency,
        "exchange": "FX",
        "decimals": decimals,
        "pip_size": pip_size,
        "interval": interval,
        "range": range_str or "auto",
        "resolved_range": resolved_range,
        "is_intraday": is_intraday,
        "last_price": bars[-1]["close"],
        "prev_close": bars[-2]["close"] if len(bars) >= 2 else bars[0]["open"],
        "bars": bars,
        "source": "sina(1h->4h)" if interval == "4h" else "sina",
    }


def _parse_sina_hq_ts(time_str: str, date_str: str) -> int:
    """将新浪 hq.sinajs.cn 的 UTC+8 日期时间解析为 UTC 秒级时间戳。"""
    t_tok = time_str.strip()
    d_tok = date_str.strip()
    if len(d_tok) >= 10 and len(t_tok) >= 8:
        try:
            dt = datetime.strptime(f"{d_tok[:10]} {t_tok[:8]}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=_CN_TZ)
            return int(dt.timestamp())
        except ValueError:
            pass
    return int(time.time())


def _parse_sina_diniw_quote(parts: list[str], clean_code: str, decimals: int, pip_size: float) -> dict[str, Any]:
    """解析新浪美元指数 DINIW (11 字段格式: time, px, px, prev, ..., date)。"""
    if len(parts) < 11 or not _is_finite(parts[1]) or float(parts[1]) <= 0:
        raise RuntimeError(f"新浪 DINIW 实时字段无效: {parts[:4]}")
    return {
        "symbol": clean_code,
        "bid": None,
        "ask": None,
        "mid": round(float(parts[1]), decimals),
        "spread": None,
        "spread_pips": None,
        "pip_size": pip_size,
        "decimals": decimals,
        "profile": "spot",
        "ts": _parse_sina_hq_ts(parts[0], parts[10]),
        "source": "sina(hq)",
    }


def _parse_sina_fx_pair_quote(parts: list[str], clean_code: str, decimals: int, pip_size: float) -> dict[str, Any]:
    """解析新浪标准外汇对 fx_s* (18 字段格式: time, px, ask/alt, prev, ..., date)。"""
    if len(parts) < 18 or not _is_finite(parts[1]) or float(parts[1]) <= 0:
        raise RuntimeError(f"新浪外汇 {clean_code} 实时字段无效: {parts[:4]}")
    return {
        "symbol": clean_code,
        "bid": None,
        "ask": None,
        "mid": round(float(parts[1]), decimals),
        "spread": None,
        "spread_pips": None,
        "pip_size": pip_size,
        "decimals": decimals,
        "profile": "spot",
        "ts": _parse_sina_hq_ts(parts[0], parts[17]),
        "source": "sina(hq)",
    }


def fetch_sina_fx_quote(symbol: str) -> dict[str, Any]:
    """拉取新浪 hq.sinajs.cn 实时汇率快照（免 Key、国内直连、固定带 Referer 头）。"""
    sina_sym, clean_code, _, decimals, pip_size, _ = _to_sina_fx_symbol(symbol)
    cache_key = f"sina:{sina_sym}"
    now = time.time()
    with _CACHE_LOCK:
        cached = _TICK_CACHE.get(cache_key)
        if cached and (now - cached[0]) < TICK_CACHE_TTL_SECONDS:
            return cached[1]

    text = _http_get_text(
        f"{SINA_HQ_URL}{urllib.parse.quote(sina_sym)}",
        headers={"Referer": "https://finance.sina.com.cn/"},
        timeout=5,
        direct=True,
        encoding="gbk",
    )
    q1, q2 = text.find('"'), text.rfind('"')
    if q1 < 0 or q2 <= q1:
        raise RuntimeError(f"新浪实时汇率返回为空 ({sina_sym})")
    parts = text[q1 + 1 : q2].split(",")
    if sina_sym.upper() == "DINIW":
        out = _parse_sina_diniw_quote(parts, clean_code, decimals, pip_size)
    else:
        out = _parse_sina_fx_pair_quote(parts, clean_code, decimals, pip_size)

    with _CACHE_LOCK:
        _TICK_CACHE[cache_key] = (now, out)
    return out


def compute_cnh_cny_spread() -> dict[str, Any] | None:
    """批量拉取离岸/在岸人民币实时价并计算 CNH - CNY 汇差（单位: bps）。"""
    now = time.time()
    cache_key = "cnh_cny_spread"
    with _CACHE_LOCK:
        cached = _TICK_CACHE.get(cache_key)
        if cached and (now - cached[0]) < TICK_CACHE_TTL_SECONDS:
            return cached[1]

    try:
        text = _http_get_text(
            f"{SINA_HQ_URL}fx_susdcnh,fx_susdcny",
            headers={"Referer": "https://finance.sina.com.cn/"},
            timeout=5,
            direct=True,
            encoding="gbk",
        )
        parsed: dict[str, dict[str, Any]] = {}
        for line in text.strip().splitlines():
            if "=" not in line:
                continue
            lhs, rhs = line.split("=", 1)
            q1, q2 = rhs.find('"'), rhs.rfind('"')
            if q1 < 0 or q2 <= q1:
                continue
            parts = rhs[q1 + 1 : q2].split(",")
            if lhs.endswith("fx_susdcnh"):
                parsed["USDCNH"] = _parse_sina_fx_pair_quote(parts, "USDCNH", 4, 0.0001)
            elif lhs.endswith("fx_susdcny"):
                parsed["USDCNY"] = _parse_sina_fx_pair_quote(parts, "USDCNY", 4, 0.0001)
        if "USDCNH" in parsed and "USDCNY" in parsed:
            cnh = float(parsed["USDCNH"]["mid"])
            cny = float(parsed["USDCNY"]["mid"])
            spread_bps = round((cnh - cny) * 10000.0, 1)
            out = {
                "cnh": round(cnh, 4),
                "cny": round(cny, 4),
                "spread_bps": spread_bps,
                "source": "sina(hq)",
            }
            with _CACHE_LOCK:
                _TICK_CACHE[cache_key] = (now, out)
            return out
    except Exception:
        pass
    return None


# ── 3. Twelve Data 备源适配器（可选 TWELVEDATA_API_KEY，600s 缓存） ───────────

_TD_INTERVAL_MAP = {
    "1m": "1min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "1h": "1h",
    "4h": "4h",
    "1d": "1day",
    "1wk": "1week",
    "1mo": "1month",
}


def fetch_twelvedata_ohlcv(symbol: str, interval: str = "1h", range_str: str | None = "auto") -> dict[str, Any]:
    api_key = os.getenv("TWELVEDATA_API_KEY")
    if not api_key:
        raise ValueError("Twelve Data 数据源需要设置环境变量 TWELVEDATA_API_KEY")
    if interval not in _TD_INTERVAL_MAP:
        raise ValueError(f"Twelve Data 不支持周期 '{interval}'，可选: {sorted(_TD_INTERVAL_MAP)}")

    spec = _resolve_fx_spec(symbol)
    td_sym = spec["twelvedata"] if spec else symbol.strip().upper()
    clean_code = spec["code"] if spec else td_sym
    display_name = spec["display_name"] if spec else td_sym
    decimals = spec["decimals"] if spec else 5
    pip_size = spec["pip_size"] if spec else 0.0001
    currency = spec["currency"] if spec else "USD"

    resolved_range = resolve_range(interval, range_str)
    tkey = (clean_code, interval, resolved_range)
    now = time.time()
    with _CACHE_LOCK:
        cached = _TD_CACHE.get(tkey)
        if cached and (now - cached[0]) < TD_CACHE_TTL_SECONDS:
            return cached[1]

    outputsize = min(_EM_RANGE_LMT.get(resolved_range, 260), 500)
    raw = _http_get_json(
        TWELVEDATA_URL,
        params={
            "symbol": td_sym,
            "interval": _TD_INTERVAL_MAP[interval],
            "outputsize": str(outputsize),
            "timezone": "UTC",
            "apikey": api_key,
        },
        timeout=12,
    )
    if not isinstance(raw, dict) or raw.get("status") == "error" or not raw.get("values"):
        msg = raw.get("message") if isinstance(raw, dict) else str(raw)
        raise RuntimeError(f"Twelve Data 返回错误 ({td_sym}): {msg}")

    is_intraday = interval in INTRADAY_INTERVALS
    raw_bars: list[dict[str, Any]] = []
    for row in raw["values"]:
        dt_str = str(row.get("datetime", "")).strip()
        if not dt_str:
            continue
        if len(dt_str) > 10:
            dt = datetime.strptime(dt_str[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            ts = int(dt.timestamp())
            date_str = dt.strftime("%Y-%m-%d")
        else:
            dt = datetime.strptime(dt_str[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            ts = int(dt.timestamp())
            date_str = dt_str[:10]
        raw_bars.append(
            {
                "ts": ts,
                "date_str": date_str,
                "open": row.get("open"),
                "high": row.get("high"),
                "low": row.get("low"),
                "close": row.get("close"),
                "volume": row.get("volume", 0),
            }
        )

    bars = _sanitize_bars(raw_bars, is_intraday=is_intraday, decimals=decimals)
    if not bars:
        raise RuntimeError(f"Twelve Data 未解析出 {td_sym} 有效 K 线")

    out = {
        "provider": "twelvedata",
        "symbol": clean_code,
        "display_name": display_name,
        "currency": currency,
        "exchange": "FX",
        "decimals": decimals,
        "pip_size": pip_size,
        "interval": interval,
        "range": range_str or "auto",
        "resolved_range": resolved_range,
        "is_intraday": is_intraday,
        "last_price": bars[-1]["close"],
        "prev_close": bars[-2]["close"] if len(bars) >= 2 else bars[0]["open"],
        "bars": bars,
        "source": "twelvedata",
    }
    with _CACHE_LOCK:
        _TD_CACHE[tkey] = (now, out)
    return out


# ── 4. L1 实时报价：Swissquote BBO 主源 + 东财 push2 兜底 ─────────────────────

def fetch_swissquote_quote(symbol: str) -> dict[str, Any]:
    """拉取瑞士瑞讯银行公开 BBO 实时买一/卖一、点差及中间价（免 Key）。"""
    spec = _resolve_fx_spec(symbol)
    if not spec or not spec.get("swissquote"):
        raise ValueError(f"Swissquote BBO 不支持标的 '{symbol}'")

    base, quote = spec["swissquote"]
    clean_code = spec["code"]
    decimals = spec["decimals"]
    pip_size = spec["pip_size"]
    cache_key = f"sq:{base}/{quote}"

    now = time.time()
    with _CACHE_LOCK:
        cached = _TICK_CACHE.get(cache_key)
        if cached and (now - cached[0]) < TICK_CACHE_TTL_SECONDS:
            return cached[1]

    raw = _http_get_json(f"{SWISSQUOTE_BBO_URL}/{base}/{quote}", timeout=6)
    if not isinstance(raw, list) or not raw:
        raise RuntimeError(f"Swissquote 未返回 {clean_code} BBO 报价")

    best_bid: float | None = None
    best_ask: float | None = None
    best_profile = "standard"
    best_ts_ms: int | None = None

    priority = {"prime": 0, "elite": 1, "premium": 2, "standard": 3}
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        ts_val = entry.get("ts")
        if _is_finite(ts_val):
            best_ts_ms = int(float(ts_val))
        profiles = entry.get("spreadProfilePrices")
        if not isinstance(profiles, list) or not profiles:
            continue
        sorted_prof = sorted(profiles, key=lambda p: priority.get(str(p.get("spreadProfile", "")).lower(), 99))
        for p in sorted_prof:
            b, a = p.get("bid"), p.get("ask")
            if _is_finite(b) and _is_finite(a) and float(b) > 0 and float(a) > 0:
                best_bid = float(b)
                best_ask = float(a)
                best_profile = str(p.get("spreadProfile", "standard")).lower()
                break
        if best_bid is not None and best_ask is not None:
            break

    if best_bid is None or best_ask is None:
        raise RuntimeError(f"Swissquote BBO 报价字段无效 ({clean_code})")

    mid = (best_bid + best_ask) / 2.0
    spread = max(best_ask - best_bid, 0.0)
    spread_pips = round(spread / pip_size, 2) if pip_size > 0 else 0.0
    ts_sec = (best_ts_ms // 1000) if best_ts_ms and best_ts_ms > 10_000_000_000 else int(time.time())

    out = {
        "symbol": clean_code,
        "bid": round(best_bid, decimals),
        "ask": round(best_ask, decimals),
        "mid": round(mid, decimals),
        "spread": round(spread, decimals),
        "spread_pips": spread_pips,
        "pip_size": pip_size,
        "decimals": decimals,
        "profile": best_profile,
        "ts": ts_sec,
        "source": f"swissquote(BBO/{best_profile})",
    }
    with _CACHE_LOCK:
        _TICK_CACHE[cache_key] = (now, out)
    return out


def fetch_fx_live_quote(symbol: str) -> dict[str, Any]:
    """L1 实时报价总入口：G10/交叉盘优先 Swissquote BBO，人民币/DXY 优先新浪直连，逐级兜底。"""
    spec = _resolve_fx_spec(symbol)
    clean_code = spec["code"] if spec else symbol.strip().upper()
    if spec and spec.get("swissquote"):
        try:
            return fetch_swissquote_quote(clean_code)
        except Exception:
            pass
    try:
        return fetch_sina_fx_quote(clean_code)
    except Exception:
        pass
    if spec and spec.get("eastmoney"):
        try:
            return fetch_eastmoney_snapshot(clean_code)
        except Exception:
            pass
    elif not spec:
        return fetch_eastmoney_snapshot(symbol)

    yh = fetch_yahoo_ohlcv(clean_code, interval="1d", range_str="5d")
    decimals = int(yh.get("decimals", 4))
    return {
        "symbol": yh["symbol"],
        "bid": None,
        "ask": None,
        "mid": round(float(yh["last_price"]), decimals),
        "spread": None,
        "spread_pips": None,
        "pip_size": yh.get("pip_size", 0.0001),
        "decimals": decimals,
        "profile": "spot",
        "ts": int(time.time()),
        "source": "yahoo(spot)",
    }


def compute_usd_strength_snapshot() -> dict[str, Any]:
    """计算美元指数 (DXY) 实时强弱状态：均线位置 + 近 1 年百分位 + Z-Score。"""
    global _USD_STRENGTH_CACHE

    now = time.time()
    with _CACHE_LOCK:
        if _USD_STRENGTH_CACHE and (now - _USD_STRENGTH_CACHE[0]) < USD_STRENGTH_TTL_SECONDS:
            return _USD_STRENGTH_CACHE[1]

    hist = _get_fx_history("DXY", interval="1d", range_str="1y", force_refresh=False)
    bars = hist["bars"]
    closes = [float(b["close"]) for b in bars]
    try:
        q = fetch_fx_live_quote("DXY")
        dxy = float(q["mid"])
        live_source = q["source"]
    except Exception:
        dxy = float(hist["last_price"])
        live_source = hist.get("source", "yahoo")

    n = len(closes)
    sma20 = sum(closes[-20:]) / min(n, 20) if n else dxy
    sma60 = sum(closes[-60:]) / min(n, 60) if n else dxy
    mean_1y = sum(closes) / n if n else dxy
    var_1y = sum((v - mean_1y) ** 2 for v in closes) / n if n else 0.0
    std_1y = math.sqrt(var_1y)
    min_1y = min(closes) if closes else dxy
    max_1y = max(closes) if closes else dxy
    pct_1y = (sum(1 for v in closes if v <= dxy) / n * 100.0) if n else 50.0
    z_1y = ((dxy - mean_1y) / std_1y) if std_1y > 0 else 0.0

    if dxy > sma20 and dxy > sma60 and pct_1y >= 70.0:
        regime, tone = "美元强势", "strong"
    elif dxy > sma20 and dxy > sma60:
        regime, tone = "美元偏强", "bull"
    elif dxy < sma20 and dxy < sma60 and pct_1y <= 30.0:
        regime, tone = "美元弱势", "weak"
    elif dxy < sma20 and dxy < sma60:
        regime, tone = "美元偏弱", "bear"
    else:
        regime, tone = "中性震荡", "neutral"

    out = {
        "dxy": round(dxy, 3),
        "sma20": round(sma20, 3),
        "sma60": round(sma60, 3),
        "mean_1y": round(mean_1y, 3),
        "min_1y": round(min_1y, 3),
        "max_1y": round(max_1y, 3),
        "pct_1y": round(pct_1y, 1),
        "z_1y": round(z_1y, 2),
        "regime": regime,
        "tone": tone,
        "source": live_source,
        "cnh_cny": compute_cnh_cny_spread(),
    }
    with _CACHE_LOCK:
        _USD_STRENGTH_CACHE = (now, out)
    return out


# ── 4.5 人民币/USDT 场外溢价监控 & USDTCNH 折算 K 线 ─────────────────────────

_OKX_BAR_MAP = {
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1H",
    "4h": "4H",
    "1d": "1D",
    "1wk": "1W",
    "1mo": "1M",
}


def _clean_c2c_top_median(prices: list[float], top_n: int = 5) -> float:
    if not prices:
        raise ValueError("有效场外挂单数量不足")
    sample = prices[:top_n]
    return round(float(statistics.median(sample)), 4)


def fetch_okx_c2c_usdt_cny() -> dict[str, Any]:
    """拉取 OKX C2C USDT/CNY 盘口（跳过置顶与极小额挂单，取有效前 5 档中位数）。"""
    def _extract_side(side: str) -> tuple[float, int]:
        raw_text = _http_request_text(
            "GET",
            OKX_C2C_URL,
            params={
                "quoteCurrency": "cny",
                "baseCurrency": "usdt",
                "side": side,
                "paymentMethod": "all",
                "userType": "all",
                "showTrade": "false",
                "receivingAds": "false",
                "showFollow": "false",
                "showAlreadyTraded": "false",
                "isAbleFilter": "false",
            },
            headers={"Accept": "application/json"},
            timeout=8,
            direct=False,
        )
        data = json.loads(raw_text)
        rows = (data.get("data") or {}).get(side) or []
        valid_prices: list[float] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get("boostType") or row.get("isTop"):
                continue
            promo = row.get("promoBadgeInfoVo")
            if isinstance(promo, dict) and promo.get("badgeList"):
                continue
            px_raw = row.get("price")
            if not _is_finite(px_raw) or float(px_raw) <= 0:
                continue
            avail = float(row.get("availableAmount") or 0)
            min_amt = float(row.get("quoteMinAmountPerOrder") or 0)
            max_amt = float(row.get("quoteMaxAmountPerOrder") or 0)
            if avail < 100.0 or max_amt < 1000.0 or (max_amt > 0 and min_amt > max_amt):
                continue
            valid_prices.append(float(px_raw))
        return _clean_c2c_top_median(valid_prices, top_n=5), len(valid_prices)

    # OKX side=sell 为商家卖单（用户买 U 价 c2c_buy）；side=buy 为商家买单（用户卖 U 价 c2c_sell）
    c2c_buy, n_buy = _extract_side("sell")
    c2c_sell, n_sell = _extract_side("buy")
    return {
        "c2c_buy": c2c_buy,
        "c2c_sell": c2c_sell,
        "valid_buy_count": n_buy,
        "valid_sell_count": n_sell,
        "c2c_source": "OKX C2C",
    }


def _bn_c2c_hosts() -> list[str]:
    hosts = list(BINANCE_C2C_HOSTS)
    if _BN_PREFERRED_HOST in hosts:
        hosts.remove(_BN_PREFERRED_HOST)
        hosts.insert(0, _BN_PREFERRED_HOST)
    return hosts


def _get_binance_trade_methods() -> dict[str, str]:
    """获取币安 CNY 支付方式映射（Alipay/WeChat/Bank），缓存 10 分钟。"""
    global _BN_METHODS_CACHE, _BN_PREFERRED_HOST
    now = time.time()
    with _CACHE_LOCK:
        if _BN_METHODS_CACHE and (now - _BN_METHODS_CACHE[0]) < 600.0:
            return _BN_METHODS_CACHE[1]

    cn_names = {"ALIPAY": "支付宝", "BANK": "银行卡", "WECHAT": "微信", "QQWallet": "QQ钱包"}
    mapping = dict(cn_names)
    hdrs = {"User-Agent": BINANCE_SKILL_UA, "Accept": "application/json"}
    for host in _bn_c2c_hosts():
        try:
            raw = _http_get_json(
                f"{host}/bapi/c2c/v1/public/c2c/agent/trade-methods",
                params={"fiat": "CNY"},
                headers=hdrs,
                timeout=4,
                direct=False,
            )
            if isinstance(raw, dict) and raw.get("success") and isinstance(raw.get("data"), list):
                _BN_PREFERRED_HOST = host
                for item in raw["data"]:
                    ident = str(item.get("identifier", "")).strip()
                    if ident:
                        mapping[ident] = cn_names.get(ident, str(item.get("tradeMethodShortName") or ident))
                break
        except Exception:
            continue
    with _CACHE_LOCK:
        _BN_METHODS_CACHE = (now, mapping)
    return mapping


def _fetch_binance_agent_c2c() -> dict[str, Any]:
    """优先调用币安官方免鉴权 agent/ad-list (+ quote-price 兜底)，maxAmount>=5000 清洗后取前 5 档中位数。"""
    global _BN_PREFERRED_HOST
    methods_map = _get_binance_trade_methods()
    hdrs = {"User-Agent": BINANCE_SKILL_UA, "Accept": "application/json"}
    last_err: Exception | None = None

    for host in _bn_c2c_hosts():
        try:
            def _extract_agent_side(trade_type: str) -> tuple[float, int, list[str], str]:
                raw = _http_get_json(
                    f"{host}/bapi/c2c/v1/public/c2c/agent/ad-list",
                    params={"fiat": "CNY", "asset": "USDT", "tradeType": trade_type, "limit": "15"},
                    headers=hdrs,
                    timeout=5,
                    direct=False,
                )
                items = ((raw.get("data") or {}).get("items") or []) if isinstance(raw, dict) else []
                valid_prices: list[float] = []
                pay_tags: list[str] = []
                mins: list[float] = []
                maxs: list[float] = []
                for x in items:
                    if not isinstance(x, dict):
                        continue
                    px_raw = x.get("price")
                    if not _is_finite(px_raw) or float(px_raw) <= 0:
                        continue
                    min_amt = float(x.get("minTransAmount") or 0)
                    max_amt = float(x.get("maxTransAmount") or 0)
                    avail = x.get("tradableAmount")
                    avail_val = float(avail) if _is_finite(avail) else 999999.0
                    # 清洗小额引流单: maxTransAmount >= 5000 且可用数量 >= 50 USDT
                    if max_amt < 5000.0 or avail_val < 50.0 or (max_amt > 0 and min_amt > max_amt):
                        continue
                    valid_prices.append(float(px_raw))
                    if len(valid_prices) <= 5:
                        mins.append(min_amt)
                        maxs.append(max_amt)
                        for m in (x.get("tradeMethods") or []):
                            m_key = str(m.get("identifier") if isinstance(m, dict) else m)
                            m_cn = methods_map.get(m_key, m_key)
                            if m_cn and m_cn not in pay_tags:
                                pay_tags.append(m_cn)

                if valid_prices:
                    med = _clean_c2c_top_median(valid_prices, top_n=5)
                    lim_txt = f"{int(min(mins))}~{int(max(maxs))}" if mins and maxs else "--"
                    return med, len(valid_prices), pay_tags, lim_txt

                # 若 ad-list 清洗后为空，回退到官方 quote-price
                q_raw = _http_get_json(
                    f"{host}/bapi/c2c/v1/public/c2c/agent/quote-price",
                    params={"fiat": "CNY", "asset": "USDT", "tradeType": trade_type},
                    headers=hdrs,
                    timeout=5,
                    direct=False,
                )
                q_px = ((q_raw.get("data") or {}).get("price")) if isinstance(q_raw, dict) else None
                if not _is_finite(q_px) or float(q_px) <= 0:
                    raise RuntimeError(f"quote-price 无有效报价 ({trade_type})")
                return round(float(q_px), 4), 1, [], "quote-price"

            c2c_buy, n_buy, buy_pays, buy_lim = _extract_agent_side("BUY")
            c2c_sell, n_sell, sell_pays, sell_lim = _extract_agent_side("SELL")
            _BN_PREFERRED_HOST = host
            return {
                "c2c_buy": c2c_buy,
                "c2c_sell": c2c_sell,
                "valid_buy_count": n_buy,
                "valid_sell_count": n_sell,
                "c2c_source": "BN C2C",
                "c2c_detail": f"ad-list (max>=5000, 买U[{'/'.join(buy_pays) or '-'} {buy_lim}], 卖U[{'/'.join(sell_pays) or '-'} {sell_lim}])",
            }
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"币安 agent C2C 请求失败: {last_err}")


def fetch_binance_p2p_usdt_cny() -> dict[str, Any]:
    """拉取 Binance C2C USDT/CNY 盘口（优先官方 agent 接口，备选 adv/search 接口）。"""
    try:
        return _fetch_binance_agent_c2c()
    except Exception as agent_err:
        methods_map = _get_binance_trade_methods()
        hdrs = {"User-Agent": BINANCE_SKILL_UA}
        last_err: Exception = agent_err

        for search_url in BINANCE_P2P_URLS:
            try:
                def _extract_side(trade_type: str) -> tuple[float, int, list[str]]:
                    data = _http_post_json(
                        search_url,
                        json_body={
                            "fiat": "CNY",
                            "page": 1,
                            "rows": 20,
                            "tradeType": trade_type,
                            "asset": "USDT",
                            "countries": [],
                            "proMerchantAds": False,
                            "shieldMerchantAds": False,
                            "filterType": "all",
                            "publisherType": "merchant",
                        },
                        headers=hdrs,
                        timeout=6,
                        direct=False,
                    )
                    rows = (data.get("data") or []) if isinstance(data, dict) else []
                    valid_prices: list[float] = []
                    pay_tags: list[str] = []
                    for item in rows:
                        if not isinstance(item, dict):
                            continue
                        if item.get("privilegeType") is not None:
                            continue
                        adv = item.get("adv") or {}
                        px_raw = adv.get("price")
                        if not _is_finite(px_raw) or float(px_raw) <= 0:
                            continue
                        avail = float(adv.get("tradableQuantity") or 0)
                        min_amt = float(adv.get("minSingleTransAmount") or 0)
                        max_amt = float(adv.get("maxSingleTransAmount") or 0)
                        if avail < 50.0 or max_amt < 5000.0 or (max_amt > 0 and min_amt > max_amt):
                            continue
                        valid_prices.append(float(px_raw))
                        if len(valid_prices) <= 5:
                            for m in (adv.get("tradeMethods") or []):
                                m_key = str(m.get("identifier") if isinstance(m, dict) else m)
                                m_cn = methods_map.get(m_key, m_key)
                                if m_cn and m_cn not in pay_tags:
                                    pay_tags.append(m_cn)
                    return _clean_c2c_top_median(valid_prices, top_n=5), len(valid_prices), pay_tags

                c2c_buy, n_buy, buy_pays = _extract_side("BUY")
                c2c_sell, n_sell, sell_pays = _extract_side("SELL")
                return {
                    "c2c_buy": c2c_buy,
                    "c2c_sell": c2c_sell,
                    "valid_buy_count": n_buy,
                    "valid_sell_count": n_sell,
                    "c2c_source": "BN C2C",
                    "c2c_detail": f"adv/search (max>=5000, 买U[{'/'.join(buy_pays) or '-'}], 卖U[{'/'.join(sell_pays) or '-'}])",
                }
            except Exception as exc:
                last_err = exc
                continue
        raise RuntimeError(f"币安 C2C 主备接口均失败: {last_err}")


def fetch_usdt_usd_quote() -> tuple[float, str]:
    """拉取 USDT/USD 实时价格（优先 OKX SPOT，兜底 Yahoo USDT-USD）。"""
    try:
        raw = _http_get_json(OKX_TICKER_URL, params={"instId": "USDT-USD"}, timeout=6, direct=False)
        if isinstance(raw, dict) and raw.get("code") == "0" and raw.get("data"):
            px = raw["data"][0].get("last")
            if _is_finite(px) and float(px) > 0:
                return round(float(px), 5), "OKX(USDT-USD)"
    except Exception:
        pass
    _, bars = _fetch_yahoo_single("USDT-USD", "1d", "5d", 5)
    return round(float(bars[-1]["close"]), 5), "Yahoo(USDT-USD)"


def compute_usdt_cny_premium(force_refresh: bool = False) -> dict[str, Any]:
    """计算 USDT/CNY 场外买/卖价、理论折算价及相对 USDCNH 的溢价率（30s 缓存）。"""
    global _C2C_CACHE

    now = time.time()
    if not force_refresh:
        with _CACHE_LOCK:
            if _C2C_CACHE and (now - _C2C_CACHE[0]) < C2C_CACHE_TTL_SECONDS:
                return _C2C_CACHE[1]

    c2c_data: dict[str, Any] | None = None
    errors: list[str] = []
    for name, fn in (("binance", fetch_binance_p2p_usdt_cny), ("okx", fetch_okx_c2c_usdt_cny)):
        try:
            c2c_data = fn()
            break
        except Exception as exc:
            errors.append(f"{name}: {exc}")

    if c2c_data is None:
        with _CACHE_LOCK:
            if _C2C_CACHE:
                return _C2C_CACHE[1]
        raise RuntimeError(f"Binance C2C 与 OKX C2C 均不可用: {'; '.join(errors)}")

    usdt_usd, usdt_src = fetch_usdt_usd_quote()
    cnh_q = fetch_fx_live_quote("USDCNH")
    usdcnh = float(cnh_q["mid"])

    c2c_buy = float(c2c_data["c2c_buy"])
    c2c_sell = float(c2c_data["c2c_sell"])
    c2c_mid = round((c2c_buy + c2c_sell) / 2.0, 4)
    theoretical = round(usdcnh * usdt_usd, 4)
    premium_pct = round(((c2c_mid / usdcnh) - 1.0) * 100.0, 2) if usdcnh > 0 else 0.0
    depeg_pct = round((usdt_usd - 1.0) * 100.0, 3)

    out = {
        "c2c_buy": round(c2c_buy, 4),
        "c2c_sell": round(c2c_sell, 4),
        "c2c_mid": c2c_mid,
        "usdcnh": round(usdcnh, 4),
        "usdt_usd": round(usdt_usd, 5),
        "theoretical": theoretical,
        "premium_pct": premium_pct,
        "depeg_pct": depeg_pct,
        "c2c_source": c2c_data["c2c_source"],
        "c2c_detail": c2c_data.get("c2c_detail", ""),
        "inverted_spread": bool(c2c_buy < c2c_sell),
        "usdt_source": usdt_src,
        "fx_source": cnh_q["source"],
        "fx_ts": cnh_q.get("ts"),
        "valid_buy_count": c2c_data.get("valid_buy_count", 0),
        "valid_sell_count": c2c_data.get("valid_sell_count", 0),
        "updated_at": datetime.now().strftime("%H:%M:%S"),
    }
    with _CACHE_LOCK:
        _C2C_CACHE = (now, out)
    return out


def fetch_usdt_usd_ohlcv(interval: str = "1d", range_str: str | None = "auto") -> dict[str, Any]:
    """拉取 USDT-USD 历史 K 线（优先 OKX 300 根，长周期或失败时兜底 Yahoo）。"""
    resolved_range = resolve_range(interval, range_str)
    need_long_daily = interval == "1d" and resolved_range in ("2y", "5y", "10y", "max")

    if not need_long_daily and interval in _OKX_BAR_MAP:
        try:
            limit = 300
            raw = _http_get_json(
                OKX_CANDLES_URL,
                params={"instId": "USDT-USD", "bar": _OKX_BAR_MAP[interval], "limit": str(limit)},
                timeout=8,
                direct=False,
            )
            if isinstance(raw, dict) and raw.get("code") == "0" and raw.get("data"):
                is_intraday = interval in INTRADAY_INTERVALS
                raw_bars: list[dict[str, Any]] = []
                for row in raw["data"]:
                    if not isinstance(row, list) or len(row) < 5:
                        continue
                    ts_sec = int(row[0]) // 1000
                    # OKX 日线以 UTC+8 00:00 开盘，用 _CN_TZ 转日期才能与新浪 USDCNH 对齐
                    date_str = datetime.fromtimestamp(ts_sec, tz=_CN_TZ).strftime("%Y-%m-%d")
                    raw_bars.append(
                        {
                            "ts": ts_sec,
                            "date_str": date_str,
                            "open": row[1],
                            "high": row[2],
                            "low": row[3],
                            "close": row[4],
                            "volume": row[5] if len(row) > 5 else 0.0,
                        }
                    )
                bars = _sanitize_bars(raw_bars, is_intraday=is_intraday, decimals=5)
                if bars:
                    return {
                        "provider": "okx",
                        "symbol": "USDT-USD",
                        "is_intraday": is_intraday,
                        "bars": bars,
                        "source": "okx(USDT-USD)",
                    }
        except Exception:
            pass

    fetch_iv = "1h" if interval == "4h" else interval
    _, bars = _fetch_yahoo_single("USDT-USD", fetch_iv, resolved_range, 5)
    if interval == "4h":
        bars = _resample_intraday_bars(bars, 14400, decimals=5)
    return {
        "provider": "yahoo",
        "symbol": "USDT-USD",
        "is_intraday": interval in INTRADAY_INTERVALS,
        "bars": bars,
        "source": "yahoo(USDT-USD)",
    }


def fetch_usdtcnh_ohlcv(
    interval: str = "1d",
    range_str: str | None = "auto",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """合成理论折算 K 线: USDTCNH = USDCNH 历史 K 线 × USDT-USD 历史 K 线。"""
    cnh_hist = _get_fx_history("USDCNH", interval=interval, range_str=range_str, force_refresh=force_refresh)
    usdt_hist = fetch_usdt_usd_ohlcv(interval=interval, range_str=range_str)

    cnh_bars = cnh_hist["bars"]
    usdt_bars = usdt_hist["bars"]
    usdt_map = {b["time"]: b for b in usdt_bars}
    usdt_times = [b["time"] for b in usdt_bars]

    synth_bars: list[dict[str, Any]] = []
    last_u = usdt_bars[0]
    u_idx = 0

    for cb in cnh_bars:
        t = cb["time"]
        ub = usdt_map.get(t)
        if ub is None:
            while u_idx + 1 < len(usdt_times) and usdt_times[u_idx + 1] <= t:
                u_idx += 1
            ub = usdt_bars[u_idx] if usdt_times[u_idx] <= t else last_u
        else:
            last_u = ub
        o = round(float(cb["open"]) * float(ub["open"]), 4)
        c = round(float(cb["close"]) * float(ub["close"]), 4)
        h = round(max(float(cb["high"]) * float(ub["high"]), o, c), 4)
        l = round(min(float(cb["low"]) * float(ub["low"]), o, c), 4)
        synth_bars.append(
            {
                "time": t,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": 0.0,
            }
        )

    out = {
        "provider": "fx",
        "symbol": "USDTCNH",
        "display_name": "USDT折算人民币 (USDTCNH)",
        "currency": "CNH",
        "exchange": "SYNTH",
        "decimals": 4,
        "pip_size": 0.0001,
        "interval": interval,
        "range": range_str or "auto",
        "resolved_range": cnh_hist["resolved_range"],
        "is_intraday": cnh_hist["is_intraday"],
        "last_price": synth_bars[-1]["close"],
        "prev_close": synth_bars[-2]["close"] if len(synth_bars) >= 2 else synth_bars[0]["open"],
        "bars": synth_bars,
        "source": f"{cnh_hist.get('source', 'sina')} × {usdt_hist.get('source', 'okx')}",
    }

    try:
        c2c = compute_usdt_cny_premium()
        live_quote = {
            "symbol": "USDTCNH",
            "bid": None,
            "ask": None,
            "mid": c2c["theoretical"],
            "spread": None,
            "spread_pips": None,
            "pip_size": 0.0001,
            "decimals": 4,
            "profile": "synth",
            "ts": int(c2c.get("fx_ts") or time.time()),
            "source": f"折算 {c2c['usdt_usd']} | 场外 {c2c['c2c_mid']}",
        }
        return _merge_live_tick_into_bars(out, live_quote)
    except Exception:
        return out


# ── 5. 动静分离融合管道 (provider="fx") ───────────────────────────────────────

def _get_fx_history(
    symbol: str,
    interval: str,
    range_str: str | None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """低频获取外汇历史底图并长缓存（默认 10 分钟），主源 Yahoo + 兜底东财/TwelveData。"""
    spec = _resolve_fx_spec(symbol)
    clean_code = spec["code"] if spec else symbol.strip().upper()
    resolved_range = resolve_range(interval, range_str)
    hkey = (clean_code, interval, resolved_range)
    now = time.time()

    if not force_refresh:
        with _CACHE_LOCK:
            cached = _HIST_CACHE.get(hkey)
            if cached and (now - cached[0]) < HIST_CACHE_TTL_SECONDS:
                return cached[1]

    # 新浪日线全覆盖且响应 <1s；仅 DXY 日内分时和 1m/2m 走 Yahoo/东财优先
    if clean_code == "DXY" and interval in INTRADAY_INTERVALS:
        candidates: list[tuple[str, Any]] = [
            ("yahoo", lambda: fetch_yahoo_ohlcv(clean_code, interval=interval, range_str=range_str)),
            ("eastmoney", lambda: fetch_eastmoney_ohlcv(clean_code, interval=interval, range_str=range_str)),
        ]
    elif interval in ("1m", "2m"):
        candidates = [
            ("yahoo", lambda: fetch_yahoo_ohlcv(clean_code, interval=interval, range_str=range_str)),
            ("eastmoney", lambda: fetch_eastmoney_ohlcv(clean_code, interval=interval, range_str=range_str)),
        ]
    elif spec and spec.get("prefer_history") == "sina_yh":
        candidates = [
            ("sina", lambda: fetch_sina_fx_ohlcv(clean_code, interval=interval, range_str=range_str)),
            ("yahoo", lambda: fetch_yahoo_ohlcv(clean_code, interval=interval, range_str=range_str)),
        ]
    else:
        candidates = [
            ("sina", lambda: fetch_sina_fx_ohlcv(clean_code, interval=interval, range_str=range_str)),
            ("yahoo", lambda: fetch_yahoo_ohlcv(clean_code, interval=interval, range_str=range_str)),
            ("eastmoney", lambda: fetch_eastmoney_ohlcv(clean_code, interval=interval, range_str=range_str)),
        ]
    if os.getenv("TWELVEDATA_API_KEY"):
        candidates.append(
            ("twelvedata", lambda: fetch_twelvedata_ohlcv(clean_code, interval=interval, range_str=range_str))
        )

    errors: list[str] = []
    result: dict[str, Any] | None = None
    best_partial: dict[str, Any] | None = None
    for name, fn in candidates:
        try:
            cand = fn()
            if len(cand.get("bars") or []) < 5 and resolved_range != "1d":
                if best_partial is None or len(cand["bars"]) > len(best_partial["bars"]):
                    best_partial = cand
                errors.append(f"{name}: only {len(cand.get('bars') or [])} bars")
                continue
            result = cand
            break
        except Exception as exc:
            errors.append(f"{name}: {exc}")

    if result is None:
        result = best_partial

    if result is None:
        with _CACHE_LOCK:
            stale = _HIST_CACHE.get(hkey)
            if stale:
                return stale[1]
        raise RuntimeError(f"所有外汇历史数据源均不可用 ({clean_code}): {'; '.join(errors)}")

    with _CACHE_LOCK:
        _HIST_CACHE[hkey] = (now, result)
    return result


def _merge_live_tick_into_bars(
    hist: dict[str, Any],
    quote: dict[str, Any],
) -> dict[str, Any]:
    """将 L1 实时报价合并至历史 K 线尾部；若 tick 早于末根 K 线则仅更新价签，不回写旧时间戳。"""
    decimals = int(hist.get("decimals", 5))
    px = round(float(quote["mid"]), decimals)
    out = dict(hist)
    bars = [dict(b) for b in hist["bars"]]
    interval = hist["interval"]
    tick_ts = int(quote.get("ts") or time.time())
    stale_tick = False

    if bars:
        if hist["is_intraday"]:
            b_sec = _BUCKET_SECONDS.get(interval, 3600)
            b_ts = (tick_ts // b_sec) * b_sec
            last_ts = int(bars[-1]["time"])
            if b_ts > last_ts:
                prev_c = float(bars[-1]["close"])
                bars.append(
                    {
                        "time": b_ts,
                        "open": prev_c,
                        "high": round(max(prev_c, px), decimals),
                        "low": round(min(prev_c, px), decimals),
                        "close": px,
                        "volume": 0.0,
                    }
                )
            elif b_ts == last_ts:
                cur = bars[-1]
                cur["close"] = px
                cur["high"] = round(max(float(cur["high"]), px), decimals)
                cur["low"] = round(min(float(cur["low"]), px), decimals)
            else:
                stale_tick = True
        else:
            tick_date = datetime.fromtimestamp(tick_ts, tz=timezone.utc).strftime("%Y-%m-%d")
            last_date = str(bars[-1]["time"])
            if tick_date >= last_date:
                cur = bars[-1]
                cur["close"] = px
                cur["high"] = round(max(float(cur["high"]), px), decimals)
                cur["low"] = round(min(float(cur["low"]), px), decimals)
            else:
                stale_tick = True

    out["provider"] = "fx"
    out["bars"] = bars
    out["last_price"] = px
    out["quote"] = quote
    tag = f"{quote.get('source', 'live')}(quote-only)" if stale_tick else quote.get("source", "live")
    out["source"] = f"{hist.get('source', 'sina')} + {tag}"
    return out


def fetch_fx_composite(
    symbol: str,
    interval: str = "1h",
    range_str: str | None = "auto",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """动静分离外汇主通道：10 分钟缓存历史底图 + L1 Swissquote BBO / 东财实时报价。"""
    hist = _get_fx_history(symbol, interval=interval, range_str=range_str, force_refresh=force_refresh)
    try:
        quote = fetch_fx_live_quote(hist["symbol"])
        return _merge_live_tick_into_bars(hist, quote)
    except Exception:
        out = dict(hist)
        out["provider"] = "fx"
        out["bars"] = [dict(b) for b in hist["bars"]]
        return out


# ── 6. 本地 CSV 适配器 ────────────────────────────────────────────────────────

def _parse_datetime_token(token: str) -> tuple[int, str, bool]:
    s = token.strip()
    if s.isdigit():
        ts = int(s)
        if ts > 10_000_000_000:
            ts //= 1000
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        return ts, dt.strftime("%Y-%m-%d"), True

    for fmt, has_time in (
        ("%Y-%m-%d %H:%M:%S", True),
        ("%Y-%m-%d %H:%M", True),
        ("%Y-%m-%dT%H:%M:%S", True),
        ("%Y-%m-%dT%H:%M:%SZ", True),
        ("%Y/%m/%d %H:%M:%S", True),
        ("%Y-%m-%d", False),
        ("%Y/%m/%d", False),
    ):
        try:
            dt = datetime.strptime(s[:19] if "T" in s and s.endswith("Z") else s, fmt)
            dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp()), dt.strftime("%Y-%m-%d"), has_time
        except ValueError:
            continue

    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    has_time = not (dt.hour == 0 and dt.minute == 0 and dt.second == 0 and len(s) <= 10)
    return int(dt.timestamp()), dt.strftime("%Y-%m-%d"), has_time


def load_csv_ohlcv(csv_path: str, symbol: str | None = None) -> dict[str, Any]:
    """从本地 CSV 读取 OHLCV 行情，兼容大小写列名与可选 Volume/Date 列。"""
    p = Path(csv_path)
    if not p.exists():
        raise FileNotFoundError(f"CSV 文件不存在: {csv_path}")

    with open(p, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError(f"CSV 文件为空或缺少表头: {csv_path}")
        col_map = {c.strip().lower(): c for c in reader.fieldnames}

        date_col = next((col_map[k] for k in ("date", "datetime", "timestamp", "time") if k in col_map), None)
        open_col = col_map.get("open")
        high_col = col_map.get("high")
        low_col = col_map.get("low")
        close_col = col_map.get("close") or col_map.get("adjclose") or col_map.get("price")
        vol_col = col_map.get("volume") or col_map.get("vol")
        ticker_col = col_map.get("ticker") or col_map.get("symbol")

        if not close_col:
            raise ValueError(f"CSV 缺少 Close 收盘价列，当前列: {reader.fieldnames}")

        raw_bars: list[dict[str, Any]] = []
        any_intraday = False
        inferred_sym = symbol

        for idx, row in enumerate(reader):
            c_val = row.get(close_col)
            if not _is_finite(c_val):
                continue
            c_num = float(c_val)  # type: ignore[arg-type]
            o_num = float(row[open_col]) if open_col and _is_finite(row.get(open_col)) else c_num
            h_num = float(row[high_col]) if high_col and _is_finite(row.get(high_col)) else max(o_num, c_num)
            l_num = float(row[low_col]) if low_col and _is_finite(row.get(low_col)) else min(o_num, c_num)
            v_num = float(row[vol_col]) if vol_col and _is_finite(row.get(vol_col)) else 0.0

            if not inferred_sym and ticker_col and row.get(ticker_col):
                inferred_sym = row[ticker_col].strip()

            if date_col and row.get(date_col):
                ts, date_str, has_time = _parse_datetime_token(row[date_col])
                any_intraday = any_intraday or has_time
            else:
                ts = 1704067200 + idx * 86400
                date_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")

            raw_bars.append(
                {
                    "ts": ts,
                    "date_str": date_str,
                    "open": o_num,
                    "high": h_num,
                    "low": l_num,
                    "close": c_num,
                    "volume": v_num,
                }
            )

    sym_name = (inferred_sym or p.stem).upper()
    spec = _resolve_fx_spec(sym_name)
    decimals = spec["decimals"] if spec else 5
    bars = _sanitize_bars(raw_bars, is_intraday=any_intraday, decimals=decimals)
    if not bars:
        raise ValueError(f"CSV 中未解析出有效 OHLCV K 线: {csv_path}")

    return {
        "provider": "csv",
        "symbol": sym_name,
        "display_name": spec["display_name"] if spec else sym_name,
        "currency": spec["currency"] if spec else "USD",
        "exchange": "CSV",
        "decimals": decimals,
        "pip_size": spec["pip_size"] if spec else 0.0001,
        "interval": "intraday" if any_intraday else "1d",
        "range": "csv",
        "resolved_range": "csv",
        "is_intraday": any_intraday,
        "last_price": bars[-1]["close"],
        "prev_close": bars[0]["open"],
        "bars": bars,
        "source": "csv",
    }


# ── 统一调度入口 ──────────────────────────────────────────────────────────────

def fetch_ohlcv(
    symbol_spec: str,
    interval: str = "1h",
    range_str: str | None = "auto",
    provider: str | None = None,
    default_provider: str = "fx",
    use_cache: bool = True,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """统一外汇多源拉取入口，支持 ``provider:SYMBOL``、自动路由与动静分离缓存。"""
    if interval not in VALID_INTERVALS:
        raise ValueError(f"不支持的周期 '{interval}'，可选: {sorted(VALID_INTERVALS)}")

    prov, sym = parse_symbol(symbol_spec, explicit_provider=provider, default_provider=default_provider)
    resolved_range = resolve_range(interval, range_str)
    cache_key = (prov, sym, interval, resolved_range, "fx")
    now = time.time()

    if prov == "fx":
        if sym == "USDTCNH":
            return fetch_usdtcnh_ohlcv(interval=interval, range_str=range_str, force_refresh=force_refresh)
        return fetch_fx_composite(sym, interval=interval, range_str=range_str, force_refresh=force_refresh)

    if use_cache and not force_refresh and prov != "csv":
        with _CACHE_LOCK:
            cached = _CACHE.get(cache_key)
            if cached and (now - cached[0]) < CACHE_TTL_SECONDS:
                return cached[1]

    if prov == "yahoo":
        result = fetch_yahoo_ohlcv(sym, interval=interval, range_str=range_str)
    elif prov == "eastmoney":
        result = fetch_eastmoney_ohlcv(sym, interval=interval, range_str=range_str)
    elif prov == "sina":
        result = fetch_sina_fx_ohlcv(sym, interval=interval, range_str=range_str)
    elif prov == "twelvedata":
        result = fetch_twelvedata_ohlcv(sym, interval=interval, range_str=range_str)
    elif prov == "csv":
        result = load_csv_ohlcv(sym)
    else:
        raise ValueError(f"未知数据源: {prov}")

    if use_cache and prov != "csv":
        with _CACHE_LOCK:
            _CACHE[cache_key] = (now, result)

    return result
