"""forms.summarize: which documents and essays an application form requires.

Labels are copied from live forms (Ashby, Greenhouse, Workable, Lever) seen in November 2026.
"""

import pytest

from job_pipeline.forms import Field, answer_limit, summarize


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


# Review findings: each label below was misclassified by an earlier version.


def test_an_essay_that_mentions_a_resume_or_cover_letter_is_still_an_essay():
    form = summarize(
        [
            Field("Resume", "file", True, "_systemfield_resume"),
            Field("What's something not on your resume that you're proud of?", "long", True),
        ]
    )
    assert (form.materials, form.essays) == (["Resume"], 1)
    form = summarize(
        [
            Field("Cover Letter", "file", False, "cover_letter"),
            Field("In lieu of a cover letter, please tell us why you want to join.", "long", True),
        ]
    )
    assert (form.materials, form.essays) == (["Cover Letter (optional)"], 1)


@pytest.mark.parametrize(
    "label",
    [
        "Why are you applying for this role?",
        "Why are you interested in applying for this position at Cohere?",
        "Describe a project you worked on at university.",
        "Describe your graduate research.",
        "What is your preferred programming language, and why?",
        "Name one technical decision you'd reverse and why.",
        "If you could work on any problem here, what would it be and why?",
        "What is the highest-level problem you have owned end to end?",
    ],
)
def test_essay_prompts_that_use_logistics_words_are_essays(label):
    assert summarize([Field(label, "long", True)]).essays == 1


@pytest.mark.parametrize(
    "label",
    [
        "Would you be willing to complete a take-home assignment?",
        "Are you open to a contract assignment?",
        "Have you completed the coding challenge?",
    ],
)
def test_yes_no_questions_about_a_take_home_are_not_essays(label):
    assert summarize([Field(label, "choice", True)]).essays == 0
    assert summarize([Field(label, "short", True)]).essays == 0


@pytest.mark.parametrize(
    "label",
    [
        "What is your timezone?",
        "What is your highest level of education?",
        "What is your English level?",
        "How would you rate your Python proficiency (1-10)?",
        "What is your preferred name?",
    ],
)
def test_short_factual_what_is_questions_are_not_essays(label):
    assert summarize([Field(label, "short", True)]).essays == 0


@pytest.mark.parametrize(
    "label",
    [
        "What's the most impressive thing you've built?",
        "What is the most impressive thing you have built?",
        "What motivated you to apply to OpenAI?",
        "What interests you about this role?",
        "How would you approach debugging a flaky distributed test?",
    ],
)
def test_short_prose_prompts_count_with_contractions_and_any_tense(label):
    assert summarize([Field(label, "short", True)]).essays == 1


# PR #6 review (Copilot).


@pytest.mark.parametrize("kind", ["short", "long"])
@pytest.mark.parametrize(
    "label", ["Describe your GitHub contributions", "Explain your portfolio projects"]
)
def test_prompts_that_explain_a_linked_resource_are_essays(label, kind):
    assert summarize([Field(label, kind, True)]).essays == 1


@pytest.mark.parametrize("label", ["Please share your LinkedIn", "GitHub profile URL"])
def test_plain_link_requests_stay_links(label):
    assert summarize([Field(label, "short", True)]).essays == 0


@pytest.mark.parametrize("kind", ["url", "short", "long"])
def test_a_conditional_take_home_is_not_an_essay(kind):
    assert summarize([Field("If yes, provide your coding challenge URL", kind, True)]).essays == 0


@pytest.mark.parametrize(
    "label", ["Do you have Python experience?", "Have you completed the coding challenge?",
              "Are you comfortable working on-site?"],
)  # fmt: skip
def test_yes_no_questions_in_text_boxes_are_not_essays(label):
    assert summarize([Field(label, "long", True)]).essays == 0


def test_a_yes_no_opening_that_asks_for_prose_is_an_essay():
    assert (
        summarize([Field("Can you describe a time you led a project?", "long", True)]).essays == 1
    )


def test_a_field_keeps_its_help_text_last_so_positional_calls_still_work():
    f = Field("Why us?", "long", True, "q1", "In 200 words or fewer.")
    assert (f.key, f.description) == ("q1", "In 200 words or fewer.")
    assert Field("Why us?", "long", True).description == ""


@pytest.mark.parametrize(
    ("label", "description", "limit"),
    [
        ("Why do you want to work at Acme?", "In 200 words or fewer.", (200, "words")),
        ("Why Acme? (max 150 words)", "", (150, "words")),
        (
            "Tell us about a project.",
            "Please keep it under 1,000 characters.",
            (1000, "characters"),
        ),
        ("Describe your research.", "Character limit: 500", (500, "characters")),
        ("Describe your research.", "Word limit of 300.", (300, "words")),
        ("Why us?", "A 250-word answer is plenty.", (250, "words")),
        ("Why us?", "150-200 words", (200, "words")),
        ("Why us?", "Between 100 to 300 words.", (300, "words")),
        ("Why us?", "Minimum 100 words, maximum 300 words.", (300, "words")),
        ("Why us?", "500 chars max", (500, "characters")),
        ("Tell us about 2 projects you shipped.", "", None),
        ("Why us?", "At least 50 words.", None),
        ("Why us?", "", None),
    ],
)
def test_answer_limit_reads_a_word_or_character_limit_from_the_question(label, description, limit):
    assert answer_limit(Field(label, "long", True, "q", description)) == limit
