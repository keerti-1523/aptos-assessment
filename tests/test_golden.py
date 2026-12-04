"""Golden pack: engine == hand-worked expected == brute-force oracle; greedy baseline is wrong where marked."""
import pytest

from app.engine import CustomerCtx, _eligibility, price_cart
from app.rules import compile_ruleset
from harness.golden_pack import CASES
from harness.greedy_baseline import greedy_total
from harness.oracle import oracle_total


def ctx_of(c):
    cu = c["customer"]
    return CustomerCtx(cu["customer_id"], cu["visits_this_month"], frozenset(cu["blocked_promos"])) if cu else CustomerCtx()


def eligible_raw(c):
    rs = compile_ruleset(1, c["rules"])
    ok = {r.id for r in rs.rules if _eligibility(r, ctx_of(c), {}) is None}
    return [r for r in c["rules"] if r["id"] in ok]


@pytest.mark.parametrize("c", CASES, ids=[c["name"] for c in CASES])
def test_golden(c):
    got = price_cart(compile_ruleset(1, c["rules"]), c["lines"], ctx_of(c))
    assert got["total"] == c["expected_total"]
    assert oracle_total(eligible_raw(c), c["lines"]) == c["expected_total"]
    greedy = greedy_total(eligible_raw(c), c["lines"])
    assert (greedy != c["expected_total"]) == c["greedy_wrong"]
    assert greedy >= c["expected_total"]  # greedy is never better than optimal


def test_pack_shape():
    assert len(CASES) == 40 and sum(c["greedy_wrong"] for c in CASES) >= 8
