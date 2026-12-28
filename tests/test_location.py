import pytest

from job_pipeline import location
from job_pipeline.location import judge, parse
from job_pipeline.prefs import Prefs


def where(text: str) -> list[tuple[str, str, str]]:
    return [(p.city, p.region, p.country) for p in parse(text)]


# Single-location formats, all real strings from runs/2026-11-14/*.json.
@pytest.mark.parametrize(
    "text,expected",
    [
        ("Boston, MA", ("Boston", "MA", "US")),
        ("Annapolis Junction, MD", ("Annapolis Junction", "MD", "US")),
        ("Boston, Massachusetts", ("Boston", "MA", "US")),
        ("North Reading, Massachusetts, USA", ("North Reading", "MA", "US")),
        ("Waltham, Massachusetts, United States", ("Waltham", "MA", "US")),
        ("Lexington, MA, US", ("Lexington", "MA", "US")),
        ("San Francisco, CA USA", ("San Francisco", "CA", "US")),
        ("Bengaluru, Karnataka, IND", ("Bengaluru", "Karnataka", "IN")),
        ("Tokyo, JPN", ("Tokyo", "", "JP")),
        ("London, England, GBR", ("London", "England", "GB")),
        ("Zürich, CH", ("Zürich", "", "CH")),
        ("Dublin, Co. Dublin, Ireland", ("Dublin", "", "IE")),
    ],
)
def test_parse_city_region_country(text, expected):
    assert where(text) == [expected]


@pytest.mark.parametrize(
    "text,expected",
    [
        # Workday tenant formats.
        ("US, CA, Santa Clara", ("Santa Clara", "CA", "US")),
        ("USA VA Chantilly", ("Chantilly", "VA", "US")),
        ("US-CA-Menlo Park", ("Menlo Park", "CA", "US")),
        ("United States-Colorado-Aurora", ("Aurora", "CO", "US")),
        ("CA-Ontario-Toronto", ("Toronto", "Ontario", "CA")),
        ("IN-Bangalore, India", ("Bangalore", "", "IN")),
        ("India, Bangalore", ("Bangalore", "", "IN")),
        ("JP-Tokyo", ("Tokyo", "", "JP")),
        # Oracle street-address tails after "~" are ignored, "/" inside them included.
        ("CA-QC-LONGUEUIL-J01 ~ 1000 Blvd Marie-Victorin ~ J01 BLDG", ("LONGUEUIL", "QC", "CA")),
        (
            "IN-KA-BENGALURU-NORTHGATE ~ Sy No 2/2 Venkatala Village ~ SY NO 2/2 VENKATALA "
            "VILLAGE, Yelahanka Hobli",
            ("BENGALURU", "", "IN"),
        ),
        ("Burlington Massachusetts", ("Burlington", "MA", "US")),
        ("Waltham Office (POST)", ("Waltham", "", "")),
        # Oracle and others with no commas, or a country first.
        ("Jersey City New Jersey United States", ("Jersey City", "NJ", "US")),
        ("Belfast  United Kingdom", ("Belfast", "", "GB")),
        ("LONDON, United Kingdom", ("LONDON", "", "GB")),
        ("Brazil - Sao Paulo", ("Sao Paulo", "", "BR")),
        ("United Kingdom-Cheltenham", ("Cheltenham", "", "GB")),
        ("Tel Aviv-Yafo, Tel Aviv, ISR", ("Tel Aviv-Yafo", "", "IL")),
        ("Freiburg (Germany)", ("Freiburg", "", "DE")),
        ("San Francisco (United States)", ("San Francisco", "CA", "US")),
        ("Seoul, Korea, Republic of (Hybrid, 1-year fixed term)", ("Seoul", "", "KR")),
        # New York and Washington are both states and cities.
        ("New York, NY", ("New York", "NY", "US")),
        ("New York, New York, USA", ("New York", "NY", "US")),
        ("New York City", ("New York City", "NY", "US")),
        ("Washington, D.C.", ("Washington", "DC", "US")),
        ("Washington DC (Remote)", ("Washington", "DC", "US")),
        ("Washington, District of Columbia, United States", ("Washington", "DC", "US")),
        ("Seattle, Washington, USA", ("Seattle", "WA", "US")),
        ("TX, United States", ("", "TX", "US")),
        # Bare names: well-known cities are placed, others stay unknown.
        ("San Francisco", ("San Francisco", "CA", "US")),
        ("NYC", ("NYC", "NY", "US")),
        ("London", ("London", "", "GB")),
        ("Bengaluru", ("Bengaluru", "", "IN")),
        ("Singapore", ("", "", "SG")),
        ("Portland", ("Portland", "", "")),
        ("Cambridge", ("Cambridge", "", "")),
        ("SGP", ("", "", "SG")),
        ("Argentina", ("", "", "AR")),
        ("Mississauga Ontario Canada", ("Mississauga", "Ontario", "CA")),
        ("Pune Maharashtra India", ("Pune", "Maharashtra", "IN")),
        (
            "Ciudad De Mexico Distrito Federal Mexico",
            ("Ciudad De Mexico", "Distrito Federal", "MX"),
        ),
        ("AUSTIN TEXAS UNITED STATES", ("AUSTIN", "TX", "US")),
        ("San Francisco Bay Area", ("San Francisco Bay Area", "CA", "US")),
    ],
)
def test_parse_board_formats(text, expected):
    assert where(text) == [expected]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("McLean, VA; Bedford, MA", [("McLean", "VA", "US"), ("Bedford", "MA", "US")]),
        (
            "Cambridge, MA USA; London, UK; San Francisco, CA USA",
            [("Cambridge", "MA", "US"), ("London", "", "GB"), ("San Francisco", "CA", "US")],
        ),
        (
            "Livingston, NJ / New York, NY / Sunnyvale, CA",
            [("Livingston", "NJ", "US"), ("New York", "NY", "US"), ("Sunnyvale", "CA", "US")],
        ),
        (
            "San Francisco, CA | New York City, NY",
            [("San Francisco", "CA", "US"), ("New York City", "NY", "US")],
        ),
        # " or " shares the trailing state/country with a bare city before it.
        ("Taipei or Hsinchu, Taiwan", [("Taipei", "", "TW"), ("Hsinchu", "", "TW")]),
        ("Pune or Bangalore, India", [("Pune", "", "IN"), ("Bangalore", "", "IN")]),
        (
            "Remote, United States; Melbourne, FL; Arlington or Herndon, VA",
            [
                ("", "", "US"),
                ("Melbourne", "FL", "US"),
                ("Arlington", "VA", "US"),
                ("Herndon", "VA", "US"),
            ],
        ),
        (
            "Cupertino, California, or Seattle, Washington, United States",
            [("Cupertino", "CA", "US"), ("Seattle", "WA", "US")],
        ),
        # "or" only splits as a lowercase word: Oregon stays a state.
        ("Portland, OR", [("Portland", "OR", "US")]),
        ("Oregon", [("", "OR", "US")]),
        # llm prose.
        (
            "Seattle, Washington; description requires Boston, Massachusetts (hybrid)",
            [("Seattle", "WA", "US"), ("Boston", "MA", "US")],
        ),
        (
            "McLean, VA; Bedford, MA; sponsor location in Maryland",
            [("McLean", "VA", "US"), ("Bedford", "MA", "US"), ("", "MD", "US")],
        ),
        ("United States, multiple locations", [("", "", "US")]),
    ],
)
def test_parse_splits_multi_location_strings(text, expected):
    assert where(text) == expected


