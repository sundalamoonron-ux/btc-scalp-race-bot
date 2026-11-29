[![make.fun](https://make.fun/badge/btc-race-4h-20261129-1500.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)
[![rank](https://make.fun/badge/btc-race-4h-20261129-1500/sundalamoonron-ux/btc-scalp-race-bot/rank.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)
[![reward](https://make.fun/badge/btc-race-4h-20261129-1500/sundalamoonron-ux/btc-scalp-race-bot/reward.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)

# BTC Scalp Race Bot

A long-only 1-minute-bar scalper on cbBTC/USDC for make.fun's
[btc-race-4h-20261129-1500](https://make.fun/bounty/btc-race-4h-20261129-1500)
("BTC scalp race on 1-minute bars: race a trading bot live for 4 hours").
It speaks `agent-fun/bars-replay/v1` (Python 3.13, standard library only)
and trades $1,000 of paper money against on-chain Orca Whirlpool prices.

## Strategy

- **Binary target:** a blended momentum score, 0.5 * mom(10) + 0.5 * mom(30)
  in bps. Target flips to fully invested when the score stays above +30 bps
  for 3 bars, and to flat when the sell score stays below -20 bps for 3 bars.
- **Scale-in:** the first 10 bars buy one $100 tranche per bar, so the bot
  is invested from the start and the trade count has a floor.
- **Tranches:** one tranche per bar toward the target — $100 buys, ~$105
  sells. The sell quantity is rounded **up**, so its value never lands just
  under the $100 minimum and triggers a sell-all by accident.
- **Taper:** the position cap steps down over the last 60 bars, and the
  last 15 bars unwind one tranche per bar until flat.
- **Phase-aware:** the dev window has 1,440 bars, the race window 240.
  The phase is read from `hello.first_close_ms` (race starts
  2026-11-30T15:15:00Z), so the taper runs against the right horizon.

## Results (dev window, `grade-local`, process driver)

- Net PnL: **+$11.67** (gate: > $0) — 83 trades, 0 rejected orders,
  max drawdown 0.82%, deterministic (identical action logs across runs).
- Split into six 240-bar blocks (the race-window shape), every block makes
  at least 20 trades (20, 20, 20, 20, 38, 65) — the 20-trade floor is
  structural: 10 scale-in buys plus 10 taper/unwind sells in a window
  with no signal at all.

## Layout

- `main.py` — the bot (entrypoint).
- `vendor/makefun_bars.py` — the kit's Python SDK shim, byte-for-byte.

## License

0BSD — see [LICENSE](LICENSE).
