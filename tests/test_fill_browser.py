"""`apply --fill` in a real browser, against a local fixture form served from 127.0.0.1 (never a
job board). Skipped when Playwright or a browser it can start isn't installed."""

import functools
import http.server
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from job_pipeline import fill
from job_pipeline.applicant import Applicant
from job_pipeline.forms import Field

pytest.importorskip("playwright.sync_api")

ADA = Applicant(
    "Ada",
    "Lovelace",
    "ada@example.com",
    links={"linkedin": "https://linkedin.com/in/ada"},
    authorized=True,
    sponsorship=False,
)

# One field of each shape the spike saw on the four boards, keyed as they key them: an id, a
# name, a data-ui; a native select, radios, a combobox and yes/no buttons for choices.
FORM = """<!doctype html>
<html><head><title>Apply</title></head><body>
<form id="app" onsubmit="window.submitted = true; return false;">
  <label>First name <input id="first_name" type="text"></label>
  <label>Email <input name="email" type="email"></label>
  <label>LinkedIn <input name="urls[LinkedIn]" type="text"></label>
  <div>Resume <input type="file" data-ui="resume" id="input_files_x1"></div>
  <div>Cover letter <input type="file" id="cover_letter"></div>
  <label>Are you legally authorized to work in the US?
    <select id="question_1"><option value="">Select...</option><option>Yes</option>
      <option>No</option></select></label>
  <fieldset><legend>Will you now or in the future require sponsorship?</legend>
    <label><input type="radio" name="cards[c][field0]" value="Yes">Yes</label>
    <label><input type="radio" name="cards[c][field0]" value="No">No</label></fieldset>
  <label>Are you eligible to work in Canada?
    <input id="question_2" role="combobox" autocomplete="off"></label>
  <div id="q2-list" role="listbox" hidden></div>
  <div class="entry"><label>Are you authorized to work in the UK?</label>
    <button type="submit" onclick="window.picked = 'Yes'">Yes</button>
    <button type="submit" onclick="window.picked = 'No'">No</button>
    <input type="checkbox" id="uuid-auth" style="display: none"></div>
  <label>Gender <select id="gender"><option value="">Decline to self-identify</option>
    <option>Female</option><option>Male</option></select></label>
  <label><input type="checkbox" id="question_9"> I certify that everything here is true</label>
  <button type="submit" id="submit" onclick="window.submitClicked = true">Submit</button>
</form>
<script>
  const box = document.getElementById('question_2'), list = document.getElementById('q2-list');
  function show() {
    list.innerHTML = '';
    const typed = box.value.toLowerCase();
    for (const o of ['Yes', 'No'].filter(o => o.toLowerCase().startsWith(typed))) {
      const d = document.createElement('div');
      d.setAttribute('role', 'option');
      d.textContent = o;
      d.onclick = () => { box.value = o; box.dataset.chosen = o; list.hidden = true; };
      list.appendChild(d);
    }
    list.hidden = false;
  }
  for (const e of ['focus', 'input', 'click']) box.addEventListener(e, show);
  INJECT
</script>
</body></html>
"""
FIELDS = [
    Field("First name", "short", True, "first_name"),
    Field("Email", "short", True, "email"),
    Field("LinkedIn", "short", False, "urls[LinkedIn]"),
    Field("Resume", "file", True, "resume"),
    Field("Cover letter", "file", False, "cover_letter"),
    Field("Are you legally authorized to work in the US?", "choice", True, "question_1"),
    Field("Will you now or in the future require sponsorship?", "choice", True, "cards[c][field0]"),
    Field("Are you eligible to work in Canada?", "choice", True, "question_2"),
    Field("Are you authorized to work in the UK?", "choice", True, "uuid-auth"),
    Field("Gender", "choice", False, "gender"),
    Field("I certify that everything here is true", "choice", True, "question_9"),
]
# A CAPTCHA challenge showing, as a board shows one: visible, not the invisible kind.
CAPTCHA = (
    "<iframe src='/recaptcha/api2/anchor?k=x' title='reCAPTCHA' width='304' height='78'></iframe>"
)


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_request(self, *args):
        self.server.asked.append(self.path.split("?")[0])

    def log_message(self, *args):
        pass


