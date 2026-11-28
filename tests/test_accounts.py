import hashlib
import io
import json
import math
import os
import urllib.error
from datetime import datetime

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
    fields = ("folder", "db", "prefs", "applications", "onboarding", "resume", "applicant",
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
        "JOB_PIPELINE_RESUME_DIR": str(paths.resume),  # its own, never the server's resume/
        "JOB_PIPELINE_ONBOARDING": str(paths.onboarding),  # its survey's templates
    }
    assert paths.resume == paths.folder / "resume"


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


# --- finding and listing the accounts already there ---


def test_prepare_records_who_the_folder_belongs_to_once(tmp_path):
    paths = accounts.own_paths(tmp_path, {"email": "Pat@Example.com"})
    paths.prepare()
    info = paths.folder / accounts.ACCOUNT_FILE
    assert json.loads(info.read_text(encoding="utf-8")) == {"identity": "pat@example.com"}
    robot = accounts.own_paths(tmp_path, {"common_name": "robot.access"})
    robot.prepare()
    assert json.loads((robot.folder / accounts.ACCOUNT_FILE).read_text(encoding="utf-8")) == {
        "identity": "robot.access"
    }


def test_an_existing_account_is_found_by_its_email_or_service_token(tmp_path):
    accounts.own_paths(tmp_path, {"email": "pat@example.com"}).folder.mkdir(parents=True)
    paths = accounts.existing(tmp_path, " PAT@example.com ")
    assert paths.folder == accounts.own_paths(tmp_path, {"email": "pat@example.com"}).folder
    # A folder made before account.json existed gets it now, so the listing can name it.
    assert json.loads((paths.folder / accounts.ACCOUNT_FILE).read_text(encoding="utf-8")) == {
        "identity": "pat@example.com"
    }
    accounts.own_paths(tmp_path, {"common_name": "robot.access"}).folder.mkdir()
    assert accounts.existing(tmp_path, "robot.access").folder.is_dir()


def test_an_unknown_account_is_refused_and_nothing_is_made(tmp_path):
    profiles = tmp_path / "profiles"
    with pytest.raises(accounts.AccountError, match="No account for nobody@example.com"):
        accounts.existing(profiles, "nobody@example.com")
    assert not profiles.exists()
    with pytest.raises(accounts.AccountError, match="give the account's sign-in email"):
        accounts.existing(profiles, "  ")


def test_the_listing_names_each_account_with_its_jobs_and_last_activity(tmp_path):
    pat = accounts.own_paths(tmp_path, {"email": "pat@example.com"})
    pat.prepare()
    with JobDB(pat.db) as jobs, jobs.write():
        jobs.insert(company="Acme", title="AI Engineer", url="https://example.com/1")
        jobs.insert(company="Zeta", title="FDE", url="https://example.com/2")
    os.utime(pat.db, (2_000_000_000, 2_000_000_000))
    old = tmp_path / ("0" * 64)  # a folder from before account.json, never opened since
    (old / "onboarding").mkdir(parents=True)
    (old / "onboarding" / "answers.json").write_text("{}", encoding="utf-8")
    os.utime(old / "onboarding" / "answers.json", (1_000_000_000, 1_000_000_000))
    (tmp_path / "stray.txt").write_text("not an account", encoding="utf-8")

    rows = accounts.listing(tmp_path)
    assert [(r.identity, r.jobs) for r in rows] == [("pat@example.com", 2), ("", None)]
    assert rows[0].folder == pat.folder and rows[1].folder == old
    assert rows[0].last_active.timestamp() >= 2_000_000_000
    assert rows[1].last_active == datetime.fromtimestamp(1_000_000_000)
    assert accounts.listing(tmp_path / "none") == []


