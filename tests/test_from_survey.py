"""Turning the setup survey's answers into prefs.yaml and applicant.yaml (from_survey.py)."""

import json

import pytest
import yaml

from job_pipeline import applicant, from_survey
from job_pipeline.onboarding import Onboarding
from job_pipeline.prefs import load_prefs

BASICS = {"name": "Ada Lovelace", "email": "ada@example.com", "city": "Boston", "state": "MA"}
PRIORITIES = ["pay", "benefits", "location", "growth", "balance", "mission", "stability", "culture",
              "titles", "size"]  # fmt: skip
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
        "title",
        "size",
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
        "title", "size", "fde", "effort",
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
        "priorities", ["location", "pay", "titles", *PRIORITIES[1:2], *PRIORITIES[3:-2], "size"]
    )
    result = sync(files)
    assert result.conflicts == [] and sorted(result.written) == sorted([prefs, person])
    p = load_prefs(prefs)
    assert p.home == "Austin, TX"
    assert p.rank == (
        "location", "comp", "title", "benefits", "growth", "balance", "mission", "stability",
        "culture", "size", "fde",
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
