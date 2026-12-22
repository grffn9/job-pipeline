"""--agent-fill's block on submitting (`fill.Shared.no_submit`), in a real browser on forms served
from 127.0.0.1 by a server that records every form it is sent.

The agent's part is a second Playwright client in a process of its own, attached the way
Playwright MCP attaches (--cdp-endpoint), while this process waits for it as it does for an agent.
"""

import http.server
import json
import os
import sys
import threading
from types import SimpleNamespace

import pytest

from job_pipeline import agent, fill

pytest.importorskip("playwright.sync_api")

FORM = """<form method="post" action="/sent/{way}"><input id="field" name="name">
<button id="go">Submit</button></form>"""
FIELD = """<form id="app" method="post" action="/sent/{way}"><input name="name"></form>"""

# Each way to send a form: its page, and what the agent (then the person) does on it.
CLICK, ENTER = "click #go", "enter #field"
WAYS = {
    "button": (FORM, CLICK),
    "enter": (FORM, ENTER),
    "get": (FORM.replace("post", "get"), CLICK),
    "new-tab": (FORM.replace("<form", "<form target=_blank"), CLICK),
    "button-outside": (FIELD + '<button id="go" form="app">Submit</button>', CLICK),
    "script-request-submit": (
        FIELD + '<button id="go" type="button" onclick="app.requestSubmit()">Submit</button>',
        CLICK,
    ),
    "script-submit": (
        FIELD + '<button id="go" type="button" onclick="app.submit()">Submit</button>',
        CLICK,
    ),
    "script-submit-borrowed": (  # another frame's untouched copy of submit()
        FIELD
        + """<iframe id="other"></iframe><button id="go" type="button" onclick="
        other.contentWindow.HTMLFormElement.prototype.submit.call(app)">Submit</button>""",
        CLICK,
    ),
    "handler-fetch": (
        FORM + "<script>document.querySelector('form').onsubmit = e => { e.preventDefault();"
        " fetch('/sent/{way}', {method: 'POST', body: 'x'}); };</script>",
        CLICK,
    ),
    "handler-xhr": (
        FORM + "<script>document.querySelector('form').addEventListener('submit', e => {"
        " e.preventDefault(); const x = new XMLHttpRequest(); x.open('POST', '/sent/{way}');"
        " x.send('x'); }, true);</script>",
        ENTER,
    ),
    "shadow-open": (
        "<div id=host></div><script>host.attachShadow({mode: 'open'}).innerHTML = `"
        + FORM
        + "`; host.shadowRoot.querySelector('form').onsubmit = e => { e.preventDefault();"
        " fetch('/sent/{way}', {method: 'POST', body: 'x'}); };</script>",
        CLICK,
    ),
    "shadow-in-html": (
        "<div id=host><template shadowrootmode=open>"
        + FORM.replace("post", "get")
        + "</template></div>",
        CLICK,
    ),
    "frame": ('<iframe src="{other}/page/framed"></iframe>', "frame #go"),
    "framed": (FORM, CLICK),
}
# What the block leaves alone: a resume a form uploads once it is attached, and a page that sends
# from its own script when its button is clicked, with no form submitted (docs/APPLY.md says so).
UNBLOCKED = {
    "upload": (
        '<input type="file" id="file"><script>file.onchange = () => { const d = new FormData();'
        " d.append('resume', file.files[0]); fetch('/sent/{way}', {method: 'POST', body: d}); };"
        "</script>",
        "upload #file",
    ),
    "click-fetch": (
        "<button id=go onclick=\"fetch('/sent/{way}', {method: 'POST', body: 'x'})\">Submit"
        "</button>",
        CLICK,
    ),
}
# A page heavy enough in frames to fill the pipe Playwright tells this process of them through,
# which is read only while Shared.listen runs.
MANY = {"many-frames": (FORM + '<iframe src="about:blank#1"></iframe>' * 300, CLICK)}
PAGES = WAYS | UNBLOCKED | MANY

ACT = """
def act(page, what):
    verb, _, css = what.partition(" ")
    if verb == "enter":
        page.fill(css, "Ada")
        page.press(css, "Enter")
    elif verb == "upload":
        page.set_input_files(css, __file__)
    elif verb == "frame":
        page.frame_locator("iframe").locator(css).click()
    else:
        page.click(css)
"""
AGENT = f"""
import json, sys
from playwright.sync_api import sync_playwright
{ACT}
with sync_playwright() as p:
    browser = p.chromium.connect_over_cdp(sys.argv[1])
    for url, what in json.load(sys.stdin):
        page = browser.contexts[0].new_page()
        page.goto(url)
        act(page, what)
        page.wait_for_timeout(150)
    browser.close()
"""


