"""Hostable archive backend: PostgreSQL authority, S3 bytes, Solr retrieval.

Captures are immutable; validity intervals and the retryable search projection
are derived state. Solr uses shared corpus statistics: its ranking is NOT a
historically frozen ranking model. Returned content is checked against Postgres.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import boto3
import httpx
from botocore.config import Config
from botocore.exceptions import ClientError
from psycopg.errors import DeadlockDetected, LockNotAvailable, SerializationFailure
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_random_exponential

from .core import canonical_url, digest, stable_json, timestamp

ENGINE_VERSION = "solr-interval-bm25-title3-v1"
RANKING_WARNING = (
    "Solr BM25 uses shared corpus statistics, including later captures. Content is cutoff-validated; "
    "rankings are not certified free of future corpus influence or reproducible across index updates."
)
INFINITY_US = 9223372036854775807
MAX_TEXT_BYTES = 8 * 1024 * 1024
MAX_URL_BYTES = 2000
MAX_OBJECT_BYTES = 64 * 1024 * 1024
MAX_INDEX_BATCH_BYTES = 16 * 1024 * 1024
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

DDL = """
CREATE TABLE IF NOT EXISTS otm_captures (
    id TEXT PRIMARY KEY CHECK (length(id) = 64),
    url TEXT NOT NULL,
    captured_us BIGINT NOT NULL,
    valid_to_us BIGINT NOT NULL DEFAULT 9223372036854775807,
    metadata JSONB NOT NULL,
    object_key TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (url, captured_us),
    CHECK (valid_to_us > captured_us)
);
CREATE INDEX IF NOT EXISTS otm_captures_url_time ON otm_captures(url, captured_us DESC);
CREATE TABLE IF NOT EXISTS otm_index_outbox (
    url TEXT PRIMARY KEY,
    generation BIGINT NOT NULL DEFAULT 1,
    indexed_generation BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    indexed_at TIMESTAMPTZ,
    CHECK (generation >= indexed_generation)
);
CREATE INDEX IF NOT EXISTS otm_outbox_pending ON otm_index_outbox(updated_at, url)
    WHERE generation > indexed_generation;
CREATE OR REPLACE FUNCTION otm_protect_capture() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'archive captures cannot be deleted through ordinary writes';
    END IF;
    IF (NEW.id, NEW.url, NEW.captured_us, NEW.metadata, NEW.object_key, NEW.created_at)
        IS DISTINCT FROM
       (OLD.id, OLD.url, OLD.captured_us, OLD.metadata, OLD.object_key, OLD.created_at) THEN
        RAISE EXCEPTION 'archive capture identity and metadata are immutable';
    END IF;
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS otm_capture_immutable ON otm_captures;
CREATE TRIGGER otm_capture_immutable BEFORE UPDATE OR DELETE ON otm_captures
    FOR EACH ROW EXECUTE FUNCTION otm_protect_capture();
