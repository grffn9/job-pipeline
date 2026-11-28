"""Who is signed in to `job-pipeline ui`, where their files are, and whether they may use the
server's AI login.

Every Cloudflare Access email (or service token) is an account with its own folder under the
profiles folder, `profiles/<key>/`: its job database, prefs, setup survey, application packets,
applicant profile, browser profile and run logs. Every account is the same: nothing in one
account's folder is read for another, and none of them uses the server's own --db or packets.
`job-pipeline import-account` copies those into one account once (import_files), and the
command line's --account works on an account that is already there (existing); each folder's
account.json names whose it is, so `job-pipeline accounts` can list them (listing).

Each account brings its own AI: it connects Anthropic, OpenRouter (by signing in, or a key),
OpenAI or Gemini in its Profile (Credential, PROVIDERS). The keys are encrypted with the server's
JOB_PIPELINE_SECRET_KEY in the account's folder, and that account's runs then use them and none
of the server's AI logins. The server's own CLI login (claude or copilot) is spent only for its
owner (OWNER_EMAIL), or for the accounts AI_ALLOWED_EMAILS lists ("*": everyone signed in).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from cryptography.fernet import Fernet, InvalidToken

from . import http  # noqa: F401  (verifies TLS with the OS trust store, as every fetch here does)
from .db import DBError, JobDB
from .llm import API_KEY_VARS, NO_CAP, OPENROUTER_ANTHROPIC_URL, OWN_CAP_VAR, OWN_KEY_VAR

AI_VAR = "AI_ALLOWED_EMAILS"
EVERYONE = "*"
ACCOUNT_FILE = "account.json"  # in each account's folder: {"identity": its email or token name}
SECRET_VAR = "JOB_PIPELINE_SECRET_KEY"  # the Fernet key own AI keys are encrypted with
CREDENTIAL_FILE = "ai-keys.enc"  # {provider id: key}, encrypted
LEGACY_CREDENTIAL_FILE = "ai-key.enc"  # one Anthropic key, as accounts kept it before
CAP_FILE = "ai-cap.json"  # the monthly cap the account set on its own key, beside the key file
MAX_CAP = 100_000  # USD a month: past this, a typo rather than a budget
# A saved key is checked with one request that bills no tokens: listing Anthropic's models.
KEY_CHECK_URL = "https://api.anthropic.com/v1/models?limit=1"
KEY_CHECK_TIMEOUT = 10  # seconds
ANTHROPIC_VERSION = "2023-06-01"
KEY_VAR = "ANTHROPIC_API_KEY"  # what an account's own key is, for its runs
# The server's AI sign-ins, blanked in a run on an account's own key. Blank, not removed: a run
# loads .env without overriding what is set, so a removed one would come back.
SERVER_AI_VARS = (*API_KEY_VARS, "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN")
API_KEY_RE = re.compile(r"sk-ant-(?!oat)[A-Za-z0-9_-]{20,500}")


class AccountError(Exception):
    """A signed-in identity with neither an email nor a service token name, or an import that
    would overwrite an account's own files."""


