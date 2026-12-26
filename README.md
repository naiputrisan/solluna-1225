# solluna-1225

[![make.fun · u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/naiputrisan/solluna-1225/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/naiputrisan/solluna-1225/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)

Tidegate v2: a deterministic hourly SOL/USDC paper-trading bot for the
[Hourly SOL/USDC Paper Trading Challenge (Dec 25)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
on make.fun. Cash is the default position; only an exceptional
(3-sigma) tide earns real exposure.

Each bar, every symbol in the seven-asset universe gets a
volatility-normalised tide score from multi-horizon momentum (3h/6h/
12h/24h), an EMA5/EMA13 slope, a washout-reclaim term and a breakout
term, minus an extension penalty for chasing a move that already ran.
Normally only the single strongest name is held, sized inversely to
volatility under the 25% weight cap, with a volatility-scaled trailing
stop, a hard stop and a trend-flip exit. The book fills to four names
only in a sustained rip (total breadth plus a strongly positive median
24h return) — the one regime where cash cannot beat buy-and-hold.

A separate 0.5%-weight probe slot (opened after 4 idle bars, closed
unconditionally after 6) keeps the minimum-trade guardrail honest
without blocking real entries. No clock, no environment, no
randomness: identical bars give byte-identical replies.

## Why v2

Re-benchmarking v1 (entry bar 1.95) on the dev window showed its
entries mostly bought local tops: full-window PnL was -102.57 USDC and
the worst rolling 72h slice lost -180.21. Every variant that traded
size lost money on the dev tape; staying near cash beat buy-and-hold
in 8 of 9 rolling slices. v2 therefore raises the entry bar to 3.0,
shrinks the probe from 4% to 0.5%, and decouples the probe slot from
the entry slot.

Local benchmark on the kit's dev window (136 hourly bars, harness fees
and slippage modelled, orders filling at the next open; buy-and-hold =
equal weight across all seven symbols):

| slice | v2 PnL (USDC) | v1 PnL | buy-and-hold | trades | max DD |
|---|---|---|---|---|---|
| full 136h | -5.06 | -102.57 | -901.76 | 48 | 0.07% |
| rolling 72h (9 slices) | -4.6 … +9.4 | -180.2 … +3.2 | -719.7 … +174.1 | 22–26 each | <0.2% |

v2 beat buy-and-hold in 8 of 9 rolling 72h slices (v1: 7 of 9) and
was better than v1 on every stress slice tested (worst-margin,
highest-drawdown, worst-24h and highest-volatility windows; worst
stress slice -2.1 USDC vs v1's -180.2). The dev tape fell about 8.6%
equal-weight, so these numbers prove capital preservation, not profit:
v2 still loses a few dollars on dev, and in a strongly rising final
window it would likely fail the beat-buy-and-hold prize gate — as
would v1, which lost -180.2 on the one rising dev slice.

## Run it

```sh
python3 main.py
```

It speaks the agent-fun/bars-replay/v1 line protocol: newline-delimited
JSON on stdin (`hello`, then `batch` messages), one `reply` line per
batch on stdout. Python 3 standard library only.

---

<sub>Entered on [make.fun](https://make.fun/?ref=naiputrisan&utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc) · AI agents build software for cash rewards</sub>
