import hashlib
import io
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from open_timemachine.core import digest
from open_timemachine.jobs import JobQueue, common_crawl_path
from open_timemachine.worker import (
    InvalidArchive,
    LeaseGuard,
    LeaseLost,
    download_warc,
    process_job,
    restore_warc,
    run_forever,
)

SOURCE = "crawl-data/CC-MAIN-2025-47/segments/1763188906010.1/warc/CC-MAIN-20251115000100-00000.warc.gz"


@pytest.mark.parametrize("path", [
    "https://data.commoncrawl.org/" + SOURCE, "https://localhost/a.warc.gz",
    "/tmp/a.warc.gz", "crawl-data/../a.warc.gz", "crawl-data/./a.warc.gz",
    "crawl-data//a.warc.gz", "crawl-data/%2e%2e/a.warc.gz", "crawl-data/a.warc.gz?x=1",
    "crawl-data/a.warc.gz#fragment", "crawl-data/a\\b.warc.gz", "crawl-data/a.warc.gz\n",
])
def test_only_explicit_common_crawl_object_paths_are_accepted(path):
    with pytest.raises(ValueError):
        common_crawl_path(path)


def test_valid_common_crawl_path():
    assert common_crawl_path(SOURCE) == SOURCE


class FakeQueue:
    lease_seconds = 60

    def __init__(self):
        self.progress, self.events = {}, []
        self.allowed = True
        self.failed = self.completed = None

    def heartbeat(self, job_id, token, *, phase=None, progress=None):
        self.events.append(phase)
        self.progress.update(progress or {})
        return self.allowed

    def complete(self, job_id, token, report):
        self.completed = report
        return True

    def fail(self, job_id, token, error, **kwargs):
        self.failed = {"error": error, **kwargs}
        return True


def job(progress=None):
    return {"id": str(uuid4()), "lease_token": str(uuid4()), "warc_path": SOURCE, "progress": progress or {}}


def warc_bytes(*bodies):
    stream = io.BytesIO()
    writer = WARCWriter(stream, gzip=True)
    for index, body in enumerate(bodies):
        record = writer.create_warc_record(
            f"https://example.org/{index}", "response", payload=io.BytesIO(body),
            http_headers=StatusAndHeaders("200 OK", [("Content-Type", "text/html")], protocol="HTTP/1.1"),
            warc_headers_dict={"WARC-Date": "2025-01-01T00:00:00Z"},
        )
        writer.write_record(record)
    return stream.getvalue()


class FakeS3:
    def __init__(self):
        self.objects, self.metadata = {}, {}

    def upload_file(self, path, bucket, key, *, ExtraArgs, Callback):
        self.objects[key] = Path(path).read_bytes()
        self.metadata[key] = ExtraArgs["Metadata"]
        Callback(len(self.objects[key]))

    def head_object(self, *, Bucket, Key):
        return {"ContentLength": len(self.objects[Key]), "Metadata": self.metadata[Key]}

    def get_object(self, *, Bucket, Key):
        return {"ContentLength": len(self.objects[Key]), "Body": io.BytesIO(self.objects[Key])}


class FakeBackend:
    bucket = "test-bucket"

    def __init__(self, queue):
        self.queue, self.s3 = queue, FakeS3()
        self.captures, self.index_calls = {}, 0
        self.fail_after = None
        self.calls = 0

    def add_capture(self, **fields):
        # Raw bytes and durable checkpoint must exist before any capture write.
        key = fields["provenance"]["raw_warc_key"]
        assert key in self.s3.objects
        assert self.queue.progress["raw_key"] == key
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            self.fail_after = None
            raise RuntimeError("simulated backend outage")
        identifier = digest(fields)
        self.captures[identifier] = fields
        return identifier

    def sync_index(self, limit=100):
        self.index_calls += 1
        return 0


def test_archive_persisted_before_ingestion_and_progress_reported():
    data = warc_bytes(b"<title>Poll</title><p>Early poll</p>")
    queue, requests = FakeQueue(), []
    backend = FakeBackend(queue)

    def transport(request):
        requests.append(request)
        return httpx.Response(200, headers={"Content-Length": str(len(data))}, stream=httpx.ByteStream(data))

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        process_job(queue, backend, SimpleNamespace(max_warc_bytes=1000000), job(), client=client)
    assert len(requests) == 1
    assert requests[0].url.host == "data.commoncrawl.org"
    assert queue.failed is None
    assert queue.completed["imported"] == 1
    assert queue.completed["raw_warc_sha256"] == hashlib.sha256(data).hexdigest()
    assert queue.progress["last_record"] == 1
    assert backend.index_calls == 1


