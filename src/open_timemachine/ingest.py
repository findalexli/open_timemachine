"""Import archived bytes, never refetch a live page to fill archive gaps.

Archive timestamps are evidence supplied by the archive operator, not a
cryptographic proof that these bytes existed at that historical time.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
from datetime import datetime, timezone
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
import webencodings
from bs4 import BeautifulSoup
from warcio.archiveiterator import ArchiveIterator

from open_timemachine.core import canonical_url, digest, timestamp

MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_RANGE_BYTES = 16 * 1024 * 1024
MAX_INDEX_BYTES = 2 * 1024 * 1024
EXTRACTOR_VERSION = "open_timemachine-html-v3-explicit-web-encoding"


class CaptureArchive(Protocol):
    def add_capture(self, **fields: Any) -> str: ...


def _timestamp(value: str) -> datetime:
    return datetime.fromisoformat(timestamp(value).replace("Z", "+00:00"))


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _url(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("URL must be a string")
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or any(character.isspace() for character in value)
    ):
        raise ValueError("expected an absolute HTTP(S) URL without credentials or fragment")
    return value


def _stats() -> dict[str, Any]:
    return {"imported": 0, "skipped": 0, "rejected": 0, "errors": []}


def _reject(stats: dict[str, Any], location: str, error: Exception) -> None:
    stats["rejected"] += 1
    # Bound error reporting for large corrupt input files.
    if len(stats["errors"]) < 100:
        stats["errors"].append({"location": location, "error": str(error)})


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def import_jsonl(archive: CaptureArchive, path: str | Path) -> dict[str, Any]:
    """Import explicit capture records; malformed lines are reported and skipped."""
    path = Path(path)
    stats = _stats()
    file_hash = _file_hash(path)
    with path.open("r", encoding="utf-8") as stream:
        for number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
                if not isinstance(item, dict):
                    raise ValueError("each JSONL record must be an object")
                provenance = item.get("provenance", {})
                if not isinstance(provenance, dict):
                    raise ValueError("provenance must be an object")
                captured_at = _iso(_timestamp(item["captured_at"]))
                if not isinstance(item["text"], str) or not item["text"].strip():
                    raise ValueError("text must be a non-empty string")
                if not isinstance(item.get("title", ""), str):
                    raise ValueError("title must be a string")
                published = item.get("published_at")
                if published is not None:
                    published = _iso(_timestamp(published))
                fields = {
                    "url": _url(item["url"]),
                    "captured_at": captured_at,
                    "text": item["text"],
                    "title": item.get("title", ""),
                    "published_at": published,
                    "source": item.get("source", "jsonl"),
                    "provenance": provenance,
                }
                if "id" in item or "content_sha256" in item:
                    # Open Time Machine exports already carry capture identity. Verify
                    # it and preserve provenance exactly so mirrors reproduce
                    # the same corpus manifest, independent of JSONL formatting.
                    identity = {
                        **fields,
                        "url": canonical_url(fields["url"]),
                        "captured_at": timestamp(captured_at),
                        "published_at": timestamp(published) if published is not None else None,
                        "content_sha256": hashlib.sha256(item["text"].encode()).hexdigest(),
                    }
                    if item.get("content_sha256") != identity["content_sha256"]:
                        raise ValueError("exported content_sha256 does not match capture text")
                    if item.get("id") != digest(identity):
                        raise ValueError("exported capture id does not match normalized record")
                else:
                    fields["provenance"] = {
                        **provenance,
                        "importer": "jsonl-v1",
                        "input_sha256": file_hash,
                        "line": number,
                    }
                archive.add_capture(**fields)
                stats["imported"] += 1
            except (ValueError, TypeError, KeyError) as error:
                _reject(stats, f"line {number}", error)
    return stats


def _header_encoding(content_type: str):
    message = Message()
    message["Content-Type"] = content_type
    label = message.get_content_charset()
    return webencodings.lookup(label) if label else None


class _CharsetPrescanner(HTMLParser):
    """Read declared encodings from the first 1024 bytes, without guessing."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.encoding = None

    def handle_starttag(self, tag, attrs):
        if self.encoding is not None or tag != "meta":
            return
        attributes = {}
        for name, value in attrs:
            attributes.setdefault(name, value)
        label = attributes.get("charset")
        if label:
            candidate = webencodings.lookup(label)
        elif str(attributes.get("http-equiv", "")).lower() == "content-type":
            candidate = _header_encoding(attributes.get("content") or "")
        else:
            return
        if candidate is not None:
            # HTML's metadata prescan overrides these labels; a real BOM is
            # still handled first by webencodings.decode below.
            if candidate.name in {"utf-16be", "utf-16le"}:
                candidate = webencodings.UTF8
            elif candidate.name == "x-user-defined":
                candidate = webencodings.lookup("windows-1252")
            self.encoding = candidate


