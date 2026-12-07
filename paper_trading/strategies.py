"""Strategy evaluation adapter reusing TAUSDT M3 (1H+4H) and T2-ShortOnly (15m)."""

from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

import numpy as np
import pandas as pd
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLKIT_SCRIPTS = REPO_ROOT / "skills" / "ticker-strategy" / "scripts"
TA_STRAT_DIR = REPO_ROOT / "strategies" / "TAUSDT"

if str(TOOLKIT_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(TOOLKIT_SCRIPTS))
if str(TA_STRAT_DIR) not in sys.path:
    sys.path.insert(0, str(TA_STRAT_DIR))

from arena import atr, ema, sma  # noqa: E402
from strategy import DEFAULT_PARAMS as M3_DEFAULT_PARAMS, compute_htf_regime  # noqa: E402

from .market_data import fmt_bj  # noqa: E402


def load_ta_strategy_params() -> dict[str, Any]:
    """Load TAUSDT canonical parameters from strategies/TAUSDT/config.yaml merged with defaults."""
    cfg_path = TA_STRAT_DIR / "config.yaml"
    if cfg_path.exists():
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        return {**M3_DEFAULT_PARAMS, **raw.get("params", {})}
    return dict(M3_DEFAULT_PARAMS)


def compute_rsi(close: np.ndarray, n: int = 14) -> np.ndarray:
    """Compute Wilder RSI(n) series matching charts and backtests."""
    out = np.full(len(close), np.nan, dtype=float)
    if len(close) <= n:
        return out
    diff = np.diff(close)
    up = np.where(diff > 0.0, diff, 0.0)
    dn = np.where(diff < 0.0, -diff, 0.0)
    avg_up = float(np.mean(up[:n]))
    avg_dn = float(np.mean(dn[:n]))
    out[n] = 100.0 if avg_dn == 0 else 100.0 - 100.0 / (1.0 + avg_up / avg_dn)
    for i in range(n, len(diff)):
        avg_up = (avg_up * (n - 1) + up[i]) / n
        avg_dn = (avg_dn * (n - 1) + dn[i]) / n
        out[i + 1] = 100.0 if avg_dn == 0 else 100.0 - 100.0 / (1.0 + avg_up / avg_dn)
    return out


def compute_4h_snapshot(df_4h_closed: pd.DataFrame) -> dict[str, Any]:
    """Compute closed-bar 4H EMA20/EMA55/fractals and exact M3 regime (+1/-1/0)."""
    if df_4h_closed.empty or len(df_4h_closed) < 10:
        return {"regime": 0, "bar_ts": None, "bar_bj": "--", "close": None, "ema20": None, "ema55": None, "hl_up": False, "lh_dn": False}

    htf = df_4h_closed.sort_values("open_time").reset_index(drop=True)
    c = htf["close"].to_numpy(dtype=float)
    h = htf["high"].to_numpy(dtype=float)
    l = htf["low"].to_numpy(dtype=float)
    e20 = ema(c, 20)
    e55 = ema(c, 55)

    cur_sl = p_sl = cur_sh = p_sh = np.nan
    hl_up = np.zeros(len(htf), dtype=bool)
    lh_dn = np.zeros(len(htf), dtype=bool)
    for k in range(4, len(htf)):
        if l[k - 2] <= min(l[k - 4], l[k - 3], l[k - 1], l[k]):
            p_sl, cur_sl = cur_sl, l[k - 2]
        if h[k - 2] >= max(h[k - 4], h[k - 3], h[k - 1], h[k]):
            p_sh, cur_sh = cur_sh, h[k - 2]
        hl_up[k] = (not np.isnan(cur_sl)) and (not np.isnan(p_sl)) and (cur_sl > p_sl)
        lh_dn[k] = (not np.isnan(cur_sh)) and (not np.isnan(p_sh)) and (cur_sh < p_sh)

    k = len(htf) - 1
    bull = np.isfinite(e55[k]) and (c[k] > e55[k]) and ((e20[k] >= e55[k]) or bool(hl_up[k]))
    bear = np.isfinite(e55[k]) and (c[k] < e55[k]) and ((e20[k] <= e55[k]) or bool(lh_dn[k]))
    reg = 1 if bull else (-1 if bear else 0)
    bar_ts = int(htf["open_time"].iloc[-1])

    return {
        "regime": int(reg),
        "bar_ts": bar_ts,
        "bar_bj": fmt_bj(bar_ts),
        "close": round(float(c[k]), 6),
        "ema20": round(float(e20[k]), 6) if np.isfinite(e20[k]) else None,
        "ema55": round(float(e55[k]), 6) if np.isfinite(e55[k]) else None,
        "hl_up": bool(hl_up[k]),
        "lh_dn": bool(lh_dn[k]),
    }


