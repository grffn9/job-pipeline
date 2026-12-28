import os
import stat
import threading
from pathlib import Path

import pytest

from job_pipeline import file_lock, file_retry
from job_pipeline import prefs as prefs_file
from job_pipeline.prefs import (
    COMPANY_TYPES,
    RANK_KEYS,
    Prefs,
    PrefsError,
    dump_commute,
    load,
    load_prefs,
    parse_prefs,
    resolve_prefs_path,
    write_keys,
)


def test_empty_prefs_are_the_defaults():
    assert parse_prefs({}) == Prefs()
    assert parse_prefs(None) == Prefs()  # an empty YAML file loads as None


FULL = {
    "home": "Arden, ME",
    "commute": {
        "A": ["Portsmouth, NH", "Ashford, ME"],
        "B": ["Portland, ME"],
        "C": ["Boston, MA", "Cambridge, MA"],
    },
    "hybrid_only": ["C"],
    "remote_from": ["US"],
    "filters": {"countries": ["US"], "active_clearance": True},
    "rank": ["location", "fde", "comp", "effort"],
    "comp_band": 5000,
}


def test_parse_full_prefs():
    p = parse_prefs(FULL)
    assert p.home == "Arden, ME"
    assert p.commute == (
        ("A", ("Portsmouth, NH", "Ashford, ME")),
        ("B", ("Portland, ME",)),
        ("C", ("Boston, MA", "Cambridge, MA")),
    )
    assert p.hybrid_only == frozenset({"C"})
    assert p.remote_from == frozenset({"US"})
    assert p.filter_countries == frozenset({"US"})
    assert p.drop_active_clearance is True
    assert p.rank == ("location", "fde", "comp", "effort")
    assert p.comp_band == 5000


def test_partial_prefs_fill_the_rest_from_defaults():
    p = parse_prefs({"rank": ["comp"], "filters": {"countries": ["US"]}})
    assert p.rank == ("comp",)
    assert p.filter_countries == frozenset({"US"})
    assert p.drop_active_clearance is False
    assert p.commute == ()
    assert p.comp_band == 10_000
    # a key with nothing after it ("rank:") loads as None: the default
    empty = {k: None for k in ("home", "commute", "hybrid_only", "remote_from", "filters", "rank")}
    assert parse_prefs(empty) == Prefs()


def test_values_are_normalised():
    p = parse_prefs(
        {
            "home": "  Arden, ME ",
            "commute": {"A": [" Portsmouth ,nh", "Ashford, ME", "Ashford, ME"], 1: ["Dover, NH"]},
            "hybrid_only": [1],
            "remote_from": ["us", "Ca"],
            "filters": {"countries": "us"},  # a single code is fine
            "rank": ["Location", "FDE"],
        }
    )
    assert p.home == "Arden, ME"
    assert p.commute == (("A", ("Portsmouth, NH", "Ashford, ME")), ("1", ("Dover, NH",)))
    assert p.hybrid_only == frozenset({"1"})
    assert p.remote_from == frozenset({"US", "CA"})
    assert p.filter_countries == frozenset({"US"})
    assert p.rank == ("location", "fde")


def test_tier_of_looks_up_city_and_state():
    p = parse_prefs(FULL)
    assert p.tier_of("Portsmouth, NH") == "A"
    assert p.tier_of("  cambridge ,ma ") == "C"
    assert p.tier_of("Portland, OR") is None
    assert p.tier_of("Portland") is None
    assert p.tier_names == ("A", "B", "C")
    assert Prefs().tier_of("Portsmouth, NH") is None
    assert Prefs().tier_names == ()


def test_defaults_match_the_spec():
    p = Prefs()
    assert (p.home, p.commute, p.hybrid_only) == ("", (), frozenset())
    assert (p.remote_from, p.filter_countries) == (frozenset(), frozenset())
    assert p.drop_active_clearance is False
    assert p.rank == ("fde",)
    assert p.comp_band == 10_000


def test_apply_names_the_prompts_to_use():
    # by default the apply command uses the prompts named like the bundled ones
    assert (Prefs().resume_prompt, Prefs().letter_prompt) == ("tailor-resume", "cover-letter")
    p = parse_prefs({"apply": {"resume_prompt": " my-resume ", "letter_prompt": "my-letter"}})
    assert (p.resume_prompt, p.letter_prompt) == ("my-resume", "my-letter")
    p = parse_prefs({"apply": {"letter_prompt": "short-letter"}})
    assert (p.resume_prompt, p.letter_prompt) == ("tailor-resume", "short-letter")
    # the prompt library lists "My  Cover Letter" as My-Cover-Letter, so whitespace is a "-"
    p = parse_prefs({"apply": {"resume_prompt": " My  Resume\t", "letter_prompt": "a\tb c"}})
    assert (p.resume_prompt, p.letter_prompt) == ("My-Resume", "a-b-c")
    # "apply:" or "resume_prompt:" with nothing after it loads as None: the default
    assert parse_prefs({"apply": None}) == Prefs()
    assert parse_prefs({"apply": {"resume_prompt": None, "letter_prompt": None}}) == Prefs()


def test_prefs_are_immutable_and_errors_are_value_errors():
    # prefs are shared with worker threads
    with pytest.raises(AttributeError):
        Prefs().rank = ()  # type: ignore[misc]
    assert issubclass(PrefsError, ValueError)


def test_empty_values_inside_filters_and_comp_band_keep_their_defaults():
    # "active_clearance:" or "comp_band:" with nothing after loads as None
    p = parse_prefs({"filters": {"countries": None, "active_clearance": None}, "comp_band": None})
    assert p == Prefs()


