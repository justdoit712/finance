"""
adjust.py — 通达信口径仿射复权引擎 (参考 injoyai/tdx protocol/model_gbbq.go)。

模型:
    price_adj = round_half_up(mul * price_raw + add)

关键细节:
1. 现金分红与送转/配股不能只用纯比例缩放，必须用仿射变换 (A * price + B)。
2. 停牌期多个 ex-day 落入同一停牌缺口时，按日期位置从最新交易日向过去回溯复合，不丢事件。
3. 严格过滤 ex_date > latest_trade_date 的“已公告但未生效”分红记录，防止整段历史平移。
4. 舍入采用传统四舍五入（ROUND_HALF_UP，逢五进一），对齐通达信桌面端。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable, Sequence

import pandas as pd


@dataclass(frozen=True)
class XDXREvent:
    """除权除息事件 (TDX gbbq category=1)。"""

    date: str  # YYYY-MM-DD
    fenhong: float = 0.0      # 每10股现金分红（元）
    peigujia: float = 0.0     # 配股价（元）
    songzhuangu: float = 0.0  # 每10股送转股数
    peigu: float = 0.0        # 每10股配股数

    def mc(self) -> tuple[float, float]:
        """返回单次除权事件的仿射系数 (m, c)，满足 P_adj = (P - c) / m。"""
        fh = round(float(self.fenhong or 0.0), 2)
        pgj = round(float(self.peigujia or 0.0), 2)
        sz = round(float(self.songzhuangu or 0.0), 2)
        pg = round(float(self.peigu or 0.0), 2)
        m = (10.0 + sz + pg) / 10.0
        c = (fh - pg * pgj) / 10.0
        if m == 0.0:
            m = 1.0
        return m, c


def round_half_up(value: float, decimals: int = 2) -> float:
    """逢五进一四舍五入，对齐通达信分/厘口径。"""
    fmt = f"{value:.10f}"
    quantum = Decimal("1") if decimals <= 0 else Decimal("1." + "0" * decimals)
    return float(Decimal(fmt).quantize(quantum, rounding=ROUND_HALF_UP))


def _normalize_events(events: Iterable[XDXREvent | dict]) -> list[XDXREvent]:
    out: list[XDXREvent] = []
    for ev in events:
        if isinstance(ev, XDXREvent):
            item = ev
        else:
            dt = str(ev.get("date", "")).strip()[:10]
            if not dt:
                continue
            item = XDXREvent(
                date=dt,
                fenhong=float(ev.get("fenhong", 0.0) or 0.0),
                peigujia=float(ev.get("peigujia", 0.0) or 0.0),
                songzhuangu=float(ev.get("songzhuangu", 0.0) or 0.0),
                peigu=float(ev.get("peigu", 0.0) or 0.0),
            )
        if any((item.fenhong, item.songzhuangu, item.peigu)):
            out.append(item)
    out.sort(key=lambda x: x.date)
    return out


def compute_affine_factors(
    dates: Sequence[str],
    events: Iterable[XDXREvent | dict],
) -> pd.DataFrame:
    """
    为升序交易日期序列计算每日仿射复权系数:
        qfq_mul, qfq_add, hfq_mul, hfq_add
    """
    date_list = [str(d)[:10] for d in dates]
    if not date_list:
        return pd.DataFrame(columns=["date", "qfq_mul", "qfq_add", "hfq_mul", "hfq_add"])

    # 验证或按升序对齐后再还原
    indexed = sorted(enumerate(date_list), key=lambda x: x[1])
    sorted_dates = [d for _, d in indexed]
    latest_date = sorted_dates[-1]

    # 丢弃尚未生效的未来除权记录
    active_events = [ev for ev in _normalize_events(events) if ev.date <= latest_date]
    mc_events = [(ev.date, *ev.mc()) for ev in active_events]

    n = len(sorted_dates)
    qfq_mul = [1.0] * n
    qfq_add = [0.0] * n

    a, b = 1.0, 0.0
    ei = len(mc_events) - 1
    for i in range(n - 1, -1, -1):
        d = sorted_dates[i]
        while ei >= 0 and mc_events[ei][0] > d:
            _, m, c = mc_events[ei]
            a = a / m
            b = b - a * c
            ei -= 1
        qfq_mul[i] = a
        qfq_add[i] = b

    a0, b0 = qfq_mul[0], qfq_add[0]
    hfq_mul = [(m / a0) if a0 != 0.0 else 1.0 for m in qfq_mul]
    hfq_add = [((ad - b0) / a0) if a0 != 0.0 else 0.0 for ad in qfq_add]

    rows = [None] * n
    for sorted_pos, (orig_idx, d) in enumerate(indexed):
        rows[orig_idx] = {
            "date": d,
            "qfq_mul": qfq_mul[sorted_pos],
            "qfq_add": qfq_add[sorted_pos],
            "hfq_mul": hfq_mul[sorted_pos],
            "hfq_add": hfq_add[sorted_pos],
        }
    return pd.DataFrame(rows)


def apply_adjustment(
    df: pd.DataFrame,
    events: Iterable[XDXREvent | dict],
    adjust: str = "qfq",
    decimals: int = 2,
    price_cols: Sequence[str] = ("open", "high", "low", "close"),
) -> pd.DataFrame:
    """
    对包含 ``date`` 和 OHLC 列的 DataFrame 施加前复权(qfq)或后复权(hfq)。
    成交量与成交额不复权；若 adjust == 'none' 则原样返回副本。
    """
    out = df.copy()
    if out.empty or adjust == "none":
        return out
    if adjust not in ("qfq", "hfq"):
        raise ValueError(f"不支持的复权类型 '{adjust}'，可选: none, qfq, hfq")

    factors = compute_affine_factors(out["date"].astype(str).tolist(), events)
    mul_col = "qfq_mul" if adjust == "qfq" else "hfq_mul"
    add_col = "qfq_add" if adjust == "qfq" else "hfq_add"

    muls = factors[mul_col].to_numpy()
    adds = factors[add_col].to_numpy()

    for col in price_cols:
        if col in out.columns:
            vals = out[col].astype(float).to_numpy() * muls + adds
            out[col] = [round_half_up(float(v), decimals=decimals) for v in vals]
    return out