@pytest.fixture
def site(tmp_path):
    """Serve tmp_path/www on 127.0.0.1; write(name, html) adds a page and returns its URL, and
    write.asked lists the paths the browser has asked for."""
    www = tmp_path / "www"
    www.mkdir()
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Quiet, directory=str(www))
    )
    server.asked = []
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def write(name: str, html: str) -> str:
        (www / name).write_text(html, encoding="utf-8")
        return f"http://127.0.0.1:{server.server_address[1]}/{name}"

    write.asked = server.asked
    yield write
    server.shutdown()
    server.server_close()


@pytest.fixture
def packet(tmp_path):
    folder = tmp_path / "packet"
    folder.mkdir()
    resume, letter = folder / "1_Acme_Resume.docx", folder / "1_Acme_Cover_Letter.docx"
    resume.write_bytes(b"resume")
    letter.write_bytes(b"letter")
    return resume, letter


def run(url: str, plan: fill.Plan, tmp_path: Path, said: list[str]):
    """fill.run headless, with the page's state read at hand-over instead of waiting for the
    person; skipped when no browser starts."""
    seen = {}
    try:
        [result] = fill.run(
            [fill.Tab(url, plan)],
            profile_dir=tmp_path / "browser-profile",
            headless=True,
            say=said.append,
            hand_over=lambda pages, context: seen.update(pages[0].evaluate(STATE)),
        )
    except fill.FillError as e:
        if "couldn't start a browser" in str(e):
            pytest.skip(str(e))
        raise
    return result, seen


STATE = """() => {
  const f = id => document.getElementById(id);
  const file = el => el && el.files.length ? el.files[0].name : '';
  return {
    first_name: f('first_name').value,
    email: document.querySelector('[name=email]').value,
    linkedin: document.querySelector('[name="urls[LinkedIn]"]').value,
    resume: file(document.querySelector('[data-ui=resume]')),
    letter: file(f('cover_letter')),
    question_1: f('question_1').value,
    sponsorship: (document.querySelector('[name="cards[c][field0]"]:checked') || {}).value,
    question_2: f('question_2').dataset.chosen || '',
    picked: window.picked || '',
    gender: f('gender').value,
    certified: f('question_9').checked,
    submitted: !!window.submitted,
    submitClicked: !!window.submitClicked,
    url: location.href,
  };
}"""


def test_fills_every_shape_of_field_and_never_submits(site, packet, tmp_path):
    resume, letter = packet
    url = site("form.html", FORM.replace("INJECT", ""))
    plan = fill.plan("greenhouse", FIELDS, ADA, resume, letter)
    said: list[str] = []
    result, state = run(url, plan, tmp_path, said)
    assert result.stopped is None
    assert [s.key for s in result.missing] == []
    assert state == {
        "first_name": "Ada",
        "email": "ada@example.com",
        "linkedin": "https://linkedin.com/in/ada",
        "resume": "1_Acme_Resume.docx",
        "letter": "1_Acme_Cover_Letter.docx",
        "question_1": "Yes",
        "sponsorship": "No",
        "question_2": "Yes",
        "picked": "Yes",
        "gender": "",  # EEO: never touched
        "certified": False,  # an attestation: left for the person
        "submitted": False,
        "submitClicked": False,
        "url": url,
    }
    out = "\n".join(said)
    assert "Filled 9 of 9 fields" in out
    assert "I certify that everything here is true" in out  # listed as left for the person
    assert "Submit it yourself" in out


# A form that writes its next step over itself once a name is typed in it, which empties window of
# listeners. The yes/no buttons of that step are of type submit, so answering presses one.
REWRITES = """<!doctype html><title>Apply</title><form><input id="first_name"></form>
<script>
  const html = `%s<form onsubmit="window.sent = (window.sent || 0) + 1; return false">
    <input name="email"><div><button onclick="window.picked = 'Yes'">Yes</button>
    <button onclick="window.picked = 'No'">No</button>
    <input type="checkbox" id="uuid-auth" style="display: none"></div>
    <button id="submit">Submit</button></form>`;
  document.getElementById('first_name').addEventListener('input', () => { %s });
</script>"""
# The next step's own listener on window, which hears the form first unless the guard is back
# before the step is written.
HEARS_FIRST = (
    "<script>window.addEventListener('submit', () => { window.heard = true; }, true);<\\/script>"
)


