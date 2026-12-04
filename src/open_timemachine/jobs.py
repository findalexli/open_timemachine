"""PostgreSQL ingestion queue with leased, fenced, at-least-once delivery."""

from __future__ import annotations

import re
from contextlib import contextmanager
from datetime import datetime
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


def common_crawl_path(value: str) -> str:
    """Accept an object key, never an arbitrary URL or a local filesystem path."""
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("warc_path must be a Common Crawl object path")
    if not re.fullmatch(r"crawl-data/[A-Za-z0-9_./-]+\.warc\.gz", value):
        raise ValueError("warc_path must start with crawl-data/ and end with .warc.gz")
    if any(part in {"", ".", ".."} for part in value.split("/")):
        raise ValueError("warc_path cannot contain empty or traversal path segments")
    return value


def _row(row: dict | None, *, private: bool = False) -> dict | None:
    if row is None:
        return None
    return {
        key: value.isoformat() if isinstance(value, datetime) else str(value) if isinstance(value, UUID) else value
        for key, value in row.items()
        if private or key != "lease_token"
    }


class JobQueue:
    """Each operation has its own transaction/connection, also safe across threads."""

    def __init__(self, settings):
        self.settings = settings
        self.database_url = settings.database_url
        self.lease_seconds = int(settings.worker_lease_seconds)
        if self.lease_seconds < 3:
            raise ValueError("worker_lease_seconds must be at least 3")

    @contextmanager
    def _connection(self):
        with psycopg.connect(self.database_url, row_factory=dict_row, connect_timeout=10) as connection:
            connection.execute("SET LOCAL statement_timeout = '15s'")
            yield connection

    def initialize(self) -> None:
        with self._connection() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS otm_ingest_jobs (
                    id UUID PRIMARY KEY,
                    warc_path TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL DEFAULT 'queued'
                        CHECK(state IN ('queued','running','retry','succeeded','failed')),
                    phase TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 5 CHECK(max_attempts > 0),
                    available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    lease_token UUID,
                    lease_until TIMESTAMPTZ,
                    heartbeat_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    completed_at TIMESTAMPTZ,
                    progress JSONB NOT NULL DEFAULT '{}'::jsonb,
                    report JSONB,
                    error TEXT
                )
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS otm_ingest_jobs_ready
                ON otm_ingest_jobs(state,available_at,lease_until,created_at)
            """)

    def close(self) -> None:
        """Lifecycle parity with Backend; connections close after each operation."""

    def enqueue(self, warc_path: str) -> dict:
        warc_path = common_crawl_path(warc_path)
        with self._connection() as connection:
            # ON CONFLICT avoids the race between a pre-check and insertion.
            row = connection.execute("""
                INSERT INTO otm_ingest_jobs(id,warc_path) VALUES (%s,%s)
                ON CONFLICT(warc_path) DO UPDATE SET warc_path=EXCLUDED.warc_path
                RETURNING *
            """, (uuid4(), warc_path)).fetchone()
        return _row(row)

    def get(self, job_id: str) -> dict | None:
        try:
            identifier = UUID(str(job_id))
        except ValueError:
            return None
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM otm_ingest_jobs WHERE id=%s", (identifier,)).fetchone()
        return _row(row)

    def retry_failed(self, job_id: str) -> dict | None:
        """Explicit operator recovery; keep attempts, raw checkpoints and failures.

        Only a terminal failed job can receive five additional attempts. The
        row lock serializes concurrent operator retries with claims and keeps a
        second request from accidentally granting another five attempts.
        """
        try:
            identifier = UUID(str(job_id))
        except ValueError:
            return None
        with self._connection() as connection:
            failed = connection.execute(
                "SELECT * FROM otm_ingest_jobs WHERE id=%s FOR UPDATE", (identifier,)
            ).fetchone()
            if failed is None:
                return None
            if failed["state"] != "failed":
                raise ValueError("only terminal failed jobs can be retried by an operator")
            previous_failure = {
                "attempts": failed["attempts"], "max_attempts": failed["max_attempts"],
                "error": failed["error"], "report": failed["report"],
                "failed_at": failed["completed_at"].isoformat() if failed["completed_at"] else None,
            }
            row = connection.execute("""
                UPDATE otm_ingest_jobs SET state='retry',phase='queued',
                    max_attempts=attempts+5,available_at=now(),updated_at=now(),
                    lease_token=NULL,lease_until=NULL,heartbeat_at=NULL,completed_at=NULL,
                    error=NULL,report=NULL,
                    progress=progress || jsonb_build_object(
                        'last_failure', %s::jsonb,
                        'retry_history', COALESCE(progress->'retry_history','[]'::jsonb)
                            || jsonb_build_array(%s::jsonb)
                    )
                WHERE id=%s RETURNING *
            """, (Jsonb(previous_failure), Jsonb(previous_failure), identifier)).fetchone()
        return _row(row)

    def claim(self) -> dict | None:
        with self._connection() as connection:
            # A worker dying on its final attempt must not leave an immortal
            # running job that no subsequent worker is allowed to claim.
            connection.execute("""
                UPDATE otm_ingest_jobs SET state='failed',phase='failed',
                    error='worker lease expired after final attempt',
                    lease_token=NULL,lease_until=NULL,completed_at=now(),updated_at=now()
                WHERE state='running' AND lease_until <= now() AND attempts >= max_attempts
            """)
            row = connection.execute("""
                WITH candidate AS (
                    SELECT id FROM otm_ingest_jobs
                    WHERE attempts < max_attempts AND (
                        (state IN ('queued','retry') AND available_at <= now()) OR
                        (state='running' AND lease_until <= now())
                    )
                    ORDER BY created_at,id FOR UPDATE SKIP LOCKED LIMIT 1
                )
                UPDATE otm_ingest_jobs AS jobs SET
                    state='running',phase='starting',attempts=attempts+1,
                    lease_token=%s,lease_until=now()+(%s * interval '1 second'),
                    heartbeat_at=now(),updated_at=now(),error=NULL
                FROM candidate WHERE jobs.id=candidate.id RETURNING jobs.*
            """, (uuid4(), self.lease_seconds)).fetchone()
        return _row(row, private=True)

    def heartbeat(self, job_id: str, token: str, *, phase: str | None = None, progress: dict | None = None) -> bool:
        with self._connection() as connection:
            row = connection.execute("""
                UPDATE otm_ingest_jobs SET
                    lease_until=now()+(%s * interval '1 second'),heartbeat_at=now(),updated_at=now(),
                    phase=COALESCE(%s,phase),progress=progress || %s
                WHERE id=%s AND lease_token=%s AND state='running' AND lease_until > now()
                RETURNING id
            """, (self.lease_seconds, phase, Jsonb(progress or {}), UUID(job_id), UUID(token))).fetchone()
        return row is not None

    def complete(self, job_id: str, token: str, report: dict) -> bool:
        with self._connection() as connection:
            row = connection.execute("""
                UPDATE otm_ingest_jobs SET state='succeeded',phase='complete',report=%s,
                    progress=progress || %s,lease_token=NULL,lease_until=NULL,updated_at=now(),completed_at=now()
                WHERE id=%s AND lease_token=%s AND state='running' AND lease_until > now()
                RETURNING id
            """, (Jsonb(report), Jsonb({"imported": report.get("imported", 0), "skipped": report.get("skipped", 0), "rejected": report.get("rejected", 0)}), UUID(job_id), UUID(token))).fetchone()
        return row is not None

    def fail(self, job_id: str, token: str, error: str, *, retryable: bool = True, report: dict | None = None) -> bool:
        with self._connection() as connection:
            row = connection.execute("""
                UPDATE otm_ingest_jobs SET
                    state=CASE WHEN %s AND attempts < max_attempts THEN 'retry' ELSE 'failed' END,
                    phase='failed',error=%s,report=COALESCE(%s,report),
                    available_at=now()+(LEAST(900,5*power(2,attempts)) * interval '1 second'),
                    completed_at=CASE WHEN %s AND attempts < max_attempts THEN NULL ELSE now() END,
                    lease_token=NULL,lease_until=NULL,updated_at=now()
                WHERE id=%s AND lease_token=%s AND state='running' AND lease_until > now()
                RETURNING id
            """, (retryable, str(error)[:2000], Jsonb(report) if report is not None else None,
                  retryable, UUID(job_id), UUID(token))).fetchone()
        return row is not None
