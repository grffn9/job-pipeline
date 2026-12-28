"""Your search preferences: home, commute tiers, filters, rank order and the prompts `apply`
runs (prefs.yaml)."""

from __future__ import annotations

import difflib
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Collection, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

import yaml

from .file_lock import locked
from .file_retry import retrying
from .match import LEVELS


@dataclass(frozen=True)
class Prefs:
    """Search preferences. The defaults reproduce the behaviour from before prefs existed:
    nothing is filtered and jobs rank FDE first."""

    home: str = ""
    # Ordered (tier name, ("City, ST", ...)) pairs, best tier first.
    commute: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # Tiers that count only when the job is hybrid or remote-friendly.
    hybrid_only: frozenset[str] = frozenset()
    # ISO2 countries remote work may be based in; empty means any.
    remote_from: frozenset[str] = frozenset()
    # Drop jobs with positive evidence of no location in these ISO2 countries; empty = no filter.
    filter_countries: frozenset[str] = frozenset()
    # Drop jobs that need an active security clearance at start.
    drop_active_clearance: bool = False
    # Ways of working wanted (remote, hybrid, onsite); a job whose workplace is known and none
    # of these is dropped. Empty = no filter.
    workplace: frozenset[str] = frozenset()
    # Rank keys in priority order: any of RANK_KEYS.
    rank: tuple[str, ...] = ("fde",)
    # The causes the person wants their work to serve, in their own words ("climate; public
    # health"): the AI judges each job against them for the mission rank key. "" = none.
    mission: str = ""
    # Job titles wanted, most wanted first: what a scan looks for, and what the fde
    # rank key puts first.
    titles: tuple[str, ...] = ()
    # Fields or industries wanted, in order.
    fields: tuple[str, ...] = ()
    # Experience level wanted (a LEVELS value, or "" for default).
    experience_level: str = ""
    # The person's highest degree ("B.S."): postings that need a higher one are dropped.
    degree: str = ""
    # Skills and trade licenses / certifications listed in the profile.
    skills: tuple[str, ...] = ()
    certifications: tuple[str, ...] = ()
    # Kinds of company wanted (COMPANY_TYPES), most wanted first: the size rank key ranks jobs
    # by where their employer's kind sits here. A kind left out is not wanted.
    company_types: tuple[str, ...] = ()
    # (employer name, kind) pairs: each employer's kind of company, for the size rank key.
    employer_types: tuple[tuple[str, str], ...] = ()
    # Pay is compared in bands of this many dollars of annual base.
    comp_band: int = 10_000
    # Prompts `apply` runs, by name: your prompts folder first, else job-pipeline's bundled ones.
    resume_prompt: str = "tailor-resume"
    letter_prompt: str = "cover-letter"

    @property
    def tier_names(self) -> tuple[str, ...]:
        """Commute tier names, best first."""
        return tuple(name for name, _ in self.commute)

    def tier_of(self, place: str) -> str | None:
        """The tier listing this exact "City, ST" (any case and spacing), else None."""
        want = _place_key(place)
        for name, places in self.commute:
            if any(_place_key(p) == want for p in places):
                return name
        return None

    def type_of(self, employer: str) -> str:
        """The kind of company employer_types gives this employer (any case and spacing), ""
        for none."""
        want = _name_key(employer)
        return next((kind for name, kind in self.employer_types if _name_key(name) == want), "")


def _name_key(name: str) -> str:
    return " ".join(str(name).split()).lower()


def _place_key(place: str) -> str:
    return ",".join(" ".join(part.split()).lower() for part in place.split(","))


class PrefsError(ValueError):
    """A prefs file that can't be read or doesn't make sense."""


