"""Live, bounded public-archive integration validation; no page payloads saved."""

import argparse
import hashlib
import json
import secrets
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from open_timemachine.curl_transport import CurlTransport
from open_timemachine.hosted import ArchiveHTTP, HostedArchives
from open_timemachine.hosted_service import create_app

parser = argparse.ArgumentParser(
    description="Validate hosted search and replay using public archives, without saving page content."
)
parser.add_argument(
    "--curl", help="Optional curl executable for environments needing a different HTTP transport"
)
parser.add_argument("--output", type=Path, default=Path("benchmarks/hosted-archives-validation.json"))
args = parser.parse_args()
transport = CurlTransport(args.curl, record_calls=True) if args.curl else None
backend = HostedArchives(
    secrets.token_hex(32), http=ArchiveHTTP(httpx.Client(transport=transport)), timeout=60
)
key = secrets.token_hex(32)
report = {
    "observed_at": datetime.now(timezone.utc).isoformat(),
    "scope": "Real public archive requests through stateless FastAPI routes. Not a production SLA or relevance benchmark.",
    "transport": "curl bridge" if args.curl else "httpx",
    "persistent_capture_storage": False,
}
with TestClient(create_app(api_key=key, backend=backend)) as client:
    headers = {"X-API-Key": key}
    response = client.post(
        "/search", headers=headers, json={"query": "climate", "as_of": "2020-01-01", "k": 2}
    )
    data = response.json()
    report["search"] = {
        "http_status": response.status_code,
        "hits": len(data.get("hits", [])),
        "partial": data.get("partial"),
        "provider_status": data.get("providers", []),
    }
    checks = []
    for hit in data.get("hits", []):
        fetched = client.post(
            "/fetch",
            headers=headers,
            json={"url": hit["url"], "as_of": "2020-01-01", "capture_id": hit["id"]},
        )
        page = fetched.json()
        ok = (
            fetched.status_code == 200
            and hashlib.sha256(page["text"].encode()).hexdigest() == hit["content_sha256"]
            and page["captured_at"] <= "2020-01-01T00:00:00.000000Z"
        )
        checks.append(
            {
                "http_status": fetched.status_code,
                "error": page.get("detail") if fetched.status_code != 200 else None,
                "captured_at": page.get("captured_at"),
                "content_sha256": page.get("content_sha256"),
                "pinned_fetch_and_cutoff_valid": ok,
            }
        )
    report["replays"] = checks
    if data.get("hits"):
        hit = data["hits"][0]
        response = client.post("/fetch", headers=headers, json={"url": hit["url"], "as_of": "2020-01-01"})
        page = response.json()
        report["combined_url_fetch"] = {
            "http_status": response.status_code,
            "provider": page.get("source"),
            "captured_at": page.get("captured_at"),
            "resolution": page.get("resolution", page.get("providers")),
        }
    report["upstream_requests"] = list(transport.calls) if transport else "not recorded"
    report["status"] = (
        "passed" if checks and all(c["pinned_fetch_and_cutoff_valid"] for c in checks) else "failed"
    )
args.output.parent.mkdir(parents=True, exist_ok=True)
args.output.write_text(json.dumps(report, indent=2) + "\n")
print(json.dumps(report, indent=2))

raise SystemExit(0 if report["status"] == "passed" else 1)
