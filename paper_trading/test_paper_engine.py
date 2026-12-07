"""Unit and integration tests for paper_trading (isolated in TemporaryDirectory)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

import numpy as np
import pandas as pd
import requests

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "strategies" / "TAUSDT") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "strategies" / "TAUSDT"))

from paper_trading.engine import PaperTradingEngine  # noqa: E402
from paper_trading.ledger import PaperLedger  # noqa: E402
from paper_trading.market_data import INTERVAL_MS, fmt_bj, split_closed_open  # noqa: E402
from paper_trading.strategies import (  # noqa: E402
    evaluate_m3_bar,
    evaluate_t2_15m_bar,
    load_ta_strategy_params,
    update_m3_trailing_stop,
)
from paper_trading.web_dashboard import create_dashboard_server  # noqa: E402
import strategy as ta_strategy  # noqa: E402


def _base_config(data_dir: Path) -> dict:
    return {
        "exchange": "gate_futures",
        "contract": "TA_USDT",
        "runtime": {
            "poll_interval_sec": 15,
            "kline_refresh_sec": 30,
            "bar_close_buffer_ms": 4000,
            "max_entry_delay_sec_1h": 600,
            "max_entry_delay_sec_15m": 300,
            "notify_desktop": False,
            "web_host": "127.0.0.1",
            "web_port": 0,
            "data_dir": str(data_dir),
        },
        "costs": {
            "fee_rate": 0.0005,
            "slippage": 0.0003,
            "maintenance_margin_rate": 0.008,
        },
        "pools": {
            "m3_1h": {
                "enabled": True,
                "label": "M3 1H",
                "initial_capital": 1000.0,
                "margin_fraction": 0.35,
                "tight_sl_threshold": 0.025,
                "tight_sl_leverage": 10.0,
                "wide_sl_leverage": 5.0,
                "use_dd_throttle": True,
                "dd_throttle_trigger": -0.20,
                "dd_throttle_recover": -0.10,
                "max_sl_pct_skip": 0.060,
            },
            "t2_15m_short": {
                "enabled": True,
                "label": "T2 15m",
                "initial_capital": 1000.0,
                "margin_fraction": 0.15,
                "tight_sl_threshold": 0.025,
                "tight_sl_leverage": 10.0,
                "wide_sl_leverage": 5.0,
                "use_dd_throttle": True,
                "dd_throttle_trigger": -0.20,
                "dd_throttle_recover": -0.10,
                "max_sl_pct_skip": 0.060,
                "m3_flat_gate": True,
                "upper_wick_body_min": 1.2,
                "upper_wick_range_min": 0.40,
                "sl_atr_buffer": 0.25,
                "max_sl_atr": 2.2,
                "trail_activate_r": 1.2,
                "trail_lookback": 12,
                "min_sl_pct": 0.005,
            },
        },
    }


def _make_df(closes: list[float], start_ms: int, step_ms: int, vols: list[float] | None = None) -> pd.DataFrame:
    rows = []
    for i, c in enumerate(closes):
        ts = start_ms + i * step_ms
        o = closes[i - 1] if i > 0 else c
        hi = max(o, c) * 1.004
        lo = min(o, c) * 0.996
        v = vols[i] if vols is not None else 1000.0
        rows.append({
            "open_time": ts,
            "open": float(o),
            "high": float(hi),
            "low": float(lo),
            "close": float(c),
            "volume": float(v),
            "datetime": fmt_bj(ts),
        })
    return pd.DataFrame(rows)


class FakeClient:
    def __init__(self, ticker_price: float, df_4h: pd.DataFrame, df_1h: pd.DataFrame, df_15m: pd.DataFrame) -> None:
        self.ticker_price = ticker_price
        self.klines = {"4h": df_4h, "1h": df_1h, "15m": df_15m}

    def fetch_ticker(self, contract: str = "TA_USDT") -> dict:
        return {
            "contract": contract,
            "last": self.ticker_price,
            "mark_price": self.ticker_price,
            "index_price": self.ticker_price,
            "highest_bid": self.ticker_price,
            "lowest_ask": self.ticker_price,
            "funding_rate": 0.00005,
            "high_24h": self.ticker_price * 1.05,
            "low_24h": self.ticker_price * 0.95,
            "change_percentage": -2.5,
            "ts_ms": 1796084200000,
        }

    def fetch_klines(self, contract: str = "TA_USDT", interval: str = "1h", limit: int = 300) -> pd.DataFrame:
        return self.klines[interval].copy()


class TestPaperTrading(unittest.TestCase):
    def test_ledger_isolated_pnl_fees_liq_and_h1_h4(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _base_config(Path(td))
            ledger = PaperLedger(Path(td), cfg)

            # 1. Tight SL <= 2.5% -> 10X
            pos = ledger.open_position(
                "m3_1h", "SHORT", "S1_CHoCH_Retest", raw_price=0.1000, init_sl=0.1015,
                now_ms=1796083200000, entry_bar_ts=1796083200000,
            )
            self.assertIsNotNone(pos)
            self.assertEqual(pos["leverage"], 10.0)
            self.assertAlmostEqual(pos["margin_u"], 350.0, places=2)

            # Close profitably
            tr = ledger.close_position("m3_1h", raw_exit_price=0.0950, reason="TRAIL_STOP", now_ms=1796090400000)
            self.assertIsNotNone(tr)
            self.assertGreater(tr["pnl_u"], 150.0)

            # 2. Wide SL > 2.5% -> 5X
            pos2 = ledger.open_position(
                "m3_1h", "LONG", "L1_Breakout", raw_price=0.1000, init_sl=0.0960,
                now_ms=1796094000000, entry_bar_ts=1796094000000,
            )
            self.assertIsNotNone(pos2)
            self.assertEqual(pos2["leverage"], 5.0)

            # 3. Liquidation sets pnl == -margin
            tr2 = ledger.close_position("m3_1h", raw_exit_price=0.0800, reason="LIQUIDATED", now_ms=1796097600000, liquidated=True)
            self.assertAlmostEqual(tr2["pnl_u"], -pos2["margin_u"], places=2)

            # Verify H4 DD throttle: if equity <= 80% of peak, leverage is forced to 5X even for tight SL
            snap = ledger.get_state_snapshot()
            self.assertTrue(snap["pools"]["m3_1h"]["dd_throttle_5x"])
            pos3 = ledger.open_position(
                "m3_1h", "SHORT", "S1_CHoCH_Retest", raw_price=0.1000, init_sl=0.1010,
                now_ms=1796101200000, entry_bar_ts=1796101200000,
            )
            self.assertEqual(pos3["leverage"], 5.0)

            # Verify atomic reload persistence
            reloaded = PaperLedger(Path(td), cfg)
            self.assertEqual(reloaded.get_state_snapshot()["pools"]["m3_1h"]["position"]["entry_bar_ts"], 1796101200000)

    def test_m3_choch_signal_and_trailing_parity(self) -> None:
        start_ms = 1795003200000  # aligned to 4H boundary
        # 80 4H bars trending down so 4H regime == -1
        closes_4h = [0.150 - i * 0.0007 for i in range(80)]
        df_4h = _make_df(closes_4h, start_ms, INTERVAL_MS["4h"])

        # Build corresponding 1H bars (320 bars) matching 4H trend, with a CHoCH + S1 retest
        closes_1h = [0.150 - (i // 4) * 0.0007 for i in range(320)]
        vols_1h = [1000.0] * 320
        df_1h = _make_df(closes_1h, start_ms, INTERVAL_MS["1h"], vols=vols_1h)

        # Inject stable floor around idx 285..301 around 0.100, then strong CHoCH break at idx 302
        for k in range(285, 302):
            df_1h.loc[k, "open"] = 0.1020
            df_1h.loc[k, "high"] = 0.1030
            df_1h.loc[k, "low"] = 0.1000
            df_1h.loc[k, "close"] = 0.1015
        # Bar 302: big red breakdown below 0.100 with 3x volume -> CHoCH neck = 0.1000
        df_1h.loc[302, ["open", "high", "low", "close", "volume"]] = [0.1010, 0.1012, 0.0965, 0.0970, 5000.0]
        # Bar 303, 304 stay weak below
        for k in (303, 304):
            df_1h.loc[k, ["open", "high", "low", "close", "volume"]] = [0.0972, 0.0982, 0.0968, 0.0978, 800.0]
        # Bar 305: S1 retest spikes into 0.0998 (inside 0.995*0.100..1.005*0.100) and rejects with upper wick on low vol
        df_1h.loc[305, ["open", "high", "low", "close", "volume"]] = [0.0980, 0.0998, 0.0976, 0.0982, 700.0]

        params = load_ta_strategy_params()
        eval_res = evaluate_m3_bar(df_1h, df_4h, 305, params)
        self.assertIsNotNone(eval_res["signal"], eval_res["reason"])
        self.assertEqual(eval_res["signal"]["signal_type"], "S1_CHoCH_Retest")
        self.assertEqual(eval_res["signal"]["side"], "SHORT")

        # Parity check against strategy.py generate_signals
        sig_dict = ta_strategy.generate_signals(df_1h, params=params, df_4h=df_4h)
        self.assertTrue(bool(sig_dict["entry_short"][305]))

        # Trailing stop test: once price hits >= 1.2R below entry, sl tightens monotonically to 12H high
        pos = {
            "side": "SHORT",
            "entry_price": 0.0982,
            "init_r": 0.0020,
            "sl": 0.1002,
            "entry_bar_ts": int(df_1h["open_time"].iloc[306]),
            "trail_armed": False,
        }
        df_1h.loc[307, "low"] = 0.0950  # <= 0.0982 - 1.2*0.002 = 0.0958
        df_1h.loc[307, "high"] = 0.0975
        new_sl, armed, changed = update_m3_trailing_stop(pos, df_1h, 307, params)
        self.assertTrue(armed)
        self.assertTrue(changed)
        self.assertLessEqual(new_sl, 0.1002)

    def test_t2_15m_short_and_m3_flat_gate(self) -> None:
        start_ms = 1795003200000
        closes_4h = [0.150 - i * 0.0007 for i in range(80)]
        df_4h = _make_df(closes_4h, start_ms, INTERVAL_MS["4h"])

        # 15m downtrend starting later inside 4H range
        m15_start = start_ms + 65 * INTERVAL_MS["4h"]
        closes_15m = [0.105 - i * 0.00012 for i in range(90)]
        df_15m = _make_df(closes_15m, m15_start, INTERVAL_MS["15m"])

        # Force last closed bar (idx 89) to poke EMA20 and close back below with huge upper wick
        e20_approx = float(pd.Series(closes_15m).ewm(span=20, adjust=False).mean().iloc[88])
        df_15m.loc[89, "open"] = e20_approx - 0.0006
        df_15m.loc[89, "high"] = e20_approx + 0.0005
        df_15m.loc[89, "low"] = e20_approx - 0.0007
        df_15m.loc[89, "close"] = e20_approx - 0.0005

        pcfg = _base_config(Path("."))["pools"]["t2_15m_short"]
        blocked = evaluate_t2_15m_bar(df_15m, df_4h, 89, pcfg, m3_has_position=True)
        self.assertIsNone(blocked["signal"])
        self.assertIn("gated", blocked["reason"])

        allowed = evaluate_t2_15m_bar(df_15m, df_4h, 89, pcfg, m3_has_position=False)
        self.assertIsNotNone(allowed["signal"], allowed["reason"])
        self.assertEqual(allowed["signal"]["signal_type"], "T2_15m_Wick")

    def test_entry_bar_pre_entry_wick_safety_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            import yaml
            cfg = _base_config(td_path)
            cfg_path = td_path / "cfg.yaml"
            cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

            start_ms = 1795003200000
            df_4h = _make_df([0.150 - i * 0.0007 for i in range(80)], start_ms, INTERVAL_MS["4h"])
            df_1h = _make_df([0.110 - i * 0.0001 for i in range(80)], start_ms, INTERVAL_MS["1h"])
            df_15m = _make_df([0.105 - i * 0.0001 for i in range(80)], start_ms, INTERVAL_MS["15m"])

            # Current forming 1H bar has open_time = 1796083200000 and already spiked to 0.1080 BEFORE entry at 1796083500000
            open_1h_ts = int(df_1h["open_time"].iloc[-1]) + INTERVAL_MS["1h"]
            df_1h.loc[len(df_1h)] = {
                "open_time": open_1h_ts,
                "open": 0.1070,
                "high": 0.1080,  # above SL=0.1055!
                "low": 0.1020,
                "close": 0.1030,
                "volume": 500.0,
                "datetime": fmt_bj(open_1h_ts),
            }

            client = FakeClient(0.1030, df_4h, df_1h, df_15m)
            eng = PaperTradingEngine(config_path=cfg_path, client=client)
            try:
                entry_ts_ms = open_1h_ts + 300_000  # entered 5m into the forming bar
                eng.ledger.open_position(
                    "m3_1h", "SHORT", "S1_CHoCH_Retest", raw_price=0.1030, init_sl=0.1055,
                    now_ms=entry_ts_ms, entry_bar_ts=open_1h_ts,
                )
                # Mark prior bars processed so step doesn't re-init
                eng.ledger.set_last_processed_bar_ts("m3_1h", int(df_1h["open_time"].iloc[-2]))
                eng.ledger.set_last_processed_bar_ts("t2_15m_short", int(df_15m["open_time"].iloc[-1]))

                # While still on the entry bar (now_ms = entry_ts_ms + 30s), live price 0.1030 is safe -> MUST NOT close!
                eng.step(force_kline=True, now_ms=open_1h_ts + 330_000)
                self.assertIsNotNone(eng.ledger.get_state_snapshot()["pools"]["m3_1h"]["position"])

                # Once next bar starts and its forming open_bar spikes >= SL, it MUST close!
                next_bar_ts = open_1h_ts + INTERVAL_MS["1h"]
                df_1h.loc[len(df_1h)] = {
                    "open_time": next_bar_ts,
                    "open": 0.1035,
                    "high": 0.1060,
                    "low": 0.1032,
                    "close": 0.1058,
                    "volume": 400.0,
                    "datetime": fmt_bj(next_bar_ts),
                }
                client.klines["1h"] = df_1h
                eng.step(force_kline=True, now_ms=next_bar_ts + 10_000)
                self.assertIsNone(eng.ledger.get_state_snapshot()["pools"]["m3_1h"]["position"])
            finally:
                eng.close()

    def test_web_dashboard_http_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            import yaml
            cfg = _base_config(td_path)
            cfg_path = td_path / "cfg.yaml"
            cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

            start_ms = 1795003200000
            client = FakeClient(
                0.1035,
                _make_df([0.12 - i * 0.0002 for i in range(80)], start_ms, INTERVAL_MS["4h"]),
                _make_df([0.11 - i * 0.0001 for i in range(80)], start_ms, INTERVAL_MS["1h"]),
                _make_df([0.105 - i * 0.00005 for i in range(80)], start_ms, INTERVAL_MS["15m"]),
            )
            eng = PaperTradingEngine(config_path=cfg_path, client=client)
            eng.step(force_kline=True, now_ms=start_ms + 81 * INTERVAL_MS["1h"])

            srv = create_dashboard_server(eng, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                r_html = requests.get(f"http://127.0.0.1:{port}/", timeout=5)
                self.assertEqual(r_html.status_code, 200)
                self.assertIn("TA_USDT 本地模拟盘控制台", r_html.text)

                r_status = requests.get(f"http://127.0.0.1:{port}/api/status", timeout=5)
                self.assertEqual(r_status.status_code, 200)
                payload = json.loads(r_status.text)
                self.assertIn("portfolio", payload)
                self.assertIn("m3_1h", payload["pools"])

                r_ctrl = requests.post(
                    f"http://127.0.0.1:{port}/api/control",
                    json={"action": "toggle_pause", "pool": "m3_1h"},
                    timeout=5,
                )
                self.assertEqual(r_ctrl.status_code, 200)
                self.assertTrue(r_ctrl.json()["paused"])
            finally:
                srv.shutdown()
                srv.server_close()
                eng.close()


if __name__ == "__main__":
    unittest.main()
