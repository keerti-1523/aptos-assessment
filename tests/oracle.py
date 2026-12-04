"""Brute-force pricing oracle, written independently of app/engine.py.

It enumerates every way to partition a small cart's units into combo applications and
left-over units, for every exclusivity selection, and returns the lowest total. It is
exponential, so only use it on carts of about 8 units or fewer.
"""
from functools import lru_cache
from itertools import combinations, permutations, product

from app.money import pct_of


def _match(t, sku, cat):
    return t.get("sku") == sku if "sku" in t else t.get("category") == cat


def _canon(rules):
    return sorted(rules, key=lambda r: (-r.get("priority", 0), r["id"]))


def oracle_total(raw_rules, lines):
    units = []
    for ln in lines:
        units += [(ln["sku"], ln["category"], ln["unit_price"])] * ln["qty"]
    gross = sum(u[2] for u in units)

    groups = {}
    free = []
    for r in raw_rules:
        (groups.setdefault(r["group"], []) if r.get("group") else free).append(r)
    selections = list(product(*[groups[g] for g in sorted(groups)])) or [()]
    return min(_price_selection(free + list(sel), units, gross) for sel in selections)


def _price_selection(rules, units, gross):
    per_unit = _canon([r for r in rules if r["type"] in ("percent_off", "amount_off") and not r.get("stackable")])
    stack = _canon([r for r in rules if r["type"] in ("percent_off", "amount_off") and r.get("stackable")])
    combos = [r for r in rules if r["type"] in ("buy_x_get_y", "bundle_price")]
    orders = [r for r in rules if r["type"] == "spend_threshold"]

    def leaf(u):
        sku, cat, price = u
        best = 0
        for r in per_unit:
            if _match(r["target"], sku, cat):
                s = pct_of(price, r["value_bp"]) if r["type"] == "percent_off" else min(r["amount"], price)
                best = max(best, s)
        p = price - best
        for r in stack:
            if _match(r["target"], sku, cat) and p:
                p -= pct_of(p, r["value_bp"]) if r["type"] == "percent_off" else min(r["amount"], p)
        return price - p

    def app_saving(r, us):
        """Best saving of using exactly units `us` as one application of r, or None."""
        best = None
        if r["type"] == "bundle_price":
            slots = []
            for it in r["items"]:
                slots += [it["target"]] * it["qty"]
            for perm in set(permutations(us)):
                if all(_match(t, u[0], u[1]) for t, u in zip(slots, perm)):
                    s = sum(u[2] for u in us) - r["price"]
                    best = s if best is None else max(best, s)
                    break
        else:
            x, y = r["buy"]["qty"], r["get"]["qty"]
            idx = range(len(us))
            for gi in combinations(idx, y):
                get = [us[i] for i in gi]
                buy = [us[i] for i in idx if i not in gi]
                if len(buy) != x:
                    continue
                if not all(_match(r["get"]["target"], u[0], u[1]) for u in get):
                    continue
                if not all(_match(r["buy"]["target"], u[0], u[1]) for u in buy):
                    continue
                if max(u[2] for u in get) > min(u[2] for u in buy):
                    continue
                s = sum(u[2] for u in get)
                best = s if best is None else max(best, s)
        return best

    sizes = {}
    for r in combos:
        sizes[r["id"]] = (r["buy"]["qty"] + r["get"]["qty"]) if r["type"] == "buy_x_get_y" else sum(i["qty"] for i in r["items"])

    @lru_cache(maxsize=None)
    def best(remaining: tuple) -> int:
        if not remaining:
            return 0
        first, rest = remaining[0], remaining[1:]
        val = leaf(units[first]) + best(rest)
        for r in combos:
            k = sizes[r["id"]] - 1
            for others in combinations(rest, k):
                s = app_saving(r, [units[i] for i in (first,) + others])
                if s is not None:
                    left = tuple(i for i in rest if i not in others)
                    val = max(val, s + best(left))
        return val

    item = best(tuple(range(len(units))))
    net = gross - item
    order = 0
    for r in orders:
        if gross >= r["threshold"]:
            order = max(order, pct_of(net, r["value_bp"]) if r.get("value_bp") else min(r["amount"], net))
    return gross - item - order
