"""Service tests against a real Postgres (DATABASE_URL). Skipped if no database is reachable."""
import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from app.service import Conflict, Service

DSN = os.environ.get("TEST_DATABASE_URL", "postgresql://postgres@localhost:5432/promo_test")


@pytest.fixture(scope="module")
def svc():
    admin = DSN.rsplit("/", 1)[0] + "/postgres"
    try:
        with psycopg.connect(admin, autocommit=True) as c:
            c.execute("DROP DATABASE IF EXISTS promo_test WITH (FORCE)")
            c.execute("CREATE DATABASE promo_test")
    except psycopg.OperationalError:
        pytest.skip("no Postgres available")
    s = Service(DSN, pool_size=40)
    s.migrate()
    yield s
    s.close()


CART = [{"line_id": "shirt", "sku": "SH1", "category": "shirts", "unit_price": 2000, "qty": 2},
        {"line_id": "cap", "sku": "CP1", "category": "caps", "unit_price": 1000, "qty": 1}]
ONCE = {"id": "ONCE", "type": "amount_off", "target": {"sku": "CP1"}, "amount": 500, "limit_days": 30}
FALLBACK = {"id": "TEN", "type": "percent_off", "target": {"sku": "CP1"}, "value_bp": 1000}


def key():
    return uuid.uuid4().hex


def test_publish_rejects_invalid_set_atomically(svc):
    v = svc.publish([FALLBACK])["version"]
    with pytest.raises(Exception):
        svc.publish([FALLBACK, {"id": "bad", "type": "nope"}])
    with svc.pool.connection() as c:
        assert svc.active_version(c) == v


def test_quote_records_version_and_is_persisted(svc):
    v = svc.publish([ONCE, FALLBACK])["version"]
    q = svc.quote(CART, "cust-quote")
    assert q["version"] == v and q["trace"]["version"] == v
    assert svc.get_quote(q["quote_id"])["total"] == q["total"]


def test_idempotent_order_replay_returns_same_order(svc):
    svc.publish([ONCE, FALLBACK])
    q = svc.quote(CART, "cust-idem")
    k = key()
    s1, o1 = svc.create_order(q["quote_id"], k)
    s2, o2 = svc.create_order(q["quote_id"], k)
    assert (s1, o1) == (s2, o2)
    with svc.pool.connection() as c:
        assert c.execute("SELECT count(*) AS n FROM orders WHERE idem_key = %s", (k,)).fetchone()["n"] == 1


def test_concurrent_same_idempotency_key_creates_one_order(svc):
    svc.publish([ONCE, FALLBACK])
    q = svc.quote(CART, "cust-idem-race")
    k = key()
    with ThreadPoolExecutor(10) as ex:
        outs = list(ex.map(lambda _: svc.create_order(q["quote_id"], k), range(10)))
    assert len({o["order_id"] for _, o in outs}) == 1


def test_once_per_30_days_exactly_one_of_many_concurrent_redemptions(svc):
    svc.publish([ONCE, FALLBACK])
    cust = "cust-race"
    quotes = [svc.quote(CART, cust) for _ in range(40)]
    assert all(any(a["rule"] == "ONCE" for a in q["trace"]["applied"]) for q in quotes)
    with ThreadPoolExecutor(40) as ex:
        orders = list(ex.map(lambda q: svc.create_order(q["quote_id"], key())[1], quotes))
    winners = [o for o in orders if "ONCE" in o["claims"]]
    losers = [o for o in orders if "ONCE" not in o["claims"]]
    assert len(winners) == 1 and len(losers) == 39
    for o in losers:  # repriced under the same version without the offer, and the trace says why
        assert o["repriced"] and {"rule": "ONCE", "reason": "customer_limit_used"} in o["trace"]["rejected"]
        assert [a["rule"] for a in o["trace"]["applied"]] == ["TEN"]


def test_abandoned_order_releases_claim_and_confirm_consumes_it(svc):
    svc.publish([ONCE, FALLBACK])
    cust = "cust-abandon"
    _, o1 = svc.create_order(svc.quote(CART, cust)["quote_id"], key())
    assert o1["claims"] == ["ONCE"]
    svc.cancel_order(o1["order_id"])
    _, o2 = svc.create_order(svc.quote(CART, cust)["quote_id"], key())
    assert o2["claims"] == ["ONCE"]  # claim was free again
    svc.confirm_order(o2["order_id"])
    q3 = svc.quote(CART, cust)  # within 30 days: not offered at quote time
    assert {"rule": "ONCE", "reason": "customer_limit_used"} in q3["trace"]["rejected"]


