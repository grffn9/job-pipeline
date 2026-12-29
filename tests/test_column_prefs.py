"""The saved column layout's file, and the moments Windows refuses to open or remove it."""

import json
from pathlib import Path

import pytest

from job_pipeline import file_retry
from job_pipeline.column_prefs import ColumnPrefs
from job_pipeline.onboarding import SurveyError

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


SIZES = {"widths": {"actions": 170, "pay": 240}, "heights": {"7": 80}}


def test_widths_and_heights_are_kept_with_the_layout(prefs):
    assert prefs.save(**LAYOUT, **SIZES) == LAYOUT | SIZES
    assert prefs.load() == LAYOUT | SIZES


def test_a_save_without_sizes_keeps_the_ones_there(prefs):
    prefs.save(**LAYOUT, **SIZES)
    prefs.save(["title"], [])  # a column moved or hidden
    assert prefs.load() == {"order": ["title"], "hidden": []} | SIZES
    prefs.save([], [], widths={})  # Reset columns: the row heights stay
    assert prefs.load() == {"order": [], "hidden": [], "heights": SIZES["heights"]}
    prefs.save([], [], heights={})
    assert not prefs.path.exists()


@pytest.mark.parametrize(
    "sizes", [[], {"pay": "9"}, {"pay": True}, {"pay": 0}, {"pay": 5000}, {"pay": 1.5}]
)
@pytest.mark.parametrize("kind", ["widths", "heights"])
def test_a_size_that_is_not_a_number_of_pixels_is_refused(prefs, kind, sizes):
    with pytest.raises(SurveyError):
        prefs.save([], [], **{kind: sizes})
    assert prefs.load() == LAYOUT


def test_the_companies_widths_are_kept_apart_from_the_jobs_layout(prefs):
    prefs.save(**LAYOUT, **SIZES)
    assert prefs.company_widths() == {}
    prefs.save_company_widths({"notes": 300})
    assert prefs.company_widths() == {"notes": 300}
    assert prefs.load() == LAYOUT | SIZES
    prefs.save([], [], widths={}, heights={})  # the Jobs table's reset
    assert prefs.load() == {"order": [], "hidden": []}
    assert prefs.company_widths() == {"notes": 300}
    prefs.save_company_widths({})
    assert not prefs.path.exists()


@pytest.mark.parametrize("widths", [None, [], {"notes": "9"}, {"notes": 0}, {"notes": 5000}])
def test_a_company_width_that_is_not_a_number_of_pixels_is_refused(prefs, widths):
    prefs.save_company_widths({"notes": 300})
    with pytest.raises(SurveyError):
        prefs.save_company_widths(widths)
    assert prefs.company_widths() == {"notes": 300}
    assert prefs.load() == LAYOUT


def test_broken_sizes_in_the_file_are_left_out(prefs):
    saved = LAYOUT | {"widths": {"pay": "wide", "title": 90}, "heights": [1]}
    prefs.path.write_text(json.dumps(saved), encoding="utf-8")
    assert prefs.load() == LAYOUT | {"widths": {"title": 90}}


def test_a_sort_and_the_sizes_are_saved_side_by_side(prefs):
    sort = {"key": "pay", "dir": -1}
    prefs.save(**LAYOUT, sort=sort, **SIZES)
    assert prefs.load() == LAYOUT | SIZES | {"sort": sort}
    prefs.save(**LAYOUT)  # the sort cleared
    assert prefs.load() == LAYOUT | SIZES


def test_a_broken_saved_sort_is_left_out_and_the_columns_kept(prefs):
    prefs.path.write_text(json.dumps(LAYOUT | {"sort": {"key": "pay", "dir": "up"}}), "utf-8")
    assert prefs.load() == LAYOUT
