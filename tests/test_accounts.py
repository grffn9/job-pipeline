import base64
import hashlib
import io
import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier

import pytest

from job_pipeline import accounts, llm, model_backends, prep_file, redact
from job_pipeline.db import JobDB
from job_pipeline.file_lock import locked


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
        "JOB_PIPELINE_RESUME_LINKS": "0",  # whose links its builds leave out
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


def test_with_no_list_the_owner_alone_uses_the_servers_ai_and_everyone_brings_their_own():
    policy = accounts.policy({"OWNER_EMAIL": " Owner@Example.com "})
    assert policy.may_use_ai({"email": "owner@example.com"})
    assert not policy.may_use_ai({"email": "friend@example.com"})
    assert policy.may_use_ai({"email": "friend@example.com"}, own_key=True)
    listed = accounts.policy({"OWNER_EMAIL": "owner@example.com", "AI_ALLOWED_EMAILS": "f@x.com"})
    assert not listed.may_use_ai({"email": "owner@example.com"})  # a list says exactly who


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


@pytest.mark.parametrize(
    ("kept", "says"), [(0, "already has 2 removed jobs"), (1, "already has 1 job and 2 removed")]
)
def test_import_never_overwrites_an_accounts_removed_jobs(tmp_path, kept, says):
    db, applications, prefs = server_files(tmp_path)
    paths = accounts.own_paths(tmp_path / "profiles", {"email": "me@example.com"})
    with JobDB(paths.db) as jobs:
        with jobs.write():
            for n in range(2 + kept):
                jobs.insert(company="Zeta", title=f"Mine {n}", url=f"https://example.com/z{n}",
                            notes="spoke to them")  # fmt: skip
        for row in jobs.list()[:2]:
            jobs.remove(row["id"], "2026-01-02")
    with pytest.raises(accounts.AccountError, match=says):
        accounts.import_files(paths, db, applications, prefs)
    with JobDB(paths.db, create=False) as jobs:
        assert [r["notes"] for r in jobs.list(removed=True)] == ["spoke to them"] * 2
    assert not paths.applications.exists()  # refused before anything was copied


@pytest.mark.parametrize("database", [True, False], ids=["empty database", "no database"])
def test_import_never_leaves_old_prep_under_an_imported_job(tmp_path, database):
    db, applications, prefs = server_files(tmp_path)
    paths = accounts.own_paths(tmp_path / "profiles", {"email": "me@example.com"})
    if database:
        JobDB(paths.db).close()
    prep = paths.folder / "interview_prep.json"
    prep_file.write(prep, {"job-1": {"questions": ["Why Zeta?"]}})
    with pytest.raises(accounts.AccountError, match="already has interview prep"):
        accounts.import_files(paths, db, applications, prefs)
    assert prep_file.read(prep) == {"job-1": {"questions": ["Why Zeta?"]}}
    assert paths.db.exists() == database and not paths.applications.exists()
    prep_file.write(prep, {})  # what is left once each job's prep was dropped with its job
    accounts.import_files(paths, db, applications, prefs)
    with JobDB(paths.db, create=False) as jobs:
        assert [r["title"] for r in jobs.list()] == ["AI Engineer"]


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


def test_a_removed_accounts_folder_is_never_used_again(tmp_path):
    profiles, user = tmp_path / "profiles", {"email": "gone@example.com"}
    names = []
    for _ in range(3):
        paths = accounts.own_paths(profiles, user)
        paths.prepare()
        assert accounts.existing(profiles, "gone@example.com") == paths
        assert [r.folder for r in accounts.listing(profiles)] == [paths.folder]
        names.append(paths.folder.name)
        accounts.remove_files(paths)
    key = accounts.key(user)
    assert names == [key, f"{key}-2", f"{key}-3"]
    other = accounts.own_paths(profiles, {"email": "stays@example.com"})
    assert other.folder.name == accounts.key({"email": "stays@example.com"})


def test_an_unreadable_record_of_removals_is_never_guessed_at(tmp_path):
    user = {"email": "gone@example.com"}
    (tmp_path / f"{accounts.key(user)}.removed").write_text("?", encoding="utf-8")
    with pytest.raises(accounts.AccountError, match="can't be read"):
        accounts.own_paths(tmp_path, user)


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


NEW_SECRET = "bmV3LXNlY3JldC1tYWRlLWZvci10aGVzZS10ZXN0cyE="  # the server's, once it changed


def key_files(folder):
    return sorted(p.name for p in folder.glob("ai-key*"))


def test_saving_a_key_keeps_the_ones_a_changed_secret_cant_read(tmp_path):
    folder, old = tmp_path / "acct", credential(tmp_path)
    old.save(API_KEY)
    old.save(OPENAI_KEY, "openai")
    before = old.path.read_bytes()
    cred = credential(tmp_path, NEW_SECRET)
    with pytest.raises(accounts.CredentialError, match="kept, not deleted"):
        cred.providers()
    assert cred.take_notice() == ""
    cred.save(GEMINI_KEY, "gemini")
    assert cred.providers() == ["gemini"] and cred.key("gemini") == GEMINI_KEY
    assert "kept, not deleted" in cred.take_notice() and cred.take_notice() == ""
    kept = folder / "ai-keys.unreadable.enc"
    assert key_files(folder) == ["ai-keys.enc", kept.name] and kept.read_bytes() == before
    if os.name == "posix":
        assert kept.stat().st_mode & 0o777 == 0o600
    cred.save(API_KEY)  # readable now: nothing more to set aside, or to say
    assert key_files(folder) == ["ai-keys.enc", kept.name] and cred.take_notice() == ""
    third = credential(tmp_path, SECRET)  # changed again: the one kept before stays too
    third.save(OPENAI_KEY, "openai")
    assert key_files(folder) == ["ai-keys.enc", "ai-keys.unreadable-2.enc", kept.name]
    assert kept.read_bytes() == before
    os.replace(kept, third.path)  # what docs/DEPLOY.md says to do
    assert third.providers() == ["anthropic", "openai"]


