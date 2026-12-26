"""The page's own sign-in on the ui server (App.users, AUTH_PROVIDER=app): the sign-in page is
the first thing a visitor sees, accounts are made and signed in to there, and the owner
manages everyone else's from the Account page."""

import http.client
import io
import json
import re
import threading
import time
import zipfile
from http.cookies import SimpleCookie
from types import SimpleNamespace

import pytest
from test_ui import FakeFetch, FakeLaunch, FakeServer, set_up_profile

from job_pipeline import accounts, cli, link_check, onboarding, ui
from job_pipeline.auth import users
from job_pipeline.auth.mailer import NOT_SENT, MailError
from job_pipeline.auth.users import UserStore
from job_pipeline.db import JobDB
from job_pipeline.prefs import Prefs

OWNER = "owner@example.com"
PASSWORD = "correct horse battery"


def workspace(tmp_path) -> ui.Workspace:
    launch = FakeLaunch()
    db = tmp_path / "jobs.db"
    return ui.Workspace(
        open_db=lambda create=False: JobDB(db, create=create),
        prefs=Prefs,
        applications=tmp_path / "applications",
        apply_args=["--db", str(db)],
        runs=ui.Runs(launch, tmp_path / "logs"),
        onboarding=onboarding.Onboarding(tmp_path / "onboarding"),
        pull=onboarding.Pull(FakeFetch()),
        database=str(db),
    )


def start(app: ui.App) -> tuple[ui.UIServer, int]:
    server = ui.serve(app, port=0)
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    return server, server.server_address[1]


@pytest.fixture
def site(tmp_path):
    """The server with its own sign-in: the owner may make their account without a code."""
    store = UserStore(tmp_path / "users.db", owner=OWNER)
    seen = []
    spaces = {}

    def workspace_for(user):
        seen.append(user)
        email = user["email"]
        if email not in spaces:
            spaces[email] = workspace(tmp_path / email)
        return spaces[email]

    app = ui.App(workspace_for=workspace_for, suggest=lambda *a: [], users=store, local_owner=True)
    server, port = start(app)
    yield SimpleNamespace(app=app, port=port, store=store, seen=seen, host=f"127.0.0.1:{port}")
    server.shutdown()
    server.server_close()


def call(site, method, path, body=None, cookie=None, token=True, host=None, headers=None):
    """(status, headers, body as JSON when it is JSON, else text)."""
    conn = http.client.HTTPConnection("127.0.0.1", site.port, timeout=20)
    sent = {"Host": host or site.host}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        sent["Content-Type"] = "application/json"
    if method == "POST" and token:
        sent["X-Job-Pipeline-Token"] = site.app.token
    if cookie:
        sent["Cookie"] = f"{users.COOKIE}={cookie}"
    sent.update(headers or {})
    conn.request(method, path, body=data, headers=sent)
    resp = conn.getresponse()
    text = resp.read().decode("utf-8")
    conn.close()
    got = {k.lower(): v for k, v in resp.getheaders()}
    is_json = got.get("content-type", "").startswith("application/json")
    return resp.status, got, json.loads(text) if is_json and text else text


def session_of(headers) -> str:
    """The session token a Set-Cookie answer gives the browser ("" when it clears it)."""
    jar = SimpleCookie()
    jar.load(headers["set-cookie"])
    return jar[users.COOKIE].value


def sign_up_owner(site) -> str:
    status, headers, data = call(
        site, "POST", "/api/auth/signup", {"email": OWNER, "name": "Owner", "password": PASSWORD}
    )
    assert status == 201, data
    return session_of(headers)


def invited(site, owner: str, email: str) -> str:
    """Invite email as the owner and make its account with the code; its session token."""
    status, _, data = call(site, "POST", "/api/users/invite", {"email": email}, cookie=owner)
    assert status == 200, data
    status, headers, data = call(
        site,
        "POST",
        "/api/auth/signup",
        {"email": email, "name": "Pat", "password": PASSWORD, "code": data["code"]},
    )
    assert status == 201, data
    return session_of(headers)


# --- the first thing a visitor sees ---


def test_a_signed_out_visitor_is_sent_to_the_sign_in_page(site):
    status, headers, _ = call(site, "GET", "/")
    assert status == 303 and headers["location"] == "/signin"
    status, headers, _ = call(site, "GET", "/account")
    assert status == 303 and headers["location"] == "/signin"
    status, _, data = call(site, "GET", "/api/jobs")
    assert status == 401 and data["error"]
    assert call(site, "GET", "/api/auth/me")[0] == 401
    assert call(site, "GET", "/api/review/1/image/resume/image1.png")[0] == 401
    assert site.seen == []  # no account's files were touched


def test_an_ai_sign_in_coming_back_signed_out_keeps_its_link_through_the_sign_in_page(site):
    # The session cookie is SameSite=Strict, so the provider's redirect back arrives without it:
    # the sign-in page gets the link's code and state to carry on to the app with.
    back = "/?ai_connect=openrouter&code=c1&state=s1"
    status, headers, _ = call(site, "GET", back)
    assert status == 303 and headers["location"] == "/signin" + back[1:]


