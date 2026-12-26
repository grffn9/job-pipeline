"""The page's own sign-in (`AUTH_PROVIDER=app`): accounts with an email and a password.

Each account's email is the same identity Cloudflare Access gives, so an email that signs in
here works on the same `profiles/<key>/` folder (accounts.own_paths) it always had. The store is
one SQLite file, `users.db` in the profiles folder, holding only what signing in needs:

- users: each account's email, name, password hash (scrypt, salted), whether the owner turned
  it off, whether its email is verified, and when it was made and last signed in;
- sessions: a SHA-256 of each signed-in browser's cookie token and when it expires;
- codes: a SHA-256 of each invite code (to make an account), reset code (to set a new password)
  and verify code, one of each kind per email. A code the server mailed is a kind of its own
  (MAILED_*), since only its use shows that the person reads that mailbox: it verifies the email;
- failures: failed sign-ins per email, so a guesser waits after MAX_FAILURES.

An account whose email isn't verified (every one made before this, or with a code the owner
handed over) works the same, except that nobody can have a reset link mailed to it.

Some limits live in this process's memory instead (`AddressLimit`, `MailLimit`, `HASH_SLOTS`):
each account asks for at most MAX_MAILS emails per MAIL_WINDOW, each client
address gets MAX_ADDRESS_TRIES sign-in, sign-up and reset tries per ADDRESS_WINDOW, whatever
emails it tries, and at most HASH_SLOTS scrypt hashes run at once across all requests, so a
flood can't use up the server's memory. A restart forgets the first, which only gives a guesser
one more window.

Nothing secret is stored in the clear: a stolen file gives no session, code or password.
Making an account needs an invite code for that email; the owner
(OWNER_EMAIL) makes their own account with the setup code the server prints at start, or,
running locally, without one. The owner alone sees the others and invites, resets, turns off
and removes them; removing a sign-in leaves the account's files, which `remove-account` deletes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

FILE = "users.db"
COOKIE = "jp_session"
SESSION_SECONDS = 30 * 24 * 3600  # a browser stays signed in for 30 days
CODE_SECONDS = 7 * 24 * 3600  # an invite or reset code works for a week
MAX_FAILURES = 5  # failed sign-ins per email ...
FAILURE_WINDOW = 15 * 60  # ... in this many seconds, then it waits out the rest of them
MAX_ADDRESS_TRIES = 20  # sign-in, sign-up and reset tries per client address ...
ADDRESS_WINDOW = 15 * 60  # ... in this many seconds, whatever emails they name
MAX_ADDRESSES = 10_000  # client addresses remembered at once (the oldest go first)
HASH_SLOTS = 2  # scrypt hashes running at once across every request ...
HASH_WAIT = 10.0  # ... and how long one waits for a slot before the server says it's busy
MIN_PASSWORD, MAX_PASSWORD = 10, 200
MAX_NAME = 100
MAX_EMAIL = 254
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_HALF = re.compile(r"[\ud800-\udfff]")  # half an emoji, which can't be saved or hashed
# scrypt's cost: 16 MB and about 50 ms a hash, OWASP's minimum for it.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 1
INVITE, RESET, VERIFY = "invite", "reset", "verify"
MAILED_INVITE, MAILED_RESET = "mailed-invite", "mailed-reset"  # the server emailed it
INVITES, RESETS = (INVITE, MAILED_INVITE), (RESET, MAILED_RESET)
FORGOT_SECONDS = 3600  # a reset link the sign-in page mailed works for an hour
VERIFY_SECONDS = 24 * 3600  # and a verification link for a day
MAX_MAILS = 3  # emails one account can have itself sent ...
MAIL_WINDOW = 3600  # ... in this many seconds

BAD_SIGN_IN = "That email and password don't match an account."
BAD_INVITE = (
    "That invite code isn't right for this email, or it has expired: ask the owner for a new one."
)
BAD_RESET = (
    "That reset code isn't right for this email, or it has expired: ask the owner for a new one."
)
BAD_VERIFY = "That verification link isn't this account's, or it has expired: ask for a new one."


PROVIDER_VAR = "AUTH_PROVIDER"  # app: accounts of the server's own; cloudflare: Cloudflare Access
SIGN_UP_VAR = "SIGN_UP"  # invite is the only supported setting
APP, CLOUDFLARE = "app", "cloudflare"


def provider(environ: Mapping[str, str] | None = None) -> str:
    """Who signs people in to `job-pipeline ui`: "app" (this module) or "cloudflare" (Cloudflare
    Access). Unset: the server's own accounts on this computer (APP_ENV=development), and
    Cloudflare Access anywhere else, as before there was a choice. RuntimeError for another
    value."""
    env = os.environ if environ is None else environ
    value = (env.get(PROVIDER_VAR) or "").strip().lower()
    if not value:
        return APP if env.get("APP_ENV") == "development" else CLOUDFLARE
    if value not in (APP, CLOUDFLARE):
        raise RuntimeError(f"{PROVIDER_VAR} must be {APP} or {CLOUDFLARE}, not {value!r}")
    return value


def open_sign_up(environ: Mapping[str, str] | None = None) -> bool:
    """Reject obsolete settings that would allow registration without an invite."""
    env = os.environ if environ is None else environ
    value = (env.get(SIGN_UP_VAR) or "invite").strip().lower()
    if value != "invite":
        raise RuntimeError(f"{SIGN_UP_VAR} must be invite, not {value!r}")
    return False


class SignInError(ValueError):
    """What the person typed can't sign in or make an account; its text is for them to read."""


