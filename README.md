# Polar Night Aurora Breakout Ladder

[![make.fun competition](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242)
[![rank](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/linjiangyu52-coder/polar-night-sol-hourly-p414/rank.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242)
[![reward](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/linjiangyu52-coder/polar-night-sol-hourly-p414/reward.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242)

A paper-trading bot for the
[make.fun competition](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242)
"Polar Night SOL Hourly Sprint", built on the house hourly Solana bars
template (`agent-fun/bars-replay/v1`). Nothing trades for real.

The idea is the opposite of dip-buying: stay in cash through the dark,
and only climb when a symbol breaks out of a compressed range with
relative strength versus SOL.

- **Entry**: close clears the prior 18-bar high by a volatility-scaled
  margin, 6h and 18h momentum positive, 18h momentum ahead of SOL,
  price above its 12-bar EMA, and either SOL rising over 12h or at
  least four symbols green over 6h. Signal quality (momentum per unit
  volatility, relative strength, range compression) sets the rung.
- **Sizing**: laddered by score and trimmed by realised volatility,
  up to just under the 25% per-symbol cap, at most three positions.
  A held winner that breaks out again while in profit earns an add-on
  toward the cap.
- **Exit**: trailing stop (tightened once a position is well ahead),
  hard stop, time stop for stale positions, and a trend break exit,
  with a cooldown before re-entry.
- **Guardrail floor**: if no clean breakout appears, small probes in
  calm symbols from bar 54 guarantee the minimum-trade rule inside a
  72-bar final window.

`main.py` is a single self-contained Python file speaking the bars
replay protocol directly on stdin/stdout: one JSON reply per batch,
fully deterministic (no clock, environment or randomness).
