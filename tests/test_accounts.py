import hashlib

import pytest

from job_pipeline import accounts
from job_pipeline.db import JobDB


def test_an_account_is_named_by_its_email_in_lower_case_or_its_service_token():
    assert accounts.identity({"email": " Pat@Example.COM "}) == "pat@example.com"
    assert accounts.identity({"common_name": "robot.access"}) == "robot.access"
    with pytest.raises(accounts.AccountError):
        accounts.identity({"sub": "nobody"})


def test_the_account_key_is_the_hash_the_survey_folders_already_use():
    # profiles/<key>/onboarding existed before accounts.py: the same key keeps those answers.
    key = hashlib.sha256(b"pat@example.com").hexdigest()
    assert accounts.key({"email": "Pat@Example.com"}) == key


def test_a_new_account_gets_every_file_in_its_own_folder(tmp_path):
    paths = accounts.own_paths(tmp_path / "profiles", {"email": "pat@example.com"})
    folder = tmp_path / "profiles" / accounts.key({"email": "pat@example.com"})
    assert paths.folder == folder
    assert paths.db == folder / "jobs.db"
    assert paths.prefs == folder / "prefs.yaml"
    assert paths.applications == folder / "applications"
    assert paths.onboarding == folder / "onboarding"
    assert paths.applicant == folder / "applicant.yaml"
    assert paths.browser_profile == folder / "browser-profile"
    assert paths.runs == folder / "runs"


def test_two_accounts_share_no_path(tmp_path):
    a = accounts.own_paths(tmp_path, {"email": "a@example.com"})
    b = accounts.own_paths(tmp_path, {"email": "b@example.com"})
    fields = ("folder", "db", "prefs", "applications", "onboarding", "applicant",
              "browser_profile", "runs")  # fmt: skip
    assert not {getattr(a, f) for f in fields} & {getattr(b, f) for f in fields}


def test_an_accounts_paths_reach_its_runs_through_the_environment(tmp_path):
    paths = accounts.own_paths(tmp_path, {"email": "pat@example.com"})
    env = paths.environ()
    assert env == {
        "JOB_PIPELINE_DB": str(paths.db),
        "JOB_PIPELINE_PREFS": str(paths.prefs),
        "JOB_PIPELINE_APPLICATIONS": str(paths.applications),
        "JOB_PIPELINE_APPLICANT": str(paths.applicant),
        "JOB_PIPELINE_BROWSER_PROFILE": str(paths.browser_profile),
        "JOB_PIPELINE_RUNS": str(paths.runs),
    }


def test_prepare_makes_the_folder_and_an_empty_prefs_file_once(tmp_path):
    paths = accounts.own_paths(tmp_path, {"email": "pat@example.com"})
    paths.prepare()
    assert paths.prefs.read_text(encoding="utf-8") == ""
    paths.prefs.write_text("rank: [fde]\n", encoding="utf-8")
    paths.prepare()  # a second time keeps what the person saved
    assert paths.prefs.read_text(encoding="utf-8") == "rank: [fde]\n"


# --- who may use the server's AI login ---


def test_ai_users_are_listed_or_everyone_with_a_star():
    policy = accounts.policy({"AI_ALLOWED_EMAILS": "Friend@Example.com, "})
    assert policy.may_use_ai({"email": "friend@example.com"})
    assert not policy.may_use_ai({"email": "me@example.com"})  # a list says exactly who
    everyone = accounts.policy({"AI_ALLOWED_EMAILS": " * "})
    assert everyone.may_use_ai({"email": "anyone@example.com"})
    assert everyone.may_use_ai({"common_name": "robot.access"})


def test_with_no_list_nobody_uses_the_servers_ai_login():
    policy = accounts.policy({})
    assert not policy.may_use_ai({"email": "a@example.com"})


def test_local_development_lets_its_own_user_use_ai_by_default():
    policy = accounts.policy({}, development_email="Dev@Example.com")
    assert policy.may_use_ai({"email": "dev@example.com"})
    assert not policy.may_use_ai({"email": "other@example.com"})


# --- copying the server's existing files into an account ---


def server_files(tmp_path):
    """The files a single-user setup had before accounts: a database, packets and prefs."""
    db = tmp_path / "server" / "jobs.db"
    with JobDB(db) as jobs, jobs.write():
        jobs.insert(company="Acme", title="AI Engineer", url="https://example.com/1",
                    status="ready", packet="1_Acme_AI")  # fmt: skip
    applications = tmp_path / "server" / "applications"
    (applications / "1_Acme_AI").mkdir(parents=True)
    (applications / "1_Acme_AI" / "resume.docx").write_bytes(b"PK")
    prefs = tmp_path / "server" / "prefs.yaml"
    prefs.write_text("rank: [fde]\n", encoding="utf-8")
    return db, applications, prefs


