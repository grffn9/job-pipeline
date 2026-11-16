import pytest

from job_scan import cli


@pytest.fixture(autouse=True)
def empty_prefs(tmp_path_factory, monkeypatch):
    """Point JOB_SCAN_PREFS at an empty prefs file so no test reads the real prefs.yaml.

    The file lives in its own temp folder, so tests that own tmp_path see nothing extra there.
    """
    path = tmp_path_factory.mktemp("prefs") / "prefs.yaml"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("JOB_SCAN_PREFS", str(path))
    return path


@pytest.fixture(autouse=True)
def isolated_root(tmp_path_factory, monkeypatch):
    """Resolve the project folder (runs/, backups, jobs.db, .env) to an empty temp folder, so
    no test writes backups or reports into the real project. Tests that need their own root
    still patch cli.ROOT themselves."""
    root = tmp_path_factory.mktemp("root")
    monkeypatch.setattr(cli, "ROOT", root)
    monkeypatch.delenv("JOB_SCAN_DB", raising=False)
    return root
