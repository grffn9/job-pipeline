import unicodedata
from datetime import date

import pytest

from job_pipeline.db import parse_date
from job_pipeline.match import (
    QUERY_LIMIT,
    Target,
    clearance_snippets,
    clearance_status,
    is_variant,
    prefilter,
    rule_category,
    rule_deadline,
    rule_materials,
)
from job_pipeline.models import Job


def job(title: str) -> Job:
    return Job(company="X", title=title, url="https://x/1")


@pytest.mark.parametrize(
    "title",
    [
        "Forward Deployed Engineer",
        "Forward-Deployed Software Engineer, Federal",
        "Machine Learning Engineer II",
        "Applied AI Engineer, Startups",
        "AI Automation Specialist",
        "Associate Software Engineer - Generative AI",
        "Deployment Strategist",
    ],
)
def test_prefilter_keeps_target_roles(title):
    assert prefilter(job(title))


@pytest.mark.parametrize(
    "title",
    [
        "Senior Machine Learning Engineer",
        "Sr. AI Engineer",
        "Staff Applied Scientist, LLM",
        "Machine Learning Engineer III",
        "Engineering Manager, ML Platform",
        "Machine Learning Intern",
        "AI Research Co-op",
        "Account Executive, Enterprise",
        "Software Engineer, Payments",
    ],
)
def test_prefilter_drops_senior_intern_and_unrelated(title):
    assert not prefilter(job(title))


MEMBERS_OF_STAFF = [
    "Member of Technical Staff, Machine Learning",
    "Members of Technical Staff - Applied AI",
    "Member of the Technical Staff (ML)",
    "Member, Technical Staff, Inference",
    "Member Technical Staff - LLM",
    "Member of Product/Technical Staff, AI",
    "Technical Staff Member, AI Agents",
    "MTS, Machine Learning",
]


@pytest.mark.parametrize("title", MEMBERS_OF_STAFF)
def test_member_of_technical_staff_is_a_title_not_a_level(title):
    assert prefilter(job(title))
    for level in ("entry", "mid"):
        assert prefilter(job(title), target=Target((), level))


def test_an_ai_native_companys_plain_member_of_technical_staff_passes():
    assert prefilter(job("Member of Technical Staff"), ai_native=True)
    assert not prefilter(job("Senior Member of Technical Staff"), ai_native=True)


@pytest.mark.parametrize(
    "title",
    [
        "Senior Member of Technical Staff, Machine Learning",
        "Sr. Member of the Technical Staff, AI",
        "Principal Member of Technical Staff, AI",
        "Lead Member of Technical Staff, AI",
        "Staff Member of Technical Staff, AI",
        "Member of Technical Staff III, AI",
        "Member of Technical Staff, AI Engineering Manager",
        "Member of Technical Staff Intern, AI",
        "Senior MTS, Machine Learning",
        "Staff AI Engineer",
        "Technical Staff Engineer, AI",  # a staff engineer
    ],
)
def test_a_level_beside_member_of_technical_staff_still_counts(title):
    assert not prefilter(job(title))
    assert not prefilter(job(title), target=Target((), "entry"))


def test_ai_native_companies_pass_engineering_titles():
    assert not prefilter(job("Software Engineer, Product"), ai_native=False)
    assert prefilter(job("Software Engineer, Product"), ai_native=True)
    assert not prefilter(job("Recruiting Coordinator"), ai_native=True)


@pytest.mark.parametrize(
    "title,category",
    [
        ("Forward Deployed Engineer", "FDE"),
        ("AI Automation Engineer", "AI Automation"),
        ("Applied ML Engineer", "Applied AI/ML"),
        ("Machine Learning Engineer", "ML Engineer"),
        ("GenAI Engineer", "AI Engineer"),
        ("Software Engineer, Payments", None),
    ],
)
def test_rule_category(title, category):
    assert rule_category(title) == category


def test_rule_materials_and_deadline():
    desc = (
        "Please attach a cover letter and unofficial transcript. Applications due by March 3, 2027."
        " An active security clearance is required."
    )
    assert rule_materials(desc) == ["Resume", "Cover Letter", "Transcript"]
    assert rule_deadline(desc) == "March 3, 2027"
    assert rule_deadline("Start date: June 2027") == ""


