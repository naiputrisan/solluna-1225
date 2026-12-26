#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Tidegate: a cash-first hourly paper-trading bot for bars-replay.

The default position is cash.  Exposure has to be earned: a symbol only
gets bought when a volatility-normalised blend of multi-horizon momentum,
EMA slope, washout-reclaim and breakout clears a high bar, and even then
usually only the single strongest name is held.  A tiny, strictly
time-boxed probe trade keeps a toe in the water during quiet stretches so
the book is never completely blind, but probes live outside the entry
slots and are closed unconditionally.

Wire protocol (agent-fun/bars-replay/v1): newline-delimited JSON on
stdin -- one ``hello``, then ``batch`` messages, finally ``done``.  Each
batch gets exactly one ``reply`` echoing its ``seq``; orders decided on a
batch fill at the next bar's open.  The bot is deterministic: no clock,
no environment, no randomness -- only the bars and account state it is
handed.
"""

import json
import math
import sys

# --- strategy constants (fixed by the wave evaluation) -------------------
ENTRY_SCORE = 3.0        # minimum score before any real entry
BASE_WEIGHT = 0.26       # target weight before inverse-volatility scaling
MIN_WEIGHT = 0.08        # smallest real entry, as a fraction of equity
MAX_WEIGHT = 0.245       # hard cap, safely under the 25% venue cap
PROBE_WEIGHT = 0.005     # probe size, as a fraction of equity
PROBE_AFTER = 4          # bars without a probe before a new one may open
PROBE_EXIT = 6           # bars after which a probe is closed, no questions
COOLDOWN = 3             # bars a stopped-out symbol sits out
STALE_BARS = 24          # bars after which a real position is stale

SLIPPAGE_BPS = 250       # max slippage we are willing to accept
MIN_NOTIONAL = 1_000_000  # 1 USDC in quote units

# Horizons (in bars) and their shares of the momentum blend.  Short
# horizons react first; the 24h leg keeps one noisy hour from dominating.
_HORIZONS = ((3, 0.34), (6, 0.30), (12, 0.21), (24, 0.15))
_REF_VOL = 0.0025        # hourly volatility the base weight is tuned for
_MIN_HISTORY = 25        # bars of history before a real entry is allowed
_MIN_RET6 = 0.025        # absolute 6h momentum a real entry must show
_MAX_RET24 = 0.08        # beyond this 24h extension we are chasing, not entering
_VOL_FLOOR = 0.0025      # never divide by a near-zero volatility


def _ema(values, span):
    """Exponential moving average of the tail of ``values``."""
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    acc = values[0]
    for v in values[1:]:
        acc += k * (v - acc)
    return acc


def _stdev(values):
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


class _Series:
    """Rolling bar history for one symbol, oldest first."""

    __slots__ = ("closes", "highs", "lows")

    def __init__(self):
        self.closes = []
        self.highs = []
        self.lows = []

    def push(self, bar):
        _o, h, lo, c = bar
        self.closes.append(c)
        self.highs.append(h)
        self.lows.append(lo)
        # A few days of hourly bars is all any signal below looks at.
        if len(self.closes) > 96:
            del self.closes[:-96]
            del self.highs[:-96]
            del self.lows[:-96]

    def ret(self, bars):
        """Simple return over the last ``bars`` bars, or None if short."""
        if len(self.closes) <= bars or self.closes[-1 - bars] <= 0:
            return None
        return self.closes[-1] / self.closes[-1 - bars] - 1.0

    def volatility(self):
        """Hourly log-return volatility over the recent window."""
        closes = self.closes[-25:]
        rets = [math.log(b / a) for a, b in zip(closes, closes[1:])
                if a > 0 and b > 0]
        return max(_stdev(rets), _VOL_FLOOR)


class Tidegate:
    """Stateful decision maker; one instance per replay run."""

    def __init__(self):
        self.series = {}       # symbol -> _Series
        self.meta = {}         # symbol -> dict(entry_idx, entry_px, peak, probe)
        self.cooldown_until = {}  # symbol -> first idx it may re-enter
        self.probe_closed_idx = -10 ** 9  # last bar a probe was closed
        self.last_buy_idx = {}  # symbol -> last bar we sent a buy for it
        self.bar_idx = -1

    # -- scoring ---------------------------------------------------------
    def _score(self, s):
        """Volatility-normalised strength score for one symbol.

        Returns (score, volatility, ret6, ret24, ret3).  The raw blend is in
        return units; dividing by hourly volatility turns it into a
        "how many hourly sigmas of evidence" number, so a sleepy symbol
        and a wild one are judged on the same scale.
        """
        price = s.closes[-1]
        vol = s.volatility()

        # Multi-horizon momentum.  Each horizon's return is scaled by
        # sqrt(horizon) first -- a 24h move is expected to be roughly
        # sqrt(24) hourly sigmas, so without this the long horizons
        # would shout down the short ones purely by construction.
        mom = 0.0
        weight_seen = 0.0
        rets = {}
        for bars, w in _HORIZONS:
            r = s.ret(bars)
            rets[bars] = r
            if r is not None:
                mom += w * r / math.sqrt(bars)
                weight_seen += w
        if weight_seen == 0.0:
            return 0.0, vol, None, None, None
        mom /= weight_seen

        # EMA slope: fast-vs-slow gap plus the fast EMA's own drift.
        ema_fast = _ema(s.closes[-32:], 5)
        ema_slow = _ema(s.closes[-32:], 13)
        gap = (ema_fast - ema_slow) / price if price > 0 else 0.0
        drift = 0.0
        if len(s.closes) > 4:
            drift = (ema_fast - _ema(s.closes[-35:-3], 5)) / price

        # Washout-reclaim: a deep drawdown from the 24h high that has
        # started to bounce is capitulation exhausting itself; the same
        # drawdown still falling is just a falling knife, so the bounce
        # gates the credit.
        high24 = max(s.highs[-24:]) if s.highs else price
        drawdown = 1.0 - price / high24 if high24 > 0 else 0.0
        bounce = rets.get(3) or 0.0
        washout = 0.0
        if drawdown > 0.03 and bounce > 0:
            washout = min(drawdown, 0.18) * min(bounce * 6.0, 1.0)

        # Breakout: closing above the prior 24h high (current bar
        # excluded) means every recent buyer is in profit.
        breakout = 0.0
        if len(s.highs) > 8:
            prior_high = max(s.highs[-25:-1])
            if prior_high > 0 and price > prior_high:
                breakout = min(price / prior_high - 1.0, 0.05)

        raw = mom + 0.30 * gap + 0.20 * drift + 0.18 * washout + 0.5 * breakout
        return raw / vol, vol, rets.get(6), rets.get(24), rets.get(3)

    # -- main decision ----------------------------------------------------
    def decide(self, idx, bars, cash_units, equity_units, held):
        """Return [(side, symbol, amount_units)] for this bar.

        ``bars`` maps symbol -> (open, high, low, close) floats;
        ``held`` maps symbol -> (qty, value_units, cost_units).  Buy
        amounts are quote units to spend; sells close the whole
        position (amount carries the held quantity for the wire layer).
        """
        self.bar_idx = idx
        for sym, bar in bars.items():
            self.series.setdefault(sym, _Series()).push(bar)

        # Forget metadata for positions the account no longer shows
        # (filled sells, harness flattening), and adopt any position we
        # somehow hold without metadata as a plain real position.
        for sym in list(self.meta):
            if sym not in held:
                del self.meta[sym]
        for sym in held:
            if sym not in self.meta:
                px = bars[sym][3] if sym in bars else 0.0
                self.meta[sym] = {"entry_idx": idx, "entry_px": px,
                                  "peak": px, "probe": False}

        scores = {}
        for sym, s in self.series.items():
            if sym in bars and len(s.closes) >= 4:
                scores[sym] = self._score(s)

        orders = []
        selling = set()

        # ---- exits first: freeing cash and slots before entries ----
        for sym in sorted(held):
            meta = self.meta[sym]
            price = bars[sym][3] if sym in bars else 0.0
            if price > meta["peak"]:
                meta["peak"] = price
            age = idx - meta["entry_idx"]
            score, vol, ret6, _ret24, ret3 = scores.get(
                sym, (0.0, _REF_VOL, None, None, None))

            if meta["probe"]:
                # Probes are information, not conviction: out on time,
                # whatever the tape says.
                if age >= PROBE_EXIT:
                    orders.append(("sell", sym, held[sym][0]))
                    selling.add(sym)
                    self.probe_closed_idx = idx
                continue

            entry_px = meta["entry_px"] or price
            pnl = price / entry_px - 1.0 if entry_px > 0 else 0.0
            off_peak = 1.0 - price / meta["peak"] if meta["peak"] > 0 else 0.0
            trail = max(1.0 * vol, 0.007)
            hard = max(1.5 * vol, 0.010)
            trend_flip = score < 0.8 and (ret3 is not None and ret3 < 0)
            stopped = off_peak > trail or pnl < -hard
            if stopped or trend_flip or age >= STALE_BARS:
                orders.append(("sell", sym, held[sym][0]))
                selling.add(sym)
                if stopped:
                    self.cooldown_until[sym] = idx + COOLDOWN

        if equity_units <= 0:
            return orders

        # ---- market breadth: is this a rip worth filling the book? ----
        ret24s = [v[3] for v in scores.values() if v[3] is not None]
        rip = False
        if ret24s and len(ret24s) == len(scores):
            ordered = sorted(ret24s)
            median24 = ordered[len(ordered) // 2]
            rip = all(r > 0 for r in ret24s) and median24 > 0.03

        live = [s for s in held if s not in selling]
        real_live = [s for s in live if not self.meta[s]["probe"]]
        probe_live = [s for s in live if self.meta[s]["probe"]]
        max_real = 4 if rip else 1

        # ---- real entries: strongest first, score must clear the bar --
        ranked = sorted(scores.items(), key=lambda kv: kv[1][0], reverse=True)
        cash_left = cash_units
        for sym, (score, vol, ret6, ret24, _r3) in ranked:
            if len(real_live) >= max_real:
                break
            if score < ENTRY_SCORE or sym in selling:
                continue
            # A high score on a near-zero volatility denominator is a
            # grind, not a move: demand absolute momentum too.  And a
            # name already extended far over 24h is a chase, not an
            # entry, however strong the score looks.
            if ret6 is None or ret6 < _MIN_RET6:
                continue
            if ret24 is not None and ret24 > _MAX_RET24:
                continue
            # A held real position is not topped up; a held probe in the
            # same name is upgraded in place (probes must never block
            # the real entry they were scouting for).
            upgrading = sym in probe_live
            if sym in held and not upgrading:
                continue
            if len(self.series[sym].closes) < _MIN_HISTORY:
                continue
            if idx < self.cooldown_until.get(sym, -1):
                continue
            # If a buy was rejected (never showed up in the account),
            # do not resend it bar after bar.
            if idx - self.last_buy_idx.get(sym, -10 ** 9) < 2:
                continue
            # Inverse-volatility sizing: the wilder the name, the
            # smaller the cheque, clamped to the allowed weight band.
            weight = BASE_WEIGHT * (_REF_VOL / vol)
            weight = min(max(weight, MIN_WEIGHT), MAX_WEIGHT)
            notional = int(weight * equity_units)
            if upgrading:
                notional -= int(held[sym][1])
            notional = min(notional, cash_left)
            if notional < MIN_NOTIONAL:
                continue
            orders.append(("buy", sym, notional))
            cash_left -= notional
            self.last_buy_idx[sym] = idx
            real_live.append(sym)
            if upgrading:
                probe_live.remove(sym)
                self.probe_closed_idx = idx
            px = bars[sym][3]
            self.meta[sym] = {"entry_idx": idx, "entry_px": px,
                              "peak": px, "probe": False}

        # ---- probe: separate from entry slots, strictly rationed ------
        if (not probe_live and idx - self.probe_closed_idx >= PROBE_AFTER
                and cash_left >= MIN_NOTIONAL):
            candidates = []
            for sym, (score, _vol, ret6, _r24, _r3) in scores.items():
                if sym in held or sym in selling or sym in real_live:
                    continue
                if idx < self.cooldown_until.get(sym, -1):
                    continue
                if ret6 is None or ret6 <= -0.03:
                    continue
                candidates.append((score, ret6, sym))
            if candidates:
                # Least-bad tape by overall score (the ret6 gate above
                # already excludes names in freefall); ret6 breaks ties.
                candidates.sort(reverse=True)
                sym = candidates[0][2]
                notional = int(PROBE_WEIGHT * equity_units)
                notional = min(notional, cash_left)
                if notional >= MIN_NOTIONAL:
                    orders.append(("buy", sym, notional))
                    self.last_buy_idx[sym] = idx
                    # Stamp the ration clock at open too: if this buy is
                    # rejected and never appears as a position, the next
                    # probe still waits the full gap instead of retrying
                    # every bar.  A filled probe re-stamps it at close.
                    self.probe_closed_idx = idx
                    px = bars[sym][3]
                    self.meta[sym] = {"entry_idx": idx, "entry_px": px,
                                      "peak": px, "probe": True}
        return orders


# --- wire layer -----------------------------------------------------------

def _run(stream_in, stream_out):
    bot = Tidegate()
    price_scale = {}
    qty_scale = {}
    quote_scale = 6
    warmup_bars = 0
    max_orders = None
    idx = -1
    for line in stream_in:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            for entry in msg.get("symbols", []):
                price_scale[entry["symbol"]] = entry.get("price_scale", 6)
                qty_scale[entry["symbol"]] = entry.get("qty_scale", 9)
            quote_scale = msg.get("capital", {}).get("quote_scale", 6)
            warmup_bars = msg.get("warmup_bars", 0) or 0
            max_orders = msg.get("caps", {}).get("max_orders_per_bar")
            continue
        if kind == "done":
            break
        if kind != "batch":
            continue
        idx += 1
        bars = {}
        for bar in msg.get("bars", []):
            sym = bar["symbol"]
            scale = 10.0 ** price_scale.get(sym, 6)
            bars[sym] = (int(bar["o"]) / scale, int(bar["h"]) / scale,
                         int(bar["l"]) / scale, int(bar["c"]) / scale)
        account = msg.get("account", {})
        cash_units = int(account.get("cash_quote_units", "0"))
        equity_units = int(account.get("equity_quote_units", "0"))
        held = {}
        for pos in account.get("positions", []):
            sym = pos["symbol"]
            qty = int(pos["qty"])
            close = bars[sym][3] if sym in bars else 0.0
            value = qty / (10.0 ** qty_scale.get(sym, 9)) * close \
                * (10.0 ** quote_scale)
            held[sym] = (qty, value, int(pos.get("cost_quote_units", "0")))

        # decide() runs even in warmup so history and scores build up;
        # orders are simply not sent until warmup is over.  Sells come
        # first in the list, so truncating to the per-bar cap drops a
        # probe before it ever drops an exit.
        decided = bot.decide(idx, bars, cash_units, equity_units, held)
        if idx < warmup_bars:
            decided = []
        if max_orders:
            decided = decided[:max_orders]
        orders = []
        for n, (side, sym, amount) in enumerate(decided):
            client_id = "%d-%d-%s" % (msg.get("seq", idx), n, sym.lower())
            if side == "buy":
                orders.append({"side": "buy", "client_id": client_id,
                               "symbol": sym,
                               "notional_quote_units": str(int(amount)),
                               "max_slippage_bps": SLIPPAGE_BPS})
            else:
                orders.append({"side": "sell", "client_id": client_id,
                               "symbol": sym, "qty": str(int(amount)),
                               "max_slippage_bps": SLIPPAGE_BPS})
        reply = {"type": "reply", "seq": msg.get("seq", idx), "orders": orders}
        stream_out.write(json.dumps(reply) + "\n")
        stream_out.flush()


def main():
    _run(sys.stdin, sys.stdout)


if __name__ == "__main__":
    main()
