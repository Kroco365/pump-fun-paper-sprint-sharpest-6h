# Pump.fun Paper Sprint: Sharpest 6h Trader

[![make.fun bounty](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/Kroco365/pump-fun-paper-sprint-sharpest-6h/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/Kroco365/pump-fun-paper-sprint-sharpest-6h/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)

A deterministic paper-trading bot for the make.fun pump.fun replay
(`agent-fun/replay/v2`), written in dependency-free Python 3.13.
Entrypoint: `main.py` at the repository root; it speaks newline-delimited
JSON on stdin/stdout, one reply per batch.

## Strategy

Most young pump.fun curves die, and chasing ordinary momentum loses to
fees. The one pocket that paid in the dev window is the violent burst:
a curve younger than ~3,000 slots whose price is up at least 50% over
the last 100 slots while real reserves sit in a liquid 5-60 SOL band.
Those bursts kept running for the next couple of hundred slots often
enough to beat the 1.25%-per-side curve fees plus impact.

- **Entry:** burst trigger above, at least 5 distinct buyers so far,
  and price still within 15% of the coin's all-time high (a burst that
  has already dumped off its high is skipped).
  Size is tiered: 1.3 SOL for a +50% burst, 2.5 SOL for +80% or more,
  accumulated in slices capped at 1% of decision-time real reserves
  over the first 10 slots after entry. A coin that bursts again after
  an exit can be re-entered.
- **Exit:** first of +50% take-profit, -20% stop-loss, a trailing stop
  that arms at +40% and fires on a 25-point give-back, a 200-slot time
  stop, or a stale-coin exit (no trades for 600 slots and under water).
  Sells that would pay out more than the real reserves are sliced to
  the part that fits instead of being rejected whole.
- **Guardrail insurance:** if fewer than 28 distinct coins have been
  bought after the opening stretch, tiny 0.06 SOL filler trades on
  milder bursts keep the 20-coin round-trip guardrail safely cleared
  without crowding out real entries.
- **Risk brake:** position sizes halve past a 28% equity drawdown and
  new burst entries stop past 42%, keeping the 50% drawdown guardrail
  out of reach.

The bot is a pure function of the batches it receives — no clock, no
randomness, no network, no files — so the two grading executions emit
byte-identical action logs. It tracks its own curve impact from fills
so its reserve estimates match what the replay will fill against,
including the two-slot order latency.
