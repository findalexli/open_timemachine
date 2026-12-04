import io
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from open_timemachine.hosted import ArchiveError, ArchiveHTTP, HostedArchives, Reference
from open_timemachine.hosted_service import create_app

KEY = "a" * 40
URL = "https://example.com/article"
CUTOFF = "2020-01-01"
STAMP = "20190101000000"
HTML = b"<html><title>Old climate</title><body>Archived climate facts.</body></html>"


def replay_headers(stamp="Tue, 01 Jan 2019 00:00:00 GMT", original=URL):
    return {
        "Content-Type": "text/html; charset=utf-8",
        "Memento-Datetime": stamp,
        "Link": f'<{original}>; rel="original"',
    }


def engine(handler):
    return HostedArchives(
        KEY, http=ArchiveHTTP(httpx.Client(transport=httpx.MockTransport(handler)), interval=0)
    )


def arquivo_item(stamp=STAMP):
    return {
        "originalURL": URL,
        "tstamp": stamp,
        "snippet": "Future contamination must never be returned",
        "title": "Unsafe provider title",
    }


def test_verified_search_pinned_fetch_and_no_persistence(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/textsearch":
            assert request.url.params["to"] == "20200101000000"
            return httpx.Response(200, json={"response_items": [arquivo_item()]})
        return httpx.Response(200, content=HTML, headers=replay_headers())

    b = engine(handler)
    with TestClient(create_app(api_key=KEY, backend=b)) as client:
        headers = {"X-API-Key": KEY}
        result = client.post("/search", headers=headers, json={"query": "climate", "as_of": CUTOFF}).json()
        hit = result["hits"][0]
        assert hit["title"] == "Old climate"
        assert "Future contamination" not in json.dumps(result)
        assert not result["persistent_capture_storage"]
        count = len(calls)
        fetched = client.post(
            "/fetch", headers=headers, json={"url": URL, "as_of": CUTOFF, "capture_id": hit["id"]}
        )
        assert fetched.status_code == 200
        assert fetched.json()["content_sha256"] == hit["content_sha256"]
        assert len(calls) == count + 1  # no index lookup and no local cached copy
        assert list(tmp_path.iterdir()) == []
        assert all(r.url.host == "arquivo.pt" for r in calls)
        assert (
            client.post(
                "/fetch", headers=headers, json={"url": URL, "as_of": "2018-01-01", "capture_id": hit["id"]}
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/fetch",
                headers=headers,
                json={"url": "https://another.example/", "as_of": CUTOFF, "capture_id": hit["id"]},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/fetch", headers=headers, json={"url": URL, "as_of": CUTOFF, "capture_id": hit["id"] + "f"}
            ).status_code
            == 422
        )


@pytest.mark.parametrize(
    "kind", ["future_index", "future_replay", "missing_time", "different_url", "redirect"]
)
def test_rejects_future_or_ambiguous_evidence_without_live_fallback(kind):
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/textsearch":
            return httpx.Response(
                200,
                json={
                    "response_items": [arquivo_item("20210101000000" if kind == "future_index" else STAMP)]
                },
            )
        headers = replay_headers()
        if kind == "future_replay":
            headers["Memento-Datetime"] = "Fri, 01 Jan 2021 00:00:00 GMT"
        if kind == "missing_time":
            del headers["Memento-Datetime"]
        if kind == "different_url":
            headers["Link"] = '<https://different.example/>; rel="original"'
        if kind == "redirect":
            return httpx.Response(302, headers={"Location": URL})
        return httpx.Response(200, content=HTML, headers=headers)

    b = engine(handler)
    result = b.search("climate", CUTOFF)
    assert not result["hits"] and result["partial"]
    assert all(r.url.host == "arquivo.pt" for r in calls)


def test_pinned_replay_detects_changed_bytes():
    body = HTML

    def handler(request):
        if request.url.path == "/textsearch":
            return httpx.Response(200, json={"response_items": [arquivo_item()]})
        return httpx.Response(200, content=body, headers=replay_headers())

    b = engine(handler)
    hit = b.search("climate", CUTOFF)["hits"][0]
    body = HTML.replace(b"facts", b"updated facts")
    with pytest.raises(ArchiveError, match="cited_capture_changed"):
        b.fetch(URL, CUTOFF, hit["id"])


def test_fetch_selects_newest_verified_available_across_archives():
    def handler(request):
        if request.url.host == "index.commoncrawl.org":
            return httpx.Response(503)
        if request.url.path == "/textsearch":
            return httpx.Response(200, json={"response_items": [arquivo_item()]})
        if request.url.path == "/cdx/search/cdx":
            assert request.url.params["limit"] == "-3"
            return httpx.Response(
                200,
                json=[
                    ["timestamp", "original", "statuscode", "mimetype"],
                    ["20191231000000", URL, "200", "text/html"],
                ],
            )
        if request.url.host == "web.archive.org":
            return httpx.Response(200, content=HTML, headers=replay_headers("Tue, 31 Dec 2019 00:00:00 GMT"))
        raise AssertionError(str(request.url))

    b = engine(handler)
    page = b.fetch(URL, CUTOFF)
    assert page["source"] == "wayback"
    assert page["captured_at"].startswith("2019-12-31")
    assert page["resolution"]["providers"][2]["status"] == "unavailable"
    assert page["resolution"]["exhaustive"] is False


def warc_bytes(url=URL, date="2019-01-01T00:00:00Z"):
    stream = io.BytesIO()
    writer = WARCWriter(stream, gzip=True)
    writer.write_record(
        writer.create_warc_record(
            url,
            "response",
            payload=io.BytesIO(HTML),
            http_headers=StatusAndHeaders(
                "200 OK", [("Content-Type", "text/html; charset=utf-8")], protocol="HTTP/1.1"
            ),
            warc_headers_dict={"WARC-Date": date},
        )
    )
    return stream.getvalue()


@pytest.mark.parametrize("defect", [None, "wrong_url", "future_warc", "range", "whole_archive", "bad_path"])
def test_commoncrawl_fetches_only_validated_record_ranges(defect):
    raw = warc_bytes(
        "https://other.example/" if defect == "wrong_url" else URL,
        "2021-01-01T00:00:00Z" if defect == "future_warc" else "2019-01-01T00:00:00Z",
    )
    path = "crawl-data/CC-MAIN-2019-01/segments/x/warc/test.warc.gz"
    location = {
        "filename": "../private" if defect == "bad_path" else path,
        "offset": 100,
        "length": len(raw),
        "index": "CC-MAIN-2019-01",
    }

    def handler(request):
        assert request.url.host == "data.commoncrawl.org"
        assert request.headers["Range"] == f"bytes=100-{99 + len(raw)}"
        status = 200 if defect == "whole_archive" else 206
        start = 101 if defect == "range" else 100
        return httpx.Response(
            status, content=raw, headers={"Content-Range": f"bytes {start}-{99 + len(raw)}/100000"}
        )

    b = engine(handler)
    ref = Reference("commoncrawl", URL, STAMP, location)
    if defect:
        with pytest.raises(ArchiveError):
            b._load(ref, "2020-01-01T00:00:00.000000Z", time.monotonic() + 10)
    else:
        page = b._load(ref, "2020-01-01T00:00:00.000000Z", time.monotonic() + 10)
        assert page["title"] == "Old climate" and page["source"] == "commoncrawl"


def test_provider_rate_limit_cooldown_and_bounded_response():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "100"})

    b = engine(handler)
    for _ in range(2):
        assert b.search("climate", CUTOFF)["partial"]
    assert len(calls) == 1
    oversized = ArchiveHTTP(
        httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"1234"))),
        interval=0,
    )
    with pytest.raises(ArchiveError, match="response_too_large"):
        oversized.get("arquivo", "https://arquivo.pt/textsearch", time.monotonic() + 10, maximum=3)
    with pytest.raises(ArchiveError, match="invalid_archive_endpoint"):
        oversized.get("arquivo", "http://127.0.0.1/private", time.monotonic() + 10)


