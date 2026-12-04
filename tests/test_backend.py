"""Backend contracts plus opt-in integration against real configured services."""

import hashlib
import io
import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import MagicMock, Mock

import pytest
from psycopg.errors import DeadlockDetected, LockNotAvailable, SerializationFailure
from tenacity import wait_none

from open_timemachine.backend import Backend, _domains, literal_query, timestamp_us
from open_timemachine.core import digest, stable_json, timestamp

URL = "https://news.example.org/report"


def payload(text="Original archived text", captured_at="2025-01-01T00:00:00Z"):
    result = {
        "url": URL,
        "captured_at": timestamp(captured_at),
        "text": text,
        "title": "Historical title",
        "published_at": None,
        "source": "test",
        "provenance": {},
        "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
    }
    result["id"] = digest(result)
    return result


def row_for(page):
    return {
        "id": page["id"],
        "url": page["url"],
        "metadata": {key: value for key, value in page.items() if key != "text"},
        "object_key": f"captures/{page['id'][:2]}/{page['id']}.json",
        "captured_us": timestamp_us(page["captured_at"]),
        "valid_to_us": 9223372036854775807,
    }


def bare_backend(connection=None):
    backend = Backend.__new__(Backend)
    backend.s3 = Mock()
    backend.bucket = "test-bucket"
    backend._solr = Mock()
    connection = connection or MagicMock()

    @contextmanager
    def connect():
        yield connection

    backend._connection = connect
    return backend, connection


def test_microsecond_timestamps_are_exact_and_handle_pre_epoch():
    assert timestamp_us("1970-01-01T00:00:00.000001Z") == 1
    assert timestamp_us("1969-12-31T23:59:59.999999Z") == -1
    assert timestamp_us("2025-01-01T01:00:00+01:00") == timestamp_us("2025-01-01")
    assert timestamp_us("9999-01-01T00:00:00.000002Z") - timestamp_us("9999-01-01T00:00:00.000001Z") == 1
    with pytest.raises(ValueError):
        timestamp_us("2025-01-01T00:00:00+00:60")


def test_solr_query_cannot_execute_user_fields_or_local_params():
    result = literal_query('{!lucene v="*:*"} otm_body:secret OR title:future -foo')
    assert result == '"lucene" OR "v" OR "otm_body" OR "secret" OR "OR" OR "title" OR "future" OR "foo"'
    assert "{" not in result and ":" not in result and "*" not in result
    assert literal_query("!!!") == ""
    assert literal_query("election election") == '"election"'


@pytest.mark.parametrize(
    "domains",
    [["x) OR *:*"], ["https://example.com"], ["*.example.com"], ["a..com"], ["-bad.com"], "example.com"],
)
def test_domain_filters_reject_parser_injection_and_invalid_hosts(domains):
    with pytest.raises(ValueError):
        _domains(domains)


def test_domain_normalization():
    assert _domains(["ExAmPlE.org.", "example.org", "bücher.de"]) == ["example.org", "xn--bcher-kva.de"]


def test_s3_payload_is_verified_against_both_hashes_and_postgres_metadata():
    page = payload()
    backend, _ = bare_backend()
    backend.s3.get_object.return_value = {"Body": io.BytesIO(stable_json(page).encode())}
    assert backend._object(row_for(page)) == page
    changed = {**page, "text": "Later replacement"}
    backend.s3.get_object.return_value = {"Body": io.BytesIO(stable_json(changed).encode())}
    with pytest.raises(ValueError, match="identity hash mismatch"):
        backend._object(row_for(page))
    row = row_for(page)
    row["metadata"] = {**row["metadata"], "title": "Corrupted authoritative title"}
    backend.s3.get_object.return_value = {"Body": io.BytesIO(stable_json(page).encode())}
    with pytest.raises(ValueError, match="authoritative metadata"):
        backend._object(row)


@pytest.mark.parametrize(
    "bad_fields",
    [
        {"title": "Title\x00suffix"},
        {"text": "Body\x00suffix"},
        {"url": "https://example.org/\x00bad"},
        {"source": "warc\ud800"},
        {"provenance": {"nested": [{"header": "bad\x00value"}]}},
        {"provenance": {"bad\udfffkey": "value"}},
        {"provenance": {"nested": [{"header": "bad\ud800value"}]}},
    ],
)
def test_invalid_unicode_is_rejected_before_s3_or_postgres(bad_fields):
    backend, connection = bare_backend()
    arguments = {"url": URL, "captured_at": "2025-01-01", "text": "valid body", **bad_fields}
    with pytest.raises(ValueError, match="NUL or surrogate"):
        backend.add_capture(**arguments)
    backend.s3.put_object.assert_not_called()
    connection.execute.assert_not_called()


