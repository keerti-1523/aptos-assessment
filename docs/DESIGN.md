# P3 — Promotion & Pricing Engine: Design

## 1. The hard core (named before coding)

1. **Best-price stacking is a search.** A unit can be used by only one non-stackable promotion, so assigning units to promotions is a packing problem, and greedy gets it wrong (2 shirts + a cap: greedy $40, optimum $34).
2. **Rule evaluation never touches the DB.** Rules are compiled per version into an immutable in-memory index, and only rules relevant to the cart's SKUs and categories are evaluated.
3. **Quote is read-only; redeem changes state.** A once-per-30-days claim is reserved atomically in Postgres at redeem time. Claims on abandoned orders expire by themselves.
4. **No lost cents.** All money is integer minor units. Splits use largest remainder, so line allocations always sum exactly.

## 2. Assumptions

- One currency. Percentages are in basis points. Per-unit percentage savings round half-up, which is the only rounding step.
- **Spend thresholds are checked against the gross (pre-promotion) subtotal.** This keeps the item search and order discount separable (§4); a deeper item discount never costs a threshold reward.
- An exclusivity group allows at most one of its rules anywhere in the cart. Stackable rules use no units and apply after non-stackable rules, on the reduced price.
- A visit is a confirmed order. A "Nth visit" rule applies when this order would be exactly the Nth in the calendar month (UTC).
- The 30-day limit is a rolling window keyed by `promo_id`, which stays the same across versions. All time logic uses Postgres `now()`.

## 3. Components and data model

```mermaid
flowchart LR
  C[Till / App / harness] --> LB[nginx]
  LB --> R1[replica 1] & R2[replica 2]
  subgraph replica [FastAPI replica]
    API --> ENG[Pricing engine: pure, no I/O]
    ENG --> IDX[Compiled rule index per version]
    API --> RED[Redeem service]
  end
  R1 & R2 --> PG[(Postgres)]
  PG -. NOTIFY + 1s poll .-> IDX
```

`price(cart, customer_ctx, ruleset)` is pure: no I/O, clock or randomness, so it is deterministic and replayable by construction. The API around it reads customer context (one indexed read, only if a candidate rule needs it) and inserts the quote after pricing. Both round-trips count toward the p95.

**Rule (JSON):** `{"id":"Y","promo_id":"Y","type":"percent_off","target":{"category":"shirts"},"value_bp":4000,"priority":10,"group":null,"stackable":false,"conditions":{"nth_visit":null},"limit_days":30}`. The types are `percent_off`, `amount_off`, `buy_x_get_y` (cheapest qualifying unit free), `bundle_price` and `spend_threshold`. Nth-visit and 30-day limits are conditions that can attach to any rule.

| Table | Purpose / consistency |
|---|---|
| `rule_versions(version, rules, checksum)` | Append-only. A version is validated as a whole at publish time and rejected as a whole if invalid |
| `active_version` (1 row) | Publishing inserts the version and moves this pointer in **one transaction** |
| `quotes(id, version, cart, customer_ctx, total, lines, trace)` | Write-once. Replay reprices the stored cart and context under the stored version |
| `orders(id, quote_id, status, idem_key UNIQUE)` | PENDING → CONFIRMED / ABANDONED |
| `customer_claims(customer_id, promo_id PK, status, order_id, claimed_at, expires_at)` | Conditional upsert, below |

## 4. Pricing algorithm

1. The index returns candidate rules; those failing conditions are rejected with a trace reason.
2. Exclusivity groups: enumerate one choice per group, best bound first, pruning branches that cannot beat the current best.
3. **Item search.** Identical units (same SKU and price) are interchangeable, so the state is a vector of remaining unit counts. Per-unit rules are independent once combos are fixed, so only combos (BXGY, bundles) are searched: **DP memoised on (combo index, remaining counts) with branch-and-bound pruning.** Each unit is scored at its *final* price, after its best per-unit rule and any stackable rules. The objective stays additive per unit and therefore exact.
4. Order-level rules apply after the item search, as the best rule that qualifies on the gross subtotal. Because qualification does not depend on step 3, combining steps 3 and 4 gives the global optimum.
5. **Ties:** the lowest total wins, then the applied-rule list sorted by (priority desc, id asc) that comes first lexicographically. Iteration order is always canonical, so traces are byte-identical across runs. Count vectors map back to unit IDs (`shirt#1`) lowest-index first.
6. **Spread:** combo and order discounts are split by largest remainder, with ties going to the last line (1000 → 333/333/334). A return refunds the line's net paid amount (1000 − 334 = 666).

**Cost:** memo states ≤ Π(count+1) over the SKU groups that combos touch. A budget of 50k nodes or 25 ms guards against adversarial carts. If the budget runs out, the engine returns the best result found so far with `search_truncated: true` and records a metric, so a cut-off answer is never presented as optimal.

## 5. Consistency

**Claim (redeem transaction):** `INSERT … ON CONFLICT (customer_id, promo_id) DO UPDATE … WHERE (CONSUMED AND claimed_at < now()-30d) OR (PENDING AND expires_at < now()) RETURNING order_id`. Row locks make this exactly-one across replicas with no global lock. A losing order is **repriced under the same version without that rule** (trace: `customer_limit_used`), repeating until no new claims are needed; each round removes a rule, so it terminates. PENDING claims expire after 15 min and the next claimer takes them over in the same upsert, so no sweeper is needed. Confirm re-checks claim ownership and returns 409 (re-quote) if one was lost.

**Versions:** each quote uses exactly one immutable snapshot. Replicas switch within NOTIFY latency (1 s worst case via the poll), and every quote records its version. A strictly linearizable switch would cost a DB read per quote, which I chose not to pay. Old versions load on demand for replay.

## 6. Failure modes

| Failure | Handling |
|---|---|
| Same customer, two branches, same second | The upsert lets one win. The other order is repriced without the offer, with the reason in the trace |
| Order abandoned | The claim expires and can be reclaimed lazily |
| Crash mid-redeem / before response | One transaction rolls back. A retry with the same `Idempotency-Key` returns the original order |
| Missed NOTIFY | The 1 s poll catches it. A quote never mixes versions |
| Invalid rules published | The whole version is rejected and the active version is unchanged |
| DB down | Quotes and redeems return 503. A quote that cannot be stored is never returned |

## 7. Proof plan (`harness/`)

A data generator (carts plus 500 rules), a load script and an invariant checker; P3 has no external service to mock. Invariants: 40 golden carts match, at least 8 of them greedy-wrong · the engine agrees with a brute-force oracle on thousands of random carts of ≤ 8 units · 1,000 repeat pricings give identical traces · line splits sum exactly · 200 old quotes replay correctly after a mid-load publish · exactly 1 of 200 concurrent redemptions succeeds across 2 replicas · p95 < 50 ms (30 lines, 500 rules, 200 req/s).

## 8. Left out on purpose

Auth, a rules UI, tax, multi-currency, quote expiry, Level 3 (draft simulation, a property-testing framework), linearizable version switching, and concurrency on Nth-visit counting (two simultaneous orders could both count as the Nth). **Remaining risk:** Python search speed on adversarial carts, mitigated by the index, count vectors and the budget, and measured by the load script.
