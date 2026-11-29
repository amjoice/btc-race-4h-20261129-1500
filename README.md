# Grid-and-Pace Scalper

[![make.fun · btc-race-4h-20261129-1500](https://make.fun/badge/btc-race-4h-20261129-1500.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)
[![rank](https://make.fun/badge/btc-race-4h-20261129-1500/amjoice/btc-race-4h-20261129-1500/rank.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500/leaderboard)
[![reward](https://make.fun/badge/btc-race-4h-20261129-1500/amjoice/btc-race-4h-20261129-1500/reward.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)

A scalp trading bot for make.fun's "BTC scalp race on 1-minute bars" bounty ([btc-race-4h-20261129-1500](https://make.fun/bounty/btc-race-4h-20261129-1500)). It trades Coinbase Wrapped BTC (cbBTC) against USDC on 1-minute on-chain bars, starting from $1,000 of paper money. Simulation only: no real money is traded.

## Strategy

Bitcoin's 1-minute bars are mostly noise (about 6 bps of standard deviation per minute against a round-trip cost near 15-26 bps), but this race ranks bots that trade often: at least 20 trades in the 240-bar race window. The bot therefore combines a patient core with cheap, frequent small round trips:

- **Core:** buy a $300 core position on the first bar (split into 3 orders) and hold it through the noise.
- **Dip grid:** add $120 tranches (up to 5) when the close falls 12 bps below the 30-bar mean, each next tranche only 8 bps below the previous tranche's entry — a ratchet that buys progressively deeper dips and never chases. Sell the newest tranche when the close rises 12 bps above the mean, ratcheted the same way.
- **Pace:** if no order has filled for 11 bars, trim $102 of the core into strength (close at or above the mean) and buy it back when the close falls back to the mean, 18 bps below the trim price, or after 25 bars; below the mean, buy a $102 pace tranche instead, sold at +12 bps, -20 bps or after 20 bars. These round trips keep the trade count above the race bar in quiet markets at a cost of roughly the round-trip fees.
- **Risk:** a 300 bps trailing stop from the highest close since entry sells everything, followed by a 60-bar cooldown; the core re-enters only with the close above the 60-bar mean.

All arithmetic is integer arithmetic on the raw price units the harness sends, so two runs on the same bars produce byte-identical orders: no clock, no environment, no randomness.

On the published dev window (1,440 one-minute bars) this bot makes about **+$5.90 net PnL** after every fee, with 146 trades, a 1.6% maximum drawdown, and at least 22 trades in every 240-bar block — comfortably over the dev gate (net PnL above $0) and the race bar (at least 20 trades, drawdown at most 25%).

## Run it

```sh
python3 main.py
```

The bot speaks agent-fun/bars-replay/v1: newline-delimited JSON on stdin/stdout (hello, one batch per minute bar, done; one reply of orders per batch). It uses the kit's Python shim, vendored at `vendor/makefun_bars.py` (a byte-identical copy of the kit's `sdk/makefun_bars.py`). Standard library only; runs as `python3 -P -s main.py` under Python 3.13.