class TryLater(SignInError):
    """Refused for now, whatever was typed: seconds is how long until a try may go ahead."""

    def __init__(self, message: str, seconds: float):
        super().__init__(message)
        self.seconds = max(1, math.ceil(seconds))


class TooManyTries(TryLater):
    """Too many tries for one email or from one client address."""


class ServerBusy(TryLater):
    """Every password-hashing slot stayed taken for HASH_WAIT seconds."""


def _wait(seconds: float) -> str:
    minutes = max(1, math.ceil(seconds / 60))
    return f"wait {minutes} minute{'s' if minutes != 1 else ''} and try again."


# At most HASH_SLOTS scrypt hashes at once (16 MB each), however many requests ask.
_HASHES = threading.BoundedSemaphore(HASH_SLOTS)


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    """hashlib.scrypt in one of the HASH_SLOTS; ServerBusy when none frees up in HASH_WAIT."""
    if not _HASHES.acquire(timeout=HASH_WAIT):
        raise ServerBusy(f"The server is busy signing other people in: {_wait(60)}", 60)
    try:
        return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=dklen)
    finally:
        _HASHES.release()


def hash_password(password: str) -> str:
    """The password's salted scrypt hash, with its cost, as one string to store."""
    salt = os.urandom(16)
    digest = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P, 32)
    parts = ("scrypt", str(SCRYPT_N), str(SCRYPT_R), str(SCRYPT_P), _b64(salt), _b64(digest))
    return "$".join(parts)


def check_password(password: str, stored: str) -> bool:
    """Whether password is the one stored was made from (False for anything unreadable).
    ServerBusy when no hashing slot frees up."""
    try:
        kind, n, r, p, salt, digest = stored.split("$")
        want, salt_bytes, cost = (
            base64.urlsafe_b64decode(digest),
            base64.urlsafe_b64decode(salt),
            (int(n), int(r), int(p)),
        )
    except (ValueError, TypeError):
        return False
    if kind != "scrypt":
        return False
    try:
        got = _scrypt(password, salt_bytes, *cost, len(want))
    except ServerBusy:
        raise
    except (ValueError, TypeError):  # a cost scrypt refuses
        return False
    return hmac.compare_digest(got, want)


def address_key(address: str) -> str:
    """The client a sign-in try counts against: its IPv4 address, or its IPv6 /64 (one home or
    phone often has a whole /64), or the text itself when it isn't an address."""
    text = (address or "").strip()
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return text[:64] or "unknown"
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.IPv6Network((int(ip) >> 64 << 64, 64)))
    return str(ip)