def test_the_listing_ignores_the_browser_profiles_own_files(tmp_path):
    pat = accounts.own_paths(tmp_path, {"email": "pat@example.com"})
    pat.prepare()
    for f in (pat.prefs, pat.folder / accounts.ACCOUNT_FILE):
        os.utime(f, (1_000_000_000, 1_000_000_000))
    (pat.browser_profile / "Default").mkdir(parents=True)
    (pat.browser_profile / "Default" / "Cookies").write_bytes(b"x")  # Chrome writes it anytime
    (row,) = accounts.listing(tmp_path)
    assert row.last_active == datetime.fromtimestamp(1_000_000_000)
    assert row.jobs is None  # no database yet


# --- an account's own AI key ---

SECRET = "u0ROuRSRJKBDyfD0kfXzb6k3yVxkFyTA3B8D7RKyQ4M="  # a Fernet key, made for these tests
API_KEY = "sk-ant-api03-" + "x" * 40


def credential(tmp_path, secret=SECRET):
    return accounts.Credential(tmp_path / "acct", secret)


def test_a_saved_ai_key_is_encrypted_in_the_accounts_folder(tmp_path):
    cred = credential(tmp_path)
    assert cred.available() and not cred.saved()
    cred.save(f"  {API_KEY}\n")
    assert cred.saved()
    stored = (tmp_path / "acct" / accounts.CREDENTIAL_FILE).read_bytes()
    assert API_KEY.encode() not in stored
    assert cred.key() == API_KEY


def test_a_saved_ai_key_can_be_replaced_and_removed_from_disk(tmp_path):
    cred = credential(tmp_path)
    cred.save(API_KEY)
    cred.save(API_KEY + "y")
    assert cred.key() == API_KEY + "y"
    cred.remove()
    assert not cred.saved() and not (tmp_path / "acct" / accounts.CREDENTIAL_FILE).exists()
    cred.remove()  # nothing saved: nothing to do


def test_without_the_servers_secret_no_ai_key_is_saved(tmp_path):
    cred = credential(tmp_path, secret=None)
    assert not cred.available()
    with pytest.raises(accounts.CredentialError, match=accounts.SECRET_VAR):
        cred.save(API_KEY)
    assert not cred.saved()


def test_a_bad_secret_is_refused_by_name(tmp_path):
    with pytest.raises(accounts.CredentialError, match=accounts.SECRET_VAR):
        accounts.Credential(tmp_path, "not a key")


def test_a_key_saved_under_another_secret_cant_be_read(tmp_path):
    credential(tmp_path).save(API_KEY)
    other = credential(tmp_path, secret="Zk1GBGTXsLjd6jA1SBQ7Yhv7v0W3XDpO7fBaSD6KcB0=")
    assert other.saved()
    with pytest.raises(accounts.CredentialError, match="save it again"):
        other.key()


@pytest.mark.parametrize(
    "bad",
    ["", "   ", "sk-ant-api03 with spaces", "hello", "sk-ant-oat01-" + "x" * 40,
     "sk-ant-api03-" + "x" * 600],
)  # fmt: skip
def test_only_an_anthropic_api_key_is_saved(tmp_path, bad):
    cred = credential(tmp_path)
    with pytest.raises(accounts.CredentialError):
        cred.save(bad)
    assert not cred.saved()


def test_a_run_on_the_accounts_own_key_gets_it_and_none_of_the_servers(tmp_path):
    cred = credential(tmp_path)
    cred.save(API_KEY)
    env = cred.environ()
    assert env["ANTHROPIC_API_KEY"] == API_KEY
    assert env[accounts.OWN_KEY_VAR] == "1"
    server = ("OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY",
              "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", accounts.SECRET_VAR)  # fmt: skip
    for var in server:
        assert env[var] == ""  # blank, so the run's own .env load can't bring it back


def test_a_policy_allows_an_account_with_its_own_key():
    policy = accounts.Policy(frozenset({"owner@example.com"}))
    assert not policy.may_use_ai({"email": "pat@example.com"})
    assert policy.may_use_ai({"email": "pat@example.com"}, own_key=True)


# --- checking a key with Anthropic when it is saved ---