def _decode_payload(payload: bytes, content_type: str) -> tuple[str, str]:
    """BOM > recognized HTTP charset > HTML metadata > UTF-8 replacement.

    WHATWG labels and BOM handling come from the pinned webencodings package.
    BeautifulSoup receives Unicode, so installing/removing optional charset
    detectors cannot change archived text or capture identities.
    """
    encoding = _header_encoding(content_type)
    if encoding is None and content_type.split(";", 1)[0].strip().lower() != "text/plain":
        scanner = _CharsetPrescanner()
        scanner.feed(payload[:1024].decode("latin-1"))
        scanner.close()
        encoding = scanner.encoding
    text, used_encoding = webencodings.decode(payload, encoding or webencodings.UTF8, errors="replace")
    return text, used_encoding.name


def _extract(payload: bytes | str, content_type: str) -> tuple[str, str, str | None]:
    """Deterministic extraction using only metadata inside the archived payload."""
    def scalar_text(value: str) -> str:
        # Preserve raw archive bytes and their digest; extracted text must be
        # representable in PostgreSQL JSONB and the UTF-8 search projection.
        return re.sub("[\x00\ud800-\udfff]", "\ufffd", value)

    decoded = _decode_payload(payload, content_type)[0] if isinstance(payload, bytes) else payload
    if content_type.split(";", 1)[0].strip().lower() == "text/plain":
        return "", scalar_text(decoded.strip()), None
    soup = BeautifulSoup(decoded, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    published_at = None
    for metadata in soup.find_all("meta"):
        key = str(metadata.get("property") or metadata.get("name") or "").lower()
        if key in {"article:published_time", "datepublished", "pubdate", "date"}:
            try:
                published_at = _iso(_timestamp(str(metadata.get("content", "")).strip()))
            except ValueError:
                continue
            break
    for node in soup(["script", "style", "noscript", "template", "head"]):
        node.decompose()
    text = "\n".join(part.strip() for part in soup.get_text("\n").splitlines() if part.strip())
    return scalar_text(title), scalar_text(text), published_at


def _capture_fields(record: Any, provenance: dict[str, Any]) -> dict[str, Any] | None:
    if record.rec_type != "response" or record.http_headers is None:
        return None
    status = record.http_headers.get_statuscode()
    if not status or not re.fullmatch(r"2\d\d", status):
        return None
    content_type = record.http_headers.get_header("Content-Type") or ""
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime not in {"text/html", "application/xhtml+xml", "text/plain"}:
        return None
    if record.rec_headers.get_header("WARC-Truncated"):
        raise ValueError("truncated WARC response cannot represent a complete capture")
    captured_at = _iso(_timestamp(record.rec_headers.get_header("WARC-Date")))
    url = _url(record.rec_headers.get_header("WARC-Target-URI"))
    payload = record.content_stream().read(MAX_BODY_BYTES + 1)
    if len(payload) > MAX_BODY_BYTES:
        raise ValueError("decoded response body exceeds 8 MiB")
    decoded, encoding = _decode_payload(payload, content_type)
    title, text, published_at = _extract(decoded, content_type)
    if not text:
        raise ValueError("archived response has no extractable text")
    return {
        "url": url,
        "captured_at": captured_at,
        "text": text,
        "title": title,
        "published_at": published_at,
        "source": "warc",
        "provenance": {
            **provenance,
            "extractor": EXTRACTOR_VERSION,
            "decoded_encoding": encoding,
            "payload_sha256": hashlib.sha256(payload).hexdigest(),
            "warc_record_id": record.rec_headers.get_header("WARC-Record-ID"),
            "warc_payload_digest": record.rec_headers.get_header("WARC-Payload-Digest"),
            "http_status": status,
            "content_type": content_type,
        },
    }


def import_warc(
    archive: CaptureArchive,
    path: str | Path,
    *,
    resume_checkpoint: dict[str, Any] | None = None,
    on_checkpoint: Any | None = None,
    checkpoint_every: int = 100,
) -> dict[str, Any]:
    """Stream WARC records with optional durable progress after completed writes.

    Checkpoints are trusted operator state, not client-supplied skip offsets.
    They bind the input bytes and extractor version, carry coherent cumulative
    counts and are integrity-checked before any record can be skipped. Prefix
    records still pass through warcio, but avoid extraction and backend writes.
    """
    if isinstance(checkpoint_every, bool) or not isinstance(checkpoint_every, int) or checkpoint_every < 1:
        raise ValueError("checkpoint_every must be a positive integer")
    if on_checkpoint is not None and not callable(on_checkpoint):
        raise ValueError("on_checkpoint must be callable")
    path = Path(path)
    stats = _stats()
    file_hash = _file_hash(path)
    resume_record, was_complete = 0, False
    if resume_checkpoint is not None:
        # JSON round-trip detaches mutable stats/errors supplied by the caller.
        try:
            checkpoint = json.loads(json.dumps(resume_checkpoint))
            checksum = checkpoint.pop("checkpoint_sha256")
            if set(checkpoint) != {"format", "input_sha256", "extractor", "completed_record", "stats", "complete"}:
                raise ValueError("invalid checkpoint fields")
            if checksum != digest(checkpoint):
                raise ValueError("checkpoint integrity checksum mismatch")
            if checkpoint["format"] != "warc-record-checkpoint-v1":
                raise ValueError("unsupported checkpoint format")
            if checkpoint["input_sha256"] != file_hash:
                raise ValueError("checkpoint input SHA-256 does not match WARC bytes")
            if checkpoint["extractor"] != EXTRACTOR_VERSION:
                raise ValueError("checkpoint extractor version is incompatible")
            resume_record, was_complete = checkpoint["completed_record"], checkpoint["complete"]
            if type(resume_record) is not int or resume_record < 0 or type(was_complete) is not bool:
                raise ValueError("invalid checkpoint record/completion state")
            stats = checkpoint["stats"]
            if not isinstance(stats, dict) or set(stats) != {"imported", "skipped", "rejected", "errors"}:
                raise ValueError("invalid checkpoint statistics")
            if any(type(stats[key]) is not int or stats[key] < 0 for key in ("imported", "skipped", "rejected")):
                raise ValueError("invalid checkpoint counts")
            if sum(stats[key] for key in ("imported", "skipped", "rejected")) != resume_record:
                raise ValueError("checkpoint counts do not equal its completed record")
            if not isinstance(stats["errors"], list) or len(stats["errors"]) != min(stats["rejected"], 100):
                raise ValueError("invalid checkpoint rejected-record details")
            previous_error = 0
            for error in stats["errors"]:
                if not isinstance(error, dict) or set(error) != {"location", "error"} or not isinstance(error["error"], str):
                    raise ValueError("invalid checkpoint error entry")
                match = re.fullmatch(r"record ([1-9][0-9]*)", error["location"])
                if not match or not previous_error < int(match[1]) <= resume_record:
                    raise ValueError("invalid checkpoint error record ordinal")
                previous_error = int(match[1])
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError("invalid WARC checkpoint") from error
    completed, last_saved, observed = resume_record, resume_record, 0

    def save_checkpoint(*, complete: bool = False) -> None:
        nonlocal last_saved
        if on_checkpoint is None:
            return
        checkpoint = {
            "format": "warc-record-checkpoint-v1", "input_sha256": file_hash,
            "extractor": EXTRACTOR_VERSION, "completed_record": completed,
            "stats": json.loads(json.dumps(stats)), "complete": complete,
        }
        checkpoint["checkpoint_sha256"] = digest(checkpoint)
        on_checkpoint(checkpoint)
        last_saved = completed

    try:
        with path.open("rb") as stream:
            for number, record in enumerate(ArchiveIterator(stream), start=1):
                observed = number
                if number <= resume_record:
                    continue
                if was_complete:
                    raise ValueError("completed checkpoint does not reach WARC end")
                try:
                    fields = _capture_fields(
                        record,
                        {"importer": "warc-v1", "input_sha256": file_hash, "record": number},
                    )
                    if fields is None:
                        stats["skipped"] += 1
                    else:
                        archive.add_capture(**fields)
                        stats["imported"] += 1
                except (ValueError, TypeError, KeyError) as error:
                    _reject(stats, f"record {number}", error)
                # This boundary includes successful writes, deliberate skips
                # and fully recorded rejections, but never an interrupted write.
                completed = number
                if completed - last_saved >= checkpoint_every:
                    save_checkpoint()
        if observed < resume_record:
            raise ValueError("checkpoint completed record exceeds WARC length")
    except Exception:
        if completed > last_saved:
            try:
                save_checkpoint()
            except Exception:
                # Keep the original failure. Previously persisted checkpoints
                # remain valid; unacknowledged records replay idempotently.
                pass
        raise
    save_checkpoint(complete=True)
    return stats


def _download(
    client: httpx.Client,
    url: str,
    *,
    max_bytes: int,
    expected_range: tuple[int, int] | None = None,
    params: dict[str, Any] | None = None,
) -> bytes | None:
    headers = {"Accept-Encoding": "identity", "User-Agent": "Open Time MachineArchive/0.1"}
    if expected_range is not None:
        start, end = expected_range
        headers["Range"] = f"bytes={start}-{end}"
    with client.stream("GET", url, params=params, headers=headers, follow_redirects=False) as response:
        if response.status_code == 404 and expected_range is None:
            return None
        response.raise_for_status()
        if expected_range is not None:
            if response.status_code != 206:
                raise ValueError("archive server did not honor the byte range (HTTP 206 required)")
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", response.headers.get("Content-Range", ""))
            if not match or (int(match[1]), int(match[2])) != expected_range:
                raise ValueError("archive response Content-Range does not match the requested record")
            if match[3] != "*" and int(match[3]) <= expected_range[1]:
                raise ValueError("invalid archive total length in Content-Range")
        encoding = response.headers.get("Content-Encoding", "identity").lower()
        if encoding != "identity":
            raise ValueError("unexpected HTTP content encoding on archived bytes")
        result = bytearray()
        for chunk in response.iter_bytes():
            result.extend(chunk)
            if len(result) > max_bytes:
                raise ValueError("archive response exceeded download bound")
        if expected_range is not None and len(result) != expected_range[1] - expected_range[0] + 1:
            raise ValueError("archive response length does not match requested byte range")
        return bytes(result)


def import_common_crawl(
    archive: CaptureArchive,
    url: str,
    index: str,
    as_of: str,
    limit: int = 5,
    *,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Import at most `limit` captures for one exact URL from one named CC crawl.

    This is a bounded seed importer, not a full-text search of Common Crawl.
    `index` is e.g. CC-MAIN-2025-30. Network and evidence mismatches fail closed.
    """
    url = _url(url)
    if "*" in url:
        raise ValueError("wildcard Common Crawl queries are not supported")
    if not re.fullmatch(r"CC-MAIN-\d{4}-\d{2}", index):
        raise ValueError("index must have the form CC-MAIN-YYYY-WW")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer between 1 and 100")
    cutoff = _timestamp(as_of)
    if client is None:
        with httpx.Client(timeout=30.0, follow_redirects=False) as managed:
            return import_common_crawl(archive, url, index, as_of, limit, client=managed)
    stats = _stats()
    index_url = f"https://index.commoncrawl.org/{index}-index"
    raw_index = _download(
        client,
        index_url,
        max_bytes=MAX_INDEX_BYTES,
        params={
            "url": url,
            "matchType": "exact",
            "output": "json",
            "filter": "=status:200",
            "to": cutoff.strftime("%Y%m%d%H%M%S"),
            "sort": "reverse",
            "limit": limit,
        },
    )
    if raw_index is None:
        return stats
    rows = [json.loads(line) for line in raw_index.splitlines() if line.strip()]
    if len(rows) > limit:
        raise ValueError("Common Crawl index returned more records than the requested limit")
    for row in rows:
        if not isinstance(row, dict) or row.get("url") != url:
            raise ValueError("Common Crawl index returned a different URL")
        stamp = row.get("timestamp", "")
        if not isinstance(stamp, str) or not re.fullmatch(r"\d{14}", stamp):
            raise ValueError("missing or invalid Common Crawl capture timestamp")
        capture_time = datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        if capture_time > cutoff:
            raise ValueError("Common Crawl index returned a capture after the cutoff")
        if str(row.get("status")) != "200":
            raise ValueError("Common Crawl index returned a non-success response")
        filename = row.get("filename", "")
        if (
            not isinstance(filename, str)
            or not filename.startswith(f"crawl-data/{index}/")
            or not filename.endswith(".warc.gz")
            or not re.fullmatch(r"[A-Za-z0-9_./-]+", filename)
            or any(part in {".", "..", ""} for part in filename.split("/"))
        ):
            raise ValueError("invalid Common Crawl WARC object path")
        offset = int(row["offset"])
        length = int(row["length"])
        if offset < 0 or not 0 < length <= MAX_RANGE_BYTES:
            raise ValueError("invalid or oversized Common Crawl byte range")
        archive_url = f"https://data.commoncrawl.org/{filename}"
        raw = _download(
            client, archive_url, max_bytes=length, expected_range=(offset, offset + length - 1)
        )
        assert raw is not None
        fields_list = []
        for record in ArchiveIterator(io.BytesIO(raw)):
            fields = _capture_fields(
                record,
                {
                    "importer": "common-crawl-v1",
                    "index": index,
                    "index_response_sha256": hashlib.sha256(raw_index).hexdigest(),
                    "archive_url": archive_url,
                    "offset": offset,
                    "length": length,
                    "raw_sha256": hashlib.sha256(raw).hexdigest(),
                    "cdx_timestamp": stamp,
                    "cdx_digest": row.get("digest"),
                },
            )
            if fields is not None:
                fields_list.append(fields)
        if len(fields_list) != 1:
            raise ValueError("Common Crawl byte range must contain exactly one supported response")
        fields = fields_list[0]
        warc_time = _timestamp(fields["captured_at"])
        if fields["url"] != row["url"]:
            raise ValueError("WARC target URL does not match the Common Crawl index")
        if warc_time.replace(microsecond=0) != capture_time:
            raise ValueError("WARC capture time does not match the Common Crawl index")
        if warc_time > cutoff:
            raise ValueError("WARC capture time is after the requested cutoff")
        fields["source"] = "common_crawl"
        archive.add_capture(**fields)
        stats["imported"] += 1
    return stats
