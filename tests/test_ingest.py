import io
import json

import httpx
import pytest
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from open_timemachine.core import Archive
from open_timemachine.ingest import import_common_crawl, import_jsonl, import_warc

URL = "https://example.org/article"
INDEX = "CC-MAIN-2025-30"
CAPTURED = "2025-07-01T12:00:00Z"
HTML = b'''<html><head><title>Before the election</title>
<meta property="article:published_time" content="2025-06-30T09:00:00Z">
<script>Future winner: fake injected script</script></head>
<body><p>The poll is still open.</p></body></html>'''


class RecordingArchive:
    def __init__(self):
        self.captures = []

    def add_capture(self, **fields):
        self.captures.append(fields)
        return str(len(self.captures))


def warc_bytes(
    payload=HTML, *, date=CAPTURED, url=URL, status="200 OK", mime="text/html", compressed=True,
    truncated=False,
):
    output = io.BytesIO()
    writer = WARCWriter(output, gzip=compressed)
    headers = StatusAndHeaders(status, [("Content-Type", mime)], protocol="HTTP/1.1")
    record = writer.create_warc_record(
        url,
        "response",
        payload=io.BytesIO(payload),
        http_headers=headers,
        warc_headers_dict={"WARC-Date": date or CAPTURED},
    )
    if date is None:
        record.rec_headers.remove_header("WARC-Date")
    if truncated:
        record.rec_headers.add_header("WARC-Truncated", "length")
    writer.write_record(record)
    return output.getvalue()


def cdx_row(raw, **overrides):
    row = {
        "url": URL,
        "timestamp": "20250701120000",
        "status": "200",
        "filename": f"crawl-data/{INDEX}/segments/1750000000000.0/warc/example.warc.gz",
        "offset": "100",
        "length": str(len(raw)),
        "digest": "EXAMPLE_DIGEST",
    }
    row.update(overrides)
    return row


def cc_client(raw, *, row=None, response_status=206, response_headers=None, body=None):
    row = cdx_row(raw) if row is None else row
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.host == "index.commoncrawl.org":
            assert request.url.params["to"] == "20250702120000"
            assert request.url.params["matchType"] == "exact"
            return httpx.Response(200, text=json.dumps(row) + "\n")
        assert request.url.host == "data.commoncrawl.org"
        assert request.headers["Range"] == f"bytes=100-{100 + len(raw) - 1}"
        headers = {"Content-Range": f"bytes 100-{100 + len(raw) - 1}/{len(raw) + 1000}"}
        headers.update(response_headers or {})
        return httpx.Response(response_status, headers=headers, content=raw if body is None else body)

    return httpx.Client(transport=httpx.MockTransport(handler)), requests


def test_jsonl_reports_bad_records_and_preserves_provenance(tmp_path):
    path = tmp_path / "data.jsonl"
    good = {"url": URL, "captured_at": CAPTURED, "text": "Poll still open", "provenance": {"fixture": True}}
    path.write_text(json.dumps(good) + "\n" + '{"url":"missing-other-fields"}\nnot-json\n', encoding="utf-8")
    archive = RecordingArchive()
    result = import_jsonl(archive, path)
    assert result["imported"] == 1
    assert result["rejected"] == 2
    assert len(result["errors"]) == 2
    assert archive.captures[0]["published_at"] is None
    assert archive.captures[0]["provenance"]["fixture"] is True
    assert len(archive.captures[0]["provenance"]["input_sha256"]) == 64


def test_jsonl_export_import_preserves_capture_ids_and_snapshot(tmp_path):
    source = Archive(tmp_path / "source.sqlite")
    capture_id = source.add_capture(
        url=URL, captured_at=CAPTURED, text="An archived page", source="original",
        provenance={"operator": "original"},
    )
    original_manifest = source.freeze()
    exported = tmp_path / "export.jsonl"
    source.export(exported)
    destination = Archive(tmp_path / "destination.sqlite")
    assert import_jsonl(destination, exported)["imported"] == 1
    assert destination.fetch(URL, "2025-07-02")["id"] == capture_id
    assert destination.freeze() == original_manifest
    # Byte layout and line numbers of the transport file must not change identity.
    exported.write_text("\n" + exported.read_text(encoding="utf-8"), encoding="utf-8")
    assert import_jsonl(destination, exported)["imported"] == 1
    assert destination.freeze() == original_manifest


