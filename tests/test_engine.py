"""Engine tests aimed at risk: optimality, determinism, exact money, rule semantics."""
import json
import random

import pytest

from app.engine import CustomerCtx, price_cart
from app.money import spread
from app.rules import RuleError, compile_ruleset
from harness.oracle import oracle_total


def line(lid, sku, cat, price, qty=1):
    return {"line_id": lid, "sku": sku, "category": cat, "unit_price": price, "qty": qty}


def price(rules, lines, version=1, **kw):
    return price_cart(compile_ruleset(version, rules), lines, **kw)


SHIRTS_CAP = [line("shirt", "SH1", "shirts", 2000, 2), line("cap", "CP1", "caps", 1000)]
RULE_X = {"id": "X", "type": "buy_x_get_y", "buy": {"target": {"category": "shirts"}, "qty": 2},
          "get": {"target": {"category": "caps"}, "qty": 1}}
RULE_Y = {"id": "Y", "type": "percent_off", "target": {"category": "shirts"}, "value_bp": 4000}


# ---- PDF worked examples ------------------------------------------------------------

def test_greedy_is_wrong_example():
    r = price([RULE_X, RULE_Y], SHIRTS_CAP, version=12)
    assert r["total"] == 3400
    assert r["trace"]["applied"] == [{"rule": "Y", "promo_id": "Y", "type": "percent_off",
                                      "units": ["shirt#1", "shirt#2"], "saving": 1600, "applications": 2}]
    assert {"rule": "X", "reason": "worse_total"} in r["trace"]["rejected"]
    assert r["trace"]["version"] == 12


def test_exclusivity_group_picks_lower_total_and_traces_the_other():
    rules = [{"id": "P", "type": "percent_off", "target": {"category": "shirts"}, "value_bp": 1000, "group": "g"},
             {"id": "Q", "type": "percent_off", "target": {"category": "shirts"}, "value_bp": 1500, "group": "g"}]
    r = price(rules, SHIRTS_CAP)
    assert [a["rule"] for a in r["trace"]["applied"]] == ["Q"]
    assert {"rule": "P", "reason": "exclusive_with:Q"} in r["trace"]["rejected"]
    assert r["total"] == 5000 - 600


def test_tie_break_is_deterministic_and_prefers_priority():
    rules = [{"id": "B", "type": "amount_off", "target": {"sku": "SH1"}, "amount": 500, "priority": 1},
             {"id": "A", "type": "amount_off", "target": {"sku": "SH1"}, "amount": 500, "priority": 5},
             {"id": "C", "type": "amount_off", "target": {"sku": "SH1"}, "amount": 500, "priority": 5}]
    rs = compile_ruleset(1, rules)
    outs = {json.dumps(price_cart(rs, SHIRTS_CAP), sort_keys=True) for _ in range(1000)}
    assert len(outs) == 1
    applied = json.loads(outs.pop())["trace"]["applied"]
    assert [a["rule"] for a in applied] == ["A"]  # priority 5 beats 1; then lower id A beats C


def test_exact_spread_of_order_discount_and_partial_return():
    rules = [{"id": "T", "type": "spend_threshold", "threshold": 3000, "amount": 1000}]
    lines = [line("l1", "a", "x", 1000), line("l2", "b", "x", 1000), line("l3", "c", "x", 1000)]
    r = price(rules, lines)
    assert [l["order_discount"] for l in r["lines"]] == [333, 333, 334]
    returned = r["lines"][2]
    assert returned["net"] == 666  # refund for returning the line carrying 334


# ---- rule semantics ----------------------------------------------------------------

def test_bundle_price():
    rules = [{"id": "BUN", "type": "bundle_price", "price": 2500,
              "items": [{"target": {"sku": "SH1"}, "qty": 1}, {"target": {"sku": "CP1"}, "qty": 1}]}]
    r = price(rules, SHIRTS_CAP)
    assert r["total"] == 2500 + 2000
    bun = r["trace"]["applied"][0]
    assert bun["units"] == ["cap#1", "shirt#1"] and bun["saving"] == 500
    # saving spread over the bundle's units by price: 500 * 2000/3000, 500 * 1000/3000
    assert r["lines"][0]["unit_discounts"] == [333, 0] and r["lines"][1]["unit_discounts"] == [167]


