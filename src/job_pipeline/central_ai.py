"""A signed-in person's AI from their profile in the portal, which every app there shares.

The portal's ai-profiles service keeps the keys. This app asks it for one person's, by the email
their sign-in verified, holds them in memory only, and fills in what they haven't connected here
themselves. An outage is never taken for an empty profile: that would hand the account to
the server's own AI (cli._ui_workspace).
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from http.client import HTTPException
from pathlib import Path
from threading import Lock, Thread
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from . import accounts
from .accounts import PREFERRED, PROVIDERS, Credential, CredentialError
from .service_tokens import PROFILE_TOKEN_VAR

URL_VAR = "AI_PROFILE_URL"
PAGE_VAR = "AI_PROFILE_PAGE"  # the portal's profile page, for the link in this app's Profile
TIMEOUT = 3  # seconds for the whole request
FRESH = 60  # seconds a profile is used without asking again
KEPT = 600  # seconds a profile is still used while the service can't be reached
RETRY = 10  # seconds after a failure before asking again: one page view asks several times
MAX_REPLY = 64 * 1024  # bytes
UNREACHABLE = "your AI profile can't be reached right now: try again in a few minutes"

log = logging.getLogger(__name__)


class ProfileUnreachable(CredentialError):
    """The person's profile can't be read, so whether they have AI there isn't known."""

    def __init__(self):
        super().__init__(UNREACHABLE)


@dataclass(frozen=True)
class Profile:
    """One person's AI: {provider id: key}, and the provider they prefer, if any."""

    keys: dict[str, str] = field(repr=False)
    preferred: str | None = None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # the token and the email go to the service alone


# No proxy either: the service is on the server's own network.
_opener = build_opener(ProxyHandler({}), _NoRedirect)