@pytest.mark.parametrize("field,value", [("text", "Changed text"), ("title", "Changed title"), ("id", "fake")])
def test_jsonl_rejects_tampered_export(tmp_path, field, value):
    source = Archive(tmp_path / "source.sqlite")
    source.add_capture(url=URL, captured_at=CAPTURED, text="An archived page")
    exported = tmp_path / "export.jsonl"
    source.export(exported)
    item = json.loads(exported.read_text(encoding="utf-8"))
    item[field] = value
    exported.write_text(json.dumps(item) + "\n", encoding="utf-8")
    destination = RecordingArchive()
    assert import_jsonl(destination, exported)["rejected"] == 1
    assert destination.captures == []


@pytest.mark.parametrize("date", [None, "2025-07-01T12:00:00", "2025-07-01T12:00:00+00:60", "yesterday"])
def test_warc_rejects_missing_or_ambiguous_capture_date(tmp_path, date):
    path = tmp_path / "bad.warc.gz"
    path.write_bytes(warc_bytes(date=date))
    archive = RecordingArchive()
    result = import_warc(archive, path)
    assert result["rejected"] == 1
    assert archive.captures == []


@pytest.mark.parametrize("compressed", [False, True])
def test_warc_extracts_only_archived_text_and_metadata(tmp_path, compressed):
    path = tmp_path / "archive.warc"
    path.write_bytes(warc_bytes(compressed=compressed))
    archive = RecordingArchive()
    result = import_warc(archive, path)
    assert result["imported"] == 1
    capture = archive.captures[0]
    assert capture["text"] == "The poll is still open."
    assert capture["title"] == "Before the election"
    assert capture["captured_at"] == CAPTURED
    assert capture["published_at"] == "2025-06-30T09:00:00Z"
    assert len(capture["provenance"]["payload_sha256"]) == 64


def test_warc_does_not_fabricate_publication_date(tmp_path):
    path = tmp_path / "archive.warc.gz"
    path.write_bytes(warc_bytes(payload=b"Archived plain text", mime="text/plain"))
    archive = RecordingArchive()
    assert import_warc(archive, path)["imported"] == 1
    assert archive.captures[0]["published_at"] is None


@pytest.mark.parametrize("mime,body,expected_title", [
    ("text/plain", b"one\x00two", ""),
    ("text/html", b"<html><head><title>Title\x00suffix</title></head><body>one\x00two</body></html>", "Title\ufffdsuffix"),
])
def test_warc_replaces_nul_in_extraction_and_retains_raw_digest(tmp_path, mime, body, expected_title):
    import hashlib

    path = tmp_path / "nul.warc.gz"
    path.write_bytes(warc_bytes(payload=body, mime=mime))
    archive = RecordingArchive()
    assert import_warc(archive, path)["imported"] == 1
    capture = archive.captures[0]
    assert capture["text"] == "one\ufffdtwo"
    assert capture["title"] == expected_title
    assert capture["provenance"]["extractor"] == "open_timemachine-html-v3-explicit-web-encoding"
    assert capture["provenance"]["payload_sha256"] == hashlib.sha256(body).hexdigest()


@pytest.mark.parametrize("kwargs", [{"status": "404 Not Found"}, {"mime": "image/png"}])
def test_warc_skips_non_success_or_non_text(tmp_path, kwargs):
    path = tmp_path / "archive.warc.gz"
    path.write_bytes(warc_bytes(**kwargs))
    archive = RecordingArchive()
    assert import_warc(archive, path)["skipped"] == 1
    assert archive.captures == []


def test_warc_rejects_truncated_response(tmp_path):
    path = tmp_path / "archive.warc.gz"
    path.write_bytes(warc_bytes(truncated=True))
    archive = RecordingArchive()
    assert import_warc(archive, path)["rejected"] == 1
    assert archive.captures == []


