"""Stateful operations: rule-set versions, quotes, orders (redeem), confirm, cancel, returns.

Pricing itself is delegated to the pure engine. Everything that changes state happens in a
single Postgres transaction, so a crash at any point either commits all of it or none of it.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .engine import CustomerCtx, price_cart
from .rules import RuleSet, compile_ruleset

log = logging.getLogger(__name__)
VERSION_CHANNEL = "rule_version_published"
POLL_SECONDS = 1.0
QUOTE_SYNC_COMMIT = os.environ.get("QUOTE_COMMIT", "sync") != "async"
timings = threading.local()  # per-request engine/DB time, exposed as a Server-Timing header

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
        self.dsn = dsn
        self.pool = ConnectionPool(dsn, min_size=1, max_size=pool_size, kwargs={"row_factory": dict_row}, open=True)
        self._rulesets: dict[int, RuleSet] = {}
        self._lock = threading.Lock()
        self._active_version: int | None = None  # in-memory cache; see start_version_listener
        self._stop = threading.Event()
        self._listener: threading.Thread | None = None

    def migrate(self) -> None:
        with self.pool.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(42)")
            conn.execute(SCHEMA)
        self._refresh_active_version()

    def start_version_listener(self) -> None:
        """Keep the active-version cache warm via LISTEN/NOTIFY, with a 1 s poll as a fallback
        for a missed notification (DESIGN §5: a quote never mixes versions either way, because
        it loads the compiled rule set for whatever version it reads, snapshotted once)."""
        if self._listener is None:
            self._listener = threading.Thread(target=self._listen_loop, daemon=True)
            self._listener.start()

    def close(self) -> None:
        self._stop.set()
        if self._listener is not None:
            self._listener.join(timeout=POLL_SECONDS + 1)
        self.pool.close()

    def _listen_loop(self) -> None:
        while not self._stop.is_set():
            try:
                with psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row) as conn:
                    conn.execute(f"LISTEN {VERSION_CHANNEL}")
                    self._refresh_active_version(conn)
                    while not self._stop.is_set():
                        for note in conn.notifies(timeout=POLL_SECONDS):  # fast path
                            self._set_active_version(int(note.payload))
                        self._refresh_active_version(conn)  # 1 s poll: catches a missed NOTIFY
            except Exception:
                log.exception("version listener lost its connection; retrying in %ss", POLL_SECONDS)
                self._stop.wait(POLL_SECONDS)

    def _refresh_active_version(self, conn=None) -> None:
        try:
            if conn is not None:
                row = conn.execute("SELECT version FROM active_version").fetchone()
            else:
                with self.pool.connection() as c:
                    row = c.execute("SELECT version FROM active_version").fetchone()
        except Exception:
            return  # keep the last known-good version; the next poll or NOTIFY will retry
        if row is not None:
            self._set_active_version(row["version"], conn)

    def _set_active_version(self, v: int, conn=None) -> None:
        with self._lock:
            if self._active_version is not None and v <= self._active_version:
                return
        if v not in self._rulesets:  # compile before switching, so no quote pays the compile cost
            try:
                self.ruleset(conn, v) if conn is not None else self._load_ruleset(v)
            except Exception:
                pass  # the first quote will load it instead
        with self._lock:
            if self._active_version is None or v > self._active_version:
                self._active_version = v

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
            conn.execute("SELECT pg_notify(%s, %s)", (VERSION_CHANNEL, str(v)))
        self._set_active_version(v)  # the publisher sees its own write immediately, not after NOTIFY
        return {"version": v, "checksum": checksum, "rules": len(raw_rules)}

    def active_version(self, conn=None) -> int:
        """The cached version when the listener is running (no DB round trip); otherwise a direct read."""
        with self._lock:
            v = self._active_version
        if v is not None:
            return v
        if conn is None:
            with self.pool.connection() as c:
                return self.active_version(c)
        row = conn.execute("SELECT version FROM active_version").fetchone()
        if row is None:
            raise NotFound("no rule set has been published yet")
        self._set_active_version(row["version"], conn)
        return row["version"]

    def _load_ruleset(self, version: int) -> RuleSet:
        with self.pool.connection() as conn:
            return self.ruleset(conn, version)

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

    def quote(self, lines: list[dict], customer_id: str | None, min_version: int | None = None) -> dict:
        """`min_version` is a read-your-writes token: a client that just published version v can
        ask for a quote at v or later, even from a process whose NOTIFY has not arrived yet."""
        # Phase 1 (DB, usually skipped): version, compiled rules and customer context. The active
        # version and compiled rule sets are cached, so this is normally pure memory.
        version = self.active_version()
        if min_version is not None and version < min_version:
            self._refresh_active_version()
            version = self.active_version()
            if version < min_version:
                raise NotFound(f"rule set version {min_version} is not published")
        rs = self._rulesets.get(version)
        cands = None
        needs_ctx = False
        if customer_id is not None:
            cands = (rs or self._load_ruleset(version)).candidates(
                [(l.get("sku"), l.get("category")) for l in lines if isinstance(l, dict)])
            needs_ctx = any(r.nth_visit or r.limit_days for r in cands)
        if rs is None or needs_ctx:
            with self.pool.connection() as conn:
                rs = self.ruleset(conn, version)
                ctx = self.customer_ctx(conn, customer_id) if needs_ctx else CustomerCtx(customer_id)
        else:
            ctx = CustomerCtx(customer_id)
        # Phase 2 (CPU only): price without holding a DB connection
        t0 = time.perf_counter()
        result = price_cart(rs, lines, ctx)
        t1 = time.perf_counter()
        # Phase 3 (DB): persist for audit and replay
        qid = "Q-" + uuid.uuid4().hex[:16]
        with self.pool.connection() as conn:
            if not QUOTE_SYNC_COMMIT:
                # Quotes are read-only audit records: a DB crash may lose the last few hundred ms
                # of them (the client re-quotes). Orders and claims always commit durably.
                conn.execute("SET LOCAL synchronous_commit TO off")
            conn.execute(
                "INSERT INTO quotes (id, version, customer_id, lines, customer_ctx, total, result) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (qid, version, customer_id, Jsonb(lines), Jsonb(self.ctx_json(ctx)), result["total"], Jsonb(result)))
        t2 = time.perf_counter()
        timings.engine_ms, timings.db_ms = (t1 - t0) * 1000, (t2 - t1) * 1000
        return {"quote_id": qid, "customer_id": customer_id, **result}

    def get_quote(self, quote_id: str) -> dict:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT * FROM quotes WHERE id = %s", (quote_id,)).fetchone()
        if row is None:
            raise NotFound(f"quote {quote_id} not found")
        return {"quote_id": row["id"], "customer_id": row["customer_id"], **row["result"]}

    def replay_quote(self, quote_id: str) -> dict:
        """Reprice the stored cart and customer-context snapshot under the version that priced
        it originally, regardless of what is active now, and assert it matches byte-for-byte."""
        with self.pool.connection() as conn:
            row = conn.execute("SELECT * FROM quotes WHERE id = %s", (quote_id,)).fetchone()
            if row is None:
                raise NotFound(f"quote {quote_id} not found")
            rs = self.ruleset(conn, row["version"])
        ctx = self.ctx_from_json(row["customer_ctx"])
        replayed = price_cart(rs, row["lines"], ctx)
        matches = replayed == row["result"]
        if not matches:  # the engine is pure, so only a stored-rules change could ever cause this
            raise Conflict("REPLAY_MISMATCH", f"replay of {quote_id} under version {row['version']} does not match the stored result")
        return {"quote_id": quote_id, "customer_id": row["customer_id"], "matches": matches, **replayed}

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
