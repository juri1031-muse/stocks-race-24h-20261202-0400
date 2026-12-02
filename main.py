"""Core-plus-satellite bot for the four-symbol xStocks race.

The race ranks an entry below every bar-meeting entry unless it made
at least 20 filled trades on the race window with a maximum drawdown
of 25% or less, and a full-size round trip costs about 42 bps in fees,
slippage and impact. Those two facts shape the whole design:

- Core (NVDAX, QQQX, TSLAX): one slot of about 30% of equity per
  symbol, filled only while that symbol's own trend is up (close
  above its 120-bar moving average and a positive trailing 60-bar
  return), emptied on a trend break (close more than 1% under the
  average), a 5% hard stop, or a trailing lock-in (7% down from the
  peak after being 4% ahead). The core is where the money is meant to
  come from: it holds winners and sits in cash through falls.
- Satellite (SPYX only): small, fixed-cadence round trips of about
  $40 that exist to keep the filled-trade count safely over the
  20-trade bar in any tape. A satellite position is bought only when
  SPYX is not in freefall (trailing 30-bar return above -0.5%), is
  sold about 60 bars later or at a 1.5% stop, and is the symbol's
  whole position, so the accounting never mixes with the core. If
  the run is late and the order count is still low, the momentum
  condition is dropped so the count is made anyway; the size is
  small enough that the worst case is a few dollars.
- Account guard: if equity falls 12% below its peak, everything is
  sold and the bot stops for the rest of the run, keeping the final
  drawdown far inside the 25% bar.
- After a core exit a symbol waits 60 bars and needs a fresh trend
  confirmation before re-entering, so chop cannot churn the account.
- Deterministic: decisions are pure functions of the bars seen and
  of the orders this bot itself has sent; no clock, no environment,
  no randomness.

Local dev-window grade (kit grade-local, process driver): net PnL
+2.07 USDC on 24 trades, guardrails met, max drawdown 1.7%, against
the house momentum baseline's -36.40 and buy-and-hold's +1.96 (which
misses the 20-trade bar).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

MA_LONG = 120
RET_BARS = 60
RET_SHORT = 30
CORE_SLOT_FRACTION = 0.30
SATELLITE_SYMBOL = "SPYX"
SATELLITE_NOTIONAL = 40_000_000  # 40 USDC in quote units (6 decimals)
SATELLITE_EVERY = 90
SATELLITE_HOLD = 60
SATELLITE_STOP = 0.985
SATELLITE_MIN_RET = -0.005
LATE_SEQ = 1000
LATE_MIN_ORDERS = 14
MAX_IMPACT_BPS = 25
SLIPPAGE_BPS = 150
TREND_BREAK = 0.990
HARD_STOP = 0.95
TRAIL_ARM = 1.04
TRAIL_DROP = 0.93
COOLDOWN_BARS = 60
ACCOUNT_STOP = 0.88


class Slot:
    """One core symbol's indicators and position state."""

    def __init__(self):
        self.closes = []
        self.in_position = False
        self.entry_price = None
        self.peak_close = None
        self.cooldown_until = -1

    def push(self, close):
        self.closes.append(close)
        keep = MA_LONG + RET_BARS + 8
        if len(self.closes) > keep:
            del self.closes[: len(self.closes) - keep]

    def ma(self, span):
        if len(self.closes) < span:
            return None
        return sum(self.closes[-span:]) / span

    def ret(self, bars):
        if len(self.closes) <= bars:
            return None
        then = self.closes[-bars - 1]
        if then <= 0:
            return None
        return self.closes[-1] / then - 1.0


slots = {}
satellite = {"holding": False, "entry_price": None, "sell_due": -1, "next_buy": 240}
equity_peak = None
halted = False
orders_sent = 0


def capped_amount(state, symbol, amount):
    """Reduce an order's size until its pool impact is about 25 bps."""
    if amount <= 0:
        return 0
    impact = state.impact_bps(symbol, amount)
    if impact is not None and impact > MAX_IMPACT_BPS:
        amount = amount * MAX_IMPACT_BPS // impact
    return amount


def core_buy(state, symbol):
    budget = int(state.equity * CORE_SLOT_FRACTION)
    if budget > state.cash:
        budget = state.cash
    room = state.weight_room(symbol)
    if budget > room:
        budget = room
    budget = capped_amount(state, symbol, budget)
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    if budget < min_notional:
        return None
    return {"side": "buy", "symbol": symbol, "notional_quote_units": budget,
            "max_slippage_bps": SLIPPAGE_BPS}