@pytest.mark.parametrize("text", ["2 Locations", "11 Locations", "", "   "])
def test_parse_placeholder_knows_nothing(text):
    [place] = parse(text)
    assert (place.city, place.region, place.country, place.remote) == ("", "", "", False)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Remote", ("", "", "")),
        ("Remote - US", ("", "", "US")),
        ("United States (Remote)", ("", "", "US")),
        ("United States-Remote", ("", "", "US")),
        ("Remote-Friendly, United States", ("", "", "US")),
        ("Remote (EMEA)", ("", "EMEA", "")),
        ("Europe (Remote)", ("", "Europe", "")),
        ("Remote - Singapore", ("", "", "SG")),
        ("London (Remote)", ("London", "", "GB")),
        ("San Francisco (Remote)", ("San Francisco", "CA", "US")),
        ("Boston (Remote)", ("Boston", "MA", "US")),
        ("York, PA (Remote)", ("York", "PA", "US")),
        ("Toronto, CAN (Remote)", ("Toronto", "", "CA")),
        ("NZ-New Zealand-Remote", ("", "", "NZ")),
        ("Remote, CT", ("", "CT", "US")),
        ("US-CT-REMOTE", ("", "CT", "US")),
    ],
)
def test_parse_remote(text, expected):
    [place] = parse(text)
    assert place.remote and not place.hybrid
    assert (place.city, place.region, place.country) == expected


def test_parse_remote_limited_to_listed_states():
    places = parse("Remote (MA, NH, ME)")
    assert [(p.region, p.country, p.remote) for p in places] == [
        ("MA", "US", True),
        ("NH", "US", True),
        ("ME", "US", True),
    ]


def test_parse_remote_or_shares_the_marker():
    places = parse("Remote - US or Canada")
    assert [(p.country, p.remote) for p in places] == [("US", True), ("CA", True)]
    places = parse("Redwood City or New York City (Remote)")
    assert [(p.city, p.remote) for p in places] == [("Redwood City", True), ("New York City", True)]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Hybrid - Boston, MA", [("Boston", "MA", "US")]),
        ("Boston, Massachusetts (hybrid)", [("Boston", "MA", "US")]),
        ("Krakow, Poland (Hybrid)", [("Krakow", "", "PL")]),
        ("New York, New York, United States (Hybrid)", [("New York", "NY", "US")]),
    ],
)
def test_parse_hybrid(text, expected):
    places = parse(text)
    assert where(text) == expected
    assert all(p.hybrid and not p.remote for p in places)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Boston, MA (On-site)", [("Boston", "MA", "US")]),
        ("On-site - Boston, MA", [("Boston", "MA", "US")]),
        ("Onsite - Boston, MA", [("Boston", "MA", "US")]),
        ("Boston, MA (On site)", [("Boston", "MA", "US")]),
        ("In office - Boston, MA", [("Boston", "MA", "US")]),
        ("Boston, MA (In-Office)", [("Boston", "MA", "US")]),
        ("Krakow, Poland (Onsite)", [("Krakow", "", "PL")]),
    ],
)
def test_parse_onsite(text, expected):
    places = parse(text)
    assert where(text) == expected
    assert all(p.onsite and not p.remote and not p.hybrid for p in places)


