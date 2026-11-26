"""Who is signed in to `job-pipeline ui`, where their files are, and whether they may use the
server's AI login.

Every Cloudflare Access email (or service token) is an account with its own folder under the
profiles folder, `profiles/<key>/`: its job database, prefs, setup survey, application packets,
applicant profile, browser profile and run logs. Every account is the same: nothing in one
account's folder is read for another, and none of them uses the server's own --db or packets.
`job-pipeline import-account` copies those into one account once (import_files).

The AI that apply, scan's classifier and the survey's drafts use runs on the server's own CLI
login (claude or copilot), so it is spent only for the accounts AI_ALLOWED_EMAILS lists, or for
everyone signed in with "*". An account may instead save its own Anthropic API key (Credential):
it is encrypted with the server's JOB_PIPELINE_SECRET_KEY in the account's folder, and that
account's runs then use it and none of the server's AI logins.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from .db import DBError, JobDB
from .llm import API_KEY_VARS, OWN_KEY_VAR

AI_VAR = "AI_ALLOWED_EMAILS"
EVERYONE = "*"
SECRET_VAR = "JOB_PIPELINE_SECRET_KEY"  # the Fernet key own AI keys are encrypted with
CREDENTIAL_FILE = "ai-key.enc"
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
    )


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

    def save(self, key: str) -> None:
        """Encrypt and save key, replacing any saved before."""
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
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.path.with_name(self.path.name + ".part")
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(self._fernet.encrypt(key.encode("ascii")))
        os.replace(part, self.path)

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

    def environ(self) -> dict[str, str]:
        """The settings a run on this key gets: the key, the flag that keeps it to the key, and
        every server AI sign-in (and the secret) blanked."""
        return dict.fromkeys((*SERVER_AI_VARS, SECRET_VAR), "") | {
            KEY_VAR: self.key(),
            OWN_KEY_VAR: "1",
        }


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
