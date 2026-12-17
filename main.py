#!/usr/bin/env python3
"""Hourly Solana bars bot for agent-fun/bars-replay/v1 (72h net-PnL sprint).

Strategy in one paragraph: core-satellite over six traded assets (JITOSOL
is skipped -- it tracks SOL almost tick for tick, so holding both would
double one bet and pay impact twice).  The prize bar is buy-and-hold, so
the skeleton is buy-and-hold with a regime switch: a high-beta core
basket (SOL, RAY, WIF, POPCAT, FARTCOIN, 65% of the equity) is entered
once the tape is not already falling, held through noise, scaled into
during a confirmed broad advance, and exited only on a 24h regime break,
a broad 6h crash, or an individual disaster.  Around it, two satellites
trade the extremes: trend entries buy assets rising hard over 6h/12h
near their highs (thresholds
scaled to each asset's own volatility, gated by a Kaufman efficiency
ratio so chop does not whipsaw them), and a washout sleeve buys sharp
6-12h drops only after the last bar actually turns up.  Satellite
positions carry volatility-scaled hard stops, trailing stops, take-profits
(dip sleeve) and time stops; sizing is volatility-targeted and capped per
asset and in total; a late-window refresh/probe rule guarantees the
minimum trade count without churning early.

Determinism: no clock reads for decisions except the batch timestamp the
harness itself supplies (used only for the published final-window flatten),
no randomness, fixed symbol iteration order, integer order amounts.  The
wire protocol is implemented here directly from protocol.schema.json:
hello, then one reply per batch echoing its seq, then done.
"""

import json
import math
import sys

# --------------------------------------------------------------------------
# Tunable parameters.  Each value is chosen from the market's hourly scale
# (hourly sd roughly 0.55% for WETH/SOL, 0.95-1.1% for the memecoins) and
# the harness cost model (10 bps fee + 5 bps slippage + pool impact, so a
# round trip at our size costs roughly 0.35-0.55%), not from fitting the
# dev window: entry moves must be several times round-trip cost, stops must
# sit outside one hour of noise but well inside the 25% drawdown guardrail.
# --------------------------------------------------------------------------

# Traded assets in fixed priority order (deepest / lowest-beta first).
# JITOSOL excluded: correlation with SOL is ~1.0 in the dev data.
TRADED = ["SOL", "WETH", "RAY", "WIF", "POPCAT", "FARTCOIN"]
# Core basket: persistent exposure held through noise, exited only on a
# broad regime break.  The prize bar is buy-and-hold, so the skeleton of
# the strategy is buy-and-hold with a regime switch; trend and dip
# satellites trade around it.  The core is deliberately high-beta (65%
# total, WETH excluded -- its low beta dilutes the basket against an
# equal-weight buy-and-hold bar in rising windows), but entry is still
# gated on the tape not already falling, never blind.
CORE_TARGETS = {"SOL": 0.12, "RAY": 0.13, "WIF": 0.14,
                "POPCAT": 0.13, "FARTCOIN": 0.13}
CORE_REGIME_EXIT_MED24 = -0.045
CORE_DISASTER_STOP = -0.065
DEFAULT_SD = {"SOL": 0.0064, "WETH": 0.0055, "RAY": 0.0098,
              "WIF": 0.0094, "POPCAT": 0.0100, "FARTCOIN": 0.0109}

MAX_POSITIONS = 6
MAX_EXPOSURE = 0.99          # fraction of equity across all positions
MAX_POSITION = 0.245         # per-asset cap (harness cap is 0.25)
MIN_ORDER_FRAC = 0.04        # never send dust orders

# Trend sleeve
TREND_RET6 = 0.016           # +1.6% over 6h
TREND_RET12 = 0.018          # +1.8% over 12h (or since start, early on)
TREND_NEAR_HIGH = 0.018      # within 1.8% of the trailing 24h high
TREND_BASE_SIZE = 0.22

# Washout-dip sleeve
DIP_DROP6 = -0.034           # -3.4% over 6h, or ...
DIP_DROP12 = -0.048          # ... -4.8% over 12h
DIP_BASE_SIZE = 0.18
DIP_TAKE_PROFIT = 0.035      # bank +3.5%; dips that stall are cut by time

# Probe sleeve (early participation / quiet market / trade-count guard)
PROBE_TAKE_PROFIT = 0.035

