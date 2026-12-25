"""Rating stored jobs' mission fit again after the causes change (mission.py), with a fake AI."""

import pytest

from job_pipeline import apply, cli, llm, mission, router
from job_pipeline.db import JobDB
from job_pipeline.models import Job

OLD, NEW = "clean energy", "public health"


class Rater:
    """Plays llm.rate_mission: scores every job, or only the companies in answers."""

    def __init__(self, score=5, answers=None, before=None):
        self.score, self.answers, self.before = score, answers, before
        self.batches = []

    def __call__(self, jobs, causes, backend=None):
        self.batches.append([j.company for j in jobs])
        self.seen = {j.company: j.description for j in jobs}
        if self.before:
            self.before()
        for j in jobs:
            if self.answers is None or j.company in self.answers:
                j.mission, j.mission_causes = self.score, llm.causes_key(causes)

    @property
    def asked(self):
        return sorted(c for batch in self.batches for c in batch)


def rated(company, causes=OLD, score=2):
    return Job(company, "AI Engineer", f"https://{company}/1", mission=score,
               mission_causes=llm.causes_key(causes))  # fmt: skip


@pytest.fixture
def jobs(tmp_path):
    """A database of the jobs given, by company: its opener, and what each row now holds."""

    class Jobs:
        path = tmp_path / "jobs.db"
        apps = tmp_path / "apps"

        def save(self, *found):
            with JobDB(self.path) as db:
                db.add(list(found), "2026-11-01")

        def open(self):
            return JobDB(self.path, create=False)

        def row(self, company):
            with self.open() as db:
                every = [*db.list(), *db.list(removed=True)]
            return next(r for r in every if r["company"] == company)

        def scores(self):
            with self.open() as db:
                every = [*db.list(), *db.list(removed=True)]
            return {r["company"]: r["mission"] for r in every}

        def rerate(self, rate, causes=NEW):
            return mission.rerate(self.open, causes, rate, self.apps)

    return Jobs()


def test_jobs_rated_against_other_causes_are_rated_again(jobs):
    jobs.save(rated("acme"), rated("beta", NEW), Job("cora", "AI Engineer", "https://cora/1"))
    rate = Rater()
    assert jobs.rerate(rate) == mission.Rerated(stale=2, rated=2)
    assert rate.asked == ["acme", "cora"]  # beta's score is already for these causes
    assert jobs.scores() == {"acme": 5, "beta": 2, "cora": 5}
    assert "mission" not in jobs.row("acme")["edited"]  # a scan's score, not a correction
    again = Rater()
    assert jobs.rerate(again, " Public  HEALTH ") == mission.Rerated()  # nothing left to do
    assert again.batches == []


def test_corrected_removed_and_started_jobs_are_left_alone(jobs):
    jobs.save(*(rated(c) for c in ("fixed", "gone", "applied", "built", "plain")))
    ids = {c: jobs.row(c)["id"] for c in jobs.scores()}
    with jobs.open() as db:
        db.edit(ids["fixed"], "2026-11-02", mission="4")
        db.remove(ids["gone"], "2026-11-02")
        db.edit(ids["applied"], "2026-11-02", status="applied")
        db.mark_ready(ids["built"], "a-packet")
    rate = Rater()
    assert jobs.rerate(rate) == mission.Rerated(stale=1, rated=1)
    assert rate.asked == ["plain"]
    assert jobs.scores() == {"fixed": 4, "gone": 2, "applied": 2, "built": 2, "plain": 5}


def test_a_job_corrected_or_removed_while_the_ai_answers_is_left_alone(jobs):
    jobs.save(rated("fixed"), rated("gone"), rated("plain"))
    ids = {c: jobs.row(c)["id"] for c in jobs.scores()}

    def meanwhile():
        with jobs.open() as db:
            db.edit(ids["fixed"], "2026-11-02", mission="1")
            db.remove(ids["gone"], "2026-11-02")

    assert jobs.rerate(Rater(before=meanwhile)) == mission.Rerated(stale=3, rated=1)
    assert jobs.scores() == {"fixed": 1, "gone": 2, "plain": 5}


def test_no_causes_leaves_every_score(jobs):
    jobs.save(rated("acme"))
    rate = Rater()
    assert jobs.rerate(rate, "  ") == mission.Rerated()
    assert rate.batches == [] and jobs.scores() == {"acme": 2}


def test_a_job_the_ai_didnt_rate_keeps_its_score_and_is_tried_again(jobs):
    jobs.save(rated("acme"), rated("beta"))
    assert jobs.rerate(Rater(answers={"beta"})) == mission.Rerated(stale=2, rated=1)
    assert jobs.scores() == {"acme": 2, "beta": 5}
    rate = Rater(score=3)
    jobs.rerate(rate)
    assert rate.asked == ["acme"] and jobs.scores() == {"acme": 3, "beta": 5}


def test_many_jobs_are_rated_and_saved_in_batches(jobs):
    jobs.save(*(rated(f"co{n}") for n in range(mission.BATCH + 1)))
    rate = Rater()
    assert jobs.rerate(rate).rated == mission.BATCH + 1
    assert [len(b) for b in rate.batches] == [mission.BATCH, 1]


