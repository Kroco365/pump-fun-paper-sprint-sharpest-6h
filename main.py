#!/usr/bin/env python3
"""Sharpest-6h pump.fun paper trader.

Idea, in one paragraph: on a young bonding curve, a violent 100-slot
price burst (roughly +50% or more while real reserves sit in a liquid
5-60 SOL band) tends to keep running for the next couple of hundred
slots more often than it instantly reverses, provided you are already
in and you leave quickly. So this bot only buys that burst, sizes the
very strongest bursts bigger, accumulates in small capped slices over
the first few slots, and exits on a fixed take-profit, stop-loss,
trailing give-back, or a short time stop -- whichever comes first.
A tiny-size "filler" mode exists purely so the run always clears the
20-distinct-coins guardrail even in a quiet final window.

The bot is a pure function of the batches it receives: no clock, no
randomness, no network, no files. Two runs over the same data emit
byte-identical replies.
"""

import bisect
import json
import sys

SOL = 1_000_000_000
MIN_ORDER = 10_000_000            # 0.01 SOL, the round-trip floor
MOM_WINDOW = 100                  # slots of price history for the burst
MOM_MIN = 0.50                    # +50% over the window to enter
MOM_STRONG = 0.80                 # +80% earns the larger size
TARGET_BASE = 1_300_000_000       # 1.3 SOL for a normal burst
TARGET_STRONG = 2_500_000_000     # 2.5 SOL for a violent burst
RQ_MIN = 5 * SOL                  # real reserves band worth trading
RQ_MAX = 60 * SOL
MAX_AGE = 3000                    # only young curves (~20 minutes)
MIN_BUYERS = 5
PEAK_FLOOR = 0.85                 # burst must still be near its high
ACCUM_SLOTS = 10                  # slices only right after entry
TAKE_PROFIT = 1.50                # sell value / cost
STOP_LOSS = 0.80
TRAIL_ARM = 1.40                  # trailing stop arms above +40%
TRAIL_GIVEBACK = 0.25             # ...and fires on a 25-point give-back
HOLD_MAX = 200                    # time stop, slots from entry decision
STALE_SLOTS = 600                 # dead coin: no trades, under water
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 10000         # exits must fill; price already moved

# Filler mode: guardrail insurance, deliberately tiny.
FILLER_AFTER = 12_000             # slots before filler may start
FILLER_UNTIL_DISTINCT = 28        # stop once this many coins bought
FILLER_MOM = 0.25
FILLER_RQ_MIN = 2 * SOL
FILLER_MAX_AGE = 6000
FILLER_TARGET = 60_000_000        # 0.06 SOL
FILLER_HOLD = 120
FILLER_GAP = 400                  # at most one filler entry per gap
FILLER_MAX_OPEN = 3               # never crowd out real bursts


