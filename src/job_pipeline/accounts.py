"""Who is signed in to `job-pipeline ui`, where their files are, and whether they may use the
server's AI login.

Every Cloudflare Access email (or service token) is an account with its own folder under the
profiles folder, `profiles/<key>/`: its job database, prefs, setup survey, application packets,
applicant profile, browser profile and run logs. Every account is the same: nothing in one
account's folder is read for another, and none of them uses the server's own --db or packets.
`job-pipeline import-account` copies those into one account once (import_files), and the
command line's --account works on an account that is already there (existing); each folder's
account.json names whose it is, so `job-pipeline accounts` can list them (listing).

The AI that apply, scan's classifier and the survey's drafts use runs on the server's own CLI
login (claude or copilot), so it is spent only for the accounts AI_ALLOWED_EMAILS lists, or for
everyone signed in with "*". An account may instead save its own Anthropic API key (Credential):
it is encrypted with the server's JOB_PIPELINE_SECRET_KEY in the account's folder, and that
account's runs then use it and none of the server's AI logins.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from cryptography.fernet import Fernet, InvalidToken

from . import http  # noqa: F401  (verifies TLS with the OS trust store, as every fetch here does)
from .db import DBError, JobDB
from .llm import API_KEY_VARS, NO_CAP, OWN_CAP_VAR, OWN_KEY_VAR

AI_VAR = "AI_ALLOWED_EMAILS"
EVERYONE = "*"
ACCOUNT_FILE = "account.json"  # in each account's folder: {"identity": its email or token name}
SECRET_VAR = "JOB_PIPELINE_SECRET_KEY"  # the Fernet key own AI keys are encrypted with
CREDENTIAL_FILE = "ai-key.enc"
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
    everyone signed in. Unset: nobody, except the development bypass's own user locally."""
    env = os.environ if environ is None else environ
    listed = (env.get(AI_VAR) or "").strip()
    if listed == EVERYONE:
        return Policy(None)
    if listed:
        return Policy(frozenset(e.strip().lower() for e in listed.split(",") if e.strip()))
    if development_email:
        return Policy(frozenset({development_email.strip().lower()}))
    return Policy(frozenset())


# --- an account's own AI key ---


class CredentialError(Exception):
    """No server secret to encrypt with, a key that isn't an Anthropic API key, or a saved one
    that can't be read."""


class Credential:
    """One account's own Anthropic API key, encrypted at rest in its folder with the server's
    secret. Never sent to the page: saved(), not the key, is what it shows."""

    def __init__(self, folder: Path, secret: str | None):
        self.path = Path(folder) / CREDENTIAL_FILE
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
        return self.path.is_file()

    def save(self, key: str) -> bool:
        """Check key with Anthropic, then encrypt and save it, replacing any saved before.
        True when Anthropic accepted it, False when it couldn't be checked (it is saved
        anyway); CredentialError, with nothing saved, when Anthropic refuses it."""
        if self._fernet is None:
            raise CredentialError(
                f"this server can't keep your own AI key: its owner hasn't set {SECRET_VAR}"
            )
        key = (key or "").strip() if isinstance(key, str) else ""
        if not API_KEY_RE.fullmatch(key):
            raise CredentialError(
                "that isn't an Anthropic API key: paste one that starts with sk-ant- from "
                "console.anthropic.com (a Claude subscription sign-in token won't work)"
            )
        checked = check_key(key)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.path.with_name(self.path.name + ".part")
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(self._fernet.encrypt(key.encode("ascii")))
        os.replace(part, self.path)
        return checked

    def remove(self) -> None:
        """Delete the saved key from disk, if there is one."""
        self.path.unlink(missing_ok=True)

    def key(self) -> str:
        """The saved key. CredentialError when none is saved or it can't be decrypted."""
        if self._fernet is None:
            raise CredentialError(f"can't read your AI key: the server has no {SECRET_VAR}")
        try:
            return self._fernet.decrypt(self.path.read_bytes()).decode("ascii")
        except FileNotFoundError:
            raise CredentialError("no AI key is saved") from None
        except (InvalidToken, UnicodeDecodeError):
            raise CredentialError(
                "can't read your saved AI key (the server's secret changed): save it again"
            ) from None

    # --- the monthly cap the account set on its own key, kept beside it, not in it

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
        """The settings a run on this key gets: the key, the flag that keeps it to the key, its
        monthly cap (blank: the model list's), and every server AI sign-in (and the secret)
        blanked."""
        cap = self.cap()
        return dict.fromkeys((*SERVER_AI_VARS, SECRET_VAR), "") | {
            KEY_VAR: self.key(),
            OWN_KEY_VAR: "1",
            OWN_CAP_VAR: "" if cap is None else NO_CAP if cap == math.inf else f"{cap:g}",
        }


def check_key(key: str, timeout: float = KEY_CHECK_TIMEOUT) -> bool:
    """Whether Anthropic accepts key, by listing its models (no tokens billed): True when it
    does, False when it couldn't be asked (offline, a timeout, a busy or failing API).
    CredentialError when it refuses the key."""
    request = Request(
        KEY_CHECK_URL,
        headers={"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION},
        method="GET",
    )
    try:
        with urlopen(request, timeout=timeout):
            return True
    except HTTPError as e:
        if e.code in (401, 403):
            raise CredentialError(
                "Anthropic refused that key: check it was copied whole, hasn't been revoked, "
                "and belongs to an organization with API access (console.anthropic.com)"
            ) from None
        return False
    except (OSError, ValueError):  # URLError and timeouts are OSErrors
        return False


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
