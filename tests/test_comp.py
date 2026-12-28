from dataclasses import replace

import pytest

from job_pipeline.comp import Pay, choose, from_ashby, from_greenhouse, from_lever, parse_pay
from job_pipeline.http import html_to_text


@pytest.mark.parametrize(
    "pay,annual_min,annual_max",
    [
        (Pay(120_000, 150_000), 120_000, 150_000),
        (Pay(55, 70, interval="hour"), 55 * 2080, 70 * 2080),
        (Pay(8_000, 10_000, interval="month"), 96_000, 120_000),
    ],
)
def test_pay_annualises_hourly_and_monthly(pay, annual_min, annual_max):
    assert pay.annual_min == annual_min
    assert pay.annual_max == annual_max


def test_pay_round_trips_through_dict():
    pay = Pay(
        126_200, 264_100, currency="USD", basis="structured", has_equity=True, location="Austin"
    )
    d = pay.to_dict()
    assert d == {
        "min": 126_200,
        "max": 264_100,
        "currency": "USD",
        "interval": "year",
        "basis": "structured",
        "has_equity": True,
        "location": "Austin",
    }
    assert Pay.from_dict(d) == pay


def test_pay_from_dict_fills_defaults_and_ignores_unknown_keys():
    assert Pay.from_dict({"min": "100000", "max": 150000, "raw": "x"}) == Pay(100_000, 150_000)


def ranges(text: str) -> list[tuple]:
    return [(p.min, p.max, p.currency, p.interval) for p in parse_pay(text)]


@pytest.mark.parametrize(
    "text,expected",
    [
        # Palantir (Lever additionalPlain)
        (
            "Salary: $135,000 - $200,000/year. Total compensation may also include Restricted "
            "Stock units, sign-on bonus and other potential incentives.",
            (135_000, 200_000, "USD", "year"),
        ),
        # Ashby tier summary, K suffix and an en dash
        ("Compensation: $207K – $285K • Offers Equity", (207_000, 285_000, "USD", "year")),
        ("Compensation: $165.4K – $228K", (165_400, 228_000, "USD", "year")),
        # NVIDIA (Workday): USD written without "$"
        (
            "The base salary range is 184,000 USD – 287,500 USD for Level 4.",
            (184_000, 287_500, "USD", "year"),
        ),
        # Oracle HCM
        (
            "Hiring Range in USD from: $126,200 to $264,100 per annum. May be eligible for "
            "bonus, equity, and compensation deferral programs.",
            (126_200, 264_100, "USD", "year"),
        ),
        ("The pay for this role is $55 - $70 per hour.", (55, 70, "USD", "hour")),
        ("Hourly wage: $60.58 – $108.17", (60.58, 108.17, "USD", "hour")),
        ("Pay: $8,000 - $10,000 per month", (8_000, 10_000, "USD", "month")),
        # SpaceX (Greenhouse text)
        (
            "Pay range:\nLevel 1: $85,000.00 - $115,000.00/per year",
            (85_000, 115_000, "USD", "year"),
        ),
        ("The salary range is between $120,000 and $150,000.", (120_000, 150_000, "USD", "year")),
        ("Base pay: $150-200K", (150_000, 200_000, "USD", "year")),
        ("Offered a base salary of $150,000 plus benefits.", (150_000, 150_000, "USD", "year")),
    ],
)
def test_parse_pay_formats(text, expected):
    assert ranges(text) == [expected]


@pytest.mark.parametrize(
    "text",
    [
        "We sell to companies with $250 - $1B revenue and help them grow their pay programs.",
        "Our customers range from $8-10M ARR startups to the Fortune 500.",
        "We manage $100 billion in AUM and pay competitively.",
        # Real descriptions from runs/2026-11-14
        "We're growing quickly and recently raised our $1.5B Series F "
        "https://www.baseten.co/blog/announcing-our-series-f/, led by Altimeter Capital, Con",
        "Every day, $5 trillion crosses through our network. We do business in 180+ count",
        "We've raised $781M in funding and our last valuation was $22",
        "It is trusted to help manage over $30 trillion in assets globally.",
        "We've raised $460M to date, with our most recent funding round valuing the company at $3B",
        "More than five million experts have joined our network, and we pay out over $5 million "
        "daily for their knowledge and expertise.",
        "Any Salary listed may not be fully reflective of every level.",
        # Funding amounts written out in full, near a pay keyword
        "Our base of investors has put $150,000,000 into the company. Salary is competitive.",
        "We raised $120,000 - $150,000 from angels; the salary is competitive.",
    ],
)
def test_parse_pay_rejects_non_pay_amounts(text):
    assert parse_pay(text) == []


