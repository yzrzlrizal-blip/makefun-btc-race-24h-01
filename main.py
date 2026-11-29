"""Dip-buying swing bot for the 24-hour BTC race (agent-fun/bars-replay/v1).

The bot trades Coinbase Wrapped BTC (CBBTC) against USDC on 1-minute bars,
starting with 1,000 USDC of paper money. It is long only, deterministic
(integer math only, no clock, no network, no randomness), and sends at most
one order per batch.

Idea: BTC spends most of a day ranging, with a few sharp drops and recoveries
that are much larger than the ~15 bps a small round trip costs (4 bps fee,
2 bps slippage and ~2 bps of pool impact each way on a $100 trade). So the
bot buys the core early, then buys $100 lots only on real dips -- a close at
least 30 bps under the highest close of the last 10 bars -- up to $400 of
dip-buy holdings, and sells ~$115 of the oldest lot only once that lot is up
at least 30 bps and the price has bounced 30 bps off the 10-bar low, or 80 bps
outright. Between those levels it simply holds: the spread is the edge, and
churning through it is how a scalper gives the edge back in fees.

Lots are tracked FIFO from the fills each batch reports, so the bot always
knows what its oldest lot paid. The core lot is the first buy; later buys are
overlay lots. A sell takes at most the oldest lot, and only when what it
sells is worth at least $100 at the latest close (the replay's minimum
notional), unless it empties the whole position.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# Share of cash spent on the core buy on the first tradable batch, in bps.
CORE_BPS = 4500
# A dip buy fires when the close is this far (bps) under the 10-bar high.
DIP_BPS = 30
LOOKBACK = 10
# One dip buy spends this much, and dip-buy holdings are capped at this.
BUY_QUOTE = 100_000_000
OVERLAY_CAP_QUOTE = 400_000_000
# One sell is worth about this much at the latest close.
SELL_QUOTE = 115_000_000
# A lot is sold once it is up this much and the price has bounced this much
# off the 10-bar low; or outright once it is up this much.
GAIN_BPS = 30
TAKE_PROFIT_BPS = 80
# The replay rejects a fill that moved further than this from the latest close.
MAX_SLIPPAGE_BPS = 300
# The replay's minimum notional: a buy spends at least $1, a sell is worth
# at least $100 at the latest close unless it empties the position.
MIN_BUY_QUOTE = 1_000_000
MIN_SELL_QUOTE = 100_000_000


# Lots held, FIFO: each is [qty, fill_price, is_core]. A lot's fill price is
# the price the replay reported for its fill, so gains are measured against
# what was actually paid, fees and impact included.
lots = []
# Closes seen so far, latest last; the dip and bounce windows read off these.
closes = []
# Whether the one order still waiting for its fill was the core buy or an
# overlay buy; only one order can be pending at a time.
pending_is_core = False


def _lot_value(state, qty):
    price = state.close(SYMBOL)
    return state.value(SYMBOL, qty, price) if price is not None else 0


def _fold_fills(batch):
    """Fold the fills this batch reports into the lot book."""
    global pending_is_core
    for fill in batch.get("fills", []):
        if fill.get("status") != "filled":
            continue
        qty = int(fill["qty"])
        if fill.get("side") == "buy":
            lots.append([qty, int(fill["price"]), pending_is_core])
        else:
            remaining = qty
            while remaining > 0 and lots:
                take = min(remaining, lots[0][0])
                lots[0][0] -= take
                remaining -= take
                if lots[0][0] == 0:
                    lots.pop(0)


def _core_buy(state):
    amount = state.cash * CORE_BPS // 10_000
    if amount < MIN_SELL_QUOTE:
        return None
    return {"side": "buy", "symbol": SYMBOL,
            "notional_quote_units": amount,
            "max_slippage_bps": MAX_SLIPPAGE_BPS}


def _overlay_buy(state):
    amount = min(BUY_QUOTE, state.cash)
    if amount < MIN_BUY_QUOTE:
        return None
    return {"side": "buy", "symbol": SYMBOL,
            "notional_quote_units": amount,
            "max_slippage_bps": MAX_SLIPPAGE_BPS}


def _ready_to_sell(close, oldest_price):
    """True when the oldest lot has earned its exit: up GAIN_BPS with the
    price bounced GAIN_BPS off the 10-bar low, or up TAKE_PROFIT_BPS outright."""
    gain_bps = (close - oldest_price) * 10_000 // oldest_price
    if gain_bps >= TAKE_PROFIT_BPS:
        return True
    if gain_bps < GAIN_BPS:
        return False
    low = min(closes[-LOOKBACK:])
    return close >= low * (10_000 + GAIN_BPS) // 10_000


def _sell_oldest(state, close):
    """Sell about SELL_QUOTE of the oldest lot, FIFO, if it is up enough."""
    oldest_qty, oldest_price, _is_core = lots[0]
    if not _ready_to_sell(close, oldest_price):
        return None
    lot_value = state.value(SYMBOL, oldest_qty, close)
    sell_value = min(SELL_QUOTE, lot_value)
    qty = sell_value * 10**7 // close
    qty = min(qty, oldest_qty)
    total_qty = sum(lot[0] for lot in lots)
    if state.value(SYMBOL, qty, close) < MIN_SELL_QUOTE and qty < total_qty:
        return None
    return {"side": "sell", "symbol": SYMBOL, "qty": qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS}


def on_batch(state, batch):
    global pending_is_core
    _fold_fills(batch)
    close = state.close(SYMBOL)
    if close is None:
        return []
    closes.append(close)
    if state.warming_up:
        return []
    order = None
    if not lots:
        order = _core_buy(state)
        pending_is_core = True
    else:
        order = _sell_oldest(state, close)
        if order is None:
            overlay_value = sum(
                state.value(SYMBOL, lot[0], close)
                for lot in lots if not lot[2]
            )
            window = closes[-LOOKBACK:]
            high = max(window)
            if (overlay_value < OVERLAY_CAP_QUOTE
                    and close <= high * (10_000 - DIP_BPS) // 10_000):
                order = _overlay_buy(state)
                pending_is_core = False
        else:
            pending_is_core = False
    return [order] if order is not None else []


makefun_bars.run(on_batch)