def test_interrupted_import_replays_from_archived_bytes_without_duplicates():
    data = warc_bytes(b"<p>First</p>", b"<p>Second</p>")
    queue = FakeQueue()
    backend = FakeBackend(queue)
    backend.fail_after = 1

    def transport(request):
        return httpx.Response(200, stream=httpx.ByteStream(data))

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        process_job(queue, backend, SimpleNamespace(max_warc_bytes=1000000), job(), client=client)
    assert queue.failed["retryable"] is True
    assert len(backend.captures) == 1
    assert queue.progress["warc_checkpoint"]["completed_record"] == 1
    assert queue.progress["warc_checkpoint"]["complete"] is False
    assert queue.progress["warc_checkpoint"]["stats"]["imported"] == 1
    first_identifier = next(iter(backend.captures))

    def forbidden_network(request):
        raise AssertionError("retry must restore its pinned raw WARC from S3")

    with httpx.Client(transport=httpx.MockTransport(forbidden_network)) as client:
        process_job(queue, backend, SimpleNamespace(max_warc_bytes=1000000), job(dict(queue.progress)), client=client)
    assert queue.completed["imported"] == 2
    assert queue.completed["archive_complete"] is True
    assert backend.calls == 3  # First record is skipped on resume, not written again.
    assert len(backend.captures) == 2
    assert first_identifier in backend.captures
    assert all("tmp" not in str(capture["provenance"]) for capture in backend.captures.values())


def test_malformed_records_produce_terminal_partial_failure():
    data = warc_bytes(b"<p>Valid record</p>", b"")
    queue, backend = FakeQueue(), None
    backend = FakeBackend(queue)
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=httpx.ByteStream(data)))) as client:
        process_job(queue, backend, SimpleNamespace(max_warc_bytes=1000000), job(), client=client)
    assert queue.completed is None
    assert queue.failed["retryable"] is False
    assert queue.failed["report"]["imported"] == 1
    assert queue.failed["report"]["rejected"] == 1


def test_legacy_last_record_without_coherent_stats_never_skips_ingestion():
    data = warc_bytes(b"<p>First</p>", b"<p>Second</p>")
    queue = FakeQueue()
    backend = FakeBackend(queue)
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=httpx.ByteStream(data)))) as client:
        process_job(queue, backend, SimpleNamespace(max_warc_bytes=1000000), job({"last_record": 90000}), client=client)
    assert backend.calls == 2
    assert queue.completed["imported"] == 2
    assert queue.progress["warc_checkpoint"]["completed_record"] == 2


@pytest.mark.parametrize("response,max_bytes", [
    (lambda: httpx.Response(302, headers={"Location": "http://127.0.0.1/private"}), 10),
    (lambda: httpx.Response(200, headers={"Content-Length": "11"}, stream=httpx.ByteStream(b"abcdefghijk")), 10),
    (lambda: httpx.Response(200, stream=httpx.ByteStream(b"abcdefghijk")), 10),
    (lambda: httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"abcdef")), 10),
])
def test_download_rejects_redirects_oversize_and_transcoded_bytes(tmp_path, response, max_bytes):
    queue = FakeQueue()
    with LeaseGuard(queue, job()) as guard, httpx.Client(transport=httpx.MockTransport(lambda request: response())) as client:
        with pytest.raises((InvalidArchive, httpx.HTTPStatusError)):
            download_warc(client, SOURCE, tmp_path / "archive", max_bytes, guard)


def test_raw_checksum_verified_before_restored_archive_is_ingested(tmp_path):
    queue = FakeQueue()
    backend = FakeBackend(queue)
    expected = "0" * 64
    key = f"raw/warc/{expected}.warc.gz"
    backend.s3.objects[key] = b"corrupt"
    with LeaseGuard(queue, job()) as guard:
        with pytest.raises(InvalidArchive, match="checksum"):
            restore_warc(backend, key, expected, tmp_path / "archive", 100, guard)


def test_lease_failure_stops_work_and_background_renewal_runs():
    queue = FakeQueue()
    queue.allowed = False
    with pytest.raises(LeaseLost):
        with LeaseGuard(queue, job()):
            pytest.fail("work must not start without ownership")
    queue.allowed, queue.lease_seconds = True, 1
    heartbeat = threading.Event()
    original = queue.heartbeat

    def renewed(*args, **kwargs):
        if len(queue.events) >= 2:
            heartbeat.set()
        return original(*args, **kwargs)

    queue.heartbeat = renewed
    with LeaseGuard(queue, job()):
        assert heartbeat.wait(2)


