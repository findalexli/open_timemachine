"""Historical provider adapters. No adapter falls back to live retrieval.

Remote adapters perform billable requests only when explicitly invoked. Raw
response bodies and request JSON (never authentication headers) are retained.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from typing import Any

import httpx

from .core import timestamp as canonical_timestamp


def timestamp(value: str) -> datetime:
    return datetime.fromisoformat(canonical_timestamp(value).replace("Z", "+00:00"))


def normalize_time(value: str) -> str:
    return timestamp(value).isoformat().replace("+00:00", "Z")


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def page(hit: dict, fetched: dict | None = None) -> dict:
    """Normalize archival bytes while preserving search evidence separately."""
    fetched = fetched or {}
    text = fetched.get("text") or ""
    if not isinstance(text, str):
        raise ValueError("provider returned non-string page text")
    result = {
        "url": hit["url"],
        "title": hit.get("title") or "",
        "snippet": hit.get("snippet") or "",
        "published_at": hit.get("published_at"),
        "fetched_title": fetched.get("title"),
        "fetched_published_at": fetched.get("published_at"),
        "search_captured_at": hit.get("captured_at"),
        "captured_at": fetched.get("captured_at"),
        "text": text,
        "fetch_ok": bool(text.strip()),
        "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
    }
    # A judgment covers the actual evidence exposed to an agent, including
    # search snippets, whose temporal safety can differ from fetched content.
    result["evidence_sha256"] = digest(
        {key: result[key] for key in (
            "url", "title", "snippet", "text", "published_at", "fetched_title",
            "fetched_published_at", "search_captured_at", "captured_at",
        )}
    )
    return result


class LocalProvider:
    name = "local"

    def __init__(self, archive, snapshot: str):
        self.archive = archive
        self.snapshot = snapshot
        self.snapshot_manifest = archive.manifest(snapshot)

    def run(self, query: str, as_of: str, k: int) -> dict:
        search = self.archive.search(query, as_of, k=k, snapshot=self.snapshot)
        result = {"pages": [], "raw": [{"stage": "search", "response": search}], "errors": []}
        for hit in search["hits"][:k]:
            try:
                fetched = self.archive.fetch(hit["url"], as_of, snapshot=self.snapshot)
                result["raw"].append({"stage": "fetch", "url": hit["url"], "response": fetched})
                result["pages"].append(page(hit, fetched))
            except Exception as exc:
                result["errors"].append({"stage": "fetch", "url": hit["url"], "type": type(exc).__name__})
                result["pages"].append(page(hit))
        return result


class RemoteProvider:
    """Sequential, bounded, non-retrying adapter with transparent failures."""

    SETTINGS = {
        "hosted": ("http://127.0.0.1:18001", "OTM_API_KEY"),
        "perplexity": ("https://api.perplexity.ai", "PERPLEXITY_API_KEY"),
        "exa": ("https://api.exa.ai", "EXA_API_KEY"),
        "backsearch": ("https://search.openreward.ai", "OPENREWARD_API_KEY"),
    }

    def __init__(self, name: str, *, client: httpx.Client | None = None):
        self.name = name
        self.base_url, env_name = self.SETTINGS[name]
        if name == "hosted":
            self.base_url = os.getenv("OTM_API_BASE", self.base_url).rstrip("/")
        key = os.environ.get(env_name)
        if not key:
            raise ValueError(f"set {env_name} before running the {name} provider")
        self.headers = {"x-api-key": key} if name == "backsearch" else {"Authorization": f"Bearer {key}"}
        self.client = client or httpx.Client(timeout=120, follow_redirects=False)
        self._owns_client = client is None

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _post(self, path: str, body: dict, result: dict, stage: str) -> dict | None:
        entry = {"stage": stage, "endpoint": self.base_url + path, "request": body}
        result["raw"].append(entry)
        try:
            response = self.client.post(self.base_url + path, json=body, headers=self.headers)
            # Preserve exact response text to diagnose omitted fields and errors.
            entry.update(status_code=response.status_code, response_text=response.text)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("response is not an object")
            return data
        except (httpx.HTTPError, ValueError) as exc:
            error = {"stage": stage, "type": type(exc).__name__}
            if "status_code" in entry:
                error["status_code"] = entry["status_code"]
            result["errors"].append(error)
            return None

    @staticmethod
    def _items(data: dict, key: str) -> list[dict]:
        values = data.get(key)
        if not isinstance(values, list) or any(not isinstance(x, dict) or not isinstance(x.get("url"), str) for x in values):
            raise ValueError(f"provider response lacks valid {key}")
        return values

    def run(self, query: str, as_of: str, k: int) -> dict:
        as_of = normalize_time(as_of)
        if not 1 <= k <= 10:
            raise ValueError("comparison adapters support 1 <= k <= 10")
        result = {"pages": [], "raw": [], "errors": []}
        if self.name in {"perplexity", "hosted"}:
            body = {"query": query, "snapshot_as_of": as_of, "max_results": k}
        elif self.name == "exa":
            body = {"query": query, "numResults": k, "type": "auto", "contents": {"snapshotAsOf": as_of, "highlights": True}}
        else:
            body = {"query": query, "as_of": as_of, "k": k}
        search = self._post("/search", body, result, "search")
        if search is None:
            return result
        try:
            hits = self._items(search, "hits" if self.name == "backsearch" else "results")[:k]
        except ValueError:
            result["errors"].append({"stage": "search", "type": "InvalidResponse"})
            return result
        # Retain duplicate results in raw responses; metrics do not give them
        # extra relevance credit. Fetch each unique URL once.
        urls = list(dict.fromkeys(hit["url"] for hit in hits))
        fetched_by_url: dict[str, dict] = {}
        if self.name in {"perplexity", "hosted"} and urls:
            fetched = self._post("/v1/context", {"urls": urls, "snapshot_as_of": as_of, "formats": ["markdown"]}, result, "fetch")
            if fetched is not None:
                try:
                    for item in self._items(fetched, "results"):
                        if item.get("status", {}).get("type") == "ok":
                            fetched_by_url[item["url"]] = {
                                "text": item.get("markdown"),
                                "title": item.get("metadata", {}).get("title"),
                                # fetched_at is retained in raw metadata, but is
                                # not documented as the archive capture clock.
                                "captured_at": item.get("captured_at"),
                            }
                except (ValueError, AttributeError):
                    result["errors"].append({"stage": "fetch", "type": "InvalidResponse"})
        else:
            for url in urls:
                if self.name == "exa":
                    # Developer Snapshot allows one URL per contents request.
                    fetched = self._post("/contents", {"ids": [url], "snapshotAsOf": as_of, "text": True}, result, "fetch")
                    if fetched is not None:
                        try:
                            for item in self._items(fetched, "results"):
                                fetched_by_url[item["url"]] = {
                                    "text": item.get("text"), "captured_at": item.get("captured_at"),
                                    "title": item.get("title"), "published_at": item.get("publishedDate"),
                                }
                        except ValueError:
                            result["errors"].append({"stage": "fetch", "type": "InvalidResponse"})
                else:
                    fetched = self._post("/fetch", {"url": url, "as_of": as_of}, result, "fetch")
                    if fetched is not None:
                        fetched_by_url[url] = {
                            "text": fetched.get("text"), "captured_at": fetched.get("crawl_date"),
                            "title": fetched.get("title"), "published_at": fetched.get("publish_date"),
                        }
        for hit in hits:
            normalized = {"url": hit["url"], "title": hit.get("title"), "snippet": hit.get("snippet", "")}
            if self.name in {"perplexity", "hosted"}:
                normalized["published_at"] = hit.get("date")
            elif self.name == "exa":
                highlights = hit.get("highlights") or []
                normalized["snippet"] = "\n".join(highlights) if isinstance(highlights, list) else str(highlights)
                normalized["published_at"] = hit.get("publishedDate")
            else:
                normalized.update(published_at=hit.get("publish_date"), captured_at=hit.get("crawl_date"))
            result["pages"].append(page(normalized, fetched_by_url.get(hit["url"])))
        return result
