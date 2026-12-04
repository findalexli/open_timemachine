"""Read-only archive service; ingest and freeze through the local CLI."""

from __future__ import annotations

import os
from typing import Annotated

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .core import Archive


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: Annotated[str, Field(min_length=1, max_length=2000)]
    as_of: str
    k: Annotated[int, Field(ge=1, le=100, strict=True)] = 10
    snapshot: str | None = None
    allowed_domains: list[str] | None = None
    blocked_domains: list[str] | None = None


class FetchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    as_of: str
    snapshot: str | None = None


def create_app(db_path: str | None = None, snapshot: str | None = None) -> FastAPI:
    archive = Archive(db_path or os.environ.get("CHRONICLE_DB", "data/archive.sqlite"))
    pinned = snapshot or os.environ.get("CHRONICLE_SNAPSHOT")
    if pinned:
        archive.manifest(pinned)
    app = FastAPI(
        title="Open Time Machine",
        version="0.1.0",
        description="Point-in-time archived search. Date-only cutoffs mean midnight UTC.",
    )

    def resolve_snapshot(requested):
        if pinned and requested and requested != pinned:
            raise HTTPException(409, "server is pinned to a different corpus snapshot")
        return pinned or requested

    @app.get("/health")
    def health():
        return {"status": "ok", "snapshot": pinned, "mode": "pinned" if pinned else "mutable"}

    @app.post("/search")
    def search(body: SearchRequest):
        try:
            return archive.search(**{**body.model_dump(), "snapshot": resolve_snapshot(body.snapshot)})
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/fetch")
    def fetch(body: FetchRequest):
        try:
            selected = resolve_snapshot(body.snapshot)
            page = archive.fetch(body.url, body.as_of, snapshot=selected)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if page is None:
            raise HTTPException(404, "no archived capture at or before cutoff")
        return {**page, "snapshot": selected}

    @app.get("/snapshots/{snapshot_id}")
    def manifest(snapshot_id: str):
        try:
            return archive.manifest(snapshot_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    return app
