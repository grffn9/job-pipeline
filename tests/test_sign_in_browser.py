"""The page's own sign-in in a real browser, against the real server: the sign-in page is the
first thing a visitor sees, the owner makes their account and lands in the app, signs out and
back in, and invites someone who makes an account from the link. Skipped when Playwright or a
browser it can start isn't installed."""

import re
import threading

import browsers
import pytest
from test_ui_sign_in import OWNER, PASSWORD, wait_for, workspace

from job_pipeline import ui
from job_pipeline.auth.users import UserStore

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect, sync_playwright  # noqa: E402


@pytest.fixture
def server(tmp_path):
    spaces = {}

    def workspace_for(user):
        email = user["email"]
        if email not in spaces:
            spaces[email] = workspace(tmp_path / email)
        return spaces[email]

    app = ui.App(
        workspace_for=workspace_for,
        suggest=lambda *a: [],
        users=UserStore(tmp_path / "users.db", owner=OWNER),
        local_owner=True,
    )
    srv = ui.serve(app, port=0)
    threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def browser():
    with sync_playwright() as p:
        b = browsers.launch(p)
        yield b
        b.close()


def sign_up(page, name, email, code=None):
    form = page.locator("#form-signup")
    form.get_by_label("Your name").fill(name)
    form.get_by_label("Email").fill(email)
    form.get_by_label("Password", exact=True).fill(PASSWORD)
    form.get_by_label("Confirm password").fill(PASSWORD)
    if code is not None:
        expect(form.get_by_label("Invite code")).to_have_value(code)
    form.get_by_role("button", name="Create account").click()


def test_sign_up_sign_out_sign_in_and_invite_in_a_browser(server, browser):
    page = browser.new_page()
    page.goto(server + "/")
    expect(page).to_have_url(server + "/signin")  # the first thing a visitor sees
    expect(page.get_by_role("heading", name="Sign in")).to_be_visible()

    page.get_by_role("link", name="Create an account").click()
    expect(page.get_by_role("heading", name="Create your account")).to_be_visible()
    form = page.locator("#form-signup")
    form.get_by_label("Password", exact=True).fill(PASSWORD)
    form.get_by_label("Confirm password").fill("something else")
    form.get_by_role("button", name="Create account").click()
    expect(page.locator("#auth-error")).to_have_text("The two passwords don't match.")

    sign_up(page, "Owner", OWNER)
    expect(page).to_have_url(server + "/")
    expect(page.locator("#signed-in-email")).to_have_text(OWNER, use_inner_text=False)

    page.locator("#account-button").click()
    expect(page.get_by_role("menuitem", name="Account")).to_be_visible()
    page.get_by_role("menuitem", name="Sign out").click()
    expect(page).to_have_url(server + "/signin")
    page.goto(server + "/")
    expect(page).to_have_url(server + "/signin")  # signed out for real

    signin = page.locator("#form-signin")
    signin.get_by_label("Email").fill(OWNER)
    signin.get_by_label("Password").fill("wrong password!")
    signin.get_by_role("button", name="Sign in").click()
    expect(page.locator("#auth-error")).to_contain_text("don't match")
    signin.get_by_label("Password").fill(PASSWORD)
    signin.get_by_role("button", name="Sign in").click()
    expect(page).to_have_url(server + "/")

    page.goto(server + "/account")
    expect(page.get_by_role("heading", name="People")).to_be_visible()
    page.get_by_label("Invite someone by email").fill("pat@example.com")
    page.get_by_role("button", name="Make an invite code").click()
    link = page.locator("#code-link")
    expect(link).to_contain_text("/signin#invite=")
    code = page.locator("#code-value").inner_text()
    expect(page.locator("#invites")).to_contain_text("pat@example.com")

    other = browser.new_page()  # Pat's own browser
    other.goto(link.inner_text())
    expect(other.get_by_role("heading", name="Create your account")).to_be_visible()
    sign_up(other, "Pat", "pat@example.com", code=code)
    expect(other).to_have_url(server + "/")
    expect(other.locator("#signed-in-email")).to_have_text("pat@example.com", use_inner_text=False)
    other.goto(server + "/account")
    expect(other.locator("#me-email")).to_have_text("pat@example.com")
    expect(other.locator("#people")).to_be_hidden()  # only the owner manages people

    page.reload()
    row = page.locator("#people-rows tr", has_text="pat@example.com")
    page.once("dialog", lambda d: d.accept())
    row.get_by_role("button", name="Turn sign-in off").click()
    expect(row).to_contain_text("Turned off")
    other.goto(server + "/")
    expect(other).to_have_url(re.compile(r"/signin$"))  # Pat is signed out at once