def reconstruct_active_choch(
    df_1h_closed: pd.DataFrame,
    params: dict[str, Any],
    end_idx: int | None = None,
) -> dict[str, Any] | None:
    """Scan closed 1H bars up to end_idx (inclusive) for the most recent CHoCH neckline break."""
    n = len(df_1h_closed)
    if n < 30:
        return None
    limit_idx = (n - 1) if end_idx is None else min(n - 1, int(end_idx))
    p = {**M3_DEFAULT_PARAMS, **params}

    box_n = int(p["box_lookback"])
    choch_n = int(p["choch_lookback"])
    choch_body_min = float(p["choch_body_min"])
    choch_vol_mult = float(p["choch_vol_mult"])
    retest_win = int(p["s1_retest_window"])
    low_tol = float(p["s1_retest_low_tol"])
    close_tol = float(p["s1_retest_close_tol"])

    o = df_1h_closed["open"].to_numpy(dtype=float)
    h = df_1h_closed["high"].to_numpy(dtype=float)
    l = df_1h_closed["low"].to_numpy(dtype=float)
    c = df_1h_closed["close"].to_numpy(dtype=float)
    v = df_1h_closed["volume"].to_numpy(dtype=float)
    ts = df_1h_closed["open_time"].to_numpy(dtype=np.int64)
    vma20 = sma(v, 20)

    choch_idx: int | None = None
    choch_neck: float | None = None
    start_idx = max(box_n + 5, choch_n + 2, 29)
    for i in range(start_idx, limit_idx + 1):
        vm = vma20[i]
        if not np.isfinite(vm) or vm <= 0.0:
            continue
        prev_sup = float(np.min(l[i - choch_n : i - 1]))
        body = abs(c[i] - o[i])
        rng = max(1e-9, h[i] - l[i])
        if c[i] < prev_sup and c[i] < o[i] and body > choch_body_min * rng and v[i] > choch_vol_mult * vm:
            choch_idx = i
            choch_neck = prev_sup

    if choch_idx is None or choch_neck is None:
        return None

    bars_since = limit_idx - choch_idx
    bars_left = max(0, retest_win - bars_since)
    bar_ts = int(ts[choch_idx])
    return {
        "bar_idx": int(choch_idx),
        "bar_ts": bar_ts,
        "bar_bj": fmt_bj(bar_ts),
        "neck": round(float(choch_neck), 6),
        "zone_lo": round(float(choch_neck * low_tol), 6),
        "zone_hi": round(float(choch_neck * close_tol), 6),
        "bars_since": int(bars_since),
        "bars_left": int(bars_left),
        "valid_until_bj": fmt_bj(bar_ts + (retest_win + 1) * 3_600_000),
        "active": bool(0 <= bars_since <= retest_win),
    }


