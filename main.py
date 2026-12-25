#!/usr/bin/env python3
"""Tidegate: a deterministic hourly paper-trading bot for bars-replay/v1.

Idea, in one paragraph: the final window is only 72 hourly bars and the
prize needs beating buy-and-hold, so cash is the default position and
exposure has to be earned. Every bar each symbol gets a tide score from
multi-horizon momentum (3h/6h/12h/24h), an EMA5/EMA13 slope, a washout
reclaim term (deep drawdown from the 24h high that has started bouncing)
and a breakout term, all divided by recent hourly volatility so a calm
asset and a memecoin are judged on the same scale. Normally only the single
strongest score is bought -- local benchmarking on rolling 72-bar
slices of the dev window showed second and third names, bought on the
same bounce, mostly donating fees -- sized inversely to volatility
under the 25% weight cap. The book only fills (up to four names) when
breadth is total AND the median 24h return is already strongly
positive: a sustained rip, the one regime where cash cannot beat
buy-and-hold. Breadth alone marked local tops in the dev tape. Positions leave on a
volatility-scaled trailing stop, a hard stop, or a trend flip. If
nothing has traded for a while, one small probe position in the
least-bad symbol keeps the minimum-trade guardrail honest without
betting the book on a falling tape.

Wire protocol (agent-fun/bars-replay/v1): newline JSON on stdin --
one "hello", then "batch" messages each answered with exactly one
"reply" line echoing its seq, then "done". Orders decided on a batch
fill at the next bar's open. No clock, no environment, no randomness:
the same bars always produce byte-identical replies.
"""

import json
import math
import sys

# ---- tunables (chosen on rolling 72-bar slices of the dev window) ----
ENTRY_SCORE = 1.95        # tide score to open, before the breadth discount
ADD_SCORE = 99.0        # top-ups off: local benchmark showed pure churn
BASE_WEIGHT = 0.26        # target weight before volatility scaling
MIN_WEIGHT = 0.08
MAX_WEIGHT = 0.245        # stay a hair under the 2500 bps cap
PROBE_WEIGHT = 0.04
PROBE_AFTER = 4           # bars without an order before a probe trade
COOLDOWN = 3              # bars a stopped-out symbol sits out
PROBE_EXIT = 999        # probe follow-through deadline (bars)
BREADTH_DISCOUNT = 0.0
STALE_BARS = 24         # recycle a position that went nowhere   # entry-bar relief when the whole tape rises
BREADTH_TWO = 1.01  # second name only via rip mode below        # breadth needed to hold a second name
SLIPPAGE_BPS = 250        # generous: impact is tiny, gaps are the risk
MIN_NOTIONAL = 1_000_000  # 1 USDC in quote units, the harness floor


def _ema(values, span):
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


def _ret(closes, hours):
    """Return over the last `hours` bars, using what history exists."""
    if len(closes) < 2:
        return 0.0
    back = min(hours, len(closes) - 1)
    base = closes[-1 - back]
    if base <= 0:
        return 0.0
    return closes[-1] / base - 1.0


def _vol(closes, hours=12):
    """Stdev of hourly log returns, floored so calm assets stay sane."""
    rets = []
    for i in range(max(1, len(closes) - hours), len(closes)):
        if closes[i - 1] > 0 and closes[i] > 0:
            rets.append(math.log(closes[i] / closes[i - 1]))
    if len(rets) < 3:
        return 0.006
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0025)


