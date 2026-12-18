# -*- coding: utf-8 -*-
"""核心纯函数单测（不连库、不联网）。

跑法：python -m unittest discover -s tests -v
覆盖：
  - 涨停幅度规则（主板 10% / 双创 20% / 北交所 30%）
  - 分时承接分（含已知的涨停饱和现象：强票恒 100）
  - 百分位（样本 <3 返回 None）
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from derive_zt import board_rule  # noqa: E402
import scoring  # noqa: E402


class TestBoardRule(unittest.TestCase):
    def test_main_board(self):
        self.assertEqual(board_rule("sh600000"), 0.10)
        self.assertEqual(board_rule("sz000001"), 0.10)

    def test_gem_and_star(self):
        self.assertEqual(board_rule("sz300949"), 0.20)
        self.assertEqual(board_rule("sh688489"), 0.20)

    def test_bse(self):
        self.assertEqual(board_rule("bj920092"), 0.30)


class TestMinuteScore(unittest.TestCase):
    def test_normal(self):
        self.assertEqual(scoring.minute_score(10, 10, 10, 2.5), 60.8)

    def test_strong(self):
        self.assertEqual(scoring.minute_score(11, 10.5, 10, 2.0), 94.1)

    def test_saturates_on_limit_up(self):
        # 已知行为：强票封板后分时分会顶到 100，彼此不可区分
        self.assertEqual(scoring.minute_score(20, 19, 18, 3), 100.0)

    def test_missing_avg(self):
        self.assertIsNone(scoring.minute_score(10, None, 10, 1))


class TestPercentile(unittest.TestCase):
    def test_small_sample(self):
        self.assertIsNone(scoring.k_percentile([1, 2], 2))

    def test_top(self):
        self.assertEqual(scoring.k_percentile([1, 2, 3], 3), 100.0)


if __name__ == "__main__":
    unittest.main()