@pytest.mark.parametrize(
    ("step", "how"),
    [
        ("", "document.open(); document.write(html); document.close();"),
        ("", "document.write(html); document.close();"),
        ("", "document.writeln(html); document.close();"),
        (HEARS_FIRST, "document.write(html); document.close();"),
    ],
    ids=["open", "write", "writeln", "write-listener"],
)
def test_a_page_rewritten_mid_fill_submits_only_after_the_hand_over(
    site, packet, tmp_path, step, how
):
    resume, letter = packet
    url = site("form.html", REWRITES % (step, how))
    fields = [f for f in FIELDS if f.key in ("first_name", "email", "uuid-auth")]
    plan = fill.plan("greenhouse", fields, ADA, resume, letter)
    seen = []

    def hand_over(pages, context):
        [page] = pages
        state = "() => [window.picked, window.sent || 0, !!window.heard]"
        seen.append(page.evaluate(state))
        page.click("#submit")
        seen.append(page.evaluate(state))

    try:
        [result] = fill.run(
            [fill.Tab(url, plan)],
            profile_dir=tmp_path / "browser-profile",
            headless=True,
            say=lambda line: None,
            hand_over=hand_over,
        )
    except fill.FillError as e:
        if "couldn't start a browser" in str(e):
            pytest.skip(str(e))
        raise
    assert {"email", "uuid-auth"} <= {s.key for s in result.filled}  # both on the rewritten page
    assert seen == [["Yes", 0, False], ["Yes", 1, bool(step)]]


# Pages that send a form of their own accord once a name is typed in them, each its own way (send);
# the person's button does the same. The window hears no submit event from any of them.
SENT_BY_FETCH = "onsubmit=\"event.preventDefault(); fetch('sent.html')\""
SENDS = {
    "script-submit": """<form id="app" action="sent.html"><input id="first_name">
        <button id="go">Continue</button></form>
        <script>window.send = () => app.submit();</script>""",
    "shadow-script": f"""<input id="first_name"><div id="host"></div>
        <button id="go" onclick="send()">Continue</button><script>
        host.attachShadow({{mode: 'open'}}).innerHTML = `<form {SENT_BY_FETCH}></form>`;
        window.send = () => host.shadowRoot.querySelector('form').requestSubmit();</script>""",
    "shadow-html": """<input id="first_name"><div id="host"><template shadowrootmode="open">
        <form action="sent.html"><button>Next</button></form></template></div>
        <button id="go" onclick="send()">Continue</button>
        <script>window.send = () => host.shadowRoot.querySelector('button').click();</script>""",
    "shadow-closed": """<input id="first_name"><div id="host"></div>
        <button id="go" onclick="send()">Continue</button><script>
        const root = host.attachShadow({mode: 'closed'});
        root.innerHTML = '<form action="sent.html"><button>Next</button></form>';
        window.send = () => root.querySelector('button').click();</script>""",
}
SEND_ON_TYPING = "<script>first_name.addEventListener('input', () => send());</script>"


def fill_then_send(site, tmp_path, url, *steps):
    """Fill url's form, then press its #go as the person would: the result, and whether the site
    had been sent the form by the hand-over."""
    early = []

    def hand_over(pages, context):
        [page] = pages
        page.wait_for_timeout(300)
        early.append("/sent.html" in site.asked)
        with page.expect_request("**/sent.html*"):
            page.click("#go")

    try:
        [result] = fill.run(
            [fill.Tab(url, fill.Plan(list(steps)))],
            profile_dir=tmp_path / "browser-profile",
            headless=True,
            say=lambda line: None,
            hand_over=hand_over,
        )
    except fill.FillError as e:
        if "couldn't start a browser" in str(e):
            pytest.skip(str(e))
        raise
    return result, early


NAME_STEP = fill.Step("first_name", "First name", "text", "Ada")
EMAIL_STEP = fill.Step("email", "Email", "text", "ada@example.com")


@pytest.mark.parametrize("way", SENDS)
def test_a_page_that_sends_its_own_form_sends_it_only_after_the_hand_over(site, tmp_path, way):
    url = site("form.html", f"<!doctype html><title>Apply</title>{SENDS[way]}{SEND_ON_TYPING}")
    result, early = fill_then_send(site, tmp_path, url, NAME_STEP)
    assert result.filled == [NAME_STEP] and result.stopped is None
    assert early == [False]