def test_the_sign_in_page_is_served_with_its_token_and_locked_down(site):
    status, headers, page = call(site, "GET", "/signin")
    assert status == 200 and headers["content-type"].startswith("text/html")
    assert site.app.token in page and 'src="/signin.js"' in page
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert call(site, "GET", "/signin.js")[0] == 200
    assert call(site, "GET", "/app.css")[0] == 200
    status, _, data = call(site, "GET", "/api/auth/options")
    assert status == 200 and data == {"provider": "app", "sign_up": "invite"}


def test_another_host_is_refused_before_signing_in(site):
    assert call(site, "GET", "/signin", host=f"evil.example:{site.port}")[0] == 403
    body = {"email": OWNER, "password": PASSWORD}
    assert call(site, "POST", "/api/auth/signin", body, host=f"evil.example:{site.port}")[0] == 403


def test_signing_in_and_up_still_needs_the_pages_token(site):
    body = {"email": OWNER, "name": "Owner", "password": PASSWORD}
    assert call(site, "POST", "/api/auth/signup", body, token=False)[0] == 403
    assert call(site, "POST", "/api/auth/signin", body, token=False)[0] == 403


# --- making an account, signing out and back in ---


def test_the_owner_makes_their_account_and_lands_in_it(site):
    status, headers, data = call(
        site, "POST", "/api/auth/signup", {"email": OWNER, "name": "Owner", "password": PASSWORD}
    )
    assert status == 201 and data["user"] == {"email": OWNER, "name": "Owner", "owner": True}
    cookie = headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Path=/" in cookie
    assert "Secure" not in cookie  # plain http on this computer
    token = session_of(headers)

    status, _, me = call(site, "GET", "/api/auth/me", cookie=token)
    assert status == 200
    assert me["user"]["email"] == OWNER and me["provider"] == "app" and me["owner"] is True
    assert site.seen[-1]["email"] == OWNER  # the account's own files
    assert call(site, "GET", "/", cookie=token)[0] == 200
    status, headers, _ = call(site, "GET", "/signin", cookie=token)
    assert status == 303 and headers["location"] == "/"
    assert call(site, "GET", "/account", cookie=token)[0] == 200


def test_signing_out_ends_the_session_and_signing_in_again_starts_one(site):
    token = sign_up_owner(site)
    status, headers, _ = call(site, "POST", "/api/auth/signout", {}, cookie=token)
    assert status == 200 and session_of(headers) == "" and "Max-Age=0" in headers["set-cookie"]
    assert call(site, "GET", "/api/jobs", cookie=token)[0] == 401

    status, headers, data = call(
        site, "POST", "/api/auth/signin", {"email": "Owner@Example.com", "password": PASSWORD}
    )
    assert status == 200 and data["user"]["email"] == OWNER
    again = session_of(headers)
    assert again != token
    assert call(site, "GET", "/api/auth/me", cookie=again)[0] == 200


def test_a_wrong_password_gets_no_session(site):
    sign_up_owner(site)
    status, headers, data = call(
        site, "POST", "/api/auth/signin", {"email": OWNER, "password": "wrong password!"}
    )
    assert status == 400 and data["error"] == users.BAD_SIGN_IN
    assert "set-cookie" not in headers


def test_a_made_up_cookie_is_signed_out(site):
    sign_up_owner(site)
    assert call(site, "GET", "/api/jobs", cookie="made-up")[0] == 401


def test_sign_up_without_an_invite_is_refused(site):
    body = {"email": "pat@example.com", "name": "Pat", "password": PASSWORD}
    status, headers, data = call(site, "POST", "/api/auth/signup", body)
    assert status == 400 and "invite code" in data["error"] and "set-cookie" not in headers


def test_changing_the_password_keeps_this_browser_signed_in(site):
    token = sign_up_owner(site)
    other = session_of(
        call(site, "POST", "/api/auth/signin", {"email": OWNER, "password": PASSWORD})[1]
    )
    body = {"current": "wrong password!", "password": "a new long password"}
    status, _, data = call(site, "POST", "/api/auth/password", body, cookie=token)
    assert status == 400 and "current password" in data["error"]
    body["current"] = PASSWORD
    assert call(site, "POST", "/api/auth/password", body, cookie=token)[0] == 200
    assert call(site, "GET", "/api/auth/me", cookie=token)[0] == 200
    assert call(site, "GET", "/api/auth/me", cookie=other)[0] == 401


def test_the_cookie_is_secure_on_the_public_hostname(tmp_path):
    store = UserStore(tmp_path / "users.db", owner=OWNER)
    app = ui.App(
        workspace_for=lambda user: workspace(tmp_path),
        suggest=lambda *a: [],
        users=store,
        local_owner=True,
        hostname="jobs.example.com",
    )
    server, port = start(app)
    try:
        site = SimpleNamespace(app=app, port=port, host="jobs.example.com")
        body = {"email": OWNER, "name": "Owner", "password": PASSWORD}
        status, headers, _ = call(site, "POST", "/api/auth/signup", body)
        assert status == 201 and "Secure" in headers["set-cookie"]
    finally:
        server.shutdown()
        server.server_close()


