"""The browser agent's browser reaches public addresses only: browser_proxy.py by itself, then
behind the browser fill.shared opens. Names are made up and every page comes from one server on
this computer, so nothing reaches a network."""

import socket
import threading
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from job_pipeline import browser_proxy, fill

PUBLIC, PRIVATE = "93.184.215.14", "10.0.0.5"


@pytest.fixture
def web(monkeypatch, no_proxy):
    """Made-up names (web.names: host -> IP), all played by one local server from web.pages
    (host + path -> HTML, or a redirect's target). web.asked is every request it got, and
    web.dialled every IP the proxy connected to."""
    ns = SimpleNamespace(
        names={
            "jobs.example.com": PUBLIC,
            "cdn.example.com": PUBLIC,
            "inside.example.com": PRIVATE,
        },
        pages={},
        asked=[],
        dialled=[],
        bodies=[],
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            where = self.path if "://" in self.path else self.headers["Host"] + self.path
            ns.asked.append(where)
            ns.bodies.append(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            reply = ns.pages.get(where, "")
            redirect = reply.startswith("http")
            self.send_response(302 if redirect else 200)
            if redirect:
                self.send_header("Location", reply)
            self.send_header("Content-Type", "text/javascript" if ".js" in where else "text/html")
            self.send_header("Set-Cookie", "a=1")
            self.send_header("Set-Cookie", "b=2")
            self.send_header("Content-Length", str(len(reply.encode())))
            self.end_headers()
            self.wfile.write(reply.encode())

        do_POST = do_GET

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    ns.port = server.server_port
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    dial, look_up = socket.create_connection, socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host in ("127.0.0.1", "localhost"):
            return look_up(host, port, *args, **kwargs)
        if host not in ns.names:
            raise socket.gaierror(f"no such name: {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ns.names[host], port))]

    def connect(address, *args, **kwargs):
        if address[0] == "127.0.0.1":
            return dial(address, *args, **kwargs)
        ns.dialled.append(address[0])
        return dial(("127.0.0.1", ns.port), *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "create_connection", connect)
    yield ns
    server.shutdown()
    server.server_close()


@pytest.fixture
def ask(web):
    """Ask the proxy for a URL as a browser does: ask(url, ...) -> its response, read."""
    with browser_proxy.running() as proxy:

        def send(url, method="GET", body=None):
            conn = HTTPConnection(proxy.removeprefix("http://"), timeout=10)
            conn.request(method, url, body)
            reply = conn.getresponse()
            reply.text = reply.read().decode()
            conn.close()
            return reply

        send.proxy = proxy
        yield send


def tunnel(proxy, to):
    """A socket the proxy was asked to tunnel to `to`, and its first answer (b"" for none)."""
    host, _, port = proxy.removeprefix("http://").partition(":")
    sock = socket.create_connection((host, int(port)), timeout=10)
    sock.sendall(f"CONNECT {to} HTTP/1.1\r\nHost: {to}\r\n\r\n".encode())
    try:
        return sock, sock.recv(65536)
    except ConnectionError:
        return sock, b""


# ---------------------------------------------------------------- the proxy itself


def test_a_public_page_is_passed_on_whole(web, ask):
    web.pages["jobs.example.com/apply?id=1"] = "<p>Apply é</p>"
    reply = ask("http://jobs.example.com/apply?id=1")
    assert (reply.status, reply.text) == (200, "<p>Apply é</p>")
    assert reply.headers.get_all("Set-Cookie") == ["a=1", "b=2"]
    assert web.dialled == [PUBLIC]  # the address that was checked


def test_what_a_page_posts_is_passed_on(web, ask):
    assert ask("http://jobs.example.com/save", "POST", b"draft").status == 200
    assert (web.asked, web.bodies) == (["jobs.example.com/save"], [b"draft"])


def test_a_redirect_is_the_browsers_to_follow(web, ask):
    web.pages["jobs.example.com/old"] = "http://inside.example.com/"
    reply = ask("http://jobs.example.com/old")
    assert (reply.status, reply.headers["Location"]) == (302, "http://inside.example.com/")
    assert web.asked == ["jobs.example.com/old"]


NOT_PUBLIC = [
    "inside.example.com",
    "127.0.0.1",
    "localhost",
    "10.0.0.5",
    "169.254.169.254",
    "[::1]",
    "app",
    "printer.local",
    "jobs.example.com:8080",
]


@pytest.mark.parametrize("host", NOT_PUBLIC)
def test_a_page_that_is_not_public_is_refused_in_words(web, ask, host):
    reply = ask(f"http://{host}/admin")
    assert reply.status == 403
    assert "not at a public address" in reply.text
    assert (web.asked, web.dialled) == ([], [])


@pytest.mark.parametrize("host", NOT_PUBLIC)
def test_a_tunnel_to_an_address_that_is_not_public_is_refused(web, ask, host):
    sock, answer = tunnel(ask.proxy, host if host.endswith(":8080") else f"{host}:443")
    sock.close()
    assert b" 403 " in answer.splitlines()[0]
    assert (web.asked, web.dialled) == ([], [])


def test_a_tunnel_to_a_public_site_carries_both_ways(web, ask):
    web.pages["jobs.example.com/x"] = "hello"
    sock, answer = tunnel(ask.proxy, "jobs.example.com:443")
    assert b" 200 " in answer.splitlines()[0]
    sock.sendall(b"GET /x HTTP/1.0\r\nHost: jobs.example.com\r\n\r\n")
    with sock, sock.makefile("rb") as f:
        assert f.read().endswith(b"hello")
    assert web.dialled == [PUBLIC]


def test_a_site_that_cannot_be_reached_is_not_called_private(web, ask):
    assert ask("http://gone.example.com/").status == 502
    sock, answer = tunnel(ask.proxy, "gone.example.com:443")
    sock.close()
    assert answer == b""  # closed: the browser's error then differs from a refusal's


def test_the_owners_proxy_may_be_private_but_the_site_may_not(web, ask, monkeypatch):
    owners = f"http://ada:pw@127.0.0.1:{web.port}"
    monkeypatch.setattr("urllib.request.getproxies", lambda: {"http": owners, "https": owners})
    monkeypatch.setattr("urllib.request.proxy_bypass", lambda host: False)
    web.pages["http://jobs.example.com/1"] = "through"
    assert ask("http://jobs.example.com/1").text == "through"
    assert ask("http://inside.example.com/1").status == 403
    sock, answer = tunnel(ask.proxy, "inside.example.com:443")
    sock.close()
    assert b" 403 " in answer.splitlines()[0]
    assert web.asked == ["http://jobs.example.com/1"]


# ---------------------------------------------------------------- behind the agent's browser


@pytest.fixture
def browser(web, tmp_path):
    """The browser the agent's fills share, and web to serve it."""
    pytest.importorskip("playwright.sync_api")
    try:
        with fill.shared(profile_dir=tmp_path / "profile", headless=True) as shared:
            yield shared
    except fill.FillError as e:
        if "couldn't start a browser" in str(e):
            pytest.skip(str(e))
        raise


def failure(page, url):
    """The browser's error for a page that doesn't load."""
    with pytest.raises(Exception, match="net::ERR_") as e:
        page.goto(url)
    return str(e.value)


def test_a_public_form_loads_with_its_frames_and_assets(web, browser):
    web.pages |= {
        "jobs.example.com/apply": "<script src='http://cdn.example.com/a.js'></script>"
        "<iframe src='http://cdn.example.com/form'></iframe>",
        "cdn.example.com/a.js": "document.title = 'ran'",
        "cdn.example.com/form": "<input id=name>",
    }
    page = browser.context.new_page()
    page.goto("http://jobs.example.com/apply")
    page.frame_locator("iframe").locator("#name").fill("Ada")
    assert page.title() == "ran"


def test_a_redirect_to_a_private_address_shows_why_it_did_not_open(web, browser):
    web.pages |= {
        "jobs.example.com/1": f"http://127.0.0.1:{web.port}/admin",
        "jobs.example.com/2": "http://inside.example.com/admin",
        "jobs.example.com/3": "https://inside.example.com/admin",
    }
    page = browser.context.new_page()
    for path in ("1", "2"):
        page.goto(f"http://jobs.example.com/{path}")
        assert "not at a public address" in page.inner_text("body")
    # the errors the agent's prompt tells apart
    assert "ERR_TUNNEL_CONNECTION_FAILED" in failure(page, "http://jobs.example.com/3")
    assert "ERR_TUNNEL_CONNECTION_FAILED" not in failure(page, "https://gone.example.com/")
    assert web.asked == ["jobs.example.com/1", "jobs.example.com/2", "jobs.example.com/3"]


def test_nothing_in_a_page_reaches_this_computer(web, browser):
    """Frames, images, scripts' requests and web sockets to the local server, by each name."""
    web.pages["jobs.example.com/apply"] = "<p>Apply</p>"
    page = browser.context.new_page()
    page.goto("http://jobs.example.com/apply")
    page.evaluate(
        """async port => {
          for (const host of ['127.0.0.1', 'localhost', '[::1]', 'inside.example.com']) {
            const url = `http://${host}:${port}/`;
            for (const tag of ['iframe', 'img', 'script']) {
              const e = document.createElement(tag);
              e.src = url + tag;
              document.body.append(e);
            }
            await fetch(url + 'fetch', {mode: 'no-cors'}).catch(() => {});
            await new Promise(done => {
              const s = new WebSocket(url.replace('http', 'ws') + 'ws');
              s.onclose = done;
            });
          }
        }""",
        web.port,
    )
    page.wait_for_timeout(300)
    assert [a for a in web.asked if not a.endswith("/favicon.ico")] == ["jobs.example.com/apply"]


def test_a_page_cannot_go_around_the_proxy_with_webrtc(web, browser):
    web.pages["jobs.example.com/apply"] = "<p>Apply</p>"
    page = browser.context.new_page()
    page.goto("http://jobs.example.com/apply")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.bind(("127.0.0.1", 0))
        udp.settimeout(2)
        page.evaluate(
            """async port => {
              const c = new RTCPeerConnection({iceServers: [{urls: `stun:127.0.0.1:${port}`}]});
              c.createDataChannel('x');
              await c.setLocalDescription(await c.createOffer());
            }""",
            udp.getsockname()[1],
        )
        with pytest.raises(TimeoutError):
            udp.recv(2048)
