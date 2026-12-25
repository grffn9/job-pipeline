"""How the fixtures wait for the server under test: long enough for a loaded PC, and no longer
than it takes to see that the server has exited.

The clock is a fake one, moved on only by the wait between two tries, so a slow start takes no
real time and how loaded this PC is changes nothing. The server is a stand-in script."""

import subprocess
import sys
import time

import pytest

from acceptance import conftest

# Answers every request 200 after the seconds in its third argument, once the file named by its
# second exists.
SLOW_SERVER = """
import http.server, pathlib, sys, time

class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        time.sleep(float(sys.argv[3]))
        self.send_response(200)
        self.end_headers()

while not pathlib.Path(sys.argv[2]).exists():
    time.sleep(0.01)
http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), Page).serve_forever()
"""


class Clock:
    """Stands in for the time module in conftest: each wait takes `seconds`, then calls waited."""

    def __init__(self, seconds, waited=lambda clock: None):
        self.now = 0.0
        self.waits = 0
        self.seconds = seconds
        self.waited = waited

    def monotonic(self):
        return self.now

    def sleep(self, _):
        self.now += self.seconds
        self.waits += 1
        self.waited(self)


@pytest.fixture
def server(tmp_path, monkeypatch):
    """server(script, *args): a handle whose server is that Python script."""
    handles = []

    def make(script, *args):
        srv = conftest.ServerHandle(tmp_path, conftest.free_port(), conftest.isolated_env(tmp_path))
        command = [sys.executable, "-c", script, str(srv.port), *map(str, args)]
        monkeypatch.setattr(srv, "command", lambda: command)
        handles.append(srv)
        return srv

    yield make
    for srv in handles:
        srv.stop()


def test_a_server_that_takes_a_minute_to_start_is_waited_for(server, tmp_path, monkeypatch):
    ready = tmp_path / "ready"

    def after_a_minute(clock):
        if clock.now >= 60:
            ready.touch()
            clock.seconds = 0  # what the stand-in still needs is this PC's time, not the clock's
            time.sleep(0.05)

    clock = Clock(20, after_a_minute)
    monkeypatch.setattr(conftest, "time", clock)
    srv = server(SLOW_SERVER, ready, 0)
    srv.start()
    assert srv.proc.poll() is None and clock.now == 60


def test_a_server_slow_to_answer_its_first_page_is_waited_for(server, tmp_path, monkeypatch):
    ready = tmp_path / "ready"
    ready.touch()
    monkeypatch.setattr(conftest, "time", Clock(1, lambda clock: time.sleep(0.05)))
    srv = server(SLOW_SERVER, ready, 1.5)
    srv.start()
    assert srv.proc.poll() is None


def test_a_server_that_exits_is_reported_at_once(server, monkeypatch):
    srv = server("import sys; sys.exit('no such database')")
    clock = Clock(1, lambda clock: srv.proc.wait(60))  # it has exited by the end of the first wait
    monkeypatch.setattr(conftest, "time", clock)
    with pytest.raises(RuntimeError, match=r"exited early \(1\)(?s:.*)no such database"):
        srv.start()
    assert clock.waits <= 1


def test_a_server_that_never_answers_is_given_up_on_and_stopped(server, tmp_path, monkeypatch):
    started = []
    clock = Clock(conftest.START_SECONDS, lambda clock: started.append(srv.proc))
    monkeypatch.setattr(conftest, "time", clock)
    srv = server(SLOW_SERVER, tmp_path / "never", 0)
    with pytest.raises(TimeoutError, match="did not start"):
        srv.start()
    assert isinstance(started[0], subprocess.Popen) and started[0].poll() is not None
