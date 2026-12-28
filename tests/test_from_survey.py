"""Turning the setup survey's answers into prefs.yaml and applicant.yaml (from_survey.py)."""

import json
import threading

import pytest
import yaml

from job_pipeline import applicant, file_lock, fill, from_survey
from job_pipeline.forms import Field
from job_pipeline.onboarding import Onboarding
from job_pipeline.prefs import load_prefs, write_keys

BASICS = {"name": "Ada Lovelace", "email": "ada@example.com", "city": "Boston", "state": "MA"}
PRIORITIES = ["pay", "benefits", "location", "growth", "balance", "mission", "stability", "culture",
              "size", "fit"]  # fmt: skip
LINKS = {"linkedin": "https://www.linkedin.com/in/ada", "portfolio": "", "github": "",
         "website": "https://ada.dev"}  # fmt: skip
AUTH = {"authorized": True, "sponsorship": None}
TIERS = {"home": "Boston, MA", "tiers": {"A": ["Cambridge, MA"], "B": ["Lowell, MA"], "C": []}}


@pytest.fixture
def files(tmp_path):
    """A survey with the basics, links, work authorization and priorities answered, and where
    its prefs and applicant profile go."""
    store = Onboarding(tmp_path / "onboarding")
    store.answer("personal", BASICS)
    store.answer("links", LINKS)
    store.answer("authorization", AUTH)
    store.answer("priorities", PRIORITIES)
    return store, tmp_path / "prefs.yaml", tmp_path / "applicant.yaml"


def sync(files, **kw):
    store, prefs, person = files
    return from_survey.sync(store, prefs, person, **kw)


def changes(result, path):
    return {c.key: (c.old, c.new) for c in result.changes if c.path == path}


# --- the mapping ---


def test_a_new_prefs_file_gets_the_home_commute_and_rank_from_the_survey(files):
    store, prefs, _ = files
    store.save_commute("Boston, MA", tiers=TIERS["tiers"])
    result = sync(files)
    assert prefs in result.written
    p = load_prefs(prefs)
    assert p.home == "Boston, MA"
    assert p.rank == (
        "comp",
        "benefits",
        "location",
        "growth",
        "balance",
        "mission",
        "stability",
        "culture",
        "size",
        "fit",
        "fde",
    )  # survey order, then as today
    assert p.commute == (
        ("A", ("Boston, MA", "Cambridge, MA")), ("B", ("Lowell, MA",))
    )  # fmt: skip
    assert changes(result, prefs)["home"] == (None, "Boston, MA")


def test_prefs_get_the_survey_job_titles_in_priority_order(files):
    store, prefs, _ = files
    store.answer("titles", ["Research Engineer", "AI Engineer"])
    result = sync(files)
    assert load_prefs(prefs).titles == ("Research Engineer", "AI Engineer")
    assert changes(result, prefs)["titles"] == (None, ["Research Engineer", "AI Engineer"])


def test_prefs_get_the_company_types_and_each_companys_type(files):
    store, prefs, _ = files
    store.answer("company_types", ["startup", "large"])
    store.answer(
        "companies",
        [
            {"name": "Acme AI", "type": "startup", "selected": True},
            {"name": "Fidelity", "type": "large", "selected": True},
            {"name": "My Pick", "selected": True, "custom": True},
        ],
    )
    result = sync(files)
    p = load_prefs(prefs)
    assert p.company_types == ("startup", "large")
    assert p.employer_types == (("Acme AI", "startup"), ("Fidelity", "large"))
    assert "size" in p.rank
    assert changes(result, prefs)["employer_types"] == (
        None, {"Acme AI": "startup", "Fidelity": "large"}
    )  # fmt: skip


def test_priorities_with_no_rank_key_are_listed_as_not_used_yet(files):
    result = sync(files)
    assert result.unused == []  # every priority ranks by its own key
    store, _, _ = files
    assert store.answers()["priorities"] == PRIORITIES  # kept in the answers