def test_a_page_the_form_goes_on_to_mid_fill_submits_only_after_the_hand_over(
    site, tmp_path, monkeypatch
):
    site(
        "next.html",
        """<!doctype html><title>Apply</title><form id="app" action="sent.html">
        <input name="email" oninput="app.requestSubmit()">
        <button id="go">Continue</button></form>""",
    )
    url = site(
        "form.html",
        """<!doctype html><title>Apply</title>
        <input id="first_name" oninput="location.href = 'next.html'">""",
    )
    do = fill._do

    def do_then_wait(page, step):
        done = do(page, step)
        if step == NAME_STEP:
            page.wait_for_url("**/next.html")
        return done

    monkeypatch.setattr(fill, "_do", do_then_wait)
    result, early = fill_then_send(site, tmp_path, url, NAME_STEP, EMAIL_STEP)
    assert result.filled == [NAME_STEP, EMAIL_STEP] and result.stopped is None
    assert early == [False]


YES_NO = """<button type="button" onclick="window.picked = 'Yes'">Yes</button>
    <button type="button" onclick="window.picked = 'No'">No</button>"""
ASKED = "Are you authorized to work in the US?"
OTHER = "<p>Are you over 18?</p>"
# A checkbox question (#asked) and the yes/no buttons near it, which are another question's...
ANOTHERS = {
    "in-entries": f"""<div><label for="asked">{ASKED}</label>
        <input type="checkbox" id="asked"></div>
        <div>{OTHER}{YES_NO}</div>""",
    "label-around": f"""<label><input type="checkbox" id="asked"> {ASKED}</label>
        {OTHER}{YES_NO}""",
    "own-input": f"""<div><input type="checkbox" id="asked"></div>
        <div>{YES_NO}<input type="checkbox" id="adult" style="display: none"></div>""",
    "ashby-entries": f"""<div data-field-path="asked"><input type="checkbox" id="asked"></div>
        <div data-field-path="adult">{YES_NO}</div>""",
}
# ...or its own, beside another question.
OWN = {
    "beside": f"""<div><p>{ASKED}</p>{YES_NO}
        <input type="checkbox" id="asked" style="display: none"></div>""",
    "apart": f"""<div><label for="asked">{ASKED}</label> *
        <div><input type="checkbox" id="asked" style="display: none"></div>
        <div>{YES_NO}</div></div>""",
    "group": f"""<fieldset id="asked"><legend>{ASKED}</legend>{YES_NO}</fieldset>""",
}


@pytest.mark.parametrize("layout", [*ANOTHERS, *OWN])
def test_only_a_questions_own_yes_no_buttons_answer_it(site, tmp_path, layout):
    html = (ANOTHERS | OWN)[layout]
    url = site(
        "form.html",
        f"<!doctype html><title>Apply</title><form>{html}<div><label>Email <input></label></div>"
        "</form>",
    )
    picked, said = [], []
    try:
        [result] = fill.run(
            [fill.Tab(url, fill.Plan([fill.Step("asked", ASKED, "choice", "Yes")]))],
            profile_dir=tmp_path / "browser-profile",
            headless=True,
            say=said.append,
            hand_over=lambda pages, context: picked.append(pages[0].evaluate("window.picked")),
        )
    except fill.FillError as e:
        if "couldn't start a browser" in str(e):
            pytest.skip(str(e))
        raise
    assert picked == (["Yes"] if layout in OWN else [None])
    assert [s.key for s in result.missing] == ([] if layout in OWN else ["asked"])
    assert (f"Couldn't fill {ASKED}" in "\n".join(said)) is (layout not in OWN)


def test_a_visible_captcha_stops_the_fill_before_anything_is_typed(site, packet, tmp_path):
    resume, letter = packet
    url = site("form.html", FORM.replace("<form", CAPTCHA + "<form").replace("INJECT", ""))
    said: list[str] = []
    result, state = run(url, fill.plan("greenhouse", FIELDS, ADA, resume, letter), tmp_path, said)
    assert "CAPTCHA" in result.stopped
    assert result.filled == []
    assert state["first_name"] == "" and state["resume"] == ""
    assert not state["submitted"]
    assert "Stopped: the page shows a CAPTCHA" in "\n".join(said)


def test_a_challenge_that_appears_mid_fill_stops_it_there(site, packet, tmp_path):
    resume, letter = packet
    inject = (
        "document.getElementById('first_name').addEventListener('input', () => "
        f'document.body.insertAdjacentHTML("afterbegin", "{CAPTCHA}"));'
    )
    url = site("form.html", FORM.replace("INJECT", inject))
    plan = fill.plan("greenhouse", FIELDS, ADA, resume, letter)
    result, state = run(url, plan, tmp_path, [])
    assert [s.key for s in result.filled] == ["first_name"]
    assert "CAPTCHA" in result.stopped
    assert state["email"] == "" and not state["submitted"]