def test_import_copies_the_database_packets_and_prefs_into_the_account(tmp_path):
    db, applications, prefs = server_files(tmp_path)
    paths = accounts.own_paths(tmp_path / "profiles", {"email": "me@example.com"})
    copied = accounts.import_files(paths, db, applications, prefs)
    assert copied == ["job database (1 job)", "1 packet folder", "prefs"]
    with JobDB(paths.db, create=False) as jobs:
        assert [r["title"] for r in jobs.list()] == ["AI Engineer"]
    assert (paths.applications / "1_Acme_AI" / "resume.docx").read_bytes() == b"PK"
    assert paths.prefs.read_text(encoding="utf-8") == "rank: [fde]\n"
    assert db.is_file() and (applications / "1_Acme_AI").is_dir()  # copied, never moved


def test_import_replaces_an_account_that_is_still_empty(tmp_path):
    db, applications, prefs = server_files(tmp_path)
    paths = accounts.own_paths(tmp_path / "profiles", {"email": "me@example.com"})
    paths.prepare()  # signed in once: an empty prefs file and database
    JobDB(paths.db).close()
    accounts.import_files(paths, db, applications, prefs)
    with JobDB(paths.db, create=False) as jobs:
        assert len(jobs.list()) == 1


def test_import_never_overwrites_an_account_with_jobs_or_packets(tmp_path):
    db, applications, prefs = server_files(tmp_path)
    paths = accounts.own_paths(tmp_path / "profiles", {"email": "me@example.com"})
    with JobDB(paths.db) as jobs, jobs.write():
        jobs.insert(company="Zeta", title="Mine", url="https://example.com/z")
    with pytest.raises(accounts.AccountError, match="already has 1 job"):
        accounts.import_files(paths, db, applications, prefs)
    with JobDB(paths.db, create=False) as jobs:
        assert [r["title"] for r in jobs.list()] == ["Mine"]
    paths.db.unlink()
    (paths.applications / "2_Zeta").mkdir(parents=True)
    with pytest.raises(accounts.AccountError, match="already has packets"):
        accounts.import_files(paths, db, applications, prefs)
    assert not paths.db.exists()  # refused before anything was copied


def test_import_skips_what_the_server_does_not_have(tmp_path):
    db, _, _ = server_files(tmp_path)
    paths = accounts.own_paths(tmp_path / "profiles", {"email": "me@example.com"})
    copied = accounts.import_files(paths, db, tmp_path / "none", tmp_path / "none.yaml")
    assert copied == ["job database (1 job)"]
    with pytest.raises(accounts.AccountError, match="No job database"):
        accounts.import_files(paths, tmp_path / "missing.db", tmp_path / "none", None)


# --- removing an account's files ---


def account_with_files(tmp_path):
    """An account that has signed in and used the page: jobs, a packet and survey answers."""
    paths = accounts.own_paths(tmp_path / "profiles", {"email": "gone@example.com"})
    paths.prepare()
    with JobDB(paths.db) as jobs, jobs.write():
        jobs.insert(company="Acme", title="AI Engineer", url="https://example.com/1")
        jobs.insert(company="Zeta", title="FDE", url="https://example.com/2")
    (paths.applications / "1_Acme_AI").mkdir(parents=True)
    (paths.applications / "1_Acme_AI" / "resume.docx").write_bytes(b"PK")
    paths.onboarding.mkdir()
    (paths.onboarding / "answers.json").write_text("{}", encoding="utf-8")
    (paths.onboarding / "resume.docx").write_bytes(b"PK")
    return paths


def test_an_accounts_contents_say_what_removing_it_deletes(tmp_path):
    paths = account_with_files(tmp_path)
    assert accounts.contents(paths) == [
        "job database (2 jobs)",
        "1 packet folder",
        "survey answers and uploads",
    ]
    empty = accounts.own_paths(tmp_path / "profiles", {"email": "new@example.com"})
    empty.prepare()
    assert accounts.contents(empty) == []


def test_remove_deletes_the_accounts_whole_folder_and_nothing_else(tmp_path):
    paths = account_with_files(tmp_path)
    other = accounts.own_paths(tmp_path / "profiles", {"email": "stays@example.com"})
    other.prepare()
    (paths.applications / "1_Acme_AI" / "resume.docx").chmod(0o444)  # read-only goes too
    accounts.remove_files(paths)
    assert not paths.folder.exists()
    assert other.folder.is_dir() and other.prefs.is_file()


def test_remove_refuses_an_account_with_no_folder(tmp_path):
    paths = accounts.own_paths(tmp_path / "profiles", {"email": "never@example.com"})
    with pytest.raises(accounts.AccountError, match="no account folder"):
        accounts.remove_files(paths)


def test_the_owner_is_owner_email_or_locally_the_development_user():
    assert accounts.owner({"OWNER_EMAIL": " Me@Example.com "}) == "me@example.com"
    local = {"APP_ENV": "development", "DEV_AUTH_EMAIL": "Dev@Example.com"}
    assert accounts.owner(local) == "dev@example.com"
    # Hosted, a leftover development email never stands in for the owner.
    assert accounts.owner({"APP_ENV": "production", "DEV_AUTH_EMAIL": "dev@example.com"}) is None


def test_may_sign_in_reads_allowed_emails():
    env = {"ALLOWED_EMAILS": "a@example.com, B@Example.com"}
    assert accounts.may_sign_in("b@example.com", env)
    assert not accounts.may_sign_in("c@example.com", env)
    assert not accounts.may_sign_in("a@example.com", {})
