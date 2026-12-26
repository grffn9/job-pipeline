"""Who is signed in to `job-pipeline ui`, where their files are, and whether they may use the
server's AI login.

Every Cloudflare Access email (or service token) is an account with its own folder under the
profiles folder, `profiles/<key>/`: its job database, prefs, setup survey, application packets,
applicant profile, browser profile and run logs. Every account is the same: nothing in one
account's folder is read for another, and none of them uses the server's own --db or packets.
The folder of an account that `job-pipeline remove-account` deleted is never used again: the same
identity invited later gets a new one, `profiles/<key>-2/` (own_paths), since a server that is
still running, and the runs it started, may go on with the old one.
`job-pipeline import-account` copies those into one account once (import_files), and the
command line's --account works on an account that is already there (existing); each folder's
account.json names whose it is, so `job-pipeline accounts` can list them (listing).

Each account brings its own AI: it connects Anthropic, OpenRouter (by signing in, or a key),
OpenAI, Gemini, DeepSeek, Groq, xAI or Mistral in its Profile (Credential, PROVIDERS). The keys
are encrypted with the server's JOB_PIPELINE_SECRET_KEY in the account's folder, and that
account's runs then use them and none of the server's AI logins. The server's own CLI login
(claude or copilot) is spent only for its owner (OWNER_EMAIL), or for the accounts
AI_ALLOWED_EMAILS lists ("*": everyone signed in).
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
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from cryptography.fernet import Fernet, InvalidToken

from . import (  # noqa: F401  (verifies TLS with the OS trust store, as every fetch here does)
    codex_agent,
    gemini_agent,
    http,
    model_backends,
    plans_agent,
    prep_file,
)
from .db import DBError, JobDB
from .file_lock import locked
from .file_retry import retrying
from .llm import (
    API_KEY_VARS,
    NO_CAP,
    OPENROUTER_ANTHROPIC_URL,
    OWN_AGENT_VAR,
    OWN_CAP_VAR,
    OWN_CAPS_VAR,
    OWN_KEY_VAR,
    OWN_LOGINS_VAR,
    OWN_PROVIDER_VAR,
    PLANS_KEY_VAR,
    PROVIDER_KEY_VARS,
)

AI_VAR = "AI_ALLOWED_EMAILS"
EVERYONE = "*"
REMOVED = ".removed"  # profiles/<key>.removed: how many folders the account has had deleted
ACCOUNT_FILE = "account.json"  # in each account's folder: {"identity": its email or token name}
SECRET_VAR = "JOB_PIPELINE_SECRET_KEY"  # the Fernet key own AI keys are encrypted with
CREDENTIAL_FILE = "ai-keys.enc"  # provider keys and connection settings, encrypted
LEGACY_CREDENTIAL_FILE = "ai-key.enc"  # one Anthropic key, as accounts kept it before
UNREADABLE = ".unreadable"  # ai-keys.unreadable.enc (then -2, ...): one set aside, not deleted
CAP_FILE = "ai-cap.json"  # the monthly caps the account set on its own keys, beside the key file
LEGACY_PREFERRED_FILE = "ai-preferred.json"
PREFERRED = "_preferred"  # null leaves no selection, an absent field keeps automatic selection
MAX_CAP = 100_000  # USD a month: past this, a typo rather than a budget
# A saved key is checked with one request that bills no tokens: listing Anthropic's models.
KEY_CHECK_URL = "https://api.anthropic.com/v1/models?limit=1"
KEY_CHECK_TIMEOUT = 10  # seconds
ANTHROPIC_VERSION = "2023-06-01"
KEY_VAR = "ANTHROPIC_API_KEY"  # what an account's own key is, for its runs
# The server's AI sign-ins, blanked in a run on an account's own key. Blank, not removed: a run
# loads .env without overriding what is set, so a removed one would come back. ANTHROPIC_BASE_URL
# isn't here: the Anthropic SDK takes a blank one as the address to call, and fails. Calls on an
# account's own Anthropic key don't use it (ai_adapters.ANTHROPIC_URL), and the packet agent gets
# none of the server's either way (agent.child_env).
SERVER_AI_VARS = (*API_KEY_VARS, "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
                  "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_CUSTOM_HEADERS")  # fmt: skip
# The GitHub tokens the copilot CLI signs in with, in its order: blanked in a run on an
# account's own AI, but for the account's own Copilot token.
GITHUB_TOKEN_VARS = ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")
CLAUDE_SIGN_INS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN")  # win over a config folder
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
    """The account's folder name (its first folder's, own_paths): a hash, so an email never
    becomes a path."""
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
            "JOB_PIPELINE_RESUME_LINKS": "0",  # a link there could lead outside its files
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


def _removals(record: Path) -> int:
    """How many of an account's folders remove_files deleted, from its REMOVED file."""
    try:
        return int(retrying(lambda: record.read_text(encoding="ascii")))
    except FileNotFoundError:
        return 0
    except ValueError:  # never guess: the folder could be one the earlier person's runs still use
        raise AccountError(f"{record.name} in the profiles folder can't be read") from None


def own_paths(profiles: Path, user: Mapping) -> Paths:
    """An account's files, all in its own folder under profiles: <key>, or <key>-2 and so on
    once remove_files has deleted the one before."""
    name = key(user)
    removed = _removals(Path(profiles) / (name + REMOVED))
    folder = Path(profiles) / (f"{name}-{removed + 1}" if removed else name)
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
    # signs in the agent that builds packets (Claude Code, Copilot's, Codex or Gemini CLI)
    agent: bool = False
    web: bool = False  # has models that search the web (company suggestions, site scans)
    # How it connects by signing in, besides a pasted key: "oauth" (a redirect, OpenRouter's
    # PKCE), "device" (a code typed at the provider, GitHub's device flow) or "terminal" (the
    # provider's own CLI sign-in, in a page terminal: claude_login); "" for a key only.
    signin: str = ""
    pasted: bool = True  # takes a pasted key; False: only its own sign-in
    note: str = ""
    # model-backends' PROVIDER_CATALOG has it, so its key is checked there when Node is here.
    # Those it doesn't have are checked here, always.
    catalog: bool = True
    # The providers whose broader pattern its own, narrower one is part of: a DeepSeek key (sk-
    # and 32 hex digits) has the shape of an OpenAI one too, and is DeepSeek's.
    shadows: tuple[str, ...] = ()