class KeyCheck:
    """A fake for the one request a save makes: answers with status, or raises error."""

    def __init__(self, status=200, error=None):
        self.status, self.error, self.requests = status, error, []

    def __call__(self, request, timeout=None):
        self.requests.append((request, timeout))
        if self.error is not None:
            raise self.error
        if self.status >= 400:
            raise urllib.error.HTTPError(request.full_url, self.status, "no", {}, None)
        return io.BytesIO(b'{"data": []}')


def test_saving_a_key_lists_anthropics_models_with_it(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "urlopen", check := KeyCheck())
    assert credential(tmp_path).save(API_KEY) is True  # checked
    ((request, timeout),) = check.requests
    assert request.get_method() == "GET"
    assert request.full_url.startswith("https://api.anthropic.com/v1/models")
    assert request.get_header("X-api-key") == API_KEY
    assert request.get_header("Anthropic-version")
    assert timeout and timeout <= 15


@pytest.mark.parametrize("status", [401, 403])
def test_a_key_anthropic_refuses_is_not_saved(tmp_path, monkeypatch, status):
    monkeypatch.setattr(accounts, "urlopen", KeyCheck(status))
    cred = credential(tmp_path)
    with pytest.raises(accounts.CredentialError, match="Anthropic refused"):
        cred.save(API_KEY)
    assert not cred.saved()


@pytest.mark.parametrize(
    "check",
    [KeyCheck(error=urllib.error.URLError("offline")), KeyCheck(error=TimeoutError()),
     KeyCheck(error=OSError("reset")), KeyCheck(500), KeyCheck(429)],
)  # fmt: skip
def test_a_key_that_cant_be_checked_is_saved_anyway(tmp_path, monkeypatch, check):
    monkeypatch.setattr(accounts, "urlopen", check)
    cred = credential(tmp_path)
    assert cred.save(API_KEY) is False  # saved, not checked
    assert cred.key() == API_KEY


def test_a_key_in_the_wrong_format_is_refused_before_any_request(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "urlopen", check := KeyCheck())
    with pytest.raises(accounts.CredentialError):
        credential(tmp_path).save("hello")
    assert check.requests == []


# --- the account's own monthly cap on its key ---


def test_an_account_keeps_the_model_lists_cap_until_it_sets_one(tmp_path):
    cred = credential(tmp_path)
    assert cred.cap() is None
    cred.set_cap(12.5)
    assert cred.cap() == 12.5
    cap_file = tmp_path / "acct" / accounts.CAP_FILE
    assert json.loads(cap_file.read_text(encoding="utf-8")) == {"monthly_usd": 12.5}
    assert not (tmp_path / "acct" / accounts.CREDENTIAL_FILE).exists()  # not in the key file
    cred.set_cap(None)  # no cap
    assert cred.cap() == math.inf
    assert json.loads(cap_file.read_text(encoding="utf-8")) == {"monthly_usd": None}


def test_the_cap_outlives_replacing_or_removing_the_key(tmp_path):
    cred = credential(tmp_path)
    cred.set_cap(7)
    cred.save(API_KEY)
    cred.remove()
    assert cred.cap() == 7


@pytest.mark.parametrize("bad", [0, -1, "10", True, math.nan, math.inf, 100_001, [5]])
def test_a_cap_must_be_a_positive_amount(tmp_path, bad):
    cred = credential(tmp_path)
    with pytest.raises(accounts.CredentialError):
        cred.set_cap(bad)
    assert cred.cap() is None


def test_a_damaged_cap_file_keeps_the_model_lists_cap(tmp_path):
    cred = credential(tmp_path)
    (tmp_path / "acct").mkdir()
    (tmp_path / "acct" / accounts.CAP_FILE).write_text("{oops", encoding="utf-8")
    assert cred.cap() is None


def test_a_run_on_the_accounts_own_key_gets_its_cap(tmp_path):
    cred = credential(tmp_path)
    cred.save(API_KEY)
    assert cred.environ()[accounts.OWN_CAP_VAR] == ""  # the model list's
    cred.set_cap(15)
    assert cred.environ()[accounts.OWN_CAP_VAR] == "15"
    cred.set_cap(None)
    assert cred.environ()[accounts.OWN_CAP_VAR] == "none"