def test_removing_one_key_keeps_the_ones_a_changed_secret_cant_read(tmp_path):
    old = credential(tmp_path)
    old.save(API_KEY)
    old.save(OPENAI_KEY, "openai")
    for secret in (NEW_SECRET, None):
        with pytest.raises(accounts.CredentialError):
            credential(tmp_path, secret).remove("openai")
    claude = SignedIn(tmp_path)
    accounts.Credential(tmp_path / "acct", NEW_SECRET, claude=claude).remove("claude")
    assert claude.signed_out  # its sign-in isn't in the key file
    assert credential(tmp_path).providers() == ["anthropic", "openai"]  # the old secret, back
    assert key_files(tmp_path / "acct") == ["ai-keys.enc"]


def test_a_key_from_before_there_were_providers_is_kept_when_it_cant_be_read(tmp_path):
    folder = tmp_path / "acct"
    folder.mkdir()
    legacy = folder / accounts.LEGACY_CREDENTIAL_FILE
    legacy.write_bytes(before := credential(tmp_path)._fernet.encrypt(API_KEY.encode()))
    credential(tmp_path, NEW_SECRET).save(OPENAI_KEY, "openai")
    assert key_files(folder) == ["ai-key.unreadable.enc", "ai-keys.enc"]
    assert (folder / "ai-key.unreadable.enc").read_bytes() == before


def test_removing_every_key_or_the_account_deletes_the_ones_set_aside(tmp_path):
    paths = accounts.own_paths(tmp_path, {"email": "pat@example.com"})
    accounts.Credential(paths.folder, SECRET).save(API_KEY)
    cred = accounts.Credential(paths.folder, NEW_SECRET)
    cred.save(API_KEY)
    assert len(key_files(paths.folder)) == 2
    cred.remove()
    assert key_files(paths.folder) == [] and not cred.saved()
    cred.save(API_KEY)
    accounts.Credential(paths.folder, SECRET).save(API_KEY)
    accounts.remove_files(paths)
    assert not paths.folder.exists()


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
    with pytest.raises(accounts.CredentialError, match="connect them again"):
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
              "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN", "ANTHROPIC_AUTH_TOKEN",
              "ANTHROPIC_CUSTOM_HEADERS", accounts.SECRET_VAR)  # fmt: skip
    for var in server:
        assert env[var] == ""  # blank, so the run's own .env load can't bring it back
    # not blank: the Anthropic SDK would take that as the address to call
    assert "ANTHROPIC_BASE_URL" not in env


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


def test_a_cap_can_be_set_for_one_provider(tmp_path):
    cred = credential(tmp_path)
    cred.set_cap(50, "anthropic")
    cred.set_cap(None, "openrouter")
    assert cred.caps() == {"anthropic": 50, "openrouter": math.inf}
    assert cred.cap() is None  # the others keep the model list's
    cred.set_cap(5, "openrouter")
    assert cred.caps() == {"anthropic": 50, "openrouter": 5}
    with pytest.raises(accounts.CredentialError):
        cred.set_cap(0, "anthropic")
    for plan in ("claude", "copilot", "nobody", ""):  # no per-call price, or no provider
        with pytest.raises(accounts.CredentialError):
            cred.set_cap(5, plan)
    assert cred.caps() == {"anthropic": 50, "openrouter": 5}
    cred.set_cap(8)  # one for all of them again
    assert cred.cap() == 8 and cred.caps() == {}


@pytest.mark.parametrize(("usd", "cap"), [(12.5, 12.5), (None, math.inf)])
def test_a_cap_file_from_before_still_caps_every_provider(tmp_path, usd, cap):
    cred = credential(tmp_path)
    cred.save(API_KEY)
    cap_file = tmp_path / "acct" / accounts.CAP_FILE
    cap_file.write_text(json.dumps({"monthly_usd": usd}), encoding="utf-8")
    assert cred.cap() == cap and cred.caps() == {}
    cred.set_cap(3, "openrouter")  # one gets its own, and the rest keep the old one
    assert cred.cap() == cap and cred.caps() == {"openrouter": 3}
    assert cred.environ()[accounts.OWN_CAP_VAR] == ("none" if usd is None else "12.5")
    assert cred.environ()[accounts.OWN_CAPS_VAR] == "openrouter=3"


@pytest.mark.parametrize("providers", [[], "x", {"anthropic": "5"}, {"nobody": 5}, {"openai": -1}])
def test_a_damaged_cap_for_a_provider_is_left_out(tmp_path, providers):
    cred = credential(tmp_path)
    (tmp_path / "acct").mkdir()
    saved = json.dumps({"monthly_usd": 6, "providers": providers})
    (tmp_path / "acct" / accounts.CAP_FILE).write_text(saved, encoding="utf-8")
    assert cred.cap() == 6 and cred.caps() == {}


def test_a_run_on_the_accounts_own_key_gets_its_cap(tmp_path):
    cred = credential(tmp_path)
    cred.save(API_KEY)
    assert cred.environ()[accounts.OWN_CAP_VAR] == ""  # the model list's
    cred.set_cap(15)
    assert cred.environ()[accounts.OWN_CAP_VAR] == "15"
    cred.set_cap(None)
    assert cred.environ()[accounts.OWN_CAP_VAR] == "none"
    assert cred.environ()[accounts.OWN_CAPS_VAR] == ""
    cred.set_cap(12345.67, "anthropic")
    cred.set_cap(None, "openai")
    assert cred.environ()[accounts.OWN_CAPS_VAR] == "anthropic=12345.67,openai=none"


# --- connecting several AI providers ---

OPENAI_KEY = "sk-proj-" + "o" * 40
GEMINI_KEY = "AIza" + "g" * 35
OPENROUTER_KEY = "sk-or-v1-" + "r" * 64
DEEPSEEK_KEY = "sk-" + "0123456789abcdef" * 2
GROQ_KEY = "gsk_" + "Gq3" * 18
XAI_KEY = "xai-" + "Xa4" * 26
MISTRAL_KEY = "Mi5" * 10 + "aB"
KEYS = {"anthropic": API_KEY, "openai": OPENAI_KEY, "gemini": GEMINI_KEY,
        "openrouter": OPENROUTER_KEY, "deepseek": DEEPSEEK_KEY, "groq": GROQ_KEY,
        "xai": XAI_KEY, "mistral": MISTRAL_KEY}  # fmt: skip