RANK_KEYS = (
    "location",
    "fde",
    "comp",
    "effort",
    "benefits",
    "culture",
    "growth",
    "mission",
    "fit",
    "balance",
    "stability",
    "size",
)
# Rank keys earlier versions had: a file that still lists one loads, and it ranks nothing.
# `title` (how well the job title fit) went when `fit` came to judge the whole posting.
RETIRED_RANK_KEYS = ("title",)
# The kinds of company the size rank key ranks by, as the setup survey's company types name
# them: large enterprises, mid-size companies, scale-ups, startups, small businesses and
# government, nonprofits and universities.
COMPANY_TYPES = ("large", "midsize", "growth", "startup", "small", "public")
# The short label each kind gets where a job is shown (the ui's Company size column, export).
COMPANY_TYPE_LABELS = {
    "large": "Large",
    "midsize": "Mid-size",
    "growth": "Scale-up",
    "startup": "Startup",
    "small": "Small",
    "public": "Public",
}
_TOP_KEYS = (
    "home",
    "commute",
    "hybrid_only",
    "remote_from",
    "filters",
    "rank",
    "titles",
    "fields",
    "experience_level",
    "degree",
    "skills",
    "certifications",
    "company_types",
    "employer_types",
    "comp_band",
    "mission",
    "apply",
)
_FILTER_KEYS = ("countries", "active_clearance", "workplace")
WORKPLACES = ("remote", "hybrid", "onsite")
# Spellings of each workplace, with spaces, "-" and "_" removed: On-site, in office...
_WORKPLACE_ALIASES = {"remote": "remote", "hybrid": "hybrid", "onsite": "onsite",
                      "inoffice": "onsite"}  # fmt: skip
_APPLY_KEYS = ("resume_prompt", "letter_prompt")
_COUNTRY_ALIASES = {"UK": "GB"}  # people write UK; ISO 3166 says GB
_PLACE = re.compile(r"^([^,]*[^,\s][^,]*),\s*([A-Za-z]{2})$")


def _check_keys(data: dict, allowed: tuple[str, ...], where: str) -> None:
    for key in data:
        if key not in allowed:
            close = difflib.get_close_matches(str(key), allowed, n=1)
            hint = f"; did you mean '{close[0]}'?" if close else "."
            raise PrefsError(f"{where}: unknown key '{key}'{hint} Known: {', '.join(allowed)}")


def _name(value: object, where: str) -> str:
    """A tier name: text or a number. YAML reads unquoted yes/no/on/off as true/false."""
    if isinstance(value, bool):
        raise PrefsError(f"{where}: YAML read a tier name as {value}; quote it, e.g. 'on'")
    if not isinstance(value, str | int):
        raise PrefsError(f"{where}: tier names must be text, not {value!r}")
    name = str(value).strip()
    if not name:
        raise PrefsError(f"{where}: a tier name is empty")
    if ":" in name:
        raise PrefsError(f"{where}: tier name '{name}' can't contain ':'")
    return name


def _list(value: object, where: str) -> list:
    """A YAML list; a single scalar counts as a one-item list. Missing/null is empty."""
    if value is None:
        return []
    if isinstance(value, str | int | bool):
        return [value]
    if not isinstance(value, list):
        raise PrefsError(f"{where} must be a list, not {type(value).__name__}")
    return value


def _countries(value: object, where: str) -> frozenset[str]:
    codes = set()
    for item in _list(value, where):
        if isinstance(item, bool):
            raise PrefsError(
                f"{where}: YAML read a country code as {item}; quote it, e.g. 'NO' for Norway"
            )
        code = str(item).strip().upper()
        if not re.fullmatch(r"[A-Z]{2}", code):
            raise PrefsError(
                f"{where}: '{item}' isn't a two-letter ISO country code (US, CA, GB, ...)"
            )
        codes.add(_COUNTRY_ALIASES.get(code, code))
    return frozenset(codes)


def workplace_key(value: str) -> str:
    """The workplace a spelling such as "On-site" or "in office" names, "" for none."""
    return _WORKPLACE_ALIASES.get(re.sub(r"[\s_-]+", "", value.lower()), "")


def _workplaces(value: object, where: str) -> frozenset[str]:
    if isinstance(value, dict):
        raise PrefsError(f"{where} must be a list drawn from {', '.join(WORKPLACES)}")
    kept = set()
    for item in _list(value, where):
        key = workplace_key(item) if isinstance(item, str) else ""
        if not key:
            raise PrefsError(f"{where}: '{item}' isn't remote, hybrid or onsite")
        kept.add(key)
    return frozenset(kept)