def test_bxgy_free_unit_must_be_cheapest():
    rules = [{"id": "B1G1", "type": "buy_x_get_y", "buy": {"target": {"category": "t"}, "qty": 1},
              "get": {"target": {"category": "t"}, "qty": 1}}]
    r = price(rules, [line("a", "A", "t", 3000), line("b", "B", "t", 1000)])
    assert r["total"] == 3000  # the 1000 one is free, never the 3000 one


def test_spend_threshold_uses_gross_subtotal():
    rules = [RULE_Y, {"id": "T", "type": "spend_threshold", "threshold": 5000, "value_bp": 1000}]
    r = price(rules, SHIRTS_CAP)  # gross 5000 qualifies even though net after Y is 3400
    assert r["order_discount"] == 340 and r["total"] == 3060
    r2 = price(rules, [line("cap", "CP1", "caps", 1000)])
    assert {"rule": "T", "reason": "below_threshold"} in r2["trace"]["rejected"]


def test_stackable_applies_after_non_stackable_and_not_on_combo_units():
    rules = [RULE_Y, {"id": "S", "type": "percent_off", "target": {"category": "shirts"}, "value_bp": 1000, "stackable": True}]
    r = price(rules, SHIRTS_CAP)
    assert r["lines"][0]["unit_discounts"] == [800 + 120, 800 + 120]  # 40% then 10% of 1200


def test_nth_visit_and_customer_limits():
    rules = [{"id": "N3", "type": "amount_off", "target": {"sku": "CP1"}, "amount": 300, "nth_visit": 3},
             {"id": "ONCE", "type": "amount_off", "target": {"sku": "SH1"}, "amount": 100, "limit_days": 30}]
    anon = price(rules, SHIRTS_CAP)
    assert {"rule": "ONCE", "reason": "customer_required"} in anon["trace"]["rejected"]
    third = price(rules, SHIRTS_CAP, ctx=CustomerCtx("c1", visits_this_month=2))
    assert {a["rule"] for a in third["trace"]["applied"]} == {"N3", "ONCE"}
    used = price(rules, SHIRTS_CAP, ctx=CustomerCtx("c1", visits_this_month=0, blocked_promos=frozenset({"ONCE"})))
    reasons = {x["rule"]: x["reason"] for x in used["trace"]["rejected"]}
    assert reasons == {"N3": "condition_not_met:nth_visit", "ONCE": "customer_limit_used"}


def test_excluded_rules_carry_their_reason():
    r = price([RULE_Y], SHIRTS_CAP, excluded={"Y": "customer_limit_used"})
    assert r["total"] == 5000 and r["trace"]["rejected"] == [{"rule": "Y", "reason": "customer_limit_used"}]


def test_only_relevant_rules_are_evaluated():
    rules = [RULE_Y] + [{"id": f"Z{i}", "type": "percent_off", "target": {"sku": f"OTHER{i}"}, "value_bp": 500}
                        for i in range(500)]
    r = price(rules, SHIRTS_CAP)
    assert r["trace"]["rejected"] == [] and r["total"] == 3400  # 500 unrelated rules never surface


@pytest.mark.parametrize("bad", [
    {"id": "a", "type": "nope"},
    {"id": "a", "type": "percent_off", "target": {"sku": "x"}, "value_bp": 20000},
    {"id": "a", "type": "percent_off", "target": {"sku": "x", "category": "y"}, "value_bp": 10},
    {"id": "a", "type": "bundle_price", "items": [], "price": 1},
    {"id": "a", "type": "buy_x_get_y", "buy": {"target": {"sku": "x"}, "qty": 1}, "get": {"target": {"sku": "x"}, "qty": 1}, "stackable": True},
    {"id": "a", "type": "spend_threshold", "threshold": 1, "amount": 1, "value_bp": 1},
    {"id": "a", "type": "amount_off", "target": {"sku": "x"}, "amount": 1.5},
])
def test_invalid_rules_are_rejected(bad):
    with pytest.raises(RuleError):
        compile_ruleset(1, [bad])


