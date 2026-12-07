"""Live Gate Futures market data client and strict bar-closure splitter."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time
from typing import Any

import pandas as pd
import requests

TZ_BJ = timezone(timedelta(hours=8))
INTERVAL_MS: dict[str, int] = {
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
}


def fmt_bj(ts_ms: int) -> str:
    """Format millisecond epoch timestamp in Beijing time (UTC+8)."""
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=TZ_BJ).strftime("%Y-%m-%d %H:%M:%S")


def fmt_bj_short(ts_ms: int) -> str:
    """Format millisecond epoch timestamp cleanly for bar display."""
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=TZ_BJ).strftime("%m-%d %H:%M")


def split_closed_open(
    df: pd.DataFrame,
    interval: str,
    now_ms: int | None = None,
    buffer_ms: int = 4000,
) -> tuple[pd.DataFrame, dict[str, Any] | None]:
    """
    Strictly separate fully closed klines from the trailing currently-forming bar.

    A bar is considered closed iff `open_time + bar_ms <= now_ms - buffer_ms`.
    """
    if interval not in INTERVAL_MS:
        raise ValueError(f"Unsupported interval: {interval}")
    if df.empty:
        return df.copy(), None

    bar_ms = INTERVAL_MS[interval]
    ref_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    cutoff_ms = ref_ms - int(buffer_ms)

    work = df.sort_values("open_time").drop_duplicates("open_time", keep="last").reset_index(drop=True)
    is_closed = (work["open_time"].to_numpy(dtype="int64") + bar_ms) <= cutoff_ms

    closed_df = work[is_closed].reset_index(drop=True)
    open_df = work[~is_closed].reset_index(drop=True)

    open_bar: dict[str, Any] | None = None
    if not open_df.empty:
        row = open_df.iloc[-1]
        open_bar = {
            "open_time": int(row["open_time"]),
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            "volume": float(row["volume"]),
            "datetime": str(row["datetime"]),
        }
    return closed_df, open_bar


class GateMarketClient:
    """Gate USDT-margined Futures public REST client with retries."""

    BASE_URL = "https://api.gateio.ws/api/v4/futures/usdt"

    def __init__(self, timeout_sec: int = 15, max_retries: int = 3) -> None:
        self.timeout_sec = timeout_sec
        self.max_retries = max_retries
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "finance-crypto-paper/0.1"})

    def _get_json(self, path: str, params: dict[str, Any]) -> Any:
        url = f"{self.BASE_URL}{path}"
        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout_sec)
                resp.raise_for_status()
                return resp.json()
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(0.8 * (attempt + 1))
        raise RuntimeError(f"Gate GET {url} failed after {self.max_retries} attempts: {last_err}")

    def fetch_ticker(self, contract: str = "TA_USDT") -> dict[str, Any]:
        """Fetch latest live ticker snapshot for a futures contract."""
        raw = self._get_json("/tickers", {"contract": contract})
        if not isinstance(raw, list) or not raw:
            raise RuntimeError(f"Unexpected Gate ticker payload for {contract}: {raw!r}")
        item = raw[0]
        ts_ms = int(time.time() * 1000)

        def _f(key: str, default: float = 0.0) -> float:
            val = item.get(key)
            return float(val) if val not in (None, "") else default

        return {
            "contract": str(item.get("contract", contract)),
            "last": _f("last"),
            "mark_price": _f("mark_price", _f("last")),
            "index_price": _f("index_price", _f("last")),
            "highest_bid": _f("highest_bid", _f("last")),
            "lowest_ask": _f("lowest_ask", _f("last")),
            "funding_rate": _f("funding_rate"),
            "high_24h": _f("high_24h"),
            "low_24h": _f("low_24h"),
            "change_percentage": _f("change_percentage"),
            "ts_ms": ts_ms,
        }

    def fetch_klines(self, contract: str = "TA_USDT", interval: str = "1h", limit: int = 300) -> pd.DataFrame:
        """Fetch recent candlesticks sorted ascending with UTC+8 datetime column."""
        if interval not in INTERVAL_MS:
            raise ValueError(f"Unsupported interval: {interval}")
        raw = self._get_json("/candlesticks", {"contract": contract, "interval": interval, "limit": limit})
        if not isinstance(raw, list) or not raw:
            raise RuntimeError(f"Empty Gate candlesticks for {contract} {interval}")
        rows = [
            {
                "open_time": int(item["t"]) * 1000,
                "open": float(item["o"]),
                "high": float(item["h"]),
                "low": float(item["l"]),
                "close": float(item["c"]),
                "volume": float(item["v"]),
            }
            for item in raw
        ]
        df = (
            pd.DataFrame(rows)
            .sort_values("open_time")
            .drop_duplicates("open_time", keep="last")
            .reset_index(drop=True)
        )
        df["datetime"] = [fmt_bj(int(ts)) for ts in df["open_time"]]
        return df