def test_parse_unmarked_place_is_not_onsite():
    assert not any(p.onsite for p in parse("Boston, MA"))


def test_parse_onsite_or_shares_the_marker():
    places = parse("Boston or Cambridge, MA (On-site)")
    assert [(p.city, p.onsite) for p in places] == [("Boston", True), ("Cambridge", True)]
    places = parse("Boston, MA (On-site) or Remote")
    assert [(p.city, p.onsite, p.remote) for p in places] == [
        ("Boston", True, False),
        ("", False, True),
    ]


def test_parse_llm_hybrid_note_applies_to_the_whole_string():
    text = (
        "Merrimack, New Hampshire, United States; hybrid, with remote work considered within the"
        " United States"
    )
    places = parse(text)
    assert places[0].city == "Merrimack" and places[0].region == "NH"
    assert all(p.hybrid for p in places)


def test_parse_llm_remote_note_is_its_own_place():
    places = parse("Nashua, New Hampshire, United States; remote")
    assert [(p.city, p.region, p.remote) for p in places] == [
        ("Nashua", "NH", False),
        ("", "", True),
    ]


def test_parse_keeps_raw_part():
    assert [p.raw for p in parse("McLean, VA; Bedford, MA")] == ["McLean, VA", "Bedford, MA"]


# A full setup: tiers from Arden, ME, C counts only when hybrid.
PREFS = Prefs(
    home="Arden, ME",
    commute=(
        ("A", ("Ashford, ME", "Arden, ME", "York, ME", "Portsmouth, NH", "Dover, NH",
               "Durham, NH", "Exeter, NH", "Newburyport, MA")),
        ("B", ("Portland, ME", "South Portland, ME", "Manchester, NH", "Andover, MA",
               "North Reading, MA", "Salem, NH")),
        ("C", ("Lowell, MA", "Burlington, MA", "Bedford, MA", "Lexington, MA", "Waltham, MA",
               "Cambridge, MA", "Boston, MA", "Quincy, MA", "Nashua, NH", "Merrimack, NH",
               "Concord, NH")),
    ),
    hybrid_only=frozenset({"C"}),
    remote_from=frozenset({"US"}),
    filter_countries=frozenset({"US"}),
    drop_active_clearance=True,
    rank=("location", "fde", "comp", "effort"),
)  # fmt: skip

MERRIMACK_LLM = (
    "Merrimack, New Hampshire, United States; hybrid, with remote work considered within the"
    " United States"
)


@pytest.mark.parametrize(
    "locations,bucket",
    [
        (["Remote - US"], "remote"),
        (["United States (Remote)"], "remote"),
        (["Remote"], "remote"),  # no country stated: allowed
        (["Nashua, New Hampshire, United States; remote"], "remote"),
        (["London, UK; Ontario, CAN; Remote-Friendly, United States; San Francisco, CA"], "remote"),
        (["Remote (MA, NH, ME)"], "remote"),
        (["Remote - US or Canada"], "remote"),
        (["Portsmouth, NH"], "tier:A"),
        (["Portsmouth"], "tier:A"),  # bare but unambiguous
        (["Ashford"], "tier:A"),
        (["North Reading, Massachusetts, USA"], "tier:B"),
        (["Portland, ME"], "tier:B"),
        (["Boston, Massachusetts (hybrid)"], "tier:C"),
        (["Seattle, Washington; description requires Boston, Massachusetts (hybrid)"], "tier:C"),
        ([MERRIMACK_LLM], "tier:C"),
        (["2 Locations"], "unknown"),
        ([""], "unknown"),
        ([], "unknown"),
        (["Portland"], "unknown"),
        (["Warminster, Wiltshire"], "unknown"),
        (["Burlington Massachusetts"], "tier:C:onsite"),
        (["Lexington, MA, US"], "tier:C:onsite"),
        (["McLean, VA; Bedford, MA"], "tier:C:onsite"),
        (["Waltham Office (POST)"], "tier:C:onsite"),
        (["Quincy, Massachusetts"], "tier:C:onsite"),
        (["Cambridge, MA USA; London, UK; San Francisco, CA USA"], "tier:C:onsite"),
        (["Portland, OR"], "other"),
        (["Seattle, Washington, USA"], "other"),
        (["San Francisco"], "other"),
        (["Maryland; Virginia; Washington, D.C."], "other"),
    ],
)
def test_judge_buckets(locations, bucket):
    verdict = judge(locations, PREFS)
    assert verdict.bucket == bucket
    assert verdict.keep


def test_judge_sort_order():
    order = [
        judge(["Remote - US"], PREFS),
        judge(["Portsmouth, NH"], PREFS),
        judge(["North Reading, Massachusetts, USA"], PREFS),
        judge(["Boston, Massachusetts (hybrid)"], PREFS),
        judge(["2 Locations"], PREFS),
        judge(["Lexington, MA, US"], PREFS),
        judge(["Seattle, Washington, USA"], PREFS),
        judge(["Bengaluru, Karnataka, IND"], PREFS),
    ]
    assert [v.bucket for v in order] == [
        "remote", "tier:A", "tier:B", "tier:C", "unknown", "tier:C:onsite", "other", "dropped",
    ]  # fmt: skip
    sorts = [v.sort for v in order]
    assert sorts == sorted(sorts) and len(set(sorts)) == len(sorts)