def test_the_applicant_profile_gets_only_what_the_person_stated(files):
    _, _, person = files
    result = sync(files)
    assert person in result.written
    a = applicant.load(person)
    assert (a.first_name, a.last_name, a.email) == ("Ada", "Lovelace", "ada@example.com")
    assert a.links == {"linkedin": "https://www.linkedin.com/in/ada", "website": "https://ada.dev"}
    assert (a.authorized, a.sponsorship) == (True, None)  # sponsorship left for each form
    assert "sponsorship" not in person.read_text(encoding="utf-8")


def test_a_multi_word_name_keeps_everything_after_the_first_word_as_the_last_name(files):
    store, _, person = files
    store.answer("personal", BASICS | {"name": "Juan de la Cruz"})
    sync(files)
    a = applicant.load(person)
    assert (a.first_name, a.last_name) == ("Juan", "de la Cruz")


def test_valid_basics_always_fill_the_applicant_profile(files):
    # The survey takes a name only with a first and a last part, so sync never lacks one.
    store, _, person = files
    named = {"Ada Lovelace": "Lovelace", "Juan de la Cruz": "de la Cruz",
             " Grace  Hopper ": "Hopper"}  # fmt: skip
    for name, last in named.items():
        store.answer("personal", BASICS | {"name": name})
        result = sync(files, force=True)
        assert not any("last_name" in note for note in result.notes)
        assert applicant.load(person).last_name == last


def test_an_older_one_word_name_leaves_a_new_applicant_profile_unwritten_and_says_why(files):
    store, prefs, person = files
    # Saved before the survey needed a last name: the answer stays as it was.
    record = json.loads(store.path.read_text(encoding="utf-8"))
    record["answers"]["personal"]["name"] = "Ada"
    store.path.write_text(json.dumps(record), encoding="utf-8")
    result = sync(files)
    assert not person.exists()
    assert prefs in result.written  # prefs still written
    assert any("last_name" in note for note in result.notes)


# --- merging with files that already exist ---

HAND_PREFS = """\
# my prefs
home: Boston, MA
filters:
  active_clearance: true   # no active-clearance jobs
rank: [fde, effort]
"""


def test_existing_prefs_keep_their_other_keys_and_comments(files):
    _, prefs, _ = files
    prefs.write_text(HAND_PREFS, encoding="utf-8")
    result = sync(files)
    assert result.conflicts == []  # adding location and comp to a rank isn't a different value
    text = prefs.read_text(encoding="utf-8")
    assert "# my prefs" in text and "# no active-clearance jobs" in text
    p = load_prefs(prefs)
    assert p.rank == (
        "comp", "benefits", "location", "growth", "balance", "mission", "stability", "culture",
        "size", "fit", "fde", "effort",
    )  # fmt: skip
    assert p.drop_active_clearance is True


def test_an_applicant_profile_gets_missing_values_filled_without_force(files):
    _, _, person = files
    person.write_text(
        "# mine\nfirst_name: Ada\nlast_name: Lovelace\nemail: ada@example.com\nphone: '555'\n",
        encoding="utf-8",
    )
    result = sync(files)
    assert person in result.written
    a = applicant.load(person)
    assert a.phone == "555" and a.links["website"] == "https://ada.dev" and a.authorized is True
    assert person.read_text(encoding="utf-8").startswith("# mine\n")


# --- never replacing a value the person wrote without --force ---


def test_a_different_hand_written_value_is_not_replaced_without_force(files):
    _, prefs, person = files
    prefs.write_text("home: Arden, ME\nrank: [comp, location, fde]\n", encoding="utf-8")
    hand = "first_name: Ada\nlast_name: Lovelace\nemail: ada@work.example\n"
    person.write_text(hand, encoding="utf-8")
    result = sync(files)
    assert result.written == []
    assert sorted(result.held) == sorted([prefs, person])
    assert prefs.read_text(encoding="utf-8") == "home: Arden, ME\nrank: [comp, location, fde]\n"
    assert person.read_text(encoding="utf-8") == hand
    conflicts = {(c.path, c.key): (c.old, c.new) for c in result.conflicts}
    assert conflicts[(prefs, "home")] == ("Arden, ME", "Boston, MA")
    assert conflicts[(person, "email")] == ("ada@work.example", "ada@example.com")
    assert (person, "links.website") not in conflicts  # filling a blank isn't a conflict


