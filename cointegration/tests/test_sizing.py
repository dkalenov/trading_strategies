import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np

from coint_pairs.sizing import spread_notional, calculate_qty, valid_hedge


def test_legs_are_in_the_hedge_ratio_and_fill_the_cap():
    d1, d2 = spread_notional(hedge=0.6, capital=100_000, max_notional_per_pair=0.05)
    assert abs((d1 + d2) - 5_000) < 1e-6
    assert abs(d2 / d1 - 0.6) < 1e-12


def test_traded_portfolio_reproduces_the_screened_spread_change():
    """Long d1 of asset 1 / short d2 of asset 2 must earn d1 * (r1 - hedge * r2)."""
    hedge, r1, r2 = 0.8, 0.03, 0.01
    d1, d2 = spread_notional(hedge, capital=100_000, max_notional_per_pair=0.05)
    pnl = d1 * r1 - d2 * r2
    assert abs(pnl - d1 * (r1 - hedge * r2)) < 1e-9


def test_non_positive_or_invalid_hedge_is_rejected():
    for h in (0.0, -0.4, float("nan"), float("inf")):
        assert not valid_hedge(h)
        assert spread_notional(h, 100_000) == (0.0, 0.0)
    assert valid_hedge(1.2)


def test_calculate_qty_respects_hard_cap():
    qty1, qty2 = calculate_qty(
        dollar1=4_000, dollar2=4_000, price1=100, price2=50,
        capital=100_000, max_notional_per_pair=0.05,
    )
    notional = abs(qty1) * 100 + abs(qty2) * 50
    assert notional <= 5_000 + 1e-6


def test_calculate_qty_zero_price_is_safe():
    qty1, qty2 = calculate_qty(dollar1=100, dollar2=100, price1=0, price2=10,
                                capital=100_000, max_notional_per_pair=0.05)
    assert qty1 == 0.0