OPENAI_COMPATIBLE = ("deepseek", "groq", "xai", "mistral")


def test_each_providers_key_is_saved_encrypted_and_listed_in_catalog_order(tmp_path):
    cred = credential(tmp_path)
    cred.save(OPENROUTER_KEY, "openrouter")
    cred.save(f" {OPENAI_KEY}\n", "openai")
    assert cred.providers() == ["openrouter", "openai"]
    stored = (tmp_path / "acct" / accounts.CREDENTIAL_FILE).read_bytes()
    assert OPENAI_KEY.encode() not in stored and OPENROUTER_KEY.encode() not in stored
    assert cred.key("openai") == OPENAI_KEY
    assert cred.own_env() == {"OPENROUTER_API_KEY": OPENROUTER_KEY, "OPENAI_API_KEY": OPENAI_KEY}
    with pytest.raises(accounts.CredentialError, match="Anthropic"):
        cred.key()  # none saved for it


def test_removing_one_provider_keeps_the_others_and_removing_all_deletes_the_file(tmp_path):
    cred = credential(tmp_path)
    for provider, key in KEYS.items():
        cred.save(key, provider)
    cred.remove("gemini")
    assert cred.providers() == ["anthropic", "openrouter", "openai", *OPENAI_COMPATIBLE]
    cred.remove()
    assert not cred.saved() and cred.providers() == []
    assert not (tmp_path / "acct" / accounts.CREDENTIAL_FILE).exists()


def test_removing_the_default_provider_leaves_other_credentials_with_no_active_one(tmp_path):
    cred = credential(tmp_path)
    cred.save(API_KEY, "anthropic")
    cred.save(OPENAI_KEY, "openai")
    assert cred.active_provider() == "anthropic"

    cred.remove("anthropic")
    reopened = credential(tmp_path)
    assert reopened.providers() == ["openai"]
    assert reopened.active_provider() is None
    assert reopened.key("openai") == OPENAI_KEY
    assert reopened.set_preferred("openai") == "openai"
    assert credential(tmp_path).active_provider() == "openai"


def test_switching_migrates_the_old_selection_into_the_encrypted_credentials(tmp_path):
    cred = credential(tmp_path)
    cred.save(API_KEY, "anthropic")
    cred.save(OPENAI_KEY, "openai")
    old = cred.path.with_name(accounts.LEGACY_PREFERRED_FILE)
    old.write_text('{"provider": "openai"}', encoding="utf-8")
    assert cred.active_provider() == "openai"

    cred.set_preferred("anthropic")
    assert not old.exists()
    assert b"anthropic" not in cred.path.read_bytes()
    assert credential(tmp_path).preferred_provider() == "anthropic"
    cred.remove("openai")
    assert cred.active_provider() == "anthropic"


@pytest.mark.parametrize(
    "provider, key, named",
    [("openai", API_KEY, "Anthropic"), ("anthropic", OPENROUTER_KEY, "OpenRouter"),
     ("gemini", OPENAI_KEY, "OpenAI"), ("openrouter", GEMINI_KEY, "Gemini"),
     ("openai", DEEPSEEK_KEY, "DeepSeek"), ("gemini", DEEPSEEK_KEY, "DeepSeek"),
     ("deepseek", OPENAI_KEY, "OpenAI"), ("xai", GROQ_KEY, "Groq"), ("groq", XAI_KEY, "xAI"),
     ("openai", MISTRAL_KEY, "Mistral"), ("mistral", GEMINI_KEY, "Gemini")],
)  # fmt: skip
def test_a_key_pasted_under_the_wrong_provider_is_refused_by_its_name(tmp_path, provider, key,
                                                                      named):  # fmt: skip
    cred = credential(tmp_path)
    with pytest.raises(accounts.CredentialError, match=named) as e:
        cred.save(key, provider)
    assert "an Google" not in str(e.value) and "a OpenAI" not in str(e.value)
    assert not cred.saved()


def test_an_unknown_provider_is_refused(tmp_path):
    with pytest.raises(accounts.CredentialError, match="provider"):
        credential(tmp_path).save(API_KEY, "chatgpt")


@pytest.mark.parametrize(
    "provider, url, header, value",
    [("openai", "https://api.openai.com/v1/models", "Authorization", f"Bearer {OPENAI_KEY}"),
     ("gemini", "https://generativelanguage.googleapis.com/v1beta/models", "X-goog-api-key",
      GEMINI_KEY),
     ("openrouter", "https://openrouter.ai/api/v1/key", "Authorization",
      f"Bearer {OPENROUTER_KEY}"),
     ("deepseek", "https://api.deepseek.com/models", "Authorization", f"Bearer {DEEPSEEK_KEY}"),
     ("groq", "https://api.groq.com/openai/v1/models", "Authorization", f"Bearer {GROQ_KEY}"),
     ("xai", "https://api.x.ai/v1/models", "Authorization", f"Bearer {XAI_KEY}"),
     ("mistral", "https://api.mistral.ai/v1/models", "Authorization", f"Bearer {MISTRAL_KEY}")],
)  # fmt: skip
def test_each_provider_checks_its_key_with_a_request_that_bills_nothing(tmp_path, monkeypatch,
                                                                        provider, url, header,
                                                                        value):  # fmt: skip
    monkeypatch.setattr(accounts, "urlopen", check := KeyCheck())
    assert credential(tmp_path).save(KEYS[provider], provider) is True
    ((request, _),) = check.requests
    assert request.get_method() == "GET" and request.full_url.startswith(url)
    assert request.get_header(header) == value


@pytest.mark.parametrize("provider, status", [("openai", 401), ("gemini", 400),
                                              ("openrouter", 401), ("deepseek", 401),
                                              ("groq", 401), ("xai", 400),
                                              ("mistral", 401)])  # fmt: skip