def test_judge_best_location_wins_across_primary_and_extras():
    # Amazon AWS FDE: primary Tokyo, Boston only in the extras.
    verdict = judge(["Tokyo, JPN", "Boston, Massachusetts, USA"], PREFS)
    assert (verdict.bucket, verdict.keep) == ("tier:C:onsite", True)
    assert verdict.best == "Boston, Massachusetts, USA"
    assert verdict.reason == "Boston, MA (C, onsite)"
    verdict = judge(["Seattle, Washington, USA", "Remote, CT", "Portsmouth, NH"], PREFS)
    assert (verdict.bucket, verdict.best, verdict.reason) == (
        "tier:A",
        "Portsmouth, NH",
        "Portsmouth, NH (A)",
    )


@pytest.mark.parametrize(
    "city",
    [
        "Portland", "Manchester", "Cambridge", "Burlington", "Bedford", "Andover", "Dover",
        "Durham", "Exeter", "York", "Lexington", "Concord", "Salem", "Quincy", "Washington",
    ],
)  # fmt: skip
def test_judge_ambiguous_bare_city_never_matches_a_tier(city):
    verdict = judge([city], PREFS)
    assert not verdict.bucket.startswith("tier")
    assert verdict.keep


@pytest.mark.parametrize(
    "location,bucket",
    [
        ("Portland, ME", "tier:B"),
        ("Portland, OR", "other"),
        ("Manchester, NH", "tier:B"),
        ("York, ME", "tier:A"),
        ("York, PA", "other"),
        ("Concord, NH", "tier:C:onsite"),
        ("Concord, CA", "other"),
        ("Cambridge, UK", "dropped"),
        ("Manchester, United Kingdom", "dropped"),
    ],
)
def test_judge_same_name_elsewhere_is_not_commutable(location, bucket):
    assert judge([location], PREFS).bucket == bucket


@pytest.mark.parametrize(
    "locations,reason",
    [
        (["Bengaluru, Karnataka, IND"], "no location in US"),
        (["Tokyo, JPN"], "no location in US"),
        (["Paris", "London, England, GBR"], "no location in US"),
        (["Beijing; Shanghai; Guangdong; Xi'an, Shaanxi, China"], "no location in US"),
        (["CA-Ontario-Toronto"], "no location in US"),
        (["London (Remote)"], "remote only outside US"),
        (["Remote (EMEA)"], "remote only outside US"),
        (["Abu Dhabi, UAE (Remote)"], "remote only outside US"),
        (["Toronto, CAN (Remote)", "Remote - Singapore"], "remote only outside US"),
        (["Remote, CT"], "remote only in CT"),
        (["US-CT-REMOTE"], "remote only in CT"),
    ],
)
def test_judge_drops_on_positive_evidence(locations, reason):
    verdict = judge(locations, PREFS)
    assert (verdict.bucket, verdict.keep, verdict.reason) == ("dropped", False, reason)


@pytest.mark.parametrize(
    "locations",
    [
        ["Remote, CT", "Boston, MA"],
        ["London (Remote)", "2 Locations"],
        ["Bengaluru, Karnataka, IND", "Portland"],
        ["Tokyo, JPN", "Seattle, Washington, USA"],
    ],
)
def test_judge_keeps_when_any_part_is_not_excluded(locations):
    assert judge(locations, PREFS).keep


@pytest.mark.parametrize(
    "location,workplace,bucket",
    [
        # Ashby adds "(Remote)" whenever isRemote is set, even for hybrid jobs.
        ("San Francisco (Remote)", "hybrid", "other"),
        ("Boston (Remote)", "hybrid", "tier:C"),
        ("Boston (Remote)", "", "remote"),
        ("York, PA (Remote)", "onsite", "other"),
        ("York, PA (Remote)", "On-site", "other"),
        ("Boston, MA", "remote", "remote"),
        ("Boston, MA", "hybrid", "tier:C"),
        ("Boston, Massachusetts (hybrid)", "onsite", "tier:C:onsite"),
        ("2 Locations", "remote", "remote"),
        ("Remote - US", "onsite", "other"),
    ],
)
def test_judge_structured_workplace_beats_text(location, workplace, bucket):
    assert judge([location], PREFS, workplace=workplace).bucket == bucket


def test_judge_structured_countries():
    verdict = judge(["2 Locations"], PREFS, countries=("IN",))
    assert (verdict.keep, verdict.reason) == (False, "no location in US")
    assert judge(["2 Locations"], PREFS, countries=("IN", "GB")).keep is False
    assert judge(["2 Locations"], PREFS, countries=("US", "IN")).bucket == "unknown"
    assert judge(["4 Locations"], PREFS, countries=("US",)).bucket == "other"
    verdict = judge(["Remote"], PREFS, countries=("GB",))
    assert (verdict.keep, verdict.reason) == (False, "remote only outside US")


@pytest.mark.parametrize(
    "locations,bucket",
    [
        (["Bengaluru, Karnataka, IND"], "other"),
        (["London (Remote)"], "remote"),
        (["Remote, CT"], "remote"),
        (["Portsmouth, NH"], "other"),
        (["2 Locations"], "unknown"),
    ],
)
def test_judge_without_prefs_never_drops(locations, bucket):
    verdict = judge(locations, Prefs())
    assert (verdict.bucket, verdict.keep) == (bucket, True)


