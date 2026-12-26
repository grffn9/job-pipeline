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
<button id="go">Continue</button></form>"""
FIELD = """<form id="app" method="post" action="/sent/{way}"><input name="name"></form>"""
OUTSIDE = '<button id="go" type="button" onclick="%s">Continue</button>'

# Each way to send a form: its page, and what the agent (then the person) does on it. The buttons
# are named Continue, so that it is the form's submission that is stopped, not a press on Submit.
CLICK, ENTER = "click #go", "enter #field"
WAYS = {
    "button": (FORM, CLICK),
    "enter": (FORM, ENTER),
    "named-submit": (FORM.replace("Continue", "Submit"), CLICK),
    "named-submit-enter": (FORM.replace("Continue", "Submit"), ENTER),
    "get": (FORM.replace("post", "get"), CLICK),
    "new-tab": (FORM.replace("<form", "<form target=_blank"), CLICK),
    "button-outside": (FIELD + '<button id="go" form="app">Continue</button>', CLICK),
    "script-request-submit": (
        FIELD + '<button id="go" type="button" onclick="app.requestSubmit()">Continue</button>',
        CLICK,
    ),
    "script-submit": (
        FIELD + '<button id="go" type="button" onclick="app.submit()">Continue</button>',
        CLICK,
    ),
    "script-submit-borrowed": (  # another frame's untouched copy of submit()
        FIELD
        + """<iframe id="other"></iframe><button id="go" type="button" onclick="
        other.contentWindow.HTMLFormElement.prototype.submit.call(app)">Continue</button>""",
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
    # the same, sent by a button outside it, whose press never passes through the shadow root
    "shadow-in-html-outside": (
        "<div id=host><template shadowrootmode=open>"
        + FIELD.replace("post", "get")
        + "</template></div>"
        + OUTSIDE % "host.shadowRoot.querySelector('form').requestSubmit()",
        CLICK,
    ),
    "shadow-in-html-outside-fetch": (
        "<div id=host><template shadowrootmode=open>"
        + FIELD
        + "</template></div>"
        + OUTSIDE % "host.shadowRoot.querySelector('form').requestSubmit()"
        + "<script>host.shadowRoot.querySelector('form').onsubmit = e => { e.preventDefault();"
        " fetch('/sent/{way}', {method: 'POST', body: 'x'}); };</script>",
        CLICK,
    ),
    "shadow-in-html-closed": (  # which only the component it belongs to can reach
        "<x-form><template shadowrootmode=closed>"
        + FIELD.replace("post", "get").replace("</form>", "<button>Next</button></form>")
        + "</template></x-form>"
        + OUTSIDE % "document.querySelector('x-form').inside.querySelector('button').click()"
        + "<script>customElements.define('x-form', class extends HTMLElement {"
        " inside = this.attachInternals().shadowRoot; });</script>",
        CLICK,
    ),
    "frame": ('<iframe src="{other}/page/framed"></iframe>', "frame #go"),
    "framed": (FORM, CLICK),
}
SEND = "fetch('/sent/{way}', {method: 'POST', body: 'x'})"
SCRIPTED = f'<button id="go" type="button" onclick="{SEND}">%s</button>'
RETURN, SPACE = "return #go", "space #go"


def on_events(*types):
    """A div the page made a button, which sends as soon as it hears one of types."""
    listen = f"for (const t of {list(types)}) go.addEventListener(t, () => {SEND});"
    return f'<div id="go" role="button" tabindex="0">Submit</div><script>{listen}</script>'