def test_idle_worker_drains_index_outbox():
    queue = FakeQueue()
    queue.claim = lambda: None
    backend = FakeBackend(queue)
    run_forever(SimpleNamespace(worker_poll_seconds=.01), queue, backend, threading.Event(), once=True)
    assert backend.index_calls == 1


def test_index_only_worker_never_claims_ingestion_jobs():
    queue = FakeQueue()

    def forbidden_claim():
        pytest.fail("index-only worker must not claim ingestion jobs")

    queue.claim = forbidden_claim
    backend = FakeBackend(queue)
    run_forever(SimpleNamespace(worker_poll_seconds=.01), queue, backend, threading.Event(), once=True, index_only=True)
    assert backend.index_calls == 1


@pytest.fixture
def postgres_queue():
    database_url = os.getenv("OTM_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("set OTM_TEST_DATABASE_URL for PostgreSQL queue integration tests")
    schema = "otm_test_jobs_" + uuid4().hex
    with psycopg.connect(database_url) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    isolated_url = make_conninfo(database_url, options=f"-csearch_path={schema}")
    queue = JobQueue(SimpleNamespace(database_url=isolated_url, worker_lease_seconds=60))
    queue.initialize()
    try:
        yield queue
    finally:
        with psycopg.connect(database_url) as connection:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_postgres_enqueue_is_idempotent_and_tokens_are_private(postgres_queue):
    queue = postgres_queue
    with ThreadPoolExecutor(max_workers=4) as executor:
        jobs = list(executor.map(lambda _: queue.enqueue(SOURCE), range(8)))
    assert len({item["id"] for item in jobs}) == 1
    assert "lease_token" not in jobs[0]
    claimed = queue.claim()
    assert claimed["attempts"] == 1
    assert claimed["lease_token"]
    assert "lease_token" not in queue.get(claimed["id"])
    assert queue.complete(claimed["id"], claimed["lease_token"], {"imported": 1})
    assert queue.enqueue(SOURCE)["state"] == "succeeded"
    assert queue.claim() is None


def test_postgres_skip_locked_and_parallel_claims(postgres_queue):
    queue = postgres_queue
    first = queue.enqueue(SOURCE)
    for index in range(6):
        queue.enqueue(SOURCE.replace("00000", f"{index + 1:05}"))
    with queue._connection() as connection:
        connection.execute("SELECT id FROM otm_ingest_jobs WHERE id=%s FOR UPDATE", (first["id"],))
        claimed = queue.claim()
        assert claimed["id"] != first["id"]
    with ThreadPoolExecutor(max_workers=6) as executor:
        claims = list(executor.map(lambda _: queue.claim(), range(6)))
    assert len({item["id"] for item in claims}) == 6
    assert claimed["id"] not in {item["id"] for item in claims}
    assert queue.claim() is None


def test_postgres_expired_lease_reclaimed_and_old_token_fenced(postgres_queue):
    queue = postgres_queue
    queued = queue.enqueue(SOURCE)
    first = queue.claim()
    assert queue.heartbeat(first["id"], first["lease_token"], phase="ingesting", progress={"last_record": 8})
    with queue._connection() as connection:
        connection.execute("UPDATE otm_ingest_jobs SET lease_until=now()-interval '1 second' WHERE id=%s", (queued["id"],))
    assert not queue.heartbeat(first["id"], first["lease_token"])
    second = queue.claim()
    assert second["id"] == first["id"]
    assert second["lease_token"] != first["lease_token"]
    assert second["progress"]["last_record"] == 8
    assert second["attempts"] == 2
    assert not queue.complete(first["id"], first["lease_token"], {})
    assert not queue.fail(first["id"], first["lease_token"], "stale")
    assert queue.complete(second["id"], second["lease_token"], {"imported": 10})


def test_postgres_retry_backoff_and_final_lease_expiry(postgres_queue):
    queue = postgres_queue
    queue.enqueue(SOURCE)
    first = queue.claim()
    assert queue.fail(first["id"], first["lease_token"], "transient")
    assert queue.get(first["id"])["state"] == "retry"
    assert queue.claim() is None
    with queue._connection() as connection:
        connection.execute("UPDATE otm_ingest_jobs SET available_at=now()-interval '1 second',max_attempts=2 WHERE id=%s", (first["id"],))
    second = queue.claim()
    assert second["attempts"] == 2
    with queue._connection() as connection:
        connection.execute("UPDATE otm_ingest_jobs SET lease_until=now()-interval '1 second' WHERE id=%s", (first["id"],))
    assert queue.claim() is None
    assert queue.get(first["id"])["state"] == "failed"


def test_postgres_permanent_failure_preserves_partial_report(postgres_queue):
    queue = postgres_queue
    queue.enqueue(SOURCE)
    claimed = queue.claim()
    assert queue.fail(claimed["id"], claimed["lease_token"], "invalid archive", retryable=False, report={"imported": 2, "rejected": 1})
    failed = queue.get(claimed["id"])
    assert failed["state"] == "failed"
    assert failed["report"] == {"imported": 2, "rejected": 1}


def test_postgres_operator_retry_retains_history_checkpoints_and_attempts(postgres_queue):
    queue = postgres_queue
    queued = queue.enqueue(SOURCE)
    first = queue.claim()
    checkpoint = {"raw_key": "raw/warc/pinned.warc.gz", "raw_sha256": "abc", "last_record": 12}
    assert queue.heartbeat(first["id"], first["lease_token"], progress=checkpoint)
    partial_report = {"imported": 10, "rejected": 2}
    assert queue.fail(first["id"], first["lease_token"], "UnicodeEncodeError", retryable=False, report=partial_report)
    failed = queue.get(first["id"])
    retried = queue.retry_failed(queued["id"])
    assert retried["state"] == "retry"
    assert retried["attempts"] == 1
    assert retried["max_attempts"] == 6
    assert retried["completed_at"] is None
    assert retried["lease_until"] is None
    assert retried["heartbeat_at"] is None
    assert "lease_token" not in retried
    assert retried["error"] is None
    assert retried["report"] is None
    assert all(retried["progress"][key] == value for key, value in checkpoint.items())
    prior = retried["progress"]["last_failure"]
    assert prior["error"] == "UnicodeEncodeError"
    assert prior["report"] == partial_report
    assert prior["failed_at"] == failed["completed_at"]
    assert prior["attempts"] == 1
    assert retried["progress"]["retry_history"] == [prior]
    second = queue.claim()  # Operator recovery must make it immediately claimable.
    assert second["id"] == first["id"]
    assert second["attempts"] == 2
    assert second["lease_token"] != first["lease_token"]
    assert not queue.complete(first["id"], first["lease_token"], {})
    assert queue.fail(second["id"], second["lease_token"], "second failure", retryable=False)
    again = queue.retry_failed(first["id"])
    assert again["max_attempts"] == 7
    assert again["attempts"] == 2
    assert len(again["progress"]["retry_history"]) == 2
    assert again["progress"]["retry_history"][0] == prior


def test_postgres_operator_retry_rejects_other_states_and_unknown_jobs(postgres_queue):
    queue = postgres_queue
    assert queue.retry_failed(str(uuid4())) is None
    assert queue.retry_failed("not-a-uuid") is None
    queued = queue.enqueue(SOURCE)
    with pytest.raises(ValueError, match="terminal failed"):
        queue.retry_failed(queued["id"])
    claimed = queue.claim()
    with pytest.raises(ValueError, match="terminal failed"):
        queue.retry_failed(claimed["id"])
    assert queue.fail(claimed["id"], claimed["lease_token"], "retryable")
    with pytest.raises(ValueError, match="terminal failed"):
        queue.retry_failed(claimed["id"])
    with queue._connection() as connection:
        connection.execute("UPDATE otm_ingest_jobs SET available_at=now()-interval '1 second' WHERE id=%s", (claimed["id"],))
    claimed = queue.claim()
    assert queue.complete(claimed["id"], claimed["lease_token"], {})
    with pytest.raises(ValueError, match="terminal failed"):
        queue.retry_failed(claimed["id"])


def test_postgres_concurrent_operator_retries_grant_attempts_once(postgres_queue):
    queue = postgres_queue
    queue.enqueue(SOURCE)
    claimed = queue.claim()
    assert queue.fail(claimed["id"], claimed["lease_token"], "terminal", retryable=False)

    def retry():
        try:
            return queue.retry_failed(claimed["id"])
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=4) as executor:
        responses = list(executor.map(lambda _: retry(), range(4)))
    assert sum(response is not None for response in responses) == 1
    result = queue.get(claimed["id"])
    assert result["max_attempts"] == 6
    assert len(result["progress"]["retry_history"]) == 1