def test_parse_pay_needs_a_pay_keyword_nearby():
    filler = "We build tools for engineers. " * 8
    assert parse_pay("Our grant program awards $50,000 - $80,000. " + filler) == []
    assert ranges("Salary range: $50,000 - $80,000") == [(50_000, 80_000, "USD", "year")]


@pytest.mark.parametrize(
    "text",
    [
        "The pay for this role is $5 - $10 per hour.",  # starts below $20k/yr
        "The salary is $12,000 per year.",  # below $20k/yr
    ],
)
def test_parse_pay_drops_implausibly_low_amounts(text):
    assert parse_pay(text) == []


def test_text_and_a_board_field_agree_on_hourly_pay_below_15_dollars():
    field = {"min": 13.5, "max": 18, "currency": "USD", "interval": "per-hour-wage"}
    [from_field] = from_lever(field)
    [from_text] = parse_pay("Pay range: $13.50 - $18.00 per hour")
    assert replace(from_text, basis="structured") == from_field


@pytest.mark.parametrize(
    "extra",
    [
        "$12 per hour shift differential.",
        "$10/hour weekend and holiday differential.",
        "$12.50/hr night premium.",
    ],
)
def test_parse_pay_ignores_hourly_shift_differentials(extra):
    assert ranges(f"Pay: $25 - $30 per hour. {extra}") == [(25, 30, "USD", "hour")]


def test_parse_pay_keeps_base_pay_that_comes_with_a_differential():
    text = "Shift differential available. Pay: $25 - $30 per hour plus night differential."
    assert ranges(text) == [(25, 30, "USD", "hour")]


@pytest.mark.parametrize(
    "text,expected",
    [
        (
            "This role has a base salary of $120,000 - $150,000. OTE of $200,000 - $250,000 with "
            "commission.",
            [(120_000, 150_000, "USD", "year")],
        ),
        (
            "Base pay of $143,200 - $243,400, plus equity and a sign-on bonus of $25,000.",
            [(143_200, 243_400, "USD", "year")],
        ),
        ("Target compensation: $180,000 - $220,000 OTE", []),
        ("This role is eligible for a $30,000 annual bonus. Pay is competitive.", []),
        (
            "Eligible for an annual bonus. The salary range for this role is $100,000 - $130,000.",
            [(100_000, 130_000, "USD", "year")],
        ),
    ],
)
def test_parse_pay_ignores_ote_commission_and_bonus_amounts(text, expected):
    assert ranges(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        # Real Northrop Grumman UK description from runs/2026-11-14
        (
            "Location: Cheltenham, UK\nSalary: \xa350,000 - \xa370,000\n"
            "Clearance Type: Eligible for SC",
            (50_000, 70_000, "GBP", "year"),
        ),
        ("Compensation: CA$215K – CA$295K • Offers Equity", (215_000, 295_000, "CAD", "year")),
        ("Base salary: C$120,000 - C$140,000", (120_000, 140_000, "CAD", "year")),
        ("Gehalt / salary: €70,000 - €90,000", (70_000, 90_000, "EUR", "year")),
        ("Salary range: 90,000 - 110,000 GBP per annum", (90_000, 110_000, "GBP", "year")),
        ("Salary: EUR 70,000 - 90,000", (70_000, 90_000, "EUR", "year")),
        (
            "Hiring Range in CAD from: $126,200 to $164,100 per annum.",
            (126_200, 164_100, "CAD", "year"),
        ),
    ],
)
def test_parse_pay_keeps_non_usd_currencies(text, expected):
    assert ranges(text) == ([expected] if expected else [])


def labelled(text: str) -> list[tuple]:
    return [(p.location, p.min, p.max) for p in parse_pay(text)]


