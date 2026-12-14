"""Pump.fun 6H paper sprint: only buy launches with proven flow.

The dev data for this template punishes two habits: spraying every
new mint (fees eat the account) and scalping small (the one runner
that decides the paid places gets sold for pennies). So entries are
gated on evidence — a young coin, at least three distinct buyers
who are not the creator inside a short window, a creator who did
not load up early, and reserves deep enough for a real stake.

Winners are pressed twice with top-ups the size of the first stake.
Losers are cut a fifth below blended cost, winners banked at a
double, and anything left is flattened by the harness. No clock,
no randomness, no network: the same batches always produce the
same orders. vendor/makefun_bot.py is the kit wire protocol.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
MIN_STAKE = LAMPORTS // 50
MAX_STAKE = LAMPORTS // 20
CREATOR_LIMIT = 2 * LAMPORTS
BUYERS_NEEDED = 3  # distinct non-creator wallets
FLOW_WINDOW = 480  # slots of buy history that still count as flow
MAX_AGE = 240
BUY_SLIPPAGE = 1500
SELL_SLIPPAGE = 10000
PRESS_MARKS = (16000, 26000)  # bps of cost: +60%, then +160%
BANK_AT = 20000  # bps of cost
CUT_AT = 8000  # bps of cost

coins = {}


def coin(mint):
    if mint not in coins:
        coins[mint] = {
            "creator": None, "born": None, "creator_spent": 0,
            "buys": [], "done": False, "stake": 0, "presses": 0,
        }
    return coins[mint]


def absorb(event):
    mint = event.get("mint")
    if not mint:
        return
    row = coin(mint)
    slot = event.get("slot", 0)
    if event.get("event") == "CreateEvent":
        row["creator"] = event.get("creator") or event.get("user")
        row["born"] = slot
        return
    if event.get("event") != "TradeEvent":
        return
    actor = event.get("user")
    creator = event.get("creator") or row["creator"]
    if row["creator"] is None:
        row["creator"] = creator
    if event.get("is_buy") and actor:
        young = row["born"] is None or slot - row["born"] <= MAX_AGE
        if creator and actor == creator:
            if young:
                row["creator_spent"] += int(
                    event.get("quote_amount") or event.get("sol_amount") or 0)
        else:
            row["buys"].append((slot, actor))
    row["buys"] = [b for b in row["buys"] if b[0] >= slot - FLOW_WINDOW]


def flow_buyers(row, slot):
    return len({who for at, who in row["buys"] if at >= slot - FLOW_WINDOW})


def mark_bps(state, mint):
    holding = state.positions[mint]
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    if holding.cost_lamports <= 0:
        return None
    value = (holding.token_amount * curve.virtual_quote_reserves
             // curve.virtual_token_reserves)
    return value * 10000 // holding.cost_lamports


def live_curve(state, mint):
    curve = state.curves.get(mint)
    return curve is not None and not curve.complete


def decide(state, batch):
    for event in batch["events"]:
        absorb(event)
    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    fee = state.tx_fee_lamports()
    cash = state.free_cash_lamports()
    pending = {p.order["mint"]: p.order["side"] for p in state.pending.values()}
    orders = []

    # Exits first: bank doubles, cut a fifth below cost.
    for mint in sorted(state.positions):
        if len(orders) >= budget:
            break
        if pending.get(mint) == "sell" or not live_curve(state, mint):
            continue
        mark = mark_bps(state, mint)
        if mark is not None and (mark >= BANK_AT or mark <= CUT_AT):
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": state.positions[mint].token_amount,
                "max_slippage_bps": SELL_SLIPPAGE,
            })

    # Press runners: two top-ups, each the size of the first stake.
    for mint in sorted(state.positions):
        if len(orders) >= budget:
            break
        row = coin(mint)
        if mint in pending or row["presses"] >= len(PRESS_MARKS):
            continue
        if row["stake"] <= 0 or not live_curve(state, mint):
            continue
        mark = mark_bps(state, mint)
        if mark is None or mark < PRESS_MARKS[row["presses"]]:
            continue
        amount = min(row["stake"], state.max_buy_lamports(mint))
        if amount < MIN_STAKE or cash < amount + fee:
            continue
        orders.append({
            "side": "buy", "mint": mint, "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE,
        })
        row["presses"] += 1
        cash -= amount + fee

    # Fresh entries, only where flow is already proven.
    slots = caps["max_open_positions"] - state.committed_position_count()
    committed = set(state.positions) | {
        m for m, side in pending.items() if side == "buy"}
    seen = []
    for event in batch["events"]:
        mint = event.get("mint")
        if mint and mint not in seen:
            seen.append(mint)
    for mint in seen:
        if len(orders) >= budget or slots <= 0:
            break
        row = coins.get(mint)
        if row is None or row["done"] or mint in committed:
            continue
        if row["born"] is None:
            continue
        age = state.slot - row["born"]
        if age < 0 or age > MAX_AGE or row["creator_spent"] > CREATOR_LIMIT:
            row["done"] = True
            continue
        if flow_buyers(row, state.slot) < BUYERS_NEEDED:
            continue
        if not live_curve(state, mint):
            row["done"] = True
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_STAKE:
            continue
        stake = min(MAX_STAKE, cap)
        if cash < stake + fee:
            continue
        orders.append({
            "side": "buy", "mint": mint, "quote_lamports": stake,
            "max_slippage_bps": BUY_SLIPPAGE,
        })
        row["done"] = True
        row["stake"] = stake
        cash -= stake + fee
        slots -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(decide)
