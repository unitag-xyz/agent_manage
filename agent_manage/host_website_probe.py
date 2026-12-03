"""Narrow Host-side public website probe; no arbitrary URLs or redirects."""

import hashlib
import http.client
import ipaddress
import json
import socket
from urllib.parse import urlsplit

from .core.agent_installations import website_url


MAX_REQUEST_BYTES = 1024
MAX_PAGE_BYTES = 4 * 1024 * 1024


def _connect_public(address, timeout, source_address=None):
    host, port = address
    records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for family, socktype, proto, _, destination in records:
        ip = ipaddress.ip_address(destination[0])
        if not ip.is_global or ip.is_multicast:
            continue
        try:
            with socket.socket(family, socktype, proto) as sock:
                sock.settimeout(timeout)
                if source_address is not None:
                    sock.bind(source_address)
                sock.connect(destination)
                return sock.dup()
        except OSError:
            continue
    raise OSError("Website has no reachable public address")


def probe_website(request):
    if (not isinstance(request, dict) or set(request) != {"instance", "path", "baseline"}
            or type(request["baseline"]) is not bool):
        raise ValueError("Invalid website probe")
    target = urlsplit(website_url(request["instance"], request["path"]))
    connection = http.client.HTTPSConnection(target.hostname, timeout=4)
    connection._create_connection = _connect_public
    try:
        connection.request("GET", target.path, headers={"Cache-Control": "no-cache",
                                                        "Accept-Encoding": "identity"})
        response = connection.getresponse()
        if request["baseline"] and response.status == 404:
            return "absent"
        if response.status != 200 or response.getheader("Content-Encoding", "identity") != "identity":
            return None
        if not request["baseline"] and response.headers.get_content_type() != "text/html":
            return None
        data = response.read(MAX_PAGE_BYTES + 1)
        if len(data) > MAX_PAGE_BYTES:
            return None
        return hashlib.sha256(data).hexdigest() if data else "absent" if request["baseline"] else None
    finally:
        connection.close()


def serve_probe(source, destination):
    fingerprint = None
    try:
        line = source.readline(MAX_REQUEST_BYTES + 1)
        if len(line) <= MAX_REQUEST_BYTES and line.endswith(b"\n"):
            fingerprint = probe_website(json.loads(line))
    except (OSError, ValueError, TypeError, http.client.HTTPException):
        pass
    destination.write(json.dumps({"fingerprint": fingerprint}).encode("ascii") + b"\n")
    destination.flush()
