#!/usr/bin/env python3
"""Exercise pg_dump/pg_restore against a new isolated database.

Run with service environment loaded, for example:
    set -a; source .env.integration; set +a
    uv run python scripts/verify_metadata_restore.py

Requires PostgreSQL client tools of the server's major version (or newer).
PG_BIN_DIR can select an installation. Backups remain private under data/backups;
the isolated restore database remains for inspection and explicit cleanup.
This validates metadata recovery against the ORIGINAL S3 bucket, not an offsite
S3 restore or complete disaster recovery of workers, roles, secrets, or Solr.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from open_timemachine.backend import Backend
from open_timemachine.config import Settings
from open_timemachine.core import stable_json

ROOT = Path(__file__).resolve().parents[1]


def private_write(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        output.write(text)
    path.chmod(0o600)


def tools_directory() -> Path:
    candidates = [
        Path(os.environ["PG_BIN_DIR"]) if os.environ.get("PG_BIN_DIR") else None,
        ROOT / "data/runtime/postgres/bin",
        ROOT / "data/runtime/postgresql-client/usr/lib/postgresql/16/bin",
        Path(shutil.which("pg_dump")).parent if shutil.which("pg_dump") else None,
    ]
    for candidate in candidates:
        if candidate and all((candidate / tool).is_file() for tool in ("pg_dump", "pg_restore")):
            return candidate.resolve()
    raise RuntimeError("install official PostgreSQL pg_dump/pg_restore clients or set PG_BIN_DIR")


def client_environment(conninfo: str, database: str | None = None) -> dict[str, str]:
    """Credentials go in the child environment, never in command arguments."""
    values = conninfo_to_dict(conninfo)
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    mapping = {
        "host": "PGHOST", "hostaddr": "PGHOSTADDR", "port": "PGPORT", "user": "PGUSER",
        "password": "PGPASSWORD", "dbname": "PGDATABASE", "sslmode": "PGSSLMODE",
        "sslrootcert": "PGSSLROOTCERT", "sslcert": "PGSSLCERT", "sslkey": "PGSSLKEY",
        "connect_timeout": "PGCONNECT_TIMEOUT", "options": "PGOPTIONS",
    }
    for name, value in values.items():
        if name in mapping:
            environment[mapping[name]] = value
        elif name not in {"application_name"}:
            raise ValueError(f"unsupported PostgreSQL connection option for this validation: {name}")
    if database:
        environment["PGDATABASE"] = database
    environment["PGCONNECT_TIMEOUT"] = "10"
    environment["PGAPPNAME"] = "open-timemachine-restore-validation"
    # The optional PGDG client extraction uses the integration bundle's libpq.
    local_lib = ROOT / "data/runtime/postgres/lib"
    extracted_clients = ROOT / "data/runtime/postgresql-client/usr/lib/postgresql/16/bin"
    if local_lib.is_dir() and tools_directory() == extracted_clients.resolve():
        environment["LD_LIBRARY_PATH"] = str(local_lib) + (
            ":" + environment["LD_LIBRARY_PATH"] if environment.get("LD_LIBRARY_PATH") else ""
        )
    return environment


def run_tool(command: list[str], environment: dict[str, str], log: Path, deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("metadata restore validation time budget exhausted")
    descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        result = subprocess.run(command, env=environment, stdout=output, stderr=output, timeout=remaining)
    if result.returncode:
        raise RuntimeError(f"{Path(command[0]).name} failed; inspect private log {log}")


def metadata_manifest(connection) -> dict:
    """Hash both tables from one database snapshot, including derived intervals."""
    fingerprints = {}
    counts = {}
    for table, order in (("otm_captures", "id"), ("otm_index_outbox", "url")):
        fingerprint = hashlib.sha256()
        count = 0
        query = sql.SQL("SELECT * FROM {} ORDER BY {}").format(sql.Identifier(table), sql.Identifier(order))
        with connection.cursor(name="restore_manifest_" + uuid.uuid4().hex, row_factory=dict_row) as cursor:
            cursor.execute(query)
            for row in cursor:
                row = {key: value.isoformat() if isinstance(value, datetime) else value for key, value in row.items()}
                fingerprint.update(stable_json(row).encode() + b"\n")
                count += 1
        fingerprints[table] = fingerprint.hexdigest()
        counts[table] = count
    interval_violations = connection.execute("""
        SELECT count(*) AS count FROM (
            SELECT valid_to_us,
                lead(captured_us,1,9223372036854775807) OVER
                    (PARTITION BY url ORDER BY captured_us) AS expected_valid_to_us
            FROM otm_captures
        ) intervals WHERE valid_to_us <> expected_valid_to_us
    """).fetchone()["count"]
    return {"row_counts": counts, "table_sha256": fingerprints, "interval_violations": interval_violations}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample-size", type=int, default=32)
    parser.add_argument("--timeout-seconds", type=int, default=120)
    parser.add_argument("--output", type=Path, default=ROOT / "benchmarks/restore-validation.json")
    args = parser.parse_args()
    if not 1 <= args.sample_size <= 1000 or not 10 <= args.timeout_seconds <= 3600:
        parser.error("sample-size must be 1–1000 and timeout-seconds must be 10–3600")
    started = time.monotonic()
    deadline = started + args.timeout_seconds
    settings = Settings.from_env()
    binaries = tools_directory()
    environment = client_environment(settings.database_url)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    restore_database = "otm_restore_" + stamp.lower() + "_" + uuid.uuid4().hex[:8]
    backup_dir = ROOT / "data/backups" / restore_database
    backup_dir.mkdir(parents=True, mode=0o700)
    backup_dir.chmod(0o700)
    archive_path = backup_dir / "metadata.dump"
    dependencies_path = backup_dir / "schema-dependencies.sql"
    backend = Backend(settings)
    report = {
        "format": "open-timemachine-metadata-restore-v1",
        "status": "failed",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "restore_database": restore_database,
        "backup_directory": str(backup_dir.relative_to(ROOT)),
        "live_database_modified": False,
        "scope": "Two metadata tables and their trigger function; original S3 bucket remains in use.",
        "limitations": [
            "No S3 offsite backup or S3 restoration was tested.",
            "Solr, worker queue, database roles, credentials and deployment configuration are outside this backup.",
            "This local restore exercise is not disaster-recovery certification.",
        ],
        "cleanup_sql": f'DROP DATABASE "{restore_database}";',
    }
    try:
        versions = {}
        for tool in ("pg_dump", "pg_restore"):
            versions[tool] = subprocess.check_output(
                [str(binaries / tool), "--version"], env=environment, text=True, timeout=10
            ).strip()
        report["tools"] = versions
        with psycopg.connect(settings.database_url, row_factory=dict_row) as source:
            source.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            source.execute("SET LOCAL statement_timeout='60s'")
            source.execute("SET LOCAL timezone='UTC'")
            snapshot = source.execute("SELECT pg_export_snapshot() AS snapshot").fetchone()["snapshot"]
            original = metadata_manifest(source)
            if original["interval_violations"]:
                raise ValueError("source snapshot contains invalid temporal intervals")
            # pg_dump --table does not include dependencies such as trigger
            # functions. Save this explicit dependency from the SAME snapshot.
            function = source.execute(
                "SELECT pg_get_functiondef('public.otm_protect_capture()'::regprocedure) AS definition"
            ).fetchone()["definition"]
            private_write(dependencies_path, function + "\n")
            run_tool([
                str(binaries / "pg_dump"), "--format=custom", "--no-owner", "--no-privileges",
                "--table=public.otm_captures", "--table=public.otm_index_outbox",
                "--snapshot=" + snapshot, "--file=" + str(archive_path),
            ], environment, backup_dir / "pg_dump.log", deadline)
        archive_path.chmod(0o600)
        report["source_snapshot"] = original
        report["dump_sha256"] = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        report["dump_bytes"] = archive_path.stat().st_size
        report["schema_dependency_sha256"] = hashlib.sha256(dependencies_path.read_bytes()).hexdigest()
        # This creates a new database only. Never use --clean or restore into the
        # source database; generated identifiers are quoted by psycopg.
        with psycopg.connect(settings.database_url, autocommit=True) as admin:
            admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(restore_database)))
        target_info = make_conninfo(settings.database_url, dbname=restore_database)
        with psycopg.connect(target_info) as target:
            target.execute(function)
        run_tool([
            str(binaries / "pg_restore"), "--dbname=" + restore_database,
            "--no-owner", "--no-privileges", "--exit-on-error", "--single-transaction", str(archive_path),
        ], client_environment(settings.database_url, restore_database), backup_dir / "pg_restore.log", deadline)
        with psycopg.connect(target_info, row_factory=dict_row) as target:
            target.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            target.execute("SET LOCAL timezone='UTC'")
            restored = metadata_manifest(target)
            if restored != original:
                raise ValueError("restored metadata differs from the source exported snapshot")
            references = target.execute("SELECT id,metadata,object_key FROM otm_captures ORDER BY id").fetchall()
        report["restored_snapshot"] = restored

        def check_reference(row):
            if time.monotonic() >= deadline:
                raise TimeoutError("S3 reference verification time budget exhausted")
            response = backend.s3.head_object(Bucket=backend.bucket, Key=row["object_key"])
            if response.get("ContentLength", 0) <= 0:
                raise ValueError("referenced S3 object is empty")
            return row["id"]

        with ThreadPoolExecutor(max_workers=8) as executor:
            checked = list(executor.map(check_reference, references))
        sample = references[:args.sample_size]
        for row in sample:
            if time.monotonic() >= deadline:
                raise TimeoutError("S3 hash verification time budget exhausted")
            backend._object(row)  # Verifies capture identity, text hash, and PG metadata.
        report["s3_validation"] = {
            "referenced_objects": len(references), "head_requests_succeeded": len(checked),
            "full_payload_hashes_verified": len(sample),
            "sample_method": "First capture IDs in SHA-256 lexical order; deterministic, not a complete payload audit.",
            "sample_capture_ids": [row["id"] for row in sample],
            "original_bucket_used": True,
        }
        report["status"] = "passed"
    except Exception as error:
        report["error_type"] = type(error).__name__
        # Detailed tool diagnostics remain in private logs; never print a
        # connection string, password, SQL content, or original page metadata.
        print("Restore verification failed: " + type(error).__name__ + "; see private backup logs.")
    finally:
        backend.close()
        report["elapsed_seconds"] = round(time.monotonic() - started, 3)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(str(args.output))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
