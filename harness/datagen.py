"""Deterministic data generator: a catalogue, 500 rules and realistic 30-line carts.

Catalogue density matters for the search: a small catalogue packed into few categories means
many rules collide on the same SKUs, which is the adversarial case the node budget exists for.
The default here (2,000 SKUs / 100 categories) models a real 50-branch chain's catalogue; use
`dense_catalogue`/`dense_rules` for the deliberately adversarial stress case (see
harness/check.py's `stress_budget`, and DESIGN.md's "known limits").
"""
import random

PRICES = [499, 999, 1499, 1999, 2999, 4999]


def catalogue(seed: int = 1, n_skus: int = 2000, n_cats: int = 100):
    rng = random.Random(seed)
    cats = [f"c{i}" for i in range(n_cats)]
    return [(f"s{i}", rng.choice(cats), rng.choice(PRICES)) for i in range(n_skus)], cats


def dense_catalogue(seed: int = 1):
    """Deliberately adversarial: few categories, so category-wide rules collide constantly."""
    return catalogue(seed, n_skus=300, n_cats=20)


def rules(seed: int = 1, n: int = 500, skus=None, cats=None):
    if skus is None:
        skus, cats = catalogue(seed)
    rng = random.Random(seed + 1)

    def tgt():
        return {"sku": rng.choice(skus)[0]} if rng.random() < 0.6 else {"category": rng.choice(cats)}

    out = []
    for i in range(n):
        k = rng.choices(["percent_off", "amount_off", "buy_x_get_y", "bundle_price", "spend_threshold"],
                        [40, 25, 15, 15, 5])[0]
        r = {"id": f"R{i:03d}", "type": k, "priority": rng.randint(0, 9)}
        if k == "percent_off":
            r.update(target=tgt(), value_bp=rng.choice([500, 1000, 2000, 3000]), stackable=rng.random() < 0.1)
        elif k == "amount_off":
            r.update(target=tgt(), amount=rng.choice([100, 200, 500]), stackable=rng.random() < 0.1)
        elif k == "buy_x_get_y":
            r.update(buy={"target": tgt(), "qty": rng.randint(1, 3)}, get={"target": tgt(), "qty": 1})
        elif k == "bundle_price":
            r.update(items=[{"target": tgt(), "qty": rng.randint(1, 2)} for _ in range(rng.randint(2, 3))],
                     price=rng.choice([1999, 2999, 4999]))
        else:
            r.update(threshold=rng.choice([5000, 10000, 20000]), value_bp=500)
        if rng.random() < 0.15:
            r["group"] = f"g{rng.randint(0, 5)}"
        if rng.random() < 0.03:
            r["limit_days"] = 30
        out.append(r)
    return out


def dense_rules(seed: int = 1, n: int = 500):
    skus, cats = dense_catalogue(seed)
    return rules(seed, n, skus, cats)


def carts(seed: int = 2, count: int = 300, n_lines: int = 30, skus=None):
    if skus is None:
        skus, _ = catalogue(1)
    rng = random.Random(seed)
    for _ in range(count):
        picks = rng.sample(skus, n_lines)
        yield [{"line_id": f"L{j}", "sku": s, "category": c, "unit_price": p, "qty": rng.randint(1, 3)}
               for j, (s, c, p) in enumerate(picks)]
