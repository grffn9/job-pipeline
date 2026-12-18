"""Tiny HTTP helpers on the standard library, with retries and HTML-to-text."""

from __future__ import annotations

import gzip
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from http.client import BadStatusLine, HTTPException, IncompleteRead, LineTooLong, UnknownProtocol

import truststore

# Verify TLS with the OS trust store (Windows/macOS/Linux) rather than Python's bundled view
# of it, which rejects some valid chains (seen with Workday's Let's Encrypt certificates).
truststore.inject_into_ssl()

USER_AGENT = "Mozilla/5.0 (compatible; job-pipeline/0.1)"
TIMEOUT = 30
MAX_DECODED = 64 * 1024 * 1024  # a few KB of gzip can expand to gigabytes
_BAD_GZIP = (gzip.BadGzipFile, EOFError, zlib.error)  # damaged in transit: worth another try


class FetchError(RuntimeError):
    """A request that got no usable reply; status is the HTTP error code when there was one."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Page:
    """A page as served: the address it ended at, after any redirects, and its HTML."""

    url: str
    html: str


def _decode(body: bytes, encoding: str | None, url: str) -> bytes:
    """A response body with any gzip removed, refusing one that expands past MAX_DECODED."""
    if (encoding or "").strip().lower() not in ("gzip", "x-gzip"):
        return body
    with gzip.GzipFile(fileobj=io.BytesIO(body)) as f:
        decoded = f.read(MAX_DECODED + 1)
    if len(decoded) > MAX_DECODED:
        raise FetchError(f"Response from {url} expands past {MAX_DECODED} bytes")
    return decoded


def _request(
    url: str,
    data: bytes | None = None,
    headers: dict | None = None,
    method: str | None = None,
    retries: int = 3,
) -> bytes:
    return _reply(url, data, headers, method, retries)[0]


def _reply(
    url: str,
    data: bytes | None = None,
    headers: dict | None = None,
    method: str | None = None,
    retries: int = 3,
    timeout: float = TIMEOUT,
) -> tuple[bytes, str]:
    """The reply's body and the address it came from, after any redirects."""
    hdrs = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
        "Accept-Encoding": "gzip",
    }
    hdrs.update(headers or {})
    last: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = _decode(resp.read(), resp.headers.get("Content-Encoding"), url)
                return body, resp.geturl()
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
                continue
            raise FetchError(f"HTTP {e.code} for {url}", e.code) from e
        except (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            IncompleteRead,
            *_BAD_GZIP,
        ) as e:
            last = e
            if attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
                continue
        # Must follow the clause above: RemoteDisconnected is a BadStatusLine and a ConnectionError,
        # and a hang-up is worth retrying. The name alone, as these carry raw server bytes.
        except (BadStatusLine, LineTooLong, UnknownProtocol) as e:
            raise FetchError(f"Malformed reply from {url}: {type(e).__name__}") from e
        except HTTPException as e:
            if type(e) is not HTTPException:  # InvalidURL and the like are the caller's bug
                raise
            # http.client uses the bare class for its reply-count limits, with fixed text.
            raise FetchError(f"Malformed reply from {url}: {e}") from e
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


def get_page(url: str, retries: int = 2, timeout: float = 15) -> Page:
    """A page's HTML with the address it ended at, giving up sooner than get_text: for checking
    many links, where one slow site shouldn't hold up the rest."""
    body, final = _reply(
        url, headers={"Accept": "text/html, */*;q=0.8"}, retries=retries, timeout=timeout
    )
    return Page(final, body.decode("utf-8", errors="replace"))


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