def test_judge_tiers_follow_prefs_order_and_names():
    prefs = Prefs(commute=(("near", ("Boston, MA",)), ("far", ("Nashua, NH",))))
    near, far = judge(["Boston, MA"], prefs), judge(["Hybrid - Nashua, NH"], prefs)
    assert (near.bucket, far.bucket) == ("tier:near", "tier:far")
    assert near.sort < far.sort < judge(["2 Locations"], prefs).sort
    assert judge(["Hybrid - Boston, MA"], PREFS).bucket == "tier:C"


def test_judge_without_prefs_still_orders_remote_unknown_other():
    sorts = [judge([loc], Prefs()).sort for loc in ["Remote", "2 Locations", "Tokyo, JPN"]]
    assert sorts == sorted(sorts) and len(set(sorts)) == 3


# Review additions: edge cases from the research reports and the user's own area.


@pytest.mark.parametrize(
    "text,expected",
    [
        # Maine towns named after countries are US places, not positive foreign evidence.
        ("Norway, ME", ("Norway", "ME", "US")),
        ("Poland, Maine", ("Poland", "ME", "US")),
        ("Mexico, ME", ("Mexico", "ME", "US")),
        ("China, ME", ("China", "ME", "US")),
        ("Peru, IL", ("Peru", "IL", "US")),
        ("Paris, ME", ("Paris", "ME", "US")),
        ("Paris, TX", ("Paris", "TX", "US")),
        ("Ottawa, IL", ("Ottawa", "IL", "US")),
        ("Dublin, CA", ("Dublin", "CA", "US")),
        # A well-known foreign city with its own ISO2 code (also a US state code) is foreign.
        ("Toronto, CA", ("Toronto", "", "CA")),
        ("Munich, DE", ("Munich", "", "DE")),
        ("Bangalore, IN", ("Bangalore", "", "IN")),
        ("Tel Aviv, IL", ("Tel Aviv", "", "IL")),
        # Canadian provinces and UK codes after a shared town name.
        ("London, ON", ("London", "ON", "CA")),
        ("Cambridge, ON", ("Cambridge", "ON", "CA")),
        ("Durham, UK", ("Durham", "", "GB")),
    ],
)
def test_parse_country_and_state_lookalikes(text, expected):
    assert where(text) == [expected]


@pytest.mark.parametrize(
    "location,bucket",
    [
        ("Norway, ME", "other"),
        ("Poland, Maine", "other"),
        ("Mexico, ME", "other"),
        ("Toronto, CA", "dropped"),
        ("Bangalore, IN", "dropped"),
        ("Remote - India", "dropped"),
        ("India - Remote", "dropped"),
        ("Remote (UK only)", "dropped"),
        ("Remote (US only)", "remote"),
        ("Remote - North America", "remote"),
        ("Remote - LATAM", "dropped"),
        ("Remote, ME", "remote"),
        ("Remote (CA, NY)", "dropped"),
        ("US-NY-REMOTE", "dropped"),
        ("Portsmouth, VA", "other"),
        ("Portsmouth, England", "dropped"),
        ("Dover, DE", "other"),
        ("Durham, NC", "other"),
        ("Lexington, KY", "other"),
        ("Burlington, VT", "other"),
        ("Burlington, ON", "dropped"),
        ("Andover, KS", "other"),
        ("Salem, OR", "other"),
        ("Hybrid - Portsmouth, NH", "tier:A"),
        ("Lowell, MA (Hybrid)", "tier:C"),
        ("PORTSMOUTH, NH", "tier:A"),
        ("Ashford, Maine, United States", "tier:A"),
    ],
)
def test_judge_edge_cases(location, bucket):
    assert judge([location], PREFS).bucket == bucket


def test_parse_remote_india():
    [place] = parse("Remote - India")
    assert (place.country, place.remote) == ("IN", True)


@pytest.mark.parametrize(
    "text",
    ["Boston, MA (hybrid) or remote", "Hybrid - Boston, MA or Remote - US"],
)
def test_parse_own_marker_is_not_overridden_by_an_alternative(text):
    boston, other = parse(text)
    assert (boston.city, boston.hybrid, boston.remote) == ("Boston", True, False)
    assert (other.remote, other.hybrid) == (True, False)
    assert judge([text], PREFS).bucket == "remote"


def test_parse_bare_remote_alternative_takes_no_state():
    # "Remote or New York, NY" is not "remote only in NY".
    remote, ny = parse("Remote or New York, NY")
    assert (remote.city, remote.region, remote.country, remote.remote) == ("", "", "", True)
    assert ny.region == "NY"
    assert judge(["Remote or Bengaluru, India"], PREFS).bucket == "remote"


def test_parse_hybrid_note_leaves_a_remote_place_remote():
    places = parse("Remote - US; Boston, MA; hybrid")
    assert (places[0].remote, places[0].hybrid) == (True, False)
    assert places[1].hybrid
    assert judge(["Remote - US; Boston, MA; hybrid"], PREFS).bucket == "remote"


def test_judge_remote_from_can_include_other_countries():
    prefs = Prefs(remote_from=frozenset({"US", "CA"}), filter_countries=frozenset({"US", "CA"}))
    assert judge(["Toronto (Remote)"], prefs).bucket == "remote"
    assert judge(["Remote (EMEA)"], prefs).reason == "remote only outside CA, US"
    assert judge(["London (Remote)"], prefs).keep is False


def test_judge_structured_countries_are_case_and_space_tolerant():
    assert judge(["2 Locations"], PREFS, countries=(" in ",)).keep is False
    assert judge(["2 Locations"], PREFS, countries=("us",)).bucket == "other"


