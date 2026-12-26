"""Only public sites are fetched: what a link says, what its name resolves to and where it
redirects. Names resolve through a made-up table and connections go to a server on localhost."""

from __future__ import annotations

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from job_pipeline import addresses, edits, http, manual, onboarding, posting

PUBLIC = "93.184.215.14"
PAGE = b"<h1>ML Engineer</h1>"

NOT_PUBLIC = [
    "http://127.0.0.1/jobs/1",
    "http://127.1/jobs/1",
    "http://2130706433/jobs/1",
    "http://0x7f.0.0.1/jobs/1",
    "http://localhost/jobs/1",
    "http://localhost./jobs/1",
    "http://10.0.0.5/jobs/1",
    "http://192.168.1.1/jobs/1",
    "http://169.254.169.254/jobs/1",
    "http://[::1]/jobs/1",
    "http://[::ffff:10.0.0.5]/jobs/1",
    "http://[fd00::1]/jobs/1",
    "http://１２７.0.0.1/jobs/1",
    "http://app/jobs/1",
    "http://db.internal/jobs/1",
    "https://jobs.example.com:8443/jobs/1",
    "https://me:pw@jobs.example.com/jobs/1",
]


@pytest.mark.parametrize("url", NOT_PUBLIC)
def test_a_link_that_is_not_to_a_public_site_is_refused_when_entered(url):
    with pytest.raises(manual.EntryError, match="public site"):
        manual.clean_link(url)
    with pytest.raises(edits.EditError, match="public site"):
        edits.read("url", url)


def test_a_redirect_link_is_not_resolved_to_a_private_address():
    with pytest.raises(manual.EntryError):
        manual.clean_link("https://www.linkedin.com/x", resolve=lambda _: "http://10.0.0.5/jobs/1")


@pytest.mark.parametrize(
    "url",
    [
        "https://jobs.example.com/1?gh_jid=2#apply",
        "http://jobs.example.com:80/1",
        "HTTPS://Jobs.Example.com./1",
        "https://jobs.köln.example/1",
        "https://jobs.example.xn--p1ai/1",
    ],
)
def test_a_public_link_is_accepted(url):
    assert manual.clean_link(url) == url
    assert edits.read("url", url) == url


def test_a_companys_careers_link_must_be_public():
    spec = onboarding.step("companies")
    listed = {"name": "Acme", "careers": "http://10.0.0.5.example.com/jobs"}
    assert onboarding._companies(spec, [listed])[0]["careers"] == listed["careers"]
    with pytest.raises(onboarding.SurveyError, match="Acme's careers site must be a public one"):
        onboarding._companies(spec, [{"name": "Acme", "careers": "http://10.0.0.5/jobs"}])


def test_a_saved_link_to_a_private_address_is_no_apply_page():
    assert posting.apply_url({"url": "http://10.0.0.5/apply"}, None) == ""
    public = "https://careers.acme.example/apply"
    assert posting.apply_url({"url": public}, None) == public


@pytest.mark.parametrize(
    ("ip", "public"),
    [
        (PUBLIC, True),
        ("2606:4700::1111", True),
        ("::ffff:93.184.215.14", True),
        ("64:ff9b::5db8:d70e", True),  # the public address, on an IPv6-only network
        ("127.0.0.1", False),
        ("0.0.0.0", False),
        ("10.1.2.3", False),
        ("172.16.0.1", False),
        ("192.168.0.1", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),
        ("224.0.1.1", False),
        ("240.0.0.1", False),
        ("255.255.255.255", False),
        ("::", False),
        ("::1", False),
        ("::127.0.0.1", False),
        ("::ffff:127.0.0.1", False),
        ("64:ff9b::a00:5", False),
        ("2002:a00:5::1", False),
        ("2001:0:a00:5::1", False),
        ("2001:db8::1", False),
        ("fd00::1", False),
        ("fe80::1", False),
        ("fe80::1%eth0", False),
        ("ff02::1", False),
        ("not an address", False),
    ],
)
def test_which_ip_addresses_are_public(ip, public):
    assert addresses.is_public_ip(ip) is public


