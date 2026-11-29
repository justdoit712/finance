"""Unit tests for cn-data skill."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from adjust import XDXREvent, apply_adjustment, compute_affine_factors, round_half_up  # noqa: E402
from tdx_client import parse_ashare_code  # noqa: E402


class TestCodeNormalization(unittest.TestCase):
    def test_bare_and_suffixed_codes(self) -> None:
        self.assertEqual(parse_ashare_code("600519").ts_code, "600519.SH")
        self.assertEqual(parse_ashare_code("sh600519").ts_code, "600519.SH")
        self.assertEqual(parse_ashare_code("600519.SS").ts_code, "600519.SH")
        self.assertEqual(parse_ashare_code("000001").ts_code, "000001.SZ")
        self.assertFalse(parse_ashare_code("000001").is_index)
        self.assertEqual(parse_ashare_code("000001.SH").ts_code, "000001.SH")
        self.assertTrue(parse_ashare_code("000001.SH").is_index)
        self.assertTrue(parse_ashare_code("510300").is_etf)
        self.assertEqual(parse_ashare_code("920001").market, "bj")
        self.assertEqual(parse_ashare_code("300750").ts_code, "300750.SZ")


class TestAffineAdjustment(unittest.TestCase):
    def test_round_half_up(self) -> None:
        self.assertEqual(round_half_up(1.005, 2), 1.01)
        self.assertEqual(round_half_up(1.004, 2), 1.00)
        self.assertEqual(round_half_up(-260.975, 2), -260.98)

    def test_cash_dividend_and_split_compound_across_suspension(self) -> None:
        # 模拟停牌缺口：2020-05-10 之后停牌至 2020-05-26，期间发生 10 送 10 + 派 10 元两次除权
        df = pd.DataFrame(
            {
                "date": ["2020-05-10", "2020-05-26", "2020-05-27"],
                "open": [100.0, 49.0, 49.0],
                "high": [100.0, 49.0, 49.0],
                "low": [100.0, 49.0, 49.0],
                "close": [100.0, 49.0, 49.0],
                "volume": [1000, 1000, 1000],
            }
        )
        events = [
            XDXREvent(date="2020-05-15", fenhong=20.0),       # 10派20 -> c = 2.0, m = 1.0 -> (100 - 2) = 98
            XDXREvent(date="2020-05-20", songzhuangu=10.0),   # 10送10 -> m = 2.0, c = 0 -> 98 / 2 = 49
        ]
        qfq = apply_adjustment(df, events, adjust="qfq", decimals=2)
        self.assertEqual(qfq["close"].tolist(), [49.0, 49.0, 49.0])

        # 验证 HFQ 锚定最早交易日
        hfq = apply_adjustment(df, events, adjust="hfq", decimals=2)
        self.assertEqual(hfq["close"].iloc[0], 100.0)
        self.assertEqual(hfq["close"].iloc[-1], 100.0)

    def test_future_ex_day_ignored(self) -> None:
        dates = ["2026-05-25", "2026-05-26", "2026-05-27"]
        events = [XDXREvent(date="2026-06-05", fenhong=9.0)]
        factors = compute_affine_factors(dates, events)
        self.assertTrue((factors["qfq_mul"] == 1.0).all())
        self.assertTrue((factors["qfq_add"] == 0.0).all())


if __name__ == "__main__":
    unittest.main()
