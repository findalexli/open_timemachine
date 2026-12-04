import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

SPEC = importlib.util.spec_from_file_location(
    "corpus_validation", Path(__file__).resolve().parents[1] / "scripts/validate_corpus.py"
)
validation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(validation)


@pytest.mark.parametrize("tamper", [None, "text", "future_capture"])
def test_public_api_validation_checks_identity_cutoff_and_hash_without_disclosing_content(tamper):
    page = {
        "id": "a" * 64, "url": "https://private-page.example/article", "title": "Private headline",
        "text": "Private archived text", "captured_at": "2025-01-01T00:00:00.000000Z",
        "published_at": None, "content_sha256": validation.sha("Private archived text"),
    }
    cited = dict(page)
    if tamper == "text":
        cited["text"] = "Tampered bytes"
    elif tamper == "future_capture":
        cited["captured_at"] = "2025-02-01T00:00:00.000000Z"
    backend = Mock()
    backend._object.return_value = page
    backend.fetch.return_value = cited
    fetch_count = 0

    def handler(request):
        nonlocal fetch_count
        payload = json.loads(request.content)
        if request.url.path == "/search":
            return httpx.Response(200, json={"hits": [cited], "index_lag": False, "truncated": False})
        assert request.url.path == "/fetch"
        assert payload["capture_id"] == page["id"]
        fetch_count += 1
        if fetch_count == 2:
            return httpx.Response(404)
        return httpx.Response(200, json=page if fetch_count == 1 else cited)

    with httpx.Client(base_url="http://api.invalid", transport=httpx.MockTransport(handler)) as client:
        checks = validation.validate_api_sample(client, backend, [{"id": page["id"], "url": page["url"]}])
    assert checks[0]["exact_fetch"] and checks[0]["before_cutoff_denied"]
    assert checks[0]["returned_captures"][0]["consistent"] is (tamper is None)
    serialized = json.dumps(checks)
    assert page["url"] not in serialized
    assert page["title"] not in serialized
    assert page["text"] not in serialized
