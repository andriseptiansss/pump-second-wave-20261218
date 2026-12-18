"""Second-wave paper bot for the pump.fun 6h replay.

I don't chase the first vertical candle. A coin has to run, cool off a bit,
then show buyers stepping back in before I put paper SOL on it. Exits are
quick: bank a pop, cut a loser, don't sit around hoping.

Deterministic: no clock, no network, no random. Everything comes from the
batch stream (hello, batch, orders, slot), same reply every run.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
STAKE = 180_000_000          # 0.18 SOL target, the 1%-of-reserve cap usually bites first
MIN_BUY = 40_000_000         # 0.04 SOL, under that the tx fee eats the trade
BUY_SLIP = 700
SELL_SLIP = 1_200

# mint -> dict with the tape I keep on it
coins = {}
bought = set()        # one shot per coin, no re-entry
exit_sent = set()     # sell already in flight
entry_slot = {}       # mint -> slot I decided the buy
peak_value = {}       # mint -> best liquidation ratio seen while held
first_slot = None


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def sell_ratio(state, mint):
    """Rough liquidation value over cost, bonding-curve math, fees shaved off."""
    pos = state.positions.get(mint)
    curve = state.curves.get(mint)
    if pos is None or curve is None or pos.cost_lamports <= 0:
        return None
    t = pos.token_amount
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if t <= 0 or vt <= 0 or vq <= 0:
        return None
    gross = vq * t / (vt + t)
    return gross * 0.9875 / pos.cost_lamports


def track(state, batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        c = coins.get(mint)
        if c is None:
            c = {
                "born": e["slot"] if kind == "CreateEvent" else None,
                "creator": e.get("creator"),
                "creator_sold": False,
                "launch_price": 0.0,
                "peak_price": 0.0,
                "prices": deque(maxlen=240),
                "flow": deque(maxlen=400),
                "trades": 0,
                "last_trade_slot": slot,
            }
            coins[mint] = c
        if kind == "CreateEvent":
            c["born"] = e["slot"]
            c["creator"] = e.get("creator")
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            if vt > 0:
                c["launch_price"] = vq / vt
                c["peak_price"] = c["launch_price"]
        elif kind == "TradeEvent":
            curve = state.curves.get(mint)
            p = price_of(curve)
            if p > 0:
                if c["launch_price"] <= 0:
                    c["launch_price"] = p
                c["peak_price"] = max(c["peak_price"], p)
                # sample by slot, not by trade: a hot coin trades 240 times in
                # a few slots and then my 40-slots-ago price is just gone
                if not c["prices"] or slot - c["prices"][-1][0] >= 5:
                    c["prices"].append((slot, p))
                else:
                    c["prices"][-1] = (slot, p)
            is_buy = bool(e["is_buy"])
            amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            c["flow"].append((slot, is_buy, amount, e.get("user")))
            c["trades"] += 1
            c["last_trade_slot"] = slot
            if not is_buy and c["creator"] and e.get("user") == c["creator"]:
                c["creator_sold"] = True


def price_ago(c, slot, back):
    """Price closest to `back` slots ago, or None if the tape is too short."""
    target = slot - back
    best = None
    for s, p in c["prices"]:
        if s <= target:
            best = p
        else:
            break
    return best


def flow_stats(c, slot, window):
    buy_sol = sell_sol = 0
    buys = 0
    per_buyer = {}
    for s, is_buy, amount, user in c["flow"]:
        if s < slot - window:
            continue
        if is_buy:
            buy_sol += amount
            buys += 1
            per_buyer[user] = per_buyer.get(user, 0) + amount
        else:
            sell_sol += amount
    top = max(per_buyer.values()) if per_buyer else 0
    return buy_sol, sell_sol, buys, len(per_buyer), (top / buy_sol if buy_sol else 1.0)


def entry_ok(state, mint, slot, relax):
    c = coins[mint]
    curve = state.curves.get(mint)
    if curve is None or curve.complete or c["born"] is None:
        return False
    age = slot - c["born"]
    real = curve.real_quote_reserves
    p = price_of(curve)
    if p <= 0 or c["launch_price"] <= 0 or c["creator_sold"]:
        return False
    run = p / c["launch_price"]
    off_peak = p / c["peak_price"] if c["peak_price"] > 0 else 1.0

    if relax == 0:
        if not (30 <= age <= 1800):
            return False
        if not (4 * SOL <= real <= 60 * SOL):
            return False
        if not (1.8 <= run <= 14.0):
            return False
        # cooled off from the top, not collapsed through the floor
        if not (0.62 <= off_peak <= 0.94):
            return False
        if c["trades"] < 14:
            return False
        buy_sol, sell_sol, buys, buyers, top_share = flow_stats(c, slot, 120)
        if buy_sol < 600_000_000 or buys < 6 or buyers < 4:
            return False
        if buy_sol < 1.45 * sell_sol or top_share > 0.60:
            return False
        # buyers stepping back in, not a fresh vertical
        p40 = price_ago(c, slot, 40)
        p25 = price_ago(c, slot, 25)
        if p40 is None or p < 1.01 * p40:
            return False
        if p25 is not None and p > 1.28 * p25:
            return False
    elif relax == 1:
        if not (30 <= age <= 2500):
            return False
        if not (3 * SOL <= real <= 70 * SOL):
            return False
        if not (1.4 <= run <= 16.0):
            return False
        if not (0.50 <= off_peak <= 0.99):
            return False
        if c["trades"] < 10:
            return False
        buy_sol, sell_sol, buys, buyers, top_share = flow_stats(c, slot, 150)
        if buy_sol < 350_000_000 or buys < 5 or buyers < 4:
            return False
        if buy_sol < 1.15 * sell_sol or top_share > 0.65:
            return False
    else:
        if not (20 <= age <= 6000):
            return False
        if not (15 * SOL // 10 <= real <= 90 * SOL):
            return False
        if run < 1.25 or off_peak < 0.45:
            return False
        if c["trades"] < 8:
            return False
        buy_sol, sell_sol, buys, buyers, _top = flow_stats(c, slot, 200)
        if buy_sol < 200_000_000 or buys < 3 or buyers < 3:
            return False
        if buy_sol < sell_sol:
            return False
    return True


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    track(state, batch)

    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    orders = []

    # exits first, they free the slot for the next coin
    pending_sell = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "sell"}
    for mint in list(state.positions):
        if mint in pending_sell:
            continue
        curve = state.curves.get(mint)
        ratio = sell_ratio(state, mint)
        held = slot - entry_slot.get(mint, slot)
        c = coins.get(mint)
        stale = c is not None and slot - c["last_trade_slot"] > 300
        sell = False
        if curve is not None and curve.complete:
            sell = True
        elif ratio is not None:
            peak_value[mint] = max(peak_value.get(mint, ratio), ratio)
            if ratio >= 1.22:
                sell = True
            elif ratio <= 0.92:
                sell = True
            elif peak_value[mint] >= 1.10 and ratio <= 0.88 * peak_value[mint]:
                sell = True
            elif held >= 700:
                sell = True
            elif stale and held >= 150:
                sell = True
        elif held >= 900:
            sell = True
        if sell and len(orders) < caps["max_orders_per_batch"]:
            pos = state.positions[mint]
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": pos.token_amount, "max_slippage_bps": SELL_SLIP,
            })
            exit_sent.add(mint)

    # guardrail is 20 round trips, so the bar drops if I'm behind pace
    elapsed = slot - first_slot
    relax = 0
    # pace target caps at 24 coins: the bar is 20, trading 80 coins just
    # pays the curve fee 80 times
    if (elapsed > 65_000 and len(bought) < 15) or (elapsed > 88_000 and len(bought) < 20):
        relax = 2
    elif elapsed > 20_000 and len(bought) < min(24, max(6, elapsed // 6_000)):
        relax = 1

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    free = state.free_cash_lamports()
    # only look at coins that traded in this batch, in batch order
    seen = []
    seen_set = set()
    for e in batch["events"]:
        if e["event"] == "TradeEvent" and e["mint"] not in seen_set:
            seen_set.add(e["mint"])
            seen.append(e["mint"])

    stake = STAKE if relax == 0 else (50_000_000 if relax == 1 else 20_000_000)
    # the floor has to drop with the stake or the desperate trades never send
    min_buy = MIN_BUY if relax == 0 else (25_000_000 if relax == 1 else 12_000_000)
    for mint in seen:
        if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        if mint in bought or mint in state.positions:
            continue
        if not entry_ok(state, mint, slot, relax):
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(stake, cap)
        if amount < min_buy or free < amount + tx:
            continue
        orders.append({
            "side": "buy", "mint": mint,
            "quote_lamports": amount, "max_slippage_bps": BUY_SLIP,
        })
        bought.add(mint)
        entry_slot[mint] = slot
        peak_value[mint] = 1.0
        free -= amount + tx
        slots_free -= 1

    # forget coins that are long dead and not held, keeps memory flat
    if len(coins) > 6000:
        for mint in list(coins)[:1500]:
            if mint not in state.positions and mint not in bought:
                del coins[mint]
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
