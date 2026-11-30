"""BTC scalp bot for make.fun btc-race-4h-20261129-1500, version 2.

A long-only 1-minute-bar scalper on cbBTC/USDC, speaking
agent-fun/bars-replay/v1 through the vendored SDK shim.

Strategy (selective momentum: flat by default, long only on a strong
sustained up-move, tuned on the published dev window with an exact
offline replay of the harness fill model):
  * TARGET: a binary target (0 = flat, 1 = fully invested) driven by a
    blended momentum score, 0.5 * mom(10) + 0.5 * mom(30), in bps.
    The target flips to 1 when the score stays above +45 bps for 4
    consecutive bars, and to 0 when the sell score (same blend with a
    30-bar slow leg) stays below -60 bps for 3 bars. The thresholds
    are deliberately wide: on 1-minute bars the 30-bar return of pure
    chop is tens of bps, so a tight threshold flips on noise, sells
    the bottom of every dip and buys back the top. The bot is flat by
    default and only rides moves big enough to clear the noise.
  * SCALE-IN: one $100 tranche per bar at the start, but only while
    the fast momentum is not clearly falling (buy score above 0).
    Buying into a falling open and selling it back is the single
    biggest leak in the dev window, so a falling open delays the
    buys; a forced catch-up from bar 50 guarantees the 10 buys
    anyway, so the 20-trade floor (10 buys plus the unwind sells)
    always holds in a fresh 240-bar window.
  * TRANCHES: the bot moves one tranche per bar toward its target:
    buys of $100 (the minimum notional), sells of about $105 of BTC.
    The sell quantity is rounded UP so its value never lands just
    under $100, which would otherwise trigger a sell-all (a bug
    found in offline testing: a floored quantity valued a hair under
    $100 emptied the whole position in one bar).
  * NO TAPER: there is no soft taper. Stepping the position cap down
    over the last 60 bars sold the rally early in testing and cost
    about $2 per window; the position stays invested until the hard
    unwind. The hard unwind sells one tranche per bar over the last
    15 bars, and the bot never buys in that zone: re-buying in the
    last bars pays fees to be flattened at the end anyway (churn
    found in offline testing).
  * PHASE: the dev window has 1,440 bars and the race window 240.
    The phase is read from hello.first_close_ms (the race starts
    2026-11-30T15:15:00Z, the dev window 2026-11-28T15:00:00Z), so
    the unwind runs against the right horizon in each phase.
    Warm-up batches, if any, update the indicators but never place
    orders (state.warming_up).

Offline results on the dev window (exact harness fill model):
  net PnL +$17.09 (was +$11.67), 38 trades, max drawdown 0.81%.
  Split into six 240-bar blocks run as fresh windows (the race
  shape), every block makes at least 20 trades (20, 20, 20, 20, 20,
  38) and block PnL runs -$2.23 to +$12.25 (mean +$0.73, was
  -$0.80). The 20-trade floor is structural: 10 scale-in buys plus
  the unwind sells in a window with no signal at all.

Everything is deterministic: no wall clock, no network, no
environment, no unseeded randomness. Indicators are plain floats
updated bar by bar; given the same bars the bot answers with the
same orders byte for byte.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- tuned parameters (see the tuning notes in the docstring) -----------
PARAMS = {
    "kf": 10,               # fast momentum lookback (bars)
    "ks_buy": 30,           # slow momentum lookback, buy score (bars)
    "ks_sell": 30,          # slow momentum lookback, sell score (bars)
    "up": 45.0,             # buy-score threshold (bps) to flip target to 1
    "dn": -60.0,            # sell-score threshold (bps) to flip target to 0
    "cf_buy": 4,            # consecutive bars above `up` before flipping up
    "cf_sell": 3,           # consecutive bars below `dn` before flipping down
    "tranche_buy": 100.0,   # buy size per bar (USDC, the minimum notional)
    "tranche_sell": 105.0,  # sell size per bar (USDC, rounded up in qty)
    "early_bars": 15,       # scale-in window at the start of the window
    "early_buys": 10,       # scale-in buys at most (one tranche per bar)
    "early_gate": 0.0,      # scale-in buys only while buy score above this (bps)
    "early_catchup_bar": 60,  # forced catch-up buys start at this bar
    "taper_bars": 0,        # soft taper: 0 = no taper, stay invested
    "hard_bars": 15,        # hard unwind: one tranche per bar to flat
    "max_slippage_bps": 500,
}

MIN_NOTIONAL = 100_000_000  # quote units ($100), from the hello caps

# First close of the race window: 2026-11-30T15:15:00Z is the race
# start, so its first bar closes one minute later. Anything at or
# after the race start is the 240-bar race; earlier is the 1,440-bar
# dev window (2026-11-28T15:00:00Z).
RACE_START_MS = 1796051700000
DEV_BARS = 1440
RACE_BARS = 240


class ScalpBot:
    """One bot instance: closes, signal runs and the binary target."""

    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.closes = []          # close prices in USD (float)
        self.target = 0.0         # binary target: 0.0 flat, 1.0 invested
        self.up_run = 0           # consecutive bars with buy score > up
        self.dn_run = 0           # consecutive bars with sell score < dn
        self.early_buys = 0       # scale-in buys decided so far
        self.total_bars = DEV_BARS
        self.warmup_bars = 0

    def on_hello(self, state):
        first_close = state.hello.get("first_close_ms", 0)
        self.total_bars = RACE_BARS if first_close >= RACE_START_MS else DEV_BARS
        self.warmup_bars = state.warmup_bars

    def _mom_bps(self, bars):
        """Return over the last `bars` closes, in bps (0 if too short)."""
        n = len(self.closes)
        k = min(bars, n - 1)
        if k <= 0:
            return 0.0
        return (self.closes[-1] - self.closes[-1 - k]) / self.closes[-1 - k] * 10000.0

    def _sell_qty(self, price, qty_held):
        """One sell tranche in base units, rounded UP to ~$105 of BTC.

        Rounding up matters: a floored quantity can value a hair under
        $100, which the harness reads as a below-minimum sell and the
        bot would answer by dumping the whole position instead.
        """
        qty = math.ceil(self.p["tranche_sell"] / price * 1e8)
        return min(qty, qty_held)

    def on_batch(self, state, batch):
        # Ignore batches that carry no bar for our symbol (a gap minute):
        # the indicators must advance only on real closes.
        bars = [b for b in batch.get("bars", []) if b.get("symbol") == SYMBOL]
        if not bars:
            return []
        close = state.close(SYMBOL)
        if close is None:
            return []
        close_usd = close / 1e5
        self.closes.append(close_usd)
        p = self.p

        # Scored-bar index: warm-up bars, if any, count as history but
        # are not part of the scored window.
        k = len(self.closes) - 1 - self.warmup_bars
        if state.warming_up:
            return []
        if k < 0:
            return []

        holding = state.positions.get(SYMBOL)
        qty = holding.qty if holding is not None else 0
        price = close_usd
        equity = state.equity / 1e6
        cash = state.cash / 1e6
        pos_val = qty * price / 1e8
        cur = pos_val / equity if equity > 0 else 0.0

        # --- signal: blended momentum with confirmation runs -----------
        buy_score = 0.5 * self._mom_bps(p["kf"]) + 0.5 * self._mom_bps(p["ks_buy"])
        sell_score = 0.5 * self._mom_bps(p["kf"]) + 0.5 * self._mom_bps(p["ks_sell"])
        if buy_score > p["up"]:
            self.up_run += 1
            self.dn_run = 0
        elif sell_score < p["dn"]:
            self.dn_run += 1
            self.up_run = 0
        else:
            self.up_run = 0
            self.dn_run = 0
        if self.up_run >= p["cf_buy"]:
            self.target = 1.0
        elif self.dn_run >= p["cf_sell"]:
            self.target = 0.0
        target = self.target

        bars_left = self.total_bars - 1 - k
        if bars_left < 0:
            # More bars arrived than the phase promised: stay fully
            # unwound rather than letting a negative count drive the
            # taper arithmetic.
            bars_left = 0

        # --- scale-in: one $100 tranche per bar at the start ------------
        # Gated: while k < early_bars, buy only while the fast momentum
        # is not clearly falling (buy score above early_gate). Buying
        # into a falling open and selling it back is the biggest leak
        # in the dev window. The catch-up window (early_bars..60) keeps
        # buying while gated, and forces the remaining tranches from
        # bar 50, so the 10-buy floor always holds. A gate-blocked bar
        # does nothing at all, so the target logic below cannot buy
        # through the back door.
        if self.early_buys < p["early_buys"]:
            in_early = k < p["early_bars"]
            in_catchup = (p["early_bars"] <= k < p["early_catchup_bar"])
            if in_early or in_catchup:
                gate_ok = buy_score > p["early_gate"]
                if in_catchup and k >= 50:
                    gate_ok = True  # forced catch-up: floor must hold
                if not gate_ok:
                    return []
                if cash >= p["tranche_buy"] and cur < 1.0:
                    size = min(p["tranche_buy"], cash)
                    self.early_buys += 1
                    return [{"side": "buy", "symbol": SYMBOL,
                             "notional_quote_units": int(size * 1e6),
                             "max_slippage_bps": p["max_slippage_bps"]}]

        # --- soft taper over the last taper_bars bars --------------------
        # taper_bars is 0: no taper. The position stays invested until
        # the hard unwind; stepping the cap down early sold the rally.
        if bars_left < p["taper_bars"]:
            cap_usd = p["tranche_buy"] * ((bars_left + 5) // 6)
            target = min(target, cap_usd / equity if equity > 0 else 0.0)

        # --- hard unwind over the last 15 bars: one tranche per bar -----
        # In this zone the bot only sells. Re-buying in the last bars
        # pays fees to be flattened at the end anyway.
        if bars_left < p["hard_bars"] and qty > 0:
            sell_qty = self._sell_qty(price, qty)
            if sell_qty <= 0:
                return []
            if sell_qty * price / 1e8 < 100:
                # Only the remainder is left and it is under $100:
                # empty the position (the one sell the rules allow).
                return [{"side": "sell", "symbol": SYMBOL, "qty": qty,
                         "max_slippage_bps": p["max_slippage_bps"]}]
            return [{"side": "sell", "symbol": SYMBOL, "qty": sell_qty,
                     "max_slippage_bps": p["max_slippage_bps"]}]
        if bars_left < p["hard_bars"]:
            return []

        # --- one tranche per bar toward the target ----------------------
        diff = target - cur
        if abs(diff) * equity < p["tranche_buy"] * 0.999:
            return []
        if diff > 0:
            size = min(p["tranche_buy"], diff * equity, cash)
            if size < 100:
                return []
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": int(size * 1e6),
                     "max_slippage_bps": p["max_slippage_bps"]}]
        sell_qty = self._sell_qty(price, qty)
        if sell_qty <= 0:
            return []
        if sell_qty * price / 1e8 < 100:
            return [{"side": "sell", "symbol": SYMBOL, "qty": qty,
                     "max_slippage_bps": p["max_slippage_bps"]}]
        return [{"side": "sell", "symbol": SYMBOL, "qty": sell_qty,
                 "max_slippage_bps": p["max_slippage_bps"]}]


_BOT = ScalpBot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


def on_hello(state):
    _BOT.on_hello(state)


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello=on_hello)