def test_a_key_its_provider_refuses_is_not_saved(tmp_path, monkeypatch, provider, status):
    monkeypatch.setattr(accounts, "urlopen", KeyCheck(status))
    cred = credential(tmp_path)
    label = accounts.PROVIDERS[provider].label
    with pytest.raises(accounts.CredentialError, match=f"{label} refused"):
        cred.save(KEYS[provider], provider)
    assert not cred.saved()


@pytest.mark.parametrize("provider", OPENAI_COMPATIBLE)
def test_a_key_its_provider_could_not_be_asked_about_is_saved_unchecked(tmp_path, monkeypatch,
                                                                       provider):  # fmt: skip
    monkeypatch.setattr(accounts, "urlopen", KeyCheck(503))
    cred = credential(tmp_path)
    assert cred.save(KEYS[provider], provider) is False
    assert cred.providers() == [provider] and cred.key(provider) == KEYS[provider]


@pytest.mark.parametrize("provider", OPENAI_COMPATIBLE)
def test_a_provider_model_backends_doesnt_list_is_checked_here_even_with_node(
    tmp_path, monkeypatch, fake_bridge, provider
):
    # model-backends' catalog has no such provider: asking it would answer "unavailable", and
    # the key would be saved unchecked. It is checked here instead, and never sent to Node.
    monkeypatch.setattr(accounts, "urlopen", check := KeyCheck())
    assert credential(tmp_path).save(KEYS[provider], provider) is True
    assert len(check.requests) == 1
    assert not [c for c in fake_bridge.calls if c[0] in ("validate_key", "check_key")]


@pytest.mark.parametrize("provider", OPENAI_COMPATIBLE)
def test_an_openai_compatible_provider_is_a_key_card_that_builds_no_packets(provider):
    p = accounts.PROVIDERS[provider]
    assert p.pasted and not p.signin and not p.agent and not p.web
    assert p.key_url.startswith("https://") and p.check_url.startswith("https://")
    assert p.pattern.fullmatch(KEYS[provider])
    assert p.env == llm.PROVIDER_KEY_VARS[provider] and p.env in llm.OWN_KEY_VARS


def test_every_provider_connected_with_a_key_has_its_variable_kept_from_clis():
    keyed = {p.id: p.env for p in accounts.PROVIDERS.values() if p.pasted and p.id != "copilot"}
    assert keyed == llm.PROVIDER_KEY_VARS
    # plus the plans token, which only a portal profile hands out (accounts.PLANS_PROVIDER)
    assert set(llm.API_KEY_VARS) == {*keyed.values(), llm.PLANS_KEY_VAR}
    assert set(llm.API_KEY_VARS) <= set(redact.KEY_VARS)


def test_a_run_on_an_openai_compatible_key_alone_gets_it_and_builds_no_packets(tmp_path):
    cred = credential(tmp_path)
    cred.save(DEEPSEEK_KEY, "deepseek")
    cred.save(MISTRAL_KEY, "mistral")
    env = cred.environ()
    assert env["DEEPSEEK_API_KEY"] == DEEPSEEK_KEY and env["MISTRAL_API_KEY"] == MISTRAL_KEY
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY", "XAI_API_KEY",
                "CLAUDE_CODE_OAUTH_TOKEN", accounts.SECRET_VAR):  # fmt: skip
        assert env[var] == ""
    assert not cred.can_run_agent() and env[accounts.OWN_AGENT_VAR] == ""
    assert cred.set_preferred("mistral") == "mistral"
    assert cred.environ()[accounts.OWN_PROVIDER_VAR] == "mistral"


def test_a_key_saved_before_there_were_providers_is_its_anthropic_key(tmp_path):
    folder = tmp_path / "acct"
    folder.mkdir()
    cred = credential(tmp_path)
    legacy = folder / accounts.LEGACY_CREDENTIAL_FILE
    legacy.write_bytes(cred._fernet.encrypt(API_KEY.encode()))
    assert cred.saved() and cred.providers() == ["anthropic"] and cred.key() == API_KEY
    cred.save(OPENAI_KEY, "openai")  # rewritten into the one file
    assert not legacy.exists()
    assert cred.providers() == ["anthropic", "openai"] and cred.key() == API_KEY


def test_a_run_on_own_keys_gets_each_and_none_of_the_servers(tmp_path):
    cred = credential(tmp_path)
    cred.save(OPENAI_KEY, "openai")
    cred.save(GEMINI_KEY, "gemini")
    env = cred.environ()
    assert env["OPENAI_API_KEY"] == OPENAI_KEY and env["GEMINI_API_KEY"] == GEMINI_KEY
    for var in ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
                "ANTHROPIC_AUTH_TOKEN", accounts.SECRET_VAR):  # fmt: skip
        assert env[var] == ""
    assert not cred.can_run_agent()  # neither Codex nor Gemini CLI here


def test_an_openai_key_builds_packets_where_codex_runs_after_every_other_agent(
    tmp_path, codex_here
):
    cred = credential(tmp_path)
    cred.save(GEMINI_KEY, "gemini")
    assert not cred.can_run_agent()  # no Gemini CLI here
    cred.save(OPENAI_KEY, "openai")
    assert cred.can_run_agent() and cred.environ()[accounts.OWN_AGENT_VAR] == "openai"
    cred.save(API_KEY, "anthropic")
    assert cred.agent_provider() == "anthropic"
    cred.set_preferred("openai")  # unless the person switched to it
    assert cred.agent_provider() == "openai"


def test_where_codex_cant_run_a_preferred_openai_key_leaves_packets_to_the_next_agent(tmp_path):
    cred = credential(tmp_path)
    cred.save(OPENAI_KEY, "openai")
    cred.set_preferred("openai")
    assert cred.agent_provider() is None
    cred.save(API_KEY, "anthropic")
    assert cred.agent_provider() == "anthropic"


def test_builders_names_openai_only_where_codex_runs(monkeypatch):
    assert accounts.builders() == "Claude, Anthropic, OpenRouter or GitHub Copilot"
    monkeypatch.setattr(accounts.codex_agent, "unavailable", lambda environ=None: "")
    assert accounts.builders() == "Claude, Anthropic, OpenRouter, GitHub Copilot or OpenAI"