def _place(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise PrefsError(f"{where}: places must be text like 'Portsmouth, NH', not {value!r}")
    m = _PLACE.match(value.strip())
    if not m:
        if value.count(",") > 1:
            raise PrefsError(
                f"{where}: '{value}' has more than a city and a state; write it as 'City, ST'"
            )
        state = re.search(r"\S\s*,\s*[A-Za-z][A-Za-z ]{2,}$", value)
        if state:
            raise PrefsError(
                f"{where}: '{value}' needs a two-letter state code, e.g. 'Portsmouth, NH'"
            )
        raise PrefsError(
            f"{where}: '{value}' isn't 'City, ST'. Inside [ ] YAML splits on commas, so quote "
            "each place or put one per line ('- Portsmouth, NH')"
        )
    return f"{' '.join(m.group(1).split())}, {m.group(2).upper()}"


def _commute(value: object) -> tuple[tuple[str, tuple[str, ...]], ...]:
    if value is None:
        return ()
    if not isinstance(value, dict):
        raise PrefsError(
            "commute must map each tier name to a list of places, e.g. A: ['Portsmouth, NH']"
        )
    tiers: list[tuple[str, tuple[str, ...]]] = []
    seen: dict[str, str] = {}  # place -> tier
    for raw_name, places in value.items():
        name = _name(raw_name, "commute")
        if any(name == t for t, _ in tiers):
            raise PrefsError(f"commute: tier '{name}' is listed twice")
        where = f"commute.{name}"
        if not isinstance(places, list | type(None)):
            raise PrefsError(f"{where} must be a list of places like 'Portsmouth, NH'")
        kept: list[str] = []
        for item in places or ():
            place = _place(item, where)
            other = seen.get(_place_key(place))
            if other == name:
                continue  # listed twice in one tier: harmless
            if other is not None:
                raise PrefsError(f"commute: '{place}' is in both {other} and {name}; pick one")
            seen[_place_key(place)] = name
            kept.append(place)
        tiers.append((name, tuple(kept)))
    return tuple(tiers)


def _text_list(value: object, what: str) -> tuple[str, ...]:
    """A list of non-empty strings, trimmed, each kept once (any case)."""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise PrefsError(f"{what} must be a list of text items")
    out: dict[str, str] = {}
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise PrefsError(f"{what}: each must be non-empty text, not {item!r}")
        text = " ".join(item.split())
        out.setdefault(text.lower(), text)
    return tuple(out.values())


def _titles(value: object) -> tuple[str, ...]:
    """Job titles, most wanted first: each trimmed, a repeat (any case) kept once."""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise PrefsError("titles must be a list of job titles, the one you want most first")
    return _text_list(value, "titles")


def _experience_level(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise PrefsError(f"experience_level must be text, not {value!r}")
    level = value.strip().lower()
    if level and level not in LEVELS:
        raise PrefsError(
            f"experience_level: unknown level '{value}'; use one of {', '.join(LEVELS)}"
        )
    return level


def _degree(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise PrefsError(f"degree must be text like 'B.S.', not {value!r}")
    return " ".join(value.split())


def _company_types(value: object) -> tuple[str, ...]:
    """Kinds of company, most wanted first, each once."""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise PrefsError(f"company_types must be a list drawn from {', '.join(COMPANY_TYPES)}")
    out: list[str] = []
    for item in value:
        kind = str(item).strip().lower()
        if kind not in COMPANY_TYPES:
            raise PrefsError(
                f"company_types: unknown kind '{item}'; use any of {', '.join(COMPANY_TYPES)}"
            )
        if kind in out:
            raise PrefsError(f"company_types: '{kind}' is listed twice")
        out.append(kind)
    return tuple(out)


def _employer_types(value: object) -> tuple[tuple[str, str], ...]:
    """Each employer's kind of company, as (name, kind) pairs, each name once (any case)."""
    if value is None:
        return ()
    if not isinstance(value, dict):
        raise PrefsError("employer_types must map each employer to its kind, e.g. Fidelity: large")
    out: dict[str, tuple[str, str]] = {}
    for raw, raw_kind in value.items():
        if isinstance(raw, bool) or not isinstance(raw, str | int) or not str(raw).strip():
            raise PrefsError(f"employer_types: each key must be an employer's name, not {raw!r}")
        name = " ".join(str(raw).split())
        kind = str(raw_kind).strip().lower() if isinstance(raw_kind, str) else ""
        if kind not in COMPANY_TYPES:
            raise PrefsError(
                f"employer_types.{name}: '{raw_kind}' isn't a kind of company; use any of "
                f"{', '.join(COMPANY_TYPES)}"
            )
        if _name_key(name) in out:
            raise PrefsError(f"employer_types: '{name}' is listed twice")
        out[_name_key(name)] = (name, kind)
    return tuple(out.values())


def _rank(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise PrefsError(f"rank must be a list drawn from {', '.join(RANK_KEYS)}")
    keys: list[str] = []
    for item in value:
        key = str(item).strip().lower()
        if key in RETIRED_RANK_KEYS:
            continue
        if key not in RANK_KEYS:
            raise PrefsError(f"rank: unknown key '{item}'; use any of {', '.join(RANK_KEYS)}")
        if key in keys:
            raise PrefsError(f"rank: '{key}' is listed twice")
        keys.append(key)
    # A rank of retired keys alone ranks as one never set.
    return tuple(keys) if keys or not value else Prefs().rank


def _prompt_name(value: object, default: str, where: str) -> str:
    """A prompt's name as the prompt library lists it, whitespace runs turned into "-" as it
    does ("short letter" is short-letter), so a spaced name still matches; missing/null is
    the default."""
    if value is None:
        return default
    if not isinstance(value, str) or not value.strip():
        raise PrefsError(f"{where} must name a prompt, such as '{default}', not {value!r}")
    return re.sub(r"\s+", "-", value.strip())


def parse_prefs(data: dict | None) -> Prefs:
    """Validate loaded YAML and build Prefs; missing keys keep their defaults."""
    if data is None:
        return Prefs()
    if not isinstance(data, dict):
        raise PrefsError("prefs must be a YAML mapping of keys such as home, commute and rank")
    _check_keys(data, _TOP_KEYS, "prefs")
    d = Prefs()

    home = data.get("home")
    if home is None:
        home = d.home
    if not isinstance(home, str):
        raise PrefsError(f"home must be text like 'Arden, ME', not {home!r}")

    commute = _commute(data.get("commute"))
    tier_names = [name for name, _ in commute]
    hybrid_only = set()
    for item in _list(data.get("hybrid_only"), "hybrid_only"):
        name = _name(item, "hybrid_only")
        if name not in tier_names:
            known = ", ".join(tier_names) or "none"
            raise PrefsError(f"hybrid_only names tier '{name}', which isn't in commute ({known})")
        hybrid_only.add(name)

    filters = data.get("filters")
    if filters is None:
        filters = {}
    if not isinstance(filters, dict):
        raise PrefsError("filters must be a mapping of countries, active_clearance, workplace")
    _check_keys(filters, _FILTER_KEYS, "filters")
    active = filters.get("active_clearance")
    if active is None:
        active = d.drop_active_clearance
    if not isinstance(active, bool):
        raise PrefsError(f"filters.active_clearance must be true or false, not {active!r}")

    comp_band = data.get("comp_band")
    if comp_band is None:
        comp_band = d.comp_band
    if isinstance(comp_band, bool) or not isinstance(comp_band, int):
        raise PrefsError(f"comp_band must be a whole number of dollars, not {comp_band!r}")
    if comp_band <= 0:
        raise PrefsError(f"comp_band must be positive, not {comp_band}")

    mission = data.get("mission")
    if mission is None:
        mission = d.mission
    if not isinstance(mission, str):
        raise PrefsError(f"mission must be text naming the causes you care about, not {mission!r}")

    apply = data.get("apply")
    if apply is None:
        apply = {}
    if not isinstance(apply, dict):
        raise PrefsError("apply must be a mapping with resume_prompt and/or letter_prompt")
    _check_keys(apply, _APPLY_KEYS, "apply")

    return Prefs(
        home=home.strip(),
        commute=commute,
        hybrid_only=frozenset(hybrid_only),
        remote_from=_countries(data.get("remote_from"), "remote_from"),
        filter_countries=_countries(filters.get("countries"), "filters.countries"),
        drop_active_clearance=active,
        workplace=_workplaces(filters.get("workplace"), "filters.workplace"),
        rank=d.rank if data.get("rank") is None else _rank(data["rank"]),
        titles=_titles(data.get("titles")),
        fields=_text_list(data.get("fields"), "fields"),
        experience_level=_experience_level(data.get("experience_level")),
        degree=_degree(data.get("degree")),
        skills=_text_list(data.get("skills"), "skills"),
        certifications=_text_list(data.get("certifications"), "certifications"),
        company_types=_company_types(data.get("company_types")),
        employer_types=_employer_types(data.get("employer_types")),
        comp_band=comp_band,
        mission=" ".join(mission.split()),
        resume_prompt=_prompt_name(
            apply.get("resume_prompt"), d.resume_prompt, "apply.resume_prompt"
        ),
        letter_prompt=_prompt_name(
            apply.get("letter_prompt"), d.letter_prompt, "apply.letter_prompt"
        ),
    )


class _Loader(yaml.SafeLoader):
    """SafeLoader that rejects a key given twice instead of silently keeping the last one
    (a repeated tier would otherwise vanish)."""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue  # "<<: *anchor"; its keys may be overridden, as in plain YAML
            key = self.construct_object(key_node, deep=deep)
            try:
                hash(key)
            except TypeError:
                continue  # SafeLoader reports the unhashable key itself
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"'{key}' is given twice", key_node.start_mark
                )
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def _read_text(path: Path) -> str:
    """The file's text with its line endings as they are. Tried again while Windows refuses
    the open because the ui is replacing the file at that moment (`file_retry`)."""
    try:
        return retrying(path.read_bytes).decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise PrefsError(f"Can't read {path}: {e}") from e


def _parse_yaml(text: str, path: Path) -> object:
    try:
        return yaml.load(text, Loader=_Loader)  # a SafeLoader subclass
    except yaml.YAMLError as e:
        raise PrefsError(f"{path.name} isn't valid YAML: {e}") from e


def _parse_named(data: object, path: Path) -> Prefs:
    try:
        return parse_prefs(data)
    except PrefsError as e:
        raise PrefsError(f"{path.name}: {e}") from e


def load_prefs(path: Path | None) -> Prefs:
    """Read and validate a prefs file; None means no file (the defaults)."""
    if path is None:
        return Prefs()
    return _parse_named(_parse_yaml(_read_text(path), path), path)


class _Dumper(yaml.SafeDumper):
    """Indent list items under their key ("  A:\\n    - Ashford, ME"), which reads better."""

    def increase_indent(self, flow=False, indentless=False):
        return super().increase_indent(flow, False)


def _dump(data: dict) -> str:
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True)


# A key at the start of its line, spaces inside it included (a tier named "30 min").
_TOP_KEY = re.compile(r"(\w(?:[\w -]*[\w-])?)\s*:(?:\s|$)")
# Mappings whose order means something: commute lists the best tier first.
_ORDERED = ("commute",)


def _lines(text: str) -> list[str]:
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    return lines


def _spans(lines: list[str]) -> tuple[list[tuple[int, str]], dict[str, tuple[int, int]]]:
    """Each top-level key's (first line, key) in order, and its block's [start, end) lines."""
    starts = [(i, m.group(1)) for i, line in enumerate(lines) if (m := _TOP_KEY.match(line))]
    spans: dict[str, tuple[int, int]] = {}
    for n, (i, key) in enumerate(starts):
        end = starts[n + 1][0] if n + 1 < len(starts) else len(lines)
        while end > i + 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
            end -= 1  # trailing blanks and column-0 comments belong to the next key
        spans[key] = (i, end)
    return starts, spans


def _nested(text: str, key: str, old: object, new: dict) -> str | None:
    """key's block in text with only the entries of new that differ from old rewritten (new
    ones last) and those new lacks taken out, every other line and comment in it kept; None
    when the block isn't an indented mapping. The entries of an _ORDERED key also go in new's
    order, each with its comments; None when that can't be done line by line."""
    if not isinstance(old, dict):
        return None
    lines = _lines(text)
    span = _spans(lines)[1].get(key)
    if span is None or not re.fullmatch(rf"{re.escape(key)}\s*:\s*(#.*)?\n", lines[span[0]]):
        return None  # missing, or "key: {flow}" / a scalar
    body = lines[span[0] + 1 : span[1]]
    first = next((line for line in body if line.strip() and line.lstrip()[0] != "#"), "")
    pad = first[: len(first) - len(first.lstrip(" "))]
    if not pad or any(line.strip() and not line.startswith(pad) for line in body):
        return None
    inner = "".join(line.removeprefix(pad) for line in body)
    changed = {k: _dump({k: v}) for k, v in new.items() if k not in old or old[k] != v}
    gone = {k: "" for k in old if k not in new}
    if key in _ORDERED:
        inner = _in_order(inner, list(new))
        # Every entry is named, the kept ones as they are, so a new one goes in its place.
        rows, spans = _lines(inner), _spans(_lines(inner))[1]
        kept = {k: "".join(rows[slice(*spans[k])]) for k in new if k in spans}
        inner = _splice(inner, {k: changed.get(k) or kept.get(k, "") for k in new} | gone)
        try:
            written = yaml.load(inner, Loader=_Loader)
        except yaml.YAMLError:
            return None
        if written != new or list(written) != list(new):
            return None
    else:
        inner = _splice(inner, changed | gone, at_end=True)
    spliced = _lines(inner)
    return lines[span[0]] + "".join(pad + line if line.strip() else line for line in spliced)


def _in_order(text: str, names: list[str]) -> str:
    """YAML text with the top-level keys in names put in that order, in the places those keys
    have now; other keys stay put. The comments above a key move with it, but not the blank
    lines between keys, nor a heading set off by a blank line above the first."""
    lines = _lines(text)
    starts, spans = _spans(lines)
    blocks: dict[str, list[str]] = {}
    gaps: dict[str, list[str]] = {}  # what stays in place above each key
    end = 0
    for i, key in starts:
        own = end
        blanks = [n for n in range(end, i) if not lines[n].strip()]
        if end == 0 and blanks:
            own = blanks[-1] + 1
        while own < i and not lines[own].strip():
            own += 1
        gaps[key] = lines[end:own]
        end = spans[key][1]
        blocks[key] = lines[own:end]
    order = iter([name for name in names if name in spans])
    out: list[str] = []
    for _, key in starts:
        out += gaps[key] + blocks[next(order) if key in names else key]
    return "".join(out + lines[end:])


def _splice(text: str, blocks: dict[str, str], at_end: bool = False) -> str:
    """Replace these top-level keys' blocks in YAML text, leaving every other line, comments
    included, as it is; comments directly above a key stay with that key. An empty block takes
    the key out, leaving the lines of comment above and inside it. A key the file
    lacks goes right after the one before it in `blocks`, else right above the one after it,
    else above the file's first key (at_end: after its last), else at the end."""
    lines = _lines(text)
    starts, spans = _spans(lines)

    def above(i: int) -> int:  # first line of the comment directly above line i
        while i > 0 and lines[i - 1].startswith("#"):
            i -= 1
        return i

    keys = list(blocks)
    edits: list[tuple[int, int, str]] = []  # (start, end, new text) over the original lines
    for n, key in enumerate(keys):
        if key in spans:
            start, end = spans[key]
            inside = (line.lstrip() for line in lines[start + 1 : end])
            comments = "".join(line for line in inside if line.startswith("#"))
            edits.append((start, end, blocks[key] or comments))
            continue
        before = [spans[k][1] for k in keys[:n] if k in spans]
        after = [above(spans[k][0]) for k in keys[n + 1 :] if k in spans]
        first = above(starts[0][0]) if starts and not at_end else len(lines)
        at = (before[-1:] or after[:1] or [first])[0]
        if edits and edits[-1][:2] == (at, at):  # several missing keys in a row: keep order
            edits[-1] = (at, at, edits[-1][2] + blocks[key])
        else:
            edits.append((at, at, blocks[key]))
    out = list(lines)
    # Bottom up so earlier indices stay valid; at one index, replace before inserting above.
    for i, end, new in sorted(edits, key=lambda e: (e[0], e[1] > e[0]), reverse=True):
        out[i:end] = [new]
    return "".join(out)


def dump_commute(path: Path, home: str, tiers: dict[str, list[str]], force: bool) -> None:
    """Write home and the commute tier table into a prefs file, keeping every other key (and
    its comments). Refuses to replace an existing commute table unless force. The result is
    validated before anything is written, and written atomically."""
    with changing(path):
        data = read_mapping(path)
        if data.get("commute") and not force:
            raise PrefsError(f"{path.name} already has a commute table; use --force to replace it")
        checked = _parse_named(
            {"home": home, "commute": tiers} | _without(data, "home", "commute"), path
        )
        clean = {"home": checked.home, "commute": {n: list(ps) for n, ps in checked.commute}}
        write_held(path, clean, lambda merged: _parse_named(merged, path))


def _without(data: dict, *keys: str) -> dict:
    return {k: v for k, v in data.items() if k not in keys}


def _file_text(path: Path) -> tuple[str, str, str]:
    """The file's text with "\\n" line endings, plus the byte-order mark and line ending it had
    ("" and "\\n" for a missing file), so a rewrite keeps them."""
    text = _read_text(path) if path.exists() else ""
    bom = "﻿" if text.startswith("﻿") else ""  # Notepad / PowerShell 5.1 add one
    text = text.removeprefix(bom)
    newline = "\r\n" if "\r\n" in text else "\n"
    return text.replace("\r\n", "\n"), bom, newline


def read_mapping(path: Path) -> dict:
    """A YAML file's top-level mapping as written ({} for a missing or empty file);
    PrefsError for one that isn't valid YAML or isn't a mapping."""
    text, _, _ = _file_text(path)
    data = _parse_yaml(text, path) if text.strip() else None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise PrefsError(f"{path.name} must be a YAML mapping")
    return data


@contextmanager
def changing(path: Path) -> Iterator[None]:
    """Hold a YAML file's lock (file_lock) from the read to the write of one change, against
    other threads and processes; PrefsError when another keeps it. Not reentrant: write inside
    with write_held, not write_keys. Where the lock file can't be made (a read-only folder) the
    file can't be written either, so what only reads goes on and a write gives its own error."""
    with ExitStack() as held:
        try:
            held.enter_context(locked(path))
        except TimeoutError as e:
            raise PrefsError(f"Can't write {path}: {e}") from e
        except OSError:
            pass
        yield


def write_keys(
    path: Path,
    values: dict,
    check: Callable[[dict], object],
    at_end: bool = False,
    remove: Collection[str] = (),
) -> None:
    """Set these top-level keys in the YAML file at path (made if missing) and take out those in
    remove, keeping every other key and its comments; a key it lacks goes above its first key
    (at_end: after its last).
    A mapping already in the file has only its changed entries rewritten, so the comments in
    it stay too; the commute tiers also go in the order given, best first. check(the whole new
    mapping) raises on one that doesn't make sense, and then nothing is written. Written
    atomically, holding the file's lock."""
    with changing(path):
        write_held(path, values, check, at_end, remove)


def write_held(
    path: Path,
    values: dict,
    check: Callable[[dict], object],
    at_end: bool = False,
    remove: Collection[str] = (),
) -> None:
    """write_keys for a caller that already holds the file's lock (changing), as one whose
    values come from what it read in the file does."""
    text, bom, newline = _file_text(path)
    data = read_mapping(path)
    wanted = _without(data, *remove) | values
    check(wanted)
    blocks = dict.fromkeys(remove, "") | {
        k: (isinstance(v, dict) and _nested(text, k, data.get(k), v)) or _dump({k: v})
        for k, v in values.items()
    }
    new_text = _splice(text, blocks, at_end)
    try:
        ok = yaml.load(new_text, Loader=_Loader) == wanted
    except yaml.YAMLError:
        ok = False
    if not ok:  # a layout the splice can't handle (flow style, anchors...): plain dump
        new_text = _dump(values | _without(wanted, *values))
    _write_atomic(path, bom + new_text.replace("\n", newline))


def _write_atomic(path: Path, text: str) -> None:
    tmp: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        os.close(fd)  # closed before writing, for Windows
        tmp = Path(name)
        tmp.write_bytes(text.encode("utf-8"))
        if path.exists():
            shutil.copymode(path, tmp)  # mkstemp makes it owner-only (0600)
        retrying(lambda: os.replace(tmp, path))  # Windows refuses while it is being read
        tmp = None
    except OSError as e:
        raise PrefsError(f"Can't write {path}: {e}") from e
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def resolve_prefs_path(
    cli_value: str | None, env_value: str | None, root: Path
) -> tuple[Path, bool]:
    """Where the prefs file is, and whether it was asked for explicitly: --prefs (relative to
    the current folder), else JOB_PIPELINE_PREFS (relative to the project; absolute wins), else
    prefs.yaml in the project."""
    if cli_value and cli_value.strip():
        return Path(cli_value.strip()).expanduser(), True
    if env_value and env_value.strip():
        return root / Path(env_value.strip()).expanduser(), True
    return root / "prefs.yaml", False


def load(cli_value: str | None, env_value: str | None, root: Path) -> Prefs:
    """Prefs for this run. A file named by --prefs or JOB_PIPELINE_PREFS must exist; without
    either, a missing prefs.yaml means the defaults (nothing filtered, FDE first)."""
    path, explicit = resolve_prefs_path(cli_value, env_value, root)
    if not path.exists():
        if explicit:
            raise PrefsError(f"Prefs file {path} not found")
        return Prefs()
    return load_prefs(path)
