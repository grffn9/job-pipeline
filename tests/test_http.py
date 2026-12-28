"""The shared HTTP helpers, against a real server on localhost."""

from __future__ import annotations

import contextlib
import gzip
import threading
import urllib.error
from http.client import InvalidURL
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from job_pipeline import http
from job_pipeline.http import FetchError, get_json, get_text, post_json

_PAGE = gzip.compress(b"<p>page</p>" * 50)
_BAD_GZIP = {
    "not-gzip": b"this was never gzip",
    "corrupt-stream": _PAGE[:10] + b"\xff" * 20,
    "truncated": _PAGE[:-12],
}
_HUGE = b"a" * 70_000  # past http.client's 65,536-byte line limit
_CHUNKED = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
_LONG_LINES = {
    "status": b"HTTP/1.1 200 " + _HUGE + b"\r\n\r\n",
    "header": b"HTTP/1.1 200 OK\r\nX-Long: " + _HUGE + b"\r\n\r\n",
    "chunk-size": _CHUNKED + _HUGE + b"\r\n",
}
_TOO_MANY = {  # past http.client's limit of 100 of each; valid replies apart from the count
    "headers": b"HTTP/1.1 200 OK\r\n" + b"X-A: 1\r\n" * 200 + b"\r\n",
    "trailers": _CHUNKED + b"0\r\n" + b"X-T: 1\r\n" * 200 + b"\r\n",
    "interim-responses": b"HTTP/1.1 100 Continue\r\n\r\n" * 200 + b"HTTP/1.1 200 OK\r\n\r\n",
}


_NOT_JSON = {
    "html": b"<html>Down for maintenance</html>",
    "empty": b"",
    "cut-off": b'{"jobs": [1,',
    "not-text": b'{"jobs": "\xff"}',
    "too-deep": b"[" * 200_000,
}


class _Short(bytes):
    """A body cut off mid-send: Content-Length promises more, then the connection closes."""


class _Raw(bytes):
    """Bytes sent as the whole reply, for responses a well-behaved server would never write."""


class Site:
    """A local server that plays back canned replies and records each request."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.replies: list[tuple[bytes, str | None]] = []
        self.requests: list[tuple[dict, bytes]] = []

    def next_reply(self) -> tuple[bytes, str | None]:
        """The next canned (body, Content-Encoding); the last one repeats."""
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


@pytest.fixture
def site(monkeypatch, localhost_is_public):
    class Handler(BaseHTTPRequestHandler):
        def _reply(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            sent = self.rfile.read(length)
            server.site.requests.append(({k.lower(): v for k, v in self.headers.items()}, sent))
            body, encoding = server.site.next_reply()
            if isinstance(body, _Raw):
                with contextlib.suppress(OSError):  # the client may hang up mid-send
                    self.wfile.write(body)
                self.close_connection = True
                return
            self.send_response(200)
            if encoding:
                self.send_header("Content-Encoding", encoding)
            missing = 90 if isinstance(body, _Short) else 0
            self.send_header("Content-Length", str(len(body) + missing))
            self.end_headers()
            self.wfile.write(body)

        do_GET = _reply
        do_POST = _reply

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.site = Site(f"http://127.0.0.1:{server.server_port}/")
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    # Don't wait out retry backoff.
    monkeypatch.setattr("job_pipeline.http.time.sleep", lambda _: None)
    yield server.site
    server.shutdown()
    server.server_close()
    thread.join()


class Clock:
    """A stand-in for http.py's time whose sleeps only move it on."""

    def __init__(self) -> None:
        self.now = 100.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(http, "time", clock)
    monkeypatch.setattr(http, "_spacing", http._Spacing())
    return clock


WORKDAY = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/Careers/jobs"


def test_requests_to_a_workday_site_are_spaced_and_other_hosts_never_wait(clock):
    asked = []
    for url in (WORKDAY, WORKDAY, WORKDAY.replace("acme.", "globex."), "https://a.example/"):
        http._spacing.wait(url)
        asked.append(clock.now - 100)
    assert asked == [0, 1.5, 1.5, 1.5]


@pytest.mark.parametrize(
    ("retry_after", "pauses"), [(None, [15, 30]), ("40", [40, 40]), ("9999", [60, 60])]
)
def test_a_429_holds_the_whole_workday_site_before_the_next_try(
    clock, monkeypatch, retry_after, pauses
):
    asked = []

    class Opener:
        def open(self, req, timeout):
            asked.append(clock.now)
            headers = {"Retry-After": retry_after} if retry_after else {}
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", headers, None)

    monkeypatch.setattr(http, "_opener", Opener)
    with pytest.raises(http.FetchError) as e:
        http.post_json(WORKDAY, {})
    assert e.value.status == 429
    assert [b - a for a, b in zip(asked, asked[1:], strict=False)] == pauses
    held = clock.now
    http._spacing.wait(WORKDAY)  # another request there waits too
    assert clock.now > held


def test_get_text_requests_gzip_and_returns_the_decoded_page(site):
    site.replies = [(gzip.compress("<p>Café</p>".encode()), "gzip")]

    assert get_text(site.url) == "<p>Café</p>"
    assert site.requests[0][0]["accept-encoding"] == "gzip"


def test_get_json_decodes_a_gzip_reply(site):
    site.replies = [(gzip.compress(b'{"jobs": [1, 2]}'), "gzip")]

    assert get_json(site.url) == {"jobs": [1, 2]}


