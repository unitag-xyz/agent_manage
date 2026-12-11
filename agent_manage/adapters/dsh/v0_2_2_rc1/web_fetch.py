"""Single proxy-only GET. The DSH worker validates every redirect and owns the deadline."""

import hashlib
import http.client
import json
import re
import ssl
import sys
from contextlib import closing
from html.parser import HTMLParser
from urllib.parse import urlsplit


class PageText(HTMLParser):
    skip = {"head", "script", "style", "template", "nav", "noscript", "svg"}
    breaks = {"br", "p", "div", "li", "section", "article", "main", "tr", "h1", "h2", "h3",
              "h4", "h5", "h6", "pre", "blockquote"}

    def __init__(self):
        super().__init__()
        self.hidden = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "body" and self.hidden == ["head"]:
            self.hidden.clear()
        if tag in self.skip:
            self.hidden.append(tag)
        if not self.hidden and tag in self.breaks:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()
        if not self.hidden and tag in self.breaks:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(re.sub(r"\s+", " ", data))

    def extract(self, source):
        self.feed(source)
        self.close()
        return "\n".join(s.strip() for s in "".join(self.parts).splitlines() if s.strip())


def read_page(response, preview):
    if response.status in (301, 302, 303, 307, 308):
        location = response.getheader("Location", "")
        return {"redirect": location if len(location) <= 2048 else ""}
    if not 200 <= response.status < 300:
        return {"error": f"HTTP_{response.status}", "retryAfter": bool(response.getheader("Retry-After"))}
    mime = response.getheader("Content-Type", "").partition(";")[0].strip().lower()
    if not re.fullmatch(r"text/[\w.+-]+|application/(?:[\w.+-]+\+)?(?:json|xml)", mime):
        return {"error": "NOT_TEXT"}
    if response.getheader("Content-Encoding", "identity").lower() != "identity":
        return {"error": "UNSUPPORTED_ENCODING"}

    # Never read an unbounded page. A partial body cannot prove a published hash.
    limit = 512 * 1024
    length = response.length
    try:
        body = response.read(limit + 1)
    except TimeoutError:
        return {"error": "BODY_TIMEOUT"}
    except (OSError, http.client.HTTPException):
        return {"error": "BODY_INTERRUPTED"}
    partial = len(body) > limit or response.status == 206 or response.getheader("Content-Range") is not None
    if length is not None and not partial and len(body) != length:
        return {"error": "BODY_INTERRUPTED"}
    if partial and not preview:
        return {"error": "TOO_LARGE"}
    charset = response.headers.get_content_charset("utf-8")
    if charset not in ("utf-8", "ascii", "iso-8859-1", "windows-1252", "gbk", "gb2312", "gb18030", "big5"):
        charset = "utf-8"
    text = body[:limit].decode(charset, errors="replace")
    if preview and mime in ("text/html", "application/xhtml+xml"):
        text = PageText().extract(text)
        if not text:
            return {"error": "NO_READABLE_TEXT"}
    result = {"text": text[:24000], "truncated": partial or len(text) > 24000}
    if not partial:
        result["sha256"] = hashlib.sha256(body).hexdigest()
    return result


def fetch(target, proxy, timeout, preview):
    url = urlsplit(target)
    gateway = urlsplit(proxy)
    # Connect only to the configured proxy. HTTPS verifies the origin through
    # CONNECT; no automatic redirects, cookies, environment proxies or netrc.
    secure = url.scheme == "https"
    conn_type = http.client.HTTPSConnection if secure else http.client.HTTPConnection
    with closing(conn_type(gateway.hostname, gateway.port or 80, timeout=timeout)) as conn:
        path = target
        if secure:
            conn.set_tunnel(url.hostname, 443, headers={"Host": url.hostname + ":443"})
            path = (url.path or "/") + ("?" + url.query if url.query else "")
        conn.request("GET", path, headers={"Host": url.hostname, "User-Agent": "Dola-WebFetch/1.0",
                                           "Connection": "close", "Accept-Encoding": "identity"})
        with conn.getresponse() as response:
            return read_page(response, preview)


if __name__ == "__main__":
    try:
        result = fetch(**json.load(sys.stdin))
    except TimeoutError:
        result = {"error": "TIMEOUT"}
    except ssl.SSLError:
        result = {"error": "TLS_ERROR"}
    except ConnectionError:
        result = {"error": "NETWORK_ERROR"}
    except OSError as exc:
        result = {"error": "PROXY_REFUSED" if str(exc).startswith("Tunnel connection failed") else "NETWORK_ERROR"}
    except (ValueError, http.client.HTTPException):
        result = {"error": "INVALID_RESPONSE"}
    print(json.dumps(result))
