import pytest

from job_pipeline.dedup import group_key, level, similar

# Pairs that must share a group_key: (title, locations) x 2. Real titles from
# runs/2026-11-14/*.json unless noted.
MERGE = [
    (
        ("Applied Scientist I, Buyer Risk Prevention (BRP)", ["Bengaluru, Karnataka, IND"]),
        ("Applied Scientist II, Buyer Risk Prevention (BRP)", ["Bengaluru, Karnataka, IND"]),
    ),
    # Abbreviations: SDE / Software Dev Engineer / Software Development Engineer, ML.
    (
        ("SDE II, Life Sciences Applied AI", ["Seattle, Washington, USA"]),
        ("Software Dev Engineer, Life Sciences Applied AI", ["Seattle, Washington, USA"]),
    ),
    (
        ("Software Dev Engineer II, AWS Healthcare AI", ["Seattle, Washington, USA"]),
        ("Software Development Engineer II, AWS Healthcare AI", ["Seattle, Washington, USA"]),
    ),
    (("ML Engineer, Platform", []), ("Machine Learning Engineer, Platform", [])),
    # Dash and comma variants (spec example; the real pair differs by "Amazon").
    (("SDE - Gen AI, Amazon Connect", []), ("SDE, Gen AI, Amazon Connect", [])),
    (
        ("Delivery Consultant- AI/ML, WWPS ProServe", ["Arlington, Virginia, USA"]),
        ("Delivery Consultant - AI/ML, WWPS ProServe", ["Arlington, Virginia, USA"]),
    ),
    (
        ("Applied Scientist II— Robotics & Physical AI", []),
        ("Applied Scientist II - Robotics and Physical AI", []),
    ),
    (
        ("Software Engineer-AI/ML, Inference Team - AWS Neuron", ["Seattle, Washington, USA"]),
        ("Software Engineer - AI/ML, Inference Team, AWS Neuron", ["Seattle, Washington, USA"]),
    ),
    # Repeated segments, including one that only repeats words of another segment.
    (
        (
            "Applied Scientist , Customer Experience and Business Trends",
            ["Seattle, Washington, USA"],
        ),
        (
            "Applied Scientist, Customer Experience and Business Trends, Customer Experience and "
            "Business Trends",
            ["Seattle, Washington, USA"],
        ),
    ),
    (
        (
            "Software Engineer II - AI/ML, Neuron Inference, Inference",
            ["Cupertino, California, USA"],
        ),
        (
            "Software Engineer II - AI/ML, Neuron Inference, Neuron Inference",
            ["Cupertino, California, USA"],
        ),
    ),
    (("Forward Deployed Engineer (FDE)", []), ("Forward Deployed Engineer", [])),
    # Place names taken from the job's own locations.
    (
        (
            "Applied Scientist (2026-27 Campus, International Technology Team), Beijing",
            ["Beijing, CHN"],
        ),
        (
            "Applied Scientist (2026-27 Campus, International Technology Team), Shanghai",
            ["Shanghai, CHN"],
        ),
    ),
    (("AI Engineer - Amsterdam", ["Amsterdam"]), ("AI Engineer - Paris", ["Paris"])),
    (
        ("Applied AI, Forward Deployed Machine Learning Engineer - Amsterdam", ["Amsterdam"]),
        ("Applied AI, Forward Deployed Machine Learning Engineer - London", ["London"]),
    ),
    (
        ("Applied AI, Forward Deployed Machine Learning Engineer - Paris", ["Paris"]),
        ("Applied AI, Forward Deployed Machine Learning Engineer", ["Palo Alto (Remote)"]),
    ),
    (("Applied AI Engineer - Tokyo", ["Tokyo, Japan (Remote)"]), ("Applied AI Engineer", [])),
    (
        ("Software Engineer, New York", ["Austin, TX", "New York, NY"]),
        ("Software Engineer", ["New York, NY"]),
    ),
    # Amazon "Class of" prefixes (plural "Scientists" is the same role).
    (
        (
            "【Class of 2028／Full-Time】Applied Scientists , Amazon International Stores, Amazon "
            "Japan Store Tech",
            ["Tokyo, JPN"],
        ),
        (
            "Applied Scientist, Amazon International Stores, Amazon Japan Store Tech",
            ["Tokyo, JPN"],
        ),
    ),
    (
        ("[Class of 2027] Software Development Engineer, Alexa", []),
        ("Software Development Engineer, Alexa", []),
    ),
    # Language variants.
    (
        ("Strategist, Agent Development (Dutch speaking)", ["London"]),
        ("Strategist, Agent Development (German speaking)", ["London"]),
    ),
    (
        ("Strategist, Agent Development (Brazilian Portuguese speaking)", ["San Francisco, CA"]),
        ("Strategist, Agent Development (Cantonese Speaking)", ["Singapore"]),
    ),
    (
        ("Strategist, Agent Development - German speaking", []),
        ("Strategist, Agent Development", ["London", "San Francisco, CA", "Munich", "Sydney"]),
    ),
]


