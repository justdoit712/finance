"""Unit tests for China A-share trading rules in ashare_engine."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

import akquant as aq
import pandas as pd

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from ashare_engine import (  # noqa: E402
    check_bar_tradable,
    classify_board,
    compute_price_limits,
    run_ashare_backtest,
)


class TestBoardAndPriceLimits(unittest.TestCase):
    def test_board_classification(self) -> None:
        self.assertEqual(classify_board("600519.SH").limit_pct, 0.10)
        self.assertEqual(classify_board("000001.SZ").limit_pct, 0.10)
        self.assertEqual(classify_board("300750.SZ").limit_pct, 0.20)
        self.assertEqual(classify_board("688981.SH").limit_pct, 0.20)
        self.assertEqual(classify_board("920001.BJ").limit_pct, 0.30)
        self.assertEqual(classify_board("600000.SH", is_st=True).limit_pct, 0.05)

        etf = classify_board("510300.SH")
        self.assertTrue(etf.is_etf)
        self.assertEqual(etf.tick_size, 0.001)
        self.assertEqual(etf.stamp_tax_rate, 0.0)

    def test_limit_up_and_limit_down_blocking(self) -> None:
        up, down = compute_price_limits(10.00, 0.10, 0.01)
        self.assertEqual((up, down), (11.00, 9.00))

        # 一字涨停不可买入，但允许卖出
        ok_buy, reason_buy = check_bar_tradable(
            open_px=11.0, high_px=11.0, low_px=11.0, close_px=11.0,
            volume=1000, prev_close=10.0, limit_pct=0.10, side="buy", fill_on="next_open",
        )
        self.assertFalse(ok_buy)
        self.assertEqual(reason_buy, "LIMIT_UP_NO_BUY")

        ok_sell_on_up, _ = check_bar_tradable(
            open_px=11.0, high_px=11.0, low_px=11.0, close_px=11.0,
            volume=1000, prev_close=10.0, limit_pct=0.10, side="sell", fill_on="next_open",
        )
        self.assertTrue(ok_sell_on_up)

        # 一字跌停不可卖出，但允许买入
        ok_sell, reason_sell = check_bar_tradable(
            open_px=9.0, high_px=9.0, low_px=9.0, close_px=9.0,
            volume=1000, prev_close=10.0, limit_pct=0.10, side="sell", fill_on="next_open",
        )
        self.assertFalse(ok_sell)
        self.assertEqual(reason_sell, "LIMIT_DOWN_NO_SELL")

        # 创业板 +12% 仍未涨停，可买入；+20% 封板不可买入
        ok_gem12, _ = check_bar_tradable(
            open_px=11.2, high_px=11.2, low_px=11.2, close_px=11.2,
            volume=1000, prev_close=10.0, limit_pct=0.20, side="buy", fill_on="close",
        )
        self.assertTrue(ok_gem12)

        ok_gem20, r_gem20 = check_bar_tradable(
            open_px=12.0, high_px=12.0, low_px=12.0, close_px=12.0,
            volume=1000, prev_close=10.0, limit_pct=0.20, side="buy", fill_on="close",
        )
        self.assertFalse(ok_gem20)
        self.assertEqual(r_gem20, "LIMIT_UP_NO_BUY")

        # 停牌跳过
        ok_susp, r_susp = check_bar_tradable(
            open_px=10.0, high_px=10.0, low_px=10.0, close_px=10.0,
            volume=0.0, prev_close=10.0, limit_pct=0.10, side="buy",
        )
        self.assertFalse(ok_susp)
        self.assertEqual(r_susp, "SUSPENDED")


class TestAkquantAshareExecution(unittest.TestCase):
    def test_t_plus_one_and_100_lot_size_enforcement(self) -> None:
        df = pd.DataFrame({
            "date": pd.to_datetime(["2026-01-05 09:45", "2026-01-05 10:00", "2026-01-06 09:45"]),
            "open": [10.0, 10.2, 10.5],
            "high": [10.2, 10.3, 10.6],
            "low": [9.9, 10.1, 10.4],
            "close": [10.1, 10.2, 10.5],
            "volume": [5000, 5000, 5000],
            "symbol": ["600000.SH"] * 3,
        })

        class T1Probe(aq.Strategy):
            def on_start(self) -> None:
                self.step = 0

            def on_bar(self, bar: aq.Bar) -> None:
                self.step += 1
                if self.step == 1:
                    self.buy(bar.symbol, 50)   # 非 100 整数倍 -> 必须被拒绝
                    self.buy(bar.symbol, 100)  # 合规买入
                elif self.step == 2:
                    self.sell(bar.symbol, 100) # 同日卖出 -> T+1 必须被拒绝
                elif self.step == 3:
                    self.sell(bar.symbol, 100) # 次日卖出 -> 成功成交

        res = aq.run_backtest(
            data=df, strategy=T1Probe(), symbols="600000.SH",
            initial_cash=100_000.0, t_plus_one=True, lot_size=100,
            fill_policy=aq.CurrentClose(), show_progress=False,
        )
        orders = res.orders_df
        self.assertEqual(orders.iloc[0]["status"], "rejected")
        self.assertIn("lot size 100", str(orders.iloc[0]["reject_reason"]))
        self.assertEqual(orders.iloc[1]["status"], "filled")
        self.assertEqual(orders.iloc[2]["status"], "rejected")
        self.assertIn("available position", str(orders.iloc[2]["reject_reason"]))
        self.assertEqual(orders.iloc[3]["status"], "filled")

    def test_fees_stamp_tax_and_etf_exemption(self) -> None:
        df = pd.DataFrame({
            "date": pd.date_range("2026-01-05", periods=4, freq="B"),
            "open": [10.0, 10.0, 10.0, 10.0],
            "high": [10.0, 10.0, 10.0, 10.0],
            "low": [10.0, 10.0, 10.0, 10.0],
            "close": [10.0, 10.0, 10.0, 10.0],
            "volume": [100_000] * 4,
        })
        signals = pd.Series(["buy", "sell", "hold", "hold"])

        stock_res = run_ashare_backtest(
            df, symbol="600000.SH", strategy=signals, initial_cash=10_000.0,
            commission_rate=0.00025, min_commission=5.0, stamp_tax_rate=0.0005,
            transfer_fee_rate=0.00001, position_pct=0.95, fill_on="close",
        )
        # 买入 900 股 @10 = 9000 元 -> 佣金5.0 + 过户费0.09 = 5.09
        # 卖出 900 股 @10 = 9000 元 -> 佣金5.0 + 印花税4.5 + 过户费0.09 = 9.59
        stock_orders = stock_res["orders"]
        self.assertAlmostEqual(float(stock_orders.iloc[0]["commission"]), 5.09, places=4)
        self.assertAlmostEqual(float(stock_orders.iloc[1]["commission"]), 9.59, places=4)

        etf_res = run_ashare_backtest(
            df, symbol="510300.SH", strategy=signals, initial_cash=10_000.0,
            commission_rate=0.00025, min_commission=5.0, stamp_tax_rate=0.0005,
            transfer_fee_rate=0.00001, position_pct=0.95, fill_on="close",
        )
        # ETF 卖出免印花税 -> 5.0 + 0.09 = 5.09
        etf_orders = etf_res["orders"]
        self.assertAlmostEqual(float(etf_orders.iloc[1]["commission"]), 5.09, places=4)

    def test_limit_up_and_suspension_blocked_in_run(self) -> None:
        df = pd.DataFrame({
            "date": pd.date_range("2026-01-05", periods=5, freq="B"),
            "open":  [10.0, 11.0, 11.0, 10.5, 10.8],
            "high":  [10.0, 11.0, 11.0, 10.6, 10.9],
            "low":   [10.0, 11.0, 11.0, 10.4, 10.7],
            "close": [10.0, 11.0, 11.0, 10.5, 10.8],
            "volume":[1000, 1000, 0,    1000, 1000],
        })
        # bar 1 (+10% 涨停), bar 2 (停牌 volume=0), bar 3 (正常买入), bar 4 (卖出)
        signals = pd.Series(["hold", "buy", "buy", "buy", "sell"])
        res = run_ashare_backtest(df, symbol="600000.SH", strategy=signals, fill_on="close")
        reasons = [e["reason"] for e in res["blocked_events"]]
        self.assertEqual(reasons, ["LIMIT_UP_NO_BUY", "SUSPENDED"])
        self.assertEqual(len(res["orders"]), 2)
        self.assertEqual(len(res["markers"]), 2)
        self.assertIn("sharpe_ratio", res["ratios"])


if __name__ == "__main__":
    unittest.main()
