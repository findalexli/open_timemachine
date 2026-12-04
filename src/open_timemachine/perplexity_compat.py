"""Public Perplexity Time Machine wire contract over hosted archives.

Independent implementation. It does not reproduce Perplexity's index or ranking.
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .core import timestamp
from .hosted import ArchiveError, url_key

CONTRACT = "perplexity-time-machine-2026-12-04"
MAX_RESPONSE_BYTES = 32 * 1024**2


class CompatibilityError(Exception):
    def __init__(self, message, kind="invalid_request", code=400, param=None):
        self.message, self.kind, self.code, self.param = message, kind, code, param
        super().__init__(message)


def error_body(message, kind, code, *, request_id=None, param=None):
    error = {"message": message, "type": kind, "code": code}
    if request_id:
        error["request_id"] = request_id
    if param:
        error["param"] = param
    return {"error": error}


def snapshot(value, *, now=None):
    if not re.fullmatch(r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[Zz]|[+-]\d\d:\d\d)", value):
        raise ValueError("snapshot_as_of must be an RFC 3339 timestamp with a time zone")
    normalized = timestamp(value.upper())
    instant = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    now = now or datetime.now(timezone.utc)
    if not now - timedelta(days=365) <= instant <= now:
        raise ValueError(
            "snapshot_as_of must be within the past 365 days; use native as_of for older archives"
        )
    return normalized


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    @model_validator(mode="before")
    @classmethod
    def no_nulls(cls, values):
        if isinstance(values, dict) and any(v is None for v in values.values()):
            raise ValueError("null parameter values are not supported")
        return values


class SearchRequest(StrictRequest):
    query: str | Annotated[list[str], Field(min_length=1, max_length=5)]
    snapshot_as_of: str
    max_results: Annotated[int, Field(ge=1, le=20)] = 10
    search_type: Literal["web", "fast"] = "web"
    search_domain_filter: Annotated[list[str], Field(max_length=200)] = []
    search_language_filter: Annotated[list[str], Field(max_length=20)] = []
    display_server_time: bool = False

    @field_validator("query")
    @classmethod
    def queries(cls, value):
        for query in [value] if isinstance(value, str) else value:
            if not query.strip() or not 1 <= len(query.encode("utf-8")) <= 8192:
                raise ValueError("each query must contain 1–8192 UTF-8 bytes and non-whitespace text")
        return value

    @field_validator("snapshot_as_of")
    @classmethod
    def cutoff(cls, value):
        return snapshot(value)

    @field_validator("search_domain_filter")
    @classmethod
    def domains(cls, value):
        DomainFilter(value)
        return value

    @field_validator("search_language_filter")
    @classmethod
    def languages(cls, value):
        # ISO 639-1 codes, no model downloads or inferred country/language guesses.
        codes = set(
            "aa ab ae af ak am an ar as av ay az ba be bg bh bi bm bn bo br bs ca ce ch co cr cs cu cv cy da de dv dz ee el en eo es et eu fa ff fi fj fo fr fy ga gd gl gn gu gv ha he hi ho hr ht hu hy hz ia id ie ig ii ik io is it iu ja jv ka kg ki kj kk kl km kn ko kr ks ku kv kw ky la lb lg li ln lo lt lu lv mg mh mi mk ml mn mr ms mt my na nb nd ne ng nl nn no nr nv ny oc oj om or os pa pi pl ps pt qu rm rn ro ru rw sa sc sd se sg si sk sl sm sn so sq sr ss st su sv sw ta te tg th ti tk tl tn to tr ts tt tw ty ug uk ur uz ve vi vo wa wo xh yi yo za zh zu".split()
        )
        if any(code not in codes for code in value):
            raise ValueError("invalid ISO 639-1 language code")
        return list(dict.fromkeys(value))


class Highlights(StrictRequest):
    query: Annotated[str, Field(min_length=1, max_length=1024)]
    max_tokens_per_url: Annotated[int, Field(ge=1, le=4096)] = 1024

    @field_validator("query")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("highlights query must contain text")
        return value


class ContextRequest(StrictRequest):
    urls: Annotated[list[str], Field(min_length=1, max_length=50)]
    snapshot_as_of: str
    formats: list[Literal["markdown", "highlights"]] = ["markdown"]
    highlights: Highlights | None = None
    timeout_ms: Annotated[int, Field(ge=1000, le=110000)] = 110000

    @field_validator("snapshot_as_of")
    @classmethod
    def cutoff(cls, value):
        return snapshot(value)

    @model_validator(mode="after")
    def highlights_pair(self):
        if ("highlights" in self.formats) != (self.highlights is not None):
            raise ValueError("highlights settings are required exactly when formats includes highlights")
        return self


class DomainFilter:
    """Host/subdomain, path-segment and TLD rules; exclusions take precedence."""

    def __init__(self, values):
        self.rules = []
        for original in values:
            if not original or len(original) > 253 or any(c.isspace() for c in original):
                raise ValueError("invalid search_domain_filter entry")
            exclude, value = original.startswith("-"), original.removeprefix("-")
            value = value.removeprefix("https://").removeprefix("http://")
            parsed = urlsplit("https://" + value.lstrip("."))
            if parsed.username or parsed.password or parsed.port or parsed.query or parsed.fragment:
                raise ValueError("domain filters cannot contain credentials, ports, queries or fragments")
            host = (parsed.hostname or "").encode("idna").decode().removeprefix("www.")
            if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host):
                raise ValueError("invalid domain filter host")
            if any(not p or len(p) > 63 or p.startswith("-") or p.endswith("-") for p in host.split(".")):
                raise ValueError("invalid domain filter host")
            path = parsed.path.rstrip("/")
            if value.startswith(".") and ("." in host or path):
                raise ValueError("invalid top-level domain filter")
            self.rules.append((exclude, host, path))

    def accepts(self, url):
        parsed = urlsplit(url)
        host = (parsed.hostname or "").encode("idna").decode()

        def matches(h, p):
            return (host == h or host.endswith("." + h)) and (
                not p or parsed.path == p or parsed.path.startswith(p + "/")
            )

        return (
            not any(not e for e, _, _ in self.rules) or any(matches(h, p) for e, h, p in self.rules if not e)
        ) and not any(matches(h, p) for e, h, p in self.rules if e)

    def archive_sites(self):
        included = [(h, p) for e, h, p in self.rules if not e]
        # The provider cannot express TLD rules; never narrow away valid matches.
        if not included or any("." not in h for h, _ in included):
            return None
        sites = ["*." + h for h, _ in included]  # apply path boundaries locally
        return sites if len(",".join(sites)) <= 2000 else None


def excerpt(text, query, maximum=600):
    words = re.findall(r"\w+", query.casefold())
    positions = [text.casefold().find(word) for word in words if len(word) > 1]
    positions = [p for p in positions if p >= 0]
    start = max(0, min(positions, default=0) - 100)
    return text[start : start + maximum]


def query_matches(page, queries):
    text = (page["title"] + " " + page["text"]).casefold()
    return any(word in text for q in queries for word in re.findall(r"\w+", q.casefold()) if len(word) > 1)


class PerplexityCompatibility:
    def __init__(self, backend):
        self.backend = backend

    def search(self, body):
        started = time.monotonic()
        deadline = started + self.backend.timeout
        queries = [body.query] if isinstance(body.query, str) else body.query
        domains = DomainFilter(body.search_domain_filter)
        candidates, errors = {}, []
        languages = body.search_language_filter or [None]
        # Candidate collection uses hosted full-text search, with upstream domain
        # restriction instead of filtering a tiny global top-k after retrieval.
        for language in languages:
            for query in queries:
                if time.monotonic() >= deadline:
                    errors.append("request_deadline")
                    break
                rejected = []
                try:
                    discovery = getattr(self.backend, "candidates", self.backend._arquivo)
                    refs = discovery(
                        deadline,
                        body.snapshot_as_of,
                        query=query,
                        limit=min(60, body.max_results * 3),
                        rejected=rejected,
                        sites=domains.archive_sites(),
                        language=language,
                    )
                    errors.extend(r["error"] for r in rejected)
                    for rank, ref in enumerate(refs):
                        if not domains.accepts(ref.url):
                            continue
                        entry = candidates.setdefault(ref.url, {"score": 0.0, "languages": {}})
                        entry["score"] += 1 / (60 + rank + 1)
                        if language:
                            entry["languages"][ref.captured_at] = language
                except (ArchiveError, ValueError, KeyError, TypeError, OverflowError):
                    errors.append("archive_lookup_failed")
        pages, seen = [], set()
        for url, evidence in sorted(candidates.items(), key=lambda item: item[1]["score"], reverse=True):
            if time.monotonic() >= deadline:
                errors.append("request_deadline")
                break
            try:
                # Re-resolve each URL so an obsolete matching version cannot hide
                # a newer eligible rewrite. Resolution is bounded, not exhaustive.
                page = self.backend.fetch(url, body.snapshot_as_of, deadline=deadline)
                if page.get("missing"):
                    errors.append("archive_replay_unavailable")
                    continue
                resolution = page.get("resolution", {})
                if any(p["status"] != "ok" for p in resolution.get("providers", [])):
                    errors.append("partial_archive_resolution")
                if (
                    not domains.accepts(page["url"])
                    or page["url"] in seen
                    or not query_matches(page, queries)
                ):
                    continue
                if page.get("published_at") and page["published_at"] > body.snapshot_as_of:
                    continue
                if languages != [None]:
                    language = page.get("language") or evidence["languages"].get(page["captured_at"])
                    if language not in languages:
                        continue
                result = {
                    "title": page["title"],
                    "url": page["url"],
                    "snippet": excerpt(page["text"], " ".join(queries)),
                }
                if page.get("published_at"):
                    result["date"] = page["published_at"][:10]
                pages.append(result)
                seen.add(page["url"])
                if len(pages) >= body.max_results:
                    break
            except (ArchiveError, ValueError, KeyError, TypeError, OverflowError):
                errors.append("archive_replay_failed")
        if not pages and errors:
            raise CompatibilityError(
                "Historical archives could not complete this search.", "server_error", 503
            )
        response = {"id": str(uuid.uuid4()), "results": pages}
        if body.display_server_time:
            response["server_time"] = f"{time.monotonic() - started:.3f}s"
        return response, bool(errors)

    def context(self, body):
        deadline = time.monotonic() + min(body.timeout_ms / 1000, self.backend.timeout)
        unique = list(dict.fromkeys(body.urls))
        retained_bytes = 0
        budget_lock = threading.Lock()

        def fetch(url):
            nonlocal retained_bytes
            try:
                url_key(url)
            except (ValueError, UnicodeError):
                return {"url": url, "status": {"type": "invalid_url", "message": "Invalid HTTP(S) URL."}}
            if time.monotonic() >= deadline:
                return {
                    "url": url,
                    "status": {"type": "crawl_timeout", "message": "Archive deadline exceeded."},
                }
            try:
                page = self.backend.fetch(url, body.snapshot_as_of, deadline=deadline)
                if page.get("missing"):
                    kind = "crawl_failed" if page["incomplete"] else "no_content"
                    return {
                        "url": url,
                        "status": {"type": kind, "message": "No verified historical content available."},
                    }
                metadata = {"source_url": page["url"], "title": page["title"], "origin": "cached"}
                if page.get("published_at"):
                    metadata["published_date"] = page["published_at"][:10]
                if page.get("language"):
                    metadata["language"] = page["language"]
                content_type = page.get("provenance", {}).get("content_type")
                if content_type:
                    metadata["content_type"] = content_type
                result = {"url": url, "status": {"type": "ok"}, "metadata": metadata}
                if "markdown" in body.formats:
                    result["markdown"] = page["text"]  # plain paragraphs are valid Markdown
                if body.highlights:
                    # UTF-8 bytes provide a conservative token upper bound, without
                    # pretending to use Perplexity's proprietary passage ranker.
                    text = excerpt(page["text"], body.highlights.query, body.highlights.max_tokens_per_url)
                    result["highlights"] = text.encode()[: body.highlights.max_tokens_per_url].decode(
                        "utf-8", "ignore"
                    )
                size = sum(len(result.get(key, "").encode()) for key in ("markdown", "highlights"))
                with budget_lock:
                    if retained_bytes + size > MAX_RESPONSE_BYTES:
                        return {
                            "url": url,
                            "status": {"type": "crawl_failed", "message": "Response content limit exceeded."},
                        }
                    retained_bytes += size
                return result
            except ArchiveError as exc:
                kind = "crawl_timeout" if exc.code == "request_deadline" else "crawl_failed"
                return {"url": url, "status": {"type": kind, "message": "Historical archive request failed."}}
            except (ValueError, KeyError, TypeError, OverflowError):
                return {
                    "url": url,
                    "status": {"type": "internal_error", "message": "Invalid historical archive response."},
                }

        with ThreadPoolExecutor(max_workers=4) as pool:
            by_url = dict(zip(unique, pool.map(fetch, unique)))
        results, size = [], 0
        for url in body.urls:
            result = by_url[url]
            size += sum(len(result.get(key, "").encode()) for key in ("markdown", "highlights"))
            if size > MAX_RESPONSE_BYTES:
                result = {
                    "url": url,
                    "status": {"type": "crawl_failed", "message": "Response content limit exceeded."},
                }
            results.append(result)
        return {
            "request_id": str(uuid.uuid4()),
            "results": results,
            "usage": {
                "fetched_urls": sum(r["status"]["type"] == "ok" for r in results),
                "cost": {"total_cost": 0.0, "currency": "USD"},
            },
        }
