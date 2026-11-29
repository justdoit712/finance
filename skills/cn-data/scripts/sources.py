"""
sources.py — 免费 A 股多源聚合采集层。

整合来源:
1. TDX TCP (tdx_client.py + adjust.py 仿射复权) — 日/周/月/分钟线主力，抗封 IP
2. 东方财富 HTTP (push2his / push2 clist / datacenter-web / np-anotice) — 备用K线、板块、龙虎榜席位、机构调研、公告
3. 腾讯财经 HTTP (web.ifzq.gtimg.cn) — 日线前复权备用与交叉核对
4. 新浪财经 HTTP (hq.sinajs.cn / feed.mix.sina.com.cn) — 实时行情快照、指数概览、财经快讯
5. 巨潮资讯 HTTP (cninfo.com.cn/new/hisAnnouncement/query) — 权威公告与 PDF 直链

注: 2024-08-19 起交易所已停披露每日北向资金净买入，本模块不包含已失效的日度北向净流入接口。
"""
from __future__ import annotations

import random
import re
import time
from datetime import datetime, timedelta
from typing import Any

import pandas as pd
import requests

try:
    from .adjust import apply_adjustment
    from .tdx_client import AShareSymbol, TdxClient, parse_ashare_code
except (ImportError, ValueError):
    from adjust import apply_adjustment
    from tdx_client import AShareSymbol, TdxClient, parse_ashare_code

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

MARKET_INDICES = [
    ("000001.SH", "上证指数"),
    ("000300.SH", "沪深300"),
    ("399001.SZ", "深证成指"),
    ("399006.SZ", "创业板指"),
    ("000905.SH", "中证500"),
    ("000688.SH", "科创50"),
    ("000852.SH", "中证1000"),
]


def _make_session(referer: str) -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": referer})
    return s


_EM_SESSION = _make_session("https://quote.eastmoney.com/")
_SINA_SESSION = _make_session("https://finance.sina.com.cn/")
_TX_SESSION = _make_session("https://gu.qq.com/")
_CNINFO_SESSION = _make_session("https://www.cninfo.com.cn/new/commonUrl/pageOfSearch?url=disclosure/list/search")


def _http_req(
    session: requests.Session,
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 12,
    retries: int = 2,
) -> requests.Response:
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = session.request(method, url, params=params, data=data, headers=headers, timeout=timeout)
            resp.raise_for_status()
            return resp
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(0.5 * (attempt + 1) + random.uniform(0.05, 0.25))
    raise RuntimeError(f"HTTP 请求失败 ({url}): {last_err}")


def _em_secid(sym: AShareSymbol) -> str:
    prefix = "1" if sym.market == "sh" else "0"
    return f"{prefix}.{sym.code}"


# ── 1. K 线数据（TDX / 东财 / 腾讯） ────────────────────────────────────────────

def fetch_kline_tdx(
    symbol: str,
    interval: str = "1d",
    count: int = 500,
    adjust: str = "qfq",
) -> tuple[pd.DataFrame, dict[str, Any]]:
    sym = parse_ashare_code(symbol)
    with TdxClient() as cli:
        raw_df = cli.get_kline(sym.ts_code, interval=interval, count=count)
        if raw_df.empty:
            raise RuntimeError(f"TDX 未返回 {sym.ts_code} ({interval}) 数据")

        if adjust == "none" or sym.is_index:
            out_df = raw_df
            events_cnt = 0
        else:
            events = cli.get_xdxr(sym.ts_code)
            events_cnt = len(events)
            decimals = 3 if sym.is_etf else 2
            if interval == "1d":
                out_df = apply_adjustment(raw_df, events, adjust=adjust, decimals=decimals)
            else:
                # 分钟/周/月线按日期对齐日级仿射因子
                tmp = raw_df.copy()
                tmp["__orig_dt"] = tmp["date"]
                tmp["date"] = tmp["date"].astype(str).str[:10]
                out_df = apply_adjustment(tmp, events, adjust=adjust, decimals=decimals)
                out_df["date"] = out_df["__orig_dt"]
                out_df = out_df.drop(columns=["__orig_dt"])

        meta = {
            "ts_code": sym.ts_code,
            "source": f"tdx({cli.active_host})",
            "interval": interval,
            "adjust": adjust,
            "xdxr_events": events_cnt,
        }
        return out_df, meta


