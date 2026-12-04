# Reuse official Firecrawl for collection

Firecrawl handles fetching and extraction; Open Time Machine owns immutable
capture storage, provenance, historical eligibility, retrieval, and evaluation.
The helper scripts acquire upstream software into ignored `data/` directories.
They do not fork or reimplement its crawler. Firecrawl's upstream code/package
retains its AGPL-3.0 license, independently of this repository's license.

## Working local service

The official `firecrawl-local` **0.1.1** package was built and tested here. Its
source package is pinned by SHA-256:

`5a0f837d8b3687aab45c6d4ad5c2dddf21849c883501e24145df4c32787be964`

```bash
scripts/setup_firecrawl.sh local
scripts/setup_firecrawl.sh start-local
scripts/setup_firecrawl.sh smoke-local
# When finished:
scripts/setup_firecrawl.sh stop-local
```

The helper builds the unchanged upstream crate with its lockfile into
`data/runtime/firecrawl-local/`. The development build avoids lengthy release
optimization; it is an integration build, not a throughput benchmark. Rust and
a C compiler are required. Build artifacts consumed about 2.6 GiB here and can
be removed after installation if further recompilation is unnecessary.

The process listens on `127.0.0.1:3002`. It explicitly sets
`FIRECRAWL_CLOUD=off`, stores local state under `data/runtime/firecrawl-home/`,
and disables browser use for this static-page integration test. It does not run
`init`, modify agent settings, log in, or invoke a cloud API.

The [official Local documentation](https://docs.firecrawl.dev/quickstarts/firecrawl-local)
describes local scrape/crawl/map routes and an API compatible with v2 clients.
Cloud search and blocked-page fallback are enabled by default upstream, so
turning them off is essential here. Local jobs are memory-backed and expire;
this process is a collector, not our durable job system. JavaScript rendering
uses the separately installed browser described below.

The [official Python SDK](https://docs.firecrawl.dev/sdks/python) accepts a
custom API URL:

```python
from firecrawl import Firecrawl

client = Firecrawl(api_url="http://127.0.0.1:3002")
document = client.scrape("https://example.com", formats=["markdown", "rawHtml"])
```

Observed on 2026-12-03: a real HTTP `POST /v2/scrape` request returned success,
HTTP source status 200, `source=local`, `engine=local-fetch`, 156 Markdown
characters, and 577 raw HTML characters. The exact response is retained under
ignored `data/runtime/firecrawl-smoke.json`. A separate later API request also
succeeded. These facts demonstrate one local static-page extraction, not
arbitrary-site success or an archive corpus.

The published crate's VCS metadata reports commit
`7c16513e6ada9df5d9a6cfa6a1a1cfda3c841f9d` with `dirty=true`; therefore the
crate checksum, not a clean Git checkout claim, identifies the tested source.

### Verified JavaScript rendering

```bash
scripts/setup_firecrawl.sh browser
scripts/setup_firecrawl.sh start-js
scripts/setup_firecrawl.sh smoke-js
```

The optional browser helper installs official Chrome for Testing **158.0.8127.107**
from Google's versioned distribution, pinned by the downloaded archive's SHA-256.
It downloaded 208 MB and extracted approximately 413 MiB. The separate collector
on `127.0.0.1:3003` sets browser mode `always` and keeps cloud access `off`; the
static collector on port 3002 remains unchanged. Chrome's sandbox and upstream
network guard remain enabled.

The same public `https://example.com` page was fetched through both collectors:
initial HTML contained **one paragraph**, while the rendered DOM contained
**six**. The initial HTML includes `/s.js`; inspection of that script confirmed
`insertAdjacentHTML` inserts five Arabic, Chinese, French, Russian, and Spanish
paragraphs. Those elements are absent from the initial HTML and present in the
rendered DOM. Extracted Markdown
increased from **156 to 958 characters**. Engine metadata was `local-fetch`
versus `local-browser`, with both responses marked `source=local`. The smoke
test checks the script mechanism and DOM changes, and saves counts and hashes under ignored
`data/runtime/firecrawl-js-evidence.json`; page bytes stay in ignored data.
The static and rendered captures are separate requests; this test did not
intercept the browser's original HTTP response bytes.

The requested `https://quotes.toscrape.com/js/` test did **not** pass: upstream
returned HTTP 502 `RENDER_FAILED` with `net::ERR_SOCKS_CONNECTION_FAILED`.
No security controls were bypassed to hide that failure. The successful example
demonstrates actual JavaScript execution, not universal browser compatibility.
Stop the separate process with `scripts/setup_firecrawl.sh stop-js`.

## Pinned full server option

```bash
scripts/setup_firecrawl.sh source
cd data/vendor/firecrawl
docker compose up --build -d
```

The helper checks out upstream **v2.11.162**, resolved to commit
`7666c1f9ae8720a6bba271e0f60b6a217f8a5210`, and generates a private `.env`.
Its `PORT=127.0.0.1:3002` value makes the upstream Compose port mapping bind only
to loopback. Do not run this concurrently with Firecrawl Local on the same port.
The source helper prepares the checkout; it does not start containers itself.

The [official self-hosting guide](https://docs.firecrawl.dev/contributing/self-host)
uses this release, an unauthenticated trusted-network API, and the PostgreSQL
queue. Keep `POSTGRES_DB=postgres` for its bundled pg_cron configuration.
The default stack includes fetch and Playwright, but not Fire-engine. Page
actions and screenshots are unavailable in that default stack; advanced
providers require separate configuration. The Compose baseline lacks durable
PostgreSQL/Redis/RabbitMQ volumes and is not a production deployment design.

The [pinned Compose file](https://github.com/firecrawl/firecrawl/blob/7666c1f9ae8720a6bba271e0f60b6a217f8a5210/docker-compose.yaml)
also references mutable dependency image tags. Pinning the source commit alone
does not pin every container byte. Record resolved image digests before an
auditable deployment or benchmark.

This environment's Docker wrapper points to a missing binary and has no Docker
daemon socket; sudo requires a password. Consequently the full upstream Compose
deployment was not started here. The tested Docker-free Local service above is
a separate upstream package, absent from the older v2.11.162 tree.
The attempted full-server clone stalled and was stopped; its incomplete files
remain under ignored `data/vendor/firecrawl.incomplete-clone/`. The source
helper remains available for a fresh checkout on a suitable host.

## Historical integrity boundary

A live scrape obtained now must be recorded with its actual observation time.
An old publication date does not turn it into an old capture. Preserve the
returned extraction and raw HTML when available, extraction version, origin,
timestamps, and byte hashes; identify HTML as the collector's returned HTML,
not necessarily the original HTTP wire bytes.

Use WARC/archive ingestion for historical backfill. A requested historical fetch
must never silently fall back to Firecrawl live collection. Failure to find an
eligible archive capture should remain a miss. This separation allows reuse of
a mature collector while keeping the evidence horizon explicit.
