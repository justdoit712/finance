"""Atomic isolated-margin ledger, position accounting, and CSV trade/equity persistence."""

from __future__ import annotations

import copy
import csv
import json
import os
from pathlib import Path
import threading
import time
from typing import Any

from .market_data import fmt_bj

TRADES_HEADER = [
    "trade_id",
    "pool",
    "side",
    "signal_type",
    "entry_time_bj",
    "exit_time_bj",
    "entry_price",
    "exit_price",
    "init_sl",
    "exit_sl",
    "init_sl_pct",
    "leverage",
    "margin_u",
    "notional_u",
    "fee_u",
    "pnl_u",
    "roe_pct",
    "reason",
    "liquidated",
    "bars_held",
    "equity_after",
]

EQUITY_HEADER = [
    "ts_ms",
    "time_bj",
    "pool",
    "event",
    "price",
    "equity",
    "total_value",
    "drawdown_pct",
    "dd_throttle_5x",
    "pos_side",
]


class PaperLedger:
    """Thread-safe isolated-margin paper trading ledger backed by JSON + CSV files."""

    def __init__(self, data_dir: Path, config: dict[str, Any]) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config = config
        self.state_path = self.data_dir / "state.json"
        self.trades_path = self.data_dir / "trades.csv"
        self.equity_path = self.data_dir / "equity.csv"
        self._lock = threading.RLock()
        self._ensure_csv_headers()
        self.state = self._load_or_init()

    def _ensure_csv_headers(self) -> None:
        if not self.trades_path.exists():
            with self.trades_path.open("w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(TRADES_HEADER)
        if not self.equity_path.exists():
            with self.equity_path.open("w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(EQUITY_HEADER)

    def _default_pool_state(self, pool_cfg: dict[str, Any]) -> dict[str, Any]:
        init_cap = float(pool_cfg["initial_capital"])
        return {
            "label": str(pool_cfg.get("label", "")),
            "initial_capital": init_cap,
            "equity": init_cap,
            "peak_equity": init_cap,
            "max_drawdown_pct": 0.0,
            "dd_throttle_5x": False,
            "paused": False,
            "position": None,
            "add_position": None,
            "last_processed_bar_ts": None,
            "last_used_choch_ts": None,
            "stats": {
                "trades": 0,
                "wins": 0,
                "losses": 0,
                "liqs": 0,
                "total_pnl": 0.0,
                "total_fees": 0.0,
            },
        }

    def _new_state(self) -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        pools = {}
        for name, pcfg in self.config.get("pools", {}).items():
            if pcfg.get("enabled", True):
                pools[name] = self._default_pool_state(pcfg)
        return {
            "version": 1,
            "contract": self.config.get("contract", "TA_USDT"),
            "created_at_ms": now_ms,
            "created_at_bj": fmt_bj(now_ms),
            "updated_at_ms": now_ms,
            "updated_at_bj": fmt_bj(now_ms),
            "trade_seq": 0,
            "pools": pools,
            "diagnostics": {},
            "ticker": {},
        }

    def _load_or_init(self) -> dict[str, Any]:
        if self.state_path.exists():
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            for name, pcfg in self.config.get("pools", {}).items():
                if not pcfg.get("enabled", True):
                    continue
                if name not in data.get("pools", {}):
                    data.setdefault("pools", {})[name] = self._default_pool_state(pcfg)
                else:
                    ps = data["pools"][name]
                    ps.setdefault("add_position", None)
                    ps.setdefault("last_used_choch_ts", None)
                    if pcfg.get("label"):
                        ps["label"] = str(pcfg["label"])
            data.setdefault("diagnostics", {})
            data.setdefault("ticker", {})
            return data
        state = self._new_state()
        self._save_unlocked(state)
        return state

    def _save_unlocked(self, state: dict[str, Any] | None = None) -> None:
        target = state if state is not None else self.state
        now_ms = int(time.time() * 1000)
        target["updated_at_ms"] = now_ms
        target["updated_at_bj"] = fmt_bj(now_ms)
        tmp_path = self.state_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(target, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, self.state_path)

    def reset(self) -> dict[str, Any]:
        """Reset state.json, trades.csv, and equity.csv back to clean initial balances."""
        with self._lock:
            for p in (self.trades_path, self.equity_path):
                if p.exists():
                    p.unlink()
            self._ensure_csv_headers()
            self.state = self._new_state()
            self._save_unlocked()
            return copy.deepcopy(self.state)

    def get_state_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.state)

    def update_market_context(self, ticker: dict[str, Any], diagnostics: dict[str, Any]) -> None:
        with self._lock:
            self.state["ticker"] = copy.deepcopy(ticker)
            self.state["diagnostics"] = copy.deepcopy(diagnostics)
            self._save_unlocked()

    def set_last_processed_bar_ts(self, pool_name: str, bar_ts: int) -> None:
        with self._lock:
            self.state["pools"][pool_name]["last_processed_bar_ts"] = int(bar_ts)
            self._save_unlocked()

    def set_paused(self, pool_name: str, paused: bool) -> dict[str, Any]:
        with self._lock:
            if pool_name not in self.state["pools"]:
                raise KeyError(f"Unknown pool: {pool_name}")
            self.state["pools"][pool_name]["paused"] = bool(paused)
            self._save_unlocked()
            return copy.deepcopy(self.state["pools"][pool_name])

    def update_position_sl(self, pool_name: str, new_sl: float, trail_armed: bool) -> None:
        with self._lock:
            pool_state = self.state["pools"][pool_name]
            pos = pool_state.get("position")
            if pos is None:
                return
            pos["sl"] = float(new_sl)
            pos["trail_armed"] = bool(trail_armed)
            add_pos = pool_state.get("add_position")
            if add_pos is not None:
                if add_pos.get("side") == "LONG":
                    add_pos["sl"] = round(max(float(add_pos["sl"]), float(new_sl)), 6)
                else:
                    add_pos["sl"] = round(min(float(add_pos["sl"]), float(new_sl)), 6)
                add_pos["trail_armed"] = True
            self._save_unlocked()

    def _refresh_dd_throttle(self, pool_name: str) -> None:
        pool_state = self.state["pools"][pool_name]
        pcfg = self.config["pools"][pool_name]
        if not pcfg.get("use_dd_throttle", True):
            return
        pk = max(1e-9, float(pool_state["peak_equity"]))
        cur_dd = float(pool_state["equity"]) / pk - 1.0
        trig = float(pcfg.get("dd_throttle_trigger", -0.20))
        rec = float(pcfg.get("dd_throttle_recover", -0.10))
        if cur_dd <= trig:
            pool_state["dd_throttle_5x"] = True
        elif cur_dd >= rec:
            pool_state["dd_throttle_5x"] = False

    def select_leverage(self, pool_name: str, init_sl_pct: float) -> float:
        with self._lock:
            self._refresh_dd_throttle(pool_name)
            pool_state = self.state["pools"][pool_name]
            pcfg = self.config["pools"][pool_name]
            sl_th = float(pcfg.get("tight_sl_threshold", 0.025))
            lev_10 = float(pcfg.get("tight_sl_leverage", 10.0))
            lev_5 = float(pcfg.get("wide_sl_leverage", 5.0))
            if pool_state.get("dd_throttle_5x", False) or init_sl_pct > sl_th:
                return lev_5
            return lev_10

    def open_position(
        self,
        pool_name: str,
        side: str,
        signal_type: str,
        raw_price: float,
        init_sl: float,
        now_ms: int,
        entry_bar_ts: int,
        min_sl_pct: float = 0.005,
        extra: dict[str, Any] | None = None,
        override_margin_fraction: float | None = None,
        override_leverage: float | None = None,
        is_add: bool = False,
        max_sl_pct_override: float | None = None,
    ) -> dict[str, Any] | None:
        """Open an isolated-margin position (or pyramid add-on) with adverse entry slippage."""
        with self._lock:
            pool_state = self.state["pools"][pool_name]
            pcfg = self.config["pools"][pool_name]
            costs = self.config["costs"]

            if is_add:
                if pool_state.get("position") is None or pool_state.get("add_position") is not None:
                    return None
            else:
                if pool_state.get("position") is not None or pool_state.get("add_position") is not None:
                    return None
            if pool_state.get("paused", False):
                return None
            equity = float(pool_state["equity"])
            if equity <= 1.0:
                return None

            slip = float(costs.get("slippage", 0.0003))
            mmr = float(costs.get("maintenance_margin_rate", 0.008))
            side_u = side.upper()
            if side_u not in ("LONG", "SHORT"):
                raise ValueError(f"Invalid side: {side}")

            entry_px = raw_price * (1.0 + slip) if side_u == "LONG" else raw_price * (1.0 - slip)
            raw_dist = (entry_px - init_sl) if side_u == "LONG" else (init_sl - entry_px)
            if raw_dist <= 0.0:
                return None
            init_r = max(min_sl_pct * entry_px, raw_dist)
            sl_px = (entry_px - init_r) if side_u == "LONG" else (entry_px + init_r)
            init_sl_pct = init_r / entry_px
            max_sl_skip = max_sl_pct_override if max_sl_pct_override is not None else pcfg.get("max_sl_pct_skip")
            if max_sl_skip is not None and init_sl_pct > float(max_sl_skip):
                return None

            if override_leverage is not None:
                sl_10x_max = float(pcfg.get("sl_10x_max_pct", 0.045))
                lev = 5.0 if (not is_add and init_sl_pct > sl_10x_max) else float(override_leverage)
            else:
                lev = self.select_leverage(pool_name, init_sl_pct)
            margin_frac = float(override_margin_fraction) if override_margin_fraction is not None else float(pcfg["margin_fraction"])
            margin_u = equity * margin_frac
            notional_u = margin_u * lev
            liq_dist = max(0.01, (1.0 / lev) - mmr)
            liq_px = entry_px * (1.0 - liq_dist) if side_u == "LONG" else entry_px * (1.0 + liq_dist)

            pos = {
                "pool": pool_name,
                "side": side_u,
                "signal_type": signal_type,
                "entry_price": round(entry_px, 6),
                "raw_entry_price": round(raw_price, 6),
                "init_sl": round(sl_px, 6),
                "sl": round(sl_px, 6),
                "init_r": round(init_r, 6),
                "init_sl_pct": round(init_sl_pct, 6),
                "leverage": lev,
                "margin_u": round(margin_u, 4),
                "notional_u": round(notional_u, 4),
                "liq_price": round(liq_px, 6),
                "entry_ts_ms": int(now_ms),
                "entry_time_bj": fmt_bj(int(now_ms)),
                "entry_bar_ts": int(entry_bar_ts),
                "trail_armed": bool(is_add),
                "pyramided": False,
                "is_add": bool(is_add),
                "extra": extra or {},
            }
            if is_add:
                pool_state["add_position"] = pos
                pool_state["position"]["pyramided"] = True
                ev_name = "OPEN_ADD"
            else:
                pool_state["position"] = pos
                if extra and extra.get("choch_bar_ts") is not None:
                    pool_state["last_used_choch_ts"] = int(extra["choch_bar_ts"])
                ev_name = "OPEN"
            self._save_unlocked()
            self._append_equity_unlocked(pool_name, ev_name, raw_price, now_ms)
            return copy.deepcopy(pos)

    def unrealized_pnl(self, pos: dict[str, Any], mark_price: float) -> tuple[float, float]:
        """Compute estimated net unrealized PnL (USD) and ROE (%) at mark_price."""
        if not pos or mark_price <= 0:
            return 0.0, 0.0
        entry_px = float(pos["entry_price"])
        notional_u = float(pos["notional_u"])
        margin_u = float(pos["margin_u"])
        fee_rate = float(self.config["costs"].get("fee_rate", 0.0005))
        if pos["side"] == "LONG":
            raw_ret = mark_price / entry_px - 1.0
        else:
            raw_ret = 1.0 - mark_price / entry_px
        gross_u = notional_u * raw_ret
        est_fees_u = notional_u * 2.0 * fee_rate
        net_u = max(-margin_u, gross_u - est_fees_u)
        roe_pct = (net_u / margin_u * 100.0) if margin_u > 0 else 0.0
        return net_u, roe_pct

    def pool_unrealized_pnl(self, pool_state: dict[str, Any], mark_price: float) -> tuple[float, float]:
        """Sum unrealized PnL and combined ROE% across main position and optional pyramid leg."""
        if mark_price <= 0:
            return 0.0, 0.0
        total_u = 0.0
        total_margin = 0.0
        for key in ("position", "add_position"):
            leg = pool_state.get(key)
            if leg:
                u, _ = self.unrealized_pnl(leg, mark_price)
                total_u += u
                total_margin += float(leg.get("margin_u", 0.0))
        roe_pct = (total_u / total_margin * 100.0) if total_margin > 0 else 0.0
        return total_u, roe_pct

    def close_position(
        self,
        pool_name: str,
        raw_exit_price: float,
        reason: str,
        now_ms: int,
        liquidated: bool = False,
        bars_held: int = 0,
        is_add: bool = False,
    ) -> dict[str, Any] | None:
        """Close active position (or add-on leg), settle isolated margin PnL/fees, persist CSVs."""
        with self._lock:
            pool_state = self.state["pools"][pool_name]
            pos_key = "add_position" if is_add else "position"
            pos = pool_state.get(pos_key)
            if pos is None:
                return None

            costs = self.config["costs"]
            slip = float(costs.get("slippage", 0.0003))
            fee_rate = float(costs.get("fee_rate", 0.0005))
            entry_px = float(pos["entry_price"])
            margin_u = float(pos["margin_u"])
            notional_u = float(pos["notional_u"])
            side_u = pos["side"]

            if liquidated:
                exit_px = float(pos["liq_price"])
                fee_u = notional_u * fee_rate
                pnl_u = -margin_u
            else:
                exit_px = raw_exit_price * (1.0 - slip) if side_u == "LONG" else raw_exit_price * (1.0 + slip)
                raw_ret = (exit_px / entry_px - 1.0) if side_u == "LONG" else (1.0 - exit_px / entry_px)
                fee_u = notional_u * 2.0 * fee_rate
                pnl_u = max(-margin_u, notional_u * raw_ret - fee_u)

            roe_pct = (pnl_u / margin_u * 100.0) if margin_u > 0 else 0.0
            new_eq = max(0.0, float(pool_state["equity"]) + pnl_u)
            pool_state["equity"] = round(new_eq, 4)
            pool_state["peak_equity"] = round(max(float(pool_state["peak_equity"]), new_eq), 4)
            pk = max(1e-9, float(pool_state["peak_equity"]))
            cur_dd_pct = (new_eq / pk - 1.0) * 100.0
            pool_state["max_drawdown_pct"] = round(min(float(pool_state["max_drawdown_pct"]), cur_dd_pct), 4)
            self._refresh_dd_throttle(pool_name)

            stats = pool_state["stats"]
            stats["trades"] += 1
            if pnl_u > 0:
                stats["wins"] += 1
            else:
                stats["losses"] += 1
            if liquidated:
                stats["liqs"] += 1
            stats["total_pnl"] = round(float(stats["total_pnl"]) + pnl_u, 4)
            stats["total_fees"] = round(float(stats["total_fees"]) + fee_u, 4)

            self.state["trade_seq"] = int(self.state.get("trade_seq", 0)) + 1
            trade_rec = {
                "trade_id": self.state["trade_seq"],
                "pool": pool_name,
                "side": side_u,
                "signal_type": pos["signal_type"],
                "entry_time_bj": pos["entry_time_bj"],
                "exit_time_bj": fmt_bj(int(now_ms)),
                "entry_price": round(entry_px, 6),
                "exit_price": round(exit_px, 6),
                "init_sl": pos["init_sl"],
                "exit_sl": pos["sl"],
                "init_sl_pct": round(float(pos["init_sl_pct"]) * 100.0, 3),
                "leverage": pos["leverage"],
                "margin_u": round(margin_u, 2),
                "notional_u": round(notional_u, 2),
                "fee_u": round(fee_u, 4),
                "pnl_u": round(pnl_u, 4),
                "roe_pct": round(roe_pct, 2),
                "reason": reason,
                "liquidated": bool(liquidated),
                "bars_held": int(bars_held),
                "equity_after": round(new_eq, 4),
            }

            pool_state[pos_key] = None
            self._save_unlocked()

            with self.trades_path.open("a", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow([trade_rec[k] for k in TRADES_HEADER])
            ev_prefix = "CLOSE_ADD" if is_add else "CLOSE"
            self._append_equity_unlocked(pool_name, f"{ev_prefix}:{reason}", exit_px, now_ms)
            return trade_rec

    def record_equity_point(self, pool_name: str, event: str, mark_price: float, ts_ms: int) -> None:
        with self._lock:
            self._append_equity_unlocked(pool_name, event, mark_price, ts_ms)

    def _append_equity_unlocked(self, pool_name: str, event: str, mark_price: float, ts_ms: int) -> None:
        ps = self.state["pools"][pool_name]
        eq = float(ps["equity"])
        pos = ps.get("position")
        add_pos = ps.get("add_position")
        unrl, _ = self.pool_unrealized_pnl(ps, mark_price)
        total_val = eq + unrl
        pk = max(1e-9, float(ps["peak_equity"]))
        dd_pct = (total_val / pk - 1.0) * 100.0
        side_str = (pos["side"] + ("+ADD" if add_pos else "")) if pos else ("ADD" if add_pos else "FLAT")
        row = [
            int(ts_ms),
            fmt_bj(int(ts_ms)),
            pool_name,
            event,
            round(mark_price, 6),
            round(eq, 4),
            round(total_val, 4),
            round(dd_pct, 3),
            bool(ps.get("dd_throttle_5x", False)),
            side_str,
        ]
        with self.equity_path.open("a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(row)

    def read_recent_trades(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            if not self.trades_path.exists():
                return []
            with self.trades_path.open("r", newline="", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            return list(reversed(rows[-limit:]))

    def read_equity_series(self, limit: int = 240) -> list[dict[str, Any]]:
        with self._lock:
            if not self.equity_path.exists():
                return []
            with self.equity_path.open("r", newline="", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            return rows[-limit:]
