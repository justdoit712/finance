"""
tdx_client.py — 纯 Python 通达信 TCP 行情与除权除息客户端 (移植自 MIT 协议 injoyai/tdx)。

特点:
- 仅依赖 Python 标准库 (socket / struct / zlib) 与 pandas，无需 C/Rust 编译，也无需 mootdx/pytdx。
- 通过 0x000D 握手后直连通达信 7709 行情主站，抗网页 WAF 封 IP。
- 支持股票/ETF/指数日线、周/月线与分钟线分页拉取 (0x052D)，除权除息股本变迁 (0x000F)，
  全市场证券代码表 (0x044E/0x0450) 与最新财务简表 (0x0010)。
"""
from __future__ import annotations

import json
import re
import socket
import struct
import time
import zlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

try:
    from .adjust import XDXREvent
except (ImportError, ValueError):
    from adjust import XDXREvent

DEFAULTS_PATH = Path(__file__).resolve().parent.parent / "assets" / "defaults.json"

DEFAULT_HOSTS = [
    "124.71.187.122:7709",
    "122.51.120.217:7709",
    "111.229.247.189:7709",
    "124.70.199.56:7709",
    "123.60.70.228:7709",
    "62.234.50.143:7709",
    "101.42.240.54:7709",
    "124.71.9.153:7709",
    "116.205.163.254:7709",
    "119.97.185.59:7709",
]

INTERVAL_TO_CATEGORY = {
    "5m": 0,
    "15m": 1,
    "30m": 2,
    "1h": 3,
    "1d": 9,
    "1wk": 5,
    "1mo": 6,
    "1m": 8,
}
INTRADAY_CATEGORIES = {0, 1, 2, 3, 7, 8}

MARKET_ID_TO_STR = {0: "sz", 1: "sh", 2: "bj"}
MARKET_STR_TO_ID = {"sz": 0, "sh": 1, "ss": 1, "bj": 2}


@dataclass(frozen=True)
class AShareSymbol:
    market_id: int   # 0=SZ, 1=SH, 2=BJ
    market: str      # sz / sh / bj
    code: str        # 6-digit code
    ts_code: str     # 600519.SH
    sina_code: str   # sh600519
    is_index: bool
    is_etf: bool


def _is_etf_code(market: str, code: str) -> bool:
    if market == "sh":
        return code[:2] in {"50", "51", "52", "53", "56", "58"}
    if market == "sz":
        return code[:2] in {"15", "16"}
    return False


def _is_index_code(market: str, code: str) -> bool:
    if market == "sh":
        return code.startswith(("000", "880", "881")) or code == "999999"
    if market == "sz":
        return code.startswith("399")
    if market == "bj":
        return code.startswith("899")
    return False


def parse_ashare_code(symbol: str) -> AShareSymbol:
    """将 600519 / 600519.SH / sh600519 / 000300.SH / 300750.SZ 等标准化。"""
    s = symbol.strip()
    if not s:
        raise ValueError("标的代码不能为空")

    low = s.lower()
    market: str | None = None
    code: str | None = None

    # 1. 前缀形式: sh600519 / sz000001 / bj830799
    m_pre = re.fullmatch(r"(sh|sz|bj|ss)(\d{6})", low)
    if m_pre:
        market = "sh" if m_pre.group(1) == "ss" else m_pre.group(1)
        code = m_pre.group(2)

    # 2. 后缀形式: 600519.SH / 600519.SS / 000001.SZ / 830799.BJ
    if code is None and "." in low:
        body, suf = low.rsplit(".", 1)
        if suf in MARKET_STR_TO_ID and re.fullmatch(r"\d{6}", body):
            market = "sh" if suf == "ss" else suf
            code = body

    # 3. 裸 6 位数字推断 (借鉴 injoyai/tdx AddPrefix)
    if code is None:
        if not re.fullmatch(r"\d{6}", low):
            raise ValueError(f"无法识别的 A 股/ETF/指数代码: '{symbol}'")
        code = low
        if code.startswith(("60", "68", "90", "50", "51", "52", "53", "56", "58", "110", "111", "113", "118", "880", "881")):
            market = "sh"
        elif code.startswith(("00", "30", "399", "15", "16", "123", "125", "126", "127", "128")):
            market = "sz"
        elif code.startswith(("43", "83", "87", "899", "92")):
            market = "bj"
        else:
            market = "sz"

    assert market is not None and code is not None
    market_id = MARKET_STR_TO_ID[market]
    return AShareSymbol(
        market_id=market_id,
        market=market,
        code=code,
        ts_code=f"{code}.{market.upper()}",
        sina_code=f"{market}{code}",
        is_index=_is_index_code(market, code),
        is_etf=_is_etf_code(market, code),
    )