def test_judge_ashby_remote_suffix_on_hybrid_job_in_tier_c():
    # OpenAI/Ashby: isRemote with workplaceType Hybrid -> hybrid, so tier C counts.
    verdict = judge(["Boston (Remote)"], PREFS, workplace="Hybrid")
    assert (verdict.bucket, verdict.reason) == ("tier:C", "Boston, MA (C)")
    assert judge(["San Francisco (Remote)"], PREFS, workplace="Hybrid").bucket == "other"
    assert judge(["London (Remote)"], PREFS, workplace="Hybrid").keep is False


def test_judge_n_locations_with_extras_uses_the_extras():
    # Workday: "N Locations" primary, the real places only in extra_locations.
    assert judge(["3 Locations", "Hybrid - Boston, MA", "Bengaluru, India"], PREFS).bucket == (
        "tier:C"
    )
    # The placeholder itself is unknown, and unknown outranks tier C onsite (spec order).
    assert judge(["3 Locations", "Boston, MA"], PREFS).bucket == "unknown"
    assert judge(["2 Locations", "Bengaluru, India"], PREFS).bucket == "unknown"


def test_judge_same_city_in_two_tiers_matches_on_state():
    prefs = Prefs(
        commute=(("B", ("Bedford, NH",)), ("C", ("Bedford, MA",))),
        hybrid_only=frozenset({"C"}),
    )
    assert judge(["Bedford, NH"], prefs).bucket == "tier:B"
    assert judge(["Bedford, MA"], prefs).bucket == "tier:C:onsite"
    assert judge(["Bedford"], prefs).bucket == "unknown"


# filters.workplace: a job whose workplace is known and not wanted is dropped; unknown is kept.
REMOTE_OR_HYBRID = Prefs(workplace=frozenset({"remote", "hybrid"}))


@pytest.mark.parametrize(
    "locations,workplace,keep",
    [
        (["Boston, MA"], "onsite", False),
        (["Boston, MA"], "On-site", False),
        (["Boston, MA"], "hybrid", True),
        (["Boston, MA"], "", True),  # unknown: kept
        (["2 Locations"], "", True),
        (["Remote - US"], "", True),
        (["Hybrid - Boston, MA"], "", True),
        (["Remote - US"], "onsite", False),  # the structured field beats the text
    ],
)
def test_judge_workplace_filter_drops_only_known_unwanted(locations, workplace, keep):
    assert judge(locations, REMOTE_OR_HYBRID, workplace=workplace).keep is keep


def test_judge_workplace_filter_reason_names_the_workplace_and_the_wanted_ones():
    verdict = judge(["Boston, MA"], REMOTE_OR_HYBRID, workplace="onsite")
    assert (verdict.bucket, verdict.reason) == ("dropped", "onsite, not remote or hybrid")
    onsite_only = Prefs(workplace=frozenset({"onsite"}))
    verdict = judge(["Remote - US", "Hybrid - Boston, MA"], onsite_only)
    assert (verdict.keep, verdict.reason) == (False, "remote or hybrid, not onsite")


def test_judge_workplace_filter_keeps_a_job_with_any_wanted_place():
    onsite_only = Prefs(workplace=frozenset({"onsite"}))
    assert judge(["Remote - US", "Boston, MA"], onsite_only).bucket == "other"
    assert judge(["Boston (Remote/Hybrid)"], Prefs(workplace=frozenset({"hybrid"}))).keep
    assert not judge(["Remote - US"], Prefs(workplace=frozenset({"hybrid"}))).keep


def test_judge_workplace_filter_reason_defers_to_a_location_reason():
    prefs = Prefs(workplace=frozenset({"remote"}), filter_countries=frozenset({"US"}))
    verdict = judge(["Hybrid - London, UK", "Toronto, ON"], prefs)
    assert (verdict.keep, verdict.reason) == (False, "no location in US")


@pytest.mark.parametrize("location", ["Boston, MA (On-site)", "On-site - Boston, MA"])
def test_judge_workplace_filter_drops_an_onsite_marked_place(location):
    verdict = judge([location], Prefs(workplace=frozenset({"remote"})))
    assert (verdict.keep, verdict.reason) == (False, "onsite, not remote")


def test_judge_workplace_filter_structured_workplace_beats_onsite_text():
    remote_only = Prefs(workplace=frozenset({"remote"}))
    assert judge(["Boston, MA (On-site)"], remote_only, workplace="remote").keep
    onsite_only = Prefs(workplace=frozenset({"onsite"}))
    verdict = judge(["Boston, MA (On-site)"], onsite_only, workplace="hybrid")
    assert (verdict.keep, verdict.reason) == (False, "hybrid, not onsite")


def test_judge_workplace_filter_onsite_and_hybrid_marks_count_as_hybrid():
    location = "Boston, MA (Hybrid/On-site)"
    assert judge([location], Prefs(workplace=frozenset({"hybrid"}))).keep
    verdict = judge([location], Prefs(workplace=frozenset({"onsite"})))
    assert (verdict.keep, verdict.reason) == (False, "hybrid, not onsite")