@pytest.mark.parametrize(
    "text", ["Sept 30, 2026", "Sept. 30, 2026", "September 30th, 2026", "Sept. 30th 2026"]
)
def test_a_posting_s_abbreviated_or_ordinal_deadline_reads_as_its_date(text):
    found = rule_deadline(f"Apply by {text}. We review applications weekly.")
    assert found == text
    assert parse_date(found) == date(2026, 9, 30)


@pytest.mark.parametrize(
    "desc",
    [
        "Must hold an active security clearance. Clearance required for start.",
        "Active TS/SCI required.",
        "Active Secret clearance preferred.",
    ],
)
def test_rule_materials_never_lists_security_clearance(desc):
    # Clearance is eligibility, not an application material; clearance_status() handles it.
    assert rule_materials(desc) == ["Resume"]


# Real phrasings from runs/2026-11-14/*.json.
GD_TS_SCI = (
    "Type of Requisition:\nRegular\nClearance Level Must Currently Possess:\nTop Secret/SCI\n"
    "Clearance Level Must Be Able to Obtain:\nTop Secret SCI + Polygraph\n"
    "Public Trust/Other Required:\nNone\nJob Family:\nData Science and Data Engineering"
)
RTX_NONE = (
    "U.S. citizenship is required, as only U.S. citizens are authorized to access information "
    "under this program/contract.\nSecurity Clearance Type: \nNone/Not Required\n"
    "Security Clearance Status: \nNot Required\nAt RTX, the world's largest aerospace and defense "
    "company, 185,000 great minds are united by purpose"
)
NG_START_YES = (
    "RELOCATION ASSISTANCE: Relocation assistance may be available\n"
    "CLEARANCE REQUIRED FOR START: Yes\nCLEARANCE TYPE: Top Secret\nTRAVEL: Yes, 10% of the Time\n"
    "Description\nAt Northrop Grumman, our employees have incredible opportunities"
)
NG_START_NO = (
    "RELOCATION ASSISTANCE: No relocation assistance available\n"
    "CLEARANCE REQUIRED FOR START: No\nCLEARANCE TYPE: Secret\nTRAVEL: No\n"
    "Description\nAt Northrop Grumman, our employees have incredible opportunities"
)
NG_UK_SC = (
    "Job Title: AI Product Engineer\nRequisition ID: R10254834\nLocation: Cheltenham, UK\n"
    "Salary: £50,000 - £70,000\nClearance Type: Eligible for SC\nWhat's your possible?"
)
AMAZON_TS = (
    "This position requires that the candidate selected be a US Citizen and currently possess "
    "and maintain an active Top Secret security clearance with SCI or higher.\n"
    "A Forward Deployed Engineer II (FDE II) embeds directly inside a strategic enterprise customer"
)
DATABRICKS_SECRET = (
    "PLEASE NOTE: \nDue to federal contract requirements and client site access obligations, "
    "U.S. citizenship and eligibility for a U.S. government secret clearance are required to "
    "access classified information. The position is based in the Washington, D.C., Maryland, or "
    "Virginia metropolitan area and includes periodic on‑site work and client collaboration. "
    "Candidates with an active Secret or higher clearance are strongly encouraged to apply."
)
GOOGLE_TS_POLY = (
    "Requires two years of software engineering experience, US citizenship, and an active "
    "Top Secret/SCI clearance with current polygraph."
)
LOCKHEED_SECRET = (
    "Requires AI/ML programming experience, Linux and DevOps familiarity, communications-protocol "
    "knowledge, and an active Secret clearance."
)
LOCKHEED_ELIGIBLE = (
    "Requires Python, Linux, containerization experience, and eligibility for a Secret "
    "clearance, with up to 25% travel."
)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Build agents with Python. Hybrid in Boston.",
        RTX_NONE,
        "Clearance Type: None",
        "No security clearance is required for this role.",
        "This role does not require a clearance.",
    ],
)
def test_clearance_none(text):
    assert clearance_status(text) == "none"