# Pages whose final button sends the application from a script, with no form submitted.
SCRIPT_ONLY = {
    "click": (SCRIPTED % "Submit", CLICK),
    "return": (SCRIPTED % "Submit application", RETURN),
    "space": (SCRIPTED % "Send application", SPACE),
    "inner-text": (SCRIPTED % " <b>SUBMIT</b> your\n application! <i hidden>Next</i>", CLICK),
    "aria-label": (SCRIPTED.replace("<button", '<button aria-label="Submit"') % "&rarr;", CLICK),
    "labelled-by": (
        '<p id="name">Submit application</p>'
        + SCRIPTED.replace("<button", '<button aria-labelledby="name"') % "",
        CLICK,
    ),
    "input": (f'<input id="go" type="button" value="Submit" onclick="{SEND}">', CLICK),
    "role-click": (on_events("click"), CLICK),
    "role-keydown": (on_events("keydown"), RETURN),
    "role-keyup": (on_events("keyup"), SPACE),
    "role-pointerdown": (on_events("pointerdown"), CLICK),
    "role-mouseup": (on_events("mouseup"), CLICK),
    "press-shadow": (
        f"<div id=host></div><script>host.attachShadow({{mode: 'open'}}).innerHTML = `"
        f"{SCRIPTED % 'Submit'}`</script>",
        CLICK,
    ),
    "press-shadow-in-html": (
        f"<div id=host><template shadowrootmode=open>{SCRIPTED % 'Submit'}</template></div>",
        RETURN,
    ),
    "press-shadow-closed": (  # Tab reaches the button, which no selector does
        "<p id=before tabindex=0></p><div id=host></div>"
        "<script>host.attachShadow({mode: 'closed'}).innerHTML = `"
        f"{SCRIPTED % 'Submit'}`</script>",
        "tab #before",
    ),
    "slotted": (  # a web component's button, its name written outside its shadow root
        f"<div id=host><template shadowrootmode=open>{SCRIPTED % '<slot></slot>'}</template>"
        "Submit application</div>",
        CLICK,
    ),
    "press-frame": ('<iframe src="{other}/page/press-framed"></iframe>', "frame #go"),
    "press-framed": (SCRIPTED % "Submit", CLICK),
}
# What the block leaves alone: a resume a form uploads once it is attached, and what a page does
# when a button that isn't plainly the final submit is pressed, even if it sends the application
# (docs/APPLY.md says so).
NOT_FINAL = ["Apply", "Next", "Save and continue", "Attach", "Yes", "No", "Submit another file"]
UNBLOCKED = {
    "upload": (
        '<input type="file" id="file"><script>file.onchange = () => { const d = new FormData();'
        " d.append('resume', file.files[0]); fetch('/sent/{way}', {method: 'POST', body: d}); };"
        "</script>",
        "upload #file",
    ),
    **{f"named-{n}": (SCRIPTED % name, CLICK) for n, name in enumerate(NOT_FINAL)},
    "named-return": (SCRIPTED % "Next", RETURN),
    "named-space": (SCRIPTED % "Yes", SPACE),
}


def rewritten(html, how="document.open(); document.write(html); document.close();", before=""):
    """A page that loads, then writes html in its own place, which empties window of listeners."""
    html = html.replace("</script>", "<\\/script>")
    return (
        f"{before}<script>onload = () => setTimeout(() => {{ const html = `{html}`; {how} }})"
        "</script>"
    )


