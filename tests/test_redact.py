from pathlib import Path

import pytest

from job_pipeline import redact


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        (r"Can't open job database C:\srv\profiles\abc\jobs.db: file is not a database",
         "Can't open job database jobs.db: file is not a database"),
        ("Can't read /srv/app/profiles/abc/prefs.yaml: Is a directory",
         "Can't read prefs.yaml: Is a directory"),
        # an OSError's own text quotes the file, doubling each backslash
        (r"[Errno 2] No such file or directory: 'C:\\Users\\Ada\\bin\\claude'",
         "[Errno 2] No such file or directory: 'claude'"),
        (r"C:\Users\Ada Lovelace\dev\jobs.db is not a job-pipeline database",
         "jobs.db is not a job-pipeline database"),
        ("claude failed in C:/Users/Ada/AppData/Local/Temp/x1/ (exit 1)",
         "claude failed in x1 (exit 1)"),
        (r"\\fileserver\share\jobs.db is locked", "jobs.db is locked"),
    ],
)  # fmt: skip
def test_an_absolute_path_keeps_only_its_name(text, shown):
    assert redact.paths(text) == shown


@pytest.mark.parametrize(
    "text",
    [
        "filters.workplace: 'remote/hybrid' isn't remote, hybrid or onsite",
        "see https://console.anthropic.com/settings/keys for a key",
        "rank: unknown key 'nope'; use any of comp, commute",
        "prefs.yaml: commute: tier 'A' is listed twice",
        "copy it to resume/base.docx and try again",
        "",
    ],
)
def test_text_without_a_server_path_is_left_as_it_is(text):
    assert redact.paths(text) == text


def test_a_real_temporary_path_is_hidden(tmp_path):
    shown = redact.paths(f"Can't read {tmp_path / 'onboarding' / 'answers.json'}: bad JSON")
    assert str(tmp_path) not in shown and shown == "Can't read answers.json: bad JSON"
    assert str(Path(tmp_path).parent) not in redact.paths(repr(str(tmp_path / "x")))
