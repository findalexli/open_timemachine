"""Durable Common Crawl WARC ingestion worker; run as a separate service."""

from __future__ import annotations

import argparse
import hashlib
import logging
import re
import signal
import tempfile
import threading
import time
from pathlib import Path

import httpx

from .ingest import import_warc
from .jobs import JobQueue, common_crawl_path

LOG = logging.getLogger(__name__)
CHUNK_BYTES = 1024 * 1024
TRANSFER_DEADLINE_SECONDS = 30 * 60


class LeaseLost(RuntimeError):
    pass


class InvalidArchive(ValueError):
    pass


class LeaseGuard:
    """Renew leases independently of downloads, parsing and blocking index calls."""

    def __init__(self, queue: JobQueue, job: dict):
        self.queue, self.job = queue, job
        self.interval = max(0.5, min(30, queue.lease_seconds / 3))
        self._stop = threading.Event()
        self._lost = threading.Event()
        self._lock = threading.Lock()
        self._pulse_lock = threading.Lock()
        self._phase = "starting"
        self._progress = {}
        self._thread = threading.Thread(target=self._run, name="ingest-lease", daemon=True)

    def __enter__(self):
        self.pulse()
        self._thread.start()
        return self

    def __exit__(self, *args):
        self._stop.set()
        self._thread.join(timeout=30)

    def _run(self):
        while not self._stop.wait(self.interval):
            try:
                self.pulse()
            except LeaseLost:
                return

    def pulse(self):
        self.check()
        with self._pulse_lock:
            with self._lock:
                phase, progress = self._phase, dict(self._progress)
            try:
                ok = self.queue.heartbeat(
                    self.job["id"], self.job["lease_token"], phase=phase, progress=progress
                )
            except Exception:
                # A renewal error makes ownership uncertain. Stop issuing work;
                # another process will reclaim the persisted job after expiry.
                self._lost.set()
                raise LeaseLost("lease renewal failed") from None
            if not ok:
                self._lost.set()
                raise LeaseLost("job lease expired or was reassigned")

    def update(self, *, phase: str | None = None, persist: bool = False, **progress):
        self.check()
        with self._lock:
            if phase is not None:
                self._phase = phase
            self._progress.update(progress)
        if persist:
            self.pulse()

    def check(self):
        if self._lost.is_set():
            raise LeaseLost("job ownership lost; waiting for reclaim")


def download_warc(
    client: httpx.Client, source: str, destination: Path, max_bytes: int, guard: LeaseGuard
) -> tuple[str, int]:
    source = common_crawl_path(source)
    started, size, sha = time.monotonic(), 0, hashlib.sha256()
    guard.update(phase="downloading", downloaded_bytes=0, persist=True)
    with client.stream(
        "GET",
        "https://data.commoncrawl.org/" + source,
        headers={"Accept-Encoding": "identity", "User-Agent": "OpenTimeMachine/0.1"},
        follow_redirects=False,
    ) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise InvalidArchive("archive download requires HTTP 200 without redirects")
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise InvalidArchive("unexpected HTTP encoding of WARC bytes")
        length = response.headers.get("Content-Length")
        if length is not None:
            try:
                expected = int(length)
            except ValueError:
                raise InvalidArchive("invalid archive Content-Length") from None
            if expected < 1 or expected > max_bytes:
                raise InvalidArchive("archive Content-Length exceeds configured download limit")
        else:
            expected = None
        with destination.open("wb") as stream:
            for chunk in response.iter_raw(chunk_size=CHUNK_BYTES):
                guard.check()
                if time.monotonic() - started > TRANSFER_DEADLINE_SECONDS:
                    raise TimeoutError("archive transfer exceeded 30-minute deadline")
                size += len(chunk)
                if size > max_bytes:
                    raise InvalidArchive("archive exceeds configured download limit")
                stream.write(chunk)
                sha.update(chunk)
                guard.update(downloaded_bytes=size)
    if not size or (expected is not None and expected != size):
        raise InvalidArchive("archive transfer length mismatch or empty object")
    return sha.hexdigest(), size


