"""Immutable captures and cutoff-local FTS5 ranking.

Never query a present-day index and filter afterward: even its document-frequency
statistics would depend on the future. Each materialized view contains only the
latest eligible version of each URL, and gets its own FTS statistics.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

ENGINE_VERSION = "fts5-porter-unicode61-bm25-title3-v2"


def timestamp(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("timestamp must be a string")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        value += "T00:00:00Z"
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})", value):
        raise ValueError("use an RFC3339 timestamp with timezone, or YYYY-MM-DD (midnight UTC)")
    if value[-1] != "Z":
        hours, minutes = map(int, value[-5:].split(":"))
        if hours > 23 or minutes > 59:
            raise ValueError("invalid RFC3339 timezone offset")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    try:
        utc = dt.astimezone(timezone.utc)
    except OverflowError as error:
        # An otherwise parseable local year 0001/9999 can normalize beyond
        # datetime's supported UTC range. Treat this as invalid input, just as
        # malformed dates are, so archived publication metadata can be omitted.
        raise ValueError("timestamp normalizes outside the supported UTC year range 1–9999") from error
    return utc.isoformat(timespec="microseconds").replace("+00:00", "Z")


def canonical_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("URL must be an absolute HTTP(S) URL without credentials")
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    port = parsed.port
    if port is not None and (parsed.scheme, port) not in {("http", 80), ("https", 443)}:
        host += f":{port}"
    return urlunsplit((parsed.scheme, host, parsed.path or "/", parsed.query, ""))


def stable_json(obj: object) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(obj: object) -> str:
    return hashlib.sha256(stable_json(obj).encode()).hexdigest()


class Archive:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.cache = self.path.parent / (self.path.name + ".views")
        self.cache.mkdir(exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS captures (
                    id TEXT PRIMARY KEY, url TEXT NOT NULL, captured_at TEXT NOT NULL,
                    payload TEXT NOT NULL, UNIQUE(url,captured_at)
                );
                CREATE INDEX IF NOT EXISTS captures_time ON captures(captured_at,url);
                CREATE TABLE IF NOT EXISTS snapshots (id TEXT PRIMARY KEY, manifest TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS members (
                    snapshot TEXT NOT NULL, capture TEXT NOT NULL,
                    PRIMARY KEY(snapshot,capture)
                );
            """)

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    def add_capture(
        self,
        url: str,
        captured_at: str,
        text: str,
        title: str = "",
        published_at: str | None = None,
        source: str = "import",
        provenance: dict | None = None,
    ) -> str:
        if not isinstance(text, str) or not text.strip():
            raise ValueError("capture text must be nonempty")
        if not isinstance(title, str) or not isinstance(source, str) or not source:
            raise ValueError("title and nonempty source must be strings")
        payload = dict(
            url=canonical_url(url),
            captured_at=timestamp(captured_at),
            text=text,
            title=title,
            published_at=timestamp(published_at) if published_at else None,
            source=source,
            provenance=provenance or {},
            content_sha256=hashlib.sha256(text.encode()).hexdigest(),
        )
        capture_id = digest(payload)
        payload["id"] = capture_id
        with self._connect() as db:
            old = db.execute(
                "SELECT id FROM captures WHERE url=? AND captured_at=?",
                (payload["url"], payload["captured_at"]),
            ).fetchone()
            if old:
                if old["id"] != capture_id:
                    raise ValueError(
                        "conflicting capture for the same URL and timestamp; originals are immutable"
                    )
                return capture_id
            db.execute(
                "INSERT INTO captures VALUES (?,?,?,?)",
                (capture_id, payload["url"], payload["captured_at"], stable_json(payload)),
            )
        return capture_id

    def freeze(self) -> dict:
        with self._connect() as db:
            # One transaction prevents the manifest and membership from observing different corpora.
            db.execute("BEGIN IMMEDIATE")
            ids = [r[0] for r in db.execute("SELECT id FROM captures ORDER BY id")]
            manifest = {"format": "open_timemachine-corpus-v1", "capture_ids": ids, "count": len(ids)}
            snapshot = digest(manifest)
            manifest["snapshot"] = snapshot
            db.execute("INSERT OR IGNORE INTO snapshots VALUES (?,?)", (snapshot, stable_json(manifest)))
            db.executemany("INSERT OR IGNORE INTO members VALUES (?,?)", [(snapshot, x) for x in ids])
        return manifest

    def manifest(self, snapshot: str) -> dict:
        with self._connect() as db:
            row = db.execute("SELECT manifest FROM snapshots WHERE id=?", (snapshot,)).fetchone()
        if row is None:
            raise ValueError("unknown snapshot")
        return json.loads(row[0])

    def _eligible(self, as_of: str, snapshot: str | None = None) -> list[str]:
        cutoff = timestamp(as_of)
        params = [cutoff]
        membership = ""
        if snapshot:
            self.manifest(snapshot)
            membership = " AND id IN (SELECT capture FROM members WHERE snapshot=?)"
            params.append(snapshot)
        with self._connect() as db:
            rows = db.execute(
                """
                SELECT id FROM (
                    SELECT id, url, ROW_NUMBER() OVER (
                        PARTITION BY url ORDER BY captured_at DESC,id ASC
                    ) AS rank FROM captures WHERE captured_at <= ?
                """
                + membership
                + ") WHERE rank=1 ORDER BY url",
                params,
            ).fetchall()
        return [r[0] for r in rows]

    def fetch(self, url: str, as_of: str, snapshot: str | None = None) -> dict | None:
        cutoff, url = timestamp(as_of), canonical_url(url)
        params = [url, cutoff]
        membership = ""
        if snapshot:
            self.manifest(snapshot)
            membership = " AND id IN (SELECT capture FROM members WHERE snapshot=?)"
            params.append(snapshot)
        with self._connect() as db:
            row = db.execute(
                "SELECT payload FROM captures WHERE url=? AND captured_at<=?"
                + membership
                + " ORDER BY captured_at DESC,id ASC LIMIT 1",
                params,
            ).fetchone()
        return json.loads(row[0]) if row else None

    def _view(self, capture_ids: list[str]) -> tuple[str, Path]:
        view_id = digest(
            {
                "captures": capture_ids,
                "engine": ENGINE_VERSION,
                "sqlite": sqlite3.sqlite_version,
            }
        )
        path = self.cache / (view_id + ".sqlite")
        if path.exists():
            return view_id, path
        fd, temporary = tempfile.mkstemp(dir=self.cache, suffix=".tmp")
        os.close(fd)
        try:
            with closing(sqlite3.connect(temporary)) as db, db, self._connect() as source:
                db.execute("CREATE VIRTUAL TABLE search USING fts5(title,text,tokenize='porter unicode61')")
                db.execute("CREATE TABLE docs (id INTEGER PRIMARY KEY, url TEXT, capture_id TEXT)")
                for i, capture_id in enumerate(capture_ids, 1):
                    doc = json.loads(
                        source.execute("SELECT payload FROM captures WHERE id=?", (capture_id,)).fetchone()[0]
                    )
                    db.execute(
                        "INSERT INTO search(rowid,title,text) VALUES (?,?,?)", (i, doc["title"], doc["text"])
                    )
                    db.execute("INSERT INTO docs VALUES (?,?,?)", (i, doc["url"], capture_id))
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return view_id, path

    def search(
        self,
        query: str,
        as_of: str,
        k: int = 10,
        snapshot: str | None = None,
        allowed_domains: list[str] | None = None,
        blocked_domains: list[str] | None = None,
    ) -> dict:
        if not isinstance(query, str) or not query.strip() or len(query) > 2000:
            raise ValueError("query must contain 1–2000 characters")
        if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= 100:
            raise ValueError("k must be between 1 and 100")
        if allowed_domains and blocked_domains:
            raise ValueError("allowed_domains and blocked_domains are mutually exclusive")
        cutoff = timestamp(as_of)
        docs = self._eligible(cutoff, snapshot)
        view_id, path = self._view(docs)
        # Quote tokens so user text cannot invoke FTS operators or column selectors.
        tokens = list(dict.fromkeys(re.findall(r"\w+", query, re.UNICODE)))[:64]
        expression = " OR ".join('"' + t + '"' for t in tokens)
        hits = []
        if expression:

            def domain_matches(host, domains):
                return any(host == d.lower() or host.endswith("." + d.lower()) for d in domains)

            with (
                closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db,
                self._connect() as source,
            ):
                rows = db.execute(
                    """SELECT d.capture_id,bm25(search,3.0,1.0) AS score,
                    snippet(search,1,'','', ' … ',48) FROM search
                    JOIN docs d ON d.id=search.rowid WHERE search MATCH ? ORDER BY score,d.url""",
                    (expression,),
                )
                for capture_id, score, snippet in rows:
                    doc = json.loads(
                        source.execute("SELECT payload FROM captures WHERE id=?", (capture_id,)).fetchone()[0]
                    )
                    host = urlsplit(doc["url"]).hostname
                    if allowed_domains and not domain_matches(host, allowed_domains):
                        continue
                    if blocked_domains and domain_matches(host, blocked_domains):
                        continue
                    hits.append({**doc, "snippet": snippet, "score": -score, "host": host})
                    if len(hits) == k:
                        break
        return {
            "query": query,
            "as_of": cutoff,
            "snapshot": snapshot,
            "view_id": view_id,
            "engine": ENGINE_VERSION,
            "eligible_documents": len(docs),
            "hits": hits,
        }

    def export(self, path: str | Path, snapshot: str | None = None) -> int:
        ids = set(self.manifest(snapshot)["capture_ids"]) if snapshot else None
        with self._connect() as db, open(path, "w", encoding="utf-8") as out:
            count = 0
            for row in db.execute("SELECT id,payload FROM captures ORDER BY id"):
                if ids is None or row[0] in ids:
                    out.write(row[1] + "\n")
                    count += 1
        return count
