#!/usr/bin/env python3
"""Public source-summary retrieval diagnostic; not a historical-web benchmark.

Downloads a revision-pinned, approximately 9 MB dataset into ignored data/.
No model/API credentials are used. Summaries are dataset attestations, not WARC
captures. Corpus construction includes all rows, including evaluation sources.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import random
import statistics
import time
import urllib.request
from pathlib import Path

from open_timemachine.core import ENGINE_VERSION, Archive, canonical_url, timestamp

DATASET = "prophetarena/Prophet-Arena-Subset-1200"
REVISION = "c94b6f450d7fe3b03688799cce1c8b29838b5d96"
MAX_BYTES = 20 * 1024 * 1024


def sha(value: str | bytes) -> str:
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def mean_ci(values: list[float]) -> dict:
    if not values:
        return {"mean": None, "ci95": None}
    rng = random.Random(20261203)
    means = sorted(statistics.mean(rng.choices(values, k=len(values))) for _ in range(2000))
    return {"mean": statistics.mean(values), "ci95": [means[49], means[1949]]}


def run(args) -> dict:
    cache = Path(args.cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    path = Path(args.dataset_file) if args.dataset_file else cache / f"{args.revision}.csv"
    if not path.exists():
        if args.dataset_file:
            raise FileNotFoundError(path)
        url = f"https://huggingface.co/datasets/{DATASET}/resolve/{args.revision}/subset_data_1200.csv"
        with urllib.request.urlopen(url, timeout=60) as response:
            raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("dataset exceeds bounded 20 MiB download")
        path.write_bytes(raw)
    raw = path.read_bytes()
    if len(raw) > MAX_BYTES:
        raise ValueError("dataset exceeds 20 MiB limit")
    csv.field_size_limit(MAX_BYTES)
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
    if not 1 <= len(rows) <= 1200:
        raise ValueError("expected between one and 1200 dataset rows")
    data_hash = sha(raw)
    archive = Archive(cache / f"diagnostic-v1-{data_hash[:16]}.sqlite")
    seen, candidates, invalid, conflicts, duplicates = {}, [], 0, 0, 0
    query_rows = []
    for row in sorted(rows, key=lambda r: r["submission_id"]):
        cutoff = timestamp(row["snapshot_time"])
        relevant = set()
        for item in json.loads(row["sources"]):
            try:
                url = canonical_url(item["url"])
                summary = item["summary"]
                if not isinstance(summary, str) or not summary.strip():
                    raise ValueError("empty summary")
            except (ValueError, KeyError, TypeError):
                invalid += 1
                continue
            relevant.add(url)
            candidates.append(
                (
                    url,
                    cutoff,
                    row["submission_id"],
                    str(item.get("source_id", "")),
                    str(item.get("title", "")),
                    summary,
                )
            )
        if relevant and row["title"].strip():
            query_rows.append(
                {
                    "id": row["submission_id"],
                    "event": row["event_ticker"],
                    "cutoff": cutoff,
                    "query": row["title"],
                    "relevant": relevant,
                }
            )
    for url, cutoff, submission, source_id, title, summary in sorted(candidates):
        identity = (url, cutoff)
        content = (title, summary)
        if identity in seen:
            if seen[identity] != content:
                conflicts += 1
            else:
                duplicates += 1
            continue
        seen[identity] = content
        archive.add_capture(
            url,
            cutoff,
            summary,
            title=title,
            source="prophet_dataset_summary",
            provenance={
                "trust": "dataset_attested_summary_availability",
                "not_verified_web_capture": True,
                "dataset": DATASET,
                "revision": args.revision,
                "dataset_sha256": data_hash,
                "submission_id": submission,
                "source_id": source_id,
            },
        )
    snapshot = archive.freeze()["snapshot"]
    # One query per event; a fixed event hash selects the evaluation partition.
    events = {}
    for row in sorted(query_rows, key=lambda x: sha(x["id"])):
        events.setdefault(row["event"], row)
    held_out = sorted(
        (row for event, row in events.items() if int(sha(event)[:8], 16) % 5 == 0), key=lambda x: sha(x["id"])
    )[: args.max_queries]
    if not held_out:
        raise ValueError("no queries in deterministic evaluation partition")
    results = []
    started = time.monotonic()
    for index, row in enumerate(held_out, 1):
        begin = time.monotonic()
        response = archive.search(row["query"], row["cutoff"], k=args.k, snapshot=snapshot)
        urls = [item["url"] for item in response["hits"]]
        relevant = row["relevant"]
        matched = [1 if url in relevant else 0 for url in urls]
        dcg = sum(hit / math.log2(rank + 2) for rank, hit in enumerate(matched))
        ideal = sum(1 / math.log2(rank + 2) for rank in range(min(args.k, len(relevant))))
        results.append(
            {
                "submission_id": row["id"],
                "event_ticker": row["event"],
                "as_of": row["cutoff"],
                "query_sha256": sha(row["query"]),
                "relevant_urls": len(relevant),
                "returned": len(urls),
                "matched": sum(matched),
                "recall_at_k": sum(matched) / len(relevant),
                "ndcg_at_k": dcg / ideal,
                "eligible_documents": response["eligible_documents"],
                "elapsed_seconds": time.monotonic() - begin,
                "view_id": response["view_id"],
            }
        )
        if index % 10 == 0:
            print(f"Evaluated {index}/{len(held_out)} queries", flush=True)
    return {
        "protocol": "prophet-source-summary-retrieval-diagnostic-v1",
        "dataset": DATASET,
        "dataset_revision": args.revision,
        "dataset_sha256": data_hash,
        "dataset_bytes": len(raw),
        "dataset_rows": len(rows),
        "dataset_license_label": "MIT (Hugging Face dataset metadata)",
        "engine": ENGINE_VERSION,
        "snapshot": snapshot,
        "k": args.k,
        "corpus": {
            "source_records": len(candidates),
            "unique_url_times": len(seen),
            "invalid_sources": invalid,
            "identical_duplicates": duplicates,
            "conflicting_url_times": conflicts,
            "conflict_policy": "first record in sorted URL/time/submission/source/title/summary order",
        },
        "selection": {
            "query_field": "title",
            "event_partition": "sha256(event)[:8] modulo 5 equals 0",
            "one_query_per_event": True,
            "max_queries": args.max_queries,
            "queries": len(results),
            "query_manifest_sha256": sha(
                json.dumps(
                    [{k: r[k] for k in ("submission_id", "as_of", "query_sha256")} for r in results],
                    sort_keys=True,
                    separators=(",", ":"),
                )
            ),
        },
        "metrics": {
            "cited_url_recall_at_k": mean_ci([r["recall_at_k"] for r in results]),
            "binary_citation_ndcg_at_k": mean_ci([r["ndcg_at_k"] for r in results]),
            "queries_with_results": sum(bool(r["returned"]) for r in results),
            "queries_with_citation_hit": sum(bool(r["matched"]) for r in results),
            "median_seconds": statistics.median(r["elapsed_seconds"] for r in results),
            "evaluation_seconds": time.monotonic() - started,
        },
        "limitations": [
            "Not a Perplexity, Exa, or Prophet Arena time-gated benchmark reproduction; no competitors ran.",
            "Corpus includes curated sources for evaluation queries: selection/coverage bias is substantial.",
            "Summaries are dataset-attested at snapshot_time; raw page capture dates are unavailable.",
            "Summary text has not been independently audited for future-information contamination.",
            "Cited URLs are incomplete relevance labels; uncited useful results are scored as nonrelevant.",
            "Holdout is query/event selection, not evidence exclusion; no ranking tuning was performed.",
            "Recall and nDCG measure cited-summary recovery, not forecasting or historical web quality.",
            "Publication timestamps are unknown; source availability must not be reported as publication date.",
        ],
        "results": results,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-dir", default="data/prophet")
    parser.add_argument("--dataset-file")
    parser.add_argument("--revision", default=REVISION)
    parser.add_argument("--max-queries", type=int, default=100)
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--output", default="benchmarks/prophet-diagnostic.json")
    args = parser.parse_args()
    if not 1 <= args.max_queries <= 1200 or not 1 <= args.k <= 100:
        parser.error("max-queries must be 1..1200 and k must be 1..100")
    report = run(args)
    target = Path(args.output)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({"output": str(target), "metrics": report["metrics"]}, indent=2))


if __name__ == "__main__":
    main()
