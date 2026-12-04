"""Bounded local API read-load check, not an internet-scale quality benchmark.

Uses API_KEY and optional API_URL. Makes no writes and no cloud/LLM calls.
The request budget includes before/after coverage probes. No page text, URLs,
credentials or response bodies are written to the resulting report.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from open_timemachine.core import timestamp
from open_timemachine.evaluate import percentile

QUERIES = (
    "software", "python programming", "open source", "linux",
    "news", "election", "economy", "weather",
    "music", "guitar", "album", "concert",
    "science", "research", "physics", "space",
)
CUTOFF = "2025-12-01T00:00:00Z"


def validate_capture(item: dict) -> str:
    try:
        observed = timestamp(item["captured_at"])
    except (KeyError, ValueError, TypeError, OverflowError):
        return "missing_or_invalid_capture_time"
    return "after_cutoff" if observed > timestamp(CUTOFF) else "at_or_before_cutoff"


async def run_load(api_url: str, api_key: str, budget: int, concurrency: int, timeout: float) -> dict:
    if not 3 <= budget <= 1000 or not 1 <= concurrency <= 32:
        raise ValueError("requests must be 3..1000 and concurrency 1..32")
    started_at = datetime.now(timezone.utc).isoformat()
    results, candidates = [], []
    next_query = 0
    seen_urls = set()
    work = asyncio.Queue()
    for index in range(budget - 2):
        work.put_nowait(index)
    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(base_url=api_url, headers={"x-api-key": api_key},
                                 timeout=timeout, limits=limits, follow_redirects=False) as client:
        async def coverage():
            started = time.perf_counter()
            result = {"status_code": None}
            try:
                response = await client.get("/coverage")
                result["status_code"] = response.status_code
                response.raise_for_status()
                data = response.json()
                # Explicit allowlist prevents later endpoint additions from
                # accidentally persisting secrets or full document contents.
                result["data"] = {key: data.get(key) for key in (
                    "captures", "urls", "pending_index_urls", "oldest_pending_index_at",
                    "oldest_capture_us", "newest_capture_us", "engine", "ranking_warning",
                )}
            except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
                result["error"] = type(exc).__name__
            result["duration_seconds"] = time.perf_counter() - started
            return result

        before = await coverage()

        async def worker():
            nonlocal next_query
            while not work.empty():
                index = work.get_nowait()
                operation = "fetch" if index % 4 == 3 and candidates else "search"
                body = {"as_of": CUTOFF}
                if operation == "fetch":
                    body["url"] = candidates[(index // 4) % len(candidates)]
                else:
                    body.update(query=QUERIES[next_query % len(QUERIES)], k=5)
                    next_query += 1
                result = {"request_index": index, "operation": operation, "status_code": None}
                if operation == "search":
                    result["query"] = body["query"]
                started = time.perf_counter()
                try:
                    response = await client.post("/" + operation, json=body)
                    result["status_code"] = response.status_code
                    response.raise_for_status()
                    data = response.json()
                    if operation == "search":
                        hits = data["hits"]
                        if not isinstance(hits, list):
                            raise ValueError("invalid hits")
                        result["result_count"] = len(hits)
                        result["capture_checks"] = dict(Counter(validate_capture(hit) for hit in hits))
                        for hit in hits:
                            url = hit.get("url")
                            if isinstance(url, str) and url not in seen_urls:
                                seen_urls.add(url)
                                candidates.append(url)
                    else:
                        result["capture_checks"] = {validate_capture(data): 1}
                        text, expected = data.get("text"), data.get("content_sha256")
                        if not isinstance(text, str) or not isinstance(expected, str):
                            result["content_hash_check"] = "missing_text_or_hash"
                        else:
                            actual = hashlib.sha256(text.encode("utf-8")).hexdigest()
                            result["content_hash_check"] = "verified" if actual == expected else "mismatch"
                            result["content_bytes"] = len(text.encode("utf-8"))
                except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
                    result["error"] = type(exc).__name__
                finally:
                    result["duration_seconds"] = time.perf_counter() - started
                    results.append(result)
                    work.task_done()

        workload_start = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        workload_seconds = time.perf_counter() - workload_start
        after = await coverage()
    capture_checks = Counter()
    for row in results:
        capture_checks.update(row.get("capture_checks", {}))
    latencies = [row["duration_seconds"] for row in results]
    operations = {}
    for operation in ("search", "fetch"):
        subset = [row for row in results if row["operation"] == operation]
        timings = [row["duration_seconds"] for row in subset]
        operations[operation] = {
            "requests": len(subset),
            "status_counts": dict(Counter(str(row["status_code"]) for row in subset)),
            "error_counts": dict(Counter(row["error"] for row in subset if "error" in row)),
            "latency_seconds": {f"p{p}": percentile(timings, p / 100) for p in (50, 95, 99)},
        }
    search_rows = [row for row in results if row["operation"] == "search"]
    hash_checks = Counter(row["content_hash_check"] for row in results if "content_hash_check" in row)
    problems = {
        "request_errors": sum("error" in row for row in results),
        "coverage_probe_errors": int("error" in before) + int("error" in after),
        "capture_time_violations": capture_checks["after_cutoff"],
        "capture_times_unverifiable": capture_checks["missing_or_invalid_capture_time"],
        "content_hash_failures": sum(count for label, count in hash_checks.items() if label != "verified"),
    }
    coverage_change = {}
    for key in ("captures", "urls", "pending_index_urls"):
        first, last = before.get("data", {}).get(key), after.get("data", {}).get(key)
        coverage_change[key] = last - first if isinstance(first, int) and isinstance(last, int) else None
    return {
        "scope": "Local small-sample API read-load validation; not an internet-scale benchmark or a comparison with Perplexity. Check coverage_change for observed concurrent ingestion.",
        "started_at": started_at, "finished_at": datetime.now(timezone.utc).isoformat(),
        "configuration": {"api_url": api_url, "request_budget": budget, "coverage_probes": 2,
                          "workload_requests": len(results), "concurrency": concurrency,
                          "timeout_seconds": timeout, "as_of": CUTOFF, "k": 5, "fixed_queries": list(QUERIES)},
        "duration_seconds": workload_seconds,
        "workload_requests_per_second": len(results) / workload_seconds,
        "workload_latency_seconds": {f"p{p}": percentile(latencies, p / 100) for p in (50, 95, 99)},
        "operations": operations,
        "search_results": {"returned": sum(row.get("result_count", 0) for row in search_rows),
                           "nonempty_searches": sum(row.get("result_count", 0) > 0 for row in search_rows),
                           "successful_searches": sum("result_count" in row for row in search_rows)},
        "capture_time_checks": dict(capture_checks), "content_hash_checks": dict(hash_checks),
        "validation_problems": problems,
        "validation_passed": not any(problems.values()) and hash_checks["verified"] > 0,
        "coverage_before": before, "coverage_after": after,
        "coverage_change": coverage_change,
        "concurrent_capture_growth_observed": (coverage_change["captures"] or 0) > 0,
        "notes": [
            "Request duration measures an HTTP operation after a worker acquires its slot; throughput covers workload requests only. Coverage probes are outside workload latency/throughput.",
            "Fetches use URLs discovered by completed searches. A scheduled fetch falls back to a fixed query if no URL has been discovered yet.",
            "Capture timestamps are checked against the cutoff for every returned search hit and fetched page. This is not semantic leakage adjudication.",
            "Fetched content_sha256 is verified against UTF-8 text bytes, not the JSON response envelope. Search and later fetch capture IDs are not required to match during active backfill.",
            "Coverage is the API's PostgreSQL capture/URL counts and indexing backlog, not a direct count of Solr documents. Active ingestion can change it throughout the run.",
            "Warm-cache, local-machine, repeated-query results do not establish sustained capacity or internet-wide relevance. No page text or credentials are retained.",
        ],
        "requests": sorted(results, key=lambda row: row["request_index"]),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=100, help="total request budget, including 2 coverage probes")
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--output", type=Path, default=Path("benchmarks/load-validation.json"))
    args = parser.parse_args()
    api_key = os.getenv("API_KEY")
    api_url = os.getenv("API_URL", "http://127.0.0.1:8000").rstrip("/")
    parsed = urlsplit(api_url)
    if not api_key:
        parser.error("API_KEY is required")
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        parser.error("API_URL must be an HTTP(S) service address without credentials, query or fragment")
    if args.timeout <= 0 or args.timeout > 120:
        parser.error("--timeout must be greater than 0 and at most 120 seconds")
    try:
        report = asyncio.run(run_load(api_url, api_key, args.requests, args.concurrency, args.timeout))
    except ValueError as exc:
        parser.error(str(exc))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n")
    print(json.dumps({key: value for key, value in report.items() if key not in {"requests", "notes"}}, indent=2, sort_keys=True))
    return 0 if report["validation_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
