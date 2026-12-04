"""Network service backed by PostgreSQL, Solr and S3, not the SQLite reference engine."""

from __future__ import annotations

import logging
import secrets
import time
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .config import Settings
from .core import timestamp

log = logging.getLogger(__name__)


class Search(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: Annotated[str, Field(min_length=1, max_length=2000)]
    as_of: str
    k: Annotated[int, Field(ge=1, le=100, strict=True)] = 10
    allowed_domains: Annotated[list[str], Field(max_length=100)] | None = None
    blocked_domains: Annotated[list[str], Field(max_length=100)] | None = None


class Fetch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: Annotated[str, Field(min_length=1, max_length=8192)]
    as_of: str
    capture_id: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | None = None


class Ingest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    warc_path: Annotated[str, Field(min_length=1, max_length=2048)]


class BodyLimit:
    """Bound both Content-Length and chunked requests before JSON parsing."""

    def __init__(self, app, limit):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        size, chunks = 0, []
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            size += len(message.get("body", b""))
            if size > self.limit:
                return await JSONResponse({"detail": "request body too large"}, 413)(scope, receive, send)
            chunks.append(message)
            if not message.get("more_body", False):
                break
        iterator = iter(chunks)

        async def replay():
            return next(iterator, {"type": "http.disconnect"})

        await self.app(scope, replay, send)


def create_app(settings=None, backend=None, queue=None):
    settings = settings or Settings.from_env()
    settings.validate_service_keys()
    if backend is None:
        from .backend import Backend

        backend = Backend(settings)
    if queue is None:
        from .jobs import JobQueue

        queue = JobQueue(settings)
    registry = CollectorRegistry()
    requests = Counter("otm_http_requests", "HTTP requests", ["route", "status"], registry=registry)
    duration = Histogram("otm_http_seconds", "Request duration", ["route"], registry=registry)

    @asynccontextmanager
    async def lifespan(app):
        yield
        await run_in_threadpool(backend.close)
        if hasattr(queue, "close"):
            await run_in_threadpool(queue.close)

    app = FastAPI(
        title="open_timemachine",
        version="0.2.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(BodyLimit, limit=settings.max_request_bytes)

    def reader(x_api_key: str = Header(default="")):
        if not (
            secrets.compare_digest(x_api_key.encode(), settings.api_key.encode())
            or secrets.compare_digest(x_api_key.encode(), settings.admin_api_key.encode())
        ):
            raise HTTPException(401, "invalid API key")

    def admin(x_api_key: str = Header(default="")):
        if not secrets.compare_digest(x_api_key.encode(), settings.admin_api_key.encode()):
            raise HTTPException(403, "admin API key required")

    @app.middleware("http")
    async def instrumentation(request: Request, call_next):
        started = time.monotonic()
        try:
            response = await call_next(request)
        except Exception as exc:
            # Handle before ServerErrorMiddleware so Uvicorn cannot log a raw
            # dependency exception containing connection credentials.
            log.error("dependency failure: %s", type(exc).__name__)
            response = JSONResponse({"detail": "backend unavailable"}, 503)
        route = request.scope.get("route")
        label = route.path if route else "unmatched"
        requests.labels(label, str(response.status_code)).inc()
        duration.labels(label).observe(time.monotonic() - started)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(ValueError)
    async def bad_request(request, exc):
        return JSONResponse({"detail": str(exc)}, 422)

    @app.get("/health/live")
    def live():
        return {"status": "ok"}

    @app.get("/health/ready", dependencies=[Depends(reader)])
    def ready():
        health = backend.health()
        # Backend reports boolean health values per dependency.
        healthy = all(v is True or v == "ok" for v in health.values())
        return JSONResponse(
            {"status": "ready" if healthy else "unavailable", "dependencies": health}, 200 if healthy else 503
        )

    @app.post("/search", dependencies=[Depends(reader)])
    def search(body: Search):
        timestamp(body.as_of)
        return backend.search(**body.model_dump())

    @app.post("/fetch", dependencies=[Depends(reader)])
    def fetch(body: Fetch):
        timestamp(body.as_of)
        page = (
            backend.fetch_capture(body.capture_id, body.url, body.as_of)
            if body.capture_id
            else backend.fetch(body.url, body.as_of)
        )
        if page is None:
            raise HTTPException(404, "no capture at or before cutoff")
        return page

    @app.get("/coverage", dependencies=[Depends(reader)])
    def coverage():
        return backend.stats()

    @app.post("/admin/ingest", status_code=202, dependencies=[Depends(admin)])
    def ingest(body: Ingest):
        return queue.enqueue(body.warc_path)

    @app.get("/admin/jobs/{job_id}", dependencies=[Depends(admin)])
    def job(job_id: str):
        from uuid import UUID

        UUID(job_id)
        result = queue.get(job_id)
        if result is None:
            raise HTTPException(404, "unknown job")
        return result

    @app.post("/admin/jobs/{job_id}/retry", dependencies=[Depends(admin)])
    def retry_job(job_id: str):
        from uuid import UUID

        UUID(job_id)
        result = queue.retry_failed(job_id)
        if result is None:
            raise HTTPException(404, "unknown job")
        return result

    @app.get("/metrics", dependencies=[Depends(admin)])
    def metrics():
        return Response(generate_latest(registry), media_type="text/plain; version=0.0.4")

    @app.get("/openapi.json", dependencies=[Depends(reader)])
    def schema():
        return app.openapi()

    return app
