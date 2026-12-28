"""Job locations: parse the free-text strings career sites use, then judge them against prefs.

parse() turns one location string (which may list several places) into Places. judge() takes
every location of a job and returns the best Verdict: remote, a commute tier, unknown, other,
or dropped. A job is dropped only on positive evidence; anything unparsed is kept as unknown.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace
from functools import lru_cache

from .prefs import WORKPLACES, Prefs, workplace_key


@dataclass(frozen=True)
class Place:
    """One place from a location string. region is the 2-letter state for US places, a
    province/state name elsewhere, or a world area such as "EMEA"; country is ISO2 or "".
    remote/hybrid/onsite are the ways of working its text marks ("Remote - US", "Boston, MA
    (On-site)"); none set means the text doesn't say."""

    raw: str
    city: str = ""
    region: str = ""
    country: str = ""
    remote: bool = False
    hybrid: bool = False
    onsite: bool = False


def _key(text: str) -> str:
    """Lowercase, accent-free, dot-free, single-spaced form used for every table lookup."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(text.lower().replace(".", "").split())


# ---------------------------------------------------------------------------------------------
# Tables (built at import time, read-only afterwards)

_US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia",
    "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    "PR": "Puerto Rico",
}  # fmt: skip
_STATE_NAMES = {_key(name): code for code, name in _US_STATES.items()}


def state_code(text: str) -> str | None:
    """The two-letter code for a US state written as its code or name ("tx", "Texas"), else
    None."""
    if text.strip().upper() in _US_STATES:
        return text.strip().upper()
    return _STATE_NAMES.get(_key(text))


def spell_out_state(place: str) -> str:
    """A "City, ST" place with its two-letter US state written out ("Burlington, VT" ->
    "Burlington, Vermont"); any other place as it is."""
    city, comma, rest = place.partition(",")
    state, tail_comma, tail = rest.partition(",")
    name = _US_STATES.get(state.strip().upper())
    return f"{city}{comma} {name}{tail_comma}{tail}" if name else place


# Country names and codes seen in job boards -> ISO2.
_COUNTRY_NAMES = {
    _key(name): iso
    for iso, names in {
        "US": ["United States", "United States of America", "USA", "US", "U.S.", "U.S.A."],
        "GB": ["United Kingdom", "UK", "Great Britain", "Britain", "Scotland", "Wales",
               "Northern Ireland"],
        "CA": ["Canada"], "MX": ["Mexico"], "BR": ["Brazil", "Brasil"], "AR": ["Argentina"],
        "CL": ["Chile"], "CO": ["Colombia"], "CR": ["Costa Rica"], "PE": ["Peru"],
        "IN": ["India"], "CN": ["China", "PRC"], "JP": ["Japan"], "TW": ["Taiwan"],
        "KR": ["South Korea", "Korea", "Republic of Korea"], "SG": ["Singapore"],
        "HK": ["Hong Kong"], "MY": ["Malaysia"], "PH": ["Philippines"], "ID": ["Indonesia"],
        "TH": ["Thailand"], "VN": ["Vietnam"], "AU": ["Australia"], "NZ": ["New Zealand"],
        "IE": ["Ireland"], "FR": ["France"], "DE": ["Germany"], "ES": ["Spain"],
        "IT": ["Italy"], "PT": ["Portugal"], "NL": ["Netherlands", "The Netherlands"],
        "BE": ["Belgium"], "LU": ["Luxembourg"], "CH": ["Switzerland"], "AT": ["Austria"],
        "SE": ["Sweden"], "NO": ["Norway"], "DK": ["Denmark"], "FI": ["Finland"],
        "PL": ["Poland"], "CZ": ["Czech Republic", "Czechia"], "SK": ["Slovakia"],
        "HU": ["Hungary"], "RO": ["Romania"], "RS": ["Serbia"], "LT": ["Lithuania"],
        "GR": ["Greece"], "TR": ["Turkey", "Türkiye"], "IL": ["Israel"], "EG": ["Egypt"],
        "AE": ["United Arab Emirates", "UAE"], "SA": ["Saudi Arabia"], "QA": ["Qatar"],
        "KW": ["Kuwait"], "ZA": ["South Africa"], "NG": ["Nigeria"], "KE": ["Kenya"],
        "PK": ["Pakistan"], "UA": ["Ukraine"], "EE": ["Estonia"], "LV": ["Latvia"],
        "BG": ["Bulgaria"], "HR": ["Croatia"],
    }.items()
    for name in names
}  # fmt: skip


def country_code(name: str) -> str | None:
    """The ISO code for a country written as its name ("hong kong"), else None."""
    return _COUNTRY_NAMES.get(_key(name))


# Upper-case ISO codes accepted as a country (ISO2 also needs to not be read as a US state).
_ISO2 = frozenset(_COUNTRY_NAMES.values()) | {"UK"}
_ISO3 = {
    "USA": "US", "GBR": "GB", "CAN": "CA", "MEX": "MX", "BRA": "BR", "ARG": "AR", "CHL": "CL",
    "COL": "CO", "CRI": "CR", "PER": "PE", "IND": "IN", "CHN": "CN", "JPN": "JP", "TWN": "TW",
    "KOR": "KR", "SGP": "SG", "HKG": "HK", "MYS": "MY", "PHL": "PH", "IDN": "ID", "AUS": "AU",
    "NZL": "NZ", "IRL": "IE", "FRA": "FR", "DEU": "DE", "ESP": "ES", "ITA": "IT", "PRT": "PT",
    "NLD": "NL", "BEL": "BE", "LUX": "LU", "CHE": "CH", "AUT": "AT", "SWE": "SE", "NOR": "NO",
    "DNK": "DK", "FIN": "FI", "POL": "PL", "CZE": "CZ", "SVK": "SK", "HUN": "HU", "ROU": "RO",
    "SRB": "RS", "LTU": "LT", "GRC": "GR", "TUR": "TR", "ISR": "IL", "ARE": "AE", "SAU": "SA",
    "QAT": "QA", "KWT": "KW", "ZAF": "ZA",
}  # fmt: skip

# Provinces/states outside the US -> ISO2 (names, plus upper-case Canadian codes).
_FOREIGN_REGIONS = {
    _key(name): iso
    for iso, names in {
        "CA": ["Ontario", "British Columbia", "Quebec", "Québec", "Alberta", "Manitoba",
               "Nova Scotia", "ON", "BC", "QC", "AB"],
        "GB": ["England", "Greater London"],
        "IN": ["Karnataka", "Haryana", "Telangana", "Maharashtra", "Tamil Nadu", "Delhi",
               "Uttar Pradesh", "Kerala"],
        "CN": ["Guangdong", "Shaanxi", "Zhejiang", "Jiangsu"],
        "MX": ["CDMX", "Baja California", "Distrito Federal"],
        "DE": ["Bavaria", "Bayern", "Berlin"],
        "AU": ["New South Wales", "NSW"],
        "PL": ["Mazowieckie", "Woj Mazowieckie", "Pomeranian Voivodeship"],
    }.items()
    for name in names
}  # fmt: skip
_REGION_CODES = frozenset({"ON", "BC", "QC", "AB", "NSW"})

# Well-known foreign cities that are safe to place from the bare name.
_FOREIGN_CITIES = {
    _key(name): iso
    for iso, names in {
        "GB": ["London", "Edinburgh", "Belfast", "Cheltenham"],
        "FR": ["Paris", "Grenoble", "Lyon"],
        "CA": ["Toronto", "Montreal", "Ottawa", "Mississauga", "Markham", "Calgary"],
        "JP": ["Tokyo", "Osaka", "Kyoto", "Yokohama"],
        "CN": ["Beijing", "Shanghai", "Shenzhen", "Hangzhou", "Xi'an"],
        "IN": ["Bengaluru", "Bangalore", "Hyderabad", "Pune", "Chennai", "Mumbai", "New Delhi",
               "Gurgaon", "Gurugram", "Noida"],
        "SG": ["Singapore"], "HK": ["Hong Kong"], "KR": ["Seoul"],
        "TW": ["Taipei", "Hsinchu", "Hsinchu City"],
        "AU": ["Sydney", "Canberra", "Brisbane"], "NZ": ["Auckland"],
        "DE": ["Munich", "Berlin", "Frankfurt", "Hamburg", "Freiburg"],
        "CH": ["Zurich", "Geneva"], "NL": ["Amsterdam"], "ES": ["Madrid", "Barcelona"],
        "IT": ["Milan", "Rome"], "PT": ["Lisbon"], "IE": [], "SE": ["Stockholm"],
        "NO": ["Oslo"], "DK": ["Copenhagen"], "FI": ["Helsinki"],
        "PL": ["Warsaw", "Warszawa", "Krakow", "Gdansk", "Wroclaw"],
        "RO": ["Bucharest"], "RS": ["Belgrade"], "HU": ["Budapest"], "LT": ["Vilnius"],
        "IL": ["Tel Aviv", "Tel Aviv-Yafo", "Haifa", "Herzliya", "Yokneam"],
        "AE": ["Abu Dhabi", "Dubai"], "QA": ["Doha"], "SA": ["Riyadh"],
        "BR": ["Sao Paulo"], "MX": ["Mexico City"], "AR": ["Buenos Aires"],
        "CO": ["Bogota"], "ZA": ["Johannesburg", "Cape Town"],
    }.items()
    for name in names
}  # fmt: skip

# Well-known US cities that are safe to place from the bare name -> state.
_US_CITIES = {
    _key(name): state
    for state, names in {
        "CA": ["San Francisco", "San Jose", "San Mateo", "Palo Alto", "Mountain View",
               "Sunnyvale", "Redwood City", "Menlo Park", "Foster City", "Fremont",
               "Santa Clara", "Cupertino", "Los Angeles", "San Diego", "Oakland",
               "San Francisco Bay Area", "Bay Area"],
        "NY": ["New York", "New York City", "NYC"],
        "WA": ["Seattle", "Redmond", "Bellevue"],
        "TX": ["Austin", "Dallas", "Houston"],
        "MA": ["Boston"], "IL": ["Chicago"], "PA": ["Pittsburgh", "Philadelphia"],
        "UT": ["Lehi"], "CO": ["Denver"], "GA": ["Atlanta"], "FL": ["Miami"],
    }.items()
    for name in names
}  # fmt: skip

# US towns whose name ends in a state or country name, kept whole even with no state beside them.
_TOWNS = frozenset(
    _key(name)
    for name in [
        "Port Washington",
        "Fort Washington",
        "West New York",
        "North Wales",
        "New Britain",
    ]
)

# World areas used as a remote scope -> whether the area includes the US.
_AREAS = {
    _key(name): (name, has_us)
    for name, has_us in [
        ("EMEA", False), ("Europe", False), ("Southern Europe", False),
        ("Western Europe", False), ("Eastern Europe", False), ("Northern Europe", False),
        ("Nordics", False), ("DACH", False), ("Asia", False), ("APAC", False),
        ("Asia Pacific", False), ("Asia-Pacific", False), ("LATAM", False),
        ("Latin America", False), ("South America", False), ("Middle East", False),
        ("Africa", False), ("Oceania", False), ("North America", True), ("Americas", True),
    ]
}  # fmt: skip


# ---------------------------------------------------------------------------------------------
# Parsing

_COMPONENT_SPLIT_RE = re.compile(r",|\s+[-–—]\s+")
_SUFFIX_RE = re.compile(r"\s+(?:office|hq|headquarters|campus)$", re.I)
# llm prose around a place: "description requires Boston", "sponsor location in Maryland".
_PROSE_RE = re.compile(r"^(?:sponsor location in|based in|located in|location:)\s*", re.I)
_LOWER_WORDS_RE = re.compile(r"^(?:[a-z]\S*(?:\s+|$))+")
_PLACEHOLDER_RE = re.compile(
    r"^(?:\d+|multiple|various|several|many|any|all)\s+locations?$|^(?:anywhere|worldwide)$",
    re.I,
)


def _is_code(word: str) -> bool:
    return word.isupper() and (word in _US_STATES or word in _ISO2 or word in _ISO3)


def _known_whole(text: str) -> bool:
    k = _key(text)
    return (
        k in _STATE_NAMES
        or k in _COUNTRY_NAMES
        or k in _FOREIGN_REGIONS
        or k in _FOREIGN_CITIES
        or k in _US_CITIES
        or k in _AREAS
    )


def _peel(text: str, state: str = "") -> list[str]:
    """Split a comma-free component like "MA USA" or "Jersey City New Jersey United States"
    into its city/state/country parts by peeling known names off the ends. state is the US
    state written beside the component, if any: a different state's or a foreign country's name
    before it is the end of a town's name ("Port Washington, NY")."""
    if _known_whole(text):
        return [text]
    words = text.split()
    head: list[str] = []
    while len(words) > 1 and _is_code(words[0]):
        head.append(words.pop(0))
    state = next((w for w in head if w in _US_STATES), state)
    tail: list[str] = []
    used: set[str] = set()  # at most one country, then one state/province, from the end
    peeled = True
    while peeled and _key(" ".join(words)) not in _TOWNS:
        peeled = False
        for n in (4, 3, 2, 1):
            if len(words) <= n:
                continue
            end = " ".join(words[-n:])
            kind = _tail_kind(end)
            if kind and kind not in used and (len(end) > 3 or n == 1):
                if _ends_town(" ".join(words[:-n]), end, state):
                    break
                used.add(kind)
                tail.insert(0, end)
                words = words[:-n]
                if kind == "region":
                    state = state_code(end) or state
                peeled = True
                break
    return head + ([" ".join(words)] if words else []) + tail


def _ends_town(rest: str, end: str, state: str) -> bool:
    """Whether end, a state or country name after rest, belongs to the name of a town in state
    rather than saying where rest is."""
    if not state or _is_code(end):
        return False
    k = _key(end)
    place = _STATE_NAMES.get(k) or _COUNTRY_NAMES.get(k) or _FOREIGN_REGIONS.get(k)
    # "Burlington Massachusetts, MA" repeats the state; in "Toronto Canada, CA" the state code
    # is the country's own.
    if place in ("US", state):
        return False
    # "Boston Massachusetts, New York" lists a well-known city and another place.
    return place not in (_US_CITIES.get(_key(rest)), _FOREIGN_CITIES.get(_key(rest)))


def _tail_kind(end: str) -> str | None:
    if _is_code(end):
        return "region" if end in _US_STATES else "country"
    if len(end) <= 3:
        return None
    k = _key(end)
    if k in _COUNTRY_NAMES:
        return "country"
    if k in _STATE_NAMES or k in _FOREIGN_REGIONS:
        return "region"
    return None


def _components(body: str) -> list[str]:
    comps: list[str] = []
    for comp in _COMPONENT_SPLIT_RE.split(body):
        comp = comp.strip()
        if not comp:
            continue
        pieces = [comp]
        if "-" in comp:
            parts = [p.strip() for p in comp.split("-")]
            if any(_is_code(p) or _key(p) in _COUNTRY_NAMES for p in parts):
                pieces = [p for p in parts if p]
        for piece in pieces:
            piece = _LOWER_WORDS_RE.sub("", _PROSE_RE.sub("", piece))
            piece = _SUFFIX_RE.sub("", piece).strip()
            if piece:
                comps.append(piece)
    return [part for i, comp in enumerate(comps) for part in _peel(comp, _state_beside(comps, i))]


def _state_beside(comps: list[str], i: int) -> str:
    """The US state written right after comps[i] ("Fort Washington, PA"), else the one leading
    up to it ("US, PA, Fort Washington"), else ""."""
    if i + 1 < len(comps):
        after = [part for comp in comps[i + 1 : i + 3] for part in _peel(comp)]
        # "New York" before another state is the city, the next place in a list.
        if _is_us_state(after[0]) and not (
            after[0] not in _US_STATES and len(after) > 1 and _is_us_state(after[1])
        ):
            return state_code(after[0]) or ""
    before = comps[:i]
    if all(_is_us_state(c) or _is_code(c) or _key(c) in _COUNTRY_NAMES for c in before):
        return next((state_code(c) or "" for c in reversed(before) if _is_us_state(c)), "")
    return ""


def _is_us_state(comp: str) -> bool:
    return comp in _US_STATES or _key(comp) in _STATE_NAMES


def _country_town(comps: list[str], i: int) -> bool:
    """A foreign country name followed directly by a US state is a US town ("Norway, ME",
    "Poland, Maine"), unless the state code is that country's own code ("Canada, CA")."""
    comp = comps[i]
    iso = _COUNTRY_NAMES.get(_key(comp))
    if not iso or iso == "US" or (comp.isupper() and len(comp) <= 3) or i + 1 >= len(comps):
        return False
    state = comps[i + 1]
    return _is_us_state(state) and state != iso


def _state_after_town(comps: list[str], i: int, cities: list[str]) -> bool:
    """Whether comps[i], a name that is both a well-known city and a state ("New York"), is the
    state of the town right before it ("Albany, New York") rather than another city in a list
    ("Boston, New York"). cities are the ones found before it."""
    if _key(comps[i]) not in _STATE_NAMES or len(cities) != 1 or comps[i - 1] != cities[0]:
        return False
    others = comps[: i - 1] + comps[i + 1 :]
    if _key(cities[0]) in _FOREIGN_CITIES and others and all(_is_us(c) for c in others):
        return True  # "Rome, New York, USA": only the US is named, so not the foreign city
    return not any(_well_known_city(c) for c in cities + comps[i + 1 :]) and not any(
        _is_us_state(c) for c in comps[i + 1 :]
    )


def _state_before_town(comps: list[str], i: int) -> bool:
    """Whether comps[i], a name that is both a well-known city and a state ("New York"), is the
    state of the one town right after it, with only the US before it ("US, New York, Albany").
    A street address or anything the tables know ("US, New York, Boston") isn't such a town."""
    if _key(comps[i]) not in _STATE_NAMES or i == 0 or not all(_is_us(c) for c in comps[:i]):
        return False
    after = [c for c in comps[i + 1 :] if not _is_us(c)]
    if len(after) != 1 or after[0] != comps[i + 1]:
        return False
    town = after[0]
    return not (
        _known_whole(town)
        or (town.isupper() and len(town) <= 3)
        or any(ch.isdigit() for ch in town)
    )


def _is_us(comp: str) -> bool:
    return _COUNTRY_NAMES.get(_key(comp)) == "US"


def _well_known_city(comp: str) -> bool:
    return _key(comp) in _US_CITIES or _key(comp) in _FOREIGN_CITIES


def _resolve(comps: list[str]) -> tuple[str, str, str]:
    """(city, region, country) from the components of one place, in any order."""
    countries: list[str] = []
    states: list[tuple[str, bool, int]] = []  # (code, written as a full name, position)
    fregions: list[tuple[str, str]] = []  # (name, iso)
    areas: list[str] = []
    cities: list[str] = []
    for i, comp in enumerate(comps):
        k = _key(comp)
        if _country_town(comps, i):
            cities.append(comp)
        elif k in _COUNTRY_NAMES and not comp.isupper():
            countries.append(_COUNTRY_NAMES[k])
        elif _well_known_city(comp) and not (
            _state_after_town(comps, i, cities) or _state_before_town(comps, i)
        ):
            cities.append(comp)
        elif comp in _US_STATES:
            states.append((comp, False, i))
        elif k in _STATE_NAMES:
            states.append((_STATE_NAMES[k], True, i))
        elif comp.isupper() and comp in _ISO3:
            countries.append(_ISO3[comp])
        elif comp.isupper() and comp in _ISO2:
            countries.append("GB" if comp == "UK" else comp)
        elif k in _COUNTRY_NAMES and len(comp) > 3:
            countries.append(_COUNTRY_NAMES[k])
        elif k in _FOREIGN_REGIONS and (comp in _REGION_CODES or not comp.isupper()):
            fregions.append((comp, _FOREIGN_REGIONS[k]))
        elif k in _AREAS:
            areas.append(_AREAS[k][0])
        elif not (comp.isupper() and len(comp) <= 3):
            cities.append(comp)

    city_iso = next((_FOREIGN_CITIES[_key(c)] for c in cities if _key(c) in _FOREIGN_CITIES), "")
    # "Toronto, CA" / "Munich, DE": a well-known foreign city followed by its own country code,
    # which happens to be a US state code too, is that country.
    if city_iso and not countries and len(states) == 1 and states[0][0] == city_iso:
        if not states[0][1]:
            countries.append(states.pop(0)[0])
    foreign = any(c != "US" for c in countries) or bool(fregions) or bool(city_iso)
    # Workday "IN-KA-BENGALURU" / "CA-Ontario-Toronto": a leading code that is both a state
    # and a country is the country when the rest of the place is foreign.
    if states and states[0][2] == 0 and not states[0][1] and states[0][0] in _ISO2:
        if foreign and "US" not in countries:
            countries.insert(0, states.pop(0)[0])
    # "New York, NY" / "Washington, DC": the first full state name is really the city.
    if not cities and len(states) >= 2 and states[0][1]:
        cities.append(_US_STATES[states.pop(0)[0]])
    # "Ontario, CA" is Ontario, California.
    if not cities and fregions and states:
        cities.append(fregions.pop(0)[0])

    city = cities[0] if cities else ""
    country = countries[0] if countries else ""
    region = ""
    if states and country in ("", "US"):
        region, country = states[0][0], "US"
    elif fregions and country in ("", fregions[0][1]):
        region, country = fregions[0]
    elif areas and not country:
        region = areas[0]
    k = _key(city)
    if city and not country:
        if k in _FOREIGN_CITIES:
            country = _FOREIGN_CITIES[k]
        elif k in _US_CITIES:
            region, country = _US_CITIES[k], "US"
    elif city and country == "US" and not region and k in _US_CITIES:
        region = _US_CITIES[k]
    return city, region, country


_PAREN_RE = re.compile(r"\(([^()]*)\)")
_REMOTE = r"remote(?:[- ](?:friendly|first|only|eligible|optional))?\b"
_REMOTE_RE = re.compile(rf"\b(?:fully[- ])?{_REMOTE}", re.I)
_HYBRID_RE = re.compile(r"\bhybrid\b", re.I)
# "Non-Remote" and "Not remote" are on site. A bare "no" isn't read so: "Oslo, NO - Remote".
_ONSITE_RE = re.compile(rf"\b(?:on[- ]?site\b|in[- ]office\b|no[nt][-–—\s]*{_REMOTE})", re.I)
# onsite comes first, so the "remote" in "Non-Remote" is gone before the remote marker is sought.
_MARKERS = (("onsite", _ONSITE_RE), ("remote", _REMOTE_RE), ("hybrid", _HYBRID_RE))
_DC_RE = re.compile(r"\bD\.\s?C\b\.?")
_ONLY_RE = re.compile(r"\s+only$", re.I)  # "Remote (UK only)"


def _strip_markers(text: str, marks: set[str]) -> str:
    """text without its remote/hybrid/onsite markers, adding each one found to marks."""
    for name, pattern in _MARKERS:
        if pattern.search(text):
            marks.add(name)
            text = pattern.sub(" ", text)
    return text


def _parse_part(text: str) -> list[Place]:
    """One place (or several, for "Remote (MA, NH, ME)") from a part with no separators."""
    raw = text.strip()
    marks: set[str] = set()
    extra: list[str] = []  # place words found inside parentheses
    states: list[str] = []  # "(MA, NH, ME)": a list of states only

    def paren(m: re.Match[str]) -> str:
        nonlocal states
        inner = _strip_markers(m.group(1), marks)
        pieces = [_ONLY_RE.sub("", p).strip() for p in inner.split(",") if p.strip()]
        if pieces and all(p in _US_STATES for p in pieces):
            states = pieces
        else:
            extra.extend(p for p in pieces if _known_whole(p) and _key(p) not in _US_CITIES)
        return " "

    body = _strip_markers(_PAREN_RE.sub(paren, _DC_RE.sub("DC", raw)), marks)
    flags = {name: name in marks for name, _ in _MARKERS}
    if _PLACEHOLDER_RE.match(body.strip()):  # Workday "2 Locations": nothing known
        return [Place(raw, **flags)]
    city, region, country = _resolve(_components(body) + extra)
    if states and not city and not region and country in ("", "US"):
        return [Place(raw, "", st, "US", **flags) for st in states]
    return [Place(raw, city, region, country, **flags)]


_SEGMENT_SPLIT_RE = re.compile(r"\s*[;|/]\s*")
_OR_SPLIT_RE = re.compile(r",?\s+(?:or|and)\s+")  # lowercase only: "Portland, OR" is Oregon
_ADDRESS_RE = re.compile(r"\s*~[^;|]*")  # Oracle "CITY ~ 1000 Blvd Marie-Victorin ~ BLDG"


def _parse_alternatives(segment: str) -> list[Place]:
    """Alternatives joined by " or "/" and". A bare city takes the state/country of the last
    one ("Taipei or Hsinchu, Taiwan"), and a workplace marker on any applies to all."""
    groups = [_parse_part(p) for p in _OR_SPLIT_RE.split(segment) if p.strip()]
    if len(groups) < 2:
        return groups[0] if groups else []
    last = groups[-1][-1]
    places: list[Place] = []
    for group in groups[:-1]:
        for p in group:
            # Only a city takes them: "Remote or New York, NY" is not remote only in NY.
            if p.city and not p.country and not p.region:
                p = replace(p, region=last.region, country=last.country)
            elif p.city and not p.country:
                p = replace(p, country=last.country)
            places.append(p)
    places += groups[-1]
    flags = {name: any(getattr(p, name) for p in places) for name, _ in _MARKERS}
    # Only an alternative with no marker of its own takes the others' marker, so
    # "Boston, MA (hybrid) or remote" keeps a remote alternative.
    return [p if p.remote or p.hybrid or p.onsite else replace(p, **flags) for p in places]


def parse(text: str) -> list[Place]:
    """Every place in one location string, split on ; | / and " or ". A string with nothing
    recognisable gives one Place with only raw set."""
    return list(_parse(text or ""))


@lru_cache(maxsize=4096)
def _parse(text: str) -> tuple[Place, ...]:
    """parse(), kept: the job table reads the same strings again on every load."""
    text = " ".join(text.split())
    # Keep separators inside parentheses from splitting: "Boston (Remote/Hybrid)".
    text = _PAREN_RE.sub(lambda m: "(" + re.sub(r"[;|/]", ",", m.group(1)) + ")", text)
    text = _ADDRESS_RE.sub("", text)
    places: list[Place] = []
    for segment in _SEGMENT_SPLIT_RE.split(text):
        if segment.strip():
            places += _parse_alternatives(segment)
    # An llm note like "...; hybrid, with remote work considered" covers every place listed,
    # except one already marked remote on its own.
    if any(p.hybrid and not p.city and not p.region for p in places):
        places = [p if p.remote else replace(p, hybrid=True) for p in places]
    return tuple(places) or (Place(text),)


# ---------------------------------------------------------------------------------------------
# Judging


@dataclass(frozen=True)
class Verdict:
    """How a job's locations fit the prefs. bucket is "remote", "tier:<name>",
    "tier:<name>:onsite" (a hybrid-only tier, onsite), "unknown", "other" or "dropped"; sort is
    lower-is-better; reason says why it was dropped, or labels the winning place; best is the
    location string (one of those passed in) that earned the verdict."""

    bucket: str
    sort: int
    keep: bool
    reason: str
    best: str


# Town names shared by several well-known places: a bare one never matches a commute tier.
_AMBIGUOUS = frozenset(
    _key(name)
    for name in [
        "Portland", "Manchester", "Cambridge", "Burlington", "Bedford", "Andover", "Dover",
        "Durham", "Exeter", "York", "Lexington", "Concord", "Salem", "Quincy", "Washington",
        "Rochester", "Hampton", "Wilmington", "Somerville", "Lawrence", "Westbrook", "Sanford",
        "Scarborough", "Chelmsford", "Haverhill", "Springfield", "Arlington", "Newport",
        "Worcester", "Medford", "Hudson", "Franklin", "Milford", "Windham", "Kingston", "Hanover",
        "Lebanon", "Richmond", "Newington", "Berwick", "Bath", "Brunswick", "Auburn", "Lincoln",
        "Columbia", "Georgetown", "Greenville", "Jackson", "Madison", "Clinton", "Marlborough",
        "Waterloo", "Vancouver", "Melbourne", "Dublin", "Perth", "Port Washington",
        "Fort Washington", "North Wales",
    ]
)  # fmt: skip
_NORTH_AMERICA = frozenset({"US", "CA", "MX"})


def _outside(p: Place, allowed: frozenset[str]) -> bool:
    """Positive evidence that p is outside the allowed countries (empty means anywhere)."""
    if not allowed:
        return False
    if p.country:
        return p.country not in allowed
    area = _AREAS.get(_key(p.region))
    return area is not None and not area[1] and allowed <= _NORTH_AMERICA


class _Scale:
    """The prefs commute table indexed for lookups, plus the sort value of every bucket:
    remote, plain tiers, hybrid-only tiers when hybrid, unknown, hybrid-only tiers onsite,
    other, dropped. Shared between judge() calls (_scale), so nothing changes it once built."""

    def __init__(self, prefs: Prefs) -> None:
        self.prefs = prefs
        self.exact: dict[tuple[str, str], tuple[str, str]] = {}  # (city, state) -> tier, label
        self.bare: dict[str, set[tuple[str, str]]] = {}  # city -> {(tier, label)}
        states: set[str] = set()
        for tier, entries in prefs.commute:
            for entry in entries:
                p = parse(entry)[0]
                k = _key(p.city)
                if not k:
                    continue
                label = f"{p.city}, {p.region}" if p.region else p.city
                self.exact.setdefault((k, p.region), (tier, label))
                self.bare.setdefault(k, set()).add((tier, label))
                if p.region:
                    states.add(p.region)
        self.states = frozenset(states)
        tiers = [name for name, _ in prefs.commute]
        self.normal = [t for t in tiers if t not in prefs.hybrid_only]
        self.hybrid = [t for t in tiers if t in prefs.hybrid_only]
        self.unknown = 1 + len(tiers)
        self.other = self.unknown + 1 + len(self.hybrid)
        self.dropped = self.other + 1

    def tier_of(self, p: Place) -> tuple[str, str] | None:
        """(tier, label) when p is commutable. Needs city + state, unless the bare city name
        is unambiguous and appears once in the table."""
        k = _key(p.city)
        if not k or p.country not in ("", "US"):
            return None
        if p.region:
            return self.exact.get((k, p.region)) or self.exact.get((k, ""))
        hits = self.bare.get(k, set())
        if k in _AMBIGUOUS or len(hits) != 1:
            return None
        return next(iter(hits))

    def assess(self, p: Place) -> tuple[int, str, str] | tuple[None, str, str]:
        """(sort, bucket, label) for a place that keeps the job, or (None, kind, state) for
        one with positive evidence against it (kind: "state" | "remote" | "country")."""
        prefs = self.prefs
        if p.remote and not p.hybrid:
            limited = p.region in _US_STATES and not p.city  # "Remote, CT"
            if limited and self.states and p.region not in self.states:
                return None, "state", p.region
            if _outside(p, prefs.remote_from):
                return None, "remote", ""
            if _outside(p, prefs.filter_countries):
                return None, "country", ""
            where = p.region or p.country
            return 0, "remote", f"remote ({where})" if where else "remote"
        hit = self.tier_of(p)
        if hit:
            tier, label = hit
            if tier in self.normal:
                return 1 + self.normal.index(tier), f"tier:{tier}", f"{label} ({tier})"
            if p.hybrid:
                sort = 1 + len(self.normal) + self.hybrid.index(tier)
                return sort, f"tier:{tier}", f"{label} ({tier})"
            sort = self.unknown + 1 + self.hybrid.index(tier)
            return sort, f"tier:{tier}:onsite", f"{label} ({tier}, onsite)"
        if _outside(p, prefs.filter_countries):
            return None, "country", ""
        if p.country or p.region:
            return self.other, "other", ""
        return self.unknown, "unknown", ""


@lru_cache(maxsize=32)
def _scale(prefs: Prefs) -> _Scale:
    """The prefs' _Scale, kept: indexing a commute table of a hundred towns takes milliseconds,
    and ranking a job table judges every job several times."""
    return _Scale(prefs)


def _workplaces(p: Place, mode: str) -> set[str]:
    """The ways of working a place is known to offer: the structured mode, else its text's
    remote/hybrid/onsite markers (none: unknown). Hybrid work is partly onsite, so a hybrid
    mark outranks an onsite one."""
    if mode:
        return {mode}
    onsite = p.onsite and not p.hybrid
    return {w for w, on in (("remote", p.remote), ("hybrid", p.hybrid), ("onsite", onsite)) if on}


def _drop_reason(prefs: Prefs, excluded: list[tuple[str, str]]) -> str:
    kinds = {kind for kind, _ in excluded}
    if kinds == {"workplace"}:
        found = {w for _, label in excluded for w in label.split()}
        have = " or ".join(w for w in WORKPLACES if w in found)
        return f"{have}, not " + " or ".join(w for w in WORKPLACES if w in prefs.workplace)
    excluded = [e for e in excluded if e[0] != "workplace"]
    kinds -= {"workplace"}
    if kinds == {"state"}:
        return "remote only in " + ", ".join(sorted({state for _, state in excluded}))
    if "country" not in kinds:
        return "remote only outside " + ", ".join(sorted(prefs.remote_from))
    return "no location in " + ", ".join(sorted(prefs.filter_countries))


def judge(
    locations: list[str],
    prefs: Prefs,
    workplace: str = "",
    countries: tuple[str, ...] = (),
) -> Verdict:
    """The best verdict across every place in locations (primary + extras).

    workplace ("remote" | "hybrid" | "onsite" | "") and countries (ISO2) come from structured
    API fields and beat what the text says. A job is dropped only when every place has positive
    evidence against it, its known workplace not among prefs.workplace included; an unknown
    place always keeps it.
    """
    scale = _scale(prefs)
    mode = workplace_key(workplace or "")
    codes = frozenset(c.strip().upper() for c in countries if c and c.strip())
    fill = ""  # country for places the text leaves unplaced
    if len(codes) == 1:
        fill = next(iter(codes))
    elif codes and prefs.filter_countries and not codes & prefs.filter_countries:
        fill = min(codes)  # every structured country is outside the filter

    locations = list(locations) or [""]
    best: tuple[int, int, str, str, str] | None = None  # (sort, order, bucket, label, location)
    excluded: list[tuple[str, str]] = []
    order = 0
    for loc in locations:
        for p in parse(loc):
            if mode:
                p = replace(p, **{name: mode == name for name, _ in _MARKERS})
            if fill and not p.country:
                p = replace(p, country=fill)
            offered = _workplaces(p, mode)
            if prefs.workplace and offered and not offered & prefs.workplace:
                excluded.append(("workplace", " ".join(sorted(offered))))
                order += 1
                continue
            sort, bucket, label = scale.assess(p)
            if sort is None:
                excluded.append((bucket, label))
            elif best is None or (sort, order) < best[:2]:
                best = (sort, order, bucket, label, loc)
            order += 1

    if best is not None:
        sort, _, bucket, label, loc = best
        return Verdict(bucket, sort, True, label, loc)
    return Verdict("dropped", scale.dropped, False, _drop_reason(prefs, excluded), locations[0])