OPENROUTER_AUTH_URL = "https://openrouter.ai/auth"
OPENROUTER_KEYS_URL = "https://openrouter.ai/api/v1/auth/keys"
ANTHROPIC = "anthropic"
OPENROUTER = "openrouter"
CLAUDE = "claude"  # a Claude Pro or Max plan, signed in to Claude Code
OPENAI = "openai"
GEMINI = "gemini"
COPILOT = "copilot"  # a GitHub Copilot plan, through the copilot CLI
NEVER = re.compile(r"(?!)")
PROVIDERS: dict[str, Provider] = {
    p.id: p
    for p in (
        Provider(
            CLAUDE, "Claude Pro or Max", "", NEVER, "https://claude.ai/upgrade", "", "",
            agent=True, web=True, signin="terminal", pasted=False,
            note="Your Claude plan, through Claude Code, which you sign in to here with "
            "Anthropic's own sign-in. It shares your plan's usage limits with your own Claude "
            "use.",
        ),
        Provider(
            ANTHROPIC, "Anthropic", "ANTHROPIC_API_KEY", API_KEY_RE,
            "https://console.anthropic.com/settings/keys", KEY_CHECK_URL, "x-api-key",
            placeholder="sk-ant-…", agent=True, web=True,
            note="Claude models, billed per token. For a Claude Pro or Max plan, use Sign in to "
            "Claude above.",
        ),
        Provider(
            OPENROUTER, "OpenRouter", "OPENROUTER_API_KEY",
            re.compile(r"sk-or-[A-Za-z0-9_-]{20,500}"), "https://openrouter.ai/settings/keys",
            "https://openrouter.ai/api/v1/key", "bearer", placeholder="sk-or-…", agent=True,
            web=True, signin="oauth",
            note="One account for Claude, GPT, Gemini and more, billed to your OpenRouter credit.",
        ),
        Provider(
            COPILOT, "GitHub Copilot", "COPILOT_GITHUB_TOKEN",
            re.compile(r"(?:gho_|ghu_|github_pat_)[A-Za-z0-9_]{20,300}"),
            "https://github.com/settings/personal-access-tokens/new", "https://api.github.com/user",
            "bearer", placeholder="github_pat_…", agent=True, web=True, signin="device",
            note="Your Copilot plan, through GitHub's Copilot CLI. Or paste a fine-grained token "
            "with the Copilot Requests permission.",
        ),
        Provider(
            OPENAI, "OpenAI", "OPENAI_API_KEY",
            re.compile(r"sk-(?!ant-|or-)[A-Za-z0-9_-]{20,500}"),
            "https://platform.openai.com/api-keys", "https://api.openai.com/v1/models",
            "bearer", placeholder="sk-…", agent=True,
            note="GPT models, billed per token.",
        ),
        Provider(
            GEMINI, "Google Gemini", "GEMINI_API_KEY",
            re.compile(r"AIza[A-Za-z0-9_-]{30,100}"), "https://aistudio.google.com/apikey",
            "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
            "x-goog-api-key", refused=(400, 401, 403), placeholder="AIza…", agent=True,
            web=True,
            note="Gemini models. On the free tier Google may use what is sent to improve its "
            "products.",
        ),
        # OpenAI-compatible hosts, which route through ai_adapters.run_openai. Their keys are
        # checked by listing models, which bills nothing.
        Provider(
            "deepseek", "DeepSeek", PROVIDER_KEY_VARS["deepseek"], re.compile(r"sk-[0-9a-f]{32}"),
            "https://platform.deepseek.com/api_keys", "https://api.deepseek.com/models",
            "bearer", placeholder="sk-…", catalog=False, shadows=("openai",),
            note="DeepSeek models, billed per token. DeepSeek keeps what is sent on servers in "
            "China.",
        ),
        Provider(
            "groq", "Groq", PROVIDER_KEY_VARS["groq"], re.compile(r"gsk_[A-Za-z0-9]{40,200}"),
            "https://console.groq.com/keys", "https://api.groq.com/openai/v1/models", "bearer",
            placeholder="gsk_…", catalog=False,
            note="Open models on Groq's fast hardware, billed per token.",
        ),
        Provider(
            # xAI answers a key it doesn't know with 400, and one whose team can't spend with 403.
            "xai", "xAI", PROVIDER_KEY_VARS["xai"], re.compile(r"xai-[A-Za-z0-9]{40,200}"),
            "https://console.x.ai", "https://api.x.ai/v1/models", "bearer",
            refused=(400, 401, 403), placeholder="xai-…", catalog=False,
            note="Grok models, billed per token.",
        ),
        Provider(
            "mistral", "Mistral", PROVIDER_KEY_VARS["mistral"], re.compile(r"[A-Za-z0-9]{32}"),
            "https://console.mistral.ai/api-keys", "https://api.mistral.ai/v1/models", "bearer",
            catalog=False,
            note="Mistral models, billed per token.",
        ),
    )
}  # fmt: skip
# The server owner's own Claude, ChatGPT and Antigravity plans, which the server's ai-plans service
# runs behind an OpenAI-compatible endpoint (the `plans` backend in ai_models.yaml). Nothing in this
# app connects it: only the owner's AI profile in the portal hands out its key, a token that works
# for a few hours (central_ai.ProfileCredential). The service gets no files and runs no agent: the
# packet agent on these plans is plans_agent, which does its work on this side.
PLANS = "plans"
PLANS_PROVIDER = Provider(
    PLANS, "Your plans", PLANS_KEY_VAR,
    re.compile(r"plans\.[A-Za-z0-9_-]{10,700}\.[0-9a-f]{64}"), "", "", "bearer",
    web=True, pasted=False, agent=True,
    note="Your own Claude, ChatGPT and Antigravity plans, which this server runs for you. Your AI "
    "profile in the portal connects them.",
)  # fmt: skip
PROFILE_PROVIDERS: dict[str, Provider] = {PLANS: PLANS_PROVIDER}  # only a profile gives these
OAUTH_FILE = "ai-oauth.enc"  # a sign-in under way: its PKCE verifier and state
DEVICE_FILE = "ai-device.enc"  # a GitHub device sign-in under way: its device code
GITHUB_DEVICE_URL = "https://github.com/login/device/code"
GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
GITHUB_APP_VARS = ("GITHUB_APP_CLIENT_ID", "GITHUB_APP_CLIENT_SECRET")
REFRESH_EARLY = 300  # seconds before an expiring GitHub token runs out that it is refreshed
REFRESH_FILE = "ai-refresh"  # names the lock a refresh holds; no such file is written
REFRESH_WAIT = 75  # seconds to wait for another's refresh: past the bridge's own time limit
# The order the agent that builds packets signs in by: a plan before per-token billing.
AGENT_ORDER = (CLAUDE, PLANS, ANTHROPIC, OPENROUTER, COPILOT, OPENAI, GEMINI)
# What the browser agent signs in with: it is Claude Code, whatever builds the packets.
BROWSER_AGENTS = (CLAUDE, ANTHROPIC, OPENROUTER)
META = "_meta"  # beside the keys: an expiring GitHub token's refresh token and expiry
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