class AddressLimit:
    """Sign-in, sign-up and reset tries per client address (address_key), in this process's
    memory: MAX_ADDRESS_TRIES in any ADDRESS_WINDOW, counting every try, right or wrong, since
    each costs a password hash; a refused try doesn't count. At most MAX_ADDRESSES are kept."""

    REFUSAL = "Too many sign-in tries from your network"
    _key = staticmethod(address_key)

    def __init__(
        self,
        tries: int = MAX_ADDRESS_TRIES,
        window: float = ADDRESS_WINDOW,
        now: Callable[[], float] = time.time,
        most: int = MAX_ADDRESSES,
    ):
        self.tries, self.window, self.now, self.most = tries, window, now, most
        self._seen: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def attempt(self, address: str) -> None:
        """Count a try from address; TooManyTries, counting nothing, when it has had its
        MAX_ADDRESS_TRIES in the last window."""
        key = self._key(address)
        with self._lock:
            now = self.now()
            times = self._seen.get(key)
            wait = times[0] + self.window - now if times and len(times) == self.tries else 0
            if wait > 0:
                raise TooManyTries(f"{self.REFUSAL}: {_wait(wait)}", wait)
            if times is None:
                self._make_room(now)
                times = self._seen[key] = deque(maxlen=self.tries)
            times.append(now)

    def _make_room(self, now: float) -> None:
        if len(self._seen) < self.most:
            return
        since = now - self.window
        for key in [k for k, t in self._seen.items() if t[-1] <= since]:
            del self._seen[key]
        while len(self._seen) >= self.most:  # all recent: forget the longest-known
            del self._seen[next(iter(self._seen))]


class MailLimit(AddressLimit):
    """The same count, for the emails one account has itself sent (by its email)."""

    REFUSAL = "Too many emails to this address"
    _key = staticmethod(str)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii")


def _digest(secret: str) -> str:
    # surrogatepass: half an emoji in a code sent to us makes a wrong code, not an error
    return hashlib.sha256(secret.encode("utf-8", "surrogatepass")).hexdigest()


def _when(t: float | None) -> str:
    return datetime.fromtimestamp(t, tz=UTC).isoformat(timespec="minutes") if t else ""


def normal_email(email) -> str:
    """The email as accounts are keyed by it: trimmed and in lower case. SignInError for one
    that isn't an email."""
    value = email.strip().lower() if isinstance(email, str) else ""
    if not value or len(value) > MAX_EMAIL or not EMAIL_RE.fullmatch(value) or _HALF.search(value):
        raise SignInError("Enter your email address, like you@example.com.")
    return value


def _name(name) -> str:
    value = " ".join(name.split()) if isinstance(name, str) else ""
    if not value:
        raise SignInError("Enter your name.")
    if len(value) > MAX_NAME:
        raise SignInError(f"Your name can be at most {MAX_NAME} characters.")
    if _HALF.search(value):
        raise SignInError("Your name has a character that can't be saved: type it again.")
    return value