FINISH = "/api/ai-key/oauth/finish"


def test_an_ai_sign_in_that_lands_on_the_sign_in_page_carries_on_to_the_app(server, browser):
    page = browser.new_page()
    page.goto(server + "/signin#signup")
    sign_up(page, "Owner", OWNER)
    expect(page).to_have_url(server + "/")
    # as the browser lands when the provider's redirect came without the Strict cookie
    with page.expect_request(lambda r: r.url.endswith(FINISH)) as finish:
        page.goto(server + "/signin?ai_connect=openrouter&code=c1&state=s1")
    expect(page).to_have_url(server + "/")  # signed in: on to the app, which finishes it
    assert finish.value.post_data_json == {"code": "c1", "state": "s1"}


def test_signing_in_after_an_ai_sign_in_carries_on_to_finish_it(server, browser):
    page = browser.new_page()
    page.goto(server + "/signin#signup")
    sign_up(page, "Owner", OWNER)
    expect(page).to_have_url(server + "/")
    # Leave the app first: still loading, it would meet a 401 once the cookie is gone and go to
    # /signin itself, cutting off the navigation below.
    page.goto("about:blank")
    page.context.clear_cookies()  # signed out meanwhile
    page.goto(server + "/?ai_connect=openrouter&code=c1&state=s1")
    expect(page).to_have_url(server + "/signin?ai_connect=openrouter&code=c1&state=s1")
    form = page.locator("#form-signin")
    form.get_by_label("Email").fill(OWNER)
    form.get_by_label("Password").fill(PASSWORD)
    with page.expect_request(lambda r: r.url.endswith(FINISH)) as finish:
        form.get_by_role("button", name="Sign in").click()
    expect(page).to_have_url(server + "/")
    assert finish.value.post_data_json == {"code": "c1", "state": "s1"}


def test_the_sign_in_form_works_before_the_page_knows_who_is_signed_in(server, browser):
    page = browser.new_page()
    held = []  # the page's "still signed in?" check, never answered
    page.route("**/api/auth/me", lambda route: held.append(route), times=1)
    page.goto(server + "/signin?ai_connect=openrouter&code=c1&state=s1")
    form = page.locator("#form-signin")
    form.get_by_label("Email").fill(OWNER)
    form.get_by_label("Password").fill("wrong password!")
    form.get_by_role("button", name="Sign in").click()
    expect(page.locator("#auth-error")).to_contain_text("don't match")
    assert held
    assert "password" not in page.url  # the browser's own submit would put it there


def test_a_link_pasted_into_a_tab_already_on_the_page_opens_its_form(server, browser):
    page = browser.new_page()
    page.goto(server + "/signin")
    page.locator("#form-signin").get_by_label("Email").fill("pat@example.com")
    page.evaluate("window.samePage = true")
    page.goto(server + "/signin#invite=code-1")  # only the fragment differs: nothing is loaded
    expect(page.get_by_role("heading", name="Create your account")).to_be_visible()
    expect(page.locator("#form-signup").get_by_label("Invite code")).to_have_value("code-1")
    page.goto(server + "/signin#reset=code-2")
    expect(page.get_by_role("heading", name="Set a new password")).to_be_visible()
    expect(page.locator("#form-reset").get_by_label("Reset code")).to_have_value("code-2")
    assert page.evaluate("window.samePage") is True
    expect(page.locator("#form-signin [name=email]")).to_have_value("pat@example.com")