def fetch_kline_eastmoney(
    symbol: str,
    interval: str = "1d",
    count: int = 500,
    adjust: str = "qfq",
) -> tuple[pd.DataFrame, dict[str, Any]]:
    klt_map = {"1m": "1", "5m": "5", "15m": "15", "30m": "30", "1h": "60", "1d": "101", "1wk": "102", "1mo": "103"}
    if interval not in klt_map:
        raise ValueError(f"东方财富不支持周期 '{interval}'")
    fqt_map = {"none": "0", "qfq": "1", "hfq": "2"}
    if adjust not in fqt_map:
        raise ValueError(f"不支持复权方式 '{adjust}'")

    sym = parse_ashare_code(symbol)
    resp = _http_req(
        _EM_SESSION,
        "GET",
        "https://push2his.eastmoney.com/api/qt/stock/kline/get",
        params={
            "secid": _em_secid(sym),
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57",
            "klt": klt_map[interval],
            "fqt": fqt_map[adjust],
            "end": "20500101",
            "lmt": str(int(count)),
        },
    )
    payload = resp.json()
    data = payload.get("data") or {}
    lines = data.get("klines") or []
    if not lines:
        raise RuntimeError(f"东方财富未返回 {sym.ts_code} ({interval}) 数据")

    rows: list[dict[str, Any]] = []
    for line in lines:
        parts = line.split(",")
        if len(parts) < 6:
            continue
        rows.append(
            {
                "date": parts[0].strip(),
                "open": float(parts[1]),
                "close": float(parts[2]),
                "high": float(parts[3]),
                "low": float(parts[4]),
                "volume": float(parts[5]),
                "amount": float(parts[6]) if len(parts) > 6 and parts[6] else 0.0,
            }
        )
    df = pd.DataFrame(rows)
    if not df.empty:
        df = df[["date", "open", "high", "low", "close", "volume", "amount"]].sort_values("date").reset_index(drop=True)
    meta = {
        "ts_code": sym.ts_code,
        "name": data.get("name", sym.code),
        "source": "eastmoney",
        "interval": interval,
        "adjust": adjust,
    }
    return df, meta


def fetch_kline_tencent(
    symbol: str,
    interval: str = "1d",
    count: int = 500,
    adjust: str = "qfq",
) -> tuple[pd.DataFrame, dict[str, Any]]:
    period_map = {"1d": "day", "1wk": "week", "1mo": "month"}
    if interval not in period_map:
        raise ValueError(f"腾讯财经 K 线仅支持 {sorted(period_map)}，当前 '{interval}'")
    if adjust not in ("none", "qfq", "hfq"):
        raise ValueError(f"不支持复权方式 '{adjust}'")

    sym = parse_ashare_code(symbol)
    adj_param = "" if adjust == "none" else adjust
    period = period_map[interval]
    resp = _http_req(
        _TX_SESSION,
        "GET",
        "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
        params={"param": f"{sym.sina_code},{period},,,{int(count)},{adj_param}"},
    )
    payload = resp.json()
    stock_data = (payload.get("data") or {}).get(sym.sina_code) or {}
    key_candidates = [f"{adjust}{period}" if adjust != "none" else period, period, f"qfq{period}", f"hfq{period}"]
    bars = None
    for k in key_candidates:
        if k in stock_data and stock_data[k]:
            bars = stock_data[k]
            break
    if not bars:
        raise RuntimeError(f"腾讯财经未返回 {sym.ts_code} ({interval}) 数据")

    rows: list[dict[str, Any]] = []
    for item in bars:
        # [date, open, close, high, low, volume, ...]
        if len(item) < 6:
            continue
        rows.append(
            {
                "date": str(item[0])[:10],
                "open": float(item[1]),
                "close": float(item[2]),
                "high": float(item[3]),
                "low": float(item[4]),
                "volume": float(item[5]),
                "amount": 0.0,
            }
        )
    df = pd.DataFrame(rows)
    if not df.empty:
        df = df[["date", "open", "high", "low", "close", "volume", "amount"]].sort_values("date").reset_index(drop=True)
    meta = {
        "ts_code": sym.ts_code,
        "source": "tencent",
        "interval": interval,
        "adjust": adjust,
    }
    return df, meta


