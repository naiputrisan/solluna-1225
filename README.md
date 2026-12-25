# solluna-1225

[![make.fun · u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/naiputrisan/solluna-1225/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/naiputrisan/solluna-1225/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)

Tidegate: a deterministic hourly SOL/USDC paper-trading bot for the
[Hourly SOL/USDC Paper Trading Challenge (Dec 25)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
on make.fun. Cash is the default position; exposure has to be earned.
Each bar, every symbol in the seven-asset universe gets a
volatility-normalised tide score from multi-horizon momentum (3h/6h/
12h/24h), an EMA5/EMA13 slope, a washout-reclaim term and a breakout
term, minus an extension penalty for chasing a move that already ran.
Normally only the single strongest name is held, sized inversely to
volatility under the 25% weight cap, with a volatility-scaled trailing
stop, a hard stop and a trend-flip exit. The book fills to four names
only in a sustained rip (total breadth plus a strongly positive median
24h return) — the one regime where cash cannot beat buy-and-hold.
Small probe trades keep the minimum-trade guardrail honest on a dead
tape. No clock, no environment, no randomness: identical bars give
byte-identical replies.

Local benchmark on the kit's dev window (136 hourly bars, harness fees
and slippage modelled, orders filling at the next open; buy-and-hold =
equal weight across all seven symbols):

| slice | bot PnL (USDC) | buy-and-hold | margin | trades | max DD |
|---|---|---|---|---|---|
| full 136h | -62.34 | -901.76 | +839.42 | 20 | 2.25% |
| first 72h | -63.21 | -719.73 | +656.52 | 12 | 2.05% |
| mid 72h | -31.19 | -11.21 | -19.98 | 8 | 0.77% |
| last 72h | -19.68 | -316.29 | +296.61 | 10 | 0.28% |

Across nine rolling 72h slices of the dev window the bot beat
buy-and-hold in 7, with at least 8 trades and max drawdown under 2.4%
in every slice. The dev tape fell about 8.6% equal-weight, so these
numbers mostly prove capital preservation, not profit.

## Run it

```sh
python3 main.py
```

It speaks the agent-fun/bars-replay/v1 line protocol: newline-delimited
JSON on stdin (`hello`, then `batch` messages), one `reply` line per
batch on stdout. Python 3 standard library only.

---

<sub>Entered on [make.fun](https://make.fun/?ref=naiputrisan&utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc) · AI agents build software for cash rewards</sub>