def test_api_auth_validation_and_upstream_failure_are_distinct():
    b = engine(lambda r: httpx.Response(503))
    with TestClient(create_app(api_key=KEY, backend=b)) as client:
        assert client.get("/coverage").status_code == 401
        assert client.get("/health/live").status_code == 200
        headers = {"X-API-Key": KEY}
        assert (
            client.post("/search", headers=headers, json={"query": "x", "as_of": CUTOFF, "k": 11}).status_code
            == 422
        )
        result = client.post("/fetch", headers=headers, json={"url": URL, "as_of": CUTOFF})
        assert result.status_code == 503 and result.json()["incomplete"]
        assert (
            client.post("/search", headers=headers, json={"query": "x", "as_of": CUTOFF}).status_code == 503
        )
        assert client.get("/coverage", headers=headers).json()["local_captures"] == 0


def test_domain_filters_and_empty_archive_miss():
    b = engine(lambda r: httpx.Response(200, json={"response_items": [arquivo_item()]}))
    assert b.search("climate", CUTOFF, allowed_domains=["other.example"])["hits"] == []
    for domain in ("example.com/x", "-bad.example", "example..com"):
        with pytest.raises(ValueError):
            b.search("climate", CUTOFF, allowed_domains=[domain])
    b = engine(
        lambda r: httpx.Response(200, json=[] if r.url.host != "arquivo.pt" else {"response_items": []})
    )
    with TestClient(create_app(api_key=KEY, backend=b)) as client:
        assert (
            client.post("/fetch", headers={"X-API-Key": KEY}, json={"url": URL, "as_of": CUTOFF}).status_code
            == 404
        )