def test_parse_pay_captures_amazon_location_labels():
    text = (
        "The base pay for this position ranges from $143,700/year in our lowest geographic "
        "market up to $194,400/year in our highest geographic market.\n"
        "USA, NY, New York - 158,100.00 - 213,800.00 USD annually\n"
        "USA, WA, SEATTLE - 143,700.00 - 194,400.00 USD annually"
    )
    assert labelled(text)[-2:] == [
        ("USA, NY, New York", 158_100, 213_800),
        ("USA, WA, SEATTLE", 143_700, 194_400),
    ]


def test_parse_pay_location_labels_on_one_line():
    text = (
        "Pay: USA, NY, New York - 158,100.00 - 213,800.00 USD annually / "
        "USA, WA, SEATTLE - 143,700.00 - 194,400.00 USD annually"
    )
    assert labelled(text) == [
        ("USA, NY, New York", 158_100, 213_800),
        ("USA, WA, SEATTLE", 143_700, 194_400),
    ]


@pytest.mark.parametrize(
    "text,expected",
    [
        # JPMC flex field and Capital One per-city lines
        (
            "Base Pay/Salary\nPalo Alto,CA $171,000.00-$260,000.00",
            [("Palo Alto,CA", 171_000, 260_000)],
        ),
        (
            "Salary ranges:\nNew York, NY: $158,600 - $181,000 for Associate\n"
            "Remote (Regardless of Location): $134,500 - $153,500 for Associate",
            [
                ("New York, NY", 158_600, 181_000),
                ("Remote (Regardless of Location)", 134_500, 153_500),
            ],
        ),
        # Levels and zones are not locations
        (
            "Pay range:\nLevel 1: $85,000.00 - $115,000.00/per year\n"
            "Level 2: $100,000.00 - $135,000.00/per year",
            [("", 85_000, 115_000), ("", 100_000, 135_000)],
        ),
        ("Zone 1 Pay Range\n$190,800 - $267,100 USD", [("", 190_800, 267_100)]),
        ("Zone 2 - $150,000 - $200,000 base salary", [("", 150_000, 200_000)]),
        (
            "The base salary range is 184,000 USD – 287,500 USD for Level 4; and 224,000 USD "
            "– 356,500 USD for Level 5.",
            [("", 184_000, 287_500), ("", 224_000, 356_500)],
        ),
    ],
)
def test_parse_pay_multiple_ranges_and_labels(text, expected):
    assert labelled(text) == expected


def test_parse_pay_deduplicates_repeated_ranges():
    text = "Salary: $120,000 - $150,000. Again, the salary is $120,000 - $150,000."
    assert ranges(text) == [(120_000, 150_000, "USD", "year")]


@pytest.mark.parametrize(
    "text,equity",
    [
        ("Compensation: $207K – $285K • Offers Equity", True),
        (
            "184,000 USD – 287,500 USD base salary. You will also be eligible for equity and "
            "benefits.",
            True,
        ),
        ("Salary: $135,000 - $200,000/year, may also include Restricted Stock units", True),
        ("Base pay $120,000 - $140,000 plus stock options.", True),
        ("Base pay $120,000 - $140,000 plus RSUs.", True),
        ("Base pay $120,000 - $140,000.", False),
        (
            "Base pay $120,000 - $140,000. We are committed to diversity, equity and inclusion.",
            False,
        ),
        ("Base pay $120,000 - $140,000. Read about Diversity, Equity & Inclusion here.", False),
    ],
)
def test_parse_pay_flags_equity_near_pay(text, equity):
    [pay] = parse_pay(text)
    assert pay.has_equity is equity


def test_parse_pay_equity_far_from_pay_is_ignored():
    text = "Equity is one of our values. " + "We ship fast. " * 40 + "Salary: $120,000 - $140,000"
    [pay] = parse_pay(text)
    assert not pay.has_equity
    assert pay.basis == "text"


def _component(kind, lo=None, hi=None, interval="1 YEAR", currency="USD"):
    return {
        "id": "x",
        "summary": "",
        "compensationType": kind,
        "interval": interval,
        "currencyCode": currency,
        "minValue": lo,
        "maxValue": hi,
    }