def test_force_replaces_the_different_values(files):
    _, prefs, person = files
    prefs.write_text("home: Arden, ME\n", encoding="utf-8")
    person.write_text("first_name: Ada\nlast_name: L\nemail: ada@work.example\n", encoding="utf-8")
    result = sync(files, force=True)
    assert sorted(result.written) == sorted([prefs, person])
    assert load_prefs(prefs).home == "Boston, MA"
    assert applicant.load(person).email == "ada@example.com"


def test_only_the_file_with_a_conflict_is_held(files):
    _, prefs, person = files
    prefs.write_text("home: Arden, ME\n", encoding="utf-8")
    result = sync(files)
    assert result.held == [prefs] and result.written == [person]


def test_a_dry_run_lists_the_changes_and_writes_nothing(files):
    _, prefs, person = files
    result = sync(files, dry_run=True)
    assert result.written == [] and result.changes
    assert not prefs.exists() and not person.exists()


def test_values_the_survey_wrote_are_updated_when_the_answers_change(files):
    store, prefs, person = files
    sync(files)
    store.answer("personal", BASICS | {"city": "Austin", "state": "TX", "email": "a@b.co"})
    store.answer(
        "priorities",
        ["location", "pay", *PRIORITIES[1:2], *PRIORITIES[3:-2], "size", "fit"],
    )
    result = sync(files)
    assert result.conflicts == [] and sorted(result.written) == sorted([prefs, person])
    p = load_prefs(prefs)
    assert p.home == "Austin, TX"
    assert p.rank == (
        "location", "comp", "benefits", "growth", "balance", "mission", "stability",
        "culture", "size", "fit", "fde",
    )  # fmt: skip
    assert p.commute == (("A", ("Austin, TX",)),)
    assert applicant.load(person).email == "a@b.co"


def test_commute_tiers_drafted_after_the_survey_replace_the_ones_it_wrote(files):
    store, prefs, _ = files
    sync(files)
    assert load_prefs(prefs).commute == (("A", ("Boston, MA",)),)
    store.save_commute("Boston, MA", tiers=TIERS["tiers"])
    result = sync(files)
    assert result.conflicts == []
    assert load_prefs(prefs).tier_of("Lowell, MA") == "B"


def test_a_hand_edited_commute_table_is_kept_when_the_home_is_the_same(files):
    store, prefs, _ = files
    sync(files)
    data = yaml.safe_load(prefs.read_text(encoding="utf-8"))
    data["commute"] = {"A": ["Boston, MA", "Quincy, MA"]}
    prefs.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    store.save_commute("Boston, MA", tiers=TIERS["tiers"])
    result = sync(files)
    assert result.changes == []
    assert load_prefs(prefs).tier_of("Quincy, MA") == "A"


def test_nothing_to_change_writes_nothing(files):
    _, prefs, _ = files
    sync(files)
    before = prefs.stat().st_mtime_ns, prefs.read_bytes()
    result = sync(files)
    assert result.changes == [] and result.written == []
    assert (prefs.stat().st_mtime_ns, prefs.read_bytes()) == before


def test_without_an_applicant_path_only_prefs_are_written(files):
    store, prefs, person = files
    result = from_survey.sync(store, prefs, None)
    assert result.written == [prefs] and not person.exists()


def test_a_broken_prefs_file_is_reported_and_left_alone(files):
    _, prefs, _ = files
    prefs.write_text("rank: [unclosed\n", encoding="utf-8")
    with pytest.raises(ValueError, match="YAML"):
        sync(files)
    assert prefs.read_text(encoding="utf-8") == "rank: [unclosed\n"


# --- workplace and relocation ---


