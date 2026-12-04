# Importing historical evidence

Open Time Machine imports archived responses into its local index. It never downloads the
current version of a page to replace missing historical evidence. Search only
covers records you have imported; this package does not include a web-scale corpus.

## JSONL

Each line represents one capture:

```json
{"url":"https://example.org/article","captured_at":"2025-07-01T12:00:00Z","title":"Polls remain open","text":"The polls remain open.","published_at":"2025-07-01T09:00:00Z","source":"my_archive","provenance":{"collection":"example"}}
```

`url`, `captured_at`, and nonempty `text` are required. `published_at` is optional;
it is never inferred from the capture time. Dates mean midnight UTC; timestamps
must include a timezone. The importer records the input file SHA-256 and line
number. You are responsible for the authenticity of the supplied capture dates.

Open Time Machine's own JSONL exports additionally contain `id` and `content_sha256`.
When those fields are present, the importer verifies both hashes and preserves
the original provenance, rather than recording the transport file as new
evidence. Export/import therefore reproduces capture IDs and frozen corpus
manifests. Modified records with stale hashes are rejected.

```python
from open_timemachine.core import Archive
from open_timemachine.ingest import import_jsonl, import_warc, import_common_crawl

archive = Archive("archive.sqlite")
print(import_jsonl(archive, "captures.jsonl"))
print(import_warc(archive, "collection.warc.gz"))
```

## WARC

The WARC importer streams `.warc` and `.warc.gz` files. Successful HTTP response
records containing HTML, XHTML, or plain text are supported. It uses `WARC-Date`
as the capture time and `WARC-Target-URI` as the URL. Records without a usable
capture timestamp, explicitly truncated responses, and empty extraction results
are rejected. Non-success responses, binary files, metadata, request and revisit
records are skipped. Revisit resolution, PDF extraction and JavaScript rendering
are not implemented.

HTML extraction removes scripts, styles and the document head. The title and
publication-date metadata come from that same archived payload. Publication dates
are self-reported evidence; they do not establish the historical cutoff. Missing
or unparseable publication metadata stays null. Extraction is deliberately simple
and can retain navigation or footer text.

Extractor `open_timemachine-html-v3-explicit-web-encoding` decodes bytes before
passing Unicode to BeautifulSoup. Encoding precedence is a UTF-8/UTF-16 BOM,
recognized archived HTTP charset, a recognized HTML metadata declaration in the
first 1,024 bytes, then UTF-8 with replacement for invalid bytes. The pinned
[`webencodings`](https://pythonhosted.org/webencodings/) package supplies WHATWG
encoding labels and BOM handling, including `iso-8859-1` → Windows-1252 and
`gb2312` → GBK. HTML metadata declaring UTF-16 without a BOM uses UTF-8. NUL and
surrogate code points in extracted text/title become U+FFFD. Provenance records
the selected `decoded_encoding`, extractor version and unchanged raw payload
hash. No probabilistic charset detector is called, so installing optional Python
packages cannot silently switch decoding decisions. Pin the Python runtime and
the lockfile as well; parser upgrades still require a new extraction version.

This policy deliberately loses some characters on legacy pages without usable
encoding declarations. It does not guess an encoding from today's tools or pages.

### Migrating an existing mixed-extractor corpus

Older v1/v2 captures may have been decoded differently, and v1 could retain NUL
characters. Reimporting their raw bytes with v3 can correctly produce different
text and therefore an immutable-capture conflict. Do not overwrite those records
or interpret these conflicts as different web captures.

Build a fresh PostgreSQL database and a fresh Solr core using the same pinned v3
runtime. Replay preserved raw WARC objects into the new database; the existing
content-addressed S3 bucket can be shared because new extracted payloads receive
new object IDs and raw WARC keys remain unchanged. Verify replay of the same
shards produces no content conflicts, compare capture/rejection counts and
temporal invariants, and then explicitly switch the service to the new database
and Solr core. Keep the old database/core for inspection and rollback. Rebuilding
a clean corpus is an operator action; importing never performs this migration
automatically.

Decoded payloads are bounded to 8 MiB per record. Provenance includes the input
file hash, record ordinal, payload hash, record ID, advertised WARC payload digest,
and extractor version. The advertised WARC digest is retained as metadata; this
importer does not currently verify that digest independently.

## Common Crawl seed import

The public [Common Crawl CDX service](https://index.commoncrawl.org/) searches URL
captures, not article text. For a known URL and one explicitly named crawl:

```python
print(import_common_crawl(
    archive,
    url="https://example.org/article",
    index="CC-MAIN-2025-30",
    as_of="2025-07-31T00:00:00Z",
    limit=5,
))
```

This makes a bounded exact-URL query, then requests compressed WARC byte ranges
from `data.commoncrawl.org`. Results without an eligible capture remain absent.
Only the two fixed Common Crawl hosts are contacted; redirects are refused. The
CDX timestamp, target URL, WARC timestamp, byte range and response length are
checked before insertion. Records after the cutoff are rejected, including
subsecond differences invisible in CDX's whole-second timestamp. Each capture
retains its archive object URL, byte offset, length and downloaded-record SHA-256.

`limit` must be 1–100. Index responses are bounded to 2 MiB and compressed records
to 16 MiB. Requests run sequentially with a 30-second timeout; rate limits and
network errors propagate, so operators can back off instead of silently losing
coverage. A CDX HTTP 404 is treated as no captures; this can also indicate an
unknown crawl identifier. Other HTTP errors are not converted into empty results.

Use the [Common Crawl columnar index](https://commoncrawl.org/columnar-index) and
bulk WARC processing for large collections; do not issue massive wildcard queries
against the public CDX service. Common Crawl documents its data access and formats
in [Getting Started](https://commoncrawl.org/get-started).

## Audit and failure semantics

Import functions report `imported`, `skipped`, `rejected`, and up to 100 individual
errors. `imported` counts successful insertion calls, including idempotent repeats
accepted by the underlying archive. Local record validation errors are reported
and processing continues. Unreadable files or structurally corrupt WARC streams
can raise exceptions. Common Crawl network errors or evidence mismatches raise
exceptions. Imports are incremental, so records accepted before an error remain
in the archive. Run into a fresh database when atomic batch acceptance is needed.

Hashes identify bytes and help detect later changes. They do not prove when bytes
were captured, and this importer does not treat arbitrary WARC/JSONL timestamps
as independently attested facts. Keep the original source archives, control who
can ingest data, and freeze the resulting corpus before evaluation. Content rights
remain with the original publishers; the source code license does not relicense
downloaded web content.
