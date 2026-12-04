"""The naive baseline the problem statement warns about: repeatedly apply whichever single
promotion application saves the most right now, never reconsidering.

Used only to show which golden carts greedy gets wrong; the engine never uses it.
"""
from itertools import combinations

from app.money import pct_of
from harness.oracle import _canon, _match


def greedy_total(raw_rules, lines):
    units = []
    for ln in lines:
        units += [(ln["sku"], ln["category"], ln["unit_price"])] * ln["qty"]
    gross = sum(u[2] for u in units)
    remaining = list(range(len(units)))
    used_groups: dict[str, str] = {}  # exclusivity group -> rule id that took it
    per_unit_done: dict[int, int] = {}
    combo_units: set[int] = set()
    item = 0

    def allowed(r):
        g = r.get("group")
        return g is None or used_groups.get(g, r["id"]) == r["id"]

    while True:
        best = None  # (saving, rule, units)
        for r in _canon(raw_rules):
            if not allowed(r):
                continue
            if r["type"] in ("percent_off", "amount_off") and not r.get("stackable"):
                for i in remaining:
                    sku, cat, p = units[i]
                    if _match(r["target"], sku, cat):
                        s = pct_of(p, r["value_bp"]) if r["type"] == "percent_off" else min(r["amount"], p)
                        if s > 0 and (best is None or s > best[0]):
                            best = (s, r, (i,))
            elif r["type"] in ("buy_x_get_y", "bundle_price"):
                k = (r["buy"]["qty"] + r["get"]["qty"]) if r["type"] == "buy_x_get_y" else sum(x["qty"] for x in r["items"])
                for combo in combinations(remaining, k):
                    s = _app_saving(r, [units[i] for i in combo])
                    if s is not None and s > 0 and (best is None or s > best[0]):
                        best = (s, r, combo)
        if best is None:
            break
        s, r, chosen = best
        item += s
        if r.get("group"):
            used_groups[r["group"]] = r["id"]
        for i in chosen:
            remaining.remove(i)
            if len(chosen) > 1 or r["type"] in ("buy_x_get_y", "bundle_price"):
                combo_units.add(i)
            else:
                per_unit_done[i] = s
    # stackables on units not used by a combo
    for i, (sku, cat, p) in enumerate(units):
        if i in combo_units:
            continue
        price = p - per_unit_done.get(i, 0)
        for r in _canon([r for r in raw_rules if r.get("stackable") and allowed(r)]):
            if _match(r["target"], sku, cat) and price:
                s = pct_of(price, r["value_bp"]) if r["type"] == "percent_off" else min(r["amount"], price)
                item += s
                price -= s
    net = gross - item
    order = 0
    for r in raw_rules:
        if r["type"] == "spend_threshold" and allowed(r) and gross >= r["threshold"]:
            order = max(order, pct_of(net, r["value_bp"]) if r.get("value_bp") else min(r["amount"], net))
    return gross - item - order


def _app_saving(r, us):
    from itertools import permutations
    if r["type"] == "bundle_price":
        slots = []
        for it in r["items"]:
            slots += [it["target"]] * it["qty"]
        for perm in set(permutations(us)):
            if all(_match(t, u[0], u[1]) for t, u in zip(slots, perm)):
                return sum(u[2] for u in us) - r["price"]
        return None
    x, y = r["buy"]["qty"], r["get"]["qty"]
    best = None
    for gi in combinations(range(len(us)), y):
        get = [us[i] for i in gi]
        buy = [us[i] for i in range(len(us)) if i not in gi]
        if len(buy) == x and all(_match(r["get"]["target"], *u[:2]) for u in get) \
                and all(_match(r["buy"]["target"], *u[:2]) for u in buy) \
                and max(u[2] for u in get) <= min(u[2] for u in buy):
            s = sum(u[2] for u in get)
            best = s if best is None else max(best, s)
    return best
