"""Open-loop load generator for the Definition of Done's p95 target.

    python -m harness.loadtest --url http://localhost:8080 --rps 200 --duration 15

Publishes 500 rules, then paces POST /quotes requests for 30-line carts at the target rate
and reports p50/p95/max latency and the truncated-search rate. Exits non-zero if p95 is
50 ms or more.

The target rate is split across several client processes (--procs). A single Python process
can only run one thread at a time, so one process with many threads delays its own timing
under load and makes the server look slower than it is.
"""
from __future__ import annotations

import argparse
import multiprocessing as mp
import queue
import sys
import threading
import time

import httpx

from harness import datagen
from harness.check import wait_healthy


def run_client(url: str, rps: float, duration: float, concurrency: int, headers: dict,
               seed: int, start_at: float) -> list[tuple]:
    """One client process: dispatch at `rps` for `duration` seconds into a worker-thread pool."""
    carts = list(datagen.carts(seed=seed, count=max(200, int(rps * duration) + 10)))
    work: queue.Queue = queue.Queue()
    results: list[tuple] = []
    lock = threading.Lock()

    def worker() -> None:
        with httpx.Client(base_url=url, timeout=30) as client:
            while True:
                item = work.get()
                if item is None:
                    return
                t0 = time.perf_counter()
                try:
                    r = client.post("/quotes", json={"lines": item}, headers=headers)
                    dt = (time.perf_counter() - t0) * 1000
                    trunc = r.json()["trace"]["search"]["truncated"] if r.status_code == 201 else None
                    st = dict(part.strip().split(";dur=") for part in r.headers.get("server-timing", "").split(",") if ";dur=" in part)
                    with lock:
                        results.append((dt, r.status_code, trunc, float(st.get("engine", "nan")), float(st.get("db", "nan"))))
                except Exception:
                    with lock:
                        results.append((None, 0, None, float("nan"), float("nan")))

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(concurrency)]
    for t in threads:
        t.start()
    while time.time() < start_at:  # all client processes start together
        time.sleep(0.001)
    interval = 1.0 / rps
    start = next_tick = time.perf_counter()
    i = 0
    while time.perf_counter() - start < duration:
        work.put(carts[i % len(carts)])
        i += 1
        next_tick += interval
        sleep = next_tick - time.perf_counter()
        if sleep > 0:
            time.sleep(sleep)
    for _ in threads:
        work.put(None)
    for t in threads:
        t.join()
    return results


def _client_entry(args):
    return run_client(*args)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8080")
    ap.add_argument("--rps", type=float, default=200)
    ap.add_argument("--duration", type=float, default=15)
    ap.add_argument("--procs", type=int, default=4, help="client processes sharing the target rate")
    ap.add_argument("--concurrency", type=int, default=16, help="worker threads per client process")
    ap.add_argument("--rules", type=int, default=500)
    args = ap.parse_args()

    with httpx.Client(base_url=args.url, timeout=30) as c:
        wait_healthy(c)
        r = c.post("/rulesets", json={"rules": datagen.rules(seed=1, n=args.rules)})
        r.raise_for_status()
        headers = {"X-Min-Version": str(r.json()["version"])}

    start_at = time.time() + 2.0  # time for every process to import and build its carts
    jobs = [(args.url, args.rps / args.procs, args.duration, args.concurrency, headers, 123 + p, start_at)
            for p in range(args.procs)]
    with mp.get_context("spawn").Pool(args.procs) as pool:
        per_proc = pool.map(_client_entry, jobs)
    results = [r for rs in per_proc for r in rs]
    dispatched = len(results)

    ok = sorted(r[0] for r in results if r[1] == 201 and r[0] is not None)
    failed = sum(1 for r in results if r[1] != 201)
    truncated = sum(1 for r in results if r[1] == 201 and r[2])

    def pct(vals, q):
        vals = sorted(v for v in vals if v == v)
        return vals[min(len(vals) - 1, int(len(vals) * q))] if vals else float("nan")
    eng = [r[3] for r in results if r[1] == 201]
    db = [r[4] for r in results if r[1] == 201]
    if not ok:
        print("FAIL load: no successful responses")
        sys.exit(1)
    p50, p95, mx = ok[len(ok) // 2], ok[int(len(ok) * 0.95)], ok[-1]
    print(f"{dispatched} requests over {args.duration:.0f}s ({dispatched / args.duration:.0f} req/s, target "
          f"{args.rps:.0f}) from {args.procs} client processes; {failed} failed, "
          f"{truncated}/{len(ok)} search-truncated")
    print(f"latency(ms): p50 {p50:.1f}  p95 {p95:.1f}  max {mx:.1f}")
    print(f"server-side (ms): engine p50 {pct(eng, .5):.1f} p95 {pct(eng, .95):.1f} | "
          f"db insert p50 {pct(db, .5):.1f} p95 {pct(db, .95):.1f}  (the rest is queueing + network)")
    passed = p95 < 50 and failed == 0
    print(f"{'PASS' if passed else 'FAIL'} p95 under 50 ms at {args.rps:.0f} req/s "
          f"(30-line carts, {args.rules} rules)")
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
