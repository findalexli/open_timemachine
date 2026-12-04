# Hosted archive mode

Run the familiar `/search` and `/fetch` API with one stateless application. It
requires no PostgreSQL, Solr, S3, ingestion worker, archive mirror or capture cache.
Requests go to public archive services; page bytes exist only in request memory.
The application never visits the original live site and never sends Save Page Now
or crawl requests. Existing local corpus files from the full backend are unrelated
to this mode and are not read or modified.

## Run

```bash
export API_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
docker compose -f compose.hosted.yaml up --build -d --wait
```

Or run Python directly:

```bash
uv sync
uv run uvicorn open_timemachine.hosted_service:create_app --factory --host 127.0.0.1 --port 18001
```

The same API key must be available in that shell. Keep it private and persist it
in your deployment's secret configuration. The default citation signing key is
that API key; set `CITATION_SIGNING_KEY` separately to rotate authentication without
invalidating citations. The container has a read-only filesystem and no volumes.
It binds to loopback; use your normal TLS ingress for remote access.

```bash
curl http://localhost:18001/search -H "X-API-Key: $API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"query":"climate","as_of":"2020-01-01","k":3}'
```

Fetch a returned hit's `url` with the same `as_of` and its `id` as `capture_id`.
The ID is an opaque signed reference, not a fixed-length hash. It contains the
archive locator and content hashes. It works across restarts with the same signing
key, without a local copy. If the archive disappears, replay fails; if the bytes
change, the API returns 409. This mode cannot guarantee permanent offline replay.

Omit `capture_id` to resolve a URL across all three archives:

```bash
curl http://localhost:18001/fetch -H "X-API-Key: $API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com/","as_of":"2020-01-01"}'
```

Perplexity Time Machine clients can instead use Bearer auth, `snapshot_as_of`, and
`POST /v1/context`; see [SDK compatibility](perplexity-compatibility.md). Native
requests above remain supported.

## Sources and time semantics

- [Arquivo.pt](https://github.com/arquivo/pwa-technologies/wiki/Arquivo.pt-API)
  supplies keyword candidates and historical URL versions.
- [Wayback CDX](https://github.com/internetarchive/wayback/tree/master/wayback-cdx-server)
  supplies recent eligible captures of an exact URL.
- [Common Crawl](https://index.commoncrawl.org/) supplies exact URL lookups in up
  to three recent eligible crawl collections, then an HTTP byte-range request
  retrieves just the selected WARC record. `CC_COLLECTIONS_LIMIT` permits 1–8.

Only Arquivo supplies keyword search. Common Crawl and Wayback do not add their
whole corpora to keyword search. Search returns verified matching captures,
which may be older than another nonmatching capture of that URL. It is not the
full backend's latest-version-per-URL snapshot search. Fetch without an ID selects
the newest successfully verified capture among the bounded provider lookups;
it cannot establish the globally newest capture in every archive.

Every returned page must be at or before the requested cutoff. Replay responses
must carry matching `Memento-Datetime` and original-URL headers. Common Crawl
records must match their indexed URL and capture time, with an exact HTTP 206
range. Redirects, unsupported types and ambiguous timestamps fail closed. This
currently supports HTML/XHTML/plain text. HTTP/HTTPS aliases in replay metadata
are resolved to the original URL attested by the archive; host, port, path and
query must still match. Returned citations use that actual original URL.
Search titles and snippets come from verified archived bytes, not provider
snippets. Provider clocks are archive attestations, not cryptographic proof.

Date-only cutoffs mean midnight UTC. Hosted ranking can depend on later index
updates, and this is explicitly reported. No commercial benchmark win or frozen
ranking guarantee is claimed.

## Bounds and failures

The API permits 1–10 hits and four active requests per process. Each provider
has one in-flight request and at least one second between request starts. HTTP
429 triggers a process-local cooldown; three consecutive 5xx/network failures
do so as well. One broken replay does not immediately block other captures. Scale replicas only
with a shared upstream rate limit or an archive agreement; public APIs are shared
services, not a dedicated unlimited backend.

`ARCHIVE_REQUEST_TIMEOUT` sets a 5–120 second request budget (default 60). URL
lookup gets at most 20 seconds to reserve time for replay; a blocked socket read
may overrun the overall budget by its bounded HTTP timeout. Responses and WARC
ranges have byte limits. Some historical pages cannot be retrieved under these
bounds. There is no silent fallback to today's content.

Partial search results include provider errors. An unavailable lookup or replay
returns 503 when no verified result exists; a completed bounded lookup with no
eligible result returns 404. A 404 is not proof that no archive holds the URL.
`/coverage` describes provider capabilities rather than inventing a locally indexed
page count. `/health/ready` checks application readiness, not all remote archives.
The authenticated `/openapi.json` describes the request interface.

## Reproduce live validation

`uv run --extra dev python scripts/validate_hosted.py` tests hosted keyword search,
exact citation replay and combined URL resolution. It saves only counts, hashes,
timestamps and provider outcomes. `--curl PATH` optionally uses an installed curl
for HTTP transport when the environment cannot reach archives through httpx.
The recorded local run used Windows curl because WSL outbound connections failed.
The mock-based suite checks all three adapters; live reachability is reported
separately and is not inferred from those tests.

The [successful live run](../benchmarks/hosted-archives-retry-validation.json)
returned two search hits, replayed both signed citations with matching hashes,
and resolved a URL across archives. Arquivo and Wayback returned URL candidates;
Common Crawl's index was unreachable from the test environment. Earlier
[first-run](../benchmarks/hosted-archives-first-validation.json) and
[subsequent-run](../benchmarks/hosted-archives-validation.json) reports preserve
upstream failures and successful Wayback fallback. These are small integration
checks, not a coverage, relevance or uptime benchmark.

A separate [HTTP service check](../benchmarks/hosted-http-validation.json) exercised
the running Uvicorn process and replayed a search citation with a matching hash.

For an environment whose system curl has working network access while Python
HTTP requests do not, `ARCHIVE_CURL=/absolute/path/to/curl` selects that transport
for the service too. The default uses httpx. The override executable is operator
configuration, never API input. It disables curl configuration files and redirects,
requires HTTPS, bounds transfers, and writes no page files. The Docker image does
not require or include this optional transport's executable.

For use inside an existing Python application, instantiate
`HostedArchives(signing_key)` from `open_timemachine.hosted`, call its `search` or
`fetch` methods, and close it when finished. This does not require hosting another
HTTP service.
