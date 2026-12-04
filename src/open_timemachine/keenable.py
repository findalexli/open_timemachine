"""Optional Keenable Time Machine adapter. Never calls live search or fetch.

The public Python SDK 0.5.0 has no Time Machine methods, so this adapter uses
its documented REST endpoints through httpx. Credentials stay in headers.
"""

import hashlib
import threading
import time
from urllib.parse import urlsplit, urlunsplit

import httpx

from .core import stable_json, timestamp
from .hosted import ArchiveError, url_key


def identity(url):
    parts = urlsplit(url_key(url))
    return urlunsplit((parts.scheme, parts.netloc.removeprefix("www."), parts.path, parts.query, ""))


class KeenableTimeMachine:
    def __init__(self, key, *, client=None, request_limit=100):
        if not key or any(c.isspace() for c in key):
            raise ValueError("KEENABLE_API_KEY is required")
        if not 1 <= request_limit <= 100000:
            raise ValueError("KEENABLE_REQUEST_LIMIT must be 1–100000")
        self.key, self.limit, self.requests = key, request_limit, 0
        self.client = client or httpx.Client(follow_redirects=False)
        self.owned = client is None
        self.lock = threading.Lock()
        self.next_request = 0.0
        self.disabled = None

    def close(self):
        if self.owned:
            self.client.close()

    def status(self):
        return {
            "enabled": True,
            "disabled_reason": self.disabled,
            "requests": self.requests,
            "process_request_limit": self.limit,
        }

    def _call(self, operation, body, deadline):
        if operation not in {"search", "fetch"}:
            raise ValueError("only historical search and fetch are supported")
        # Keenable returns clocks to whole seconds. Round toward the past so an
        # SDK's microsecond cutoff cannot cause either leakage or a false mismatch.
        body = {**body, "as_of": timestamp(body["as_of"])[:19] + "Z"}
        if not self.lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise ArchiveError("request_deadline")
        try:
            if self.disabled:
                raise ArchiveError(self.disabled)
            if self.requests >= self.limit:
                raise ArchiveError("keenable_request_budget")
            wait = max(0, self.next_request - time.monotonic())
            if time.monotonic() + wait >= deadline:
                raise ArchiveError("request_deadline")
            if wait:
                time.sleep(wait)
            self.requests += 1
            self.next_request = time.monotonic() + 1
            with self.client.stream(
                "POST",
                "https://api.keenable.ai/v1/time-machine/" + operation,
                json=body,
                headers={"X-API-Key": self.key, "Accept-Encoding": "identity"},
                follow_redirects=False,
                timeout=max(0.01, min(15, deadline - time.monotonic())),
            ) as response:
                if response.status_code in {401, 402, 403}:
                    self.disabled = {
                        401: "keenable_auth_failed",
                        402: "keenable_credits_exhausted",
                        403: "keenable_access_not_enabled",
                    }[response.status_code]
                if response.status_code == 429:
                    retry = response.headers.get("Retry-After", "60")
                    delay = int(retry) if retry.isdigit() and len(retry) <= 8 else 86400
                    self.next_request = time.monotonic() + max(1, delay)
                if response.status_code != 200:
                    raise ArchiveError(self.disabled or "keenable_http_error", response.status_code)
                raw = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    raw.extend(chunk)
                    if len(raw) > (8 * 1024**2 if operation == "fetch" else 2 * 1024**2):
                        raise ArchiveError("response_too_large")
                    if time.monotonic() >= deadline:
                        raise ArchiveError("request_deadline")
                import json

                data = json.loads(raw)
            if not isinstance(data, dict) or timestamp(data["as_of"]) != timestamp(body["as_of"]):
                raise ArchiveError("keenable_cutoff_mismatch")
            if not isinstance(data.get("results"), list):
                raise ArchiveError("invalid_archive_response")
            return data["results"]
        except httpx.HTTPError as exc:
            raise ArchiveError("keenable_network_error") from exc
        except (ValueError, TypeError, KeyError) as exc:
            raise ArchiveError("invalid_archive_response") from exc
        finally:
            self.lock.release()

    def search(self, query, cutoff, deadline, *, limit=10):
        rows = self._call(
            "search",
            {"query": query, "as_of": cutoff, "max_results": min(10, limit), "snippet_max_length": 180},
            deadline,
        )
        if len(rows) > min(10, limit):
            raise ArchiveError("too_many_archive_results")
        candidates = []
        for row in rows:
            try:
                url, captured = url_key(row["url"]), timestamp(row["acquired_at"])
                if captured > cutoff:
                    raise ArchiveError("capture_after_cutoff")
                candidates.append((url, captured))
            except (ValueError, TypeError, KeyError) as exc:
                raise ArchiveError("invalid_archive_response") from exc
        # Titles and snippets are intentionally not returned as historical evidence.
        return candidates

    def fetch(self, url, cutoff, deadline):
        rows = self._call(
            "fetch", {"urls": [url], "as_of": cutoff, "content": {"max_chars": 1000000}}, deadline
        )
        if len(rows) != 1:
            raise ArchiveError("invalid_archive_response")
        row = rows[0]
        try:
            if identity(row["url"]) != identity(url):
                raise ArchiveError("archive_url_mismatch")
            if row["status"] == "not_captured":
                return None
            if row["status"] != "ok":
                raise ArchiveError("capture_unavailable")
            if row.get("truncated") is not False:
                raise ArchiveError("truncated_capture")
            captured = timestamp(row["acquired_at"])
            if captured > cutoff:
                raise ArchiveError("capture_after_cutoff")
            text = row["content"]
            if not isinstance(text, str) or not text.strip():
                raise ArchiveError("empty_archived_content")
            if type(row.get("total_chars")) is not int or row["total_chars"] != len(text):
                raise ArchiveError("capture_length_mismatch")
            fields = {
                "url": url_key(row["url"]),
                "captured_at": captured,
                "published_at": timestamp(row["published_at"]) if row.get("published_at") else None,
                "title": row.get("title", ""),
                "text": text,
            }
            if not isinstance(fields["title"], str):
                raise ArchiveError("invalid_archive_response")
        except (ValueError, TypeError, KeyError) as exc:
            raise ArchiveError("invalid_archive_response") from exc
        return {
            **fields,
            "source": "keenable",
            "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "provenance": {
                "provider": "keenable",
                "timestamp_basis": "provider_capture_attestation",
                "persistent_capture_storage": False,
                "hash_basis": "normalized_provider_capture_not_original_http_bytes",
                "raw_sha256": hashlib.sha256(stable_json(fields).encode()).hexdigest(),
            },
        }
