# Perplexity Time Machine compatibility

The hosted service implements the public **Search → Context Time Machine flow**
with Perplexity's route names, Bearer authentication, request names, response
shapes and official Python SDK. This is an independent public-archive backend.
It does not implement every Perplexity product or establish coverage parity.

## Use the official SDK

Install `perplexityai==0.50.0`. Start `compose.hosted.yaml` as described in the
[hosted guide](hosted-archives.md), then change the SDK's base URL and key:

```python
import os
from datetime import datetime, timedelta, timezone
from perplexity import Perplexity

client = Perplexity(
    base_url="http://127.0.0.1:18001",
    api_key=os.environ["API_KEY"],  # your open_timemachine key
    timeout=90,
    max_retries=0,
)
cutoff = datetime.now(timezone.utc) - timedelta(days=30)
search = client.search.create(
    query="climate",
    snapshot_as_of=cutoff,
    max_results=3,
)
if search.results:
    context = client.context.create(
        urls=[result.url for result in search.results],
        snapshot_as_of=cutoff,
    )
    for result in context.results:
        if result.status.type == "ok":
            print(result.url, result.markdown)
client.close()
```

No Perplexity account or provider key is required for this local flow. The Python
SDK is a development/test dependency, not a service runtime dependency. HTTP
clients and other SDKs can use the same wire format; only Python SDK 0.50.0 is
currently tested. There is no Sonar/chat-completions endpoint.

## Implemented contract and limits

| Surface | Behavior |
| --- | --- |
| `POST /search` | `query` string or 1–5 queries, 1–8192 UTF-8 bytes each; combined `max_results` 1–20; `web` and `fast` accepted |
| Historical time | Required `snapshot_as_of`, timezone-aware RFC 3339, within the past 365 days |
| Search filters | Up to 200 domain/subdomain/path/TLD include/exclude entries; up to 20 ISO 639-1 language codes |
| Search result | `id`, `results` with `title`, `url`, `snippet`, optional publication `date`; optional `server_time`; no `last_updated` |
| `POST /v1/context` | 1–50 URLs, preserved input order including duplicates; individual failure statuses |
| Context formats | Default `markdown`; optional lexical `highlights`; `[]` for metadata only |
| Context metadata | `source_url`, title, cached origin and available publication/content metadata; no invented `fetched_at` or capture clock |
| Bounds | 512 KiB request body; four active requests; four context workers; shared request deadline and bounded content memory |
| Failures | JSON `error` envelope, 400 validation, 401 auth, 429 capacity, 503 archive outages; context reports per-URL failures |

`timeout_ms` accepts 1,000–110,000; the operator's `ARCHIVE_REQUEST_TIMEOUT` also
caps it. A blocked archive socket can overrun a deadline by its bounded socket
timeout. An unavailable archive is not treated as proof of no historical copy.
`no_content` means a completed bounded lookup found no content; `crawl_failed`
means lookup/replay was incomplete. Some upstream deadline failures are reported
as `crawl_failed` because the underlying provider groups network timeouts.

With `snapshot_as_of`, Perplexity itself disallows publication/recency filters,
People Search, live-cache controls, conditional requests, HTML and links. Those
combinations are rejected here too. Country ranking, criteria scoring, live
search and undocumented SDK options are unsupported and return an explicit 400;
they are not silently ignored. `fast` uses the same archive retrieval strategy as
`web` and does not reproduce Perplexity's latency mode.

The compatibility window matches Perplexity's 365-day limit. Older dates remain
available through the existing native `/search` and `/fetch` requests using
`as_of` and `X-API-Key`. The native API also supplies capture clocks, provenance
and signed capture IDs, which the Perplexity response format does not expose.

## Retrieval behavior and coverage gaps

Keyword candidates come from **Arquivo.pt by default**, with optional [Keenable Time Machine](keenable.md) federation when enabled. Domain restrictions are pushed
to that provider when expressible, then host/path exclusions are checked locally.
Language restrictions use Arquivo's classification; if URL resolution selects a
different capture without language evidence, that result is omitted. Unknown
language is not guessed. Query batches are merged with reciprocal rank fusion.

Each candidate URL is re-resolved across Arquivo, Wayback and bounded Common Crawl
collections before its text is returned. The latest verified copy within those
lookups must still contain a query term. This prevents an obsolete matching
version from standing in for a later rewrite found by resolution. It does not
prove that no newer eligible copy exists elsewhere, and lexical relevance checks
are not Perplexity's ranking model. Search and Context can diverge if upstream
availability changes; use native signed capture IDs for content-pinned replay.

`markdown` contains extracted plain paragraphs, without reconstructing the
original HTML layout. Highlights are lexical excerpts, with a conservative UTF-8
byte budget; there is no semantic passage model. Usage reports successful output
URLs and zero service API charges, not an estimate of infrastructure costs.

Responses keep Perplexity-shaped bodies. `X-Request-Id` identifies requests;
search headers `X-Open-TimeMachine-Partial`, `X-Open-TimeMachine-Coverage` and
`X-Open-TimeMachine-Snapshot` disclose archive limitations. Authenticated
`GET /capabilities` and `GET /coverage` report support and explicitly mark
coverage parity as unestablished.

## Measure progress toward parity

The existing evaluation harness now supports `--provider hosted`. It uses the
same search/context request sequence as its Perplexity adapter and labels the
run independently:

```bash
# OTM_API_KEY is your local service key; OTM_API_BASE defaults to localhost:18001.
uv run python -m open_timemachine.evaluate \
  --provider hosted --queries queries.jsonl --k 10 --output runs/hosted
```

Use a frozen query manifest with identical real cutoffs across providers. Include
independent general-web, news and prediction-market cohorts, then compare URL
coverage, successful context fetches, relevance judgments, cutoff violations and
latency. The [evaluation guide](evaluation.md) describes hashed artifacts and
paired comparisons. Evaluation intentionally saves response evidence under its
output directory; the running service never saves page captures. A commercial
comparison requires separately authorized provider access and representative
query artifacts. No commercial API calls were made for this release.

A stronger keyword provider or an independently hosted historical full-text index
is needed to close the discovery gap. Combining URL archives alone cannot provide
that index. Coverage parity remains an explicit unmet target, not a consequence
of API compatibility.

## Validation and contract sources

The [live SDK report](../benchmarks/perplexity-sdk-validation.json) records the
actual official SDK talking over HTTP to our running service and public archives.
Tests also cover batch order, UTF-8 bounds, dates, auth, errors, filter boundaries,
obsolete-version suppression, request deadlines and content-memory limits.
CI builds and starts the hosted container and exercises compatible request shapes
without depending on public archive uptime.

Contract checked 2026-12-04 against Perplexity's public
[Search reference](https://docs.perplexity.ai/api-reference/search-post),
[Context reference](https://docs.perplexity.ai/api-reference/context-post),
[Time Machine guide](https://docs.perplexity.ai/docs/search/time-machine), and
[domain filter guide](https://docs.perplexity.ai/docs/search/filters/domain-filter).
Archive filter behavior follows the
[Arquivo API](https://github.com/arquivo/pwa-technologies/wiki/Arquivo.pt-API).