def test_a_gemini_key_builds_packets_where_gemini_cli_runs_after_every_other_agent(
    tmp_path, codex_here, gemini_here
):
    cred = credential(tmp_path)
    cred.save(GEMINI_KEY, "gemini")
    assert cred.can_run_agent() and cred.environ()[accounts.OWN_AGENT_VAR] == "gemini"
    cred.save(OPENAI_KEY, "openai")
    assert cred.agent_provider() == "openai"
    cred.set_preferred("gemini")
    assert cred.agent_provider() == "gemini"
    assert accounts.builders().endswith("GitHub Copilot, OpenAI or Google Gemini")


def test_on_openrouter_alone_the_apply_agent_signs_in_through_openrouter(tmp_path):
    cred = credential(tmp_path)
    cred.save(OPENROUTER_KEY, "openrouter")
    env = cred.environ()
    assert cred.can_run_agent()
    assert env["ANTHROPIC_BASE_URL"] == accounts.OPENROUTER_ANTHROPIC_URL
    assert env["ANTHROPIC_AUTH_TOKEN"] == OPENROUTER_KEY == env["OPENROUTER_API_KEY"]
    assert env["ANTHROPIC_API_KEY"] == ""
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"].startswith("anthropic/")


def test_with_an_anthropic_key_the_agent_uses_it_and_not_openrouter(tmp_path):
    cred = credential(tmp_path)
    cred.save(OPENROUTER_KEY, "openrouter")
    cred.save(API_KEY)
    env = cred.environ()
    assert env["ANTHROPIC_API_KEY"] == API_KEY and env["ANTHROPIC_AUTH_TOKEN"] == ""
    assert "ANTHROPIC_BASE_URL" not in env


# --- connecting OpenRouter by signing in (OAuth with PKCE) ---


class Exchange:
    """A fake for OpenRouter's code exchange: answers with key, or an HTTP status."""

    def __init__(self, key=OPENROUTER_KEY, status=200):
        self.key, self.status, self.bodies = key, status, []

    def __call__(self, request, timeout=None):
        if request.get_method() == "GET":  # the saved key's check
            return io.BytesIO(b"{}")
        self.bodies.append((request.full_url, json.loads(request.data)))
        if self.status >= 400:
            raise urllib.error.HTTPError(request.full_url, self.status, "no", {}, None)
        return io.BytesIO(json.dumps({"key": self.key}).encode())


def _query(url):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))


CALLBACK = "https://jobs.example.com/?ai_connect=openrouter"


def test_signing_in_to_openrouter_saves_the_key_its_code_is_exchanged_for(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "urlopen", exchange := Exchange())
    cred = credential(tmp_path)
    url = cred.start_oauth("openrouter", CALLBACK)
    assert url.startswith("https://openrouter.ai/auth?")
    asked = _query(url)
    assert asked["callback_url"] == CALLBACK and asked["code_challenge_method"] == "S256"
    assert cred.finish_oauth("the-code", asked["state"]) is True
    ((endpoint, body),) = exchange.bodies
    assert endpoint == "https://openrouter.ai/api/v1/auth/keys"
    assert body["code"] == "the-code" and body["code_challenge_method"] == "S256"
    digest = hashlib.sha256(body["code_verifier"].encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    assert challenge == asked["code_challenge"]
    assert cred.key("openrouter") == OPENROUTER_KEY
    pending = tmp_path / "acct" / accounts.OAUTH_FILE
    assert not pending.exists()  # one use
    with pytest.raises(accounts.CredentialError, match="connect again"):
        cred.finish_oauth("the-code", asked["state"])


def test_a_sign_in_with_the_wrong_or_a_stale_state_saves_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "urlopen", exchange := Exchange())
    cred = credential(tmp_path)
    cred.start_oauth("openrouter", CALLBACK)
    with pytest.raises(accounts.CredentialError, match="connect again"):
        cred.finish_oauth("the-code", "not-the-state")
    url = cred.start_oauth("openrouter", CALLBACK)
    monkeypatch.setattr(accounts.time, "time", lambda: 10**12)  # long after
    with pytest.raises(accounts.CredentialError, match="connect again"):
        cred.finish_oauth("the-code", _query(url)["state"])
    assert exchange.bodies == [] and not cred.saved()


def test_a_code_openrouter_refuses_saves_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "urlopen", Exchange(status=403))
    cred = credential(tmp_path)
    state = _query(cred.start_oauth("openrouter", CALLBACK))["state"]
    with pytest.raises(accounts.CredentialError, match="OpenRouter"):
        cred.finish_oauth("the-code", state)
    assert not cred.saved()


def test_only_openrouter_connects_by_signing_in(tmp_path):
    with pytest.raises(accounts.CredentialError, match="API key"):
        credential(tmp_path).start_oauth("openai", CALLBACK)


# --- a Copilot plan (GitHub's device flow) and a Claude plan (Claude Code's sign-in) ---

GITHUB_TOKEN = "gho_" + "c" * 36
APP = accounts.GitHubApp("Iv1.clientid", "")


class GitHub:
    """GitHub's device flow: the code request, then each poll's answers in turn."""

    def __init__(self, *polls, user_status=200):
        self.polls, self.sent, self.user_status = list(polls), [], user_status

    def __call__(self, request, timeout=None):
        url = request.full_url
        body = dict(urllib.parse.parse_qsl(request.data.decode())) if request.data else {}
        self.sent.append((url, body))
        if url == accounts.GITHUB_DEVICE_URL:
            return io.BytesIO(json.dumps({
                "device_code": "dev-1", "user_code": "ABCD-1234", "interval": 5,
                "verification_uri": "https://github.com/login/device", "expires_in": 900,
            }).encode())  # fmt: skip
        if url == accounts.GITHUB_TOKEN_URL:
            return io.BytesIO(json.dumps(self.polls.pop(0)).encode())
        if self.user_status >= 400:  # the token's check
            raise urllib.error.HTTPError(url, self.user_status, "no", {}, None)
        return io.BytesIO(b'{"login": "pat"}')


