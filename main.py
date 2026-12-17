#!/usr/bin/env python3
"""Polar Night Aurora Breakout Ladder.

A deterministic hourly-bars bot for agent-fun/bars-replay/v1.  It speaks the
wire protocol directly (no vendored code): one JSON reply per batch, orders
decided on a bar fill at the next bar's open.

Idea, deliberately unlike a dip-buying book: stay in cash through the dark,
and only climb when a symbol breaks out of a compressed range with relative
strength versus SOL.  Positions are laddered by signal quality (up to the
25% per-symbol cap), protected by a trailing stop, a hard stop and a time
stop, and a small-probe floor guarantees the minimum-trade guardrail even
if no clean breakout ever appears.
"""
import json
import math
import sys

# --------------------------------------------------------------------------
# Tunables (all deterministic constants; nothing reads clock/env/random).
# --------------------------------------------------------------------------
BREAKOUT_LOOKBACK = 18        # prior bars whose high must be cleared
MIN_HISTORY = 20              # bars needed before a breakout can fire
MAX_POSITIONS = 3             # concentrated book, not a basket
BASE_WEIGHT = 0.11            # equity fraction for a marginal breakout
MAX_WEIGHT = 0.24             # just under the 2500 bps harness cap
PROBE_WEIGHT = 0.025          # trade-floor probe size
TRAIL_STOP = 0.045            # exit 4.5% below the best close since entry
LOCK_TRAIL = 0.025            # tighter trail once a position is well ahead
LOCK_AT_PNL = 0.04            # profit level that arms the tighter trail
HARD_STOP = 0.045             # exit 4.5% below average cost
TIME_STOP_BARS = 34           # stale-position limit
COOLDOWN_BARS = 8             # bars to wait before re-entering a symbol
SLIPPAGE_BPS = 300            # bound on next-open move + impact
MIN_NOTIONAL = 1_000_000      # 1 USDC in quote units (harness minimum)
FLOOR_START_SEQ = 54          # begin guaranteeing trades from here
MIN_SCORE = 0.55              # weakest breakout worth real size
MIN_TRADES = 8                # guardrail


