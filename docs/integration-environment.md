# Local integration environment

This workspace has a real PostgreSQL, Solr, and SeaweedFS stack for backend
integration tests. It uses native Linux x86_64 binaries under ignored
`data/runtime/`; it does not require Docker or sudo and does not alter system
service configuration. This is an isolated development environment, not a
public production deployment.

| Service | Version | Local endpoint |
| --- | --- | --- |
| PostgreSQL | 16.16 | `127.0.0.1:15432`, database/user `timemachine` |
| Solr | 9.11.0 | `http://127.0.0.1:18983/solr/timemachine` |
| SeaweedFS S3 | 4.56 | `http://127.0.0.1:18333`, bucket `open-timemachine` |

Credentials are generated in `.env.integration` with permissions `0600` and
are ignored by Git. It contains `DATABASE_URL`, `SOLR_URL`, `S3_ENDPOINT_URL`,
`S3_BUCKET`, `S3_REGION`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, and distinct generated
`API_KEY`/`ADMIN_API_KEY` values. Never commit this file or print it in logs.

```bash
# First install the project and development dependencies into .venv.
scripts/integration_stack.sh start
scripts/integration_stack.sh status

# Load configuration for backend tests, API, or worker commands.
set -a
source .env.integration
set +a

# Stop only this helper's local services; retained data supports restart.
scripts/integration_stack.sh stop
```

The helper uses a Python 3.11+ virtual environment with the project's Psycopg
and Boto3 dependencies, plus system `curl`, `tar` support through Python, and
Java 11+. Solr's [system requirements](https://solr.apache.org/guide/solr/9_11/deployment-guide/system-requirements.html)
allow Java 11; this workspace has OpenJDK 11.0.27. The Solr heap is 512 MiB.
Seaweed volumes are bounded to sixteen volumes with a 1,024 MiB growth threshold.
Native binaries, downloads, and initial service data occupied approximately
486 MiB after setup. Further indexing/storage consumes additional space.

`start` is idempotent. Downloads are version-pinned and verified against fixed
upstream checksums. It starts Postgres with SCRAM password authentication on
loopback TCP, creates the database and Solr core, starts SeaweedFS with generated
S3 credentials, creates the bucket, and tests real object writes before declaring
readiness. Initial Seaweed leader election and volume registration can take
several seconds. Java and Seaweed use detached sessions so the execution
harness does not terminate them when the setup command exits.

Solr has no authentication in this local configuration and binds only to
loopback. Seaweed's internal master, volume, and filer listeners also bind to
loopback (`19333`, `18080`, `18888`, plus their gRPC ports). Do not expose this
native integration configuration to an external network. The production
deployment configuration is a separate artifact.

Logs live under `data/runtime/logs/`; Solr also writes its standard distribution
logs under `data/runtime/solr-9.11.0-slim/server/logs/`. Postgres data is under
`data/runtime/pgdata/`; Seaweed data is under `data/runtime/seaweed/`.

## Verification performed

On 2026-12-03, both the startup invocation and a subsequent independent
`status` invocation passed:

- An authenticated PostgreSQL connection and `SELECT version()` returned 16.16.
- Solr's system endpoint returned 9.11.0, and core `timemachine` existed.
- Authenticated S3 bucket access and a PUT → GET → byte equality → DELETE
  cycle succeeded against SeaweedFS.
- Git ignore checks and filesystem permissions confirmed the credential file
  is excluded and mode `0600`.

These checks establish real service connectivity. Application ingestion,
snapshot creation, retrieval, and API behavior require the backend integration
tests; infrastructure readiness alone does not establish those properties.

## Small public WARC fixture

```bash
scripts/integration_stack.sh fixture
```

This downloads exact bytes from the [warcio test fixture at pinned commit
`b903680`](https://github.com/webrecorder/warcio/blob/b9036802318d20a2dec8d58e56a8dacb543fa3ef/test/data/example.warc.gz)
into ignored `data/fixtures/warcio-example.warc.gz`, with source metadata beside it.

- Size: 3,816 bytes.
- SHA-256: `5144459799b3bcb894d5143e0d8171c20c591a41733608e8392346e95e0bcf6b`.
- The archive contains one `http://example.com/` response captured at
  `2017-03-06T04:02:06Z`, a revisit at `04:03:48Z`, requests, and WARC metadata.

This is an upstream parser/integration fixture. It provides no evidence of
production corpus coverage, current news coverage, or competitive retrieval
quality. It remains outside committed source files.

## Binary sources

- [Apache Solr 9.11.0 distribution](https://downloads.apache.org/solr/solr/9.11.0/)
  and its SHA-512 manifest.
- [Zonky's PostgreSQL 16.16 binary artifact](https://repo.maven.apache.org/maven2/io/zonky/test/postgres/embedded-postgres-binaries-linux-amd64/16.16.0/)
  and SHA-256 manifest. This is a third-party distribution of PostgreSQL used
  for local tests, not an official PostgreSQL project binary distribution.
- [SeaweedFS 4.56 release](https://github.com/seaweedfs/seaweedfs/releases/tag/4.56),
  using the upstream release asset's SHA-256 digest.