class Profiles:
    """The ai-profiles service, as this app may ask it."""

    def __init__(
        self,
        url: str,
        token: str,
        page: str = "",
        *,
        timeout: float = TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._url, self._token, self.page = f"{url.rstrip('/')}/v1/ai", token, page
        self._timeout, self._clock = timeout, clock
        self._turns: dict[str, Lock] = {}  # email -> held while their profile is read
        self._copies: dict[str, tuple[float, Profile]] = {}  # email -> when asked, the answer
        self._failed: dict[str, float] = {}  # email -> when asking last failed

    def of(self, email: str) -> Profile:
        """The person's profile, asked for at most once a minute. ProfileUnreachable when it
        can't be read and the last copy is over KEPT seconds old."""
        # One request at a time per person: a slow one that failed would otherwise undo the
        # answer a later one had just got.
        with self._turns.setdefault(email, Lock()):
            now = self._clock()
            asked, copy = self._copies.get(email, (0.0, None))
            if copy is not None and now - asked < FRESH:
                return copy
            failed = self._failed.get(email)
            if failed is None or now - failed >= RETRY:
                found = self._ask(email)
                if found is not None:
                    self._copies[email] = (now, found)
                    self._failed.pop(email, None)
                    return found
                self._failed[email] = self._clock()
            if copy is not None and self._clock() - asked <= KEPT:
                return copy
            self._copies.pop(email, None)
            raise ProfileUnreachable()

    def _ask(self, email: str) -> Profile | None:
        """The service's answer, or None for any failure or once the time is up. On a thread of
        its own: a socket's timeout starts again with every piece of a reply, and finding the
        service's address has none."""
        found: list[Profile | None] = []
        asking = Thread(target=lambda: found.append(self._request(email)), daemon=True)
        asking.start()
        asking.join(self._timeout)
        if asking.is_alive():
            log.warning("couldn't read an AI profile: no answer in %s seconds", self._timeout)
        return found[0] if found else None

    def _request(self, email: str) -> Profile | None:
        """The service's answer, or None for any failure, logged without what was sent or got."""
        try:
            request = Request(
                self._url,
                data=json.dumps({"email": email}).encode("ascii"),
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with _opener.open(request, timeout=self._timeout) as reply:
                if reply.status == 200:
                    return _parse(reply.read(MAX_REPLY))
                why = f"HTTP {reply.status}"
        except HTTPError as e:
            e.close()
            why = f"HTTP {e.code}"
        except (OSError, HTTPException, ValueError, RecursionError) as e:
            why = type(e).__name__  # not its text, which may hold the token or the reply
        log.warning("couldn't read an AI profile: %s", why)
        return None


def _parse(body: bytes) -> Profile:
    """The profile in a reply, without the entries that aren't a key this app can use.
    ValueError for a reply that isn't a profile at all."""
    data = json.loads(body)
    entries = data.get("connections") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError("not a profile")
    keys = {}
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("key"), str):
            continue
        for p in PROVIDERS.values():
            if (p.id, p.env) == (entry.get("provider"), entry.get("env")):
                if p.pattern.fullmatch(entry["key"]):
                    keys[p.id] = entry["key"]
    preferred = data.get("preferred")
    return Profile(keys, preferred if preferred in list(keys) else None)


def profiles(environ: Mapping[str, str] | None = None) -> Profiles | None:
    """The service from AI_PROFILE_URL and AI_PROFILE_TOKEN; None unless both are set."""
    env = os.environ if environ is None else environ
    url, token, page = ((env.get(v) or "").strip() for v in (URL_VAR, PROFILE_TOKEN_VAR, PAGE_VAR))
    if not url or not token:
        return None
    return Profiles(url, token, page if page.startswith(("https://", "http://")) else "")


class ProfileCredential(Credential):
    """One account's AI where the portal keeps profiles: what it connected here first, then its
    profile's. Only what it did here is ever written to its folder."""

    def __init__(self, profiles: Profiles, email: str, folder: Path, secret: str | None, **kw):
        super().__init__(folder, secret, **kw)
        self._profiles, self._email = profiles, email

    def available(self) -> bool:
        return True  # reading a profile needs no secret; saving a key here still does

    def _read(self) -> dict:
        here, lost = self._read_here()
        self._migrate_preferred(here)
        try:
            profile = self._profiles.of(self._email)
        except ProfileUnreachable:
            if lost is None and self._connected(here):
                return here
            raise
        if lost is not None and not profile.keys:
            raise lost
        data = profile.keys | here
        if profile.preferred and data.get(PREFERRED) not in self._connected(data):
            data[PREFERRED] = profile.preferred
        return data

    def _read_here(self) -> tuple[dict, CredentialError | None]:
        """What it connected here, or nothing and why that can't be read."""
        try:
            return self._read_local(), None
        except CredentialError as e:
            return {}, e

    def _worth_keeping(self, data: dict) -> bool:
        # a provider picked here may be the profile's, with no key here
        return bool(data.get(PREFERRED)) or super()._worth_keeping(data)

    def profile(self) -> dict:
        """The providers the profile supplies (not the ones a key here replaces), the portal's
        page for changing them ("" when not set), why it can't be read, or "", and why the keys
        saved here can't be ("unreadable"), or "": the profile's are used without them."""
        try:
            keys, error = self._profiles.of(self._email).keys, ""
        except ProfileUnreachable as e:
            keys, error = {}, str(e)
        here, lost = self._read_here()
        return {
            "providers": [p for p in PROVIDERS if p in keys and p not in here],
            "page": self._profiles.page,
            "error": error,
            "unreadable": str(lost or ""),
        }


def credential(
    folder: Path,
    email: str | None,
    profiles: Profiles | None,
    environ: Mapping[str, str] | None = None,
) -> Credential:
    """The account's Credential (accounts.credential), filled in from the profile of the person
    whose sign-in verified email. A service token has no email, and so no profile."""
    email = (email or "").strip().lower()
    if profiles is None or not email:
        return accounts.credential(folder, environ)
    return accounts.credential(folder, environ, partial(ProfileCredential, profiles, email))
