import pytest

from job_pipeline import growth


@pytest.mark.parametrize(
    "text, kinds",
    [
        ("Every new hire joins our mentorship program.", ["mentorship"]),
        ("You'll be paired with a dedicated mentor.", ["mentorship"]),
        ("Receive 1:1 mentorship from senior researchers.", ["mentorship"]),
        ("You will be mentored by staff engineers.", ["mentorship"]),
        ("$2,000 annual learning stipend", ["learning"]),
        ("Professional development budget for courses and books", ["learning"]),
        ("Tuition reimbursement up to $5,250 a year", ["learning"]),
        ("A conference budget, and time to attend conferences", ["learning"]),
        ("Learning & development allowance", ["learning"]),
        ("Join our two-year rotational program across three teams.", ["program"]),
        ("Our New Grad Program starts in July.", ["program"]),
        ("The AI Residency program is a one-year role.", ["program"]),
        ("An early-career program with a cohort of peers", ["program"]),
        ("A published career ladder and twice-yearly promotion cycles", ["advancement"]),
        ("Clear path to promotion", ["advancement"]),
        ("Career development opportunities", ["advancement"]),
        (
            "Mentorship program, a learning stipend, rotations through our rotational program "
            "and a clear career path.",
            ["mentorship", "learning", "program", "advancement"],
        ),
    ],
)
def test_found_names_each_growth_signal_the_posting_lists(text, kinds):
    assert growth.found(text) == kinds


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Join a growth-stage company backed by top investors.",
        "We're a hypergrowth startup.",
        "You'll sit on the Growth team and drive user growth.",
        "Growth marketing experience is a plus.",
        "You will mentor junior engineers and provide mentorship to interns.",
        "Manage the model training budget across GPU clusters.",
        "Currently enrolled in a graduate program in computer science.",
        "Support our drug development program.",
        "Present your research at top conferences.",
        "Visit our career site to apply.",
    ],
)
def test_found_ignores_text_that_only_mentions_the_words(text):
    assert growth.found(text) == []


def test_score_counts_the_signals_listed_from_0_to_4():
    assert growth.score("") == 0
    assert growth.score("A learning stipend") == 1
    assert growth.score("A learning stipend and a conference budget") == 1  # one kind, once
    assert growth.score("Mentorship program and a learning stipend") == 2
    text = "Mentorship program, learning stipend, new grad program, career ladder"
    assert growth.score(text) == growth.MAX_SCORE == 4


def test_score_accepts_a_missing_description():
    assert growth.score(None) == 0


@pytest.mark.parametrize(
    "text",
    [
        "There is no mentorship program.",
        "There is no formal mentorship program or learning stipend.",
        "We do not have a career ladder.",
        "This is not a rotational program.",
        "We don't offer tuition reimbursement, a mentorship program or a conference budget.",
        "You won't receive mentorship from senior staff.",
        "A mentorship program is not available.",
    ],
)
def test_found_ignores_signals_the_posting_says_it_lacks(text):
    assert growth.found(text) == []


@pytest.mark.parametrize(
    "text, kinds",
    [
        ("No experience needed: join our mentorship program.", ["mentorship"]),
        ("No limit on your learning budget.", ["learning"]),
        ("Not only a mentorship program but a learning stipend.", ["mentorship", "learning"]),
        (
            "No bureaucracy, a clear career path and a learning stipend.",
            ["learning", "advancement"],
        ),
        ("We don't have a dress code, but we have a mentorship program.", ["mentorship"]),
        ("There is no mentorship program yet, but a learning stipend.", ["learning"]),
    ],
)
def test_a_negation_of_something_else_leaves_the_signal_counted(text, kinds):
    assert growth.found(text) == kinds
