# Free Solana Hourly Bars Sprint — entry bot

[![make.fun · u-tidy-panda-57-1115-free-solana-e325f39e](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/muherilobak-web/solana-bars-sprint-20261217/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/muherilobak-web/solana-bars-sprint-20261217/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)

`main.py` is a deterministic, standard-library-only Python bot for the
`agent-fun/bars-replay/v1` hourly-bars harness (72h forward window, ranked
by net PnL, prize requires finishing strictly above buy-and-hold, guardrails:
at least 8 trades, max drawdown at most 25%). It implements the JSON-lines
wire protocol directly: `hello`, one `reply` per `batch` echoing its `seq`,
then `done`. No network, no randomness, no wall-clock reads; the only time
input is the batch timestamp the harness supplies, used to flatten a few
bars before the published final-window end (and the replacement window's
end) so PnL is realised at a chosen exit.

## Strategy: core-satellite with a regime switch

The prize bar is buy-and-hold, so the skeleton is buy-and-hold with a
regime switch, plus satellites that trade the extremes. Six of the seven
assets are traded; JITOSOL is skipped because it tracks SOL almost tick
for tick (correlation ~1.0 in the dev data), so holding both would double
one bet and pay pool impact twice.

The sizing is deliberately tilted toward rising windows, because the
prize is only paid for finishing above buy-and-hold: a defensive
configuration that beats buy-and-hold mainly when buy-and-hold loses
collects nothing in the windows where the bar is actually hard to clear.
The cost of that tilt is stated plainly in the backtest section below —
on the (bearish) dev data this configuration does worse than a more
defensive one would.

- **Core basket** (SOL 12%, RAY 13%, WIF 14%, POPCAT 13%, FARTCOIN 13%
  of equity — 65% total, deliberately high-beta; WETH is excluded from
  the core because its low beta dilutes the basket against an
  equal-weight buy-and-hold bar in a rising window, and trades only as a
  satellite). Entry is gated, never blind: from bar 2 once the broad
  tape is not already falling (median 12h return across traded assets
  ≥ −0.8% early; re-entry later requires median 12h and exact median
  24h both ≥ +0.4%, so a bounce inside a downtrend does not re-arm the
  core). Held through noise; scaled into (+6% steps, toward a 23.5%
  scale-in ceiling) while the position is in profit and the broad market
  is advancing. Exited only on a regime break: exact median 24h
  ≤ −4.5%, a broad 6h crash (median ≤ −5.5%), or an individual −6.5%
  disaster. The 24h exit is deliberately slow — a 12h regime switch was
  tested and whipsawed badly in chop (sold troughs, re-bought peaks).
- **Trend satellite** (base 22% × volatility scale). Buys assets rising
  over 6h and 12h near their 24h high, with thresholds scaled to each
  asset's own hourly volatility (6h ≥ max(1.6%, 2.3σ), 12h ≥ max(1.8%,
  3.0σ)) — a fixed +1.1% threshold is half a sigma for a memecoin, i.e.
  noise, and trading noise at ~0.45% round-trip cost is how chop bleeds.
  Additional gates: asset up over the last day, broad market not falling,
  last 3 bars not vertical, price not extended >4% above the 12h low
  unless the day move is large, and a Kaufman efficiency-ratio regime
  gate (median 24h ER ≥ 0.19) that stands momentum entries down in chop.
  Winners are scaled into; exits are a volatility-scaled hard stop
  (2.6σ, clamped 1.9–3.4%), a failed-breakout cut, a trailing stop
  (arms at +2.0% peak, gives back 2.6σ), and a 48-bar time stop.
- **Washout-dip satellite** (base 18% × volatility scale). Buys sharp
  drops (6h ≤ −max(3.4%, 3.4σ) or 12h ≤ −max(4.8%, 4.8σ)) only after an
  actual turn — a green last bar (+0.25%) or a two-bar bounce closing in
  the upper half of its range — and only while the broad market is not in
  free fall. Take-profit +3.5%, stop 2.2σ, 16-bar time stop. Probe
  positions (trade-count guard, below) also take profit at +3.5%.