def restore_warc(
    backend, key: str, expected_sha: str, destination: Path, max_bytes: int, guard: LeaseGuard
) -> int:
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha) or key != f"raw/warc/{expected_sha}.warc.gz":
        raise InvalidArchive("invalid raw archive checkpoint")
    guard.update(phase="restoring", persist=True)
    response = backend.s3.get_object(Bucket=backend.bucket, Key=key)
    body = response["Body"]
    size, sha, started = 0, hashlib.sha256(), time.monotonic()
    try:
        if response.get("ContentLength", 0) > max_bytes:
            raise InvalidArchive("stored archive exceeds configured download limit")
        with destination.open("wb") as stream:
            while True:
                guard.check()
                if time.monotonic() - started > TRANSFER_DEADLINE_SECONDS:
                    raise TimeoutError("archive restore exceeded 30-minute deadline")
                chunk = body.read(CHUNK_BYTES)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise InvalidArchive("stored archive exceeds configured download limit")
                sha.update(chunk)
                stream.write(chunk)
                guard.update(restored_bytes=size)
    finally:
        body.close()
    if sha.hexdigest() != expected_sha or not size:
        raise InvalidArchive("stored WARC checksum mismatch")
    return size


class IngestionAdapter:
    def __init__(self, backend, guard: LeaseGuard, source: str, raw_key: str, raw_sha: str):
        self.backend, self.guard = backend, guard
        self.source, self.raw_key, self.raw_sha = source, raw_key, raw_sha
        self.imported = 0

    def add_capture(self, **fields):
        self.guard.check()
        provenance = fields.get("provenance", {})
        # No job ID, attempt number, local temp path or wall-clock value can
        # enter capture identity: retries must reproduce identical payloads.
        fields["source"] = "commoncrawl_warc"
        fields["provenance"] = {
            **provenance,
            "commoncrawl_path": self.source,
            "raw_warc_sha256": self.raw_sha,
            "raw_warc_key": self.raw_key,
        }
        capture_id = self.backend.add_capture(**fields)
        self.imported += 1
        self.guard.update(last_record=provenance.get("record"), imported_this_attempt=self.imported)
        return capture_id


def _retryable(error: Exception) -> bool:
    if isinstance(error, (InvalidArchive, ValueError, TypeError, KeyError)):
        return False
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in {408, 425, 429} or error.response.status_code >= 500
    return True