# Exits, in units of the asset's hourly sd where noted
STOP_SD_MULT = 2.6
STOP_MIN, STOP_MAX = 0.019, 0.034
DIP_STOP_SD_MULT = 2.2
TRAIL_ARM = 0.020            # trailing stop arms after +2.0% peak
TRAIL_SD_MULT = 2.6
TRAIL_MIN, TRAIL_MAX = 0.015, 0.028
CRASH_MED6 = -0.025          # broad-market 6h median that cuts everything
TREND_MAX_HOLD = 48          # bars
DIP_MAX_HOLD = 16
PROBE_MAX_HOLD = 16
COOLDOWN_BARS = 10       # after a stop/regime exit, before re-entering
EXIT_COOLDOWN_BARS = 6   # after any other exit, before re-entering

BUY_MAX_SLIPPAGE_BPS = 120   # refuse to chase a gap beyond +1.2%
SELL_MAX_SLIPPAGE_BPS = 400  # exits must fill even in a fast tape

# Published schedule: the final window ends 2026-12-22T00:00Z (a rejected
# window is replaced by the next three whole UTC days, ending 12-25).
# Flatten a few bars before either end so PnL is realised at a chosen exit
# rather than the harness flatten.  Dev-window timestamps are far earlier,
# so this never fires there.
FLATTEN_AFTER_MS = (1797897600000 - 3 * 3600000,   # 2026-12-21T21:00Z
                    1798156800000 - 3 * 3600000)   # 2026-12-24T21:00Z


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def median(xs):
    s = sorted(xs)
    n = len(s)
    if n == 0:
        return 0.0
    mid = n // 2
    return s[mid] if n % 2 else 0.5 * (s[mid - 1] + s[mid])


class Asset:
    """Price history and open-position bookkeeping for one symbol."""

    __slots__ = ("symbol", "closes", "highs", "lows", "meta", "cooldown_until")

    def __init__(self, symbol):
        self.symbol = symbol
        self.closes = []
        self.highs = []
        self.lows = []
        self.meta = None            # dict while we believe a position is open
        self.cooldown_until = -1

    def ret(self, bars):
        """Return over the last `bars` bars, or since the first bar if the
        history is shorter (needs at least 3 closes to mean anything)."""
        c = self.closes
        if len(c) < 3:
            return None
        k = min(bars, len(c) - 1)
        if k < 2:
            return None
        return c[-1] / c[-1 - k] - 1.0

    def ret_exact(self, bars):
        c = self.closes
        if len(c) <= bars:
            return None
        return c[-1] / c[-1 - bars] - 1.0

    def hourly_sd(self):
        c = self.closes
        if len(c) < 6:
            return DEFAULT_SD.get(self.symbol, 0.008)
        rets = [c[i] / c[i - 1] - 1.0 for i in range(max(1, len(c) - 24), len(c))]
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return clamp(math.sqrt(var), 0.003, 0.020)

    def efficiency(self, bars=24):
        """Kaufman efficiency ratio: net move over the window divided by
        the path travelled.  Near 1 in a clean trend, near 0 in chop --
        the regime where momentum entries are whipsawed."""
        c = self.closes
        k = min(bars, len(c) - 1)
        if k < 8:
            return None
        path = sum(abs(c[i] / c[i - 1] - 1.0) for i in range(len(c) - k, len(c)))
        if path <= 0:
            return 0.0
        return abs(c[-1] / c[-1 - k] - 1.0) / path

    def dist_from_high(self, bars=24):
        if not self.closes:
            return 0.0
        hi = max(self.highs[-bars:])
        return self.closes[-1] / hi - 1.0 if hi > 0 else 0.0

    def dist_from_low(self, bars=12):
        if not self.closes:
            return 0.0
        lo = min(self.lows[-bars:])
        return self.closes[-1] / lo - 1.0 if lo > 0 else 0.0

    def last_bar_range_pos(self):
        """Where the last close sits inside its bar's range, 0..1."""
        if not self.closes:
            return 0.5
        hi, lo, c = self.highs[-1], self.lows[-1], self.closes[-1]
        if hi <= lo:
            return 0.5
        return clamp((c - lo) / (hi - lo), 0.0, 1.0)


