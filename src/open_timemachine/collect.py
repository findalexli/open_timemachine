"""Collect current pages through the official Firecrawl SDK, then archive them.

This is an operator command, never a historical fetch fallback. It does not
implement crawling or rendering, and does not accept a backdated capture time.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .core import canonical_url, stable_json


def collect(backend, url: str, *, endpoint: str, api_key: str | None = None, client=None) -> dict:
    endpoint_parts = urlsplit(endpoint)
    if endpoint_parts.scheme not in {"http", "https"} or not endpoint_parts.hostname:
        raise ValueError("an explicit self-hosted Firecrawl endpoint is required")
    if endpoint_parts.hostname == "firecrawl.dev" or endpoint_parts.hostname.endswith(".firecrawl.dev"):
        raise ValueError("this public-data deployment uses self-hosted Firecrawl, not paid cloud calls")
    url = canonical_url(url)
    if client is None:
        from firecrawl import Firecrawl

        client = Firecrawl(api_url=endpoint, api_key=api_key or "self-hosted", timeout=120, max_retries=0)
    doc = client.scrape(url, formats=["markdown", "rawHtml"], max_age=0, timeout=90000)
    observed_at = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    raw_document = doc.model_dump(mode="json", by_alias=True, exclude_none=True)
    text = raw_document.get("markdown")
    metadata = raw_document.get("metadata") or {}
    status = metadata.get("statusCode", metadata.get("status_code"))
    if status is None or not 200 <= int(status) < 300:
        raise ValueError("Firecrawl did not attest a successful HTTP status")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Firecrawl returned no page content")
    raw = stable_json(raw_document).encode()
    if len(raw) > 32 * 1024 * 1024:
        raise ValueError("Firecrawl document exceeds the archive limit")
    digest = hashlib.sha256(raw).hexdigest()
    key = f"raw/firecrawl/{digest}.json"
    backend.s3.put_object(Bucket=backend.bucket, Key=key, Body=raw, ContentType="application/json")
    capture_id = backend.add_capture(
        url=url,
        captured_at=observed_at,
        title=metadata.get("title") or "",
        text=text,
        source="firecrawl",
        provenance={
            "collector": "official-firecrawl-sdk",
            "raw_key": key,
            "raw_sha256": digest,
            "timestamp_basis": "response_received_at",
            "max_age_requested": 0,
        },
    )
    return {"id": capture_id, "url": url, "captured_at": observed_at, "raw_key": key}


def main():
    from .backend import Backend
    from .config import Settings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    args = parser.parse_args()
    endpoint = os.environ.get("FIRECRAWL_URL")
    if not endpoint:
        parser.error("set FIRECRAWL_URL to your self-hosted Firecrawl API")
    backend = Backend(Settings.from_env())
    try:
        result = collect(backend, args.url, endpoint=endpoint, api_key=os.getenv("FIRECRAWL_API_KEY"))
        print(json.dumps(result, indent=2))
    finally:
        backend.close()


if __name__ == "__main__":
    main()
