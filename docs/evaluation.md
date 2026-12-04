# Evaluation and reproducible comparisons

Open Time Machine does **not** currently establish a win over Perplexity, Exa or
BackSearch. Its offline tests establish software behavior on controlled inputs.
Those tests are not a representative web benchmark. See
[the benchmark investigation](benchmark-research.md) for the public evidence and
the missing components of Perplexity's reported experiment.

## Query format

Use one JSON object per line. Freeze the file before tuning retrieval. `id` must
be unique. Date-only cutoffs mean midnight UTC; timezone-bearing timestamps are
preferred. `relevance` is optional, and maps exact returned URLs to grades 0–4.

```json
{"id":"python-release-001","query":"latest stable Python release","as_of":"2026-10-20T00:00:00Z","relevance":{"https://www.python.org/downloads/":3}}
```

This example illustrates the schema; the supplied relevance judgment is not a
validated benchmark label. Real labels must be established independently from
archived evidence at each query's cutoff. The same URL can have different
relevance at different times. Unlisted URLs receive zero relevance credit, so
incomplete judgments underestimate retrieval quality and must be disclosed.

## Running

Create a frozen Open Time Machine snapshot first, then use its ID:

```bash
uv run python -m open_timemachine.evaluate \
  --queries benchmarks/queries.jsonl --provider local \
  --db archive.sqlite --snapshot SNAPSHOT_ID --k 10 --output runs/local
```

The output directory must not already exist. Each run writes:

* `manifest.json`: provider, snapshot ID, query/input hashes, code hashes, Python
  version, start/end times, result and report hashes, completion state.
* `results.jsonl`: every query, errors, normalized pages, exact remote response
  text, and the request JSON sent to each endpoint. Authentication headers are
  excluded. Results are flushed after each query.
* `summary.json`: aggregate metrics and per-query scores.

Remote runs require the corresponding environment variable. Set it in your
shell or secret manager, then run an explicit command. These commands make
billable calls; no remote provider is called during tests or local evaluation.

```bash
# Requires PERPLEXITY_API_KEY
uv run python -m open_timemachine.evaluate --queries benchmarks/queries.jsonl \
  --provider perplexity --k 10 --output runs/perplexity

# Requires EXA_API_KEY
uv run python -m open_timemachine.evaluate --queries benchmarks/queries.jsonl \
  --provider exa --k 10 --output runs/exa

# Requires OPENREWARD_API_KEY
uv run python -m open_timemachine.evaluate --queries benchmarks/queries.jsonl \
  --provider backsearch --k 10 --output runs/backsearch
```

Requests run sequentially, without retries. Each query uses one search call and
archival content retrieval for every unique returned URL. Perplexity fetches the
URLs as one batch. Exa and BackSearch fetch one URL per call. All providers use
the identical normalized cutoff for search and fetch. Missing archive copies
remain missing: there is no live fallback or adjusted cutoff. The comparison
limits `k` to 1–10 for a common supported range.

