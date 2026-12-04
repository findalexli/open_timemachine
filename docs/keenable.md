# Optional Keenable historical index

Keenable can add a second historical keyword index and another source of archived
pages. This adapter uses only `/v1/time-machine/search` and
`/v1/time-machine/fetch`. It never substitutes ordinary live-search snippets or
live page fetches for historical evidence. The public Python SDK 0.5.0 does not
expose these endpoints, so the adapter uses the documented REST interface through
our existing httpx transport.

## Account and enablement

The [free allowance](https://docs.keenable.ai/credits) is 100,000 requests monthly
per organization. A free key does **not** guarantee historical access:
[Time Machine](https://docs.keenable.ai/api-reference/time-machine) is Early Access
and must be enabled for the organization. Its endpoints return 403 when that
feature is disabled. Ordinary search success does not prove Time Machine access.

Create the key in your own account, or use Keenable's documented
[device-login flow](https://docs.keenable.ai/authentication#device-login).
Keep the key in private environment configuration. No key belongs in this repo,
logs, chat or a browser-side application. This optional hosted provider is an
external service, not an open-source copy of Keenable's index.

After confirming historical access and the available free allowance, configure:

```bash
# KEENABLE_API_KEY must already be set in your private environment.
export KEENABLE_TIME_MACHINE=1
export KEENABLE_REQUEST_LIMIT=100
docker compose -f compose.hosted.yaml up --build -d --wait
```

The flag defaults to disabled; a key alone does not activate calls. The process
limit defaults to 100 attempted historical requests, including errors, and is
shared by search and fetch. It resets on process restart, so it is **not** a
monthly, organization-wide spending limit. Other applications and replicas share
the provider's allowance. This software never purchases credits or enables auto
top-up. Account billing controls remain necessary to ensure free-only operation.

401, 402 and 403 disable this adapter until the process is restarted with valid
access. 429 delays subsequent calls according to `Retry-After`; there are no
automatic request retries or keyless fallbacks. One in-flight request and at least
one second between requests bound this process's load. `/coverage` exposes its
configured state, request count, cap and any disabling error, without credentials.

## Retrieval and evidence

Search interleaves Arquivo and Keenable candidates. Keenable discovery requests
at most 10 results per query. Language-restricted candidate discovery currently
uses Arquivo only because the documented Keenable historical API has no language
filter. Existing domain filters are checked locally.

Fetch considers Keenable alongside the public archives and chooses the latest
verified capture within the bounded lookup. A fetched Keenable page is reused
within that one request, avoiding a second billable download. No page is stored
between requests. Native signed citations replay the selected capture timestamp
and verify content hashes.

The adapter checks response cutoff, URL identity, capture time, content length
and truncation. Missing or future capture times, redirected HTTP responses,
truncated pages and mismatched identities fail closed. Keenable normalizes `www.`;
HTTP and HTTPS remain distinct. Its capture timestamp is a provider attestation,
not independent cryptographic proof. Its returned content is extracted text,
not an original HTTP/WARC response. Consequently `provenance.hash_basis` marks the
native `raw_sha256` slot as the hash of normalized provider capture fields, while
`content_sha256` hashes returned text. It must not be interpreted as a WARC hash.

## Validation status

The adapter has mock-transport tests for cutoff and URL violations, truncation,
absent copies, credit/access failures, rate limiting, request budgets, discovery
fallback, signed replay and duplicate-fetch prevention. The optional curl
transport now passes JSON and credential headers through stdin, not process
arguments or temporary files.

A [keyless connectivity check](../benchmarks/keenable-connectivity.json) returned
three current-search results. It is explicitly **not a historical validation or
coverage measurement**. Authenticated Time Machine access and live end-to-end
historical retrieval remain unverified until account sign-in and feature access
are completed. The adapter stays disabled in the default deployment.