def process_job(queue: JobQueue, backend, settings, job: dict, *, client: httpx.Client | None = None) -> None:
    """Replay an ingestion attempt. Committed captures survive interrupted jobs."""
    own_client = client is None
    client = client or httpx.Client(timeout=httpx.Timeout(60, connect=10), follow_redirects=False)
    report = None
    try:
        with LeaseGuard(queue, job) as guard, tempfile.TemporaryDirectory(prefix="otm-warc-") as directory:
            try:
                source = common_crawl_path(job["warc_path"])
                path = Path(directory) / "archive.warc.gz"
                progress = job.get("progress") or {}
                raw_sha, raw_key = progress.get("raw_sha256"), progress.get("raw_key")
                if raw_sha and raw_key:
                    size = restore_warc(backend, raw_key, raw_sha, path, settings.max_warc_bytes, guard)
                else:
                    raw_sha, size = download_warc(client, source, path, settings.max_warc_bytes, guard)
                    raw_key = f"raw/warc/{raw_sha}.warc.gz"
                    guard.update(phase="archiving", persist=True)

                    def upload_progress(transferred):
                        guard.check()

                    backend.s3.upload_file(
                        str(path),
                        backend.bucket,
                        raw_key,
                        ExtraArgs={"ContentType": "application/gzip", "Metadata": {"sha256": raw_sha}},
                        Callback=upload_progress,
                    )
                    metadata = backend.s3.head_object(Bucket=backend.bucket, Key=raw_key)
                    if (
                        metadata["ContentLength"] != size
                        or metadata.get("Metadata", {}).get("sha256") != raw_sha
                    ):
                        raise InvalidArchive("raw WARC upload verification failed")
                    # This durable checkpoint precedes every capture mutation.
                    guard.update(raw_sha256=raw_sha, raw_key=raw_key, raw_bytes=size, persist=True)
                guard.update(phase="ingesting", imported_this_attempt=0, persist=True)
                adapter = IngestionAdapter(backend, guard, source, raw_key, raw_sha)

                def persist_checkpoint(checkpoint):
                    nonlocal report
                    # One fenced database update commits the ordinal together
                    # with all cumulative counters. Legacy last_record lacks
                    # these invariants and is never used to skip any records.
                    stats = checkpoint["stats"]
                    report = {
                        **stats, "completed_record": checkpoint["completed_record"],
                        "raw_warc_sha256": raw_sha, "raw_warc_key": raw_key, "raw_bytes": size,
                        "archive_complete": checkpoint["complete"],
                    }
                    guard.update(
                        warc_checkpoint=checkpoint, completed_record=checkpoint["completed_record"],
                        imported=stats["imported"], skipped=stats["skipped"], rejected=stats["rejected"],
                        persist=True,
                    )

                imported = import_warc(
                    adapter, path, resume_checkpoint=progress.get("warc_checkpoint"),
                    on_checkpoint=persist_checkpoint, checkpoint_every=100,
                )
                report.update(imported)
                report.update(raw_warc_sha256=raw_sha, raw_warc_key=raw_key, raw_bytes=size)
                if not sum(report[key] for key in ("imported", "skipped", "rejected")):
                    raise InvalidArchive("archive contained no WARC records")
                guard.update(
                    phase="indexing",
                    imported=report["imported"],
                    skipped=report["skipped"],
                    rejected=report["rejected"],
                    persist=True,
                )
                indexed = 0
                # The index has an independent durable outbox. Bound this drain
                # so an active concurrent ingestion stream cannot pin a job.
                for _ in range(100):
                    guard.check()
                    count = backend.sync_index(limit=100)
                    indexed += count
                    guard.update(indexed_urls_this_attempt=indexed)
                    if count < 100:
                        break
                report["indexed_urls_this_attempt"] = indexed
                report["index_delivery"] = "durable outbox; idle worker continues draining"
                guard.pulse()
                if report["rejected"]:
                    if not queue.fail(
                        job["id"],
                        job["lease_token"],
                        "WARC completed with rejected records; see report",
                        retryable=False,
                        report=report,
                    ):
                        raise LeaseLost("job failure update was fenced")
                elif not queue.complete(job["id"], job["lease_token"], report):
                    raise LeaseLost("job completion was fenced")
            except LeaseLost:
                raise
            except Exception as exc:
                guard.check()
                guard.pulse()
                # Third-party exception messages can include connection strings
                # or authentication material. Only our own bounded validation
                # messages are safe to persist verbatim.
                error = f"InvalidArchive: {exc}" if isinstance(exc, InvalidArchive) else type(exc).__name__
                if not queue.fail(
                    job["id"], job["lease_token"], error, retryable=_retryable(exc), report=report
                ):
                    raise LeaseLost("job failure update was fenced")
                LOG.warning("ingestion job %s failed (%s)", job["id"], type(exc).__name__)
    except LeaseLost:
        LOG.warning("ingestion job %s lost its lease; leaving it for reclaim", job["id"])
    finally:
        if own_client:
            client.close()


def run_forever(
    settings, queue: JobQueue, backend, stop: threading.Event, *, once: bool = False, index_only: bool = False
):
    while not stop.is_set():
        # Index recovery continues even when there are no ingestion jobs.
        indexed = 0
        try:
            indexed = backend.sync_index(limit=100)
        except Exception as exc:
            LOG.warning("index outbox sync failed (%s); will retry", type(exc).__name__)
        job = None
        if not index_only:
            try:
                job = queue.claim()
            except Exception as exc:
                LOG.warning("queue claim failed (%s); will retry", type(exc).__name__)
        if job is not None:
            try:
                process_job(queue, backend, settings, job)
            except Exception as exc:
                LOG.warning("job processing interrupted (%s); lease will be reclaimed", type(exc).__name__)
                stop.wait(settings.worker_poll_seconds)
        if once:
            return
        if job is None and indexed < 100:
            stop.wait(settings.worker_poll_seconds)


def main():
    from .backend import Backend
    from .config import Settings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="sync index and process at most one job")
    parser.add_argument(
        "--index-only", action="store_true", help="drain index outbox without claiming ingestion jobs"
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    settings = Settings.from_env()
    queue, backend, stop = JobQueue(settings), Backend(settings), threading.Event()

    def shutdown(signum, frame):
        LOG.info("shutdown requested; finishing current ingestion attempt")
        stop.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        if not all(value == "ok" for value in backend.health().values()):
            raise RuntimeError("backend is not ready; run manage init before starting workers")
        queue.get("00000000-0000-0000-0000-000000000000")
        run_forever(settings, queue, backend, stop, once=args.once, index_only=args.index_only)
    finally:
        backend.close()


if __name__ == "__main__":
    main()