# Trimmed from a real Ashby posting-api response (includeCompensation=true).
ASHBY_TIERS = {
    "compensationTierSummary": "$165.4K – $285K • Offers Equity • Multiple Ranges",
    "compensationTiers": [
        {
            "tierSummary": "$207K – $285K • Offers Equity",
            "title": "San Francisco, Seattle or New York",
            "components": [
                _component("EquityCashValue"),
                _component("Salary", 207000, 285000),
            ],
        },
        {
            "tierSummary": "$165.4K – $228K",
            "title": "Zone B",
            "components": [_component("Salary", 165400, 228000)],
        },
    ],
    "summaryComponents": [
        _component("EquityCashValue"),
        _component("Salary", 165400, 285000),
    ],
}


def test_from_ashby_reads_each_tier_with_its_label():
    assert from_ashby(ASHBY_TIERS) == [
        Pay(207_000, 285_000, basis="structured", has_equity=True,
            location="San Francisco, Seattle or New York"),
        Pay(165_400, 228_000, basis="structured", location="Zone B"),
    ]  # fmt: skip


def test_from_ashby_hourly_and_non_usd_and_commission():
    comp = {
        "compensationTiers": [
            {
                "title": "Canada",
                "components": [_component("Salary", 215000, 295000, currency="CAD")],
            },
            {
                "title": None,
                "components": [
                    _component("Commission", 50000, 80000),
                    _component("Salary", 60.58, 108.17, interval="1 HOUR"),
                    _component("EquityPercentage", 0.1, 0.2),
                ],
            },
        ]
    }
    assert from_ashby(comp) == [
        Pay(215_000, 295_000, currency="CAD", basis="structured", location="Canada"),
        Pay(60.58, 108.17, interval="hour", basis="structured", has_equity=True),
    ]


def test_from_ashby_falls_back_to_summary_components():
    comp = {
        "compensationTiers": [],
        "summaryComponents": [
            {"compensationType": "EquityCashValue", "minValue": None, "maxValue": None,
             "interval": "1 YEAR"},
            {"compensationType": "Salary", "minValue": 126000, "maxValue": 234000,
             "currencyCode": "USD", "interval": "1 YEAR"},
        ],
    }  # fmt: skip
    assert from_ashby(comp) == [Pay(126_000, 234_000, basis="structured", has_equity=True)]


@pytest.mark.parametrize(
    "comp",
    [
        None,
        {},
        {"compensationTiers": [{"components": [_component("Salary")]}]},  # no numbers
        {"compensationTiers": [{"components": [_component("Salary", 1, 2, "1 WEEK")]}]},
    ],
)
def test_from_ashby_ignores_missing_or_unusable_data(comp):
    assert from_ashby(comp) == []


def test_from_ashby_one_sided_value():
    comp = {"compensationTiers": [{"components": [_component("Salary", None, 150000)]}]}
    assert from_ashby(comp) == [Pay(150_000, 150_000, basis="structured")]


def test_from_greenhouse_pay_input_ranges():
    ranges_ = [
        {"min_cents": 19080000, "max_cents": 26710000, "currency_type": "USD",
         "title": "Zone 1 Pay Range", "blurb": "", "description": ""},
        {"min_cents": 17170000, "max_cents": 24040000, "currency_type": "USD",
         "title": "Zone 2 Pay Range"},
        {"min_cents": 4000, "max_cents": 5500, "currency_type": "USD", "title": "Hourly"},
        {"min_cents": 15000000, "max_cents": 20000000, "currency_type": "CAD", "title": ""},
    ]  # fmt: skip
    assert from_greenhouse(ranges_) == [
        Pay(190_800, 267_100, basis="structured", location="Zone 1"),
        Pay(171_700, 240_400, basis="structured", location="Zone 2"),
        Pay(40, 55, interval="hour", basis="structured"),
        Pay(150_000, 200_000, currency="CAD", basis="structured"),
    ]


@pytest.mark.parametrize("ranges_", [None, [], [{"title": "x"}], [{"min_cents": None}]])
def test_from_greenhouse_ignores_empty_input(ranges_):
    assert from_greenhouse(ranges_) == []


