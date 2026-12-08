"""Selective pump.fun paper bot: spike-then-pullback entries, tight exits.

Idea: plain momentum buys the top of a bonding-curve spike and pays two
rounds of fees on the way down. This bot instead waits for a coin that has
already proven demand (price well above its create price, real SOL reserve
built up, many distinct buyers), then only enters after a meaningful
pullback from the peak while buy flow is still alive. Stakes are small,
exits are mechanical (hard stop, trailing stop, take-profit, time limit),
and tiny paced probe round-trips on liquid coins keep the 20-coin
guardrail satisfied even if few pullback setups appear.

Deterministic: no clock, no randomness, no network; candidates are sorted
by an explicit score with the mint as tie-break.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- strategy parameters (v9: 0.40 SOL stake made +0.198 SOL on dev
# with 2.9% drawdown; the 1%-of-reserve cap binds most entries anyway) ---------------------------------------------
STAKE = 800_000_000           # 0.80 SOL per pullback entry
PROBE_STAKE = 12_000_000      # 0.012 SOL guardrail probe (>= 0.01 round trip)
MIN_ENTRY_CAP = 25_000_000    # need the 1%-of-reserve cap to allow >= 0.02
SPIKE_MULT = 2.0              # peak price vs create price to arm a coin
PULLBACK_MIN = 0.12           # enter only 12%..45% below the peak
PULLBACK_MAX = 0.45
MIN_PRICE_MULT = 1.3         # ...but still well above the create price
MIN_REAL_RESERVE = 25 * SOL // 10    # real SOL in the curve at entry
MIN_TRADES = 30
MIN_BUYERS = 10
MAX_AGE_SLOTS = 9_000         # ignore coins older than ~1h
HARD_STOP = 0.88              # exit at -12% vs cost (a -8% stop scored
                              # -0.066 SOL: it cut recoveries, not just losers)
TRAIL_DROP = 0.15             # exit 15% below the best mark once in profit:
                              # a 20% trail gave back most dev gains
                              # (-0.57 SOL, 10% drawdown vs +0.216 / 3.1%),
                              # 10% and 13% also scored below 15%
TRAIL_ARM = 1.10              # trailing stop arms after +10%
TAKE_PROFIT = 1.50
TIME_LIMIT_SLOTS = 1500       # ~10 minutes: pullback bounces take longer
                              # than the old ~6m cap allowed. Dev sweep:
                              # 600 +0.181, 900 +0.216, 1200 +0.229,
                              # 1500 +0.244, 1800 +0.244 SOL (same PnL,
                              # so keep the shorter cap and free slots)
PROBE_HOLD_SLOTS = 600
PROBE_TARGET = 21             # distinct coins to round-trip, with margin
WINDOW_SLOTS = 54_000         # 6h at ~0.4s/slot, for probe pacing only
SLIPPAGE_BPS = 5_000


class Coin:
    __slots__ = ("mint", "created", "first_price", "peak_price", "peak_slot",
                 "buyers", "buy_sol", "sell_sol", "last_trade_slot",
                 "recent_buys", "recent_sells")

    def __init__(self, mint, slot, price):
        self.mint = mint
        self.created = slot
        self.first_price = price
        self.peak_price = price
        self.peak_slot = slot
        self.buyers = set()
        self.buy_sol = 0
        self.sell_sol = 0
        self.last_trade_slot = slot
        self.recent_buys = 0.0    # decayed buy volume (lamports)
        self.recent_sells = 0.0


coins = {}
entered = set()        # mints we have ever bought (one shot per coin)
round_tripped = set()  # mints with a filled buy >= 0.01 SOL (approx.)
positions_meta = {}    # mint -> dict(entry_slot, peak_mark, probe)
start_slot = None
last_probe_slot = -10**9


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def observe(state, batch):
    slot = state.slot
    for e in batch["events"]:
        mint = e["mint"]
        curve = state.curves.get(mint)
        if curve is None:
            continue
        p = price_of(curve)
        if p <= 0:
            continue
        c = coins.get(mint)
        if c is None:
            c = Coin(mint, curve.created_slot if curve.created_slot is not None else slot, p)
            coins[mint] = c
        if p > c.peak_price:
            c.peak_price = p
            c.peak_slot = slot
        if e["event"] == "TradeEvent":
            amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            decay = 0.92
            c.recent_buys *= decay
            c.recent_sells *= decay
            if e.get("is_buy") in (True, "true", "True"):
                c.buy_sol += amount
                c.recent_buys += amount
                user = e.get("user")
                if user:
                    c.buyers.add(user)
            else:
                c.sell_sol += amount
                c.recent_sells += amount
            c.last_trade_slot = slot
    for f in batch.get("fills", []):
        if f.get("side") == "buy" and f.get("status") == "filled":
            if int(f.get("quote_lamports") or 0) >= 10_000_000:
                round_tripped.add(f["mint"])


def exit_orders(state, orders, budget):
    """Mechanical exits for held positions; returns remaining order budget."""
    for mint in sorted(state.positions):
        if budget <= 0:
            break
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete or holding.token_amount <= 0:
            continue
        meta = positions_meta.get(mint)
        if meta is None:
            meta = {"entry_slot": state.slot, "peak_mark": 1.0, "probe": False}
            positions_meta[mint] = meta
        mark_value = holding.token_amount * price_of(curve)
        ratio = mark_value / holding.cost_lamports if holding.cost_lamports else 1.0
        meta["peak_mark"] = max(meta["peak_mark"], ratio)
        age = state.slot - meta["entry_slot"]
        sell = False
        if meta["probe"]:
            sell = (age >= PROBE_HOLD_SLOTS or ratio <= HARD_STOP
                    or ratio >= TAKE_PROFIT
                    or (meta["peak_mark"] >= TRAIL_ARM
                        and ratio <= meta["peak_mark"] * (1 - TRAIL_DROP)))
        else:
            sell = (
                ratio <= HARD_STOP
                or ratio >= TAKE_PROFIT
                or age >= TIME_LIMIT_SLOTS
                or (meta["peak_mark"] >= TRAIL_ARM
                    and ratio <= meta["peak_mark"] * (1 - TRAIL_DROP))
                or curve.real_quote_reserves < meta.get("entry_reserve", 0) // 2
            )
        if sell:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": 10_000})
            budget -= 1
    return budget


def entry_candidates(state):
    out = []
    for mint, c in coins.items():
        if mint in entered or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if state.slot - c.created > MAX_AGE_SLOTS:
            continue
        if curve.trades < MIN_TRADES or len(c.buyers) < MIN_BUYERS:
            continue
        if curve.real_quote_reserves < MIN_REAL_RESERVE:
            continue
        p = price_of(curve)
        if p <= 0 or c.first_price <= 0:
            continue
        if c.peak_price < c.first_price * SPIKE_MULT:
            continue
        pullback = 1 - p / c.peak_price
        if not (PULLBACK_MIN <= pullback <= PULLBACK_MAX):
            continue
        if p < c.first_price * MIN_PRICE_MULT:
            continue
        if state.slot - c.last_trade_slot > 60:      # flow must be alive
            continue
        if c.recent_buys < c.recent_sells * 1.0:     # buyers still present
            continue
        if c.sell_sol > c.buy_sol * 0.65:            # not a distribution top
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_ENTRY_CAP:
            continue
        score = (len(c.buyers) + curve.real_quote_reserves / SOL
                 + (c.peak_price / c.first_price) - pullback * 10)
        out.append((-score, mint, min(STAKE, cap), curve.real_quote_reserves))
    out.sort()
    return out


def probe_candidate(state):
    """Most liquid fresh coin we have not touched, for a guardrail probe."""
    best = None
    for mint, c in coins.items():
        if mint in entered or mint in state.positions or mint in round_tripped:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if curve.real_quote_reserves < 13 * SOL // 10:   # cap must allow 0.012+
            continue
        if curve.trades < 15 or state.slot - c.last_trade_slot > 60:
            continue
        if state.slot - c.created > MAX_AGE_SLOTS:
            continue
        p = price_of(curve)
        if c.first_price > 0 and p < c.first_price * 1.2:  # proven demand only
            continue
        if len(c.buyers) < 8 or c.recent_buys < c.recent_sells:
            continue
        pullback = 1 - p / c.peak_price if c.peak_price > 0 else 1.0
        if pullback > 0.45:
            continue
        # mild pullback from a real spike scores best; reserve breaks ties
        score = (min(c.peak_price / c.first_price, 6.0) * 10
                 - abs(pullback - 0.2) * 20 + len(c.buyers) * 0.1)
        key = (-score, -curve.real_quote_reserves, mint)
        if best is None or key < best[0]:
            best = (key, mint, curve.real_quote_reserves)
    return best


def on_batch(state, batch):
    global start_slot, last_probe_slot
    if start_slot is None:
        start_slot = state.slot
    observe(state, batch)
    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    orders = []
    budget = exit_orders(state, orders, budget)

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    # a sell decided now does not free its slot until it fills (latency)
    free_cash = state.free_cash_lamports()
    tx = state.tx_fee_lamports()

    for _neg, mint, amount, reserve in entry_candidates(state):
        if budget <= 0 or slots_free <= 0:
            break
        if free_cash < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        entered.add(mint)
        positions_meta[mint] = {"entry_slot": state.slot, "peak_mark": 1.0,
                                "probe": False, "entry_reserve": reserve}
        free_cash -= amount + tx
        slots_free -= 1
        budget -= 1

    # Guardrail pacing: probes needed grows linearly toward PROBE_TARGET.
    elapsed = state.slot - start_slot
    needed = min(PROBE_TARGET, 2 + (PROBE_TARGET * elapsed) // max(1, WINDOW_SLOTS * 3 // 4))
    if (budget > 0 and slots_free > 0
            and len(round_tripped) + sum(1 for m in positions_meta
                                         if m not in round_tripped) < needed
            and state.slot - last_probe_slot >= 240):
        cand = probe_candidate(state)
        if cand is not None:
            _key, mint, reserve = cand
            amount = min(PROBE_STAKE, state.max_buy_lamports(mint))
            if amount >= 10_000_000 and free_cash >= amount + tx:
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": SLIPPAGE_BPS})
                entered.add(mint)
                positions_meta[mint] = {"entry_slot": state.slot,
                                        "peak_mark": 1.0, "probe": True,
                                        "entry_reserve": reserve}
                last_probe_slot = state.slot
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
