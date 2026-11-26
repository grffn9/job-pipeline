import hashlib

import pytest

from job_pipeline import accounts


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
    assert paths.shared is False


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


@pytest.mark.parametrize(
    "env, bypass, allowed, owner",
    [
        ({"JOB_PIPELINE_OWNER": " Me@Example.com "}, None, {"a@x.com", "b@x"}, "me@example.com"),
        ({}, "dev@example.com", set(), "dev@example.com"),  # local development: the dev user
        ({}, None, {"only@example.com"}, "only@example.com"),  # one invited email: unambiguous
        ({}, None, {"a@x.com", "b@x.com"}, None),  # several and none named: nobody
    ],
)
def test_the_owner_is_named_or_else_the_only_possible_one(env, bypass, allowed, owner):
    policy = accounts.policy(env, allowed_emails=frozenset(allowed), development_email=bypass)
    assert policy.owner == owner


def test_by_default_only_the_owner_may_use_the_servers_ai_account():
    policy = accounts.policy({"JOB_PIPELINE_OWNER": "me@example.com"}, frozenset(), None)
    assert policy.may_use_ai({"email": "Me@Example.com"})
    assert not policy.may_use_ai({"email": "friend@example.com"})
    assert not policy.may_use_ai({"common_name": "robot.access"})


def test_ai_users_are_listed_or_everyone_with_a_star():
    env = {"JOB_PIPELINE_OWNER": "me@example.com", "AI_ALLOWED_EMAILS": "Friend@Example.com, "}
    policy = accounts.policy(env, frozenset(), None)
    assert policy.may_use_ai({"email": "friend@example.com"})
    assert not policy.may_use_ai({"email": "me@example.com"})  # a list says exactly who
    everyone = accounts.policy({"AI_ALLOWED_EMAILS": "*"}, frozenset(), None)
    assert everyone.may_use_ai({"email": "anyone@example.com"})
    assert everyone.may_use_ai({"common_name": "robot.access"})


def test_with_no_owner_and_no_list_nobody_uses_the_servers_ai_account():
    policy = accounts.policy({}, frozenset({"a@x.com", "b@x.com"}), None)
    assert not policy.may_use_ai({"email": "a@x.com"})


def test_the_owner_is_the_owner_whatever_the_case():
    policy = accounts.policy({"JOB_PIPELINE_OWNER": "me@example.com"}, frozenset(), None)
    assert policy.is_owner({"email": "ME@example.com"})
    assert not policy.is_owner({"email": "friend@example.com"})
    assert not policy.is_owner({"common_name": "me@example.com"})  # a service token is no one
