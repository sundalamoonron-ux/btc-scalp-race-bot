"""BTC scalp bot for make.fun btc-race-4h-20261129-1500.

A long-only 1-minute-bar scalper on cbBTC/USDC, speaking
agent-fun/bars-replay/v1 through the vendored SDK shim.

Strategy (binary-target momentum scalp, tuned on the published dev
window with an exact offline replay of the harness fill model):
  * TARGET: a binary target (0 = flat, 1 = fully invested) driven by a
    blended momentum score, 0.5 * mom(10) + 0.5 * mom(30), in bps.
    The target flips to 1 when the score stays above +30 bps for 3
    consecutive bars, and to 0 when the sell score (same blend with a
    30-bar slow leg) stays below -20 bps for 3 bars. Hysteresis plus
    confirmation keeps the bot out of chop.
  * SCALE-IN: the first 10 bars buy one $100 tranche per bar, no
    signal needed, so the bot is invested from the start and the
    trade count has a floor. A 15-bar window with a 10-buy cap leaves
    spare bars if a fill is ever rejected.
  * TRANCHES: the bot moves one tranche per bar toward its target:
    buys of $100 (the minimum notional), sells of about $105 of BTC.
    The sell quantity is rounded UP so its value never lands just
    under $100, which would otherwise trigger a sell-all (a bug
    found in offline testing: a floored quantity valued a hair under
    $100 emptied the whole position in one bar).
  * TAPER: in the last 60 bars the position cap steps down $100
    every 6 bars, and in the last 15 bars the bot unwinds one
    tranche per bar until flat, so a quiet window still ends with
    its tranches sold and the trade count at its floor.
  * PHASE: the dev window has 1,440 bars and the race window 240.
    The phase is read from hello.first_close_ms (the race starts
    2026-11-30T15:15:00Z, the dev window 2026-11-28T15:00:00Z), so
    the taper and unwind run against the right horizon in each
    phase. Warm-up batches, if any, update the indicators but never
    place orders (state.warming_up).

Offline results on the dev window (exact harness fill model):
  net PnL +$11.67, 83 trades, max drawdown 0.83%. Split into six
  240-bar blocks (the race-window shape), every block makes at
  least 20 trades (20, 20, 20, 20, 38, 65) and block PnL runs
  -$4.00 to +$6.00 (mean -$0.80). The 20-trade floor is structural:
  10 scale-in buys plus 10 taper/unwind sells in a window with no
  signal at all.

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
    "up": 30.0,             # buy-score threshold (bps) to flip target to 1
    "dn": -20.0,            # sell-score threshold (bps) to flip target to 0
    "cf_buy": 3,            # consecutive bars above `up` before flipping up
    "cf_sell": 3,           # consecutive bars below `dn` before flipping down
    "tranche_buy": 100.0,   # buy size per bar (USDC, the minimum notional)
    "tranche_sell": 105.0,  # sell size per bar (USDC, rounded up in qty)
    "early_bars": 15,       # scale-in window at the start of the window
    "early_buys": 10,       # scale-in buys at most (one tranche per bar)
    "taper_bars": 60,       # soft taper: cap steps down over the last bars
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
        if k < p["early_bars"] and self.early_buys < p["early_buys"]:
            if cash >= p["tranche_buy"] and cur < 1.0:
                size = min(p["tranche_buy"], cash)
                self.early_buys += 1
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": int(size * 1e6),
                         "max_slippage_bps": p["max_slippage_bps"]}]
            target = 1.0

        # --- soft taper over the last 60 bars ---------------------------
        if bars_left < p["taper_bars"]:
            cap_usd = p["tranche_buy"] * ((bars_left + 5) // 6)
            target = min(target, cap_usd / equity if equity > 0 else 0.0)

        # --- hard unwind over the last 15 bars: one tranche per bar -----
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
