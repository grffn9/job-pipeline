"""The Jobs table's column order, hidden columns and sort, saved for the signed-in account so the
layout follows the person rather than the browser. One columns.json
in the survey folder, so Download my data takes it too."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from .file_retry import retrying
from .onboarding import SurveyError, _write_atomic

LAYOUT_FILE = "columns.json"
VERSION = 1


def _blank() -> dict:
    return {"order": [], "hidden": []}


def _is_sort(sort) -> bool:
    """Whether sort is {"key": column key, "dir": 1 or -1}, as the page keeps it."""
    return (
        isinstance(sort, dict)
        and isinstance(sort.get("key"), str)
        and type(sort.get("dir")) is int
        and sort["dir"] in (1, -1)
    )


class ColumnPrefs:
    """The Jobs table's saved column order, hidden columns and sort. The file is made on the
    first save and removed once all are reset. Safe to share between the server's threads."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self.folder / LAYOUT_FILE

    def load(self) -> dict:
        """{"order": [column key, ...], "hidden": [column key, ...]}; both empty for an
        account with no saved layout, which shows the server's own column order. "sort" is
        there too, {"key": column key, "dir": 1 | -1}, while the jobs are sorted by a column."""
        try:
            data = json.loads(retrying(lambda: self.path.read_text(encoding="utf-8")))
        except FileNotFoundError:  # never saved, or reset by another request just now
            return _blank()
        except ValueError:  # a layout is a convenience: never let it hide the jobs
            return _blank()
        if not isinstance(data, dict):
            return _blank()
        order, hidden, sort = data.get("order"), data.get("hidden"), data.get("sort")
        layout = {
            "order": [k for k in order if isinstance(k, str)] if isinstance(order, list) else [],
            "hidden": [k for k in hidden if isinstance(k, str)] if isinstance(hidden, list) else [],
        }
        if _is_sort(sort):
            layout["sort"] = {"key": sort["key"], "dir": sort["dir"]}
        return layout

    def save(self, order, hidden, sort=None) -> dict:
        """Save the person's column order and hidden columns ([] for either resets it) and the
        column the jobs are sorted by (None: their own order, else rank order); SurveyError for
        anything that isn't a list of column keys, or a sort."""
        if not isinstance(order, list) or not all(isinstance(k, str) for k in order):
            raise SurveyError('send {"order": [column keys, left to right], "hidden": [...]}')
        if not isinstance(hidden, list) or not all(isinstance(k, str) for k in hidden):
            raise SurveyError('send {"order": [...], "hidden": [column keys]}')
        if sort is not None and not _is_sort(sort):
            raise SurveyError('send "sort" as {"key": column key, "dir": 1 or -1}, or leave it out')
        layout = {"order": order, "hidden": hidden}
        if sort is not None:
            layout["sort"] = {"key": sort["key"], "dir": sort["dir"]}
        with self._lock:
            if not order and not hidden and sort is None:
                # Windows refuses while it is being read
                retrying(lambda: self.path.unlink(missing_ok=True))
            else:
                self.folder.mkdir(parents=True, exist_ok=True)
                text = json.dumps({"version": VERSION} | layout, indent=2, ensure_ascii=False)
                _write_atomic(self.path, (text + "\n").encode("utf-8"))
        return layout