def test_expired_pending_claim_can_be_taken_and_original_confirm_fails(svc):
    svc.publish([ONCE, FALLBACK])
    cust = "cust-expire"
    _, o1 = svc.create_order(svc.quote(CART, cust)["quote_id"], key())
    with svc.pool.connection() as c:  # simulate the 15-minute hold passing
        c.execute("UPDATE customer_claims SET expires_at = now() - interval '1 second' WHERE order_id = %s",
                  (o1["order_id"],))
    _, o2 = svc.create_order(svc.quote(CART, cust)["quote_id"], key())
    assert o2["claims"] == ["ONCE"]
    with pytest.raises(Conflict) as e:
        svc.confirm_order(o1["order_id"])
    assert e.value.code == "CLAIM_LOST"


def test_nth_visit_counts_confirmed_orders(svc):
    svc.publish([{"id": "THIRD", "type": "amount_off", "target": {"sku": "CP1"}, "amount": 300, "nth_visit": 3}])
    cust = "cust-visits"
    for expected in (False, False, True):
        q = svc.quote(CART, cust)
        assert any(a["rule"] == "THIRD" for a in q["trace"]["applied"]) is expected
        _, o = svc.create_order(q["quote_id"], key())
        svc.confirm_order(o["order_id"])


def test_replay_matches_quote_under_its_own_version(svc):
    svc.publish([ONCE, FALLBACK])
    q = svc.quote(CART, None)
    v1 = q["version"]
    svc.publish([FALLBACK])  # publish a newer version in between; replay must still use v1
    replay = svc.replay_quote(q["quote_id"])
    assert replay["matches"] and replay["total"] == q["total"] and replay["version"] == v1
    assert replay["trace"] == q["trace"]


def test_replay_endpoint_over_many_old_quotes_after_mid_load_publish(svc):
    svc.publish([ONCE, FALLBACK])
    quotes = [svc.quote(CART, None) for _ in range(200)]
    svc.publish([FALLBACK])  # version bump mid-load, like the panel's live run
    svc.publish([ONCE, FALLBACK, {"id": "NEW", "type": "amount_off", "target": {"sku": "SH1"}, "amount": 50}])
    for q in quotes:
        replay = svc.replay_quote(q["quote_id"])
        assert replay["matches"] and replay["total"] == q["total"]


def test_active_version_cache_updates_without_a_db_round_trip(svc):
    svc.start_version_listener()
    v = svc.publish([FALLBACK])["version"]
    for _ in range(50):
        if svc._active_version == v:
            break
        import time as _t
        _t.sleep(0.05)
    assert svc._active_version == v
    # simulate a missed NOTIFY: another process moves the pointer without publish()'s own cache update
    v2 = svc.publish([FALLBACK, ONCE])["version"]
    with svc._lock:
        svc._active_version = v  # roll the cache back, as if this replica missed the NOTIFY
    import time as _t
    _t.sleep(1.3)  # the 1s poll fallback should pick it back up
    assert svc._active_version == v2


def test_min_version_token_gives_read_your_writes_on_a_stale_process(svc):
    old = svc.publish([FALLBACK])["version"]
    new = svc.publish([ONCE, FALLBACK])["version"]
    with svc._lock:
        svc._active_version = old  # this process has not received the NOTIFY yet
    assert svc.quote(CART, None)["version"] == old  # without the token: stale but self-consistent
    with svc._lock:
        svc._active_version = old
    assert svc.quote(CART, None, min_version=new)["version"] == new  # with it: the new version


def test_partial_return_refunds_net_paid(svc):
    svc.publish([{"id": "T", "type": "spend_threshold", "threshold": 3000, "amount": 1000}])
    lines = [{"line_id": f"l{i}", "sku": f"s{i}", "category": "x", "unit_price": 1000, "qty": 1} for i in range(3)]
    _, o = svc.create_order(svc.quote(lines, None)["quote_id"], key())
    svc.confirm_order(o["order_id"])
    assert svc.return_lines(o["order_id"], ["l2"])["total_refund"] == 666
    with pytest.raises(Conflict):
        svc.return_lines(o["order_id"], ["l2"])