def test_workplace_and_relocation_answers_fill_prefs_and_the_applicant_profile(files):
    store, prefs, person = files
    store.answer("workplace", ["Remote", "Hybrid"])
    store.answer("location", {"relocate": True})
    result = sync(files)
    assert load_prefs(prefs).workplace == frozenset({"remote", "hybrid"})
    assert changes(result, prefs)["filters.workplace"] == (None, ["remote", "hybrid"])
    assert applicant.load(person).relocate is True
    assert changes(result, person)["relocate"] == (None, True)


def test_an_unsure_relocation_answer_leaves_relocate_out(files):
    store, _, person = files
    store.answer("location", {"relocate": None})
    sync(files)
    assert applicant.load(person).relocate is None
    assert "relocate" not in person.read_text(encoding="utf-8")


# --- answers cleared after a sync wrote them ---


def answer_all(files):
    """The optional applicant answers all given, and written by a sync."""
    store, _, person = files
    store.answer("authorization", {"authorized": True, "sponsorship": False})
    store.answer("location", {"relocate": True})
    store.answer("links", LINKS | {"github": "https://github.com/ada"})
    assert person in sync(files).written


def clear_all(files):
    store, _, _ = files
    store.answer("authorization", {"authorized": None, "sponsorship": None})
    store.answer("location", {"relocate": None})
    store.answer("links", dict.fromkeys(LINKS, ""))


def test_clearing_answers_takes_out_the_values_the_survey_wrote(files):
    store, _, person = files
    answer_all(files)
    clear_all(files)
    result = sync(files)
    assert result.written == [person] and result.conflicts == []
    assert changes(result, person) == {
        "links.linkedin": ("https://www.linkedin.com/in/ada", None),
        "links.github": ("https://github.com/ada", None),
        "links.website": ("https://ada.dev", None),
        "work_authorization.authorized": (True, None),
        "work_authorization.sponsorship": (False, None),
        "relocate": (True, None),
    }
    data = yaml.safe_load(person.read_text(encoding="utf-8"))
    assert not {"links", "work_authorization", "relocate"} & set(data)
    a = applicant.load(person)
    assert (a.links, a.authorized, a.sponsorship, a.relocate) == ({}, None, None, None)
    assert a.full_name == "Ada Lovelace" and a.location == "Boston, MA"
    assert "relocate" not in store.synced()["wrote"]["applicant"]
    assert sync(files).changes == []


def test_clearing_some_answers_keeps_the_others_and_the_files_comments(files):
    store, _, person = files
    answer_all(files)
    text = person.read_text(encoding="utf-8")
    text = text.replace("links:\n", "# where I am online\nlinks:\n  # my own note\n")
    text = text.replace("  website:", "  twitter: https://x.com/ada  # typed in\n  website:")
    text = text.replace("relocate:", "# moving\nrelocate:")
    person.write_text("# mine\nphone: '555'\n" + text, encoding="utf-8")
    store.answer("authorization", {"authorized": True, "sponsorship": None})
    store.answer("location", {"relocate": None})
    store.answer("links", LINKS)  # no GitHub
    assert sync(files).written == [person]
    after = person.read_text(encoding="utf-8")
    gone = ("  github:", "  sponsorship:", "relocate:")
    kept = [line for line in text.splitlines() if not line.startswith(gone)]
    assert after.splitlines() == ["# mine", "phone: '555'", *kept]


def test_clearing_an_answer_keeps_a_value_changed_or_typed_in_by_hand(files):
    store, _, person = files
    store.answer("links", LINKS)
    store.answer("location", {"relocate": True})
    sync(files)
    text = person.read_text(encoding="utf-8")
    text = text.replace("relocate: true", "relocate: false  # not now")
    text = text.replace("https://ada.dev", "https://ada.example")
    text = text.replace("links:\n", "links:\n  github: https://github.com/ada\n")
    person.write_text(text, encoding="utf-8")
    clear_all(files)
    for force in (False, True):  # "Use my answers instead" has no answer to use here
        sync(files, force=force)
        a = applicant.load(person)
        assert a.relocate is False and a.authorized is None
        assert a.links == {"github": "https://github.com/ada", "website": "https://ada.example"}
    assert "relocate: false  # not now" in person.read_text(encoding="utf-8")


