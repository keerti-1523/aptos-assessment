"""The 40-cart golden pack. Expected totals were worked out by hand (see each note) and are
independently re-checked by the brute-force oracle in tests/test_golden.py.

Run `python -m harness.golden_pack` to (re)write harness/golden.json.
"""
import json
from pathlib import Path


def L(lid, sku, cat, price, qty=1):
    return {"line_id": lid, "sku": sku, "category": cat, "unit_price": price, "qty": qty}


SH = lambda q=1, lid="shirt": L(lid, "SH1", "shirts", 2000, q)       # noqa: E731
SH2 = lambda q=1, lid="shirt2": L(lid, "SH2", "shirts", 2500, q)     # noqa: E731
CP = lambda q=1, lid="cap": L(lid, "CP1", "caps", 1000, q)           # noqa: E731
CP2 = lambda q=1, lid="cap2": L(lid, "CP2", "caps", 1500, q)         # noqa: E731
SK = lambda q=1, lid="socks": L(lid, "SK1", "socks", 500, q)         # noqa: E731

X = {"id": "X", "type": "buy_x_get_y", "buy": {"target": {"category": "shirts"}, "qty": 2},
     "get": {"target": {"category": "caps"}, "qty": 1}}
Y = {"id": "Y", "type": "percent_off", "target": {"category": "shirts"}, "value_bp": 4000}
B2G1 = {"id": "B2G1", "type": "buy_x_get_y", "buy": {"target": {"category": "shirts"}, "qty": 2},
        "get": {"target": {"category": "shirts"}, "qty": 1}}


def pct(rid, target, bp, **kw):
    return {"id": rid, "type": "percent_off", "target": target, "value_bp": bp, **kw}


def amt(rid, target, a, **kw):
    return {"id": rid, "type": "amount_off", "target": target, "amount": a, **kw}


def bundle(rid, items, price, **kw):
    return {"id": rid, "type": "bundle_price", "items": [{"target": t, "qty": q} for t, q in items], "price": price, **kw}


def thr(rid, threshold, **kw):
    return {"id": rid, "type": "spend_threshold", "threshold": threshold, **kw}


def case(name, rules, lines, expected, greedy_wrong=False, customer=None, note=""):
    return {"name": name, "rules": rules, "lines": lines, "expected_total": expected,
            "greedy_wrong": greedy_wrong, "customer": customer, "note": note}


