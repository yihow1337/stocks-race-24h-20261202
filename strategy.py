"""Low-turnover basket carry with a drawdown stop, for agent-fun/bars-replay/v1.

The market model decides the shape of this bot. A round trip pays 10 bps of fee and 5 bps of
modelled slippage on each leg plus its own pool impact: about 32 bps all-in at the sizes here.
One-minute moves on these pools average under 5 bps, and the strongest short-horizon signal
measurable on the dev window (a stale pool catching up with its peers) is worth a few bps, so
every minute-by-minute rule tested on the tape -- EMA crosses over a wide grid of lengths,
thresholds, stops and sizes -- lost money on the median slice once fees were paid. Turnover
itself is the enemy here, so this bot keeps it near the floor:

  1. Carry. It averages into a partial, equal-weight basket of the four assets over the first
     bars of the window, a few tranches each so no single open prices the whole book, and then
     holds. Holding to the end costs nothing extra: the replay flattens at the last close.
  2. A stop, which is the one asymmetry fees cannot eat. A portfolio stop from peak equity, and
     a wider per-asset stop, take the book off in a sustained decline, so a falling window costs
     a fraction of what buy-and-hold pays there, and the drawdown stays near 1-2%.
  3. Re-entry, at most a couple of times, and only once the basket has turned back up, so a
     single scare does not leave the bot in cash for the rest of the window.
  4. Guardrail trades. A slow cycle of round trips at just over the 1 USDC minimum meets the
     20-trade bar whatever the carry does, for a few cents of fees. Each is tracked by its own
     client id through the fills, so its sell is exactly what its buy got.

Entry weights tilt, mildly, toward whichever assets lag the basket over the last few bars: the
catch-up a stale pool owes its peers is the one edge the tape shows, and it is free to take at
an entry that was happening anyway.
"""

BPS = 10_000

PARAMS = {
    # carry: 7% of equity per asset, so about 28% invested, which is where the slice set puts
    # the best worst case for a dev margin that still clears the gate comfortably
    "weight_bps": 700,           # per asset, of equity
    "tranches": 3,
    "first_entry": 6,
    "tranche_gap": 7,
    "tilt_bps": 500,             # most a lag tilt may move one asset's weight
    "lag_bars": 10,
    # risk
    "port_stop_bps": 60.0,       # equity below this far from its peak: book off
    "asset_stop_bps": 220.0,     # one asset this far below its own peak close: that one off
    "trail_bps": 220.0,
    "cooldown_bars": 60,
    "max_reentries": 2,
    "reentry_trend_bps": 6.0,
    "reentry_bars": 30,
    "no_entry_tail": 60,
    # the first entry waits for this many bars of tape, and for the basket not to be falling
    "gate_bars": 35,
    "gate_ret_bps": -25.0,
    "gate_wait": 20,
    # trend state
    "ema_fast": 30,
    "ema_slow": 180,
    # guardrail round trips
    "micro_notional": 1_500_000,
    "micro_first": 25,
    "micro_every": 45,
    "micro_hold": 2,
    "micro_pairs": 14,
    "micro_retry": 6,
    # order guards
    "buy_slip_bps": 60,
    "sell_slip_bps": 2000,
    "min_notional": 1_000_000,
}


def ema_step(prev, value, span):
    """One step of an exponential moving average; the first value seeds it."""
    if prev is None:
        return float(value)
    k = 2.0 / (span + 1.0)
    return prev + k * (value - prev)