@pytest.mark.parametrize(
    "salary,expected",
    [
        (
            {"min": 126000, "max": 234000, "currency": "USD", "interval": "per-year-salary"},
            [Pay(126_000, 234_000, basis="structured")],
        ),
        (
            {"min": 55, "max": 70, "currency": "USD", "interval": "per-hour-wage"},
            [Pay(55, 70, interval="hour", basis="structured")],
        ),
        (
            {"min": 9000, "max": 11000, "currency": "GBP", "interval": "per-month-salary"},
            [Pay(9_000, 11_000, currency="GBP", interval="month", basis="structured")],
        ),
        ({"min": 1000, "max": 2000, "currency": "USD", "interval": "one-time"}, []),
        ({"min": None, "max": None, "currency": "USD", "interval": "per-year-salary"}, []),
        (None, []),
        ({}, []),
    ],
)
def test_from_lever_salary_range(salary, expected):
    assert from_lever(salary) == expected


AMAZON = [
    Pay(158_100, 213_800, location="USA, NY, New York"),
    Pay(143_700, 194_400, location="USA, WA, SEATTLE"),
    Pay(136_000, 184_000, location="USA, VA, Arlington"),
]


@pytest.mark.parametrize("pays", [[], [Pay(100_000, 150_000, currency="CAD")]])
def test_choose_returns_none_without_a_usd_range(pays):
    assert choose(pays) is None


def test_choose_ignores_non_usd_even_when_lower():
    pays = [Pay(90_000, 100_000, currency="GBP"), Pay(150_000, 180_000)]
    assert choose(pays) == Pay(150_000, 180_000)


def test_choose_lowest_annual_min_without_locations():
    assert choose(AMAZON) == AMAZON[2]
    # Levels (SpaceX/NVIDIA): lowest band; hourly compared annualised (60 * 2080 = 124,800)
    pays = [Pay(130_000, 150_000), Pay(60, 80, interval="hour"), Pay(140_000, 160_000)]
    assert choose(pays) == Pay(60, 80, interval="hour")


@pytest.mark.parametrize(
    "locations,expected",
    [
        (["Seattle, WA"], AMAZON[1]),
        (["New York, NY, USA", "Seattle, WA"], AMAZON[0]),  # best-first order wins
        (["Boston, MA", "Seattle, WA"], AMAZON[1]),  # first location with a labelled range
        (["York, PA"], AMAZON[2]),  # "York" is not "New York": fall back to lowest
        (["US, VA, Arlington"], AMAZON[2]),
        (["Remote - US"], AMAZON[2]),
    ],
)
def test_choose_prefers_range_for_ranked_location(locations, expected):
    assert choose(AMAZON, locations) == expected


@pytest.mark.parametrize(
    "location,label",
    [
        ("New York City (Remote)", "San Francisco, Seattle or New York"),
        ("Seattle, WA", "San Francisco, Seattle or New York"),
        ("Palo Alto, CA", "Palo Alto,CA"),
        ("Remote - US", "Remote (Regardless of Location)"),
        ("San Francisco Bay Area", "San Francisco & New York"),
    ],
)
def test_choose_matches_location_labels(location, label):
    pays = [Pay(100_000, 120_000, location="Zone B"), Pay(180_000, 200_000, location=label)]
    assert choose(pays, [location]).location == label


def test_choose_has_equity_if_any_range_offers_it():
    pays = [Pay(100_000, 120_000), Pay(150_000, 180_000, currency="CAD", has_equity=True)]
    assert choose(pays) == Pay(100_000, 120_000, has_equity=True)
    assert choose(pays).has_equity


