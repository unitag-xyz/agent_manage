"""Anonymous, bounded observations; never persist or return response bodies."""

from dataclasses import dataclass
import hashlib
from html.parser import HTMLParser
import http.client
import re
import time
from urllib.parse import urljoin, urlsplit

from .core.agent_installations import website_url


@dataclass
class Response:
    status: int | None
    mime: str
    body: bytes | None


def fetch_url(url, limit):
    address = urlsplit(url)
    cls = http.client.HTTPSConnection if address.scheme == "https" else http.client.HTTPConnection
    conn = cls(address.hostname, address.port, timeout=3)
    try:
        target = (address.path or "/") + ("?" + address.query if address.query else "")
        conn.request("GET", target, headers={"Accept-Encoding": "identity", "Cache-Control": "no-cache"})
        res = conn.getresponse()
        mime = res.getheader("Content-Type", "").partition(";")[0].strip().lower()
        body = bytearray()
        deadline = time.monotonic() + 4
        if res.getheader("Content-Encoding", "identity").lower() == "identity":
            while len(body) <= limit and time.monotonic() < deadline:
                chunk = res.read1(min(65536, limit + 1 - len(body)))
                if not chunk:
                    return Response(res.status, mime, bytes(body))
                body.extend(chunk)
        return Response(res.status, mime, None)
    except (OSError, http.client.HTTPException):
        return Response(None, "", None)
    finally:
        conn.close()


def path_only(value, *, absolute):
    if (not isinstance(value, str) or len(value) > 300 or value.startswith("/") != absolute
            or not re.fullmatch(r"[A-Za-z0-9/_.-]+", value) or "//" in value
            or any(p in (".", "..") for p in value.split("/"))):
        raise ValueError("expected a simple local path")
    return value


def observation(resp, good):
    return {"state": "pass" if good else "fail", "http": resp.status}


def fingerprint(resp):
    if resp.status not in (200, 404) or resp.body is None:
        return None
    return f"{resp.status}:" + hashlib.sha256(resp.body).hexdigest()


class _Assets(HTMLParser):
    def __init__(self, client_base_meta=None):
        super().__init__()
        self.meta_name = client_base_meta
        self.meta_base = None
        self.meta_count = 0
        self.items = []
        self.base = None
        self.truncated = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self.meta_name and tag == "meta" and attrs.get("name") == self.meta_name:
            self.meta_count += 1
            self.meta_base = attrs.get("content")
        if tag == "base" and self.base is None:
            self.base = attrs.get("href")
        ref = (attrs.get("src") if tag == "script" else attrs.get("href")
               if tag == "link" and "stylesheet" in (attrs.get("rel") or "").lower().split() else None)
        if ref:
            if len(self.items) < 6:
                self.items.append((tag, ref))
            else:
                self.truncated = True


def verify_site(instance, prefix, *, fetch=fetch_url, protected=None, guards=(), client_base_meta=None):
    page = website_url(instance, prefix)
    site = urlsplit(page)
    origin = "https://" + site.netloc
    if protected is not None:
        path_only(protected, absolute=False)
    if client_base_meta is not None and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,63}", client_base_meta):
        raise ValueError("invalid client base meta name")
    page_res = fetch(page, 4 << 20)
    checks = {"page": observation(page_res, page_res.status == 200 and page_res.mime == "text/html" and page_res.body),
              "assets": [], "protected": {"state": "unknown"}, "guards": [],
              "cookieAfterLogin": {"state": "unknown"}, "applicationModel": {"state": "unknown"}}
    if client_base_meta:
        checks["clientBase"] = {"state": "unknown"}
    if checks["page"]["state"] == "pass":
        assets = _Assets(client_base_meta)
        try:
            assets.feed(page_res.body.decode("utf-8", "replace"))
            assets.close()
            if client_base_meta:
                valid = assets.meta_count == 1 and assets.meta_base in (site.path, site.path.rstrip("/"))
                checks["clientBase"] = {"state": "pass" if valid else "fail"}
        except (AssertionError, ValueError):
            checks["assets"].append({"state": "unknown", "reason": "invalid-html"})
        for kind, raw in assets.items:
            try:
                url = urljoin(urljoin(page, assets.base or ""), raw)
                parsed = urlsplit(url)
                if (parsed.scheme, parsed.netloc) != ("https", site.netloc):
                    raise ValueError("unprobed reference")
                path = path_only(parsed.path, absolute=True)
                if not path.startswith(site.path):
                    checks["assets"].append({"state": "fail", "reason": "outside-prefix"})
                    continue
                if parsed.query and not re.fullmatch(r"(?:v|ver|version|t)=[a-zA-Z0-9_.-]{1,64}", parsed.query):
                    raise ValueError("unprobed reference")
            except ValueError:
                checks["assets"].append({"state": "unknown", "reason": "outside-prefix-or-unsupported-url"})
                continue
            response = fetch(parsed._replace(fragment="").geturl(), 1 << 20)
            types = ("text/css",) if kind == "link" else ("text/javascript", "application/javascript")
            checks["assets"].append({"path": path, **observation(response, response.status == 200 and
                                                                 response.mime in types and response.body)})
        if assets.truncated:
            checks["assets"].append({"state": "unknown", "reason": "asset-limit"})
    if protected:
        resp = fetch(page + protected, 65536)
        checks["protected"] = observation(resp, resp.status in (401, 403))
    for path, expected in guards:
        path_only(path, absolute=True)
        if expected is None:
            checks["guards"].append({"path": path, "state": "unknown", "reason": "no-baseline"})
            continue
        resp = fetch(origin + path, 4 << 20)
        checks["guards"].append({"path": path, **observation(resp, fingerprint(resp) == expected)})
    return checks
