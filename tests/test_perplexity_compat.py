import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from open_timemachine.core import timestamp
from open_timemachine.hosted import ArchiveError, Reference
from open_timemachine.hosted_service import create_app
from open_timemachine.perplexity_compat import DomainFilter, snapshot

KEY = "test-compatible-key-012345678901234567890"
NOW = datetime.now(timezone.utc)
CUTOFF = (NOW - timedelta(days=30)).replace(microsecond=0)
STAMP = (CUTOFF - timedelta(days=1)).strftime("%Y%m%d%H%M%S")
URL = "https://example.org/articles/climate"


class Archives:
    timeout = 5

    def __init__(self):
        self.lookups, self.fetches = [], []
        self.text = "Climate observations from an archived page."
        self.missing = self.incomplete = self.fail = False

    def close(self):
        pass

    def _arquivo(self, deadline, cutoff, **kwargs):
        self.lookups.append(kwargs)
        if self.fail:
            raise ArchiveError("archive_network_error")
        return [Reference("arquivo", URL, STAMP, {})]

    def fetch(self, url, as_of, *, deadline=None):
        self.fetches.append((url, as_of, deadline))
        if self.missing:
            return {"missing": True, "incomplete": self.incomplete}
        return {
            "url": URL,
            "title": "Historical observations",
            "text": self.text,
            "captured_at": timestamp(CUTOFF.isoformat()),
            "published_at": timestamp((CUTOFF - timedelta(days=5)).isoformat()),
            "resolution": {"providers": [{"provider": "arquivo", "status": "ok"}]},
            "provenance": {"content_type": "text/html"},
            "language": "en",
        }


@pytest.fixture
def api():
    backend = Archives()
    with TestClient(create_app(api_key=KEY, backend=backend)) as client:
        client.headers["Authorization"] = "Bearer " + KEY
        yield client, backend


def search_body(**extra):
    return {"query": "climate", "snapshot_as_of": CUTOFF.isoformat(), **extra}


def context_body(**extra):
    return {"urls": [URL], "snapshot_as_of": CUTOFF.isoformat(), **extra}


def test_official_python_sdk_search_and_context(api):
    from perplexity import Perplexity

    http, backend = api
    sdk = Perplexity(
        api_key=KEY,
        base_url="http://testserver",
        http_client=http,
        max_retries=0,
        _strict_response_validation=True,
    )
    search = sdk.search.create(
        query=["climate", "observations"],
        snapshot_as_of=CUTOFF,
        max_results=20,
        display_server_time=True,
        search_domain_filter=["example.org/articles", "-example.org/ads"],
        search_language_filter=["en"],
    )
    assert search.results[0].url == URL
    assert search.results[0].date == (CUTOFF - timedelta(days=5)).strftime("%Y-%m-%d")
    assert search.server_time.endswith("s")
    assert len(backend.lookups) == 2
    assert backend.lookups[0]["sites"] == ["*.example.org"]
    assert backend.lookups[0]["language"] == "en"
    context = sdk.context.create(urls=[search.results[0].url, "invalid", URL], snapshot_as_of=CUTOFF)
    assert [r.status.type for r in context.results] == ["ok", "invalid_url", "ok"]
    assert context.results[0].markdown == backend.text
    assert context.results[0].metadata.origin == "cached"
    assert context.usage.fetched_urls == 2
    assert context.usage.cost.total_cost == 0


def test_wire_shapes_headers_and_no_fabricated_dates(api):
    c, _ = api
    r = c.post("/search", json=search_body())
    assert r.status_code == 200
    assert set(r.json()) == {"id", "results"}
    assert r.headers["X-Request-Id"] == r.json()["id"]
    assert r.headers["X-Open-TimeMachine-Coverage"] == "arquivo-keyword-index"
    assert "last_updated" not in r.json()["results"][0]
    r = c.post("/v1/context", json=context_body(formats=[]))
    assert r.headers["X-Request-Id"] == r.json()["request_id"]
    assert set(r.json()["results"][0]) == {"url", "status", "metadata"}
    assert "fetched_at" not in r.json()["results"][0]["metadata"]
    assert "captured_at" not in r.json()["results"][0]["metadata"]


def test_auth_and_error_shape(api):
    c, _ = api
    c.headers["Authorization"] = "Bearer wrong"
    r = c.post("/search", json=search_body())
    assert r.status_code == 401
    assert r.json()["error"]["type"] == "invalid_api_key"
    assert r.json()["error"]["code"] == 401


@pytest.mark.parametrize(
    "change",
    [
        {"query": []},
        {"query": ["x"] * 6},
        {"query": "界" * 2731},
        {"query": " "},
        {"max_results": 21},
        {"max_results": True},
        {"snapshot_as_of": "2020-01-01"},
        {"snapshot_as_of": "2020-01-01T00:00:00Z"},
        {"snapshot_as_of": (NOW + timedelta(days=1)).isoformat()},
        {"search_recency_filter": "day"},
        {"country": "US"},
        {"search_type": "people"},
        {"search_language_filter": ["xx"]},
        {"max_results": None},
        {"typo": True},
    ],
)
def test_invalid_or_unsupported_search_is_explicit(api, change):
    c, b = api
    r = c.post("/search", json=search_body(**change))
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == 400
    assert not b.lookups