class GitHubUnreachable(CredentialError):
    """GitHub didn't answer: the sign-in under way is kept, so asking again may work."""


@dataclass(frozen=True)
class GitHubApp:
    """The server owner's GitHub App (or OAuth App), with the device flow on, that accounts sign
    in to Copilot through. The secret is needed only to refresh tokens that expire."""

    client_id: str
    client_secret: str = ""


def github_app(environ: Mapping[str, str] | None = None) -> GitHubApp | None:
    """GITHUB_APP_CLIENT_ID (and _SECRET) from the environment; None when unset."""
    env = os.environ if environ is None else environ
    client_id, secret = ((env.get(v) or "").strip() for v in GITHUB_APP_VARS)
    return GitHubApp(client_id, secret) if client_id else None


def no_agent(provider_id: str) -> str:
    """Why this server can't run the agent that provider signs in, or "" when it can: OpenAI's is
    Codex, Gemini's is Gemini CLI and the owner's plans' is plans_agent, which run only where
    their sandboxes do."""
    found = {
        OPENAI: codex_agent.unavailable,
        GEMINI: gemini_agent.unavailable,
        PLANS: plans_agent.unavailable,
    }.get(provider_id)
    return found() if found is not None else ""


def builders() -> str:
    """The providers a person can connect whose AI builds packets on this server, for a message:
    "Claude, Anthropic, OpenRouter or GitHub Copilot"."""
    able = (p for p in AGENT_ORDER[1:] if p in PROVIDERS and not no_agent(p))
    names = ["Claude", *(PROVIDERS[p].label for p in able)]
    return f"{', '.join(names[:-1])} or {names[-1]}"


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
    """What to say when key is another provider's, or "" when it is no other's. A narrower
    pattern is asked first, so a DeepSeek key is called DeepSeek's, not OpenAI's."""
    for other in sorted(PROVIDERS.values(), key=lambda p: not p.shadows):
        if other.id != wanted.id and other.pattern.fullmatch(key):
            return (
                f"that looks like {_a(other.label)} key, not {_a(wanted.label)} one: paste it "
                f"under {other.label}"
            )
    return ""


def _validate_key(key: str, wanted: Provider) -> str:
    """Validate and trim a pasted API key, routing through `model-backends` when available."""
    raw = (key or "").strip() if isinstance(key, str) else ""
    for other in PROVIDERS.values():
        if wanted.id in other.shadows and other.pattern.fullmatch(raw):
            raise CredentialError(_wrong_provider(raw, wanted))
    if wanted.catalog and model_backends.available():
        try:
            return model_backends.validate_key(wanted.id, raw)
        except model_backends.ModelBackendsError as e:
            # Another kind of error means the bridge itself failed (Node crashed, timed out,
            # replied badly), which says nothing about the key: check its shape here, as a
            # server without Node does.
            if e.kind == "wrong_key":
                raise CredentialError(
                    _wrong_provider(raw, wanted)
                    or f"that isn't {_a(wanted.label)} API key: paste one from {wanted.key_url}"
                    + (
                        " (a Claude subscription sign-in token won't work)"
                        if wanted.id == ANTHROPIC
                        else ""
                    )
                ) from None  # fmt: skip
    if not wanted.pattern.fullmatch(raw):
        raise CredentialError(
            _wrong_provider(raw, wanted)
            or f"that isn't {_a(wanted.label)} API key: paste one from {wanted.key_url}"
            + (" (a Claude subscription sign-in token won't work)"
               if wanted.id == ANTHROPIC else "")
        )  # fmt: skip
    return raw