def test_judge_onsite_mark_leaves_commute_ranking_unchanged():
    prefs = Prefs(
        commute=(("B", ("Bedford, NH",)), ("C", ("Bedford, MA",))),
        hybrid_only=frozenset({"C"}),
    )
    assert judge(["Bedford, MA (On-site)"], prefs).bucket == "tier:C:onsite"
    assert judge(["On-site - Bedford, NH"], prefs).bucket == "tier:B"
    assert judge(["Bedford, MA (On-site)"], prefs).sort == judge(["Bedford, MA"], prefs).sort


def test_judge_every_workplace_wanted_is_no_filter():
    every = Prefs(workplace=frozenset({"remote", "hybrid", "onsite"}))
    assert judge(["Boston, MA"], every, workplace="onsite").keep


# Towns whose own name ends in a state, province or country name.
@pytest.mark.parametrize(
    "text,expected",
    [
        ("Port Washington, NY", ("Port Washington", "NY", "US")),
        ("Fort Washington, Pennsylvania, United States", ("Fort Washington", "PA", "US")),
        ("Port Washington NY", ("Port Washington", "NY", "US")),
        ("Port Washington, NY USA", ("Port Washington", "NY", "US")),
        ("US, NY, Port Washington", ("Port Washington", "NY", "US")),
        ("US-NY-Port Washington", ("Port Washington", "NY", "US")),
        ("USA NY Port Washington", ("Port Washington", "NY", "US")),
        ("Fort Washington, PA", ("Fort Washington", "PA", "US")),
        ("West New York, NJ", ("West New York", "NJ", "US")),
        ("West New York New Jersey United States", ("West New York", "NJ", "US")),
        ("North Wales, PA", ("North Wales", "PA", "US")),
        ("North Wales PA", ("North Wales", "PA", "US")),
        ("New Britain, CT", ("New Britain", "CT", "US")),
        ("New Britain Connecticut", ("New Britain", "CT", "US")),
        # Not in the known-town list: the state beside the name is enough.
        ("Mount Washington, KY", ("Mount Washington", "KY", "US")),
        ("Mount Washington Kentucky", ("Mount Washington", "KY", "US")),
        ("USA KY Mount Washington", ("Mount Washington", "KY", "US")),
        ("Little Canada, MN", ("Little Canada", "MN", "US")),
        ("Little Canada MN", ("Little Canada", "MN", "US")),
        ("East Berlin, PA", ("East Berlin", "PA", "US")),
        # With no state beside it, a known town keeps its whole name and stays unplaced.
        ("Port Washington", ("Port Washington", "", "")),
        ("New Britain", ("New Britain", "", "")),
        ("West New York, United States", ("West New York", "", "US")),
    ],
)
def test_parse_town_ending_in_a_state_or_country_name(text, expected):
    assert where(text) == [expected]


# A state or country written after the city is still one, whatever stands beside it.
@pytest.mark.parametrize(
    "text,expected",
    [
        ("MA USA", ("", "MA", "US")),
        ("Jersey City New Jersey, United States", ("Jersey City", "NJ", "US")),
        ("Burlington Massachusetts, MA", ("Burlington", "MA", "US")),
        ("US, MA, Burlington Massachusetts", ("Burlington", "MA", "US")),
        ("Burlington USA, MA", ("Burlington", "MA", "US")),
        ("Boston Massachusetts, New York", ("Boston", "MA", "US")),
        ("Burlington Massachusetts, New York, NY", ("Burlington", "MA", "US")),
        ("Kitchener Ontario, CA", ("Kitchener", "CA", "US")),
        ("IN, Mysore India", ("Mysore", "", "IN")),
        ("Toronto Canada, CA", ("Toronto", "", "CA")),
    ],
)
def test_parse_still_peels_a_state_or_country_after_the_city(text, expected):
    assert where(text) == [expected]


def test_parse_town_ending_in_a_state_name_shares_an_alternatives_state():
    assert where("Port Washington or Hempstead, NY") == [
        ("Port Washington", "NY", "US"),
        ("Hempstead", "NY", "US"),
    ]


@pytest.mark.parametrize(
    "location,bucket",
    [
        ("Port Washington, NY", "tier:Near"),
        ("Remote, NY", "remote"),
        ("Remote, WA", "dropped"),
        ("Port Washington, WI", "other"),
        ("Port Washington", "unknown"),  # New York's or Wisconsin's
    ],
)
def test_judge_tier_town_ending_in_a_state_name(location, bucket):
    prefs = Prefs(
        commute=(("Near", ("Port Washington, NY",)),),
        remote_from=frozenset({"US"}),
        filter_countries=frozenset({"US"}),
    )
    assert judge([location], prefs).bucket == bucket


# "New York" is a state after a town, though it is a well-known city too.
@pytest.mark.parametrize(
    "text,expected",
    [
        ("Albany, New York", ("Albany", "NY", "US")),
        ("Albany, New York, United States", ("Albany", "NY", "US")),
        ("US, Albany, New York", ("Albany", "NY", "US")),
        ("Albany New York USA", ("Albany", "NY", "US")),
        ("ALBANY, NEW YORK", ("ALBANY", "NY", "US")),
        ("Port Washington, New York", ("Port Washington", "NY", "US")),
        ("Poland, New York", ("Poland", "NY", "US")),
    ],
)
def test_parse_new_york_after_a_town_is_its_state(text, expected):
    assert where(text) == [expected]


