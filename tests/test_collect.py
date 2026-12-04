from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from open_timemachine.collect import collect


def test_firecrawl_collects_now_and_preserves_provider_bytes():
    backend, client = Mock(), Mock()
    backend.bucket = "test"
    backend.add_capture.return_value = "capture"
    client.scrape.return_value.model_dump.return_value = {
        "markdown": "current page",
        "rawHtml": "<p>current page</p>",
        "metadata": {"title": "Page", "statusCode": 200, "publishedTime": "1990-01-01"},
    }
    before = datetime.now(timezone.utc)
    result = collect(backend, "https://example.org/", endpoint="http://localhost:3002", client=client)
    assert datetime.fromisoformat(result["captured_at"].replace("Z", "+00:00")) >= before
    client.scrape.assert_called_once_with(
        "https://example.org/", formats=["markdown", "rawHtml"], max_age=0, timeout=90000
    )
    assert backend.s3.put_object.call_args.kwargs["Body"].startswith(b"{")
    assert backend.add_capture.call_args.kwargs["provenance"]["timestamp_basis"] == "response_received_at"
    assert "published_at" not in backend.add_capture.call_args.kwargs


def test_cloud_or_failed_scrape_cannot_be_archived():
    backend, client = Mock(), Mock()
    with pytest.raises(ValueError):
        collect(backend, "https://example.org/", endpoint="https://api.firecrawl.dev", client=client)
    client.scrape.return_value.model_dump.return_value = {
        "markdown": "blocked",
        "metadata": {"statusCode": 403},
    }
    with pytest.raises(ValueError):
        collect(backend, "https://example.org/", endpoint="http://localhost:3002", client=client)
    backend.add_capture.assert_not_called()
    backend.s3.put_object.assert_not_called()
