"""Main live-data paper trading engine, scheduler loop, alerts, and CLI."""

from __future__ import annotations

import argparse
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import Any

import pandas as pd
import yaml

from .ledger import PaperLedger
from .market_data import GateMarketClient, INTERVAL_MS, fmt_bj, split_closed_open
from .strategies import (
    check_p3_pyramid_trigger,
    compute_4h_snapshot,
    evaluate_m3_bar,
    evaluate_p3_dynamic_bar,
    evaluate_t2_15m_bar,
    load_ta_strategy_params,
    reconstruct_active_choch,
    update_m3_trailing_stop,
    update_t2_trailing_stop,
)
from .web_dashboard import create_dashboard_server

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.yaml"


def load_paper_config(config_path: Path | None = None) -> tuple[dict[str, Any], Path]:
    """Load paper_trading config.yaml and resolve its data directory."""
    path = Path(config_path or DEFAULT_CONFIG_PATH).resolve()
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    data_dir = Path(cfg.get("runtime", {}).get("data_dir", "data"))
    if not data_dir.is_absolute():
        data_dir = path.parent / data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    return cfg, data_dir


def _setup_logger(log_path: Path) -> logging.Logger:
    logger = logging.getLogger(f"paper_trading.{log_path}")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    logger.propagate = False
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    fh = RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)

    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


def send_desktop_alert(title: str, message: str) -> None:
    """Best-effort non-blocking Windows desktop notification balloon."""
    if sys.platform != "win32":
        return

    def _run() -> None:
        safe_t = title.replace("'", " ")
        safe_m = message.replace("'", " ")
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$n = New-Object System.Windows.Forms.NotifyIcon; "
            "$n.Icon = [System.Drawing.SystemIcons]::Information; "
            "$n.Visible = $true; "
            f"$n.ShowBalloonTip(5000, '{safe_t}', '{safe_m}', [System.Windows.Forms.ToolTipIcon]::Info); "
            "Start-Sleep -Seconds 6; $n.Dispose()"
        )
        try:
            subprocess.Popen(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=_run, daemon=True).start()


