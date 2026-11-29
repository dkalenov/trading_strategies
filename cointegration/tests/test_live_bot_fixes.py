"""Tests for the live-bot fixes beyond the backtest engine: rescan throttling, fetching held
symbols that fell out of the ranked universe, idempotent retries, real fill prices, scoped stop
cancellation, and the same-symbol (netting) guard. Same no-network mocking style as
test_bot_cycle.py.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np
import pandas as pd
import pytest

from bot.config import BotConfig
from bot.db import Db, OpenPositionRow
from bot.exchange import BinanceFuturesClient
from bot.risk import RiskManager
from bot.execution.order_manager import OrderManager
from bot.execution.position_manager import PositionManager, pair_key
import bot.main as bot_main
from tests.test_bot_cycle import make_synthetic_prices, _NullLogger


@pytest.fixture
def cfg(tmp_path):
    c = BotConfig()
    c.dry_run = True
    c.universe_size = 3
    c.window = 200
    c.rescan_step_bars = 30
    c.beta_threshold = 0.9
    c.max_half_life = 300
    c.z_entry = 0.5
    c.capital_usd = 100_000
    c.db_path = str(tmp_path / "test_state.sqlite3")
    return c


def _wire_common_mocks(monkeypatch, prices, universe):
    async def fake_get_universe(client, cfg, logger):
        return universe

    async def fake_fetch_price_matrix(self, symbols, timeframe, limit):
        return prices[[s for s in symbols if s in prices.columns]]

    async def fake_get_last_price(self, symbol):
        return float(prices[symbol].iloc[-1])

    async def fake_round_passthrough(self, symbol, value):
        return float(value)

    monkeypatch.setattr(bot_main, "get_universe", fake_get_universe)
    monkeypatch.setattr(BinanceFuturesClient, "fetch_price_matrix", fake_fetch_price_matrix)
    monkeypatch.setattr(BinanceFuturesClient, "get_last_price", fake_get_last_price)
    monkeypatch.setattr(BinanceFuturesClient, "round_amount", fake_round_passthrough)
    monkeypatch.setattr(BinanceFuturesClient, "round_price", fake_round_passthrough)


def make_stack(cfg):
    db = Db(cfg.db_path)
    client = BinanceFuturesClient(cfg)
    order_mgr = OrderManager(client, cfg.dry_run, logger=_NullLogger())
    position_mgr = PositionManager(cfg, db, order_mgr, logger=_NullLogger())
    risk = RiskManager(cfg, db, logger=_NullLogger())
    return db, client, order_mgr, position_mgr, risk


# ---------------------------------------------------------------- 4.5 rescan throttling

def test_rescan_is_skipped_within_the_step_window(cfg, monkeypatch):
    prices = make_synthetic_prices(n=260)
    universe = ["ASSETAUSDT", "ASSETBUSDT", "ASSETCUSDT", "BTCUSDT"]
    _wire_common_mocks(monkeypatch, prices, universe)

    calls = []
    import bot.strategy as strategy_mod
    real_rescan = strategy_mod.rescan_pairs

    def counting_rescan(price_matrix, cfg):
        calls.append(len(price_matrix))
        return real_rescan(price_matrix, cfg)

    monkeypatch.setattr(bot_main, "rescan_pairs", counting_rescan)

    db, client, order_mgr, position_mgr, risk = make_stack(cfg)
    asyncio.run(bot_main.run_cycle(cfg, client, db, risk, position_mgr, logger=_NullLogger()))
    assert len(calls) == 1  # first cycle: no persisted state yet, must rescan

    asyncio.run(bot_main.run_cycle(cfg, client, db, risk, position_mgr, logger=_NullLogger()))
    assert len(calls) == 1  # same bar_time as last rescan: must reuse the persisted screen

    last_bar_time, eligible = db.get_screen_state()
    assert last_bar_time is not None and eligible
    db.close()


def test_rescan_runs_again_once_the_step_window_has_passed(cfg, monkeypatch):
    prices = make_synthetic_prices(n=260)
    universe = ["ASSETAUSDT", "ASSETBUSDT", "ASSETCUSDT", "BTCUSDT"]
    _wire_common_mocks(monkeypatch, prices, universe)

    calls = []
    import bot.strategy as strategy_mod
    real_rescan = strategy_mod.rescan_pairs
    monkeypatch.setattr(bot_main, "rescan_pairs", lambda pm, c: (calls.append(1), real_rescan(pm, c))[1])

    db, client, order_mgr, position_mgr, risk = make_stack(cfg)
    stale_bar_time = prices.index[-1] - pd.Timedelta(hours=4) * (cfg.rescan_step_bars + 5)
    db.save_screen_state(str(stale_bar_time), {})

    asyncio.run(bot_main.run_cycle(cfg, client, db, risk, position_mgr, logger=_NullLogger()))
    assert len(calls) == 1  # far more than rescan_step_bars have passed: must rescan
    db.close()


def test_rescan_screens_only_the_ranked_universe_not_held_extras(cfg, monkeypatch):
    prices = make_synthetic_prices(n=260)
    universe = ["ASSETAUSDT", "ASSETBUSDT", "BTCUSDT"]  # ASSETCUSDT NOT in the ranked universe
    _wire_common_mocks(monkeypatch, prices, universe)

    db, client, order_mgr, position_mgr, risk = make_stack(cfg)
    # a position already open in a symbol outside the current universe
    db.upsert_open_position(OpenPositionRow(
        pair_key=pair_key("ASSETCUSDT", "ASSETAUSDT"), leg1="ASSETCUSDT", leg2="ASSETAUSDT",
        direction=1, hedge=0.5, qty1=1.0, qty2=-0.5, entry_price1=1.0, entry_price2=1.0,
        entry_bar_time=str(prices.index[100]), entry_z=2.0, entry_cost=0.0,
        formed_at_time=str(prices.index[100]),
    ))

    seen_columns = []
    import bot.strategy as strategy_mod
    real_rescan = strategy_mod.rescan_pairs

    def capturing_rescan(price_matrix, cfg):
        seen_columns.append(set(price_matrix.columns))
        return real_rescan(price_matrix, cfg)

    monkeypatch.setattr(bot_main, "rescan_pairs", capturing_rescan)

    asyncio.run(bot_main.run_cycle(cfg, client, db, risk, position_mgr, logger=_NullLogger()))
    assert seen_columns, "rescan was not called"
    assert "ASSETCUSDT" not in seen_columns[0]  # held-but-delisted symbol must not re-enter the screen
    db.close()


# ---------------------------------------------------------------- 4.6 held-symbol data fetch

def test_data_is_fetched_for_a_held_symbol_outside_the_universe(cfg, monkeypatch):
    prices = make_synthetic_prices(n=260)
    universe = ["ASSETAUSDT", "ASSETBUSDT", "BTCUSDT"]  # ASSETCUSDT NOT in the ranked universe

    async def fake_get_universe(client, cfg, logger):
        return universe

    requested = []

    async def fake_fetch_price_matrix(self, symbols, timeframe, limit):
        requested.append(set(symbols))
        return prices[[s for s in symbols if s in prices.columns]]

    async def fake_get_last_price(self, symbol):
        return float(prices[symbol].iloc[-1])

    async def fake_round_passthrough(self, symbol, value):
        return float(value)

    monkeypatch.setattr(bot_main, "get_universe", fake_get_universe)
    monkeypatch.setattr(BinanceFuturesClient, "fetch_price_matrix", fake_fetch_price_matrix)
    monkeypatch.setattr(BinanceFuturesClient, "get_last_price", fake_get_last_price)
    monkeypatch.setattr(BinanceFuturesClient, "round_amount", fake_round_passthrough)
    monkeypatch.setattr(BinanceFuturesClient, "round_price", fake_round_passthrough)

    db, client, order_mgr, position_mgr, risk = make_stack(cfg)
    db.upsert_open_position(OpenPositionRow(
        pair_key=pair_key("ASSETCUSDT", "ASSETAUSDT"), leg1="ASSETCUSDT", leg2="ASSETAUSDT",
        direction=1, hedge=0.5, qty1=1.0, qty2=-0.5, entry_price1=1.0, entry_price2=1.0,
        entry_bar_time=str(prices.index[100]), entry_z=2.0, entry_cost=0.0,
        formed_at_time=str(prices.index[100]),
    ))

    asyncio.run(bot_main.run_cycle(cfg, client, db, risk, position_mgr, logger=_NullLogger()))
    assert requested and "ASSETCUSDT" in requested[0]
    db.close()


# ---------------------------------------------------------------- 4.7 execution fixes

def test_retry_reuses_the_same_client_order_id():
    ids_used = []

    class FakeExchange:
        async def place_market_order(self, symbol, side, qty, dry_run, client_order_id=None):
            ids_used.append(client_order_id)
            if len(ids_used) < 2:
                raise ConnectionError("simulated timeout")
            return {"id": "1", "average": 100.0, "filled": qty}

    class Cfg:
        dry_run = False

    mgr = OrderManager(FakeExchange(), False, logger=_NullLogger())
    result = asyncio.run(mgr._place_with_retry("BTCUSDT", "buy", 1.0))
    assert len(ids_used) == 2
    assert ids_used[0] == ids_used[1]  # same id on the retry, not a fresh one
    assert ids_used[0] is not None
    assert result["average"] == 100.0


def test_open_position_uses_the_real_fill_price_not_the_snapshot(cfg, monkeypatch):
    prices = make_synthetic_prices(n=260)
    universe = ["ASSETAUSDT", "ASSETBUSDT", "ASSETCUSDT", "BTCUSDT"]
    _wire_common_mocks(monkeypatch, prices, universe)

    REAL_FILL = 123456.0

    async def fake_place_market_order(self, symbol, side, qty, dry_run, client_order_id=None):
        return {"id": f"o-{symbol}", "average": REAL_FILL, "filled": qty}

    async def fake_place_protective_stop(self, symbol, side, qty, stop_price, dry_run):
        return {"id": f"stop-{symbol}"}

    monkeypatch.setattr(BinanceFuturesClient, "place_market_order", fake_place_market_order)
    monkeypatch.setattr(BinanceFuturesClient, "place_protective_stop", fake_place_protective_stop)

    db, client, order_mgr, position_mgr, risk = make_stack(cfg)
    asyncio.run(position_mgr.open_position(
        "ASSETAUSDT", "ASSETBUSDT", 1, 0.7, 1.0, 1.0, 999.0, 999.0, 2.0, prices.index[-1],
    ))
    pos = db.get_open_positions()[pair_key("ASSETAUSDT", "ASSETBUSDT")]
    assert pos["entry_price1"] == pytest.approx(REAL_FILL)
    assert pos["entry_price2"] == pytest.approx(REAL_FILL)
    assert pos["stop_order_id1"] == "stop-ASSETAUSDT"
    assert pos["stop_order_id2"] == "stop-ASSETBUSDT"
    db.close()


def test_close_cancels_only_this_positions_own_stop_orders(cfg, monkeypatch):
    prices = make_synthetic_prices(n=260)
    universe = ["ASSETAUSDT", "ASSETBUSDT", "ASSETCUSDT", "BTCUSDT"]
    _wire_common_mocks(monkeypatch, prices, universe)

    async def fake_place_market_order(self, symbol, side, qty, dry_run, client_order_id=None):
        return {"id": f"o-{symbol}", "average": 50.0, "filled": qty}

    cancelled_specific = []
    cancelled_all = []

    async def fake_cancel_order(self, symbol, order_id, dry_run):
        cancelled_specific.append((symbol, order_id))

    async def fake_cancel_all(self, symbol, dry_run):
        cancelled_all.append(symbol)

    monkeypatch.setattr(BinanceFuturesClient, "place_market_order", fake_place_market_order)
    monkeypatch.setattr(BinanceFuturesClient, "cancel_order", fake_cancel_order)
    monkeypatch.setattr(BinanceFuturesClient, "cancel_all_open_orders", fake_cancel_all)

    db, client, order_mgr, position_mgr, risk = make_stack(cfg)
    db.upsert_open_position(OpenPositionRow(
        pair_key=pair_key("ASSETAUSDT", "ASSETBUSDT"), leg1="ASSETAUSDT", leg2="ASSETBUSDT",
        direction=1, hedge=0.7, qty1=1.0, qty2=-0.7, entry_price1=10.0, entry_price2=10.0,
        entry_bar_time=str(prices.index[100]), entry_z=2.0, entry_cost=0.0,
        formed_at_time=str(prices.index[100]), stop_order_id1="stop-A", stop_order_id2="stop-B",
    ))
    pos = db.get_open_positions()[pair_key("ASSETAUSDT", "ASSETBUSDT")]

    asyncio.run(position_mgr.close_position(pos, 11.0, 11.0, 0.1, "z_exit", prices.index[-1]))

    assert ("ASSETAUSDT", "stop-A") in cancelled_specific
    assert ("ASSETBUSDT", "stop-B") in cancelled_specific
    assert cancelled_all == []  # the symbol-wide fallback must NOT fire when ids are known
    db.close()


def test_close_falls_back_to_symbol_wide_cancel_when_no_stop_id_was_recorded(cfg, monkeypatch):
    prices = make_synthetic_prices(n=260)
    universe = ["ASSETAUSDT", "ASSETBUSDT", "ASSETCUSDT", "BTCUSDT"]
    _wire_common_mocks(monkeypatch, prices, universe)

    async def fake_place_market_order(self, symbol, side, qty, dry_run, client_order_id=None):
        return {"id": f"o-{symbol}", "average": 50.0, "filled": qty}

    cancelled_all = []
    monkeypatch.setattr(BinanceFuturesClient, "place_market_order", fake_place_market_order)
    monkeypatch.setattr(BinanceFuturesClient, "cancel_all_open_orders",
                        lambda self, symbol, dry_run: cancelled_all.append(symbol) or asyncio.sleep(0))

    db, client, order_mgr, position_mgr, risk = make_stack(cfg)
    db.upsert_open_position(OpenPositionRow(
        pair_key=pair_key("ASSETAUSDT", "ASSETBUSDT"), leg1="ASSETAUSDT", leg2="ASSETBUSDT",
        direction=1, hedge=0.7, qty1=1.0, qty2=-0.7, entry_price1=10.0, entry_price2=10.0,
        entry_bar_time=str(prices.index[100]), entry_z=2.0, entry_cost=0.0,
        formed_at_time=str(prices.index[100]),  # no stop ids recorded
    ))
    pos = db.get_open_positions()[pair_key("ASSETAUSDT", "ASSETBUSDT")]
    asyncio.run(position_mgr.close_position(pos, 11.0, 11.0, 0.1, "z_exit", prices.index[-1]))
    assert set(cancelled_all) == {"ASSETAUSDT", "ASSETBUSDT"}
    db.close()


def test_same_symbol_cannot_be_committed_to_two_open_pairs(cfg, monkeypatch):
    prices = make_synthetic_prices(n=260)
    universe = ["ASSETAUSDT", "ASSETBUSDT", "ASSETCUSDT", "BTCUSDT"]
    _wire_common_mocks(monkeypatch, prices, universe)

    async def fake_place_market_order(self, symbol, side, qty, dry_run, client_order_id=None):
        return {"id": f"o-{symbol}", "average": 50.0, "filled": qty}

    async def fake_place_protective_stop(self, symbol, side, qty, stop_price, dry_run):
        return {"id": f"stop-{symbol}"}

    monkeypatch.setattr(BinanceFuturesClient, "place_market_order", fake_place_market_order)
    monkeypatch.setattr(BinanceFuturesClient, "place_protective_stop", fake_place_protective_stop)

    db, client, order_mgr, position_mgr, risk = make_stack(cfg)
    db.upsert_open_position(OpenPositionRow(
        pair_key=pair_key("ASSETAUSDT", "ASSETBUSDT"), leg1="ASSETAUSDT", leg2="ASSETBUSDT",
        direction=1, hedge=0.7, qty1=1.0, qty2=-0.7, entry_price1=10.0, entry_price2=10.0,
        entry_bar_time=str(prices.index[100]), entry_z=2.0, entry_cost=0.0,
        formed_at_time=str(prices.index[100]),
    ))

    # ASSETAUSDT is already committed above; a new pair sharing that leg must be refused
    asyncio.run(position_mgr.open_position(
        "ASSETAUSDT", "ASSETCUSDT", 1, 0.5, 1.0, 1.0, 999.0, 999.0, 2.0, prices.index[-1],
    ))
    assert pair_key("ASSETAUSDT", "ASSETCUSDT") not in db.get_open_positions()
    assert len(db.get_open_positions()) == 1  # only the original position
    db.close()


def test_symbol_in_use_helper():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        db = Db(os.path.join(d, "s.sqlite3"))
        pm = PositionManager(BotConfig(), db, order_manager=None, logger=_NullLogger())
        assert not pm.symbol_in_use("ASSETAUSDT")
        db.upsert_open_position(OpenPositionRow(
            pair_key=pair_key("ASSETAUSDT", "ASSETBUSDT"), leg1="ASSETAUSDT", leg2="ASSETBUSDT",
            direction=1, hedge=0.7, qty1=1.0, qty2=-0.7, entry_price1=10.0, entry_price2=10.0,
            entry_bar_time="t", entry_z=2.0, entry_cost=0.0, formed_at_time="t",
        ))
        assert pm.symbol_in_use("ASSETAUSDT") and pm.symbol_in_use("ASSETBUSDT")
        assert not pm.symbol_in_use("ASSETCUSDT")
        db.close()
