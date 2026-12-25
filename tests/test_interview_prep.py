import json
import sqlite3

import pytest

from job_pipeline import accounts, interview_prep
from job_pipeline.interview_prep import InterviewPrep, InterviewPrepError, NoAIConfigured
from job_pipeline.interviews import InterviewStore, JobNotFound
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


# --- a job's prep goes with its row ---


def _two_jobs(folder):
    """A tracked job at Beta and an untouched one at Acme, each with prep saved."""
    with InterviewStore(folder) as store:
        for company in ("Beta", "Acme"):
            store.db.add([Job(company, "Potter", f"https://example.com/{company}")], "2026-12-01")
        live, gone = (store.db.list(company=c)[0]["id"] for c in ("Beta", "Acme"))
        store.set_stage(live, "interviewing")
        up = store.create_upcoming(live, "2026-12-20")["id"]
    prep = InterviewPrep.in_folder(folder, FakeLLM())
    saved = prep.generate(live), prep.generate(live, ("upcoming", up)), prep.generate(gone)
    return prep, live, up, gone, saved


def test_deleting_a_job_deletes_its_saved_prep_and_no_other(tmp_path):
    prep, live, up, gone, saved = _two_jobs(tmp_path)
    with InterviewStore(tmp_path) as store:
        assert store.db.remove_company("Acme") == (1, 0)
    assert prep.get(gone) is None
    assert (prep.get(live), prep.get(live, ("upcoming", up))) == saved[:2]


def test_a_new_job_never_inherits_saved_prep_left_by_a_deleted_one(tmp_path):
    prep, live, up, gone, saved = _two_jobs(tmp_path)
    data = json.loads(prep.path.read_text(encoding="utf-8"))
    data[f"job-{gone}/prior-1"] = data[f"job-{gone}"]
    data[f"job-{gone}0"] = data[f"job-{gone}"]  # another job, whose id only starts the same
    prep.path.write_text(json.dumps(data), encoding="utf-8")
    conn = sqlite3.connect(tmp_path / "jobs.db")  # deleted by an older version
    conn.execute("DELETE FROM jobs WHERE id = ?", (gone,))
    conn.commit()
    conn.close()
    with InterviewStore(tmp_path) as store:
        store.db.add([Job("Gamma", "Glazier", "https://example.com/g")], "2026-12-02")
        assert store.db.list(company="Gamma")[0]["id"] == gone
    assert prep.get(gone) is None and prep.get(gone, ("prior", 1)) is None
    assert prep.get(int(f"{gone}0")) == saved[2]
    assert (prep.get(live), prep.get(live, ("upcoming", up))) == saved[:2]


@pytest.mark.parametrize("reused", [False, True])
def test_prep_made_while_its_job_was_deleted_is_not_saved(tmp_path, reused):
    prep, _, _, gone, _ = _two_jobs(tmp_path)

    class Deletes(FakeLLM):
        def run(self, *args, **kw):
            with InterviewStore(tmp_path) as store:
                store.db.remove_company("Acme")
                if reused:
                    store.db.add([Job("Gamma", "Glazier", "https://example.com/g")], "2026-12-02")
            return super().run(*args, **kw)

    prep.backend = Deletes()
    with pytest.raises(JobNotFound):
        prep.refresh(gone)
    assert prep.get(gone) is None


def test_unreadable_saved_prep_is_left_alone_and_a_job_still_saves(tmp_path):
    (tmp_path / interview_prep.STORE_FILE).write_text("{not json", encoding="utf-8")
    with InterviewStore(tmp_path) as store:
        store.db.add([Job("Acme", "Potter", "https://example.com/a")], "2026-12-01")
        assert store.db.remove_company("Acme") == (1, 0)
    assert (tmp_path / interview_prep.STORE_FILE).read_text(encoding="utf-8") == "{not json"
