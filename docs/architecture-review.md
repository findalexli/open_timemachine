# Independent architecture review

Reviewed `src/open_timemachine/core.py` on 2026-12-03. Scope: temporal isolation,
determinism, capture identity, and realistic scale. This is a code review,
not a claim about archive authenticity or commercial search quality.

## Sound temporal design

- Select the latest eligible version per URL **before** matching query text.
  Otherwise a superseded matching version could leak stale information.
- Build each FTS index from eligible versions only. BM25 document frequencies
  and document lengths therefore do not depend on future captures.
- Apply frozen membership before version selection. Later backfills and newer
  captures cannot change an explicitly pinned snapshot.
- Normalize timestamps to UTC with microsecond precision and use an inclusive
  cutoff. Date-only inputs deliberately mean midnight, not end of day.
- Include content, metadata, provenance, engine identifier, and SQLite version
  in the appropriate hashes. Sort members and break score ties by URL.

Independent tests in `tests/test_core_review.py` cover these properties,
search/fetch agreement, and metadata conflict rejection.

## Concrete input bugs found

1. `datetime.fromisoformat` normalizes invalid timezone minutes: `+00:60`
   becomes a one-hour offset. Validate offset hours/minutes explicitly before
   parsing. Silent normalization moves the evidence horizon unexpectedly.
2. URL port zero is falsey, so `https://example.com:0/item` initially canonicalized
   to `https://example.com/item`. Preserve explicit zero or reject it; do not
   merge distinct URL identities. Regression tests describe both findings.

Both issues were fixed during review. The independent 14-case regression suite
passed after the changes.

## Trust and reproducibility limits

An importer supplies `captured_at` and provenance. Hashing them proves internal
consistency, not that the page existed at that time. Local JSON imports are
attestations; archive records need independently checkable capture identifiers,
source location, and raw-byte digest. Historical semantic leakage cannot be
measured by checking imported timestamps alone.

Snapshots protect membership through the application API. They are not signed,
externally timestamped, tamper-evident database files. A party able to rewrite
SQLite or cached views can change results. Cache files are reused without
recomputing their contents. Deployment should treat these files as trusted
immutable artifacts or verify them before serving.

Without an explicit snapshot, backfilling an older capture can change a past
query. Pin both corpus snapshot and retrieval implementation for experiments;
`as_of` alone is not a frozen corpus identifier. Re-extracting raw pages with a
new parser creates another provenance boundary and must retain its version.

Returned provenance can contain present-day ingestion timestamps or source
labels. It is useful for audits but should be separated from the evidence fed
to a historical forecasting agent. A current model can also remember outcomes
even when its retrieval is perfectly gated.

## Scaling limits and next steps

The v2 revision now selects capture IDs before loading payloads, shares FTS
views across cutoffs with identical eligible version sets, streams payloads
while building an index, and fetches only matching payloads on warm queries.
It also removes duplicate payload storage from each view. These changes address
the largest avoidable costs identified in the initial review.

Every search still resolves the full eligible ID set. Each distinct version set
requires a full FTS view, with unbounded cache growth and repeated indexed text
across views. These costs make this a single-node reference engine, not a
web-scale replacement.

Bound caches and measure corpus-size, version-count, and cutoff-count growth
before operating at scale. A scalable implementation needs time-aware postings
and cutoff-local ranking statistics, or immutable time partitions with correct
version resolution. Filtering a present-day search index after retrieval would
discard the central temporal guarantee.

## Feasible public-data diagnostic without API keys

The public [Prophet-Arena-Subset-1200 dataset](https://huggingface.co/datasets/prophetarena/Prophet-Arena-Subset-1200)
has a working Hugging Face rows API and 1,200 records. A two-row metadata probe
confirmed `submission_id`, `event_ticker`, `title`, `snapshot_time`, `close_time`,
`market_data`, `market_outcome`, `category`, `markets`, `augmented_title`, `rules`,
and `sources`. Each source has `url`, `title`, `ranking`, `summary`, `source_id`.

Use a frozen multi-question source-summary corpus, query question titles, and
measure retrieval of originally cited URLs. Keep outcomes and market data out
of indexing. Split by event cluster and time; preserve source attribution and
pin the dataset revision and downloaded bytes. Store `snapshot_time` explicitly
as **dataset-attested summary availability**, not independently verified web
capture time. Report conflicts when two records attest different summaries for
the same URL/time; do not silently overwrite them.

This can provide a reproducible public-data retrieval diagnostic with no paid
API. It measures recovery of a dataset's chosen summaries, with incomplete
relevance labels and selection bias. It cannot establish historical raw-page
fidelity, open-web coverage, forecasting improvement, or victory over Time
Machine. Its 2025 dates are also outside current self-serve competitor windows.

The diagnostic was implemented in `scripts/prophet_diagnostic.py` and run on
all 1,200 dataset rows with 100 deterministically selected event-held-out
queries. It indexed 11,862 URL/time summary records; 97 conflicting records
were resolved by documented deterministic ordering and 22 invalid sources were
excluded. Recall@10 was **0.582** (query bootstrap 95% interval 0.522–0.642),
binary citation nDCG@10 **0.613** (0.551–0.674), and 91/100 queries recovered at
least one original citation. All 100 returned results. These are diagnostic
measurements of this implementation, not vendor claims or competitive wins.

Reproduce with `.venv/bin/python scripts/prophet_diagnostic.py`. The pinned
dataset revision, dataset SHA-256, corpus snapshot, query manifest hash,
per-query scores, and limitations are in `benchmarks/prophet-diagnostic.json`.
The source dataset and local indexes remain under ignored `data/prophet/`.