class PaperTradingEngine:
    """Real-time Gate data polling + strict closed-bar signal execution + intraday SL engine."""

    def __init__(
        self,
        config_path: Path | None = None,
        client: GateMarketClient | None = None,
    ) -> None:
        self.cfg, self.data_dir = load_paper_config(config_path)
        self.log_path = self.data_dir / "paper.log"
        self.logger = _setup_logger(self.log_path)
        self.ta_params = load_ta_strategy_params()
        self.client = client or GateMarketClient()
        self.ledger = PaperLedger(self.data_dir, self.cfg)
        self._step_lock = threading.Lock()
        self._stop_event = threading.Event()

        self._cached_klines: dict[str, pd.DataFrame] = {}
        self._last_kline_fetch_ms: int = 0
        self._prev_reg_4h: int | None = None

    def close(self) -> None:
        """Close file logging handlers cleanly."""
        for h in list(self.logger.handlers):
            h.close()
            self.logger.removeHandler(h)

    def _notify(self, title: str, message: str) -> None:
        if self.cfg.get("runtime", {}).get("notify_desktop", True):
            send_desktop_alert(title, message)

    def _refresh_klines_if_needed(self, now_ms: int, force: bool = False) -> None:
        rt = self.cfg.get("runtime", {})
        refresh_ms = int(rt.get("kline_refresh_sec", 30)) * 1000
        # Also force refresh shortly after a 15m close boundary
        just_closed_15m = (now_ms % INTERVAL_MS["15m"]) <= 25_000
        if not force and self._cached_klines and (now_ms - self._last_kline_fetch_ms) < refresh_ms and not just_closed_15m:
            return
        contract = self.cfg.get("contract", "TA_USDT")
        self._cached_klines = {
            "4h": self.client.fetch_klines(contract, "4h", limit=300),
            "1h": self.client.fetch_klines(contract, "1h", limit=300),
            "15m": self.client.fetch_klines(contract, "15m", limit=300),
        }
        self._last_kline_fetch_ms = now_ms

    def _check_intraday_sl(
        self,
        pool_name: str,
        live_price: float,
        open_bar: dict[str, Any] | None,
        now_ms: int,
    ) -> list[dict[str, Any]]:
        """Check live price and forming bar extremum (strictly post-entry) against SL / Liq."""
        closed_list: list[dict[str, Any]] = []
        for is_add, leg_key in ((True, "add_position"), (False, "position")):
            snap = self.ledger.get_state_snapshot()
            pos = snap["pools"].get(pool_name, {}).get(leg_key)
            if pos is None:
                continue

            sl = float(pos["sl"])
            liq = float(pos["liq_price"])
            side = pos["side"]

            # Pitfall guard: never test forming bar high/low from BEFORE entry_ts_ms
            use_open_bar = open_bar is not None and int(open_bar["open_time"]) >= int(pos["entry_ts_ms"])
            check_hi = max(live_price, float(open_bar["high"])) if use_open_bar else live_price
            check_lo = min(live_price, float(open_bar["low"])) if use_open_bar else live_price

            triggered = False
            liquidated = False
            raw_exit = live_price
            reason = "SL"

            if side == "LONG":
                if (live_price <= liq) or (use_open_bar and float(open_bar["open"]) <= liq):
                    triggered, liquidated, raw_exit, reason = True, True, liq, "LIQUIDATED"
                elif check_lo <= sl:
                    triggered = True
                    raw_exit = min(live_price, sl) if not use_open_bar else min(float(open_bar["open"]), sl) if float(open_bar["open"]) < sl else sl
                    if raw_exit <= liq:
                        liquidated, raw_exit, reason = True, liq, "LIQUIDATED"
                    else:
                        reason = "TRAIL_ADD" if is_add else ("TRAIL_STOP" if pos.get("trail_armed") else "HARD_SL")
            else:
                if (live_price >= liq) or (use_open_bar and float(open_bar["open"]) >= liq):
                    triggered, liquidated, raw_exit, reason = True, True, liq, "LIQUIDATED"
                elif check_hi >= sl:
                    triggered = True
                    raw_exit = max(live_price, sl) if not use_open_bar else max(float(open_bar["open"]), sl) if float(open_bar["open"]) > sl else sl
                    if raw_exit >= liq:
                        liquidated, raw_exit, reason = True, liq, "LIQUIDATED"
                    else:
                        reason = "TRAIL_ADD" if is_add else ("TRAIL_STOP" if pos.get("trail_armed") else "HARD_SL")

            if not triggered:
                continue

            tr = self.ledger.close_position(pool_name, raw_exit, reason, now_ms, liquidated=liquidated, is_add=is_add)
            if tr:
                closed_list.append(tr)
                self.logger.info(
                    "[CLOSE:%s] %s %s exit=%.5f pnl=%+.2fU (%.2f%%) reason=%s",
                    pool_name,
                    tr["side"],
                    tr["signal_type"],
                    tr["exit_price"],
                    tr["pnl_u"],
                    tr["roe_pct"],
                    reason,
                )
                self._notify(f"模拟盘平仓 [{pool_name}]", f"{tr['side']} {reason} 净盈亏 {tr['pnl_u']:+.2f}U ({tr['roe_pct']:+.1f}%)")
        return closed_list

    def _check_closed_bar_exit(
        self,
        pool_name: str,
        df_closed: pd.DataFrame,
        bar_idx: int,
        bar_ms: int,
    ) -> list[dict[str, Any]]:
        """Process SL/Liq and trailing stop updates on a newly closed bar (main + optional add-on leg)."""
        closed_list: list[dict[str, Any]] = []
        bar_ts = int(df_closed["open_time"].iloc[bar_idx])
        bar_close_ms = bar_ts + bar_ms
        o_px = float(df_closed["open"].iloc[bar_idx])
        h_px = float(df_closed["high"].iloc[bar_idx])
        l_px = float(df_closed["low"].iloc[bar_idx])
        c_px = float(df_closed["close"].iloc[bar_idx])

        for is_add, leg_key in ((True, "add_position"), (False, "position")):
            snap = self.ledger.get_state_snapshot()
            pos = snap["pools"][pool_name].get(leg_key)
            if pos is None:
                continue

            sl = float(pos["sl"])
            liq = float(pos["liq_price"])
            bars_held = max(1, (bar_ts - int(pos["entry_bar_ts"])) // bar_ms + 1)
            use_hl = bar_ts >= int(pos["entry_ts_ms"])
            check_hi = h_px if use_hl else c_px
            check_lo = l_px if use_hl else c_px

            tr = None
            if pos["side"] == "LONG":
                if (use_hl and o_px <= liq) or check_lo <= liq:
                    tr = self.ledger.close_position(pool_name, liq, "LIQUIDATED", bar_close_ms, liquidated=True, bars_held=bars_held, is_add=is_add)
                elif check_lo <= sl:
                    xpx = min(o_px, sl) if (use_hl and o_px < sl) else sl
                    reason = "TRAIL_ADD" if is_add else ("TRAIL_STOP" if pos.get("trail_armed") else "HARD_SL")
                    tr = self.ledger.close_position(pool_name, xpx, reason, bar_close_ms, bars_held=bars_held, is_add=is_add)
            else:
                if (use_hl and o_px >= liq) or check_hi >= liq:
                    tr = self.ledger.close_position(pool_name, liq, "LIQUIDATED", bar_close_ms, liquidated=True, bars_held=bars_held, is_add=is_add)
                elif check_hi >= sl:
                    xpx = max(o_px, sl) if (use_hl and o_px > sl) else sl
                    reason = "TRAIL_ADD" if is_add else ("TRAIL_STOP" if pos.get("trail_armed") else "HARD_SL")
                    tr = self.ledger.close_position(pool_name, xpx, reason, bar_close_ms, bars_held=bars_held, is_add=is_add)

            if tr:
                closed_list.append(tr)

        # Update trailing stop if primary position remains open
        snap = self.ledger.get_state_snapshot()
        pos = snap["pools"][pool_name].get("position")
        if pos is not None:
            sl = float(pos["sl"])
            pcfg = self.cfg["pools"][pool_name]
            if pool_name == "m3_1h" or pcfg.get("strategy_type") == "p3_dynamic":
                new_sl, armed, changed = update_m3_trailing_stop(pos, df_closed, bar_idx, self.ta_params)
            else:
                new_sl, armed, changed = update_t2_trailing_stop(pos, df_closed, bar_idx, pcfg)
            if changed:
                self.ledger.update_position_sl(pool_name, new_sl, armed)
                self.logger.info("[TRAIL:%s] sl %.5f -> %.5f (armed=%s)", pool_name, sl, new_sl, armed)
        return closed_list

    def _process_m3_1h(
        self,
        df_1h_closed: pd.DataFrame,
        df_4h_closed: pd.DataFrame,
        open_1h: dict[str, Any] | None,
        live_price: float,
        now_ms: int,
    ) -> str:
        pool = "m3_1h"
        if not self.cfg["pools"].get(pool, {}).get("enabled", False) or df_1h_closed.empty:
            return "disabled"

        snap = self.ledger.get_state_snapshot()
        last_ts = snap["pools"][pool].get("last_processed_bar_ts")
        ts_arr = df_1h_closed["open_time"].to_numpy(dtype="int64")
        last_idx = len(df_1h_closed) - 1
        max_delay_ms = int(self.cfg.get("runtime", {}).get("max_entry_delay_sec_1h", 600)) * 1000

        if last_ts is None:
            latest_ts = int(ts_arr[last_idx])
            res = evaluate_m3_bar(df_1h_closed, df_4h_closed, last_idx, self.ta_params)
            self.ledger.set_last_processed_bar_ts(pool, latest_ts)
            self.ledger.record_equity_point(pool, "INIT", live_price, now_ms)
            self.logger.info("[INIT:%s] anchor_bar=%s reason=%s", pool, fmt_bj(latest_ts), res["reason"])
            return res["reason"]

        new_indices = [i for i, t in enumerate(ts_arr) if int(t) > int(last_ts)]
        last_reason = snap.get("diagnostics", {}).get("m3_1h_status", "idle")
        for idx in new_indices:
            bar_ts = int(ts_arr[idx])
            bar_close_ms = bar_ts + INTERVAL_MS["1h"]
            for tr_closed in self._check_closed_bar_exit(pool, df_1h_closed, idx, INTERVAL_MS["1h"]):
                self.logger.info("[BAR_CLOSE_EXIT:%s] %s pnl=%+.2fU reason=%s", pool, tr_closed["side"], tr_closed["pnl_u"], tr_closed["reason"])
                self._notify(f"模拟盘平仓 [{pool}]", f"{tr_closed['side']} {tr_closed['reason']} {tr_closed['pnl_u']:+.2f}U")

            eval_res = evaluate_m3_bar(df_1h_closed, df_4h_closed, idx, self.ta_params)
            last_reason = eval_res["reason"]

            if self.ledger.get_state_snapshot()["pools"][pool].get("position") is None and eval_res["signal"] is not None:
                is_latest = idx == last_idx
                delay_ms = now_ms - bar_close_ms
                if is_latest and delay_ms <= max_delay_ms:
                    sig = eval_res["signal"]
                    entry_bar_ts = int(open_1h["open_time"]) if open_1h else (bar_ts + INTERVAL_MS["1h"])
                    pos = self.ledger.open_position(
                        pool_name=pool,
                        side=sig["side"],
                        signal_type=sig["signal_type"],
                        raw_price=live_price,
                        init_sl=sig["init_sl"],
                        now_ms=now_ms,
                        entry_bar_ts=entry_bar_ts,
                        min_sl_pct=sig["min_sl_pct"],
                        extra=sig.get("extra"),
                    )
                    if pos:
                        self.logger.info(
                            "[OPEN:%s] %s %s entry=%.5f sl=%.5f lev=%.0fX margin=%.2fU",
                            pool, pos["side"], pos["signal_type"], pos["entry_price"], pos["sl"], pos["leverage"], pos["margin_u"],
                        )
                        self._notify(f"模拟盘开仓 [{pool}]", f"{pos['side']} {pos['signal_type']} @ {pos['entry_price']:.5f} ({pos['leverage']:.0f}X)")
                else:
                    last_reason = f"skipped stale signal (delay={delay_ms // 1000}s)"
                    self.logger.info("[SKIP:%s] bar=%s %s", pool, fmt_bj(bar_ts), last_reason)

            self.ledger.set_last_processed_bar_ts(pool, bar_ts)
            self.ledger.record_equity_point(pool, "BAR_1H", float(df_1h_closed["close"].iloc[idx]), bar_close_ms)
        return last_reason

    def _process_p3_dynamic(
        self,
        pool_name: str,
        df_1h_closed: pd.DataFrame,
        df_4h_closed: pd.DataFrame,
        open_1h: dict[str, Any] | None,
        live_price: float,
        now_ms: int,
    ) -> str:
        pcfg = self.cfg["pools"].get(pool_name, {})
        if not pcfg.get("enabled", False) or df_1h_closed.empty:
            return "disabled"

        snap = self.ledger.get_state_snapshot()
        pstate = snap["pools"][pool_name]
        last_ts = pstate.get("last_processed_bar_ts")
        ts_arr = df_1h_closed["open_time"].to_numpy(dtype="int64")
        last_idx = len(df_1h_closed) - 1
        max_delay_ms = int(self.cfg.get("runtime", {}).get("max_entry_delay_sec_1h", 600)) * 1000

        if last_ts is None:
            latest_ts = int(ts_arr[last_idx])
            res = evaluate_p3_dynamic_bar(
                df_1h_closed, df_4h_closed, last_idx, self.ta_params, pcfg,
                last_used_choch_ts=pstate.get("last_used_choch_ts"),
            )
            self.ledger.set_last_processed_bar_ts(pool_name, latest_ts)
            self.ledger.record_equity_point(pool_name, "INIT", live_price, now_ms)
            self.logger.info("[INIT:%s] anchor_bar=%s reason=%s", pool_name, fmt_bj(latest_ts), res["reason"])
            return res["reason"]

        new_indices = [i for i, t in enumerate(ts_arr) if int(t) > int(last_ts)]
        last_reason = snap.get("diagnostics", {}).get(f"{pool_name}_status", "idle")
        for idx in new_indices:
            bar_ts = int(ts_arr[idx])
            bar_close_ms = bar_ts + INTERVAL_MS["1h"]
            for tr_closed in self._check_closed_bar_exit(pool_name, df_1h_closed, idx, INTERVAL_MS["1h"]):
                self.logger.info("[BAR_CLOSE_EXIT:%s] %s pnl=%+.2fU reason=%s", pool_name, tr_closed["side"], tr_closed["pnl_u"], tr_closed["reason"])
                self._notify(f"模拟盘平仓 [{pool_name}]", f"{tr_closed['side']} {tr_closed['reason']} {tr_closed['pnl_u']:+.2f}U")

            snap_cur = self.ledger.get_state_snapshot()
            pstate_cur = snap_cur["pools"][pool_name]
            is_latest = idx == last_idx
            delay_ms = now_ms - bar_close_ms

            # Optional risk-free pyramid add-on check when main position is trailing in profit
            pyr = check_p3_pyramid_trigger(
                pstate_cur.get("position"),
                pstate_cur.get("add_position"),
                df_1h_closed,
                idx,
                float(pstate_cur["equity"]),
                pcfg,
            )
            if pyr is not None and is_latest and delay_ms <= max_delay_ms:
                entry_bar_ts = int(open_1h["open_time"]) if open_1h else (bar_ts + INTERVAL_MS["1h"])
                add_pos = self.ledger.open_position(
                    pool_name=pool_name,
                    side=pyr["side"],
                    signal_type=pyr["signal_type"],
                    raw_price=live_price,
                    init_sl=pyr["init_sl"],
                    now_ms=now_ms,
                    entry_bar_ts=entry_bar_ts,
                    min_sl_pct=float(self.ta_params.get("min_sl_pct", 0.005)),
                    override_margin_fraction=pyr["margin_fraction"],
                    override_leverage=pyr["leverage"],
                    is_add=True,
                    max_sl_pct_override=pyr["max_sl_pct_skip"],
                )
                if add_pos:
                    self.logger.info(
                        "[PYRAMID_ADD:%s] %s %s entry=%.5f sl=%.5f lev=%.0fX margin=%.2fU",
                        pool_name, add_pos["side"], add_pos["signal_type"],
                        add_pos["entry_price"], add_pos["sl"], add_pos["leverage"], add_pos["margin_u"],
                    )
                    self._notify(f"保本浮盈加仓 [{pool_name}]", f"{add_pos['signal_type']} @ {add_pos['entry_price']:.5f} ({add_pos['leverage']:.0f}X)")

            snap_cur = self.ledger.get_state_snapshot()
            pstate_cur = snap_cur["pools"][pool_name]
            eval_res = evaluate_p3_dynamic_bar(
                df_1h_closed, df_4h_closed, idx, self.ta_params, pcfg,
                last_used_choch_ts=pstate_cur.get("last_used_choch_ts"),
            )
            last_reason = eval_res["reason"]

            if pstate_cur.get("position") is None and pstate_cur.get("add_position") is None and eval_res["signal"] is not None:
                if is_latest and delay_ms <= max_delay_ms:
                    sig = eval_res["signal"]
                    entry_bar_ts = int(open_1h["open_time"]) if open_1h else (bar_ts + INTERVAL_MS["1h"])
                    pos = self.ledger.open_position(
                        pool_name=pool_name,
                        side=sig["side"],
                        signal_type=sig["signal_type"],
                        raw_price=live_price,
                        init_sl=sig["init_sl"],
                        now_ms=now_ms,
                        entry_bar_ts=entry_bar_ts,
                        min_sl_pct=sig["min_sl_pct"],
                        extra=sig.get("extra"),
                        override_margin_fraction=sig.get("margin_fraction"),
                        override_leverage=sig.get("leverage"),
                    )
                    if pos:
                        self.logger.info(
                            "[OPEN:%s] %s %s entry=%.5f sl=%.5f lev=%.0fX margin=%.2fU",
                            pool_name, pos["side"], pos["signal_type"], pos["entry_price"], pos["sl"], pos["leverage"], pos["margin_u"],
                        )
                        self._notify(f"模拟盘开仓 [{pool_name}]", f"{pos['side']} {pos['signal_type']} @ {pos['entry_price']:.5f} ({pos['leverage']:.0f}X)")
                else:
                    last_reason = f"skipped stale signal (delay={delay_ms // 1000}s)"
                    self.logger.info("[SKIP:%s] bar=%s %s", pool_name, fmt_bj(bar_ts), last_reason)

            self.ledger.set_last_processed_bar_ts(pool_name, bar_ts)
            self.ledger.record_equity_point(pool_name, "BAR_1H", float(df_1h_closed["close"].iloc[idx]), bar_close_ms)
        return last_reason

    def _process_t2_15m(
        self,
        df_15m_closed: pd.DataFrame,
        df_4h_closed: pd.DataFrame,
        open_15m: dict[str, Any] | None,
        live_price: float,
        now_ms: int,
    ) -> str:
        pool = "t2_15m_short"
        pcfg = self.cfg["pools"].get(pool, {})
        if not pcfg.get("enabled", False) or df_15m_closed.empty:
            return "disabled"

        snap = self.ledger.get_state_snapshot()
        last_ts = snap["pools"][pool].get("last_processed_bar_ts")
        ts_arr = df_15m_closed["open_time"].to_numpy(dtype="int64")
        last_idx = len(df_15m_closed) - 1
        max_delay_ms = int(self.cfg.get("runtime", {}).get("max_entry_delay_sec_15m", 300)) * 1000
        m3_has_pos = snap["pools"].get("m3_1h", {}).get("position") is not None

        if last_ts is None:
            latest_ts = int(ts_arr[last_idx])
            res = evaluate_t2_15m_bar(df_15m_closed, df_4h_closed, last_idx, pcfg, m3_has_pos)
            self.ledger.set_last_processed_bar_ts(pool, latest_ts)
            self.ledger.record_equity_point(pool, "INIT", live_price, now_ms)
            self.logger.info("[INIT:%s] anchor_bar=%s reason=%s", pool, fmt_bj(latest_ts), res["reason"])
            return res["reason"]

        new_indices = [i for i, t in enumerate(ts_arr) if int(t) > int(last_ts)]
        last_reason = snap.get("diagnostics", {}).get("t2_15m_short_status", "idle")
        for idx in new_indices:
            bar_ts = int(ts_arr[idx])
            bar_close_ms = bar_ts + INTERVAL_MS["15m"]
            for tr_closed in self._check_closed_bar_exit(pool, df_15m_closed, idx, INTERVAL_MS["15m"]):
                self.logger.info("[BAR_CLOSE_EXIT:%s] %s pnl=%+.2fU reason=%s", pool, tr_closed["side"], tr_closed["pnl_u"], tr_closed["reason"])
                self._notify(f"模拟盘平仓 [{pool}]", f"{tr_closed['side']} {tr_closed['reason']} {tr_closed['pnl_u']:+.2f}U")

            m3_has_pos = self.ledger.get_state_snapshot()["pools"].get("m3_1h", {}).get("position") is not None
            eval_res = evaluate_t2_15m_bar(df_15m_closed, df_4h_closed, idx, pcfg, m3_has_pos)
            last_reason = eval_res["reason"]

            if self.ledger.get_state_snapshot()["pools"][pool].get("position") is None and eval_res["signal"] is not None:
                is_latest = idx == last_idx
                delay_ms = now_ms - bar_close_ms
                if is_latest and delay_ms <= max_delay_ms:
                    sig = eval_res["signal"]
                    entry_bar_ts = int(open_15m["open_time"]) if open_15m else (bar_ts + INTERVAL_MS["15m"])
                    pos = self.ledger.open_position(
                        pool_name=pool,
                        side=sig["side"],
                        signal_type=sig["signal_type"],
                        raw_price=live_price,
                        init_sl=sig["init_sl"],
                        now_ms=now_ms,
                        entry_bar_ts=entry_bar_ts,
                        min_sl_pct=sig["min_sl_pct"],
                        extra=sig.get("extra"),
                    )
                    if pos:
                        self.logger.info(
                            "[OPEN:%s] %s %s entry=%.5f sl=%.5f lev=%.0fX margin=%.2fU",
                            pool, pos["side"], pos["signal_type"], pos["entry_price"], pos["sl"], pos["leverage"], pos["margin_u"],
                        )
                        self._notify(f"模拟盘开仓 [{pool}]", f"{pos['side']} {pos['signal_type']} @ {pos['entry_price']:.5f} ({pos['leverage']:.0f}X)")
                else:
                    last_reason = f"skipped stale signal (delay={delay_ms // 1000}s)"
                    self.logger.info("[SKIP:%s] bar=%s %s", pool, fmt_bj(bar_ts), last_reason)

            self.ledger.set_last_processed_bar_ts(pool, bar_ts)
            self.ledger.record_equity_point(pool, "BAR_15M", float(df_15m_closed["close"].iloc[idx]), bar_close_ms)
        return last_reason

    def step(self, force_kline: bool = False, now_ms: int | None = None) -> dict[str, Any]:
        """Execute one live monitoring + bar-close evaluation cycle."""
        with self._step_lock:
            ref_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
            contract = self.cfg.get("contract", "TA_USDT")
            buf_ms = int(self.cfg.get("runtime", {}).get("bar_close_buffer_ms", 4000))

            ticker = self.client.fetch_ticker(contract)
            live_price = float(ticker["last"] or ticker["mark_price"])
            self._refresh_klines_if_needed(ref_ms, force=force_kline)

            df_4h_closed, _ = split_closed_open(self._cached_klines["4h"], "4h", now_ms=ref_ms, buffer_ms=buf_ms)
            df_1h_closed, open_1h = split_closed_open(self._cached_klines["1h"], "1h", now_ms=ref_ms, buffer_ms=buf_ms)
            df_15m_closed, open_15m = split_closed_open(self._cached_klines["15m"], "15m", now_ms=ref_ms, buffer_ms=buf_ms)

            # 1. Real-time SL/Liquidation checks before closed bar processing
            pools_cfg = self.cfg.get("pools", {})
            p3_pools = [k for k, v in pools_cfg.items() if v.get("enabled", False) and v.get("strategy_type") == "p3_dynamic"]
            m3_enabled = bool(pools_cfg.get("m3_1h", {}).get("enabled", False))
            t2_enabled = bool(pools_cfg.get("t2_15m_short", {}).get("enabled", False))
            for pname in p3_pools:
                self._check_intraday_sl(pname, live_price, open_1h, ref_ms)
            if m3_enabled:
                self._check_intraday_sl("m3_1h", live_price, open_1h, ref_ms)
            if t2_enabled:
                self._check_intraday_sl("t2_15m_short", live_price, open_15m, ref_ms)

            # 2. Evaluate newly closed 1H and 15m bars
            p3_statuses: dict[str, str] = {}
            for pname in p3_pools:
                p3_statuses[pname] = self._process_p3_dynamic(pname, df_1h_closed, df_4h_closed, open_1h, live_price, ref_ms)
            m3_status = self._process_m3_1h(df_1h_closed, df_4h_closed, open_1h, live_price, ref_ms) if m3_enabled else "disabled"
            t2_status = self._process_t2_15m(df_15m_closed, df_4h_closed, open_15m, live_price, ref_ms) if t2_enabled else "disabled"

            # 3. Compute diagnostics & detect 4H regime flips
            snap_4h = compute_4h_snapshot(df_4h_closed)
            reg_4h = int(snap_4h["regime"])
            if self._prev_reg_4h is not None and reg_4h != self._prev_reg_4h:
                self.logger.info("[4H REGIME FLIP] %s -> %s (bar=%s)", self._prev_reg_4h, reg_4h, snap_4h["bar_bj"])
                self._notify("4H 象限锁切换", f"4H regime: {self._prev_reg_4h} -> {reg_4h}")
            self._prev_reg_4h = reg_4h

            p3_diag: dict[str, Any] = {}
            snap_after = self.ledger.get_state_snapshot()
            for pname in p3_pools:
                pcfg = pools_cfg[pname]
                pstate = snap_after["pools"].get(pname, {})
                lp3 = evaluate_p3_dynamic_bar(
                    df_1h_closed, df_4h_closed, len(df_1h_closed) - 1, self.ta_params, pcfg,
                    last_used_choch_ts=pstate.get("last_used_choch_ts"),
                )
                if not p3_diag:
                    p3_diag = lp3.get("diagnostics", {})
                p3_statuses[pname] = lp3.get("reason", p3_statuses[pname])

            last_m3 = evaluate_m3_bar(df_1h_closed, df_4h_closed, len(df_1h_closed) - 1, self.ta_params) if m3_enabled else {}
            last_t2 = (
                evaluate_t2_15m_bar(
                    df_15m_closed,
                    df_4h_closed,
                    len(df_15m_closed) - 1,
                    pools_cfg["t2_15m_short"],
                    snap_after["pools"].get("m3_1h", {}).get("position") is not None,
                )
                if t2_enabled
                else {}
            )
            m3_d = last_m3.get("diagnostics", {}) if m3_enabled else p3_diag
            t2_d = last_t2.get("diagnostics", {}) if t2_enabled else {}

            diagnostics: dict[str, Any] = {
                "reg_4h": reg_4h,
                "reg_4h_bar_bj": snap_4h["bar_bj"],
                "htf_ema20": snap_4h["ema20"],
                "htf_ema55": snap_4h["ema55"],
                "sent_state": p3_diag.get("sent_state"),
                "atr_med24_pct": p3_diag.get("atr_med24_pct"),
                "atr1h_pct": p3_diag.get("atr1h_pct"),
                "er48": p3_diag.get("er48"),
                "h1_last_bar_bj": m3_d.get("bar_bj"),
                "h1_ema20": m3_d.get("ema20"),
                "h1_ema55": m3_d.get("ema55"),
                "h1_atr14": m3_d.get("atr14"),
                "box24_hi": m3_d.get("box24_hi"),
                "sup16": m3_d.get("sup16"),
                "choch_1h": reconstruct_active_choch(df_1h_closed, self.ta_params),
                "m15_last_bar_bj": t2_d.get("bar_bj"),
                "m15_ema20": t2_d.get("ema20"),
                "m15_ema55": t2_d.get("ema55"),
                "m15_rsi14": t2_d.get("rsi14"),
            }
            if m3_enabled:
                diagnostics["m3_1h_status"] = last_m3.get("reason", m3_status)
            if t2_enabled:
                diagnostics["t2_15m_short_status"] = last_t2.get("reason", t2_status)
            for pname, st_txt in p3_statuses.items():
                diagnostics[f"{pname}_status"] = st_txt
            self.ledger.update_market_context(ticker, diagnostics)
            return {"live_price": live_price, "diagnostics": diagnostics}

    def manual_close(self, pool_name: str) -> dict[str, Any] | None:
        """Manually close active positions (add-on leg first, then primary) at live market price."""
        with self._step_lock:
            snap = self.ledger.get_state_snapshot()
            pool = snap["pools"].get(pool_name, {})
            pos = pool.get("position")
            add_pos = pool.get("add_position")
            if pos is None and add_pos is None:
                return None
            contract = self.cfg.get("contract", "TA_USDT")
            ticker = self.client.fetch_ticker(contract)
            live_price = float(ticker["last"] or ticker["mark_price"])
            now_ms = int(time.time() * 1000)
            last_tr = None
            if add_pos is not None:
                tr_add = self.ledger.close_position(pool_name, live_price, "MANUAL_CLOSE_ADD", now_ms, is_add=True)
                if tr_add:
                    last_tr = tr_add
                    self.logger.info("[MANUAL_CLOSE:%s] ADD %s @ %.5f pnl=%+.2fU", pool_name, tr_add["side"], tr_add["exit_price"], tr_add["pnl_u"])
            if pos is not None:
                tr = self.ledger.close_position(pool_name, live_price, "MANUAL_CLOSE", now_ms, is_add=False)
                if tr:
                    last_tr = tr
                    self.logger.info("[MANUAL_CLOSE:%s] %s @ %.5f pnl=%+.2fU", pool_name, tr["side"], tr["exit_price"], tr["pnl_u"])
            return last_tr

    def get_status_payload(self) -> dict[str, Any]:
        """Build complete JSON status payload for CLI display and HTTP dashboard."""
        snap = self.ledger.get_state_snapshot()
        ticker = snap.get("ticker", {})
        mark_price = float(ticker.get("last") or ticker.get("mark_price") or 0.0)

        pools_view: dict[str, Any] = {}
        total_init = 0.0
        total_val = 0.0
        total_realized = 0.0
        for name, p in snap.get("pools", {}).items():
            unrl, roe = self.ledger.pool_unrealized_pnl(p, mark_price)
            eq = float(p["equity"])
            tv = eq + unrl
            init_cap = float(p["initial_capital"])
            total_init += init_cap
            total_val += tv
            total_realized += float(p["stats"]["total_pnl"])
            pools_view[name] = {
                **p,
                "unrealized_pnl": round(unrl, 4),
                "unrealized_roe_pct": round(roe, 2),
                "total_value": round(tv, 4),
            }

        ret_pct = ((total_val / total_init - 1.0) * 100.0) if total_init > 0 else 0.0
        logs: list[str] = []
        if self.log_path.exists():
            lines = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            logs = lines[-40:]

        return {
            "state": snap,
            "ticker": ticker,
            "diagnostics": snap.get("diagnostics", {}),
            "portfolio": {
                "initial_capital": round(total_init, 2),
                "total_value": round(total_val, 2),
                "total_return_pct": round(ret_pct, 2),
                "realized_pnl": round(total_realized, 2),
            },
            "pools": pools_view,
            "trades": self.ledger.read_recent_trades(30),
            "equity_series": self.ledger.read_equity_series(240),
            "logs": logs,
        }

    def format_status_text(self) -> str:
        """Render concise human-readable terminal report."""
        p = self.get_status_payload()
        t = p["ticker"]
        d = p["diagnostics"]
        pf = p["portfolio"]
        choch = d.get("choch_1h")
        lines = [
            f"=== {self.cfg.get('contract', 'TA_USDT')} 模拟盘状态 ({p['state'].get('updated_at_bj', '--')}) ===",
            f"实时价: {t.get('last', '--')} | 24H: {t.get('change_percentage', '--')}% | 4H象限锁: {d.get('reg_4h', '--')} (4H EMA55={d.get('htf_ema55', '--')})",
            f"总权益: {pf['total_value']:.2f} / {pf['initial_capital']:.2f} USDT ({pf['total_return_pct']:+.2f}%) | 已实现: {pf['realized_pnl']:+.2f} U",
        ]
        if choch:
            lines.append(
                f"1H CHoCH: {choch['neck']:.5f} (回踩带 {choch['zone_lo']:.5f}~{choch['zone_hi']:.5f} | 剩{choch['bars_left']}根至 {choch['valid_until_bj']})"
            )
        sent_info = (
            f" | 情绪={d.get('sent_state')} ATR24={d.get('atr_med24_pct')}% ER48={d.get('er48')}"
            if d.get("sent_state") is not None
            else ""
        )
        m15_info = f" | 15m EMA20: {d.get('m15_ema20')} (RSI14={d.get('m15_rsi14')})" if d.get("m15_ema20") is not None else ""
        lines.append(f"16H低点: {d.get('sup16', '--')} | 24H箱顶: {d.get('box24_hi', '--')}{sent_info}{m15_info}")
        for name, pool in p["pools"].items():
            pos = pool.get("position")
            add_pos = pool.get("add_position")
            st = pool["stats"]
            if pos:
                add_str = f" + ADD({add_pos['margin_u']:.1f}U)" if add_pos else ""
                pos_str = (
                    f"{pos['side']} {pos['signal_type']}{add_str} @ {pos['entry_price']:.5f} ({pos['leverage']:.0f}X) SL={pos['sl']:.5f} 浮盈={pool['unrealized_pnl']:+.2f}U ({pool['unrealized_roe_pct']:+.1f}%)"
                )
            else:
                pos_str = f"FLAT ({d.get(name + '_status', '--')})"
            lines.append(
                f"  [{name}] 余额={pool['equity']:.2f}U 胜/总={st['wins']}/{st['trades']} MDD={pool['max_drawdown_pct']:.2f}% | {pos_str}"
            )
        return "\n".join(lines)

    def run_forever(self, with_web: bool = True) -> None:
        """Run continuous live polling loop + optional localhost web dashboard."""
        rt = self.cfg.get("runtime", {})
        poll_sec = max(5, int(rt.get("poll_interval_sec", 15)))
        server = None

        def _handle_sig(signum: int, _frame: Any) -> None:
            self.logger.info("收到退出信号 (%s)，正在安全停止...", signum)
            self._stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handle_sig)
            except ValueError:
                pass

        if with_web:
            host = str(rt.get("web_host", "127.0.0.1"))
            port = int(rt.get("web_port", 8788))
            server = create_dashboard_server(self, host=host, port=port)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.logger.info("本地模拟盘看板已启动: http://%s:%s", host, port)

        self.logger.info("模拟盘守护循环启动 (poll=%ss, contract=%s)", poll_sec, self.cfg.get("contract", "TA_USDT"))
        err_streak = 0
        while not self._stop_event.is_set():
            try:
                res = self.step(force_kline=(err_streak > 0))
                err_streak = 0
                d = res["diagnostics"]
                pool_msgs = " ".join(
                    f"{k}=[{d.get(f'{k}_status') or '--'}]"
                    for k, v in self.cfg.get("pools", {}).items()
                    if v.get("enabled", False)
                )
                self.logger.info(
                    "[TICK] price=%.5f reg4H=%s sent=%s(ATR24=%.2f%%/ER=%.3f) %s",
                    res["live_price"], d.get("reg_4h"), d.get("sent_state"),
                    d.get("atr_med24_pct") or 0.0, d.get("er48") or 0.0, pool_msgs,
                )
            except Exception as exc:  # noqa: BLE001
                err_streak += 1
                backoff = min(60, poll_sec * min(4, err_streak))
                self.logger.warning("轮询异常 (%s)，%ss 后重试...", exc, backoff)
                self._stop_event.wait(backoff)
                continue
            self._stop_event.wait(poll_sec)

        if server is not None:
            server.shutdown()
            server.server_close()
        self.logger.info("模拟盘已安全停止。")