@pytest.mark.parametrize(
    "url,match",
    [
        ("https://example.org/" + "a" * 2000, "2000-byte storage limit"),
        ("https://example.org/" + "é" * 1000, "2000-byte storage limit"),
        ("https://" + "a" * 64 + ".example.org/", "label"),
        ("https://./", "empty hostname"),
    ],
)
def test_invalid_or_oversized_hostnames_do_not_poison_outbox(url, match):
    backend, connection = bare_backend()
    with pytest.raises(ValueError, match=match):
        backend.add_capture(url, "2025-01-01", "valid body")
    backend.s3.put_object.assert_not_called()
    connection.execute.assert_not_called()


def test_duplicate_bytes_with_new_archive_provenance_retain_first_identity():
    original = payload()
    backend, connection = bare_backend()
    connection.execute.return_value.fetchone.return_value = row_for(original)
    result = backend.add_capture(
        URL,
        original["captured_at"],
        original["text"],
        title=original["title"],
        source="another-warc",
        provenance={"warc_file": "duplicate-object"},
    )
    assert result == original["id"]
    backend.s3.put_object.assert_not_called()
    with pytest.raises(ValueError, match="conflicting capture"):
        backend.add_capture(URL, original["captured_at"], "Changed bytes", title=original["title"])


def test_insertion_updates_predecessor_interval_and_transactional_outbox():
    backend, connection = bare_backend()
    successor = timestamp_us("2025-01-03")

    def execute(sql, params=None):
        cursor = MagicMock()
        if sql.startswith("SELECT id,metadata"):
            cursor.fetchone.return_value = None
        elif sql.startswith("SELECT captured_us"):
            cursor.fetchone.return_value = {"captured_us": successor}
        return cursor

    connection.execute.side_effect = execute
    capture_id = backend.add_capture(URL, "2025-01-02", "middle version")
    requests = [
        (call.args[0], call.args[1] if len(call.args) > 1 else None)
        for call in connection.execute.call_args_list
    ]
    insert = next(params for sql, params in requests if sql.startswith("INSERT INTO otm_captures"))
    assert insert[0] == capture_id and insert[3] == successor
    assert "text" not in insert[4].obj
    predecessor = next(params for sql, params in requests if sql.startswith("UPDATE otm_captures"))
    assert predecessor == (timestamp_us("2025-01-02"), URL, timestamp_us("2025-01-02"))
    assert requests[-1][0].startswith("INSERT INTO otm_index_outbox")
    assert backend.s3.put_object.call_args.kwargs["IfNoneMatch"] == "*"


@pytest.mark.parametrize("error_type", [DeadlockDetected, SerializationFailure, LockNotAvailable])
def test_capture_retries_only_transient_database_errors(monkeypatch, error_type):
    backend, connection = bare_backend()
    monkeypatch.setattr(Backend.add_capture.retry, "wait", wait_none())
    remaining_errors = 2

    def execute(sql, params=None):
        nonlocal remaining_errors
        if "pg_advisory_xact_lock" in sql and remaining_errors:
            remaining_errors -= 1
            raise error_type("temporary database contention")
        cursor = MagicMock()
        cursor.fetchone.return_value = None
        return cursor

    connection.execute.side_effect = execute
    assert len(backend.add_capture(URL, "2025-01-01", "valid body")) == 64
    assert remaining_errors == 0
    assert backend.s3.put_object.call_count == 1
    connection.execute.side_effect = error_type("persistent contention")
    with pytest.raises(error_type):
        backend.add_capture(URL, "2025-01-02", "valid body")


def search_backend(candidates, authoritative, pending=0, num_found=None, partial=False):
    backend, connection = bare_backend()
    backend._solr.return_value = {
        "response": {"docs": candidates, "numFound": len(candidates) if num_found is None else num_found},
        "responseHeader": {"partialResults": partial},
    }

    def execute(sql, params=None):
        cursor = MagicMock()
        if "SELECT DISTINCT ON" in sql:
            cursor.fetchall.return_value = authoritative
        elif "SELECT count(*)" in sql:
            cursor.fetchone.return_value = {"count": pending}
        return cursor

    connection.execute.side_effect = execute
    backend._object = Mock(side_effect=lambda row: {**row["metadata"], "text": "Original archived text"})
    return backend


