import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backtest.engine import BacktestConfig, run_backtest  # noqa: E402
from coint_pairs.data import select_universe, trim_to_trading_period  # noqa: E402


def synthetic_prices(seed=0, n=900, hedge=0.7):
    """BTC random walk + a cointegrated pair: log A = hedge * log B + stationary noise."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="4h", tz="UTC")
    btc = np.cumsum(rng.normal(0, 0.01, n)) + np.log(30000)
    logb = np.cumsum(rng.normal(0, 0.012, n)) + np.log(50)
    noise = np.zeros(n)
    for i in range(1, n):
        noise[i] = 0.9 * noise[i - 1] + rng.normal(0, 0.02)
    loga = hedge * logb + noise + 0.5
    df = pd.DataFrame({"BTCUSDT": np.exp(btc), "AUSDT": np.exp(loga), "BUSDT": np.exp(logb)}, index=idx)
    return df


def run(seed=0):
    prices = synthetic_prices(seed)
    cfg = BacktestConfig(window=200, rescan_step=30, beta_threshold=10.0, max_half_life=200,
                         max_notional_per_pair=0.05, capital=100_000.0, fee_bps=5, slippage_bps=5)
    out = run_backtest(prices, ["AUSDT", "BUSDT"], cfg, log_fn=lambda *a, **k: None)
    return cfg, out


def test_final_equity_matches_trade_log_including_forced_close():
    for seed in range(3):
        cfg, out = run(seed)
        if out["trades"]:
            expected = cfg.capital + sum(t.net_pnl for t in out["trades"])
            assert out["equity_curve"].iloc[-1] == pytest.approx(expected, rel=1e-9, abs=1e-6)


def test_dollar_legs_follow_the_hedge_ratio_at_entry():
    seen = 0
    for seed in range(4):
        _, out = run(seed)
        for t in out["trades"]:
            d1 = abs(t.qty1) * t.entry_price1
            d2 = abs(t.qty2) * t.entry_price2
            assert d2 / d1 == pytest.approx(t.hedge, rel=1e-6)
            assert t.hedge > 0
            assert np.sign(t.qty1) == -np.sign(t.qty2)
            seen += 1
    assert seen > 0, "the synthetic cointegrated pair should trade at least once"


def test_universe_selection_ignores_data_after_selection_end():
    idx = pd.date_range("2024-01-01", periods=400, freq="4h", tz="UTC")
    rows = []
    for sym, late_volume in (("AAA", 1.0), ("BBB", 1.0), ("CCC", 1000.0)):
        vol = np.where(np.arange(400) < 200, 100.0, 100.0 * late_volume)   # CCC only becomes liquid later
        if sym == "BBB":
            vol = np.where(np.arange(400) < 200, 150.0, 150.0)
        rows.append(pd.DataFrame({"Date": idx, "Open": 1.0, "High": 1.0, "Low": 1.0, "Close": 1.0,
                                  "Volume": vol, "Symbol": sym}))
    df = pd.concat(rows, ignore_index=True)
    end = idx[199]
    early = select_universe(df, top_n=1, selection_end=end)
    full = select_universe(df, top_n=1)
    assert early == ["BBB"]        # the best symbol BEFORE the cut
    assert full == ["CCC"]         # the whole-file choice leaks the later liquidity


def test_trim_keeps_warmup_before_the_first_traded_bar():
    idx = pd.date_range("2024-01-01", periods=500, freq="4h", tz="UTC")
    prices = pd.DataFrame({"X": 1.0}, index=idx)
    end = idx[250]
    trimmed = trim_to_trading_period(prices, end, window=200)
    assert trimmed.index[0] == idx[50]
    assert trimmed.index[200] == end   # the first tradable bar (index == window) is the selection end
