"""Optional bounded curl transport for environments needing system networking.

Operator-configured executable only. No shell, redirects, curlrc, or page files.
"""

import subprocess
from collections import deque

import httpx


class CurlTransport(httpx.BaseTransport):
    def __init__(self, executable, *, record_calls=False):
        self.calls = deque(maxlen=256) if record_calls else None
        self.executable = executable

    def handle_request(self, request):
        if self.calls is not None:
            self.calls.append(
                {
                    "host": request.url.host,
                    "path_kind": "replay"
                    if "/replay/" in request.url.path or "/web/" in request.url.path
                    else "index",
                }
            )
        read_timeout = request.extensions.get("timeout", {}).get("read")
        timeout = min(15, read_timeout) if read_timeout is not None else 15
        args = [
            self.executable,
            "--disable",
            "--suppress-connect-headers",
            "--proto",
            "=https",
            "--silent",
            "--show-error",
            "--include",
            "--globoff",
            "--max-time",
            str(timeout),
            "--max-filesize",
            "16777216",
        ]

        # Pass credentials through stdin, never process arguments or temporary files.
        def config_quote(value):
            return (
                '"'
                + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
                + '"'
            )

        config = ["header = " + config_quote(f"{k}: {v}") for k, v in request.headers.items()]
        args.extend(["--request", request.method, "--config", "-"])
        if request.content:
            config.append("data-binary = " + config_quote(request.content.decode("utf-8")))
        args.extend(["--url", str(request.url)])
        try:
            result = subprocess.run(
                args, input=("\n".join(config) + "\n").encode(), capture_output=True, timeout=timeout + 3
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise httpx.ConnectError("curl transport unavailable", request=request) from exc
        if result.returncode:
            raise httpx.ConnectError("curl transport failed", request=request)
        data = result.stdout
        while True:
            header, sep, body = data.partition(b"\r\n\r\n")
            if not sep:
                raise httpx.RemoteProtocolError("Missing headers", request=request)
            lines = header.split(b"\r\n")
            try:
                status = int(lines[0].split()[1])
            except (ValueError, IndexError) as exc:
                raise httpx.RemoteProtocolError("Invalid status", request=request) from exc
            if not 100 <= status <= 599:
                raise httpx.RemoteProtocolError("Invalid status", request=request)
            if status >= 200:
                break
            data = body
        headers = [line.split(b":", 1) for line in lines[1:] if b":" in line]
        return httpx.Response(
            status, headers=[(k.strip(), v.strip()) for k, v in headers], content=body, request=request
        )
