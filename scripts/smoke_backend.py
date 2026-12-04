"""Run ONLY against an isolated test stack: inserts synthetic captures."""

import json
import os
import time
from uuid import uuid4

import httpx

from open_timemachine.backend import Backend
from open_timemachine.config import Settings

settings = Settings.from_env()
backend = Backend(settings)
word = "canary" + uuid4().hex
url = f"https://integration.invalid/{word}"
try:
    first = backend.add_capture(
        url, "2020-01-01T00:00:00Z", f"{word} first version", source="integration-test"
    )
    last = backend.add_capture(
        url, "2020-03-01T00:00:00Z", "replacement without the search term", source="integration-test"
    )
    middle = backend.add_capture(
        url, "2020-02-01T00:00:00Z", f"{word} middle version", source="integration-test"
    )
    assert backend.fetch(url, "2020-02-15")["id"] == middle
    assert backend.fetch(url, "2020-01-15")["id"] == first
    assert backend.fetch(url, "2020-04-01")["id"] == last
    assert backend.fetch(url, "2019-01-01") is None
    deadline = time.monotonic() + 45
    while True:
        # Another indexer can hold this URL's advisory lock. sync_index skips
        # held locks, so one call is not a publication barrier. Wait for the
        # specific historical projection we just created instead.
        backend.sync_index(100)
        historical = backend.search(word, "2020-02-15")
        after_rewrite = backend.search(word, "2020-04-01")
        if any(hit["id"] == middle for hit in historical["hits"]) and not after_rewrite["hits"]:
            break
        if time.monotonic() >= deadline:
            raise AssertionError("historical canary search did not become consistent within 45 seconds")
        time.sleep(0.2)
    with httpx.Client(base_url=os.getenv("API_URL", "http://127.0.0.1:8000"), timeout=30) as client:
        assert client.get("/health/live").status_code == 200
        assert client.post("/fetch", json={"url": url, "as_of": "2020-02-15"}).status_code == 401
        response = client.post(
            "/fetch", json={"url": url, "as_of": "2020-02-15"}, headers={"x-api-key": settings.api_key}
        )
        response.raise_for_status()
        assert response.json()["id"] == middle
    print(
        json.dumps(
            {
                "storage": "passed",
                "temporal_backfill": "passed",
                "index": "passed",
                "http_auth_fetch": "passed",
            }
        )
    )
finally:
    backend.close()
