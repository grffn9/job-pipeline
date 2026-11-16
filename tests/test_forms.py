"""forms.summarize: which documents and essays an application form requires.

Labels are copied from live forms (Ashby, Greenhouse, Workable, Lever) seen in November 2026.
"""

import pytest

from job_scan.forms import Field, summarize


def test_resume_and_optional_cover_letter_are_materials_not_essays():
    form = summarize(
        [
            Field("Name", "short", True, "_systemfield_name"),
            Field("Resume", "file", True, "_systemfield_resume"),
            Field("Cover Letter", "file", False, "cover_letter"),
        ]
    )
    assert (form.materials, form.essays) == (["Resume", "Cover Letter (optional)"], 0)


def test_a_required_cover_letter_and_other_documents():
    form = summarize(
        [
            Field("Resume/CV", "file", False, "resume"),
            Field("Cover letter", "long", True, "cover_letter"),  # Workable types it in
            Field("Unofficial Transcript", "file", True),
            Field("Writing sample", "file", False),
        ]
    )
    assert form.materials == ["Resume", "Cover Letter", "Transcript", "Writing Sample (optional)"]
    assert form.essays == 0


@pytest.mark.parametrize(
    "label",
    [
        "Why Anthropic?",
        "What are the most interesting aspects of Perplexity that you are excited to work on?",
        "How do you use AI in your day-to-day work? What are its underappreciated benefits?",
        "Why Hugging Face, and where would you make the biggest difference in this role?",
        "Share 2-3 of your open-source contributions with links (GitHub PRs, issues, or projects)",
    ],
)
def test_required_long_answers_are_essays(label):
    assert summarize([Field(label, "long", True)]).essays == 1


@pytest.mark.parametrize(
    "label",
    [
        "Please provide an example or evidence of your exceptional ability.",
        "What is your most significant technical achievement?",
        "Tell us about a project you are proud of",
    ],
)
def test_required_short_text_that_asks_for_prose_is_an_essay(label):
    assert summarize([Field(label, "short", True)]).essays == 1


@pytest.mark.parametrize(
    ("label", "kind"),
    [
        ("Github profile", "long"),  # Workable paragraph fields
        ("Linkedin", "long"),
        ("LinkedIn Profile", "short"),
        ("Website", "short"),
        ("Portfolio Link", "short"),
        ("Where can we find samples of your code?", "short"),
        ("When can you start a new role?", "short"),
        ("What full time job(s) are you applying for?", "long"),
        ("Please state your full legal name:", "short"),
        ("Expected salary", "short"),
        ("How did you hear about us?", "short"),
        ("If yes, what type of sponsorship?", "long"),
        ("If you selected other, please explain", "long"),
        ("Legal First Name", "short"),
        ("Current company", "short"),
        ("What is the address from which you plan on working?", "short"),
        ("Do you require visa sponsorship?", "choice"),
        ("Are you open to relocation for this role?", "choice"),
    ],
)
def test_required_fields_that_are_not_essays(label, kind):
    assert summarize([Field(label, kind, True)]).essays == 0


def test_optional_questions_never_count():
    form = summarize(
        [
            Field("Why do you want to work at Palantir?", "long", False),
            Field(
                "What has been your favorite project or proudest accomplishment? Why?",
                "long",
                False,
            ),
            Field("Additional Information", "long", False),
        ]
    )
    assert form.essays == 0


def test_a_required_take_home_exercise_counts_as_an_essay():
    assert summarize([Field("Exercise Submission (Shared URL)", "url", True)]).essays == 1
    assert summarize([Field("Personal website URL", "url", True)]).essays == 0


def test_resume_text_box_and_cover_letter_text_box_are_not_essays():
    # Greenhouse pairs each upload with a paste-in box under the same question.
    form = summarize(
        [
            Field("Resume/CV", "file", True, "resume"),
            Field("Cover Letter", "file", True, "cover_letter"),
        ]
    )
    assert (form.materials, form.essays) == (["Resume", "Cover Letter"], 0)


def test_every_essay_counts():
    form = summarize([Field(f"Why us, part {n}?", "long", True) for n in range(6)])
    assert form.essays == 6  # rank.effort caps the cost, not the count
