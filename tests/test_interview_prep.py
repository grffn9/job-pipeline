import json
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from test_packet_upload import docx_bytes, pdf_bytes

from job_pipeline import accounts, apply, file_retry, interview_prep
from job_pipeline.interview_prep import InterviewPrep, InterviewPrepError, NoAIConfigured
from job_pipeline.interviews import InterviewStore, JobNotFound
from job_pipeline.llm import LLMError
from job_pipeline.models import Job
from job_pipeline.onboarding import Onboarding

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


# --- saving never loses what is saved already ---


def test_two_refreshes_finishing_together_both_keep_their_prep(tmp_path, monkeypatch):
    _, live, _, gone, _ = _two_jobs(tmp_path)
    together = threading.Barrier(2, timeout=30)
    store, read_text = tmp_path / interview_prep.STORE_FILE, Path.read_text

    class Together(FakeLLM):
        def run(self, *args, **kw):
            together.wait()
            return super().run(*args, **kw)

    def slow_read(self, *args, **kw):
        text = read_text(self, *args, **kw)
        if self == store:
            time.sleep(0.3)  # long enough for the other save to land in between without the lock
        return text

    def refresh(job_id):
        reply = json.dumps({"questions": [f"New for {job_id}?"], "advice": []})
        return InterviewPrep.in_folder(tmp_path, Together(reply)).refresh(job_id)

    monkeypatch.setattr(Path, "read_text", slow_read)
    with ThreadPoolExecutor(2) as pool:
        made = list(pool.map(refresh, (live, gone)))
    prep = InterviewPrep.in_folder(tmp_path)
    assert [prep.get(live), prep.get(gone)] == made


def test_a_refused_read_changes_nothing(tmp_path, monkeypatch):
    prep, live, _, _, _ = _two_jobs(tmp_path)
    before, read_text = prep.path.read_bytes(), Path.read_text

    def refused(self, *args, **kw):
        if self == prep.path:
            raise PermissionError(13, "in use")
        return read_text(self, *args, **kw)

    monkeypatch.setattr(file_retry, "WAIT", 0)
    monkeypatch.setattr(Path, "read_text", refused)
    with pytest.raises(PermissionError):
        prep.refresh(live)
    assert prep.path.read_bytes() == before


@pytest.mark.parametrize("damaged", [b'{"job-1": {"questions": [', b"[]", b"\xff\xfe{}"])
def test_a_damaged_file_is_kept_aside_when_new_prep_is_saved(tmp_path, damaged):
    prep, live, _, _, _ = _two_jobs(tmp_path)
    for _ in range(2):  # damaged again later: the copy kept first stays too
        prep.path.write_bytes(damaged)
        assert prep.get(live) is None
        assert prep.refresh(live) == prep.get(live)
    kept = sorted(tmp_path.glob("interview_prep.damaged-*.json"))
    assert [p.read_bytes() for p in kept] == [damaged, damaged]


# --- what the prep is grounded in ---


def _prompt(prep, job_id, **kw):
    prep.backend = FakeLLM()
    prep.refresh(job_id, **kw)
    return prep.backend.calls[0]["prompt"]


def _tracked(folder):
    with InterviewStore(folder) as store:
        store.db.add([Job("Acme", "Potter", "https://example.com/1")], "2026-12-01")
        return store.db.list()[0]["id"]


def _set(folder, job_id, **fields):
    with InterviewStore(folder) as store, store.db.write():
        store.db.set_fields(job_id, **fields)


def _description(folder, name, text):
    packet = folder / "applications" / name
    packet.mkdir(parents=True)
    (packet / "job_description.md").write_text(text, encoding="utf-8")
    return packet


def test_prep_without_a_packet_uses_the_survey_of_that_account_only(tmp_path):
    for name in ("alice", "bob"):
        Onboarding(tmp_path / name / "onboarding").answer(
            "experiences", [{"title": f"{name}'s studio", "description": f"Work by {name}"}]
        )
    Onboarding(tmp_path / "alice" / "onboarding").answer(
        "education", {"college": "Example Trade School", "skills": "glazing"}
    )
    job_id = _tracked(tmp_path / "alice")
    prompt = _prompt(InterviewPrep.in_folder(tmp_path / "alice"), job_id)
    for text in ("Work by alice", "Example Trade School", "glazing"):
        assert text in prompt
    assert "bob" not in prompt