@pytest.fixture
def net(monkeypatch, no_proxy):
    """Made-up names (net.names: host -> IPs) whose connections all reach one local server,
    playing net.pages (host + path -> a page, or a redirect's target). net.dialled is every IP
    connected to and net.asked every page asked for."""
    ns = SimpleNamespace(
        names={"jobs.example.com": [PUBLIC]},
        pages={"jobs.example.com/1": PAGE},
        dialled=[],
        asked=[],
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            page = self.path if "://" in self.path else self.headers["Host"] + self.path
            ns.asked.append(page)
            reply = ns.pages.get(page, b"")
            self.send_response(302 if isinstance(reply, str) else 200)
            if isinstance(reply, str):
                self.send_header("Location", reply)
                reply = b""
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    ns.port = server.server_port
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    dial = socket.create_connection

    def resolve(host, port, *args, **kwargs):
        if host == "127.0.0.1":  # the local server itself
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, port))]
        if host not in ns.names:
            raise socket.gaierror(f"no such name: {host}")
        ips = ns.names[host]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]

    def connect(address, *args, **kwargs):
        ns.dialled.append(address[0])
        if address[0] in getattr(ns, "down", ()):
            raise ConnectionRefusedError
        return dial(("127.0.0.1", ns.port), *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(http.time, "sleep", lambda _: None)
    yield ns
    server.shutdown()
    server.server_close()


def test_a_public_posting_is_read_at_the_address_that_was_checked(net):
    assert posting.page_text("http://jobs.example.com/1") == "ML Engineer"
    assert net.dialled == [PUBLIC]


def test_the_next_address_is_tried_when_one_does_not_answer(net):
    net.names["jobs.example.com"] = ["93.184.215.15", PUBLIC]
    net.down = ["93.184.215.15"]
    assert posting.page_text("http://jobs.example.com/1") == "ML Engineer"
    assert net.dialled == ["93.184.215.15", PUBLIC]


def test_an_ipv4_address_is_tried_before_an_ipv6_one(net):
    """They are tried in turn, so a network whose IPv6 goes nowhere doesn't hold up each page."""
    net.names["jobs.example.com"] = ["2606:4700::1111", PUBLIC]
    assert posting.page_text("http://jobs.example.com/1") == "ML Engineer"
    assert net.dialled == [PUBLIC]


@pytest.mark.parametrize("url", NOT_PUBLIC)
def test_a_saved_link_that_is_not_public_is_never_fetched(net, url):
    assert posting.page_text(url) == ""
    with pytest.raises(http.FetchError, match="public"):
        http.get_page(url)
    assert net.dialled == []


@pytest.mark.parametrize("ips", [["10.0.0.5"], ["::ffff:10.0.0.5"], [PUBLIC, "10.0.0.5"]])
@pytest.mark.parametrize("scheme", ["http", "https"])
def test_a_name_that_resolves_to_a_private_address_is_never_connected_to(net, ips, scheme):
    net.names["jobs.example.com"] = ips
    with pytest.raises(http.FetchError, match="public address") as refused:
        http.get_text(f"{scheme}://jobs.example.com/1")
    assert net.dialled == []
    assert "10.0.0.5" not in str(refused.value)


def test_a_redirect_to_another_public_page_is_followed(net):
    net.names["acme.example.com"] = [PUBLIC]
    net.pages |= {"jobs.example.com/old": "http://acme.example.com/a", "acme.example.com/a": PAGE}
    page = http.get_page("http://jobs.example.com/old")
    assert (page.url, page.html) == ("http://acme.example.com/a", PAGE.decode())


@pytest.mark.parametrize(
    "target", ["/poste/ingénieur ml", "http://jobs.example.com/poste/ingénieur ml"]
)
def test_a_redirect_from_and_to_a_raw_address_is_followed(net, target):
    """A server sends such a Location as UTF-8 bytes, which send_header takes as Latin-1."""
    net.pages |= {
        "jobs.example.com/caf%C3%A9": target.encode().decode("latin-1"),
        "jobs.example.com/poste/ing%C3%A9nieur%20ml": PAGE,
    }
    page = http.get_page("http://jobs.example.com/café")
    assert (page.url, page.html) == (
        "http://jobs.example.com/poste/ing%C3%A9nieur%20ml",
        PAGE.decode(),
    )


def test_the_address_checked_is_the_one_asked_for(net, monkeypatch):
    checked = []
    is_public = addresses.is_public_url
    monkeypatch.setattr(addresses, "is_public_url", lambda u: checked.append(u) or is_public(u))
    net.pages["jobs.example.com/caf%C3%A9%201"] = PAGE
    assert http.get_page("http://jobs.example.com/café 1").url == checked[0]
    assert checked == ["http://jobs.example.com/caf%C3%A9%201"]


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1/café 1", "http://jobs .example.com/é", "http://a@jobs.example.com/é"]
)
def test_a_raw_address_does_not_get_past_the_public_check(net, url):
    with pytest.raises(http.FetchError, match="public"):
        http.get_page(url)
    assert net.dialled == []


@pytest.mark.parametrize(
    "target", ["http://127.0.0.1/admin", "http://inside.example.com/admin", "http://app:80/admin"]
)
def test_a_redirect_to_a_private_address_is_not_followed(net, target):
    net.names |= {"inside.example.com": ["10.0.0.5"], "app": ["10.0.0.6"]}
    net.pages |= {"jobs.example.com/1": "/2", "jobs.example.com/2": target}
    with pytest.raises(http.FetchError, match="public"):
        http.get_page("http://jobs.example.com/1")
    assert net.asked == ["jobs.example.com/1", "jobs.example.com/2"]


def test_a_name_with_no_address_is_an_ordinary_failure(net):
    with pytest.raises(http.FetchError, match="Could not reach"):
        http.get_page("http://gone.example.com/1")


def test_the_owners_proxy_may_be_private_but_the_site_may_not(net, monkeypatch):
    proxy = f"http://127.0.0.1:{net.port}"
    monkeypatch.setattr("urllib.request.getproxies", lambda: {"http": proxy, "https": proxy})
    monkeypatch.setattr("urllib.request.proxy_bypass", lambda host: False)
    net.pages["http://jobs.example.com/1"] = PAGE
    net.names["inside.example.com"] = ["10.0.0.5"]

    assert http.get_text("http://jobs.example.com/1") == PAGE.decode()
    for scheme in ("http", "https"):
        with pytest.raises(http.FetchError, match="public address"):
            http.get_text(f"{scheme}://inside.example.com/1")
    with pytest.raises(http.FetchError, match="Could not reach"):
        http.get_text("http://gone.example.com/1")
    assert net.asked == ["http://jobs.example.com/1"]