class Clock:
    def __init__(self, now: float = 1_800_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def guess(site, n: int, address: str | None = None):
    """A sign-in try for made-up email n, from address (sent as CF-Connecting-IP)."""
    body = {"email": f"guess{n}@example.com", "password": "wrong password!"}
    sent = {ui.CLIENT_IP_HEADER: address} if address else None
    return call(site, "POST", "/api/auth/signin", body, headers=sent)


def test_one_client_gets_a_few_tries_across_emails_and_actions_then_waits(site):
    clock = Clock()
    site.store.addresses = users.AddressLimit(tries=3, window=600, now=clock)
    assert guess(site, 1)[0] == 400
    body = {"email": "pat@example.com", "name": "Pat", "password": PASSWORD, "code": "made-up"}
    assert call(site, "POST", "/api/auth/signup", body)[0] == 400
    body = {"email": "pat@example.com", "password": PASSWORD, "code": "made-up"}
    assert call(site, "POST", "/api/auth/reset", body)[0] == 400
    status, headers, data = guess(site, 2)
    assert status == 429 and headers["retry-after"] == "600"
    assert data["error"] == (
        "Too many sign-in tries from your network: wait 10 minutes and try again."
    )
    assert "set-cookie" not in headers
    # a made-up CF-Connecting-IP doesn't make a direct client someone else
    assert guess(site, 3, address="198.51.100.7")[0] == 429
    clock.now += 600
    assert guess(site, 4)[0] == 400


def test_too_many_tries_for_one_email_get_the_same_kind_of_answer(site):
    sign_up_owner(site)
    for _ in range(users.MAX_FAILURES):
        body = {"email": OWNER, "password": "wrong password!"}
        assert call(site, "POST", "/api/auth/signin", body)[0] == 400
    status, headers, data = call(
        site, "POST", "/api/auth/signin", {"email": OWNER, "password": PASSWORD}
    )
    assert status == 429 and "for this email: wait 15 minutes" in data["error"]
    assert 0 < int(headers["retry-after"]) <= users.FAILURE_WINDOW


def test_a_busy_server_says_to_try_again_soon(site, monkeypatch):
    slot = threading.BoundedSemaphore(1)
    monkeypatch.setattr(users, "_HASHES", slot)
    monkeypatch.setattr(users, "HASH_WAIT", 0.05)
    slot.acquire()
    try:
        status, headers, data = guess(site, 1)
    finally:
        slot.release()
    assert status == 503 and headers["retry-after"] == "60" and "busy" in data["error"]


def test_behind_the_tunnel_each_client_counts_by_the_address_cloudflare_gives(tmp_path):
    clock = Clock()
    store = UserStore(tmp_path / "users.db", owner=OWNER, now=clock)
    store.addresses = users.AddressLimit(tries=2, window=600, now=clock)
    app = ui.App(
        workspace_for=lambda user: workspace(tmp_path),
        suggest=lambda *a: [],
        users=store,
        hostname="jobs.example.com",
    )
    server, port = start(app)
    try:
        site = SimpleNamespace(app=app, port=port, host="jobs.example.com")
        for n in range(2):
            assert guess(site, n, address="203.0.113.5")[0] == 400
        assert guess(site, 2, address="203.0.113.5")[0] == 429
        assert guess(site, 3, address="2001:db8::5")[0] == 400  # another client
        assert guess(site, 4, address="2001:db8::6")[0] == 400  # the same /64
        assert guess(site, 5, address="2001:db8::7")[0] == 429
        # no usable header: the tunnel's own address, shared by every such request
        assert guess(site, 6)[0] == 400
        assert guess(site, 7, address="not an address")[0] == 400
        assert guess(site, 8)[0] == 429
    finally:
        server.shutdown()
        server.server_close()


def test_the_owners_sign_up_needs_its_setup_code_when_not_local(tmp_path):
    store = UserStore(tmp_path / "users.db", owner=OWNER)
    app = ui.App(workspace_for=lambda user: workspace(tmp_path), suggest=lambda *a: [], users=store)
    server, port = start(app)
    try:
        site = SimpleNamespace(app=app, port=port, host=f"127.0.0.1:{port}")
        body = {"email": OWNER, "name": "Owner", "password": PASSWORD}
        assert call(site, "POST", "/api/auth/signup", body)[0] == 400
        body["code"] = store.owner_setup_code()
        assert call(site, "POST", "/api/auth/signup", body)[0] == 201
    finally:
        server.shutdown()
        server.server_close()


# --- the owner manages the others ---


def test_an_invited_person_makes_an_account_of_their_own(site):
    owner = sign_up_owner(site)
    pat = invited(site, owner, "pat@example.com")
    status, _, me = call(site, "GET", "/api/auth/me", cookie=pat)
    assert me["user"]["email"] == "pat@example.com" and me["owner"] is False
    assert site.seen[-1]["email"] == "pat@example.com"
    assert call(site, "GET", "/api/users", cookie=pat)[0] == 403  # only the owner
    body = {"email": "x@example.com"}
    assert call(site, "POST", "/api/users/invite", body, cookie=pat)[0] == 403


def test_invite_routes_redeem_once_and_revoke_before_redemption(site):
    owner = sign_up_owner(site)
    body = {"email": "pat@example.com", "name": "Pat", "password": PASSWORD}
    assert call(site, "POST", "/api/auth/signup", body)[0] == 400
    status, _, issued = call(
        site, "POST", "/api/users/invite", {"email": body["email"]}, cookie=owner
    )
    assert status == 200 and issued["code"]
    assert [i["email"] for i in issued["invites"]] == [body["email"]]
    assert [i["email"] for i in call(site, "GET", "/api/users", cookie=owner)[2]["invites"]] == [
        body["email"]
    ]
    body["code"] = issued["code"]
    assert call(site, "POST", "/api/auth/signup", body)[0] == 201
    assert call(site, "GET", "/api/users", cookie=owner)[2]["invites"] == []
    status, _, reused = call(site, "POST", "/api/auth/signup", body)
    assert status == 400 and reused["error"] == users.BAD_INVITE
    status, _, unknown = call(
        site,
        "POST",
        "/api/auth/signup",
        {"email": "unknown@example.com", "name": "Unknown", "password": PASSWORD},
    )
    assert status == 400 and unknown["error"] == reused["error"]

    second = {"email": "sam@example.com", "name": "Sam", "password": PASSWORD}
    issued = call(site, "POST", "/api/users/invite", {"email": second["email"]}, cookie=owner)[2]
    second["code"] = issued["code"]
    status, _, revoked = call(
        site, "POST", "/api/users/cancel-invite", {"email": second["email"]}, cookie=owner
    )
    assert status == 200 and revoked["invites"] == []
    assert call(site, "POST", "/api/auth/signup", second)[0] == 400
    pat = call(site, "POST", "/api/auth/signin", {"email": body["email"], "password": PASSWORD})[1]
    member = session_of(pat)
    for path in ("/api/users/invite", "/api/users/cancel-invite"):
        assert call(site, "POST", path, {"email": "x@example.com"}, cookie=member)[0] == 403
    assert call(site, "GET", "/api/users", cookie=member)[0] == 403


def test_the_owner_lists_turns_off_resets_and_removes_accounts(site):
    owner = sign_up_owner(site)
    pat = invited(site, owner, "pat@example.com")
    call(site, "POST", "/api/users/invite", {"email": "sam@example.com"}, cookie=owner)
    status, _, data = call(site, "GET", "/api/users", cookie=owner)
    assert status == 200
    assert [u["email"] for u in data["users"]] == [OWNER, "pat@example.com"]
    assert [i["email"] for i in data["invites"]] == ["sam@example.com"]

    status, _, data = call(
        site, "POST", "/api/users/cancel-invite", {"email": "sam@example.com"}, cookie=owner
    )
    assert status == 200 and data["invites"] == []

    body = {"email": "pat@example.com", "disabled": True}
    status, _, data = call(site, "POST", "/api/users/disable", body, cookie=owner)
    assert status == 200 and data["users"][1]["disabled"] is True
    assert call(site, "GET", "/api/jobs", cookie=pat)[0] == 401  # signed out at once
    body["disabled"] = False
    call(site, "POST", "/api/users/disable", body, cookie=owner)

    status, _, data = call(
        site, "POST", "/api/users/reset", {"email": "pat@example.com"}, cookie=owner
    )
    assert status == 200 and data["code"]
    body = {"email": "pat@example.com", "code": data["code"], "password": "a new long password"}
    status, headers, data = call(site, "POST", "/api/auth/reset", body)
    assert status == 200 and data["user"]["email"] == "pat@example.com"
    assert call(site, "GET", "/api/auth/me", cookie=session_of(headers))[0] == 200

    status, _, data = call(site, "POST", "/api/users/remove", {"email": OWNER}, cookie=owner)
    assert status == 400 and "owner" in data["error"]
    status, _, data = call(
        site, "POST", "/api/users/remove", {"email": "pat@example.com"}, cookie=owner
    )
    assert status == 200 and [u["email"] for u in data["users"]] == [OWNER]


def test_sign_in_routes_work_before_the_profile_is_set_up(site):
    owner = sign_up_owner(site)  # a new account: its survey isn't done
    assert call(site, "GET", "/api/jobs", cookie=owner)[0] == 409
    assert call(site, "GET", "/api/users", cookie=owner)[0] == 200
    assert call(site, "GET", "/api/auth/me", cookie=owner)[0] == 200


# --- a server that sends email ---


class FakeMailer:
    """Keeps what would have been mailed: (kind, email, code)."""

    def __init__(self):
        self.sent, self.down = [], False

    def __getattr__(self, kind):
        def send(email, code):
            if self.down:
                raise MailError(NOT_SENT)
            self.sent.append((kind, email, code))

        return send


def wait_for(ready, within=30):
    """Wait until ready(): the server answers a forgotten password before it hands on the mail,
    so the answer can arrive first."""
    deadline = time.monotonic() + within
    while not ready():
        assert time.monotonic() < deadline, "it never happened"
        time.sleep(0.01)


@pytest.fixture
def mail(site):
    """The site with a mailer, its background work held until run()."""
    site.app.mailer = FakeMailer()
    held = []
    site.app.background = held.append

    def run():
        while held:
            held.pop(0)()

    return SimpleNamespace(mailer=site.app.mailer, sent=site.app.mailer.sent, held=held, run=run)


def mailed_account(site, mail, owner, email="pat@example.com") -> str:
    """An account made from an invite the server mailed; its session token."""
    body = {"email": email, "mail": True}
    status, _, data = call(site, "POST", "/api/users/invite", body, cookie=owner)
    assert status == 200 and data["mailed"] is True and "code" not in data
    kind, to, code = mail.sent[-1]
    assert (kind, to) == ("invite", email)
    body = {"email": email, "name": "Pat", "password": PASSWORD, "code": code}
    status, headers, data = call(site, "POST", "/api/auth/signup", body)
    assert status == 201, data
    return session_of(headers)


def test_the_owner_mails_an_invite_and_a_reset_link(site, mail):
    owner = sign_up_owner(site)
    pat = mailed_account(site, mail, owner)
    assert call(site, "GET", "/api/auth/me", cookie=pat)[2]["verified"] is True
    body = {"email": "pat@example.com", "mail": True}
    status, _, data = call(site, "POST", "/api/users/reset", body, cookie=owner)
    assert status == 200 and data["mailed"] is True and "code" not in data
    kind, to, code = mail.sent[-1]
    assert (kind, to) == ("reset", "pat@example.com")
    body = {"email": to, "code": code, "password": "a new long password"}
    assert call(site, "POST", "/api/auth/reset", body)[0] == 200


def test_the_owner_still_gets_a_code_without_asking_for_email(site, mail):
    owner = sign_up_owner(site)
    data = call(site, "POST", "/api/users/invite", {"email": "a@example.com"}, cookie=owner)[2]
    assert data["code"] and "mailed" not in data and mail.sent == []


def test_when_the_mail_fails_the_owner_gets_a_code_to_hand_over(site, mail):
    owner = sign_up_owner(site)
    mail.mailer.down = True
    body = {"email": "pat@example.com", "mail": True}
    status, _, data = call(site, "POST", "/api/users/invite", body, cookie=owner)
    assert status == 200 and data["mailed"] is False and data["mail_error"] == NOT_SENT
    body = {"email": "pat@example.com", "name": "Pat", "password": PASSWORD, "code": data["code"]}
    status, headers, _ = call(site, "POST", "/api/auth/signup", body)
    assert status == 201
    me = call(site, "GET", "/api/auth/me", cookie=session_of(headers))[2]
    assert me["verified"] is False  # the owner handed it over: nothing shows who reads the mail


def test_a_forgotten_password_is_reset_from_the_mailed_link(site, mail):
    mailed_account(site, mail, sign_up_owner(site))
    status, _, data = call(site, "POST", "/api/auth/forgot", {"email": "Pat@example.com"})
    assert status == 200 and data == {"asked": True}
    wait_for(lambda: mail.held)
    mail.run()
    kind, to, code = mail.sent[-1]
    assert (kind, to) == ("forgotten", "pat@example.com")
    body = {"email": to, "code": code, "password": "a new long password"}
    assert call(site, "POST", "/api/auth/reset", body)[0] == 200


def test_asking_for_a_reset_never_tells_whether_the_email_has_an_account(site, mail):
    owner = sign_up_owner(site)  # not verified
    mailed_account(site, mail, owner)
    mailed_account(site, mail, owner, "off@example.com")
    site.store.set_disabled("off@example.com", True)
    mail.sent.clear()
    answers = []
    for email in ("pat@example.com", "off@example.com", OWNER, "nobody@example.com"):
        status, headers, data = call(site, "POST", "/api/auth/forgot", {"email": email})
        answers.append((status, sorted(headers), headers["content-length"], data))
        assert mail.sent == []  # answered before looking anything up or sending anything
    assert all(a == answers[0] for a in answers)
    wait_for(lambda: len(mail.held) == len(answers))
    mail.mailer.down = True
    mail.held[0]()  # a mail server that is down raises nothing either
    mail.mailer.down = False
    mail.run()
    assert [to for _, to, _ in mail.sent] == ["pat@example.com"]


def test_asking_for_resets_is_limited_per_network(site, mail):
    for _ in range(users.MAX_ADDRESS_TRIES):
        assert call(site, "POST", "/api/auth/forgot", {"email": "x@example.com"})[0] == 200
    status, headers, _ = call(site, "POST", "/api/auth/forgot", {"email": "x@example.com"})
    assert status == 429 and headers["retry-after"]
    assert call(site, "POST", "/api/auth/forgot", {"email": "x@example.com"}, token=False)[0] == 403


def test_a_signed_in_account_verifies_its_email_from_the_mailed_link(site, mail):
    owner = sign_up_owner(site)
    me = call(site, "GET", "/api/auth/me", cookie=owner)[2]
    assert me["mail"] is True and me["verified"] is False
    status, _, data = call(site, "POST", "/api/auth/verify/send", {}, cookie=owner)
    assert status == 200 and data == {"sent": True}
    kind, to, code = mail.sent[-1]
    assert (kind, to) == ("verify", OWNER)
    assert call(site, "POST", "/api/auth/verify", {"code": code})[0] == 401  # signed out
    assert call(site, "POST", "/api/auth/verify", {"code": "wrong"}, cookie=owner)[0] == 400
    status, _, data = call(site, "POST", "/api/auth/verify", {"code": code}, cookie=owner)
    assert status == 200 and data == {"verified": True}
    assert call(site, "GET", "/api/auth/me", cookie=owner)[2]["verified"] is True


def test_a_verification_email_that_fails_says_so(site, mail):
    owner = sign_up_owner(site)
    mail.mailer.down = True
    status, _, data = call(site, "POST", "/api/auth/verify/send", {}, cookie=owner)
    assert status == 502 and data["error"] == NOT_SENT


def test_the_sign_in_page_learns_whether_the_server_sends_email(site, mail):
    data = call(site, "GET", "/api/auth/options")[2]
    assert data == {"provider": "app", "sign_up": "invite", "mail": True}


def test_without_a_mail_server_nothing_is_mailed(site):
    owner = sign_up_owner(site)
    assert call(site, "GET", "/api/auth/me", cookie=owner)[2]["mail"] is False
    assert call(site, "POST", "/api/auth/forgot", {"email": OWNER})[0] == 404
    assert call(site, "POST", "/api/auth/verify/send", {}, cookie=owner)[0] == 404
    body = {"email": "pat@example.com", "mail": True}
    assert call(site, "POST", "/api/users/invite", body, cookie=owner)[0] == 404
    assert call(site, "GET", "/api/users", cookie=owner)[2]["invites"] == []


# --- a server that signs in with Cloudflare Access instead ---


def test_a_cloudflare_server_has_no_sign_in_page_of_its_own(tmp_path):
    app = ui.App(workspace_for=lambda user: workspace(tmp_path), suggest=lambda *a: [])
    server, port = start(app)
    try:
        site = SimpleNamespace(app=app, port=port, host=f"127.0.0.1:{port}")
        status, headers, _ = call(site, "GET", "/signin")
        assert status == 303 and headers["location"] == "/"
        body = {"email": OWNER, "password": PASSWORD}
        assert call(site, "POST", "/api/auth/signin", body)[0] == 404
        assert call(site, "GET", "/api/users")[0] == 404
        status, _, me = call(site, "GET", "/api/auth/me")
        assert status == 200 and me["provider"] == "cloudflare" and me["owner"] is False
        assert call(site, "GET", "/api/auth/options")[2] == {"provider": "cloudflare"}
    finally:
        server.shutdown()
        server.server_close()


# --- `job-pipeline ui` and `job-pipeline users` ---


@pytest.fixture
def served(monkeypatch):
    """What `job-pipeline ui` served (test_ui's fake server)."""
    from test_ui import FakeServer

    seen = []
    monkeypatch.setattr(
        ui, "serve", lambda app, port: seen.append(FakeServer(app, port, "")) or seen[-1]
    )
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: None)
    return seen