def test_place_spacing_is_normalised():
    p = parse_prefs({"commute": {"A": ["Oakdale,  ME"], "B": ["Ashford,ME"]}})
    assert p.commute == (("A", ("Oakdale, ME",)), ("B", ("Ashford, ME",)))
    assert p.tier_of("Oakdale, ME") == "A"


def test_the_same_place_spaced_differently_is_still_in_two_tiers():
    with pytest.raises(PrefsError, match="both A and B"):
        parse_prefs({"commute": {"A": ["Oakdale, ME"], "B": ["Oakdale, ME"]}})


@pytest.mark.parametrize("place", ["Portsmouth, NH, US", "Cambridge, MA, USA", "Dover,, NH"])
def test_a_place_with_more_than_city_and_state_is_rejected(place):
    # otherwise "Portsmouth, NH, US" would be stored as city "Portsmouth, NH", state US
    with pytest.raises(PrefsError, match="City, ST"):
        parse_prefs({"commute": {"A": [place]}})


def test_uk_means_gb():
    assert parse_prefs({"remote_from": ["UK"]}).remote_from == frozenset({"GB"})


def test_benefits_is_a_rank_key():
    assert parse_prefs({"rank": ["benefits", "comp"]}).rank == ("benefits", "comp")


def test_culture_is_a_rank_key():
    assert parse_prefs({"rank": ["culture", "comp"]}).rank == ("culture", "comp")


def test_growth_is_a_rank_key():
    assert parse_prefs({"rank": ["growth", "comp"]}).rank == ("growth", "comp")


def test_mission_is_a_rank_key_and_the_causes_are_text():
    p = parse_prefs({"rank": ["mission", "comp"], "mission": "  climate;  public health "})
    assert p.rank == ("mission", "comp")
    assert p.mission == "climate; public health"
    assert parse_prefs({}).mission == "" and parse_prefs({"mission": None}).mission == ""


def test_balance_is_a_rank_key():
    assert parse_prefs({"rank": ["balance", "comp"]}).rank == ("balance", "comp")


def test_stability_is_a_rank_key():
    assert parse_prefs({"rank": ["stability", "comp"]}).rank == ("stability", "comp")


def test_empty_rank_is_allowed():
    assert parse_prefs({"rank": []}).rank == ()


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ([1, 2], "mapping"),
        ({"comute": {}}, "comute.*did you mean 'commute'"),
        ({"home": 3}, "home"),
        ({"commute": ["Portsmouth, NH"]}, "commute.*tier"),
        ({"commute": {"A": "Portsmouth, NH"}}, "commute.A.*list"),
        # YAML flow list [Portsmouth, NH] splits into two items
        ({"commute": {"A": ["Portsmouth", "NH"]}}, "'Portsmouth'.*City, ST"),
        ({"commute": {"A": ["Portsmouth, New Hampshire"]}}, "two-letter"),
        ({"commute": {"A": [", NH"]}}, "City, ST"),
        ({"commute": {"A": [5]}}, "commute.A"),
        ({"commute": {"A": ["Dover, NH"], "B": ["Dover, NH"]}}, "Dover, NH.*both A and B"),
        ({"commute": {"A:x": ["Dover, NH"]}}, "':'"),
        ({"commute": {True: ["Dover, NH"]}}, "quote"),
        ({"commute": {"": ["Dover, NH"]}}, "empty"),
        ({"commute": {"A": ["Dover, NH"]}, "hybrid_only": ["C"]}, "hybrid_only.*'C'"),
        ({"hybrid_only": "C"}, "hybrid_only.*'C'"),
        ({"remote_from": ["USA"]}, "remote_from.*'USA'.*two-letter"),
        ({"remote_from": [False]}, "remote_from.*quote"),  # YAML reads NO (Norway) as false
        ({"remote_from": {"US": 1}}, "remote_from.*list"),
        ({"filters": ["US"]}, "filters.*mapping"),
        ({"filters": {"country": ["US"]}}, "filters.*country.*did you mean 'countries'"),
        ({"filters": {"countries": ["United States"]}}, "filters.countries"),
        ({"filters": {"active_clearance": "yes please"}}, "active_clearance.*true or false"),
        (
            {"rank": ["location", "salary"]},
            "rank.*'salary'.*culture, growth, mission, fit, balance, stability",
        ),
        ({"mission": ["climate"]}, "mission.*text"),
        ({"rank": ["fde", "fde"]}, "rank.*'fde'.*twice"),
        ({"rank": "fde"}, "rank.*list"),
        ({"comp_band": 0}, "comp_band.*positive"),
        ({"comp_band": "10k"}, "comp_band"),
        ({"comp_band": True}, "comp_band"),
        ({"aply": {}}, "aply.*did you mean 'apply'"),
        ({"apply": ["tailor-resume"]}, "apply.*mapping"),
        ({"apply": {"resume": "x"}}, "apply: unknown key 'resume'.*did you mean 'resume_prompt'"),
        ({"apply": {"letter": "x"}}, "did you mean 'letter_prompt'"),
        ({"apply": {"cover_letter": "x"}}, "Known: resume_prompt, letter_prompt"),
        ({"apply": {"resume_prompt": "  "}}, "apply.resume_prompt must name a prompt"),
        ({"apply": {"letter_prompt": True}}, "apply.letter_prompt.*True"),  # YAML's yes
        ({"apply": {"letter_prompt": ["a"]}}, "apply.letter_prompt"),
    ],
)
def test_invalid_prefs_raise_a_clear_error(data, message):
    with pytest.raises(PrefsError, match=message):
        parse_prefs(data)