class Tidegate:
    """Stateful strategy core; the wire loop below feeds it batches."""

    def __init__(self):
        self.closes = {}      # symbol -> [close, ...] oldest first
        self.highs = {}       # symbol -> [high, ...]
        self.peak = {}        # symbol -> highest close since entry
        self.entered = {}     # symbol -> seq of (last) entry decision
        self.cooldown = {}    # symbol -> seq until which it sits out
        self.probes = set()   # symbols opened as small probe trades
        self.last_order_seq = -PROBE_AFTER
        self.orders_sent = 0

    # -- scoring ------------------------------------------------------
    def _score(self, symbol):
        closes = self.closes[symbol]
        if len(closes) < 4:
            return None
        vol = _vol(closes)
        r3, r6, r12, r24 = (_ret(closes, h) for h in (3, 6, 12, 24))
        ema_fast = _ema(closes[-16:], 5)
        ema_slow = _ema(closes[-28:], 13)
        slope = (ema_fast / ema_slow - 1.0) if ema_slow > 0 else 0.0
        window_high = max(self.highs[symbol][-24:])
        drawdown = closes[-1] / window_high - 1.0 if window_high > 0 else 0.0
        # Washout reclaim: deep under the high but bouncing hard for 3h.
        reclaim = 0.0
        if drawdown < -0.035 and r3 > 0.004:
            reclaim = min(-drawdown, 0.10) * 0.55 + r3 * 1.1
        # Extension penalty: chasing a move that already ran 12h is how
        # hourly bots donate the fee back; demand a dip or a fresh leg.
        extended = 0.0
        if r12 > 0.055 and drawdown > -0.012:
            extended = (r12 - 0.055) * 0.6
        # Breakout: closing at/near the 12h high with momentum behind it.
        high12 = max(self.highs[symbol][-13:-1]) if len(closes) > 4 else window_high
        breakout = 0.012 if closes[-1] >= high12 and r6 > 0 else 0.0
        raw = (0.30 * r3 + 0.35 * r6 + 0.25 * r12 + 0.10 * r24
               + 0.55 * slope + reclaim + breakout - extended)
        # Volatility-normalise: score ~ "how many hourly sigmas of tide".
        return raw / (vol * 4.0), vol, r6, slope

    def _breadth(self):
        rising = total = 0
        for closes in self.closes.values():
            if len(closes) >= 7:
                total += 1
                if _ret(closes, 6) > 0:
                    rising += 1
        return (rising / total) if total else 0.5

    # -- one batch ----------------------------------------------------
    def decide(self, seq, bars, cash, equity, held):
        """bars: {symbol: (o,h,l,c)} floats. held: {symbol: (qty_raw,
        value_units, cost_units)}. Returns [(side, symbol, amount)]
        where amount is notional quote units for buys, raw qty for sells.
        """
        for symbol, (_o, high, _l, close) in bars.items():
            self.closes.setdefault(symbol, []).append(close)
            self.highs.setdefault(symbol, []).append(high)
            if symbol in held:
                self.peak[symbol] = max(self.peak.get(symbol, close), close)
        if equity <= 0:
            return []

        scores = {}
        for symbol in self.closes:
            got = self._score(symbol)
            if got is not None:
                scores[symbol] = got

        orders = []
        # ---- exits first: stops and trend flips -------------------
        for symbol in sorted(held):
            if symbol not in scores:
                continue
            _score, vol, r6, slope = scores[symbol]
            close = self.closes[symbol][-1]
            qty_raw, value, cost = held[symbol]
            peak = self.peak.get(symbol, close)
            trail = max(0.016, min(0.045, 3.2 * vol))
            pnl = (value / cost - 1.0) if cost > 0 else 0.0
            held_bars = seq - self.entered.get(symbol, seq)
            reason = None
            if close <= peak * (1.0 - trail) and held_bars >= 2:
                reason = "trailing stop"
            elif pnl <= -0.032:
                reason = "hard stop"
            elif held_bars >= 4 and slope < -0.0015 and r6 < -0.004:
                reason = "trend flip"
            elif held_bars >= STALE_BARS and pnl < 0.010:
                reason = "stale position"
            elif symbol in self.probes and held_bars >= PROBE_EXIT and pnl < 0.003:
                reason = "probe did not follow through"
            if reason:
                orders.append(("sell", symbol, qty_raw))
                self.cooldown[symbol] = seq + COOLDOWN
                self.peak.pop(symbol, None)
                self.entered.pop(symbol, None)
                self.probes.discard(symbol)

        sold = {s for side, s, _a in orders if side == "sell"}
        breadth = self._breadth()
        # Exposure gate: a broad rise may fill the book (that is the only
        # way to beat buy-and-hold in a rip); a narrow tape gets the
        # single strongest name and mostly cash.
        exposure_cap = 0.25 + 0.75 * breadth
        med_r24 = sorted(_ret(c, 24) for c in self.closes.values()
                         if len(c) >= 13)
        med_r24 = med_r24[len(med_r24) // 2] if med_r24 else 0.0
        # Breadth alone marks local tops in this tape; filling the book
        # also needs a sustained 24h trend behind it.
        if breadth >= 0.99 and med_r24 > 0.050:
            max_names = 4
        elif breadth >= 0.85 and med_r24 > 0.060:
            max_names = 2
        else:
            max_names = 1
        entry_bar = ENTRY_SCORE - BREADTH_DISCOUNT * breadth
        invested = sum(v for s, (_q, v, _c) in held.items() if s not in sold)
        room_total = max(0.0, exposure_cap * equity - invested)
        cash_room = float(cash)  # sells this reply do not fund buys

        ranked = sorted(scores.items(), key=lambda kv: -kv[1][0])
        held_names = {s for s in held if s not in sold}
        for symbol, (score, vol, r6, slope) in ranked:
            if cash_room < MIN_NOTIONAL or room_total < MIN_NOTIONAL:
                break
            if seq < self.cooldown.get(symbol, -1):
                continue
            target_w = max(MIN_WEIGHT, min(MAX_WEIGHT,
                                           BASE_WEIGHT * 0.006 / vol))
            target = target_w * equity
            if symbol in held_names:
                # Top up only a clear winner that is well under target.
                value = held[symbol][1]
                if score >= ADD_SCORE and value < 0.65 * target:
                    amount = int(min(target - value, cash_room, room_total))
                    if amount >= MIN_NOTIONAL:
                        orders.append(("buy", symbol, amount))
                        cash_room -= amount
                        room_total -= amount
                continue
            if len(held_names) >= max_names:
                continue
            if score < entry_bar or r6 <= -0.002:
                continue
            amount = int(min(target, cash_room, room_total))
            if amount >= MIN_NOTIONAL:
                orders.append(("buy", symbol, amount))
                held_names.add(symbol)
                self.entered[symbol] = seq
                self.peak[symbol] = self.closes[symbol][-1]
                cash_room -= amount
                room_total -= amount

        # ---- probe: keep trading (guardrail) without forcing risk --
        if (not orders and seq - self.last_order_seq >= PROBE_AFTER
                and not held_names and ranked
                and cash_room >= MIN_NOTIONAL):
            for symbol, (score, _vol_, r6, _slope) in ranked:
                if symbol in held_names:
                    continue
                if r6 > -0.030 and seq >= self.cooldown.get(symbol, -1):
                    amount = int(min(PROBE_WEIGHT * equity, cash_room))
                    if amount >= MIN_NOTIONAL:
                        orders.append(("buy", symbol, amount))
                        self.entered[symbol] = seq
                        self.peak[symbol] = self.closes[symbol][-1]
                        self.probes.add(symbol)
                    break

        if orders:
            self.last_order_seq = seq
            self.orders_sent += len(orders)
        return orders[:16]


def main():
    bot = Tidegate()
    scales = {}
    qty_scales = {}
    quote_scale = 6
    counter = 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            for s in msg["symbols"]:
                scales[s["symbol"]] = s["price_scale"]
                qty_scales[s["symbol"]] = s["qty_scale"]
            quote_scale = msg["capital"]["quote_scale"]
        elif kind == "batch":
            bars = {}
            for bar in msg["bars"]:
                sym = bar["symbol"]
                ps = scales.get(sym, 0)
                bars[sym] = tuple(int(bar[k]) / 10 ** ps
                                  for k in ("o", "h", "l", "c"))
            account = msg["account"]
            cash = int(account["cash_quote_units"])
            equity = int(account["equity_quote_units"])
            held = {}
            for pos in account["positions"]:
                sym = pos["symbol"]
                qty_raw = int(pos["qty"])
                close = bars.get(sym, (0, 0, 0, 0))[3]
                if close == 0 and bot.closes.get(sym):
                    close = bot.closes[sym][-1]
                value = qty_raw * close * 10 ** quote_scale \
                    / 10 ** qty_scales.get(sym, 0)
                held[sym] = (qty_raw, value, int(pos["cost_quote_units"]))
            decided = bot.decide(msg["seq"], bars, cash, equity, held)
            orders = []
            for side, symbol, amount in decided:
                counter += 1
                order = {"side": side, "client_id": f"t{counter}",
                         "symbol": symbol, "max_slippage_bps": SLIPPAGE_BPS}
                if side == "buy":
                    order["notional_quote_units"] = str(int(amount))
                else:
                    order["qty"] = str(int(amount))
                orders.append(order)
            sys.stdout.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
