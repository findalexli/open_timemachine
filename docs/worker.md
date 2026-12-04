# Durable archive ingestion

The service enqueues Common Crawl WARC object paths in PostgreSQL. A separate
worker downloads each object, persists its raw bytes to S3, imports immutable
captures into the backend, and drains the Solr indexing outbox. Neither job
submission nor retrieval grants access to arbitrary URLs or local files.

```text
crawl-data/CC-MAIN-2025-47/segments/1763188906010.1/warc/CC-MAIN-20251115000100-00000.warc.gz
```

This is an illustrative object-path shape, not a promised existing object.
Use actual paths from a Common Crawl release's `warc.paths.gz` manifest.
The queue accepts only `crawl-data/...warc.gz` keys, rejects traversal, query
strings, fragments, percent escapes and full URLs, and builds download URLs
under `https://data.commoncrawl.org/`. HTTP redirects are never followed.

## Processes

Run the worker with the same PostgreSQL, S3 and Solr settings as the API:

```bash
uv run python -m open_timemachine.worker
```

For a separate indexing process that never claims a large WARC download:

```bash
uv run python -m open_timemachine.worker --index-only
```

`--once` performs one index sync and, unless `--index-only` is set, claims at
most one ingestion job. Schema/bucket/index initialization is idempotent.
Multiple worker processes can share the queue. SIGTERM/SIGINT requests a stop
after the current attempt; the worker continues renewing that attempt's lease.
Allow enough service shutdown grace for the job, or rely on lease recovery
after a forced termination. There is no in-process scheduled task inside the
HTTP service, so restarting an API process does not discard queued work.

## Queue state and ownership

Each unique source object path creates one stable job. Re-enqueueing that path
returns the existing job, including its success/failure state; it does not
silently restart completed work. The normal state progression is:

```text
queued -> running -> succeeded
             |
             +-> retry -> running
             |
             +-> failed
```

After fixing a terminal failure, an authenticated operator can explicitly call
`JobQueue.retry_failed(job_id)`. It accepts only `failed` jobs, makes the job
immediately claimable, and sets `max_attempts = attempts + 5` without resetting
the lifetime attempt counter. Raw archive/progress checkpoints remain pinned.
Previous error and report details are retained in `progress.last_failure` and
the append-only `progress.retry_history` before the active error/report and
lease fields are cleared. Concurrent recovery requests grant one extension;
nonfailed jobs raise `ValueError`, and unknown IDs return `None`. This operation
does not run automatically when the same archive path is enqueued again.

Claims use a PostgreSQL transaction with `FOR UPDATE SKIP LOCKED`. Each claim
increments an attempt counter and creates a new random fencing token with a
database-clock lease. Heartbeat, completion and failure updates require the
current token, `running` state and an unexpired lease. The token is included
only in internal claim results, never in API-facing `enqueue` or `get` results.

The lease defaults to 300 seconds and is renewed by a separate thread every
one-third of the lease duration, capped at 30 seconds. Downloads, S3 uploads,
parsing and index calls therefore do not have to finish within one lease. A
renewal error makes ownership uncertain and stops further cooperative work.
Another worker can reclaim an expired job. A job whose final attempt expires
is moved to `failed` rather than remaining stuck as `running`.

Transient failures retry up to five total attempts with exponential delays
`min(900, 5 × 2^attempts)` seconds. Permanent input validation errors and HTTP
errors other than 408/425/429/5xx fail without retry. Operational exceptions
are recorded by type rather than arbitrary exception text, which might contain
connection credentials. Rejected WARC records result in a terminal failure
with the partial-import report retained for inspection.

## Raw data first, deterministic retries

Downloads stream to temporary disk with explicit network timeouts, a 30-minute
transfer deadline and `MAX_WARC_BYTES` enforcement. HTTP content encoding must
be identity; the stored bytes must remain the original compressed WARC.
Content-Length is checked when provided, and the running byte count enforces
the limit when it is absent. The default maximum is 2 GiB; provide sufficient
temporary disk for each concurrent worker and a separate bound on container
memory. The worker does not load a whole WARC into RAM.