YAML = """\
# my prefs
home: Arden, ME
commute:            # ordered tiers, best first
  A: ["Portsmouth, NH", "Ashford, ME"]
  B:
    - Portland, ME
  C: ["Boston, MA", "Cambridge, MA"]
hybrid_only: [C]
remote_from: [US]
filters:
  countries: [US]
  active_clearance: true
rank: [location, fde, comp, effort]
comp_band: 5000
"""


def write(tmp_path, text, name="prefs.yaml"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_load_prefs_reads_yaml(tmp_path):
    assert load_prefs(write(tmp_path, YAML)) == parse_prefs(FULL)


def test_load_prefs_none_or_empty_file_is_default(tmp_path):
    assert load_prefs(None) == Prefs()
    assert load_prefs(write(tmp_path, "# nothing set yet\n")) == Prefs()


def test_load_prefs_unquoted_flow_list_is_caught(tmp_path):
    path = write(tmp_path, "commute:\n  A: [Portsmouth, NH]\n")
    with pytest.raises(PrefsError, match="prefs.yaml.*quote"):
        load_prefs(path)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("home: [unclosed\n", "prefs.yaml.*YAML"),
        ("commute:\n  A: [Dover, NH]\n  A: [Ashford, ME]\n", "prefs.yaml.*'A'.*twice"),
        ("rank: [fde]\nrank: [comp]\n", "'rank'.*twice"),
        ("- home\n", "prefs.yaml.*mapping"),
        ("rank: [speed]\n", "prefs.yaml.*speed"),
    ],
)
def test_load_prefs_errors_name_the_file(tmp_path, text, message):
    with pytest.raises(PrefsError, match=message):
        load_prefs(write(tmp_path, text))


def test_load_prefs_odd_yaml_keys_are_a_prefs_error(tmp_path):
    # a complex (list) key used to crash the duplicate-key check with TypeError
    with pytest.raises(PrefsError, match="prefs.yaml"):
        load_prefs(write(tmp_path, "? [a, b]\n: 1\n"))


def test_load_prefs_anchors_and_merge_keys_work_as_in_plain_yaml(tmp_path):
    text = (
        "remote_from: &us [US]\n"
        "commute:\n"
        "  <<: &near {A: ['Dover, NH']}\n"
        "  B: ['Portland, ME']\n"
        "filters:\n"
        "  countries: *us\n"
    )
    p = load_prefs(write(tmp_path, text))
    assert p.commute == (("A", ("Dover, NH",)), ("B", ("Portland, ME",)))
    assert p.filter_countries == p.remote_from == frozenset({"US"})


def test_load_prefs_empty_filter_values_in_yaml(tmp_path):
    path = write(tmp_path, "filters:\n  countries:\n  active_clearance:\ncomp_band:\n")
    assert load_prefs(path) == Prefs()


def test_load_prefs_reads_a_file_saved_with_a_bom(tmp_path):
    # Windows PowerShell 5.1 and Notepad write UTF-8 with a byte-order mark
    path = tmp_path / "prefs.yaml"
    path.write_bytes(b"\xef\xbb\xbf" + YAML.encode())
    assert load_prefs(path) == parse_prefs(FULL)


def test_load_prefs_unreadable_file(tmp_path):
    with pytest.raises(PrefsError, match="Can't read"):
        load_prefs(tmp_path)  # a folder, not a file
    with pytest.raises(PrefsError, match="Can't read"):
        load_prefs(tmp_path / "missing.yaml")


def test_resolve_prefs_path(tmp_path):
    root = tmp_path / "project"
    # --prefs is relative to the current folder
    assert resolve_prefs_path("mine.yaml", "env.yaml", root) == (Path("mine.yaml"), True)
    # JOB_PIPELINE_PREFS is relative to the project; an absolute one wins
    assert resolve_prefs_path(None, "conf/p.yaml", root) == (root / "conf" / "p.yaml", True)
    absolute = tmp_path / "elsewhere.yaml"
    assert resolve_prefs_path(None, str(absolute), root) == (absolute, True)
    # neither: the project's prefs.yaml, not explicit; blank values count as unset
    assert resolve_prefs_path(None, None, root) == (root / "prefs.yaml", False)
    assert resolve_prefs_path("", "  ", root) == (root / "prefs.yaml", False)


def test_load_default_file_missing_is_todays_behaviour(tmp_path):
    assert load(None, None, tmp_path) == Prefs()


def test_load_default_file_present(tmp_path):
    write(tmp_path, YAML)
    assert load(None, None, tmp_path) == parse_prefs(FULL)


def test_load_explicit_file(tmp_path):
    path = write(tmp_path, "rank: [comp]\n", name="other.yaml")
    assert load(str(path), None, tmp_path / "nowhere").rank == ("comp",)
    assert load(None, "other.yaml", tmp_path).rank == ("comp",)


def test_load_relative_cli_path_is_from_the_current_folder(tmp_path, monkeypatch):
    here = tmp_path / "here"
    here.mkdir()
    write(here, "rank: [effort]\n", name="mine.yaml")
    write(tmp_path, "rank: [comp]\n", name="mine.yaml")  # the project's copy is not used
    monkeypatch.chdir(here)
    assert load("mine.yaml", None, tmp_path).rank == ("effort",)