def copilot_credential(tmp_path, app=APP):
    return accounts.Credential(tmp_path / "acct", SECRET, github=app)


def test_signing_in_with_github_saves_the_copilot_token_the_device_flow_gives(
    tmp_path, monkeypatch
):
    github = GitHub({"error": "authorization_pending"}, {"error": "slow_down", "interval": 10},
                    {"access_token": GITHUB_TOKEN, "token_type": "bearer"})  # fmt: skip
    monkeypatch.setattr(accounts, "urlopen", github)
    cred = copilot_credential(tmp_path)
    shown = cred.start_device("copilot")
    assert shown == {"user_code": "ABCD-1234", "verification_uri": "https://github.com/login/device",
                     "interval": 5}  # fmt: skip
    assert github.sent[0][1]["client_id"] == "Iv1.clientid"
    assert cred.poll_device() == {"state": "pending", "interval": 5}
    assert cred.poll_device() == {"state": "pending", "interval": 10}
    assert cred.poll_device() == {"state": "connected", "checked": True}
    token_request = github.sent[1][1]
    assert token_request["device_code"] == "dev-1"
    assert token_request["grant_type"] == "urn:ietf:params:oauth:grant-type:device_code"
    assert cred.providers() == ["copilot"] and cred.key("copilot") == GITHUB_TOKEN
    assert not (tmp_path / "acct" / accounts.DEVICE_FILE).exists()
    with pytest.raises(accounts.CredentialError, match="sign in again"):
        cred.poll_device()  # used up


@pytest.mark.parametrize("error", ["access_denied", "expired_token"])
def test_a_refused_or_expired_github_sign_in_saves_nothing(tmp_path, monkeypatch, error):
    monkeypatch.setattr(accounts, "urlopen", GitHub({"error": error}))
    cred = copilot_credential(tmp_path)
    cred.start_device("copilot")
    with pytest.raises(accounts.CredentialError, match="GitHub"):
        cred.poll_device()
    assert not cred.saved()


@pytest.mark.parametrize("bridge", [False, True])
@pytest.mark.parametrize("answer", ["connected", "slow_down", "refused"])
def test_a_github_sign_in_started_again_outlives_the_first_ones_poll(
    tmp_path, monkeypatch, bridge, answer
):
    cred, codes, polled = copilot_credential(tmp_path), iter(["dev-1", "dev-2"]), []

    def reply(code):
        polled.append(code)
        if len(polled) > 1:
            return "pending"
        cred.start_device("copilot")  # again, while GitHub answers the first code's poll
        return answer

    def github(request, timeout=None):
        body = dict(urllib.parse.parse_qsl(request.data.decode())) if request.data else {}
        if request.full_url == accounts.GITHUB_DEVICE_URL:
            got = {"device_code": next(codes), "user_code": "ABCD-1234", "interval": 5}
        elif request.full_url == accounts.GITHUB_TOKEN_URL:
            got = {
                "connected": {"access_token": GITHUB_TOKEN},
                "slow_down": {"error": "slow_down", "interval": 10},
                "refused": {"error": "access_denied"},
                "pending": {"error": "authorization_pending"},
            }[reply(body["device_code"])]
        else:
            got = {"login": "pat"}
        return io.BytesIO(json.dumps(got).encode())

    def bridge_start(*args):
        return {"deviceCode": next(codes), "userCode": "ABCD-1234", "interval": 5,
                "verificationUri": "https://github.com/login/device",
                "expiresAt": (accounts.time.time() + 900) * 1000}  # fmt: skip

    def bridge_poll(client_id, pending, secret):
        got = reply(pending["deviceCode"])
        if got == "refused":
            raise accounts.model_backends.ModelBackendsError("refused", "GitHub said no")
        if got == "connected":
            return {"state": got, "status": "accepted", "token": {"accessToken": GITHUB_TOKEN}}
        return {"state": "pending", "interval": 10 if got == "slow_down" else 5}

    monkeypatch.setattr(accounts, "urlopen", github)
    monkeypatch.setattr(accounts.model_backends, "available", lambda: bridge)
    monkeypatch.setattr(accounts.model_backends, "start_device", bridge_start)
    monkeypatch.setattr(accounts.model_backends, "poll_device", bridge_poll)
    cred.start_device("copilot")
    if answer == "refused":
        with pytest.raises(accounts.CredentialError):
            cred.poll_device()
    else:
        cred.poll_device()
    assert cred.saved() is (answer == "connected")
    assert cred.poll_device() == {"state": "pending", "interval": 5}
    assert polled == ["dev-1", "dev-2"]


@pytest.mark.parametrize("trouble", [
    urllib.error.URLError("no route"),
    urllib.error.HTTPError(accounts.GITHUB_TOKEN_URL, 502, "Bad Gateway", {}, None),
])  # fmt: skip
def test_a_github_sign_in_outlives_one_poll_github_did_not_answer(tmp_path, monkeypatch, trouble):
    github = GitHub({"access_token": GITHUB_TOKEN})
    monkeypatch.setattr(accounts, "urlopen", github)
    cred = copilot_credential(tmp_path)
    cred.start_device("copilot")

    def down(request, timeout=None):
        raise trouble

    monkeypatch.setattr(accounts, "urlopen", down)
    with pytest.raises(accounts.GitHubUnreachable, match="try again"):
        cred.poll_device()
    monkeypatch.setattr(accounts, "urlopen", github)
    assert cred.poll_device()["state"] == "connected"


@pytest.mark.parametrize("kind", ["unreachable", "timeout"])
def test_a_github_sign_in_outlives_one_failed_poll_through_model_backends(
    tmp_path, monkeypatch, kind
):
    monkeypatch.setattr(accounts, "urlopen", GitHub())
    cred = copilot_credential(tmp_path)
    cred.start_device("copilot")

    def down(*args):
        raise accounts.model_backends.ModelBackendsError(kind, "GitHub didn't answer")

    monkeypatch.setattr(accounts.model_backends, "available", lambda: True)
    monkeypatch.setattr(accounts.model_backends, "poll_device", down)
    with pytest.raises(accounts.GitHubUnreachable):
        cred.poll_device()
    assert (tmp_path / "acct" / accounts.DEVICE_FILE).exists()


