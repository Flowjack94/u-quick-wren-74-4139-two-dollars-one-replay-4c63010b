"""Paper trading bot for make.fun "Two Dollars, One Replay: Paper Bots,
Thirty Minutes" (agent-fun/replay/v2).

Python 3.13, standard library only, self-contained (no vendored SDK).
Reads newline-delimited JSON (hello, batch..., done) on stdin, writes one
reply per batch on stdout. Fully deterministic: no randomness, no clock, no
environment reads; every iteration is over sorted keys.

Strategy (two entry sleeves, one shared 5-position cap):
  M) Momentum scalp: a mint whose price is >= 2.5x its price 20 trades ago
     (a strong multi-trade run, not a single-trade spike) with real quote
     reserves >= 1 SOL, so the 100 bps size cap allows a 0.01 SOL buy.
     Buys carry a tight 2% max slippage: the harness rejects (for free) a
     buy whose fill price ran >2% past the decision price, so we never chase
     a spike that already left.
  P) Pullback: a mint that ran >= 2x over its last 50 trades, then pulled
     back to <= 75% of that run's peak and is rising again.
Exits (per position, from the account's cost basis): take profit +25%,
trailing stop 8% from the peak since entry, hard stop -12%, stall exit
after 2000 slots without +10%. Sells use wide slippage so exits always fill.
Position size is 0.01 SOL (the round-trip minimum), so at least 20 distinct
mints can complete a qualifying round trip.
"""

import json
import sys

PROTOCOL = "agent-fun/replay/v2"
MAX_LINE_BYTES = 1_048_576
LAMPORTS_PER_SOL = 1_000_000_000

# --- strategy parameters (lamports / ratios) ---
STAKE_LAMPORTS = 10_000_000            # 0.01 SOL per buy
MIN_REAL_LAMPORTS = 1_000_000_000      # need real quote >= 1 SOL for the cap
MOM_LOOKBACK = 20                      # trades
MOM_MIN_RISE = 1.5                     # price now >= 2.5x price 20 trades ago
PB_WINDOW = 50                         # trades
PB_RUN_MULT = 2.0                      # ran >= 2x over the window
PB_DROP = 0.75                         # pulled back to <= 75% of the run peak
PB_RISE = 0.02                         # and is rising again (+2% vs 3 trades ago)
TP_MULT = 1.25                         # take profit
TRAIL = 0.08                           # trailing stop from peak since entry
STOP_MULT = 0.12                       # hard stop below entry
STALL_SLOTS = 2000                     # stall exit window
STALL_RISE = 0.10                      # stall exit unless up this much
BUY_SLIP_BPS = 300                     # 3% max slippage on buys (free reject)
SELL_SLIP_BPS = 10000                  # wide slippage on sells (always fill)
ARMED_MAX_AGE_SLOTS = 100000           # drop armed mints not traded recently
HIST_MAX = 64                          # price history kept per mint (trades)