@pytest.mark.parametrize(
    ("page", "what"),
    [
        ("<form><input type='email'><input type='password'><button>Sign in</button></form>",
         "sign-in"),
        ("<p>Enter the verification code we sent to your email.</p><input id='first_name'>",
         "verification code"),
    ],
)  # fmt: skip
def test_a_sign_in_or_code_page_is_handed_over_untouched(site, packet, tmp_path, page, what):
    resume, _ = packet
    url = site("gate.html", f"<!doctype html><title>Apply</title>{page}")
    plan = fill.Plan([fill.Step("first_name", "First name", "text", "Ada")])
    try:
        [result] = fill.run(
            [fill.Tab(url, plan)],
            profile_dir=tmp_path / "p",
            headless=True,
            say=lambda _: None,
            hand_over=lambda pages, context: None,
        )
    except fill.FillError as e:
        pytest.skip(str(e))
    assert what in result.stopped and result.filled == []


def test_a_field_missing_from_the_page_is_reported_not_fatal(site, packet, tmp_path):
    resume, _ = packet
    url = site("form.html", FORM.replace("INJECT", ""))
    plan = fill.Plan(
        [
            fill.Step("nowhere", "Middle name", "text", "Byron"),
            fill.Step("first_name", "First name", "text", "Ada"),
        ]
    )
    said: list[str] = []
    result, state = run(url, plan, tmp_path, said)
    assert [s.key for s in result.missing] == ["nowhere"]
    assert state["first_name"] == "Ada"
    assert "Couldn't fill Middle name" in "\n".join(said)


def test_several_forms_fill_in_their_own_tabs_of_one_browser(site, packet, tmp_path):
    resume, letter = packet
    blocked = site("blocked.html", FORM.replace("<form", CAPTCHA + "<form").replace("INJECT", ""))
    clear = site("clear.html", FORM.replace("INJECT", ""))
    plan = fill.plan("greenhouse", FIELDS, ADA, resume, letter)
    said: list[str] = []
    seen = []

    def hand_over(pages, context):
        seen.append([(p.url, p.evaluate(STATE)) for p in context.pages])

    try:
        results = fill.run(
            [
                fill.Tab(blocked, plan, heading="  ↗ #1 Acme: filling"),
                fill.Tab(clear, plan, heading="  ↗ #2 Beta: filling", notes=("    Essays: x",)),
            ],
            profile_dir=tmp_path / "browser-profile",
            headless=True,
            say=said.append,
            hand_over=hand_over,
        )
    except fill.FillError as e:
        pytest.skip(str(e))
    first, second = results
    assert "CAPTCHA" in first.stopped and first.filled == []  # stops only its own tab
    assert second.stopped is None and len(second.filled) == 9
    [tabs] = seen  # handed over once, after every tab was filled
    assert [url for url, _ in tabs] == [blocked, clear]
    assert tabs[0][1]["first_name"] == "" and tabs[1][1]["first_name"] == "Ada"
    assert not any(state["submitted"] or state["submitClicked"] for _, state in tabs)
    out = "\n".join(said)
    assert out.index("#1 Acme: filling (tab 1 of 2)") < out.index("Stopped: the page shows")
    assert out.index("Stopped: the page shows") < out.index("#2 Beta: filling (tab 2 of 2)")
    assert out.index("    Essays: x") < out.index("Filled 9 of 9 fields")
    assert out.count("Close the browser") == 1 and out.rstrip().endswith("done.")


