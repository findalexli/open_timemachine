# open_timemachine

Open-source, auditable point-in-time search over web archives. Independent implementation of the public search/fetch behavior described by BackSearch, Perplexity Time Machine, and Exa Snapshot; no proprietary code or corpus is included.

**Status: research implementation, not a demonstrated competitor victory.** This repository provides archive ingestion, immutable corpus snapshots, temporal retrieval, an HTTP API, and reproducible evaluations. Web-scale coverage and a measured advantage over commercial services remain unproven.

## Run locally

Requires Python 3.11+ with SQLite FTS5; `uv.lock` pins dependencies.

```bash
uv sync --python 3.12 --extra dev
uv run open_timemachine --db data/demo.sqlite import-jsonl examples/captures.jsonl
uv run open_timemachine --db data/demo.sqlite freeze
# Copy the returned snapshot hash into SNAPSHOT:
export SNAPSHOT='<snapshot hash>'
uv run open_timemachine --db data/demo.sqlite search 'election polling' \
  --as-of 2025-01-15 --snapshot "$SNAPSHOT"
uv run open_timemachine --db data/demo.sqlite serve --snapshot "$SNAPSHOT"
```

The bundled examples are **synthetic**, not a historical web corpus. The January query returns the polling capture, not the February result—even though the latter retains a January publication date. Date-only cutoffs mean **00:00:00 UTC**, inclusively; use a timezone-aware timestamp for finer control.

```bash
curl http://127.0.0.1:8000/search \
  -H 'Content-Type: application/json' \
  -d '{"query":"election polling","as_of":"2025-01-15","k":5}'
curl http://127.0.0.1:8000/fetch \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.org/election","as_of":"2025-01-15"}'
```

OpenAPI documentation is at `/docs`. The CLI server requires a frozen snapshot, serves only read operations, and defaults to localhost. It has no authentication or rate limiting; it is a local research service, not a hardened public deployment.

## Import real archives

```bash
uv run open_timemachine --db data/web.sqlite import-warc /path/to/archive.warc.gz
uv run open_timemachine --db data/web.sqlite import-cc \
  --url https://example.com/ --index CC-MAIN-2025-47 --as-of 2025-12-01 --limit 2
uv run open_timemachine --db data/web.sqlite freeze
```

Common Crawl import discovers captures for an **explicit URL and crawl**, downloads the corresponding WARC byte ranges, and validates their timestamps before indexing. Its URL index is not a full-text search engine. Building a useful broad search corpus requires bulk archive ingestion; the bounded URL importer does not supply web-scale coverage. See [ingestion](ingestion.md).

## What is implemented

- Append-only, content-hashed captures in SQLite; conflicting bytes at one URL/time are rejected.
- Frozen corpus manifests and export/import for portable replay, including older backfills.
- Latest eligible version selection **before** matching, so superseded text cannot sneak into results.
- BM25 lexical retrieval over a cutoff-local FTS5 index. Future text cannot affect document-frequency statistics, titles, or snippets. Identical version sets reuse an index.
- Search/fetch with a common cutoff, domain filters, provenance and content hashes; archive misses return no content, never live-page fallback.
- Streaming WARC and JSONL import, plus bounded Common Crawl range ingestion.
- Evaluation adapters for open_timemachine, Perplexity Time Machine, Exa Snapshot and BackSearch; raw response artifacts, coverage and failure accounting, relevance metrics, explicit unknown judgments, and paired bootstrap comparisons.

This is an independent implementation from documented behavior, not recovered proprietary internals. [BackSearch](https://www.gr.inc/releases/introducing-backsearch), [Time Machine](https://docs.perplexity.ai/docs/search/time-machine), and [Exa Snapshot](https://exa.ai/docs/search/snapshot) describe similar historical retrieval interfaces; their corpora, ranking implementations and trained models are not included here.

## Evaluation and the path to beating a competitor

```bash
uv run pytest -q
uv run ruff check .
uv run python -m open_timemachine.evaluate \
  --provider local --db data/demo.sqlite --snapshot "$SNAPSHOT" \
  --queries examples/queries.jsonl --output data/demo-eval --k 5
```

That example checks plumbing on synthetic data. It is **not** a competitive benchmark. See [evaluation commands and schemas](evaluation.md) and [benchmark research](benchmark-research.md) for actual constraints.

The inspected Perplexity announcement does not link the query sets, exact cutoffs or judge configuration needed to reproduce its scores. A fair independent comparison must use the same held-out queries, cutoffs and budgets across services, and jointly measure evidence relevance, coverage and semantic leakage. Capture-time checks alone cannot establish semantic safety. A service that returns nothing must not win on leakage.

No competitor requests have been run here. They require API credentials, billing/access, and eligible historical windows. A claim of superiority requires those paired runs and confidence intervals—not a comparison between our fixture score and their published percentage.

## Design limits

This is a single-node lexical reference engine. Cutoff resolution still enumerates eligible IDs, and each distinct version set builds a materialized index; cache growth needs operational management. It has no learned semantic retrieval, cross-encoder reranker, distributed ingestion or broad hosted corpus. Index formats and SQLite versions are part of replay identity. See the [independent architecture review](architecture-review.md).

Capture hashes establish identity, **not proof of historical existence**. Imported timestamps are source attestations. Public WARC references make provenance auditable, but malicious or incorrect archives remain possible. Do not substitute capture times for missing publication dates, and do not feed audit-only ingestion metadata to a forecasting model as historical evidence. A model can also remember outcomes from training regardless of retrieval cutoffs.

The practical next steps are: build a licensed, independently auditable corpus for a defined domain/time window; establish held-out event-cluster splits; measure lexical retrieval; test semantic/reranking improvements under fixed budgets; and run blinded full-page leakage review alongside coverage and downstream forecasting. Expand scope only after measured gains.

## License

Code is Apache-2.0; see [LICENSE](../LICENSE). Third-party pages and datasets retain their own licenses and terms. This license does not grant redistribution rights over archived web content.

## Measured public-data diagnostic

A revision-pinned run over [Prophet-Arena-Subset-1200](https://huggingface.co/datasets/prophetarena/Prophet-Arena-Subset-1200) indexed 11,862 URL/time **source summaries** from 1,200 rows and evaluated 100 fixed event-selected queries:

| Metric | Observed value | 95% query-bootstrap interval |
| --- | ---: | ---: |
| Cited-URL recall@10 | 0.582 | 0.522–0.642 |
| Binary citation nDCG@10 | 0.613 | 0.551–0.674 |
| Queries recovering at least one cited URL | 91/100 | — |

[Full report with hashes and per-query measurements](../benchmarks/prophet-diagnostic.json). Reproduce with:

```bash
uv run python scripts/prophet_diagnostic.py --output data/prophet-rerun.json
```

This downloads approximately 9 MB and builds local indexes using roughly 0.5 GB in the measured run. The corpus includes the evaluation questions' curated sources; that selection bias makes this a source-summary retrieval diagnostic, **not an open-web or historical-fidelity benchmark**. Availability times are dataset attestations, not verified raw-page capture dates. No ranking tuning or competitor calls were performed. The report discloses conflicting records, missing sources, incomplete relevance labels, and all other limitations.

## Existing open-source systems

See [the OSS landscape and public-data research plan](open-source-landscape.md) for SolrWayback, pywb, Arquivo.pt and ArchiveBox. The current scope is public-data work only. None of these systems has yet been benchmarked against this implementation; no SOTA claim is established.
