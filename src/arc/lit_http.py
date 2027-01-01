"""Fixed-host M2b HTTPS transport. The worker performs at most one exchange."""
from dataclasses import dataclass
import base64
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit


MAX_RESPONSE = 512 * 1024
HOST_PATHS = {
    "api.crossref.org": re.compile(r"/v1/works"),
    "export.arxiv.org": re.compile(r"/api/query"),
    "api.openalex.org": re.compile(r"/works/doi:10\.0000/arc\.fixture"),
}
REQUEST_HEADERS = {
    "User-Agent": "ARC-R3-M2b/1",
    "Accept-Encoding": "identity",
    "Connection": "close",
}
RESPONSE_HEADERS = frozenset({
    "date", "content-type", "content-length", "content-encoding", "last-modified", "etag",
    "retry-after", "x-rate-limit-limit", "x-rate-limit-interval", "x-rate-limit-type",
    "x-concurrency-limit", "x-ratelimit-limit", "x-ratelimit-remaining",
    "x-ratelimit-credits-used", "x-ratelimit-reset", "x-api-pool", "server",
})
ERRORS = frozenset({
    "NETWORK_DENIED", "DNS_FAILURE", "TLS_FAILURE", "TRANSPORT_FAILURE", "TIMEOUT",
    "REDIRECT_DENIED", "AUTH_OR_PAYMENT_REQUIRED", "RESPONSE_LIMIT", "UNEXPECTED_MEDIA",
    "UNSUPPORTED_ENCODING", "INVALID_FRAMING", "WORKER_FAILURE",
})


@dataclass(frozen=True)
class Response:
    status: int | None
    headers: dict
    wire: bytes = b""
    error: str | None = None
    redirect_host: str | None = None
    os_error: int | None = None


def worker_env():
    return {name: os.environ[name] for name in ("SystemRoot", "WINDIR", "LANG") if name in os.environ}


def media_for(host):
    return "application/atom+xml" if host == "export.arxiv.org" else "application/json"


def headers_for(host):
    return {**REQUEST_HEADERS, "Accept": media_for(host)}


def safe_location(value):
    # The full redirect can carry secrets or private parameters. Keep the host only.
    try:
        host = urlsplit(value).hostname
    except ValueError:
        return None
    return host if host and re.fullmatch(r"[a-z0-9.-]{1,253}", host) else None


def receive(response, host):
    status = response.status
    headers = {}
    for label in sorted(RESPONSE_HEADERS):
        if label in response.headers:
            value = ", ".join(response.headers.get_all(label, ()))
            if len(value.encode("utf-8")) > 512 or any(char in value for char in "\r\n\x00"):
                return Response(status, headers, error="RESPONSE_LIMIT")
            headers[label] = value
    if 300 <= status < 400:
        return Response(status, headers, error="REDIRECT_DENIED",
                        redirect_host=safe_location(response.getheader("Location", "")))
    if status in (401, 402, 403, 407) or response.getheader("WWW-Authenticate"):
        return Response(status, headers, error="AUTH_OR_PAYMENT_REQUIRED")
    if status != 200:
        return Response(status, headers)
    mime = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    acceptable = {media_for(host)}
    if host == "api.crossref.org":
        acceptable.add("application/vnd.crossref-api-message+json")
    if mime not in acceptable:
        return Response(status, headers, error="UNEXPECTED_MEDIA")
    if headers.get("content-encoding", "identity").lower() != "identity":
        return Response(status, headers, error="UNSUPPORTED_ENCODING")
    length = headers.get("content-length")
    if length is not None:
        if not re.fullmatch(r"[0-9]{1,12}", length):
            return Response(status, headers, error="INVALID_FRAMING")
        if int(length) > MAX_RESPONSE:
            return Response(status, headers, error="RESPONSE_LIMIT")
    wire = response.read(MAX_RESPONSE + 1)
    if len(wire) > MAX_RESPONSE:
        return Response(status, headers, error="RESPONSE_LIMIT")
    if length is not None and len(wire) != int(length):
        return Response(status, headers, error="INVALID_FRAMING")
    return Response(status, headers, wire)


def single_exchange(host, target, timeout):
    path = target.partition("?")[0]
    if (host not in HOST_PATHS or not HOST_PATHS[host].fullmatch(path)
            or not target.isascii() or any(ord(char) < 33 for char in target)
            or "#" in target or len(target) > 4096):
        return Response(None, {}, error="WORKER_FAILURE")
    try:
        connection = http.client.HTTPSConnection(host, port=443, timeout=timeout,
                                                  context=ssl.create_default_context())
        try:
            connection.request("GET", target, headers=headers_for(host))
            return receive(connection.getresponse(), host)
        finally:
            connection.close()
    except PermissionError as error:
        return Response(None, {}, error="NETWORK_DENIED", os_error=error.errno)
    except socket.gaierror as error:
        return Response(None, {}, error="DNS_FAILURE", os_error=error.errno)
    except ssl.SSLError as error:
        return Response(None, {}, error="TLS_FAILURE", os_error=error.errno)
    except TimeoutError:
        return Response(None, {}, error="TIMEOUT")
    except (OSError, http.client.HTTPException) as error:
        return Response(None, {}, error="TRANSPORT_FAILURE", os_error=getattr(error, "errno", None))


def bounded_exchange(host, target, timeout):
    # A parent wall-clock timeout covers resolver and TLS stalls as well as reads.
    try:
        done = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve())],
            input=json.dumps([host, target, timeout]).encode(), capture_output=True,
            env=worker_env(), timeout=timeout, check=False,
        )
        if done.returncode or len(done.stdout) > MAX_RESPONSE * 4 // 3 + 40000:
            return Response(None, {}, error="WORKER_FAILURE")
        result = json.loads(done.stdout)
        wire = base64.b64decode(result.pop("wire"), validate=True)
        if len(wire) > MAX_RESPONSE:
            return Response(None, {}, error="RESPONSE_LIMIT")
        return Response(**result, wire=wire)
    except subprocess.TimeoutExpired:
        return Response(None, {}, error="TIMEOUT")
    except (OSError, TypeError, ValueError):
        return Response(None, {}, error="WORKER_FAILURE")


if __name__ == "__main__":
    response = single_exchange(*json.load(sys.stdin))
    print(json.dumps({**vars(response), "wire": base64.b64encode(response.wire).decode("ascii")}))
