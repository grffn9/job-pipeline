import pytest

from job_pipeline import balance


@pytest.mark.parametrize(
    "text, signals",
    [
        ("Flexible hours so you can work when you're at your best.", ["flexible"]),
        ("We offer flexible schedules.", ["flexible"]),
        ("Flexible working hours and flextime.", ["flexible"]),
        ("No on-call: we have a dedicated SRE team.", ["no_on_call"]),
        ("This role has no on call rotation.", ["no_on_call"]),
        ("We work a four-day week.", ["four_day_week"]),
        ("4 day work week, 32-hour weeks", ["four_day_week"]),
        ("Core hours are 10am-3pm ET.", ["core_hours"]),
        ("Core working hours: 11-4 Pacific", ["core_hours"]),
    ],
)
def test_found_names_each_positive_signal(text, signals):
    assert balance.found(text) == (signals, [])


@pytest.mark.parametrize(
    "text, signals",
    [
        ("You'll join the on-call rotation.", ["on_call"]),
        ("Participate in on call support for production.", ["on_call"]),
        ("Travel required to customer sites.", ["travel"]),
        ("Travel up to 50% of the time.", ["travel"]),
        ("This role involves extensive travel.", ["travel"]),
        ("Willingness to travel to customer sites.", ["travel"]),
        ("Thrive in a fast-paced environment.", ["pace"]),
        ("Comfortable with long hours near launches.", ["pace"]),
        ("Occasional nights and weekends.", ["pace"]),
    ],
)
def test_found_names_each_negative_signal(text, signals):
    assert balance.found(text) == ([], signals)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "We build travel booking software.",  # the travel industry, not a travel requirement
        "Flexible time off and a 401(k).",  # PTO is the benefits key, not balance
        "Remote or hybrid: flexible work location.",  # the location key measures this
        "Build fast inference paths.",
        "We call our on-device models from the app.",
        "No travel required.",
    ],
)
def test_found_ignores_text_with_no_balance_signal(text):
    assert balance.found(text) == ([], [])


def test_no_on_call_is_not_also_on_call():
    assert balance.found("No on-call rotation, ever.") == (["no_on_call"], [])


def test_score_is_the_positive_signals_minus_the_negative_ones():
    assert balance.score("") == 0
    assert balance.score("Flexible hours.") == 1
    assert balance.score("Flexible hours, flexible schedules.") == 1  # one signal, once
    assert balance.score("Fast-paced, with an on-call rotation.") == -2
    assert balance.score("Flexible hours in a fast-paced team.") == 0  # mixed: no lean
    text = "Flexible hours, core hours 10-3, a four-day week and no on-call."
    assert balance.score(text) == balance.MAX_SCORE == 4
    text = "On-call rotation, travel up to 75%, long hours."
    assert balance.score(text) == balance.MIN_SCORE == -3


def test_score_accepts_a_missing_description():
    assert balance.score(None) == 0
