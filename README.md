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
| `POST /quotes` `{customer_id?, lines}` (+ optional `X-Min-Version` header) | Price a cart (read-only pricing). The quote is stored for audit. `X-Min-Version` guarantees a version you just published is used, even on a replica whose cache hasn't caught up |
| `GET /quotes/{id}` | The stored quote |
| `GET /quotes/{id}/replay` | Reprices the stored cart under the version that priced it; errors if it doesn't match exactly |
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

# invariant checker over HTTP, through the load balancer (all checks; or name specific ones)
docker compose run --rm api1 python -m harness.check --url http://lb
docker compose run --rm api1 python -m harness.check --url http://lb redemption_race replay stress_budget

# p95 load test: 30-line carts, 500 rules, 200 req/s for 15s
docker compose run --rm api1 python -m harness.loadtest --url http://lb --rps 200 --duration 15
```

| What | Where |
|---|---|
| 40-cart golden pack, 11 of them where greedy is wrong. Expected totals were worked by hand and re-checked by the oracle | `harness/golden_pack.py`, `tests/test_golden.py` |
| Brute-force oracle, plus 1,500 random carts where the engine must equal it | `harness/oracle.py`, `tests/test_engine.py` |
| Greedy baseline, showing where greedy fails | `harness/greedy_baseline.py` |
| Exact-sum spread on 5,000 random splits; same cart priced 1,000 times gives identical output | `tests/test_engine.py` |
| Exactly 1 of 40 (unit) / 200 (HTTP, across replicas) concurrent redemptions wins; idempotent replays; abandoned/expired claims | `tests/test_service.py`, `harness/check.py` (`redemption_race`) |
| Replay: 200 old quotes still match after a version is published mid-load | `tests/test_service.py`, `harness/check.py` (`replay`) |
| Dense "stress" catalogue: quotes stay correct even when the search budget is exceeded | `harness/check.py` (`stress_budget`) |
| Data generator: realistic catalogue (2,000 SKUs/100 categories) by default, plus an explicitly adversarial dense one | `harness/datagen.py` |
| p95 load test over HTTP | `harness/loadtest.py` |

## Known limits

- **Search budget:** on a deliberately dense catalogue (every cart SKU linked by category-wide combos — `harness/datagen.dense_rules`), the exact search can exceed its 20k-node budget; the engine then finishes greedily and the trace reports `"truncated": true`. The budget counts nodes, not time, so even those results are deterministic and still pass every money invariant (`stress_budget` check). On the realistic default catalogue, ~5% of 30-line carts truncate.
- **p95 target not met at 200 req/s (measured; profile and fix below).** On a 12-CPU Windows machine under Docker Desktop, `WEB_CONCURRENCY=4`, 15 s at 200 req/s: 3,000 requests, **0 failed, p50 19.7 ms, p95 88.6 ms**. It passes below that rate (60–80 req/s on a 2-core sandbox, p95 24–36 ms).
  - **Profile** (`Server-Timing`, reported by `harness/loadtest.py`): engine p50 8.0 / p95 46.4 ms, DB insert p50 4.5 / p95 38.3 ms. The same engine takes p95 15–22 ms when a request runs alone, so the tail comes from contention, not from the work itself: FastAPI runs sync endpoints in a thread pool, so several CPU-bound pricings in one worker process share Python's GIL and stretch each other, including the DB call.
  - **Ruled out:** more processes (2 to 6 per replica: p95 94 → 89 ms), disk flushes (`QUOTE_COMMIT=async`: no change), the load client (now 4 processes), nginx connection setup (upstream keepalive), access logging (off), FastAPI response encoding (bypassed).
  - **Identified fix, not done in the time box:** (1) run pricing in a process pool with one in-flight pricing per process, so requests never share a GIL; (2) cut engine CPU, either by compiling the DP inner loop (Cython or Rust) or by lowering the node budget (20k → ~5k changes results only for the ~3% of carts that already report `truncated: true`); (3) move the quote insert off the request path with a batched writer.
  - Throughput is already there: 200 req/s sustained with zero failures. What's left is the tail.
- **Nth-visit counting** is not concurrency-safe: two orders placed at the same moment can both count as the Nth.
- There is no auth, tax or multi-currency support.
- FastAPI 0.165's new native OpenTelemetry auto-instrumentation is explicitly disabled in `app/api.py` (`telemetry={...: False}`). It's off by default unless something elsewhere has configured a global OpenTelemetry provider, but on at least one Docker setup it turned on and crashed on every request due to an `opentelemetry-api` version mismatch; this project reports no telemetry, so it stays off.

## Status

- **Level 1:** done. All rule types with item-level use and exclusivity, the golden pack, and the explanation trace.
- **Level 2:** versioned rule sets with atomic publish and replay — done; customer limits safe across replicas — done; p95 under 50 ms at 200 req/s — **not met** (measured 88.6 ms; profile and fix in "Known limits").
