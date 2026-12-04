"""Explicit environment configuration shared by the service and workers."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    solr_url: str
    s3_endpoint_url: str
    s3_access_key: str = field(repr=False)
    s3_secret_key: str = field(repr=False)
    s3_bucket: str = "open-timemachine"
    s3_region: str = "us-east-1"
    api_key: str = field(default="", repr=False)
    admin_api_key: str = field(default="", repr=False)
    worker_poll_seconds: float = 2
    max_warc_bytes: int = 2 * 1024 * 1024 * 1024
    worker_lease_seconds: int = 300
    max_request_bytes: int = 16384

    def __post_init__(self):
        if not self.database_url.startswith(("postgresql://", "postgres://")):
            raise ValueError("DATABASE_URL must be a PostgreSQL URL")
        for name in ("solr_url", "s3_endpoint_url"):
            url = urlsplit(getattr(self, name))
            if url.scheme not in {"http", "https"} or not url.hostname:
                raise ValueError(f"{name} must be an HTTP(S) endpoint")
        if not self.s3_access_key or not self.s3_secret_key:
            raise ValueError("S3 credentials are required")
        if self.worker_lease_seconds < 30 or self.worker_poll_seconds <= 0 or self.max_warc_bytes <= 0:
            raise ValueError("invalid worker limits")

    def validate_service_keys(self):
        if len(self.api_key) < 32 or len(self.admin_api_key) < 32 or self.api_key == self.admin_api_key:
            raise ValueError("API_KEY and ADMIN_API_KEY must be distinct secrets of at least 32 characters")

    @classmethod
    def from_env(cls):
        required = ("DATABASE_URL", "SOLR_URL", "S3_ENDPOINT_URL", "S3_ACCESS_KEY", "S3_SECRET_KEY")
        missing = [name for name in required if not os.environ.get(name)]
        if missing:
            raise ValueError("missing configuration: " + ", ".join(missing))
        return cls(
            database_url=os.environ["DATABASE_URL"],
            solr_url=os.environ["SOLR_URL"].rstrip("/"),
            s3_endpoint_url=os.environ["S3_ENDPOINT_URL"],
            s3_access_key=os.environ["S3_ACCESS_KEY"],
            s3_secret_key=os.environ["S3_SECRET_KEY"],
            s3_bucket=os.getenv("S3_BUCKET", "open-timemachine"),
            s3_region=os.getenv("S3_REGION", "us-east-1"),
            api_key=os.getenv("API_KEY", ""),
            admin_api_key=os.getenv("ADMIN_API_KEY", ""),
            worker_poll_seconds=float(os.getenv("WORKER_POLL_SECONDS", "2")),
            worker_lease_seconds=int(os.getenv("WORKER_LEASE_SECONDS", "300")),
            max_warc_bytes=int(os.getenv("MAX_WARC_BYTES", str(2 * 1024**3))),
        )
