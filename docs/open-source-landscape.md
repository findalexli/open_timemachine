# Open-source landscape and public-data strategy

Researched 2026-12-03. Project name: `open_timemachine`. Work is restricted to public data; no commercial API calls are required or authorized by this research plan.

| Project | Verified scope | Relevance to this project |
| --- | --- | --- |
| [SolrWayback](https://github.com/netarchivesuite/solrwayback) | Full-text search and replay of ARC/WARC collections using Solr | Closest established self-hosted search baseline; investigate reusing its ingestion rather than rebuilding archive infrastructure |
| [Web Archive Discovery](https://github.com/ukwa/webarchive-discovery) | WARC indexing tooling; repository says warc-indexer support has moved to NetArchiveSuite | Useful indexing lineage, but use the maintained implementation and verify versions |
| [pywb](https://github.com/webrecorder/pywb) | Python toolkit for web archive recording and replay | Useful capture/replay infrastructure; not evidence of a comparable forecasting search benchmark |
| [Arquivo.pt technologies](https://github.com/arquivo/pwa-technologies) | Historical information retrieval with full-text, date, phrase and URL search | Relevant open implementation and research lineage; repository coverage figures are historical, not current service guarantees |
| [ArchiveBox](https://github.com/ArchiveBox/ArchiveBox) | Self-hosted archiving of URLs into multiple formats | Useful collection building; collecting today cannot manufacture historical evidence |

These are existing open-source building blocks, not proof that a complete frozen-web agent service with published SOTA scores already exists. No exhaustive absence claim is warranted. The projects were researched, not installed or benchmarked in this pass. A date filter alone does not establish cutoff-local ranking statistics or latest-version-before-matching semantics; those properties need testing per configuration.

## Could we beat the state of the art?

Possibly on a defined public task; there is currently no evidence that we do. A broad commercial-service claim is unsupported without equivalent corpora, query sets and measured runs. Our existing source-summary experiment is a baseline, not a SOTA leaderboard entry. Its corpus contains evaluation questions' selected sources, and their timestamps attest summary availability rather than independently verified capture time.

The defensible public-only route is:

1. Define a bounded task with public raw archives and independent relevance labels. Use the same WARC bytes for every system, not a corpus chosen around our successes.
2. Separate collection/indexing quality from ranking quality. Compare SolrWayback/Solr BM25 against our cutoff-local BM25 on exactly the same eligible URL versions. Pin versions, index settings and extraction.
3. Reserve unseen event clusters and a later time period. Existing 100-query diagnostic results are now observed; do not tune on them and continue calling them untouched holdout.
4. Develop hybrid lexical/dense retrieval and reranking on development data. Record model training cutoffs: pretrained representations can themselves carry hindsight. Include lexical-only ablations.
5. Score nDCG/recall alongside archived fetch success, empty/error rates, latency, index size and independently reviewed temporal leakage. Publish paired confidence intervals and raw result hashes.
6. Claim only a measured improvement over named baselines on that frozen benchmark. It would not imply beating Perplexity, Exa, or all historical-search systems.

Recommendation: reuse archive tooling where practical and focus new work on temporal retrieval correctness plus a genuinely reproducible public benchmark. Archive coverage, relevance labels and a trustworthy evaluation are presently larger gaps than API implementation.
