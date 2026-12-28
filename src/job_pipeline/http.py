"""Tiny HTTP helpers on the standard library, with retries and HTML-to-text."""

from __future__ import annotations

import functools
import gzip
import io
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from http.client import BadStatusLine, HTTPException, IncompleteRead, LineTooLong, UnknownProtocol

import truststore

from . import addresses

# Verify TLS with the OS trust store (Windows/macOS/Linux) rather than Python's bundled view
# of it, which rejects some valid chains (seen with Workday's Let's Encrypt certificates).
truststore.inject_into_ssl()

USER_AGENT = "Mozilla/5.0 (compatible; job-pipeline/0.1)"
TIMEOUT = 30
MAX_DECODED = 64 * 1024 * 1024  # a few KB of gzip can expand to gigabytes
_AFTER_HOST = re.compile(r"(?<=//)([^/?#]*)(.*)", re.S)
# What a browser would encode for the person: a space, or any character outside ASCII. Control
# characters aren't here, so http.client still refuses them.
_UNENCODED = re.compile(r"[ \u00a0-\U0010ffff]+")
_BAD_GZIP = (gzip.BadGzipFile, EOFError, zlib.error)  # damaged in transit: worth another try


# Hosts that answer some requests with HTTP 429 and a browser check nothing here should try to
# pass: seconds between two requests to one of them, whichever threads make them. Workday did so
# to 14 of 91 postings read one at a time, at random: the same address mostly answered a second
# or two later. So a lone 429 costs a short wait, and only a run of them holds the site for long.
# Refusals come per data center (_WORKDAY_CENTER), not per company: from a server, companies on wd1
# not asked before were refused along with the others there while wd5 and wd504 went on answering.
# They also depend on the address asking: a server that had asked a lot was refused most requests
# even 10 seconds apart, while a home connection got 32 of 32 answered at 3 seconds. No pace here
# clears that, so sources/workday.py also asks for less and keeps what it got.
# "host/path" spaces only the addresses under that path: Microsoft's API refused every request for
# over 15 minutes after a quick run of them and 1 of 22 asked 4 seconds apart, its pages none.
SPACED_HOSTS = {
    "myworkdayjobs.com": 3.0,
    "metacareers.com": 0.5,
    "apply.careers.microsoft.com/api": 4.0,
}
_WORKDAY_CENTER = re.compile(r"(?:^|\.)(wd\d+\.myworkdayjobs\.com)$")
# Seconds every request to a spaced host waits after its first 429 in a row, its second, ...
BLOCKED_PAUSES = (3.0, 6.0, 15.0, 30.0, 60.0)
LONGEST_PAUSE = 60.0  # the most it waits, whatever its Retry-After says
BLOCKED_TRIES = 6  # tries a request to a spaced host gets while the answer is 429
# Requests this process has open to a site at once, whichever threads make them: Meta's pages are
# about 1 MB each.
AT_ONCE = {"metacareers.com": threading.BoundedSemaphore(2)}


