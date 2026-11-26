import pytest

from job_pipeline import cli


@pytest.fixture(autouse=True)
def empty_prefs(tmp_path_factory, monkeypatch):
    """Point JOB_PIPELINE_PREFS at an empty prefs file so no test reads the real prefs.yaml.

    The file lives in its own temp folder, so tests that own tmp_path see nothing extra there.
    """
    path = tmp_path_factory.mktemp("prefs") / "prefs.yaml"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("JOB_PIPELINE_PREFS", str(path))
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DEV_AUTH_EMAIL", "test@example.com")
    return path


@pytest.fixture(autouse=True)
def isolated_root(tmp_path_factory, monkeypatch):
    """Resolve the project folder (runs/, backups, jobs.db, .env, applications/, resume/,
    applicant.yaml, browser-profile/, profiles/) to an empty temp folder, so no test writes
    backups, reports, packets or survey answers into the real project or reads your resume,
    prompts or profile. Tests that need their own root still patch cli.ROOT themselves."""
    root = tmp_path_factory.mktemp("root")
    monkeypatch.setattr(cli, "ROOT", root)
    for var in (
        "JOB_PIPELINE_DB",
        "JOB_PIPELINE_PROMPTS_DIR",
        "PROMPTS_DIR",
        "JOB_PIPELINE_RESUME_DIR",
        "JOB_PIPELINE_APPLICATIONS",
        "JOB_PIPELINE_APPLICANT",
        "JOB_PIPELINE_BROWSER",
        "JOB_PIPELINE_BROWSER_PROFILE",
        "JOB_PIPELINE_PROFILES",
        "JOB_PIPELINE_RUNS",
        "JOB_PIPELINE_OWNER",
        "AI_ALLOWED_EMAILS",
    ):
        monkeypatch.delenv(var, raising=False)
    return root