@pytest.mark.parametrize(
    "text",
    [
        GD_TS_SCI,
        NG_START_YES,
        AMAZON_TS,
        GOOGLE_TS_POLY,
        LOCKHEED_SECRET,
        "Requires one year of relevant experience, familiarity with RAG and agentic tools, and an "
        "active security clearance.",
        "Active TS/SCI required.",
        "Active TS/SCI is required.",
        "Candidates must hold an active Secret clearance.",
        "You must possess an active TS/SCI with polygraph.",
        "Existing Top Secret clearance required.",
        "Current DoD Secret clearance is required.",
        "Security Clearance Status: \nActive and existing security clearance required on day 1",
    ],
)
def test_clearance_active(text):
    assert clearance_status(text) == "active"


@pytest.mark.parametrize(
    "text",
    [
        NG_START_NO,
        NG_UK_SC,
        DATABRICKS_SECRET,
        LOCKHEED_ELIGIBLE,
        "Candidates must have the ability to obtain a Secret clearance.",
        "Must be able to obtain and maintain a Top Secret clearance.",
        "US citizens eligible to obtain a security clearance.",
        "Must be willing to undergo a government background investigation for a clearance.",
        "If you don't hold a clearance today, we will sponsor you.",
        "This role offers sponsorship for a Top Secret clearance.",
        "We will assist you in obtaining a clearance.",
        "Active Secret clearance preferred.",
        "An active TS/SCI is a plus.",
        "Active security clearance is nice to have.",
        "Security Clearance Status: \nActive and existing security clearance required after day 1",
        # Active-required and obtainable language together: keep the job.
        "Must hold an active Secret clearance or be able to obtain one.",
        "Requires an active TS/SCI clearance; we will sponsor candidates who are eligible.",
    ],
)
def test_clearance_obtainable(text):
    assert clearance_status(text) == "obtainable"


@pytest.mark.parametrize(
    "text",
    [
        "This position may require a security clearance.",
        "US citizenship required. Work supports national security programs requiring clearance.",
        "U.S. citizenship is required. Top Secret clearance required.",
        "Clearance Type: Secret",
        "Preferred qualifications:\n- Active TS/SCI clearance",
        "This role may require an active clearance.",
    ],
)
def test_clearance_unclear(text):
    assert clearance_status(text) == "unclear"


@pytest.mark.parametrize(
    "text",
    [
        "We will sponsor your conference travel and you will obtain it quickly.",
        "Ability to obtain buy-in from stakeholders; you'll get it done.",
        "Offers are subject to a background investigation.",
        "We will sponsor H-1B visas for this role.",
    ],
)
def test_obtainable_language_without_clearance_is_none(text):
    assert clearance_status(text) == "none"


def test_clearance_negations_are_not_active():
    assert clearance_status("An active clearance is not required.") == "none"
    assert clearance_status("This role does not require an active clearance.") == "none"
    assert clearance_status("No active clearance required.") == "none"


def test_visa_sponsorship_is_not_clearance_sponsorship():
    assert clearance_status("No clearance required. We can sponsor work authorization.") == "none"
    assert clearance_status("No clearance required. We will sponsor an H-1B.") == "none"


@pytest.mark.parametrize(
    "text,status",
    [
        (GD_TS_SCI.replace("Possess:\nTop Secret/SCI", "Possess:\nNone"), "obtainable"),
        (
            "Clearance Level Must Currently Possess:\nNone\n"
            "Clearance Level Must Be Able to Obtain:\nNone\nPublic Trust/Other Required:\nNone",
            "none",
        ),
        ("CLEARANCE REQUIRED FOR START: No\nCLEARANCE TYPE: None\nTRAVEL: No", "none"),
        # Fields beat prose: GD's "able to obtain" is an upgrade on top of what you must hold.
        (GD_TS_SCI + "\nMust be able to obtain a polygraph.", "active"),
    ],
)
def test_clearance_structured_fields(text, status):
    assert clearance_status(text) == status


def test_clearance_snippets_empty_without_mention():
    assert clearance_snippets("Build agents with Python. Hybrid in Boston.") == ""
    assert clearance_snippets("") == ""


def test_clearance_snippets_keep_field_values_and_drop_unrelated_text():
    filler = "We value curiosity and teamwork. " * 20
    out = clearance_snippets(filler + GD_TS_SCI + "\n" + filler)
    assert "Clearance Level Must Currently Possess: Top Secret/SCI" in out
    assert "Top Secret SCI + Polygraph" in out
    assert "curiosity" not in out