@pytest.mark.parametrize(
    "text,expected",
    [
        # Greenhouse (Anthropic) content after HTML is stripped: double spaces, em dash
        (
            "The annual compensation range for this role is listed below.\xa0\n\n For sales "
            'roles, the range provided is the role’s On Target Earnings ("OTE") range.\n\n'
            " Annual Salary:\n  $190,000  —  $230,000 USD \n",
            [(190_000, 230_000, "USD", "year")],
        ),
        # Workday
        (
            "The projected compensation range for this position is $99,000.00 to $225,000.00 "
            "(annualized USD).",
            [(99_000, 225_000, "USD", "year")],
        ),
        # A fellowship's weekly stipend is its pay; its compute budget is not
        (
            "Weekly stipend of 4,615 USD / 3,440 GBP / 6,470 CAD / 4,110 EUR + benefits\n"
            "Funding for compute (~$15k/month) and other research expenses",
            [(4_615, 4_615, "USD", "week")],
        ),
    ],
)
def test_parse_pay_real_posting_phrasings(text, expected):
    assert ranges(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        # Bonus, equity and stipend amounts written after the number are not base pay
        (
            "Salary: $120,000 - $150,000, plus a $30,000 signing bonus.",
            [(120_000, 150_000, "USD", "year")],
        ),
        (
            "Base salary of $150,000 and a $25,000 sign-on bonus.",
            [(150_000, 150_000, "USD", "year")],
        ),
        (
            "A base salary of $150,000 and $25,000 sign-on bonus.",
            [(150_000, 150_000, "USD", "year")],
        ),
        (
            "Base salary: $150,000 with a $20,000 performance bonus.",
            [(150_000, 150_000, "USD", "year")],
        ),
        (
            "Salary: $120,000 - $150,000 plus $50,000 in RSUs",
            [(120_000, 150_000, "USD", "year")],
        ),
        (
            "Salary: $120,000 - $150,000 + $10k/month housing stipend",
            [(120_000, 150_000, "USD", "year")],
        ),
        ("Salary: $95k-$120k; up to $25,000 relocation", [(95_000, 120_000, "USD", "year")]),
        # A bonus/OTE note in brackets after the base range labels the next amount, not this one
        ("Base: $150,000 - $180,000 (OTE $300,000)", [(150_000, 180_000, "USD", "year")]),
        (
            "Salary: $100,000 - $130,000 (annual bonus eligible)",
            [(100_000, 130_000, "USD", "year")],
        ),
        ("Target compensation: $180,000 - $220,000 (OTE)", []),
    ],
)
def test_parse_pay_amounts_followed_by_non_base_wording(text, expected):
    assert ranges(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Compensation: $50/hour - $60/hour", [(50, 60, "USD", "hour")]),
        ("Salary: $100,000/yr - $150,000/yr", [(100_000, 150_000, "USD", "year")]),
        ("Pay: $8,000 per month to $10,000 per month", [(8_000, 10_000, "USD", "month")]),
    ],
)
def test_parse_pay_interval_written_after_both_ends(text, expected):
    assert ranges(text) == expected


def test_parse_pay_interval_of_an_earlier_amount_does_not_leak():
    text = "Interns: $40/hr; Full-time salary: $120,000 - $150,000"
    assert ranges(text) == [(40, 40, "USD", "hour"), (120_000, 150_000, "USD", "year")]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Salary: $90,000 plus monthly stipend", (90_000, 90_000, "USD", "year")),
        ("Salary: $90,000, monthly wellness stipend", (90_000, 90_000, "USD", "year")),
        ("Salary: $90,000, paid monthly", (90_000, 90_000, "USD", "year")),
        (
            "Pay range: $150,000 - $200,000. Paid monthly.",
            (150_000, 200_000, "USD", "year"),
        ),
        ("Hourly rate: $50 to $60. Annual bonus eligible.", (50, 60, "USD", "hour")),
        ("Hourly rate: $50 to $60, annual bonus eligible", (50, 60, "USD", "hour")),
        # Nor does an earlier sentence set the interval of a salary
        ("We pay monthly. Salary: $90,000 plus annual bonus", (90_000, 90_000, "USD", "year")),
    ],
)
def test_parse_pay_ignores_an_interval_that_describes_something_else(text, expected):
    assert ranges(text) == [expected]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Pay: $25 - $30 USD (base pay) per hour", (25, 30, "USD", "hour")),
        ("Pay: $25+ per hour", (25, 25, "USD", "hour")),
        ("Pay: $25 and up, hourly", (25, 25, "USD", "hour")),
        ("Pay: $25 to $30, paid hourly", (25, 30, "USD", "hour")),
        ("Pay: $25 to $30 based on skill, per hour", (25, 30, "USD", "hour")),
        ("This is an hourly role. Pay: $25 to $30", (25, 30, "USD", "hour")),
        ("Monthly review. Salary: $90,000 gross per year", (90_000, 90_000, "USD", "year")),
        ("Monthly salary: $8,000 to $10,000", (8_000, 10_000, "USD", "month")),
    ],
)
def test_parse_pay_reads_an_interval_near_the_amount(text, expected):
    assert ranges(text) == [expected]


