import pytest

from job_scan.match import prefilter, rule_category, rule_deadline, rule_materials
from job_scan.models import Job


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
    )
    assert rule_materials(desc) == ["Resume", "Cover Letter", "Transcript"]
    assert rule_deadline(desc) == "March 3, 2027"
    assert rule_deadline("Start date: June 2027") == ""