def _password(password) -> str:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        raise SignInError(f"Choose a password of at least {MIN_PASSWORD} characters.")
    if len(password) > MAX_PASSWORD:
        raise SignInError(f"A password can be at most {MAX_PASSWORD} characters.")
    if _HALF.search(password):
        raise SignInError("That password has a character that can't be used: choose another.")
    return password


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    email TEXT PRIMARY KEY, name TEXT NOT NULL, password TEXT NOT NULL,
    disabled INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, last_sign_in REAL,
    verified INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY, email TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS codes (
    email TEXT NOT NULL, kind TEXT NOT NULL, code TEXT NOT NULL,
    created REAL NOT NULL, expires REAL NOT NULL, PRIMARY KEY (email, kind)
);
CREATE TABLE IF NOT EXISTS failures (email TEXT NOT NULL, at REAL NOT NULL);
"""


class UserStore:
    """The accounts that sign in to the page, in one SQLite file (see the module's notes)."""

    def __init__(
        self,
        path: Path,
        owner: str,
        open_sign_up: bool = False,
        now: Callable[[], float] = time.time,
    ):
        self.path = Path(path)
        self.owner = owner.strip().lower()
        if open_sign_up:
            raise ValueError("Registration requires an invite code")
        self.open_sign_up = False
        self.now = now
        self._lock = threading.Lock()
        self._dummy = hash_password(secrets.token_urlsafe(16))  # an unknown email's check
        # tries per client address, which the server counts before each sign-in, sign-up
        # and reset (in memory: see the module's notes)
        self.addresses = AddressLimit(now=now)
        self._mails = MailLimit(MAX_MAILS, MAIL_WINDOW, now)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new = not self.path.exists()
        with self._db() as db:
            db.executescript(SCHEMA)
            if "verified" not in {c["name"] for c in db.execute("PRAGMA table_info(users)")}:
                db.execute("ALTER TABLE users ADD COLUMN verified INTEGER NOT NULL DEFAULT 0")
        if new and os.name == "posix":
            os.chmod(self.path, 0o600)  # the server's own account only

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def _run(self, work: Callable[[sqlite3.Connection], object]):
        """work(db) in one transaction, one request at a time."""
        with self._lock:
            db = self._db()
            try:
                with db:
                    return work(db)
            finally:
                db.close()

    def _user(self, db, email: str) -> dict:
        row = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        return dict(row) if row else {}

    def _public(self, row: dict) -> dict:
        return {"email": row["email"], "name": row["name"], "owner": row["email"] == self.owner}

    # --- signing in and out ---

    def _check_failures(self, db, email: str) -> None:
        since = self.now() - FAILURE_WINDOW
        rows = db.execute(
            "SELECT at FROM failures WHERE email = ? AND at > ? ORDER BY at", (email, since)
        ).fetchall()
        if len(rows) >= MAX_FAILURES:
            wait = rows[-MAX_FAILURES]["at"] + FAILURE_WINDOW - self.now()
            raise TooManyTries(f"Too many tries for this email: {_wait(wait)}", wait)

    def _fail(self, email: str, message: str):
        """Record a failed try for email, then refuse it with message."""

        def record(db):
            db.execute("DELETE FROM failures WHERE at <= ?", (self.now() - FAILURE_WINDOW,))
            db.execute("INSERT INTO failures VALUES (?, ?)", (email, self.now()))

        self._run(record)
        raise SignInError(message)

    def sign_in(self, email, password) -> str:
        """A new session token for the account, which the browser keeps as its cookie.
        SignInError with the same answer for an unknown email and a wrong password."""
        try:
            email = normal_email(email)
        except SignInError:
            raise SignInError(BAD_SIGN_IN) from None
        password = password if isinstance(password, str) else ""
        row = self._run(lambda db: self._check_failures(db, email) or self._user(db, email))
        if not check_password(password[:MAX_PASSWORD], row.get("password") or self._dummy):
            self._fail(email, BAD_SIGN_IN)
        if row["disabled"]:
            raise SignInError("This account has been turned off: ask the server's owner.")
        return self._run(lambda db: self._new_session(db, email))

    def _new_session(self, db, email: str) -> str:
        now = self.now()
        token = secrets.token_urlsafe(32)
        db.execute("DELETE FROM sessions WHERE expires <= ?", (now,))
        db.execute("DELETE FROM failures WHERE email = ?", (email,))
        db.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?)",
            (_digest(token), email, now, now + SESSION_SECONDS),
        )
        db.execute("UPDATE users SET last_sign_in = ? WHERE email = ?", (now, email))
        return token

    def session(self, token) -> dict | None:
        """The signed-in account a cookie token stands for ({email, name, owner}), or None
        for a missing, unknown or expired one, or an account turned off since."""
        if not isinstance(token, str) or not token:
            return None

        def find(db):
            return db.execute(
                "SELECT u.* FROM sessions s JOIN users u ON u.email = s.email "
                "WHERE s.token = ? AND s.expires > ? AND u.disabled = 0",
                (_digest(token), self.now()),
            ).fetchone()

        row = self._run(find)
        return self._public(dict(row)) if row else None

    def sign_out(self, token) -> None:
        if isinstance(token, str) and token:
            self._run(
                lambda db: db.execute("DELETE FROM sessions WHERE token = ?", (_digest(token),))
            )

    # --- making an account ---

    def _take_code(self, db, email: str, kinds: tuple[str, ...], code) -> str:
        """Which of these kinds of email's unexpired codes code is, used up; "" for none."""
        given = _digest(code.strip()) if isinstance(code, str) and code.strip() else ""
        rows = db.execute(
            "SELECT kind, code FROM codes WHERE email = ? AND expires > ?", (email, self.now())
        ).fetchall()
        for row in rows:
            if row["kind"] in kinds and given and hmac.compare_digest(row["code"], given):
                self._drop_codes(db, email, (row["kind"],))
                return row["kind"]
        return ""

    def _drop_codes(self, db, email: str, kinds: tuple[str, ...]) -> None:
        for kind in kinds:
            db.execute("DELETE FROM codes WHERE email = ? AND kind = ?", (email, kind))

    def sign_up(self, email, name, password, code=None, owner_without_code: bool = False) -> dict:
        """Make an account: {email, name, owner}. It needs email's invite code unless this
        is the owner's account and owner_without_code is set (running locally)."""
        email, name, password = normal_email(email), _name(name), _password(password)
        free = owner_without_code and email == self.owner
        hashed = hash_password(password)

        def make(db):
            self._check_failures(db, email)
            taken = self._take_code(db, email, INVITES, code)
            if not free and not taken:
                return BAD_INVITE
            if self._user(db, email):
                return "This email already has an account: sign in instead."
            db.execute(
                "INSERT INTO users (email, name, password, created, verified) "
                "VALUES (?, ?, ?, ?, ?)",
                (email, name, hashed, self.now(), int(taken == MAILED_INVITE)),
            )
            return ""

        if problem := self._run(make):
            if problem == BAD_INVITE:
                self._fail(email, problem)
            raise SignInError(problem)
        return {"email": email, "name": name, "owner": email == self.owner}

    def _new_code(
        self, email: str, kind: str, replaces: tuple[str, ...] = (), seconds: float = CODE_SECONDS
    ) -> str:
        """A new code of this kind for email, in place of its earlier one and of the kinds it
        replaces."""
        code = secrets.token_urlsafe(12)
        now = self.now()

        def save(db):
            self._drop_codes(db, email, replaces)
            db.execute(
                "INSERT OR REPLACE INTO codes VALUES (?, ?, ?, ?, ?)",
                (email, kind, _digest(code), now, now + seconds),
            )

        self._run(save)
        return code

    def invite(self, email, mailed: bool = False) -> str:
        """A new invite code for email to make its account with (any earlier one stops
        working); mailed: the server emails it, so using it verifies the email. SignInError for
        an email that already has an account."""
        email = normal_email(email)
        if self._run(lambda db: self._user(db, email)):
            raise SignInError(f"{email} already has an account.")
        return self._new_code(email, MAILED_INVITE if mailed else INVITE, INVITES)

    def cancel_invite(self, email) -> None:
        email = normal_email(email)
        self._run(lambda db: self._drop_codes(db, email, INVITES))

    def owner_setup_code(self) -> str | None:
        """A new invite code for the owner's own account while it has none (the server
        prints it at start), else None."""
        if self._run(lambda db: self._user(db, self.owner)):
            return None
        return self._new_code(self.owner, INVITE)

    # --- passwords ---

    def _set_password(self, db, email: str, hashed: str, keep: str | None = None) -> None:
        db.execute("UPDATE users SET password = ? WHERE email = ?", (hashed, email))
        db.execute(
            "DELETE FROM sessions WHERE email = ? AND token != ?",
            (email, _digest(keep) if keep else ""),
        )
        db.execute("DELETE FROM failures WHERE email = ?", (email,))
        self._drop_codes(db, email, RESETS)

    def change_password(self, email: str, current, new, keep: str | None = None) -> None:
        """Set a signed-in account's new password, given its current one; every session but
        keep (the browser that asked) signs out."""
        new = _password(new)
        row = self._run(lambda db: self._user(db, email))
        current = current if isinstance(current, str) else ""
        if not row or not check_password(current[:MAX_PASSWORD], row["password"]):
            raise SignInError("That isn't your current password.")
        hashed = hash_password(new)
        self._run(lambda db: self._set_password(db, email, hashed, keep))

    def reset_code(self, email, mailed: bool = False) -> str:
        """A new code for an existing account to set a new password with, which the owner hands
        over when someone forgets theirs (mailed: which the server emails them)."""
        email = normal_email(email)
        if not self._run(lambda db: self._user(db, email)):
            raise SignInError(f"There is no account for {email}.")
        return self._new_code(email, MAILED_RESET if mailed else RESET, RESETS)

    def forgotten(self, email) -> str | None:
        """A reset code to mail to someone who says on the sign-in page that they forgot their
        password, or None when nothing may be sent: no account, one that is turned off or whose
        email isn't verified, or one mailed too often lately. The page never says which. A code
        the owner handed over keeps working, so nobody else can cancel it by asking."""
        email = normal_email(email)
        row = self._run(lambda db: self._user(db, email))
        if not row or row["disabled"] or not row["verified"]:
            return None
        try:
            self._mails.attempt(email)
        except TooManyTries:
            return None
        return self._new_code(email, MAILED_RESET, seconds=FORGOT_SECONDS)

    def reset_password(self, email, code, new) -> None:
        """Set a new password with a reset code; every session of the account signs out."""
        email, new = normal_email(email), _password(new)
        hashed = hash_password(new)

        def reset(db):
            self._check_failures(db, email)
            taken = self._user(db, email) and self._take_code(db, email, RESETS, code)
            if not taken:
                return False
            self._set_password(db, email, hashed)
            if taken == MAILED_RESET:
                self._set_verified(db, email)
            return True

        if not self._run(reset):
            self._fail(email, BAD_RESET)

    # --- verifying an email ---

    def _set_verified(self, db, email: str) -> None:
        db.execute("UPDATE users SET verified = 1 WHERE email = ?", (email,))

    def verified(self, email: str) -> bool:
        """Whether email's account has shown that it reads that mailbox."""
        return bool(self._run(lambda db: self._user(db, email)).get("verified"))

    def verification_code(self, email: str) -> str:
        """A new code to mail to a signed-in account, which verifies its email. TooManyTries
        when it was mailed too often lately."""
        self._mails.attempt(email)
        return self._new_code(email, VERIFY, seconds=VERIFY_SECONDS)

    def verify(self, email: str, code) -> None:
        """Verify a signed-in account's email with the code mailed there."""

        def check(db):
            taken = self._take_code(db, email, (VERIFY,), code)
            if taken:
                self._set_verified(db, email)
            return taken

        if not self._run(check):
            raise SignInError(BAD_VERIFY)

    # --- the owner's view of everyone ---

    def listing(self) -> dict:
        """Every account (the owner first, then oldest first) and unused invites for the
        owner's People page."""

        def read(db):
            rows = db.execute("SELECT * FROM users ORDER BY created, email").fetchall()
            invites = db.execute(
                "SELECT email, expires FROM codes WHERE kind IN (?, ?) AND expires > ? "
                "ORDER BY created, email",
                (*INVITES, self.now()),
            ).fetchall()
            return [dict(r) for r in rows], [dict(i) for i in invites]

        rows, invites = self._run(read)
        rows.sort(key=lambda r: r["email"] != self.owner)
        return {
            "users": [
                self._public(r)
                | {
                    "disabled": bool(r["disabled"]),
                    "created": _when(r["created"]),
                    "last_sign_in": _when(r["last_sign_in"]),
                }
                for r in rows
            ],
            "invites": [{"email": i["email"], "expires": _when(i["expires"])} for i in invites],
            "open_sign_up": self.open_sign_up,
        }

    def signs_in(self, email) -> bool | None:
        """Whether email's account may sign in now (True), is turned off (False), or has no
        sign-in here (None)."""
        email = normal_email(email)
        row = self._run(lambda db: self._user(db, email))
        return None if not row else not row["disabled"]

    def _not_owner(self, email: str, what: str) -> str:
        email = normal_email(email)
        if email == self.owner:
            raise SignInError(f"The owner's own account can't be {what}.")
        return email

    def set_disabled(self, email, disabled: bool) -> None:
        """Turn an account's sign-in off (its sessions end) or back on."""
        email = self._not_owner(email, "turned off")

        def change(db):
            if not self._user(db, email):
                return False
            db.execute("UPDATE users SET disabled = ? WHERE email = ?", (int(disabled), email))
            if disabled:
                db.execute("DELETE FROM sessions WHERE email = ?", (email,))
            return True

        if not self._run(change):
            raise SignInError(f"There is no account for {email}.")

    def remove(self, email) -> None:
        """Delete an account's sign-in, sessions and codes; its files stay where they are."""
        email = self._not_owner(email, "removed")

        def delete(db):
            for table in ("users", "sessions", "codes", "failures"):
                db.execute(f"DELETE FROM {table} WHERE email = ?", (email,))  # noqa: S608

        self._run(delete)