def _decode_price_varint(buf: bytes, pos: int) -> tuple[int, int]:
    b = buf[pos]
    sign = bool(b & 0x40)
    val = b & 0x3F
    shift = 6
    while b & 0x80:
        pos += 1
        b = buf[pos]
        val += (b & 0x7F) << shift
        shift += 7
    pos += 1
    return (-val if sign else val), pos


def _decode_f32_u32(buf: bytes, pos: int) -> float:
    return struct.unpack("<f", buf[pos : pos + 4])[0]


def _decode_tdx_time(raw: bytes, category: int) -> str:
    if category in INTRADAY_CATEGORIES:
        ym, hm = struct.unpack("<HH", raw)
        year = (ym >> 11) + 2004
        month = (ym % 2048) // 100
        day = (ym % 2048) % 100
        hour = hm // 60
        minute = hm % 60
        return f"{year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}"
    ymd = struct.unpack("<I", raw)[0]
    year = ymd // 10000
    month = (ymd % 10000) // 100
    day = ymd % 100
    return f"{year:04d}-{month:02d}-{day:02d}"


def _decode_gbbq_date(raw: bytes) -> str:
    ymd = struct.unpack("<I", raw)[0]
    year = ymd // 10000
    month = (ymd % 10000) // 100
    day = ymd % 100
    return f"{year:04d}-{month:02d}-{day:02d}"


def _load_hosts() -> list[str]:
    if DEFAULTS_PATH.exists():
        try:
            cfg = json.loads(DEFAULTS_PATH.read_text(encoding="utf-8"))
            hosts = cfg.get("tdx_hosts")
            if isinstance(hosts, list) and hosts:
                return [str(h) for h in hosts]
        except Exception:
            pass
    return list(DEFAULT_HOSTS)


