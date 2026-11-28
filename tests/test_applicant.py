from pathlib import Path

import pytest

from job_pipeline import applicant
from job_pipeline.applicant import Applicant, ApplicantError

FULL = """\
first_name: Ada
last_name: Lovelace
preferred_name: Ada L
email: ada@example.com
phone: "+1 802 555 0100"
links:
  linkedin: https://www.linkedin.com/in/ada
  github: https://github.com/ada
work_authorization:
  authorized: yes
  sponsorship: no
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "applicant.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_loads_every_field_of_a_full_profile(tmp_path):
    a = applicant.load(write(tmp_path, FULL))
    assert a == Applicant(
        first_name="Ada",
        last_name="Lovelace",
        email="ada@example.com",
        phone="+1 802 555 0100",
        preferred_name="Ada L",
        links={"linkedin": "https://www.linkedin.com/in/ada", "github": "https://github.com/ada"},
        authorized=True,
        sponsorship=False,
    )
    assert a.full_name == "Ada Lovelace"


def test_unstated_work_authorization_answers_stay_unknown(tmp_path):
    a = applicant.load(write(tmp_path, "first_name: A\nlast_name: B\nemail: a@b.co\n"))
    assert a.authorized is None and a.sponsorship is None
    assert a.links == {} and a.phone == ""


def test_answers_may_be_quoted_yes_or_no_and_a_phone_a_bare_number(tmp_path):
    text = (
        "first_name: A\nlast_name: B\nemail: a@b.co\nphone: 8025550100\n"
        "work_authorization:\n  authorized: 'Yes'\n  sponsorship: 'no'\n"
    )
    a = applicant.load(write(tmp_path, text))
    assert (a.authorized, a.sponsorship, a.phone) == (True, False, "8025550100")


def test_a_missing_profile_says_where_to_find_the_example(tmp_path):
    with pytest.raises(ApplicantError, match="not found.*README"):
        applicant.load(tmp_path / "applicant.yaml")


@pytest.mark.parametrize(
    "text, problem",
    [
        ("- a list\n", "a mapping"),
        ("first_name: A\nlast_name: B\nemail: a@b.co\nemial: x\n", "unknown key 'emial'"),
        ("first_name: A\nemail: a@b.co\n", "last_name is required"),
        ("first_name: A\nlast_name: ' '\nemail: a@b.co\n", "last_name is required"),
        ("first_name: A\nlast_name: B\nemail: nope\n", "email"),
        ("first_name: A\nlast_name: B\nemail: a@b.co\nlinks:\n  myspace: https://x\n", "myspace"),
        ("first_name: A\nlast_name: B\nemail: a@b.co\nlinks:\n  github: github.com/a\n", "http"),
        ("first_name: A\nlast_name: B\nemail: a@b.co\nlinks: [x]\n", "links"),
        (
            "first_name: A\nlast_name: B\nemail: a@b.co\nwork_authorization:\n  visa: yes\n",
            "unknown key 'visa'",
        ),
        (
            "first_name: A\nlast_name: B\nemail: a@b.co\n"
            "work_authorization:\n  authorized: maybe\n",
            "yes or no",
        ),
        ("first_name: [A]\nlast_name: B\nemail: a@b.co\n", "first_name"),
        ("first_name: A\nlast_name: B\nemail: a@b.co\nphone: [1]\n", "phone"),
        ("first_name: A\nlast_name: B\nemail: a@b.co\n  bad: indent\n", "YAML"),
    ],
)
def test_a_bad_profile_names_the_problem(tmp_path, text, problem):
    with pytest.raises(ApplicantError, match=problem):
        applicant.load(write(tmp_path, text))


def test_the_profile_path_comes_from_the_environment_relative_to_the_project(tmp_path):
    assert applicant.profile_path(tmp_path, {}) == tmp_path / "applicant.yaml"
    env = {"JOB_PIPELINE_APPLICANT": "private/me.yaml"}
    assert applicant.profile_path(tmp_path, env) == tmp_path / "private" / "me.yaml"
    absolute = tmp_path / "elsewhere.yaml"
    assert (
        applicant.profile_path(tmp_path / "p", {"JOB_PIPELINE_APPLICANT": str(absolute)})
        == absolute
    )


BASIC = "first_name: A\nlast_name: B\nemail: a@b.co\n"


def test_relocate_is_stated_yes_or_no_and_otherwise_unknown(tmp_path):
    assert applicant.load(write(tmp_path, BASIC)).relocate is None
    assert applicant.load(write(tmp_path, BASIC + "relocate: yes\n")).relocate is True
    assert applicant.load(write(tmp_path, BASIC + "relocate: 'No'\n")).relocate is False
    assert applicant.load(write(tmp_path, BASIC + "relocate:\n")).relocate is None


def test_a_relocate_answer_other_than_yes_or_no_is_an_error(tmp_path):
    with pytest.raises(ApplicantError, match="relocate must be yes or no"):
        applicant.load(write(tmp_path, BASIC + "relocate: maybe\n"))


def test_parse_checks_a_profile_mapping_without_a_file():
    person = applicant.parse(
        {"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.com",
         "work_authorization": {"authorized": "yes"}},
        "the survey",
    )  # fmt: skip
    assert (person.full_name, person.authorized, person.sponsorship) == ("Ada Lovelace", True, None)
    with pytest.raises(applicant.ApplicantError, match="the survey: last_name is required"):
        applicant.parse({"first_name": "Ada", "email": "ada@example.com"}, "the survey")


def test_location_and_current_company_are_optional_text(tmp_path):
    text = (
        "first_name: A\nlast_name: B\nemail: a@b.co\n"
        "location: ' Burlington, VT '\ncurrent_company: Acme\n"
    )
    a = applicant.load(write(tmp_path, text))
    assert (a.location, a.current_company) == ("Burlington, VT", "Acme")
    silent = applicant.load(write(tmp_path, "first_name: A\nlast_name: B\nemail: a@b.co\n"))
    assert (silent.location, silent.current_company) == ("", "")


def test_a_location_must_be_text(tmp_path):
    text = "first_name: A\nlast_name: B\nemail: a@b.co\nlocation:\n  city: Burlington\n"
    with pytest.raises(ApplicantError, match="location must be text"):
        applicant.load(write(tmp_path, text))
