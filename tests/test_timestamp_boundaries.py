"""Regression from actual CC record 69054, not a broad exception suppressor."""

import io

import pytest
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from open_timemachine.core import Archive, timestamp
from open_timemachine.ingest import _extract, import_warc


@pytest.mark.parametrize("value", [
    "0001-01-01T00:00:00+02:00",  # Actual archived datePublished value.
    "9999-12-31T23:59:59-02:00",
])
def test_timezone_overflow_is_invalid_timestamp(value):
    with pytest.raises(ValueError, match="outside the supported UTC year range"):
        timestamp(value)


def test_valid_boundary_timestamps_preserve_utc_precision():
    assert timestamp("0001-01-01T02:00:00+02:00") == "0001-01-01T00:00:00.000000Z"
    assert timestamp("9999-12-31T21:59:59.999999-02:00") == "9999-12-31T23:59:59.999999Z"


def test_actual_publication_date_shape_does_not_discard_archived_text():
    body = b'<html><head><meta name="datePublished" content="0001-01-01T00:00:00+02:00"></head><body>Archived report</body></html>'
    title, text, published = _extract(body, "text/html")
    assert title == "" and text == "Archived report" and published is None


@pytest.mark.parametrize("capture_date,rejected", [
    ("2025-11-06T21:25:09Z", False),
    ("0001-01-01T00:00:00+02:00", True),
])
def test_invalid_publication_date_is_omitted_but_invalid_capture_date_is_rejected(tmp_path, capture_date, rejected):
    archive = Archive(tmp_path / "archive.sqlite")
    path = tmp_path / "boundary.warc.gz"
    body = b'<meta name="datePublished" content="0001-01-01T00:00:00+02:00"><p>Archived report</p>'
    with path.open("wb") as stream:
        writer = WARCWriter(stream, gzip=True)
        record = writer.create_warc_record(
            "https://example.org/report", "response", payload=io.BytesIO(body),
            http_headers=StatusAndHeaders("200 OK", [("Content-Type", "text/html")], protocol="HTTP/1.1"),
            warc_headers_dict={"WARC-Date": capture_date},
        )
        writer.write_record(record)
    report = import_warc(archive, path)
    assert report["imported"] == (0 if rejected else 1)
    assert report["rejected"] == (1 if rejected else 0)
    page = archive.fetch("https://example.org/report", "2025-11-07")
    if rejected:
        assert page is None
    else:
        assert page["text"] == "Archived report" and page["published_at"] is None