RESUME = "Threw pots at Kiln House."


def _with_resume(folder, name, data):
    """A tracked job in an account whose survey has an uploaded resume and no experiences."""
    Onboarding(folder / "onboarding").save_file("resume", name, data)
    return _tracked(folder)


@pytest.mark.parametrize("kind", ["docx", "pdf", "txt", "md"])
def test_without_experiences_the_uploaded_resume_is_background(tmp_path, caplog, kind):
    caplog.set_level(logging.DEBUG)
    made = {"docx": docx_bytes(tmp_path, RESUME), "pdf": pdf_bytes(RESUME)}
    data = made.get(kind, RESUME.encode())
    job_id = _with_resume(tmp_path, f"mine.{kind}", data)
    prep = InterviewPrep.in_folder(tmp_path)
    prompt = _prompt(prep, job_id)
    background = prompt.split("<background>")[1].split("</background>")[0]
    assert "Uploaded resume:" in background and background.count(RESUME) == 1
    assert prep.backend.calls[0]["web"] is False
    assert prep.backend.calls[0]["task"] == interview_prep.TASK
    assert RESUME not in caplog.text


def test_with_experiences_the_uploaded_resume_is_only_a_style_guide(tmp_path):
    job_id = _with_resume(tmp_path, "mine.txt", RESUME.encode())
    Onboarding(tmp_path / "onboarding").answer(
        "experiences", [{"title": "Studio lead", "description": "Ran the glaze lab"}]
    )
    prompt = _prompt(InterviewPrep.in_folder(tmp_path), job_id)
    assert "Ran the glaze lab" in prompt and RESUME not in prompt


def test_a_long_uploaded_resume_is_cut_to_its_own_share(tmp_path):
    job_id = _with_resume(tmp_path, "mine.txt", b"\xc3\xa9" * 20_000)
    (tmp_path / "resume").mkdir()
    (tmp_path / "resume" / "notes.md").write_text("Ten years of throwing", encoding="utf-8")
    prompt = _prompt(InterviewPrep.in_folder(tmp_path), job_id)
    assert 0 < prompt.count("\u00e9") <= interview_prep.BACKGROUND_CHARS
    assert "Ten years of throwing" in prompt


@pytest.mark.parametrize("pad", range(12))
def test_long_resumes_are_cut_at_a_word_and_marked(tmp_path, pad):
    sales = "x" * pad + " $1,250,000" * 1000
    job_id = _with_resume(tmp_path, "mine.txt", sales.encode())
    (tmp_path / "resume").mkdir()
    (tmp_path / "resume" / "notes.md").write_text(sales, encoding="utf-8")
    prompt = _prompt(InterviewPrep.in_folder(tmp_path), job_id)
    figures = [w for w in prompt.split() if w.startswith("$")]
    assert set(figures) == {"$1,250,000", "$1,250,000…"}
    assert figures.count("$1,250,000…") == 2  # the uploaded resume's and the folder's


@pytest.mark.parametrize("name", ["mine.docx", "mine.pdf", "mine.rtf"])
def test_an_uploaded_resume_that_cant_be_read_still_gives_prep(tmp_path, name):
    made = {"mine.docx": docx_bytes(tmp_path, RESUME), "mine.pdf": pdf_bytes(RESUME)}
    job_id = _with_resume(tmp_path, name, made.get(name, b"{\\rtf1 Threw pots}"))
    if name in made:  # damaged since it was uploaded
        (tmp_path / "onboarding" / f"resume{Path(name).suffix}").write_bytes(made[name][:40])
    prep = InterviewPrep.in_folder(tmp_path)
    assert "Uploaded resume" not in _prompt(prep, job_id)
    assert prep.get(job_id)["questions"]


def test_the_packets_saved_posting_is_sent_once_and_not_read_again(tmp_path):
    job_id = _tracked(tmp_path)
    _description(tmp_path, f"{job_id}_Acme_Potter", "Seeking a kiln lead")
    prompt = _prompt(
        InterviewPrep.in_folder(tmp_path), job_id, read_posting=lambda row: pytest.fail("read")
    )
    assert prompt.count("Seeking a kiln lead") == 1
    assert "Posting text:\nSeeking a kiln lead" in prompt