CASES = [
    # --- the PDF's worked examples ---
    case("pdf_greedy_is_wrong", [X, Y], [SH(2), CP()], 3400, True, note="Y on both shirts; greedy takes X first and pays 4000"),
    case("pdf_exclusivity_group", [pct("P", {"category": "shirts"}, 1000, group="g"),
                                   pct("Q", {"category": "shirts"}, 1500, group="g")], [SH(2)], 3400, note="Q 15% wins"),
    case("pdf_tie_break", [amt("B", {"sku": "SH1"}, 500, priority=1), amt("A", {"sku": "SH1"}, 500, priority=5),
                           amt("C", {"sku": "SH1"}, 500, priority=5)], [SH()], 1500, note="A: priority 5, then lower id"),
    case("pdf_exact_spread", [thr("T", 3000, amount=1000)],
         [L("l1", "a", "x", 1000), L("l2", "b", "x", 1000), L("l3", "c", "x", 1000)], 2000, note="333/333/334"),
    # --- greedy is wrong (8+) ---
    case("gw_bundle_vs_per_unit", [bundle("BUN", [({"sku": "SH1"}, 1), ({"sku": "CP1"}, 1)], 2500),
                                   pct("C20", {"category": "caps"}, 2000), pct("S20", {"category": "shirts"}, 2000)],
         [SH(), CP()], 2400, True, note="per-unit 400+200 beats bundle 500"),
    case("gw_b2g1_vs_pct", [B2G1, Y], [SH(3)], 3600, True, note="40% x3 = 2400 beats one free shirt 2000"),
    case("gw_nested_bundles", [bundle("BIG", [({"sku": "A"}, 1), ({"sku": "B"}, 1), ({"sku": "C"}, 1)], 6000),
                               bundle("AB", [({"sku": "A"}, 1), ({"sku": "B"}, 1)], 3000), pct("C20", {"sku": "C"}, 2000)],
         [L("a", "A", "t", 2000), L("b", "B", "t", 2000), L("c", "C", "u", 3500)], 5800, True,
         note="AB (1000) + 20% C (700) beats BIG (1500)"),
    case("gw_bxgy_blocking", [{"id": "B1G1", "type": "buy_x_get_y", "buy": {"target": {"category": "t"}, "qty": 1},
                               "get": {"target": {"category": "t"}, "qty": 1}}, amt("A15", {"sku": "A"}, 1500)],
         [L("a", "A", "t", 3000), L("b", "B", "t", 2600), L("c", "C", "t", 2500)], 4100, True,
         note="B1G1 on (B, C) frees 2500 and A keeps 1500 off; greedy frees B with A and loses A's discount"),
    case("gw_exclusive_combo_vs_pct", [dict(B2G1, group="g"), pct("P35", {"category": "shirts"}, 3500, group="g")],
         [SH(3)], 3900, True, note="35% x3 = 2100 beats B2G1 2000"),
    case("gw_stackable_vs_combo", [{"id": "CB1G1", "type": "buy_x_get_y", "buy": {"target": {"category": "caps"}, "qty": 1},
                                    "get": {"target": {"category": "caps"}, "qty": 1}},
                                   pct("C50", {"category": "caps"}, 5000), pct("CS10", {"category": "caps"}, 1000, stackable=True)],
         [CP(2)], 900, True, note="(500 + 50) x 2 = 1100 beats one free cap 1000"),
    case("gw_x_with_third_shirt", [X, Y], [SH(3), CP()], 4600, True, note="Y x3 = 2400 beats X 1000 + Y 800"),
    case("gw_sock_bundle", [bundle("SOCK2", [({"sku": "SK1"}, 2)], 600), amt("SK250", {"sku": "SK1"}, 250)],
         [SK(2)], 500, True, note="250 x2 beats bundle saving 400"),
    # --- rule semantics ---
    case("bxgy_cheapest_free", [{"id": "B1G1", "type": "buy_x_get_y", "buy": {"target": {"category": "t"}, "qty": 1},
                                 "get": {"target": {"category": "t"}, "qty": 1}}],
         [L("a", "A", "t", 3000), L("b", "B", "t", 1000)], 3000),
    case("bundle_basic", [bundle("BUN", [({"sku": "SH1"}, 1), ({"sku": "CP1"}, 1)], 2500)], [SH(), CP()], 2500),
    case("stackable_after_non_stackable", [Y, pct("S10", {"category": "shirts"}, 1000, stackable=True)], [SH(2)], 2160),
    case("threshold_on_gross", [Y, thr("T", 5000, value_bp=1000)], [SH(2), CP()], 3060, note="gross 5000 qualifies; 10% of 3400"),
    case("amount_capped_at_price", [amt("BIG", {"sku": "CP1"}, 1500)], [CP()], 0),
    case("percent_rounds_half_up", [pct("P15", {"sku": "Z"}, 1500)], [L("z", "Z", "z", 1999)], 1699, note="299.85 -> 300"),
    case("no_rules", [], [SH(2)], 4000),
    case("nth_visit_hit", [amt("N3", {"sku": "CP1"}, 300, nth_visit=3)], [CP()], 700,
         customer={"customer_id": "c1", "visits_this_month": 2, "blocked_promos": []}),
    case("nth_visit_miss", [amt("N3", {"sku": "CP1"}, 300, nth_visit=3)], [CP()], 1000,
         customer={"customer_id": "c1", "visits_this_month": 0, "blocked_promos": []}),
    case("limit_with_customer", [amt("ONCE", {"sku": "CP1"}, 500, limit_days=30)], [CP()], 500,
         customer={"customer_id": "c1", "visits_this_month": 0, "blocked_promos": []}),
    case("limit_anonymous", [amt("ONCE", {"sku": "CP1"}, 500, limit_days=30)], [CP()], 1000),
    case("limit_already_used", [amt("ONCE", {"sku": "CP1"}, 500, limit_days=30)], [CP()], 1000,
         customer={"customer_id": "c1", "visits_this_month": 0, "blocked_promos": ["ONCE"]}),
    case("threshold_below", [thr("T", 5000, amount=1000)], [CP()], 1000),
    case("two_thresholds_best_wins", [thr("T1", 2000, amount=300), thr("T2", 4000, value_bp=1000)], [SH(2), CP()], 4500),
    case("threshold_tie", [thr("T1", 3000, value_bp=1000), thr("T2", 3000, amount=400)], [SH(2)], 3600),
    case("group_item_beats_order", [thr("T", 3000, amount=1000, group="g"), dict(Y, group="g")], [SH(2)], 2400),
    case("group_order_beats_item", [thr("T", 3000, amount=2000, group="g"), dict(Y, group="g")], [SH(2)], 2000, True,
         note="greedy grabs Y (800/unit) and locks the group"),
    case("two_groups", [pct("S10", {"category": "shirts"}, 1000, group="g1"), pct("S20", {"category": "shirts"}, 2000, group="g1"),
                        pct("C10", {"category": "caps"}, 1000, group="g2"), pct("C30", {"category": "caps"}, 3000, group="g2")],
         [SH(2), CP()], 3900),
    case("stackable_amount", [Y, amt("SA", {"category": "shirts"}, 100, stackable=True)], [SH()], 1100),
    case("bxgy_not_applicable", [X], [SH(2)], 4000),
    case("bundle_not_beneficial", [bundle("BUN", [({"sku": "SH1"}, 1), ({"sku": "CP1"}, 1)], 3500)], [SH(), CP()], 3000),
    case("b2g1_qty6", [B2G1], [SH(6)], 8000),
    case("b2g1_free_is_cheapest", [B2G1], [SH(2), SH2(1)], 4500),
    case("b2g1_five_mixed", [B2G1], [SH2(3), SH(2)], 9000, note="(2500,2500,2500) frees 2500"),
    case("bundle_category_slots", [bundle("SC", [({"category": "shirts"}, 1), ({"category": "caps"}, 1)], 2500)],
         [SH(), SH2(), CP(), CP2()], 5000, note="(2500+1500) and (2000+1000) bundles: 1500 + 500"),
    case("best_per_unit_rule", [pct("S10", {"category": "shirts"}, 1000), pct("SH25", {"sku": "SH1"}, 2500)],
         [SH(), SH2()], 3750),
    case("order_pct_after_items", [Y, thr("T", 1000, value_bp=1000)], [SH()], 1080),
    case("mixed_everything", [X, Y, bundle("SOCK2", [({"sku": "SK1"}, 2)], 600), thr("T", 5000, amount=500),
                              pct("CS5", {"category": "caps"}, 500, stackable=True)],
         [SH(3), CP(), SK(2)], 4650, True, note="Y x3 2400 + cap stack 50 + socks 400 + order 500"),
]

assert len(CASES) == 40, len(CASES)
assert sum(c["greedy_wrong"] for c in CASES) >= 8

if __name__ == "__main__":
    out = Path(__file__).with_name("golden.json")
    out.write_text(json.dumps(CASES, indent=1))
    print(f"wrote {len(CASES)} cases to {out}")