def evaluate_m3_bar(
    df_1h_closed: pd.DataFrame,
    df_4h_closed: pd.DataFrame,
    bar_idx: int,
    params: dict[str, Any],
) -> dict[str, Any]:
    """
    Evaluate a single closed 1H bar strictly causally for M3 L1_Breakout / S1_CHoCH_Retest.

    Returns `{signal: dict|None, reason: str, diagnostics: dict}`.
    """
    p = {**M3_DEFAULT_PARAMS, **params}
    df = df_1h_closed.sort_values("open_time").reset_index(drop=True)
    box_n = int(p["box_lookback"])
    choch_n = int(p["choch_lookback"])
    start_idx = max(box_n + 5, choch_n + 2, 29)
    if bar_idx < start_idx or bar_idx >= len(df):
        return {"signal": None, "reason": "warmup", "diagnostics": {}}

    o = df["open"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    v = df["volume"].to_numpy(dtype=float)
    ts = df["open_time"].to_numpy(dtype=np.int64)

    reg_arr = compute_htf_regime(df, df_4h=df_4h_closed)
    atr_arr = atr(h, l, c, 14)
    vma20 = sma(v, 20)
    e20 = ema(c, 20)
    e55 = ema(c, 55)

    a = float(atr_arr[bar_idx])
    vm = float(vma20[bar_idx])
    reg = int(reg_arr[bar_idx])
    if not np.isfinite(a) or a <= 0.0 or not np.isfinite(vm) or vm <= 0.0:
        return {"signal": None, "reason": "invalid_atr_vma", "diagnostics": {}}

    bh = float(np.max(h[bar_idx - box_n : bar_idx]))
    bl = float(np.min(l[bar_idx - box_n : bar_idx]))
    bw = max(1e-9, bh - bl)
    sup16 = float(np.min(l[max(0, bar_idx - choch_n + 1) : bar_idx + 1]))

    prior_choch = reconstruct_active_choch(df, p, end_idx=bar_idx - 1)
    cur_choch = reconstruct_active_choch(df, p, end_idx=bar_idx)

    diag = {
        "bar_ts": int(ts[bar_idx]),
        "bar_bj": fmt_bj(int(ts[bar_idx])),
        "regime_4h": reg,
        "close": round(float(c[bar_idx]), 6),
        "ema20": round(float(e20[bar_idx]), 6) if np.isfinite(e20[bar_idx]) else None,
        "ema55": round(float(e55[bar_idx]), 6) if np.isfinite(e55[bar_idx]) else None,
        "atr14": round(a, 6),
        "vma20": round(vm, 2),
        "box24_hi": round(bh, 6),
        "box24_lo": round(bl, 6),
        "sup16": round(sup16, 6),
        "choch": cur_choch,
    }

    abs_n = int(p["absorb_lookback"])
    abs_ratio = float(p["absorb_min_ratio"])
    l1_body_min = float(p["l1_body_min"])
    l1_uw_max = float(p["l1_upper_wick_max"])
    l1_vol_mult = float(p["l1_vol_mult"])
    retest_win = int(p["s1_retest_window"])
    low_tol = float(p["s1_retest_low_tol"])
    close_tol = float(p["s1_retest_close_tol"])
    wick_body_min = float(p["s1_wick_body_min"])
    s1_vol_max = float(p["s1_vol_max_mult"])
    s1_max_sl_atr = float(p["s1_max_sl_atr"])
    min_sl_pct = float(p["min_sl_pct"])
    max_sl_skip = float(p["max_sl_pct_skip"]) if p.get("max_sl_pct_skip") is not None else None

    body = abs(c[bar_idx] - o[bar_idx])
    rng = max(1e-9, h[bar_idx] - l[bar_idx])
    uw = h[bar_idx] - max(o[bar_idx], c[bar_idx])

    if reg == 1:
        rec_hl = float(np.min(l[bar_idx - abs_n : bar_idx + 1]))
        if (
            c[bar_idx] > bh
            and c[bar_idx] > o[bar_idx]
            and body >= l1_body_min * rng
            and uw <= l1_uw_max * rng
            and v[bar_idx] >= l1_vol_mult * vm
            and (rec_hl > bl + abs_ratio * bw)
        ):
            epx_c = float(c[bar_idx])
            sl_c = max(rec_hl - 0.2 * a, epx_c - 2.2 * a)
            ir_c = max(min_sl_pct * epx_c, epx_c - sl_c)
            if max_sl_skip is None or (ir_c / epx_c) <= max_sl_skip:
                return {
                    "signal": {
                        "side": "LONG",
                        "signal_type": "L1_Breakout",
                        "init_sl": float(epx_c - ir_c),
                        "min_sl_pct": min_sl_pct,
                        "extra": {"box_hi": round(bh, 6), "rec_hl": round(rec_hl, 6), "atr14": round(a, 6)},
                    },
                    "reason": "L1_Breakout triggered",
                    "diagnostics": diag,
                }
            return {"signal": None, "reason": "L1_Breakout skipped: sl_pct > max_sl_pct_skip", "diagnostics": diag}
        return {"signal": None, "reason": "reg=1 no L1 breakout", "diagnostics": diag}

    if reg == -1:
        if prior_choch is None:
            return {"signal": None, "reason": "reg=-1 waiting CHoCH", "diagnostics": diag}
        dist = bar_idx - int(prior_choch["bar_idx"])
        if not (1 <= dist <= retest_win):
            return {"signal": None, "reason": f"reg=-1 CHoCH window expired ({dist}/{retest_win})", "diagnostics": diag}
        neck = float(prior_choch["neck"])
        if (
            h[bar_idx] >= neck * low_tol
            and c[bar_idx] <= neck * close_tol
            and (uw >= wick_body_min * body or c[bar_idx] < o[bar_idx])
            and v[bar_idx] < s1_vol_max * vm
        ):
            epx_c = float(c[bar_idx])
            sl_c = max(float(h[bar_idx]), neck) + 0.4 * a
            ir_c = max(min_sl_pct * epx_c, sl_c - epx_c)
            if ir_c <= s1_max_sl_atr * a and (max_sl_skip is None or (ir_c / epx_c) <= max_sl_skip):
                return {
                    "signal": {
                        "side": "SHORT",
                        "signal_type": "S1_CHoCH_Retest",
                        "init_sl": float(epx_c + ir_c),
                        "min_sl_pct": min_sl_pct,
                        "extra": {"choch_neck": round(neck, 6), "choch_bar_bj": prior_choch["bar_bj"], "atr14": round(a, 6)},
                    },
                    "reason": "S1_CHoCH_Retest triggered",
                    "diagnostics": diag,
                }
            return {"signal": None, "reason": "S1 retest rejected: SL too wide", "diagnostics": diag}
        return {"signal": None, "reason": f"reg=-1 waiting S1 retest ({dist}/{retest_win})", "diagnostics": diag}

    return {"signal": None, "reason": "reg=0 chop lock (no entries)", "diagnostics": diag}


def update_m3_trailing_stop(
    pos: dict[str, Any],
    df_1h_closed: pd.DataFrame,
    bar_idx: int,
    params: dict[str, Any],
) -> tuple[float, bool, bool]:
    """
    Monotonically tighten 12H extremum trailing stop on closed 1H bar close once >= 1.2R is reached.

    Returns `(new_sl, trail_armed, changed)`.
    """
    p = {**M3_DEFAULT_PARAMS, **params}
    trail_r = float(p["trail_activate_r"])
    trail_n = int(p["trail_lookback"])

    ts = int(df_1h_closed["open_time"].iloc[bar_idx])
    if ts <= int(pos["entry_bar_ts"]):
        return float(pos["sl"]), bool(pos.get("trail_armed", False)), False

    epx = float(pos["entry_price"])
    init_r = float(pos["init_r"])
    cur_sl = float(pos["sl"])
    armed = bool(pos.get("trail_armed", False))

    h = df_1h_closed["high"].to_numpy(dtype=float)
    l = df_1h_closed["low"].to_numpy(dtype=float)
    start = max(0, bar_idx - trail_n + 1)

    new_sl = cur_sl
    if pos["side"] == "LONG":
        if not armed and h[bar_idx] >= epx + trail_r * init_r:
            armed = True
        if armed:
            new_sl = max(cur_sl, float(np.min(l[start : bar_idx + 1])))
    else:
        if not armed and l[bar_idx] <= epx - trail_r * init_r:
            armed = True
        if armed:
            new_sl = min(cur_sl, float(np.max(h[start : bar_idx + 1])))

    changed = (abs(new_sl - cur_sl) > 1e-12) or (armed != bool(pos.get("trail_armed", False)))
    return float(round(new_sl, 6)), armed, changed


def evaluate_t2_15m_bar(
    df_15m_closed: pd.DataFrame,
    df_4h_closed: pd.DataFrame,
    bar_idx: int,
    pool_cfg: dict[str, Any],
    m3_has_position: bool,
) -> dict[str, Any]:
    """
    Evaluate closed 15m bar for T2-ShortOnly (EMA20 upper-wick rejection under 4H bear lock).
    """
    df = df_15m_closed.sort_values("open_time").reset_index(drop=True)
    if bar_idx < 60 or bar_idx >= len(df):
        return {"signal": None, "reason": "warmup", "diagnostics": {}}

    o = df["open"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    ts = df["open_time"].to_numpy(dtype=np.int64)

    reg_arr = compute_htf_regime(df, df_4h=df_4h_closed)
    atr_arr = atr(h, l, c, 14)
    e20 = ema(c, 20)
    e55 = ema(c, 55)
    rsi14 = compute_rsi(c, 14)

    a = float(atr_arr[bar_idx])
    reg = int(reg_arr[bar_idx])
    ev20 = float(e20[bar_idx])
    ev55 = float(e55[bar_idx])
    diag = {
        "bar_ts": int(ts[bar_idx]),
        "bar_bj": fmt_bj(int(ts[bar_idx])),
        "regime_4h": reg,
        "close": round(float(c[bar_idx]), 6),
        "ema20": round(ev20, 6) if np.isfinite(ev20) else None,
        "ema55": round(ev55, 6) if np.isfinite(ev55) else None,
        "atr14": round(a, 6) if np.isfinite(a) else None,
        "rsi14": round(float(rsi14[bar_idx]), 1) if np.isfinite(rsi14[bar_idx]) else None,
    }

    if not np.isfinite(a) or a <= 0.0 or not np.isfinite(ev20) or not np.isfinite(ev55):
        return {"signal": None, "reason": "invalid_indicators", "diagnostics": diag}

    if pool_cfg.get("m3_flat_gate", True) and m3_has_position:
        return {"signal": None, "reason": "gated: m3_1h active position", "diagnostics": diag}
    if reg != -1:
        return {"signal": None, "reason": f"reg={reg} (!= -1)", "diagnostics": diag}
    if not (ev20 < ev55):
        return {"signal": None, "reason": "15m ema20 >= ema55", "diagnostics": diag}

    body = abs(c[bar_idx] - o[bar_idx])
    rng = max(1e-9, h[bar_idx] - l[bar_idx])
    uw = h[bar_idx] - max(o[bar_idx], c[bar_idx])

    uw_body_min = float(pool_cfg.get("upper_wick_body_min", 1.2))
    uw_rng_min = float(pool_cfg.get("upper_wick_range_min", 0.40))
    sl_buf = float(pool_cfg.get("sl_atr_buffer", 0.25))
    max_sl_atr = float(pool_cfg.get("max_sl_atr", 2.2))
    min_sl_pct = float(pool_cfg.get("min_sl_pct", 0.005))
    max_sl_skip = pool_cfg.get("max_sl_pct_skip")

    if h[bar_idx] >= ev20 and c[bar_idx] <= ev20 and uw >= uw_body_min * body and uw >= uw_rng_min * rng:
        epx_c = float(c[bar_idx])
        sl_c = float(h[bar_idx]) + sl_buf * a
        ir_c = max(min_sl_pct * epx_c, sl_c - epx_c)
        if ir_c <= max_sl_atr * a and (max_sl_skip is None or (ir_c / epx_c) <= float(max_sl_skip)):
            return {
                "signal": {
                    "side": "SHORT",
                    "signal_type": "T2_15m_Wick",
                    "init_sl": float(epx_c + ir_c),
                    "min_sl_pct": min_sl_pct,
                    "extra": {"ema20": round(ev20, 6), "atr14": round(a, 6)},
                },
                "reason": "T2_15m_Wick triggered",
                "diagnostics": diag,
            }
        return {"signal": None, "reason": "T2 wick rejected: SL too wide", "diagnostics": diag}

    return {"signal": None, "reason": "waiting 15m EMA20 upper-wick rejection", "diagnostics": diag}


def update_t2_trailing_stop(
    pos: dict[str, Any],
    df_15m_closed: pd.DataFrame,
    bar_idx: int,
    pool_cfg: dict[str, Any],
) -> tuple[float, bool, bool]:
    """Monotonically tighten 12-bar (3H) high trailing stop on closed 15m bars once >= 1.2R."""
    trail_r = float(pool_cfg.get("trail_activate_r", 1.2))
    trail_n = int(pool_cfg.get("trail_lookback", 12))

    ts = int(df_15m_closed["open_time"].iloc[bar_idx])
    if ts <= int(pos["entry_bar_ts"]):
        return float(pos["sl"]), bool(pos.get("trail_armed", False)), False

    epx = float(pos["entry_price"])
    init_r = float(pos["init_r"])
    cur_sl = float(pos["sl"])
    armed = bool(pos.get("trail_armed", False))

    l = df_15m_closed["low"].to_numpy(dtype=float)
    h = df_15m_closed["high"].to_numpy(dtype=float)
    start = max(0, bar_idx - trail_n + 1)

    new_sl = cur_sl
    if not armed and l[bar_idx] <= epx - trail_r * init_r:
        armed = True
    if armed:
        new_sl = min(cur_sl, float(np.max(h[start : bar_idx + 1])))

    changed = (abs(new_sl - cur_sl) > 1e-12) or (armed != bool(pos.get("trail_armed", False)))
    return float(round(new_sl, 6)), armed, changed


def classify_p3_sentiment(
    reg: int,
    atr_med24_val: float,
    er48_val: float,
    pool_cfg: dict[str, Any] | None = None,
) -> int:
    """
    Classify causal 5-state sentiment regime:
      9: CLIMAX_HIBERNATE (ATR24h > 3.5%)
      1: STEADY_BULL (4H=+1 & 1.1% <= ATR24h <= 2.2% & ER48 >= 0.08)
      2: WILD_BULL (4H=+1 otherwise)
     -1: ACTIVE_BEAR (4H=-1 & ATR24h >= 1.6%)
      0: LOW_VOL_CHOP (4H=0 or sluggish bear)
    """
    cfg = pool_cfg or {}
    climax_max = float(cfg.get("atr_climax_max", 0.035))
    steady_min = float(cfg.get("atr_steady_min", 0.011))
    steady_max = float(cfg.get("atr_steady_max", 0.022))
    er_steady_min = float(cfg.get("er48_steady_min", 0.08))
    bear_min = float(cfg.get("atr_bear_min", 0.016))

    if atr_med24_val > climax_max:
        return 9
    if reg == 1:
        return 1 if (steady_min <= atr_med24_val <= steady_max and er48_val >= er_steady_min) else 2
    if reg == -1:
        return -1 if atr_med24_val >= bear_min else 0
    return 0


def evaluate_p3_dynamic_bar(
    df_1h_closed: pd.DataFrame,
    df_4h_closed: pd.DataFrame,
    bar_idx: int,
    params: dict[str, Any],
    pool_cfg: dict[str, Any],
    last_used_choch_ts: int | None = None,
) -> dict[str, Any]:
    """
    Evaluate a closed 1H bar causally for P3 dynamic-sizing + 10X/5X + 5-state sentiment strategy.
    """
    p = {**M3_DEFAULT_PARAMS, **params}
    df = df_1h_closed.sort_values("open_time").reset_index(drop=True)
    box_n = int(p["box_lookback"])
    choch_n = int(p["choch_lookback"])
    start_idx = max(box_n + 5, choch_n + 2, 60)
    if bar_idx < start_idx or bar_idx >= len(df):
        return {"signal": None, "reason": "warmup", "diagnostics": {}}

    o = df["open"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    v = df["volume"].to_numpy(dtype=float)
    ts = df["open_time"].to_numpy(dtype=np.int64)

    reg_arr = compute_htf_regime(df, df_4h=df_4h_closed)
    atr_arr = atr(h, l, c, 14)
    vma20 = sma(v, 20)
    e20 = ema(c, 20)
    e55 = ema(c, 55)

    atr_pct = atr_arr / np.maximum(1e-9, c)
    atr_med24 = pd.Series(atr_pct).rolling(24, min_periods=6).median().to_numpy(dtype=float)
    diff1 = np.abs(np.diff(c, prepend=c[0]))
    net48 = np.abs(c - np.roll(c, 48))
    path48 = pd.Series(diff1).rolling(48).sum().to_numpy(dtype=float)
    er48_arr = np.where(path48 > 1e-12, net48 / path48, 0.0)
    er48_arr[:min(48, len(er48_arr))] = 0.0

    a = float(atr_arr[bar_idx])
    vm = float(vma20[bar_idx])
    reg = int(reg_arr[bar_idx])
    if not np.isfinite(a) or a <= 0.0 or not np.isfinite(vm) or vm <= 0.0:
        return {"signal": None, "reason": "invalid_atr_vma", "diagnostics": {}}

    am = float(atr_med24[bar_idx]) if np.isfinite(atr_med24[bar_idx]) else 0.02
    er = float(er48_arr[bar_idx]) if np.isfinite(er48_arr[bar_idx]) else 0.0
    sent_state = classify_p3_sentiment(reg, am, er, pool_cfg)

    bh = float(np.max(h[bar_idx - box_n : bar_idx]))
    bl = float(np.min(l[bar_idx - box_n : bar_idx]))
    bw = max(1e-9, bh - bl)
    sup16 = float(np.min(l[max(0, bar_idx - choch_n + 1) : bar_idx + 1]))
    prior_choch = reconstruct_active_choch(df, p, end_idx=bar_idx - 1)
    cur_choch = reconstruct_active_choch(df, p, end_idx=bar_idx)

    diag = {
        "bar_ts": int(ts[bar_idx]),
        "bar_bj": fmt_bj(int(ts[bar_idx])),
        "regime_4h": reg,
        "sent_state": sent_state,
        "atr_med24_pct": round(am * 100.0, 2),
        "atr1h_pct": round((a / max(1e-9, c[bar_idx])) * 100.0, 2),
        "er48": round(er, 3),
        "close": round(float(c[bar_idx]), 6),
        "ema20": round(float(e20[bar_idx]), 6) if np.isfinite(e20[bar_idx]) else None,
        "ema55": round(float(e55[bar_idx]), 6) if np.isfinite(e55[bar_idx]) else None,
        "atr14": round(a, 6),
        "vma20": round(vm, 2),
        "box24_hi": round(bh, 6),
        "box24_lo": round(bl, 6),
        "sup16": round(sup16, 6),
        "choch": cur_choch,
    }

    if sent_state == 9:
        return {"signal": None, "reason": f"state=9 climax hibernate (ATR24h={am*100:.2f}% > 3.5%)", "diagnostics": diag}
    if sent_state == 0:
        return {"signal": None, "reason": f"state=0 low-vol/chop hibernate (reg={reg}, ATR24h={am*100:.2f}%)", "diagnostics": diag}

    abs_n = int(p["absorb_lookback"])
    abs_ratio = float(p["absorb_min_ratio"])
    l1_body_min = float(p["l1_body_min"])
    l1_uw_max = float(p["l1_upper_wick_max"])
    l1_vol_mult = float(p["l1_vol_mult"])
    retest_win = int(p["s1_retest_window"])
    low_tol = float(p["s1_retest_low_tol"])
    close_tol = float(p["s1_retest_close_tol"])
    wick_body_min = float(p["s1_wick_body_min"])
    s1_vol_max = float(p["s1_vol_max_mult"])
    s1_max_sl_atr = float(p["s1_max_sl_atr"])
    min_sl_pct = float(p["min_sl_pct"])
    max_sl_skip = float(pool_cfg.get("max_sl_pct_skip", p.get("max_sl_pct_skip", 0.060)))
    sl_10x_max = float(pool_cfg.get("sl_10x_max_pct", 0.045))
    er_hi_th = float(pool_cfg.get("er48_hi_threshold", 0.12))

    body = abs(c[bar_idx] - o[bar_idx])
    rng = max(1e-9, h[bar_idx] - l[bar_idx])
    uw = h[bar_idx] - max(o[bar_idx], c[bar_idx])
    lw = min(o[bar_idx], c[bar_idx]) - l[bar_idx]
    epx_c = float(c[bar_idx])

    if sent_state in (1, 2):
        rec_hl = float(np.min(l[bar_idx - abs_n : bar_idx + 1]))
        if (
            c[bar_idx] > bh
            and c[bar_idx] > o[bar_idx]
            and body >= l1_body_min * rng
            and uw <= l1_uw_max * rng
            and v[bar_idx] >= l1_vol_mult * vm
            and (rec_hl > bl + abs_ratio * bw)
        ):
            sl_c = max(rec_hl - 0.2 * a, epx_c - 2.2 * a)
            ir_c = max(min_sl_pct * epx_c, epx_c - sl_c)
            sl_pct = ir_c / epx_c
            if sl_pct <= max_sl_skip:
                lv = 10.0 if sl_pct <= sl_10x_max else 5.0
                mf = float(pool_cfg.get("margin_l1", 0.40))
                return {
                    "signal": {
                        "side": "LONG",
                        "signal_type": "L1_Breakout",
                        "init_sl": float(epx_c - ir_c),
                        "min_sl_pct": min_sl_pct,
                        "margin_fraction": mf,
                        "leverage": lv,
                        "extra": {"sent_state": sent_state, "er48": round(er, 3), "atr24_pct": round(am * 100.0, 2)},
                    },
                    "reason": f"L1_Breakout triggered ({mf*100:.0f}% @ {lv:.0f}X)",
                    "diagnostics": diag,
                }
            return {"signal": None, "reason": "L1_Breakout skipped: SL too wide", "diagnostics": diag}

        if sent_state == 1 and np.isfinite(e20[bar_idx]) and np.isfinite(e55[bar_idx]) and e20[bar_idx] > e55[bar_idx]:
            if l[bar_idx] <= e20[bar_idx] and c[bar_idx] >= e20[bar_idx] and lw >= 1.2 * body and lw >= 0.40 * rng:
                sl_c = float(l[bar_idx]) - 0.25 * a
                ir_c = max(min_sl_pct * epx_c, epx_c - sl_c)
                sl_pct = ir_c / epx_c
                if ir_c <= 2.2 * a and sl_pct <= max_sl_skip:
                    if er >= er_hi_th:
                        mf = float(pool_cfg.get("margin_t2_hi", 0.25))
                        lv = 10.0 if sl_pct <= sl_10x_max else 5.0
                    else:
                        mf = float(pool_cfg.get("margin_t2_lo", 0.15))
                        lv = 5.0
                    return {
                        "signal": {
                            "side": "LONG",
                            "signal_type": "T2_1H_Long",
                            "init_sl": float(epx_c - ir_c),
                            "min_sl_pct": min_sl_pct,
                            "margin_fraction": mf,
                            "leverage": lv,
                            "extra": {"sent_state": sent_state, "er48": round(er, 3), "ema20": round(float(e20[bar_idx]), 6)},
                        },
                        "reason": f"T2_1H_Long triggered ({mf*100:.0f}% @ {lv:.0f}X)",
                        "diagnostics": diag,
                    }
        return {"signal": None, "reason": f"state={sent_state} waiting L1" + ("/T2-Long" if sent_state == 1 else ""), "diagnostics": diag}

    if sent_state == -1:
        if prior_choch is None:
            return {"signal": None, "reason": "state=-1 waiting CHoCH", "diagnostics": diag}
        if last_used_choch_ts is not None and int(prior_choch["bar_ts"]) == int(last_used_choch_ts):
            return {"signal": None, "reason": "reg=-1 CHoCH already traded", "diagnostics": diag}
        dist = bar_idx - int(prior_choch["bar_idx"])
        if not (1 <= dist <= retest_win):
            return {"signal": None, "reason": f"state=-1 CHoCH window expired ({dist}/{retest_win})", "diagnostics": diag}
        neck = float(prior_choch["neck"])
        if (
            h[bar_idx] >= neck * low_tol
            and c[bar_idx] <= neck * close_tol
            and (uw >= wick_body_min * body or c[bar_idx] < o[bar_idx])
            and v[bar_idx] < s1_vol_max * vm
        ):
            sl_c = max(float(h[bar_idx]), neck) + 0.4 * a
            ir_c = max(min_sl_pct * epx_c, sl_c - epx_c)
            sl_pct = ir_c / epx_c
            if ir_c <= s1_max_sl_atr * a and sl_pct <= max_sl_skip:
                mf = float(pool_cfg.get("margin_s1", 0.15))
                return {
                    "signal": {
                        "side": "SHORT",
                        "signal_type": "S1_CHoCH",
                        "init_sl": float(epx_c + ir_c),
                        "min_sl_pct": min_sl_pct,
                        "margin_fraction": mf,
                        "leverage": 5.0,
                        "extra": {"choch_bar_ts": int(prior_choch["bar_ts"]), "choch_neck": round(neck, 6), "sent_state": sent_state},
                    },
                    "reason": f"S1_CHoCH triggered ({mf*100:.0f}% @ 5X)",
                    "diagnostics": diag,
                }
            return {"signal": None, "reason": "S1 retest rejected: SL too wide", "diagnostics": diag}
        return {"signal": None, "reason": f"state=-1 waiting S1 retest ({dist}/{retest_win})", "diagnostics": diag}

    return {"signal": None, "reason": "idle", "diagnostics": diag}


def check_p3_pyramid_trigger(
    pos: dict[str, Any] | None,
    add_pos: dict[str, Any] | None,
    df_1h_closed: pd.DataFrame,
    bar_idx: int,
    equity: float,
    pool_cfg: dict[str, Any],
) -> dict[str, Any] | None:
    """Trigger one half-size risk-free LONG add-on once trailing stop has locked profit above entry."""
    if pos is None or add_pos is not None:
        return None
    if pos.get("side") != "LONG" or not pos.get("trail_armed") or pos.get("pyramided"):
        return None
    if bar_idx < 0 or bar_idx >= len(df_1h_closed):
        return None
    ts = int(df_1h_closed["open_time"].iloc[bar_idx])
    if ts <= int(pos["entry_bar_ts"]):
        return None

    epx = float(pos["entry_price"])
    sl = float(pos["sl"])
    init_r = float(pos["init_r"])
    c_px = float(df_1h_closed["close"].iloc[bar_idx])

    min_sl_lock = float(pool_cfg.get("pyramid_min_sl_lock", 1.003))
    trig_r = float(pool_cfg.get("pyramid_trigger_r", 1.5))
    if sl < epx * min_sl_lock or c_px < epx + trig_r * init_r:
        return None

    base_mf = float(pos["margin_u"]) / max(1.0, float(equity))
    add_frac = float(pool_cfg.get("pyramid_add_frac", 0.50))
    max_add = float(pool_cfg.get("pyramid_max_add_margin", 0.25))
    max_total = float(pool_cfg.get("pyramid_max_total_margin", 0.70))
    add_mf = min(max_add, base_mf * add_frac)
    if base_mf + add_mf > max_total or add_mf <= 0.01:
        return None

    return {
        "side": "LONG",
        "signal_type": f"{pos['signal_type']}_ADD",
        "init_sl": sl,
        "margin_fraction": float(round(add_mf, 4)),
        "leverage": float(pos["leverage"]),
        "max_sl_pct_skip": 0.08,
    }