def test_search_drops_stale_versions_and_uses_authoritative_metadata():
    current = payload(captured_at="2025-01-02")
    row = row_for(current)
    backend = search_backend(
        [{"id": "stale-id", "otm_url": URL, "score": 100}, {"id": current["id"], "otm_url": URL, "score": 1}],
        [row],
        pending=1,
    )
    result = backend.search("archived", "2025-01-02T00:00:00.000001Z", k=5, allowed_domains=["example.org"])
    assert [hit["id"] for hit in result["hits"]] == [current["id"]]
    assert result["hits"][0]["title"] == current["title"]
    assert "text" not in result["hits"][0]
    assert result["stale_candidates_rejected"] == 1 and result["index_lag"]
    assert not result["truncated"]
    request = backend._solr.call_args.kwargs["json"]["params"]
    cutoff = timestamp_us("2025-01-02T00:00:00.000001Z")
    assert request["fq"][:2] == [f"otm_valid_from_us:[* TO {cutoff}]", f"otm_valid_to_us:[{cutoff + 1} TO *]"]
    assert request["fq"][2] == 'otm_domains:("example.org")'
    assert request["uf"] == "-*"


def test_search_reports_exhausted_candidate_budget_without_returning_stale_content():
    backend = search_backend([{"id": "stale", "otm_url": URL}] * 50, [], num_found=100)
    result = backend.search("archived", "2025-01-02", k=10)
    assert result["hits"] == []
    assert result["truncated"] and result["index_lag"]
    assert result["stale_candidates_rejected"] == 50
    backend._object.assert_not_called()


def test_solr_partial_results_are_reported_even_when_num_found_is_small():
    backend = search_backend([], [], partial=True)
    assert backend.search("anything", "2025-01-02")["truncated"]


def test_fetch_has_no_live_or_solr_fallback():
    backend, connection = bare_backend()
    connection.execute.return_value.fetchone.return_value = None
    assert backend.fetch(URL, "2025-01-02") is None
    backend.s3.get_object.assert_not_called()
    backend._solr.assert_not_called()


def sync_backend(fail_commit=False):
    backend, connection = bare_backend()
    page = payload()

    def execute(sql, params=None):
        cursor = MagicMock()
        if sql.startswith("SELECT url FROM otm_index_outbox"):
            cursor.fetchall.return_value = [{"url": URL}]
        elif "pg_try_advisory_xact_lock" in sql:
            cursor.fetchone.return_value = {"acquired": True}
        elif sql.startswith("SELECT generation"):
            cursor.fetchone.return_value = {"generation": 2, "indexed_generation": 1}
        return cursor

    connection.execute.side_effect = execute
    named_cursor = connection.cursor.return_value.__enter__.return_value
    named_cursor.__iter__.return_value = iter([row_for(page)])
    backend._object = Mock(return_value=page)
    if fail_commit:
        backend._solr.side_effect = [{}, RuntimeError("commit failed")]
    return backend, connection


def test_outbox_is_acknowledged_only_after_durable_solr_commit():
    backend, connection = sync_backend()
    assert backend.sync_index() == 1
    assert backend._solr.call_args.kwargs["json"] == {"commit": {"waitSearcher": True}}
    assert connection.execute.call_args.args[0].startswith("UPDATE otm_index_outbox")
    assert connection.execute.call_args.args[1] == (2, URL, 2)
    backend, connection = sync_backend(fail_commit=True)
    with pytest.raises(RuntimeError, match="commit failed"):
        backend.sync_index()
    assert not any(
        call.args[0].startswith("UPDATE otm_index_outbox") for call in connection.execute.call_args_list
    )


def test_index_batch_commits_once_for_several_urls():
    backend, connection = sync_backend()
    original_execute = connection.execute.side_effect

    def execute(sql, params=None):
        if sql.startswith("SELECT url FROM otm_index_outbox"):
            cursor = MagicMock()
            cursor.fetchall.return_value = [{"url": URL}, {"url": URL + "-second"}]
            return cursor
        return original_execute(sql, params)

    def new_cursor(**kwargs):
        cursor = MagicMock()
        cursor.__enter__.return_value.__iter__.return_value = iter([row_for(payload())])
        return cursor

    connection.execute.side_effect = execute
    connection.cursor.side_effect = new_cursor
    assert backend.sync_index() == 2
    commits = [call for call in backend._solr.call_args_list if isinstance(call.kwargs["json"], dict)]
    assert len(commits) == 1
    assert len(backend._solr.call_args_list[0].kwargs["json"]) == 2
    acknowledgements = [
        call
        for call in connection.execute.call_args_list
        if call.args[0].startswith("UPDATE otm_index_outbox")
    ]
    assert len(acknowledgements) == 2


def test_health_does_not_expose_connection_secrets():
    backend, _ = bare_backend()
    backend._check_postgres = Mock(side_effect=RuntimeError("postgresql://private-secret"))
    backend._check_solr = Mock()
    result = backend.health()
    assert result == {"postgres": "RuntimeError", "s3": "ok", "solr": "ok"}
    assert "private-secret" not in json.dumps(result)