def test_clearance_snippets_include_neighbouring_sentence():
    out = clearance_snippets(
        "Intro about the team. This role supports a federal customer. "
        "An active TS/SCI is required. Free snacks are available. Unrelated closing line."
    )
    assert "This role supports a federal customer." in out
    assert "An active TS/SCI is required." in out
    assert "Free snacks are available." in out
    assert "Intro about the team" not in out
    assert "Unrelated closing line" not in out


def test_clearance_snippets_join_separate_mentions_and_respect_limit():
    filler = " ".join(f"Filler sentence {i}." for i in range(30))
    text = "Clearance one is needed. " + filler + " Polygraph two is needed."
    out = clearance_snippets(text)
    assert "Clearance one" in out and "Polygraph two" in out
    assert "Filler sentence 10." not in out
    long = " ".join(f"Active clearance sentence {i}." for i in range(200))
    assert len(clearance_snippets(long, limit=300)) <= 300


# Review edge cases. Lockheed Martin's standard footer on clearance postings, required or not.
LOCKHEED_FOOTER = (
    "This position requires a government security clearance, you must be a US Citizen for "
    "consideration.\nClearance Level: Secret\nApplicants selected will be subject to a government "
    "security investigation and must meet eligibility requirements for access to classified "
    "information."
)


@pytest.mark.parametrize(
    "text",
    [
        "Currently possesses and is able to maintain an active U.S. Top Secret security clearance.",
        "Active TS/SCI with Full Scope Polygraph required.",
        "Must be a U.S. Citizen with an active Secret clearance.",
        "Required: Active TS/SCI clearance, Security+ certification preferred",
        # Boilerplate about investigations or unrelated sponsoring/obtaining is not sponsorship.
        "Basic Qualifications:\n- Active Secret clearance required\n- Python\n" + LOCKHEED_FOOTER,
        "Must hold an active TS/SCI. We will sponsor relocation.",
        "Active TS/SCI required. Free lunch and one gym membership you will obtain on day one.",
        # Sponsorship that is ruled out.
        "Must hold an active Top Secret clearance; clearance sponsorship is not available.",
        "Must hold an active Top Secret clearance; no clearance sponsorship.",
        "Must hold an active TS clearance and must not require sponsorship for a clearance.",
        # Requisition fields flattened onto one line.
        "Clearance Level Must Currently Possess: Top Secret/SCI Clearance Level Must Be Able to "
        "Obtain: Top Secret SCI + Polygraph Public Trust/Other Required: None",
        "CLEARANCE REQUIRED FOR START: Yes CLEARANCE TYPE: Top Secret TRAVEL: Yes",
    ],
)
def test_clearance_active_edge_cases(text):
    assert clearance_status(text) == "active"


def test_clearance_flattened_fields_not_required_at_start():
    flat = "CLEARANCE REQUIRED FOR START: No CLEARANCE TYPE: Secret TRAVEL: No"
    assert clearance_status(flat) == "obtainable"


def test_clearance_lockheed_footer_alone_is_unclear():
    # Says a clearance is needed but not whether it must be held at start: the LLM decides.
    assert clearance_status(LOCKHEED_FOOTER) == "unclear"


@pytest.mark.parametrize(
    "text",
    [
        "This role does not require an active Top Secret clearance.",
        "You do not need to hold a current clearance.",
    ],
)
def test_clearance_negated_requirement_is_none(text):
    assert clearance_status(text) == "none"


def test_clearance_snippets_keep_the_mention_in_one_long_line():
    text = "word " * 1000 + "an active TS/SCI clearance is required " + "word " * 1000
    out = clearance_snippets(text, limit=300)
    assert "TS/SCI clearance" in out
    assert len(out) <= 300


def test_clearance_snippets_long_neighbour_does_not_crowd_out_later_mentions():
    text = (
        "Benefits " + "and perks " * 400 + "\nSecret clearance one.\nFiller A.\nFiller B.\n"
        "Filler C.\nPolygraph two."
    )
    out = clearance_snippets(text)
    assert "Secret clearance one." in out and "Polygraph two." in out
    assert len(out) <= 1500


