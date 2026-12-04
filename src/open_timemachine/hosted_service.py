"""Lightweight /search and /fetch API using hosted archives, with no database."""

from __future__ import annotations

import logging
import os
import secrets
import threading
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .hosted import ArchiveError, ArchiveHTTP, HostedArchives
from .service import BodyLimit

log = logging.getLogger(__name__)


class Search(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: Annotated[str, Field(min_length=1, max_length=2000)]
    as_of: str
    k: Annotated[int, Field(ge=1, le=10, strict=True)] = 5
    allowed_domains: Annotated[list[str], Field(max_length=100)] | None = None
    blocked_domains: Annotated[list[str], Field(max_length=100)] | None = None


class Fetch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: Annotated[str, Field(min_length=1, max_length=2000)]
    as_of: str
    capture_id: Annotated[str, Field(min_length=1, max_length=8192)] | None = None


def create_app(*, api_key=None, backend=None):
    key = api_key if api_key is not None else os.environ.get("API_KEY", "")
    if len(key) < 32:
        raise ValueError("API_KEY must contain at least 32 characters")
    http = None
    if backend is None and os.getenv("ARCHIVE_CURL"):
        import httpx

        from .curl_transport import CurlTransport

        http = ArchiveHTTP(httpx.Client(transport=CurlTransport(os.environ["ARCHIVE_CURL"])))
    backend = backend or HostedArchives(
        os.getenv("CITATION_SIGNING_KEY", key),
        http=http,
        timeout=float(os.getenv("ARCHIVE_REQUEST_TIMEOUT", "60")),
        cc_collections=int(os.getenv("CC_COLLECTIONS_LIMIT", "3")),
    )
    active = threading.BoundedSemaphore(4)

    @asynccontextmanager
    async def lifespan(app):
        yield
        backend.close()

    app = FastAPI(
        title="open_timemachine hosted archives",
        version="0.3.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(BodyLimit, limit=16384)

    def authorize(x_api_key: str = Header(default="")):
        if not secrets.compare_digest(x_api_key.encode(), key.encode()):
            raise HTTPException(401, "invalid API key")

    def capacity():
        if not active.acquire(blocking=False):
            raise HTTPException(429, "too many archive requests", headers={"Retry-After": "2"})
        try:
            yield
        finally:
            active.release()

    @app.middleware("http")
    async def errors(request: Request, call_next):
        try:
            response = await call_next(request)
        except Exception as exc:
            log.error("hosted archive failure: %s", type(exc).__name__)
            response = JSONResponse({"detail": "archive service unavailable"}, status_code=503)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(ArchiveError)
    async def unavailable(request, exc):
        status = 409 if exc.code == "cited_capture_changed" else 503
        return JSONResponse(
            {"detail": {"error": exc.code, "upstream_status": exc.status}}, status_code=status
        )

    @app.get("/health/live")
    def live():
        return {"status": "ok", "mode": "hosted", "persistent_capture_storage": False}

    @app.get("/health/ready", dependencies=[Depends(authorize)])
    def ready():
        return {"status": "ready", "mode": "hosted", "provider_availability": "checked per request"}

    @app.get("/coverage", dependencies=[Depends(authorize)])
    def coverage():
        return {
            "mode": "hosted",
            "local_captures": 0,
            "persistent_capture_storage": False,
            "keyword_search": ["arquivo"],
            "url_resolution": ["arquivo", "wayback", "commoncrawl"],
            "exhaustive": False,
            "upstream_coverage": "provider dependent; not locally counted",
        }

    @app.get("/openapi.json", dependencies=[Depends(authorize)])
    def schema():
        return app.openapi()

    @app.post("/search", dependencies=[Depends(authorize), Depends(capacity)])
    def search(body: Search):
        result = backend.search(**body.model_dump())
        if not result["hits"] and any(p["status"] == "unavailable" for p in result["providers"]):
            return JSONResponse(result, status_code=503)
        return result

    @app.post("/fetch", dependencies=[Depends(authorize), Depends(capacity)])
    def fetch(body: Fetch):
        result = backend.fetch(**body.model_dump())
        if result.get("missing"):
            return JSONResponse(
                {"detail": "no verified capture within bounded archive lookup", **result},
                status_code=503 if result["incomplete"] else 404,
            )
        return result

    return app
