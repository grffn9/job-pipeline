"""The Jobs table's column order and hidden columns, saved for the signed-in account so the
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


class ColumnPrefs:
    """The Jobs table's saved column order and hidden columns. The file is made on the first
    save and removed once both are reset. Safe to share between the server's threads."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self.folder / LAYOUT_FILE

    def load(self) -> dict:
        """{"order": [column key, ...], "hidden": [column key, ...]}; both empty for an
        account with no saved layout, which shows the server's own column order."""
        try:
            data = json.loads(retrying(lambda: self.path.read_text(encoding="utf-8")))
        except FileNotFoundError:  # never saved, or reset by another request just now
            return _blank()
        except ValueError:  # a layout is a convenience: never let it hide the jobs
            return _blank()
        if not isinstance(data, dict):
            return _blank()
        order, hidden = data.get("order"), data.get("hidden")
        return {
            "order": [k for k in order if isinstance(k, str)] if isinstance(order, list) else [],
            "hidden": [k for k in hidden if isinstance(k, str)] if isinstance(hidden, list) else [],
        }

    def save(self, order, hidden) -> dict:
        """Save the person's column order and hidden columns ([] for either resets it);
        SurveyError for anything that isn't a list of column keys."""
        if not isinstance(order, list) or not all(isinstance(k, str) for k in order):
            raise SurveyError('send {"order": [column keys, left to right], "hidden": [...]}')
        if not isinstance(hidden, list) or not all(isinstance(k, str) for k in hidden):
            raise SurveyError('send {"order": [...], "hidden": [column keys]}')
        layout = {"order": order, "hidden": hidden}
        with self._lock:
            if not order and not hidden:
                # Windows refuses while it is being read
                retrying(lambda: self.path.unlink(missing_ok=True))
            else:
                self.folder.mkdir(parents=True, exist_ok=True)
                text = json.dumps({"version": VERSION} | layout, indent=2, ensure_ascii=False)
                _write_atomic(self.path, (text + "\n").encode("utf-8"))
        return layout
