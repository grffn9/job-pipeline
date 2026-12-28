"""What a person may correct on a stored job, and how each typed value is read and stored.

A scan can source a field wrong or not pull it at all, so the ui lets the person fix almost
every field. Not editable: what identifies the job or its board (id, job_id, source, scan_date,
variants), what job-pipeline itself records (form_read, packet, ai_rule, the classifier's
reason) and what is worked out from the rest on every view (rank, where, effort,
similar to, filtered out). Those last follow a correction on their own.

read() turns what the person typed (text, or a list for materials and places) into the value
the job database stores, or raises EditError saying what is wrong; spec() is how the ui draws
a field's editor. Both take the account's survey job titles (titles), which the category
correction offers ahead of the AI categories (category_field)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

from . import balance, benefits, culture, fit, growth, stability
from .addresses import is_public_url
from .comp import parse_pay
from .companies import is_job_board, job_board_refusal
from .llm import MATERIALS
from .models import CATEGORIES, STATUSES
from .prefs import WORKPLACES

MISSION_TOP = 5  # llm.rate_mission's 1-5 scale
ESSAYS_TOP = 50  # more required essays than any form asks for
CLEARANCES = ("none", "obtainable", "active", "unclear")  # match.clearance_status's verdicts
MAX_MATERIAL = 80  # characters in one document's name
_OPTIONAL = " (optional)"
_LINK_NAMES = {"apply_url": "the apply link"}  # what an error calls a link, when not its key
_COUNTRY = re.compile(r"^[A-Z]{2}$")
_LIST_SPLIT = re.compile(r"[;\n]")
_COUNTRY_SPLIT = re.compile(r"[;,\s]+")


class EditError(ValueError):
    """A typed value that can't be stored; the message says why."""


@dataclass(frozen=True)
class Field:
    kind: str  # text | date | link | pay | int | choice | list | countries | multi | status
    options: tuple = ()  # a choice's (shown, stored) pairs, or a multi's names
    low: int = 0
    high: int = 0
    required: bool = False  # text that may not be blank


def _choice(*pairs) -> tuple:
    return (("", ""), *((p, p) if isinstance(p, str) else p for p in pairs))


FIELDS: dict[str, Field] = {
    "status": Field("status"),
    "category": Field("choice", _choice(*CATEGORIES)),
    "title": Field("text", required=True),
    "company": Field("text", required=True),
    "pay": Field("pay"),
    "benefits": Field("int", high=benefits.MAX_SCORE),
    "culture": Field("choice", (("", 0), *((v, k) for k, v in culture.LABELS.items()))),
    "growth": Field("int", high=growth.MAX_SCORE),
    "mission": Field("int", high=MISSION_TOP),
    "fit": Field("int", high=fit.TOP),
    "balance": Field("int", low=balance.MIN_SCORE, high=balance.MAX_SCORE),
    "stability": Field(
        "choice",
        (
            ("", 0),
            (stability.label(stability.STABLE), stability.STABLE),
            (stability.label(stability.TEMPORARY), stability.TEMPORARY),
        ),
    ),  # fmt: skip
    "workplace": Field("choice", _choice(*WORKPLACES)),
    "clearance": Field("choice", _choice(*CLEARANCES)),
    "deadline": Field("date"),
    "materials": Field("multi", MATERIALS),
    "essays": Field("int", high=ESSAYS_TOP),
    "level": Field("text"),
    "locations": Field("list"),
    "countries": Field("countries"),
    "url": Field("link"),
    "apply_url": Field("link"),
    "submitted": Field("date"),
    "network": Field("text"),
    "interview": Field("date"),
    "notes": Field("text"),
    "learned_via": Field("text"),
}
# What you track yourself, never what a scan finds: a scan leaves these alone anyway.
TRACKING = frozenset(
    {"status", "submitted", "network", "interview", "notes", "learned_via", "apply_url"}
)


def category_field(titles: Sequence[str] = ()) -> Field:
    """FIELDS["category"] for an account whose setup survey asked for titles (most wanted
    first): those titles in that order, then the AI categories (models.CATEGORIES), each name
    once (any case; the survey's spelling wins). A job given one ranks with that title, as
    models.category_priority ranks a survey match. No titles: FIELDS["category"] itself."""
    base = FIELDS["category"]
    named: dict[str, str] = {}  # lowercase -> as the survey spells it, in its order
    for title in titles:
        if name := " ".join(str(title).split()):
            named.setdefault(name.lower(), name)
    if not named:
        return base
    rest = [p for p in base.options if p[0] and p[0].lower() not in named]
    return replace(base, options=(("", ""), *((n, n) for n in named.values()), *rest))


def _field(key: str, titles: Sequence[str]) -> Field | None:
    return category_field(titles) if key == "category" else FIELDS.get(key)


def spec(key: str, titles: Sequence[str] = ()) -> dict | None:
    """How the ui edits key: {"kind", "options"?} (a choice's options as shown, "" first);
    None for a field that isn't edited this way (and status, which has its own picker).
    titles: the account's survey job titles, which category offers first (category_field)."""
    f = _field(key, titles)
    if f is None or f.kind == "status":
        return None
    kind = {"countries": "list", "link": "text", "pay": "text"}.get(f.kind, f.kind)
    out: dict = {"kind": kind}
    if f.kind == "choice":
        out["options"] = [shown for shown, _ in f.options]
    elif f.kind == "multi":
        out["options"] = list(f.options)
    elif f.kind == "date":
        out["placeholder"] = "YYYY-MM-DD"
    elif f.kind == "pay":
        out["placeholder"] = "$120,000–$150,000/year"
    elif f.kind == "list":
        out["placeholder"] = "Boston, MA; Remote"
    elif f.kind == "countries":
        out["placeholder"] = "US; CA"
    return out


