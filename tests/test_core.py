import json

import pytest
from fastapi.testclient import TestClient

from open_timemachine import Archive
from open_timemachine.api import create_app
from open_timemachine.core import timestamp


@pytest.fixture
def archive(tmp_path):
    return Archive(tmp_path / "archive.sqlite")


def add(archive, url="https://example.org/story", date="2025-01-01", text="The election is uncertain", **kw):
    return archive.add_capture(url, date, text, **kw)


def test_fetch_latest_eligible_and_no_live_fallback(archive):
    add(archive)
    add(archive, date="2025-02-01", text="The winner is Alice")
    assert archive.fetch("https://example.org/story", "2025-01-31")["text"] == "The election is uncertain"
    assert archive.fetch("https://example.org/story", "2024-01-01") is None
    assert archive.search("Alice", "2025-01-31")["hits"] == []


def test_select_version_before_matching(archive):
    add(archive, text="unicorn")
    add(archive, date="2025-01-02", text="ordinary horse")
    assert not archive.search("unicorn", "2025-01-03")["hits"]


def test_future_cannot_change_ranking_or_scores(archive):
    add(archive, text="election forecast")
    add(archive, url="https://b.org", text="election election polls")
    before = archive.search("election", "2025-01-01")
    for i in range(60):
        add(archive, url=f"https://future.org/{i}", date="2025-02-01", text="election forecast")
    assert archive.search("election", "2025-01-01") == before


def test_snapshot_survives_backfilled_capture(archive):
    add(archive)
    snapshot = archive.freeze()["snapshot"]
    before = archive.search("election", "2025-01-31", snapshot=snapshot)
    add(archive, url="https://new.org", text="election", date="2025-01-02")
    assert archive.search("election", "2025-01-31", snapshot=snapshot) == before
    assert len(archive.search("election", "2025-01-31")["hits"]) == 2
    assert archive.freeze()["snapshot"] != snapshot
    assert archive.fetch("https://new.org", "2025-01-31", snapshot=snapshot) is None


def test_import_is_immutable_idempotent_and_manifest_stable(archive, tmp_path):
    first = add(archive)
    assert add(archive) == first
    with pytest.raises(ValueError, match="conflicting"):
        add(archive, text="rewritten")
    one = archive.freeze()
    assert archive.freeze() == one
    output = tmp_path / "export.jsonl"
    assert archive.export(output, one["snapshot"]) == 1
    row = json.loads(output.read_text())
    assert row["id"] == first


def test_publish_date_never_allows_late_capture(archive):
    add(archive, date="2025-02-01", published_at="2020-01-01")
    assert not archive.search("election", "2025-01-01")["hits"]


def test_exact_instant_timezone_and_invalid_cutoffs(archive):
    add(archive, date="2025-01-01T01:00:00+01:00")
    assert archive.fetch("https://example.org/story", "2025-01-01")
    assert not archive.fetch("https://example.org/story", "2024-12-31T23:59:59.999999Z")
    for value in ["2025-01-01T00:00:00", "yesterday", "2025-13-01", "2025-01-01 00:00:00Z"]:
        with pytest.raises(ValueError):
            timestamp(value)


def test_domain_boundary_and_fts_metacharacters(archive):
    for host in ["example.org", "sub.example.org", "evil-example.org"]:
        add(archive, url=f"https://{host}")
    hits = archive.search('election OR " ; title:', "2025-01-01", allowed_domains=["example.org"])["hits"]
    assert {h["host"] for h in hits} == {"example.org", "sub.example.org"}
    assert len(archive.search("election", "2025-01-01", blocked_domains=["example.org"])["hits"]) == 1
    with pytest.raises(ValueError):
        archive.search("a", "2025-01-01", snapshot="missing")


def test_pinned_api_and_archived_text(archive):
    add(archive)
    snapshot = archive.freeze()["snapshot"]
    client = TestClient(create_app(str(archive.path), snapshot))
    assert client.get("/health").json()["mode"] == "pinned"
    payload = {"query": "election", "as_of": "2025-01-01"}
    response = client.post("/search", json=payload)
    assert response.status_code == 200
    assert response.json()["snapshot"] == snapshot
    assert client.post("/search", json={**payload, "snapshot": "other"}).status_code == 409
    assert client.post("/search", json={**payload, "as_of": "yesterday"}).status_code == 422
    assert client.post("/fetch", json={"url": "https://absent.org", "as_of": "2025-01-01"}).status_code == 404
    assert (
        client.post("/fetch", json={"url": "https://example.org/story", "as_of": "2025-01-01"}).json()["text"]
        == "The election is uncertain"
    )


def test_identical_corpora_share_fts_view(archive):
    add(archive)
    first = archive.search("election", "2025-01-02")
    second = archive.search("election", "2025-01-03")
    assert first["view_id"] == second["view_id"]
    assert first["as_of"] != second["as_of"]
    assert len(list(archive.cache.glob("*.sqlite"))) == 1
