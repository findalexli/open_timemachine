import subprocess

import httpx
import pytest

from open_timemachine.curl_transport import CurlTransport


def test_curl_bounds_and_headers_without_shell_or_recording(monkeypatch):
    def run(args, **kwargs):
        assert args[1] == "--disable"
        assert args[args.index("--proto") + 1] == "=https"
        assert args[args.index("--max-time") + 1] == "2"
        assert args[args.index("--max-filesize") + 1] == "16777216"
        assert "--location" not in args
        config = kwargs.pop("input")
        assert b'header = "host: arquivo.pt"' in config
        assert kwargs == {"capture_output": True, "timeout": 5}
        return subprocess.CompletedProcess(
            args, 0, b"HTTP/1.1 100 Continue\r\n\r\nHTTP/2 200\r\nX-Test: ok\r\n\r\nbody", b""
        )

    monkeypatch.setattr(subprocess, "run", run)
    transport = CurlTransport("/operator/configured/curl")
    with httpx.Client(transport=transport) as client:
        response = client.get("https://arquivo.pt/textsearch", timeout=2)
    assert response.content == b"body"
    assert response.headers["x-test"] == "ok"
    assert transport.calls is None


@pytest.mark.parametrize("failure", ["missing", "timeout", "bad_status", "no_headers"])
def test_curl_failures_are_http_errors(monkeypatch, failure):
    def run(args, **kwargs):
        if failure == "missing":
            raise OSError("missing executable")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, 2)
        body = b"HTTP/2 invalid\r\n\r\n" if failure == "bad_status" else b"invalid"
        return subprocess.CompletedProcess(args, 0, body, b"")

    monkeypatch.setattr(subprocess, "run", run)
    with httpx.Client(transport=CurlTransport("/operator/configured/curl")) as client:
        with pytest.raises(httpx.HTTPError):
            client.get("https://arquivo.pt/textsearch")
