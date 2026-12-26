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


@pytest.mark.parametrize(
    "text",
    [
        "Travel Required: None",
        "Travel required: 0%",
        "Travel Required: No\nClearance: Secret",
        "Is travel required? No.",
        "0% travel",
        "Travel up to 0%",
        "No required travel",
        "No extensive travel.",
        "This role does not require frequent travel.",
        "no weekend work",
        "No weekend work required.",
        "Weekend work is not required.",
        "Weekend work required: None",
        "No nights and weekends",
        "No evening or weekend work.",
        "No travel or weekend work required.",
        "You'll never work weekends.",
    ],
)
def test_negated_travel_and_weekend_wording_does_not_count_against(text):
    assert balance.found(text) == ([], [])


@pytest.mark.parametrize(
    "text, signals",
    [
        ("50% travel required", ["travel"]),
        ("Weekend work required.", ["pace"]),
        ("Not only weekdays but weekend work.", ["pace"]),
        ("You'll work not only weekdays but nights and weekends.", ["pace"]),
        ("Not only nights and weekends but extensive travel.", ["travel", "pace"]),
        ("No remote work; 50% travel.", ["travel"]),
        ("No remote work, weekend work required.", ["pace"]),
        ("No weekend work, 50% travel.", ["travel"]),
        ("No travel, weekend work required.", ["pace"]),
        ("Remote: No\nTravel required: 50%", ["travel"]),
        ("Travel required: no more than 25%.", ["travel"]),
        ("Travel required: no remote work.", ["travel"]),
        ("Travel required: 0% - 25%", ["travel"]),
        ("Travel 0% to 25%", ["travel"]),
        ("10% travel", ["travel"]),
        ("Travel required: 100%", ["travel"]),
        ("Travel required. No relocation.", ["travel"]),
    ],
)
def test_a_negation_of_something_else_leaves_the_signal_counted(text, signals):
    assert balance.found(text) == ([], signals)


@pytest.mark.parametrize(
    "text",
    [
        "On-call support is not required.",
        "On-call shifts are not required.",
        "On-call support isn't required.",
        "No long hours.",
        "This job does not require long hours.",
        "No extended working hours or weekend work.",
        "This role does not offer flexible hours.",
        "No flexible schedules.",
        "We don't have a four-day week or flextime.",
    ],
)
def test_a_denied_signal_counts_neither_way(text):
    assert balance.found(text) == ([], [])


@pytest.mark.parametrize(
    "text, good, bad",
    [
        ("No travel, flexible hours.", ["flexible"], []),
        ("No set schedule: flexible hours.", ["flexible"], []),
        ("Not only flexible hours but a four-day week.", ["flexible", "four_day_week"], []),
        ("No on-call, flexible hours.", ["flexible", "no_on_call"], []),
        ("No long hours, but on-call support.", [], ["on_call"]),
        ("Not only long hours but travel required.", [], ["travel", "pace"]),
        ("On-call support is required. Travel is not required.", [], ["on_call"]),
    ],
)
def test_a_negation_of_something_else_leaves_both_leans_counted(text, good, bad):
    assert balance.found(text) == (good, bad)