def test_parse_pay_reads_a_range_from_the_table_cell_after_its_label():
    html = "<table><tr><td>Salary</td><td>$100,000 - $150,000</td></tr></table>"
    assert ranges(html_to_text(html)) == [(100_000, 150_000, "USD", "year")]


@pytest.mark.parametrize(
    "text,expected",
    [
        # Real Anthropic (Greenhouse) EUR postings use dots as thousands separators
        (
            " Annual Salary:\n  €150.000  –  €200.000 EUR \n",
            [(150_000, 200_000, "EUR", "year")],
        ),
        ("Salary: €60.000 €", [(60_000, 60_000, "EUR", "year")]),
        ("Hourly wage: $60.58 – $108.17", [(60.58, 108.17, "USD", "hour")]),
    ],
)
def test_parse_pay_dot_thousands_separators(text, expected):
    assert ranges(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Base pay $120,000 - $140,000. We are committed to pay equity.",
        "Base pay $120,000 - $140,000. Inclusion, Diversity & Equity matter to us.",
        "Base pay $120,000 - $140,000. Equity, Diversity and Inclusion is core to us.",
    ],
)
def test_parse_pay_equity_as_a_value_is_not_equity_pay(text):
    [pay] = parse_pay(text)
    assert not pay.has_equity


@pytest.mark.parametrize(
    "fn,data",
    [
        (from_greenhouse, [{"min_cents": "abc", "max_cents": None}, "junk"]),
        (from_ashby, {"compensationTiers": ["junk", None]}),
        (from_lever, {"min": "x", "max": "y", "interval": "per-year-salary"}),
    ],
)
def test_structured_parsers_skip_malformed_entries(fn, data):
    assert fn(data) == []


@pytest.mark.parametrize(
    "locations,expected",
    [
        # Real multi-location strings from runs/2026-11-14
        (["Cambridge, MA USA; London, UK"], 1),
        (["2 Locations"], 0),  # Workday count, no place: lowest range
        (["Remote - US", "Cambridge, MA"], 2),
    ],
)
def test_choose_with_real_location_strings(locations, expected):
    pays = [
        Pay(120_000, 150_000, location="USA, WA, Seattle"),
        Pay(160_000, 190_000, location="USA, MA, Cambridge"),
        Pay(140_000, 170_000, location="Remote (Regardless of Location)"),
    ]
    assert choose(pays, locations) == pays[expected]


def test_choose_result_feeds_from_parse_pay():
    text = (
        "Salary ranges:\nNew York, NY: $158,600 - $181,000\n"
        "Remote (Regardless of Location): $134,500 - $153,500\nEligible for RSUs."
    )
    pays = parse_pay(text)
    assert choose(pays, ["New York, NY, United States"]) == Pay(
        158_600, 181_000, has_equity=True, location="New York, NY"
    )
    assert choose(pays).location == "Remote (Regardless of Location)"


@pytest.mark.parametrize(
    "lo,hi,title",
    [
        (100, 200, "Annual Salary:"),  # placeholder cents read as $1-$2/hour
        (100_000, 200_000, "Annual Salary:"),  # $1,000-$2,000 a year
        (50, 50, ""),
    ],
)
def test_from_greenhouse_rejects_implausibly_low_ranges(lo, hi, title):
    ranges_ = [{"min_cents": lo, "max_cents": hi, "currency_type": "USD", "title": title}]
    assert from_greenhouse(ranges_) == []


def test_structured_ranges_reject_implausibly_low_pay_from_any_board():
    assert from_lever({"min": 1, "max": 2, "currency": "USD", "interval": "per-hour-wage"}) == []
    assert from_lever({"min": 1, "max": 2, "currency": "USD", "interval": "per-year-salary"}) == []
    # The lowest plausible full-time pay still counts.
    assert from_lever({"min": 10, "max": 11, "currency": "USD", "interval": "per-hour-wage"}) == [
        Pay(10, 11, interval="hour", basis="structured")
    ]