def test_ui_signs_in_with_accounts_of_its_own_on_this_computer(served, capsys):
    assert cli.main(["ui", "--no-browser"]) == 0
    app = served[0].app
    assert isinstance(app.users, UserStore)
    assert app.users.path == cli.ROOT / "profiles" / users.FILE
    assert app.users.owner == "test@example.com"  # DEV_AUTH_EMAIL stands in for the owner
    assert app.local_owner is True and app.users.open_sign_up is False
    out = capsys.readouterr().out
    assert "Sign-in: accounts of its own" in out and "invite code" in out
    assert "signin#invite=" not in out  # locally the owner needs no code


def test_ui_keeps_cloudflare_access_when_asked(served, monkeypatch):
    monkeypatch.setenv("AUTH_PROVIDER", "cloudflare")
    assert cli.main(["ui", "--no-browser"]) == 0
    assert served[0].app.users is None and served[0].app.access is not None


def test_a_hosted_server_without_auth_provider_keeps_cloudflare_access(served, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    assert cli.main(["ui", "--no-browser"]) == 2  # Cloudflare's settings are missing, as before
    assert served == []


def test_a_hosted_server_prints_the_owners_one_time_setup_link(served, monkeypatch, capsys):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AUTH_PROVIDER", "app")
    monkeypatch.setenv("OWNER_EMAIL", OWNER)
    assert cli.main(["ui", "--no-browser"]) == 0
    app = served[0].app
    assert app.local_owner is False and app.users.open_sign_up is False
    out = capsys.readouterr().out
    assert "invite code" in out
    code = re.search(r"signin#invite=(\S+)", out).group(1)
    assert app.users.sign_up(OWNER, "Owner", PASSWORD, code=code)["owner"] is True


@pytest.mark.parametrize(
    "env,why",
    [
        ({"APP_ENV": "production", "AUTH_PROVIDER": "app"}, "OWNER_EMAIL"),
        ({"AUTH_PROVIDER": "magic"}, "AUTH_PROVIDER"),
        ({"SIGN_UP": "maybe"}, "SIGN_UP"),
        ({"SIGN_UP": "open"}, "SIGN_UP"),
        ({"SMTP_HOST": "smtp.example.com"}, "SMTP_FROM"),
    ],
)
def test_ui_refuses_a_sign_in_setting_it_cant_use(served, monkeypatch, capsys, env, why):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert cli.main(["ui", "--no-browser"]) == 2
    assert why in capsys.readouterr().out and served == []


def test_ui_sends_email_only_with_a_mail_server_set(served, monkeypatch, capsys):
    assert cli.main(["ui", "--no-browser"]) == 0
    assert served[0].app.mailer is None and "Email:" not in capsys.readouterr().out
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_FROM", "jobs@example.com")
    monkeypatch.setenv("APP_URL", "https://jobs.example.com")
    assert cli.main(["ui", "--no-browser"]) == 0
    assert served[1].app.mailer.url == "https://jobs.example.com"
    assert "Email: invite and reset links go out through smtp.example.com" in (
        capsys.readouterr().out
    )


def test_users_command_invites_resets_and_lists(capsys):
    assert cli.main(["users"]) == 0
    assert "No accounts" in capsys.readouterr().out
    assert cli.main(["users", "invite", "pat@example.com"]) == 0
    code = re.search(r"signin#invite=(\S+)", capsys.readouterr().out).group(1)
    store = UserStore(cli.ROOT / "profiles" / users.FILE, owner="test@example.com")
    store.sign_up("pat@example.com", "Pat", PASSWORD, code=code)
    assert cli.main(["users", "reset", "pat@example.com"]) == 0
    reset = re.search(r"signin#reset=(\S+)", capsys.readouterr().out).group(1)
    store.reset_password("pat@example.com", reset, "a new long password")
    assert cli.main(["users", "list"]) == 0
    out = capsys.readouterr().out
    assert "pat@example.com" in out and "Pat" in out and "1 account" in out
    assert cli.main(["users", "reset", "nobody@example.com"]) == 2


def test_remove_account_waits_until_the_sign_in_is_off_then_removes_it_too(monkeypatch, capsys):
    store = UserStore(cli.ROOT / "profiles" / users.FILE, owner="test@example.com")
    store.sign_up("pat@example.com", "Pat", PASSWORD, code=store.invite("pat@example.com"))
    paths = accounts.own_paths(cli.ROOT / "profiles", {"email": "pat@example.com"})
    paths.prepare()
    assert cli.main(["remove-account", "pat@example.com", "--yes"]) == 1
    assert "Turn sign-in off" in capsys.readouterr().out and paths.folder.is_dir()
    store.set_disabled("pat@example.com", True)
    assert cli.main(["remove-account", "pat@example.com", "--yes"]) == 0
    assert not paths.folder.exists()
    assert store.listing()["users"] == []  # it can't be turned back on into an empty folder


# --- an account removed while the server runs, then invited again ---

PAT = "pat@example.com"


@pytest.fixture
def running(monkeypatch):
    """`job-pipeline ui` itself, with its own sign-in: each process its runs would start is a
    FakeLaunch, and every link it checks is dead."""
    monkeypatch.setenv("AUTH_PROVIDER", "app")
    monkeypatch.setenv("OWNER_EMAIL", OWNER)
    launch, apps = FakeLaunch(), []

    class Stopped(FakeServer):
        def __init__(self, app, port, *rest):
            super().__init__(app, port, *rest)
            apps.append(app)

    real_serve = ui.serve
    monkeypatch.setattr(ui, "launch", lambda args, log, cwd=None, environ=None: launch(args, log))
    monkeypatch.setattr(link_check, "problem", lambda job, *, listed=False: "the job is gone")
    monkeypatch.setattr(ui, "serve", Stopped)
    assert cli.main(["ui", "--no-browser"]) == 0
    server = real_serve(apps[0], port=0)
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    port = server.server_address[1]
    yield SimpleNamespace(app=apps[0], port=port, host=f"127.0.0.1:{port}", launch=launch)
    launch.release.set()
    server.shutdown()
    server.server_close()


def remove_account(site, owner: str) -> None:
    """Turn Pat's sign-in off on the page, then remove the account from a terminal."""
    body = {"email": PAT, "disabled": True}
    assert call(site, "POST", "/api/users/disable", body, cookie=owner)[0] == 200
    assert cli.main(["remove-account", PAT, "--yes"]) == 0


def set_up_with_a_job(ws: ui.Workspace, title: str) -> None:
    set_up_profile(SimpleNamespace(onboarding=ws.onboarding.folder))
    with ws.open_db(create=True) as db, db.write():
        db.insert(company="Acme", title=title, url="https://example.com/1")


def test_an_account_invited_again_shows_no_earlier_scan_run_or_link_check(running):
    owner = sign_up_owner(running)
    cookie = invited(running, owner, PAT)
    old = running.app.workspace_for({"email": PAT})
    set_up_with_a_job(old, "Old job")
    old.scan_run.start(["Acme"])
    old.runs.submit([1], ["apply", "1"])
    assert old.scan_run.wait_idle(10) and old.runs.wait_idle(10)
    assert call(running, "POST", "/api/jobs/links", {}, cookie=cookie)[0] < 300
    assert old.links.wait_idle(10)
    assert call(running, "GET", "/api/scan", cookie=cookie)[2]["state"] == "done"
    assert len(call(running, "GET", "/api/runs", cookie=cookie)[2]["runs"]) == 1
    (dead,) = call(running, "GET", "/api/jobs/links", cookie=cookie)[2]["jobs"]
    assert dead["title"] == "Old job"

    remove_account(running, owner)
    cookie = invited(running, owner, PAT)
    assert call(running, "GET", "/api/scan", cookie=cookie)[2] == {"state": "idle"}
    set_up_with_a_job(running.app.workspace_for({"email": PAT}), "New job")  # job 1 again
    assert call(running, "GET", "/api/runs", cookie=cookie)[2] == {"runs": []}
    assert call(running, "GET", "/api/jobs/links", cookie=cookie)[2] == {"state": "idle"}


def test_an_account_invited_again_downloads_its_data_before_its_survey_is_finished(running):
    owner = sign_up_owner(running)
    assert call(running, "GET", "/", cookie=invited(running, owner, PAT))[0] == 200
    remove_account(running, owner)
    cookie = invited(running, owner, PAT)
    body = {"step": "fields", "value": ["Finance"]}
    status, _, view = call(running, "POST", "/api/onboarding/answer", body, cookie=cookie)
    assert status == 200 and view["complete"] is False
    conn = http.client.HTTPConnection("127.0.0.1", running.port, timeout=20)
    sent = {"Host": running.host, "Cookie": f"{users.COOKIE}={cookie}"}
    conn.request("GET", "/api/export", headers=sent)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    assert resp.status == 200, data
    assert "survey/answers.json" in zipfile.ZipFile(io.BytesIO(data)).namelist()


def test_what_a_removed_accounts_run_still_writes_never_reaches_the_next_person(running):
    owner = sign_up_owner(running)
    invited(running, owner, PAT)
    old = running.app.workspace_for({"email": PAT})
    folder = old.account_folder()
    running.launch.release.clear()
    old.runs.poll = old.runs.beat = 60  # its slot's threads touch no file while they are deleted
    old.runs.submit([1], ["apply", "1"])
    until = time.monotonic() + 10
    while not list(folder.rglob("*-run1.log")) and time.monotonic() < until:
        time.sleep(0.01)
    remove_account(running, owner)
    invited(running, owner, PAT)
    new = running.app.workspace_for({"email": PAT})
    set_up_with_a_job(new, "New job")
    kept = new.onboarding.answers()

    set_up_with_a_job(old, "Old job")  # as a scan or a draft that was still going would
    old.onboarding.save_count(9)
    running.launch.release.set()
    assert old.runs.wait_idle(10)
    with new.open_db() as db:
        assert [r["title"] for r in db.list()] == ["New job"]
    assert new.onboarding.answers() == kept and new.runs.snapshot() == []


def test_a_request_that_began_before_the_removal_never_goes_on_in_the_new_account(
    running, monkeypatch
):
    owner = sign_up_owner(running)
    cookie = invited(running, owner, PAT)
    here, go_on = threading.Event(), threading.Event()
    body = ui.Handler._body

    def slow_body(self):
        if self.path == "/api/onboarding/company-count":
            here.set()
            go_on.wait(10)
        return body(self)

    monkeypatch.setattr(ui.Handler, "_body", slow_body)
    slow = threading.Thread(
        target=call, args=(running, "POST", "/api/onboarding/company-count", {"count": 7}, cookie)
    )
    slow.start()
    assert here.wait(10)
    remove_account(running, owner)
    invited(running, owner, PAT)
    new = running.app.workspace_for({"email": PAT})
    go_on.set()
    slow.join(10)
    assert new.onboarding.answers() == {}


def test_requests_at_once_after_an_invite_share_one_new_workspace(tmp_path):
    folders, built = [tmp_path / "a"], []

    def build(user):
        time.sleep(0.05)
        built.append(object())
        return built[-1]

    spaces = ui.Workspaces(build, folder=lambda user: folders[-1])
    old = spaces({"email": PAT})
    folders.append(tmp_path / "b")
    got = []
    asking = [threading.Thread(target=lambda: got.append(spaces({"email": PAT}))) for _ in range(8)]
    for t in asking:
        t.start()
    for t in asking:
        t.join()
    assert len(built) == 2 and set(got) == {built[1]} and old is built[0]


def test_half_an_emoji_in_a_sign_up_is_a_400(site):
    good = {"email": OWNER, "name": "Owner", "password": PASSWORD, "code": "x"}
    for field in ("email", "name", "password"):
        sent = good | {field: "\ud83d" + good[field]}
        status, _, data = call(site, "POST", "/api/auth/signup", sent)
        assert status == 400 and data["error"], field