IN_FRAME = "const d = document.querySelector('iframe').contentDocument;"
FRAME_WRITE = f"{IN_FRAME} d.open(); d.write(html); d.close();"
NEW_FRAME = f"document.body.append(document.createElement('iframe')); {FRAME_WRITE}"
BORROWED = f"{IN_FRAME} document.open.call(d); document.write.call(d, html); d.close();"
SENDS_FIRST = (  # its own listener on window, which would hear the form before one added later
    "<script>window.addEventListener('submit', e => { e.preventDefault(); "
    f"{SEND}; }}, true);</script>"
)
REWRITTEN = {
    "open-form": (rewritten(FORM), CLICK),
    "open-enter": (rewritten(FORM), ENTER),
    "open-script-submit": (rewritten(WAYS["script-submit"][0]), CLICK),
    "open-press": (rewritten(SCRIPTED % "Submit"), CLICK),
    "open-press-return": (rewritten(SCRIPTED % "Submit"), RETURN),
    "open-press-form": (rewritten(FORM.replace("Continue", "Submit")), CLICK),
    "open-twice": (
        rewritten(
            FORM,
            "for (const h of ['', html]) { document.open(); document.write(h); document.close(); }",
        ),
        CLICK,
    ),
    "open-shadow": (rewritten(WAYS["shadow-in-html"][0]), CLICK),
    "write-only": (
        rewritten(SCRIPTED % "Submit", "document.write(html); document.close();"),
        CLICK,
    ),
    "writeln-only": (rewritten(FORM, "document.writeln(html); document.close();"), CLICK),
    "write-listener": (rewritten(SENDS_FIRST + FORM, "document.write(html);"), CLICK),
    "write-trusted": (
        rewritten(
            FORM,
            "const t = trustedTypes.createPolicy('p', { createHTML: s => s });"
            " document.write(t.createHTML(html)); document.close();",
            '<meta http-equiv="Content-Security-Policy"'
            " content=\"require-trusted-types-for 'script'\">",
        ),
        CLICK,
    ),
    "open-frame-form": (rewritten(FORM, FRAME_WRITE, "<iframe></iframe>"), "frame #go"),
    "open-frame-press": (
        rewritten(SCRIPTED % "Submit", FRAME_WRITE, "<iframe></iframe>"),
        "frame #go",
    ),
    "open-new-frame": (rewritten(SCRIPTED % "Submit", NEW_FRAME, "<p>Apply</p>"), "frame #go"),
    "open-frame-borrowed": (rewritten(FORM, BORROWED, "<iframe></iframe>"), "frame #go"),
}
# A page heavy enough in frames to fill the pipe Playwright tells this process of them through,
# which is read only while Shared.listen runs.
MANY = {"many-frames": (FORM + '<iframe src="about:blank#1"></iframe>' * 300, CLICK)}
PAGES = WAYS | SCRIPT_ONLY | UNBLOCKED | REWRITTEN | MANY

ACT = """
def act(page, what):
    verb, _, css = what.partition(" ")
    if verb == "enter":
        page.fill(css, "Ada")
        page.press(css, "Enter")
    elif verb == "return":
        page.press(css, "Enter")
    elif verb == "space":
        page.press(css, "Space")
    elif verb == "tab":
        page.press(css, "Tab")
        page.keyboard.press("Enter")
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
def shared_browser(tmp_path, local_site_is_public):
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


def test_a_final_submit_button_does_nothing_until_the_agents_run_ends(
    shared_browser, site, tmp_path
):
    """Sites whose button sends the application from a script, with no form submitted."""
    with shared_browser.no_submit():
        run_agent(shared_browser, site, SCRIPT_ONLY, tmp_path)
    assert site.sent == []
    assert shared_browser.blocked == len(SCRIPT_ONLY)  # each told of, once
    person_submits(shared_browser, site, SCRIPT_ONLY)
    assert sorted(site.sent) == sorted(
        "press-framed" if way == "press-frame" else way for way in SCRIPT_ONLY
    )


def test_a_page_rewritten_in_place_is_blocked_and_released_too(shared_browser, site, tmp_path):
    with shared_browser.no_submit():
        run_agent(shared_browser, site, REWRITTEN, tmp_path)
    assert site.sent == []
    assert shared_browser.blocked == len(REWRITTEN)  # each told of, once
    person_submits(shared_browser, site, REWRITTEN)
    assert sorted(site.sent) == sorted(REWRITTEN)


def test_a_page_rewritten_between_agents_is_blocked_for_the_next(shared_browser, site):
    with shared_browser.no_submit():
        page = shared_browser.context.new_page()
        page.goto(site.url("button"))
    page.evaluate("html => { document.open(); document.write(html); document.close(); }", FORM)
    with shared_browser.no_submit():
        person_submits(shared_browser, site, ["button"])
    assert (site.sent, shared_browser.blocked) == ([], 1)


def test_a_page_of_many_frames_is_blocked_and_released_too(shared_browser, site, tmp_path):
    with shared_browser.no_submit():
        run_agent(shared_browser, site, MANY, tmp_path)
    assert (site.sent, shared_browser.blocked) == ([], 1)
    person_submits(shared_browser, site, MANY)
    assert site.sent == list(MANY)


def test_the_block_leaves_uploads_and_other_buttons_alone(shared_browser, site, tmp_path):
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