# An obtain/eligibility phrase added on top of a held clearance does not relax it; one offered
# as an alternative does.
@pytest.mark.parametrize(
    "text,status",
    [
        (
            "What We Require: Active Top Secret Clearance with eligibility and willingness to "
            "obtain SCI",
            "active",
        ),
        ("Must hold an active Secret clearance with the ability to obtain TS/SCI.", "active"),
        ("Active TS clearance plus willingness to obtain SCI is required.", "active"),
        # A bare list item under a "What We Require" heading: not obtainable, so the LLM decides.
        (
            "What We Require:\n<li>&nbsp;Active Top Secret Clearance with eligibility and "
            "willingness to obtain SCI.</li>",
            "unclear",
        ),
        (
            "Active Top Secret clearance or eligibility and willingness to obtain one.",
            "obtainable",
        ),
        (
            "Active TS clearance with polygraph, or willingness to obtain a TS clearance.",
            "obtainable",
        ),
        (
            "Active TS clearance with SCI required.\nCandidates eligible to obtain a clearance "
            "will also be considered.",
            "obtainable",
        ),
    ],
)
def test_clearance_add_on_versus_alternative(text, status):
    assert clearance_status(text) == status


# A held clearance required in one sentence/line still stands when another only asks for a
# further (upgraded) clearance; an obtain phrase there relaxes it only as an explicit alternative.
@pytest.mark.parametrize(
    "text,status",
    [
        (
            "Active Secret clearance required at start.\n"
            "Must be able to obtain a Top Secret clearance.",
            "active",
        ),
        (
            "Must be able to obtain a Top Secret clearance.\n"
            "Active Secret clearance required at start.",
            "active",
        ),
        ("Must hold an active Secret clearance. Active TS/SCI preferred.", "active"),
        ("Must hold an active Secret clearance. We will sponsor your TS/SCI upgrade.", "active"),
        (
            "Must hold an active Secret clearance.\n"
            "Candidates who do not hold one must be able to obtain a Secret clearance.",
            "obtainable",
        ),
        (
            "Active TS/SCI clearance required.\n"
            "Alternatively, candidates able to obtain a TS/SCI clearance will be considered.",
            "obtainable",
        ),
        (
            "Must hold an active Secret clearance.\nWe will assist you in obtaining one.",
            "obtainable",
        ),
    ],
)
def test_clearance_held_requirement_spans_sentences(text, status):
    assert clearance_status(text) == status


# --- the setup survey's job titles and level (match.Target) ---

FINANCE = Target(("Financial Analyst", "FP&A Analyst"), "entry")


@pytest.mark.parametrize(
    "title",
    [
        "Financial Analyst",
        "Financial Analyst II, Corporate FP&A",
        "Analyst, Financial Planning",  # any order
        "Financial Analysts - Rotational Program",  # plural
        "FP&A Analyst (Remote)",
    ],
)
def test_survey_titles_replace_the_ai_ml_screen(title):
    assert prefilter(job(title), target=FINANCE)


@pytest.mark.parametrize(
    "title",
    [
        "Machine Learning Engineer",  # the AI/ML regex no longer decides
        "Data Analyst",
        "Senior Financial Analyst",  # above the survey's level
        "Financial Analyst Intern",
    ],
)
def test_survey_titles_drop_other_roles_and_levels(title):
    assert not prefilter(job(title), target=FINANCE)


def test_a_senior_word_inside_the_survey_title_is_not_a_level():
    pm = Target(("Product Manager",), "entry")
    assert prefilter(job("Product Manager, Payments"), target=pm)
    assert not prefilter(job("Senior Product Manager"), target=pm)


def test_a_survey_title_beside_or_naming_member_of_technical_staff():
    writer = Target(("Technical Writer",), "entry")  # shares "Technical" with the phrase
    assert prefilter(job("Member of Technical Staff, Technical Writer"), target=writer)
    member = Target(("Member of Technical Staff",), "entry")
    assert prefilter(job("Member of Technical Staff, Kernels"), target=member)
    assert not prefilter(job("Staff Member of Technical Staff, Kernels"), target=member)