@pytest.fixture
def site():
    """ns.url(way) is each way's page, and ns.sent the ways whose form reached the server."""
    ns = SimpleNamespace(sent=[])

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            kind, _, way = self.path.split("?")[0].strip("/").partition("/")
            if kind == "sent":
                ns.sent.append(way)
            body = PAGES[way][0] if kind == "page" else "Received"
            body = body.replace("{way}", way).replace("{other}", f"http://localhost:{ns.port}")
            data = f"<!doctype html><title>{way}</title>{body}".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.do_GET()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    ns.port = server.server_port
    ns.url = lambda way: f"http://127.0.0.1:{ns.port}/page/{way}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield ns
    server.shutdown()
    server.server_close()


@pytest.fixture
def shared_browser(tmp_path):
    try:
        with fill.shared(profile_dir=tmp_path / "profile", headless=True) as browser:
            yield browser
    except fill.FillError as e:
        if "couldn't start a browser" in str(e):
            pytest.skip(str(e))
        raise


def run_agent(browser, site, ways, tmp_path):
    script = tmp_path / "agent.py"
    script.write_text(AGENT, encoding="utf-8")
    steps = json.dumps([(site.url(way), PAGES[way][1]) for way in ways])
    argv = [sys.executable, str(script), browser.endpoint]
    logs = tmp_path / "logs"
    ran = agent.run_headless(argv, steps, tmp_path, logs, 120, dict(os.environ), browser.listen)
    assert (ran.returncode, ran.timed_out) == (0, False), ran.err


def person_submits(browser, site, ways):
    """Do each way's step on the page the agent left open, without loading it again."""
    scope = {"__file__": __file__}
    exec(ACT, scope)
    for way in ways:
        [page] = [p for p in browser.context.pages if p.url == site.url(way)]
        scope["act"](page, PAGES[way][1])
        page.wait_for_timeout(300)


def test_no_way_to_submit_a_form_works_until_the_agents_run_ends(shared_browser, site, tmp_path):
    with shared_browser.no_submit():
        run_agent(shared_browser, site, WAYS, tmp_path)
        assert site.sent == []
    assert site.sent == []
    assert shared_browser.blocked == len(WAYS)  # each told of, once
    assert shared_browser.still_blocked == 0
    person_submits(shared_browser, site, WAYS)
    # the framed form is the one "frame" shows, so it is sent from both pages
    assert sorted(site.sent) == sorted("framed" if way == "frame" else way for way in WAYS)


def test_a_page_of_many_frames_is_blocked_and_released_too(shared_browser, site, tmp_path):
    with shared_browser.no_submit():
        run_agent(shared_browser, site, MANY, tmp_path)
    assert (site.sent, shared_browser.blocked) == ([], 1)
    person_submits(shared_browser, site, MANY)
    assert site.sent == list(MANY)


def test_the_block_leaves_uploads_and_a_pages_own_requests_alone(shared_browser, site, tmp_path):
    with shared_browser.no_submit():
        run_agent(shared_browser, site, UNBLOCKED, tmp_path)
    assert site.sent == list(UNBLOCKED)
    assert shared_browser.blocked == 0


def test_the_block_comes_back_for_the_next_agent_in_every_tab(shared_browser, site, tmp_path):
    """The forms filled before stay open while the next is filled; pages the person opens in
    between, to sign in say, submit."""
    with shared_browser.no_submit():
        run_agent(shared_browser, site, ["button"], tmp_path)
    assert shared_browser.blocked == 1

    def sign_in(page):
        page.click("#go")
        page.wait_for_url("**/sent/get*")
        page.goto(site.url("enter"))
        page.press("#field", "Enter")
        page.wait_for_url("**/sent/enter")
        page.go_back()

    shared_browser.show(site.url("get"), sign_in)
    assert site.sent == ["get", "enter"]
    shared_browser.context.new_page().goto(site.url("new-tab"))  # opened while nothing is blocked
    with shared_browser.no_submit():
        person_submits(shared_browser, site, ["button", "new-tab"])
        run_agent(shared_browser, site, ["enter"], tmp_path)
    assert site.sent == ["get", "enter"]
    assert shared_browser.blocked == 3
    person_submits(shared_browser, site, ["button", "new-tab", "enter"])
    assert site.sent[2:] == ["button", "new-tab", "enter"]


def test_the_block_ends_quietly_when_the_person_closed_the_browser(shared_browser, site):
    with shared_browser.no_submit():
        shared_browser.context.close()
    with pytest.raises(fill.FillError, match="couldn't block submitting"):
        with shared_browser.no_submit():
            pytest.fail("an agent would have run unblocked")