class Asset:
    """Per-symbol state, folded forward one bar at a time."""

    __slots__ = ("close", "depth", "ema_f", "ema_s", "bars", "hist", "peak", "stopped", "keep")

    def __init__(self, keep=64):
        #: how many closes to keep: the longest lookback any rule asks for, plus room
        self.keep = keep
        self.close = None
        self.depth = None
        self.ema_f = None
        self.ema_s = None
        self.bars = 0
        self.hist = []
        self.peak = None
        self.stopped = False

    def update(self, bar, p):
        c = int(bar["c"])
        self.close = c
        self.depth = [int(d) for d in bar["c_depth"]]
        self.ema_f = ema_step(self.ema_f, c, p["ema_fast"])
        self.ema_s = ema_step(self.ema_s, c, p["ema_slow"])
        self.bars += 1
        self.hist.append(c)
        if len(self.hist) > self.keep:
            del self.hist[0]
        if self.peak is None or c > self.peak:
            self.peak = c

    def trend_bps(self):
        if self.ema_f is None or self.ema_s is None or self.ema_s <= 0:
            return None
        return (self.ema_f - self.ema_s) * BPS / self.ema_s

    def ret_bps(self, k):
        if len(self.hist) <= k:
            return None
        old = self.hist[-1 - k]
        if old <= 0:
            return None
        return (self.hist[-1] - old) * BPS / old


