"""The Jobs table's column order, hidden columns, sort, column widths and row heights, saved for
the signed-in account so the layout follows the person rather than the browser. One columns.json
in the survey folder, so Download my data takes it too."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from .file_retry import retrying
from .onboarding import SurveyError, _write_atomic

LAYOUT_FILE = "columns.json"
VERSION = 1
MAX_SIZE = 2000  # pixels; the page keeps its own, tighter limits


def _blank() -> dict:
    return {"order": [], "hidden": []}


def _is_size(value) -> bool:
    return type(value) is int and 1 <= value <= MAX_SIZE


def _is_sort(sort) -> bool:
    """Whether sort is {"key": column key, "dir": 1 or -1}, as the page keeps it."""
    return (
        isinstance(sort, dict)
        and isinstance(sort.get("key"), str)
        and type(sort.get("dir")) is int
        and sort["dir"] in (1, -1)
    )


class ColumnPrefs:
    """The Jobs table's saved column order, hidden columns, sort and sizes. The file is made on the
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
        there too, {"key": column key, "dir": 1 | -1}, while the jobs are sorted by a column,
        and, only when any are set, "widths" ({column key: pixels}, "actions" being the Apply
        column) and "heights" ({job id, as text: pixels})."""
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
        for kind in ("widths", "heights"):
            saved = data.get(kind)
            if isinstance(saved, dict) and (
                sizes := {k: v for k, v in saved.items() if _is_size(v)}
            ):
                layout[kind] = sizes
        return layout

    def save(self, order, hidden, sort=None, widths=None, heights=None) -> dict:
        """Save the person's column order and hidden columns ([] for either resets it), the
        column the jobs are sorted by (None: their own order, else rank order), and the column
        widths and row heights they set ({} resets them, None keeps the saved ones); SurveyError
        for anything that isn't a list of column keys, a sort, or sizes in pixels."""
        if not isinstance(order, list) or not all(isinstance(k, str) for k in order):
            raise SurveyError('send {"order": [column keys, left to right], "hidden": [...]}')
        if not isinstance(hidden, list) or not all(isinstance(k, str) for k in hidden):
            raise SurveyError('send {"order": [...], "hidden": [column keys]}')
        if sort is not None and not _is_sort(sort):
            raise SurveyError('send "sort" as {"key": column key, "dir": 1 or -1}, or leave it out')
        sizes = {"widths": widths, "heights": heights}
        for kind, given in sizes.items():
            if given is not None and not (
                isinstance(given, dict) and all(_is_size(v) for v in given.values())
            ):
                raise SurveyError(f'"{kind}" must be whole pixels from 1 to {MAX_SIZE}')
        layout = {"order": order, "hidden": hidden}
        if sort is not None:
            layout["sort"] = {"key": sort["key"], "dir": sort["dir"]}
        with self._lock:
            before = self.load()
            for kind, given in sizes.items():
                if kept := before.get(kind) if given is None else given:
                    layout[kind] = kept
            if not any(layout.values()):
                # Windows refuses while it is being read
                retrying(lambda: self.path.unlink(missing_ok=True))
            else:
                self.folder.mkdir(parents=True, exist_ok=True)
                text = json.dumps({"version": VERSION} | layout, indent=2, ensure_ascii=False)
                _write_atomic(self.path, (text + "\n").encode("utf-8"))
        return layout