def test_a_field_a_redraw_puts_back_keeps_its_text_focus_and_caret(server, browser):
    page = browser.new_page()
    page.goto(server + "/signin#signup")
    sign_up(page, "Owner", OWNER)
    expect(page).to_have_url(server + "/")
    kept = page.evaluate("""() => {
        const box = document.createElement("div");
        const field = document.createElement("input");
        field.type = "password";
        box.append(field);
        document.body.append(box);
        field.value = "half-typed";
        field.focus();
        field.setSelectionRange(2, 4);
        keepTyping(box, () => {
            const card = document.createElement("p");
            card.append(field);
            box.replaceChildren(card);
        });
        const focused = document.activeElement === field;
        return [field.value, focused, field.selectionStart, field.selectionEnd];
    }""")
    assert kept == ["half-typed", True, 2, 4]


def submit_without_the_script(page, form_id):
    """Fill in every field of a form whose script never loaded and submit it both ways a person
    can, by its button and by Enter; what the browser asked the server for because of it."""
    form = page.locator(f"#{form_id}")
    # only the script shows the page's other forms: show this one as if it had
    form.evaluate("""form => {
        for (let el = form; el; el = el.parentElement) el.hidden = false;
    }""")
    inputs = form.locator("input")
    for i in range(inputs.count()):
        inputs.nth(i).fill(f"secret{i}@example.com")
    asked = []
    page.on("request", lambda r: asked.append(f"{r.method} {r.url} {r.post_data}"))
    form.locator("button[type=submit]").click()
    page.wait_for_timeout(300)  # a submit's navigation would have started by now
    if form.count():
        inputs.last.press("Enter")
        page.wait_for_timeout(300)
    return asked


@pytest.mark.parametrize("form_id", ["form-signin", "form-signup", "form-reset", "form-forgot"])
def test_sign_in_fields_stay_put_when_the_script_does_not_load(server, browser, form_id):
    page = browser.new_page()
    page.route("**/signin.js", lambda route: route.abort())
    page.goto(server + "/signin")
    assert submit_without_the_script(page, form_id) == []
    assert page.url == server + "/signin"
    expect(page.locator("#script-note")).to_be_visible()
    expect(page.locator("#script-note")).to_contain_text("Reload the page")


def test_account_fields_stay_put_when_the_script_does_not_load(server, browser):
    page = browser.new_page()
    page.goto(server + "/signin#signup")
    expect(page.locator("#script-note")).to_have_attribute(
        "hidden", ""
    )  # the script loaded: nothing to say
    sign_up(page, "Owner", OWNER)
    expect(page).to_have_url(server + "/")
    page.goto(server + "/account")
    expect(page.locator("#me-email")).to_have_text(OWNER)
    expect(page.locator("#script-note")).to_have_attribute("hidden", "")
    page.route("**/account.js", lambda route: route.abort())
    for form_id in ("password-form", "invite-form"):
        page.goto("about:blank")
        page.goto(server + "/account")
        assert submit_without_the_script(page, form_id) == []
        assert page.url == server + "/account"
        expect(page.locator("#script-note")).to_be_visible()
        expect(page.locator("#script-note")).to_contain_text("Reload the page")


