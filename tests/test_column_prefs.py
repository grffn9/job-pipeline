"""The saved column layout's file, and the moments Windows refuses to open or remove it."""

import json
from pathlib import Path

import pytest

from job_pipeline import file_retry
from job_pipeline.column_prefs import ColumnPrefs

LAYOUT = {"order": ["company", "title"], "hidden": ["pay"]}


@pytest.fixture
def prefs(tmp_path):
    prefs = ColumnPrefs(tmp_path)
    prefs.save(**LAYOUT)
    return prefs


def refuse(monkeypatch, method, path, error, times=1):
    """Make Path.<method> raise error the first `times` times it is called on path; the list
    returned grows by one for each refusal."""
    refused, real = [], getattr(Path, method)

    def busy(self, *args, **kwargs):
        if self == path and len(refused) < times:
            refused.append(method)
            raise error
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, busy)
    monkeypatch.setattr(file_retry, "POLL", 0)
    return refused


def test_a_read_windows_refuses_while_the_layout_is_replaced_is_tried_again(prefs, monkeypatch):
    refused = refuse(monkeypatch, "read_text", prefs.path, PermissionError(13, "Permission denied"))
    assert prefs.load() == LAYOUT
    assert refused


def test_a_layout_reset_just_as_it_is_read_is_blank(prefs, monkeypatch):
    # Another thread's reset can remove the file at any moment before the read opens it.
    refused = refuse(monkeypatch, "read_text", prefs.path, FileNotFoundError(2, "No such file"))
    assert prefs.load() == {"order": [], "hidden": []}
    assert refused


def test_a_reset_windows_refuses_while_the_layout_is_read_is_tried_again(prefs, monkeypatch):
    refused = refuse(monkeypatch, "unlink", prefs.path, PermissionError(13, "Access is denied"))
    prefs.save([], [])
    assert refused
    assert not prefs.path.exists()


def test_a_broken_saved_sort_is_left_out_and_the_columns_kept(prefs):
    prefs.path.write_text(json.dumps(LAYOUT | {"sort": {"key": "pay", "dir": "up"}}), "utf-8")
    assert prefs.load() == LAYOUT