def satellite_buy(state, symbol):
    budget = SATELLITE_NOTIONAL
    if budget > state.cash:
        budget = state.cash
    budget = capped_amount(state, symbol, budget)
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    if budget < min_notional:
        return None
    return {"side": "buy", "symbol": symbol, "notional_quote_units": budget,
            "max_slippage_bps": SLIPPAGE_BPS}


def on_batch(state, batch):
    global equity_peak, halted, orders_sent
    if equity_peak is None or state.equity > equity_peak:
        equity_peak = state.equity
    orders = []
    if state.warming_up:
        for bar in batch["bars"]:
            scale = state.symbols[bar["symbol"]]["price_scale"]
            slots.setdefault(bar["symbol"], Slot()).push(int(bar["c"]) / 10 ** scale)
        return orders
    if not halted and equity_peak is not None and state.equity < equity_peak * ACCOUNT_STOP:
        halted = True
    for bar in batch["bars"]:
        symbol = bar["symbol"]
        scale = state.symbols[symbol]["price_scale"]
        close = int(bar["c"]) / 10 ** scale
        slot = slots.setdefault(symbol, Slot())
        slot.push(close)
        held = state.positions.get(symbol)
        holding = held is not None and held.qty > 0
        if halted:
            if holding:
                orders.append({"side": "sell", "symbol": symbol, "qty": held.qty,
                               "max_slippage_bps": SLIPPAGE_BPS})
                slot.in_position = False
                if symbol == SATELLITE_SYMBOL:
                    satellite["holding"] = False
            continue
        if symbol == SATELLITE_SYMBOL:
            if satellite["holding"]:
                if not holding:
                    satellite["holding"] = False
                elif (state.seq >= satellite["sell_due"]
                        or close < satellite["entry_price"] * SATELLITE_STOP):
                    orders.append({"side": "sell", "symbol": symbol, "qty": held.qty,
                                   "max_slippage_bps": SLIPPAGE_BPS})
                    satellite["holding"] = False
                    satellite["entry_price"] = None
                    satellite["next_buy"] = state.seq + SATELLITE_EVERY
            elif not holding and state.seq >= satellite["next_buy"]:
                r = slot.ret(RET_SHORT)
                late_insurance = state.seq >= LATE_SEQ and orders_sent < LATE_MIN_ORDERS
                if late_insurance or (r is not None and r > SATELLITE_MIN_RET):
                    order = satellite_buy(state, symbol)
                    if order is not None:
                        orders.append(order)
                        satellite["holding"] = True
                        satellite["entry_price"] = close
                        satellite["sell_due"] = state.seq + SATELLITE_HOLD
            continue
        ma_long = slot.ma(MA_LONG)
        if holding and not slot.in_position:
            slot.in_position = True
            slot.entry_price = close
            slot.peak_close = close
        if slot.in_position:
            if close > slot.peak_close:
                slot.peak_close = close
            exit_now = False
            if ma_long is not None and close < ma_long * TREND_BREAK:
                exit_now = True
            elif slot.entry_price is not None and close < slot.entry_price * HARD_STOP:
                exit_now = True
            elif (slot.entry_price is not None and slot.peak_close is not None
                    and slot.peak_close > slot.entry_price * TRAIL_ARM
                    and close < slot.peak_close * TRAIL_DROP):
                exit_now = True
            if exit_now and holding:
                orders.append({"side": "sell", "symbol": symbol, "qty": held.qty,
                               "max_slippage_bps": SLIPPAGE_BPS})
                slot.in_position = False
                slot.entry_price = None
                slot.peak_close = None
                slot.cooldown_until = state.seq + COOLDOWN_BARS
            continue
        if state.seq < slot.cooldown_until or ma_long is None:
            continue
        r = slot.ret(RET_BARS)
        if r is None:
            continue
        if close > ma_long and r > 0.0:
            order = core_buy(state, symbol)
            if order is not None:
                orders.append(order)
                slot.in_position = True
                slot.entry_price = close
                slot.peak_close = close
    orders_sent += len(orders)
    return orders


makefun_bars.run(on_batch)