@pytest.mark.parametrize(
    "locations,expected",
    [
        (["Portland, ME"], 1),  # same city name, other state: the Maine range
        (["Portland, OR"], 0),
        (["Portland, ME, USA"], 1),
        (["Portland (Remote)"], 0),  # no state on the location: city-only, first labelled
    ],
)
def test_choose_matches_city_and_state_when_both_state_one(locations, expected):
    pays = [
        Pay(150_000, 180_000, location="Portland, OR"),
        Pay(120_000, 140_000, location="Portland, ME"),
    ]
    assert choose(pays, locations) == pays[expected]


def test_choose_pairs_each_city_with_its_own_state_in_a_multi_place_label():
    pays = [
        Pay(150_000, 180_000, location="Portland, OR; Augusta, ME"),
        Pay(120_000, 140_000, location="Portland, ME"),
    ]
    assert choose(pays, ["Portland, ME"]) == pays[1]
    assert choose(pays, ["Augusta, ME"]) == pays[0]
    assert choose(pays, ["Portland, OR"]) == pays[0]


def test_choose_does_not_match_city_in_another_state():
    pays = [Pay(150_000, 180_000, location="USA, OR, Portland"), Pay(100_000, 110_000)]
    assert choose(pays, ["Portland, ME"]) == pays[1]  # no Maine range: lowest
    assert choose([Pay(150_000, 180_000, location="Portland")], ["Portland, ME"]).location == (
        "Portland"
    )  # label without a state still matches by city


# ---------------------------------------------------------------- weekly pay and range labels


@pytest.mark.parametrize(
    "text, lo, hi",
    [
        ("Pay: $2,000 per week", 2000, 2000),
        ("Pay: $1,500/week - $2,000/week", 1500, 2000),
        ("Weekly salary: $1,500 - $2,000", 1500, 2000),
        ("Fellows receive a weekly stipend of $3,850 and mentorship.", 3850, 3850),
        ("You get a $2,100 weekly stipend.", 2100, 2100),
        ("The base stipend is 3,850 USD / 2,310 GBP / 4,300 CAD per week, 40 hours per week.",
         3850, 3850),
    ],
)  # fmt: skip
def test_weekly_pay(text, lo, hi):
    pay = choose(parse_pay(text))
    assert (pay.min, pay.max, pay.interval) == (lo, hi, "week")
    assert pay.annual_min == lo * 52


@pytest.mark.parametrize(
    "text",
    [
        "Benefits: weekly travel stipend of $500.",
        "A $500 weekly bonus.",
        "A stipend for housing of $600 per week.",
        "Monthly stipend of $3,000.",
    ],
)
def test_weekly_perks_are_not_pay(text):
    assert parse_pay(text) == []


@pytest.mark.parametrize(
    "text, interval",
    [
        ("40 hours per week, salary $150,000", "year"),
        ("3 days in the office per week, salary $150,000", "year"),
        ("Hourly rate for 20 hours per week: $45 - $55", "hour"),
        ("Monthly salary for 40 hours per week: $5,000", "month"),
    ],
)
def test_hours_per_week_is_not_a_pay_interval(text, interval):
    assert [p.interval for p in parse_pay(text)] == [interval]


def test_structured_weekly_pay():
    week = {"min_cents": 385000, "max_cents": 385000, "currency_type": "USD"}
    assert from_greenhouse([week | {"title": "Weekly Stipend:"}]) == [
        Pay(3850, 3850, interval="week", basis="structured")
    ]
    lever = {"min": 1500, "max": 2000, "currency": "USD", "interval": "per-week-salary"}
    assert from_lever(lever)[0].interval == "week"


@pytest.mark.parametrize(
    "label, place",
    [
        ("Annual Salary:", ""),
        ("Annual Base Salary Range (USD)", ""),
        ("The annual salary range for this role is", ""),
        ("Hourly", ""),
        ("Zone 1 Pay Range", "Zone 1"),
        ("Pay Range - New York, NY", "New York, NY"),
        ("Salary range for San Francisco:", "San Francisco"),
        ("Remote (Regardless of Location)", "Remote (Regardless of Location)"),
        ("USA, WA, Seattle", "USA, WA, Seattle"),
        (None, ""),
    ],
)
def test_a_range_label_keeps_only_its_place(label, place):
    assert Pay.from_dict({"min": 1, "max": 2, "location": label}).location == place