@pytest.mark.parametrize(("cli", "env"), [("missing.yaml", None), (None, "missing.yaml")])
def test_load_explicit_missing_file_is_an_error(tmp_path, cli, env):
    if cli:
        cli = str(tmp_path / cli)
    with pytest.raises(PrefsError, match="missing.yaml.*not found"):
        load(cli, env, tmp_path)


EXAMPLE_PREFS = Path(__file__).resolve().parents[1] / "prefs.example.yaml"


def test_example_prefs_file_loads():
    p = load_prefs(EXAMPLE_PREFS)
    assert p.home == "Burlington, VT"
    assert p.tier_names == ("A", "B", "C")
    assert p.hybrid_only == frozenset({"C"})
    assert p.remote_from == frozenset({"US"})
    assert p.filter_countries == frozenset({"US"})
    assert p.drop_active_clearance is True
    assert p.rank == ("location", "fde", "comp", "effort")
    assert p.comp_band == 10_000


@pytest.mark.parametrize(
    ("place", "tier"),
    [
        ("Burlington, VT", "A"),
        ("South Burlington, VT", "A"),
        ("Winooski, VT", "A"),
        ("Essex, VT", "A"),
        ("Montpelier, VT", "B"),
        ("St. Albans, VT", "B"),
        ("Plattsburgh, NY", "B"),
        ("Barre, VT", "C"),
        ("St. Johnsbury, VT", "C"),
        ("White River Junction, VT", "C"),
        ("Lebanon, NH", "C"),
        ("Hanover, NH", "C"),
        # same names elsewhere are not commutable
        ("Burlington, MA", None),
        ("Essex, MA", None),
        ("Lebanon, PA", None),
        ("Hanover, MD", None),
        ("Middlebury, CT", None),
        # past 90 minutes
        ("Brattleboro, VT", None),
        ("Boston, MA", None),
    ],
)
def test_example_prefs_tiers(place, tier):
    assert load_prefs(EXAMPLE_PREFS).tier_of(place) == tier


TIERS = {"A": ["Portsmouth, NH", "Ashford, ME"], "B": ["Portland, ME"], "C": ["Boston, MA"]}
NO_COMMUTE = """\
# My job-pipeline prefs
home: Somewhere, NH   # replaced

# Remote jobs must be based here
remote_from: [US]
filters:
  countries: [US]     # drop jobs with no US location
rank: [location, comp]
"""


def files_in(folder):
    """The files in folder, less the empty lock file a write leaves beside the prefs."""
    return sorted(p.name for p in folder.iterdir() if p.name != ".prefs.yaml.lock")


def test_dump_commute_creates_a_new_file(tmp_path):
    path = tmp_path / "prefs.yaml"
    dump_commute(path, "Arden, ME", TIERS, force=False)
    p = load_prefs(path)
    assert p.home == "Arden, ME"
    assert p.commute == (
        ("A", ("Portsmouth, NH", "Ashford, ME")),
        ("B", ("Portland, ME",)),
        ("C", ("Boston, MA",)),
    )
    assert files_in(tmp_path) == ["prefs.yaml"]  # no temp file left behind


def test_dump_commute_keeps_every_other_key_and_its_comments(tmp_path):
    path = write(tmp_path, NO_COMMUTE)
    dump_commute(path, "Arden, ME", TIERS, force=False)
    text = path.read_text(encoding="utf-8")
    p = load_prefs(path)
    assert p.home == "Arden, ME"
    assert [name for name, _ in p.commute] == ["A", "B", "C"]
    assert p.remote_from == frozenset({"US"})
    assert p.filter_countries == frozenset({"US"})
    assert p.rank == ("location", "comp")
    assert "Somewhere" not in text
    for comment in ("# My job-pipeline prefs", "# Remote jobs must be based here", "# drop jobs"):
        assert comment in text
    # home and its table sit together where home was
    assert text.index("# My job-pipeline") < text.index("home:") < text.index("commute:")
    assert text.index("commute:") < text.index("# Remote jobs") < text.index("remote_from:")


def test_dump_commute_over_the_example_file_keeps_its_layout(tmp_path):
    path = write(tmp_path, EXAMPLE_PREFS.read_text(encoding="utf-8"))
    before = load_prefs(path)
    dump_commute(path, "Arden, ME", TIERS, force=True)
    after = load_prefs(path)
    assert after.commute[0] == ("A", ("Portsmouth, NH", "Ashford, ME"))
    assert (after.rank, after.filter_countries) == (before.rank, before.filter_countries)
    text = path.read_text(encoding="utf-8")
    # each key keeps the comment above it
    assert text.index("# Where you live") < text.index("home:")
    assert text.index("home:") < text.index("# Places you can commute to") < text.index("commute:")
    assert text.index("commute:") < text.index("# Tiers that count") < text.index("hybrid_only:")


def test_dump_commute_puts_a_new_home_above_the_table(tmp_path):
    path = write(tmp_path, "rank: [fde]\n# my tiers\ncommute:\n  A:\n    - Dover, NH\n")
    dump_commute(path, "Arden, ME", TIERS, force=True)
    text = path.read_text(encoding="utf-8")
    assert text.index("rank:") < text.index("home:") < text.index("# my tiers")
    assert text.index("# my tiers") < text.index("commute:")


def test_dump_commute_into_a_comments_only_file(tmp_path):
    path = write(tmp_path, "# filled in by build-commute\n")
    dump_commute(path, "Arden, ME", TIERS, force=False)
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# filled in by build-commute\nhome: Arden, ME\ncommute:\n")