def test_a_hand_written_value_an_answer_only_matched_stays_once_it_is_cleared(files):
    store, _, person = files
    person.write_text(HAND_PERSON + "relocate: yes\n", encoding="utf-8")
    store.answer("location", {"relocate": True})
    assert person in sync(files).written  # fills in the rest
    store.answer("location", {"relocate": None})
    sync(files)
    assert applicant.load(person).relocate is True


def test_a_value_changed_by_hand_and_back_is_the_persons(files):
    store, _, person = files
    store.answer("location", {"relocate": True})
    sync(files)
    text = person.read_text(encoding="utf-8")
    person.write_text(text.replace("relocate: true", "relocate: false"), encoding="utf-8")
    store.answer("location", {"relocate": None})
    assert sync(files).changes == []  # nothing to write, but the value is no longer the survey's
    person.write_text(text, encoding="utf-8")
    assert sync(files).changes == []
    assert applicant.load(person).relocate is True


def test_a_cleared_answer_given_again_is_written_and_cleared_again(files):
    store, _, person = files
    answer_all(files)
    clear_all(files)
    sync(files)
    answer_all(files)
    assert applicant.load(person).relocate is True
    clear_all(files)
    assert sync(files).written == [person]
    assert applicant.load(person).relocate is None


def test_a_dry_run_lists_a_cleared_value_and_leaves_it(files):
    store, _, person = files
    answer_all(files)
    clear_all(files)
    before, record = person.read_bytes(), store.synced()
    result = sync(files, dry_run=True)
    assert changes(result, person)["relocate"] == (True, None) and result.written == []
    assert person.read_bytes() == before and store.synced() == record


def test_a_form_leaves_a_cleared_answer_to_the_person(files, tmp_path):
    _, _, person = files
    questions = {
        "authorized": "Are you legally authorized to work in the United States?",
        "sponsorship": "Do you require visa sponsorship?",
        "relocate": "Are you willing to relocate?",
    }
    fields = [Field(label, "choice", True, key) for key, label in questions.items()]
    fields.append(Field("GitHub", "short", True, "github"))

    def planned():
        resume = tmp_path / "resume.docx"
        p = fill.plan("greenhouse", fields, applicant.load(person), resume, None)
        return {s.key: s.value for s in p.steps if s.key in {f.key for f in fields}}, p.left

    answer_all(files)
    assert planned()[0] == {"authorized": "Yes", "sponsorship": "No", "relocate": "Yes",
                            "github": "https://github.com/ada"}  # fmt: skip
    clear_all(files)
    sync(files)
    steps, left = planned()
    assert steps == {}
    assert [label for label, _ in left] == [*questions.values(), "GitHub"]


def test_a_hand_written_workplace_filter_is_held_unless_forced_keeping_other_filters(files):
    store, prefs, _ = files
    store.answer("workplace", ["Remote"])
    prefs.write_text(HAND_PREFS.replace("filters:\n", "filters:\n  workplace: [onsite]\n"),
                     encoding="utf-8")  # fmt: skip
    result = sync(files)
    assert prefs in result.held
    (conflict,) = [c for c in result.conflicts if c.path == prefs]
    assert (conflict.key, conflict.old, conflict.new) == (
        "filters.workplace",
        ["onsite"],
        ["remote"],
    )
    sync(files, force=True)
    p = load_prefs(prefs)
    assert p.workplace == frozenset({"remote"}) and p.drop_active_clearance is True
    assert "# no active-clearance jobs" in prefs.read_text(encoding="utf-8")


def test_a_hand_written_relocate_answer_is_a_conflict(files):
    store, _, person = files
    store.answer("location", {"relocate": True})
    person.write_text(
        "first_name: Ada\nlast_name: Lovelace\nemail: ada@example.com\nrelocate: no\n",
        encoding="utf-8",
    )
    result = sync(files)
    assert person in result.held
    assert [(c.key, c.old, c.new) for c in result.conflicts] == [("relocate", False, True)]


