# Historical-search benchmark evidence

Investigated 2026-12-03. These are published vendor/research claims, not measurements of this implementation. No result below establishes that this project beats Perplexity.

## What Perplexity actually measured

The [Time Machine announcement](https://www.perplexity.ai/en-GB/hub/blog/freeze-the-web-with-perplexity-time-machine) compares three 1,000-query cohorts using equal queries and cutoffs. Figures 4–5 report:

| Metric | Random: Perplexity / Exa | News: Perplexity / Exa | Prediction markets: Perplexity / Exa |
| --- | --- | --- | --- |
| Returned pages with publication dates | 98.8% / 66.1% | 99.0% / 73.2% | 99.5% / 77.7% |
| Pages flagged for post-cutoff information | 0.25% / 1.10% | 0.21% / 0.28% | 0.44% / 0.65% |
| Queries containing a flagged page | 1.8% / 6.2% | 2.0% / 2.2% | 3.8% / 5.2% |

The separate forecasting experiment reports held-out reward improving from 0.77 to 0.80 after RL, against market reward approximately 0.79. These rewards are not retrieval accuracy, and the announcement does not specify the scoring formula sufficiently to equate them with Brier scores.

No query-list download, exact cutoffs, benchmark repository, judge model/prompt, raw judgments, or RL reproducibility package was linked in the inspected announcement. Targeted web searches did not locate them. This is an evidence-limited finding, not proof that they do not exist. Exact reproduction currently requires these missing artifacts; a newly sampled evaluation is an independent benchmark.

## Public alternative: Prophet Arena

The [December 2 research report](https://www.prophetarena.co/research/time-gated-search) reruns 196 resolved questions against previously recorded live forecasts, comparing Brier-score differences and auditing search/fetch traces for leakage. Its multi-stage audit includes archive-based disconfirmation of suspected leaks. Crucially, the [current leaderboard](https://www.prophetarena.co/search-bench) labels Perplexity's arm **date filter**, not Time Machine. Results against that arm cannot support a claim of beating the new Time Machine product.

The [older benchmark methodology](https://www.prophetarena.co/docs/search-bench), available in indexed search results, describes a different fixed-query protocol: six generated queries per question, preregistration hashes, paired confidence intervals, coverage reporting, human judge checks, and downloadable CC BY 4.0 NDJSON runs. It says page text is excluded from downloads. It also specifies a provider endpoint with `query`, `as_of`, and `k`, returning dated result text.

The older methodology and newer agent-replay report are not interchangeable protocol versions. The inspected current leaderboard exposed no run-download link; direct HTTP requests to the docs/leaderboard returned 403. Therefore a downloadable artifact for the published 196-question result was **not verified**. Public prose alone is insufficient to reproduce it exactly.

[Prophet-Arena-Subset-1200](https://huggingface.co/datasets/prophetarena/Prophet-Arena-Subset-1200/tree/main) is a separately available, MIT-labeled forecasting dataset: a roughly 9 MB CSV plus standalone predictor/evaluator. Its [viewer](https://huggingface.co/datasets/prophetarena/Prophet-Arena-Subset-1200) exposes question, snapshot time, outcomes, market data, and source summaries. Snapshot times span June–November 2025. It is not the 196-event search benchmark. The [2026 June/July bundles](https://www.prophetarena.co/datasets) are listed as research-only; they should not be relabeled as open-source data.

## API access constraints

[Perplexity's current docs](https://docs.perplexity.ai/docs/search/time-machine) require a timezone-aware cutoff no more than 365 days old. Search uses `snapshot_as_of`; full pages require Context at the same cutoff. Search can return fewer results than requested, and a returned URL may still yield `no_content` on fetch.

[Exa's current docs](https://exa.ai/docs/search/snapshot) put `snapshotAsOf` inside `contents` for search and at the top level for contents. Public Developer access has a rolling five-month window, 10 QPS, and a 100-request allowance before contacting sales. Free Starter accounts do not include Snapshot.

Consequently, the public 2025 Prophet dataset is outside both default windows as of this investigation. Do not silently shift its cutoffs to make requests succeed. Arrange historical access, choose genuinely eligible newer questions, or treat it only as an offline replay dataset.

## Proposed independent, publishable protocol

1. Freeze and hash a manifest before querying competitors: question/query IDs, UTC cutoffs, cohorts, result count, provider settings, model versions, seeds, judge rubric, thresholds, and budget. Split development and held-out evaluation by event cluster and time.
2. Compare the same queries/cutoffs with the same result and fetch budgets. Preserve exact requests, responses, status codes, latency, costs, and content hashes. Report search-only and full-page metrics separately. Count errors and empty results explicitly.
3. Report publication-date presence separately from capture provenance. A capture timestamp must never be substituted for a publication date merely to improve completeness.
4. Audit title, snippet, metadata, and full text. A timestamp gate test measures provenance consistency; it does not prove semantic absence of future information. Use blinded semantic review, archived evidence, human calibration, and an explicit unknown/unjudgeable category.
5. Pair leakage with query coverage, successful fetch rate, relevant-evidence recall, and downstream Brier scores. Returning nothing must not win. Publish paired query/event bootstrap intervals and all denominators; correlated pages are not independent samples.
6. Include no-search, recorded-live-at-cutoff, and unrestricted-live controls. Hold the forecasting agent and token/tool budgets fixed. Record model-training contamination as a limitation.
7. Claim superiority only on a preregistered held-out comparison with a confidence interval supporting the claimed difference and acceptable coverage. Publish artifacts with licenses that permit redistribution; otherwise publish hashes and reproducible retrieval instructions.

The most defensible initial advantage to target is auditable capture provenance and deterministic replay. Broad web coverage and downstream forecasting superiority require an actual corpus and measured competitor runs; a small fixture cannot establish either.