def test_dump_commute_refuses_to_replace_a_table_without_force(tmp_path):
    path = write(tmp_path, YAML)
    with pytest.raises(PrefsError, match="already has a commute table.*force"):
        dump_commute(path, "Arden, ME", TIERS, force=False)
    assert path.read_text(encoding="utf-8") == YAML


def test_dump_commute_force_replaces_the_table(tmp_path):
    path = write(tmp_path, YAML)
    tiers = {"A": ["Dover, NH"], "C": ["Lowell, MA"]}
    dump_commute(path, "Ashford, ME", tiers, force=True)
    p = load_prefs(path)
    assert p.home == "Ashford, ME"
    assert p.commute == (("A", ("Dover, NH",)), ("C", ("Lowell, MA",)))
    old = parse_prefs(FULL)
    assert (p.hybrid_only, p.rank, p.comp_band) == (old.hybrid_only, old.rank, old.comp_band)
    assert (p.remote_from, p.filter_countries) == (old.remote_from, old.filter_countries)
    text = path.read_text(encoding="utf-8")
    assert "# my prefs" in text
    assert "Portsmouth" not in text


def test_dump_commute_an_empty_table_is_not_a_table(tmp_path):
    path = write(tmp_path, "home:\ncommute:\nrank: [fde]\n")
    dump_commute(path, "Arden, ME", TIERS, force=False)
    assert load_prefs(path).commute[0][0] == "A"


@pytest.mark.parametrize(
    ("tiers", "message"),
    [
        ({"A": ["Portsmouth"]}, "City, ST"),
        ({"A": ["Dover, NH"], "B": ["Dover, NH"]}, "both"),
        ({"A": ["Dover, NH"]}, "hybrid_only.*'C'"),  # the file's hybrid_only names tier C
    ],
)
def test_dump_commute_validates_before_writing(tmp_path, tiers, message):
    path = write(tmp_path, YAML)
    with pytest.raises(PrefsError, match=message):
        dump_commute(path, "Arden, ME", tiers, force=True)
    assert path.read_text(encoding="utf-8") == YAML
    assert files_in(tmp_path) == ["prefs.yaml"]


def test_dump_commute_refuses_an_unreadable_file(tmp_path):
    path = write(tmp_path, "rank: [unclosed\n")
    with pytest.raises(PrefsError, match="YAML"):
        dump_commute(path, "Arden, ME", TIERS, force=True)
    assert path.read_text(encoding="utf-8") == "rank: [unclosed\n"


def test_dump_commute_handles_a_flow_style_file(tmp_path):
    path = write(tmp_path, '{rank: [comp], commute: {A: ["Dover, NH"]}}\n')
    dump_commute(path, "Arden, ME", TIERS, force=True)
    p = load_prefs(path)
    assert p.rank == ("comp",)
    assert p.home == "Arden, ME"
    assert p.commute[0] == ("A", ("Portsmouth, NH", "Ashford, ME"))


def test_dump_commute_keeps_a_bom_and_the_layout(tmp_path):
    path = tmp_path / "prefs.yaml"
    path.write_bytes(b"\xef\xbb\xbf" + NO_COMMUTE.split("\n", 1)[1].encode())  # home on line 1
    dump_commute(path, "Arden, ME", TIERS, force=False)
    data = path.read_bytes()
    assert data.startswith(b"\xef\xbb\xbfhome: Arden, ME\ncommute:\n")
    assert b"# Remote jobs must be based here" in data
    assert load_prefs(path).rank == ("location", "comp")


def test_dump_commute_failed_write_leaves_the_file_alone(tmp_path, monkeypatch):
    path = write(tmp_path, YAML)

    def locked(src, dst):
        raise PermissionError("file is in use")

    monkeypatch.setattr(file_retry, "WAIT", 0.05)  # refused for good: tried, then raised
    monkeypatch.setattr("os.replace", locked)
    with pytest.raises(PrefsError, match="Can't write.*in use"):
        dump_commute(path, "Arden, ME", TIERS, force=True)
    assert path.read_text(encoding="utf-8") == YAML
    assert files_in(tmp_path) == ["prefs.yaml"]  # the temp file is cleaned up


def test_dump_commute_write_refused_for_a_moment_is_tried_again(tmp_path, monkeypatch):
    # On Windows the replace is refused while another thread or process reads prefs.yaml.
    path = write(tmp_path, YAML)
    real, refused = os.replace, []

    def busy_once(src, dst):
        if not refused:
            refused.append(dst)
            raise PermissionError(13, "Access is denied", str(dst))
        return real(src, dst)

    monkeypatch.setattr(file_retry, "POLL", 0)
    monkeypatch.setattr("os.replace", busy_once)
    dump_commute(path, "Arden, ME", TIERS, force=True)
    assert refused and load_prefs(path).home == "Arden, ME"
    assert files_in(tmp_path) == ["prefs.yaml"]


def test_a_prefs_read_refused_for_a_moment_is_tried_again(tmp_path, monkeypatch):
    # On Windows prefs.yaml can't be opened for a moment while it is being replaced.
    path = write(tmp_path, YAML)
    expected = load_prefs(path)
    real, refused = Path.read_bytes, []

    def busy_once(self):
        if self == path and not refused:
            refused.append(self)
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    monkeypatch.setattr(file_retry, "POLL", 0)
    monkeypatch.setattr(Path, "read_bytes", busy_once)
    assert load_prefs(path) == expected and refused == [path]


