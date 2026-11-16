"""Tiny HTTP helpers on the standard library, with retries and HTML-to-text."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from html import unescape
from html.parser import HTMLParser

import truststore

# Verify TLS with the OS trust store (Windows/macOS/Linux) rather than Python's bundled view
# of it, which rejects some valid chains (seen with Workday's Let's Encrypt certificates).
truststore.inject_into_ssl()

USER_AGENT = "Mozilla/5.0 (compatible; job-scan/0.1)"
TIMEOUT = 30


class FetchError(RuntimeError):
    pass


def _request(
    url: str,
    data: bytes | None = None,
    headers: dict | None = None,
    method: str | None = None,
    retries: int = 3,
) -> bytes:
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json, text/html;q=0.9, */*;q=0.8"}
    hdrs.update(headers or {})
    last: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
                continue
            raise FetchError(f"HTTP {e.code} for {url}") from e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
            if attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
                continue
    raise FetchError(f"Could not reach {url}: {last}")


def get_json(url: str, params: dict | None = None, headers: dict | None = None):
    if params:
        url = f"{url}{'&' if '?' in url else '?'}{urllib.parse.urlencode(params, doseq=True)}"
    return json.loads(_request(url, headers=headers))


def get_text(url: str, params: dict | None = None, headers: dict | None = None) -> str:
    """A page's HTML as text."""
    if params:
        url = f"{url}{'&' if '?' in url else '?'}{urllib.parse.urlencode(params, doseq=True)}"
    hdrs = {"Accept": "text/html, */*;q=0.8"}
    hdrs.update(headers or {})
    return _request(url, headers=hdrs).decode("utf-8", errors="replace")


def post_json(url: str, body: dict, headers: dict | None = None):
    hdrs = {"Content-Type": "application/json"}
    hdrs.update(headers or {})
    return json.loads(_request(url, data=json.dumps(body).encode(), headers=hdrs, method="POST"))


class _TextExtractor(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "tr", "section"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    """Strip tags; also handles HTML that arrives entity-escaped (Greenhouse does this)."""
    if not html:
        return ""
    if "&lt;" in html and "<" not in html:
        html = unescape(html)
    parser = _TextExtractor()
    parser.feed(html)
    text = unescape("".join(parser.parts))
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()