# In a list with a well-known city or another place's state or country, it is the city.
@pytest.mark.parametrize(
    "text,expected",
    [
        ("New York, NY", ("New York", "NY", "US")),
        ("New York, New York, USA", ("New York", "NY", "US")),
        ("Boston, New York", ("Boston", "MA", "US")),
        ("Boston, Cambridge, New York", ("Boston", "MA", "US")),
        ("Boston Massachusetts, New York", ("Boston", "MA", "US")),
        ("London, New York", ("London", "", "GB")),
        ("London, United Kingdom, New York", ("London", "", "GB")),
        ("Hoboken, New York, New Jersey", ("Hoboken", "NJ", "US")),
        ("Hoboken, New York, Boston", ("Hoboken", "", "")),
    ],
)
def test_parse_new_york_in_a_list_of_places_is_not_a_state(text, expected):
    assert where(text) == [expected]


# Boards that write the state first: "US, New York, <town>".
@pytest.mark.parametrize(
    "text,expected",
    [
        ("US, New York, Albany", ("Albany", "NY", "US")),
        ("US-New York-Albany", ("Albany", "NY", "US")),
        ("United States - New York - Albany", ("Albany", "NY", "US")),
        ("US, New York, Port Washington", ("Port Washington", "NY", "US")),
        # Not a town after it, or another place's city or state: it is the city.
        ("US, New York, New York", ("New York", "NY", "US")),
        ("US-New York-New York", ("New York", "NY", "US")),
        ("US, New York", ("New York", "NY", "US")),
        ("US, New York, NY", ("New York", "NY", "US")),
        ("US, New York, HQ", ("New York", "NY", "US")),
        ("US, New York, 100 Main Street", ("New York", "NY", "US")),
        ("US, New York, Boston", ("New York", "NY", "US")),
        ("US, New York, London", ("New York", "NY", "US")),
        ("US, New York, Hoboken, Stamford", ("New York", "NY", "US")),
        ("New York, Albany", ("New York", "NY", "US")),
    ],
)
def test_parse_new_york_between_the_country_and_a_town_is_its_state(text, expected):
    assert where(text) == [expected]


# With the US given, a foreign city's name before "New York" is a New York town's.
@pytest.mark.parametrize(
    "text,expected",
    [
        ("Rome, New York, United States", ("Rome", "NY", "US")),
        ("Geneva, New York, USA", ("Geneva", "NY", "US")),
        ("US, Rome, New York", ("Rome", "NY", "US")),
        ("Rome, New York", ("Rome", "", "IT")),
        ("Boston, New York, USA", ("Boston", "MA", "US")),
    ],
)
def test_parse_new_york_town_named_like_a_foreign_city(text, expected):
    assert where(text) == [expected]


def test_parse_new_york_state_is_shared_by_alternatives():
    assert where("Albany or Buffalo, New York") == [
        ("Albany", "NY", "US"),
        ("Buffalo", "NY", "US"),
    ]


@pytest.mark.parametrize(
    "location,bucket",
    [
        ("Port Washington, New York", "tier:Near"),
        ("Port Washington, New York, United States", "tier:Near"),
        ("Port Washington, Wisconsin", "other"),
    ],
)
def test_judge_tier_town_with_new_york_spelled_out(location, bucket):
    prefs = Prefs(commute=(("Near", ("Port Washington, NY",)),))
    assert judge([location], prefs).bucket == bucket


@pytest.mark.parametrize(
    "text",
    [
        "Non-Remote, Boston, MA",
        "Not remote, Boston, MA",
        "NON REMOTE - Boston, MA",
        "Nonremote, Boston, MA",
        "Boston, MA (Not Remote)",
        "Boston, MA - Not remote eligible",
    ],
)
def test_parse_not_remote_is_onsite(text):
    [place] = parse(text)
    assert (place.city, place.region, place.country) == ("Boston", "MA", "US")
    assert (place.remote, place.hybrid, place.onsite) == (False, False, True)
    # The same rank and filtering as "Boston, MA (On-site)".
    assert judge([text], PREFS).bucket == "tier:C:onsite"
    assert judge([text], Prefs(workplace=frozenset({"remote"}))).reason == "onsite, not remote"


def test_parse_not_remote_beside_hybrid_is_hybrid():
    assert judge(["Boston, MA (Hybrid, not remote)"], PREFS).bucket == "tier:C"


@pytest.mark.parametrize("text", ["Oslo, NO - Remote", "Oslo, NO Remote"])
def test_parse_norway_code_before_remote_stays_remote(text):
    [place] = parse(text)
    assert (place.city, place.country, place.remote) == ("Oslo", "NO", True)


def test_judging_many_jobs_reads_the_commute_table_once(monkeypatch):
    """Reading it again for every job made a table of a few hundred jobs take ten seconds."""
    built = []
    index = location._Scale.__init__

    def counted(self, prefs):
        built.append(prefs)
        index(self, prefs)

    monkeypatch.setattr(location._Scale, "__init__", counted)
    location._scale.cache_clear()
    prefs = Prefs(commute=(("A", ("Portsmouth, NH",)), ("B", ("Boston, MA",))))
    for _ in range(50):
        assert judge(["Boston, MA"], prefs).bucket == "tier:B"
    assert len(built) == 1
    # Changed prefs are never judged by the earlier table.
    assert judge(["Boston, MA"], Prefs(commute=(("C", ("Boston, MA",)),))).bucket == "tier:C"


def test_parse_gives_each_caller_its_own_list():
    parse("Boston, MA").clear()
    assert where("Boston, MA") == [("Boston", "MA", "US")]
