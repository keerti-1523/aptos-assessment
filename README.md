# P3 — Promotion & Pricing Engine

Prices every cart at the **lowest valid total**, deterministically, with a trace of every rule that was applied or rejected and why. Marketing publishes rule sets as JSON. Each published set is an immutable version, and every quote records the version that priced it.

The design, including the hard core, consistency model and failure modes, is in [`docs/DESIGN.md`](docs/DESIGN.md).

## Run it

```bash
docker compose up --build        # Postgres + 2 API replicas + nginx on http://localhost:8080
```

Try it:

```bash
# publish a rule set (becomes the active version)
curl -s localhost:8080/rulesets -H 'content-type: application/json' -d '{"rules":[
  {"id":"X","type":"buy_x_get_y","buy":{"target":{"category":"shirts"},"qty":2},"get":{"target":{"category":"caps"},"qty":1}},
  {"id":"Y","type":"percent_off","target":{"category":"shirts"},"value_bp":4000}]}'

# price a cart: 2 shirts at $20 + a cap at $10 -> 3400 (greedy would say 4000)
curl -s localhost:8080/quotes -H 'content-type: application/json' -d '{"lines":[
  {"line_id":"shirt","sku":"SH1","category":"shirts","unit_price":2000,"qty":2},
  {"line_id":"cap","sku":"CP1","category":"caps","unit_price":1000,"qty":1}]}'
```

| Endpoint | Purpose |
|---|---|
| `POST /rulesets` `{rules}` | Validate the whole set, store it as a new version and make it active, in one transaction |
| `POST /quotes` `{customer_id?, lines}` | Price a cart (read-only pricing). The quote is stored for audit |
| `GET /quotes/{id}` | The stored quote |
| `POST /orders` `{quote_id}` + `Idempotency-Key` header | Redeem: claims once-per-30-days offers, repricing without any that are already used |
| `POST /orders/{id}/confirm` · `/cancel` | Confirm consumes claims. Cancel releases them |
| `POST /orders/{id}/returns` `{line_ids}` | Refunds what was actually paid for each line |
| `GET /health` | Liveness, including the DB |

Money is always integer minor units. Percentages are basis points (`4000` = 40%).

### Rule types

`percent_off` and `amount_off` (target an item `sku` or a `category`), `buy_x_get_y` (the free units must be the cheapest of the application), `bundle_price`, and `spend_threshold` (qualifies on the gross subtotal). Any rule may also carry:
- `priority` (used for tie-breaks)
- `group` (exclusivity: at most one rule from a group applies per cart)
- `stackable` (per-unit rules only)
- `nth_visit` (applies only on the customer's Nth confirmed order this month)
- `limit_days` (once per customer per N days)

## Tests and harness

```bash
# unit + concurrency tests (engine, golden pack, Postgres-backed service tests)
docker compose run --rm -e TEST_DATABASE_URL=postgresql://postgres:postgres@db:5432/promo_test api1 pytest -q

# invariant checker over HTTP, through the load balancer
docker compose run --rm api1 python -m harness.check --url http://lb
```

| What | Where |
|---|---|
| 40-cart golden pack, 11 of them where greedy is wrong. Expected totals were worked by hand and re-checked by the oracle | `harness/golden_pack.py`, `tests/test_golden.py` |
| Brute-force oracle, plus 1,500 random carts where the engine must equal it | `harness/oracle.py`, `tests/test_engine.py` |
| Greedy baseline, showing where greedy fails | `harness/greedy_baseline.py` |
| Exact-sum spread on 5,000 random splits; same cart priced 1,000 times gives identical output | `tests/test_engine.py` |
| Exactly 1 of 40 concurrent redemptions wins; concurrent idempotent replays; abandoned and expired claims | `tests/test_service.py` |
| Data generator (catalogue, 500 rules, 30-line carts) | `harness/datagen.py` |
| HTTP invariant checker (golden pack, determinism across replicas, money invariants on every quote) | `harness/check.py` |

## Known limits

- **Search budget:** on very dense catalogues, where every cart SKU is linked by category-wide combos, the exact search can exceed its 20k-node budget. The engine then finishes greedily and the trace reports `"truncated": true`. The budget counts nodes, not time, so even those results are deterministic.
- **Nth-visit counting** is not concurrency-safe: two orders placed at the same moment can both count as the Nth.
- **Version switching:** replicas currently read the active version on each quote. Level 2 moves this to in-memory with NOTIFY.
- There is no auth, tax or multi-currency support.
- FastAPI 0.165's new native OpenTelemetry auto-instrumentation is explicitly disabled in `app/api.py` (`telemetry={...: False}`). It's off by default unless something elsewhere has configured a global OpenTelemetry provider, but on at least one Docker setup it turned on and crashed on every request due to an `opentelemetry-api` version mismatch; this project reports no telemetry, so it stays off.

## Status

- **Level 1:** done. All rule types with item-level use and exclusivity, the golden pack, and the explanation trace.
- **Level 2:** next. Quote replay endpoint, NOTIFY-driven version cache, cross-replica redemption race in the harness, and a load script reporting p95.
