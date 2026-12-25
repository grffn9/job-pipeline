"""The file one account's interview prep is saved in, beside its jobs.db.

`interview_prep` reads and writes the prep; `db.JobDB` drops a job's prep along with its row, and
any left under an id it gives to a new job, so a job never shows another's. Keys are
`interview_prep.entry_key`'s: ``job-<id>``, or ``job-<id>/<kind>-<interview id>``.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from itertools import count
from pathlib import Path

from .file_lock import locked
from .file_retry import retrying

log = logging.getLogger(__name__)

STORE_FILE = "interview_prep.json"


def read(path: Path) -> dict:
    """The saved prep by key; {} when there is none, or none that can be read as prep. An
    OSError when the file is there but can't be opened: never {}, which a save would write."""
    return _load(path)[0]


def _load(path: Path) -> tuple[dict, bool]:
    """The saved prep by key, and whether the file is damaged: there, but holding no prep."""
    try:
        data = json.loads(retrying(lambda: path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}, False
    except ValueError:
        return {}, True
    return (data, False) if isinstance(data, dict) else ({}, True)


def _keep_aside(path: Path) -> None:
    """Move a damaged file to the first free `interview_prep.damaged-<n>.json` beside it, so
    what is in it can still be recovered. Call it with the file locked."""
    copies = (path.with_name(f"{path.stem}.damaged-{n}{path.suffix}") for n in count(1))
    kept = next(p for p in copies if not p.exists())
    retrying(lambda: os.replace(path, kept))
    log.warning("%s was damaged: kept it as %s and started a new one", path.name, kept.name)


def write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".interview_prep-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        retrying(lambda: os.replace(tmp, path))
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@contextmanager
def changing(path: Path) -> Iterator[dict]:
    """The saved prep to change in place, written back at the end if it changed. The file is
    locked meanwhile, so a scan dropping one job's prep can't undo another's being saved. A
    damaged file is kept aside before a new one is written."""
    with locked(path):
        data, damaged = _load(path)
        before = dict(data)
        yield data
        if data != before:
            if damaged:
                _keep_aside(path)
            write(path, data)


def forget(path: Path, job_ids: Iterable[int]) -> None:
    """Drop the prep saved for the jobs and their interviews, and no other job's."""
    names = {f"job-{int(i)}" for i in job_ids}
    if not any(k.split("/", 1)[0] in names for k in read(path)):
        return  # as for nearly every new job: nothing to lock or write
    with changing(path) as data:
        for key in [k for k in data if k.split("/", 1)[0] in names]:
            del data[key]