def test_workplace_and_relocate_the_survey_wrote_follow_new_answers(files):
    store, prefs, person = files
    store.answer("workplace", ["Remote"])
    store.answer("location", {"relocate": True})
    sync(files)
    store.answer("workplace", ["Hybrid", "On-site"])
    store.answer("location", {"relocate": False})
    result = sync(files)
    assert result.conflicts == []
    assert load_prefs(prefs).workplace == frozenset({"hybrid", "onsite"})
    assert applicant.load(person).relocate is False


def test_the_causes_answer_becomes_the_prefs_mission(files):
    store, prefs, _ = files
    store.answer("causes", "Climate; public health")
    result = sync(files)
    assert changes(result, prefs)["mission"] == (None, "Climate; public health")
    p = load_prefs(prefs)
    assert p.mission == "Climate; public health" and "mission" in p.rank
    store.answer("causes", "Education")  # a later answer the survey wrote replaces it
    sync(files)
    assert load_prefs(prefs).mission == "Education"


def test_causes_the_person_wrote_into_prefs_are_a_conflict(files):
    store, prefs, _ = files
    prefs.write_text("mission: oceans\n", encoding="utf-8")
    store.answer("causes", "Climate")
    result = sync(files)
    assert [c.key for c in result.conflicts] == ["mission"] and result.held == [prefs]
    assert load_prefs(prefs).mission == "oceans"


def test_licenses_apprenticeships_and_skills_reach_both_profiles(files):
    store, prefs_path, person = files
    store.answer(
        "education",
        {"licenses": "Journeyman Electrician #4821", "apprenticeships": "IBEW", "skills": "wiring"},
    )
    store.answer("links", {**LINKS, "portfolio": "https://maya.art", "exhibitions": ""})
    sync(files)
    prefs = load_prefs(prefs_path)
    assert prefs.certifications == ("Journeyman Electrician #4821", "IBEW")
    assert prefs.skills == ("wiring",)
    profile = applicant.load(person)
    assert profile.certifications == ("Journeyman Electrician #4821", "IBEW")
    assert profile.skills == ("wiring",)
    assert profile.links["portfolio"] == "https://maya.art"


# --- location from the basics' home ---


def test_the_basics_home_becomes_the_applicant_location(files):
    _, _, person = files
    result = sync(files)
    assert applicant.load(person).location == "Boston, MA"
    assert changes(result, person)["location"] == (None, "Boston, MA")


def test_the_applicant_location_leaves_out_the_zip(files):
    store, _, person = files
    store.answer("personal", BASICS | {"city": "Arden", "state": "ME", "zip": "04001"})
    sync(files)
    assert applicant.load(person).location == "Arden, ME"
    assert "04001" not in person.read_text(encoding="utf-8")


def test_no_home_in_the_answers_leaves_location_out(files):
    store, _, person = files
    # Basics saved without a city or state (before the survey asked for them).
    record = json.loads(store.path.read_text(encoding="utf-8"))
    for key in ("city", "state"):
        del record["answers"]["personal"][key]
    store.path.write_text(json.dumps(record), encoding="utf-8")
    result = sync(files)
    assert person in result.written
    assert applicant.load(person).location == ""
    assert "location" not in changes(result, person)
    assert "location" not in yaml.safe_load(person.read_text(encoding="utf-8"))


def test_a_hand_written_location_is_held_unless_forced(files):
    _, _, person = files
    hand = (
        "# mine\nfirst_name: Ada\nlast_name: Lovelace\nemail: ada@example.com\n"
        "location: Arden, ME   # where I live\n"
    )
    person.write_text(hand, encoding="utf-8")
    result = sync(files)
    assert person in result.held
    assert [(c.key, c.old, c.new) for c in result.conflicts] == [
        ("location", "Arden, ME", "Boston, MA")
    ]
    assert person.read_text(encoding="utf-8") == hand
    result = sync(files, force=True)
    assert person in result.written
    assert applicant.load(person).location == "Boston, MA"
    assert person.read_text(encoding="utf-8").startswith("# mine\n")


