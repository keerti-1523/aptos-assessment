"""Invariant checker that drives the running service over HTTP (through the load balancer).

    python -m harness.check --url http://localhost:8080 golden determinism

Exits non-zero if any invariant fails. Each check prints one PASS/FAIL line.
"""
from __future__ import annotations

import argparse
import json
import sys

import httpx

from harness import datagen
from harness.golden_pack import CASES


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
        c.post("/rulesets", json={"rules": case["rules"]}).raise_for_status()
        q = c.post("/quotes", json={"lines": case["lines"]}).json()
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
    c.post("/rulesets", json={"rules": datagen.rules()}).raise_for_status()
    cart = next(datagen.carts(seed=99, count=1))
    seen, errs = set(), []
    for _ in range(n):
        q = c.post("/quotes", json={"lines": cart}).json()
        errs += money_invariants(q)
        q.pop("quote_id")
        seen.add(json.dumps(q, sort_keys=True))
    ok = len(seen) == 1 and not errs
    print(f"{'PASS' if ok else 'FAIL'} determinism: same 30-line cart priced {n}x across replicas -> "
          f"{len(seen)} distinct result(s){'; ' + errs[0] if errs else ''}")
    return ok


CHECKS = {"golden": check_golden, "determinism": check_determinism}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8080")
    ap.add_argument("checks", nargs="*", default=list(CHECKS))
    args = ap.parse_args()
    with httpx.Client(base_url=args.url, timeout=30) as c:
        c.get("/health").raise_for_status()
        results = [CHECKS[name](c) for name in args.checks]
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