def test_common_crawl_downloads_exact_record_and_retains_audit_coordinates():
    raw = warc_bytes()
    client, requests = cc_client(raw)
    archive = RecordingArchive()
    with client:
        result = import_common_crawl(archive, URL, INDEX, "2025-07-02T12:00:00Z", client=client)
    assert result["imported"] == 1
    assert len(requests) == 2
    capture = archive.captures[0]
    assert capture["source"] == "common_crawl"
    assert capture["provenance"]["offset"] == 100
    assert capture["provenance"]["length"] == len(raw)
    assert len(capture["provenance"]["raw_sha256"]) == 64


@pytest.mark.parametrize(
    "response_options,match",
    [
        ({"response_status": 200}, "206 required"),
        ({"response_headers": {"Content-Range": "bytes 0-10/1000"}}, "Content-Range"),
        ({"body": b"short"}, "length"),
        ({"response_status": 302, "response_headers": {"Location": "https://example.org/live"}}, "302"),
    ],
)
def test_common_crawl_rejects_bad_range_response(response_options, match):
    raw = warc_bytes()
    client, requests = cc_client(raw, **response_options)
    archive = RecordingArchive()
    with client, pytest.raises((ValueError, httpx.HTTPStatusError), match=match):
        import_common_crawl(archive, URL, INDEX, "2025-07-02T12:00:00Z", client=client)
    assert archive.captures == []
    assert len(requests) == 2


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"timestamp": "20250703120000"}, "after the cutoff"),
        ({"url": "https://example.org/other"}, "different URL"),
        ({"filename": "https://evil.example/private"}, "object path"),
        ({"filename": f"crawl-data/{INDEX}/../secret.warc.gz"}, "object path"),
        ({"length": "1000000000"}, "oversized"),
    ],
)
def test_common_crawl_rejects_bad_index_before_archive_download(overrides, match):
    raw = warc_bytes()
    client, requests = cc_client(raw, row=cdx_row(raw, **overrides))
    archive = RecordingArchive()
    with client, pytest.raises(ValueError, match=match):
        import_common_crawl(archive, URL, INDEX, "2025-07-02T12:00:00Z", client=client)
    assert len(requests) == 1
    assert archive.captures == []


@pytest.mark.parametrize(
    "kwargs,match",
    [
        ({"date": "2025-07-02T12:00:00Z"}, "capture time does not match"),
        ({"url": "https://example.org/other"}, "target URL"),
    ],
)
def test_common_crawl_checks_warc_against_index(kwargs, match):
    raw = warc_bytes(**kwargs)
    client, _ = cc_client(raw)
    archive = RecordingArchive()
    with client, pytest.raises(ValueError, match=match):
        import_common_crawl(archive, URL, INDEX, "2025-07-02T12:00:00Z", client=client)
    assert archive.captures == []


def test_common_crawl_rejects_subsecond_future_capture():
    raw = warc_bytes(date="2025-07-02T12:00:00.500Z")
    client, _ = cc_client(raw, row=cdx_row(raw, timestamp="20250702120000"))
    archive = RecordingArchive()
    with client, pytest.raises(ValueError, match="after the requested cutoff"):
        import_common_crawl(archive, URL, INDEX, "2025-07-02T12:00:00Z", client=client)
    assert archive.captures == []


def test_common_crawl_missing_capture_is_empty_without_live_fallback():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(404)

    archive = RecordingArchive()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = import_common_crawl(archive, URL, INDEX, "2025-07-02T12:00:00Z", client=client)
    assert result["imported"] == 0
    assert len(requests) == 1
    assert requests[0].url.host == "index.commoncrawl.org"


@pytest.mark.parametrize("url", ["file:///etc/passwd", "https://example.org/*", "https://x@y.org/a"])
def test_common_crawl_rejects_invalid_input_without_network(url):
    with pytest.raises(ValueError):
        import_common_crawl(RecordingArchive(), url, INDEX, "2025-07-02T12:00:00Z")