def test_an_added_jobs_saved_posting_is_read(jobs):
    jobs.save(rated("acme"), rated("beta"), rated("cora"))
    apply.save_posting(jobs.row("acme"), "We track disease outbreaks.", jobs.apps, fetched=True)
    stub = jobs.apps / apply.packet_for(jobs.row("beta"))
    stub.mkdir()
    (stub / apply.DESCRIPTION).write_text(f"# beta\n\n{apply.STUB_MARKER} -->\n", encoding="utf-8")
    rate = Rater()
    jobs.rerate(rate)
    assert "We track disease outbreaks." in rate.seen["acme"]
    assert (rate.seen["beta"], rate.seen["cora"]) == ("", "")
    assert jobs.row("acme")["mission_causes"] == llm.causes_key(NEW)


def test_an_added_jobs_saved_posting_is_read_after_a_correction(jobs):
    jobs.save(rated("acme"))
    path = apply.save_posting(jobs.row("acme"), "We track disease outbreaks.", jobs.apps)
    with jobs.open() as db:
        job_id = jobs.row("acme")["id"]
        db.set_posting_folder(job_id, path.parent.name)
        db.update(job_id, title="ML Engineer")
    rate = Rater()
    jobs.rerate(rate)
    assert "We track disease outbreaks." in rate.seen["acme"]


def test_a_posting_that_links_out_of_the_applications_folder_is_not_read(jobs, tmp_path):
    jobs.save(rated("acme"))
    (tmp_path / "private.txt").write_text("not a posting", encoding="utf-8")
    folder = jobs.apps / apply.packet_for(jobs.row("acme"))
    folder.mkdir(parents=True)
    try:
        (folder / apply.DESCRIPTION).symlink_to(tmp_path / "private.txt")
    except OSError:
        pytest.skip("this account can't make links")
    rate = Rater()
    jobs.rerate(rate)
    assert rate.seen["acme"] == ""


def test_a_rescan_replaces_a_score_judged_without_the_posting_but_a_rerate_doesnt(jobs):
    jobs.save(rated("acme"))
    jobs.rerate(Rater(score=3))
    assert jobs.row("acme")["mission_causes"] == llm.causes_key(NEW) + mission.NO_POSTING
    assert jobs.rerate(Rater()) == mission.Rerated()  # rated against these causes already
    jobs.save(rated("acme", NEW, score=5))  # a scan read the posting
    row = jobs.row("acme")
    assert (row["mission"], row["mission_causes"]) == (5, llm.causes_key(NEW))


# --- job-pipeline rerate-mission ---


class FakeAI:
    """The routed AI, answering the mission task with one score for each job."""

    def __init__(self, reply='[{"id": 0, "mission": 5}, {"id": 1, "mission": 5}]'):
        self.reply, self.tasks = reply, []

    def run(self, prompt, web=False, task=None):
        self.tasks.append(task)
        return self.reply

    def usage(self):
        return "1 call"


@pytest.fixture
def rerate_cli(jobs, tmp_path, monkeypatch):
    """Runs `rerate-mission` on jobs with a fake AI; .ledgers holds each ledger it was given."""
    monkeypatch.setenv("JOB_PIPELINE_RUNS", str(tmp_path / "runs"))
    monkeypatch.setenv("JOB_PIPELINE_APPLICATIONS", str(jobs.apps))
    monkeypatch.setenv("JOB_PIPELINE_AI_LEDGER", str(tmp_path / "ledger.jsonl"))

    def run(*argv, causes=NEW):
        prefs = tmp_path / "prefs.yaml"
        prefs.write_text(f"mission: {causes!r}\n" if causes else "{}\n", encoding="utf-8")
        return cli.main(["rerate-mission", "--db", str(jobs.path), "--prefs", str(prefs), *argv])

    run.ai, run.ledgers = FakeAI(), []

    def backend_for(spec, model=None, ledger=None):
        run.ledgers.append(ledger)
        return run.ai

    monkeypatch.setattr(router, "backend_for", backend_for)
    return run


def test_the_command_rates_stale_jobs_through_the_ledger(jobs, rerate_cli, tmp_path, capsys):
    jobs.save(rated("acme"), rated("beta"), rated("cora", NEW))
    assert rerate_cli() == 0
    assert "Rated 2 of 2 jobs again" in capsys.readouterr().out
    assert jobs.scores() == {"acme": 5, "beta": 5, "cora": 2}
    assert rerate_cli.ai.tasks == ["mission"]
    assert rerate_cli.ledgers == [tmp_path / "ledger.jsonl"]
    assert list((tmp_path / "runs").rglob("backup/*"))  # backed up before the change
    assert rerate_cli() == 0 and rerate_cli.ai.tasks == ["mission"]  # nothing left to rate
    assert "already rated" in capsys.readouterr().out


def test_the_command_says_when_the_ai_couldnt_rate_some(jobs, rerate_cli, capsys):
    jobs.save(rated("acme"), rated("beta"))
    rerate_cli.ai.reply = '[{"id": 0, "mission": 4}]'
    assert rerate_cli() == 1
    assert "Rated 1 of 2 jobs again; 1 kept the old score" in capsys.readouterr().out


@pytest.mark.parametrize("argv, causes", [((), ""), (("--llm", "none"), NEW)])
def test_the_command_needs_causes_and_ai(jobs, rerate_cli, argv, causes):
    jobs.save(rated("acme"))
    assert rerate_cli(*argv, causes=causes) == 2
    assert rerate_cli.ledgers == [] and jobs.scores() == {"acme": 2}
