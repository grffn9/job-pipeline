"""Who is signed in to `job-pipeline ui`, where their files are, and whether they may use the
server's AI account.

Every Cloudflare Access email (or service token) is an account with its own folder under the
profiles folder, `profiles/<key>/`: its job database, prefs, setup survey, application packets,
applicant profile, browser profile and run logs. Nothing in one account's folder is read for
another.

The owner is the one exception: their account uses the paths the server was started with
(`--db`, JOB_PIPELINE_APPLICATIONS and the rest), the same files the command line uses, so a
single-user setup keeps its data. Their survey still lives in their profiles folder.

The AI that apply, scan's classifier and the survey's drafts use runs on the server's own CLI
login (claude or copilot), so it is spent only for the accounts AI_ALLOWED_EMAILS lists: by
default the owner alone, "*" for everyone signed in.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

OWNER_VAR = "JOB_PIPELINE_OWNER"
AI_VAR = "AI_ALLOWED_EMAILS"
EVERYONE = "*"


class AccountError(Exception):
    """A signed-in identity with neither an email nor a service token name."""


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
    prefs: Path | None  # None: the prefs the server was started with (the owner's)
    applications: Path
    onboarding: Path
    applicant: Path
    browser_profile: Path
    runs: Path
    shared: bool = False  # the owner's: the server's configured paths, shared with the CLI

    def environ(self) -> dict[str, str]:
        """The settings a `job-pipeline` run for this account gets, so it reads and writes
        this account's files and nobody else's."""
        env = {"JOB_PIPELINE_DB": str(self.db)}
        if self.prefs is not None:
            env["JOB_PIPELINE_PREFS"] = str(self.prefs)
        return env | {
            "JOB_PIPELINE_APPLICATIONS": str(self.applications),
            "JOB_PIPELINE_APPLICANT": str(self.applicant),
            "JOB_PIPELINE_BROWSER_PROFILE": str(self.browser_profile),
            "JOB_PIPELINE_RUNS": str(self.runs),
        }

    def prepare(self) -> None:
        """Make the account's folder, and an empty prefs file (the defaults) the first time,
        so its runs can be pointed at one."""
        self.folder.mkdir(parents=True, exist_ok=True)
        if self.prefs is not None and not self.prefs.exists():
            self.prefs.parent.mkdir(parents=True, exist_ok=True)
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
        applicant=folder / "applicant.yaml",
        browser_profile=folder / "browser-profile",
        runs=folder / "runs",
    )


@dataclass(frozen=True)
class Policy:
    owner: str | None  # the owner's email, lower case; None: every account is its own
    ai_users: frozenset[str] | None  # who may use the server's AI account; None: everyone

    def is_owner(self, user: Mapping) -> bool:
        email = user.get("email")
        return (
            self.owner is not None
            and isinstance(email, str)
            and email.strip().lower() == self.owner
        )

    def may_use_ai(self, user: Mapping) -> bool:
        if self.ai_users is None:
            return True
        try:
            return identity(user) in self.ai_users
        except AccountError:
            return False


def _emails(text: str) -> list[str]:
    return [e.strip().lower() for e in text.split(",") if e.strip()]


def policy(
    environ: Mapping[str, str] | None = None,
    allowed_emails: frozenset[str] = frozenset(),
    development_email: str | None = None,
) -> Policy:
    """Who owns the server's own files and who may use its AI account.

    The owner is JOB_PIPELINE_OWNER; else the development bypass's email; else the only
    email in ALLOWED_EMAILS when there is exactly one. With several and none named, nobody
    owns them and every account starts empty. AI_ALLOWED_EMAILS lists the AI users ("*":
    everyone); unset, it is the owner alone.
    """
    env = os.environ if environ is None else environ
    owner = (env.get(OWNER_VAR) or "").strip().lower() or None
    if owner is None and development_email:
        owner = development_email.strip().lower()
    if owner is None and len(allowed_emails) == 1:
        owner = next(iter(allowed_emails)).strip().lower()
    listed = (env.get(AI_VAR) or "").strip()
    if listed == EVERYONE:
        ai_users = None
    elif listed:
        ai_users = frozenset(_emails(listed))
    else:
        ai_users = frozenset({owner}) if owner else frozenset()
    return Policy(owner, ai_users)