class TdxClient:
    """轻量级纯 Python 通达信 TCP 客户端。"""

    def __init__(self, hosts: list[str] | None = None, timeout: float = 4.5) -> None:
        self.hosts = hosts or _load_hosts()
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self.active_host: str | None = None

    def __enter__(self) -> "TdxClient":
        self.connect()
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def connect(self) -> str:
        if self._sock is not None:
            return self.active_host or ""
        last_err: Exception | None = None
        for entry in self.hosts:
            host, _, port_str = entry.partition(":")
            port = int(port_str) if port_str else 7709
            sock: socket.socket | None = None
            try:
                sock = socket.create_connection((host, port), timeout=self.timeout)
                sock.settimeout(self.timeout)
                self._sock = sock
                rtype, _ = self._request(0x000D, b"\x01")
                if rtype != 0x000D:
                    raise RuntimeError(f"握手返回异常类型 {hex(rtype)}")
                self.active_host = f"{host}:{port}"
                return self.active_host
            except Exception as exc:
                last_err = exc
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                self._sock = None
        raise RuntimeError(f"无法连接任何通达信行情主站: {last_err}")

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        chunks: list[bytes] = []
        rem = n
        while rem > 0:
            chunk = self._sock.recv(rem)
            if not chunk:
                raise ConnectionError("通达信服务器断开连接")
            chunks.append(chunk)
            rem -= len(chunk)
        return b"".join(chunks)

    def _request(self, ftype: int, data: bytes) -> tuple[int, bytes]:
        if self._sock is None:
            self.connect()
        assert self._sock is not None
        length = len(data) + 2
        pkt = struct.pack("<BIBHH", 0x0C, 0, 1, length, length) + struct.pack("<H", ftype) + data
        self._sock.sendall(pkt)
        hdr = self._recv_exact(16)
        _, _, _, _, rtype, zlen, ulen = struct.unpack("<IBIBHHH", hdr)
        body = self._recv_exact(zlen)
        if zlen != ulen:
            body = zlib.decompress(body)
        return rtype, body

    def get_kline(self, symbol: str, interval: str = "1d", count: int = 800) -> pd.DataFrame:
        """获取不复权 K 线，支持 >800 条自动向历史翻页。"""
        if interval not in INTERVAL_TO_CATEGORY:
            raise ValueError(f"TDX 不支持周期 '{interval}'，可选: {sorted(INTERVAL_TO_CATEGORY)}")
        sym = parse_ashare_code(symbol)
        cat = INTERVAL_TO_CATEGORY[interval]
        is_intraday = cat in INTRADAY_CATEGORIES
        is_cb = (sym.market == "sh" and sym.code.startswith(("110", "111", "113", "118"))) or (
            sym.market == "sz" and sym.code.startswith(("123", "125", "126", "127", "128"))
        )

        rows_by_date: dict[str, dict[str, Any]] = {}
        start = 0
        remaining = max(1, int(count))

        while remaining > 0:
            batch = min(800, remaining)
            payload = (
                bytes([sym.market_id, 0x00])
                + sym.code.encode("ascii")
                + bytes([cat, 0x00, 0x01, 0x00])
                + struct.pack("<HH", start, batch)
                + b"\x00" * 10
            )
            _, body = self._request(0x052D, payload)
            if len(body) < 2:
                break
            ret_cnt = struct.unpack("<H", body[:2])[0]
            if ret_cnt == 0:
                break

            pos = 2
            last = 0
            page_rows: list[dict[str, Any]] = []
            for _ in range(ret_cnt):
                dt_str = _decode_tdx_time(body[pos : pos + 4], cat)
                pos += 4
                o_d, pos = _decode_price_varint(body, pos)
                c_d, pos = _decode_price_varint(body, pos)
                h_d, pos = _decode_price_varint(body, pos)
                l_d, pos = _decode_price_varint(body, pos)
                vol = _decode_f32_u32(body, pos)
                amt = _decode_f32_u32(body, pos + 4)
                pos += 8
                if sym.is_index:
                    pos += 4  # up_count / down_count

                op = last + o_d
                cl = last + o_d + c_d
                hi = last + o_d + h_d
                lo = last + o_d + l_d
                last = cl

                if is_intraday and not is_cb:
                    vol = vol / 100.0
                if sym.is_index:
                    vol = vol * 100.0

                page_rows.append(
                    {
                        "date": dt_str,
                        "open": round(op / 1000.0, 4),
                        "high": round(hi / 1000.0, 4),
                        "low": round(lo / 1000.0, 4),
                        "close": round(cl / 1000.0, 4),
                        "volume": round(float(vol), 2),
                        "amount": round(float(amt), 2),
                    }
                )

            for r in page_rows:
                rows_by_date[r["date"]] = r

            if ret_cnt < batch:
                break
            start += ret_cnt
            remaining -= ret_cnt
            time.sleep(0.05)

        if not rows_by_date:
            return pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume", "amount"])
        df = pd.DataFrame(sorted(rows_by_date.values(), key=lambda x: x["date"]))
        return df.tail(int(count)).reset_index(drop=True)

    def get_xdxr(self, symbol: str) -> list[XDXREvent]:
        """获取除权除息事件列表 (0x000F, category=1)。"""
        sym = parse_ashare_code(symbol)
        payload = bytes([0x01, 0x00, sym.market_id]) + sym.code.encode("ascii")
        _, body = self._request(0x000F, payload)
        if len(body) < 11:
            return []
        cnt = struct.unpack("<H", body[9:11])[0]
        pos = 11
        events: list[XDXREvent] = []
        for _ in range(cnt):
            if pos + 29 > len(body):
                break
            dt_str = _decode_gbbq_date(body[pos + 8 : pos + 12])
            category = body[pos + 12]
            raw16 = body[pos + 13 : pos + 29]
            pos += 29
            if category == 1:
                fh, pgj, sz, pg = struct.unpack("<ffff", raw16)
                events.append(
                    XDXREvent(
                        date=dt_str,
                        fenhong=round(float(fh), 2),
                        peigujia=round(float(pgj), 2),
                        songzhuangu=round(float(sz), 2),
                        peigu=round(float(pg), 2),
                    )
                )
        events.sort(key=lambda e: e.date)
        return events

    def get_security_count(self, market: str | int) -> int:
        mid = MARKET_STR_TO_ID[market.lower()] if isinstance(market, str) else int(market)
        _, body = self._request(0x044E, bytes([mid, 0x00, 0x75, 0xC7, 0x33, 0x01]))
        return struct.unpack("<H", body[:2])[0]

    def get_security_list(self, market: str | int = "sh", stocks_only: bool = False) -> pd.DataFrame:
        """获取指定市场证券列表 (0x0450)。"""
        mid = MARKET_STR_TO_ID[market.lower()] if isinstance(market, str) else int(market)
        m_str = MARKET_ID_TO_STR[mid]
        rows: list[dict[str, Any]] = []
        start = 0
        while True:
            payload = bytes([mid, 0x00]) + struct.pack("<H", start)
            _, body = self._request(0x0450, payload)
            if len(body) < 2:
                break
            cnt = struct.unpack("<H", body[:2])[0]
            if cnt == 0:
                break
            pos = 2
            for _ in range(cnt):
                if pos + 29 > len(body):
                    break
                rec = body[pos : pos + 29]
                pos += 29
                code = rec[:6].decode("ascii", errors="ignore").strip("\x00 ")
                name = rec[8:16].decode("gbk", errors="ignore").replace("\x00", "").strip()
                if not re.fullmatch(r"\d{6}", code):
                    continue
                is_a_stock = (
                    (m_str == "sh" and code.startswith(("60", "68")))
                    or (m_str == "sz" and code.startswith(("00", "30")))
                    or (m_str == "bj" and code.startswith(("43", "83", "87", "92")))
                )
                if stocks_only and not is_a_stock:
                    continue
                rows.append(
                    {
                        "ts_code": f"{code}.{m_str.upper()}",
                        "code": code,
                        "market": m_str.upper(),
                        "name": name,
                        "is_etf": _is_etf_code(m_str, code),
                        "is_index": _is_index_code(m_str, code),
                        "is_stock": is_a_stock,
                    }
                )
            start += cnt
            if cnt < 1000:
                break
        df = pd.DataFrame(rows)
        if not df.empty:
            df = df.drop_duplicates(subset=["ts_code"]).reset_index(drop=True)
        return df

    def get_finance_info(self, symbol: str) -> dict[str, Any]:
        """获取最新一期基础股本与财务简表 (0x0010)。"""
        sym = parse_ashare_code(symbol)
        payload = bytes([0x01, 0x00, sym.market_id]) + sym.code.encode("ascii")
        _, body = self._request(0x0010, payload)
        if len(body) < 141:
            return {}
        # 跳过头部 market+code(7) -> 按标准 tdx 0x0010 结构解包
        pos = 2 + 7  # count(2) + market(1) + code(6)
        (
            liutong, province, industry, updated_date, ipo_date, zongguben,
            guojiagu, faqiren, farengu, bgu, hgu, zhigonggu,
            zongzichan, liudongzichan, gudingzichan, wuxingzichan, gudongrenshu,
            liudongfuzhai, changqifuzhai, zibengongji, jingzichan,
            zhuyingshouru, zhuyinglirun, yingshouzhangkuan, yingyelirun,
            touzishouyi, jingyingxianjinliu, zongxianjinliu, cunhuo,
            lirunzonghe, shuihoulirun, jinglirun, weifenpeilirun, meigujingzichan,
        ) = struct.unpack("<fHHII" + "f" * 29, body[pos : pos + 136])
        return {
            "ts_code": sym.ts_code,
            "updated_date": str(updated_date),
            "ipo_date": str(ipo_date),
            "float_shares": round(liutong * 1e4, 2),
            "total_shares": round(zongguben * 1e4, 2),
            "total_assets": round(zongzichan * 1e4, 2),
            "net_assets": round(jingzichan * 1e4, 2),
            "revenue": round(zhuyingshouru * 1e4, 2),
            "net_profit": round(jinglirun * 1e4, 2),
            "operating_cashflow": round(jingyingxianjinliu * 1e4, 2),
            "nav_per_share": round(meigujingzichan, 4),
            "shareholders": int(gudongrenshu),
        }