@pytest.mark.parametrize("a,b", MERGE)
def test_group_key_merges_variants(a, b):
    assert group_key(*a) == group_key(*b)


@pytest.mark.parametrize(
    "a,b",
    [
        ("Software Engineer 2, Payments", "Software Engineer, Payments"),
        ("Applied Researcher 1 (AI Foundations)", "Applied Researcher (AI Foundations)"),
        ("Machine Learning Engineer - Level 2", "Machine Learning Engineer"),
        ("AI Engineer Level II", "AI Engineer"),
    ],
)
def test_group_key_drops_numeric_levels(a, b):
    assert group_key(a) == group_key(b)


# Distinct roles that must keep distinct keys (real titles from runs/2026-11-14/*.json).
APART = [
    ("Applied Scientist, AI Security", "Applied Scientist, AWS Security Services"),
    ("Software Engineer, Agent Builder", "Software Engineer, Agent - Retail"),
    ("ML Engineer, Platform", "ML Engineer, Ads"),
    ("Prime Video - Ads Science", "Prime Video - Generative AI"),
    (
        "Applied Scientist II, Prime Video - Ads Science",
        "Applied Scientist, Prime Video - Generative AI",
    ),
    ("Applied Scientist", "Software Development Engineer"),
    ("Software Engineer, Agent (Arabic speaking)", "Software Engineer, Agent - Retail"),
    ("Forward Deployed Engineer - US", "Forward Deployed Engineer - Japan"),
    ("Strategist, Agent Development - Retail", "Strategist, Agent Development - Healthcare"),
    ("Machine Learning Engineer, Foundational AI (FAI)", "Machine Learning Engineer, FAI"),
    ("Applied Researcher 4 (AI Foundations)", "Applied Researcher 4 (Card Fraud)"),
]


@pytest.mark.parametrize("a,b", APART)
def test_group_key_keeps_distinct_roles_apart(a, b):
    assert group_key(a) != group_key(b)


@pytest.mark.parametrize(
    "a,b",
    [
        # Level III is not a duplicate of II (seniors are prefiltered, but never merge them).
        ("Machine Learning Engineer III", "Machine Learning Engineer II"),
        # Model names are not levels.
        ("Research Engineer, GPT-4 Evaluation", "Research Engineer, GPT Evaluation"),
        # A place is dropped only when it is in the job's own locations.
        ("AI Engineer - Paris", "AI Engineer"),
    ],
)
def test_group_key_keeps_non_level_numbers_and_foreign_places(a, b):
    assert group_key(a, ["London"]) != group_key(b, ["London"])


def test_group_key_shape():
    assert group_key("Applied Scientist II, Buyer Risk Prevention (BRP)") == (
        "applied scientist buyer risk prevention brp"
    )
    # The base role is never dropped, even when it matches a location.
    assert group_key("London", ["London"]) == "london"
    assert group_key("") == ""
    assert group_key("Applied Scientist", ()) == group_key("applied   scientist")


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Applied Scientist", 0),
        ("Forward Deployed Engineer, AWS Forward Deployed Engineering", 0),
        ("Applied Scientist I, Buyer Risk Prevention (BRP)", 1),
        ("Software Engineer 1", 1),
        ("Associate Forward Deployed Engineer", 1),
        ("Software Engineer, New Grad", 1),
        ("Software Engineer - Early Career", 1),
        ("Junior Machine Learning Engineer", 1),
        ("Applied Scientist II, Buyer Risk Prevention (BRP)", 2),
        ("SDE II, Life Sciences Applied AI", 2),
        ("Software Engineer 2, Payments", 2),
        ("Associate Software Engineer II", 2),
        ("Machine Learning Engineer - Level 2", 2),
        ("Machine Learning Engineer III", 3),
        ("Applied Researcher 4 (AI Foundations)", 4),
        ("AI Software Developer (Mid-level) - TS/SCI with Polygraph", 0),
        ("Research Engineer, GPT-4 Evaluation", 0),
        ("Applied Scientist (2026-27 Campus, International Technology Team), Beijing", 0),
        ("【Class of 2028／Full-Time】Applied Scientists, Amazon Japan Store Tech", 0),
    ],
)
def test_level(title, expected):
    assert level(title) == expected


def test_level_orders_group_members():
    titles = [
        "Applied Scientist II, Buyer Risk Prevention (BRP)",
        "Applied Scientist I, Buyer Risk Prevention (BRP)",
    ]
    assert min(titles, key=level) == "Applied Scientist I, Buyer Risk Prevention (BRP)"