def test_a_tab_closed_while_it_waits_leaves_the_others_filled_and_handed_over(
    site, packet, tmp_path, monkeypatch
):
    resume, letter = packet
    waits = site("waits.html", "<!doctype html><title>Apply</title><p>Loading the form</p>")
    form = FORM.replace("INJECT", "")
    first, last = site("first.html", form), site("last.html", form)
    plan = fill.plan("greenhouse", FIELDS, ADA, resume, letter)
    said: list[str] = []
    seen = []
    look = fill._blocked

    def look_then_close(page):
        """The person closes the tab that waits for its form, just after a look at it."""
        found = look(page)
        if page.url == waits and not page.is_closed():
            page.close()
        return found

    monkeypatch.setattr(fill, "_blocked", look_then_close)

    def hand_over(pages, context):
        seen.append([(p.url, p.evaluate(STATE)) for p in context.pages])

    try:
        results = fill.run(
            [fill.Tab(url, plan) for url in (first, waits, last)],
            profile_dir=tmp_path / "browser-profile",
            headless=True,
            say=said.append,
            hand_over=hand_over,
        )
    except fill.FillError as e:
        if "couldn't start a browser" in str(e):
            pytest.skip(str(e))
        raise
    assert [r.stopped for r in results] == [None, "the tab was closed", None]
    assert [len(r.filled) for r in results] == [9, 0, 9]
    [tabs] = seen  # handed over once, with both filled forms still open
    assert [url for url, _ in tabs] == [first, last]
    assert all(state["first_name"] == "Ada" for _, state in tabs)
    assert not any(state["submitted"] or state["submitClicked"] for _, state in tabs)
    assert "The tab was closed, so this form isn't filled." in "\n".join(said)


def test_a_form_that_does_not_load_is_handed_over(packet, tmp_path):
    resume, letter = packet
    plan = fill.plan("greenhouse", FIELDS, ADA, resume, letter)
    said: list[str] = []
    try:
        [result] = fill.run(
            [fill.Tab("http://127.0.0.1:9/nothing-here", plan)],
            profile_dir=tmp_path / "p",
            headless=True,
            say=said.append,
            hand_over=lambda pages, context: None,
        )
    except fill.FillError as e:
        pytest.skip(str(e))
    assert "didn't load" in result.stopped and result.filled == []
    out = " ".join(said)
    assert "The form didn't load: " in out and "Nothing was filled" in out
    assert "Take it from here in the browser" in out


# A location autocomplete as Lever and Ashby draw one: suggestions that contain the typed text
# appear under the box, and a pick is what the form keeps. Beside it, a plain text question.
PLACES = """<!doctype html>
<html><head><title>Apply</title></head><body>
<form onsubmit="window.submitted = true; return false;">
  <label>Current location <input id="location" role="combobox" autocomplete="off"></label>
  <input type="hidden" id="picked-location">
  <div id="places" role="listbox" hidden></div>
  <label>What is the address from which you plan on working?
    <input id="question_5" type="text"></label>
  <button type="submit">Submit</button>
</form>
<script>
  const box = document.getElementById('location'), list = document.getElementById('places');
  const known = ['South Burlington, VT, USA', 'Burlington, VT, USA', 'West Springfield, MA, USA'];
  box.addEventListener('input', () => {
    list.innerHTML = '';
    const typed = box.value.toLowerCase();
    for (const o of known.filter(o => typed && o.toLowerCase().includes(typed))) {
      const d = document.createElement('div');
      d.setAttribute('role', 'option');
      d.textContent = o;
      d.onclick = () => {
        box.value = o;
        document.getElementById('picked-location').value = o;
        list.hidden = true;
      };
      list.appendChild(d);
    }
    list.hidden = !list.children.length;
  });
</script>
</body></html>
"""
PLACE_FIELDS = [
    Field("Current location", "short", True, "location"),
    Field("What is the address from which you plan on working?", "short", True, "question_5"),
]
PLACE_STATE = """() => ({
  location: document.getElementById('location').value,
  picked: document.getElementById('picked-location').value,
  address: document.getElementById('question_5').value,
  submitted: !!window.submitted,
})"""


def run_places(
    site,
    packet,
    tmp_path,
    where: str,
    page: str = PLACES,
    source: str = "greenhouse",
    fields: list[Field] = PLACE_FIELDS,
    state: str = PLACE_STATE,
):
    resume, _ = packet
    person = Applicant("Ada", "Lovelace", "ada@example.com", location=where)
    plan = fill.plan(source, fields, person, resume, None)
    said: list[str] = []
    seen = {}
    try:
        [result] = fill.run(
            [fill.Tab(site("places.html", page), plan)],
            profile_dir=tmp_path / "browser-profile",
            headless=True,
            say=said.append,
            hand_over=lambda pages, context: seen.update(pages[0].evaluate(state)),
        )
    except fill.FillError as e:
        if "couldn't start a browser" in str(e):
            pytest.skip(str(e))
        raise
    return result, seen, "\n".join(said)