@pytest.mark.parametrize(
    "change",
    [
        {"urls": []},
        {"urls": [URL] * 51},
        {"timeout_ms": 999},
        {"timeout_ms": True},
        {"formats": ["html"]},
        {"formats": ["links"]},
        {"formats": ["highlights"]},
        {"highlights": {"query": "x"}},
        {"criteria": {"x": {}}},
        {"cache_only": False},
        {"max_age_seconds": 1},
        {"if_modified_since": "yesterday"},
    ],
)
def test_invalid_context_is_explicit(api, change):
    c, b = api
    r = c.post("/v1/context", json=context_body(**change))
    assert r.status_code == 400, r.text
    assert not b.fetches


def test_batch_order_duplicates_failures_and_deadline(api):
    c, b = api
    r = c.post("/v1/context", json=context_body(urls=[URL, "bad", URL], timeout_ms=1000)).json()
    assert [x["url"] for x in r["results"]] == [URL, "bad", URL]
    assert len(b.fetches) == 1
    assert b.fetches[0][2] <= time.monotonic() + 1
    b.missing = True
    assert c.post("/v1/context", json=context_body()).json()["results"][0]["status"]["type"] == "no_content"
    b.incomplete = True
    assert c.post("/v1/context", json=context_body()).json()["results"][0]["status"]["type"] == "crawl_failed"


def test_obsolete_matching_capture_is_not_returned(api):
    c, b = api
    b.text = "A later archived rewrite with unrelated words."
    r = c.post("/search", json=search_body())
    assert r.status_code == 200 and r.json()["results"] == []
    assert b.fetches


def test_search_provider_outage_is_not_empty_success(api):
    c, b = api
    b.fail = True
    r = c.post("/search", json=search_body())
    assert r.status_code == 503 and r.json()["error"]["type"] == "server_error"


def test_domain_boundaries_and_mixed_rules():
    f = DomainFilter(["example.org/articles", "-example.org/articles/ads"])
    assert f.accepts("https://www.example.org/articles/a")
    assert not f.accepts("https://example.org/articles-other/a")
    assert not f.accepts("https://example.org/articles/ads/a")
    assert not f.accepts("https://example.org.evil.test/articles/a")
    assert DomainFilter([".gov"]).accepts("https://nasa.gov/a")
    assert DomainFilter([".gov"]).archive_sites() is None


def test_highlights_budget_and_no_unsolicited_formats(api):
    c, b = api
    b.text = "Climate é observations" * 20
    data = c.post(
        "/v1/context",
        json=context_body(
            formats=["highlights"], highlights={"query": "observations", "max_tokens_per_url": 17}
        ),
    ).json()
    result = data["results"][0]
    assert len(result["highlights"].encode()) <= 17
    assert "markdown" not in result


def test_context_retained_memory_budget(api, monkeypatch):
    import open_timemachine.perplexity_compat as module

    c, _ = api
    monkeypatch.setattr(module, "MAX_RESPONSE_BYTES", 2)
    result = c.post("/v1/context", json=context_body()).json()
    assert result["results"][0]["status"]["type"] == "crawl_failed"
    assert result["usage"]["fetched_urls"] == 0


def test_snapshot_boundaries():
    assert snapshot((NOW - timedelta(days=365)).isoformat(), now=NOW)
    with pytest.raises(ValueError):
        snapshot((NOW - timedelta(days=365, seconds=1)).isoformat(), now=NOW)


def test_malformed_and_oversized_json(api):
    c, b = api
    for path in ["/search", "/v1/context"]:
        r = c.post(path, content="{", headers={"Content-Type": "application/json"})
        assert r.status_code == 400 and "error" in r.json()
        r = c.post(path, content="x" * (512 * 1024 + 1))
        assert r.status_code == 400 and "error" in r.json()
    assert not b.fetches and not b.lookups


def test_maximum_search_results_and_batch_limits(api, monkeypatch):
    c, b = api
    original_fetch = b.fetch

    def candidates(*args, **kwargs):
        return [Reference("arquivo", URL + "/" + str(i), STAMP, {}) for i in range(20)]

    def fetched(url, as_of, **kwargs):
        page = original_fetch(url, as_of, **kwargs)
        page["url"] = url
        return page

    monkeypatch.setattr(b, "_arquivo", candidates)
    monkeypatch.setattr(b, "fetch", fetched)
    r = c.post("/search", json=search_body(query=["climate"] * 5, max_results=20))
    assert r.status_code == 200 and len(r.json()["results"]) == 20
    r = c.post("/v1/context", json=context_body(urls=[URL] * 50))
    assert r.status_code == 200 and len(r.json()["results"]) == 50


def test_search_partial_resolution_disclosed_in_headers(api, monkeypatch):
    c, b = api
    original_fetch = b.fetch

    def fetched(*args, **kwargs):
        page = original_fetch(*args, **kwargs)
        page["resolution"]["providers"].append({"provider": "wayback", "status": "unavailable"})
        return page

    monkeypatch.setattr(b, "fetch", fetched)
    r = c.post("/search", json=search_body())
    assert r.status_code == 200
    assert r.headers["X-Open-TimeMachine-Partial"] == "true"
