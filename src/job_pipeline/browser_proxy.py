"""The proxy the browser agent's browser makes every request through, so it opens public sites only.

running() starts it on this computer for as long as the browser is open. Each request, a
redirect's, a frame's and an asset's included, is checked as http.py checks its own
(addresses.py): the link must be a public one, and the connection goes to the very address its
name was checked at. What is encrypted stays so: an https site is a tunnel, checked by name.

A refused page says why. A browser shows no page for a tunnel that was refused, only its error
ERR_TUNNEL_CONNECTION_FAILED, so a site that can't be reached gets no answer at all, which is
another error, and agent_fill's prompts can tell the agent which is which.
"""

from __future__ import annotations

import base64
import socket
import threading
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler
from urllib.parse import unquote, urlsplit

from . import addresses
from .local_server import LocalServer

TIMEOUT = 30  # seconds for a site to answer the connection
_CHUNK = 65536
REFUSED = "This page is not at a public address, so job-pipeline's browser didn't open it."
# Headers about one connection, never passed on.
_HOP = frozenset({"connection", "host", "keep-alive", "proxy-authenticate", "proxy-authorization",
                  "proxy-connection", "te", "trailer", "transfer-encoding", "upgrade"})  # fmt: skip

# Browser switches that go with the proxy: WebRTC otherwise sends its packets around it.
BROWSER_ARGS = ("--webrtc-ip-handling-policy=disable_non_proxied_udp",)
# Browsers leave a proxy out for this computer's own addresses unless told not to.
BYPASS = "<-loopback>"


def _checked(url: str) -> tuple[str, int]:
    """url's host and port. NotPublicError unless it is a public link."""
    if not addresses.is_public_url(url):
        raise addresses.NotPublicError("the link isn't to a public site")
    site = urlsplit(url)
    return site.hostname or "", site.port or (443 if site.scheme == "https" else 80)


def _owners_proxy(scheme: str, host: str, port: int) -> tuple[HTTPConnection, dict] | None:
    """A connection to the proxy the owner set for host, if any, and the headers it needs. It may
    well be on a private network, so as in http.py it is host that must be at a public address."""
    proxy = urllib.request.getproxies().get(scheme)
    if not proxy or urllib.request.proxy_bypass(host):
        return None
    addresses.resolve(host, port)
    at = urlsplit(proxy if "://" in proxy else f"http://{proxy}")
    kind = HTTPSConnection if at.scheme == "https" else HTTPConnection
    headers = {}
    if at.username:
        login = f"{unquote(at.username)}:{unquote(at.password or '')}".encode()
        headers["Proxy-Authorization"] = f"Basic {base64.b64encode(login).decode()}"
    return kind(at.hostname or "", at.port, timeout=TIMEOUT), headers


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_CONNECT(self) -> None:
        self.close_connection = True
        try:
            host, port = _checked(f"https://{self.path}")
            if owners := _owners_proxy("https", host, port):
                conn, headers = owners
                conn.set_tunnel(host, port, headers)
                conn.connect()
                site = conn.sock
            else:
                site = addresses.connect((host, port), timeout=TIMEOUT)
        except addresses.NotPublicError:
            return self._refuse()
        except (OSError, HTTPException, ValueError):
            return None  # no answer: see the module's docstring
        with site:
            site.settimeout(None)
            self.send_response_only(200)
            self.end_headers()
            back = threading.Thread(target=self._pass_back, args=(site,), daemon=True)
            back.start()
            try:
                while data := self.rfile.read1(_CHUNK):
                    site.sendall(data)
            except OSError:  # either side went away
                pass
            _hang_up(site)
            back.join()
        return None

    def _pass_back(self, site: socket.socket) -> None:
        try:
            while data := site.recv(_CHUNK):
                self.connection.sendall(data)
        except OSError:
            pass
        _hang_up(self.connection)

    def _pass_on(self) -> None:
        """Ask the site for a plain http page and hand its reply back as it comes."""
        self.close_connection = True
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length > 0 else None
            host, port = _checked(self.path)
            headers = {k: v for k, v in self.headers.items() if k.lower() not in _HOP}
            if owners := _owners_proxy("http", host, port):
                conn, extra = owners
                target, headers = self.path, headers | extra
            else:
                conn = HTTPConnection(host, port, timeout=TIMEOUT)
                conn._create_connection = addresses.connect
                parts = urlsplit(self.path)
                target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            conn.request(self.command, target, body, headers | {"Connection": "close"})
            reply = conn.getresponse()
        except addresses.NotPublicError:
            return self._refuse()
        except (OSError, HTTPException, ValueError):
            return self._say(502, "The site couldn't be reached.")
        try:
            self.send_response_only(reply.status, reply.reason)
            for name, value in reply.getheaders():
                if name.lower() not in _HOP:
                    self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            while data := reply.read1(_CHUNK):
                self.wfile.write(data)
        except (OSError, HTTPException):  # either side went away
            pass
        finally:
            conn.close()
        return None

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _pass_on

    def _refuse(self) -> None:
        self._say(403, REFUSED)

    def _say(self, status: int, text: str) -> None:
        page = f"<!doctype html><title>Not opened</title><p>{text}</p>".encode()
        try:
            self.send_response_only(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(page)
        except OSError:  # the browser went away
            pass

    def log_message(self, *args) -> None:
        pass


def _hang_up(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class _Server(LocalServer):
    request_queue_size = 128  # a page asks for many assets at once

    def handle_error(self, request, client_address) -> None:
        """A browser drops connections all the time: nothing to print."""


@contextmanager
def running() -> Iterator[str]:
    """The proxy's address (http://127.0.0.1:port) while the block runs."""
    server = _Server(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