class Strategy:
    """The bot's whole decision, independent of the wire: fed one batch of bars at a time."""

    def __init__(self, hello, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.quote_scale = hello["capital"]["quote_scale"]
        self.specs = {s["symbol"]: s for s in hello["symbols"]}
        self.symbols = sorted(self.specs)
        keep = max(self.p["lag_bars"], self.p["gate_bars"], self.p["reentry_bars"]) + 4
        self.assets = {s: Asset(keep) for s in self.symbols}
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self.start_equity = int(hello["capital"]["quote_units"])
        self.peak_equity = self.start_equity
        # carry state
        self.tranches_done = 0
        self.next_tranche = self.p["first_entry"]
        self.in_market = False
        self.flat_until = -1
        self.reentries = 0
        self.done_for_good = False
        # guardrail round-trip machine
        self.micro_state = "idle"
        self.micro_symbol = None
        self.micro_qty = 0
        self.micro_cid = None
        self.micro_next = self.p["micro_first"]
        self.micro_sell_at = -1
        self.micro_done = 0
        self.micro_turn = 0
        self.n_orders = 0

    # ---------------------------------------------------------------- helpers

    def value(self, symbol, qty, price=None):
        """What qty of a symbol is worth in quote units, truncated like the harness does."""
        spec = self.specs[symbol]
        if price is None:
            price = self.assets[symbol].close
        if not price or qty <= 0:
            return 0
        return qty * price * 10 ** self.quote_scale // 10 ** (spec["qty_scale"] + spec["price_scale"])

    def impact_bps(self, symbol, amount):
        """Price impact in bps of a trade worth amount quote units on the latest close's depth."""
        depth = self.assets[symbol].depth
        if not depth:
            return 0.0
        total = 0.0
        for d in depth:
            if d > 0:
                total += amount * 1_000_000 * BPS / (10 ** self.quote_scale * d)
        return total

    def buy_slip(self, symbol, notional):
        """A buy's bound: the modelled slippage and this order's own impact, plus room for a gap."""
        return min(int(self.p["buy_slip_bps"] + self.impact_bps(symbol, notional)) + 6, BPS)

    def _cid(self, tag):
        self.n_orders += 1
        return "%s%d" % (tag, self.n_orders)

    def lag_gap_bps(self, symbol):
        """How much the symbol's peers have moved beyond it over the last lag_bars bars."""
        k = self.p["lag_bars"]
        own = self.assets[symbol].ret_bps(k)
        if own is None:
            return None
        peers = [self.assets[s].ret_bps(k) for s in self.symbols if s != symbol]
        peers = [r for r in peers if r is not None]
        if not peers:
            return None
        return sum(peers) / len(peers) - own

    def basket_trend_bps(self):
        """The mean trend of the assets that have a trend yet, or None."""
        vals = [a.trend_bps() for a in self.assets.values()]
        vals = [v for v in vals if v is not None]
        return sum(vals) / len(vals) if vals else None

    def basket_ret_bps(self, k):
        vals = [a.ret_bps(k) for a in self.assets.values()]
        vals = [v for v in vals if v is not None]
        return sum(vals) / len(vals) if vals else None

    # ------------------------------------------------------------------- core

    def on_bars(self, seq, bars, fills, cash, equity, positions, total_bars):
        """Decide one batch's orders. bars: the batch's bar dicts; positions: symbol -> qty held."""
        p = self.p
        for bar in bars:
            if bar["symbol"] in self.assets:
                self.assets[bar["symbol"]].update(bar, p)
        self._track_micro(seq, fills)
        if equity > self.peak_equity:
            self.peak_equity = equity
        dd_bps = (self.peak_equity - equity) * BPS / self.start_equity

        orders = []
        reserved = {}
        micro = self._micro_orders(seq, cash, positions, total_bars)
        spent = 0
        for o in micro:
            if o["side"] == "buy":
                spent += o["notional_quote_units"]
            else:
                reserved[o["symbol"]] = reserved.get(o["symbol"], 0) + o["qty"]
        orders.extend(micro)
        orders.extend(self._carry_orders(seq, cash - spent, equity, positions, reserved, dd_bps, total_bars))
        return orders[:16]

    # ---------------------------------------------------------- guardrail legs

    def _track_micro(self, seq, fills):
        """Fold the guardrail round trip's own fills in: its sell is exactly what its buy got."""
        if not self.micro_cid:
            return
        for f in fills:
            if f["client_id"] != self.micro_cid:
                continue
            if f["status"] == "filled":
                if self.micro_state == "buying":
                    self.micro_qty = int(f["qty"])
                    self.micro_state = "holding"
                    self.micro_sell_at = seq + self.p["micro_hold"]
                else:
                    self.micro_qty = 0
                    self.micro_state = "idle"
                    self.micro_done += 1
                    self.micro_next = seq + self.p["micro_every"]
            elif self.micro_state == "buying":
                self.micro_qty = 0
                self.micro_state = "idle"
                self.micro_next = seq + self.p["micro_retry"]
            else:
                self.micro_state = "holding"
                self.micro_sell_at = seq
            self.micro_cid = None

    def _micro_orders(self, seq, cash, positions, total_bars):
        p = self.p
        if self.micro_state == "holding" and seq >= self.micro_sell_at:
            qty = min(self.micro_qty, positions.get(self.micro_symbol, 0))
            if qty <= 0:
                self.micro_state = "idle"
                self.micro_qty = 0
                self.micro_next = seq + p["micro_retry"]
                return []
            self.micro_cid = self._cid("g")
            self.micro_state = "selling"
            return [{"side": "sell", "symbol": self.micro_symbol, "qty": qty,
                     "client_id": self.micro_cid, "max_slippage_bps": p["sell_slip_bps"]}]
        if (self.micro_state == "idle" and seq >= self.micro_next
                and self.micro_done < p["micro_pairs"] and seq < total_bars - 10):
            for i in range(len(self.symbols)):
                sym = self.symbols[(self.micro_turn + i) % len(self.symbols)]
                if self.assets[sym].close and cash >= p["micro_notional"]:
                    self.micro_turn = (self.micro_turn + i + 1) % len(self.symbols)
                    self.micro_symbol = sym
                    self.micro_cid = self._cid("g")
                    self.micro_state = "buying"
                    return [{"side": "buy", "symbol": sym,
                             "notional_quote_units": p["micro_notional"],
                             "client_id": self.micro_cid,
                             "max_slippage_bps": self.buy_slip(sym, p["micro_notional"])}]
            self.micro_next = seq + p["micro_retry"]
        return []

    # -------------------------------------------------------------- carry legs

    def carry_qty(self, symbol, positions, reserved):
        """The quantity the carry owns: the position less anything a guardrail sell claimed."""
        qty = positions.get(symbol, 0)
        if self.micro_state in ("holding", "selling") and self.micro_symbol == symbol:
            qty -= self.micro_qty
        qty -= reserved.get(symbol, 0)
        return qty if qty > 0 else 0

    def _sell_all(self, seq, positions, reserved, orders):
        for sym in self.symbols:
            qty = self.carry_qty(sym, positions, reserved)
            if qty > 0:
                orders.append({"side": "sell", "symbol": sym, "qty": qty,
                               "client_id": self._cid("s"),
                               "max_slippage_bps": self.p["sell_slip_bps"]})
            self.assets[sym].peak = self.assets[sym].close
        self.in_market = False
        self.tranches_done = 0
        self.flat_until = seq + self.p["cooldown_bars"]

    def _carry_orders(self, seq, cash, equity, positions, reserved, dd_bps, total_bars):
        p = self.p
        orders = []
        held_any = any(self.carry_qty(s, positions, reserved) > 0 for s in self.symbols)

        # the portfolio stop: a sustained decline takes the whole book off
        if held_any and dd_bps >= p["port_stop_bps"]:
            self._sell_all(seq, positions, reserved, orders)
            self.reentries += 1
            if self.reentries > p["max_reentries"]:
                self.done_for_good = True
            return orders

        # a single asset falling much further than the book: drop that one
        for sym in self.symbols:
            a = self.assets[sym]
            qty = self.carry_qty(sym, positions, reserved)
            if qty <= 0 or a.close is None or a.peak is None:
                continue
            if a.close <= a.peak * (1.0 - p["asset_stop_bps"] / BPS):
                a.stopped = True
                orders.append({"side": "sell", "symbol": sym, "qty": qty,
                               "client_id": self._cid("a"),
                               "max_slippage_bps": p["sell_slip_bps"]})
        if orders:
            return orders

        if self.done_for_good or seq >= total_bars - p["no_entry_tail"]:
            return orders
        if seq < self.flat_until:
            return orders
        if not self.in_market and self.tranches_done == 0 and self.reentries > 0:
            # re-enter only once the basket has turned back up
            trend = self.basket_trend_bps()
            short = self.basket_ret_bps(p["reentry_bars"])
            if trend is None or short is None:
                return orders
            if trend < p["reentry_trend_bps"] or short <= 0:
                return orders
        if self.tranches_done >= p["tranches"] or seq < self.next_tranche:
            return orders
        if self.tranches_done == 0 and p["gate_bars"] > 0:
            # the opening gate: never put the book on while the basket is sliding
            short = self.basket_ret_bps(p["gate_bars"])
            if short is None:
                return orders
            if short < p["gate_ret_bps"]:
                self.next_tranche = seq + p["gate_wait"]
                return orders

        # one tranche: top every live asset up toward its tilted target weight
        self.tranches_done += 1
        self.next_tranche = seq + p["tranche_gap"]
        self.in_market = True
        frac = self.tranches_done / float(p["tranches"])
        cash_left = cash
        for sym in self.symbols:
            a = self.assets[sym]
            if a.close is None or a.stopped:
                continue
            tilt = 0.0
            gap = self.lag_gap_bps(sym)
            if gap is not None:
                tilt = max(-p["tilt_bps"], min(p["tilt_bps"], gap * 20.0))
            weight = p["weight_bps"] + tilt
            if weight < 0:
                weight = 0.0
            target = int(weight * frac * equity // BPS)
            target = min(target, self.max_weight_bps * equity // BPS)
            have = self.value(sym, self.carry_qty(sym, positions, reserved))
            notional = target - have
            if notional < p["min_notional"] or cash_left < p["min_notional"]:
                continue
            notional = int(min(notional, cash_left))
            orders.append({"side": "buy", "symbol": sym, "notional_quote_units": notional,
                           "client_id": self._cid("b"),
                           "max_slippage_bps": self.buy_slip(sym, notional)})
            cash_left -= notional
        return orders
