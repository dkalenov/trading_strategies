"""The producer (ob.py) sends positional tuples; the consumer (main.new_density) unpacks them
by position. These tests parse the consumer signature and check the tuple line by line."""
import ast
import os
import queue
import sys
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.modules.setdefault("binance", types.ModuleType("binance"))

import ob  # noqa: E402


def consumer_params():
    tree = ast.parse(open(os.path.join(ROOT, "main.py"), encoding="utf-8").read())
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "new_density":
            return [a.arg for a in node.args.args]
    raise AssertionError("new_density not found")


def emit(**kw):
    q = queue.Queue()
    ob.main_queue = q
    metrics = {"best_bid": 100.0, "best_ask": 100.1, "imbalance": 0.3,
               "microprice_edge_pct": 0.01, "spread_pct": 0.1}
    opportunity = {"opportunity_score": 7.5, "distance_pct": 0.4, "absorption_ratio": 0.9,
                   "refill_count": 3, "lifetime_sec": 42.0}
    args = dict(symbol="ABCUSDT", price=99.9, volume=500.0, ask_vol=250.0, num=2, event_time=1,
                metrics=metrics, lifetime_sec=42.0, refill_count=3, refill_ratio=0.5,
                absorption_ratio=0.9, buy_vol_5s=30.0, sell_vol_5s=10.0, opportunity=opportunity)
    args.update(kw)
    ob._emit_density(**args)
    return q.get_nowait()


def test_tuple_length_matches_consumer_signature():
    assert len(emit()) == len(consumer_params())


def test_named_fields_line_up_with_the_consumer():
    row = dict(zip(consumer_params(), emit()))
    assert row["symbol"] == "ABCUSDT" and row["bid_volume"] == 500.0 and row["ask_volume"] == 250.0
    assert row["lifetime_sec"] == 42.0 and row["refill_count"] == 3 and row["absorption_ratio"] == 0.9
    assert row["distance_pct"] == 0.4
    assert row["wall_to_ask_ratio"] == pytest.approx(2.0)
    assert row["delta_ratio"] == pytest.approx(3.0)      # buy flow / sell flow, not a lifetime
    assert row["delta_ratio"] != row["lifetime_sec"]
    assert row["density_ratio"] != row["absorption_ratio"]


def test_delta_ratio_edge_cases():
    assert dict(zip(consumer_params(), emit(buy_vol_5s=5.0, sell_vol_5s=0.0)))["delta_ratio"] == 999.0
    assert dict(zip(consumer_params(), emit(buy_vol_5s=0.0, sell_vol_5s=0.0)))["delta_ratio"] == 1.0


def test_cancel_message_without_price_does_not_crash():
    row = dict(zip(consumer_params(), emit(price=None, volume=None, ask_vol=None)))
    assert row["wall_to_ask_ratio"] == 0.0
