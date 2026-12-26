"""The page's own sign-in (auth.users): accounts with passwords, sessions, invite and reset
codes, and who may manage the others. Every store lives in tmp_path."""

import sqlite3
import threading
from contextlib import closing

import pytest

from job_pipeline.auth import users
from job_pipeline.auth.users import SignInError, UserStore

OWNER = "owner@example.com"
PASSWORD = "correct horse battery"


class Clock:
    def __init__(self, now: float = 1_800_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return UserStore(tmp_path / "users.db", owner=OWNER, now=clock)


@pytest.mark.real_password_hashes
def test_passwords_are_hashed_at_owasps_minimum_scrypt_cost():
    stored = users.hash_password(PASSWORD)
    assert stored.split("$")[:4] == ["scrypt", str(2**14), "8", "1"]
    assert users.check_password(PASSWORD, stored)
    assert not users.check_password("wrong password!", stored)


def test_a_password_is_stored_only_as_a_salted_hash():
    one, two = users.hash_password(PASSWORD), users.hash_password(PASSWORD)
    assert PASSWORD not in one and one != two  # salted
    assert users.check_password(PASSWORD, one)
    assert not users.check_password("wrong password!", one)
    assert not users.check_password(PASSWORD, "not a hash")


def test_the_owner_signs_up_without_a_code_when_allowed_and_signs_in_again(store):
    user = store.sign_up(OWNER, "Owner", PASSWORD, owner_without_code=True)
    assert user == {"email": OWNER, "name": "Owner", "owner": True}
    token = store.sign_in(OWNER, PASSWORD)
    assert store.session(token)["email"] == OWNER
    store.sign_out(token)
    assert store.session(token) is None
    assert store.session(store.sign_in(" Owner@Example.com ", PASSWORD))["email"] == OWNER


def test_sign_up_needs_an_invite_code_for_that_email(store):
    with pytest.raises(SignInError, match="invite code"):
        store.sign_up("new@example.com", "New", PASSWORD)
    with pytest.raises(SignInError, match="invite code"):
        store.sign_up(OWNER, "Owner", PASSWORD)  # the owner too, unless allowed
    code = store.invite("new@example.com")
    with pytest.raises(SignInError, match="invite code"):
        store.sign_up("other@example.com", "Other", PASSWORD, code=code)  # not their code
    user = store.sign_up("New@example.com", "New", PASSWORD, code=code)
    assert user == {"email": "new@example.com", "name": "New", "owner": False}
    with pytest.raises(SignInError):  # a code works once
        store.sign_up("new@example.com", "New", PASSWORD, code=code)


def test_a_code_is_required_without_revealing_whether_an_account_exists(store):
    with pytest.raises(SignInError, match="invite code"):
        store.sign_up("a@example.com", "A", PASSWORD)
    code = store.invite("a@example.com")
    store.sign_up("a@example.com", "A", PASSWORD, code=code)
    with pytest.raises(SignInError) as existing:
        store.sign_up("A@example.com", "A again", PASSWORD)
    with pytest.raises(SignInError) as unknown:
        store.sign_up("other@example.com", "Other", PASSWORD)
    assert str(existing.value) == str(unknown.value) == users.BAD_INVITE


def test_open_sign_up_configuration_is_refused(tmp_path, clock):
    with pytest.raises(ValueError, match="invite code"):
        UserStore(tmp_path / "users.db", owner=OWNER, open_sign_up=True, now=clock)
    with pytest.raises(RuntimeError, match="SIGN_UP must be invite"):
        users.open_sign_up({"SIGN_UP": "open"})


@pytest.mark.parametrize(
    "email,name,password,why",
    [
        ("not-an-email", "N", PASSWORD, "email"),
        ("a@example.com", "", PASSWORD, "name"),
        ("a@example.com", "N" * 101, PASSWORD, "name"),
        ("a@example.com", "N", "short", "at least"),
        ("a@example.com", "N", "x" * 201, "at most"),
    ],
)
def test_sign_up_checks_each_field(tmp_path, clock, email, name, password, why):
    store = UserStore(tmp_path / "users.db", owner=OWNER, now=clock)
    with pytest.raises(SignInError, match=why):
        store.sign_up(email, name, password)


def test_a_wrong_password_or_unknown_email_gets_the_same_answer(store):
    store.sign_up(OWNER, "Owner", PASSWORD, owner_without_code=True)
    with pytest.raises(SignInError) as wrong:
        store.sign_in(OWNER, "wrong password!")
    with pytest.raises(SignInError) as unknown:
        store.sign_in("nobody@example.com", PASSWORD)
    assert str(wrong.value) == str(unknown.value) == users.BAD_SIGN_IN


def test_too_many_failed_sign_ins_wait_a_while(store, clock):
    store.sign_up(OWNER, "Owner", PASSWORD, owner_without_code=True)
    for _ in range(users.MAX_FAILURES):
        with pytest.raises(SignInError):
            store.sign_in(OWNER, "wrong password!")
    with pytest.raises(users.TooManyTries, match="Too many") as refused:
        store.sign_in(OWNER, PASSWORD)  # even the right one, for now
    assert refused.value.seconds == users.FAILURE_WINDOW
    clock.now += users.FAILURE_WINDOW + 1
    assert store.session(store.sign_in(OWNER, PASSWORD))


def test_a_session_ends_when_it_expires(store, clock):
    store.sign_up(OWNER, "Owner", PASSWORD, owner_without_code=True)
    token = store.sign_in(OWNER, PASSWORD)
    clock.now += users.SESSION_SECONDS + 1
    assert store.session(token) is None
    assert store.session("") is None and store.session("made-up") is None


def test_the_store_keeps_no_session_token_or_password_in_the_clear(tmp_path, store):
    store.sign_up(OWNER, "Owner", PASSWORD, owner_without_code=True)
    token = store.sign_in(OWNER, PASSWORD)
    code = store.invite("new@example.com")
    raw = (tmp_path / "users.db").read_bytes()
    for secret in (token, PASSWORD, code):
        assert secret.encode() not in raw


def test_changing_a_password_needs_the_current_one_and_ends_other_sessions(store):
    store.sign_up(OWNER, "Owner", PASSWORD, owner_without_code=True)
    here, there = store.sign_in(OWNER, PASSWORD), store.sign_in(OWNER, PASSWORD)
    with pytest.raises(SignInError, match="current password"):
        store.change_password(OWNER, "wrong password!", "a new long password", keep=here)
    store.change_password(OWNER, PASSWORD, "a new long password", keep=here)
    assert store.session(here) and store.session(there) is None
    with pytest.raises(SignInError):
        store.sign_in(OWNER, PASSWORD)
    assert store.sign_in(OWNER, "a new long password")


def test_a_reset_code_sets_a_new_password_once(store):
    code = store.invite("a@example.com")
    store.sign_up("a@example.com", "A", PASSWORD, code=code)
    old = store.sign_in("a@example.com", PASSWORD)
    with pytest.raises(SignInError):
        store.reset_code("nobody@example.com")  # only for an account that exists
    reset = store.reset_code("a@example.com")
    with pytest.raises(SignInError, match="code"):
        store.reset_password("a@example.com", "wrong-code", "a new long password")
    store.reset_password("A@example.com", reset, "a new long password")
    assert store.session(old) is None  # every old session ends
    assert store.sign_in("a@example.com", "a new long password")
    with pytest.raises(SignInError):
        store.reset_password("a@example.com", reset, "another long password")


def test_codes_expire(store, clock):
    code = store.invite("a@example.com")
    clock.now += users.CODE_SECONDS + 1
    with pytest.raises(SignInError, match="invite code"):
        store.sign_up("a@example.com", "A", PASSWORD, code=code)


def test_a_revoked_invite_cannot_be_redeemed_and_reissuing_replaces_the_code(store):
    old = store.invite("a@example.com")
    assert store.listing()["invites"][0]["email"] == "a@example.com"
    store.cancel_invite("a@example.com")
    assert store.listing()["invites"] == []
    with pytest.raises(SignInError, match="invite code"):
        store.sign_up("a@example.com", "A", PASSWORD, code=old)
    new = store.invite("a@example.com")
    assert new != old
    with pytest.raises(SignInError, match="invite code"):
        store.sign_up("a@example.com", "A", PASSWORD, code=old)
    store.sign_up("a@example.com", "A", PASSWORD, code=new)
    assert store.listing()["invites"] == []
    store.remove("a@example.com")
    with pytest.raises(SignInError, match="invite code"):
        store.sign_up("a@example.com", "A", PASSWORD, code=new)


def test_the_owner_lists_disables_and_removes_sign_ins(store):
    store.sign_up(OWNER, "Owner", PASSWORD, owner_without_code=True)
    store.sign_up("a@example.com", "A", PASSWORD, code=store.invite("a@example.com"))
    store.invite("b@example.com")
    token = store.sign_in("a@example.com", PASSWORD)
    listed = store.listing()
    assert [u["email"] for u in listed["users"]] == [OWNER, "a@example.com"]
    assert listed["users"][0]["owner"] and not listed["users"][1]["disabled"]
    assert listed["users"][1]["last_sign_in"]  # it signed in
    assert [i["email"] for i in listed["invites"]] == ["b@example.com"]

    store.set_disabled("a@example.com", True)
    assert store.session(token) is None
    with pytest.raises(SignInError, match="turned off"):
        store.sign_in("a@example.com", PASSWORD)
    store.set_disabled("a@example.com", False)
    assert store.sign_in("a@example.com", PASSWORD)

    with pytest.raises(SignInError, match="owner"):
        store.set_disabled(OWNER, True)
    with pytest.raises(SignInError, match="owner"):
        store.remove(OWNER)
    store.remove("a@example.com")
    store.cancel_invite("b@example.com")
    assert store.listing() == {
        "users": [store.listing()["users"][0]],
        "invites": [],
        "open_sign_up": False,
    }
    with pytest.raises(SignInError):
        store.sign_in("a@example.com", PASSWORD)


def test_an_invite_is_refused_for_an_email_with_an_account(store):
    store.sign_up(OWNER, "Owner", PASSWORD, owner_without_code=True)
    with pytest.raises(SignInError, match="already has an account"):
        store.invite(OWNER)
    with pytest.raises(SignInError, match="email"):
        store.invite("nope")


def test_a_session_survives_a_new_store_on_the_same_file(tmp_path, store, clock):
    store.sign_up(OWNER, "Owner", PASSWORD, owner_without_code=True)
    token = store.sign_in(OWNER, PASSWORD)
    again = UserStore(tmp_path / "users.db", owner=OWNER, now=clock)  # the server restarted
    assert again.session(token) == {"email": OWNER, "name": "Owner", "owner": True}


def test_owner_setup_code_only_while_the_owner_has_no_account(store):
    code = store.owner_setup_code()
    assert code
    store.sign_up(OWNER, "Owner", PASSWORD, code=code)
    assert store.owner_setup_code() is None


# --- tries per client address, and how many hashes run at once ---


def test_one_address_gets_a_few_tries_whatever_emails_it_names(clock):
    limit = users.AddressLimit(tries=3, window=600, now=clock)
    for _ in range(3):
        limit.attempt("203.0.113.5")
        clock.now += 1
    with pytest.raises(users.TooManyTries, match="wait 10 minutes") as refused:
        limit.attempt("203.0.113.5")
    assert refused.value.seconds == 600 - 3
    limit.attempt("198.51.100.7")  # another client has its own tries
    clock.now += 600 - 3 - 1
    with pytest.raises(users.TooManyTries, match="wait 1 minute and"):
        limit.attempt(" 203.0.113.5 ")  # refused tries counted nothing: the first expires next
    clock.now += 1
    limit.attempt("203.0.113.5")
    with pytest.raises(users.TooManyTries):
        limit.attempt("203.0.113.5")  # the second and third still count


def test_an_ipv6_client_counts_by_its_64_and_a_mapped_ipv4_as_itself(clock):
    limit = users.AddressLimit(tries=2, now=clock)
    limit.attempt("2001:db8:1:2::1")
    limit.attempt("2001:db8:1:2:ffff::9")  # the same home network
    with pytest.raises(users.TooManyTries):
        limit.attempt("2001:db8:1:2::77")
    limit.attempt("2001:db8:1:3::1")  # the next /64 is someone else
    limit.attempt("::ffff:203.0.113.5")
    limit.attempt("203.0.113.5")
    with pytest.raises(users.TooManyTries):
        limit.attempt("203.0.113.5")
    assert users.address_key("not an address") == "not an address"
    assert users.address_key("") == "unknown"


def test_the_limit_remembers_at_most_so_many_addresses(clock):
    limit = users.AddressLimit(tries=1, window=600, now=clock, most=2)
    limit.attempt("192.0.2.1")
    clock.now += 700
    limit.attempt("192.0.2.2")
    limit.attempt("192.0.2.3")  # makes room by forgetting the expired 192.0.2.1
    assert set(limit._seen) == {"192.0.2.2", "192.0.2.3"}
    limit.attempt("192.0.2.4")  # all recent: the longest-known goes
    assert set(limit._seen) == {"192.0.2.3", "192.0.2.4"}


def test_each_store_counts_addresses_on_its_own_clock(store, clock):
    for _ in range(users.MAX_ADDRESS_TRIES):
        store.addresses.attempt("203.0.113.5")
    with pytest.raises(users.TooManyTries, match="from your network"):
        store.addresses.attempt("203.0.113.5")
    clock.now += users.ADDRESS_WINDOW
    store.addresses.attempt("203.0.113.5")


@pytest.fixture
def one_slot(monkeypatch):
    """Hashing with one slot that waits a moment; the test may hold it."""
    slot = threading.BoundedSemaphore(1)
    monkeypatch.setattr(users, "_HASHES", slot)
    monkeypatch.setattr(users, "HASH_WAIT", 0.05)
    return slot


def test_a_hash_waits_for_a_free_slot_then_says_the_server_is_busy(store, one_slot):
    store.sign_up(OWNER, "Owner", PASSWORD, owner_without_code=True)
    stored = users.hash_password(PASSWORD)  # a free slot: it hashes and gives it back
    one_slot.acquire()  # another request is hashing
    try:
        with pytest.raises(users.ServerBusy, match="busy") as busy:
            users.hash_password(PASSWORD)
        assert busy.value.seconds == 60
        with pytest.raises(users.ServerBusy):
            users.check_password(PASSWORD, stored)  # not a wrong password
        with pytest.raises(users.ServerBusy):
            store.sign_in(OWNER, PASSWORD)
    finally:
        one_slot.release()
    assert users.check_password(PASSWORD, stored)
    for _ in range(users.MAX_FAILURES - 1):  # the busy try didn't count as a failure
        with pytest.raises(SignInError, match="don't match"):
            store.sign_in(OWNER, "wrong password!")
    assert store.sign_in(OWNER, PASSWORD)


@pytest.mark.real_password_hashes  # hashes long enough to overlap
def test_at_most_hash_slots_hashes_run_at_once(monkeypatch):
    running, most, lock = [0], [0], threading.Lock()
    real = users.hashlib.scrypt

    def counting(*args, **kwargs):
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])
        try:
            return real(*args, **kwargs)
        finally:
            with lock:
                running[0] -= 1

    monkeypatch.setattr(users.hashlib, "scrypt", counting)
    threads = [threading.Thread(target=users.hash_password, args=(PASSWORD,)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert 1 <= most[0] <= users.HASH_SLOTS


# --- emails: codes the server mails, and what using one proves ---


def account(store, email="pat@example.com", mailed=False):
    return store.sign_up(email, "Pat", PASSWORD, code=store.invite(email, mailed=mailed))


def test_an_account_made_with_a_mailed_invite_is_verified_and_a_handed_over_one_is_not(store):
    account(store, "pat@example.com", mailed=True)
    account(store, "sam@example.com")
    assert store.verified("pat@example.com") is True
    assert store.verified("sam@example.com") is False
    assert store.sign_in("sam@example.com", PASSWORD)  # unverified accounts still sign in
    assert store.verified("nobody@example.com") is False


def test_a_new_invite_replaces_the_earlier_one_whichever_way_it_went(store):
    mailed = store.invite("pat@example.com", mailed=True)
    shown = store.invite("pat@example.com")
    assert len(store.listing()["invites"]) == 1
    with pytest.raises(SignInError):
        store.sign_up("pat@example.com", "Pat", PASSWORD, code=mailed)
    store.sign_up("pat@example.com", "Pat", PASSWORD, code=shown)
    store.invite("sam@example.com", mailed=True)
    assert [i["email"] for i in store.listing()["invites"]] == ["sam@example.com"]
    store.cancel_invite("sam@example.com")
    assert store.listing()["invites"] == []


def test_only_a_mailed_reset_code_verifies_the_account(store):
    account(store)
    store.reset_password("pat@example.com", store.reset_code("pat@example.com"), "new password 1")
    assert not store.verified("pat@example.com")
    code = store.reset_code("pat@example.com", mailed=True)
    store.reset_password("pat@example.com", code, "new password 2")
    assert store.verified("pat@example.com")


def test_a_forgotten_password_gives_a_code_only_to_a_verified_account_that_is_on(store):
    account(store, "pat@example.com", mailed=True)
    account(store, "sam@example.com")
    assert store.forgotten("nobody@example.com") is None
    assert store.forgotten("sam@example.com") is None
    code = store.forgotten(" PAT@example.com ")
    store.reset_password("pat@example.com", code, "a new password")
    with pytest.raises(SignInError):
        store.reset_password("pat@example.com", code, "another password")  # works once
    store.set_disabled("pat@example.com", True)
    assert store.forgotten("pat@example.com") is None


def test_a_forgotten_password_code_lasts_an_hour(store, clock):
    account(store, mailed=True)
    code = store.forgotten("pat@example.com")
    clock.now += users.FORGOT_SECONDS + 1
    with pytest.raises(SignInError):
        store.reset_password("pat@example.com", code, "a new password")


def test_a_forgotten_password_leaves_the_owners_handed_over_code_working(store):
    account(store, mailed=True)
    handed = store.reset_code("pat@example.com")
    mailed = store.forgotten("pat@example.com")
    store.reset_password("pat@example.com", handed, "a new password")
    with pytest.raises(SignInError):  # a new password ends every other reset code
        store.reset_password("pat@example.com", mailed, "another password")


def test_changing_the_password_ends_outstanding_reset_codes(store):
    account(store, mailed=True)
    code = store.forgotten("pat@example.com")
    store.change_password("pat@example.com", PASSWORD, "a new password")
    with pytest.raises(SignInError):
        store.reset_password("pat@example.com", code, "another password")


def test_one_account_is_mailed_only_so_often(store, clock):
    account(store, mailed=True)
    for _ in range(users.MAX_MAILS):
        assert store.forgotten("pat@example.com")
    assert store.forgotten("pat@example.com") is None
    clock.now += users.MAIL_WINDOW + 1
    assert store.forgotten("pat@example.com")

    account(store, "sam@example.com")
    for _ in range(users.MAX_MAILS):
        store.verification_code("sam@example.com")
    with pytest.raises(users.TooManyTries):
        store.verification_code("sam@example.com")


def test_an_account_verifies_its_email_with_its_own_unexpired_code_once(store, clock):
    account(store, "pat@example.com")
    account(store, "sam@example.com")
    code = store.verification_code("pat@example.com")
    for email, given in (("sam@example.com", code), ("pat@example.com", "wrong")):
        with pytest.raises(SignInError):
            store.verify(email, given)
    store.verify("pat@example.com", code)
    assert store.verified("pat@example.com") and not store.verified("sam@example.com")
    late = store.verification_code("sam@example.com")
    clock.now += users.VERIFY_SECONDS + 1
    with pytest.raises(SignInError):
        store.verify("sam@example.com", late)


def test_mailed_codes_are_stored_only_as_hashes(store):
    account(store, mailed=True)
    codes = [
        store.invite("sam@example.com", mailed=True),
        store.forgotten("pat@example.com"),
        store.verification_code("pat@example.com"),
    ]
    raw = store.path.read_bytes()
    assert not any(code.encode() in raw for code in codes)


def test_accounts_from_before_emails_were_verified_keep_working(tmp_path, clock):
    path = tmp_path / "users.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE users (email TEXT PRIMARY KEY, name TEXT NOT NULL, password TEXT "
            "NOT NULL, disabled INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, "
            "last_sign_in REAL)"
        )
        db.execute(
            "INSERT INTO users VALUES (?, 'Pat', ?, 0, 1, NULL)",
            ("pat@example.com", users.hash_password(PASSWORD)),
        )
    store = UserStore(path, owner=OWNER, now=clock)
    assert store.sign_in("pat@example.com", PASSWORD)
    assert store.verified("pat@example.com") is False
    UserStore(path, owner=OWNER, now=clock)  # opening it again changes nothing


HALF = "\ud83d"  # half an emoji: a lone surrogate, as a JSON escape can hold


def test_half_an_emoji_is_refused_in_an_email_a_name_and_a_password(store):
    code = store.invite("pat@example.com")
    for email, name, password, said in (
        (f"pat{HALF}@example.com", "Pat", PASSWORD, "Enter your email"),
        ("pat@example.com", f"Pat{HALF}", PASSWORD, "Your name"),
        ("pat@example.com", "Pat", PASSWORD + HALF, "That password"),
    ):
        with pytest.raises(SignInError, match=said):
            store.sign_up(email, name, password, code)
    whole = PASSWORD + "\N{ROCKET}"
    store.sign_up("pat@example.com", "Pat \N{ROCKET}", whole, code)  # a whole one is fine
    with pytest.raises(SignInError, match="That password"):
        store.change_password("pat@example.com", whole, PASSWORD + HALF)
    for email, password in ((f"pat{HALF}@example.com", whole), ("pat@example.com", HALF * 12)):
        with pytest.raises(SignInError, match=users.BAD_SIGN_IN):
            store.sign_in(email, password)
    assert store.sign_in("pat@example.com", whole)


def test_half_an_emoji_in_a_code_makes_it_a_wrong_code(store):
    store.invite("pat@example.com")
    with pytest.raises(SignInError, match=users.BAD_INVITE):
        store.sign_up("pat@example.com", "Pat", PASSWORD, f"code{HALF}")