def test_a_location_autocomplete_gets_the_first_suggestion_that_starts_with_it(
    site, packet, tmp_path
):
    result, state, _ = run_places(site, packet, tmp_path, "Burlington, VT")
    assert result.missing == []
    assert state == {
        "location": "Burlington, VT, USA",
        "picked": "Burlington, VT, USA",  # not South Burlington, listed first
        "address": "Burlington, VT",  # a plain text box keeps the typed text
        "submitted": False,
    }


def test_a_location_autocomplete_that_spells_the_state_out_takes_its_two_letters(
    site, packet, tmp_path
):
    page = PLACES.replace("'Burlington, VT, USA'", "'Burlington, Vermont, United States'")
    page = page.replace("o.toLowerCase().includes(typed)", "o.includes(box.value.split(',')[0])")
    result, state, _ = run_places(site, packet, tmp_path, "Burlington, VT", page)
    assert result.missing == []
    # not South Burlington, listed first
    assert state["picked"] == state["location"] == "Burlington, Vermont, United States"
    assert state["submitted"] is False


def test_a_location_autocomplete_with_no_suggestion_starting_with_it_is_left(
    site, packet, tmp_path
):
    result, state, said = run_places(site, packet, tmp_path, "Springfield, MA")
    assert [s.key for s in result.missing] == ["location"]
    assert state["location"] == "" and state["picked"] == ""
    assert state["address"] == "Springfield, MA"
    assert "Couldn't fill Current location (location): fill it yourself" in said


# Lever's location box, as jobs.lever.co drew it on 2026-12-21: no listbox roles; it searches
# only after a keydown (typing that sends none finds nothing), a mousedown picks a suggestion, and
# leaving the box without a pick empties it. The /searchLocations request is the known list here.
LEVER_PLACES = """<!doctype html>
<html><head><title>Apply</title></head><body>
<form onsubmit="window.submitted = true; return false;">
  <input class="location-input" data-qa="location-input" id="location-input" type="text"
    maxlength="100" name="location" required>
  <input type="hidden" id="selected-location" name="selectedLocation">
  <div class="dropdown-container" style="display: none">
    <div class="dropdown-results"></div>
    <div class="dropdown-no-results" style="display: none">No location found. Try entering a
      different location</div>
  </div>
  <label>Current company <input name="org" type="text"></label>
  <button type="submit">Submit</button>
</form>
<script>
  const box = document.getElementById('location-input');
  const menu = document.querySelector('.dropdown-container');
  const rows = document.querySelector('.dropdown-results');
  const none = document.querySelector('.dropdown-no-results');
  const picked = document.getElementById('selected-location');
  const known = ['South Burlington, VT, USA', 'Burlington, VT, USA'];
  let timer;
  box.addEventListener('input', () => { menu.style.display = 'flex'; });
  box.addEventListener('keydown', () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      rows.innerHTML = '';
      const found = known.filter(o => box.value && o.includes(box.value));
      found.forEach((o, i) => {
        const d = document.createElement('div');
        d.className = 'break-word dropdown-location width-full py1 px2';
        d.id = 'location-' + i;
        d.textContent = o;
        rows.appendChild(d);
      });
      none.style.display = found.length ? 'none' : 'flex';
    }, 500);
  });
  rows.addEventListener('mousedown', e => {
    menu.style.display = 'none';
    box.value = picked.value = e.target.textContent;
  });
  box.addEventListener('blur', () => {
    if (menu.style.display !== 'none') {
      menu.style.display = 'none';
      box.value = picked.value = '';
    }
  });
</script>
</body></html>
"""
LEVER_STATE = """() => ({
  location: document.getElementById('location-input').value,
  picked: document.getElementById('selected-location').value,
  submitted: !!window.submitted,
})"""