def test_without_a_github_app_copilot_takes_a_pasted_token_only(tmp_path, monkeypatch):
    cred = accounts.Credential(tmp_path / "acct", SECRET)
    assert not cred.can_sign_in("copilot")
    with pytest.raises(accounts.CredentialError, match="GitHub App"):
        cred.start_device("copilot")
    fine_grained = "github_pat_" + "f" * 60
    monkeypatch.setattr(accounts, "urlopen", GitHub())
    cred.save(fine_grained, "copilot")
    assert cred.key("copilot") == fine_grained


def test_an_expiring_github_token_is_refreshed_before_a_run(tmp_path, monkeypatch):
    first = {"access_token": "ghu_" + "1" * 36, "refresh_token": "ghr_" + "r" * 60,
             "expires_in": 28800, "refresh_token_expires_in": 15897600}  # fmt: skip
    fresh = {"access_token": "ghu_" + "2" * 36, "refresh_token": "ghr_" + "s" * 60,
             "expires_in": 28800}  # fmt: skip
    monkeypatch.setattr(accounts, "urlopen", github := GitHub(first, fresh))
    cred = copilot_credential(tmp_path, accounts.GitHubApp("Iv1.clientid", "the-secret"))
    cred.start_device("copilot")
    cred.poll_device()
    assert cred.logins()["copilot"]["COPILOT_GITHUB_TOKEN"] == first["access_token"]
    later = accounts.time.time() + 28800
    monkeypatch.setattr(accounts.time, "time", lambda: later)
    assert cred.logins()["copilot"]["COPILOT_GITHUB_TOKEN"] == fresh["access_token"]
    url, body = github.sent[-1]
    assert body["grant_type"] == "refresh_token" and body["client_secret"] == "the-secret"
    assert body["refresh_token"] == first["refresh_token"]


def test_a_refresh_in_progress_does_not_restore_a_removed_copilot_credential(tmp_path, monkeypatch):
    first = {"access_token": GITHUB_TOKEN, "refresh_token": "ghr_" + "r" * 60, "expires_in": 3600}
    fresh = {"access_token": "gho_" + "s" * 36, "expires_in": 3600}
    github = GitHub(first, fresh)
    cred = copilot_credential(tmp_path, accounts.GitHubApp("Iv1.clientid", "the-secret"))

    def exchange(request, timeout=None):
        if request.data and b"grant_type=refresh_token" in request.data:
            cred.remove("copilot")
        return github(request, timeout)

    monkeypatch.setattr(accounts, "urlopen", exchange)
    cred.start_device("copilot")
    cred.poll_device()
    later = accounts.time.time() + 3600
    monkeypatch.setattr(accounts.time, "time", lambda: later)
    cred.logins()
    assert cred.providers() == []
    assert not cred.saved()


OLD_COPILOT, NEW_COPILOT = "ghu_" + "1" * 36, "ghu_" + "2" * 36
OLD_SIGN_IN = {"refresh_token": "ghr_" + "r" * 60}


class ExpiringGitHub:
    """GitHub once a token was refreshed or ran out: each refresh token works once, and only the
    new access token is accepted."""

    def __init__(self, *, refreshes=True, delay=0.0):
        self.refreshes, self.delay = refreshes, delay
        self.refreshed, self.checked = [], []

    def _refresh(self, refresh_token):
        self.refreshed.append(refresh_token)
        time.sleep(self.delay)
        return self.refreshes and self.refreshed.count(refresh_token) == 1

    def __call__(self, request, timeout=None):
        if request.full_url == accounts.GITHUB_TOKEN_URL:
            body = dict(urllib.parse.parse_qsl(request.data.decode()))
            got = {"error": "bad_refresh_token"}
            if self._refresh(body["refresh_token"]):
                got = {"access_token": NEW_COPILOT, "refresh_token": "ghr_" + "s" * 60,
                       "expires_in": 28800}  # fmt: skip
            return io.BytesIO(json.dumps(got).encode())
        self.checked.append(request.get_header("Authorization").removeprefix("Bearer "))
        if self.checked[-1] != NEW_COPILOT:
            raise urllib.error.HTTPError(request.full_url, 401, "no", {}, None)
        return io.BytesIO(b'{"login": "pat"}')

    def bridge(self, token, **kw):
        """The same refresh, as model-backends gives it: the token it was sent when it fails."""
        if self._refresh(token["refreshToken"]):
            token = {"accessToken": NEW_COPILOT, "refreshToken": "ghr_" + "s" * 60,
                     "expiresAt": (time.time() + 28800) * 1000}  # fmt: skip
        return {"token": token}


def expiring_copilot(tmp_path, expires_in):
    """An account whose saved Copilot token runs out in expires_in seconds."""
    cred = copilot_credential(tmp_path, accounts.GitHubApp("Iv1.clientid", "the-secret"))
    cred._store("copilot", OLD_COPILOT, OLD_SIGN_IN | {"expires_at": time.time() + expires_in})
    return cred


def test_validating_an_expired_copilot_token_refreshes_it_first(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "urlopen", github := ExpiringGitHub())
    cred = expiring_copilot(tmp_path, -60)
    assert cred.validate("copilot") is True
    assert github.checked == [NEW_COPILOT]
    assert cred.key("copilot") == NEW_COPILOT


def test_validating_an_expired_copilot_token_that_cant_be_refreshed_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "urlopen", ExpiringGitHub(refreshes=False))
    cred = expiring_copilot(tmp_path, -60)
    with pytest.raises(accounts.CredentialError, match="expired.*sign in again") as refused:
        cred.validate("copilot")
    assert OLD_COPILOT not in str(refused.value) and "ghr_" not in str(refused.value)
    assert cred.key("copilot") == OLD_COPILOT  # kept: a later try may refresh it


def test_a_refused_copilot_token_that_hasnt_expired_is_reported_as_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "urlopen", github := ExpiringGitHub())
    with pytest.raises(accounts.CredentialError, match="GitHub Copilot refused that key"):
        expiring_copilot(tmp_path, 3600).validate("copilot")
    assert github.refreshed == []


