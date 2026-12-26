import pytest

from job_pipeline import benefits


@pytest.mark.parametrize(
    "text, kinds",
    [
        ("We offer a 401(k) with company match.", ["retirement"]),
        ("401k matching up to 4%", ["retirement"]),
        ("403(b) plan and a pension", ["retirement"]),
        ("Retirement savings plan with employer contributions", ["retirement"]),
        ("Medical, dental and vision insurance", ["health"]),
        ("Comprehensive health insurance for you and your family", ["health"]),
        ("Healthcare benefits from day one", ["health"]),
        ("Generous PTO and paid holidays", ["pto"]),
        ("Unlimited vacation", ["pto"]),
        ("16 weeks of paid parental leave", ["pto"]),
        (
            "Benefits: medical, dental, vision; 401(k) match; 20 days paid time off.",
            ["retirement", "health", "pto"],
        ),
    ],
)
def test_found_names_each_benefit_the_posting_lists(text, kinds):
    assert benefits.found(text) == kinds


@pytest.mark.parametrize(
    "text",
    [
        "",
        "We build healthcare software for hospitals.",
        "Work on medical imaging models with our vision team.",
        "Experience with 4010 controllers.",
        "Optimize photo uploads.",  # "pto" inside a word
        "Join our health-tech startup and plan the roadmap.",
    ],
)
def test_found_ignores_text_that_only_mentions_the_words(text):
    assert benefits.found(text) == []


def test_score_counts_the_kinds_listed_from_0_to_3():
    assert benefits.score("") == 0
    assert benefits.score("PTO") == 1
    assert benefits.score("PTO, more PTO and unlimited vacation") == 1  # one kind, once
    assert benefits.score("Medical insurance and PTO") == 2
    assert benefits.score("401(k) match, medical insurance, PTO") == benefits.MAX_SCORE == 3


def test_score_accepts_a_missing_description():
    assert benefits.score(None) == 0


@pytest.mark.parametrize(
    "text",
    [
        "This role does not include health insurance, a 401(k) or paid time off.",
        "Does not include health insurance, paid time off, and retirement benefits.",
        "We do not currently offer health insurance.",
        "No health insurance.",
        "No pension, PTO or dental insurance.",
        "No visa sponsorship or health insurance.",
        "Contractors aren’t eligible for paid holidays.",
        "It does not include bonuses, medical coverage or equity.",
        "Health insurance and PTO are not included.",
        "Health insurance is not provided.",
        "Hourly pay, without a 401(k).",
    ],
)
def test_found_ignores_benefits_the_posting_says_it_lacks(text):
    assert benefits.found(text) == []


@pytest.mark.parametrize(
    "text, kinds",
    [
        ("No cap on bonuses, health insurance included.", ["health"]),
        ("No cap on bonuses, health insurance or a cash allowance.", ["health"]),
        ("No-cost health insurance", ["health"]),
        ("No health insurance premiums", ["health"]),
        ("No 401(k) vesting period and no PTO blackout dates", ["retirement", "pto"]),
        ("We don't limit paid time off.", ["pto"]),
        ("There is no waiting period for medical coverage.", ["health"]),
        ("Not only health insurance but a 401(k).", ["retirement", "health"]),
        ("We offer not just PTO but a pension.", ["retirement", "pto"]),
        ("No pension, but health insurance and PTO.", ["health", "pto"]),
        ("No travel, health insurance and PTO.", ["health", "pto"]),
        ("We do not offer visa sponsorship, and health insurance is included.", ["health"]),
        ("We do not offer equity but do offer a 401(k).", ["retirement"]),
        ("We do not offer relocation. Health insurance and a 401(k).", ["retirement", "health"]),
        ("Sponsorship: No\nHealth insurance", ["health"]),
        ("We offer PTO, and health insurance is not included.", ["pto"]),
        ("Health insurance is not offered until day 30.", ["health"]),
        ("No degree required, paid time off", ["pto"]),
    ],
)
def test_a_negation_of_something_else_leaves_the_benefits_counted(text, kinds):
    assert benefits.found(text) == kinds