class _Spacing:
    """Spaces this process's requests to each SPACED_HOSTS host, and holds them all after a 429.
    Hosts that share a limit (_spaced) share the spacing and the hold, but each is shut on its own:
    one company's site giving up doesn't fail the next company's at once."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next: dict[str, float] = {}  # when a host may be asked again
        self._row: dict[str, int] = {}  # 429s in a row from a host, over all its requests
        self._shut: set[str] = set()  # hosts a request gave up on, until one answers again

    @staticmethod
    def _gap(host: str) -> float:
        ends = (g for end, g in SPACED_HOSTS.items() if host == end or host.endswith("." + end))
        return next(ends, 0.0)

    def wait(self, url: str) -> bool:
        """Return once it is this request's turn to ask url's host: True, or at once False when
        the host is shut and still held, so there is no use asking."""
        host = _spaced(url)
        gap = self._gap(host)
        while gap:
            with self._lock:
                now = time.monotonic()
                due = self._next.get(host, 0.0)
                if due <= now:
                    self._next[host] = now + gap
                    return True
                if _host(url) in self._shut:
                    return False
            time.sleep(due - now)  # then look again: a 429 may have moved it meanwhile
        return True

    def blocked(self, url: str, retry_after: str | None) -> bool:
        """Hold every request to url's host after a 429, longer for each in a row; False for a
        host that isn't spaced."""
        host = _spaced(url)
        if not self._gap(host):
            return False
        asked = (retry_after or "").strip()
        seconds = float(asked) if asked.isdecimal() else 0.0
        with self._lock:
            row = self._row[host] = self._row.get(host, 0) + 1
            pause = BLOCKED_PAUSES[min(row, len(BLOCKED_PAUSES)) - 1]
            pause = min(max(seconds, pause), LONGEST_PAUSE)
            self._next[host] = max(self._next.get(host, 0.0), time.monotonic() + pause)
        return True

    def try_again(self, url: str, tries: int) -> bool:
        """Whether a request to a spaced host answered 429 on each of its tries gets another. Once
        one has used them all the site is shut until it answers: one request asks it after each
        hold and the rest fail at once, so a site that blocks everything doesn't keep a scan
        waiting at every posting."""
        host = _host(url)
        with self._lock:
            if tries >= BLOCKED_TRIES:
                self._shut.add(host)
            return host not in self._shut

    def answered(self, url: str) -> None:
        """url's host answered with something other than a 429: it isn't blocking."""
        with self._lock:
            self._row.pop(_spaced(url), None)
            self._shut.discard(_host(url))


def _host(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:  # a malformed address, refused before it is asked
        return ""


def _spaced(url: str) -> str:
    """What waits together: a Workday site's data center, the SPACED_HOSTS entry with a path that
    url is under, else url's host."""
    host = _host(url)
    if center := _WORKDAY_CENTER.search(host):
        return center[1]
    for entry in SPACED_HOSTS:
        name, _, path = entry.partition("/")
        if path and host == name and urllib.parse.urlsplit(url).path.startswith(f"/{path}/"):
            return entry
    return host


_spacing = _Spacing()


def _turn(url: str) -> AbstractContextManager:
    """One of the requests url's site may have open at once (AT_ONCE), held until it is read."""
    host = _host(url)
    ends = (s for end, s in AT_ONCE.items() if host == end or host.endswith("." + end))
    return next(ends, nullcontext())


class FetchError(RuntimeError):
    """A request that got no usable reply; status is the HTTP error code when there was one."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status

    @property
    def gone(self) -> bool:
        """Whether the site said there is nothing at the address, not merely failed to answer."""
        return self.status in (404, 410)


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


class _PublicOnly:
    """A urllib handler whose connections only ever reach a public address."""

    def do_open(self, http_class, req, **kwargs):
        def connection(host, **options):
            conn = http_class(host, **options)
            conn._create_connection = addresses.connect
            return conn

        if not (req.has_proxy() or req._tunnel_host):
            return super().do_open(connection, req, **kwargs)
        # The connection is to the proxy the owner set, which may well be on a private network:
        # it is the site's own name that must be public.
        site = urllib.parse.urlsplit(req.full_url)
        port = site.port or (443 if site.scheme == "https" else 80)
        try:
            addresses.resolve(site.hostname or "", port)
        except OSError as e:
            raise urllib.error.URLError(e) from e
        return super().do_open(http_class, req, **kwargs)


class _HTTPHandler(_PublicOnly, urllib.request.HTTPHandler):
    pass


class _HTTPSHandler(_PublicOnly, urllib.request.HTTPSHandler):
    pass


class _RedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to a public link."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _require_public(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _require_public(url: str) -> None:
    if not addresses.is_public_url(url):
        raise addresses.NotPublicError("the link isn't to a public site")


def _encoded(url: str) -> str:
    """url as it can be asked for: raw spaces and accents after its host percent-encoded, as a
    browser does. What is already encoded stays as it is, and so does the host."""

    def after_host(m: re.Match[str]) -> str:
        return m[1] + _UNENCODED.sub(lambda raw: urllib.parse.quote(raw[0]), m[2])

    return _AFTER_HOST.sub(after_host, url.strip(), count=1)


@functools.cache
def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_HTTPHandler, _HTTPSHandler, _RedirectHandler)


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
    """The reply's body and the address it came from, after any redirects. Only public sites are
    asked (addresses.py), each redirect's included: FetchError for any other."""
    hdrs = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
        "Accept-Encoding": "gzip",
    }
    hdrs.update(headers or {})
    address = _encoded(url)
    last: Exception | None = None
    attempt = blocks = 0  # tries that failed, and those a spaced host answered with a 429
    while attempt < retries:
        req = urllib.request.Request(address, data=data, headers=hdrs, method=method)
        try:
            _require_public(address)
            if not _spacing.wait(address):
                raise FetchError(f"HTTP 429 for {url}", 429)
            with _turn(address), _opener().open(req, timeout=timeout) as resp:
                _spacing.answered(address)
                body = _decode(resp.read(), resp.headers.get("Content-Encoding"), url)
                return body, resp.geturl()
        except addresses.NotPublicError as e:
            raise FetchError(f"Refused {url}: {e}") from e
        except urllib.error.HTTPError as e:
            last = e
            if e.code != 429:
                _spacing.answered(address)
            elif _spacing.blocked(address, e.headers.get("Retry-After") if e.headers else None):
                blocks += 1
                if _spacing.try_again(address, blocks):
                    continue  # the next try waits its turn, as every other request there does
                raise FetchError(f"HTTP 429 for {url}", 429) from e
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                attempt += 1
                time.sleep(2 * attempt)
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
            attempt += 1
            if attempt < retries:
                time.sleep(2 * attempt)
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