def test_a_location_the_survey_wrote_follows_a_new_home(files):
    store, _, person = files
    sync(files)
    store.answer("personal", BASICS | {"city": "Arden", "state": "ME"})
    result = sync(files)
    assert result.conflicts == [] and person in result.written
    assert applicant.load(person).location == "Arden, ME"


# --- what the survey wrote, on every sync after the first ---

HAND_PERSON = "first_name: Ada\nlast_name: Lovelace\nemail: ada@example.com\n"


def held_keys(result, path):
    assert path in result.held and path not in result.written
    return [c.key for c in result.conflicts if c.path == path]


def test_hand_written_prefs_are_still_a_conflict_after_an_earlier_sync(files):
    store, prefs, _ = files
    hand = "mission: oceans\nexperience_level: senior\n"
    prefs.write_text(hand, encoding="utf-8")
    assert prefs in sync(files).written  # fills in the rest; neither question is answered yet
    store.answer("causes", "Climate")
    store.answer("experience", "entry")
    for _ in range(2):
        assert held_keys(sync(files), prefs) == ["experience_level", "mission"]
    p = load_prefs(prefs)
    assert (p.mission, p.experience_level) == ("oceans", "senior")


def test_a_hand_written_applicant_value_the_answers_matched_is_still_the_persons(files):
    store, _, person = files
    person.write_text(HAND_PERSON, encoding="utf-8")
    assert person in sync(files).written  # the email already matches; the links are filled in
    store.answer("personal", BASICS | {"email": "ada@new.example"})
    for _ in range(2):
        assert held_keys(sync(files), person) == ["email"]
    assert applicant.load(person).email == "ada@example.com"


def test_values_an_earlier_sync_wrote_stay_the_surveys_after_a_later_one(files):
    store, prefs, person = files
    store.answer("causes", "Climate")
    sync(files)
    store.answer("personal", BASICS | {"email": "ada@new.example"})
    store.answer("titles", ["AI Engineer"])
    sync(files)  # writes other keys only
    store.answer("causes", "Education")
    store.answer("links", LINKS | {"website": "https://ada.example"})
    assert sync(files).conflicts == []
    assert load_prefs(prefs).mission == "Education"
    assert applicant.load(person).links["website"] == "https://ada.example"


def test_a_survey_value_the_person_changed_stays_theirs_after_a_later_sync(files):
    store, prefs, _ = files
    store.answer("causes", "Climate")
    sync(files)
    text = prefs.read_text(encoding="utf-8")
    prefs.write_text(text.replace("Climate", "oceans"), encoding="utf-8")
    store.answer("causes", "")
    store.answer("titles", ["AI Engineer"])
    assert prefs in sync(files).written
    store.answer("causes", "Climate")
    assert held_keys(sync(files), prefs) == ["mission"]


def test_a_hand_written_rank_the_survey_added_to_keeps_its_order(files):
    store, prefs, _ = files
    prefs.write_text("rank: [comp, location, fde]\n", encoding="utf-8")
    store.answer("priorities", ["pay", "location", *[p for p in PRIORITIES[1:] if p != "location"]])
    assert prefs in sync(files).written
    store.answer("priorities", ["location", *[p for p in PRIORITIES if p != "location"]])
    assert held_keys(sync(files), prefs) == ["rank"]


def test_a_rank_the_survey_wrote_with_the_retired_title_key_is_still_the_surveys(files):
    store, prefs, _ = files
    sync(files)
    older = yaml.safe_load(prefs.read_text(encoding="utf-8"))
    older["rank"].insert(1, "title")
    prefs.write_text(yaml.safe_dump(older), encoding="utf-8")
    wrote = store.synced()["wrote"]
    wrote["prefs"]["rank"] = older["rank"]
    store.save_synced({"wrote": wrote})  # both as an earlier version left them
    store.answer("priorities", PRIORITIES[::-1])
    result = sync(files)
    assert result.conflicts == [] and prefs in result.written
    assert load_prefs(prefs).rank[:2] == ("fit", "size")
    assert "title" not in yaml.safe_load(prefs.read_text(encoding="utf-8"))["rank"]


