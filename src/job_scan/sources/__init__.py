"""Job sources. Each module exposes a `Source` with fetch() and optional describe()/materials().

fetch(params, queries) returns every posting the board lists (small boards) or the union of
keyword searches (large boards). describe() fills in a posting's description when the list
endpoint leaves it out. materials() returns the application's required documents when the ATS
exposes its form (Greenhouse does); otherwise None and the description is used instead.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from ..models import Job


@dataclass
class Source:
    name: str
    fetch: Callable[[dict, list[str]], list[Job]]
    required: tuple[str, ...]
    describe: Callable[[Job, dict], str] | None = None
    materials: Callable[[Job, dict], list[str] | None] | None = None
    searchable: bool = False  # True when fetch() uses the queries instead of listing everything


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
