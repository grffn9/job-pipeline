"""Fill prefs.yaml and the applicant profile (applicant.yaml) from the setup survey's answers.

prefs.yaml gets its home, commute tiers, rank order and job titles from the survey: the basics'
home, the tiers drafted around it, the priorities mapped onto the rank keys (pay is comp,
location and commute is location, benefits is benefits, mission and impact is mission,
company size is size, fit with your experience is fit, then whatever the file already ranks),
the job titles in the person's order, the company types in their order and the kind each listed
company was drafted as (company_types and employer_types, for the size key),
filters.workplace from the ways of working picked, and mission from the causes the person named.
Priorities no rank key measures yet stay in the answers and are listed
as not used. The applicant profile gets the name, email, home (city and state, as its location),
links, work-authorization answers and willingness to relocate the person gave, nothing they left
blank.

Each file keeps every other key and its comments. A value already in a file that the survey
would change is replaced only when the survey wrote it (each key it wrote is recorded beside the
answers, for as long as the file still holds that value) or with force: otherwise that file is
held, unchanged, and the change is listed as a conflict. An answer the person clears takes the
value the survey wrote for it back out of the applicant profile, so each form asks them again.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path

from . import applicant
from .onboarding import (
    Onboarding,
    credentials,
    home,
    prefs_for_answers,
    skills_answered,
    unused_priorities,
)
from .prefs import (
    RETIRED_RANK_KEYS,
    WORKPLACES,
    Prefs,
    changing,
    parse_prefs,
    read_mapping,
    write_held,
)

PREFS_KEYS = ("home", "commute", "hybrid_only", "rank", "titles", "fields",
              "experience_level", "degree", "skills", "certifications", "company_types",
              "employer_types", "filters.workplace", "mission")  # fmt: skip
_YES_NO_KEYS = ("work_authorization.", "relocate")  # yes/no answers, by dotted key or prefix


@dataclass(frozen=True)
class Change:
    path: Path  # the file it is in
    key: str  # its key there, dotted when nested: "links.github"
    old: object  # None: not set
    new: object  # None: taken out
    conflict: bool = False  # replaces a value the person wrote themselves


@dataclass
class Result:
    changes: list[Change] = field(default_factory=list)
    written: list[Path] = field(default_factory=list)
    held: list[Path] = field(default_factory=list)  # left unchanged over a conflict
    unused: list[str] = field(default_factory=list)  # priorities no rank key measures yet
    notes: list[str] = field(default_factory=list)

    @property
    def conflicts(self) -> list[Change]:
        return [c for c in self.changes if c.conflict]

    def view(self) -> dict:
        """The result as the page shows it: file names, not paths, and values as text."""
        return {
            "written": [p.name for p in self.written],
            "held": [p.name for p in self.held],
            "changes": [
                {
                    "file": c.path.name,
                    "key": c.key,
                    "old": shown(c.old),
                    "new": shown(c.new),
                    "conflict": c.conflict,
                }
                for c in self.changes
            ],  # fmt: skip
            "unused": self.unused,
            "notes": self.notes,
        }


def shown(value: object) -> str:
    """A value as one line of text: (not set), yes/no, [a, b], A: x, y; B: z."""
    if value is None:
        return "(not set)"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return f"[{', '.join(map(str, value))}]"
    if isinstance(value, dict):
        return "; ".join(f"{k}: {', '.join(map(str, v)) or '-'}" for k, v in value.items()) or "{}"
    return str(value)


def _stated(value: object) -> bool:
    return value not in (None, "", [], {})


# --- prefs.yaml ---


def _prefs_form(p: Prefs) -> dict:
    """The keys the survey sets (dotted when nested), as prefs.yaml writes them."""
    return {
        "home": p.home,
        "commute": {name: list(places) for name, places in p.commute},
        "hybrid_only": sorted(p.hybrid_only),
        "rank": list(p.rank),
        "titles": list(p.titles),
        "fields": list(p.fields),
        "experience_level": p.experience_level,
        "degree": p.degree,
        "skills": list(p.skills),
        "certifications": list(p.certifications),
        "company_types": list(p.company_types),
        "employer_types": dict(p.employer_types),
        "filters.workplace": [w for w in WORKPLACES if w in p.workplace],
        "mission": p.mission,
    }


def _reorders(key: str, old: object, new: object) -> bool:
    """Whether new replaces old rather than adding to it: a rank that only puts keys old didn't
    rank ahead of it keeps the person's own order, so it isn't a different value."""
    if key == "rank" and isinstance(old, list) and isinstance(new, list):
        return [k for k in new if k in old] != old
    return True


def _prefs_changes(path: Path, answers: dict, commute: dict | None, ours: dict) -> list[Change]:
    raw = read_mapping(path)
    base = parse_prefs(raw)
    now = _prefs_form(base)

    def theirs(key: str) -> bool:  # set in the file, and not by the survey last time
        return _stated(_get(raw, key)) and now[key] != ours.get(key)

    # A commute table the survey wrote, or none, is drawn from the latest answers and drafted
    # tiers; one the person wrote is kept while the home stays the same.
    start = replace(base, home="") if home(answers) and not theirs("commute") else base
    new = _prefs_form(prefs_for_answers(start, answers, commute))
    return [
        Change(
            path,
            key,
            now[key] if _stated(_get(raw, key)) else None,
            new[key],
            theirs(key) and _reorders(key, now[key], new[key]),
        )
        for key in PREFS_KEYS
        if new[key] != now[key]
    ]


def _prefs_now(path: Path) -> dict:
    return _prefs_form(parse_prefs(read_mapping(path)))


# --- applicant.yaml ---


def applicant_values(answers: dict) -> dict[str, object]:
    """The applicant profile values the survey's answers state, by dotted key: the basics'
    name (first word, then the rest as the last name), email and home (city and state, no ZIP,
    as the location), the links given and the work-authorization and relocation questions
    answered yes or no."""
    basics = answers.get("personal") if isinstance(answers.get("personal"), dict) else {}
    out: dict[str, object] = {}
    name = str(basics.get("name") or "").split()
    if name:
        out["first_name"] = name[0]
    if len(name) > 1:
        out["last_name"] = " ".join(name[1:])
    if basics.get("email"):
        out["email"] = str(basics["email"])
    if where := home(answers):
        out["location"] = where
    links = answers.get("links") if isinstance(answers.get("links"), dict) else {}
    for key in applicant.LINKS:
        if links.get(key):
            out[f"links.{key}"] = str(links[key])
    auth = answers.get("authorization") if isinstance(answers.get("authorization"), dict) else {}
    for key in applicant.ANSWERS:
        if isinstance(auth.get(key), bool):
            out[f"work_authorization.{key}"] = auth[key]
    moving = answers.get("location") if isinstance(answers.get("location"), dict) else {}
    if isinstance(moving.get("relocate"), bool):
        out["relocate"] = moving["relocate"]
    if isinstance(answers.get("experience"), str) and answers["experience"].strip():
        out["experience_level"] = answers["experience"].strip()
    if "education" in answers:
        out["certifications"] = credentials(answers)
    exps = answers.get("experiences") if isinstance(answers.get("experiences"), list) else []
    if "experiences" in answers:
        out["work_history"] = [
            {
                "title": str(e.get("title") or "").strip(),
                "description": str(e.get("description") or "").strip(),
            }
            | {k: str(e[k]).strip() for k in ("company", "start", "end") if e.get(k)}
            for e in exps
            if isinstance(e, dict) and (e.get("title") or e.get("description"))
        ]
    if skills_answered(answers) or "experiences" in answers:
        out["skills"] = skills_answered(answers)
    return out


def _get(data: dict, dotted: str) -> object:
    value: object = data
    for part in dotted.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    if dotted.startswith(_YES_NO_KEYS):
        yes_no = {"yes": True, "no": False}
        return value if isinstance(value, bool) else yes_no.get(str(value).strip().lower(), value)
    if isinstance(value, str | int) and not isinstance(value, bool):
        return str(value).strip()
    return value


def _set(data: dict, dotted: str, value: object) -> None:
    *parents, last = dotted.split(".")
    for part in parents:
        if not isinstance(data.get(part), dict):
            data[part] = {}
        data = data[part]
    data[last] = value


def _drop(data: dict, dotted: str) -> None:
    """Take a key out of data, and the mapping it was in once that is empty."""
    first, _, rest = dotted.partition(".")
    if rest:
        _drop(data[first], rest)
    if not rest or not data[first]:
        del data[first]


def _top_level(raw: dict, changes: list[Change]) -> tuple[dict, set[str]]:
    """The top-level keys of raw that changes touch, each as it is with the changes made in it
    ("filters" keeps its other filters), and those the changes leave nothing of: write_held's
    values and remove."""
    merged = copy.deepcopy(raw)
    for c in changes:
        if c.new is None:
            _drop(merged, c.key)
        else:
            _set(merged, c.key, c.new)
    tops = dict.fromkeys(c.key.split(".")[0] for c in changes)
    return {k: merged[k] for k in tops if k in merged}, {k for k in tops if k not in merged}


def _read_applicant(path: Path) -> dict:
    try:
        return read_mapping(path)
    except ValueError as e:  # not YAML, or not a mapping
        raise applicant.ApplicantError(str(e)) from None


def _withdrawn(path: Path, raw: dict, values: dict, mine: dict) -> list[Change]:
    """The values the survey wrote (mine) that raw still holds as written and the answers no
    longer state (values), each to take out. The keys every profile needs stay."""
    return [
        Change(path, key, old, None)
        for key, old in mine.items()
        if key not in values
        and key not in applicant.REQUIRED
        and _stated(old)
        and _get(raw, key) == old
    ]


def _applicant_now(path: Path, keys: Iterable[str]) -> dict:
    raw = _read_applicant(path)
    return {key: _get(raw, key) for key in keys}


# --- both ---


def _still_ours(ours: dict, now: dict) -> dict:
    """What the survey wrote earlier that the file (now) still holds as written."""
    return {key: value for key, value in ours.items() if key in now and now[key] == value}


def _surveys_keys(kept: dict, changes: list[Change]) -> set[str]:
    """The keys whose values are the survey's own once changes are written: those still as it
    wrote them (kept) and not taken out now, those it fills in now and the person's it replaces
    with force. One it only adds to (a rank keeping their order) stays theirs."""
    gone = {c.key for c in changes if c.new is None}
    return (set(kept) - gone) | {c.key for c in changes if c.old is None or c.conflict}


def sync(
    store: Onboarding,
    prefs_path: Path,
    applicant_path: Path | None,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> Result:
    """Bring prefs_path and applicant_path (None: no applicant profile) in line with the
    survey's answers, as the module docstring describes. A file with a conflict is held unless
    force; dry_run works out the changes and writes nothing. A file that can't be read raises
    (PrefsError or ApplicantError) before anything is written. Both files' locks are held from
    the reads to the writes (dry_run needs none), so of two at once, from the page and from
    `job-pipeline prefs from-survey`, the second starts from what the first wrote."""
    if dry_run:
        return _sync(store, prefs_path, applicant_path, force=force, dry_run=True)
    person = nullcontext() if applicant_path is None else changing(applicant_path)
    with changing(prefs_path), person:  # always in this order; the answers' own lock comes last
        return _sync(store, prefs_path, applicant_path, force=force, dry_run=False)


def _sync(
    store: Onboarding,
    prefs_path: Path,
    applicant_path: Path | None,
    *,
    force: bool,
    dry_run: bool,
) -> Result:
    answers = store.answers()
    # Earlier versions recorded every value in the files, the person's own included, outside
    # "wrote": those records say nothing about who wrote a value, so they are left out.
    ours = store.synced().get("wrote", {})
    if isinstance(rank := ours.get("prefs", {}).get("rank"), list):
        # parse_prefs leaves a retired key out of the file's rank, so leave it out of ours too:
        # else the survey's own rank would read as one the person changed.
        kept = [k for k in rank if k not in RETIRED_RANK_KEYS]
        ours = ours | {"prefs": ours["prefs"] | {"rank": kept}}
    result = Result(unused=unused_priorities(answers))

    # (file, its changes, the top-level keys to write and to take out, the check the file must
    # pass, which file)
    plans: list[tuple[Path, list[Change], dict, set[str], Callable[[dict], object], str]] = []
    prefs_changes = _prefs_changes(prefs_path, answers, store.commute(), ours.get("prefs", {}))
    values, gone = _top_level(read_mapping(prefs_path), prefs_changes)
    plans.append((prefs_path, prefs_changes, values, gone, parse_prefs, "prefs"))

    if applicant_path is not None:
        raw = _read_applicant(applicant_path)
        mine = ours.get("applicant", {})
        stated_now = applicant_values(answers)
        person = _withdrawn(applicant_path, raw, stated_now, mine)
        for key, new in stated_now.items():
            old = _get(raw, key)
            if old == new or (not _stated(old) and not _stated(new)):
                continue
            stated = _stated(old)
            person.append(Change(applicant_path, key, old if stated else None, new,
                                 stated and old != mine.get(key)))  # fmt: skip
        tops, gone = _top_level(raw, person)
        where = applicant_path.name
        try:
            if person:
                left = {key: value for key, value in raw.items() if key not in gone}
                applicant.parse(left | tops, where)
        except applicant.ApplicantError as e:
            result.notes.append(f"{where} not filled in: {str(e).removeprefix(where + ': ')}")
        else:
            plans.append((applicant_path, person, tops, gone,
                          lambda d: applicant.parse(d, where), "applicant"))  # fmt: skip

    record = dict(ours)
    for path, file_changes, values, gone, check, name in plans:
        result.changes += file_changes
        held = any(c.conflict for c in file_changes) and not force
        if held:
            result.held.append(path)
        if dry_run:
            continue
        mine = ours.get(name, {})
        keys = {*mine, *(c.key for c in file_changes)}
        now = _prefs_now if name == "prefs" else partial(_applicant_now, keys=keys)
        kept = _still_ours(mine, now(path))
        if held or not file_changes:
            if kept != mine:  # changed by hand since: theirs from now on, even if changed back
                record[name] = kept
            continue
        own = _surveys_keys(kept, file_changes)
        write_held(path, values, check, at_end=name == "applicant", remove=gone)
        result.written.append(path)
        record[name] = {key: value for key, value in now(path).items() if key in own}
    if result.written or record != ours:
        store.save_synced({"wrote": record})
    return result