def test_the_survey_level_decides_which_titles_are_out_of_scope():
    titles = ("Software Engineer",)
    intern, senior = job("Software Engineer Intern"), job("Senior Software Engineer")
    assert prefilter(intern, target=Target(titles, "internship"))
    assert not prefilter(senior, target=Target(titles, "internship"))
    assert prefilter(senior, target=Target(titles, "senior"))
    assert not prefilter(intern, target=Target(titles, "senior"))
    assert prefilter(job("Lead Software Engineer"), target=Target(titles, "lead"))


def test_ai_survey_titles_keep_the_broad_ai_screen():
    ai = Target(("Machine Learning Engineer",), "entry")
    assert ai.ai and not FINANCE.ai
    assert prefilter(job("Applied AI Engineer"), target=ai)  # not a word match, but AI/ML
    assert not prefilter(job("Senior Applied AI Engineer"), target=ai)


def test_rule_mode_names_the_survey_title_a_posting_matches():
    assert FINANCE.rule_match("Analyst, Financial Planning") == ("Financial Analyst", "unknown")
    assert FINANCE.rule_match("Data Analyst") is None
    interns = Target(("Software Engineer",), "internship")
    assert interns.rule_match("Software Engineer Intern") == ("Software Engineer", "intern")
    assert interns.rule_match("Software Engineer") is None  # not an internship


def test_survey_titles_are_the_searches_for_large_boards():
    broad = ["machine learning engineer", "LLM"]
    assert FINANCE.queries(broad) == ["Financial Analyst", "FP&A Analyst"]
    ai = Target(("Machine Learning Engineer",), "entry")
    assert ai.queries(broad) == ["Machine Learning Engineer", "LLM"]  # each search once


# --- the other ways a survey title is written (Target.variants, drafted by an AI) ---

VARIED = Target(
    ("FP&A Analyst", "Machine Learning Engineer", "Accountant"),
    "entry",
    variants=(
        ("FP&A Analyst", ("Financial Planning & Analysis Analyst", "Financial Planning Analyst")),
        ("Machine Learning Engineer", ("ML Engineer",)),
        ("Accountant", ("Staff Accountant",)),
    ),
)


@pytest.mark.parametrize(
    "title, survey_title",
    [
        ("Analyst, Financial Planning & Analysis", "FP&A Analyst"),
        ("ML Engineer II", "Machine Learning Engineer"),
        ("Staff Accountant", "Accountant"),  # "Staff" is the variant's word, not a level
    ],
)
def test_a_variant_title_passes_and_is_named_by_the_survey_title(title, survey_title):
    assert prefilter(job(title), target=VARIED)
    assert VARIED.title_match(title) == survey_title
    assert VARIED.rule_match(title) == (survey_title, "unknown")


def test_a_variant_still_keeps_to_the_survey_level():
    assert not prefilter(job("Senior ML Engineer"), target=VARIED)
    assert not prefilter(job("Sr. Staff Accountant"), target=VARIED)
    assert prefilter(
        job("Senior ML Engineer"), target=Target(VARIED.titles, "senior", VARIED.variants)
    )


@pytest.mark.parametrize(
    "variant, title, kept",
    [
        ("ML Engineer", "Machine Learning Engineer", True),
        ("Staff Accountant", "Accountant", True),  # a title convention, not a level
        ("Sr. Accountant", "Accountant", False),  # adds a level the title doesn't have
        ("Accounting Intern", "Accountant", False),
        ("Member of Technical Staff", "Software Engineer", True),
        ("Senior Software Engineer", "Member of Technical Staff", False),
        ("Sr. Financial Analyst", "Senior Financial Analyst", True),  # the title's own level
        ("Engineer", "Machine Learning Engineer", False),  # broader than the title
        ("Engineer, Machine Learning", "Machine Learning Engineer", False),  # the same words
    ],
)
def test_a_variant_must_name_the_same_role_at_the_same_level(variant, title, kept):
    assert is_variant(variant, title) is kept


def test_without_variants_matching_is_as_it_was():
    plain = Target(VARIED.titles, "entry")
    assert not prefilter(job("Analyst, Financial Planning & Analysis"), target=plain)
    assert not prefilter(job("Staff Accountant"), target=plain)  # "Staff" is a senior word