def test_duplicate_rule_ids_rejected():
    with pytest.raises(RuleError):
        compile_ruleset(1, [RULE_Y, RULE_Y])


# ---- money -------------------------------------------------------------------------

def test_spread_examples():
    assert spread(1000, [1000, 1000, 1000]) == [333, 333, 334]
    assert spread(0, [0, 0]) == [0, 0]
    with pytest.raises(ValueError):
        spread(1, [0, 0])


def test_spread_always_sums_exactly():
    rng = random.Random(7)
    for _ in range(5000):
        ws = [rng.randint(0, 10_000) for _ in range(rng.randint(1, 30))]
        if sum(ws) == 0:
            continue
        total = rng.randint(0, sum(ws))
        parts = spread(total, ws)
        assert sum(parts) == total and all(0 <= p for p in parts)
        assert all(abs(p - total * w / sum(ws)) < 1 for p, w in zip(parts, ws))


# ---- optimality against the brute-force oracle ---------------------------------------

def _random_case(rng):
    skus = [("A", "t", rng.choice([500, 1000, 1999, 2000])), ("B", "t", rng.choice([700, 1000, 3000])),
            ("C", "u", rng.choice([300, 1000, 2500])), ("D", "u", rng.choice([1000, 1500]))]
    lines, n = [], 0
    for i, (sku, cat, p) in enumerate(skus):
        q = rng.randint(0, 3)
        if q and n + q <= 8:
            lines.append(line(f"l{i}", sku, cat, p, q))
            n += q
    if not lines:
        lines = [line("l0", "A", "t", 1000, 2)]

    def tgt():
        return {"sku": rng.choice("ABCD")} if rng.random() < 0.5 else {"category": rng.choice("tu")}

    rules = []
    for i in range(rng.randint(1, 6)):
        kind = rng.choice(["percent_off", "amount_off", "buy_x_get_y", "bundle_price", "spend_threshold"])
        r = {"id": f"r{i}", "type": kind, "priority": rng.randint(0, 3)}
        if kind == "percent_off":
            r.update(target=tgt(), value_bp=rng.choice([500, 1000, 2500, 4000, 5000]))
            r["stackable"] = rng.random() < 0.25
        elif kind == "amount_off":
            r.update(target=tgt(), amount=rng.choice([100, 250, 600]))
            r["stackable"] = rng.random() < 0.25
        elif kind == "buy_x_get_y":
            r.update(buy={"target": tgt(), "qty": rng.randint(1, 2)}, get={"target": tgt(), "qty": 1})
        elif kind == "bundle_price":
            r.update(items=[{"target": tgt(), "qty": rng.randint(1, 2)} for _ in range(rng.randint(1, 2))],
                     price=rng.choice([500, 1500, 2500, 4000]))
        else:
            r.update(threshold=rng.choice([0, 2000, 5000]))
            r.update(value_bp=1000) if rng.random() < 0.5 else r.update(amount=500)
        if rng.random() < 0.3:
            r["group"] = rng.choice(["g1", "g2"])
        rules.append(r)
    return rules, lines


def test_engine_matches_brute_force_oracle():
    rng = random.Random(2027)
    for case in range(1500):
        rules, lines = _random_case(rng)
        got = price(rules, lines)
        assert not got["trace"]["search"]["truncated"]
        assert got["total"] == oracle_total(rules, lines), f"case {case}: {rules} {lines}"
        # money invariants on every quote
        assert sum(l["net"] for l in got["lines"]) == got["total"]
        assert sum(l["order_discount"] for l in got["lines"]) == got["order_discount"]
        assert sum(a["saving"] for a in got["trace"]["applied"]) == got["subtotal"] - got["total"]