@pytest.mark.skipif(
    os.getenv("OTM_INTEGRATION") != "1", reason="set OTM_INTEGRATION=1 with real service configuration"
)
def test_real_postgres_s3_solr_backfill_replay_and_microsecond_cutoff():
    """Append unique test captures; never truncate shared integration state."""
    from open_timemachine.config import Settings

    backend = Backend(Settings.from_env())
    token = "temporaltest" + uuid.uuid4().hex
    url = f"https://{token}.example.invalid/report"

    def wait_for_publication():
        # sync_index skips a URL already locked by the background indexer.
        # Wait for that URL's committed acknowledgement before asserting search.
        deadline = time.monotonic() + 10
        while True:
            backend.sync_index(limit=1000)
            with backend._connection() as connection:
                row = connection.execute(
                    "SELECT generation,indexed_generation FROM otm_index_outbox WHERE url=%s", (url,)
                ).fetchone()
            if row["generation"] == row["indexed_generation"]:
                return
            assert time.monotonic() < deadline, "test URL was not published within 10 seconds"
            time.sleep(0.05)

    try:
        backend.initialize()
        assert all(value == "ok" for value in backend.health().values())
        with pytest.raises(ValueError, match="NUL or surrogate"):
            backend.add_capture(url, "2024-12-31", "valid body", provenance={"header": "bad\x00value"})
        assert backend.fetch(url, "2024-12-31") is None
        old = backend.add_capture(url, "2025-01-01T00:00:00.000001Z", f"{token} old")
        backend.add_capture(url, "2025-01-03", "Latest page removed the query word")
        wait_for_publication()
        hits = backend.search(token, "2025-01-02")["hits"]
        assert [hit["id"] for hit in hits] == [old]
        middle = backend.add_capture(url, "2025-01-02T00:00:00.000001Z", f"{token} middle")
        assert backend.fetch(url, "2025-01-02T00:00:00.000001Z")["id"] == middle
        assert backend.fetch(url, "2025-01-02T00:00:00Z")["id"] == old
        stale = backend.search(token, "2025-01-02T00:00:00.000002Z")
        # A concurrent indexer may already have published the backfill.
        assert all(hit["id"] == middle for hit in stale["hits"])
        if not stale["hits"]:
            assert stale["index_lag"]
        wait_for_publication()
        assert [hit["id"] for hit in backend.search(token, "2025-01-02T00:00:00.000002Z")["hits"]] == [middle]
        assert backend.search(token, "2025-01-03")["hits"] == []
        # Other integration workers may still be ingesting unrelated URLs.
        with backend._connection() as connection:
            queue_row = connection.execute(
                "SELECT generation,indexed_generation FROM otm_index_outbox WHERE url=%s", (url,)
            ).fetchone()
        assert queue_row["generation"] == queue_row["indexed_generation"]
        duplicate = backend.add_capture(
            url,
            "2025-01-02T00:00:00.000001Z",
            f"{token} middle",
            provenance={"second_archive": True},
        )
        assert duplicate == middle
        assert backend.fetch_capture(old, url, "2025-01-03")["id"] == old
        assert backend.fetch_capture(middle, url, "2025-01-01") is None
        assert backend.fetch_capture(middle, "https://wrong.example/", "2025-01-03") is None
        with pytest.raises(ValueError, match="conflicting capture"):
            backend.add_capture(url, "2025-01-02T00:00:00.000001Z", "different bytes")
    finally:
        backend.close()


@pytest.mark.skipif(
    os.getenv("OTM_INTEGRATION") != "1", reason="set OTM_INTEGRATION=1 with real service configuration"
)
def test_real_concurrent_backfills_have_contiguous_intervals():
    from open_timemachine.config import Settings

    backend = Backend(Settings.from_env())
    url = f"https://concurrent-{uuid.uuid4().hex}.example.invalid/report"
    dates = [f"2025-02-01T00:00:00.{number:06d}Z" for number in (5, 1, 7, 3, 6, 2, 4)]
    try:
        backend.initialize()
        with ThreadPoolExecutor(max_workers=4) as executor:
            ids = list(executor.map(lambda date: backend.add_capture(url, date, "Version at " + date), dates))
        assert len(set(ids)) == len(dates)
        with backend._connection() as connection:
            rows = connection.execute(
                "SELECT captured_us,valid_to_us FROM otm_captures WHERE url=%s ORDER BY captured_us", (url,)
            ).fetchall()
        assert [row["captured_us"] for row in rows] == sorted(timestamp_us(date) for date in dates)
        assert [row["valid_to_us"] for row in rows[:-1]] == [row["captured_us"] for row in rows[1:]]
        assert rows[-1]["valid_to_us"] == 9223372036854775807
    finally:
        backend.close()
