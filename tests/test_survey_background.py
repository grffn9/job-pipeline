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