def fetch_kline(
    symbol: str,
    interval: str = "1d",
    count: int = 500,
    adjust: str = "qfq",
    source: str = "auto",
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """统一多源 K 线拉取接口 (auto = TDX -> 东方财富 -> 腾讯)。"""
    src = source.lower().strip()
    if src == "tdx":
        return fetch_kline_tdx(symbol, interval=interval, count=count, adjust=adjust)
    if src == "eastmoney":
        return fetch_kline_eastmoney(symbol, interval=interval, count=count, adjust=adjust)
    if src == "tencent":
        return fetch_kline_tencent(symbol, interval=interval, count=count, adjust=adjust)
    if src != "auto":
        raise ValueError(f"未知数据源 '{source}'，可选: auto, tdx, eastmoney, tencent")

    errors: list[str] = []
    for name, fn in (
        ("tdx", fetch_kline_tdx),
        ("eastmoney", fetch_kline_eastmoney),
        ("tencent", fetch_kline_tencent),
    ):
        if name == "tencent" and interval not in ("1d", "1wk", "1mo"):
            continue
        try:
            return fn(symbol, interval=interval, count=count, adjust=adjust)
        except Exception as exc:
            errors.append(f"{name}: {exc}")
    raise RuntimeError(f"所有免费数据源均拉取失败 ({symbol}): " + " | ".join(errors))


# ── 2. 新浪实时快照 & 市场概览 ─────────────────────────────────────────────────

def fetch_spot(symbols: list[str]) -> pd.DataFrame:
    """批量通过新浪 hq.sinajs.cn 获取个股 / ETF / 指数实时快照。"""
    parsed = [parse_ashare_code(s) for s in symbols]
    if not parsed:
        return pd.DataFrame()
    code_map = {p.sina_code: p for p in parsed}
    url = "https://hq.sinajs.cn/list=" + ",".join(code_map.keys())
    resp = _http_req(_SINA_SESSION, "GET", url)
    try:
        text = resp.content.decode("gbk")
    except Exception:
        text = resp.content.decode("utf-8", errors="replace")

    rows: list[dict[str, Any]] = []
    for line in text.strip().splitlines():
        m = re.match(r'var\s+hq_str_(\w+)="(.*)"\s*;?\s*$', line.strip())
        if not m or not m.group(2):
            continue
        sina_code, raw_vals = m.group(1), m.group(2).split(",")
        sym = code_map.get(sina_code)
        if sym is None or len(raw_vals) < 10:
            continue
        op = float(raw_vals[1] or 0)
        prev = float(raw_vals[2] or 0)
        cur = float(raw_vals[3] or 0)
        hi = float(raw_vals[4] or 0)
        lo = float(raw_vals[5] or 0)
        vol = float(raw_vals[8] or 0)
        amt = float(raw_vals[9] or 0)
        pct = round((cur - prev) / prev * 100.0, 2) if prev > 0 else 0.0
        rows.append(
            {
                "ts_code": sym.ts_code,
                "name": raw_vals[0],
                "price": cur,
                "pct_chg": pct,
                "open": op,
                "prev_close": prev,
                "high": hi,
                "low": lo,
                "volume": vol,
                "amount": amt,
                "date": raw_vals[30] if len(raw_vals) > 30 else "",
                "time": raw_vals[31] if len(raw_vals) > 31 else "",
            }
        )
    return pd.DataFrame(rows)


def fetch_market_overview() -> pd.DataFrame:
    df = fetch_spot([code for code, _ in MARKET_INDICES])
    if df.empty:
        return df
    name_map = dict(MARKET_INDICES)
    df["name"] = df["ts_code"].map(lambda c: name_map.get(c, c))
    return df


# ── 3. 东方财富板块 / 龙虎榜 / 机构调研 ────────────────────────────────────────

def fetch_sectors(kind: str = "industry", limit: int = 30) -> pd.DataFrame:
    """获取东方财富行业/概念板块涨跌幅排行 (push2 clist/get)。"""
    fs = "m:90+t:2+f:!50" if kind == "industry" else "m:90+t:3+f:!50"
    resp = _http_req(
        _EM_SESSION,
        "GET",
        "https://push2.eastmoney.com/api/qt/clist/get",
        params={
            "pn": 1,
            "pz": int(limit),
            "po": 1,
            "np": 1,
            "fltt": 2,
            "invt": 2,
            "fid": "f3",
            "fs": fs,
            "fields": "f12,f14,f2,f3,f4,f8,f20,f128,f140,f136",
        },
    )
    diff = (resp.json().get("data") or {}).get("diff") or []
    rows = [
        {
            "board_code": r.get("f12"),
            "board_name": r.get("f14"),
            "close": r.get("f2"),
            "pct_chg": r.get("f3"),
            "turnover_pct": r.get("f8"),
            "lead_stock": r.get("f128"),
            "lead_pct": r.get("f136"),
        }
        for r in diff
    ]
    return pd.DataFrame(rows)


def fetch_sector_stocks(board_code: str, limit: int = 50) -> pd.DataFrame:
    """获取指定东财板块代码（如 BK1036）的成分股实时快照。"""
    code = board_code.strip().upper()
    resp = _http_req(
        _EM_SESSION,
        "GET",
        "https://push2.eastmoney.com/api/qt/clist/get",
        params={
            "pn": 1,
            "pz": int(limit),
            "po": 1,
            "np": 1,
            "fltt": 2,
            "invt": 2,
            "fid": "f3",
            "fs": f"b:{code}+f:!50",
            "fields": "f12,f14,f2,f3,f8,f9,f23,f20",
        },
    )
    diff = (resp.json().get("data") or {}).get("diff") or []
    rows = [
        {
            "code": r.get("f12"),
            "name": r.get("f14"),
            "price": r.get("f2"),
            "pct_chg": r.get("f3"),
            "turnover_pct": r.get("f8"),
            "pe_dyn": r.get("f9"),
            "pb": r.get("f23"),
            "mkt_cap": r.get("f20"),
        }
        for r in diff
    ]
    return pd.DataFrame(rows)


def _normalize_ymd(date_str: str) -> str:
    if not date_str:
        return datetime.now().strftime("%Y-%m-%d")
    s = date_str.strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s[:10]


def fetch_dragon_tiger(date: str = "", size: int = 30) -> pd.DataFrame:
    """获取龙虎榜上榜个股（自动向前回退至最近有数据的交易日）。"""
    target = _normalize_ymd(date)
    for offset in range(0, 7):
        d_str = (datetime.strptime(target, "%Y-%m-%d") - timedelta(days=offset)).strftime("%Y-%m-%d")
        resp = _http_req(
            _EM_SESSION,
            "GET",
            "https://datacenter-web.eastmoney.com/api/data/v1/get",
            params={
                "reportName": "RPT_DAILYBILLBOARD_DETAILSNEW",
                "columns": "SECURITY_CODE,SECURITY_NAME_ABBR,CHANGE_RATE,BILLBOARD_NET_AMT,"
                "BILLBOARD_BUY_AMT,BILLBOARD_SELL_AMT,EXPLANATION,TRADE_DATE",
                "sortTypes": -1,
                "sortColumns": "BILLBOARD_NET_AMT",
                "pageNumber": 1,
                "pageSize": int(size),
                "filter": f"(TRADE_DATE<='{d_str}')(TRADE_DATE>='{d_str}')",
            },
        )
        rows = (resp.json().get("result") or {}).get("data") or []
        if rows:
            out = [
                {
                    "date": str(r.get("TRADE_DATE", ""))[:10],
                    "code": r.get("SECURITY_CODE", ""),
                    "name": r.get("SECURITY_NAME_ABBR", ""),
                    "pct_chg": r.get("CHANGE_RATE"),
                    "net_buy_yi": round(float(r["BILLBOARD_NET_AMT"]) / 1e8, 3)
                    if r.get("BILLBOARD_NET_AMT") is not None
                    else None,
                    "buy_yi": round(float(r["BILLBOARD_BUY_AMT"]) / 1e8, 3)
                    if r.get("BILLBOARD_BUY_AMT") is not None
                    else None,
                    "sell_yi": round(float(r["BILLBOARD_SELL_AMT"]) / 1e8, 3)
                    if r.get("BILLBOARD_SELL_AMT") is not None
                    else None,
                    "reason": r.get("EXPLANATION", ""),
                }
                for r in rows
            ]
            return pd.DataFrame(out)
    return pd.DataFrame()


def fetch_dragon_tiger_seats(date: str = "", size: int = 60) -> pd.DataFrame:
    """获取龙虎榜营业部席位明细（区分机构、游资、拉萨散户席位及沪深股通席位）。"""
    target = _normalize_ymd(date)
    for offset in range(0, 7):
        d_str = (datetime.strptime(target, "%Y-%m-%d") - timedelta(days=offset)).strftime("%Y-%m-%d")
        resp = _http_req(
            _EM_SESSION,
            "GET",
            "https://datacenter-web.eastmoney.com/api/data/v1/get",
            params={
                "reportName": "RPT_BILLBOARD_SEAT",
                "columns": "SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_DATE,OPERATEDEPT_NAME,"
                "TRADE_DIRECTION,BUY_AMT,SELL_AMT,CHANGE_RATE,EXPLANATION,RANK",
                "sortTypes": -1,
                "sortColumns": "TRADE_DATE",
                "pageNumber": 1,
                "pageSize": int(size),
                "filter": f"(TRADE_DATE<='{d_str}')(TRADE_DATE>='{d_str}')",
            },
        )
        rows = (resp.json().get("result") or {}).get("data") or []
        if rows:
            out = []
            for r in rows:
                dept = str(r.get("OPERATEDEPT_NAME", ""))
                if "机构专用" in dept:
                    seat_type = "机构专用"
                elif "深股通" in dept or "沪股通" in dept:
                    seat_type = "沪深股通专用"
                elif any(kw in dept for kw in ("东方财富证券", "拉萨", "团结路", "东环路")):
                    seat_type = "拉萨/散户席位"
                else:
                    seat_type = "游资营业部"
                out.append(
                    {
                        "date": str(r.get("TRADE_DATE", ""))[:10],
                        "code": r.get("SECURITY_CODE", ""),
                        "name": r.get("SECURITY_NAME_ABBR", ""),
                        "seat_name": dept,
                        "seat_type": seat_type,
                        "direction": "买入" if str(r.get("TRADE_DIRECTION")) == "1" else "卖出",
                        "buy_yi": round(float(r.get("BUY_AMT") or 0) / 1e8, 4),
                        "sell_yi": round(float(r.get("SELL_AMT") or 0) / 1e8, 4),
                        "pct_chg": r.get("CHANGE_RATE"),
                    }
                )
            return pd.DataFrame(out)
    return pd.DataFrame()


def fetch_institution_visits(symbol: str = "", days: int = 30, size: int = 30) -> pd.DataFrame:
    start_date = (datetime.now() - timedelta(days=int(days))).strftime("%Y-%m-%d")
    filters = [f"(NOTICE_DATE>='{start_date}')"]
    if symbol:
        sym = parse_ashare_code(symbol)
        filters.insert(0, f'(SECURITY_CODE="{sym.code}")')
    resp = _http_req(
        _EM_SESSION,
        "GET",
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        params={
            "reportName": "RPT_ORG_SURVEY",
            "columns": "SECURITY_CODE,SECURITY_NAME_ABBR,NOTICE_DATE,RECEIVE_OBJECT,RECEIVE_OBJECT_TYPE,RECEIVE_PLACE",
            "sortTypes": -1,
            "sortColumns": "NOTICE_DATE",
            "pageNumber": 1,
            "pageSize": int(size),
            "filter": "".join(filters),
        },
    )
    rows = (resp.json().get("result") or {}).get("data") or []
    return pd.DataFrame(
        [
            {
                "date": str(r.get("NOTICE_DATE", ""))[:10],
                "code": r.get("SECURITY_CODE", ""),
                "name": r.get("SECURITY_NAME_ABBR", ""),
                "org_type": r.get("RECEIVE_OBJECT_TYPE", ""),
                "visitors": r.get("RECEIVE_OBJECT", ""),
                "place": r.get("RECEIVE_PLACE", ""),
            }
            for r in rows
        ]
    )


# ── 4. 巨潮资讯 & 东财公告 / 新浪财经新闻 ─────────────────────────────────────

def fetch_announcements(
    symbol: str = "",
    keyword: str = "",
    start_date: str = "",
    end_date: str = "",
    page_size: int = 20,
    source: str = "auto",
) -> pd.DataFrame:
    """获取上市公司公告及 PDF 链接（优先巨潮资讯 cninfo，支持按个股/关键词检索）。"""
    clean_code = parse_ashare_code(symbol).code if symbol else ""
    if source in ("auto", "cninfo"):
        try:
            end_d = _normalize_ymd(end_date) if end_date else datetime.now().strftime("%Y-%m-%d")
            start_d = (
                _normalize_ymd(start_date)
                if start_date
                else (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
            )
            stock_param = ""
            if clean_code:
                # 巨潮 topSearch 解析 orgId，确保按单只股票精准检索
                sr = _http_req(
                    _CNINFO_SESSION,
                    "POST",
                    "https://www.cninfo.com.cn/new/information/topSearch/query",
                    data={"keyWord": clean_code, "maxNum": 5},
                )
                hits = sr.json()
                if isinstance(hits, list):
                    for h in hits:
                        if str(h.get("code", "")) == clean_code and h.get("orgId"):
                            stock_param = f"{clean_code},{h['orgId']}"
                            break

            resp = _http_req(
                _CNINFO_SESSION,
                "POST",
                "https://www.cninfo.com.cn/new/hisAnnouncement/query",
                data={
                    "pageNum": 1,
                    "pageSize": min(30, int(page_size)),
                    "column": "szse",
                    "tabName": "fulltext",
                    "plate": "",
                    "stock": stock_param,
                    "searchkey": keyword or (clean_code if not stock_param else ""),
                    "secid": "",
                    "category": "",
                    "trade": "",
                    "seDate": f"{start_d}~{end_d}",
                    "sortName": "",
                    "sortType": "",
                    "isHLtitle": "false",
                },
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            anns = resp.json().get("announcements") or []
            if anns:
                rows = []
                for item in anns[: int(page_size)]:
                    ts_ms = item.get("announcementTime")
                    dt_str = (
                        datetime.fromtimestamp(int(ts_ms) / 1000.0).strftime("%Y-%m-%d")
                        if ts_ms
                        else ""
                    )
                    title = re.sub(r"</?em>", "", str(item.get("announcementTitle", "")))
                    adj = str(item.get("adjunctUrl", "")).lstrip("/")
                    rows.append(
                        {
                            "date": dt_str,
                            "code": item.get("secCode", clean_code),
                            "name": item.get("secName", ""),
                            "title": title,
                            "pdf_url": f"https://static.cninfo.com.cn/{adj}" if adj else "",
                            "source": "cninfo",
                        }
                    )
                return pd.DataFrame(rows)
        except Exception:
            if source == "cninfo":
                raise

    # 回退东财公告接口（仅支持指定个股）
    if not clean_code:
        return pd.DataFrame()
    resp = _http_req(
        _EM_SESSION,
        "GET",
        "https://np-anotice-stock.eastmoney.com/api/security/ann",
        params={"page_index": 1, "page_size": 50, "stock_list": clean_code, "ann_type": "A", "sr": -1},
    )
    items = (resp.json().get("data") or {}).get("list") or []
    rows = []
    for item in items:
        title = str(item.get("title", item.get("title_ch", "")))
        if keyword and keyword.lower() not in title.lower():
            continue
        art_code = item.get("art_code", "")
        rows.append(
            {
                "date": str(item.get("notice_date", ""))[:10],
                "code": clean_code,
                "name": "",
                "title": title,
                "pdf_url": f"https://data.eastmoney.com/notices/detail/{clean_code}/{art_code}.html"
                if art_code
                else "",
                "source": "eastmoney",
            }
        )
        if len(rows) >= int(page_size):
            break
    return pd.DataFrame(rows)


def fetch_news(keyword: str = "", size: int = 20) -> pd.DataFrame:
    resp = _http_req(
        _SINA_SESSION,
        "GET",
        "https://feed.mix.sina.com.cn/api/roll/get",
        params={"pageid": 153, "lid": 2509, "k": keyword, "num": min(50, int(size)), "page": 1},
    )
    items = ((resp.json().get("result") or {}).get("data")) or []
    rows = []
    for it in items[: int(size)]:
        ctime = it.get("ctime")
        try:
            dt_str = datetime.fromtimestamp(int(ctime)).strftime("%Y-%m-%d %H:%M")
        except Exception:
            dt_str = str(ctime or "")
        rows.append(
            {
                "time": dt_str,
                "title": it.get("title", ""),
                "media": it.get("media_name", ""),
                "url": it.get("url", ""),
            }
        )
    return pd.DataFrame(rows)
