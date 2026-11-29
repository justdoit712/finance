"""
ashare_engine.py — 基于 akquant (Rust 内核) 的中国 A 股规则回测适配器。

在不破坏现有 ratios.py / forward.py / fundamental_ratios.py 的前提下，
补充 A 股真实交易规则：
- T+1 持仓冻结（当日买入次日方可卖出）
- 分板块涨跌停检查（主板/ETF ±10%，创业板/科创板 ±20%，北交所 ±30%，ST ±5%）
- 100 股整手买入约束
- 真实费率（佣金默认万2.5最低5元 + 股票卖出印花税0.05% + 过户费万0.1；场内 ETF 免印花税）
- 停牌（volume <= 0）跳过成交
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Mapping

import numpy as np
import pandas as pd

try:
    import akquant as aq
except ImportError as exc:  # pragma: no cover
    raise ImportError("需要安装 akquant (>=0.4.6) 才能运行 A 股回测引擎: pip install akquant") from exc

try:
    from . import engine as bt_engine
    from . import ratios as bt_ratios
except (ImportError, ValueError):
    import engine as bt_engine
    import ratios as bt_ratios


@dataclass(frozen=True)
class BoardSpec:
    board: str
    limit_pct: float
    tick_size: float
    is_etf: bool
    stamp_tax_rate: float


def _round_half_up(val: float, decimals: int = 2) -> float:
    q = Decimal("1") if decimals <= 0 else Decimal("1." + "0" * decimals)
    return float(Decimal(f"{val:.10f}").quantize(q, rounding=ROUND_HALF_UP))


def normalize_symbol(symbol: str) -> str:
    s = symbol.strip().upper()
    if "." in s:
        return s
    m = re.fullmatch(r"(SH|SZ|BJ)(\d{6})", s)
    if m:
        return f"{m.group(2)}.{m.group(1)}"
    if re.fullmatch(r"\d{6}", s):
        if s.startswith(("60", "68", "90", "50", "51", "52", "53", "56", "58")):
            return f"{s}.SH"
        if s.startswith(("43", "83", "87", "92")):
            return f"{s}.BJ"
        return f"{s}.SZ"
    return s


def classify_board(
    symbol: str,
    is_st: bool = False,
    is_etf: bool | None = None,
    stamp_tax_rate: float = 0.0005,
) -> BoardSpec:
    """识别 A 股板块涨跌幅限制、最小变动价位与印花税规则。"""
    ts_code = normalize_symbol(symbol)
    code, _, mkt = ts_code.partition(".")

    etf_flag = is_etf
    if etf_flag is None:
        etf_flag = (mkt == "SH" and code[:2] in {"50", "51", "52", "53", "56", "58"}) or (
            mkt == "SZ" and code[:2] in {"15", "16"}
        )

    tick = 0.001 if etf_flag else 0.01
    eff_stamp = 0.0 if etf_flag else float(stamp_tax_rate)

    if is_st:
        return BoardSpec(board="ST", limit_pct=0.05, tick_size=tick, is_etf=etf_flag, stamp_tax_rate=eff_stamp)
    if mkt == "BJ" or code.startswith(("43", "83", "87", "92")):
        return BoardSpec(board="BSE", limit_pct=0.30, tick_size=tick, is_etf=etf_flag, stamp_tax_rate=eff_stamp)
    if code.startswith(("688", "300", "301")):
        board = "STAR" if code.startswith("688") else "ChiNext"
        return BoardSpec(board=board, limit_pct=0.20, tick_size=tick, is_etf=etf_flag, stamp_tax_rate=eff_stamp)
    return BoardSpec(
        board="ETF" if etf_flag else "Main",
        limit_pct=0.10,
        tick_size=tick,
        is_etf=etf_flag,
        stamp_tax_rate=eff_stamp,
    )


def compute_price_limits(prev_close: float, limit_pct: float, tick_size: float = 0.01) -> tuple[float, float]:
    decimals = 3 if tick_size <= 0.001 else 2
    up = _round_half_up(prev_close * (1.0 + limit_pct), decimals)
    down = _round_half_up(prev_close * (1.0 - limit_pct), decimals)
    return up, down


def check_bar_tradable(
    *,
    open_px: float,
    high_px: float,
    low_px: float,
    close_px: float,
    volume: float,
    prev_close: float | None,
    limit_pct: float,
    tick_size: float = 0.01,
    side: str,
    fill_on: str = "next_open",
) -> tuple[bool, str | None]:
    """检查当前 K 线是否因停牌或涨跌停导致无法成交。"""
    if volume <= 0:
        return False, "SUSPENDED"
    if prev_close is None or prev_close <= 0:
        return True, None

    limit_up, limit_down = compute_price_limits(prev_close, limit_pct, tick_size)
    # 兼容前复权数据轻微浮点偏移，容差取半个 tick 或千分之二
    tol = max(tick_size * 0.5, prev_close * 0.0015)

    if side == "buy":
        sealed_up = low_px >= (limit_up - tol)
        close_up = close_px >= (limit_up - tol)
        if sealed_up or (fill_on == "close" and close_up):
            return False, "LIMIT_UP_NO_BUY"
    elif side == "sell":
        sealed_down = high_px <= (limit_down + tol)
        close_down = close_px <= (limit_down + tol)
        if sealed_down or (fill_on == "close" and close_down):
            return False, "LIMIT_DOWN_NO_SELL"
    return True, None


def prepare_ashare_dataframe(df: pd.DataFrame, symbol: str) -> pd.DataFrame:
    """将常见 OHLCV DataFrame 规整为 akquant 所需格式（含 Asia/Shanghai 时区）。"""
    out = df.copy()
    if "date" not in out.columns and isinstance(out.index, pd.DatetimeIndex):
        out = out.reset_index().rename(columns={out.index.name or "index": "date"})
    col_lower = {c.lower(): c for c in out.columns}
    rename_map = {}
    for std in ("date", "open", "high", "low", "close", "volume", "symbol"):
        if std not in out.columns and std in col_lower:
            rename_map[col_lower[std]] = std
    if rename_map:
        out = out.rename(columns=rename_map)

    if "date" not in out.columns or "close" not in out.columns:
        raise ValueError(f"行情表必须包含 date 与 close 列，当前列: {list(out.columns)}")

    for c, fallback_col in (("open", "close"), ("high", "close"), ("low", "close")):
        if c not in out.columns:
            out[c] = out[fallback_col]
    if "volume" not in out.columns:
        out["volume"] = 100_000.0
    if "symbol" not in out.columns:
        out["symbol"] = normalize_symbol(symbol)

    out["date"] = pd.to_datetime(out["date"])
    if out["date"].dt.tz is None:
        out["date"] = out["date"].dt.tz_localize("Asia/Shanghai")
    else:
        out["date"] = out["date"].dt.tz_convert("Asia/Shanghai")

    out = out.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
    return out


def generate_strategy_signals(
    df: pd.DataFrame,
    strategy: str | pd.Series | Callable[..., pd.Series],
    strategy_params: Mapping[str, Any] | None = None,
) -> pd.Series:
    """复用原有 engine.py 的策略信号生成器，或接受外部信号序列/函数。"""
    params = dict(strategy_params or {})
    if isinstance(strategy, pd.Series):
        sig = strategy.reindex(df.index).fillna("hold")
        return sig
    if callable(strategy):
        sig = strategy(df, **params)
        return pd.Series(sig, index=df.index).fillna("hold")

    key = str(strategy).strip().lower()
    if key == "sma_crossover":
        params.setdefault("fast", 20)
        params.setdefault("slow", 60)
    elif key == "macd":
        key = "macd_crossover"

    strat_map = {
        "sma_crossover": bt_engine.strategy_sma_crossover,
        "rsi_meanrev": bt_engine.strategy_rsi_meanrev,
        "rsi_cross": bt_engine.strategy_rsi_cross,
        "bbands_contrarian": bt_engine.strategy_bbands_contrarian,
        "macd_crossover": bt_engine.strategy_macd,
        "adx": bt_engine.strategy_adx,
        "momentum": bt_engine.strategy_momentum,
        "growth_momentum_combo": bt_engine.strategy_growth_momentum_combo,
    }
    if key not in strat_map:
        raise ValueError(f"不支持的策略 '{strategy}'，可选: {sorted(strat_map)}")

    sig = strat_map[key](df["close"].values, **params)
    sig.index = df.index
    return sig.fillna("hold")


class _AshareSignalStrategy(aq.Strategy):
    """内部桥接策略：在 akquant Rust 内核上叠加 A 股涨跌停与停牌保护。"""

    def __init__(self) -> None:
        super().__init__()
        self._signals: list[str] = []
        self._board: BoardSpec = classify_board("600000.SH")
        self._fill_on: str = "next_open"
        self._fee_buffer: float = 0.002
        self._position_pct: float = 0.95
        self._raw_closes: list[float] | None = None
        self._enforce_limits: bool = True
        self._enforce_suspension: bool = True
        self.idx = 0
        self.prev_close: float | None = None
        self.blocked_events: list[dict[str, Any]] = []
        self.filled_markers: list[dict[str, Any]] = []

    def configure(
        self,
        *,
        signals: list[str],
        board_spec: BoardSpec,
        fill_on: str,
        fee_buffer: float,
        position_pct: float,
        raw_closes: list[float] | None,
        enforce_price_limits: bool = True,
        enforce_suspension: bool = True,
    ) -> "_AshareSignalStrategy":
        self._signals = signals
        self._board = board_spec
        self._fill_on = fill_on
        self._fee_buffer = fee_buffer
        self._position_pct = position_pct
        self._raw_closes = raw_closes
        self._enforce_limits = enforce_price_limits
        self._enforce_suspension = enforce_suspension
        return self

    def on_bar(self, bar: aq.Bar) -> None:
        i = self.idx
        self.idx += 1
        sig = self._signals[i] if i < len(self._signals) else "hold"
        dt_str = bar.timestamp_str[:10] if hasattr(bar, "timestamp_str") else str(i)

        ref_prev = self.prev_close
        cur_ref_close = self._raw_closes[i] if (self._raw_closes is not None and i < len(self._raw_closes)) else bar.close
        self.prev_close = cur_ref_close

        if sig not in ("buy", "sell"):
            return

        if self._enforce_suspension and bar.volume <= 0:
            self.blocked_events.append({"date": dt_str, "side": sig, "reason": "SUSPENDED"})
            return

        if self._enforce_limits:
            ok, reason = check_bar_tradable(
                open_px=bar.open,
                high_px=bar.high,
                low_px=bar.low,
                close_px=bar.close,
                volume=bar.volume,
                prev_close=ref_prev,
                limit_pct=self._board.limit_pct,
                tick_size=self._board.tick_size,
                side=sig,
                fill_on=self._fill_on,
            )
            if not ok and reason:
                self.blocked_events.append({"date": dt_str, "side": sig, "reason": reason})
                return

        pos = int(self.get_position(bar.symbol))
        avail = int(self.get_available_position(bar.symbol))

        if sig == "buy" and pos == 0:
            budget = self.cash * self._position_pct
            lots = int(budget // (bar.close * (1.0 + self._fee_buffer) * 100.0))
            qty = lots * 100
            if qty >= 100:
                self.buy(bar.symbol, qty)
            else:
                self.blocked_events.append({"date": dt_str, "side": "buy", "reason": "INSUFFICIENT_CASH_FOR_1_LOT"})

        elif sig == "sell" and pos > 0:
            if avail <= 0:
                self.blocked_events.append({"date": dt_str, "side": "sell", "reason": "T_PLUS_ONE"})
                return
            self.sell(bar.symbol, avail)

    def on_trade(self, trade: aq.Trade) -> None:
        is_buy = str(trade.side).lower().endswith("buy")
        ts = getattr(trade, "timestamp", None)
        dt_str = pd.Timestamp(ts, tz="Asia/Shanghai").strftime("%Y-%m-%d") if ts is not None else ""
        self.filled_markers.append(
            {
                "time": dt_str,
                "position": "belowBar" if is_buy else "aboveBar",
                "color": "#ef5350" if is_buy else "#26a69a",
                "shape": "arrowUp" if is_buy else "arrowDown",
                "text": "BUY" if is_buy else "SELL",
            }
        )


def _extract_akquant_metrics(res: aq.BacktestResult) -> dict[str, Any]:
    m = res.metrics
    fields = (
        "total_return",
        "annualized_return",
        "sharpe_ratio",
        "sortino_ratio",
        "calmar_ratio",
        "max_drawdown",
        "max_drawdown_pct",
        "win_rate",
        "profit_factor",
        "total_trades",
        "total_commission",
    )
    out: dict[str, Any] = {}
    for f in fields:
        if hasattr(m, f):
            val = getattr(m, f)
            out[f] = round(float(val), 6) if isinstance(val, (int, float)) else val
    return out


def run_ashare_backtest(
    df: pd.DataFrame,
    *,
    symbol: str = "600519.SH",
    strategy: str | pd.Series | Callable[..., pd.Series] = "sma_crossover",
    strategy_params: Mapping[str, Any] | None = None,
    initial_cash: float = 100_000.0,
    commission_rate: float = 0.00025,
    min_commission: float = 5.0,
    stamp_tax_rate: float = 0.0005,
    transfer_fee_rate: float = 0.00001,
    slippage_pct: float = 0.0,
    position_pct: float = 0.95,
    is_st: bool = False,
    is_etf: bool | None = None,
    fill_on: str = "next_open",
    exit_on_last_bar: bool = False,
    raw_close_col: str | None = None,
) -> dict[str, Any]:
    """
    运行完整 A 股规则回测，并返回 akquant 指标、30+ ratios.py 比率、日收益序列与 K 线买卖点标记。
    """
    ts_code = normalize_symbol(symbol)
    board_spec = classify_board(ts_code, is_st=is_st, is_etf=is_etf, stamp_tax_rate=stamp_tax_rate)
    prep = prepare_ashare_dataframe(df, ts_code)
    signals = generate_strategy_signals(prep, strategy=strategy, strategy_params=strategy_params)

    raw_closes = (
        prep[raw_close_col].astype(float).tolist()
        if raw_close_col and raw_close_col in prep.columns
        else None
    )
    fee_buffer = commission_rate + transfer_fee_rate + slippage_pct + 0.002

    strat = _AshareSignalStrategy().configure(
        signals=signals.tolist(),
        board_spec=board_spec,
        fill_on=fill_on,
        fee_buffer=fee_buffer,
        position_pct=position_pct,
        raw_closes=raw_closes,
    )

    inst_cfg = aq.InstrumentConfig(
        symbol=ts_code,
        asset_type="FUND" if board_spec.is_etf else "STOCK",
        tick_size=board_spec.tick_size,
        lot_size=100,
        sellable_after_days=1,
    )
    strat_cfg = aq.StrategyConfig(
        initial_cash=float(initial_cash),
        commission_rate=float(commission_rate),
        min_commission=float(min_commission),
        stamp_tax_rate=float(board_spec.stamp_tax_rate),
        transfer_fee_rate=float(transfer_fee_rate),
        slippage={"type": "percent", "value": float(slippage_pct)} if slippage_pct > 0 else {"type": "zero"},
        exit_on_last_bar=bool(exit_on_last_bar),
    )
    bt_cfg = aq.BacktestConfig(
        strategy_config=strat_cfg,
        instruments_config={ts_code: inst_cfg},
        china_stock=aq.ChinaStockConfig(enforce_tick_size=True),
        timezone="Asia/Shanghai",
        days_per_year=252.0,
        show_progress=False,
    )

    fill_policy = aq.CurrentClose() if fill_on == "close" else aq.NextOpen()
    res = aq.run_backtest(
        data=prep,
        strategy=strat,
        symbols=ts_code,
        config=bt_cfg,
        t_plus_one=True,
        lot_size=100,
        fill_policy=fill_policy,
        show_progress=False,
    )

    eq_daily = res.equity_curve_daily
    eq_vals = eq_daily.astype(float).values if len(eq_daily) >= 2 else np.array([initial_cash, initial_cash], dtype=float)
    academic_ratios = bt_ratios.compute_all(eq_vals)

    return {
        "symbol": ts_code,
        "board": board_spec.board,
        "limit_pct": board_spec.limit_pct,
        "stamp_tax_rate": board_spec.stamp_tax_rate,
        "akquant_metrics": _extract_akquant_metrics(res),
        "ratios": {k: (round(float(v), 6) if isinstance(v, (int, float, np.floating)) and np.isfinite(v) else v) for k, v in academic_ratios.items()},
        "daily_returns": res.daily_returns,
        "equity_curve": eq_daily,
        "trades": res.trades_df,
        "orders": res.orders_df,
        "markers": strat.filled_markers,
        "blocked_events": strat.blocked_events,
    }