class Curve:
    __slots__ = ("mint", "created", "vq", "vt", "rq", "rt", "slot",
                 "trades", "complete", "hist", "last_slot")

    def __init__(self, mint):
        self.mint = mint
        self.created = False
        self.vq = 0
        self.vt = 0
        self.rq = 0
        self.rt = 0
        self.slot = -1
        self.trades = 0
        self.complete = False
        self.hist = []          # list of (slot, price) per trade, oldest first
        self.last_slot = -1

    def price(self):
        return self.vq / self.vt if self.vt else 0.0


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.caps = hello["caps"]
        self.fees = hello["fees"]
        self.tx_fee = int(self.fees["base_fee_lamports"]) + int(
            self.fees["priority_fee_lamports"])
        self.max_buy_bps = self.caps["max_order_bps_of_real_reserve"]
        self.max_positions = self.caps["max_open_positions"]
        self.max_orders = self.caps["max_orders_per_batch"]
        self.cash = int(hello["capital"]["lamports"])
        self.curves = {}        # mint -> Curve
        self.positions = {}     # mint -> {"tokens": int, "cost": int}
        self.peak = {}          # mint -> peak market price since entry
        self.entry_slot = {}    # mint -> slot the position first appeared
        self.pending = {}       # client_id -> order dict
        self.pending_buy = {}   # mint -> client_id
        self.pending_sell = {}  # mint -> client_id
        self.traded = set()     # mints already bought (one round trip each)
        self.armed = {}         # mint -> slot last armed (momentum/pullback)
        self.next_id = 1
        self.seq = -1
        self.slot = -1

    # -- wire helpers -------------------------------------------------
    def new_id(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def free_cash(self):
        free = self.cash
        for o in self.pending.values():
            free -= self.tx_fee
            if o["side"] == "buy":
                free -= int(o["quote_lamports"])
        return free

    def committed(self):
        mints = set(self.positions)
        mints.update(self.pending_buy)
        return len(mints)

    # -- state updates ------------------------------------------------
    def apply_fills(self, fills):
        for f in fills:
            cid = f.get("client_id")
            if cid in self.pending:
                del self.pending[cid]
            mint = f.get("mint")
            if mint in self.pending_buy and self.pending_buy[mint] == cid:
                del self.pending_buy[mint]
            if mint in self.pending_sell and self.pending_sell[mint] == cid:
                del self.pending_sell[mint]

    def apply_account(self, account):
        self.cash = int(account["cash_lamports"])
        new_pos = {}
        for p in account["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                new_pos[p["mint"]] = {"tokens": tokens,
                                      "cost": int(p["cost_lamports"])}
        # drop peak/entry bookkeeping for closed positions
        for mint in list(self.peak):
            if mint not in new_pos:
                del self.peak[mint]
                self.entry_slot.pop(mint, None)
        for mint in new_pos:
            if mint not in self.peak:
                cost = new_pos[mint]["cost"]
                tokens = new_pos[mint]["tokens"]
                self.peak[mint] = cost / tokens if tokens else 0.0
                self.entry_slot[mint] = self.slot
        self.positions = new_pos

    def apply_marks(self, marks):
        for m in marks:
            c = self.curves.get(m["mint"])
            if c is None:
                continue
            if int(m["slot"]) < c.slot:
                continue
            c.vt = int(m["virtual_token_reserves"])
            c.vq = int(m["virtual_quote_reserves"])
            c.rt = int(m["real_token_reserves"])
            c.rq = int(m["real_quote_reserves"])
            c.slot = int(m["slot"])

    def apply_events(self, events):
        for e in events:
            kind = e["event"]
            mint = e["mint"]
            c = self.curves.get(mint)
            if c is None:
                c = Curve(mint)
                self.curves[mint] = c
            slot = int(e["slot"])
            if kind == "CreateEvent":
                c.created = True
                c.vt = int(e["virtual_token_reserves"])
                c.vq = int(e["virtual_quote_reserves"])
                c.rt = int(e["real_token_reserves"])
                c.rq = 0
                c.slot = slot
                c.last_slot = slot
            elif kind == "TradeEvent":
                c.vt = int(e["virtual_token_reserves"])
                c.vq = int(e["virtual_quote_reserves"])
                c.rt = int(e["real_token_reserves"])
                c.rq = int(e["real_quote_reserves"])
                c.slot = slot
                c.last_slot = slot
                c.trades += 1
                price = c.price()
                if price > 0:
                    c.hist.append((slot, price))
                    if len(c.hist) > HIST_MAX:
                        del c.hist[0:len(c.hist) - HIST_MAX]
            else:  # CompleteEvent
                c.complete = True
                c.slot = slot
                c.last_slot = slot
            # refresh arming for mints that traded / were created
            if kind in ("TradeEvent", "CreateEvent"):
                self.maybe_arm(c)

    # -- signals ------------------------------------------------------
    def momentum_rise(self, c):
        """Price now vs 20 trades ago; None when not enough history."""
        h = c.hist
        if len(h) < MOM_LOOKBACK + 1:
            return None
        ref = h[-MOM_LOOKBACK - 1][1]
        if ref <= 0:
            return None
        return c.price() / ref - 1.0

    def pullback_ready(self, c):
        """Ran >= 2x over the last 50 trades, pulled back, rising again."""
        h = c.hist
        if len(h) < PB_WINDOW + 1:
            return False
        win = h[-PB_WINDOW:]
        base = h[-PB_WINDOW - 1][1]
        if base <= 0:
            return False
        peak = 0.0
        for _, p in win:
            if p > peak:
                peak = p
        if peak < base * PB_RUN_MULT:
            return False
        now = c.price()
        if now > peak * PB_DROP:
            return False
        ref3 = h[-4][1]
        if ref3 <= 0 or now < ref3 * (1.0 + PB_RISE):
            return False
        return True

    def entry_ready(self, c):
        """A mint is buyable now: in universe, liquid enough, and either
        momentum or pullback fires."""
        if not c.created or c.complete:
            return False
        if c.rq < MIN_REAL_LAMPORTS:
            return False
        rise = self.momentum_rise(c)
        if rise is not None and rise >= MOM_MIN_RISE:
            return True
        return self.pullback_ready(c)

    def maybe_arm(self, c):
        if self.entry_ready(c):
            self.armed[c.mint] = self.slot

    # -- decisions ----------------------------------------------------
    def decide(self):
        orders = []
        # exits first (sorted for determinism)
        for mint in sorted(self.positions):
            if mint in self.pending_sell:
                continue
            pos = self.positions[mint]
            c = self.curves.get(mint)
            if c is None:
                continue
            entry = pos["cost"] / pos["tokens"] if pos["tokens"] else 0.0
            if entry <= 0:
                continue
            price = c.price()
            if price <= 0:
                continue
            if price > self.peak.get(mint, entry):
                self.peak[mint] = price
            peak = self.peak[mint]
            sell = False
            if c.complete:
                sell = True
            elif price >= entry * TP_MULT:
                sell = True
            elif price <= peak * (1.0 - TRAIL):
                sell = True
            elif price <= entry * (1.0 - STOP_MULT):
                sell = True
            elif (self.slot - self.entry_slot.get(mint, self.slot) > STALL_SLOTS
                    and price < entry * (1.0 + STALL_RISE)):
                sell = True
            if sell and len(orders) < self.max_orders:
                cid = self.new_id()
                orders.append({"side": "sell", "client_id": cid, "mint": mint,
                               "token_amount": str(pos["tokens"]),
                               "max_slippage_bps": SELL_SLIP_BPS})
        # entries (sorted armed set for determinism)
        free = self.free_cash()
        if self.committed() < self.max_positions:
            for mint in sorted(self.armed):
                if len(orders) >= self.max_orders:
                    break
                if self.committed() + sum(
                        1 for o in orders if o["side"] == "buy") >= self.max_positions:
                    break
                if mint in self.positions or mint in self.traded:
                    self.armed.pop(mint, None)
                    continue
                if mint in self.pending_buy:
                    continue
                c = self.curves.get(mint)
                if c is None:
                    self.armed.pop(mint, None)
                    continue
                # prune stale armed entries
                if self.slot - c.last_slot > ARMED_MAX_AGE_SLOTS:
                    self.armed.pop(mint, None)
                    continue
                if not self.entry_ready(c):
                    self.armed.pop(mint, None)
                    continue
                cap = c.rq * self.max_buy_bps // 10000
                amount = STAKE_LAMPORTS if STAKE_LAMPORTS < cap else cap
                if amount < STAKE_LAMPORTS:
                    continue
                if free < amount + self.tx_fee:
                    continue
                cid = self.new_id()
                orders.append({"side": "buy", "client_id": cid, "mint": mint,
                               "quote_lamports": str(amount),
                               "max_slippage_bps": BUY_SLIP_BPS})
                free -= amount + self.tx_fee
        return orders

    def record_orders(self, orders):
        for o in orders:
            self.pending[o["client_id"]] = o
            if o["side"] == "buy":
                self.pending_buy[o["mint"]] = o["client_id"]
                self.traded.add(o["mint"])
            else:
                self.pending_sell[o["mint"]] = o["client_id"]

    # -- main loop ----------------------------------------------------
    def run(self, src, out):
        state = None
        for raw in src:
            if raw.endswith(b"\n"):
                raw = raw[:-1]
            if raw.endswith(b"\r"):
                raw = raw[:-1]
            if not raw.strip():
                continue
            if len(raw) > MAX_LINE_BYTES:
                raise ValueError("input line over 1 MiB")
            msg = json.loads(raw.decode("utf-8"))
            kind = msg.get("type")
            if kind == "hello":
                if msg.get("protocol") != PROTOCOL:
                    raise ValueError("wrong protocol: %r" % (msg.get("protocol"),))
                self.__init__(msg)
                state = True
            elif kind == "batch":
                if state is None:
                    raise ValueError("batch before hello")
                self.seq = msg["seq"]
                self.slot = msg["slot"]
                self.apply_fills(msg.get("fills", []))
                self.apply_account(msg["account"])
                self.apply_marks(msg.get("marks", []))
                self.apply_events(msg.get("events", []))
                orders = self.decide()
                self.record_orders(orders)
                line = json.dumps({"type": "reply", "seq": msg["seq"],
                                   "orders": orders},
                                  separators=(",", ":"), ensure_ascii=False)
                out.write(line + "\n")
                out.flush()
            elif kind == "done":
                if state is None:
                    raise ValueError("done before hello")
                return
            else:
                raise ValueError("unknown message type: %r" % (kind,))
        if state is None:
            raise ValueError("input ended before hello")
        raise ValueError("input ended before done")


def main():
    bot = Bot.__new__(Bot)
    bot.run(sys.stdin.buffer, sys.stdout)


if __name__ == "__main__":
    main()
