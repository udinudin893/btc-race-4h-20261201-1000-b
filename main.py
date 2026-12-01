"""Mean-reversion scalper for the BTC 4h race (btc-race-4h-20261201-1000).

Strategy (all long-only, one position, 1-minute cbBTC bars):
  * Tier A -- uptrend dip: price far below its 30-bar mean (z <= -1.5) while
    still above its 90-bar mean, i.e. a dip inside an uptrend. Size 30% of
    cash. Patient exit: half at +25 bps, rest at +50 bps, stop -50 bps,
    at most 60 bars, trailing stop once +60 bps.
  * Tier A2 -- sharp-drop bounce: the last 10 bars fell 80 bps or more and
    price is below its 30-bar mean. Size 30% of cash. Quicker exit:
    half at +20 bps, rest at +40 bps, stop -40 bps, at most 25 bars.
  * Tier B -- fast oversold dip: 10-bar z-score <= -1.3 with 14-bar RSI
    <= 30, price in the bottom third of its 30-bar range, and the bar
    closing up (the bounce has started). Size $110 (the minimum buy).
    Exit at +40 bps, stop -25 bps, at most 12 bars.
  * Priority A > A2 > B. A dip signal while holding a B position tops the
    position up to an A position and switches to A exits.
  * Risk: 5-bar cooldown after a full exit; if equity falls 4% below its
    peak, new entries pause for 30 bars.

Costs: every round trip pays ~15 bps (4 bps fee + 2 bps slippage + price
impact each way), so entries only fire on deviations large enough to cover
that, and exits wait for real reversion instead of scalping noise.

Determinism: no clock, no environment, no randomness, no files. Every
decision is a pure function of the bars received. Money math is integer
(quote units); indicators are float sums in fixed order.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402  (vendored kit shim, agent-fun/bars-replay/v1)

SYMBOL = "CBBTC"

# --- tunables (bps unless noted) -------------------------------------------
A_Z = -1.5            # Tier A entry: 30-bar z-score at or below this
A_DEV_BPS = 10        # Tier A entry: at least this far below the 30-bar mean
A_SIZE_PCT = 30       # Tier A/A2 buy size, percent of cash
A_TP1_BPS = 25        # Tier A: sell half at this gain
A_TP2_BPS = 50        # Tier A: sell the rest at this gain
A_STOP_BPS = 50       # Tier A: stop-loss
A_HOLD_BARS = 60      # Tier A: maximum bars held
A2_RET10_BPS = -80    # Tier A2 entry: 10-bar return at or below this
A2_Z = -0.5           # Tier A2 entry: 30-bar z-score at or below this
A2_TP1_BPS = 20
A2_TP2_BPS = 40
A2_STOP_BPS = 40
A2_HOLD_BARS = 25
B_Z10 = -1.3          # Tier B entry: 10-bar z-score at or below this
B_RSI = 30            # Tier B entry: 14-bar RSI at or below this
B_RANGE = 0.35        # Tier B entry: within the bottom part of the 30-bar range
B_SIZE_UNITS = 110_000_000  # Tier B buy size: $110 in quote units
B_TP_BPS = 40
B_STOP_BPS = 25
B_HOLD_BARS = 12
TRAIL_ARM_BPS = 60    # trailing stop arms at this peak gain
TRAIL_GIVE_BPS = 25   # ... and sells once the gain gives back this much
COOLDOWN_BARS = 5     # bars to wait after a full exit before a new entry
HALT_DD_BPS = 400     # pause new entries after this peak-to-trough drawdown
HALT_BARS = 30
HALT_CLEAR_BPS = 200  # re-arm entries once the drawdown is back under this
MAX_SLIPPAGE_BPS = 200


class Bot:
    def __init__(self):
        self.closes = []      # closes in USD (float), oldest first
        self.opens = []       # opens in USD (float)
        self.tier = None      # 'A', 'A2' or 'B' while a position is open
        self.sold_half = False
        self.entry_seq = -1   # fill bar of the latest buy
        self.peak_gain_bps = 0
        self.peak_equity = None
        self.halt_until = -1
        self.halting = False
        self.cooldown_until = -1
        self.min_notional = 0

    # -- indicators ---------------------------------------------------------
    def _zscore(self, window):
        """(z, mean) of the latest close against the last `window` closes."""
        win = self.closes[-window:]
        n = len(win)
        mean = sum(win) / n
        var = sum((x - mean) * (x - mean) for x in win) / n
        std = var ** 0.5
        if std <= 1.0:  # less than $1 of dispersion: no signal
            return 0.0, mean
        return (self.closes[-1] - mean) / std, mean

    def _rsi14(self):
        """RSI over the last 14 one-bar moves (simple average of gains/losses)."""
        gains = 0.0
        losses = 0.0
        hist = self.closes
        start = len(hist) - 14
        if start < 1:
            start = 1
        for i in range(start, len(hist)):
            d = hist[i] - hist[i - 1]
            if d > 0:
                gains += d
            else:
                losses -= d
        if gains + losses <= 0:
            return 50.0
        return 100.0 * gains / (gains + losses)

    def _range_pos30(self):
        win = self.closes[-30:]
        lo = min(win)
        hi = max(win)
        if hi <= lo:
            return 0.5
        return (self.closes[-1] - lo) / (hi - lo)

    # -- order helpers ------------------------------------------------------
    def _buy(self, state, amount_units):
        """A buy order for `amount_units` of quote, or None if not allowed."""
        if amount_units < self.min_notional:
            return None
        if amount_units > state.cash:
            return None
        return {"side": "buy", "symbol": SYMBOL,
                "notional_quote_units": int(amount_units),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _sell(self, state, qty):
        if qty <= 0:
            return None
        return {"side": "sell", "symbol": SYMBOL, "qty": int(qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _half_sell_ok(self, state, qty, close):
        """True when selling half leaves two >= $100 legs at the latest close."""
        half = qty // 2
        if half <= 0 or qty - half <= 0:
            return False
        return (state.value(SYMBOL, half, close) >= self.min_notional
                and state.value(SYMBOL, qty - half, close) >= self.min_notional)

    # -- main decision ------------------------------------------------------
    def on_batch(self, state, batch):
        if state.warming_up:
            return []
        bar = state.latest.get(SYMBOL)
        if bar is None:
            return []
        close = int(bar["c"])
        open_ = int(bar["o"])
        price_scale = state.symbols[SYMBOL]["price_scale"]
        self.closes.append(close / (10 ** price_scale))
        self.opens.append(open_ / (10 ** price_scale))
        if self.min_notional == 0:
            self.min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        if self.peak_equity is None:
            self.peak_equity = state.equity
        if state.equity > self.peak_equity:
            self.peak_equity = state.equity
        dd_bps = ((self.peak_equity - state.equity) * 10000 // self.peak_equity
                  if self.peak_equity else 0)

        hist = self.closes
        n = len(hist)
        if n < 11:
            return []
        z30, ma30 = self._zscore(30) if n >= 30 else (0.0, hist[-1])
        z10, _ma10 = self._zscore(10)
        ma90 = sum(hist[-90:]) / 90 if n >= 90 else None
        ret10_bps = (hist[-1] / hist[-11] - 1.0) * 10000.0
        rsi = self._rsi14()
        range_pos = self._range_pos30()
        bounce = hist[-1] > self.opens[-1]
        uptrend = ma90 is not None and hist[-1] > ma90
        dev_bps = (ma30 - hist[-1]) / hist[-1] * 10000.0 if ma30 else 0.0

        a_sig = z30 <= A_Z and uptrend and dev_bps >= A_DEV_BPS
        a2_sig = ret10_bps <= A2_RET10_BPS and z30 <= A2_Z
        b_sig = (z10 <= B_Z10 and rsi <= B_RSI and range_pos <= B_RANGE
                 and bounce)

        holding = state.positions.get(SYMBOL)
        qty = holding.qty if holding else 0

        if qty == 0:
            # flat: maybe enter
            if self.tier is not None:
                self.tier = None
                self.sold_half = False
                self.peak_gain_bps = 0
            if state.seq < self.halt_until or state.seq < self.cooldown_until:
                return []
            if dd_bps > HALT_DD_BPS and not self.halting:
                self.halting = True
                self.halt_until = state.seq + HALT_BARS
                return []
            if dd_bps < HALT_CLEAR_BPS:
                self.halting = False
            if a_sig:
                order = self._buy(state, state.cash * A_SIZE_PCT // 100)
                if order is not None:
                    self._note_buy(state, "A")
                    return [order]
            elif a2_sig:
                order = self._buy(state, state.cash * A_SIZE_PCT // 100)
                if order is not None:
                    self._note_buy(state, "A2")
                    return [order]
            elif b_sig:
                order = self._buy(state, B_SIZE_UNITS)
                if order is not None:
                    self._note_buy(state, "B")
                    return [order]
            return []

        # holding a position: maybe top up to A/A2, else manage the exit
        if self.tier in ("B",) and (a_sig or a2_sig):
            order = self._buy(state, state.cash * A_SIZE_PCT // 100)
            if order is not None:
                self._note_buy(state, "A" if a_sig else "A2")
                self.sold_half = False
                return [order]

        entry_px = (holding.cost * 10 ** (state.symbols[SYMBOL]["qty_scale"]
                                          + price_scale
                                          - state.hello["capital"]["quote_scale"])
                    // qty) if qty else 0
        close_usd = hist[-1]
        entry_usd = entry_px / (10 ** price_scale) if entry_px else close_usd
        gain_bps = int((close_usd / entry_usd - 1.0) * 10000) if entry_usd else 0
        if gain_bps > self.peak_gain_bps:
            self.peak_gain_bps = gain_bps
        held = state.seq + 1 - self.entry_seq

        if self.tier == "A":
            tp1, tp2, stop, hold = A_TP1_BPS, A_TP2_BPS, A_STOP_BPS, A_HOLD_BARS
        elif self.tier == "A2":
            tp1, tp2, stop, hold = A2_TP1_BPS, A2_TP2_BPS, A2_STOP_BPS, A2_HOLD_BARS
        else:  # "B" (or an untracked position: treat as B)
            tp1, tp2, stop, hold = B_TP_BPS, B_TP_BPS, B_STOP_BPS, B_HOLD_BARS

        if (not self.sold_half and gain_bps >= tp1
                and self._half_sell_ok(state, qty, close)):
            self.sold_half = True
            return [self._sell(state, qty // 2)]
        do_sell = False
        if gain_bps >= tp2:
            do_sell = True
        elif gain_bps <= -stop:
            do_sell = True
        elif held >= hold:
            do_sell = True
        elif (self.peak_gain_bps >= TRAIL_ARM_BPS
                and gain_bps <= self.peak_gain_bps - TRAIL_GIVE_BPS):
            do_sell = True
        if do_sell:
            self.cooldown_until = state.seq + COOLDOWN_BARS
            self.tier = None
            self.sold_half = False
            self.peak_gain_bps = 0
            return [self._sell(state, qty)]
        return []

    def _note_buy(self, state, tier):
        self.tier = tier
        self.entry_seq = state.seq + 1  # fills at the next bar's open
        self.peak_gain_bps = 0
        self.sold_half = False


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