def _json(body: bytes, url: str):
    """A reply's JSON; FetchError when it is anything else, such as an HTML error page sent as 200.
    The message leaves out the reply, which is raw server bytes."""
    try:
        return json.loads(body)
    except (ValueError, RecursionError) as e:  # UnicodeDecodeError is a ValueError
        raise FetchError(f"Reply from {url} isn't valid JSON: {type(e).__name__}") from e


def get_json(url: str, params: dict | None = None, headers: dict | None = None):
    if params:
        url = f"{url}{'&' if '?' in url else '?'}{urllib.parse.urlencode(params, doseq=True)}"
    return _json(_request(url, headers=headers), url)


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
    reply = _request(url, data=json.dumps(body).encode(), headers=hdrs, method="POST")
    return _json(reply, url)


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
        elif tag in ("td", "th") and self.parts[-1:] != ["\n"]:
            self.parts.append(" ")  # cells of one row stay on one line, as separate words

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


# A "<" that starts no whole tag: another "<" or the end comes before its ">". HTMLParser would
# take the words after it as part of a tag and lose them. Only a quoted value may hold "<" or ">".
_STRAY_LT = re.compile(r"""<(?=/?[a-zA-Z])(?!(?:=\s*"[^"]*"|=\s*'[^']*'|=(?!\s*["'])|[^<>=])++>)""")


def html_to_text(html: str) -> str:
    """Strip tags; also handles HTML that arrives entity-escaped (Greenhouse does this)."""
    if not html:
        return ""
    if "&lt;" in html and "<" not in html:
        html = unescape(html)
    parser = _TextExtractor()
    # Can still be lost: words between a stray "<" and a later ">" ("<a lot> of"), which read as
    # a tag, and those after a comment that is never closed.
    parser.feed(_STRAY_LT.sub("&lt;", html))
    parser.close()  # without this, text after the last tag that holds a "&" is dropped
    text = unescape("".join(parser.parts))
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()