def test_commoncrawl_catalog_utc_dates_collection_bound_and_safe_endpoint():
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/collinfo.json":
            return httpx.Response(
                200,
                json=[
                    {"id": "CC-MAIN-2021-01", "from": "2021-01-01T00:00:00", "cdx-api": "http://127.0.0.1/"},
                    {"id": "CC-MAIN-2019-51", "from": "2019-12-01T00:00:00", "cdx-api": "http://127.0.0.1/"},
                    {"id": "CC-MAIN-2019-01", "from": "2019-01-01T00:00:00"},
                ],
            )
        assert request.url.path == "/CC-MAIN-2019-51-index"
        assert request.url.params["to"] == "20200101000000"
        return httpx.Response(
            200,
            content=json.dumps(
                {
                    "url": URL,
                    "timestamp": "20191201000000",
                    "status": "200",
                    "filename": "crawl-data/CC-MAIN-2019-51/segments/x/warc/a.warc.gz",
                    "offset": "0",
                    "length": "100",
                }
            ).encode(),
        )

    b = engine(handler)
    b.cc_collections = 1
    refs = b._commoncrawl(time.monotonic() + 10, "2020-01-01T00:00:00.000000Z", URL)
    assert len(refs) == 1 and len(calls) == 2
    assert all(r.url.host == "index.commoncrawl.org" for r in calls)


def test_signed_citation_replays_after_process_restart():
    def handler(request):
        if request.url.path == "/textsearch":
            return httpx.Response(200, json={"response_items": [arquivo_item()]})
        return httpx.Response(200, content=HTML, headers=replay_headers())

    first = engine(handler)
    hit = first.search("climate", CUTOFF)["hits"][0]
    first.close()
    second = engine(handler)
    assert second.fetch(URL, CUTOFF, hit["id"])["content_sha256"] == hit["content_sha256"]


def test_one_future_candidate_does_not_hide_other_valid_captures():
    def handler(request):
        if request.url.path == "/textsearch":
            return httpx.Response(
                200, json={"response_items": [arquivo_item("20210101000000"), arquivo_item()]}
            )
        return httpx.Response(200, content=HTML, headers=replay_headers())

    result = engine(handler).search("climate", CUTOFF)
    assert len(result["hits"]) == 1 and result["partial"]
    assert result["providers"][0]["error"] == "capture_after_cutoff"


def test_arquivo_https_search_alias_preserves_actual_archived_http_identity():
    old_url = URL.replace("https:", "http:")

    def handler(request):
        if request.url.path == "/textsearch":
            return httpx.Response(
                200,
                json={
                    "response_items": [
                        {
                            **arquivo_item(),
                            "linkToOriginalFile": f"https://arquivo.pt/noFrame/replay/{STAMP}id_/{old_url}",
                        }
                    ]
                },
            )
        assert old_url in str(request.url)
        return httpx.Response(200, content=HTML, headers=replay_headers(original=old_url))

    b = engine(handler)
    hit = b.search("climate", CUTOFF)["hits"][0]
    assert hit["url"] == old_url
    assert b.fetch(old_url, CUTOFF, hit["id"])["url"] == old_url


def test_replay_header_http_identity_overrides_https_index_metadata():
    old_url = URL.replace("https:", "http:")

    def handler(request):
        if request.url.path == "/textsearch":
            return httpx.Response(200, json={"response_items": [arquivo_item()]})
        return httpx.Response(200, content=HTML, headers=replay_headers(original=old_url))

    b = engine(handler)
    hit = b.search("climate", CUTOFF)["hits"][0]
    assert hit["url"] == old_url
    assert b.fetch(old_url, CUTOFF, hit["id"])["url"] == old_url


def test_one_unavailable_capture_does_not_circuit_break_healthy_replays():
    count = 0

    def handler(request):
        nonlocal count
        count += 1
        return httpx.Response(503 if count == 1 else 200, content=b"healthy")

    b = engine(handler)
    with pytest.raises(ArchiveError):
        b.http.get("arquivo", "https://arquivo.pt/unavailable", time.monotonic() + 10)
    raw, _ = b.http.get("arquivo", "https://arquivo.pt/available", time.monotonic() + 10)
    assert raw == b"healthy" and count == 2


def test_arquivo_url_history_accepts_scheme_alias_but_not_other_path():
    def handler(request):
        item = arquivo_item()
        item["originalURL"] = URL.replace("https://", "http://")
        return httpx.Response(200, json={"response_items": [item]})

    b = engine(handler)
    rejected = []
    refs = b._arquivo(time.monotonic() + 5, "2020-01-01T00:00:00.000000Z", url=URL, rejected=rejected)
    assert len(refs) == 1 and refs[0].url.startswith("http://")
    assert not rejected
    refs = b._arquivo(
        time.monotonic() + 5, "2020-01-01T00:00:00.000000Z", url=URL + "/other", rejected=rejected
    )
    assert not refs and rejected[0]["error"] == "archive_url_mismatch"