def test_a_saved_posting_is_found_after_the_title_is_corrected(tmp_path):
    job_id = _tracked(tmp_path)
    folder = _description(tmp_path, f"{job_id}_Acme_Potter", "Seeking a kiln lead").name
    with InterviewStore(tmp_path) as store:
        store.db.set_posting_folder(job_id, folder)
        store.db.update(job_id, title="Kiln Lead")
    prompt = _prompt(
        InterviewPrep.in_folder(tmp_path), job_id, read_posting=lambda row: pytest.fail("read")
    )
    assert "Posting text:\nSeeking a kiln lead" in prompt


@pytest.mark.parametrize("below", ["", "Pasted: lead our studio"])
def test_an_unread_packet_posting_is_read_again_unless_pasted_below_the_stub(tmp_path, below):
    job_id = _tracked(tmp_path)
    stub = f"# Potter at Acme\n\n{apply.STUB_MARKER}, then run it again. -->\n{below}"
    _description(tmp_path, f"{job_id}_Acme_Potter", stub)
    prompt = _prompt(InterviewPrep.in_folder(tmp_path), job_id, read_posting=lambda row: "Fresh")
    assert f"Posting text:\n{below or 'Fresh'}" in prompt
    assert apply.STUB_MARKER not in prompt


def test_a_job_without_a_packet_has_its_posting_read(tmp_path):
    job_id = _tracked(tmp_path)
    prompt = _prompt(
        InterviewPrep.in_folder(tmp_path), job_id, read_posting=lambda row: f"Read {row['url']}"
    )
    assert "Posting text:\nRead https://example.com/1" in prompt


def test_a_posting_that_cant_be_read_still_gives_prep(tmp_path):
    def fails(row):
        raise OSError("no network")

    job_id = _tracked(tmp_path)
    prep = InterviewPrep.in_folder(tmp_path)
    assert "Posting text:" not in _prompt(prep, job_id, read_posting=fails)
    assert prep.get(job_id)["questions"]


@pytest.mark.parametrize("status", ["ready", "interviewing"])
def test_a_job_whose_title_and_company_were_corrected_keeps_its_packet(tmp_path, status):
    job_id = _tracked(tmp_path)
    name = f"{job_id}_Acme_Potter"
    packet = _description(tmp_path, name, "Seeking a kiln lead")
    (packet / "answers.md").write_text("I love reduction firing", encoding="utf-8")
    _set(tmp_path, job_id, status=status, packet=name, title="Senior Ceramicist", company="Acme Co")
    prompt = _prompt(InterviewPrep.in_folder(tmp_path), job_id)
    assert "Seeking a kiln lead" in prompt and "reduction firing" in prompt


def test_only_the_packets_own_documents_are_background(tmp_path):
    job_id = _tracked(tmp_path)
    packet = _description(tmp_path, f"{job_id}_Acme_Potter", "Seeking a kiln lead")
    (packet / "answers.md").write_text("Current answer", encoding="utf-8")
    for folder in (".work", "old-1"):
        (packet / folder).mkdir()
        (packet / folder / "prompt.md").write_text(f"Left in {folder}", encoding="utf-8")
    prompt = _prompt(InterviewPrep.in_folder(tmp_path), job_id)
    assert "Current answer" in prompt and "Left in" not in prompt


def test_nothing_outside_the_accounts_folder_is_read(tmp_path):
    folder, other = tmp_path / "alice", tmp_path / "bob"
    job_id = _tracked(folder)
    (folder / "applications").mkdir()
    _description(other, "1_Bob", "Bob's posting")
    (other / "applications" / "1_Bob" / "answers.md").write_text("Bob's answer", encoding="utf-8")
    prep = InterviewPrep.in_folder(folder)
    _set(folder, job_id, packet="../../bob/applications/1_Bob")
    assert "Bob's" not in _prompt(prep, job_id)

    packet = folder / "applications" / f"{job_id}_Acme_Potter"
    packet.mkdir()
    try:
        for name in ("job_description.md", "answers.md"):
            (packet / name).symlink_to(other / "applications" / "1_Bob" / name)
    except OSError:
        pytest.skip("this account can't make symbolic links")
    assert "Bob's" not in _prompt(prep, job_id)