def test_large_boards_search_the_titles_first_then_the_variants_within_the_limit():
    broad = ["LLM"]
    assert VARIED.queries(broad) == [
        "FP&A Analyst", "Machine Learning Engineer", "Accountant", "LLM",
        "Financial Planning & Analysis Analyst", "ML Engineer", "Staff Accountant",
        "Financial Planning Analyst",
    ]  # fmt: skip
    many = Target(
        tuple(f"Role {n}" for n in range(10)),
        variants=tuple((f"Role {n}", tuple(f"Role {n} v{k}" for k in range(5))) for n in range(10)),
    )
    searched = many.queries([])
    assert len(searched) == QUERY_LIMIT and searched[:10] == list(many.titles)
    assert searched[10:20] == [f"Role {n} v0" for n in range(10)]  # each title's first variant


# "Preferred" is about the clearance in its own clause: a higher one that is only preferred leaves
# the required one standing, in whichever order and punctuation the sentence puts them.
@pytest.mark.parametrize(
    "text",
    [
        "Active Secret clearance required, TS/SCI preferred",
        "Must have an active Secret clearance (TS/SCI preferred).",
        "Must have an active Secret clearance (TS preferred).",
        "Must have an active Secret clearance [TS/SCI preferred].",
        "Must have an active Secret clearance, Top Secret or TS/SCI preferred.",
        "Must have an active Secret clearance (TS/SCI is a plus, polygraph desired).",
        "Active Secret clearance required; TS/SCI preferred.",
        "Active Secret clearance required (Top Secret strongly preferred).",
        "Active Secret clearance (TS/SCI highly preferred) is required.",
        "Active Secret clearance required - TS/SCI desired.",
        "Active Secret clearance required \u2013 TS/SCI desired.",
        "Active Secret clearance is required and TS/SCI is preferred.",
        "Active Secret clearance required or TS/SCI preferred.",
        "Active security clearance required, Top Secret a plus.",
        "Must hold an active Secret clearance, with TS/SCI a plus.",
        "Must hold an active Secret clearance with TS/SCI preferred.",
        "Must hold an active Secret clearance but Top Secret is desired.",
        "Must have an active Secret clearance, or higher clearance preferred.",
        "Must have an active TS/SCI clearance with polygraph preferred.",
        "Requires a degree, Python and an active Secret clearance, TS/SCI nice to have.",
        "Currently holds a Secret clearance, active TS/SCI desired.",
        "Must have an active Secret clearance, ability to obtain TS/SCI preferred.",
        "Must have an active Secret clearance, preferred: active TS/SCI.",
        "TS/SCI preferred, active Secret clearance required.",
        "Active TS/SCI preferred, active Secret clearance required.",
        "TS/SCI is a plus; must have an active Secret clearance.",
        "TS/SCI desired, but an active Secret clearance is required.",
        "Polygraph preferred, active Secret clearance required.",
    ],
)
def test_clearance_required_stands_when_a_higher_one_is_preferred(text):
    assert clearance_status(text) == "active"


@pytest.mark.parametrize(
    "text",
    [
        "Active Secret clearance preferred, TS/SCI a plus.",
        "Active Secret or TS/SCI clearance preferred.",
        "Active Secret clearance (TS/SCI preferred) a plus.",
        "Must have an active Secret clearance (preferred).",
        "Must have an active Secret clearance (strongly preferred).",
        "Must have an active Secret (or TS/SCI) clearance preferred.",
        "Must have a Secret clearance (active clearance preferred).",
        "Must be a US citizen with an active Secret clearance preferred.",
        "Requires a degree, active Secret clearance preferred.",
        "Requires a degree, active Secret clearance desired, active TS/SCI a plus.",
        "Requires a degree, active Secret or TS/SCI clearance desired.",
        "Requires a degree, active Secret, Top Secret or TS/SCI clearance desired.",
        "Requires a degree, active TS clearance with SCI preferred.",
        "Requires a degree (active Secret clearance a plus).",
        "Requires a degree, nice to have: active Secret clearance.",
        "Active Secret clearance preferred, degree required.",
        "Preferred: active Secret clearance, degree required.",
        "Must have an active Secret clearance, or be eligible for a Secret clearance preferred.",
        "Must hold an active Secret clearance or be able to obtain one, TS/SCI preferred.",
    ],
)
def test_clearance_that_is_itself_only_preferred_is_obtainable(text):
    assert clearance_status(text) == "obtainable"


