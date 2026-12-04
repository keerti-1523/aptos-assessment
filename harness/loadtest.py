"""Open-loop load generator for the Definition of Done's p95 target.

    python -m harness.loadtest --url http://localhost:8080 --rps 200 --duration 15

Publishes 500 rules, then paces POST /quotes requests for 30-line carts at the target
rate (a fixed-interval dispatcher feeding a worker pool), and reports p50/p95/max latency
and the truncated-search rate. Exits non-zero if p95 is 50 ms or more.
"""
from __future__ import annotations

import argparse
import queue
import sys
import threading
import time

import httpx

from harness import datagen
from harness.check import wait_healthy


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8080")
    ap.add_argument("--rps", type=float, default=200)
    ap.add_argument("--duration", type=float, default=15)
    ap.add_argument("--concurrency", type=int, default=64)
    ap.add_argument("--rules", type=int, default=500)
    args = ap.parse_args()

    with httpx.Client(base_url=args.url, timeout=30) as c:
        wait_healthy(c)
        r = c.post("/rulesets", json={"rules": datagen.rules(seed=1, n=args.rules)})
        r.raise_for_status()
        headers = {"X-Min-Version": str(r.json()["version"])}

    n_carts = max(2000, int(args.rps * args.duration) + 10)
    carts = list(datagen.carts(seed=123, count=n_carts))

    work: queue.Queue = queue.Queue()
    results: list[tuple[float | None, int, bool | None]] = []
    lock = threading.Lock()

    def worker() -> None:
        with httpx.Client(base_url=args.url, timeout=30) as client:
            while True:
                item = work.get()
                if item is None:
                    work.task_done()
                    return
                t0 = time.perf_counter()
                try:
                    r = client.post("/quotes", json={"lines": item}, headers=headers)
                    dt = (time.perf_counter() - t0) * 1000
                    trunc = r.json()["trace"]["search"]["truncated"] if r.status_code == 201 else None
                    with lock:
                        results.append((dt, r.status_code, trunc))
                except Exception:
                    with lock:
                        results.append((None, 0, None))
                work.task_done()

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(args.concurrency)]
    for t in threads:
        t.start()

    interval = 1.0 / args.rps
    start = next_tick = time.perf_counter()
    i = 0
    while time.perf_counter() - start < args.duration:
        work.put(carts[i % len(carts)])
        i += 1
        next_tick += interval
        sleep = next_tick - time.perf_counter()
        if sleep > 0:
            time.sleep(sleep)
    dispatched = i
    work.join()
    elapsed = time.perf_counter() - start
    for _ in threads:
        work.put(None)
    for t in threads:
        t.join()

    ok = sorted(dt for dt, status, _ in results if status == 201 and dt is not None)
    failed = sum(1 for _, status, _ in results if status != 201)
    truncated = sum(1 for _, status, tr in results if status == 201 and tr)
    if not ok:
        print("FAIL load: no successful responses")
        sys.exit(1)
    p50, p95, mx = ok[len(ok) // 2], ok[int(len(ok) * 0.95)], ok[-1]
    achieved_rps = dispatched / elapsed
    print(f"{dispatched} requests dispatched in {elapsed:.1f}s ({achieved_rps:.0f} req/s achieved, "
          f"target {args.rps:.0f}), {failed} failed, {truncated}/{len(ok)} search-truncated")
    print(f"latency(ms): p50 {p50:.1f}  p95 {p95:.1f}  max {mx:.1f}")
    passed = p95 < 50 and failed == 0
    print(f"{'PASS' if passed else 'FAIL'} p95 under 50 ms at {args.rps:.0f} req/s "
          f"(30-line carts, {args.rules} rules, {args.concurrency} workers)")
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