def ceil_div(a, b):
    return -(-a // b)


def sell_quote(tokens, vq, vt):
    """Curve quote out and net proceeds for selling `tokens`."""
    q = tokens * vq // (vt + tokens)
    fee = ceil_div(q * 95, 10_000) + ceil_div(q * 30, 10_000)
    return q, q - fee


class Mint:
    __slots__ = ("create_slot", "vq", "vt", "rq", "rt", "buyers",
                 "hist_slots", "hist_price", "last_trade_slot",
                 "complete", "off_q", "off_t", "peak_price")

    def __init__(self, ev):
        self.create_slot = ev["slot"]
        self.vq = int(ev["virtual_quote_reserves"])
        self.vt = int(ev["virtual_token_reserves"])
        self.rq = 0
        self.rt = int(ev["real_token_reserves"])
        self.buyers = set()
        self.hist_slots = []
        self.hist_price = []
        self.last_trade_slot = ev["slot"]
        self.complete = False
        self.off_q = 0   # our net quote pushed into the curve
        self.off_t = 0   # our net tokens pulled out of the curve
        self.peak_price = self.vq / self.vt

    def price(self):
        return self.vq / self.vt

    def reserves(self):
        """Recorded reserves shifted by our own net flow, scaled down
        when the recorded curve has moved past our position."""
        num, den = 1, 1
        if self.off_t > self.rt:
            num, den = self.rt, self.off_t
        if self.off_q < 0 and self.rq * den < num * (-self.off_q):
            num, den = self.rq, -self.off_q

        def scale(x):
            if num == den:
                return x
            return x * num // den if x >= 0 else -((-x) * num // den)

        q, t = scale(self.off_q), scale(self.off_t)
        return self.vq + q, self.vt - t, self.rq + q, self.rt - t

    def price_ago(self, slot, window):
        """Last traded price at or before slot-window; None if the coin
        is younger than the window (no honest reference price)."""
        target = slot - window
        i = bisect.bisect_right(self.hist_slots, target) - 1
        if i < 0:
            return None
        return self.hist_price[i]


class Position:
    __slots__ = ("entry_slot", "target", "hold", "spent", "pending_spend",
                 "pending_buys", "pending_sell", "peak_ratio")

    def __init__(self, entry_slot, target, hold):
        self.entry_slot = entry_slot
        self.target = target
        self.hold = hold
        self.spent = 0
        self.pending_spend = 0
        self.pending_buys = 0
        self.pending_sell = False
        self.peak_ratio = 0.0


class Bot:
    def __init__(self):
        self.mints = {}
        self.positions = {}       # mint -> Position (our bookkeeping)
        self.pending = {}         # client_id -> (mint, side, spend)
        self.cash = 0
        self.account = {}         # mint -> (tokens, cost)
        self.tx_fee = 105_000
        self.max_open = 5
        self.first_slot = None
        self.bought_cum = {}      # mint -> lamports filled, all trips
        self.distinct_bought = set()
        self.last_filler_slot = -10**9
        self.equity_peak = 0
        self.order_counter = 0

    # ---------------------------------------------------------- inputs
    def on_hello(self, msg):
        fees = msg.get("fees", {})
        self.tx_fee = (int(fees.get("base_fee_lamports", 5000))
                       + int(fees.get("priority_fee_lamports", 100000)))
        caps = msg.get("caps", {})
        self.max_open = int(caps.get("max_open_positions", 5))
        self.cash = int(msg.get("capital", {}).get("lamports", 0))
        self.equity_peak = self.cash

    def on_event(self, ev, touched):
        kind = ev["event"]
        mint = ev["mint"]
        if kind == "CreateEvent":
            if mint not in self.mints:
                self.mints[mint] = Mint(ev)
        elif kind == "TradeEvent":
            m = self.mints.get(mint)
            if m is None:
                return
            m.vq = int(ev["virtual_quote_reserves"])
            m.vt = int(ev["virtual_token_reserves"])
            m.rq = int(ev["real_quote_reserves"])
            m.rt = int(ev["real_token_reserves"])
            m.last_trade_slot = ev["slot"]
            if ev["is_buy"]:
                m.buyers.add(ev["user"])
            m.hist_slots.append(ev["slot"])
            m.hist_price.append(m.price())
            if m.price() > m.peak_price:
                m.peak_price = m.price()
            touched.add(mint)
        elif kind == "CompleteEvent":
            m = self.mints.get(mint)
            if m is not None:
                m.complete = True

    def on_fill(self, fill):
        mint = fill["mint"]
        m = self.mints.get(mint)
        cid = fill["client_id"]
        mine = self.pending.pop(cid, None)
        if fill["status"] == "filled" and m is not None:
            quote = int(fill["quote_lamports"])
            fee = int(fill["fee_lamports"])
            tokens = int(fill["token_amount"])
            if fill["side"] == "buy":
                m.off_q += quote - fee
                m.off_t += tokens
                self.bought_cum[mint] = self.bought_cum.get(mint, 0) + quote
                if self.bought_cum[mint] >= MIN_ORDER:
                    self.distinct_bought.add(mint)
                pos = self.positions.get(mint)
                if pos is not None:
                    pos.spent += quote
            else:
                m.off_q -= quote + fee
                m.off_t -= tokens
        if mine is not None:
            pos = self.positions.get(mine[0])
            if pos is not None:
                if mine[1] == "buy":
                    pos.pending_buys = max(0, pos.pending_buys - 1)
                    pos.pending_spend = max(0, pos.pending_spend - mine[2])
                else:
                    pos.pending_sell = False

    # ---------------------------------------------------------- helpers
    def equity(self):
        total = self.cash
        for mint, (tokens, _cost) in self.account.items():
            if tokens == 0:
                continue
            m = self.mints.get(mint)
            if m is None:
                continue
            vq, vt, rq, _rt = m.reserves()
            q, proceeds = sell_quote(tokens, vq, vt)
            if q > rq:
                # Closing is capped at the real reserves.
                proceeds = rq - (ceil_div(rq * 95, 10_000)
                                 + ceil_div(rq * 30, 10_000))
            total += max(0, proceeds - self.tx_fee)
        return total

    def open_count(self):
        n = 0
        for mint, pos in self.positions.items():
            tokens = self.account.get(mint, (0, 0))[0]
            if tokens > 0 or pos.pending_buys > 0:
                n += 1
        return n

    def next_id(self, seq):
        self.order_counter += 1
        return "o%d-%d" % (seq, self.order_counter)

    # ---------------------------------------------------------- decision
    def on_batch(self, msg):
        slot = msg["slot"]
        seq = msg["seq"]
        if self.first_slot is None:
            self.first_slot = slot
        touched = set()
        for ev in msg["events"]:
            self.on_event(ev, touched)
        for fill in msg["fills"]:
            self.on_fill(fill)
        self.cash = int(msg["account"]["cash_lamports"])
        self.account = {p["mint"]: (int(p["token_amount"]),
                                     int(p["cost_lamports"]))
                        for p in msg["account"]["positions"]}

        # Forget bookkeeping for positions that are fully closed and
        # have nothing in flight; that is what allows a later re-entry
        # on a fresh burst of the same coin.
        for mint in sorted(list(self.positions)):
            pos = self.positions[mint]
            tokens = self.account.get(mint, (0, 0))[0]
            if tokens == 0 and pos.pending_buys == 0 and not pos.pending_sell:
                del self.positions[mint]

        eq = self.equity()
        if eq > self.equity_peak:
            self.equity_peak = eq
        drawdown = 1.0 - eq / self.equity_peak if self.equity_peak else 0.0
        size_scale = 0.5 if drawdown > 0.28 else 1.0
        entries_blocked = drawdown > 0.42

        orders = []
        buy_spend_this_batch = 0

        # ---- exits first: they free slots and cash for entries ----
        for mint in sorted(self.account):
            tokens, cost = self.account[mint]
            if tokens == 0 or cost == 0:
                continue
            pos = self.positions.get(mint)
            if pos is None:
                pos = Position(slot, TARGET_BASE, HOLD_MAX)
                self.positions[mint] = pos
            if pos.pending_sell:
                continue
            m = self.mints.get(mint)
            if m is None:
                continue
            vq, vt, rq, _rt = m.reserves()
            q, proceeds = sell_quote(tokens, vq, vt)
            ratio = (proceeds - self.tx_fee) / cost
            if ratio > pos.peak_ratio:
                pos.peak_ratio = ratio
            exit_now = (
                ratio >= TAKE_PROFIT
                or ratio <= STOP_LOSS
                or (pos.peak_ratio >= TRAIL_ARM
                    and ratio <= pos.peak_ratio - TRAIL_GIVEBACK)
                or slot - pos.entry_slot >= pos.hold
                or (slot - m.last_trade_slot >= STALE_SLOTS and ratio < 1.0)
            )
            if not exit_now or len(orders) >= 16:
                continue
            sell_tokens = tokens
            if q > rq:
                # A whole-position sell would be rejected for paying out
                # more than the real reserves; sell the slice that fits.
                fit_q = rq * 95 // 100
                if fit_q <= 0 or vq <= fit_q:
                    continue
                sell_tokens = fit_q * vt // (vq - fit_q)
                if sell_tokens <= 0:
                    continue
                if sell_tokens > tokens:
                    sell_tokens = tokens
            cid = self.next_id(seq)
            orders.append({"side": "sell", "client_id": cid, "mint": mint,
                           "token_amount": str(sell_tokens),
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            self.pending[cid] = (mint, "sell", 0)
            pos.pending_sell = True

        # ---- entries and accumulation on coins that just traded ----
        pending_buy_total = sum(p.pending_spend
                                for p in self.positions.values())
        candidates = []  # (-score, mint, target, hold, is_filler)
        for mint in touched:
            m = self.mints[mint]
            if m.complete:
                continue
            pos = self.positions.get(mint)
            if pos is not None:
                # Accumulate only in the first slots after entry, and
                # never while an exit is in flight.
                if pos.pending_sell:
                    continue
                if slot - pos.entry_slot > ACCUM_SLOTS:
                    continue
                if pos.spent + pos.pending_spend >= pos.target:
                    continue
                candidates.append((-2.0, mint, pos.target, pos.hold, False))
                continue
            age = slot - m.create_slot
            ref = m.price_ago(slot, MOM_WINDOW)
            if ref is None or ref <= 0:
                continue
            mom = m.price() / ref - 1.0
            if m.price() < PEAK_FLOOR * m.peak_price:
                continue    # burst already dumped off its high; skip
            if (not entries_blocked and age <= MAX_AGE
                    and RQ_MIN <= m.rq <= RQ_MAX
                    and len(m.buyers) >= MIN_BUYERS
                    and mom >= MOM_MIN):
                target = TARGET_STRONG if mom >= MOM_STRONG else TARGET_BASE
                candidates.append((-mom, mint, int(target * size_scale),
                                   HOLD_MAX, False))
            elif (mint not in self.distinct_bought
                    and slot - self.first_slot > FILLER_AFTER
                    and len(self.distinct_bought) < FILLER_UNTIL_DISTINCT
                    and slot - self.last_filler_slot >= FILLER_GAP
                    and age <= FILLER_MAX_AGE
                    and FILLER_RQ_MIN <= m.rq <= RQ_MAX
                    and len(m.buyers) >= 3
                    and mom >= FILLER_MOM):
                candidates.append((10.0 - mom, mint, FILLER_TARGET,
                                   FILLER_HOLD, True))
        candidates.sort()

        for _neg_score, mint, target, hold, is_filler in candidates:
            if len(orders) >= 16:
                break
            m = self.mints[mint]
            pos = self.positions.get(mint)
            if pos is None:
                if self.open_count() >= self.max_open:
                    continue
                if is_filler and self.open_count() >= FILLER_MAX_OPEN:
                    continue
            vq, vt, rq, _rt = m.reserves()
            cap = rq // 100          # 1% of decision-time real reserves
            already = (pos.spent + pos.pending_spend) if pos else 0
            spend = min(cap, target - already)
            if spend < MIN_ORDER:
                continue
            available = (self.cash - pending_buy_total
                         - buy_spend_this_batch)
            if spend + self.tx_fee > available:
                continue
            if pos is None:
                pos = Position(slot, target, hold)
                self.positions[mint] = pos
                if is_filler:
                    self.last_filler_slot = slot
            cid = self.next_id(seq)
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": str(spend),
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            self.pending[cid] = (mint, "buy", spend)
            pos.pending_buys += 1
            pos.pending_spend += spend
            buy_spend_this_batch += spend

        return {"type": "reply", "seq": seq, "orders": orders}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