def test_a_prefs_read_refused_for_good_is_the_read_error(tmp_path, monkeypatch):
    path = write(tmp_path, YAML)

    def busy(self):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(file_retry, "WAIT", 0.05)
    monkeypatch.setattr(file_retry, "POLL", 0)
    monkeypatch.setattr(Path, "read_bytes", busy)
    with pytest.raises(PrefsError, match="Can't read"):
        load_prefs(path)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_dump_commute_keeps_the_file_mode(tmp_path):
    path = write(tmp_path, YAML)
    path.chmod(0o644)
    dump_commute(path, "Arden, ME", TIERS, force=True)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_dump_commute_keeps_windows_line_endings(tmp_path):
    path = tmp_path / "prefs.yaml"
    path.write_bytes(NO_COMMUTE.replace("\n", "\r\n").encode())
    dump_commute(path, "Arden, ME", TIERS, force=False)
    data = path.read_bytes()
    assert b"\r\n" in data
    assert b"\n" not in data.replace(b"\r\n", b"")


APPLY = """\
# Prompts for job-pipeline apply
apply:
  resume_prompt: my-resume   # from my prompt library
  letter_prompt: 'short letter'
"""


def test_load_prefs_reads_the_apply_block(tmp_path):
    p = load_prefs(write(tmp_path, NO_COMMUTE + APPLY))
    assert (p.resume_prompt, p.letter_prompt) == ("my-resume", "short-letter")
    assert p.rank == ("location", "comp")


def test_dump_commute_leaves_the_apply_block_alone(tmp_path):
    path = write(tmp_path, NO_COMMUTE + APPLY)
    dump_commute(path, "Arden, ME", TIERS, force=False)
    text = path.read_text(encoding="utf-8")
    assert text.endswith(APPLY)  # comments, quoting and position as written
    p = load_prefs(path)
    assert (p.resume_prompt, p.letter_prompt) == ("my-resume", "short-letter")
    assert p.tier_names == ("A", "B", "C")


def test_filters_workplace_lists_the_ways_of_working_wanted():
    p = parse_prefs({"filters": {"workplace": ["Remote", "hybrid"]}})
    assert p.workplace == frozenset({"remote", "hybrid"})
    # The spellings the survey and boards use all mean onsite; one value is a one-item list.
    for onsite in ("onsite", "On-site", "on site", "In office", "in-office"):
        assert parse_prefs({"filters": {"workplace": onsite}}).workplace == {"onsite"}
    assert parse_prefs({}).workplace == frozenset()  # no filter
    assert parse_prefs({"filters": {"workplace": None}}).workplace == frozenset()


@pytest.mark.parametrize(
    "value,message",
    [
        (["remote", "office"], "'office' isn't remote, hybrid or onsite"),
        ([True], "isn't remote, hybrid or onsite"),
        ({"remote": True}, "filters.workplace must be a list"),
    ],
)
def test_filters_workplace_rejects_anything_else(value, message):
    with pytest.raises(PrefsError, match=message):
        parse_prefs({"filters": {"workplace": value}})


# --- write_keys: set some top-level keys of a YAML file, keeping the rest ---


def test_write_keys_replaces_and_adds_keys_keeping_comments(tmp_path):
    path = write(tmp_path, YAML)
    write_keys(path, {"rank": ["comp", "fde"], "home": "Ashford, ME"}, parse_prefs)
    p = load_prefs(path)
    assert (p.home, p.rank) == ("Ashford, ME", ("comp", "fde"))
    assert p.commute == parse_prefs(FULL).commute  # untouched
    text = path.read_text(encoding="utf-8")
    assert "# my prefs" in text and "# ordered tiers, best first" in text


def test_write_keys_makes_a_missing_file(tmp_path):
    path = tmp_path / "sub" / "prefs.yaml"
    write_keys(path, {"home": "Arden, ME"}, parse_prefs)
    assert load_prefs(path).home == "Arden, ME"


def test_write_keys_writes_nothing_when_the_check_refuses(tmp_path):
    path = write(tmp_path, YAML)
    with pytest.raises(PrefsError, match="rank"):
        write_keys(path, {"rank": ["nope"]}, parse_prefs)
    assert path.read_text(encoding="utf-8") == YAML
    assert files_in(tmp_path) == ["prefs.yaml"]


def test_write_keys_can_add_new_keys_after_the_last(tmp_path):
    path = write(tmp_path, "# top\nhome: Arden, ME\n")
    write_keys(path, {"rank": ["comp"]}, parse_prefs, at_end=True)
    assert path.read_text(encoding="utf-8") == "# top\nhome: Arden, ME\nrank:\n  - comp\n"


NESTED = """\
filters:
  # Drop jobs with no location in these countries.
  countries: [US]
  active_clearance: true   # mine
rank: [fde]
"""


def test_write_keys_changes_only_the_entries_of_a_mapping_keeping_its_comments(tmp_path):
    path = write(tmp_path, NESTED)
    filters = {"countries": ["US"], "active_clearance": True, "workplace": ["remote"]}
    write_keys(path, {"filters": filters}, parse_prefs)
    text = path.read_text(encoding="utf-8")
    assert text.startswith("filters:\n  # Drop jobs with no location in these countries.\n")
    assert "  active_clearance: true   # mine\n  workplace:\n    - remote\nrank: [fde]\n" in text
    assert load_prefs(path).workplace == frozenset({"remote"})