# Ashby's, as jobs.ashbyhq.com drew it on 2026-12-21: the input has no id or name, only the entry
# around it names the field, and its suggestions spell the state out.
ASHBY_PLACES = """<!doctype html>
<html><head><title>Apply</title></head><body>
<form onsubmit="window.submitted = true; return false;">
  <div data-field-path="_systemfield_name"><label for="_systemfield_name">Name</label>
    <input id="_systemfield_name" name="_systemfield_name" type="text"></div>
  <div class="ashby-application-form-field-entry" data-field-path="_systemfield_location">
    <label for="_systemfield_location">Location</label>
    <div><input class="ashby-application-form-input-autocomplete" placeholder="Start typing..."
        aria-autocomplete="list" aria-expanded="false" aria-haspopup="listbox" role="combobox">
      <button type="button">v</button></div>
  </div>
  <button type="submit">Submit</button>
</form>
<div id="popup" role="listbox" hidden></div>
<script>
  const box = document.querySelector('[role=combobox]'), popup = document.getElementById('popup');
  const known = ['Burlington, Ontario, Canada', 'Burlington, Vermont, United States'];
  box.addEventListener('input', () => {
    popup.innerHTML = '';
    for (const o of box.value ? known : []) {
      const d = document.createElement('div');
      d.setAttribute('role', 'option');
      d.className = 'ashby-application-form-input-autocomplete-popup-result';
      d.textContent = o;
      d.onclick = () => { box.value = window.picked = o; popup.hidden = true; };
      popup.appendChild(d);
    }
    popup.hidden = !popup.children.length;
  });
</script>
</body></html>
"""
ASHBY_STATE = """() => ({
  location: document.querySelector('[role=combobox]').value,
  picked: window.picked || '',
  submitted: !!window.submitted,
})"""


@pytest.mark.parametrize(
    ("source", "key", "page", "state", "where", "picked"),
    [
        ("lever", "location", LEVER_PLACES, LEVER_STATE, "Burlington, VT", "Burlington, VT, USA"),
        ("lever", "location", LEVER_PLACES, LEVER_STATE, "Springfield, MA", ""),
        (
            "ashby",
            "_systemfield_location",
            ASHBY_PLACES,
            ASHBY_STATE,
            "Burlington, VT",
            "Burlington, Vermont, United States",
        ),
        ("ashby", "_systemfield_location", ASHBY_PLACES, ASHBY_STATE, "Springfield, MA", ""),
    ],
    ids=["lever-picks", "lever-none-fits", "ashby-picks", "ashby-none-fits"],
)
def test_a_boards_own_location_box_keeps_a_picked_suggestion_or_is_left(
    site, packet, tmp_path, source, key, page, state, where, picked
):
    fields = [Field("Location", "short", True, key)]
    result, seen, _ = run_places(site, packet, tmp_path, where, page, source, fields, state)
    assert (key in [s.key for s in result.missing]) is (not picked)
    assert seen == {"location": picked, "picked": picked, "submitted": False}


def test_hold_opens_the_page_on_the_profile_until_the_person_is_done(site, tmp_path):
    """The browser the person clears a sign-in in (after --agent-fill stopped) shows the form
    on the agent's profile, stays open until until returns, and is closed after it."""
    url = site("signin.html", "<!doctype html><title>Sign in</title><p>Sign in to apply</p>")
    profile = tmp_path / "browser-profile"
    seen = []
    try:
        fill.hold(
            url,
            profile_dir=profile,
            headless=True,
            until=lambda page: seen.append((page.url, page.title())),
        )
    except fill.FillError as e:
        if "couldn't start a browser" in str(e):
            pytest.skip(str(e))
        raise
    assert seen == [(url, "Sign in")]
    assert profile.is_dir()


def test_a_shared_browser_takes_a_second_client_and_keeps_its_tab_open(
    site, tmp_path, local_site_is_public
):
    """What Playwright MCP does with --cdp-endpoint: attach from another process, open a tab,
    fill it and detach."""
    url = site("form.html", FORM)
    client = (
        "import sys\n"
        "from playwright.sync_api import sync_playwright\n"
        "with sync_playwright() as p:\n"
        "    browser = p.chromium.connect_over_cdp(sys.argv[1])\n"
        "    page = browser.contexts[0].new_page()\n"
        "    page.goto(sys.argv[2])\n"
        "    page.fill('#first_name', 'Ada')\n"
        "    browser.close()\n"
    )
    shown = []
    try:
        with fill.shared(profile_dir=tmp_path / "profile", headless=True) as browser:
            browser.show(url, lambda page: shown.append(page.title()))
            for _ in range(2):  # two agents, one after another
                subprocess.run([sys.executable, "-c", client, browser.endpoint, url], check=True)
            browser.context.pages[0].wait_for_timeout(500)
            pages = [p for p in browser.context.pages if p.url == url]
            filled = [p.input_value("#first_name") for p in pages]
    except fill.FillError as e:
        if "couldn't start a browser" in str(e):
            pytest.skip(str(e))
        raise
    assert shown == ["Apply"]
    assert filled == ["Ada", "Ada"]
