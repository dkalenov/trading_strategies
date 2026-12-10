# Density Bot

I first stumbled into HFT while reading Michael Lewis's "Flash Boys." The book describes how firms build server rooms right next to stock exchanges and lay dedicated fiber optic cables just to gain a few microseconds. It got me thinking if the edge is purely about speed and infrastructure, what happens when you try the same strategy on regular hardware?

I built this bot to find out. It monitors orderbooks on Binance Futures, detects large bid-wall densities that might act as support, and places limit buys near them. The take-profit is around 1% of price, the stop-loss is tighter, and both were also tested in tick-based variants. The core idea: big buy walls hold price up, so buying near them should work. In practice, it doesn't.

## How It Works

1. Streams L2 orderbook data via WebSocket for 200+ pairs
2. Scores price levels by volume density
3. Places limit buy orders near detected walls
4. Manages exits with a reduce-only take-profit limit order and a separate stop-market order (two independent orders, not an exchange OCO), plus discretionary exits when the density disappears

## Results

The bot ran in dry-run mode across multiple strategy versions over several weeks. **It is unprofitable.** Win rate stayed around 35-40%, and the best-performing version was not statistically significant. Different versions used different parameters, deposit sizes, and filters, so no single number captures the full picture - the consistent finding was that the strategy does not produce a reliable edge.

## Local Setup

```bash
git clone https://github.com/username/density-bot.git
cd density-bot
python -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate
pip install -r requirements.txt

cp config.ini.example config.ini
# Edit config.ini with your Binance API keys, Telegram token, PostgreSQL credentials

# Create database
psql -U postgres -c "CREATE DATABASE density;"

python main.py
```

`TESTNET` and `DRY_RUN` are different modes. `TESTNET=true` in `config.ini` sends real orders to the Binance testnet; dry-run sends nothing and simulates fills. Dry-run fills are an approximation: a limit buy counts as filled when the last known price (best bid) is strictly below the order price. Queue position, partial fills and stop slippage are not modeled, so dry-run results are not an estimate of live execution.

## Why It Loses vs Real HFT

Latency is a plausible reason for the losses, but these runs do not prove it: dry-run cannot show what would have happened with faster execution, and the same runs used changing parameters and filters. Measured latency of this bot from one machine:

**Measured latency (from this machine):**
- REST API round-trip to Binance: **~95ms** avg (P50: 93ms, P95: 142ms)
- WebSocket message parse: **~0.024ms** (essentially free)
- Python event loop overhead: **~0.5-2ms** (GIL, GC, context switches)
- **Signal-to-order request: ~100ms** (this is the time to send the order, not the full time to detect and confirm a density: entries additionally wait for a confirmation period of several seconds before an order is sent)

A co-located HFT server achieves network round-trips under **50 microseconds** - that's a 2000x gap. The order of operations:

1. WebSocket message arrives (same for everyone)
2. Python parses JSON + runs scoring logic (~1-5ms)
3. Constructs HTTP request + sends to Binance REST API (~95ms)
4. Binance processes the order

By step 3, an HFT firm has already completed steps 1-4 and exited its position.

**What actually happened** - 98.4% of the densities this bot detected existed for less than 5 seconds. HFT firms place large orders to bait slower participants, then cancel them before anyone fills. This bot was the bait. The absorption ratio was 0 in the runs this describes, which suggests the walls were not being traded against. The order-flow fields passed from the order book process to the trading process were shifted in earlier versions (fixed, see `tests/test_ipc_schema.py`), so statistics recorded before that fix should be treated with care.

**Latency hierarchy:**

| Layer | Latency | Technology |
|-------|---------|------------|
| Co-located FPGA | <1μs | Xilinx Alveo, custom NICs, kernel bypass |
| Co-located C++ | 10-100μs | OpenOnload, lock-free queues |
| VPS C++ | 0.5-2ms | Standard network stack |
| **This bot (measured)** | **~100ms** | **Python asyncio, aiohttp, public internet** |
| Browser trader | 300-1000ms | REST API, browser overhead |

## What Would Actually Be Needed

**Without rewriting in C++:**
- Keep HTTP connections alive with connection pooling - avoids TCP handshake overhead on each order
- Pre-compute order parameters before density is confirmed
- Reduce ENTRY_CONFIRMATION_DELAY from 5s to 1-2s (densities disappear in <5s)
- Note: this bot places orders over REST. Binance USDⓈ-M Futures now also offers a WebSocket API with order placement (`order.place`), so lower-latency order entry is possible; check the current Binance documentation for details. Also note that Binance moved conditional orders (STOP_MARKET, TAKE_PROFIT_MARKET and similar) to a separate Algo Service in December 2025; the stop-loss orders in this code use the old order type and must be checked against the current API before any live use.

**With infrastructure changes:**
- Co-locate next to Binance matching engine (Tokyo). Monthly cost: $5k-50k/rack
- Rewrite core loop in C++ with lock-free queues (moodycamel::ConcurrentQueue)
- Or go FPGA: Xilinx Alveo U55C does orderbook reconstruction in <500ns

**Spoofing defense** - Real-time absorption tracking: compare density volume against actual fill rate on the trade tape. If a $50k wall appears but 0 contracts trade at that level in 100ms, it's fake. Requires reading the aggTrade stream alongside the orderbook.

**Time-stop** - Some trades lasted minutes instead of seconds, and the longer a trade was held, the worse it performed. Short-duration trades (<60s) were profitable, while long-duration trades (>3min) generated all the losses. The 5-10 minute bucket was the worst. A hard time-stop at 60-120 seconds would have significantly improved results. This is the lowest-hanging fruit.

**Time-of-day pattern** - There was a pattern of higher win rates during late Asia session and Europe-US overlap. The Asia-Europe transition was consistently unprofitable - high spread, low liquidity, maximum manipulation on altcoins. However, the sample size per session was too small to draw confident conclusions. This could be explored further with more data.

## Project Structure

| File | Description |
|------|-------------|
| `main.py` | Trading logic, position management, filters |
| `ob.py` | Orderbook processing, WebSocket connections |
| `db.py` | PostgreSQL ORM (SQLAlchemy) |
| `tg.py` | Telegram notifications |
| `utils.py` | Utilities |
| `config.ini.example` | Config template |

## Tech Stack

Python 3.10+, SQLAlchemy + asyncpg, aiogram 3.x, aiohttp, ujson, websocket-client

## License

MIT
