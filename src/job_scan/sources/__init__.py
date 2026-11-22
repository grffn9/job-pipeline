"""Job sources. Each module exposes a `Source` with fetch() and optional describe()/materials()/
details()/form().

fetch(params, queries) returns every posting the board lists (small boards) or the union of
keyword searches (large boards), filling workplace, countries and pays when the list endpoint
states them. describe() returns a posting's description when the list endpoint leaves it out,
and may also fill the Job's location fields (workplace, countries, location, extra_locations)
from the same detail response. materials() returns the application's required documents when
the ATS exposes its form; otherwise None and the description is used instead. details() runs on
matches only and may fill materials, pays and a fuller description in place (one extra request
per match at most). A details() that reads the application form also sets Job.form_read and
Job.essays (see forms.summarize); the form's materials then replace any guess from the
description. form() reads the posting's application form and returns its fields (labels, kinds,
help text), or None when the board shows none; `apply` uses it to see what the application
asks. A source's details() reads the same form, so the two never disagree.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .. import forms
from ..models import Job


@dataclass
class Source:
    name: str
    fetch: Callable[[dict, list[str]], list[Job]]
    required: tuple[str, ...]
    describe: Callable[[Job, dict], str] | None = None
    materials: Callable[[Job, dict], list[str] | None] | None = None
    searchable: bool = False  # True when fetch() uses the queries instead of listing everything
    details: Callable[[Job, dict], None] | None = None
    form: Callable[[Job, dict], list[forms.Field] | None] | None = None


def registry() -> dict[str, Source]:
    from . import (
        amazon,
        ashby,
        eightfold,
        greenhouse,
        lever,
        oracle_hcm,
        smartrecruiters,
        workable,
        workday,
    )

    sources = [
        greenhouse.SOURCE,
        lever.SOURCE,
        ashby.SOURCE,
        workday.SOURCE,
        smartrecruiters.SOURCE,
        workable.SOURCE,
        eightfold.SOURCE,
        oracle_hcm.SOURCE,
        amazon.SOURCE,
    ]
    return {s.name: s for s in sources}


# Keyword searches for boards too large to list in full.
SEARCH_QUERIES = [
    "forward deployed",
    "machine learning engineer",
    "machine learning",
    "AI engineer",
    "applied AI",
    "artificial intelligence",
    "ML engineer",
    "LLM",
    "generative AI",
    "AI automation",
    "deep learning",
]