def main() -> None:
    parser = argparse.ArgumentParser(description="TAUSDT Live-Data Paper Trading Engine")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to config.yaml")
    parser.add_argument("--once", action="store_true", help="Run a single live polling cycle and print status")
    parser.add_argument("--daemon", action="store_true", help="Run continuous live monitoring loop")
    parser.add_argument("--no-web", action="store_true", help="Disable embedded HTTP dashboard in daemon mode")
    parser.add_argument("--status", action="store_true", help="Show local ledger status without network calls")
    parser.add_argument("--close", type=str, metavar="POOL", help="Manually close open position in POOL at live price")
    parser.add_argument("--reset", action="store_true", help="Reset paper ledger back to initial capital")
    parser.add_argument("--yes", action="store_true", help="Confirm destructive --reset")
    args = parser.parse_args()

    engine = PaperTradingEngine(config_path=args.config)

    if args.reset:
        if not args.yes:
            print("请附加 --yes 确认重置账本。")
            sys.exit(2)
        engine.ledger.reset()
        print("模拟盘账本已重置。")
        return

    if args.status:
        print(engine.format_status_text())
        return

    if args.close:
        tr = engine.manual_close(args.close)
        print(f"平仓完成: {tr}" if tr else f"池 {args.close} 当前无持仓。")
        return

    if args.once:
        engine.step(force_kline=True)
        print(engine.format_status_text())
        return

    # Default or --daemon
    engine.run_forever(with_web=not args.no_web)


if __name__ == "__main__":
    main()
