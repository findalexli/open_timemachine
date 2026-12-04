"""Exercise the official SDK against this service; never calls Perplexity."""

import argparse
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urlsplit

from perplexity import APIStatusError, Perplexity

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--base-url", default="http://127.0.0.1:18001")
parser.add_argument("--query", default="climate")
parser.add_argument("--output", type=Path, default=Path("benchmarks/perplexity-sdk-validation.json"))
args = parser.parse_args()
if urlsplit(args.base_url).hostname not in {"localhost", "127.0.0.1", "::1"}:
    raise SystemExit("This public-only smoke check only accepts a local service URL.")
cutoff = datetime.now(timezone.utc) - timedelta(days=30)
report = {
    "observed_at": datetime.now(timezone.utc).isoformat(),
    "sdk": "perplexityai",
    "sdk_version": version("perplexityai"),
    "snapshot_as_of": cutoff.isoformat(),
    "scope": "Official SDK over real local HTTP and hosted public archives. No Perplexity API requests. Not a coverage benchmark.",
    "coverage_parity": False,
}
with Perplexity(
    api_key=os.environ["API_KEY"],
    base_url=args.base_url,
    timeout=90,
    max_retries=0,
    _strict_response_validation=True,
) as client:
    try:
        search = client.search.create(query=args.query, snapshot_as_of=cutoff, max_results=1)
        report["search"] = {"http_status": 200, "hits": len(search.results)}
        if search.results:
            result = client.context.create(urls=[search.results[0].url], snapshot_as_of=cutoff)
            report["context"] = {
                "statuses": [r.status.type for r in result.results],
                "text_sha256": [
                    hashlib.sha256(r.markdown.encode()).hexdigest()
                    for r in result.results
                    if r.status.type == "ok"
                ],
                "fetched_urls": result.usage.fetched_urls,
            }
    except APIStatusError as exc:
        report["error"] = {"http_status": exc.status_code, "body": exc.response.json()}
report["passed"] = bool(report.get("context", {}).get("text_sha256"))
args.output.parent.mkdir(parents=True, exist_ok=True)
args.output.write_text(json.dumps(report, indent=2) + "\n")
print(json.dumps(report, indent=2))
raise SystemExit(0 if report["passed"] else 1)