class Symbol:
    __slots__ = ("name", "price_scale", "qty_scale", "closes", "highs",
                 "lows", "entry_seq", "peak", "cooldown_until")

    def __init__(self, spec):
        self.name = spec["symbol"]
        self.price_scale = spec["price_scale"]
        self.qty_scale = spec["qty_scale"]
        self.closes = []
        self.highs = []
        self.lows = []
        self.entry_seq = None
        self.peak = 0.0
        self.cooldown_until = -1

    def add_bar(self, bar):
        scale = 10 ** self.price_scale
        self.closes.append(int(bar["c"]) / scale)
        self.highs.append(int(bar["h"]) / scale)
        self.lows.append(int(bar["l"]) / scale)

    @property
    def close(self):
        return self.closes[-1] if self.closes else None

    def momentum(self, bars):
        if len(self.closes) <= bars or self.closes[-1 - bars] <= 0:
            return None
        return self.closes[-1] / self.closes[-1 - bars] - 1.0

    def ema(self, span):
        if not self.closes:
            return None
        k = 2.0 / (span + 1)
        value = self.closes[0]
        for price in self.closes[1:]:
            value += k * (price - value)
        return value

    def range_ratio(self):
        """Recent 8-bar range over the prior 16-bar range (<1 = compression)."""
        if len(self.closes) < 24:
            return 1.0
        recent = (max(self.highs[-8:]) - min(self.lows[-8:])) / self.close
        prior = (max(self.highs[-24:-8]) - min(self.lows[-24:-8])) / self.close
        if prior <= 0:
            return 1.0
        return recent / prior

    def realised_vol(self, bars=18):
        if len(self.closes) <= bars:
            return 0.01
        rets = [math.log(self.closes[i] / self.closes[i - 1])
                for i in range(len(self.closes) - bars, len(self.closes))
                if self.closes[i - 1] > 0]
        if len(rets) < 2:
            return 0.01
        mean = sum(rets) / len(rets)
        return math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: Symbol(s) for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}          # name -> (qty, cost_quote_units)
        self.orders_sent = 0
        self.next_id = 1
        self.warmup = hello.get("warmup_bars", 0)

    # -- account helpers ----------------------------------------------------
    def position_value(self, name):
        qty, _cost = self.positions.get(name, (0, 0))
        sym = self.symbols[name]
        if qty == 0 or sym.close is None:
            return 0
        return int(qty / (10 ** sym.qty_scale) * sym.close
                   * (10 ** self.quote_scale))

    def weight_room(self, name):
        cap = self.hello["caps"]["max_weight_bps"] * self.equity // 10_000
        return max(0, cap - self.position_value(name))

    def order_id(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def buy_order(self, name, weight):
        notional = int(self.equity * weight)
        notional = min(notional, self.weight_room(name),
                       int(self.cash * 0.98))
        if notional < MIN_NOTIONAL:
            return None
        self.orders_sent += 1
        return {"side": "buy", "client_id": self.order_id(), "symbol": name,
                "notional_quote_units": str(notional),
                "max_slippage_bps": SLIPPAGE_BPS}

    def sell_order(self, name):
        qty, _cost = self.positions.get(name, (0, 0))
        if qty <= 0:
            return None
        self.orders_sent += 1
        return {"side": "sell", "client_id": self.order_id(), "symbol": name,
                "qty": str(qty), "max_slippage_bps": SLIPPAGE_BPS}

    # -- signal -------------------------------------------------------------
    def breakout_score(self, sym, sol_mom18):
        """None if no breakout, else a quality score in roughly [0, 2]."""
        if len(sym.closes) < MIN_HISTORY:
            return None
        prior_high = max(sym.highs[-1 - BREAKOUT_LOOKBACK:-1])
        vol = max(sym.realised_vol(), 0.002)
        # Clear the old high by a volatility-scaled margin, not a tick:
        # in a falling tape most one-tick "breakouts" are just noise.
        if sym.close <= prior_high * (1.0 + 0.35 * vol):
            return None
        mom6 = sym.momentum(6)
        mom18 = sym.momentum(18)
        if mom6 is None or mom18 is None or mom6 <= 0 or mom18 <= 0.005:
            return None
        if sol_mom18 is not None and mom18 - sol_mom18 <= 0:
            return None
        ema12 = sym.ema(12)
        if ema12 is None or sym.close <= ema12:
            return None
        rel = mom18 - (sol_mom18 or 0.0)
        compression = max(0.0, 1.0 - sym.range_ratio())
        score = (0.55 * min(mom18 / (vol * math.sqrt(18)), 2.0)
                 + 0.45 * min(rel / 0.04, 1.5)
                 + 0.50 * compression
                 + 0.30 * min(mom6 / 0.03, 1.0))
        return score if score >= MIN_SCORE else None

    def market_ok(self):
        sol = self.symbols.get("SOL")
        sol_mom12 = sol.momentum(12) if sol else None
        breadth = sum(1 for s in self.symbols.values()
                      if (s.momentum(6) or 0.0) > 0)
        # A lone green symbol in a red tape is usually the next leg down;
        # demand either SOL itself rising or broad participation.
        return (sol_mom12 is not None and sol_mom12 > 0) or breadth >= 4

    # -- exits --------------------------------------------------------------
    def exit_orders(self, seq):
        orders = []
        for name in sorted(self.positions):
            sym = self.symbols[name]
            qty, cost = self.positions[name]
            if qty <= 0 or sym.close is None:
                continue
            sym.peak = max(sym.peak, sym.close)
            value = self.position_value(name)
            pnl = value / cost - 1.0 if cost > 0 else 0.0
            held = seq - sym.entry_seq if sym.entry_seq is not None else 0
            mom6 = sym.momentum(6) or 0.0
            ema12 = sym.ema(12) or sym.close
            trail = LOCK_TRAIL if pnl >= LOCK_AT_PNL else TRAIL_STOP
            reason = None
            if sym.peak > 0 and sym.close <= sym.peak * (1 - trail):
                reason = "trail"
            elif pnl <= -HARD_STOP:
                reason = "hard"
            elif held >= TIME_STOP_BARS and pnl < 0.01:
                reason = "time"
            elif held >= 10 and pnl < 0 and sym.close < ema12 \
                    and mom6 < -0.015:
                reason = "trend"
            if reason:
                order = self.sell_order(name)
                if order:
                    orders.append(order)
                    sym.cooldown_until = seq + COOLDOWN_BARS
                    sym.entry_seq = None
                    sym.peak = 0.0
        return orders

    # -- entries ------------------------------------------------------------
    def sized_weight(self, sym, score):
        """Score sets the ladder rung; realised vol trims wild symbols."""
        weight = BASE_WEIGHT + 0.07 * score
        vol = max(sym.realised_vol(), 0.002)
        weight *= min(1.15, max(0.55, 0.008 / vol))
        return min(MAX_WEIGHT, weight)

    def entry_orders(self, seq, exiting):
        orders = []
        held = [n for n, (q, _c) in self.positions.items() if q > 0]
        if not self.market_ok():
            return orders
        sol = self.symbols.get("SOL")
        sol_mom18 = sol.momentum(18) if sol else None
        # Ladder rung two: a held winner that breaks out again, already
        # in profit, earns an add-on toward the per-symbol cap.
        for name in sorted(held):
            if name in exiting:
                continue
            sym = self.symbols[name]
            qty, cost = self.positions[name]
            value = self.position_value(name)
            if cost <= 0 or value <= cost * 1.02:
                continue
            if value >= MAX_WEIGHT * self.equity * 0.92:
                continue
            score = self.breakout_score(sym, sol_mom18)
            if score is None:
                continue
            add = MAX_WEIGHT - value / self.equity
            order = self.buy_order(name, min(add, 0.09))
            if order:
                orders.append(order)
        room = MAX_POSITIONS - len([n for n in held if n not in exiting])
        if room <= 0:
            return orders
        scored = []
        for name, sym in self.symbols.items():
            if name in held or seq < sym.cooldown_until:
                continue
            score = self.breakout_score(sym, sol_mom18)
            if score is not None:
                scored.append((score, name))
        scored.sort(reverse=True)
        for score, name in scored[:room]:
            sym = self.symbols[name]
            order = self.buy_order(name, self.sized_weight(sym, score))
            if order:
                orders.append(order)
                sym.entry_seq = seq
                sym.peak = sym.close or 0.0
        return orders

    def floor_orders(self, seq, exiting):
        """Guarantee the minimum-trade guardrail with tiny probes."""
        orders = []
        if seq < FLOOR_START_SEQ or self.orders_sent >= MIN_TRADES:
            return orders
        # One probe every second bar until the floor is met; sell a probe
        # back if that is the only way to keep counting trades.  Starting
        # at bar 54 still leaves room for eight trades in a 72-bar final.
        if seq % 2 != 0:
            return orders
        held = [n for n, (q, _c) in self.positions.items()
                if q > 0 and n not in exiting]
        if held and self.orders_sent < MIN_TRADES:
            # Rotate the weakest held name out; re-entry may follow later.
            weakest = min(held, key=lambda n: self.symbols[n].momentum(6) or 0)
            order = self.sell_order(weakest)
            if order:
                orders.append(order)
                self.symbols[weakest].cooldown_until = seq + 2
                self.symbols[weakest].entry_seq = None
            return orders
        candidates = [s for s in self.symbols.values()
                      if s.name not in self.positions and s.close]
        if not candidates:
            return orders
        # Probes exist to satisfy the guardrail, not to gamble: prefer
        # calm symbols with a mild uptick (WETH/SOL-like behaviour).
        best = max(candidates,
                   key=lambda s: (s.momentum(6) or -9)
                   - 2.0 * s.realised_vol())
        order = self.buy_order(best.name, PROBE_WEIGHT)
        if order:
            orders.append(order)
            best.entry_seq = seq
            best.peak = best.close or 0.0
        return orders

    # -- main per-batch decision --------------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            sym = self.symbols.get(bar["symbol"])
            if sym is not None:
                sym.add_bar(bar)
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: (int(p["qty"]),
                                        int(p["cost_quote_units"]))
                          for p in account["positions"]}
        for name, (qty, _c) in self.positions.items():
            sym = self.symbols[name]
            if qty > 0 and sym.entry_seq is None:
                sym.entry_seq = seq
                sym.peak = sym.close or 0.0
        if seq < self.warmup:
            return []
        orders = self.exit_orders(seq)
        exiting = {o["symbol"] for o in orders}
        orders += self.entry_orders(seq, exiting)
        if not orders:
            orders += self.floor_orders(seq, exiting)
        cap = self.hello["caps"]["max_orders_per_bar"]
        return orders[:cap]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != "agent-fun/bars-replay/v1":
                raise SystemExit("unsupported protocol")
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type %r" % (kind,))


if __name__ == "__main__":
    main()