The endpoint contracts were checked against the primary documentation:
[Perplexity Time Machine](https://docs.perplexity.ai/docs/search/time-machine),
[Context API](https://docs.perplexity.ai/api-reference/context-post),
[Exa Snapshot](https://exa.ai/docs/search/snapshot), and
[BackSearch](https://www.gr.inc/releases/introducing-backsearch).
The remote adapters are validated with mocked responses, not paid live calls.
Archive windows and request allowances can reject an otherwise valid benchmark;
retain those failures instead of silently narrowing the test set.

## Metrics and denominators

Query error rate and nonempty rate include **all submitted queries**. Result
fill rate is returned pages divided by `queries × k`. Fetch success divides
nonempty fetched texts by returned pages, including missing or failed fetches.
Latency measures the complete search-and-fetch operation, including failures;
p50 and p95 use linear interpolation. None of these measures is a relevance or
semantic-leakage score. The harness does not estimate provider charges; actual
usage information remains in raw responses where supplied.

Publication-date presence and valid-date coverage are separate measures over
returned pages. A capture timestamp is never substituted for a missing
publication date. A self-reported date being present does not establish it is
correct. Search and fetch capture timestamp coverage and violations are also
reported separately. Unknown capture dates are excluded from the *known-date*
violation denominator and remain visible in coverage. An unreported clock is
not evidence that a service violated or respected the cutoff. In particular,
Perplexity's `metadata.fetched_at` is retained raw but not assumed to be the
archive capture timestamp without a documented guarantee of that meaning.

When relevance labels exist, the harness reports recall@k and nDCG@k. Failed or
empty queries receive zero. Duplicate URLs retain their rank positions but
receive no repeated relevance credit. Queries without relevance labels are
excluded from these two metrics and their denominator is reported explicitly.
URL matching is exact; define any URL equivalence policy before annotation and
apply it consistently when constructing labels.

## Semantic leakage judgments

A date check cannot decide whether content reveals a later outcome. The harness
does not invent an LLM judge or silently classify unjudged pages as clean.
Annotators inspect **all evidence**: URL, search title/snippet/date, fetched
title/date and full text. Label a page `leak` only for evidence unavailable by
the cutoff, distinguishing a future prediction from later knowledge of its
resolution. Use `unknown` for ambiguity or insufficient evidence and record a
reason. Audit a blinded sample manually if using an automated judge.

Create one judgment per query/URL/evidence hash:

```json
{"query_id":"python-release-001","url":"https://www.python.org/downloads/","evidence_sha256":"COPY_FROM_RESULTS","label":"unknown","reason":"The retrieved copy does not provide enough context to date the release claim.","judge":"human:reviewer-a:v1"}
```

The evidence hash includes title, snippet, text and returned date fields.
Mismatched hashes and duplicate labels are rejected. `clean` cannot establish
full-page safety when a fetch failed; it becomes `unknown` for scoring. A leaked
snippet can still be labeled `leak` even if the subsequent fetch failed.

```bash
uv run python -m open_timemachine.evaluate --rescore runs/perplexity \
  --judgments judgments/perplexity.jsonl
```

This makes no network requests and writes `rescored.json`, preserving the
original report. It reports judgment coverage, leakage among judged pages, and
lower/upper bounds over all returned pages treating unknowns respectively as
clean/leaking. No pages means undefined page leakage, not a perfect score.
The reported query leakage is a **lower bound** over all queries; unknown,
empty and failed queries do not establish safety. Do not compare conditional
leakage rates without also reporting result/fetch coverage and error rates.

Pin and publish the judge model/version, prompt, temperature, response parsing,
manual adjudication rules and annotations with the experiment. Those details
are essential for comparison with a vendor's semantic-leakage metric.

## Paired comparisons

```bash
uv run python -m open_timemachine.evaluate --rescore runs/local \
  --compare runs/perplexity
```

The comparison verifies raw result hashes and requires the same normalized
query manifest and `k`. It writes `comparison.json` with mean paired deltas and
95% percentile bootstrap intervals for nonempty rate, per-query fetch fraction,
recall and nDCG. It samples queries with replacement 5,000 times using seed
1729; positive deltas favor the first run. Tiny or dependent query samples do
not justify population-level claims, even if their bootstrap intervals are
narrow. This implementation does not bootstrap semantic judgments or correct
for multiple comparisons. It does not perform forecasting-agent training or
claim to reproduce the blog's reinforcement-learning experiment.

## A credible attempt to beat the reported service

1. Publish fixed query/cutoff manifests for random, news and forecasting strata,
   with query provenance and any source licenses. Define an independent held-out
   split; do not select only URLs present in Open Time Machine's archive.
2. Pre-register the primary endpoint, acceptable coverage/relevance floor,
   tie/missing-data handling, judge and confidence-interval method. Tune only
   on development data. Leakage alone rewards a system that returns nothing.
3. Acquire enough historical data and provider access to run the same cutoffs.
   Freeze the corpus and retrieval configuration. Use equivalent search modes,
   result limits and content budgets, and retain every request failure.
4. Run all providers, blind and adjudicate leakage labels, then publish raw
   responses where redistribution is permitted, manifests, judgments and
   paired statistics. Include costs and latency under the same conditions.
5. Treat a win as a result to measure, not an implementation promise. A new public
   benchmark with a similar protocol is not an exact replication of an
   unpublished vendor query set.
