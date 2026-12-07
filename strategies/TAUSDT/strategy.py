#!/usr/bin/env python3
"""TAUSDT 专属主力战术策略 (M3: 4H象限锁 + 1H纯右侧L1/S1双引擎 + 12H极值尾随 + 5X/10X混合逐仓)。"""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys
from typing import Any

import numpy as np
import pandas as pd
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLKIT_SCRIPTS = REPO_ROOT / "skills" / "ticker-strategy" / "scripts"
if str(TOOLKIT_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(TOOLKIT_SCRIPTS))

from arena import atr, ema, sma  # noqa: E402

SYMBOL = "TAUSDT"
ASSET_CLASS = "crypto_alt"
TIMEFRAME = "1h"
DIRECTION = "both"
FAMILY = "mtf_right_side_m3"

DEFAULT_PARAMS: dict[str, Any] = {
    "box_lookback": 24,
    "absorb_lookback": 6,
    "absorb_min_ratio": 0.20,
    "l1_body_min": 0.45,
    "l1_upper_wick_max": 0.35,
    "l1_vol_mult": 1.30,
    "choch_lookback": 16,
    "choch_body_min": 0.45,
    "choch_vol_mult": 1.20,
    "s1_retest_window": 10,
    "s1_retest_low_tol": 0.995,
    "s1_retest_close_tol": 1.005,
    "s1_wick_body_min": 0.80,
    "s1_vol_max_mult": 1.20,
    "s1_max_sl_atr": 2.50,
    "trail_activate_r": 1.20,
    "trail_lookback": 12,
    "min_sl_pct": 0.005,
    "max_sl_pct_skip": 0.060,
}

DEFAULT_HYBRID_LEV: dict[str, Any] = {
    "margin_fraction": 0.40,
    "tight_sl_threshold": 0.025,
    "tight_sl_leverage": 10.0,
    "wide_sl_leverage": 5.0,
    "dd_throttle_trigger": -0.20,
    "dd_throttle_recover": -0.10,
    "maintenance_margin_rate": 0.008,
}


