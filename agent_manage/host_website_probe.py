"""Probe only the assigned public HTTPS site, including bounded redirects within it."""

import hashlib
import http.client
import ipaddress
import json
import re
import socket
import time
from urllib.parse import unquote, urljoin, urlsplit

from .core.agent_installations import website_url


MAX_REQUEST_BYTES = 1024
MAX_PAGE_BYTES = 4 * 1024 * 1024
MAX_REDIRECTS = 3
_REDIRECT = {301, 302, 303, 307, 308}


def _next_path(origin, prefix, current, location):
    if (not location or len(location) > 2048 or not location.isascii()
            or any(not 33 <= ord(c) <= 126 for c in location) or "\\" in location or location.startswith("///")):
        return None
    ref = urlsplit(location)
    if (ref.scheme and (ref.scheme != "https" or not ref.netloc)
            or ref.netloc and ref.netloc.lower() not in (origin, origin + ":443")):
        return None
    # Never let the proxy and application disagree about encoded separators,
    # dot segments, path parameters or a second decoding pass.
    if re.search(r"%(?![\da-f]{2})|%(?:2f|5c|25)", ref.path, re.I):
        return None
    for segment in ref.path.split("/"):
        decoded = unquote(segment, errors="strict")
        if ((decoded != segment and decoded in (".", ".."))
                or any(c in ";?#" or ord(c) < 32 or ord(c) == 127 for c in decoded)):
            return None
    dest = urlsplit(urljoin("https://" + origin + current, location))
    if (not dest.path.startswith(prefix) or "//" in dest.path
            or any(s in (".", "..") for s in dest.path.split("/"))):
        return None
    return dest.path + ("?" + dest.query if dest.query else "")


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
    path = target.path
    seen = set()
    deadline = time.monotonic() + 7
    for hop in range(MAX_REDIRECTS + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or path in seen:
            return None
        seen.add(path)
        connection = http.client.HTTPSConnection(target.hostname, timeout=min(4, remaining))
        connection._create_connection = _connect_public
        try:
            connection.request("GET", path, headers={"Cache-Control": "no-cache", "Accept-Encoding": "identity"})
            response = connection.getresponse()
            if response.status in _REDIRECT:
                locations = response.headers.get_all("Location", [])
                if hop == MAX_REDIRECTS or len(locations) != 1:
                    return None
                path = _next_path(target.hostname, target.path, path, locations[0])
                if not path:
                    return None
                continue
            if request["baseline"] and hop == 0 and response.status == 404:
                return "absent"
            if response.status != 200 or response.getheader("Content-Encoding", "identity") != "identity":
                return None
            if not request["baseline"] and response.headers.get_content_type() != "text/html":
                return None
            data = response.read(MAX_PAGE_BYTES + 1)
            if len(data) > MAX_PAGE_BYTES:
                return None
            return hashlib.sha256(data).hexdigest() if data else "absent" if request["baseline"] and not hop else None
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