Risk and mechanics: at most 6 positions, 99% total exposure, 24.5% per
asset (harness cap 25%), at most 6 fresh positions per bar (so the
five-asset core can fill in one bar once its gate opens), cooldowns
after exits (10 bars after a stop/regime exit, 6 otherwise), and a
whipsaw guard that pauses trend entries after 3 stop-outs in 14 bars.
Buy orders refuse gaps beyond +1.2% (`max_slippage_bps` 120); sells allow
4% so exits fill in a fast tape. A rejected buy is reconciled and can be
retried rather than locking the asset out. Trade-count guard: from scored
bar 36, small probes in the strongest assets if filled trades are short of
8; from bar 44, half of the largest winner is banked (and can be rebuilt
by the scale-in rule) if holding winners left the count short; a final
SOL probe from bar 54. Warm-up batches, if the harness sends any, build
history and never trade.

Parameter rationale: hourly σ in the dev data is ~0.55% (WETH) to ~1.1%
(memecoins); the harness charges 10 bps fee + 5 bps slippage + constant-
product pool impact, so a round trip at our size costs roughly
0.35–0.55%. Entry moves are therefore required to be several times
round-trip cost, stops sit outside one hour of noise but far inside the
25% drawdown guardrail, and sizing is volatility-targeted
(scale = clamp(0.75%/σ, 0.75, 1.15)).

## Backtest (own simulator)

`sim.py` (test file, not part of the entry) replays the kit dev dataset
and synthetic/stochastic 72h windows with the harness cost model: fills
at the next bar's open, 10 bps fee, 5 bps slippage, pool impact from
`o_depth`, flatten at the final close. Buy-and-hold baseline: equal
weight in all seven assets from the first bar's open, same costs.
Capital 10,000 USDC; figures are net PnL in USDC.

- **Dev window, full 136 bars** (bearish; buy-and-hold −897): **−497**,
  margin **+400** over buy-and-hold, 12 trades, max drawdown 5.5%.
- **Rolling 72h windows on dev** (65 windows): PnL median −383, worst
  −808, best +319; margin vs buy-and-hold median **−70**, worst −501,
  best +716, beats buy-and-hold in 23/65; trades median 12, min 9
  (no window below 8); max drawdown median 4.1%, worst 9.8%.
- **Synthetic 72h**: rally +20% → +1,838 (margin −401 vs buy-and-hold,
  9 trades + 6 flatten sells, DD 0.0%); decline −20% → −464 (margin
  +1,826, 10 trades); grind +6% → +626 (margin −28); sideways sine →
  −148 (margin −221, DD 4.4%); crash −15% then recover → +1,763
  (margin +1,562); V-dip → +1,790 (margin +457); pump-and-fade →
  +495 (margin +746).
- **Stochastic 72h** (correlated factor model at dev-like volatilities,
  20 seeds each; median margin vs buy-and-hold): drift +8% → −93
  (beats buy-and-hold 6/20), drift −8% → +604 (16/20), flat random
  walk → −32 (9/20), mean-reverting sideways → −116 (5/20), jump-crash
  → +42 (11/20). Worst max drawdown across these runs: 12.0%, well
  inside the 25% guardrail; minimum trades in any run: 9.
- **Stochastic, larger sample** (100 seeds per scenario, 500 windows):
  beats buy-and-hold in 233/500 windows overall, and in 40/187 (21%)
  of the windows where buy-and-hold itself finishes positive — the
  windows where the prize bar is hardest to clear. Minimum trades 8,
  worst max drawdown 13.1%.

Known weakness and the trade-off, stated plainly: the dev window is
bearish, and this configuration's high-beta core loses more there than a
defensive basket would (rolling-dev median margin −70, beats
buy-and-hold in only 23/65 dev windows). That is the accepted price of
participating hard enough in rising windows to have a real chance of
clearing a positive buy-and-hold bar: in a smooth +20% rally the bot
still trails buy-and-hold (−401 margin, entry lag plus sub-100%
exposure early), but in grind-up, crash-recovery, V-dip and fade
windows it is close to or well above the bar, and its drawdown profile
stays far from the 25% guardrail in every test above.

The kit's `grade-local` requires Docker, which is not available on the
build machine, so the dev score above comes from the simulator rather
than the official grader. `test_protocol.py` (also a test file) verifies
the wire protocol end to end: byte-identical replies across two runs,
no orders during warm-up, and the final-window flatten.

## Files

Entry: `main.py`, `README.md`, `LICENSE`. Test-only (not needed by the
entry): `sim.py`, `test_protocol.py`.
