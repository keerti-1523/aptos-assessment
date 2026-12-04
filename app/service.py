"""Stateful operations: rule-set versions, quotes, orders (redeem), confirm, cancel, returns.

Pricing itself is delegated to the pure engine. Everything that changes state happens in a
single Postgres transaction, so a crash at any point either commits all of it or none of it.
"""
from __future__ import annotations

import hashlib
import json
import threading
import uuid
from pathlib import Path

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .engine import CustomerCtx, price_cart
from .rules import RuleSet, compile_ruleset

CLAIM_HOLD_MINUTES = 15
SCHEMA = (Path(__file__).parent / "schema.sql").read_text()


class NotFound(Exception):
    pass


class Conflict(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code, self.detail = code, detail


class Service:
    def __init__(self, dsn: str, pool_size: int = 10):
        self.pool = ConnectionPool(dsn, min_size=1, max_size=pool_size, kwargs={"row_factory": dict_row}, open=True)
        self._rulesets: dict[int, RuleSet] = {}
        self._lock = threading.Lock()

    def migrate(self) -> None:
        with self.pool.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(42)")
            conn.execute(SCHEMA)

    def close(self) -> None:
        self.pool.close()

    # ---- rule sets -------------------------------------------------------------------------

    def publish(self, raw_rules: list[dict]) -> dict:
        """Validate the whole set, store it as a new immutable version and make it active, atomically."""
        compile_ruleset(0, raw_rules)  # raises RuleError -> nothing is written
        body = json.dumps(raw_rules, sort_keys=True, separators=(",", ":"))
        checksum = hashlib.sha256(body.encode()).hexdigest()
        with self.pool.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(43)")  # serialise version numbering
            v = conn.execute("SELECT coalesce(max(version), 0) + 1 AS v FROM rule_versions").fetchone()["v"]
            conn.execute("INSERT INTO rule_versions (version, rules, checksum) VALUES (%s, %s, %s)",
                         (v, Jsonb(raw_rules), checksum))
            conn.execute("INSERT INTO active_version (id, version) VALUES (true, %s) "
                         "ON CONFLICT (id) DO UPDATE SET version = EXCLUDED.version", (v,))
        return {"version": v, "checksum": checksum, "rules": len(raw_rules)}

    def active_version(self, conn) -> int:
        row = conn.execute("SELECT version FROM active_version").fetchone()
        if row is None:
            raise NotFound("no rule set has been published yet")
        return row["version"]

    def ruleset(self, conn, version: int) -> RuleSet:
        """Compiled rule sets are immutable, so they are cached forever once loaded."""
        rs = self._rulesets.get(version)
        if rs is None:
            row = conn.execute("SELECT rules FROM rule_versions WHERE version = %s", (version,)).fetchone()
            if row is None:
                raise NotFound(f"rule set version {version} does not exist")
            rs = compile_ruleset(version, row["rules"])
            with self._lock:
                self._rulesets[version] = rs
        return rs

    # ---- customer context ----------------------------------------------------------------------

    def customer_ctx(self, conn, customer_id: str | None, ignore_order: str | None = None) -> CustomerCtx:
        if customer_id is None:
            return CustomerCtx()
        visits = conn.execute(
            "SELECT count(*) AS n FROM orders WHERE customer_id = %s AND status = 'CONFIRMED' "
            "AND date_trunc('month', confirmed_at AT TIME ZONE 'UTC') = date_trunc('month', now() AT TIME ZONE 'UTC')",
            (customer_id,)).fetchone()["n"]
        blocked = conn.execute(
            "SELECT promo_id FROM customer_claims WHERE customer_id = %s AND order_id IS DISTINCT FROM %s AND ("
            " (status = 'CONSUMED' AND claimed_at >= now() - make_interval(days => limit_days))"
            " OR (status = 'PENDING' AND expires_at >= now()))",
            (customer_id, ignore_order)).fetchall()
        return CustomerCtx(customer_id, visits, frozenset(r["promo_id"] for r in blocked))

    @staticmethod
    def ctx_json(ctx: CustomerCtx) -> dict:
        return {"customer_id": ctx.customer_id, "visits_this_month": ctx.visits_this_month,
                "blocked_promos": sorted(ctx.blocked_promos)}

    @staticmethod
    def ctx_from_json(d: dict) -> CustomerCtx:
        return CustomerCtx(d["customer_id"], d["visits_this_month"], frozenset(d["blocked_promos"]))

    # ---- quotes (read-only pricing; persisted for audit/replay) -------------------------------

    def quote(self, lines: list[dict], customer_id: str | None) -> dict:
        with self.pool.connection() as conn:
            version = self.active_version(conn)
            rs = self.ruleset(conn, version)
            # customer context only when a candidate rule depends on the customer
            cands = rs.candidates([(l.get("sku"), l.get("category")) for l in lines if isinstance(l, dict)])
            needs_ctx = customer_id is not None and any(r.nth_visit or r.limit_days for r in cands)
            ctx = self.customer_ctx(conn, customer_id) if needs_ctx else CustomerCtx(customer_id)
            result = price_cart(rs, lines, ctx)
            qid = "Q-" + uuid.uuid4().hex[:16]
            conn.execute(
                "INSERT INTO quotes (id, version, customer_id, lines, customer_ctx, total, result) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (qid, version, customer_id, Jsonb(lines), Jsonb(self.ctx_json(ctx)), result["total"], Jsonb(result)))
        return {"quote_id": qid, "customer_id": customer_id, **result}

    def get_quote(self, quote_id: str) -> dict:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT * FROM quotes WHERE id = %s", (quote_id,)).fetchone()
        if row is None:
            raise NotFound(f"quote {quote_id} not found")
        return {"quote_id": row["id"], "customer_id": row["customer_id"], **row["result"]}

    # ---- orders: redeem with exactly-once customer claims ---------------------------------------

    def create_order(self, quote_id: str, idem_key: str) -> tuple[int, dict]:
        """Redeem a quote. Returns (http_status, body); a replayed Idempotency-Key returns the original."""
        with self.pool.connection() as conn:
            oid = "O-" + uuid.uuid4().hex[:16]
            # Claim the idempotency key first. A concurrent request with the same key blocks on the
            # unique index until this transaction ends, then sees our committed row.
            inserted = conn.execute(
                "INSERT INTO orders (id, idem_key, status) VALUES (%s, %s, 'PROCESSING') "
                "ON CONFLICT (idem_key) DO NOTHING RETURNING id", (oid, idem_key)).fetchone()
            if inserted is None:
                prior = conn.execute("SELECT quote_id, response FROM orders WHERE idem_key = %s", (idem_key,)).fetchone()
                if prior["quote_id"] != quote_id:
                    raise Conflict("IDEMPOTENCY_KEY_REUSED", "this Idempotency-Key was used for a different quote")
                return 201, prior["response"]

            q = conn.execute("SELECT * FROM quotes WHERE id = %s", (quote_id,)).fetchone()
            if q is None:
                raise NotFound(f"quote {quote_id} not found")  # rolls back the PROCESSING row too
            rs = self.ruleset(conn, q["version"])
            ctx = self.ctx_from_json(q["customer_ctx"])
            result = q["result"]
            excluded: dict[str, str] = {}
            claimed: set[str] = set()
            # claim-then-reprice until stable; each round excludes >= 1 rule, so it terminates
            while True:
                lost = []
                for promo, days in self._limited_promos(rs, result):
                    if promo in claimed:
                        continue
                    won = conn.execute(
                        "INSERT INTO customer_claims (customer_id, promo_id, status, order_id, limit_days, claimed_at, expires_at) "
                        "VALUES (%s, %s, 'PENDING', %s, %s, now(), now() + make_interval(mins => %s)) "
                        "ON CONFLICT (customer_id, promo_id) DO UPDATE SET status = 'PENDING', order_id = EXCLUDED.order_id, "
                        "  limit_days = EXCLUDED.limit_days, claimed_at = now(), expires_at = EXCLUDED.expires_at "
                        "WHERE customer_claims.status = 'RELEASED' "
                        "   OR (customer_claims.status = 'CONSUMED' AND customer_claims.claimed_at < now() - make_interval(days => customer_claims.limit_days)) "
                        "   OR (customer_claims.status = 'PENDING' AND customer_claims.expires_at < now()) "
                        "RETURNING order_id",
                        (ctx.customer_id, promo, oid, days, CLAIM_HOLD_MINUTES)).fetchone()
                    if won:
                        claimed.add(promo)
                    else:
                        lost.append(promo)
                if not lost:
                    break
                for r in rs.rules:
                    if r.promo_id in lost:
                        excluded[r.id] = "customer_limit_used"
                result = price_cart(rs, q["lines"], ctx, excluded=excluded)
            # release claims the final price no longer uses
            final_promos = {p for p, _ in self._limited_promos(rs, result)}
            for promo in sorted(claimed - final_promos):
                conn.execute("UPDATE customer_claims SET status = 'RELEASED' WHERE customer_id = %s AND promo_id = %s "
                             "AND order_id = %s", (ctx.customer_id, promo, oid))
            body = {"order_id": oid, "quote_id": quote_id, "status": "PENDING", "repriced": bool(excluded),
                    "claims": sorted(final_promos), **result}
            conn.execute("UPDATE orders SET quote_id = %s, customer_id = %s, status = 'PENDING', total = %s, "
                         "result = %s, response = %s WHERE id = %s",
                         (quote_id, ctx.customer_id, result["total"], Jsonb(result), Jsonb(body), oid))
        return 201, body

    @staticmethod
    def _limited_promos(rs: RuleSet, result: dict) -> list[tuple[str, int]]:
        by_id = {r.id: r for r in rs.rules}
        out = {}
        for a in result["trace"]["applied"]:
            r = by_id[a["rule"]]
            if r.limit_days is not None:
                out[r.promo_id] = r.limit_days
        return sorted(out.items())

    def confirm_order(self, order_id: str) -> dict:
        with self.pool.connection() as conn:
            o = conn.execute("SELECT * FROM orders WHERE id = %s FOR UPDATE", (order_id,)).fetchone()
            if o is None or o["status"] == "PROCESSING":
                raise NotFound(f"order {order_id} not found")
            if o["status"] == "CONFIRMED":
                return {"order_id": order_id, "status": "CONFIRMED"}
            if o["status"] == "ABANDONED":
                raise Conflict("ORDER_ABANDONED", "order was abandoned; request a new quote")
            promos = o["response"]["claims"]
            if promos:
                owned = conn.execute(
                    "UPDATE customer_claims SET status = 'CONSUMED' WHERE customer_id = %s AND order_id = %s "
                    "AND promo_id = ANY(%s) AND status = 'PENDING' RETURNING promo_id",
                    (o["customer_id"], order_id, promos)).fetchall()
                if len(owned) != len(promos):
                    conn.rollback()
                    raise Conflict("CLAIM_LOST", "a once-per-period offer hold expired and was taken; re-quote")
            conn.execute("UPDATE orders SET status = 'CONFIRMED', confirmed_at = now() WHERE id = %s", (order_id,))
        return {"order_id": order_id, "status": "CONFIRMED"}

    def cancel_order(self, order_id: str) -> dict:
        with self.pool.connection() as conn:
            o = conn.execute("SELECT status FROM orders WHERE id = %s FOR UPDATE", (order_id,)).fetchone()
            if o is None or o["status"] == "PROCESSING":
                raise NotFound(f"order {order_id} not found")
            if o["status"] == "CONFIRMED":
                raise Conflict("ORDER_CONFIRMED", "confirmed orders are returned, not cancelled")
            conn.execute("UPDATE customer_claims SET status = 'RELEASED' WHERE order_id = %s AND status = 'PENDING'",
                         (order_id,))
            conn.execute("UPDATE orders SET status = 'ABANDONED' WHERE id = %s", (order_id,))
        return {"order_id": order_id, "status": "ABANDONED"}

    def return_lines(self, order_id: str, line_ids: list[str]) -> dict:
        """Refund = what the customer actually paid for the line (net of its share of every discount)."""
        with self.pool.connection() as conn:
            o = conn.execute("SELECT status, result FROM orders WHERE id = %s FOR UPDATE", (order_id,)).fetchone()
            if o is None or o["status"] != "CONFIRMED":
                raise Conflict("NOT_RETURNABLE", "only confirmed orders can be returned")
            lines = {l["line_id"]: l for l in o["result"]["lines"]}
            unknown = [lid for lid in line_ids if lid not in lines]
            if unknown or not line_ids:
                raise Conflict("UNKNOWN_LINE", f"unknown line ids: {unknown}")
            refunds = []
            for lid in sorted(set(line_ids)):
                done = conn.execute("INSERT INTO order_returns (order_id, line_id, refund) VALUES (%s, %s, %s) "
                                    "ON CONFLICT DO NOTHING RETURNING refund",
                                    (order_id, lid, lines[lid]["net"])).fetchone()
                if done is None:
                    raise Conflict("ALREADY_RETURNED", f"line {lid} was already returned")
                refunds.append({"line_id": lid, "refund": lines[lid]["net"]})
        return {"order_id": order_id, "refunds": refunds, "total_refund": sum(r["refund"] for r in refunds)}
