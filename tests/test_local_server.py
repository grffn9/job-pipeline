"""The app's own servers start without looking up a name for their address, which on a Mac can
take half a minute to fail (issue #318)."""

import socket
from types import SimpleNamespace

import pytest

from job_pipeline import browser_proxy, ui


@pytest.fixture
def lookups(monkeypatch):
    """Every address whose name was asked for."""
    asked = []

    def look_up(host="", *args):
        asked.append(host)
        return "a-slow-name.example"

    for name in ("getfqdn", "gethostbyaddr", "getnameinfo"):
        monkeypatch.setattr(socket, name, look_up)
    return asked


def test_the_ui_server_starts_without_a_name_lookup(lookups):
    with ui.serve(SimpleNamespace(bind_host="127.0.0.1", hostname=""), port=0) as server:
        assert lookups == []
        bound, port = server.socket.getsockname()
        assert (bound, port) == ("127.0.0.1", server.server_port)
        assert port and server.url == f"http://127.0.0.1:{port}/"


def test_the_browser_proxy_starts_without_a_name_lookup(lookups):
    with browser_proxy.running() as address:
        assert lookups == []
        host, port = address.removeprefix("http://").split(":")
        socket.create_connection((host, int(port)), timeout=10).close()