def test_post_json_decodes_a_gzip_reply_and_sends_its_body_uncompressed(site):
    site.replies = [(gzip.compress(b'{"ok": true}'), "gzip")]

    assert post_json(site.url, {"q": "ai"}) == {"ok": True}
    headers, sent = site.requests[0]
    assert headers["accept-encoding"] == "gzip"
    assert "content-encoding" not in headers
    assert sent == b'{"q": "ai"}'


def test_a_server_that_ignores_gzip_still_works(site):
    site.replies = [(b'{"plain": true}', None)]

    assert get_json(site.url) == {"plain": True}


@pytest.mark.parametrize("encoding", ["GZIP", "x-gzip", " Gzip "])
def test_gzip_header_variants_are_decoded(site, encoding):
    site.replies = [(gzip.compress(b"<p>page</p>"), encoding)]

    assert get_text(site.url) == "<p>page</p>"


def test_a_callers_accept_encoding_is_respected(site):
    site.replies = [(b"<p>page</p>", None)]

    get_text(site.url, headers={"Accept-Encoding": "identity"})

    assert site.requests[0][0]["accept-encoding"] == "identity"


@pytest.mark.parametrize("bad", _BAD_GZIP.values(), ids=_BAD_GZIP.keys())
def test_bad_gzip_is_retried_and_recovers(site, bad):
    site.replies = [(bad, "gzip"), (_PAGE, "gzip")]

    assert get_text(site.url) == "<p>page</p>" * 50
    assert len(site.requests) == 2


@pytest.mark.parametrize("bad", _BAD_GZIP.values(), ids=_BAD_GZIP.keys())
def test_gzip_that_stays_bad_raises_fetch_error(site, bad):
    site.replies = [(bad, "gzip")]

    with pytest.raises(FetchError):
        get_text(site.url)
    assert len(site.requests) == 3


def test_a_reply_at_the_size_limit_is_returned(site, monkeypatch):
    monkeypatch.setattr("job_pipeline.http.MAX_DECODED", 1000)
    site.replies = [(gzip.compress(b"x" * 1000), "gzip")]

    assert get_text(site.url) == "x" * 1000


def test_a_reply_that_expands_past_the_limit_fails_without_retrying(site, monkeypatch):
    monkeypatch.setattr("job_pipeline.http.MAX_DECODED", 1000)
    site.replies = [(gzip.compress(b"x" * 1001), "gzip")]

    with pytest.raises(FetchError, match="1000"):
        get_text(site.url)
    assert len(site.requests) == 1


def test_a_short_body_is_retried_and_recovers(site):
    site.replies = [(_Short(b"<p>partial"), None), (b"<p>page</p>", None)]

    assert get_text(site.url) == "<p>page</p>"
    assert len(site.requests) == 2


def test_a_body_that_stays_short_raises_fetch_error(site):
    site.replies = [(_Short(b"<p>partial"), None)]

    with pytest.raises(FetchError, match="IncompleteRead"):
        get_text(site.url)
    assert len(site.requests) == 3


def test_a_garbage_status_line_fails_without_retrying(site):
    site.replies = [(_Raw(b"NOT HTTP AT ALL\r\n\r\n"), None)]

    with pytest.raises(FetchError, match="BadStatusLine") as caught:
        get_text(site.url)
    assert len(site.requests) == 1
    assert "NOT HTTP" not in str(caught.value)  # server bytes stay out of logs and terminals


@pytest.mark.parametrize("reply", _LONG_LINES.values(), ids=_LONG_LINES.keys())
def test_an_oversized_line_fails_without_retrying(site, reply):
    site.replies = [(_Raw(reply), None)]

    with pytest.raises(FetchError, match="LineTooLong"):
        get_text(site.url)
    assert len(site.requests) == 1


def test_an_unknown_http_version_fails_without_retrying(site):
    site.replies = [(_Raw(b"HTTP/9.9 200 OK\r\n\r\n"), None)]

    with pytest.raises(FetchError, match="UnknownProtocol"):
        get_text(site.url)
    assert len(site.requests) == 1


@pytest.mark.parametrize("reply", _TOO_MANY.values(), ids=_TOO_MANY.keys())
def test_a_reply_past_a_count_limit_fails_without_retrying(site, reply):
    site.replies = [(_Raw(reply), None)]

    try:
        get_text(site.url)
    except FetchError as e:
        assert "got more than 100" in str(e)
    else:
        pytest.skip("this Python release does not enforce this limit")
    assert len(site.requests) == 1


def test_an_invalid_url_stays_a_caller_error(site):
    site.replies = [(b"<p>page</p>", None)]

    with pytest.raises(InvalidURL):
        get_text(f"{site.url}not\na\npath")
    assert site.requests == []


def test_a_hang_up_before_any_reply_is_still_retried(site):
    site.replies = [(_Raw(b""), None), (b"<p>page</p>", None)]

    assert get_text(site.url) == "<p>page</p>"
    assert len(site.requests) == 2


@pytest.mark.parametrize(
    "ask", [get_json, lambda url: post_json(url, {"q": "ai"})], ids=["get", "post"]
)
@pytest.mark.parametrize("reply", _NOT_JSON.values(), ids=_NOT_JSON.keys())
def test_a_reply_that_is_not_json_raises_fetch_error_without_retrying(site, ask, reply):
    site.replies = [(reply, None)]

    with pytest.raises(FetchError, match="isn't valid JSON") as caught:
        ask(site.url)
    assert site.url in str(caught.value)
    assert "maintenance" not in str(caught.value)  # server bytes stay out of logs and terminals
    assert len(site.requests) == 1