def test_write_keys_takes_out_a_mappings_dropped_entry_keeping_its_comments(tmp_path):
    path = write(tmp_path, NESTED)
    write_keys(path, {"filters": {"active_clearance": True}}, parse_prefs)
    assert path.read_text(encoding="utf-8") == NESTED.replace("  countries: [US]\n", "")


def test_write_keys_takes_out_removed_keys_keeping_the_comments(tmp_path):
    path = write(tmp_path, "# top\nhome: Arden, ME\n\n# why\n" + NESTED + "# end\n")
    write_keys(path, {"rank": ["comp"]}, parse_prefs, remove={"home", "filters", "mission"})
    assert path.read_text(encoding="utf-8") == (
        "# top\n\n# why\n# Drop jobs with no location in these countries.\nrank:\n  - comp\n# end\n"
    )


def test_write_keys_checks_the_file_without_the_removed_keys(tmp_path):
    path = write(tmp_path, "home: Arden, ME\nrank: [comp]\n")
    before = path.read_bytes()

    def needs_a_home(merged):
        if "home" not in merged:
            raise PrefsError("no home")

    with pytest.raises(PrefsError, match="no home"):
        write_keys(path, {}, needs_a_home, remove=["home"])
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "text",
    [
        "filters: {countries: [US], active_clearance: true}\n",  # flow style
        "filters: # mine\n  {countries: [US], active_clearance: true}\n",  # and on its own line
    ],
)
def test_write_keys_rewrites_a_mapping_it_cant_splice_into(tmp_path, text):
    path = write(tmp_path, text)
    write_keys(path, {"filters": {"countries": ["CA"]}}, parse_prefs)
    p = load_prefs(path)
    assert (p.filter_countries, p.drop_active_clearance) == (frozenset({"CA"}), False)


# --- the commute table is written best tier first, whatever order the file had ---


def test_dump_commute_puts_a_missing_earlier_tier_first(tmp_path):
    path = write(
        tmp_path,
        "commute:\n  # over the bridge\n  B:   # mine\n    - Portland, ME\n"
        "  C: ['Boston, MA']\n  # end of table\nrank: [comp]   # pay first\n",
    )
    dump_commute(path, "Arden, ME", TIERS, force=True)
    assert load_prefs(path).tier_names == ("A", "B", "C")
    assert path.read_text(encoding="utf-8") == (
        "home: Arden, ME\ncommute:\n  A:\n    - Portsmouth, NH\n    - Ashford, ME\n"
        "  # over the bridge\n  B:   # mine\n    - Portland, ME\n"
        "  C: ['Boston, MA']\n  # end of table\nrank: [comp]   # pay first\n"
    )


def test_dump_commute_puts_a_missing_middle_tier_in_its_place(tmp_path):
    path = write(
        tmp_path, "commute:\n  A: ['Portsmouth, NH', 'Ashford, ME']\n  # far\n  C: ['Boston, MA']\n"
    )
    dump_commute(path, "Arden, ME", TIERS, force=True)
    assert load_prefs(path).tier_names == ("A", "B", "C")
    assert "  # far\n  C: ['Boston, MA']\n" in path.read_text(encoding="utf-8")


def test_dump_commute_reorders_the_same_tiers_each_with_its_comments(tmp_path):
    path = write(
        tmp_path,
        "home: Arden, ME\ncommute:   # drive times\n  # My tiers\n\n"
        "  # across the river\n  B: ['Portland, ME']   # b\n\n"
        "  # train\n  C:\n    # by the station\n    - Boston, MA\n\n"
        "  # nearest\n  A: ['Portsmouth, NH', 'Ashford, ME']\n\n# what counts\nrank: [comp]\n",
    )
    dump_commute(path, "Arden, ME", TIERS, force=True)
    assert load_prefs(path).tier_names == ("A", "B", "C")
    assert path.read_text(encoding="utf-8") == (
        "home: Arden, ME\ncommute:   # drive times\n  # My tiers\n\n"
        "  # nearest\n  A: ['Portsmouth, NH', 'Ashford, ME']\n\n"
        "  # across the river\n  B: ['Portland, ME']   # b\n\n"
        "  # train\n  C:\n    # by the station\n    - Boston, MA\n\n# what counts\nrank: [comp]\n"
    )


def test_dump_commute_reorders_while_a_tier_is_dropped(tmp_path):
    path = write(
        tmp_path,
        "commute:\n  # far\n  C: ['Boston, MA']\n  Z: ['Lowell, MA']\n"
        "  # near\n  A: ['Dover, NH']\nrank: [comp]\n",
    )
    dump_commute(path, "Arden, ME", TIERS, force=True)
    text = path.read_text(encoding="utf-8")
    assert load_prefs(path).tier_names == ("A", "B", "C")
    assert text.index("# near\n  A:") < text.index("  B:") < text.index("# far\n  C:")
    assert "Lowell" not in text


def test_dump_commute_reorders_tiers_with_spaces_and_digits_in_their_names(tmp_path):
    path = write(
        tmp_path,
        "# top\ncommute:\n  # far\n  60 min: ['Boston, MA']\n  # near\n  In town: ['Dover, NH']\n",
    )
    tiers = {"In town": ["Dover, NH"], "60 min": ["Boston, MA"]}
    dump_commute(path, "Arden, ME", tiers, force=True)
    assert path.read_text(encoding="utf-8") == (
        "home: Arden, ME\n# top\ncommute:\n  # near\n  In town: ['Dover, NH']\n"
        "  # far\n  60 min: ['Boston, MA']\n"
    )