def test_emailed_links_in_a_browser(tmp_path, browser):
    """Invite, verify and forgotten-password links as they are mailed, opened from another site."""
    sent = []

    class Mailer:
        def __getattr__(self, kind):
            return lambda email, code: sent.append((kind, email, code))

    spaces = {}
    app = ui.App(
        workspace_for=lambda user: spaces.setdefault(
            user["email"], workspace(tmp_path / user["email"])
        ),
        suggest=lambda *a: [],
        users=UserStore(tmp_path / "users.db", owner=OWNER),
        local_owner=True,
        mailer=Mailer(),
        background=lambda work: work(),
    )
    srv = ui.serve(app, port=0)
    threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        page = browser.new_page()
        page.goto(url + "/signin#signup")
        sign_up(page, "Owner", OWNER)
        expect(page).to_have_url(url + "/")

        page.goto(url + "/account")
        page.get_by_role("button", name="Email me a verification link").click()
        expect(page.locator("#verify-status")).to_contain_text("on its way")
        # A click in webmail: the session cookie is SameSite=Strict, so it isn't sent
        page.route("https://mail.example/", lambda r: r.fulfill(
            body=f'<a href="{url}/account#verify={sent[-1][2]}">Verify</a>',
            content_type="text/html",
        ))  # fmt: skip
        page.goto("https://mail.example/")
        page.get_by_role("link", name="Verify").click()
        expect(page.locator("#verify-status")).to_have_text("Your email is verified.")
        assert app.users.verified(OWNER)

        page.get_by_label("Invite someone by email").fill("pat@example.com")
        page.get_by_role("button", name="Email an invite").click()
        expect(page.locator("#mail-done")).to_have_text("Emailed an invite to pat@example.com.")
        expect(page.locator("#code-box")).to_be_hidden()
        assert sent[-1][:2] == ("invite", "pat@example.com")

        page.get_by_role("button", name="Sign out").click()
        page.get_by_role("link", name="Email me a reset link").click()
        page.locator("#form-forgot").get_by_label("Email").fill(OWNER)
        page.get_by_role("button", name="Email me a reset link").click()
        expect(page.locator("#forgot-done")).to_be_visible()
        wait_for(lambda: sent[-1][:2] == ("forgotten", OWNER))

        other = browser.new_page()
        other.goto(f"{url}/signin#reset={sent[-1][2]}")
        form = other.locator("#form-reset")
        expect(form.get_by_label("Reset code")).to_have_value(sent[-1][2])
        form.get_by_label("Email").fill(OWNER)
        form.get_by_label("New password", exact=True).fill("a new long password")
        form.get_by_label("Confirm new password").fill("a new long password")
        form.get_by_role("button", name="Set password and sign in").click()
        expect(other).to_have_url(url + "/")

        # signed out, a verification link signs in first and then finishes
        fresh = browser.new_context().new_page()
        fresh.goto(f"{url}/account#verify={app.users.verification_code(OWNER)}")
        expect(fresh.locator("#auth-lead")).to_have_text("Sign in to verify your email.")
        signin = fresh.locator("#form-signin")
        signin.get_by_label("Email").fill(OWNER)
        signin.get_by_label("Password").fill("a new long password")
        signin.get_by_role("button", name="Sign in").click()
        expect(fresh.locator("#verify-status")).to_have_text("Your email is verified.")
        expect(fresh).to_have_url(url + "/account")
    finally:
        srv.shutdown()
        srv.server_close()


def test_without_email_the_pages_offer_none(server, browser):
    page = browser.new_page()
    page.goto(server + "/signin#forgot")
    expect(page.get_by_role("heading", name="Sign in")).to_be_visible()
    expect(page.get_by_role("link", name="Email me a reset link")).to_be_hidden()
    expect(page.get_by_role("link", name="Use a reset code")).to_be_visible()
    page.goto(server + "/signin")
    page.get_by_role("link", name="Create an account").click()
    sign_up(page, "Owner", OWNER)
    expect(page).to_have_url(server + "/")
    page.goto(server + "/account")
    expect(page.get_by_role("button", name="Make an invite code")).to_be_visible()
    expect(page.get_by_role("button", name="Email an invite")).to_be_hidden()
    expect(page.locator("#verify")).to_be_hidden()
