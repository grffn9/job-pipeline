"""The page's own sign-in (auth.users): accounts with passwords, sessions, invite and reset
codes, and who may manage the others. Every store lives in tmp_path."""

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
    with pytest.raises(SignInError, match="Too many"):
        store.sign_in(OWNER, PASSWORD)  # even the right one, for now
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