def identity(user: Mapping) -> str:
    """The account's name: its email in lower case, else its service token's common name."""
    email = user.get("email")
    if isinstance(email, str) and email.strip():
        return email.strip().lower()
    name = user.get("common_name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    raise AccountError("the signed-in identity has no email or service token name")


def key(user: Mapping) -> str:
    """The account's folder name: a hash, so an email never becomes a path."""
    return hashlib.sha256(identity(user).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Paths:
    """One account's files."""

    folder: Path  # profiles/<key>/
    db: Path
    prefs: Path
    applications: Path
    onboarding: Path
    resume: Path  # its own resume sources, which win over its survey's uploads when present
    applicant: Path
    browser_profile: Path
    runs: Path
    identity: str = ""  # whose folder it is; "" when not known

    def environ(self) -> dict[str, str]:
        """The settings a `job-pipeline` run for this account gets, so it reads and writes
        this account's files and nobody else's."""
        return {
            "JOB_PIPELINE_DB": str(self.db),
            "JOB_PIPELINE_PREFS": str(self.prefs),
            "JOB_PIPELINE_APPLICATIONS": str(self.applications),
            "JOB_PIPELINE_APPLICANT": str(self.applicant),
            "JOB_PIPELINE_BROWSER_PROFILE": str(self.browser_profile),
            "JOB_PIPELINE_RUNS": str(self.runs),
            "JOB_PIPELINE_RESUME_DIR": str(self.resume),
            "JOB_PIPELINE_ONBOARDING": str(self.onboarding),
        }

    def prepare(self) -> None:
        """Make the account's folder, and an empty prefs file (the defaults) the first time,
        so its runs can be pointed at one."""
        self.folder.mkdir(parents=True, exist_ok=True)
        if not self.prefs.exists():
            self.prefs.write_text("", encoding="utf-8")
        self.record()

    def record(self) -> None:
        """Write account.json, naming whose folder this is, if the folder has none yet."""
        info = self.folder / ACCOUNT_FILE
        if self.identity and self.folder.is_dir() and not info.exists():
            text = json.dumps({"identity": self.identity}, ensure_ascii=False) + "\n"
            info.write_text(text, encoding="utf-8")


def own_paths(profiles: Path, user: Mapping) -> Paths:
    """An account's files, all in its own folder under profiles."""
    folder = Path(profiles) / key(user)
    return Paths(
        folder=folder,
        db=folder / "jobs.db",
        prefs=folder / "prefs.yaml",
        applications=folder / "applications",
        onboarding=folder / "onboarding",
        resume=folder / "resume",
        applicant=folder / "applicant.yaml",
        browser_profile=folder / "browser-profile",
        runs=folder / "runs",
        identity=identity(user),
    )


def user_for(name: str) -> dict[str, str]:
    """The signed-in identity a typed account name stands for: an email, else a service
    token's common name."""
    name = name.strip()
    return {"email": name} if "@" in name else {"common_name": name}


def existing(profiles: Path, name: str) -> Paths:
    """The files of the account that signs in as name (an email or service token name), which
    must already have its folder: AccountError, with nothing made, for one that doesn't."""
    if not name.strip():
        raise AccountError("give the account's sign-in email")
    paths = own_paths(profiles, user_for(name))
    if not paths.folder.is_dir():
        raise AccountError(
            f"No account for {paths.identity} in {Path(profiles)}: it gets one when it first "
            "signs in to `job-pipeline ui` (`job-pipeline accounts` lists them)"
        )
    paths.record()  # a folder from before account.json: name it now
    return paths


@dataclass(frozen=True)
class Summary:
    """One account folder, as `job-pipeline accounts` lists it."""

    folder: Path
    identity: str  # "" when its account.json is missing or unreadable
    jobs: int | None  # None: no database, or one that can't be read
    last_active: datetime | None  # the newest file in it; None: it has none


def _recorded(folder: Path) -> str:
    try:
        data = json.loads((folder / ACCOUNT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    name = data.get("identity") if isinstance(data, dict) else None
    return name.strip() if isinstance(name, str) else ""


def _last_active(folder: Path) -> datetime | None:
    """When a file in the folder last changed, leaving out the browser profile, which the
    browser writes to on its own."""
    newest = None
    skip = folder / "browser-profile"
    for path in folder.rglob("*"):
        if path == skip or skip in path.parents or not path.is_file():
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        newest = mtime if newest is None else max(newest, mtime)
    return None if newest is None else datetime.fromtimestamp(newest)


def listing(profiles: Path) -> list[Summary]:
    """Every account folder under profiles, the most recently active first."""
    profiles = Path(profiles)
    if not profiles.is_dir():
        return []
    rows = []
    for folder in sorted(p for p in profiles.iterdir() if p.is_dir()):
        db = folder / "jobs.db"
        try:
            jobs = _job_count(db) if db.is_file() else None
        except (DBError, sqlite3.Error):
            jobs = None
        rows.append(Summary(folder, _recorded(folder), jobs, _last_active(folder)))
    return sorted(rows, key=lambda r: r.last_active or datetime.min, reverse=True)


@dataclass(frozen=True)
class Policy:
    ai_users: frozenset[str] | None  # who may use the server's AI login; None: everyone

    def may_use_ai(self, user: Mapping, own_key: bool = False) -> bool:
        """Whether this account may use AI: on its own key, or on the server's login."""
        if own_key or self.ai_users is None:
            return True
        try:
            return identity(user) in self.ai_users
        except AccountError:
            return False


def policy(
    environ: Mapping[str, str] | None = None, development_email: str | None = None
) -> Policy:
    """Who may use the server's AI login: AI_ALLOWED_EMAILS, comma-separated, or "*" for
    everyone signed in. Unset: the server's owner alone (OWNER_EMAIL) and, locally, the
    development bypass's own user; everyone else brings their own AI (Credential)."""
    env = os.environ if environ is None else environ
    listed = (env.get(AI_VAR) or "").strip()
    if listed == EVERYONE:
        return Policy(None)
    if listed:
        return Policy(frozenset(e.strip().lower() for e in listed.split(",") if e.strip()))
    alone = {e.strip().lower() for e in (env.get(OWNER_VAR), development_email) if e and e.strip()}
    return Policy(frozenset(alone))


# --- an account's own AI: the providers it may connect, and their keys ---


@dataclass(frozen=True)
class Provider:
    """An AI provider an account may connect, how its key looks and is checked, and what it
    opens in this app."""

    id: str
    label: str
    env: str  # the variable its key is, for runs and the model list's apiKeyEnv
    pattern: re.Pattern[str]
    key_url: str  # where the person makes a key
    check_url: str  # a request that bills no tokens, to check a key with
    auth: str  # the header the key goes in: "x-api-key", "x-goog-api-key" or "bearer"
    refused: tuple[int, ...] = (401, 403)  # check statuses that mean the key is refused
    placeholder: str = ""
    agent: bool = False  # signs in the Claude Code agent that builds packets
    web: bool = False  # has models that search the web (company suggestions, site scans)
    oauth: bool = False  # connects by signing in, as well as by a pasted key
    note: str = ""


OPENROUTER_AUTH_URL = "https://openrouter.ai/auth"
OPENROUTER_KEYS_URL = "https://openrouter.ai/api/v1/auth/keys"
ANTHROPIC = "anthropic"
OPENROUTER = "openrouter"
PROVIDERS: dict[str, Provider] = {
    p.id: p
    for p in (
        Provider(
            ANTHROPIC, "Anthropic", "ANTHROPIC_API_KEY", API_KEY_RE,
            "https://console.anthropic.com/settings/keys", KEY_CHECK_URL, "x-api-key",
            placeholder="sk-ant-…", agent=True, web=True,
            note="Claude models. A Claude Pro or Max sign-in token won't work: use an API key.",
        ),
        Provider(
            OPENROUTER, "OpenRouter", "OPENROUTER_API_KEY",
            re.compile(r"sk-or-[A-Za-z0-9_-]{20,500}"), "https://openrouter.ai/settings/keys",
            "https://openrouter.ai/api/v1/key", "bearer", placeholder="sk-or-…", agent=True,
            web=True, oauth=True,
            note="One account for Claude, GPT, Gemini and more, billed to your OpenRouter credit.",
        ),
        Provider(
            "openai", "OpenAI", "OPENAI_API_KEY",
            re.compile(r"sk-(?!ant-|or-)[A-Za-z0-9_-]{20,500}"),
            "https://platform.openai.com/api-keys", "https://api.openai.com/v1/models",
            "bearer", placeholder="sk-…",
            note="GPT models.",
        ),
        Provider(
            "gemini", "Google Gemini", "GEMINI_API_KEY",
            re.compile(r"AIza[A-Za-z0-9_-]{30,100}"), "https://aistudio.google.com/apikey",
            "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
            "x-goog-api-key", refused=(400, 401, 403), placeholder="AIza…", web=True,
            note="Gemini models. On the free tier Google may use what is sent to improve its "
            "products.",
        ),
    )
}  # fmt: skip
OAUTH_FILE = "ai-oauth.enc"  # a sign-in under way: its PKCE verifier and state
OAUTH_TTL = 600  # seconds: OpenRouter's codes last 10 minutes
CODE_RE = re.compile(r"[A-Za-z0-9._~-]{1,500}")
# Claude Code's model names on OpenRouter, for an apply agent that signs in there.
OPENROUTER_AGENT_MODELS = {
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "anthropic/claude-opus-5.5",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "anthropic/claude-sonnet-5.5",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "anthropic/claude-haiku-5.5",
}


class CredentialError(Exception):
    """No server secret to encrypt with, a key that isn't one for its provider, or a saved one
    that can't be read."""


def provider(name: str) -> Provider:
    """The provider called name. CredentialError for one this app can't connect."""
    found = PROVIDERS.get(name) if isinstance(name, str) else None
    if found is None:
        listed = ", ".join(p.label for p in PROVIDERS.values())
        raise CredentialError(f"that isn't an AI provider this app connects ({listed})")
    return found


def _a(label: str) -> str:
    """label with its article: "an Anthropic", "a Google Gemini"."""
    return f"{'an' if label[0] in 'AEIOU' else 'a'} {label}"


def _wrong_provider(key: str, wanted: Provider) -> str:
    """What to say when key is another provider's, or "" when it is no other's."""
    for other in PROVIDERS.values():
        if other.id != wanted.id and other.pattern.fullmatch(key):
            return (
                f"that looks like {_a(other.label)} key, not {_a(wanted.label)} one: paste it "
                f"under {other.label}"
            )
    return ""


class Credential:
    """One account's own AI keys, one per provider it connected, encrypted at rest in its
    folder with the server's secret. Never sent to the page: providers(), not the keys, is what
    it shows."""

    def __init__(self, folder: Path, secret: str | None):
        self.path = Path(folder) / CREDENTIAL_FILE
        self._legacy = Path(folder) / LEGACY_CREDENTIAL_FILE  # one Anthropic key, from before
        self._fernet = None
        if secret and secret.strip():
            try:
                self._fernet = Fernet(secret.strip().encode("ascii"))
            except (ValueError, UnicodeEncodeError):
                raise CredentialError(
                    f"{SECRET_VAR} isn't a valid key: make one with "
                    "`uv run job-pipeline secret-key`"
                ) from None

    def available(self) -> bool:
        """Whether this server can keep own keys: it has a secret to encrypt them with."""
        return self._fernet is not None

    def saved(self) -> bool:
        """Whether any key is saved (even one that can no longer be read)."""
        return self.path.is_file() or self._legacy.is_file()

    def _need_fernet(self, doing: str) -> Fernet:
        if self._fernet is None:
            raise CredentialError(f"this server can't {doing}: its owner hasn't set {SECRET_VAR}")
        return self._fernet

    def keys(self) -> dict[str, str]:
        """The saved keys, {provider id: key}. CredentialError when they can't be decrypted."""
        if not self.saved():
            return {}
        fernet = self._need_fernet("read your AI keys")
        try:
            if self.path.is_file():
                data = json.loads(fernet.decrypt(self.path.read_bytes()))
                if not isinstance(data, dict):
                    raise ValueError("not a mapping")
                return {p: str(data[p]) for p in PROVIDERS if isinstance(data.get(p), str)}
            return {ANTHROPIC: fernet.decrypt(self._legacy.read_bytes()).decode("ascii")}
        except FileNotFoundError:
            return {}
        except (InvalidToken, ValueError, UnicodeDecodeError):
            raise CredentialError(
                "can't read your saved AI keys (the server's secret changed): connect them again"
            ) from None

    def providers(self) -> list[str]:
        """The providers with a saved key, in PROVIDERS' order."""
        return list(self.keys())

    def _write(self, keys: dict[str, str]) -> None:
        if not keys:
            self.path.unlink(missing_ok=True)
            self._legacy.unlink(missing_ok=True)
            return
        fernet = self._need_fernet("keep your own AI key")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.path.with_name(self.path.name + ".part")
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(fernet.encrypt(json.dumps(keys).encode("ascii")))
        os.replace(part, self.path)
        self._legacy.unlink(missing_ok=True)

    def save(self, key: str, provider_id: str = ANTHROPIC) -> bool:
        """Check key with its provider, then encrypt and save it, replacing any saved before
        for that provider. True when the provider accepted it, False when it couldn't be
        checked (it is saved anyway); CredentialError, with nothing saved, when the provider
        refuses it or it isn't one of its keys."""
        wanted = provider(provider_id)
        self._need_fernet("keep your own AI key")
        key = (key or "").strip() if isinstance(key, str) else ""
        if not wanted.pattern.fullmatch(key):
            raise CredentialError(
                _wrong_provider(key, wanted)
                or f"that isn't {_a(wanted.label)} API key: paste one from {wanted.key_url}"
                + (" (a Claude subscription sign-in token won't work)"
                   if wanted.id == ANTHROPIC else "")
            )  # fmt: skip
        checked = check_key(key, wanted.id)
        try:
            keys = self.keys()
        except CredentialError:  # unreadable under this secret: they are lost anyway
            keys = {}
        self._write(keys | {wanted.id: key})
        return checked

    def remove(self, provider_id: str | None = None) -> None:
        """Delete one provider's key, or with None every key, from disk."""
        if provider_id is None:
            self._write({})
            return
        provider(provider_id)
        try:
            keys = self.keys()
        except CredentialError:
            keys = {}
        keys.pop(provider_id, None)
        self._write(keys)

    def key(self, provider_id: str = ANTHROPIC) -> str:
        """The saved key for a provider. CredentialError when none is saved or it can't be
        decrypted."""
        wanted = provider(provider_id)
        if self._fernet is None:
            raise CredentialError(f"can't read your AI key: the server has no {SECRET_VAR}")
        keys = self.keys()
        if not keys:
            raise CredentialError(f"no AI key is saved (connect {wanted.label})")
        if wanted.id not in keys:
            raise CredentialError(f"no {wanted.label} key is saved")
        return keys[wanted.id]

    def own_env(self) -> dict[str, str]:
        """The saved keys by the variable each is for the model list: {env var: key}."""
        return {PROVIDERS[p].env: k for p, k in self.keys().items()}

    def agent_provider(self) -> str | None:
        """The provider the Claude Code agent that builds packets signs in with: the Anthropic
        key, else OpenRouter's. None when neither is saved (or the keys can't be read)."""
        try:
            keys = self.keys()
        except CredentialError:
            return None
        return next((p for p in keys if PROVIDERS[p].agent), None)

    def can_run_agent(self) -> bool:
        return self.agent_provider() is not None

    # --- a sign-in under way with a provider that connects by OAuth (OpenRouter's PKCE)

    @property
    def oauth_path(self) -> Path:
        return self.path.with_name(OAUTH_FILE)

    def start_oauth(self, provider_id: str, callback: str) -> str:
        """Begin connecting a provider by signing in: the link to send the person to, which
        comes back to callback with a code finish_oauth exchanges for a key. The PKCE verifier
        and state are kept encrypted beside the keys until then."""
        wanted = provider(provider_id)
        fernet = self._need_fernet("keep your own AI key")
        if not wanted.oauth:
            raise CredentialError(f"{wanted.label} connects with an API key: paste one")
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        state = secrets.token_urlsafe(24)
        pending = {"provider": wanted.id, "verifier": verifier, "state": state,
                   "at": time.time()}  # fmt: skip
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.oauth_path.with_name(OAUTH_FILE + ".part")
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(fernet.encrypt(json.dumps(pending).encode("ascii")))
        os.replace(part, self.oauth_path)
        query = {
            "callback_url": callback,
            "code_challenge": challenge.decode("ascii").rstrip("="),
            "code_challenge_method": "S256",
            "state": state,
        }
        return f"{OPENROUTER_AUTH_URL}?{urlencode(query)}"

    def finish_oauth(self, code: str, state: str) -> bool:
        """Exchange the code a sign-in came back with for the provider's key and save it, as
        save does (True: checked). The sign-in under way is used up either way: CredentialError
        when there is none, it expired, its state differs, or the provider refuses the code."""
        fernet = self._need_fernet("keep your own AI key")
        again = "that sign-in has expired or was already used: connect again"
        try:
            pending = json.loads(fernet.decrypt(self.oauth_path.read_bytes()))
        except (OSError, InvalidToken, ValueError):
            raise CredentialError(again) from None
        finally:
            self.oauth_path.unlink(missing_ok=True)
        if (
            not isinstance(pending, dict)
            or not isinstance(state, str)
            or not hmac.compare_digest(state.encode(), str(pending.get("state", "")).encode())
            or not 0 <= time.time() - float(pending.get("at", 0)) <= OAUTH_TTL
        ):
            raise CredentialError(again)
        wanted = provider(str(pending.get("provider")))
        verifier = pending.get("verifier")
        if not isinstance(verifier, str) or not verifier:
            raise CredentialError(again)
        if not isinstance(code, str) or not CODE_RE.fullmatch(code):
            raise CredentialError(f"{wanted.label} sent back no sign-in code: connect again")
        key = exchange_code(code, verifier)
        return self.save(key, wanted.id)

    # --- the monthly cap the account set on its own keys, kept beside them, not in them

    @property
    def cap_path(self) -> Path:
        return self.path.with_name(CAP_FILE)

    def cap(self) -> float | None:
        """The account's monthly cap on its own key in USD, math.inf for no cap, or None when
        it has set none (or the file can't be read): the model list's limits apply."""
        try:
            usd = json.loads(self.cap_path.read_text(encoding="utf-8"))["monthly_usd"]
        except (OSError, ValueError, TypeError, KeyError):
            return None
        if usd is None:
            return math.inf
        if isinstance(usd, bool) or not isinstance(usd, int | float):
            return None
        return float(usd) if math.isfinite(usd) and 0 < usd <= MAX_CAP else None

    def set_cap(self, usd: float | None) -> None:
        """Set the monthly cap on the account's own key: an amount in USD, or None for no
        cap. CredentialError for anything else."""
        if usd is not None:
            if (
                isinstance(usd, bool)
                or not isinstance(usd, int | float)
                or not math.isfinite(usd)
                or not 0 < usd <= MAX_CAP
            ):
                raise CredentialError(
                    f"a monthly cap is an amount in US dollars above $0 and up to ${MAX_CAP:,}"
                )
            usd = round(float(usd), 2) or 0.01
        self.cap_path.parent.mkdir(parents=True, exist_ok=True)
        part = self.cap_path.with_name(CAP_FILE + ".part")
        part.write_text(json.dumps({"monthly_usd": usd}), encoding="utf-8")
        os.replace(part, self.cap_path)

    def environ(self) -> dict[str, str]:
        """The settings a run on these keys gets: each key, the flag that keeps it to them, its
        monthly cap (blank: the model list's), and every server AI sign-in (and the secret)
        blanked. Its apply agent signs in with the Anthropic key, else through OpenRouter
        (agent_provider). CredentialError when no key is saved or they can't be read."""
        keys = self.own_env()
        if not keys:
            raise CredentialError("no AI key is saved")
        cap = self.cap()
        env = (
            dict.fromkeys((*SERVER_AI_VARS, SECRET_VAR), "")
            | keys
            | {
                OWN_KEY_VAR: "1",
                OWN_CAP_VAR: "" if cap is None else NO_CAP if cap == math.inf else f"{cap:g}",
            }
        )
        if self.agent_provider() == OPENROUTER:
            env |= OPENROUTER_AGENT_MODELS | {
                "ANTHROPIC_BASE_URL": OPENROUTER_ANTHROPIC_URL,
                "ANTHROPIC_AUTH_TOKEN": keys[PROVIDERS[OPENROUTER].env],
            }
        return env


def check_key(key: str, provider_id: str = ANTHROPIC, timeout: float = KEY_CHECK_TIMEOUT) -> bool:
    """Whether the provider accepts key, with a request that bills no tokens (listing its
    models, or reading the key's own limits on OpenRouter): True when it does, False when it
    couldn't be asked (offline, a timeout, a busy or failing API). CredentialError when it
    refuses the key."""
    wanted = provider(provider_id)
    if wanted.auth == "bearer":
        headers = {"Authorization": f"Bearer {key}"}
    else:
        headers = {wanted.auth: key}
    if wanted.id == ANTHROPIC:
        headers["anthropic-version"] = ANTHROPIC_VERSION
    request = Request(wanted.check_url, headers=headers, method="GET")
    try:
        with urlopen(request, timeout=timeout):
            return True
    except HTTPError as e:
        if e.code not in wanted.refused:
            return False
        if wanted.id == ANTHROPIC:
            raise CredentialError(
                "Anthropic refused that key: check it was copied whole, hasn't been revoked, "
                "and belongs to an organization with API access (console.anthropic.com)"
            ) from None
        raise CredentialError(
            f"{wanted.label} refused that key: check it was copied whole and hasn't been "
            f"revoked ({wanted.key_url})"
        ) from None
    except (OSError, ValueError):  # URLError and timeouts are OSErrors
        return False


def exchange_code(code: str, verifier: str, timeout: float = KEY_CHECK_TIMEOUT) -> str:
    """The OpenRouter key a sign-in's code and PKCE verifier are exchanged for.
    CredentialError when OpenRouter refuses them or can't be reached."""
    body = {"code": code, "code_verifier": verifier, "code_challenge_method": "S256"}
    request = Request(
        OPENROUTER_KEYS_URL,
        data=json.dumps(body).encode("ascii"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as reply:
            data = json.loads(reply.read())
    except HTTPError as e:
        raise CredentialError(
            f"OpenRouter refused the sign-in (HTTP {e.code}): connect again"
        ) from None
    except (OSError, ValueError):
        raise CredentialError("couldn't reach OpenRouter to finish signing in: try again") from None
    key = data.get("key") if isinstance(data, dict) else None
    if not isinstance(key, str) or not key.strip():
        raise CredentialError("OpenRouter sent back no key: connect again")
    return key.strip()


def credential(folder: Path, environ: Mapping[str, str] | None = None) -> Credential:
    """The account's Credential, encrypted with SECRET_VAR from the environment."""
    env = os.environ if environ is None else environ
    return Credential(folder, env.get(SECRET_VAR))


# --- copying a single-user setup's files into one account ---


def _job_count(db: Path) -> int:
    with JobDB(db, create=False) as jobs:
        return len(jobs.list())


def _copy_database(source: Path, target: Path) -> None:
    """A consistent copy of a live SQLite database, through SQLite's own backup."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    src = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def import_files(
    paths: Paths, db: Path, applications: Path | None, prefs: Path | None
) -> list[str]:
    """Copy a job database, its packet folders and a prefs file into an account that has none
    of its own yet; what was copied, for the person to read. The sources are left as they
    are. AccountError, before anything is copied, when the account already has jobs or
    packets, or when there is no database to copy."""
    db = Path(db)
    if not db.is_file():
        raise AccountError(f"No job database at {db}")
    if paths.db.is_file():
        try:
            jobs = _job_count(paths.db)
        except DBError as e:
            raise AccountError(f"can't read the account's database {paths.db}: {e}") from e
        if jobs:
            raise AccountError(
                f"the account already has {jobs} job{'s' if jobs != 1 else ''} in {paths.db}; "
                "nothing was copied"
            )
    if paths.applications.is_dir() and any(paths.applications.iterdir()):
        raise AccountError(
            f"the account already has packets in {paths.applications}; nothing was copied"
        )
    paths.prepare()
    _copy_database(db, paths.db)
    jobs = _job_count(paths.db)
    copied = [f"job database ({jobs} job{'s' if jobs != 1 else ''})"]
    if applications is not None and Path(applications).is_dir():
        folders = [p for p in Path(applications).iterdir() if p.is_dir()]
        shutil.copytree(applications, paths.applications, dirs_exist_ok=True)
        if folders:
            copied.append(f"{len(folders)} packet folder{'s' if len(folders) != 1 else ''}")
    if prefs is not None and Path(prefs).is_file():
        shutil.copyfile(prefs, paths.prefs)
        copied.append("prefs")
    return copied


# --- removing an account that may no longer sign in ---


OWNER_VAR = "OWNER_EMAIL"
SIGN_IN_VAR = "ALLOWED_EMAILS"
TOKEN_SIGN_IN_VAR = "ALLOWED_SERVICE_TOKENS"


def owner(environ: Mapping[str, str] | None = None) -> str | None:
    """The server owner's sign-in email, whose account is never removed: OWNER_EMAIL, else,
    running locally (APP_ENV=development), the development user's. None when neither is set."""
    env = os.environ if environ is None else environ
    email = (env.get(OWNER_VAR) or "").strip()
    if not email and env.get("APP_ENV") == "development":
        email = (env.get("DEV_AUTH_EMAIL") or "").strip()
    return email.lower() or None


def may_sign_in(email: str, environ: Mapping[str, str] | None = None) -> bool:
    """Whether ALLOWED_EMAILS still lets this email sign in to the page."""
    env = os.environ if environ is None else environ
    listed = {e.strip().lower() for e in (env.get(SIGN_IN_VAR) or "").split(",") if e.strip()}
    return email.strip().lower() in listed


def token_may_sign_in(name: str, environ: Mapping[str, str] | None = None) -> bool:
    """Whether ALLOWED_SERVICE_TOKENS still lets the service token with this common name sign
    in. Compared as the sign-in check compares it: exactly, case and all."""
    env = os.environ if environ is None else environ
    listed = {t.strip() for t in (env.get(TOKEN_SIGN_IN_VAR) or "").split(",") if t.strip()}
    return name.strip() in listed


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'s' if n != 1 else ''}"


def contents(paths: Paths) -> list[str]:
    """What the account's folder holds that a person would miss, for the person removing it to
    read: its jobs, packet folders and survey. [] for an account that never used the page."""
    found = []
    if paths.db.is_file():
        try:
            found.append(f"job database ({_plural(_job_count(paths.db), 'job')})")
        except DBError:
            found.append("job database (unreadable)")
    if paths.applications.is_dir():
        packets = [p for p in paths.applications.iterdir() if p.is_dir()]
        if packets:
            found.append(_plural(len(packets), "packet folder"))
    if paths.onboarding.is_dir() and any(paths.onboarding.iterdir()):
        found.append("survey answers and uploads")
    return found


def remove_files(paths: Paths) -> None:
    """Delete the account's whole folder: its database, prefs, survey and uploads, packets,
    applicant and browser profile and run logs. AccountError when it has no folder, or when
    something in it couldn't be deleted (a file in use)."""
    from .apply import remove_tree  # apply is heavy; only removing an account needs it

    if not paths.folder.is_dir():
        raise AccountError(f"no account folder at {paths.folder}")
    if not remove_tree(paths.folder):
        raise AccountError(
            f"couldn't delete everything in {paths.folder} (a file is in use?): stop the app "
            "and run it again"
        )
