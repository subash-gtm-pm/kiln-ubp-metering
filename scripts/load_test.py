"""Measure ingest throughput and latency against a running Kiln desk.

Usage:
    KILN_BASE_URL=http://127.0.0.1:8741 python scripts/load_test.py

Writes loadtest/latest.json. The harness customer is synthetic and is not part
of the story book. Numbers are the measurement of this run, not a target.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

BASE = os.environ.get("KILN_BASE_URL", "http://127.0.0.1:8741")
REQUESTS = int(os.environ.get("KILN_LOAD_REQUESTS", "2000"))
CONCURRENCY = int(os.environ.get("KILN_LOAD_CONCURRENCY", "32"))
ROOT = Path(__file__).resolve().parents[1]


def percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (len(sorted_values) - 1) * pct
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return sorted_values[low]
    weight = rank - low
    return sorted_values[low] * (1 - weight) + sorted_values[high] * weight


async def main() -> None:
    async with httpx.AsyncClient(base_url=BASE, timeout=30) as client:
        health = await client.get("/health")
        health.raise_for_status()
        external = f"cust_harness_{int(time.time())}"
        created = await client.post(
            "/v1/customers",
            json={
                "external_id": external,
                "name": "Load harness",
                "email": "load@example.com",
                "plan_id": "starter",
                "cohort": "harness",
                "synthetic": True,
                "segment": "Load test",
                "city": "Lab",
            },
        )
        created.raise_for_status()
        occurred = (datetime.now(UTC) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        latencies: list[float] = []
        errors = 0
        semaphore = asyncio.Semaphore(CONCURRENCY)

        async def one(index: int) -> None:
            nonlocal errors
            payload = {
                "idempotency_key": f"load.{external}.{index}",
                "external_customer_id": external,
                "event_name": "api_call",
                "occurred_at": occurred,
                "quantity": "1",
                "model": "apex-mini",
                "tier": "starter",
            }
            async with semaphore:
                started = time.perf_counter()
                response = await client.post("/v1/usage-events", json=payload)
                elapsed = time.perf_counter() - started
            if response.status_code not in {200, 201}:
                errors += 1
                return
            latencies.append(elapsed)

        started = time.perf_counter()
        await asyncio.gather(*(one(index) for index in range(REQUESTS)))
        elapsed = time.perf_counter() - started

    latencies.sort()
    accepted = len(latencies)
    report = {
        "base_url": BASE,
        "requests": REQUESTS,
        "accepted": accepted,
        "errors": errors,
        "concurrency": CONCURRENCY,
        "elapsed_seconds": round(elapsed, 4),
        "throughput_rps": round(accepted / elapsed, 2) if elapsed else 0,
        "p50_ms": round(percentile(latencies, 0.50) * 1000, 2),
        "p95_ms": round(percentile(latencies, 0.95) * 1000, 2),
        "p99_ms": round(percentile(latencies, 0.99) * 1000, 2),
        "store": "sqlite",
        "what_was_measured": (
            "POST /v1/usage-events acceptance into the ledger. "
            "Stripe push is asynchronous and is not in this latency."
        ),
        "synthetic": True,
        "measured_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stripe_mode": health.json().get("stripe_mode"),
    }
    destination = ROOT / "loadtest" / "latest.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
