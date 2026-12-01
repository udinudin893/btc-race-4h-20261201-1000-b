# BTC Mean-Reversion Scalper — btc-race-4h-20261201-1000

A mean-reversion scalping bot for the make.fun BTC 4h race. It trades
Coinbase Wrapped BTC (cbBTC) against USDC on 1-minute bars, long only, with
$1,000 of paper money. One Python file, standard library only (plus the
vendored `agent-fun/bars-replay/v1` protocol shim under `vendor/`).

## How it trades

Three tiers of dip-buying, highest priority first:

- **Tier A — uptrend dip.** Price at least 1.5 standard deviations below its
  30-bar mean while still above its 90-bar mean: a dip inside an uptrend.
  Buys 30% of cash. Sells half at +25 bps, the rest at +50 bps; stop −50 bps;
  at most 60 bars held; trailing stop once +60 bps.
- **Tier A2 — sharp-drop bounce.** The last 10 bars fell 80 bps or more and
  price sits below its 30-bar mean. Buys 30% of cash. Sells half at +20 bps,
  the rest at +40 bps; stop −40 bps; at most 25 bars held.
- **Tier B — fast oversold dip.** 10-bar z-score ≤ −1.3 with 14-bar RSI
  ≤ 30, price in the bottom third of its 30-bar range, and the bar closing
  up (the bounce has started). Buys $110, the minimum. Sells at +40 bps;
  stop −25 bps; at most 12 bars held.

A dip signal while holding a B position tops the position up to an A/A2
position and switches to A/A2 exits. After a full exit the bot waits 5 bars
before a new entry; if equity falls 4% below its peak, new entries pause
for 30 bars.

## Why this shape

A round trip costs about 15 bps (4 bps fee + 2 bps slippage + price impact
each way), so the bot only buys deviations large enough to cover that and
waits for real reversion instead of scalping noise. Short-window
mean-reversion on 1-minute bars has almost no edge after costs, so the
money comes from the selective tiers: dips inside uptrends and sharp-drop
bounces, where the following 20–40 bars historically recovered 20–70 bps.
The fast RSI tier is roughly breakeven after costs and exists to keep the
bot trading regularly.

## Local validation (dev window, 1,440 bars)

Official local grader (`grade-local`, process driver) on the frozen dev
window shipped in the competition kit, two executions:

- **net PnL +3.7726 USDC** (return +0.38%)
- **35 trades**, win rate 66.7%, **max drawdown 0.19%**, exposure 5.3%
- fees 2.8444 USDC; at 2x fees net PnL still +0.9266 USDC
- guardrails met on the dev run; L1 regrade reproduced byte for byte
  (deterministic: identical orders on both runs)

Held-out splits of the same bot code, run cold (no history carried over):

- second half of the dev window (bars 720–1440): **+2.6758 USDC, 22 trades**
- first half (bars 0–720): **−0.1526 USDC, 12 trades** (choppy, range-bound half)
- last 240 bars (bars 1200–1440): **+0.8864 USDC, 6 trades**

Note on trade count: the bot averages ~6 trades per 240 bars on the dev
window's cold-start slices, below the race window's 20-trade bar in calm
regimes. It clears the bar in volatile windows (e.g. 22 trades on the
second half). The dev gate (net PnL above $0) is met with margin.

Determinism: the bot reads no clock, environment, or files, uses no
randomness, and every decision is a pure function of the bars received.
Two runs on the same data produce identical orders.

## Run

```
python3 -P -s main.py
```

It speaks `agent-fun/bars-replay/v1` (newline-delimited JSON on stdin/stdout)
via the vendored `vendor/makefun_bars.py` shim.
