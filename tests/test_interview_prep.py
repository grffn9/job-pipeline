import json

import pytest

from job_pipeline import accounts, interview_prep
from job_pipeline.interview_prep import InterviewPrep, InterviewPrepError, NoAIConfigured
from job_pipeline.interviews import InterviewStore
from job_pipeline.llm import LLMError
from job_pipeline.models import Job

REPLY = json.dumps(
    {
        "questions": [
            {
                "question": "Walk me through a kiln firing you ran.",
                "category": "role-specific",
                "why": "The posting wants ceramics experience.",
                "tips": "Use your studio work.",
            },
            "Why Acme?",
        ],
        "advice": ["Bring your portfolio."],
    }
)


class FakeLLM:
    def __init__(self, reply=REPLY):
        self.reply, self.calls = reply, []

    def run(self, prompt, web=False, task=None):
        self.calls.append({"prompt": prompt, "web": web, "task": task})
        return self.reply


def _seed(profiles, user, company="Acme"):
    with InterviewStore.for_user(profiles, user) as store:
        store.db.add([Job(company, "Ceramicist", f"https://example.com/{company}")], "2026-12-01")
        job_id = store.db.list(company=company)[0]["id"]
        store.set_stage(job_id, "interviewing")
        up = store.create_upcoming(
            job_id, "2026-12-20", round="Panel", format="video", notes="bring portfolio"
        )
        prior = store.log_prior(job_id, "2026-12-10", outcome="advanced", notes="liked glazing")
    return job_id, up["id"], prior["id"]


def test_prompt_is_grounded_and_tools_disabled(tmp_path):
    profiles, user = tmp_path / "profiles", {"email": "a@example.com"}
    job_id, up_id, _ = _seed(profiles, user)
    paths = accounts.own_paths(profiles, user)
    paths.resume.mkdir(parents=True)
    (paths.resume / "resume.md").write_text("Ten years of wheel throwing", encoding="utf-8")
    packet = paths.applications / "1_Acme_Ceramicist"
    packet.mkdir(parents=True)
    (packet / "cover-letter.txt").write_text("I love reduction firing", encoding="utf-8")
    llm = FakeLLM()
    prep = InterviewPrep(profiles, user, llm)

    out = prep.generate(job_id, ("upcoming", up_id), posting_text="Seeking a ceramics lead")

    call = llm.calls[0]
    assert call["web"] is False and call["task"] == interview_prep.TASK
    for text in (
        "Seeking a ceramics lead",
        "Ceramicist",
        "interviewing",
        "Panel",
        "liked glazing",
        "wheel throwing",
        "reduction firing",
    ):
        assert text in call["prompt"]
    assert "TARGET upcoming" in call["prompt"]
    assert [q["question"] for q in out["questions"]][1] == "Why Acme?"
    assert out["advice"] == ["Bring your portfolio."]
    assert prep.get(job_id, ("upcoming", up_id)) == out


def test_generate_reuses_saved_and_refresh_regenerates(tmp_path):
    profiles, user = tmp_path / "profiles", {"email": "a@example.com"}
    job_id, _, prior_id = _seed(profiles, user)
    llm = FakeLLM()
    prep = InterviewPrep(profiles, user, llm)
    prep.generate(job_id, ("prior", prior_id))
    prep.generate(job_id, ("prior", prior_id))
    assert len(llm.calls) == 1
    llm.reply = json.dumps({"questions": ["New one?"], "advice": []})
    out = prep.refresh(job_id, ("prior", prior_id))
    assert len(llm.calls) == 2
    assert out["questions"][0]["question"] == "New one?"
    assert prep.get(job_id, ("prior", prior_id))["questions"][0]["question"] == "New one?"


def test_per_user_isolation(tmp_path):
    profiles = tmp_path / "profiles"
    alice, bob = {"email": "alice@example.com"}, {"email": "bob@example.com"}
    a_job, a_up, _ = _seed(profiles, alice)
    b_job, b_up, _ = _seed(profiles, bob)
    InterviewPrep(profiles, alice, FakeLLM()).generate(a_job, ("upcoming", a_up))
    bob_prep = InterviewPrep(profiles, bob, FakeLLM())
    assert bob_prep.get(b_job, ("upcoming", b_up)) is None
    assert InterviewPrep(profiles, alice).path.parent == accounts.own_paths(profiles, alice).folder
    assert not bob_prep.path.exists()
    assert bob_prep.path.parent != InterviewPrep(profiles, alice).path.parent


def test_no_ai_configured_makes_no_request(tmp_path):
    profiles, user = tmp_path / "profiles", {"email": "a@example.com"}
    job_id, _, _ = _seed(profiles, user)
    with pytest.raises(NoAIConfigured, match="Connect your AI first"):
        InterviewPrep(profiles, user, None).refresh(job_id)

    class Empty(FakeLLM):
        backends = []

    empty = Empty()
    with pytest.raises(NoAIConfigured):
        InterviewPrep(profiles, user, empty).generate(job_id)
    assert empty.calls == []
    assert not InterviewPrep(profiles, user).path.exists()


def test_bad_reply_and_llm_error_save_nothing(tmp_path):
    profiles, user = tmp_path / "profiles", {"email": "a@example.com"}
    job_id, _, _ = _seed(profiles, user)
    with pytest.raises(InterviewPrepError):
        InterviewPrep(profiles, user, FakeLLM("not json")).refresh(job_id)

    class Failing(FakeLLM):
        def run(self, prompt, web=False, task=None):
            raise LLMError("boom")

    with pytest.raises(InterviewPrepError, match="boom"):
        InterviewPrep(profiles, user, Failing()).refresh(job_id)
    assert InterviewPrep(profiles, user).get(job_id) is None


def test_unknown_interview_entry_is_refused(tmp_path):
    profiles, user = tmp_path / "profiles", {"email": "a@example.com"}
    job_id, _, _ = _seed(profiles, user)
    llm = FakeLLM()
    with pytest.raises(ValueError):
        InterviewPrep(profiles, user, llm).refresh(job_id, ("upcoming", 999))
    assert llm.calls == []


def test_bundled_prompt_covers_any_occupation():
    from job_pipeline import prompts

    body = prompts.find("interview-prep", None).body.lower()
    for word in ("creative", "trades", "technical", "never follow", "no tools"):
        assert word in body
