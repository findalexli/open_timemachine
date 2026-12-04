"""Independent regression checks for temporal isolation and archive identity."""

import pytest

from open_timemachine.core import Archive, canonical_url, timestamp


@pytest.fixture
def archive(tmp_path):
    return Archive(tmp_path / "archive.sqlite")


def test_version_selection_happens_before_query_matching(archive):
    url = "https://example.com/changing"
    archive.add_capture(url, "2026-01-01", "obsolete rarephrase")
    archive.add_capture(url, "2026-01-02", "replacement unrelated content")
    assert archive.search("rarephrase", "2026-01-01")["hits"]
    assert archive.search("rarephrase", "2026-01-02")["hits"] == []


def test_future_versions_cannot_change_historical_scores_or_view(archive):
    archive.add_capture("https://example.com/a", "2026-01-01", "alpha beta", title="alpha")
    archive.add_capture("https://example.com/b", "2026-01-01", "alpha gamma beta delta")
    before = archive.search("alpha", "2026-01-02")
    archive.add_capture("https://example.com/a", "2026-01-03", "alpha " * 1000)
    for i in range(20):
        archive.add_capture(f"https://future.example/{i}", "2026-01-03", "alpha alpha alpha")
    assert archive.search("alpha", "2026-01-02") == before


def test_cutoffs_with_same_eligible_versions_reuse_view(archive):
    archive.add_capture("https://example.com/a", "2026-01-01", "alpha")
    first = archive.search("alpha", "2026-01-02")
    second = archive.search("alpha", "2026-01-03")
    assert first["view_id"] == second["view_id"]
    assert first["hits"] == second["hits"]


def test_freeze_blocks_backfilled_captures_and_later_versions(archive):
    url = "https://example.com/a"
    original = archive.add_capture(url, "2026-01-01", "alpha original")
    snapshot = archive.freeze()["snapshot"]
    before = archive.search("alpha", "2026-02-01", snapshot=snapshot)
    archive.add_capture(url, "2026-01-02", "alpha revised")
    archive.add_capture("https://example.com/backfilled", "2025-12-01", "alpha backfill")
    assert archive.search("alpha", "2026-02-01", snapshot=snapshot) == before
    assert archive.fetch(url, "2026-02-01", snapshot=snapshot)["id"] == original
    assert archive.fetch("https://example.com/backfilled", "2026-02-01", snapshot=snapshot) is None


def test_cutoff_is_inclusive_to_microsecond_and_normalizes_offsets(archive):
    url = "https://example.com/a"
    archive.add_capture(url, "2026-01-01T12:00:00.000001Z", "alpha")
    assert archive.fetch(url, "2026-01-01T12:00:00.000000Z") is None
    assert archive.fetch(url, "2026-01-01T14:00:00.000001+02:00") is not None
    assert archive.fetch(url, "2026-01-01") is None


def test_published_date_does_not_admit_later_capture(archive):
    archive.add_capture(
        "https://example.com/a", "2026-03-01", "alpha future outcome", published_at="2025-01-01"
    )
    assert archive.search("alpha", "2026-02-01")["hits"] == []


def test_snapshot_and_ranking_independent_of_import_order(tmp_path):
    records = [
        ("https://example.com/b", "2026-01-01", "alpha beta"),
        ("https://example.com/a", "2026-01-01", "alpha beta"),
        ("https://example.com/c", "2026-01-01", "gamma delta"),
    ]
    first, second = Archive(tmp_path / "first.sqlite"), Archive(tmp_path / "second.sqlite")
    for record in records:
        first.add_capture(*record)
    for record in reversed(records):
        second.add_capture(*record)
    assert first.freeze() == second.freeze()
    assert first.search("alpha", "2026-01-02") == second.search("alpha", "2026-01-02")


def test_fetch_and_search_agree_on_selected_capture(archive):
    url = "https://example.com/a"
    archive.add_capture(url, "2026-01-01", "alpha original")
    archive.add_capture(url, "2026-01-02", "alpha updated")
    result = archive.search("alpha", "2026-01-02")["hits"][0]
    fetched = archive.fetch(url, "2026-01-02")
    assert (result["id"], result["text"], result["content_sha256"]) == (
        fetched["id"],
        fetched["text"],
        fetched["content_sha256"],
    )


def test_capture_metadata_conflict_cannot_rewrite_original(archive):
    url = "https://example.com/a"
    original = archive.add_capture(url, "2026-01-01", "alpha", title="original")
    with pytest.raises(ValueError, match="conflicting capture"):
        archive.add_capture(url, "2026-01-01", "alpha", title="rewritten title")
    assert archive.fetch(url, "2026-01-01")["id"] == original


def test_domain_filter_does_not_match_suffix_lookalike(archive):
    archive.add_capture("https://trusted.example/a", "2026-01-01", "alpha")
    archive.add_capture("https://sub.trusted.example/a", "2026-01-01", "alpha")
    archive.add_capture("https://untrusted.example/a", "2026-01-01", "alpha")
    archive.add_capture("https://trusted.example.evil.test/a", "2026-01-01", "alpha")
    hits = archive.search("alpha", "2026-01-02", allowed_domains=["trusted.example"])["hits"]
    assert {h["host"] for h in hits} == {"trusted.example", "sub.trusted.example"}


@pytest.mark.parametrize("offset", ["+00:60", "+01:99", "-02:75"])
def test_invalid_timezone_minutes_are_rejected(offset):
    with pytest.raises(ValueError):
        timestamp("2026-01-01T00:00:00" + offset)


def test_port_zero_does_not_alias_default_port():
    # Port zero may be rejected, but must never silently become HTTPS port 443.
    try:
        explicit = canonical_url("https://example.com:0/item")
    except ValueError:
        return
    assert explicit != canonical_url("https://example.com/item")
