"""Stateless federation of public web archives. No live-web requests or storage.

Arquivo supplies keyword candidates. All returned text is fetched from an exact
archived capture. CC and Wayback add URL resolution, not keyword search coverage.
Provider clocks are archive attestations, not independent timestamp proofs.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlsplit

import httpx
from warcio.archiveiterator import ArchiveIterator

from .core import canonical_url, stable_json, timestamp
from .ingest import MAX_BODY_BYTES, MAX_RANGE_BYTES, _capture_fields, _extract

HOSTS = {"arquivo.pt", "web.archive.org", "index.commoncrawl.org", "data.commoncrawl.org"}
PROVIDERS = ("arquivo", "wayback", "commoncrawl")
WARNING = (
    "Hosted search rankings and archive coverage can change. Capture times are validated; "
    "rankings are not certified hindsight-free. URL lookups are bounded, not exhaustive."
)


class ArchiveError(Exception):
    def __init__(self, code, status=None):
        self.code, self.status = code, status
        super().__init__(code)


def stamp_time(stamp):
    if not isinstance(stamp, str) or not re.fullmatch(r"\d{14}", stamp):
        raise ArchiveError("invalid_capture_timestamp")
    try:
        return timestamp(datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).isoformat())
    except ValueError as exc:
        raise ArchiveError("invalid_capture_timestamp") from exc


def stamp_for(cutoff):
    return datetime.fromisoformat(timestamp(cutoff).replace("Z", "+00:00")).strftime("%Y%m%d%H%M%S")


def url_key(url):
    if not isinstance(url, str) or len(url) > 2000 or "*" in url or any(ord(c) < 33 for c in url):
        raise ValueError("expected an HTTP(S) URL up to 2000 characters without whitespace or wildcards")
    return canonical_url(url)


@dataclass(frozen=True)
class Reference:
    provider: str
    url: str
    stamp: str
    location: dict

    @property
    def captured_at(self):
        return stamp_time(self.stamp)


class ArchiveHTTP:
    """Bounded transfers, one in-flight call per provider, cooldown on failures."""

    def __init__(self, client=None, *, interval=1.0):
        self.client = client or httpx.Client(
            follow_redirects=False, timeout=15, limits=httpx.Limits(max_connections=8)
        )
        self.owned = client is None
        self.interval = interval
        self.locks = {p: threading.Lock() for p in PROVIDERS}
        self.next_call = dict.fromkeys(PROVIDERS, 0.0)
        self.blocked_until = dict.fromkeys(PROVIDERS, 0.0)
        self.failures = dict.fromkeys(PROVIDERS, 0)

    def close(self):
        if self.owned:
            self.client.close()

    def get(self, provider, url, deadline, *, params=None, byte_range=None, maximum=2 * 1024**2):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname not in HOSTS or parsed.port not in (None, 443):
            raise ArchiveError("invalid_archive_endpoint")
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not self.locks[provider].acquire(timeout=max(0, remaining)):
            raise ArchiveError("request_deadline")
        try:
            now = time.monotonic()
            if now < self.blocked_until[provider]:
                raise ArchiveError("provider_cooldown")
            wait = max(0, self.next_call[provider] - now)
            if now + wait >= deadline:
                raise ArchiveError("request_deadline")
            if wait:
                time.sleep(wait)
            self.next_call[provider] = time.monotonic() + self.interval
            headers = {
                "User-Agent": "open_timemachine/0.5 (historical archive client)",
                "Accept-Encoding": "identity",
            }
            if byte_range:
                headers["Range"] = f"bytes={byte_range[0]}-{byte_range[1]}"
            timeout = max(0.01, min(15, deadline - time.monotonic()))
            with self.client.stream(
                "GET", url, params=params, headers=headers, timeout=timeout, follow_redirects=False
            ) as response:
                status = response.status_code
                if status == 429:
                    retry = response.headers.get("Retry-After", "")
                    pause = min(300, max(30, int(retry))) if retry.isdigit() else 60
                    self.blocked_until[provider] = time.monotonic() + pause
                elif status >= 500:
                    self.failures[provider] += 1
                    if self.failures[provider] >= 3:
                        self.blocked_until[provider] = time.monotonic() + 30
                else:
                    self.failures[provider] = 0
                if status == 404:
                    return None, response.headers
                if status != (206 if byte_range else 200):
                    raise ArchiveError("archive_http_error", status)
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise ArchiveError("unexpected_transport_encoding")
                if byte_range:
                    match = re.fullmatch(
                        r"bytes (\d+)-(\d+)/(\d+|\*)", response.headers.get("Content-Range", "")
                    )
                    if not match or (int(match[1]), int(match[2])) != byte_range:
                        raise ArchiveError("range_mismatch")
                    if match[3] != "*" and int(match[3]) <= byte_range[1]:
                        raise ArchiveError("range_mismatch")
                body = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    if time.monotonic() > deadline:
                        raise ArchiveError("request_deadline")
                    body.extend(chunk)
                    if len(body) > maximum:
                        raise ArchiveError("response_too_large")
                if byte_range and len(body) != byte_range[1] - byte_range[0] + 1:
                    raise ArchiveError("range_mismatch")
                return bytes(body), response.headers
        except httpx.HTTPError as exc:
            self.failures[provider] += 1
            if self.failures[provider] >= 3:
                self.blocked_until[provider] = time.monotonic() + 30
            raise ArchiveError("archive_network_error") from exc
        finally:
            self.locks[provider].release()

    def json(self, provider, url, deadline, params=None):
        raw, _ = self.get(provider, url, deadline, params=params)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise ArchiveError("invalid_archive_response") from exc


class HostedArchives:
    def __init__(self, signing_key, *, http=None, timeout=60, cc_collections=3, keenable=None):
        if len(signing_key) < 32:
            raise ValueError("citation signing key must contain at least 32 characters")
        if not 1 <= cc_collections <= 8 or not 5 <= timeout <= 120:
            raise ValueError("invalid hosted request limits")
        self.key = signing_key.encode()
        self.http = http or ArchiveHTTP()
        self.timeout, self.cc_collections = timeout, cc_collections
        self.keenable = keenable
        self.providers = (*PROVIDERS, "keenable") if keenable else PROVIDERS

    def close(self):
        self.http.close()
        if self.keenable:
            self.keenable.close()

    def candidates(self, deadline, cutoff, *, query, limit=5, rejected=None, sites=None, language=None):
        errors = rejected if rejected is not None else []

        def arquivo():
            try:
                return self._arquivo(
                    deadline,
                    cutoff,
                    query=query,
                    limit=limit,
                    rejected=errors,
                    sites=sites,
                    language=language,
                )
            except (ArchiveError, ValueError, KeyError, TypeError) as exc:
                errors.append(self.report("arquivo", self._safe_error(exc)))
                return []

        if not self.keenable or language:
            return arquivo()

        def keen():
            try:
                return [
                    self._reference("keenable", url, stamp_for(captured), {}, cutoff)
                    for url, captured in self.keenable.search(query, cutoff, deadline, limit=limit)
                ]
            except ArchiveError as exc:
                errors.append(self.report("keenable", exc))
                return []

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(lambda fn: fn(), (arquivo, keen)))
        # Interleave provider ranks so one corpus cannot consume the entire prefix.
        from itertools import zip_longest

        return [ref for pair in zip_longest(first, second) for ref in pair if ref is not None]

    @staticmethod
    def report(provider, error=None, **extra):
        return {
            "provider": provider,
            "status": "ok" if error is None else "unavailable",
            **({"error": error.code, "http_status": error.status} if error else {}),
            **extra,
        }

    def _reference(self, provider, url, stamp, location, cutoff, expected_url=None):
        normalized = url_key(url)
        if expected_url is not None and normalized != url_key(expected_url):
            raise ArchiveError("archive_url_mismatch")
        ref = Reference(provider, normalized, stamp, location)
        if ref.captured_at > cutoff:
            raise ArchiveError("capture_after_cutoff")
        return ref

    def _arquivo(
        self, deadline, cutoff, *, query=None, url=None, limit=5, rejected=None, sites=None, language=None
    ):
        params = {"to": stamp_for(cutoff), "maxItems": limit}
        params.update({"q": query} if query is not None else {"versionHistory": url})
        if sites:
            params["siteSearch"] = ",".join(sites)
        if language:
            params["language"] = language
        data = self.http.json("arquivo", "https://arquivo.pt/textsearch", deadline, params)
        if data is None:
            return []
        if not isinstance(data, dict) or not isinstance(data.get("response_items"), list):
            raise ArchiveError("invalid_archive_response")
        items = data["response_items"]
        if len(items) > limit:
            raise ArchiveError("too_many_archive_results")
        # Never use a provider's current snippet as historical evidence.
        refs = []
        for item in items:
            try:
                original = item["originalURL"]
                locator = item.get("linkToOriginalFile")
                if locator is not None:
                    prefix = f"https://arquivo.pt/noFrame/replay/{item['tstamp']}id_/"
                    if not isinstance(locator, str) or not locator.startswith(prefix):
                        raise ArchiveError("invalid_archive_location")
                    archived_url = url_key(locator[len(prefix) :])
                    # Arquivo may promote originalURL to HTTPS in search metadata.
                    # Preserve the actual scheme from its exact replay locator.
                    if archived_url.split("://", 1)[1] != url_key(original).split("://", 1)[1]:
                        raise ArchiveError("archive_url_mismatch")
                    original = archived_url
                # Arquivo versionHistory explicitly ignores the HTTP/HTTPS scheme.
                # Keep the archive's original identity, but require host/path/query
                # agreement. Replay still verifies that identity before returning bytes.
                if url and url_key(original).split("://", 1)[1] != url_key(url).split("://", 1)[1]:
                    raise ArchiveError("archive_url_mismatch")
                refs.append(self._reference("arquivo", original, item["tstamp"], {}, cutoff))
            except (ArchiveError, ValueError, KeyError, TypeError) as exc:
                if rejected is not None:
                    rejected.append(self.report("arquivo", self._safe_error(exc)))
        return refs

    def _wayback(self, deadline, cutoff, url):
        data = self.http.json(
            "wayback",
            "https://web.archive.org/cdx/search/cdx",
            deadline,
            {
                "url": url,
                "matchType": "exact",
                "to": stamp_for(cutoff),
                "output": "json",
                "fl": "timestamp,original,statuscode,mimetype",
                "filter": "statuscode:200",
                "limit": "-3",
                "fastLatest": "true",
            },
        )
        if not data:
            return []
        if (
            not isinstance(data, list)
            or len(data) > 4
            or data[0] != ["timestamp", "original", "statuscode", "mimetype"]
        ):
            raise ArchiveError("invalid_archive_response")
        result = []
        for item in data[1:]:
            if len(item) != 4 or item[2] != "200":
                raise ArchiveError("invalid_archive_response")
            if item[3].split(";")[0] not in {"text/html", "application/xhtml+xml", "text/plain"}:
                continue
            result.append(self._reference("wayback", item[1], item[0], {}, cutoff, url))
        return result

    def _commoncrawl(self, deadline, cutoff, url):
        catalog = self.http.json("commoncrawl", "https://index.commoncrawl.org/collinfo.json", deadline)
        if not isinstance(catalog, list):
            raise ArchiveError("invalid_archive_response")
        eligible = []
        for item in catalog:
            name, start = item.get("id", ""), item.get("from", "")
            # Common Crawl catalog clocks omit the Z; its CDX clocks are UTC.
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", start):
                start += "Z"
            if re.fullmatch(r"CC-MAIN-\d{4}-\d{2}", name) and timestamp(start) <= cutoff:
                eligible.append((timestamp(start), name))
        refs = []
        for _, name in sorted(eligible, reverse=True)[: self.cc_collections]:
            raw, _ = self.http.get(
                "commoncrawl",
                f"https://index.commoncrawl.org/{name}-index",
                deadline,
                params={
                    "url": url,
                    "matchType": "exact",
                    "output": "json",
                    "filter": "=status:200",
                    "to": stamp_for(cutoff),
                    "sort": "reverse",
                    "limit": 2,
                },
            )
            if raw is None:
                continue
            rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
            if len(rows) > 2:
                raise ArchiveError("too_many_archive_results")
            for row in rows:
                if str(row.get("status")) != "200":
                    raise ArchiveError("invalid_archive_response")
                location = {key: row[key] for key in ("filename", "offset", "length")}
                location["index"] = name
                self._cc_range(location)
                refs.append(
                    self._reference("commoncrawl", row["url"], row["timestamp"], location, cutoff, url)
                )
        return refs

    @staticmethod
    def _cc_range(location):
        filename, index = location["filename"], location["index"]
        if (
            not re.fullmatch(r"CC-MAIN-\d{4}-\d{2}", index)
            or not re.fullmatch(r"[A-Za-z0-9_./-]+", filename)
            or not filename.startswith(f"crawl-data/{index}/")
            or not filename.endswith(".warc.gz")
            or any(part in {"", ".", ".."} for part in filename.split("/"))
        ):
            raise ArchiveError("invalid_archive_location")
        offset, length = int(location["offset"]), int(location["length"])
        if offset < 0 or not 0 < length <= MAX_RANGE_BYTES:
            raise ArchiveError("invalid_archive_range")
        return filename, offset, length

    def _load(self, ref, cutoff, deadline):
        if ref.provider not in self.providers or ref.captured_at > cutoff:
            raise ArchiveError("capture_after_cutoff")
        url_key(ref.url)
        if ref.provider == "keenable":
            page = self.keenable.fetch(ref.url, ref.captured_at, deadline)
            if page is None or page["captured_at"] != ref.captured_at:
                raise ArchiveError("replay_timestamp_mismatch")
            return page
        if ref.provider == "commoncrawl":
            filename, offset, length = self._cc_range(ref.location)
            raw, _ = self.http.get(
                "commoncrawl",
                f"https://data.commoncrawl.org/{filename}",
                deadline,
                byte_range=(offset, offset + length - 1),
                maximum=length,
            )
            if raw is None:
                raise ArchiveError("capture_unavailable")
            records = [_capture_fields(record, {}) for record in ArchiveIterator(io.BytesIO(raw))]
            records = [r for r in records if r is not None]
            if len(records) != 1:
                raise ArchiveError("invalid_warc_record")
            fields = records[0]
            if url_key(fields["url"]) != ref.url or timestamp(fields["captured_at"]) != ref.captured_at:
                raise ArchiveError("warc_identity_mismatch")
        else:
            # Only fixed archive hosts are contacted; embedded origin URLs are
            # paths, never network destinations. Redirects are never followed.
            origin = quote(ref.url, safe=":/?=&%+,;@!$()*[]~-._")
            prefix = (
                "https://arquivo.pt/noFrame/replay/"
                if ref.provider == "arquivo"
                else "https://web.archive.org/web/"
            )
            raw, headers = self.http.get(
                ref.provider, f"{prefix}{ref.stamp}id_/{origin}", deadline, maximum=MAX_BODY_BYTES
            )
            if raw is None:
                raise ArchiveError("capture_unavailable")
            original = httpx.Response(200, headers=headers).links.get("original", {}).get("url")
            if original is None:
                raise ArchiveError("replay_url_mismatch")
            original = url_key(original)
            if original.split("://", 1)[1] != ref.url.split("://", 1)[1]:
                raise ArchiveError("replay_url_mismatch")
            memento = headers.get("Memento-Datetime")
            if not memento:
                raise ArchiveError("missing_replay_capture_time")
            observed = timestamp(parsedate_to_datetime(memento).isoformat())
            if observed != ref.captured_at or observed > cutoff:
                raise ArchiveError("replay_timestamp_mismatch")
            mime = headers.get("Content-Type", "")
            if mime.split(";")[0].strip().lower() not in {"text/html", "application/xhtml+xml", "text/plain"}:
                raise ArchiveError("unsupported_archived_content")
            title, text, published = _extract(raw, mime)
            fields = {
                "url": original,
                "captured_at": ref.captured_at,
                "title": title,
                "text": text,
                "published_at": published,
            }
        if not fields["text"].strip():
            raise ArchiveError("empty_archived_content")
        raw_hash = hashlib.sha256(raw).hexdigest()
        text_hash = hashlib.sha256(fields["text"].encode()).hexdigest()
        return {
            **fields,
            "source": ref.provider,
            "content_sha256": text_hash,
            "provenance": {
                **fields.get("provenance", {}),
                "raw_sha256": raw_hash,
                "timestamp_basis": "archive_capture",
                "provider": ref.provider,
                "persistent_capture_storage": False,
            },
        }

    def _token(self, ref, page):
        ref = Reference(ref.provider, page["url"], ref.stamp, ref.location)
        claims = {
            "v": 1,
            "ref": asdict(ref),
            "text_sha256": page["content_sha256"],
            "raw_sha256": page["provenance"]["raw_sha256"],
        }
        body = base64.urlsafe_b64encode(stable_json(claims).encode()).decode().rstrip("=")
        signature = hmac.new(self.key, body.encode(), hashlib.sha256).hexdigest()
        return body + "." + signature

    def _decode(self, token, url, cutoff):
        try:
            if len(token) > 8192:
                raise ValueError()
            body, signature = token.split(".")
            expected = hmac.new(self.key, body.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected):
                raise ValueError()
            claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            ref = Reference(**claims["ref"])
            if (
                claims["v"] != 1
                or ref.url != url
                or ref.provider not in self.providers
                or ref.captured_at > cutoff
            ):
                raise ValueError()
            return ref, claims
        except (ValueError, KeyError, TypeError, ArchiveError) as exc:
            raise ValueError("invalid capture_id for this URL and cutoff") from exc

    @staticmethod
    def _safe_error(exc):
        return exc if isinstance(exc, ArchiveError) else ArchiveError("invalid_archive_response")

    def fetch(self, url, as_of, capture_id=None, *, deadline=None):
        url, cutoff = url_key(url), timestamp(as_of)
        deadline = min(deadline or float("inf"), time.monotonic() + self.timeout)
        if capture_id:
            ref, claims = self._decode(capture_id, url, cutoff)
            try:
                page = self._load(ref, cutoff, deadline)
            except (ValueError, KeyError, TypeError, OverflowError) as exc:
                raise ArchiveError("invalid_archive_response") from exc
            if (
                page["url"] != ref.url
                or page["content_sha256"] != claims["text_sha256"]
                or page["provenance"]["raw_sha256"] != claims["raw_sha256"]
            ):
                raise ArchiveError("cited_capture_changed")
            return {**page, "id": capture_id, "resolution": {"pinned": True}}
        refs, reports, preloaded = [], [], {}
        lookup_deadline = min(deadline, time.monotonic() + min(20, max(0, deadline - time.monotonic()) / 2))

        def lookup(provider):
            rejected = []
            try:
                if provider == "arquivo":
                    found = self._arquivo(lookup_deadline, cutoff, url=url, limit=3, rejected=rejected)
                elif provider == "wayback":
                    found = self._wayback(lookup_deadline, cutoff, url)
                elif provider == "keenable":
                    page = self.keenable.fetch(url, cutoff, lookup_deadline)
                    found = []
                    if page:
                        ref = self._reference(
                            "keenable", page["url"], stamp_for(page["captured_at"]), {}, cutoff
                        )
                        preloaded[(ref.provider, ref.url, ref.stamp)] = page
                        found.append(ref)
                else:
                    found = self._commoncrawl(lookup_deadline, cutoff, url)
                return found, self.report(
                    provider,
                    candidates=len(found),
                    rejected_candidates=rejected,
                    **({"status": "partial"} if rejected else {}),
                )
            except (ArchiveError, ValueError, KeyError, TypeError, OverflowError) as exc:
                return [], self.report(provider, self._safe_error(exc))

        with ThreadPoolExecutor(max_workers=len(self.providers)) as pool:
            for found, report in pool.map(lookup, self.providers):
                refs.extend(found)
                reports.append(report)
        failures = []
        for ref in sorted(refs, key=lambda r: r.captured_at, reverse=True):
            try:
                page = preloaded.get((ref.provider, ref.url, ref.stamp)) or self._load(ref, cutoff, deadline)
                return {
                    **page,
                    "id": self._token(ref, page),
                    "requested_url": url,
                    "resolution": {
                        "pinned": False,
                        "selection": "latest_verified_within_bounded_lookup",
                        "exhaustive": False,
                        "providers": reports,
                        "replay_failures": failures,
                        "commoncrawl_collections_limit": self.cc_collections,
                    },
                }
            except (ArchiveError, ValueError, KeyError, TypeError, OverflowError) as exc:
                failures.append(self.report(ref.provider, self._safe_error(exc)))
        return {
            "missing": True,
            "incomplete": bool(failures) or any(r["status"] != "ok" for r in reports),
            "providers": reports,
            "replay_failures": failures,
            "exhaustive": False,
        }

    def search(self, query, as_of, k=5, allowed_domains=None, blocked_domains=None):
        if not isinstance(query, str) or not query.strip() or len(query) > 2000 or not 1 <= k <= 10:
            raise ValueError("query must contain 1–2000 characters; k must be 1–10")
        if allowed_domains and blocked_domains:
            raise ValueError("allowed_domains and blocked_domains are mutually exclusive")
        allowed, blocked = self._domains(allowed_domains), self._domains(blocked_domains)
        cutoff, deadline = timestamp(as_of), time.monotonic() + self.timeout
        hits, errors, seen = [], [], set()
        candidate_limit = min(30, k * 3)
        try:
            refs = self.candidates(deadline, cutoff, query=query, limit=candidate_limit, rejected=errors)
        except (ArchiveError, ValueError, KeyError, TypeError, OverflowError) as exc:
            refs = []
            errors.append(self.report("arquivo", self._safe_error(exc)))
        for ref in refs:
            host = (urlsplit(ref.url).hostname or "").encode("idna").decode().lower()

            def matches(domain):
                return host == domain or host.endswith("." + domain)

            if ref.url in seen or (allowed and not any(map(matches, allowed))) or any(map(matches, blocked)):
                continue
            try:
                page = self._load(ref, cutoff, deadline)
                hits.append(
                    {
                        key: value
                        for key, value in {
                            **page,
                            "id": self._token(ref, page),
                            "snippet": page["text"][:600],
                            "host": host,
                        }.items()
                        if key != "text"
                    }
                )
                seen.add(ref.url)
                if len(hits) == k:
                    break
            except (ArchiveError, ValueError, KeyError, TypeError, OverflowError) as exc:
                errors.append(self.report(ref.provider, self._safe_error(exc)))
        return {
            "query": query,
            "as_of": cutoff,
            "hits": hits,
            "engine": "hosted-archives-v1",
            "providers": [
                self.report(p, candidates=sum(r.provider == p for r in refs))
                for p in (["arquivo", "keenable"] if self.keenable else ["arquivo"])
            ]
            if not errors
            else errors,
            "partial": bool(errors) or len(hits) < k,
            "truncated": len(refs) >= candidate_limit,
            "ranking_warning": WARNING,
            "coverage": (
                "Arquivo.pt and Keenable historical indexes; not the entire web"
                if self.keenable
                else "Arquivo.pt keyword index; not the entire web"
            ),
            "version_selection": "verified matching captures; not latest-per-URL snapshot search",
            "persistent_capture_storage": False,
        }

    @staticmethod
    def _domains(values):
        if values is None:
            return []
        if not isinstance(values, list) or len(values) > 100:
            raise ValueError("at most 100 domain filters are allowed")
        result = []
        for domain in values:
            try:
                domain = domain.lower().rstrip(".").encode("idna").decode()
            except (AttributeError, UnicodeError) as exc:
                raise ValueError("invalid domain filter") from exc
            if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", domain):
                raise ValueError("invalid domain filter")
            if any(
                not part or len(part) > 63 or part.startswith("-") or part.endswith("-")
                for part in domain.split(".")
            ):
                raise ValueError("invalid domain filter")
            result.append(domain)
        return result