class Credential:
    """One account's own AI keys, one per provider it connected, encrypted at rest in its
    folder with the server's secret. Never sent to the page: providers(), not the keys, is what
    it shows."""

    known: Mapping[str, Provider] = PROVIDERS  # the providers whose keys it holds

    def __init__(
        self,
        folder: Path,
        secret: str | None,
        *,
        github: GitHubApp | None = None,
        claude=None,  # claude_login.ClaudeLogin: its Claude plan sign-in; None: none here
    ):
        self.github, self.claude = github, claude
        self.path = Path(folder) / CREDENTIAL_FILE
        self._legacy = Path(folder) / LEGACY_CREDENTIAL_FILE  # one Anthropic key, from before
        self._legacy_preferred = Path(folder) / LEGACY_PREFERRED_FILE
        self._lock = Lock()
        self._notice = ""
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
        """Whether this account can have its own AI on this server."""
        return self.can_save()

    def can_save(self) -> bool:
        """Whether this server can keep own keys: it has a secret to encrypt them with."""
        return self._fernet is not None

    def profile(self) -> dict | None:
        """The person's AI profile in the portal, {"page", "error"}, where that is what supplies
        their AI (central_ai.ProfileCredential); None: they connect it in this app."""
        return None

    def saved(self) -> bool:
        """Whether it has its own AI: a key saved (even one that can no longer be read), or a
        Claude plan signed in."""
        if self._claude_on():
            return True
        try:
            return bool(self.keys())
        except CredentialError:
            return True  # a saved key that can no longer be decrypted

    def _claude_on(self) -> bool:
        return self.claude is not None and self.claude.connected()

    def can_sign_in(self, provider_id: str) -> bool:
        """Whether this server can connect provider_id by its sign-in (not only a key)."""
        wanted = provider(provider_id)
        if wanted.signin == "device":
            return self.github is not None
        if wanted.signin == "terminal":
            return self.claude is not None and not self.claude.unavailable()
        return wanted.signin == "oauth"

    def _need_fernet(self, doing: str) -> Fernet:
        if self._fernet is None:
            raise CredentialError(f"this server can't {doing}: its owner hasn't set {SECRET_VAR}")
        return self._fernet

    def _read(self) -> dict:
        """The account's keys, PREFERRED and META, wherever they are kept. What is written back
        comes from _read_local alone."""
        return self._read_local()

    def _read_local(self) -> dict:
        """Everything in the key file: the keys and META."""
        if not (self.path.is_file() or self._legacy.is_file()):
            return {}
        fernet = self._need_fernet("read your AI keys")
        try:
            if self.path.is_file():
                data = json.loads(fernet.decrypt(retrying(self.path.read_bytes)))
                if not isinstance(data, dict):
                    raise ValueError("not a mapping")
                return data
            return {ANTHROPIC: fernet.decrypt(self._legacy.read_bytes()).decode("ascii")}
        except FileNotFoundError:
            return {}
        except (InvalidToken, ValueError, UnicodeDecodeError):
            raise CredentialError(
                "can't read your saved AI keys (the server's secret changed): connect them again. "
                "The old ones are kept, not deleted, in case the server's owner puts the old "
                "secret back"
            ) from None

    def _read_or_empty(self) -> dict:
        try:
            return self._read()
        except CredentialError:
            return {}

    def _read_local_or_empty(self) -> dict:
        try:
            return self._read_local()
        except CredentialError:
            return {}

    def _kept(self) -> list[Path]:
        """The key files set aside because this server's secret couldn't read them."""
        return [
            p
            for path in (self.path, self._legacy)
            for p in path.parent.glob(f"{path.stem}{UNREADABLE}*{path.suffix}")
        ]

    def _set_aside(self) -> None:
        """Rename a key file that can't be read, so a new one can be saved and the secret it was
        encrypted with can still read the old one. Never over one set aside before."""
        for path in (self.path, self._legacy):
            if not path.is_file():
                continue
            n, kept = 1, path.with_name(f"{path.stem}{UNREADABLE}{path.suffix}")
            while kept.exists():
                n += 1
                kept = path.with_name(f"{path.stem}{UNREADABLE}-{n}{path.suffix}")
            retrying(lambda path=path, kept=kept: os.replace(path, kept))
        self._notice = (
            "The AI keys you saved before can't be read (the server's secret changed), so connect "
            "the others again too. The old ones are kept, not deleted, in case the server's owner "
            "puts the old secret back"
        )

    def take_notice(self) -> str:
        """What to tell the person once about their last save, or ""."""
        notice, self._notice = self._notice, ""
        return notice

    def keys(self) -> dict[str, str]:
        """The saved keys, {provider id: key}. CredentialError when they can't be decrypted."""
        return self._keys(self._read())

    def _keys(self, data: dict) -> dict[str, str]:
        return {p: str(data[p]) for p in self.known if isinstance(data.get(p), str)}

    def providers(self) -> list[str]:
        """The providers connected, a key saved or a plan signed in, in PROVIDERS' order."""
        return self._connected(self._read())

    def _connected(self, data: dict) -> list[str]:
        return [
            p
            for p in self.known
            if isinstance(data.get(p), str) or (p == CLAUDE and self._claude_on())
        ]

    def _worth_keeping(self, data: dict) -> bool:
        """Whether data needs a key file at all."""
        return bool(data and self._connected(data))

    def _write(self, data: dict) -> None:
        data = {k: v for k, v in data.items() if k != META or v}
        if not self._worth_keeping(data):
            self.path.unlink(missing_ok=True)
        else:
            fernet = self._need_fernet("keep your own AI key")
            self._write_private(self.path, fernet.encrypt(json.dumps(data).encode("ascii")))
        self._legacy.unlink(missing_ok=True)
        self._legacy_preferred.unlink(missing_ok=True)

    def save(self, key: str, provider_id: str = ANTHROPIC) -> bool:
        """Check key with its provider, then encrypt and save it, replacing any saved before
        for that provider. True when the provider accepted it, False when it couldn't be
        checked (it is saved anyway); CredentialError, with nothing saved, when the provider
        refuses it or it isn't one of its keys."""
        wanted = provider(provider_id)
        self._need_fernet("keep your own AI key")
        if not wanted.pasted:
            raise CredentialError(
                f"{wanted.label} connects only through its own sign-in: use Sign in to Claude"
            )
        key = _validate_key(key, wanted)
        checked = check_key(key, wanted.id)
        self._store(wanted.id, key)
        return checked

    def validate(self, provider_id: str) -> bool:
        """Re-validate an already connected provider's saved credential without returning it, an
        expiring GitHub token refreshed first.
        True when accepted, False when unreachable; CredentialError when missing or refused."""
        wanted = provider(provider_id)
        if wanted.id == CLAUDE:
            if not self._claude_on():
                raise CredentialError(f"no {wanted.label} sign-in is connected")
            if self.claude is not None and hasattr(self.claude, "_status"):
                if not self.claude._status():
                    raise CredentialError(
                        f"{wanted.label} sign-in is no longer active: sign in again"
                    )
            return True
        key = self.key(wanted.id)
        if wanted.id != COPILOT:
            return check_key(key, wanted.id)
        try:
            return check_key(self._fresh_github_token(self._read()) or key, wanted.id)
        except CredentialError:
            expires = self._github_expiry(self._read())
            if not expires or time.time() < expires:
                raise
            raise CredentialError(
                f"your {wanted.label} sign-in has expired and couldn't be refreshed: sign in again"
            ) from None

    def _store(
        self, provider_id: str, key: str, meta: dict | None = None, *, replacing: str | None = None
    ) -> None:
        """Save a provider's credential. A refresh only replaces the token it started with. Keys
        this server's secret can't read are set aside, never written over."""
        with self._lock:
            try:
                data, unreadable = self._read_local(), False
            except CredentialError:
                data, unreadable = {}, True
            if replacing is not None and data.get(provider_id) != replacing:
                return
            if unreadable:
                self._need_fernet("keep your own AI key")
                self._set_aside()
            self._migrate_preferred(data)
            metas = {k: v for k, v in (data.get(META) or {}).items() if k != provider_id}
            if meta:
                metas[provider_id] = meta
            self._write(data | {provider_id: key, META: metas})

    def remove(self, provider_id: str | None = None) -> None:
        """Delete one provider's key, or sign its plan out, or with None all of them, those set
        aside too. CredentialError, with the key file left as it is, for one provider's key when
        the file can't be read."""
        with self._lock:
            if provider_id is None:
                if self.claude is not None:
                    self.claude.sign_out()
                self._write({})
                for path in self._kept():
                    path.unlink(missing_ok=True)
                return
            wanted = provider(provider_id)
            try:
                data = self._read_local()
            except CredentialError:
                if wanted.id != CLAUDE or self.claude is None:
                    raise
                self.claude.sign_out()  # not in the key file
                return
            self._migrate_preferred(data)
            if self._active_provider(data) == wanted.id:
                data[PREFERRED] = None
            if wanted.id == CLAUDE and self.claude is not None:
                self.claude.sign_out()
            data.pop(wanted.id, None)
            data[META] = {k: v for k, v in (data.get(META) or {}).items() if k != wanted.id}
            self._write(data)

    def key(self, provider_id: str = ANTHROPIC) -> str:
        """The saved key for a provider. CredentialError when none is saved or it can't be
        decrypted."""
        wanted = provider(provider_id)
        if not self.available():
            raise CredentialError(f"can't read your AI key: the server has no {SECRET_VAR}")
        keys = self.keys()
        if not keys:
            raise CredentialError(f"no AI key is saved (connect {wanted.label})")
        if wanted.id not in keys:
            raise CredentialError(f"no {wanted.label} key is saved")
        return keys[wanted.id]

    def own_env(self) -> dict[str, str]:
        """The saved API keys by the variable each is for the model list: {env var: key}.
        Plans (Claude's, Copilot's) are logins() instead."""
        return self._own_env(self._read())

    def _own_env(self, data: dict) -> dict[str, str]:
        return {self.known[p].env: k for p, k in self._keys(data).items() if p != COPILOT}

    def logins(self) -> dict[str, dict[str, str]]:
        """The plans it signed in to, by the CLI each runs through, with what that CLI's
        process gets: {"claude": {CLAUDE_CONFIG_DIR}, "copilot": {COPILOT_GITHUB_TOKEN}}. An
        expiring GitHub token is refreshed first when it is about to run out."""
        return self._logins(self._read())

    def _logins(self, data: dict) -> dict[str, dict[str, str]]:
        found = {}
        if self._claude_on():  # and no server sign-in, which would win over the folder's
            found[CLAUDE] = dict.fromkeys(CLAUDE_SIGN_INS, "") | self.claude.environ()
        if COPILOT in self._keys(data):
            found[COPILOT] = dict.fromkeys(GITHUB_TOKEN_VARS, "") | {
                PROVIDERS[COPILOT].env: self._fresh_github_token(data)
            }
        return found

    def _migrate_preferred(self, data: dict) -> None:
        """Read pre-encryption selections into the same mapping as the credentials."""
        if PREFERRED in data:
            return
        try:
            name = json.loads(self._legacy_preferred.read_text(encoding="utf-8")).get("provider")
        except (OSError, ValueError, TypeError, AttributeError):
            return
        if isinstance(name, str) and name in PROVIDERS:
            data[PREFERRED] = name

    def preferred_provider(self) -> str | None:
        """The connected provider the account explicitly switched to, or None."""
        return self._preferred(self._read_or_empty())

    def _preferred(self, data: dict) -> str | None:
        self._migrate_preferred(data)
        pref = data.get(PREFERRED)
        return pref if pref in self._connected(data) else None

    def set_preferred(self, provider_id: str | None) -> str | None:
        """Switch the preferred connected provider (or None to clear back to automatic)."""
        with self._lock:
            data = self._read_local()
            if provider_id is None or provider_id == "":
                data.pop(PREFERRED, None)
                selected = None
            else:
                wanted = provider(provider_id)
                if wanted.id not in self.providers():
                    raise CredentialError(f"{wanted.label} isn't connected yet")
                data[PREFERRED] = selected = wanted.id
            self._write(data)
            return selected

    def active_provider(self) -> str | None:
        """The account's selected provider, or the default before it makes a selection."""
        data = self._read_or_empty()
        self._migrate_preferred(data)
        return self._active_provider(data)

    def _active_provider(self, data: dict) -> str | None:
        connected = self._connected(data)
        if PREFERRED in data:
            selected = data[PREFERRED]
            return selected if selected in connected else None
        return next((p for p in AGENT_ORDER if p in connected), next(iter(connected), None))

    def agent_provider(self, among: tuple[str, ...] = AGENT_ORDER) -> str | None:
        """What the agent that builds packets signs in with (AGENT_ORDER, or those `among` it, as
        for the browser agent: BROWSER_AGENTS), where this server can run it (no_agent): the
        preferred provider if switched to one, else the first connected. None for none of those
        (or keys that can't be read)."""
        try:
            return self._agent_provider(self._read(), among)
        except CredentialError:
            return None

    def _agent_provider(self, data: dict, among: tuple[str, ...] = AGENT_ORDER) -> str | None:
        self._migrate_preferred(data)
        connected = self._connected(data)
        pref = data.get(PREFERRED)
        able = [p for p in among if p in connected and not no_agent(p)]
        return pref if pref in able else next(iter(able), None)

    def can_run_agent(self) -> bool:
        return self.agent_provider() is not None

    # --- a sign-in under way with a provider that connects by OAuth (OpenRouter's PKCE)

    @property
    def oauth_path(self) -> Path:
        return self.path.with_name(OAUTH_FILE)

    # --- GitHub's device flow: the person types a code at github.com/login/device

    @property
    def device_path(self) -> Path:
        return self.path.with_name(DEVICE_FILE)

    def _github(self) -> GitHubApp:
        if self.github is None:
            raise CredentialError(
                "this server has no GitHub App to sign in to Copilot with: paste a fine-grained "
                "token with the Copilot Requests permission instead"
            )
        return self.github

    def _write_device(self, pending: dict) -> None:
        """Keep a GitHub sign-in under way, encrypted; the caller holds the lock."""
        fernet = self._need_fernet("keep your own AI key")
        self._write_private(self.device_path, fernet.encrypt(json.dumps(pending).encode()))

    def _read_device(self) -> dict | None:
        """The GitHub sign-in under way, or None."""
        fernet = self._need_fernet("keep your own AI key")
        try:
            return json.loads(fernet.decrypt(self.device_path.read_bytes()))
        except (OSError, InvalidToken, ValueError):
            return None

    def _update_device(self, polled: dict, pending: dict | None) -> None:
        """Replace the sign-in that was polled with pending, or drop it with None, unless the
        person started another one while GitHub answered: that one's code stays."""
        with self._lock:
            current = self._read_device()
            if current is None or current.get("device_code") != polled["device_code"]:
                return
            if pending is None:
                self.device_path.unlink(missing_ok=True)
            else:
                self._write_device(pending)

    def start_device(self, provider_id: str) -> dict:
        """Begin signing in to GitHub: the code to type and where, and how often to poll."""
        wanted = provider(provider_id)
        self._need_fernet("keep your own AI key")
        if wanted.signin != "device":
            raise CredentialError(f"{wanted.label} doesn't sign in with a device code")
        app = self._github()
        if model_backends.available():
            try:
                got = model_backends.start_device(app.client_id, app.client_secret)
            except model_backends.ModelBackendsError as e:
                raise CredentialError(str(e)) from None
            pending = {
                "provider": wanted.id,
                "device_code": got["deviceCode"],
                "at": time.time(),
                "expires_in": max(1, int((float(got["expiresAt"]) - time.time() * 1000) / 1000)),
                "expires_at_ms": got["expiresAt"],
                "interval": int(got["interval"]),
            }
            with self._lock:
                self._write_device(pending)
            return {
                "user_code": got["userCode"],
                "verification_uri": str(got["verificationUri"]),
                "interval": int(got["interval"]),
            }
        got = _github_post(GITHUB_DEVICE_URL, {"client_id": app.client_id})
        if not all(isinstance(got.get(k), str) for k in ("device_code", "user_code")):
            raise CredentialError("GitHub didn't start the sign-in: try again")
        interval = int(got.get("interval") or 5)
        pending = {
            "provider": wanted.id,
            "device_code": got["device_code"],
            "at": time.time(),
            "expires_in": int(got.get("expires_in") or 900),
            "interval": interval,
        }
        with self._lock:
            self._write_device(pending)
        return {
            "user_code": got["user_code"],
            "verification_uri": str(
                got.get("verification_uri") or "https://github.com/login/device"
            ),
            "interval": interval,
        }

    def poll_device(self) -> dict:
        """Ask GitHub once whether the person finished: {"state": "pending", "interval"} or
        {"state": "connected", "checked"} (the token saved). CredentialError when they refused,
        it expired, or no sign-in is under way; GitHubUnreachable when it can be asked again."""
        again = "that GitHub sign-in has expired or was already used: sign in again"
        with self._lock:
            pending = self._read_device()
        if pending is None:
            raise CredentialError(again)
        if time.time() - float(pending.get("at", 0)) > float(pending.get("expires_in", 900)):
            self._update_device(pending, None)
            raise CredentialError(again)
        app = self._github()
        if model_backends.available():
            expires_ms = pending.get("expires_at_ms") or (
                (float(pending.get("at", 0)) + float(pending.get("expires_in", 900))) * 1000
            )
            try:
                res = model_backends.poll_device(
                    app.client_id,
                    {
                        "deviceCode": pending["device_code"],
                        "interval": int(pending.get("interval") or 5),
                        "expiresAt": expires_ms,
                    },
                    app.client_secret,
                )
            except model_backends.ModelBackendsError as e:
                if e.kind in ("unreachable", "timeout"):
                    raise GitHubUnreachable(str(e)) from None
                self._update_device(pending, None)
                raise CredentialError(str(e)) from None
            if res.get("state") == "pending":
                new_interval = int(res.get("interval") or pending.get("interval") or 5)
                if new_interval != pending.get("interval"):
                    self._update_device(pending, pending | {"interval": new_interval})
                return {"state": "pending", "interval": new_interval}
            self._update_device(pending, None)
            tok = res["token"]
            meta = (
                {"refresh_token": tok["refreshToken"], "expires_at": float(tok["expiresAt"]) / 1000}
                if tok.get("refreshToken") and tok.get("expiresAt")
                else {}
            )
            self._store(pending["provider"], tok["accessToken"], meta)
            return {"state": "connected", "checked": res.get("status") == "accepted"}
        got = _github_post(GITHUB_TOKEN_URL, {"client_id": app.client_id,
                                              "device_code": pending["device_code"],
                                              "grant_type": DEVICE_GRANT})  # fmt: skip
        error = got.get("error")
        if error in ("authorization_pending", "slow_down"):
            if error == "slow_down":
                pending["interval"] = int(got.get("interval") or pending["interval"] + 5)
                self._update_device(pending, pending)
            return {"state": "pending", "interval": pending["interval"]}
        self._update_device(pending, None)
        token = got.get("access_token")
        if error or not isinstance(token, str):
            raise CredentialError(
                "GitHub didn't sign you in"
                + (" (you declined)" if error == "access_denied" else "")
                + ": sign in again"
            )
        checked = check_key(token, pending["provider"])
        self._store(pending["provider"], token, _expiry(got))
        return {"state": "connected", "checked": checked}

    def _github_expiry(self, data: dict) -> float:
        """When the Copilot token in data runs out, or 0.0 for one that doesn't."""
        meta = (data.get(META) or {}).get(COPILOT) or {}
        return float(meta.get("expires_at") or 0)

    def _refresh_due(self, data: dict) -> bool:
        """Whether the Copilot token in data expires within REFRESH_EARLY and can be refreshed:
        the server's GitHub App has the secret for it."""
        expires = self._github_expiry(data)
        if not expires or time.time() < expires - REFRESH_EARLY:
            return False
        if self.github is None or not self.github.client_secret:
            return False  # runs out: its runs say to sign in again
        return bool(data[META][COPILOT].get("refresh_token"))

    @property
    def refresh_path(self) -> Path:
        """What a refresh of the GitHub token locks. Not the key file: the account can still
        change its keys while GitHub answers."""
        return self.path.with_name(REFRESH_FILE)

    def _fresh_github_token(self, data: dict) -> str:
        """The Copilot token in data, refreshed first when that is due (_refresh_due). A refresh
        token works once, so one thread of one process refreshes at a time, and whoever waited
        for it takes the token it saved."""
        token = str(data.get(COPILOT) or "")
        if not self._refresh_due(data):
            return token
        with ExitStack() as held:
            try:
                held.enter_context(locked(self.refresh_path, wait=REFRESH_WAIT))
            except OSError:  # still taken, or a folder that couldn't keep the new token either
                return str(self._read_local_or_empty().get(COPILOT) or token)
            data = self._read_local_or_empty()
            saved = str(data.get(COPILOT) or "")
            if not saved:  # disconnected meanwhile
                return token
            return self._refresh_github_token(data) if self._refresh_due(data) else saved

    def _refresh_github_token(self, data: dict) -> str:
        """Refresh the Copilot token in data with GitHub and save the new one; the one in data
        when that fails. Only for the holder of refresh_path's lock."""
        token = str(data[COPILOT])
        meta = data[META][COPILOT]
        if model_backends.available():
            try:
                refreshed = model_backends.refresh_github(
                    {
                        "accessToken": token,
                        "refreshToken": meta["refresh_token"],
                        "expiresAt": self._github_expiry(data) * 1000,
                    },
                    self.github.client_id,
                    self.github.client_secret,
                )
            except model_backends.ModelBackendsError:
                return token
            new_access = str(refreshed.get("accessToken") or "")
            if not new_access or new_access == token:
                return token
            new_meta = (
                {
                    "refresh_token": refreshed["refreshToken"],
                    "expires_at": float(refreshed["expiresAt"]) / 1000,
                }
                if refreshed.get("refreshToken") and refreshed.get("expiresAt")
                else {}
            )
            self._store(COPILOT, new_access, new_meta, replacing=token)
            return new_access
        form = {"client_id": self.github.client_id, "client_secret": self.github.client_secret,
                "grant_type": "refresh_token", "refresh_token": meta["refresh_token"]}  # fmt: skip
        try:
            got = _github_post(GITHUB_TOKEN_URL, form)
        except CredentialError:  # GitHub unreachable: the run says if the token ran out
            return token
        if not isinstance(got.get("access_token"), str):
            return token
        self._store(COPILOT, got["access_token"], _expiry(got), replacing=token)
        return got["access_token"]

    def _write_private(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(path.name + ".part")
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        retrying(lambda: os.replace(part, path))

    def start_oauth(self, provider_id: str, callback: str) -> str:
        """Begin connecting a provider by signing in: the link to send the person to, which
        comes back to callback with a code finish_oauth exchanges for a key. The PKCE verifier
        and state are kept encrypted beside the keys until then."""
        wanted = provider(provider_id)
        fernet = self._need_fernet("keep your own AI key")
        if wanted.signin != "oauth":
            raise CredentialError(
                f"{wanted.label} doesn't connect by this sign-in: paste an API key"
            )
        if model_backends.available():
            try:
                url, mb_pending = model_backends.start_oauth(callback)
                verifier = str(mb_pending["verifier"])
                state = str(mb_pending["state"])
            except model_backends.ModelBackendsError as e:
                raise CredentialError(str(e)) from None
        else:
            verifier = secrets.token_urlsafe(64)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            state = secrets.token_urlsafe(24)
            query = {
                "callback_url": callback,
                "code_challenge": challenge.decode("ascii").rstrip("="),
                "code_challenge_method": "S256",
                "state": state,
            }
            url = f"{OPENROUTER_AUTH_URL}?{urlencode(query)}"
        pending = {"provider": wanted.id, "verifier": verifier, "state": state,
                   "at": time.time()}  # fmt: skip
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.oauth_path.with_name(OAUTH_FILE + ".part")
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(fernet.encrypt(json.dumps(pending).encode("ascii")))
        os.replace(part, self.oauth_path)
        return url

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

    # --- the monthly caps the account set on its own keys, kept beside them, not in them:
    # {"monthly_usd": for every provider without one of its own, "providers": {id: its own}},
    # each USD or null for no cap, and left out where the model list's limits apply. A file
    # from before caps were per provider holds monthly_usd alone.

    @property
    def cap_path(self) -> Path:
        return self.path.with_name(CAP_FILE)

    def cap(self) -> float | None:
        """The account's monthly cap in USD on each provider without one of its own (caps),
        math.inf for no cap, or None when it has set none (or the file can't be read): the
        model list's limits apply."""
        return _saved_cap(self._saved_caps(), "monthly_usd")

    def caps(self) -> dict[str, float]:
        """The monthly caps the account set for one provider each, {provider id: USD, or
        math.inf for no cap}, which win over cap() there."""
        saved = self._saved_caps().get("providers")
        saved = saved if isinstance(saved, dict) else {}
        return {p: c for p in PROVIDER_KEY_VARS if (c := _saved_cap(saved, p)) is not None}

    def _saved_caps(self) -> dict:
        try:
            saved = json.loads(self.cap_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return saved if isinstance(saved, dict) else {}

    def set_cap(self, usd: float | None, provider_id: str | None = None) -> None:
        """Set the monthly cap on one provider's key, or with no provider on every one's,
        replacing any set for one: an amount in USD, or None for no cap. CredentialError for
        anything else, or a provider whose use has no price here (a plan)."""
        if provider_id is not None and provider_id not in PROVIDER_KEY_VARS:
            raise CredentialError("a cap is for a provider you connect with an API key")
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
        with self._lock:
            saved: dict = {"monthly_usd": usd}
            if provider_id is not None:
                saved = self._saved_caps()
                others = saved.get("providers")
                others = others if isinstance(others, dict) else {}
                saved["providers"] = others | {provider_id: usd}
            self.cap_path.parent.mkdir(parents=True, exist_ok=True)
            part = self.cap_path.with_name(CAP_FILE + ".part")
            part.write_text(json.dumps(saved), encoding="utf-8")
            os.replace(part, self.cap_path)

    def user_ai(self) -> dict:
        """The UserAi structure for `model-backends` `forUser`."""
        data = self._read()
        user: dict = {"keys": self._own_env(data)}
        if self._claude_on():
            user["claudeConfigDir"] = str(self.claude.folder)
        if COPILOT in self._keys(data):
            user["copilotToken"] = self._fresh_github_token(data)
        return user

    def environ(self, among: tuple[str, ...] = AGENT_ORDER) -> dict[str, str]:
        """The settings a run on its own AI gets: each key, each plan's login (logins), the
        flag that keeps it to them, its monthly caps (blank: the model list's), what its packet
        agent signs in with (OWN_AGENT_VAR, one of `among`), and every server AI sign-in, GitHub
        token and the secret blanked. CredentialError when it has none, or its keys can't be
        read."""
        data = self._read()  # once: a profile in the portal can change between two readings
        keys, logins = self._own_env(data), self._logins(data)
        if not keys and not logins:
            raise CredentialError("no AI key is saved")
        cap = self.cap()
        agent = self._agent_provider(data, among) or ""
        pref = self._preferred(data) or ""
        env = dict.fromkeys((*SERVER_AI_VARS, *GITHUB_TOKEN_VARS, SECRET_VAR), "") | keys
        for login in logins.values():
            env |= login
        env |= {
            OWN_KEY_VAR: "1",
            OWN_CAP_VAR: "" if cap is None else _cap_text(cap),
            OWN_CAPS_VAR: ",".join(f"{p}={_cap_text(c)}" for p, c in self.caps().items()),
            OWN_AGENT_VAR: agent,
            OWN_LOGINS_VAR: ",".join(logins),
            OWN_PROVIDER_VAR: pref,
        }
        if agent == OPENROUTER:
            or_env = _openrouter_agent_env(keys[PROVIDERS[OPENROUTER].env])
            env |= OPENROUTER_AGENT_MODELS | or_env
        return env


def _saved_cap(saved: Mapping[str, object], key: str) -> float | None:
    """The cap ai-cap.json holds under key: USD, math.inf for null (no cap), or None when it
    holds none there or something that isn't one."""
    if key not in saved:
        return None
    usd = saved[key]
    if usd is None:
        return math.inf
    if isinstance(usd, bool) or not isinstance(usd, int | float):
        return None
    return float(usd) if math.isfinite(usd) and 0 < usd <= MAX_CAP else None


def _cap_text(cap: float) -> str:
    return NO_CAP if cap == math.inf else f"{cap:.10g}"


def _openrouter_agent_env(key: str) -> dict[str, str]:
    """What Claude Code needs to sign in to Claude through OpenRouter with key: from
    model-backends when it is here, and as written out here when it isn't or its bridge fails."""
    if model_backends.available():
        try:
            return model_backends.user_env(openrouter_key=key)["openrouterClaude"]
        except (model_backends.ModelBackendsError, KeyError):
            pass
    return {
        "ANTHROPIC_BASE_URL": OPENROUTER_ANTHROPIC_URL,
        "ANTHROPIC_AUTH_TOKEN": key,
        "ANTHROPIC_API_KEY": "",
    }


def check_key(key: str, provider_id: str = ANTHROPIC, timeout: float = KEY_CHECK_TIMEOUT) -> bool:
    """Whether the provider accepts key, with a request that bills no tokens (listing its
    models, or reading the key's own limits on OpenRouter): True when it does, False when it
    couldn't be asked (offline, a timeout, a busy or failing API). CredentialError when it
    refuses the key."""
    wanted = provider(provider_id)
    if wanted.catalog and model_backends.available():
        try:
            return model_backends.check_key(wanted.id, key, timeout=timeout)
        except model_backends.ModelBackendsError as e:
            if e.kind in ("refused", "wrong_key"):
                if wanted.id == ANTHROPIC:
                    raise CredentialError(
                        "Anthropic refused that key: check it was copied whole, hasn't been "
                        "revoked, and belongs to an organization with API access "
                        "(console.anthropic.com)"
                    ) from None
                raise CredentialError(
                    f"{wanted.label} refused that key: check it was copied whole and hasn't "
                    f"been revoked ({wanted.key_url})"
                ) from None
            return False
    if wanted.auth == "bearer":
        headers = {"Authorization": f"Bearer {key}"}
    else:
        headers = {wanted.auth: key}
    if wanted.id == ANTHROPIC:
        headers["anthropic-version"] = ANTHROPIC_VERSION
    headers["User-Agent"] = http.USER_AGENT  # GitHub's API refuses a request without one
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


def _github_post(url: str, form: dict, timeout: float = KEY_CHECK_TIMEOUT) -> dict:
    """POST a form to GitHub's OAuth endpoints and read its JSON answer (errors come back as
    {"error": ...} with a 200). GitHubUnreachable when GitHub can't be reached or is failing."""
    request = Request(
        url,
        data=urlencode(form).encode("ascii"),
        headers={"Accept": "application/json", "User-Agent": http.USER_AGENT},
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as reply:
            data = json.loads(reply.read())
    except HTTPError as e:
        if e.code >= 500:
            raise GitHubUnreachable(f"GitHub is failing (HTTP {e.code}): try again") from None
        raise CredentialError(
            f"GitHub refused the sign-in (HTTP {e.code}): sign in again"
        ) from None
    except (OSError, ValueError):
        raise GitHubUnreachable("couldn't reach GitHub: try again") from None
    return data if isinstance(data, dict) else {}


def _expiry(got: dict) -> dict:
    """How to refresh a GitHub token that expires (a GitHub App's), or {} for one that doesn't."""
    if not got.get("refresh_token") or not got.get("expires_in"):
        return {}
    return {"refresh_token": got["refresh_token"],
            "expires_at": time.time() + float(got["expires_in"])}  # fmt: skip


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


def credential(
    folder: Path,
    environ: Mapping[str, str] | None = None,
    make: Callable[..., Credential] = Credential,
) -> Credential:
    """The account's Credential, encrypted with SECRET_VAR from the environment, with the
    server's GitHub App (github_app) and the account's own Claude Code sign-in folder."""
    from .claude_login import ClaudeLogin

    env = os.environ if environ is None else environ
    claude = ClaudeLogin(Path(folder), environ=env)
    return make(folder, env.get(SECRET_VAR), github=github_app(env), claude=claude)


# --- copying a single-user setup's files into one account ---


def _job_count(db: Path) -> int:
    with JobDB(db, create=False) as jobs:
        return len(jobs.list())


def _own_jobs(db: Path) -> str:
    """The jobs an account's database holds, in words, the ones it removed counted too: they
    are still its history, and `restore` puts them back. "" when it has none."""
    with JobDB(db, create=False) as jobs:
        counts = [(len(jobs.list()), "job"), (len(jobs.list(removed=True)), "removed job")]
    return " and ".join(_plural(n, word) for n, word in counts if n)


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
    are. AccountError, before anything is copied, when the account already has jobs (removed
    ones too), packets or interview prep, or when there is no database to copy."""
    db = Path(db)
    if not db.is_file():
        raise AccountError(f"No job database at {db}")
    if paths.db.is_file():
        try:
            own = _own_jobs(paths.db)
        except DBError as e:
            raise AccountError(f"can't read the account's database {paths.db}: {e}") from e
        if own:
            raise AccountError(
                f"the account already has {own} in {paths.db}, which the import would replace; "
                "nothing was copied"
            )
    if paths.applications.is_dir() and any(paths.applications.iterdir()):
        raise AccountError(
            f"the account already has packets in {paths.applications}; nothing was copied"
        )
    # Prep is kept by job id, so what an earlier job left would show under an imported one.
    prep = paths.db.with_name(prep_file.STORE_FILE)
    try:
        saved = prep_file.read(prep)
    except OSError as e:
        raise AccountError(f"can't read the account's interview prep {prep}: {e}") from e
    if saved:
        raise AccountError(
            f"the account already has interview prep in {prep}, which would show under the "
            "imported jobs; nothing was copied. Move that file out of the folder, then import again"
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
    applicant and browser profile and run logs. The account's next folder then has another name
    (own_paths): a running server sees by it that this one is gone, and what its runs still
    write never reaches the next person. AccountError when it has no folder, or when something
    in it couldn't be deleted (a file in use)."""
    from .apply import remove_tree  # apply is heavy; only removing an account needs it

    if not paths.folder.is_dir():
        raise AccountError(f"no account folder at {paths.folder}")
    if not remove_tree(paths.folder):
        raise AccountError(
            f"couldn't delete everything in {paths.folder} (a file is in use?): stop the app "
            "and run it again"
        )
    name, _, number = paths.folder.name.partition("-")
    record = paths.folder.with_name(name + REMOVED)
    part = record.with_name(record.name + ".part")
    try:
        part.write_text(number or "1", encoding="ascii")
        retrying(lambda: os.replace(part, record))  # whole or not at all: the server reads it
    except OSError as e:
        raise AccountError(
            f"deleted {paths.folder}, but couldn't write {record.name} beside it ({e}): restart "
            "the app before you invite this account again"
        ) from e