def test_values_replaced_with_force_become_the_surveys(files):
    store, prefs, _ = files
    prefs.write_text("mission: oceans\n", encoding="utf-8")
    store.answer("causes", "Climate")
    sync(files, force=True)
    store.answer("causes", "Education")
    assert sync(files).conflicts == []
    assert load_prefs(prefs).mission == "Education"


def test_a_record_an_earlier_version_saved_never_overwrites(files):
    store, prefs, person = files
    prefs.write_text("mission: oceans\n", encoding="utf-8")
    person.write_text(HAND_PERSON, encoding="utf-8")
    # Earlier versions recorded every value in the files, the person's own included.
    store.save_synced({"prefs": {"mission": "oceans"}, "applicant": {"email": "ada@example.com"}})
    store.answer("causes", "Climate")
    store.answer("personal", BASICS | {"email": "ada@new.example"})
    for _ in range(2):
        result = sync(files)
        assert held_keys(result, prefs) == ["mission"]
        assert held_keys(result, person) == ["email"]


def test_an_earlier_versions_record_isnt_trusted_once_the_other_file_is_written(files):
    store, prefs, person = files
    person.write_text(HAND_PERSON, encoding="utf-8")
    store.save_synced({"prefs": {}, "applicant": {"email": "ada@example.com"}})
    store.answer("personal", BASICS | {"email": "ada@new.example"})
    assert prefs in sync(files).written
    assert held_keys(sync(files), person) == ["email"]


def test_tiers_drafted_later_fill_in_for_a_hand_written_home_with_no_commute(files):
    store, prefs, _ = files
    prefs.write_text("home: Boston, MA\n", encoding="utf-8")
    sync(files)
    store.save_commute("Boston, MA", tiers=TIERS["tiers"])
    assert sync(files).conflicts == []
    assert load_prefs(prefs).tier_of("Lowell, MA") == "B"


# --- the page and `prefs from-survey` at once ---


def test_a_write_to_prefs_while_the_survey_fills_them_in_is_kept(files, monkeypatch):
    store, prefs, _ = files
    store.answer("workplace", ["Remote"])
    other = threading.Thread(
        target=write_keys, args=(prefs, {"filters": {"countries": ["US"]}}, lambda d: None)
    )
    real = from_survey._top_level

    def slow(raw, changes):
        if other.ident is None:  # prefs.yaml is read and not written yet
            other.start()
            other.join(0.3)
        return real(raw, changes)

    monkeypatch.setattr(from_survey, "_top_level", slow)
    sync(files)
    other.join(10)
    # The later write replaces filters, as it says, on top of all the survey filled in.
    assert load_prefs(prefs).home == "Boston, MA"
    assert load_prefs(prefs).filter_countries == {"US"}


def test_two_syncs_at_once_end_with_the_newest_answers(files, monkeypatch):
    store, prefs, person = files
    other = threading.Thread(target=lambda: sync(files))
    real = from_survey._top_level

    def slow(raw, changes):
        if other.ident is None:
            store.answer("personal", BASICS | {"city": "Salem"})
            other.start()
            other.join(0.3)
        return real(raw, changes)

    monkeypatch.setattr(from_survey, "_top_level", slow)
    sync(files)
    other.join(10)
    assert load_prefs(prefs).home == "Salem, MA"
    assert not sync(files).changes and not sync(files).held


def test_a_dry_run_needs_no_lock(files, monkeypatch):
    _, prefs, person = files
    monkeypatch.setattr(file_lock, "WAIT", 0)
    with file_lock.locked(prefs, person):
        assert sync(files, dry_run=True).changes


def test_a_sync_with_nothing_to_write_works_in_a_folder_that_takes_no_lock(files, monkeypatch):
    sync(files)

    def refused(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(file_lock.os, "open", refused)
    result = sync(files)
    assert not result.changes and not result.written
