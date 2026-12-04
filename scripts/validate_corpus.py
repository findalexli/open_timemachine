#!/usr/bin/env python3
"""Read-only validation of the configured PostgreSQL/S3/Solr corpus and API.

Load the target service environment and set API_URL before running. No schema
initialization, ingestion, index publication, or capture mutation is performed.
The public report contains counts, hashes and identifiers, never page text, page
URLs, object keys or credentials. Exit 2 means observation of an incomplete run.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from warcio.archiveiterator import ArchiveIterator

from open_timemachine.backend import Backend, timestamp_us
from open_timemachine.config import Settings
from open_timemachine.core import digest, timestamp
from open_timemachine.ingest import EXTRACTOR_VERSION, _capture_fields

ROOT = Path(__file__).resolve().parents[1]
REGRESSION_ARCHIVE = "33e2e1994f156200aebd3f05873b2b54ed0563d322c9161a71fb0864bca0b84f"
REGRESSION_RECORDS = (
    (18, 162942, 15165, "2505a3d73624095546bead185323a55346f8ae5d610a90908fc7d24b76675e4c"),
    (54, 501817, 9263, "227e7a7b8fedeb4eee56c10298ad2ecd1ef3f4d309386ac599aa9c084042a6ec"),
    (102, 1650506, 9294, "d49eeed4d3b637e47742ff5d1f702b9e68d03e0be06a52feb7c1d578a56b0ce5"),
)


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def inspect_metadata(backend: Backend, sample_size: int) -> tuple[dict, list[dict], list[dict]]:
    with backend._connection() as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        id_fingerprint, capture_count = hashlib.sha256(), 0
        with connection.cursor(name="corpus_capture_ids") as cursor:
            cursor.execute("SELECT id FROM otm_captures ORDER BY id")
            for row in cursor:
                id_fingerprint.update(row["id"].encode() + b"\n")
                capture_count += 1
        versions = connection.execute(
            "SELECT metadata->'provenance'->>'extractor' AS extractor,count(*) AS captures "
            "FROM otm_captures GROUP BY metadata->'provenance'->>'extractor' ORDER BY extractor"
        ).fetchall()
        invalid_intervals = connection.execute("""
            SELECT count(*) AS count FROM (
                SELECT valid_to_us,lead(captured_us,1,9223372036854775807)
                    OVER (PARTITION BY url ORDER BY captured_us) AS expected
                FROM otm_captures
            ) intervals WHERE valid_to_us<>expected
        """).fetchone()["count"]
        duplicate_keys = connection.execute("""
            SELECT count(*) AS count FROM (
                SELECT url,captured_us FROM otm_captures GROUP BY url,captured_us HAVING count(*)>1
            ) duplicate_keys
        """).fetchone()["count"]
        rows = connection.execute("""
            SELECT * FROM (
                SELECT DISTINCT ON (url) id,url,metadata,object_key,captured_us
                FROM otm_captures ORDER BY url,captured_us DESC
            ) latest ORDER BY id LIMIT %s
        """, (sample_size,)).fetchall()
        jobs = connection.execute(
            "SELECT id,state,phase,attempts,progress,report FROM otm_ingest_jobs ORDER BY created_at,id"
        ).fetchall()
    public_jobs = []
    for job in jobs:
        report, progress = job["report"] or {}, job["progress"] or {}
        checkpoint = progress.get("warc_checkpoint") or {}
        counters = report if report else checkpoint.get("stats", {})
        counts = {key: int(counters.get(key, 0)) for key in ("imported", "skipped", "rejected")}
        complete = bool(report.get("archive_complete") or checkpoint.get("complete"))
        record = int(report.get("completed_record") or checkpoint.get("completed_record") or 0)
        errors = counters.get("errors", [])
        public_jobs.append({
            "id": str(job["id"]), "state": job["state"], "phase": job["phase"],
            "attempts": job["attempts"], "archive_complete": complete,
            "completed_record": record, "counts": counts,
            "counts_sum_matches_completed_record": sum(counts.values()) == record,
            "retained_error_samples": len(errors),
            "conflicts_in_retained_error_samples": sum(
                "conflicting capture" in str(error.get("error", "")) for error in errors
            ),
            "error_samples_cover_all_rejections": len(errors) == counts["rejected"],
            "raw_archive_sha256": report.get("raw_warc_sha256") or progress.get("raw_sha256"),
        })
    return {
        "capture_count": capture_count, "capture_ids_sha256": id_fingerprint.hexdigest(),
        "extractor_versions": versions, "interval_violations": invalid_intervals,
        "duplicate_url_timestamp_keys": duplicate_keys, "jobs": public_jobs,
    }, rows, jobs


def validate_api_sample(client: httpx.Client, backend: Backend, rows: list[dict]) -> list[dict]:
    checks = []
    for row in rows:
        expected = backend._object(row)
        cutoff = expected["captured_at"]
        fetched = client.post("/fetch", json={"url": row["url"], "as_of": cutoff, "capture_id": row["id"]})
        fetched.raise_for_status()
        page = fetched.json()
        exact = page["id"] == row["id"] and sha(page["text"]) == expected["content_sha256"]
        before = (datetime.fromisoformat(cutoff.replace("Z", "+00:00")) - timedelta(microseconds=1)).isoformat()
        denied = client.post("/fetch", json={"url": row["url"], "as_of": before, "capture_id": row["id"]})
        words = re.findall(r"\w+", expected["title"] or expected["text"], re.UNICODE)
        query = " ".join(words[:20])[:1500]
        if not query:
            checks.append({"capture_id": row["id"], "exact_fetch": exact, "before_cutoff_denied": denied.status_code == 404,
                           "search_checked": False, "reason": "no lexical query tokens"})
            continue
        response = client.post("/search", json={"query": query, "as_of": cutoff, "k": 5})
        response.raise_for_status()
        search = response.json()
        validated = []
        for hit in search["hits"]:
            response = client.post("/fetch", json={"url": hit["url"], "as_of": cutoff, "capture_id": hit["id"]})
            response.raise_for_status()
            cited = response.json()
            latest = backend.fetch(hit["url"], cutoff)
            consistent = (
                cited["id"] == hit["id"]
                and cited["title"] == hit["title"]
                and cited["captured_at"] == hit["captured_at"]
                and cited["published_at"] == hit["published_at"]
                and sha(cited["text"]) == cited["content_sha256"] == hit["content_sha256"]
                and timestamp_us(cited["captured_at"]) <= timestamp_us(cutoff)
                and latest is not None and latest["id"] == hit["id"]
            )
            validated.append({"capture_id": hit["id"], "consistent": consistent, "text_sha256": cited["content_sha256"]})
        checks.append({
            "capture_id": row["id"], "exact_fetch": exact, "before_cutoff_denied": denied.status_code == 404,
            "search_checked": True, "query_sha256": sha(query), "as_of": cutoff,
            "target_capture_returned": any(hit["id"] == row["id"] for hit in search["hits"]),
            "index_lag": search["index_lag"], "truncated": search["truncated"], "returned_captures": validated,
        })
    return checks


def validate_regression_records(backend: Backend, jobs: list[dict]) -> dict:
    archives = {item["raw_archive_sha256"] for item in jobs}
    if REGRESSION_ARCHIVE not in archives:
        return {"status": "not_applicable", "reason": "reference archive is not part of the target corpus"}
    results = []
    for number, offset, length, expected_raw_sha in REGRESSION_RECORDS:
        response = backend.s3.get_object(
            Bucket=backend.bucket, Key=f"raw/warc/{REGRESSION_ARCHIVE}.warc.gz",
            Range=f"bytes={offset}-{offset + length - 1}",
        )
        stream = response["Body"]
        try:
            raw = stream.read(length + 1)
        finally:
            stream.close()
        if len(raw) != length or hashlib.sha256(raw).hexdigest() != expected_raw_sha:
            raise ValueError("reference WARC record byte identity mismatch")
        fields = _capture_fields(next(ArchiveIterator(io.BytesIO(raw))), {"record": number})
        if fields is None:
            raise ValueError("reference WARC record did not yield a capture")
        stored = backend.fetch(fields["url"], fields["captured_at"])
        match = stored is not None and (
            stored["captured_at"] == timestamp(fields["captured_at"])
            and stored["content_sha256"] == sha(fields["text"])
            and stored["title"] == fields["title"]
            and stored["published_at"] == (timestamp(fields["published_at"]) if fields["published_at"] else None)
            and stored["provenance"].get("extractor") == EXTRACTOR_VERSION
            and stored["provenance"].get("decoded_encoding") == fields["provenance"]["decoded_encoding"]
        )
        results.append({
            "record": number, "capture_id": stored["id"] if stored else None,
            "raw_record_sha256": expected_raw_sha, "extracted_text_sha256": sha(fields["text"]),
            "stored_text_sha256": stored["content_sha256"] if stored else None,
            "decoded_encoding": fields["provenance"]["decoded_encoding"], "matches_v3_extraction": match,
        })
    return {"status": "passed" if all(item["matches_v3_extraction"] for item in results) else "mismatch",
            "raw_archive_sha256": REGRESSION_ARCHIVE, "records": results}


def crash_resume_evidence(path: Path, public_jobs: list[dict]) -> dict | None:
    if not path.exists():
        return None
    raw = json.loads(path.read_text())
    job = next((item for item in public_jobs if item["id"] == raw.get("job_id")), None)
    if job is None:
        return None
    before = {key: int(raw.get("counts_before", {}).get(key, 0)) for key in ("imported", "skipped", "rejected")}
    return {
        "evidence_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "job_id": job["id"],
        "checkpoint_record_before_termination": int(raw["checkpoint_record"]),
        "checkpoint_sha256_before_termination": raw["checkpoint_sha256"],
        "attempts_before": int(raw["attempts_before"]), "attempts_after": job["attempts"],
        "attempt_increased": job["attempts"] > int(raw["attempts_before"]),
        "checkpoint_counts_before": before, "reported_counts_after": job["counts"],
        "archive_finished_after_checkpoint": job["archive_complete"] and job["completed_record"] > int(raw["checkpoint_record"]),
        "final_counters_match_complete_record_count": job["archive_complete"] and job["counts_sum_matches_completed_record"],
        "exact_pre_crash_database_rowcount_preservation_claimed": False,
        "limit": "Pre-crash evidence contains cumulative record counters, not a database row-count snapshot.",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample-size", type=int, default=8)
    parser.add_argument("--output", type=Path, default=ROOT / "benchmarks/clean-corpus-validation.json")
    parser.add_argument("--crash-evidence", type=Path, default=ROOT / "data/worker-crash-evidence.json")
    args = parser.parse_args()
    if not 1 <= args.sample_size <= 100:
        parser.error("sample-size must be between 1 and 100")
    settings = Settings.from_env()
    backend = Backend(settings)
    report = {
        "format": "open-timemachine-corpus-validation-v1", "status": "failed",
        "observed_at": datetime.now(timezone.utc).isoformat(), "read_only": True,
        "extractor": EXTRACTOR_VERSION,
        "limitations": ["Operational consistency checks are not a relevance benchmark or competitor comparison.",
                        "API calls are separate observations; a growing corpus is explicitly marked incomplete.",
                        "Only retained rejection samples can be classified; omitted errors are not assumed conflict-free."],
    }
    stage = "coverage"
    try:
        report["coverage_before"] = backend.stats()
        stage = "metadata"
        metadata, rows, _ = inspect_metadata(backend, args.sample_size)
        report["metadata"] = metadata
        stage = "api_samples"
        with httpx.Client(
            base_url=os.getenv("API_URL", "http://127.0.0.1:8000"),
            headers={"x-api-key": settings.api_key}, timeout=30, follow_redirects=False,
        ) as client:
            report["api_sample_checks"] = validate_api_sample(client, backend, rows)
        stage = "raw_record_regressions"
        report["raw_record_regressions"] = validate_regression_records(backend, metadata["jobs"])
        stage = "crash_resume"
        report["crash_resume"] = crash_resume_evidence(args.crash_evidence, metadata["jobs"])
        stage = "final_observation"
        report["coverage_after"] = backend.stats()
        after, _, _ = inspect_metadata(backend, 1)
        stable = metadata["capture_ids_sha256"] == after["capture_ids_sha256"]
        completed = bool(metadata["jobs"]) and all(
            item["archive_complete"] and item["state"] in {"succeeded", "failed"} for item in metadata["jobs"]
        )
        report["corpus_stable_during_check"] = stable
        report["all_archives_complete"] = completed
        report["all_jobs_succeeded"] = bool(metadata["jobs"]) and all(item["state"] == "succeeded" for item in metadata["jobs"])
        report["all_captures_use_current_extractor"] = bool(metadata["extractor_versions"]) and all(
            item["extractor"] == EXTRACTOR_VERSION for item in metadata["extractor_versions"]
        )
        ready = (
            completed and stable
            and report["coverage_before"]["pending_index_urls"] == 0
            and report["coverage_after"]["pending_index_urls"] == 0
        )
        sample_checks_pass = bool(rows) and all(
            item["exact_fetch"] and item["before_cutoff_denied"]
            and (not item["search_checked"] or (
                bool(item["returned_captures"]) and not item["index_lag"] and not item["truncated"]
                and all(hit["consistent"] for hit in item["returned_captures"])
            )) for item in report["api_sample_checks"]
        )
        crash = report["crash_resume"]
        crash_checks_pass = crash is None or all(crash[name] for name in (
            "attempt_increased", "archive_finished_after_checkpoint", "final_counters_match_complete_record_count",
        ))
        report["crash_resume_checks_pass"] = crash_checks_pass if crash is not None else None
        checks_pass = (
            metadata["interval_violations"] == metadata["duplicate_url_timestamp_keys"] == 0
            and all(item["counts_sum_matches_completed_record"] for item in metadata["jobs"])
            and sample_checks_pass and report["raw_record_regressions"]["status"] in {"passed", "not_applicable"}
            and report["all_captures_use_current_extractor"]
            and crash_checks_pass
        )
        report["checks_pass"] = checks_pass
        report["status"] = "passed_complete" if ready and checks_pass else "failed" if ready else "incomplete"
        if report["status"] == "passed_complete" and any(job["counts"]["rejected"] for job in metadata["jobs"]):
            report["status"] = "passed_complete_with_rejections"
        report["report_payload_sha256"] = digest(report)
    except Exception as error:
        report["error_type"] = type(error).__name__
        report["failed_stage"] = stage
    finally:
        backend.close()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": report["status"], "report": str(args.output)}))
    return 0 if report["status"].startswith("passed_complete") else 2 if report["status"] == "incomplete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
