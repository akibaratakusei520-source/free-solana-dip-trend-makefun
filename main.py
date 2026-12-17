"""Dip-buying trend filter for hourly Solana bars (agent-fun/bars-replay/v1).

Two conditions must agree before this bot spends anything: the slow trend
(EMA-24 above EMA-48, or simply price above its 36-bar mean while history is
short) says the name is in an uptrend, and a short-term pullback (price at
least 1.5% under its 8-bar mean, but not in freefall) says the entry is
cheap. It reviews every 4 bars, holds at most three names, takes profit
mechanically when a position is 12% up, cuts at 8% down, and flattens for
a day if equity draws down 15% from its peak. In a flat or falling tape it
mostly holds cash, which is how it intends to beat buy-and-hold.
"""

import json
import sys

REVIEW_EVERY = 4
MAX_NAMES = 3
DIP_MIN = 0.015        # at least 1.5% under the 8-bar mean
DIP_MAX = 0.09         # deeper than 9% under is a falling knife, skip it
TAKE_PROFIT = 0.12
STOP_LOSS = 0.08
BRAKE_DRAWDOWN = 0.15
BRAKE_COOLDOWN = 24
SLIPPAGE_BPS = 250


def mean(xs):
    return sum(xs) / len(xs)


def ema_series(xs, span):
    k = 2.0 / (span + 1)
    out = xs[0]
    for x in xs[1:]:
        out = x * k + out * (1 - k)
    return out


class DipBot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.caps = hello["caps"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.history = {s: [] for s in self.symbols}
        self.latest = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.peak = self.equity
        self.cooldown_until = -1
        self.queued = None
        self.n = 0

    def apply(self, batch):
        for bar in batch["bars"]:
            self.latest[bar["symbol"]] = int(bar["c"])
        for s in self.symbols:
            self.history[s].append(self.latest.get(s))
        acct = batch["account"]
        self.cash = int(acct["cash_quote_units"])
        self.equity = int(acct["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in acct["positions"]
        }
        self.peak = max(self.peak, self.equity)

    def make(self, side, symbol, amount):
        self.n += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {"side": side, "client_id": f"d{self.n}", "symbol": symbol,
                key: amount, "max_slippage_bps": SLIPPAGE_BPS}

    def exits(self, symbols):
        cap = int(self.caps["max_orders_per_bar"])
        return [self.make("sell", s, self.positions[s][0])
                for s in symbols[:cap] if s in self.positions]

    def position_value(self, symbol):
        qty, _ = self.positions[symbol]
        m = self.meta[symbol]
        return (qty * self.latest[symbol] * 10 ** self.quote_scale
                // 10 ** (int(m["qty_scale"]) + int(m["price_scale"])))

    def candidates(self, seq):
        """Uptrending names currently on sale, deepest sane dip first."""
        found = []
        for s in self.symbols:
            hist = [c for c in self.history[s][: seq + 1] if c]
            if len(hist) < 16:
                continue
            price = hist[-1]
            short_mean = mean(hist[-8:])
            dip = 1.0 - price / short_mean
            if not (DIP_MIN <= dip <= DIP_MAX):
                continue
            if len(hist) >= 48:
                trending = ema_series(hist[-48:], 24) > ema_series(hist[-48:], 48)
            else:
                trending = price > mean(hist[-36:]) * 0.98
            if trending:
                found.append((dip, s))
        found.sort(reverse=True)
        return [s for _, s in found]

    def buys(self, names):
        slots = min(MAX_NAMES, int(self.caps["max_open_positions"]))
        room = slots - len(self.positions)
        cap = int(self.caps["max_orders_per_bar"])
        coming = [s for s in names if s not in self.positions][: max(0, min(room, cap))]
        if not coming:
            return []
        by_weight = int(self.caps["max_weight_bps"]) * self.equity // 10000
        slice_ = min(self.cash * 97 // 100 // len(coming), by_weight)
        if slice_ < self.min_notional:
            return []
        return [self.make("buy", s, slice_) for s in coming]

    def decide(self, seq):
        if seq < self.warmup:
            return []
        if self.positions and self.equity < self.peak * (1 - BRAKE_DRAWDOWN):
            self.cooldown_until = seq + BRAKE_COOLDOWN
            self.queued = None
            return self.exits(sorted(self.positions))
        if seq < self.cooldown_until:
            return self.exits(sorted(self.positions)) if self.positions else []
        # Mechanical profit-taking and stops, checked every bar.
        done = []
        for s, (_, cost) in self.positions.items():
            if cost > 0 and s in self.latest:
                ratio = self.position_value(s) / cost
                if ratio >= 1 + TAKE_PROFIT or ratio <= 1 - STOP_LOSS:
                    done.append(s)
        if done:
            return self.exits(sorted(done))
        if self.queued is not None:
            names, self.queued = self.queued, None
            return self.buys(names)
        if seq % REVIEW_EVERY != 0:
            return []
        want = self.candidates(seq)[:MAX_NAMES]
        # Rotate out of names that no longer qualify, but only on review
        # bars and only when a replacement actually exists -- churn is a fee.
        leaving = sorted(s for s in self.positions if s not in want)
        if leaving and want:
            self.queued = want
            return self.exits(leaving)
        return self.buys(want)


def main():
    bot = None
    for line in sys.stdin:
        if not line.strip():
            continue
        msg = json.loads(line)
        if msg.get("type") == "hello":
            bot = DipBot(msg)
        elif msg.get("type") == "batch" and bot is not None:
            bot.apply(msg)
            orders = bot.decide(int(msg["seq"]))
            sys.stdout.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif msg.get("type") == "done":
            return


if __name__ == "__main__":
    main()
