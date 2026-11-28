"""The page's own sign-in in a real browser, against the real server: the sign-in page is the
first thing a visitor sees, the owner makes their account and lands in the app, signs out and
back in, and invites someone who makes an account from the link. Skipped when Playwright or a
browser it can start isn't installed."""

import re
import threading

import pytest
from test_ui_sign_in import OWNER, PASSWORD, workspace

from job_pipeline import ui
from job_pipeline.auth.users import UserStore

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Error, expect, sync_playwright  # noqa: E402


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
        try:
            b = p.chromium.launch()
        except Error as e:
            pytest.skip(f"no browser Playwright can start: {e}")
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