After computing SHA-256, the worker uploads the object under:

```text
raw/warc/<sha256>.warc.gz
```

The S3 length/hash metadata is checked, and the raw key, hash and byte count
are committed in a queue heartbeat **before any extracted capture is written**.
Capture provenance records the Common Crawl path, raw object key, raw hash,
WARC record ordinal/ID, payload digest and extraction version. S3 keys and
hashes identify the source bytes; imported timestamps remain evidence supplied
by the archive, not a cryptographic proof of historical existence.

On retry, an existing raw checkpoint is restored from S3 and its bytes are
hashed again before import. The worker does not redownload a possibly changed
source after this checkpoint. A coherent `progress.warc_checkpoint` binds that
SHA-256, the extraction version, the physical completed-record ordinal and
cumulative imported/skipped/rejected counts with up to 100 rejection details.
It is saved atomically after each 100 completed records, at EOF, and on ordinary
interruption when ownership still permits persistence. A record counts as
completed only after its backend write returns or its skip/rejection is fully
accounted for. An EOF flag is written only after the iterator finishes.

Resume validates the checkpoint's checksum, input hash, version and count
invariants before skipping any records. Existing `warcio.ArchiveIterator`
traverses the completed prefix without extracting HTML or rewriting captures;
physical record numbers in provenance do not change. There is no custom WARC
parser or unsafe seek into gzip. A write committed just before an interrupted
acknowledgment may be replayed idempotently. Checkpoint integrity checks detect
corruption, not a hostile operator who can rewrite both state and its checksum;
this is trusted internal queue state and must not be accepted from API clients.

Legacy `last_record` is observability only and is **never** used to skip work,
because it lacks coherent counts. An older job therefore replays its prefix
once to establish the new checkpoint. `imported_this_attempt` counts writes
issued by the current attempt, while final imported/skipped/rejected counts
are cumulative over the whole WARC, including resumed records. Neither is a
count of newly inserted captures; backend corpus statistics are authoritative.
Job IDs, attempt counters, wall-clock times and temporary filenames do not enter
capture identity.

The delivery guarantee is **at least once**, not exactly once. A lease loss
cannot cancel an already executing database/S3 operation; immutable capture
identity and the backend's idempotency make overlapping retries safe. Queue
fencing prevents a stale worker from finishing or changing the newer claim's
job state. Upgrading extraction logic can change capture identities; coordinate
such upgrades rather than mixing importer versions across retries.

## Indexing and partial results

Ingestion writes through the backend's durable indexing outbox. After parsing,
the worker drains up to 100 batches of 100 URLs, recording the count. It also
drains the outbox while idle, and a dedicated `--index-only` process can do so
concurrently. Job `succeeded` means the archive import completed with no
rejected records; `index_delivery` in the report explicitly states that index
delivery continues through the outbox. It does not promise that all pending
URLs in the entire corpus are already searchable.

Partial captures are not rolled back if a later record fails. A failed job
report distinguishes imported, skipped and rejected records; already committed
captures remain valid backend entries. WARC revisit records are skipped rather
than resolved against a live website. An archive containing no WARC records is
rejected. Operators should investigate failed jobs before including their
coverage in a released corpus snapshot.

## Validation

Unit tests cover fixed-host/size enforcement, raw persistence before capture
writes, checksum validation, repeat ingestion after interruption, deterministic
provenance, heartbeat failures, partial-error reports and independent indexing.

PostgreSQL integration tests create an isolated randomly named schema and drop
only that schema afterward. They exercise concurrent enqueue deduplication,
locked-row skipping, concurrent claims, token fencing, lease expiry/reclaim,
retry backoff and exhausted attempts:

```bash
OTM_TEST_DATABASE_URL="$DATABASE_URL" uv run pytest -q tests/test_jobs.py
```

Without `OTM_TEST_DATABASE_URL`, these database integration tests are explicitly
skipped. Use a test database for this command. The worker tests use synthetic
WARC records; live Common Crawl ingestion and full backend smoke results must
be reported separately.