def read(key: str, value: object, titles: Sequence[str] = ()):
    """value, as the person typed it for key, as the job database stores it. EditError if it
    can't be (a blank title, a date that isn't one, a score off its scale, ...). titles: the
    account's survey job titles, which category also accepts (category_field)."""
    f = _field(key, titles)
    if f is None:
        raise EditError(f"Can't edit {key}")
    if f.kind in ("multi", "list", "countries") and isinstance(value, list):
        return _READERS[f.kind](key, f, value)
    if not isinstance(value, str):
        raise EditError(f"Send {key} as text")
    return _READERS[f.kind](key, f, " ".join(value.split()) if f.kind != "text" else value)


def _text(key: str, f: Field, value: str) -> str:
    value = value.strip()
    if f.required and not value:
        raise EditError(f"{key.capitalize()} can't be blank")
    return value


def _status(key: str, f: Field, value: str) -> str:
    if not value:
        raise EditError(f"Status must be a non-empty string; built-ins: {', '.join(STATUSES)}")
    return value


def _date(key: str, f: Field, value: str) -> str | None:
    from .db import parse_date  # db reads its fields through this module

    if not value:
        return None
    d = parse_date(value)
    if d is None:
        raise EditError(f"Not a date for {key}: {value!r} (try YYYY-MM-DD)")
    return d.isoformat()


def _link(key: str, f: Field, value: str) -> str:
    from .apply import is_web_link  # apply reads the job database, which reads this module

    name = _LINK_NAMES.get(key, key)
    if value and not is_web_link(value):
        raise EditError(f"Not a web link for {name}: start it with https://")
    if is_job_board(value):
        raise EditError(job_board_refusal(value))
    if value and not is_public_url(value):
        raise EditError(f"The link for {name} must be to a public site")
    return value


def _pay(key: str, f: Field, value: str) -> dict | None:
    if not value:
        return None
    # parse_pay wants a pay word before a bare range, as a posting has; the person means pay.
    found = parse_pay(value, typed=True) or parse_pay(f"pay {value}", typed=True)
    if not found:
        raise EditError(
            f"Couldn't read a pay range from {value!r}: try $120,000–$150,000/year or $2,000/week"
        )
    pay = found[0].to_dict()
    pay["basis"] = "manual"
    return pay


def _int(key: str, f: Field, value: str) -> int:
    if not value:
        return 0  # no signal
    if not re.fullmatch(r"[+-]?\d+", value):
        raise EditError(f"{key.capitalize()} must be a whole number from {f.low} to {f.high}")
    n = int(value)
    if not f.low <= n <= f.high:
        raise EditError(f"{key.capitalize()} must be from {f.low} to {f.high}, not {n}")
    return n


def _pick(key: str, f: Field, value: str):
    for shown, stored in f.options:
        if shown.lower() == value.lower():
            return stored
    names = ", ".join(shown for shown, _ in f.options if shown)
    raise EditError(f"Pick {key} from: {names} (or leave it blank)")


def _items(key: str, value: str | list, split: re.Pattern) -> list[str]:
    items = split.split(value) if isinstance(value, str) else value
    if not all(isinstance(x, str) for x in items):
        raise EditError(f"Send {key} as text")
    return [" ".join(x.split()) for x in items if x.strip()]


def _places(key: str, f: Field, value: str | list) -> list[str]:
    return list(dict.fromkeys(_items(key, value, _LIST_SPLIT)))


def _countries(key: str, f: Field, value: str | list) -> list[str]:
    codes = [c.upper() for c in _items(key, value, _COUNTRY_SPLIT)]
    bad = [c for c in codes if not _COUNTRY.match(c)]
    if bad:
        raise EditError(f"Give countries as two-letter codes (US, CA), not {', '.join(bad)}")
    return list(dict.fromkeys(codes))


def _materials(key: str, f: Field, value: str | list) -> str:
    """The documents picked, each "Name" or "Name (optional)", as the stored text: one mention
    each (a required pick wins), known names spelled as MATERIALS spells them."""
    raw = re.split(r"[,;\n]", value) if isinstance(value, str) else value
    if not all(isinstance(x, str) for x in raw):
        raise EditError("Send materials as a list of document names")
    if isinstance(value, list) and any(not x.strip() or re.search(r"[,;\n]", x) for x in raw):
        raise EditError("Each of the materials needs a name, without commas or semicolons")
    known = {m.lower(): m for m in f.options}
    picked: dict[str, bool] = {}  # name -> required
    for item in (" ".join(x.split()) for x in raw if x.strip()):
        optional = item.lower().endswith(_OPTIONAL)
        name = item[: -len(_OPTIONAL)].strip() if optional else item
        if not name or len(name) > MAX_MATERIAL:
            raise EditError(
                f"A document in materials needs a name of at most {MAX_MATERIAL} characters"
            )
        name = known.get(name.lower(), name)
        picked[name] = picked.get(name, False) or not optional
    return ", ".join(n if req else n + _OPTIONAL for n, req in picked.items())


_READERS = {
    "text": _text,
    "status": _status,
    "date": _date,
    "link": _link,
    "pay": _pay,
    "int": _int,
    "choice": _pick,
    "list": _places,
    "countries": _countries,
    "multi": _materials,
}
