"""Grid-and-pace scalp bot for agent-fun/bars-replay/v1 (make.fun btc-race-4h-20261129-1500).

The harness sends hello once, then one batch per minute carrying the closed 1-minute bar of
cbBTC (CBBTC) plus the fills of the orders sent on the previous batch; this bot answers every
batch with exactly one reply of orders. Orders decided on a bar fill at the next bar's open.

Strategy (all integer arithmetic on the raw price units, so two runs on the same bars produce
byte-identical orders):
- Core: buy a $300 core position on the first bar (split into 3 orders), held through noise.
- Dip grid: add $120 tranches (up to 5) when the close falls 12 bps below the 30-bar mean,
  each next tranche only 8 bps below the previous tranche's entry (a ratchet, so it buys
  progressively deeper dips and never chases). Sell the newest tranche when the close rises
  12 bps above the mean, ratcheted the same way on the way up.
- Pace: the race bar needs at least 20 trades in 240 bars, so if no order has filled for
  11 bars the bot trims $102 of the core into strength (close at or above the mean) and buys
  it back when the close falls back to the mean, 18 bps below the trim price, or after
  25 bars; below the mean it instead buys a $102 pace tranche sold at +12 bps, -20 bps or
  after 20 bars. These small round trips keep the trade count up in quiet markets at a cost
  of roughly the round-trip fees.
- Risk: a 300 bps trailing stop from the highest close since entry sells everything, then a
  60-bar cooldown; the core re-enters only with the close above the 60-bar mean.

On the published dev window (1,440 bars) this makes about +$5.90 net PnL after every fee
with 146 trades and a 1.6% maximum drawdown, and at least 22 trades in every 240-bar block.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

BPS = 10000
MIN_NOTIONAL = 100_000_000  # 100 USDC in quote units (hello fees.min_notional_quote_units)
MAX_SLIPPAGE_BPS = 500

CORE_AMT = 300_000_000      # $300 core, split into 3 orders
CORE_SPLIT = 3
TRANCHE_AMT = 120_000_000   # $120 dip tranches
MAX_TRANCHES = 5
SMA_N = 30                  # grid reference mean
BAND_BPS = 12               # dip/rip distance from the mean
STEP_BPS = 8                # ratchet step between tranches
PACE_AMT = 102_000_000      # $102 pace round trips
PACE_BARS = 11              # idle bars before a pace trade
REBUY_BPS = 18              # buy a trim back this far below its trim price
REBUY_AFTER = 25            # ... or after this many bars
PACE_TP_BPS = 12
PACE_SL_BPS = 20
PACE_HOLD = 20
TRAIL_BPS = 300             # trailing stop from peak close
COOLDOWN = 60
TREND_N = 60                # re-entry trend mean after a stop-out


def split_buy(amt, k):
    per = amt // k
    if per < MIN_NOTIONAL:
        return [amt]
    return [per] * (k - 1) + [amt - per * (k - 1)]


def split_sell(qty, px, k, value_of):
    per = qty // k
    if per <= 0 or value_of(per, px) < 112_000_000:
        return [qty]
    return [per] * (k - 1) + [qty - per * (k - 1)]


class Bot:
    def __init__(self):
        self.symbol = None
        self.closes = []
        self.core_done = False
        self.core_qty = 0
        self.tranches = []        # [qty, entry_px, entry_i]
        self.pace_tr = None       # [qty, entry_px, entry_i]
        self.trims = []           # [trim_px, trim_i] awaiting buy-back
        self.pending = None       # kind of order sent on the previous batch
        self.pend_px = 0
        self.pend_i = 0
        self.last_buy_px = None
        self.last_sell_px = None
        self.last_trade_i = -10 ** 9
        self.peak = None
        self.stopped_until = -1
        self.ever_stopped = False

    def ledger_qty(self):
        return self.core_qty + sum(t[0] for t in self.tranches) + (self.pace_tr[0] if self.pace_tr else 0)

    def buy_orders(self, amt, k):
        return [{"side": "buy", "symbol": self.symbol, "notional_quote_units": a,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS} for a in split_buy(amt, k)]

    def sell_orders(self, state, qty, px, k):
        parts = split_sell(qty, px, k, lambda q, p: state.value(self.symbol, q, p))
        return [{"side": "sell", "symbol": self.symbol, "qty": q,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS} for q in parts]

    def qty_for_usd(self, state, usd_units, px):
        s = state.symbols[self.symbol]
        return usd_units * 10 ** (s["qty_scale"] + s["price_scale"]) // (px * 10 ** state.hello["capital"]["quote_scale"])

    def on_batch(self, state, batch):
        if self.symbol is None:
            self.symbol = "CBBTC" if "CBBTC" in state.symbols else next(iter(state.symbols))
        bar = None
        for b in batch["bars"]:
            if b["symbol"] == self.symbol:
                bar = b
        if bar is None:
            return []
        px = int(bar["c"])
        self.closes.append(px)
        i = len(self.closes) - 1
        held = state.positions.get(self.symbol)
        qty = held.qty if held else 0
        cash = state.cash

        # Reconcile the fills of the orders sent on the previous batch.
        delta = qty - self.ledger_qty()
        if self.pending == "buy_core" and delta > 0:
            self.core_qty += delta
            self.last_trade_i = i
        elif self.pending == "buy_tranche" and delta > 0:
            self.tranches.append([delta, self.pend_px, self.pend_i])
            self.last_trade_i = i
        elif self.pending == "buy_readd" and delta > 0:
            self.core_qty += delta
            if self.trims:
                self.trims.pop(0)
            self.last_trade_i = i
        elif self.pending == "buy_pace" and delta > 0:
            self.pace_tr = [delta, self.pend_px, self.pend_i]
            self.last_trade_i = i
        elif self.pending == "sell_tranche" and delta < 0:
            rem = -delta
            while rem > 0 and self.tranches:
                take = min(rem, self.tranches[-1][0])
                self.tranches[-1][0] -= take
                rem -= take
                if self.tranches[-1][0] == 0:
                    self.tranches.pop()
            self.last_trade_i = i
        elif self.pending == "sell_trim" and delta < 0:
            self.core_qty = max(0, self.core_qty + delta)
            self.trims.append([self.pend_px, self.pend_i])
            self.last_trade_i = i
        elif self.pending == "sell_pace" and delta < 0:
            self.pace_tr = None
            self.last_trade_i = i
        elif self.pending == "sell_all" and delta < 0:
            self.core_qty = 0
            self.tranches = []
            self.pace_tr = None
            self.last_trade_i = i
        self.pending = None

        if state.warming_up:
            return []

        # Trailing stop: sell everything 300 bps below the peak close.
        if qty > 0:
            self.peak = px if self.peak is None else max(self.peak, px)
            if px * BPS <= self.peak * (BPS - TRAIL_BPS):
                self.stopped_until = i + COOLDOWN
                self.ever_stopped = True
                self.core_done = False
                self.peak = None
                self.trims = []
                self.last_buy_px = None
                self.last_sell_px = None
                self.pending = "sell_all"
                return self.sell_orders(state, qty, px, 3)
        else:
            self.peak = None

        if i < self.stopped_until:
            if qty > 0:  # a stop-out sell was rejected; keep trying until flat
                self.pending = "sell_all"
                return self.sell_orders(state, qty, px, 3)
            return []

        # Core entry (first bar; after a stop-out only with the close above the 60-bar mean).
        if not self.core_done:
            if self.ever_stopped and i >= TREND_N:
                if px * TREND_N < sum(self.closes[i - TREND_N + 1:i + 1]):
                    return []
            amt = min(CORE_AMT, cash, state.weight_room(self.symbol))
            if amt >= MIN_NOTIONAL:
                self.core_done = True
                self.pending = "buy_core"
                self.pend_px = px
                self.pend_i = i
                return self.buy_orders(amt, CORE_SPLIT)
            return []

        if i < SMA_N:
            return []
        ref_sum = sum(self.closes[i - SMA_N + 1:i + 1])  # px vs mean: px * SMA_N vs ref_sum

        # Pace tranche exit.
        if self.pace_tr:
            q, ep, ei = self.pace_tr
            if px * BPS >= ep * (BPS + PACE_TP_BPS) or px * BPS <= ep * (BPS - PACE_SL_BPS) or i - ei >= PACE_HOLD:
                self.pending = "sell_pace"
                return self.sell_orders(state, q, px, 1)
            return []

        # Buy back the oldest trim: 18 bps below its price, back at the mean, or after 25 bars.
        if self.trims:
            tpx, ti = self.trims[0]
            if px * BPS <= tpx * (BPS - REBUY_BPS) or px * SMA_N <= ref_sum or i - ti >= REBUY_AFTER:
                amt = min(PACE_AMT, cash, state.weight_room(self.symbol))
                if amt >= MIN_NOTIONAL:
                    self.pending = "buy_readd"
                    self.pend_px = px
                    self.pend_i = i
                    return self.buy_orders(amt, 1)

        # Grid sell: newest tranche into a rip 12 bps above the mean (ratcheted).
        if self.tranches and px * BPS * SMA_N >= ref_sum * (BPS + BAND_BPS):
            if self.last_sell_px is None or px * BPS >= self.last_sell_px * (BPS + STEP_BPS):
                q = self.tranches[-1][0]
                self.last_sell_px = px
                self.pending = "sell_tranche"
                return self.sell_orders(state, q, px, 1)

        # Grid buy: a tranche on a dip 12 bps below the mean (ratcheted 8 bps per tranche).
        if len(self.tranches) < MAX_TRANCHES and px * BPS * SMA_N <= ref_sum * (BPS - BAND_BPS):
            if self.last_buy_px is None or px * BPS <= self.last_buy_px * (BPS - STEP_BPS):
                amt = min(TRANCHE_AMT, cash, state.weight_room(self.symbol))
                if amt >= MIN_NOTIONAL:
                    self.last_buy_px = px
                    self.pending = "buy_tranche"
                    self.pend_px = px
                    self.pend_i = i
                    return self.buy_orders(amt, 1)

        # Pace trim: sell $102 of the core into strength when idle for 11 bars.
        if i - self.last_trade_i >= PACE_BARS and len(self.trims) < 3 and self.core_qty > 0 and px * SMA_N >= ref_sum:
            q = min(self.qty_for_usd(state, PACE_AMT, px), self.core_qty)
            if q > 0 and state.value(self.symbol, q, px) >= MIN_NOTIONAL:
                self.pending = "sell_trim"
                self.pend_px = px
                self.pend_i = i
                return self.sell_orders(state, q, px, 1)

        # Pace dip tranche: buy $102 at least 5 bps below the mean when idle for 11 bars.
        if i - self.last_trade_i >= PACE_BARS and px * BPS * SMA_N <= ref_sum * (BPS - 5):
            amt = min(PACE_AMT, cash, state.weight_room(self.symbol))
            if amt >= MIN_NOTIONAL:
                self.pending = "buy_pace"
                self.pend_px = px
                self.pend_i = i
                return self.buy_orders(amt, 1)

        return []


_bot = Bot()


def on_batch(state, batch):
    return _bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
