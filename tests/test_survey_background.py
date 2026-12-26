"""The person's background as text, from their setup survey's answers (survey_background.py)."""

import pytest

from job_pipeline import survey_background
from job_pipeline.onboarding import ANSWERS_FILE, Onboarding


def test_the_background_is_the_experiences_education_skills_and_extra_notes():
    text = survey_background.from_answers(
        {
            "personal": {"name": "Ada Lovelace", "email": "ada@example.com"},
            "education": {
                "college": "Example Trade School",
                "majors": "Ceramics",
                "degree": "Certificate",
                "graduation": "May 2024",
                "licenses": "Kiln Operator #12",
                "skills": "glazing, wheel throwing",
            },
            "companies": [{"name": "Unwanted Corp", "selected": True}],
            "priorities": ["pay"],
            "experiences": [
                {
                    "title": "Studio potter",
                    "description": "Fired 200 pieces.",
                    "links": [],
                    "files": [],
                    "skills": ["reduction firing", "glazing"],
                }
            ],
            "extra": "Fluent in Spanish",
        }
    )
    for part in ("Example Trade School", "Ceramics", "Certificate", "May 2024", "Kiln Operator #12",
                 "Studio potter", "Fired 200 pieces.", "reduction firing", "wheel throwing",
                 "Fluent in Spanish"):  # fmt: skip
        assert part in text
    for part in ("Unwanted Corp", "ada@example.com", "pay"):
        assert part not in text


def test_an_experience_says_where_and_when_it_was():
    job = {"title": "Studio potter", "description": "Fired 200 pieces.",
           "company": "Clay House", "start": "2024-06", "end": "present"}  # fmt: skip
    text = survey_background.from_answers({"experiences": [job]})
    assert "Studio potter\nClay House, Jun 2024 to Present\nFired 200 pieces." in text


def test_every_long_experience_keeps_a_share_of_the_limit():
    experiences = [{"title": f"Role {n}", "description": f"{n} " * 2000} for n in range(25)]
    experiences.append({"title": "Short one", "description": "Kept whole."})
    answers = {
        "education": {"college": "Example University", "skills": "Python"},
        "experiences": experiences,
        "extra": "z" * 4000,
    }
    text = survey_background.from_answers(answers, limit=8000)
    assert len(text) <= 8000
    assert "Example University" in text and "Python" in text and "Kept whole." in text
    assert all(f"Role {n}" in text for n in range(25))


@pytest.mark.parametrize("answers", [{}, {"education": None, "experiences": "x", "extra": 3}])
def test_no_usable_answers_is_no_background(answers):
    assert survey_background.from_answers(answers) == ""


def test_the_background_is_read_from_a_survey_folder(tmp_path):
    assert survey_background.read(tmp_path / "none") == ""
    Onboarding(tmp_path).answer(
        "experiences", [{"title": "Studio potter", "description": "Fired 200 pieces."}]
    )
    assert "Fired 200 pieces." in survey_background.read(tmp_path)
    (tmp_path / ANSWERS_FILE).write_text("{not json", encoding="utf-8")
    assert survey_background.read(tmp_path) == ""


def test_a_figure_is_never_cut_in_half_wherever_the_cut_falls():
    text = "Raised sales to $1,250,000 in 2024"
    words = text.split()
    whole = {" ".join(words[:n]) + "…" for n in range(len(words))}
    cuts = [survey_background.cut(text, limit) for limit in range(1, len(text))]
    assert set(cuts) == whole
    assert all(len(c) <= limit for limit, c in enumerate(cuts, start=1))
    assert survey_background.cut(text, len(text)) == text
    assert survey_background.cut(text, 0) == ""


def test_a_long_run_without_spaces_is_cut_inside_but_not_within_a_number():
    text = "Potter " + "窯" * 150 + "1,250,000" + "円" * 50
    assert survey_background.cut(text, 162) == "Potter " + "窯" * 150 + "…"
    assert survey_background.cut(text, 111) == "Potter " + "窯" * 103 + "…"


def _is_whole_words_of(short: str, text: str) -> bool:
    return short.endswith("…") and text.startswith(short[:-1] + " ")


def test_long_experiences_are_each_cut_at_a_word_and_marked():
    abouts = [f"{'x' * n} " + "Grew sales to $1,250,000 a year. " * 10 for n in range(1, 26)]
    text = survey_background.from_answers(
        {"experiences": [{"title": "Lead", "description": about} for about in abouts]}, 8000
    )
    got = [entry.split("\n", 1)[1] for entry in text.split("\n\n")[1:]]
    assert len(text) <= 8000 and len(got) == 25
    assert all(_is_whole_words_of(g, a) for g, a in zip(got, abouts, strict=True))


def test_long_skills_and_extra_notes_are_cut_at_a_word_and_marked():
    skills = ["wheel throwing"] * 100
    job = {"title": "Potter", "skills": skills}
    text = survey_background.from_answers({"experiences": [job]})
    used = text.split("Skills used: ")[1]
    assert _is_whole_words_of(used, ", ".join(skills)) and len(used) <= 1000

    extra = "Sold $1,250,000 of pots. " * 40
    for limit in range(100, 130):
        text = survey_background.from_answers({"extra": extra}, limit)
        assert _is_whole_words_of(text, f"Also: {extra}") and len(text) <= limit
