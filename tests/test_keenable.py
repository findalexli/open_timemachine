import json
import subprocess
import time

import httpx
import pytest

from open_timemachine.curl_transport import CurlTransport
from open_timemachine.hosted import ArchiveError, ArchiveHTTP, HostedArchives
from open_timemachine.keenable import KeenableTimeMachine

URL = "https://example.org/history"
CUTOFF = "2020-01-01T00:00:00.000000Z"
CAPTURE = "2019-12-01T00:00:00Z"
KEY = "test-key-not-real"


def page(**extra):
    return {
        "url": URL,
        "status": "ok",
        "acquired_at": CAPTURE,
        "title": "Old climate facts",
        "content": "climate facts",
        "truncated": False,
        "total_chars": 13,
        **extra,
    }


def client(handler):
    return KeenableTimeMachine(KEY, client=httpx.Client(transport=httpx.MockTransport(handler)))


def reply(request, rows):
    body = json.loads(request.content)
    assert request.headers["x-api-key"] == KEY
    assert request.url.host == "api.keenable.ai"
    assert request.url.path.startswith("/v1/time-machine/")
    return httpx.Response(200, json={"as_of": body["as_of"], "results": rows})


def test_search_returns_only_validated_locators():
    def handler(request):
        return reply(
            request,
            [
                {
                    "url": URL,
                    "acquired_at": CAPTURE,
                    "title": "Unverified title",
                    "snippet": "Do not return this snippet",
                }
            ],
        )

    c = client(handler)
    assert c.search("climate", CUTOFF, time.monotonic() + 5) == [(URL, "2019-12-01T00:00:00.000000Z")]


@pytest.mark.parametrize(
    "change,error",
    [
        ({"acquired_at": "2021-01-01T00:00:00Z"}, "capture_after_cutoff"),
        ({"url": "https://elsewhere.test/"}, "archive_url_mismatch"),
        ({"truncated": True}, "truncated_capture"),
        ({"content": ""}, "empty_archived_content"),
        ({"total_chars": 99}, "capture_length_mismatch"),
        ({"status": "failed"}, "capture_unavailable"),
    ],
)
def test_fetch_fails_closed(change, error):
    c = client(lambda r: reply(r, [page(**change)]))
    with pytest.raises(ArchiveError, match=error):
        c.fetch(URL, CUTOFF, time.monotonic() + 5)


def test_absent_capture_and_www_alias():
    c = client(lambda r: reply(r, [page(status="not_captured")]))
    assert c.fetch(URL, CUTOFF, time.monotonic() + 5) is None
    c = client(lambda r: reply(r, [page(url=URL.replace("://", "://www."))]))
    assert c.fetch(URL, CUTOFF, time.monotonic() + 5)["source"] == "keenable"
    with pytest.raises(ArchiveError, match="archive_url_mismatch"):
        c.fetch(URL.replace("https:", "http:"), CUTOFF, time.monotonic() + 5)


@pytest.mark.parametrize("status", [401, 402, 403])
def test_auth_access_and_credit_errors_disable_further_calls(status):
    calls = []

    def handler(r):
        calls.append(r)
        return httpx.Response(status, json={"error": "Do not reflect upstream secrets"})

    c = client(handler)
    for _ in range(2):
        with pytest.raises(ArchiveError):
            c.fetch(URL, CUTOFF, time.monotonic() + 5)
    assert len(calls) == 1
    assert KEY not in json.dumps(c.status())


def test_rate_limit_and_request_budget():
    c = client(lambda r: httpx.Response(429, headers={"Retry-After": "100"}))
    with pytest.raises(ArchiveError, match="keenable_http_error"):
        c.fetch(URL, CUTOFF, time.monotonic() + 5)
    with pytest.raises(ArchiveError, match="request_deadline"):
        c.fetch(URL, CUTOFF, time.monotonic() + 5)
    assert c.requests == 1
    c = client(lambda r: reply(r, [page()]))
    c.limit = 1
    c.fetch(URL, CUTOFF, time.monotonic() + 5)
    with pytest.raises(ArchiveError, match="keenable_request_budget"):
        c.fetch(URL, CUTOFF, time.monotonic() + 5)


def test_ignoring_requested_cutoff_is_rejected():
    c = client(lambda r: httpx.Response(200, json={"as_of": "2026-01-01", "results": [page()]}))
    with pytest.raises(ArchiveError, match="keenable_cutoff_mismatch"):
        c.fetch(URL, CUTOFF, time.monotonic() + 5)


def test_hosted_federation_and_signed_replay_without_double_fetch(monkeypatch):
    calls = []

    def handler(r):
        calls.append(r.url.path)
        return reply(r, [page()])

    keen = client(handler)
    backend = HostedArchives(
        "a" * 40,
        keenable=keen,
        http=ArchiveHTTP(
            httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404))), interval=0
        ),
    )
    for method in ["_arquivo", "_wayback", "_commoncrawl"]:
        monkeypatch.setattr(backend, method, lambda *a, **kw: [])
    fetched = backend.fetch(URL, CUTOFF)
    assert fetched["source"] == "keenable" and calls == ["/v1/time-machine/fetch"]
    replay = backend.fetch(fetched["url"], CUTOFF, fetched["id"])
    assert replay["content_sha256"] == fetched["content_sha256"]
    assert len(calls) == 2
    assert replay["provenance"]["hash_basis"].endswith("not_original_http_bytes")


def test_federated_search_survives_arquivo_outage(monkeypatch):
    keen = client(lambda r: reply(r, [page()]))
    b = HostedArchives("a" * 40, keenable=keen)

    def unavailable(*args, **kwargs):
        raise ArchiveError("archive_network_error")

    monkeypatch.setattr(b, "_arquivo", unavailable)
    result = b.search("climate", CUTOFF, k=1)
    assert result["hits"][0]["source"] == "keenable"
    assert result["partial"] is True
    assert "Keenable" in result["coverage"]
    assert "Unverified" not in result["hits"][0]["snippet"]
    b.close()


def test_curl_post_credentials_and_body_use_stdin(monkeypatch):
    def run(args, **kwargs):
        assert KEY not in " ".join(args)
        assert args[args.index("--request") + 1] == "POST"
        config = kwargs["input"].decode()
        assert "x-api-key: " + KEY in config
        assert "data-binary = " in config
        assert '\\"query\\"' in config
        return subprocess.CompletedProcess(args, 0, b"HTTP/2 200\r\n\r\n{}", b"")

    monkeypatch.setattr(subprocess, "run", run)
    with httpx.Client(transport=CurlTransport("curl")) as c:
        assert (
            c.post(
                "https://api.keenable.ai/v1/time-machine/search",
                headers={"X-API-Key": KEY},
                json={"query": 'a "quoted" string\nwith newline'},
            ).json()
            == {}
        )


def test_microsecond_cutoff_is_rounded_toward_the_past():
    def handler(r):
        assert json.loads(r.content)["as_of"] == "2020-01-01T00:00:00Z"
        return reply(r, [page()])

    c = client(handler)
    assert c.fetch(URL, "2020-01-01T00:00:00.123456Z", time.monotonic() + 5)["source"] == "keenable"