@pytest.mark.parametrize(
    "a,b",
    [
        (
            "Delivery Consultant - AI/ML, AWS Professional Services",
            "Delivery Consultant - AI/ML, Professional Services",
        ),
        # Real key-A misses from the duplicates report.
        (
            "Software Development Engineer, Ads AI Core Infra (ACI)",
            "Software Development Engineer, Ads AI Core Infrastructure (ACI), Ads AI Core "
            "Infrastructure",
        ),
        (
            "Applied Scientist, Payments & Fraud Prevention, AWS Payments & Fraud Prevention",
            "Applied Scientist, Payments and Fraud Prevention",
        ),
        ("Machine Learning Engineer, Amazon FAI", "ML Engineer II, FAI"),
        # Equal group keys are always similar.
        (
            "Applied Scientist I, Buyer Risk Prevention (BRP)",
            "Applied Scientist II, Buyer Risk Prevention (BRP)",
        ),
        ("Applied Scientist", "Applied Scientist II"),
        ("SDE - Gen AI, Amazon Connect", "SDE, Gen AI, Amazon Connect"),
    ],
)
def test_similar(a, b):
    assert similar(a, b)
    assert similar(b, a)


@pytest.mark.parametrize("a,b", APART)
def test_similar_keeps_distinct_roles_apart(a, b):
    assert not similar(a, b)
    assert not similar(b, a)


@pytest.mark.parametrize(
    "a,b",
    [
        # Different base role, same team.
        (
            "Applied Scientist, Sponsored Products and Brands",
            "Machine Learning Engineer, Sponsored Products and Brands",
        ),
        # Single shared team token is not enough for containment.
        (
            "Applied Scientist II, International Machine Learning",
            "Applied Scientist II, Alexa International Tech",
        ),
        # Only generic words left on one side.
        ("Applied Scientist, AI", "Applied Scientist, Robotics Simulation"),
        (
            "Software Development Engineer, Generative AI",
            "Software Development Engineer, Agentic AI",
        ),
    ],
)
def test_not_similar(a, b):
    assert not similar(a, b)


# --- Reviewer edge cases ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "a,b",
    [
        # En dash (real: "Research Engineer – Benchmarking").
        ("Research Engineer – Benchmarking", "Research Engineer - Benchmarking"),
        # Levels 3 and 4 after a role word are dropped like 1 and 2.
        ("Applied Researcher 4 (AI Foundations)", "Applied Researcher (AI Foundations)"),
        ("Software Engineer 3, Payments", "Software Engineer, Payments"),
        # Full-width brackets around an Amazon "Class of" tag.
        (
            "［Class of 2027］Software Development Engineer, Alexa",
            "Software Development Engineer, Alexa",
        ),
    ],
)
def test_group_key_more_variants(a, b):
    assert group_key(a) == group_key(b)


def test_group_key_drops_accented_place_from_own_location():
    # Real Salesforce location "Brazil - Sao Paulo"; the title spells it with an accent.
    assert group_key("Forward Deployed Engineer - São Paulo", ["Brazil - Sao Paulo"]) == (
        group_key("Forward Deployed Engineer")
    )


@pytest.mark.parametrize(
    "a,b",
    [
        # Non-Latin titles must not collapse to an empty key.
        ("機械学習エンジニア", "データサイエンティスト"),
        ("【新卒】機械学習エンジニア", "【新卒】データサイエンティスト"),
        ("Software Engineer, 検索", "Software Engineer, 広告"),
    ],
)
def test_group_key_keeps_non_ascii_titles_apart(a, b):
    assert group_key(a) and group_key(b)
    assert group_key(a) != group_key(b)


def test_group_key_keeps_non_ascii_letters():
    # Real Dell title: letters stay inside their words; only accents are folded ("ó" -> "o").
    title = "Główny Inżynier / Główna Inżynierka ds. Integracji i Diagnostyki Szaf AI"
    assert group_key(title).startswith("głowny inzynier głowna inzynierka")


def test_group_key_keeps_ai_and_segment_order():
    assert group_key("AI Engineer") == "ai engineer"
    assert group_key("Software Engineer, Search, Ads") == "software engineer search ads"


@pytest.mark.parametrize(
    "a,b,expected",
    [
        # Jaccard exactly 0.6 (real Anthropic pair) is similar; 0.5 is not.
        (
            "Research Engineer, Post-Training Model Evaluations",
            "Research Engineer, Production Model Post-Training",
            True,
        ),
        (
            "Applied Scientist, Search Ranking Relevance",
            "Applied Scientist, Search Ranking Quality",
            False,
        ),
        # Level words are not team words (real Palantir pair: UK vs US Government).
        (
            "Forward Deployed Software Engineer, New Grad - UK Government",
            "Forward Deployed Software Engineer, New Grad - US Government",
            False,
        ),
        (
            "Forward Deployed Software Engineer - Warp Speed",
            "Forward Deployed Software Engineer, New Grad - Warp Speed",
            True,
        ),
        # Req ids and years are not team words (real Shield AI level variants).
        (
            "Engineer I, Software - Autonomy Capabilities - New Grad - 6129",
            "Engineer II, Software - Autonomy Capabilities - New Grad - 6131",
            True,
        ),
    ],
)
def test_similar_threshold_and_level_words(a, b, expected):
    assert similar(a, b) is expected
    assert similar(b, a) is expected
