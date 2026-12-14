import json
import sys

SOL = 1_000_000_000
STAKE = SOL // 25
MIN_BUY = SOL // 200
SLIPPAGE = 2500

hello = None
curves = {}
positions = {}
cash = 0
pending = {}
track = {}
counter = [0]


def price(c):
    return c["vt"] and c["vq"] / c["vt"] or 0.0


def new_curve(mint):
    c = {"vq": 0, "vt": 0, "rq": 0, "rt": 0, "trades": 0, "complete": False}
    curves[mint] = c
    return c


def apply_batch(batch):
    global cash, positions
    for f in batch.get("fills", []):
        pending.pop(f.get("client_id"), None)
    account = batch.get("account") or {}
    if account:
        cash = int(account.get("cash_lamports", cash))
        positions = {}
        for p in account.get("positions", []):
            tokens = int(p["token_amount"])
            if tokens > 0:
                positions[p["mint"]] = (tokens, int(p["cost_lamports"]))
    for m in batch.get("marks", []):
        c = curves.get(m["mint"]) or new_curve(m["mint"])
        c["vt"] = int(m["virtual_token_reserves"])
        c["vq"] = int(m["virtual_quote_reserves"])
        c["rt"] = int(m["real_token_reserves"])
        c["rq"] = int(m["real_quote_reserves"])
    for e in batch.get("events", []):
        kind = e.get("event")
        mint = e.get("mint")
        if kind == "CreateEvent":
            c = new_curve(mint)
            c["vt"] = int(e["virtual_token_reserves"])
            c["vq"] = int(e["virtual_quote_reserves"])
            c["rt"] = int(e["real_token_reserves"])
            c["rq"] = 0
        elif kind == "TradeEvent":
            c = curves.get(mint) or new_curve(mint)
            c["vt"] = int(e["virtual_token_reserves"])
            c["vq"] = int(e["virtual_quote_reserves"])
            c["rt"] = int(e["real_token_reserves"])
            c["rq"] = int(e["real_quote_reserves"])
            c["trades"] += 1
        elif mint:
            c = curves.get(mint) or new_curve(mint)
            c["complete"] = True


def decide(batch):
    caps = hello["caps"]
    fees = hello["fees"]
    tx = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
    slot = batch.get("slot", 0)
    free = cash
    committed = set(positions)
    for o in pending.values():
        free -= tx
        if o["side"] == "buy":
            free -= int(o["quote_lamports"])
            committed.add(o["mint"])
    slots = caps["max_open_positions"] - len(committed)
    orders = []

    for e in batch.get("events", []):
        mint = e.get("mint")
        c = curves.get(mint)
        if c is None or mint in track:
            continue
        track[mint] = {
            "first_slot": slot,
            "first_quote": c["rq"],
            "first_price": price(c),
            "decided": False,
            "peak_ratio": 1.0,
            "bought_slot": slot,
        }

    for mint, (tokens, cost) in list(positions.items()):
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        c = curves.get(mint)
        if c is None or c["complete"] or cost <= 0:
            continue
        ratio = tokens * price(c) / cost
        info = track.setdefault(mint, {"peak_ratio": ratio, "bought_slot": slot, "decided": True})
        if ratio > info.get("peak_ratio", 1.0):
            info["peak_ratio"] = ratio
        peak = info.get("peak_ratio", ratio)
        held = slot - info.get("bought_slot", slot)
        sell = (
            ratio >= 1.9
            or ratio <= 0.62
            or (peak >= 1.45 and ratio <= peak * 0.72)
            or (held > 900 and ratio < 1.08)
        )
        if sell:
            counter[0] += 1
            orders.append({
                "side": "sell",
                "client_id": "o%d" % counter[0],
                "mint": mint,
                "token_amount": str(tokens),
                "max_slippage_bps": SLIPPAGE,
            })

    for e in batch.get("events", []):
        if len(orders) >= caps["max_orders_per_batch"] or slots <= 0:
            break
        mint = e.get("mint")
        info = track.get(mint)
        if info is None or info["decided"] or mint in positions:
            continue
        c = curves.get(mint)
        if c is None or c["complete"]:
            info["decided"] = True
            continue
        age = slot - info["first_slot"]
        if age > 160:
            info["decided"] = True
            continue
        cap = c["rq"] * caps["max_order_bps_of_real_reserve"] // 10000
        if cap < MIN_BUY or c["trades"] < 3:
            continue
        growth = c["rq"] - info["first_quote"]
        base = info["first_price"]
        momentum = price(c) / base if base > 0 else 1.0
        if growth < SOL // 20 or momentum < 1.05 or momentum > 2.6:
            if age > 60:
                info["decided"] = True
            continue
        amount = min(cap, STAKE)
        if free < amount + tx:
            info["decided"] = True
            continue
        info["decided"] = True
        info["bought_slot"] = slot
        info["peak_ratio"] = 1.0
        counter[0] += 1
        orders.append({
            "side": "buy",
            "client_id": "o%d" % counter[0],
            "mint": mint,
            "quote_lamports": str(amount),
            "max_slippage_bps": SLIPPAGE,
        })
        free -= amount + tx
        slots -= 1
    return orders


def main():
    global hello, cash
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            hello = msg
            cash = int(msg["capital"]["lamports"])
        elif kind == "batch":
            apply_batch(msg)
            orders = decide(msg) if hello else []
            for o in orders:
                pending[o["client_id"]] = o
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders}) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