# --- titles in any script, and C, C++ and C# ---

C_TITLES = ("C Developer", "C++ Developer", "C# Developer")


@pytest.mark.parametrize("wanted", C_TITLES)
def test_c_cpp_and_c_sharp_are_different_titles(wanted):
    assert [t for t in C_TITLES if Target((wanted,)).title_match(t)] == [wanted]
    assert all(is_variant(t, wanted) for t in C_TITLES if t != wanted)


@pytest.mark.parametrize(
    "wanted, title, matches",
    [
        ("C++ Developer", "Objective C Developer", False),
        ("C++ Developer", "Embedded Developer (C/C++)", True),
        ("C Developer", "Embedded Developer (C/C++)", True),
        ("C# Developer", "Developer, C#/.NET", True),
        ("C# Developer", "\uff23\uff03 Developer", True),  # full-width "C#"
        ("C++ Developer", "C++17 Developer", True),
        ("C++エンジニア", "組込みC++エンジニア", True),  # Japanese writes no spaces
        ("C++エンジニア", "C#エンジニア", False),
        ("AI", "AIエンジニア", True),
        # Any other sign only separates words.
        ("AI ML Engineer", "AI+ML Engineer", True),
        ("R&D Engineer", "Engineer, R & D", True),
        (".NET Developer", "NET Developer #1234", True),
        ("AI/ML Engineer", "ML/AI Engineers", True),
        ("iOS Developer", "iOS™ Developer", True),
        # Accents, case and Unicode forms make no difference.
        ("Café Manager", "CAFE MANAGER", True),
        ("Cafe Manager", "Cafe\u0301 Manager", True),
        ("Software Engineer", "Ｓｏｆｔｗａｒｅ　Ｅｎｇｉｎｅｅｒ", True),
        ("データエンジニア", "テ\u3099ータエンシ\u3099ニア", True),
        # Marks that spell a word tell it from another.
        ("ガス", "カス", False),
        ("की", "कु", False),
    ],
)
def test_a_survey_title_matches_by_its_words_in_any_form(wanted, title, matches):
    assert (Target((wanted,)).title_match(title) == wanted) is matches


SCRIPTS = (
    "ソフトウェアエンジニア",
    "Инженер-программист",
    "软件工程师",
    "소프트웨어 엔지니어",
    "مهندس برمجيات",
    "מהנדס תוכנה",
    "सॉफ्टवेयर इंजीनियर",
    "วิศวกรซอฟต์แวร์",
    "Μηχανικός Λογισμικού",
    "Kỹ sư phần mềm",
    "匠",
)


@pytest.mark.parametrize("title", SCRIPTS)
def test_a_title_in_any_script_matches_itself_and_no_other(title):
    target = Target((title,), "entry")
    for form in ("NFC", "NFD", "NFKC", "NFKD"):
        written = unicodedata.normalize(form, title)
        assert prefilter(job(written), target=target)
        assert prefilter(job(written.upper()), target=target)
    assert [t for t in SCRIPTS if target.title_match(t)] == [title]
    assert not is_variant(title, title) and is_variant(title, "Accountant")


@pytest.mark.parametrize("title", ["Sr. Cafe\u0301 Cook", "Ｓｅｎｉｏｒ Café Cook"])
def test_a_level_counts_in_any_unicode_form(title):
    cafe = Target(("Café Cook",), "entry")
    assert cafe.title_match(title) and not prefilter(job(title), target=cafe)
    assert prefilter(job(title), target=Target(cafe.titles, "senior"))
    assert not is_variant(title, "Café Cook")


def test_a_full_width_intern_title_is_an_internship():
    title = "Ａｃｃｏｕｎｔａｎｔ Ｉｎｔｅｒｎ"
    assert Target(("Accountant",), "entry").rule_match(title) is None
    assert Target(("Accountant",), "internship").rule_match(title) == ("Accountant", "intern")
