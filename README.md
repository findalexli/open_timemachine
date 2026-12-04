# open_timemachine

A historical web search and fetch API. **Hosted archive mode** uses Arquivo.pt, Wayback and Common Crawl directly, with no local capture storage, database, search cluster or ingestion pipeline. It exposes `/search` and `/fetch` and verifies the timestamps and bytes of returned captures.

## Run with hosted archives

```bash
export API_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
docker compose -f compose.hosted.yaml up --build -d --wait
```

The API listens on `127.0.0.1:18001`. [Hosted mode documentation](docs/hosted-archives.md) covers the request interface, signed citation replay, provider limits and deployment. Arquivo.pt supplies keyword search; all three archives supply URL resolution. This is not a full-text index of all three corpora, and hosted rankings are not frozen historical rankings.

[Live validation](benchmarks/hosted-archives-retry-validation.json) exercised keyword search, hash-checked citation replay and combined URL resolution. Arquivo and Wayback responded; Common Crawl was unreachable from that test environment. The [running HTTP service](benchmarks/hosted-http-validation.json) also passed search and citation replay. Earlier upstream failures remain recorded in the [validation notes](docs/hosted-archives.md#reproduce-live-validation).

The optional full backend below owns its corpus using **Apache Solr/Lucene, PostgreSQL, SeaweedFS/S3 and warcio**. Its service path is `open_timemachine.service`; the hosted service is `open_timemachine.hosted_service`. Neither mode establishes production availability or coverage of most of the internet merely by being installed.

Keenable Time Machine can optionally add a second historical keyword index. It requires a private key and separate Early Access enablement; the adapter defaults to off. [Setup and current validation limits](docs/keenable.md).

## Perplexity SDK compatibility

The hosted service accepts Perplexity Time Machine requests at `/search` and `/v1/context`, with Bearer authentication and `snapshot_as_of`. Point `Perplexity(base_url="http://127.0.0.1:18001", api_key=your_local_key)` at it. The official Python SDK 0.50.0 passed both contract tests and a [live HTTP search/context check](benchmarks/perplexity-sdk-validation.json). [Compatibility documentation](docs/perplexity-compatibility.md) lists supported fields and known differences. Coverage parity is not established; keyword discovery still uses Arquivo.

## Optional: run your own corpus

Requires Docker Engine with Compose v2. Generate private credentials, build the services, then start the API, workers and their dependencies:

```bash
python3 scripts/configure_deployment.py
docker compose up --build -d --wait api worker indexer
```

The API is bound to `127.0.0.1:18000`. Storage and search ports are not published. `.env` contains separate read/admin API keys; keep it and `deploy/secrets/` private. Put a TLS ingress with request rate limits in front before exposing the service remotely.

```bash
# Set API_KEY from your private environment; do not put it into source control.
curl http://localhost:18000/search -H "X-API-Key: $API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"query":"software","as_of":"2025-12-01T00:00:00Z","k":5}'
# Replace the example URL with a URL returned by search.
curl http://localhost:18000/fetch -H "X-API-Key: $API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.org/article","as_of":"2025-12-01T00:00:00Z"}'
```

Search and fetch use the latest available capture at or before the cutoff. Missing captures return 404; fetching never silently falls back to today's site. Date-only inputs mean midnight UTC. Search selects validity intervals before matching, and validates results against PostgreSQL to suppress stale versions during index lag.

## Load historical pages

Download a Common Crawl `warc.paths.gz` manifest for the desired crawl from [Common Crawl](https://commoncrawl.org/get-started). Enqueue exact object paths; each standard shard can be around a gigabyte compressed and expands substantially during indexing.

```bash
curl http://localhost:18000/admin/ingest -H "X-API-Key: $ADMIN_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"warc_path":"crawl-data/CC-MAIN-2025-47/segments/1762439342185.16/warc/CC-MAIN-20251106200718-20251106230718-00000.warc.gz"}'
```

Poll `/admin/jobs/{id}` with the admin key. A durable PostgreSQL queue handles leases, retries and crashed workers. Raw WARC bytes are saved to S3 and hashed before page ingestion. A separate transactional outbox publishes captures to Solr; the indexer retries interrupted publication. Query responses expose indexing lag and truncation. Jobs with rejected records report their partial import explicitly.

For bulk operation, mount a manifest into an admin container and use `python -m open_timemachine.manage enqueue-manifest PATH --limit N`. `N` is intentionally required: do not enqueue an entire crawl without storage, compute and transfer planning.

## Operations

- `/health/live`: process liveness; `/health/ready`: authenticated dependency checks.
- `/coverage`: authenticated capture count, unique URLs, date range and indexing backlog.
- `/metrics`: admin-authenticated Prometheus request metrics.
- `/openapi.json`: authenticated API schema.
- `python -m open_timemachine.manage init`: explicit schema/bucket/index initialization.
- Scale ingestion workers separately from indexers; all workers share the durable queue and outbox.
- Persist all three storage volumes. Back up PostgreSQL and S3 together; Solr is rebuildable from their captures. Recovery, HA, migrations, sustained-load and external deployment validation remain release gates.

The Compose file is a **single-host deployment topology**, not an HA cluster. For larger operation, use managed/replicated PostgreSQL, durable object storage, and SolrCloud. The app configuration uses standard service endpoints so these can be replaced independently.

## Reuse instead of rebuilding

The collector uses Firecrawl's official SDK to add current pages; real self-hosted collection was tested with Firecrawl Local. It does not manufacture historical capture evidence. Historical requests use archived content. See [Firecrawl setup and verification](deploy/firecrawl/README.md) and [OSS landscape](docs/open-source-landscape.md). The custom code is concerned with temporal selection and connecting storage/search/ingestion; we do not implement a search engine, WARC parser or browser crawler.

Solr BM25 uses shared index statistics. Returned page bytes are cutoff-validated, but ranking is **not certified hindsight-free** and changes as the index evolves. This limitation is explicit in API responses. The older frozen SQLite reference engine provides cutoff-local statistics for small research corpora; see [reference implementation](docs/reference-engine.md). Neither approach currently establishes a commercial benchmark win.

## Development and verification

```bash
uv sync --extra dev
uv run pytest -q
uv run ruff check .
```

For environments without Docker, `scripts/integration_stack.sh` installs isolated native test services under ignored `data/runtime/`; see [integration environment](docs/integration-environment.md). It is a testing facility, not a production supervisor. The Compose stack was built and started in [GitHub Actions](https://github.com/findalexli/open_timemachine/actions/runs/47272736724), where storage, temporal backfill, indexing and authenticated HTTP fetch checks passed. Docker was unavailable locally.

Recorded evidence: [deployment validation](benchmarks/deployment-validation.json) and [clean-corpus validation](benchmarks/clean-corpus-validation.json). These reports state their scope and limitations; they do not establish production readiness or competitive retrieval quality.

The clean validation corpus contains 22,464 indexed pages from one 929 MB Common Crawl shard: 70,297 WARC records processed, 47,176 skipped and 657 rejected. An intentionally killed worker resumed from checkpoint 5,800 and reached the end. A separate [1,000-request load check](benchmarks/load-validation.json) passed during ingestion; 186 local tests passed, including real PostgreSQL/Solr/S3 integration. Archive page bytes are not distributed with this repository.

A [complete-corpus metadata restore](benchmarks/clean-corpus-restore-validation.json) reproduced all 22,464 capture and outbox rows with matching table hashes, checked all referenced S3 objects, and verified 1,000 payload hashes. It used the original S3 bucket; offsite object recovery and complete disaster recovery remain unverified.

Source is Apache-2.0. External OSS services and archived content retain their own licenses; no archive-content redistribution rights are implied.

### Collect new pages with Firecrawl

Reuse a self-hosted Firecrawl deployment via its official SDK:

```bash
# FIRECRAWL_URL points at your own deployment; no cloud API calls are used.
export FIRECRAWL_URL=http://127.0.0.1:3002
uv run --extra crawl python -m open_timemachine.collect https://example.org/
```

The command uses the same PostgreSQL/S3 configuration as the service. It stores the Firecrawl response, Markdown and capture provenance. Capture time is when the response is received; there is deliberately no `--as-of` override. It cannot turn today's page into yesterday's evidence. When using Firecrawl Local, set `FIRECRAWL_CLOUD=off` to disable its cloud fallback. Historical `/fetch` never calls this collector.

Current ingestion limits: captures larger than 8 MiB extracted text, URLs longer than 2,000 UTF-8 bytes, malformed metadata, truncated WARC responses and unsupported MIME types are not fully ingested. Skips/rejections are reported; raw WARC is retained. Extractor v3 uses explicit web encoding rules and replaces invalid NUL/surrogate characters in extracted text with U+FFFD; see [extraction and migration](docs/ingestion.md). These exclusions are coverage limitations, not silently successful records. After fixing an operational failure, an admin can retry a terminal failed job with `POST /admin/jobs/{id}/retry` or `manage retry-job ID`; attempts remain recorded.

To replay a specific search citation while ingestion continues, supply the hit's `id` as `capture_id` in `/fetch`, along with the same URL and cutoff. The service validates all three before returning the immutable capture. Without `capture_id`, fetch resolves the latest eligible version known at request time.

The API image runs one Uvicorn process so its Prometheus registry is complete. Scale API containers behind the ingress and scrape each replica separately; do not increase `--workers` without configuring Prometheus multiprocess collection.
