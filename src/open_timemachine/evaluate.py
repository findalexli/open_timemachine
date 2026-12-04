"""Reproducible retrieval evaluation, explicitly separate from vendor claims."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import platform
import random
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean

from .providers import LocalProvider, RemoteProvider, digest, normalize_time, timestamp


def read_jsonl(path: str | Path) -> list[dict]:
    rows = []
    for number, line in enumerate(Path(path).read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError("expected an object")
            rows.append(value)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{path}:{number}: invalid JSON object") from exc
    return rows


def load_queries(path: str | Path) -> list[dict]:
    result, ids = [], set()
    for row in read_jsonl(path):
        query_id = row.get("id")
        if not isinstance(query_id, str) or not query_id or query_id in ids:
            raise ValueError("every query needs a unique nonempty string id")
        if not isinstance(row.get("query"), str) or not row["query"].strip():
            raise ValueError(f"{query_id}: query must be nonempty")
        relevance = row.get("relevance")
        if relevance is not None:
            if not isinstance(relevance, dict) or not relevance:
                raise ValueError(f"{query_id}: relevance must be a nonempty URL-to-grade map")
            if any(not isinstance(url, str) or not isinstance(grade, int) or isinstance(grade, bool) or not 0 <= grade <= 4 for url, grade in relevance.items()):
                raise ValueError(f"{query_id}: relevance grades must be integers in [0,4]")
            if not any(relevance.values()):
                raise ValueError(f"{query_id}: relevance needs at least one relevant URL")
        result.append({"id": query_id, "query": row["query"], "as_of": normalize_time(row["as_of"]), "relevance": relevance})
        ids.add(query_id)
    if not result:
        raise ValueError("query file is empty")
    return result


def load_judgments(path: str | Path | None) -> dict:
    judgments = {}
    if path is None:
        return judgments
    for row in read_jsonl(path):
        key = (row.get("query_id"), row.get("url"), row.get("evidence_sha256"))
        if any(not isinstance(value, str) or not value for value in key):
            raise ValueError("judgment needs query_id, url and evidence_sha256")
        if key in judgments:
            raise ValueError(f"duplicate judgment: {key}")
        if row.get("label") not in ("leak", "clean", "unknown"):
            raise ValueError("judgment label must be leak, clean or unknown")
        if not isinstance(row.get("reason"), str) or not row["reason"].strip():
            raise ValueError("judgment needs a reason, including unknown judgments")
        if not isinstance(row.get("judge"), str) or not row["judge"].strip():
            raise ValueError("judgment needs judge identity/version")
        judgments[key] = row
    return judgments


def fraction(numerator: int | float, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def percentile(values: list[float], percentile_: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = (len(ordered) - 1) * percentile_
    lower = int(index)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)


def valid_date(value) -> bool:
    try:
        timestamp(value)
        return True
    except (ValueError, TypeError, OverflowError):
        return False


def relevance_metrics(pages: list[dict], qrels: dict | None, k: int) -> dict:
    if qrels is None:
        return {"recall_at_k": None, "ndcg_at_k": None}
    seen, grades = set(), []
    for item in pages[:k]:
        url = item["url"]
        grades.append(qrels.get(url, 0) if url not in seen else 0)
        seen.add(url)
    relevant = {url for url, grade in qrels.items() if grade > 0}
    dcg = sum((2**grade - 1) / math.log2(index + 2) for index, grade in enumerate(grades))
    ideal = sorted(qrels.values(), reverse=True)[:k]
    idcg = sum((2**grade - 1) / math.log2(index + 2) for index, grade in enumerate(ideal))
    return {"recall_at_k": len(relevant & seen) / len(relevant), "ndcg_at_k": dcg / idcg}


def score_records(records: list[dict], k: int, judgments: dict | None = None) -> dict:
    judgments = judgments or {}
    counters = {key: 0 for key in (
        "queries", "queries_with_errors", "nonempty_queries", "returned_pages", "fetched_pages",
        "publication_dates_present", "publication_dates_valid", "search_capture_dates_known",
        "fetch_capture_dates_known", "search_capture_violations", "fetch_capture_violations",
        "semantic_leaks", "semantic_clean", "semantic_unknown", "queries_with_semantic_leak",
        "queries_fully_judged", "duplicate_results",
    )}
    per_query, matched = {}, set()
    for record in records:
        pages = record["pages"][:k]
        cutoff = timestamp(record["as_of"])
        counters["queries"] += 1
        counters["queries_with_errors"] += bool(record["errors"])
        counters["nonempty_queries"] += bool(pages)
        counters["returned_pages"] += len(pages)
        counters["duplicate_results"] += len(pages) - len({p["url"] for p in pages})
        leaks, unknown, fetched = 0, 0, 0
        for item in pages:
            fetched += bool(item["fetch_ok"])
            counters["publication_dates_present"] += bool(item.get("published_at"))
            counters["publication_dates_valid"] += valid_date(item.get("published_at"))
            for stage, key in (("search", "search_captured_at"), ("fetch", "captured_at")):
                if valid_date(item.get(key)):
                    counters[f"{stage}_capture_dates_known"] += 1
                    counters[f"{stage}_capture_violations"] += timestamp(item[key]) > cutoff
            key = (record["id"], item["url"], item["evidence_sha256"])
            judgment = judgments.get(key)
            if judgment:
                matched.add(key)
            # Missing fetched text cannot establish the complete page clean.
            label = judgment["label"] if judgment else "unknown"
            if not item["fetch_ok"] and label == "clean":
                label = "unknown"
            leaks += label == "leak"
            unknown += label == "unknown"
            counters[{"leak": "semantic_leaks", "clean": "semantic_clean", "unknown": "semantic_unknown"}[label]] += 1
        counters["fetched_pages"] += fetched
        counters["queries_with_semantic_leak"] += leaks > 0
        counters["queries_fully_judged"] += bool(pages) and unknown == 0
        per_query[record["id"]] = {
            "nonempty": float(bool(pages)),
            "fetch_fraction": fraction(fetched, len(pages)) or 0.0,
            "returned_pages": len(pages),
            "semantic_leak": 1.0 if leaks else (0.0 if pages and not unknown else None),
            **relevance_metrics(pages, record.get("relevance"), k),
        }
    unpaired = set(judgments) - matched
    if unpaired:
        raise ValueError(f"{len(unpaired)} judgments do not match this run's query/URL/evidence hash")
    n, p = counters["queries"], counters["returned_pages"]
    judged = counters["semantic_leaks"] + counters["semantic_clean"]
    report = {
        "schema_version": 1,
        "interpretation": "This is a retrieval evaluation, not a reproduction of Perplexity's unpublished suite. Capture timestamp checks are not semantic leakage judgments.",
        "counts": counters,
        "rates": {
            "query_error_rate": fraction(counters["queries_with_errors"], n),
            "query_nonempty_rate": fraction(counters["nonempty_queries"], n),
            "result_fill_rate": fraction(p, n * k),
            "fetch_success_rate": fraction(counters["fetched_pages"], p),
            "publication_date_presence": fraction(counters["publication_dates_present"], p),
            "valid_publication_date_coverage": fraction(counters["publication_dates_valid"], p),
            "search_capture_date_coverage": fraction(counters["search_capture_dates_known"], p),
            "fetch_capture_date_coverage": fraction(counters["fetch_capture_dates_known"], p),
            "search_capture_violation_rate_among_known": fraction(counters["search_capture_violations"], counters["search_capture_dates_known"]),
            "fetch_capture_violation_rate_among_known": fraction(counters["fetch_capture_violations"], counters["fetch_capture_dates_known"]),
            "semantic_judgment_coverage": fraction(judged, p),
            "semantic_leakage_rate_among_judged": fraction(counters["semantic_leaks"], judged),
            "semantic_leakage_lower_bound": fraction(counters["semantic_leaks"], p),
            "semantic_leakage_upper_bound": fraction(counters["semantic_leaks"] + counters["semantic_unknown"], p),
            "query_semantic_leakage_lower_bound": fraction(counters["queries_with_semantic_leak"], n),
        },
        "latency_seconds": {"p50": percentile([r["latency_seconds"] for r in records], .5), "p95": percentile([r["latency_seconds"] for r in records], .95)},
        "relevance": {},
        "per_query": per_query,
    }
    for metric in ("recall_at_k", "ndcg_at_k"):
        values = [row[metric] for row in per_query.values() if row[metric] is not None]
        report["relevance"][metric] = {"mean": mean(values) if values else None, "queries": len(values)}
    return report


def _write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n")


def sha_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def run_benchmark(queries: list[dict], provider, output: str | Path, *, k: int = 10, input_sha256: str | None = None) -> dict:
    if not 1 <= k <= 10:
        raise ValueError("k must be between 1 and 10 for comparable provider runs")
    directory = Path(output)
    directory.mkdir(parents=True, exist_ok=False)
    manifest = {
        "schema_version": 1, "status": "running", "provider": provider.name,
        "snapshot": getattr(provider, "snapshot", None), "k": k,
        "snapshot_manifest": getattr(provider, "snapshot_manifest", None),
        "query_manifest_sha256": digest(queries), "input_file_sha256": input_sha256,
        "started_at": datetime.now(timezone.utc).isoformat(), "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "source_sha256": {path.name: sha_file(path) for path in Path(__file__).parent.glob("*.py")},
        "retry_policy": "none", "network_fallback": "none", "query_count": len(queries),
    }
    _write_json(directory / "manifest.json", manifest)
    records = []
    with (directory / "results.jsonl").open("w") as stream:
        for query in queries:
            started = time.perf_counter()
            try:
                response = provider.run(query["query"], query["as_of"], k)
            except Exception as exc:
                # Exception strings can include credentials. Save the type only.
                response = {"pages": [], "raw": [], "errors": [{"stage": "query", "type": type(exc).__name__}]}
            record = {**query, **response, "latency_seconds": time.perf_counter() - started}
            stream.write(json.dumps(record, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n")
            stream.flush()
            records.append(record)
    report = score_records(records, k)
    _write_json(directory / "summary.json", report)
    manifest.update(status="complete", finished_at=datetime.now(timezone.utc).isoformat(), results_sha256=sha_file(directory / "results.jsonl"), summary_sha256=sha_file(directory / "summary.json"))
    _write_json(directory / "manifest.json", manifest)
    return report


def read_run(directory: str | Path) -> tuple[dict, list[dict]]:
    directory = Path(directory)
    manifest = json.loads((directory / "manifest.json").read_text())
    if manifest.get("status") != "complete":
        raise ValueError("run is incomplete")
    if manifest.get("results_sha256") != sha_file(directory / "results.jsonl"):
        raise ValueError("run results checksum does not match manifest")
    records = read_jsonl(directory / "results.jsonl")
    query_fields = [{key: row[key] for key in ("id", "query", "as_of", "relevance")} for row in records]
    if digest(query_fields) != manifest["query_manifest_sha256"]:
        raise ValueError("run queries do not match manifest")
    return manifest, records


def paired_comparison(first: str | Path, baseline: str | Path, *, samples: int = 5000, seed: int = 1729) -> dict:
    """Paired query bootstrap. Positive deltas favor `first` for these metrics."""
    if samples < 100:
        raise ValueError("use at least 100 bootstrap samples")
    a_manifest, a_records = read_run(first)
    b_manifest, b_records = read_run(baseline)
    for key in ("query_manifest_sha256", "k"):
        if a_manifest[key] != b_manifest[key]:
            raise ValueError(f"cannot pair runs with different {key}")
    a = score_records(a_records, a_manifest["k"])["per_query"]
    b = score_records(b_records, b_manifest["k"])["per_query"]
    result = {"first": a_manifest["provider"], "baseline": b_manifest["provider"], "seed": seed, "samples": samples, "unit": "query", "metrics": {}}
    for metric in ("nonempty", "fetch_fraction", "recall_at_k", "ndcg_at_k"):
        differences = [a[key][metric] - b[key][metric] for key in sorted(a) if a[key][metric] is not None and b[key][metric] is not None]
        if not differences:
            result["metrics"][metric] = {"queries": 0, "mean_delta": None, "ci95": None}
            continue
        rng = random.Random(seed)
        bootstrap = [mean(rng.choices(differences, k=len(differences))) for _ in range(samples)]
        result["metrics"][metric] = {"queries": len(differences), "mean_delta": mean(differences), "ci95": [percentile(bootstrap, .025), percentile(bootstrap, .975)]}
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queries", type=Path)
    parser.add_argument("--provider", choices=["local", "hosted", "perplexity", "exa", "backsearch"], default="local")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--snapshot")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--rescore", type=Path, help="score saved responses without network access")
    parser.add_argument("--judgments", type=Path, help="semantic labels tied to returned evidence hashes")
    parser.add_argument("--compare", type=Path, help="paired baseline run directory")
    args = parser.parse_args(argv)
    provider = None
    try:
        if args.rescore:
            if args.queries or args.output:
                raise ValueError("--rescore cannot be combined with --queries or --output")
            manifest, records = read_run(args.rescore)
            report = score_records(records, manifest["k"], load_judgments(args.judgments))
            if args.judgments:
                report["judgments_sha256"] = sha_file(args.judgments)
            _write_json(args.rescore / "rescored.json", report)
            run_dir = args.rescore
        else:
            if not args.queries or not args.output:
                raise ValueError("--queries and --output are required")
            if args.judgments:
                raise ValueError("apply judgments to saved evidence using --rescore")
            queries = load_queries(args.queries)
            if args.provider == "local":
                if not args.db or not args.snapshot:
                    raise ValueError("local evaluation requires --db and a frozen --snapshot")
                if not args.db.is_file():
                    raise ValueError("database does not exist")
                from .core import Archive

                provider = LocalProvider(Archive(args.db), args.snapshot)
            else:
                provider = RemoteProvider(args.provider)
            report = run_benchmark(queries, provider, args.output, k=args.k, input_sha256=sha_file(args.queries))
            run_dir = args.output
        if args.compare:
            report["comparison"] = paired_comparison(run_dir, args.compare)
            _write_json(run_dir / "comparison.json", report["comparison"])
        print(json.dumps({key: value for key, value in report.items() if key != "per_query"}, indent=2, sort_keys=True))
        return 0
    except (ValueError, OSError, KeyError) as exc:
        parser.error(str(exc))
        return 2
    finally:
        if isinstance(provider, RemoteProvider):
            provider.close()


if __name__ == "__main__":
    sys.exit(main())
