"""Invariant checker that drives the running service over HTTP (through the load balancer).

    python -m harness.check --url http://localhost:8080 golden determinism replay redemption_race

Exits non-zero if any invariant fails. Each check prints one PASS/FAIL line.
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx

from harness import datagen
from harness.golden_pack import CASES


def wait_healthy(c: httpx.Client, seconds: float = 60) -> None:
    """Replicas may still be starting right after `docker compose up -d`; wait instead of failing."""
    import time
    deadline = time.monotonic() + seconds
    while True:
        try:
            r = c.get("/health")
            if r.status_code == 200:
                return
            last = f"HTTP {r.status_code}: {r.text[:200]}"
        except httpx.HTTPError as e:
            last = repr(e)
        if time.monotonic() > deadline:
            raise SystemExit(f"service not healthy after {seconds:.0f}s; last answer: {last}")
        time.sleep(1)


def publish(c: httpx.Client, rules: list[dict]) -> dict:
    """Publish and return read-your-writes headers, so the next quote sees this version on any replica."""
    r = c.post("/rulesets", json={"rules": rules})
    r.raise_for_status()
    return {"X-Min-Version": str(r.json()["version"])}


def money_invariants(q: dict) -> list[str]:
    errs = []
    if sum(l["net"] for l in q["lines"]) != q["total"]:
        errs.append("line nets do not sum to total")
    if sum(l["order_discount"] for l in q["lines"]) != q["order_discount"]:
        errs.append("order discount allocations do not sum")
    if sum(l["item_discount"] for l in q["lines"]) != q["item_discount"]:
        errs.append("item discount allocations do not sum")
    if sum(a["saving"] for a in q["trace"]["applied"]) != q["subtotal"] - q["total"]:
        errs.append("applied savings do not reconcile")
    if q["version"] != q["trace"]["version"]:
        errs.append("trace version mismatch")
    return errs


def check_golden(c: httpx.Client) -> bool:
    ran, bad = 0, []
    for case in CASES:
        if case["customer"]:
            continue  # customer-context cases need order history; covered by tests/test_golden.py
        h = publish(c, case["rules"])
        q = c.post("/quotes", json={"lines": case["lines"]}, headers=h).json()
        ran += 1
        errs = money_invariants(q)
        if q["total"] != case["expected_total"]:
            errs.append(f"total {q['total']} != expected {case['expected_total']}")
        if errs:
            bad.append((case["name"], errs))
    gw = sum(1 for case in CASES if case["greedy_wrong"] and not case["customer"])
    ok = not bad
    print(f"{'PASS' if ok else 'FAIL'} golden: {ran - len(bad)}/{ran} carts match over HTTP ({gw} where greedy is wrong)")
    for name, errs in bad:
        print(f"     {name}: {errs}")
    return ok


def check_determinism(c: httpx.Client, n: int = 1000) -> bool:
    h = publish(c, datagen.rules())
    cart = next(datagen.carts(seed=99, count=1))
    seen, errs = set(), []
    for _ in range(n):
        q = c.post("/quotes", json={"lines": cart}, headers=h).json()
        errs += money_invariants(q)
        q.pop("quote_id")
        seen.add(json.dumps(q, sort_keys=True))
    ok = len(seen) == 1 and not errs
    print(f"{'PASS' if ok else 'FAIL'} determinism: same 30-line cart priced {n}x across replicas -> "
          f"{len(seen)} distinct result(s){'; ' + errs[0] if errs else ''}")
    return ok


def check_replay(c: httpx.Client, n: int = 200) -> bool:
    """DoD: publish a new version mid-load; 200 old quotes must still replay to their own total."""
    h = publish(c, datagen.rules(seed=5))
    cart = next(datagen.carts(seed=42, count=1))
    quotes = [c.post("/quotes", json={"lines": cart}, headers=h).json() for _ in range(n)]
    publish(c, datagen.rules(seed=6))  # version bump mid-load
    bad = []
    for q in quotes:
        r = c.get(f"/quotes/{q['quote_id']}/replay")
        rj = r.json()
        if r.status_code != 200 or not rj.get("matches") or rj["total"] != q["total"] or rj["version"] != q["version"]:
            bad.append(q["quote_id"])
    ok = not bad
    print(f"{'PASS' if ok else 'FAIL'} replay: {n - len(bad)}/{n} old quotes replay to their original "
          f"total after a version was published mid-load")
    return ok


def check_redemption_race(c: httpx.Client, base_url: str, n: int = 200) -> bool:
    """DoD: 200 concurrent redemptions of a once-per-30-days offer, across replicas -> exactly 1 wins."""
    cust = f"race-{uuid.uuid4().hex[:8]}"
    rules = [{"id": "ONCE", "type": "amount_off", "target": {"sku": "RACE1"}, "amount": 500, "limit_days": 30},
             {"id": "BASE", "type": "percent_off", "target": {"sku": "RACE1"}, "value_bp": 1000}]
    h = publish(c, rules)
    cart = [{"line_id": "l", "sku": "RACE1", "category": "race", "unit_price": 2000, "qty": 1}]
    quotes = [c.post("/quotes", json={"lines": cart, "customer_id": cust}, headers=h).json() for _ in range(n)]
    if not all(any(a["rule"] == "ONCE" for a in q["trace"]["applied"]) for q in quotes):
        print("FAIL redemption_race: ONCE was not applied on every quote before redeeming")
        return False

    def redeem(q):
        with httpx.Client(base_url=base_url, timeout=30) as cc:  # own client per thread: load-balances independently
            r = cc.post("/orders", json={"quote_id": q["quote_id"]}, headers={"Idempotency-Key": uuid.uuid4().hex})
            return r.json()

    with ThreadPoolExecutor(n) as ex:
        orders = list(ex.map(redeem, quotes))
    winners = [o for o in orders if "ONCE" in o.get("claims", [])]
    losers = [o for o in orders if "ONCE" not in o.get("claims", [])]
    reasons_ok = all({"rule": "ONCE", "reason": "customer_limit_used"} in o.get("trace", {}).get("rejected", [])
                     for o in losers)
    ok = len(winners) == 1 and len(losers) == n - 1 and reasons_ok
    print(f"{'PASS' if ok else 'FAIL'} redemption_race: {len(winners)}/{n} concurrent redemptions across "
          f"replicas won the once-per-30-days claim (expected exactly 1); losers repriced and traced correctly: {reasons_ok}")
    return ok


def check_stress_budget(c: httpx.Client, n: int = 30) -> bool:
    """Adversarial, deliberately dense catalogue (see DESIGN's known limits): the search budget
    must still return a correct, reconciled quote, every time, however much it has to truncate."""
    h = publish(c, datagen.dense_rules(seed=9))
    skus, _ = datagen.dense_catalogue(9)
    bad, truncated = [], 0
    for cart in datagen.carts(seed=77, count=n, skus=skus):
        r = c.post("/quotes", json={"lines": cart}, headers=h)
        if r.status_code != 201:
            bad.append(("http", r.status_code))
            continue
        q = r.json()
        errs = money_invariants(q)
        if errs:
            bad.append((q["quote_id"], errs))
        truncated += q["trace"]["search"]["truncated"]
    ok = not bad
    print(f"{'PASS' if ok else 'FAIL'} stress_budget: {n - len(bad)}/{n} dense-catalogue quotes stayed "
          f"correct and reconciled ({truncated}/{n} hit the search budget and finished greedily)")
    return ok


CHECKS = {"golden": check_golden, "determinism": check_determinism, "replay": check_replay,
          "redemption_race": lambda c: check_redemption_race(c, str(c.base_url)),
          "stress_budget": check_stress_budget}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8080")
    ap.add_argument("checks", nargs="*", default=list(CHECKS))
    args = ap.parse_args()
    with httpx.Client(base_url=args.url, timeout=30) as c:
        wait_healthy(c)
        results = [CHECKS[name](c) for name in args.checks]
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
