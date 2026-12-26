"""The applicant profile `apply --fill` types into application forms (applicant.yaml).

It holds only what the person states: name, email, phone, links, where they live and work now,
and the work-authorization and relocation answers they choose to give. Anything it leaves out
stays blank on the form for them to answer. The file is personal, so it is gitignored; the
docs/APPLY.md shows its shape.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import yaml

# The links a form may ask for, by the profile's key.
LINKS = ("linkedin", "github", "website", "portfolio", "twitter", "exhibitions")
# Work-authorization answers, by the profile's key: "authorized" to work in the job's country,
# and whether the person will need visa "sponsorship" now or later.
ANSWERS = ("authorized", "sponsorship")
_REQUIRED = ("first_name", "last_name", "email")
_TEXT = (*_REQUIRED, "preferred_name", "phone", "location", "current_company", "experience_level")
_LISTS = ("skills", "certifications", "licenses")
_KEYS = (*_TEXT, *_LISTS, "work_history", "links", "work_authorization", "relocate")
_YES_NO = {"yes": True, "no": False}


class ApplicantError(ValueError):
    """An applicant profile that is missing or doesn't make sense."""


@dataclass(frozen=True)
class Applicant:
    first_name: str
    last_name: str
    email: str
    phone: str = ""
    preferred_name: str = ""
    location: str = ""  # where they live now, as they'd type it: "Burlington, VT"
    current_company: str = ""
    experience_level: str = ""
    skills: tuple[str, ...] = ()
    certifications: tuple[str, ...] = ()
    licenses: tuple[str, ...] = ()
    work_history: tuple[dict[str, str], ...] = ()
    links: dict[str, str] = field(default_factory=dict)  # by LINKS key
    authorized: bool | None = None  # None: not stated, so never filled
    sponsorship: bool | None = None
    relocate: bool | None = None  # willing to relocate for a job; None: not stated

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}"


def profile_path(root: Path, environ: Mapping[str, str] | None = None) -> Path:
    """JOB_PIPELINE_APPLICANT (relative to the project unless absolute), else applicant.yaml in the
    project."""
    env = os.environ if environ is None else environ
    value = (env.get("JOB_PIPELINE_APPLICANT") or "").strip()
    return root / Path(value).expanduser() if value else root / "applicant.yaml"


def _text(data: dict, key: str, where: str) -> str:
    value = data.get(key)
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise ApplicantError(f"{where}: {key} must be text")
    return str(value).strip()


def _mapping(value: object, key: str, where: str, allowed: tuple[str, ...]) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ApplicantError(f"{where}: {key} must be a mapping of {', '.join(allowed)}")
    for k in value:
        if k not in allowed:
            raise ApplicantError(
                f"{where}: unknown key '{k}' under {key} (one of {', '.join(allowed)})"
            )
    return value


def _string_list(value: object, key: str, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",")]
        return tuple(dict.fromkeys(p for p in items if p))
    if not isinstance(value, list):
        raise ApplicantError(f"{where}: {key} must be a list of text items")
    out: dict[str, str] = {}
    for item in value:
        if isinstance(item, bool) or not isinstance(item, str | int):
            raise ApplicantError(f"{where}: {key} entries must be text")
        text = " ".join(str(item).split())
        if text:
            out.setdefault(text.lower(), text)
    return tuple(out.values())


def _work_history(value: object, where: str) -> tuple[dict[str, str], ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ApplicantError(f"{where}: work_history must be a list of entries")
    out: list[dict[str, str]] = []
    for item in value:
        if isinstance(item, str):
            title = " ".join(item.split())
            if title:
                out.append({"title": title, "description": ""})
        elif isinstance(item, dict):
            title = _text(item, "title", f"{where}: work_history")
            desc = _text(item, "description", f"{where}: work_history")
            if title or desc:
                entry = {"title": title, "description": desc}
                for key in ("company", "start", "end"):  # only those it gives
                    if text := _text(item, key, f"{where}: work_history"):
                        entry[key] = text
                out.append(entry)
        else:
            raise ApplicantError(f"{where}: work_history entries must be text or mappings")
    return tuple(out)


def _answer(value: object, key: str, where: str) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    answer = _YES_NO.get(str(value).strip().lower())
    if answer is None:
        raise ApplicantError(f"{where}: {key} must be yes or no")
    return answer


def load(path: Path) -> Applicant:
    """The profile at path; ApplicantError names the problem with a missing or bad file."""
    where = str(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise ApplicantError(f"{where} not found: copy the example in docs/APPLY.md") from None
    except yaml.YAMLError as e:
        raise ApplicantError(f"{where} isn't valid YAML: {e}") from None
    return parse(data, where)


def parse(data: object, where: str) -> Applicant:
    """The profile in data (a loaded applicant.yaml); ApplicantError, naming where, says what's
    wrong with it."""
    if not isinstance(data, dict):
        raise ApplicantError(f"{where} must be a mapping of {', '.join(_KEYS)}")
    for k in data:
        if k not in _KEYS:
            raise ApplicantError(f"{where}: unknown key '{k}' (one of {', '.join(_KEYS)})")
    text = {k: _text(data, k, where) for k in _TEXT}
    for k in _REQUIRED:
        if not text[k]:
            raise ApplicantError(f"{where}: {k} is required")
    if "@" not in text["email"].strip("@"):
        raise ApplicantError(f"{where}: email doesn't look like an address: {text['email']}")
    links = {}
    for k, v in _mapping(data.get("links"), "links", where, LINKS).items():
        url = _text({k: v}, k, f"{where}: links")
        if url and not url.lower().startswith(("https://", "http://")):
            raise ApplicantError(f"{where}: links.{k} must be a full http(s) address: {url}")
        if url:
            links[k] = url
    auth = _mapping(data.get("work_authorization"), "work_authorization", where, ANSWERS)
    lists = {k: _string_list(data.get(k), k, where) for k in _LISTS}
    return Applicant(
        **text,
        **lists,
        work_history=_work_history(data.get("work_history"), where),
        links=links,
        authorized=_answer(auth.get("authorized"), "work_authorization.authorized", where),
        sponsorship=_answer(auth.get("sponsorship"), "work_authorization.sponsorship", where),
        relocate=_answer(data.get("relocate"), "relocate", where),
    )