class Strategy:
    def __init__(self, symbols, warmup_bars=0):
        self.assets = {s: Asset(s) for s in TRADED if s in symbols}
        # Keep any traded symbol the harness offers; order stays TRADED's.
        self.order = [s for s in TRADED if s in self.assets]
        self.warmup_bars = warmup_bars
        self.seq = -1
        self.trades_filled = 0
        self.recent_stops = []      # seqs of stop/crash/momentum exits
        self.pending = {}           # symbol -> (side, seq sent)
        self.order_counter = 0

    # -- market state ------------------------------------------------------

    def _regime(self):
        """Broad-market medians over traded assets with enough history."""
        out = []
        for k in (6, 12):
            vals = [a.ret(k) for a in self.assets.values()]
            vals = [x for x in vals if x is not None]
            out.append(median(vals) if vals else 0.0)
        # 24h median is exact or None: a since-the-open return dressed as
        # a 24h return would fire the core regime exit at every chop trough.
        vals = [a.ret_exact(24) for a in self.assets.values()]
        vals = [x for x in vals if x is not None]
        out.append(median(vals) if vals else None)
        return tuple(out)

    def _exposure(self, positions):
        """Approximate open exposure as a fraction of equity, valuing each
        position by its entry notional marked to the latest close."""
        total = 0.0
        for sym, meta in ((s, self.assets[s].meta) for s in self.order):
            if meta is not None and sym in positions and self.assets[sym].closes:
                total += meta["notional_frac"] * (
                    self.assets[sym].closes[-1] / meta["entry_ref"])
        return total

    # -- main decision -----------------------------------------------------

    def on_batch(self, seq, t_ms, bars, fills, cash, equity, positions):
        """bars: list of dicts with symbol/o/h/l/c as numbers (any scale,
        ratios only).  positions: {symbol: qty_int}.  cash/equity: quote
        units (ints).  Returns a list of order dicts for the wire."""
        self.seq = seq
        for bar in bars:
            asset = self.assets.get(bar["symbol"])
            if asset is not None:
                asset.closes.append(float(bar["c"]))
                asset.highs.append(float(bar["h"]))
                asset.lows.append(float(bar["l"]))
        for fill in fills:
            if fill.get("status") == "filled":
                self.trades_filled += 1
            self.pending.pop(fill.get("symbol"), None)

        warming = seq < self.warmup_bars
        elapsed = seq - self.warmup_bars   # scored bars seen, 0-based
        if warming or equity <= 0:
            return []

        self._reconcile(positions)
        med6, med12, med24 = self._regime()
        flatten = any(start <= t_ms < start + 6 * 3600000
                      for start in FLATTEN_AFTER_MS)

        orders = []
        selling = set()
        for sym in self.order:
            asset = self.assets[sym]
            if asset.meta is None or sym not in positions:
                continue
            reason = self._exit_reason(asset, med6, med24, flatten)
            if reason is not None:
                orders.append(self._sell(sym, positions[sym]))
                selling.add(sym)
                asset.meta["exit_sent"] = seq
                asset.cooldown_until = seq + (
                    COOLDOWN_BARS if reason in ("stop", "crash", "regime")
                    else EXIT_COOLDOWN_BARS)
                if reason in ("stop", "crash", "momentum"):
                    self.recent_stops.append(seq)

        if flatten:
            # Sell anything on the books, even a position our own
            # bookkeeping has lost track of.
            for sym in sorted(positions):
                if sym not in selling:
                    orders.append(self._sell(sym, positions[sym]))
                    selling.add(sym)
        else:
            orders.extend(self._entries(seq, elapsed, med6, med12, med24,
                                        cash, equity, positions, selling))
        return orders[:16]

    def _reconcile(self, positions):
        """Drop bookkeeping for positions that are gone (sold or a buy that
        was rejected), so a failed probe can be retried instead of locking
        the asset out for the rest of the window."""
        for sym in self.order:
            asset = self.assets[sym]
            if asset.meta is None:
                continue
            if sym in positions:
                asset.meta["confirmed"] = True
                if asset.closes:
                    pnl = asset.closes[-1] / asset.meta["entry_ref"] - 1.0
                    asset.meta["peak_pnl"] = max(asset.meta["peak_pnl"], pnl)
            elif asset.meta.get("confirmed") or self.seq - asset.meta["sent_seq"] >= 2:
                asset.meta = None

    def _exit_reason(self, asset, med6, med24, flatten):
        meta = asset.meta
        if not asset.closes:
            return None
        pnl = asset.closes[-1] / meta["entry_ref"] - 1.0
        held = self.seq - meta["sent_seq"]
        sd = asset.hourly_sd()
        if flatten:
            return "flatten"
        if meta["sleeve"] == "core":
            # Core ignores noise: only a broad regime break (exact median
            # 24h, or a broad 6h crash) or an individual disaster takes
            # it out.
            if held >= 2 and ((med24 is not None
                               and med24 <= CORE_REGIME_EXIT_MED24)
                              or med6 <= -0.055):
                return "regime"
            if pnl <= CORE_DISASTER_STOP:
                return "regime"
            return None
        if med6 <= CRASH_MED6 and held >= 1:
            return "crash"
        stop_mult = DIP_STOP_SD_MULT if meta["sleeve"] == "dip" else STOP_SD_MULT
        if pnl <= -clamp(stop_mult * sd, STOP_MIN, STOP_MAX):
            return "stop"
        # Failed breakout: a trend/probe entry that is immediately wrong
        # and still falling is cut well before the full stop -- in chop,
        # waiting for the full stop is what bleeds.
        r3 = asset.ret_exact(3)
        if (meta["sleeve"] in ("trend", "probe") and held >= 2
                and pnl <= -0.012 and r3 is not None and r3 <= -0.010):
            return "stop"
        if meta["sleeve"] == "dip" and pnl >= DIP_TAKE_PROFIT:
            return "take_profit"
        if meta["sleeve"] == "probe" and pnl >= PROBE_TAKE_PROFIT:
            return "take_profit"
        if meta["peak_pnl"] >= TRAIL_ARM:
            give_back = clamp(TRAIL_SD_MULT * sd, TRAIL_MIN, TRAIL_MAX)
            if pnl <= meta["peak_pnl"] - give_back:
                return "trailing"
        max_hold = {"trend": TREND_MAX_HOLD, "dip": DIP_MAX_HOLD,
                    "probe": PROBE_MAX_HOLD, "core": 10 ** 9}[meta["sleeve"]]
        if held >= max_hold and pnl < (0.010 if meta["sleeve"] == "trend" else 0.008):
            return "time"
        return None

    def _entries(self, seq, elapsed, med6, med12, med24, cash, equity, positions, selling):
        exposure = self._exposure(positions)
        open_count = sum(1 for s in self.order
                         if self.assets[s].meta is not None and s in positions)
        orders = []
        cash_left = cash

        # Scale into trend winners: a position already in profit with the
        # trend intact grows toward the per-asset cap.  This is how a
        # straight-line rally gets fully participated in (entry alone is
        # sized for the case where the signal is wrong), and each tranche
        # is a real trade toward the minimum count.
        for sym in self.order:
            asset = self.assets[sym]
            meta = asset.meta
            if meta is None or sym not in positions or sym in selling:
                continue
            if meta["sleeve"] not in ("trend", "core") or not asset.closes:
                continue
            held = seq - meta["sent_seq"]
            pnl = asset.closes[-1] / meta["entry_ref"] - 1.0
            r6 = asset.ret(6)
            if meta["sleeve"] == "core":
                # Core scale-in only in a confirmed broad advance, in
                # smaller steps and less often than trend satellites.
                want = (held >= 5 and pnl >= 0.010 and med12 >= 0.006
                        and seq - meta.get("last_add", -99) >= 5)
                step = 0.06
            else:
                want = (held >= 3 and pnl >= 0.012 and r6 is not None
                        and r6 >= 0.008
                        and seq - meta.get("last_add", -99) >= 4)
                step = 0.10
            if (want and meta["notional_frac"] < 0.235 and exposure < 0.95):
                add_frac = min(0.235 - meta["notional_frac"], step,
                               MAX_EXPOSURE - exposure)
                notional = min(int(equity * add_frac), int(cash_left * 0.98))
                if notional >= equity * 0.04:
                    orders.append(self._buy(sym, notional))
                    total = meta["notional_frac"] + notional / equity
                    meta["entry_ref"] = (
                        meta["notional_frac"] * meta["entry_ref"]
                        + (notional / equity) * asset.closes[-1]) / total
                    meta["notional_frac"] = total
                    meta["last_add"] = seq
                    exposure += notional / equity
                    cash_left -= notional

        # Trade-count refresh: late in the window, if filled trades are
        # still short of the guardrail because winners were simply held,
        # bank half of the largest winner.  The scale-in rule above can
        # rebuild it two bars later if the trend is still intact, so
        # exposure is barely interrupted.
        if elapsed >= 44 and self.trades_filled + len(self.pending) < 9:
            winners = []
            for sym in self.order:
                asset = self.assets[sym]
                if asset.meta is not None and sym in positions \
                        and sym not in selling and asset.closes:
                    pnl = asset.closes[-1] / asset.meta["entry_ref"] - 1.0
                    if pnl >= 0.025:
                        winners.append((pnl, sym))
            if winners:
                winners.sort(key=lambda w: (-w[0], w[1]))
                sym = winners[0][1]
                orders.append(self._sell(sym, positions[sym] // 2))
                self.assets[sym].meta["notional_frac"] *= 0.5
                self.assets[sym].meta["last_add"] = seq - 2
                selling.add(sym)

        candidates = []   # (strength, symbol, sleeve, size_frac)
        ers = [a.efficiency() for a in self.assets.values()]
        ers = [x for x in ers if x is not None]
        market_er = median(ers) if ers else None

        for sym in self.order:
            asset = self.assets[sym]
            if asset.meta is not None or sym in positions or sym in selling:
                continue
            if seq <= asset.cooldown_until or len(asset.closes) < 3:
                continue
            sd = asset.hourly_sd()
            r1 = asset.ret_exact(1)
            r6, r12 = asset.ret(6), asset.ret(12)
            if r6 is None or r12 is None:
                continue
            vol_scale = clamp(0.0075 / sd, 0.75, 1.15)
            r24 = asset.ret_exact(24)
            since_start = asset.closes[-1] / asset.closes[0] - 1.0
            r3 = asset.ret_exact(3)
            # Chop guard: three stop-outs inside fourteen bars means momentum
            # entries are being whipsawed; stand down trend/probe entries
            # (dip entries, which fade the move, stay allowed).
            whipsawed = sum(1 for s in self.recent_stops if seq - s <= 14) >= 3
            asset_er = asset.efficiency()
            trending = market_er is None or (
                market_er >= 0.19 and (asset_er is None or asset_er >= 0.18))

            # (0) Core basket: enter once the tape is not already falling
            # (early bars: median since the open; later: median 12h), then
            # hold through noise.  Waiting for a stabilised tape after a
            # regime exit is what keeps the core from catching the knife,
            # while entering promptly in a flat/up tape keeps pace with
            # buy-and-hold.
            if elapsed <= 12:
                core_ok = med12 >= -0.008
            elif med24 is None:
                core_ok = med12 >= 0.008
            else:
                core_ok = med12 >= 0.004 and med24 >= 0.004
            if sym in CORE_TARGETS and elapsed >= 2 and med6 > CRASH_MED6 \
                    and core_ok and since_start >= -0.020:
                candidates.append((1.0, sym, "core", CORE_TARGETS[sym]))
                continue

            # (1) Trend participation.  The broad market must not be falling,
            # the asset must be up over the last day (or since the window
            # opened, early on) -- otherwise this buys bear-market bounces
            # and chop peaks -- and the last three bars must not be vertical.
            day_ok = r24 >= 0.010 if r24 is not None else (
                elapsed < 12 or since_start >= 0.012)
            # Thresholds scale with the asset's own volatility: a +1.1% 6h
            # move is half a sigma for a memecoin, i.e. noise, and trading
            # noise at 0.45% round-trip cost is how chop bleeds.
            if (not whipsawed and trending and day_ok
                    and r6 >= max(TREND_RET6, 2.3 * sd)
                    and r12 >= max(TREND_RET12, 3.0 * sd)
                    and asset.dist_from_high() >= -TREND_NEAR_HIGH
                    and med12 >= -0.002
                    and (asset.dist_from_low(12) <= 0.040
                         or (r24 is not None and r24 >= 0.030))
                    and (r3 is None or r3 <= 0.022)
                    and (r1 is None or r1 > -0.008)):
                strength = r6 + 0.5 * r12
                candidates.append((strength, sym, "trend",
                                   TREND_BASE_SIZE * vol_scale))
                continue

            # (2) Washout dip: sharp drop, last bar stabilising, market not
            # in free fall (or a confirmed two-bar bounce off the low).
            drop6, drop12 = asset.ret_exact(6), asset.ret_exact(12)
            sharp = (drop6 is not None
                     and drop6 <= min(DIP_DROP6, -3.4 * sd)) or \
                    (drop12 is not None
                     and drop12 <= min(DIP_DROP12, -4.8 * sd))
            bounce2 = asset.ret_exact(2)
            # Require an actual turn, not merely a pause on the way down:
            # a green last bar, or a two-bar bounce closing in the upper
            # half of its range.  This is what keeps sideways chop from
            # generating a fresh dip buy every few hours.
            stabilising = (r1 is not None and r1 >= 0.0025) or (
                bounce2 is not None and bounce2 >= 0.005
                and asset.last_bar_range_pos() >= 0.50)
            context_ok = med12 >= -0.030 or (bounce2 is not None and bounce2 >= 0.012)
            if sharp and stabilising and context_ok and med6 > CRASH_MED6:
                depth = -(drop6 if drop6 is not None else 0.0)
                candidates.append((0.5 + depth, sym, "dip",
                                   DIP_BASE_SIZE * vol_scale))
                continue


        # Trade-count guard: by scored bar 36 we want the 8-trade minimum
        # comfortably in reach; probes here are small, in the strongest
        # assets, and still refuse a crashing tape until very late.
        pending_trades = len(self.pending)
        if elapsed >= 36 and self.trades_filled + pending_trades < 8 \
                and not candidates and med6 > -0.015:
            ranked = sorted(
                (s for s in self.order
                 if self.assets[s].meta is None and s not in positions
                 and len(self.assets[s].closes) >= 3),
                key=lambda s: (-(self.assets[s].ret(6) or -9.0), s))
            for sym in ranked[:2]:
                candidates.append((0.1, sym, "probe", 0.09))
        if elapsed >= 54 and self.trades_filled + pending_trades < 8 \
                and not candidates and "SOL" in self.assets \
                and self.assets["SOL"].meta is None and "SOL" not in positions:
            candidates.append((0.1, "SOL", "probe", 0.08))

        # Strongest first; symbol name breaks ties so order is deterministic.
        # At most six fresh positions per bar, so the five-asset core can
        # fill in a single bar once its gate opens instead of dribbling in
        # over two bars and lagging buy-and-hold.
        candidates.sort(key=lambda c: (-c[0], c[1]))
        fresh = 0
        for _strength, sym, sleeve, size_frac in candidates:
            if open_count >= MAX_POSITIONS or fresh >= 6:
                break
            size_frac = min(size_frac, MAX_POSITION, MAX_EXPOSURE - exposure)
            notional = int(equity * size_frac)
            notional = min(notional, int(cash_left * 0.98))
            if notional < equity * MIN_ORDER_FRAC or notional <= 0:
                continue
            asset = self.assets[sym]
            orders.append(self._buy(sym, notional))
            asset.meta = {
                "sleeve": sleeve,
                "entry_ref": asset.closes[-1],
                "notional_frac": notional / equity,
                "sent_seq": seq,
                "peak_pnl": 0.0,
                "confirmed": False,
            }
            exposure += size_frac
            open_count += 1
            fresh += 1
            cash_left -= notional
        return orders

    # -- order construction --------------------------------------------------

    def _next_id(self):
        self.order_counter += 1
        return "o%d" % self.order_counter

    def _buy(self, symbol, notional):
        self.pending[symbol] = ("buy", self.seq)
        return {"side": "buy", "client_id": self._next_id(), "symbol": symbol,
                "notional_quote_units": str(int(notional)),
                "max_slippage_bps": BUY_MAX_SLIPPAGE_BPS}

    def _sell(self, symbol, qty):
        self.pending[symbol] = ("sell", self.seq)
        return {"side": "sell", "client_id": self._next_id(), "symbol": symbol,
                "qty": str(int(qty)),
                "max_slippage_bps": SELL_MAX_SLIPPAGE_BPS}


# --------------------------------------------------------------------------
# Wire protocol (agent-fun/bars-replay/v1), from protocol.schema.json.
# --------------------------------------------------------------------------

def run(stdin=None, stdout=None):
    src = stdin if stdin is not None else sys.stdin.buffer
    out = stdout if stdout is not None else sys.stdout
    strategy = None
    for raw in src:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            symbols = [s["symbol"] for s in msg["symbols"]]
            strategy = Strategy(symbols, warmup_bars=msg.get("warmup_bars", 0))
        elif kind == "batch":
            if strategy is None:
                raise ValueError("batch before hello")
            account = msg["account"]
            positions = {p["symbol"]: int(p["qty"])
                         for p in account["positions"] if int(p["qty"]) > 0}
            orders = strategy.on_batch(
                seq=msg["seq"],
                t_ms=msg["t"],
                bars=msg["bars"],
                fills=msg.get("fills", []),
                cash=int(account["cash_quote_units"]),
                equity=int(account["equity_quote_units"]),
                positions=positions,
            )
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise ValueError("unknown message type: %r" % (kind,))


if __name__ == "__main__":
    run()
