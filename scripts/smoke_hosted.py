"""Check the stateless container API without generating public archive traffic."""

import json
import os

import httpx

with httpx.Client(base_url=os.getenv("API_URL", "http://127.0.0.1:8000"), timeout=5) as client:
    assert client.get("/health/live").json()["mode"] == "hosted"
    assert client.get("/coverage").status_code == 401
    client.headers["X-API-Key"] = os.environ["API_KEY"]
    coverage = client.get("/coverage").json()
    assert coverage["local_captures"] == 0 and coverage["persistent_capture_storage"] is False
    assert client.get("/health/ready").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    assert client.post("/search", json={"query": "x", "as_of": "2020-01-01", "k": 11}).status_code == 422
    assert (
        client.post(
            "/fetch", json={"url": "https://example.com/", "as_of": "2020-01-01", "capture_id": "invalid"}
        ).status_code
        == 422
    )
    assert client.post("/admin/ingest", json={}).status_code == 404
print(
    json.dumps(
        {
            "mode": "hosted",
            "auth": "passed",
            "no_capture_store": "passed",
            "request_validation": "passed",
            "public_archive_calls": 0,
        }
    )
)