@pytest.mark.parametrize(
    "table",
    [
        "commute: {C: ['Boston, MA'], B: ['Portland, ME']}\n",  # flow style
        "commute:\n  'C': ['Boston, MA']\n  \"B\": ['Portland, ME']\n",  # quoted names
    ],
)
def test_dump_commute_orders_a_table_it_cant_move_line_by_line(tmp_path, table):
    path = write(tmp_path, "# top\nrank: [comp]   # pay first\n" + table)
    tiers = {"B": ["Portland, ME"], "C": ["Boston, MA"]}
    dump_commute(path, "Arden, ME", tiers, force=True)
    p = load_prefs(path)
    assert (p.tier_names, p.rank) == (("B", "C"), ("comp",))
    assert "# pay first" in path.read_text(encoding="utf-8")


def test_write_keys_leaves_the_order_of_a_mapping_where_it_means_nothing(tmp_path):
    path = write(tmp_path, NESTED)
    write_keys(path, {"filters": {"active_clearance": True, "countries": ["US"]}}, parse_prefs)
    assert path.read_text(encoding="utf-8") == NESTED


def test_the_retired_title_rank_key_is_left_out_of_a_rank_that_still_lists_it():
    assert "title" not in RANK_KEYS
    assert parse_prefs({"rank": ["title", "comp"]}).rank == ("comp",)
    assert parse_prefs({"rank": ["title"]}).rank == parse_prefs({}).rank


def test_titles_are_kept_in_their_priority_order_each_once():
    p = parse_prefs({"titles": [" AI Engineer ", "Research Scientist", "ai engineer"]})
    assert p.titles == ("AI Engineer", "Research Scientist")
    assert parse_prefs({}).titles == ()
    assert parse_prefs({"titles": None}).titles == ()


@pytest.mark.parametrize("value", ["AI Engineer", [""], [3], {"a": 1}])
def test_titles_must_be_a_list_of_job_titles(value):
    with pytest.raises(PrefsError, match="titles"):
        parse_prefs({"titles": value})


def test_size_is_a_rank_key():
    assert parse_prefs({"rank": ["size", "comp"]}).rank == ("size", "comp")


def test_company_types_are_kept_in_their_order():
    p = parse_prefs({"company_types": ["Startup", "large"]})
    assert p.company_types == ("startup", "large")
    assert parse_prefs({}).company_types == ()


@pytest.mark.parametrize("value", ["large", ["huge"], ["large", "LARGE"], {"large": 1}])
def test_company_types_must_be_a_list_of_known_kinds_each_once(value):
    with pytest.raises(PrefsError, match="company_types"):
        parse_prefs({"company_types": value})


def test_employer_types_give_each_employers_kind_in_any_case():
    p = parse_prefs({"employer_types": {"Fidelity": "large", " Acme  AI ": "Startup"}})
    assert p.employer_types == (("Fidelity", "large"), ("Acme AI", "startup"))
    assert p.type_of("acme ai") == "startup" and p.type_of("Nobody") == ""
    assert parse_prefs({}).employer_types == ()


@pytest.mark.parametrize(
    "value",
    [["Fidelity"], {"Fidelity": "huge"}, {"Fidelity": None}, {"Acme": "large", "ACME": "small"}],
)
def test_employer_types_must_map_names_to_known_kinds(value):
    with pytest.raises(PrefsError, match="employer_types"):
        parse_prefs({"employer_types": value})


def test_the_survey_company_types_are_the_kinds_prefs_knows():
    from job_pipeline import onboarding

    assert tuple(v for v, _ in onboarding.COMPANY_TYPES) == COMPANY_TYPES


def test_two_writes_at_once_both_land(tmp_path, monkeypatch):
    # The page and `job-pipeline prefs` in a process of its own, whose lock another thread's
    # stands in for: each opens the lock file itself.
    path = write(tmp_path, YAML)
    real, second = prefs_file._write_atomic, []
    rank = {"rank": ["comp", "fde"]}

    def slow(path, text):
        if not second:  # the first has read the file and not written it yet
            second.append(threading.Thread(target=write_keys, args=(path, rank, parse_prefs)))
            second[0].start()
            second[0].join(0.3)
        real(path, text)

    monkeypatch.setattr(prefs_file, "_write_atomic", slow)
    write_keys(path, {"home": "Ashford, ME"}, parse_prefs)
    second[0].join(10)
    prefs = load_prefs(path)
    assert (prefs.home, prefs.rank) == ("Ashford, ME", ("comp", "fde"))


def test_a_write_gives_up_on_a_lock_that_stays_taken(tmp_path, monkeypatch):
    path = write(tmp_path, YAML)
    monkeypatch.setattr(file_lock, "WAIT", 0.05)
    with file_lock.locked(path):
        with pytest.raises(PrefsError, match="Can't write.*still changing prefs.yaml"):
            write_keys(path, {"home": "Ashford, ME"}, parse_prefs)
        with pytest.raises(PrefsError, match="Can't write.*still changing prefs.yaml"):
            dump_commute(path, "Arden, ME", TIERS, force=True)
    assert path.read_text(encoding="utf-8") == YAML


def test_a_folder_that_takes_no_lock_file_still_gives_the_write_error(tmp_path, monkeypatch):
    path = write(tmp_path, YAML)

    def refused(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(file_lock.os, "open", refused)  # tempfile's too: a read-only folder
    with pytest.raises(PrefsError, match="Can't write.*Permission denied"):
        write_keys(path, {"home": "Ashford, ME"}, parse_prefs)
    assert path.read_text(encoding="utf-8") == YAML
