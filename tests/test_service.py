from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from open_timemachine.config import Settings
from open_timemachine.service import create_app


@pytest.fixture
def settings():
    return Settings(
        database_url="postgresql://localhost/test",
        solr_url="http://localhost:8983/solr/test",
        s3_endpoint_url="http://localhost:8333",
        s3_access_key="test",
        s3_secret_key="test",
        api_key="r" * 32,
        admin_api_key="a" * 32,
    )


@pytest.fixture
def service(settings):
    backend = Mock()
    backend.search.return_value = {"hits": []}
    backend.fetch.return_value = None
    backend.health.return_value = {"postgres": True, "solr": True, "s3": True}
    backend.stats.return_value = {"captures": 0}
    queue = Mock()
    queue.enqueue.return_value = {"id": "test", "state": "queued"}
    app = create_app(settings, backend, queue)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, backend, queue


def test_authentication_roles(service):
    client, backend, queue = service
    body = {"query": "election", "as_of": "2025-01-01"}
    assert client.post("/search", json=body).status_code == 401
    assert client.post("/search", json=body, headers={"X-API-Key": "r" * 32}).status_code == 200
    assert (
        client.post("/admin/ingest", json={"warc_path": "a"}, headers={"X-API-Key": "r" * 32}).status_code
        == 403
    )
    assert (
        client.post("/admin/ingest", json={"warc_path": "a"}, headers={"X-API-Key": "a" * 32}).status_code
        == 202
    )
    assert client.get("/metrics").status_code == 403
    assert client.get("/metrics", headers={"X-API-Key": "a" * 32}).status_code == 200
    queue.enqueue.assert_called_once_with("a")


def test_limits_and_archive_misses(service):
    client, backend, _ = service
    headers = {"X-API-Key": "r" * 32}
    assert (
        client.post(
            "/fetch", json={"url": "https://example.org/", "as_of": "2025-01-01"}, headers=headers
        ).status_code
        == 404
    )
    assert (
        client.post("/search", json={"query": "x", "as_of": "yesterday"}, headers=headers).status_code == 422
    )
    assert (
        client.post("/search", json={"query": "x" * 2001, "as_of": "2025-01-01"}, headers=headers).status_code
        == 422
    )
    assert client.post("/search", content=b"x" * 20000, headers=headers).status_code == 413
    backend.search.assert_not_called()


def test_dependency_failures_and_readiness(service):
    client, backend, _ = service
    headers = {"X-API-Key": "r" * 32}
    assert client.get("/health/live").status_code == 200
    assert client.get("/health/ready", headers=headers).status_code == 200
    backend.health.return_value = {"postgres": True, "solr": False, "s3": True}
    assert client.get("/health/ready", headers=headers).status_code == 503
    backend.search.side_effect = RuntimeError("SECRET_CREDENTIAL")
    response = client.post("/search", json={"query": "x", "as_of": "2025-01-01"}, headers=headers)
    assert response.status_code == 503
    assert "SECRET_CREDENTIAL" not in response.text


def test_default_keys_rejected(settings):
    from dataclasses import replace

    with pytest.raises(ValueError):
        create_app(replace(settings, api_key="short"), Mock(), Mock())
    with pytest.raises(ValueError):
        create_app(replace(settings, admin_api_key=settings.api_key), Mock(), Mock())


def test_pinned_fetch_routes_with_cutoff_and_url(service):
    client, backend, _ = service
    identifier = "f" * 64
    backend.fetch_capture.return_value = {"id": identifier, "text": "archived"}
    response = client.post(
        "/fetch",
        json={"url": "https://example.org/", "as_of": "2025-01-01", "capture_id": identifier},
        headers={"x-api-key": "r" * 32},
    )
    assert response.status_code == 200
    backend.fetch_capture.assert_called_once_with(identifier, "https://example.org/", "2025-01-01")
    backend.fetch.assert_not_called()


def test_backend_error_does_not_escape_asgi_or_logs(settings, caplog):
    backend, queue = Mock(), Mock()
    backend.search.side_effect = RuntimeError("DATABASE_PASSWORD_SENTINEL")
    # raise_server_exceptions=True detects Starlette re-raising a sanitized error.
    with TestClient(create_app(settings, backend, queue)) as client:
        response = client.post(
            "/search", json={"query": "x", "as_of": "2025-01-01"}, headers={"x-api-key": "r" * 32}
        )
    assert response.status_code == 503
    assert "DATABASE_PASSWORD_SENTINEL" not in caplog.text
    assert "RuntimeError" in caplog.text