"""

SOLR_FIELDS = [
    {"name": "otm_url", "type": "string", "stored": True, "indexed": True},
    {"name": "otm_host", "type": "string", "stored": True, "indexed": True},
    {"name": "otm_domains", "type": "string", "stored": False, "indexed": True, "multiValued": True},
    {"name": "otm_title", "type": "otm_text", "stored": False, "indexed": True},
    {"name": "otm_body", "type": "otm_text", "stored": False, "indexed": True},
    {"name": "otm_valid_from_us", "type": "plong", "stored": True, "indexed": True, "docValues": True},
    {"name": "otm_valid_to_us", "type": "plong", "stored": True, "indexed": True, "docValues": True},
]


def timestamp_us(value: str) -> int:
    """Integer arithmetic preserves microseconds, including dates before 1970."""
    elapsed = datetime.fromisoformat(timestamp(value).replace("Z", "+00:00")) - EPOCH
    return (elapsed.days * 86400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds


def _validate_capture_unicode(value: Any) -> None:
    """Reject JSON strings PostgreSQL cannot store before any external writes.

    NUL is valid JSON syntax but forbidden by PostgreSQL text/JSONB. Surrogate
    code points are not Unicode scalar values and cannot be encoded as UTF-8.
    Validate keys as well as values; archive headers also reach provenance.
    """
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > 64:
            raise ValueError("capture metadata exceeds the maximum nesting depth")
        if isinstance(item, str):
            if re.search("[\x00\ud800-\udfff]", item):
                raise ValueError("capture strings cannot contain NUL or surrogate Unicode characters")
        elif isinstance(item, dict):
            stack.extend((key, depth + 1) for key in item)
            stack.extend((element, depth + 1) for element in item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend((element, depth + 1) for element in item)


def literal_query(query: str) -> str:
    """Only quoted Unicode word tokens enter the Solr query parser."""
    if not isinstance(query, str) or not query.strip() or len(query) > 2000:
        raise ValueError("query must contain 1–2000 characters")
    terms = list(dict.fromkeys(re.findall(r"\w+", query, re.UNICODE)))[:64]
    return " OR ".join(f'"{term}"' for term in terms)


def _domains(values: list[str] | None) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > 100:
        raise ValueError("domain filters must be lists of at most 100 hostnames")
    result = []
    for value in values:
        if not isinstance(value, str):
            raise ValueError("domain filters must contain hostnames")
        try:
            value = value.lower().rstrip(".").encode("idna").decode("ascii")
        except UnicodeError as error:
            raise ValueError("invalid domain filter") from error
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", value):
            raise ValueError("domain filters must be plain hostnames, without URLs or wildcards")
        if any(
            not part or len(part) > 63 or part.startswith("-") or part.endswith("-")
            for part in value.split(".")
        ):
            raise ValueError("invalid hostname label")
        result.append(value)
    return sorted(set(result))


def _host_domains(url: str) -> tuple[str, list[str]]:
    host = (urlsplit(url).hostname or "").lower()
    if ":" in host:
        return host, [host]
    host = host.rstrip(".").encode("idna").decode("ascii")
    parts = host.split(".")
    return host, [".".join(parts[start:]) for start in range(len(parts))]


def _snippet(text: str, query: str) -> str:
    tokens = re.findall(r"\w+", query.casefold())[:64]
    lowered = text.casefold()
    starts = [lowered.find(token) for token in tokens if token in lowered]
    start = max(0, min(starts, default=0) - 100)
    return ("… " if start else "") + text[start : start + 600] + (" …" if len(text) > start + 600 else "")


class Backend:
    def __init__(self, settings: Any):
        self.settings = settings
        self.bucket = settings.s3_bucket
        self.solr_url = settings.solr_url.rstrip("/")
        self.pool = ConnectionPool(
            settings.database_url,
            min_size=0,
            max_size=10,
            timeout=30,
            open=False,
            kwargs={
                "row_factory": dict_row,
                "connect_timeout": 10,
                "options": "-c statement_timeout=60000 -c lock_timeout=10000",
            },
        )
        self._pool_lock = threading.Lock()
        self.http = httpx.Client(timeout=30.0, follow_redirects=False)
        self.s3 = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            aws_access_key_id=settings.s3_access_key,
            aws_secret_access_key=settings.s3_secret_key,
            region_name=settings.s3_region,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=5,
                read_timeout=30,
                retries={"mode": "standard", "max_attempts": 2},
            ),
        )

    @contextmanager
    def _connection(self):
        if self.pool.closed:
            with self._pool_lock:
                if self.pool.closed:
                    self.pool.open()
        with self.pool.connection() as connection:
            yield connection

    def _solr(self, method: str, path: str, **kwargs: Any) -> dict:
        response = self.http.request(method, self.solr_url + path, **kwargs)
        response.raise_for_status()
        body = response.json()
        if body.get("error") or body.get("errors") or body.get("responseHeader", {}).get("status", 0):
            raise RuntimeError("Solr rejected the archive operation")
        return body

    def initialize(self) -> None:
        """Initialize a pre-created Solr core, Postgres schema, and S3 bucket."""
        with self._connection() as connection:
            # Serialize initialization across service/worker processes using the
            # same authoritative database, including external schema mutations.
            connection.execute("SELECT pg_advisory_xact_lock(7283619201923)")
            state = connection.execute("""
                SELECT to_regclass('public.otm_captures') IS NOT NULL AS captures,
                       to_regclass('public.otm_index_outbox') IS NOT NULL AS outbox,
                       to_regclass('public.otm_captures_url_time') IS NOT NULL AS time_index,
                       to_regclass('public.otm_outbox_pending') IS NOT NULL AS pending_index,
                       EXISTS (
                           SELECT 1 FROM pg_trigger
                           WHERE tgrelid=to_regclass('public.otm_captures')
                             AND tgname='otm_capture_immutable' AND NOT tgisinternal
                             AND tgenabled <> 'D'
                             AND tgfoid=to_regprocedure('public.otm_protect_capture()')
                       ) AS immutable_trigger
            """).fetchone()
            if not any(state.values()):
                connection.execute(DDL)
            elif not all(state.values()):
                raise RuntimeError("incomplete archive schema; an explicit schema migration is required")
            else:
                # Existing deployments need only compatibility reads. Repeating
                # DROP TRIGGER / CREATE INDEX while bulk ingestion and index
                # publication run can create a cross-table DDL deadlock cycle.
                connection.execute(
                    "SELECT id,url,captured_us,valid_to_us,metadata,object_key,created_at "
                    "FROM otm_captures LIMIT 0"
                )
                connection.execute(
                    "SELECT url,generation,indexed_generation,updated_at,indexed_at "
                    "FROM otm_index_outbox LIMIT 0"
                )
            try:
                self.s3.head_bucket(Bucket=self.bucket)
            except ClientError as error:
                if str(error.response.get("Error", {}).get("Code")) not in {
                    "404",
                    "NoSuchBucket",
                    "NotFound",
                }:
                    raise
                args = {"Bucket": self.bucket}
                if self.settings.s3_region != "us-east-1":
                    args["CreateBucketConfiguration"] = {"LocationConstraint": self.settings.s3_region}
                self.s3.create_bucket(**args)
            schema = self._solr("GET", "/schema", params={"wt": "json"})["schema"]
            if schema.get("uniqueKey") != "id":
                raise ValueError("Solr core must use id as its uniqueKey")
            types = {item["name"]: item for item in schema["fieldTypes"]}
            for required in ("string", "plong"):
                if required not in types:
                    raise ValueError(f"Solr core is missing required field type {required}")
            if "otm_text" not in types:
                self._solr(
                    "POST",
                    "/schema",
                    json={
                        "add-field-type": {
                            "name": "otm_text",
                            "class": "solr.TextField",
                            "positionIncrementGap": "100",
                            "analyzer": {
                                "tokenizer": {"class": "solr.StandardTokenizerFactory"},
                                "filters": [{"class": "solr.LowerCaseFilterFactory"}],
                            },
                        }
                    },
                )
            elif types["otm_text"].get("class") != "solr.TextField":
                raise ValueError("existing otm_text Solr field type is incompatible")
            fields = {item["name"]: item for item in schema["fields"]}
            for field in SOLR_FIELDS:
                existing = fields.get(field["name"])
                if existing is None:
                    self._solr("POST", "/schema", json={"add-field": field})
                elif any(existing.get(key, False) != value for key, value in field.items() if key != "name"):
                    raise ValueError(f"existing Solr field {field['name']} has incompatible settings")

    def _object(self, row: dict) -> dict:
        response = self.s3.get_object(Bucket=self.bucket, Key=row["object_key"])
        stream = response["Body"]
        try:
            raw = stream.read(MAX_OBJECT_BYTES + 1)
        finally:
            stream.close()
        if len(raw) > MAX_OBJECT_BYTES:
            raise ValueError("archived object exceeds the read bound")
        payload = json.loads(raw)
        if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
            raise ValueError("archived object has invalid content")
        identity = {key: value for key, value in payload.items() if key != "id"}
        if payload.get("id") != row["id"] or digest(identity) != row["id"]:
            raise ValueError("archived object identity hash mismatch")
        if hashlib.sha256(payload["text"].encode()).hexdigest() != payload.get("content_sha256"):
            raise ValueError("archived text hash mismatch")
        metadata = {key: value for key, value in payload.items() if key != "text"}
        if metadata != row["metadata"]:
            raise ValueError("archived object does not match authoritative metadata")
        return payload

    @retry(
        retry=retry_if_exception_type((DeadlockDetected, SerializationFailure, LockNotAvailable)),
        wait=wait_random_exponential(multiplier=0.1, max=2),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    def add_capture(
        self,
        url: str,
        captured_at: str,
        text: str,
        title: str = "",
        published_at: str | None = None,
        source: str = "import",
        provenance: dict | None = None,
    ) -> str:
        _validate_capture_unicode(
            {
                "url": url,
                "captured_at": captured_at,
                "text": text,
                "title": title,
                "published_at": published_at,
                "source": source,
                "provenance": provenance,
            }
        )
        if not isinstance(text, str) or not text.strip() or len(text.encode()) > MAX_TEXT_BYTES:
            raise ValueError("capture text must be nonempty and at most 8 MiB")
        if not isinstance(title, str) or len(title) > 10000 or not isinstance(source, str) or not source:
            raise ValueError("title must be a string up to 10000 characters; source must be nonempty")
        if provenance is not None and not isinstance(provenance, dict):
            raise ValueError("provenance must be an object")
        url, captured_at = canonical_url(url), timestamp(captured_at)
        # PostgreSQL B-tree keys have a page-dependent size limit. Until URL
        # lookup keys migrate to hashes, quarantine long URLs per record rather
        # than aborting an entire WARC job with ProgramLimitExceeded.
        if len(url.encode("utf-8")) > MAX_URL_BYTES:
            raise ValueError("capture URL exceeds the current 2000-byte storage limit")
        # IDNA/hostname failures must be found during ingestion, before a bad
        # record can repeatedly poison an otherwise healthy Solr outbox batch.
        host, _ = _host_domains(url)
        if not host:
            raise ValueError("capture URL has an empty hostname")
        captured_us = timestamp_us(captured_at)
        payload = {
            "url": url,
            "captured_at": captured_at,
            "text": text,
            "title": title,
            "published_at": timestamp(published_at) if published_at is not None else None,
            "source": source,
            "provenance": provenance or {},
            "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
        }
        capture_id = digest(payload)
        payload["id"] = capture_id
        raw = stable_json(payload).encode()
        if len(raw) > MAX_OBJECT_BYTES:
            raise ValueError("capture object exceeds 64 MiB")
        object_key = f"captures/{capture_id[:2]}/{capture_id}.json"
        metadata = {key: value for key, value in payload.items() if key != "text"}
        with self._connection() as connection:
            # Every importer and index publisher acquires this same URL lock.
            connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (url,))
            previous = connection.execute(
                "SELECT id,metadata FROM otm_captures WHERE url=%s AND captured_us=%s", (url, captured_us)
            ).fetchone()
            if previous:
                if previous["id"] != capture_id:
                    # A WARC record can occur in several archive objects. Keep
                    # first-ingested provenance for byte-identical evidence,
                    # instead of failing a whole import on a duplicate copy.
                    identity_keys = ("url", "captured_at", "title", "published_at", "content_sha256")
                    if any(previous["metadata"].get(key) != payload[key] for key in identity_keys):
                        raise ValueError(
                            "conflicting capture for the same URL and timestamp; originals are immutable"
                        )
                return previous["id"]
            # Write bytes before metadata becomes visible. A failed database
            # transaction may leave a harmless content-addressed orphan object.
            try:
                self.s3.put_object(
                    Bucket=self.bucket,
                    Key=object_key,
                    Body=raw,
                    ContentType="application/json",
                    IfNoneMatch="*",
                )
            except ClientError as error:
                if str(error.response.get("Error", {}).get("Code")) not in {"412", "PreconditionFailed"}:
                    raise
                self._object({"id": capture_id, "object_key": object_key, "metadata": metadata})
            successor = connection.execute(
                "SELECT captured_us FROM otm_captures WHERE url=%s AND captured_us>%s "
                "ORDER BY captured_us LIMIT 1",
                (url, captured_us),
            ).fetchone()
            valid_to = successor["captured_us"] if successor else INFINITY_US
            connection.execute(
                "INSERT INTO otm_captures (id,url,captured_us,valid_to_us,metadata,object_key) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                (capture_id, url, captured_us, valid_to, Jsonb(metadata), object_key),
            )
            connection.execute(
                "UPDATE otm_captures SET valid_to_us=%s WHERE id=("
                "SELECT id FROM otm_captures WHERE url=%s AND captured_us<%s ORDER BY captured_us DESC LIMIT 1)",
                (captured_us, url, captured_us),
            )
            connection.execute(
                "INSERT INTO otm_index_outbox (url) VALUES (%s) ON CONFLICT(url) DO UPDATE SET "
                "generation=otm_index_outbox.generation+1, updated_at=clock_timestamp()",
                (url,),
            )
        return capture_id

    def fetch(self, url: str, as_of: str) -> dict | None:
        url, cutoff = canonical_url(url), timestamp_us(as_of)
        with self._connection() as connection:
            row = connection.execute(
                "SELECT id,metadata,object_key FROM otm_captures WHERE url=%s AND captured_us<=%s "
                "ORDER BY captured_us DESC LIMIT 1",
                (url, cutoff),
            ).fetchone()
        return self._object(row) if row else None

    def fetch_capture(self, capture_id: str, url: str, as_of: str) -> dict | None:
        """Replay a cited immutable capture even if more history was ingested later."""
        if not re.fullmatch(r"[a-f0-9]{64}", capture_id):
            raise ValueError("capture_id must be a SHA-256 capture identifier")
        url, cutoff = canonical_url(url), timestamp_us(as_of)
        with self._connection() as connection:
            row = connection.execute(
                "SELECT id,metadata,object_key FROM otm_captures WHERE id=%s AND url=%s AND captured_us<=%s",
                (capture_id, url, cutoff),
            ).fetchone()
        return self._object(row) if row else None

    def sync_index(self, limit: int = 100) -> int:
        """Publish at most `limit` URL histories, committing Solr before ack.

        Partial writes and process crashes are safe to replay. During projection
        lag search drops IDs that disagree with authoritative historical state.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("sync limit must be between 1 and 1000 URLs")
        with self._connection() as connection:
            urls = connection.execute(
                "SELECT url FROM otm_index_outbox WHERE generation>indexed_generation "
                "ORDER BY updated_at,url LIMIT %s",
                (limit,),
            ).fetchall()
            acknowledgements = []
            batch, batch_bytes = [], 0
            for item in urls:
                url = item["url"]
                acquired = connection.execute(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS acquired", (url,)
                ).fetchone()["acquired"]
                if not acquired:
                    continue
                pending = connection.execute(
                    "SELECT generation,indexed_generation FROM otm_index_outbox WHERE url=%s FOR UPDATE",
                    (url,),
                ).fetchone()
                if pending is None or pending["generation"] <= pending["indexed_generation"]:
                    continue
                # Nonblocking advisory acquisition avoids deadlocks between
                # workers holding several URLs. Keep every acquired lock until
                # the single final commit and all outbox acknowledgements.
                acknowledgements.append((pending["generation"], url, pending["generation"]))
                with connection.cursor(name="otm_sync_" + uuid.uuid4().hex, row_factory=dict_row) as cursor:
                    cursor.execute(
                        "SELECT id,url,captured_us,valid_to_us,metadata,object_key FROM otm_captures "
                        "WHERE url=%s ORDER BY captured_us",
                        (url,),
                    )
                    for row in cursor:
                        payload = self._object(row)
                        host, domains = _host_domains(row["url"])
                        document = {
                            "id": row["id"],
                            "otm_url": row["url"],
                            "otm_host": host,
                            "otm_domains": domains,
                            "otm_title": payload["title"],
                            "otm_body": payload["text"],
                            "otm_valid_from_us": row["captured_us"],
                            "otm_valid_to_us": row["valid_to_us"],
                        }
                        size = len(stable_json(document).encode())
                        if batch and (batch_bytes + size > MAX_INDEX_BATCH_BYTES or len(batch) >= 100):
                            self._solr("POST", "/update", json=batch)
                            batch, batch_bytes = [], 0
                        batch.append(document)
                        batch_bytes += size
            if not acknowledgements:
                return 0
            if batch:
                self._solr("POST", "/update", json=batch)
            # One hard commit per batch of URLs, not per page. Acknowledgements
            # are committed together by the surrounding Postgres transaction.
            self._solr("POST", "/update", json={"commit": {"waitSearcher": True}})
            for acknowledgement in acknowledgements:
                connection.execute(
                    "UPDATE otm_index_outbox SET indexed_generation=%s,indexed_at=clock_timestamp() "
                    "WHERE url=%s AND generation=%s",
                    acknowledgement,
                )
        return len(acknowledgements)

    def search(
        self,
        query: str,
        as_of: str,
        k: int = 10,
        allowed_domains: list[str] | None = None,
        blocked_domains: list[str] | None = None,
    ) -> dict:
        expression = literal_query(query)
        if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= 100:
            raise ValueError("k must be between 1 and 100")
        allowed, blocked = _domains(allowed_domains), _domains(blocked_domains)
        if allowed and blocked:
            raise ValueError("allowed_domains and blocked_domains are mutually exclusive")
        cutoff, cutoff_us = timestamp(as_of), timestamp_us(as_of)
        candidate_limit = min(500, max(k * 5, 50))
        filters = [
            f"otm_valid_from_us:[* TO {cutoff_us}]",
            f"otm_valid_to_us:[{cutoff_us + 1} TO *]",
        ]
        if allowed or blocked:
            domain_clause = " OR ".join(f'"{domain}"' for domain in (allowed or blocked))
            filters.append(("-" if blocked else "") + f"otm_domains:({domain_clause})")
        result = {"response": {"docs": [], "numFound": 0}}
        if expression:
            result = self._solr(
                "POST",
                "/select",
                json={
                    "params": {
                        "defType": "edismax",
                        "q": expression,
                        "qf": "otm_title^3 otm_body",
                        "uf": "-*",
                        "q.op": "OR",
                        "mm": "1",
                        "fq": filters,
                        "rows": candidate_limit,
                        "fl": "id,otm_url,score",
                        "sort": "score desc,id asc",
                        "wt": "json",
                        "timeAllowed": 10000,
                    }
                },
            )
        candidates = result["response"]["docs"]
        if len(candidates) > candidate_limit:
            raise ValueError("Solr returned more candidates than requested")
        urls = list({doc["otm_url"] for doc in candidates})
        with self._connection() as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            authoritative = (
                connection.execute(
                    "SELECT DISTINCT ON (url) id,url,metadata,object_key FROM otm_captures "
                    "WHERE url=ANY(%s) AND captured_us<=%s ORDER BY url,captured_us DESC",
                    (urls, cutoff_us),
                ).fetchall()
                if urls
                else []
            )
            pending = connection.execute(
                "SELECT count(*) AS count FROM otm_index_outbox WHERE generation>indexed_generation"
            ).fetchone()["count"]
        latest = {row["url"]: row for row in authoritative}
        hits, rejected, seen = [], 0, set()
        for candidate in candidates:
            row = latest.get(candidate["otm_url"])
            if row is None or row["id"] != candidate["id"]:
                rejected += 1
                continue
            if row["url"] in seen:
                continue
            host, domains = _host_domains(row["url"])
            if (allowed and not set(domains).intersection(allowed)) or set(domains).intersection(blocked):
                rejected += 1
                continue
            if len(hits) < k:
                page = self._object(row)
                hits.append(
                    {
                        **row["metadata"],
                        "host": host,
                        "snippet": _snippet(page["text"], query),
                        "score": candidate.get("score", 0),
                    }
                )
                seen.add(row["url"])
        num_found = result["response"]["numFound"]
        partial = result.get("responseHeader", {}).get("partialResults", False)
        return {
            "query": query,
            "as_of": cutoff,
            "engine": ENGINE_VERSION,
            "hits": hits,
            "index_lag": bool(pending or rejected),
            "pending_index_urls": pending,
            "stale_candidates_rejected": rejected,
            "truncated": partial in (True, "true", "omitted")
            or (num_found > len(candidates) and len(hits) < k),
            "candidate_limit": candidate_limit,
            "candidates_examined": len(candidates),
            "solr_num_found": num_found,
            "ranking_warning": RANKING_WARNING,
        }

    def stats(self) -> dict:
        with self._connection() as connection:
            captures = connection.execute(
                "SELECT count(*) AS captures, count(DISTINCT url) AS urls, "
                "min(captured_us) AS oldest_capture_us,max(captured_us) AS newest_capture_us FROM otm_captures"
            ).fetchone()
            queue = connection.execute(
                "SELECT count(*) AS pending_index_urls,min(updated_at) AS oldest_pending_index_at "
                "FROM otm_index_outbox WHERE generation>indexed_generation"
            ).fetchone()
            source_counts = connection.execute(
                "SELECT metadata->>'source' AS source,count(*) AS captures FROM otm_captures "
                "GROUP BY metadata->>'source' ORDER BY source"
            ).fetchall()
        oldest = queue["oldest_pending_index_at"]
        queue["oldest_pending_index_at"] = oldest.isoformat() if oldest else None
        return {
            **captures,
            **queue,
            "by_source": source_counts,
            "engine": ENGINE_VERSION,
            "ranking_warning": RANKING_WARNING,
        }

    def health(self) -> dict:
        components = {}
        checks = {
            "postgres": self._check_postgres,
            "s3": lambda: self.s3.head_bucket(Bucket=self.bucket),
            "solr": self._check_solr,
        }
        for name, check in checks.items():
            try:
                check()
                components[name] = "ok"
            except Exception as error:
                # Do not expose connection URLs, credentials, or provider bodies.
                components[name] = type(error).__name__
        return components

    def _check_postgres(self) -> None:
        with self._connection() as connection:
            connection.execute("SELECT 1 FROM otm_captures LIMIT 1")
            connection.execute("SELECT 1 FROM otm_index_outbox LIMIT 1")

    def _check_solr(self) -> None:
        self._solr("GET", "/admin/ping", params={"wt": "json"})
        fields = self._solr("GET", "/schema/fields", params={"wt": "json"})["fields"]
        names = {field["name"] for field in fields}
        if not {field["name"] for field in SOLR_FIELDS}.issubset(names):
            raise ValueError("Solr archive schema is incomplete")

    def close(self) -> None:
        self.http.close()
        self.pool.close()
        self.s3.close()
