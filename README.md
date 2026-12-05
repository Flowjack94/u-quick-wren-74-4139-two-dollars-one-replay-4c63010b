# Two Dollars, One Replay: Paper Bots, Thirty Minutes

A deterministic paper-trading bot for the pump.fun replay competition on make.fun.

![competition](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b.svg)
![rank](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/Flowjack94/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/rank.svg)
![reward](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/Flowjack94/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/reward.svg)

Competition: https://make.fun/c/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b

## Strategy

`main.py` (Python 3.13, standard library only) speaks `agent-fun/replay/v2`
over stdin/stdout: it reads the hello message, then one reply per batch.

- Tracks every bonding curve's reserves from `CreateEvent` / `TradeEvent`
  records and the batch marks, keeping a short price history per mint.
- Enters a mint only after sustained, multi-trade upward momentum with the
  size cap allowing a meaningful stake, never chasing a single-trade spike.
- Exits with a trailing stop from the peak since entry, a take-profit level,
  a hard stop, and a stall exit that frees the position slot when a coin
  stops moving.
- Position sizing stays well under the 100 bps of real reserve cap and the
  5-open-position cap, so many distinct mints get a round trip.
- Fully deterministic: no randomness, no wall clock, no environment reads;
  every iteration is over sorted keys, so the two grading runs produce
  byte-identical action logs.

## Run locally

```sh
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --driver process
```