@pytest.mark.parametrize("through_bridge", [False, True])
def test_concurrent_uses_of_an_expiring_copilot_token_refresh_it_once(
    tmp_path, monkeypatch, request, through_bridge
):
    github = ExpiringGitHub(delay=0.2)
    if through_bridge:
        request.getfixturevalue("fake_bridge").handlers["refresh_github"] = github.bridge
    monkeypatch.setattr(accounts, "urlopen", github)
    expiring_copilot(tmp_path, 60)
    start = Barrier(4)

    def use(_):  # a Credential each: no lock of the object's own can keep them apart
        cred = copilot_credential(tmp_path, accounts.GitHubApp("Iv1.clientid", "the-secret"))
        start.wait()
        return cred.logins()["copilot"]["COPILOT_GITHUB_TOKEN"]

    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(use, range(4))) == [NEW_COPILOT] * 4
    assert github.refreshed == [OLD_SIGN_IN["refresh_token"]]


REFRESHING_PROCESS = """
import io, json, sys, time
from pathlib import Path
from job_pipeline import accounts

folder, secret, new, signals = Path(sys.argv[1]), sys.argv[2], sys.argv[3], Path(sys.argv[4])

def github(request, timeout=None):
    assert request.full_url == accounts.GITHUB_TOKEN_URL
    (signals / "asked").touch()
    deadline = time.monotonic() + 30
    while not (signals / "answer").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    return io.BytesIO(json.dumps(
        {"access_token": new, "refresh_token": "ghr_" + "s" * 60, "expires_in": 28800}
    ).encode())

accounts.urlopen = github
app = accounts.GitHubApp("Iv1.clientid", "the-secret")
accounts.Credential(folder, secret, github=app).logins()
"""


def test_a_copilot_token_another_process_is_refreshing_is_waited_for(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "urlopen", github := ExpiringGitHub())
    cred = expiring_copilot(tmp_path, 60)
    other = subprocess.Popen(
        [sys.executable, "-c", REFRESHING_PROCESS, cred.path.parent, SECRET, NEW_COPILOT, tmp_path],
        env=os.environ | {model_backends.SWITCH_VAR: "off"},
    )
    try:
        deadline = time.monotonic() + 30
        while not (tmp_path / "asked").exists():
            assert other.poll() is None and time.monotonic() < deadline
            time.sleep(0.01)
        with ThreadPoolExecutor(1) as pool:
            using = pool.submit(cred.logins)
            time.sleep(0.2)
            waited = not using.done()
            (tmp_path / "answer").touch()
            assert using.result(30)["copilot"]["COPILOT_GITHUB_TOKEN"] == NEW_COPILOT
        assert waited and github.refreshed == []
        assert other.wait(30) == 0
    finally:
        other.kill()
        other.wait()


def test_a_copilot_token_is_not_refreshed_without_the_lock(tmp_path, monkeypatch):
    # Its refresh token works once: whoever holds the lock may be spending it.
    monkeypatch.setattr(accounts, "urlopen", github := ExpiringGitHub())
    monkeypatch.setattr(accounts, "REFRESH_WAIT", 0.05)
    cred = expiring_copilot(tmp_path, 60)
    with locked(cred.refresh_path):
        assert cred.logins()["copilot"]["COPILOT_GITHUB_TOKEN"] == OLD_COPILOT
    assert github.refreshed == []


class SignedIn:
    """A Claude Code sign-in that is (or isn't) there, as claude_login.ClaudeLogin."""

    def __init__(self, folder, connected=True):
        self.folder, self.on, self.signed_out = folder / "claude-login", connected, False

    def connected(self):
        return self.on

    def environ(self):
        return {"CLAUDE_CONFIG_DIR": str(self.folder)}

    def sign_out(self):
        self.on, self.signed_out = False, True


def test_a_claude_plan_signed_in_is_the_accounts_ai_and_its_packets_agent(tmp_path):
    claude = SignedIn(tmp_path)
    cred = accounts.Credential(tmp_path / "acct", SECRET, claude=claude)
    cred.save(API_KEY)
    assert cred.saved() and cred.providers() == ["claude", "anthropic"]
    assert cred.agent_provider() == "claude"  # the plan, before the key's per-token billing
    env = cred.environ()
    assert env["CLAUDE_CONFIG_DIR"] == str(claude.folder)
    assert env[accounts.OWN_AGENT_VAR] == "claude" and env[accounts.OWN_LOGINS_VAR] == "claude"
    # the server's own sign-ins, which would win over the folder's, are left out of its CLIs
    assert cred.logins() == {
        "claude": {
            "CLAUDE_CONFIG_DIR": str(claude.folder),
            "CLAUDE_CODE_OAUTH_TOKEN": "",
            "ANTHROPIC_AUTH_TOKEN": "",
        }
    }
    cred.remove("claude")
    assert claude.signed_out and cred.providers() == ["anthropic"]


def test_a_copilot_plan_alone_runs_its_agent_and_none_of_the_servers_github_tokens(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(accounts, "urlopen", GitHub())
    cred = copilot_credential(tmp_path)
    cred.save(GITHUB_TOKEN, "copilot")
    env = cred.environ()
    assert env["COPILOT_GITHUB_TOKEN"] == GITHUB_TOKEN
    assert env["GH_TOKEN"] == "" and env["GITHUB_TOKEN"] == ""
    assert env[accounts.OWN_AGENT_VAR] == "copilot" and env[accounts.OWN_LOGINS_VAR] == "copilot"
    assert cred.logins() == {
        "copilot": {"COPILOT_GITHUB_TOKEN": GITHUB_TOKEN, "GH_TOKEN": "", "GITHUB_TOKEN": ""}
    }
    assert cred.can_run_agent()


def test_the_claude_plan_cannot_be_given_as_a_pasted_token(tmp_path):
    with pytest.raises(accounts.CredentialError, match="Sign in to Claude"):
        credential(tmp_path).save("sk-ant-oat01-" + "x" * 40, "claude")
