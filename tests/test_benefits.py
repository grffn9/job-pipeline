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
