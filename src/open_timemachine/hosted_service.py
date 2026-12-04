"""Lightweight /search and /fetch API using hosted archives, with no database."""

from __future__ import annotations

import logging
import os
import secrets
import threading
import uuid
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .hosted import ArchiveError, ArchiveHTTP, HostedArchives
from .perplexity_compat import (
    CONTRACT,
    CompatibilityError,
    ContextRequest,
    PerplexityCompatibility,
    SearchRequest,
    error_body,
)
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
    keenable = None
    if backend is None and os.getenv("ARCHIVE_CURL"):
        import httpx

        from .curl_transport import CurlTransport

        http = ArchiveHTTP(httpx.Client(transport=CurlTransport(os.environ["ARCHIVE_CURL"])))
    if backend is None and os.getenv("KEENABLE_TIME_MACHINE") == "1":
        from .keenable import KeenableTimeMachine

        keenable = KeenableTimeMachine(
            os.getenv("KEENABLE_API_KEY", ""),
            client=http.client if http else None,
            request_limit=int(os.getenv("KEENABLE_REQUEST_LIMIT", "100")),
        )
    backend = backend or HostedArchives(
        os.getenv("CITATION_SIGNING_KEY", key),
        http=http,
        timeout=float(os.getenv("ARCHIVE_REQUEST_TIMEOUT", "60")),
        cc_collections=int(os.getenv("CC_COLLECTIONS_LIMIT", "3")),
        keenable=keenable,
    )
    active = threading.BoundedSemaphore(4)
    compatibility = PerplexityCompatibility(backend)

    @asynccontextmanager
    async def lifespan(app):
        yield
        backend.close()

    app = FastAPI(
        title="open_timemachine hosted archives",
        version="0.5.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(BodyLimit, limit=512 * 1024)

    def is_compat(request):
        return request.url.path == "/v1/context" or (
            request.url.path == "/search" and not request.headers.get("x-api-key")
        )

    def authorize(x_api_key: str = Header(default=""), authorization: str = Header(default="")):
        token = x_api_key
        if authorization:
            scheme, _, token = authorization.partition(" ")
            if scheme.lower() != "bearer":
                token = ""
        if not secrets.compare_digest(token.encode(), key.encode()):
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
        request.state.request_id = str(uuid.uuid4())
        try:
            response = await call_next(request)
        except Exception as exc:
            log.error("hosted archive failure: %s", type(exc).__name__)
            body = (
                error_body("Archive service unavailable.", "server_error", 503)
                if is_compat(request)
                else {"detail": "archive service unavailable"}
            )
            response = JSONResponse(body, status_code=503)
        if response.status_code == 413 and is_compat(request):
            response = JSONResponse(error_body("Request body exceeds 512 KiB.", "invalid_request", 400), 400)
        if "X-Request-Id" not in response.headers:
            response.headers["X-Request-Id"] = request.state.request_id
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(CompatibilityError)
    async def compatibility_error(request, exc):
        return JSONResponse(
            error_body(exc.message, exc.kind, exc.code, param=exc.param, request_id=request.state.request_id),
            exc.code,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        if not is_compat(request):
            return await request_validation_exception_handler(request, exc)
        errors = [e for e in exc.errors() if "Search" not in e["loc"]]
        first = (errors or exc.errors())[0]
        kind = "unsupported_param" if first["type"] == "extra_forbidden" else "invalid_request"
        if request.url.path == "/v1/context" and "formats" in first["loc"]:
            kind = "unsupported_format"
        return JSONResponse(error_body(first["msg"], kind, 400, request_id=request.state.request_id), 400)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        if not is_compat(request):
            return JSONResponse({"detail": exc.detail}, exc.status_code, headers=exc.headers)
        kind = {401: "invalid_api_key", 429: "rate_limit_exceeded"}.get(exc.status_code, "invalid_request")
        return JSONResponse(
            error_body(str(exc.detail), kind, exc.status_code, request_id=request.state.request_id),
            exc.status_code,
            headers=exc.headers,
        )

    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        if is_compat(request):
            return JSONResponse(error_body(str(exc), "invalid_request", 400), 400)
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
            "keyword_search": ["arquivo"] + (["keenable"] if getattr(backend, "keenable", None) else []),
            "url_resolution": list(getattr(backend, "providers", ("arquivo", "wayback", "commoncrawl"))),
            "keenable": backend.keenable.status()
            if getattr(backend, "keenable", None)
            else {"enabled": False},
            "exhaustive": False,
            "upstream_coverage": "provider dependent; not locally counted",
            "perplexity_coverage_parity": "not established",
        }

    @app.get("/capabilities", dependencies=[Depends(authorize)])
    def capabilities():
        return {
            "contract": CONTRACT,
            "compatible_routes": ["POST /search", "POST /v1/context"],
            "requires_snapshot_as_of": True,
            "max_queries": 5,
            "max_search_results": 20,
            "max_context_urls": 50,
            "context_formats": ["markdown", "highlights"],
            "unsupported": ["live search", "country ranking", "criteria scoring", "Sonar chat"],
            "coverage_parity": False,
            "snapshot_selection": "latest verified within bounded public archive lookup",
            "ranking": "archive candidates, reciprocal rank fusion, latest-content lexical verification",
            "markdown": "extracted plain paragraphs; original HTML structure is not preserved",
            "highlights": "lexical excerpts; conservative UTF-8 byte budget",
            "local_capture_storage": False,
        }

    @app.get("/openapi.json", dependencies=[Depends(authorize)])
    def schema():
        return app.openapi()

    @app.post("/search", dependencies=[Depends(authorize), Depends(capacity)])
    def search(body: Search | SearchRequest, response: Response):
        if isinstance(body, SearchRequest):
            result, partial = compatibility.search(body)
            response.headers["X-Request-Id"] = result["id"]
            response.headers["X-Open-TimeMachine-Partial"] = str(partial).lower()
            response.headers["X-Open-TimeMachine-Coverage"] = (
                "arquivo-and-keenable-historical-indexes"
                if getattr(backend, "keenable", None)
                else "arquivo-keyword-index"
            )
            response.headers["X-Open-TimeMachine-Snapshot"] = "bounded-archive-resolution"
            return result
        result = backend.search(**body.model_dump())
        if not result["hits"] and any(p["status"] == "unavailable" for p in result["providers"]):
            return JSONResponse(result, status_code=503)
        return result

    @app.post("/v1/context", dependencies=[Depends(authorize), Depends(capacity)])
    def context(body: ContextRequest, response: Response):
        result = compatibility.context(body)
        response.headers["X-Request-Id"] = result["request_id"]
        response.headers["X-Open-TimeMachine-Snapshot"] = "bounded-archive-resolution"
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
