"""Cloudflare Access JWT verification.  This is deliberately the only Cloudflare-specific code."""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from urllib.request import urlopen

import jwt
from jwt import PyJWK

LOG = logging.getLogger(__name__)
HEADER = "Cf-Access-Jwt-Assertion"
JWKS_TTL = 3600
REFETCH_INTERVAL = 60


class AccessError(ValueError):
    """A request did not carry a valid, permitted Access assertion."""


@dataclass(frozen=True)
class Settings:
    team_domain: str
    audience: str
    emails: frozenset[str]
    service_tokens: frozenset[str]
    development_email: str | None

    @property
    def bypass(self) -> bool:
        return self.development_email is not None


def settings(environ: dict[str, str] | None = None) -> Settings:
    env = os.environ if environ is None else environ
    development = env.get("APP_ENV") == "development"
    dev_email = env.get("DEV_AUTH_EMAIL", "").strip().lower() if development else ""
    if dev_email:
        return Settings("", "", frozenset({dev_email}), frozenset(), dev_email)
    required = ("CF_ACCESS_TEAM_DOMAIN", "CF_ACCESS_AUD", "ALLOWED_EMAILS")
    missing = [name for name in required if not env.get(name, "").strip()]
    if missing:
        raise RuntimeError(
            "missing required Cloudflare Access configuration: " + ", ".join(missing)
        )
    return Settings(
        env["CF_ACCESS_TEAM_DOMAIN"].rstrip("/"),
        env["CF_ACCESS_AUD"].strip(),
        frozenset(x.strip().lower() for x in env["ALLOWED_EMAILS"].split(",") if x.strip()),
        frozenset(x.strip() for x in env.get("ALLOWED_SERVICE_TOKENS", "").split(",") if x.strip()),
        None,
    )


class Verifier:
    def __init__(self, config: Settings, fetch=None, now=None):
        self.config = config
        self.fetch = fetch or self._fetch
        self.now = now or time.monotonic
        self._keys: dict[str, object] = {}
        self._loaded = 0.0
        self._last_unknown_refetch = -REFETCH_INTERVAL

    def _fetch(self) -> dict:
        with urlopen(self.config.team_domain + "/cdn-cgi/access/certs", timeout=5) as response:  # noqa: S310
            return json.load(response)

    def _refresh(self, force: bool = False) -> None:
        now = self.now()
        if not force and self._keys and now - self._loaded < JWKS_TTL:
            return
        if force and now - self._last_unknown_refetch < REFETCH_INTERVAL:
            return
        try:
            data = self.fetch()
            self._keys = {item["kid"]: PyJWK.from_dict(item).key for item in data["keys"]}
            self._loaded = now
            if force:
                self._last_unknown_refetch = now
        except Exception as exc:  # no token data is ever logged
            raise AccessError("could not fetch signing keys") from exc

    def verify(self, token: str) -> dict:
        if self.config.bypass:
            return {"email": self.config.development_email, "sub": "development"}
        try:
            kid = jwt.get_unverified_header(token).get("kid")
        except jwt.PyJWTError as exc:
            raise AccessError("bad token") from exc
        self._refresh()
        if kid not in self._keys:
            self._refresh(force=True)
        key = self._keys.get(kid)
        if key is None:
            raise AccessError("unknown signing key")
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self.config.audience,
                issuer=self.config.team_domain,
                leeway=60,
                options={"require": ["exp", "iat"]},
            )
        except jwt.PyJWTError as exc:
            raise AccessError("invalid assertion") from exc
        email = claims.get("email")
        if isinstance(email, str) and email.lower() in self.config.emails:
            return {"email": email, "sub": claims.get("sub", "")}
        common_name = claims.get("common_name")
        if isinstance(common_name, str) and common_name in self.config.service_tokens:
            return {"common_name": common_name, "sub": claims.get("sub", "")}
        raise AccessError("identity is not allowed")