def _resample_1h_to_4h(df_1h: pd.DataFrame) -> pd.DataFrame:
    """Strictly causal aggregation from 1H klines to 4H UTC buckets."""
    work = df_1h.sort_values("open_time").reset_index(drop=True).copy()
    bucket = (work["open_time"].to_numpy(dtype=np.int64) // 14_400_000) * 14_400_000
    work["_bucket"] = bucket
    agg = (
        work.groupby("_bucket", as_index=False)
        .agg(
            open_time=("open_time", "first"),
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
            _bars=("close", "size"),
        )
        .sort_values("_bucket")
        .reset_index(drop=True)
    )
    # Keep complete 4-bar buckets (or drop trailing incomplete live bucket if partial)
    agg = agg[agg["_bars"] == 4].drop(columns=["_bars"]).reset_index(drop=True)
    agg["open_time"] = agg["_bucket"]
    return agg.drop(columns=["_bucket"])


def compute_htf_regime(df_exec: pd.DataFrame, df_4h: pd.DataFrame | None = None) -> np.ndarray:
    """
    Compute causal 4H regime (+1 bull, -1 bear, 0 flat/chop) aligned onto execution bars.
    Uses closed 4H bar timestamp (`close_ts = open_time + 14_400_000`) via backward merge_asof.
    """
    if df_4h is None or df_4h.empty:
        htf = _resample_1h_to_4h(df_exec)
    else:
        htf = df_4h.sort_values("open_time").reset_index(drop=True).copy()

    if len(htf) < 10:
        return np.zeros(len(df_exec), dtype=int)

    htf["close_ts"] = htf["open_time"].to_numpy(dtype=np.int64) + 14_400_000
    c_htf = htf["close"].to_numpy(dtype=float)
    htf["ema20"] = ema(c_htf, 20)
    htf["ema55"] = ema(c_htf, 55)

    lows = htf["low"].to_numpy(dtype=float)
    highs = htf["high"].to_numpy(dtype=float)
    cur_sl = p_sl = cur_sh = p_sh = np.nan
    hl_up = np.zeros(len(htf), dtype=bool)
    lh_dn = np.zeros(len(htf), dtype=bool)
    for k in range(4, len(htf)):
        if lows[k - 2] <= min(lows[k - 4], lows[k - 3], lows[k - 1], lows[k]):
            p_sl, cur_sl = cur_sl, lows[k - 2]
        if highs[k - 2] >= max(highs[k - 4], highs[k - 3], highs[k - 1], highs[k]):
            p_sh, cur_sh = cur_sh, highs[k - 2]
        hl_up[k] = (not np.isnan(cur_sl)) and (not np.isnan(p_sl)) and (cur_sl > p_sl)
        lh_dn[k] = (not np.isnan(cur_sh)) and (not np.isnan(p_sh)) and (cur_sh < p_sh)

    e20 = htf["ema20"].to_numpy(dtype=float)
    e55 = htf["ema55"].to_numpy(dtype=float)
    bull = np.isfinite(e55) & (c_htf > e55) & ((e20 >= e55) | hl_up)
    bear = np.isfinite(e55) & (c_htf < e55) & ((e20 <= e55) | lh_dn)
    htf["regime"] = np.where(bull, 1, np.where(bear, -1, 0))

    exec_ts = df_exec[["open_time"]].copy()
    exec_ts["_orig_idx"] = np.arange(len(df_exec))
    merged = pd.merge_asof(
        exec_ts.sort_values("open_time"),
        htf[["close_ts", "regime"]].sort_values("close_ts"),
        left_on="open_time",
        right_on="close_ts",
        direction="backward",
    ).sort_values("_orig_idx")
    return merged["regime"].fillna(0).to_numpy(dtype=int)


def generate_signals(
    df: pd.DataFrame,
    params: dict[str, Any] | None = None,
    df_4h: pd.DataFrame | None = None,
) -> dict[str, np.ndarray]:
    """
    兼容 ticker-strategy / arena.py 引擎的信号生成入口。
    返回 {entry_long, entry_short, exit_long, exit_short} 布尔信号数组。
    """
    p = {**DEFAULT_PARAMS, **(params or {})}
    n = len(df)
    o = df["open"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    v = df["volume"].to_numpy(dtype=float)

    reg = compute_htf_regime(df, df_4h=df_4h)
    atr_arr = atr(h, l, c, 14)
    vma20 = sma(v, 20)

    box_n = int(p["box_lookback"])
    abs_n = int(p["absorb_lookback"])
    abs_ratio = float(p["absorb_min_ratio"])
    l1_body_min = float(p["l1_body_min"])
    l1_uw_max = float(p["l1_upper_wick_max"])
    l1_vol_mult = float(p["l1_vol_mult"])
    choch_n = int(p["choch_lookback"])
    choch_body_min = float(p["choch_body_min"])
    choch_vol_mult = float(p["choch_vol_mult"])
    retest_win = int(p["s1_retest_window"])
    low_tol = float(p["s1_retest_low_tol"])
    close_tol = float(p["s1_retest_close_tol"])
    wick_body_min = float(p["s1_wick_body_min"])
    s1_vol_max = float(p["s1_vol_max_mult"])
    s1_max_sl_atr = float(p["s1_max_sl_atr"])
    trail_r = float(p["trail_activate_r"])
    trail_n = int(p["trail_lookback"])
    min_sl_pct = float(p["min_sl_pct"])
    max_sl_skip = float(p["max_sl_pct_skip"]) if p.get("max_sl_pct_skip") is not None else None

    entry_long = np.zeros(n, dtype=bool)
    entry_short = np.zeros(n, dtype=bool)
    exit_long = np.zeros(n, dtype=bool)
    exit_short = np.zeros(n, dtype=bool)

    pos = 0
    epx = sl = init_r = 0.0
    eidx = 0
    choch_bar = -999
    choch_neck = np.nan

    start_idx = max(box_n + 5, choch_n + 2, 29)
    for i in range(start_idx, n - 1):
        a = atr_arr[i]
        vm = vma20[i]
        if not np.isfinite(a) or a <= 0.0 or not np.isfinite(vm) or vm <= 0.0:
            continue

        bh = float(np.max(h[i - box_n : i]))
        bl = float(np.min(l[i - box_n : i]))
        bw = max(1e-9, bh - bl)

        # Stateful trailing stop tracking -> emits exit_long / exit_short at bar close
        if pos == 1:
            if i > eidx and h[i - 1] >= epx + trail_r * init_r:
                sl = max(sl, float(np.min(l[i - trail_n : i])))
            if c[i] <= sl or l[i] <= sl:
                exit_long[i] = True
                pos = 0
        elif pos == -1:
            if i > eidx and l[i - 1] <= epx - trail_r * init_r:
                sl = min(sl, float(np.max(h[i - trail_n : i])))
            if c[i] >= sl or h[i] >= sl:
                exit_short[i] = True
                pos = 0

        if pos != 0:
            continue

        body = abs(c[i] - o[i])
        rng = max(1e-9, h[i] - l[i])
        uw = h[i] - max(o[i], c[i])

        prev_sup = float(np.min(l[i - choch_n : i - 1]))
        if c[i] < prev_sup and c[i] < o[i] and body > choch_body_min * rng and v[i] > choch_vol_mult * vm:
            choch_bar = i
            choch_neck = prev_sup

        if reg[i] == 1:
            rec_hl = float(np.min(l[i - abs_n : i + 1]))
            if (
                c[i] > bh
                and c[i] > o[i]
                and body >= l1_body_min * rng
                and uw <= l1_uw_max * rng
                and v[i] >= l1_vol_mult * vm
                and (rec_hl > bl + abs_ratio * bw)
            ):
                epx_c = o[i + 1]
                sl_c = max(rec_hl - 0.2 * a, epx_c - 2.2 * a)
                ir_c = max(min_sl_pct * epx_c, epx_c - sl_c)
                if max_sl_skip is None or (ir_c / epx_c) <= max_sl_skip:
                    entry_long[i] = True
                    epx, init_r = epx_c, ir_c
                    sl = epx - init_r
                    pos, eidx = 1, i + 1
        elif reg[i] == -1 and 1 <= (i - choch_bar) <= retest_win:
            if (
                h[i] >= choch_neck * low_tol
                and c[i] <= choch_neck * close_tol
                and (uw >= wick_body_min * body or c[i] < o[i])
                and v[i] < s1_vol_max * vm
            ):
                epx_c = o[i + 1]
                sl_c = max(h[i], choch_neck) + 0.4 * a
                ir_c = max(min_sl_pct * epx_c, sl_c - epx_c)
                if ir_c <= s1_max_sl_atr * a and (max_sl_skip is None or (ir_c / epx_c) <= max_sl_skip):
                    entry_short[i] = True
                    epx, init_r = epx_c, ir_c
                    sl = epx + init_r
                    pos, eidx = -1, i + 1
                    choch_bar = -999

    return {
        "entry_long": entry_long,
        "entry_short": entry_short,
        "exit_long": exit_long,
        "exit_short": exit_short,
    }


def run_m3_hybrid_backtest(
    df_1h: pd.DataFrame,
    df_4h: pd.DataFrame | None = None,
    params: dict[str, Any] | None = None,
    lev_cfg: dict[str, Any] | None = None,
    fee_side: float = 0.0008,
    use_dd_throttle: bool = False,
    init_cap: float = 100.0,
) -> dict[str, Any]:
    """
    精准执行 M3 原生结构止损 + 12H 极值移动止盈 + H1(SL<=2.5%->10X, >2.5%->5X) 逐仓混合回测。
    """
    p = {**DEFAULT_PARAMS, **(params or {})}
    lc = {**DEFAULT_HYBRID_LEV, **(lev_cfg or {})}
    df = df_1h.sort_values("open_time").reset_index(drop=True)
    n = len(df)
    o = df["open"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    v = df["volume"].to_numpy(dtype=float)
    dt = df["datetime"].astype(str).to_numpy()

    reg = compute_htf_regime(df, df_4h=df_4h)
    atr_arr = atr(h, l, c, 14)
    vma20 = sma(v, 20)

    box_n = int(p["box_lookback"])
    abs_n = int(p["absorb_lookback"])
    abs_ratio = float(p["absorb_min_ratio"])
    l1_body_min = float(p["l1_body_min"])
    l1_uw_max = float(p["l1_upper_wick_max"])
    l1_vol_mult = float(p["l1_vol_mult"])
    choch_n = int(p["choch_lookback"])
    choch_body_min = float(p["choch_body_min"])
    choch_vol_mult = float(p["choch_vol_mult"])
    retest_win = int(p["s1_retest_window"])
    low_tol = float(p["s1_retest_low_tol"])
    close_tol = float(p["s1_retest_close_tol"])
    wick_body_min = float(p["s1_wick_body_min"])
    s1_vol_max = float(p["s1_vol_max_mult"])
    s1_max_sl_atr = float(p["s1_max_sl_atr"])
    trail_r = float(p["trail_activate_r"])
    trail_n = int(p["trail_lookback"])
    min_sl_pct = float(p["min_sl_pct"])
    max_sl_skip = float(p["max_sl_pct_skip"]) if p.get("max_sl_pct_skip") is not None else None

    trades: list[dict[str, Any]] = []
    pos = 0
    epx = sl = init_r = 0.0
    eidx = 0
    etype = ""
    choch_bar = -999
    choch_neck = np.nan
    worst_adv = 0.0

    start_idx = max(box_n + 5, choch_n + 2, 29)
    for i in range(start_idx, n - 1):
        a = atr_arr[i]
        vm = vma20[i]
        if not np.isfinite(a) or a <= 0.0 or not np.isfinite(vm) or vm <= 0.0:
            continue

        bh = float(np.max(h[i - box_n : i]))
        bl = float(np.min(l[i - box_n : i]))
        bw = max(1e-9, bh - bl)

        if pos == 1:
            worst_adv = min(worst_adv, (l[i] / epx) - 1.0)
            if i > eidx and h[i - 1] >= epx + trail_r * init_r:
                sl = max(sl, float(np.min(l[i - trail_n : i])))
            if l[i] <= sl:
                xpx = min(o[i], sl) if o[i] < sl else sl
                raw_ret = (xpx / epx - 1.0) - 2.0 * fee_side
                trades.append({
                    "entry_dt": dt[eidx],
                    "exit_dt": dt[i],
                    "side": "LONG",
                    "type": etype,
                    "entry": epx,
                    "exit": xpx,
                    "init_sl_pct": init_r / epx,
                    "max_mae_raw": abs(worst_adv),
                    "sl_exec_mae": max(0.0, 1.0 - (xpx / epx)),
                    "ret_1x": raw_ret,
                    "bars": i - eidx,
                })
                pos = 0
        elif pos == -1:
            worst_adv = min(worst_adv, 1.0 - (h[i] / epx))
            if i > eidx and l[i - 1] <= epx - trail_r * init_r:
                sl = min(sl, float(np.max(h[i - trail_n : i])))
            if h[i] >= sl:
                xpx = max(o[i], sl) if o[i] > sl else sl
                raw_ret = (1.0 - xpx / epx) - 2.0 * fee_side
                trades.append({
                    "entry_dt": dt[eidx],
                    "exit_dt": dt[i],
                    "side": "SHORT",
                    "type": etype,
                    "entry": epx,
                    "exit": xpx,
                    "init_sl_pct": init_r / epx,
                    "max_mae_raw": abs(worst_adv),
                    "sl_exec_mae": max(0.0, (xpx / epx) - 1.0),
                    "ret_1x": raw_ret,
                    "bars": i - eidx,
                })
                pos = 0

        if pos != 0:
            continue

        body = abs(c[i] - o[i])
        rng = max(1e-9, h[i] - l[i])
        uw = h[i] - max(o[i], c[i])

        prev_sup = float(np.min(l[i - choch_n : i - 1]))
        if c[i] < prev_sup and c[i] < o[i] and body > choch_body_min * rng and v[i] > choch_vol_mult * vm:
            choch_bar = i
            choch_neck = prev_sup

        if reg[i] == 1:
            rec_hl = float(np.min(l[i - abs_n : i + 1]))
            if (
                c[i] > bh
                and c[i] > o[i]
                and body >= l1_body_min * rng
                and uw <= l1_uw_max * rng
                and v[i] >= l1_vol_mult * vm
                and (rec_hl > bl + abs_ratio * bw)
            ):
                epx_c = o[i + 1]
                sl_c = max(rec_hl - 0.2 * a, epx_c - 2.2 * a)
                ir_c = max(min_sl_pct * epx_c, epx_c - sl_c)
                if max_sl_skip is None or (ir_c / epx_c) <= max_sl_skip:
                    epx, init_r = epx_c, ir_c
                    sl = epx - init_r
                    pos, eidx, etype = 1, i + 1, "L1_Breakout"
                    worst_adv = 0.0
        elif reg[i] == -1 and 1 <= (i - choch_bar) <= retest_win:
            if (
                h[i] >= choch_neck * low_tol
                and c[i] <= choch_neck * close_tol
                and (uw >= wick_body_min * body or c[i] < o[i])
                and v[i] < s1_vol_max * vm
            ):
                epx_c = o[i + 1]
                sl_c = max(h[i], choch_neck) + 0.4 * a
                ir_c = max(min_sl_pct * epx_c, sl_c - epx_c)
                if ir_c <= s1_max_sl_atr * a and (max_sl_skip is None or (ir_c / epx_c) <= max_sl_skip):
                    epx, init_r = epx_c, ir_c
                    sl = epx + init_r
                    pos, eidx, etype = -1, i + 1, "S1_CHoCH_Retest"
                    choch_bar = -999
                    worst_adv = 0.0

    # Simulate H1 (+ optional H4 DD throttle) isolated 5X/10X execution
    margin_frac = float(lc["margin_fraction"])
    sl_th = float(lc["tight_sl_threshold"])
    lev_10 = float(lc["tight_sl_leverage"])
    lev_5 = float(lc["wide_sl_leverage"])
    mmr = float(lc["maintenance_margin_rate"])
    dd_trig = float(lc["dd_throttle_trigger"])
    dd_rec = float(lc["dd_throttle_recover"])

    eq = init_cap
    pk = init_cap
    mdd = 0.0
    eq_1x = 1.0
    pk_1x = 1.0
    mdd_1x = 0.0
    liqs = 0
    mode_5x = False
    cnt_10x = cnt_5x = 0

    for t in trades:
        eq_1x *= 1.0 + t["ret_1x"]
        pk_1x = max(pk_1x, eq_1x)
        mdd_1x = min(mdd_1x, eq_1x / pk_1x - 1.0)

        if use_dd_throttle:
            cur_dd = eq / pk - 1.0
            if cur_dd <= dd_trig:
                mode_5x = True
            elif cur_dd >= dd_rec:
                mode_5x = False

        lev_used = lev_5 if (mode_5x or t["init_sl_pct"] > sl_th) else lev_10
        if lev_used == lev_10:
            cnt_10x += 1
        else:
            cnt_5x += 1

        liq_dist = (1.0 / lev_used) - mmr
        liquidated = (t["sl_exec_mae"] >= liq_dist) or (t["ret_1x"] <= -liq_dist) or (
            t["init_sl_pct"] >= liq_dist and t["max_mae_raw"] >= liq_dist
        )
        margin = eq * margin_frac
        roe = -1.0 if liquidated else max(-1.0, lev_used * t["ret_1x"])
        if roe <= -1.0:
            liqs += 1
        pnl = margin * roe
        eq = max(0.0, eq + pnl)
        pk = max(pk, eq)
        mdd = min(mdd, eq / pk - 1.0)
        t["lev_used"] = lev_used
        t["roe"] = roe
        t["pnl_u"] = pnl
        t["eq_after"] = eq

    tdf = pd.DataFrame(trades)
    rets_1x = tdf["ret_1x"].to_numpy(dtype=float) if len(tdf) else np.array([])
    wins = rets_1x[rets_1x > 0]
    losses = rets_1x[rets_1x <= 0]
    pf = float(wins.sum() / abs(losses.sum())) if len(losses) and abs(losses.sum()) > 1e-12 else (9.99 if len(wins) else 0.0)
    ret_hyb_pct = (eq / init_cap - 1.0) * 100.0
    calmar_hyb = ret_hyb_pct / abs(mdd * 100.0) if mdd < 0 else np.inf

    return {
        "trades": tdf,
        "summary": {
            "count": len(tdf),
            "win_rate_pct": float((rets_1x > 0).mean() * 100.0) if len(rets_1x) else 0.0,
            "pf": pf,
            "ret_1x_pct": (eq_1x - 1.0) * 100.0,
            "mdd_1x_pct": mdd_1x * 100.0,
            "final_u": eq,
            "ret_hybrid_pct": ret_hyb_pct,
            "mdd_hybrid_pct": mdd * 100.0,
            "calmar_hybrid": calmar_hyb,
            "liqs": liqs,
            "cnt_10x": cnt_10x,
            "cnt_5x": cnt_5x,
        },
    }


def _run_native_summary() -> None:
    here = Path(__file__).resolve().parent
    cfg = yaml.safe_load((here / "config.yaml").read_text(encoding="utf-8"))
    cache_1h = here / ".cache" / f"{SYMBOL}_1h_{cfg.get('days', 90)}d.csv"
    cache_4h = here / ".cache" / f"{SYMBOL}_4h_{cfg.get('days', 90)}d.csv"
    if not cache_1h.exists():
        candidates = sorted((here / ".cache").glob(f"{SYMBOL}_1h_*d.csv"))
        if not candidates:
            raise FileNotFoundError(f"未找到 {SYMBOL} 1h 本地行情缓存: {here / '.cache'}")
        cache_1h = candidates[0]
    df_1h = pd.read_csv(cache_1h)
    df_4h = pd.read_csv(cache_4h) if cache_4h.exists() else None

    for lbl, mf, dd_th in [
        ("H1标准 (40%仓位 | SL<=2.5%用10X, >2.5%降5X)", 0.40, False),
        ("H1稳健 (30%仓位 | SL<=2.5%用10X, >2.5%降5X)", 0.30, False),
        ("H1+H4熔断 (30%仓位 | 回撤-20%强降5X)", 0.30, True),
    ]:
        lcfg = {**cfg.get("hybrid_leverage", DEFAULT_HYBRID_LEV), "margin_fraction": mf}
        res = run_m3_hybrid_backtest(df_1h, df_4h=df_4h, params=cfg.get("params"), lev_cfg=lcfg, use_dd_throttle=dd_th)
        s = res["summary"]
        print(
            f"[NATIVE M3 {cache_1h.name}] {lbl} | {s['count']}笔 (10X:{s['cnt_10x']}/5X:{s['cnt_5x']}) "
            f"| 胜率 {s['win_rate_pct']:.1f}% PF {s['pf']:.2f} | 1X {s['ret_1x_pct']:+.2f}% (DD {s['mdd_1x_pct']:.2f}%) "
            f"| 混合100U->{s['final_u']:.1f}U ({s['ret_hybrid_pct']:+.1f}%) DD {s['mdd_hybrid_pct']:.1f}% Calmar {s['calmar_hybrid']:.2f} | 强平 {s['liqs']}"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=f"{SYMBOL} M3 + 5X/10X Hybrid Strategy Runner")
    parser.add_argument("--native", action="store_true", help="Run exact M3 + H1/H4 5X/10X hybrid backtest on local cache")
    parser.add_argument("--no-rerun", action="store_true", help="Skip ticker-strategy build_strategy.py rerun")
    args = parser.parse_args()

    _run_native_summary()
    if not args.no_rerun and not args.native:
        cli = TOOLKIT_SCRIPTS / "build_strategy.py"
        subprocess.run([sys.executable, str(cli), "rerun", "--symbol", SYMBOL], check=True)
