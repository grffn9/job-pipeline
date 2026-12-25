"""progress.py: how an apply run the page started says what it is doing and asks the person
questions, through two small files in the run's own folder."""

import json
import threading
from pathlib import Path

import pytest

from job_pipeline import file_retry, progress


def test_the_quiet_progress_reports_nothing_and_never_asks():
    quiet = progress.Progress()
    quiet.step(12, "Tailoring your resume")
    quiet.finished(12, "built")
    assert quiet.can_ask is False
    assert quiet.ask(12, "resume", ["Did you lead the team?"]) is None


def test_a_step_is_written_for_the_page_to_read(tmp_path):
    files = progress.FileProgress(tmp_path / "run1")
    files.step(12, "Tailoring your resume")
    assert progress.read(tmp_path / "run1") == {
        "job": 12,
        "step": "Tailoring your resume",
        "state": "running",
        "ask": 0,
        "kind": "",
        "questions": [],
        "results": {},
    }


def test_each_jobs_result_is_kept_as_the_run_goes_on(tmp_path):
    files = progress.FileProgress(tmp_path)
    files.step(12, "Tailoring your resume")
    files.finished(12, "built")
    files.step(14, "Reading the posting")
    files.finished(14, "failed", "the agent didn't save the resume")
    found = progress.read(tmp_path)
    assert found["results"] == {
        "12": {"state": "built", "message": ""},
        "14": {"state": "failed", "message": "the agent didn't save the resume"},
    }
    assert (found["job"], found["step"]) == (14, "Reading the posting")


def test_a_folder_with_no_status_reads_as_nothing_yet(tmp_path):
    assert progress.read(tmp_path / "none") == {}
    (tmp_path / progress.STATUS).write_text("{not json", encoding="utf-8")
    assert progress.read(tmp_path) == {}


def ask_in_thread(files, questions):
    got = {}
    worker = threading.Thread(target=lambda: got.update(answers=files.ask(12, "resume", questions)))
    worker.start()
    return worker, got


def wait_for_waiting(folder):
    for _ in range(500):
        if progress.read(folder).get("state") == "waiting":
            return progress.read(folder)
        threading.Event().wait(0.01)
    raise AssertionError("never waited")


def test_asking_waits_for_the_answers_the_page_sends(tmp_path):
    files = progress.FileProgress(tmp_path, poll=0.01)
    worker, got = ask_in_thread(files, ["Did you lead the team?", "How many users?"])
    waiting = wait_for_waiting(tmp_path)
    assert waiting["questions"] == ["Did you lead the team?", "How many users?"]
    assert (waiting["kind"], waiting["job"], waiting["ask"]) == ("resume", 12, 1)
    progress.answer(tmp_path, 1, ["Yes, four people", "About 2,000"])
    worker.join(5)
    assert got["answers"] == ["Yes, four people", "About 2,000"]
    assert progress.read(tmp_path)["state"] == "running"


def test_skipping_the_questions_answers_none(tmp_path):
    files = progress.FileProgress(tmp_path, poll=0.01)
    worker, got = ask_in_thread(files, ["Did you lead the team?"])
    wait_for_waiting(tmp_path)
    progress.answer(tmp_path, 1, None)
    worker.join(5)
    assert got["answers"] is None


def test_answers_to_an_earlier_round_are_not_taken_for_this_one(tmp_path):
    files = progress.FileProgress(tmp_path, poll=0.01)
    worker, got = ask_in_thread(files, ["First?"])
    wait_for_waiting(tmp_path)
    progress.answer(tmp_path, 1, ["one"])
    worker.join(5)
    worker, got = ask_in_thread(files, ["Second?"])
    assert wait_for_waiting(tmp_path)["ask"] == 2
    assert worker.is_alive()  # round 1's answers file is gone: it waits for round 2's
    progress.answer(tmp_path, 2, ["two"])
    worker.join(5)
    assert got["answers"] == ["two"]


def test_answers_are_padded_or_cut_to_the_questions_asked(tmp_path):
    files = progress.FileProgress(tmp_path, poll=0.01)
    worker, got = ask_in_thread(files, ["A?", "B?"])
    wait_for_waiting(tmp_path)
    (tmp_path / progress.ANSWERS).write_text(
        json.dumps({"ask": 1, "answers": ["a", 7, "c"]}), encoding="utf-8"
    )
    worker.join(5)
    assert got["answers"] == ["a", ""]


def test_no_answer_within_the_wait_counts_as_skipped(tmp_path):
    clock = iter([0.0, 0.0, 100.0, 200.0])
    files = progress.FileProgress(tmp_path, wait=50, poll=0, clock=lambda: next(clock))
    assert files.ask(12, "letter", ["Why Acme?"]) is None
    assert progress.read(tmp_path)["state"] == "running"


# --- the server's run slot: lent back while the run waits, taken again before it goes on ---


def wait_for_state(folder, state):
    for _ in range(500):
        if progress.read(folder).get("state") == state:
            return progress.read(folder)
        threading.Event().wait(0.01)
    raise AssertionError(f"never reached {state}")


def test_a_run_lent_a_slot_waits_for_one_again_after_its_answers(tmp_path):
    progress.lend(tmp_path)  # the server lends its slot while the run waits for answers
    files = progress.FileProgress(tmp_path, poll=0.01)
    files.step(12, "Tailoring your resume")
    worker, got = ask_in_thread(files, ["Did you lead the team?"])
    wait_for_waiting(tmp_path)
    progress.answer(tmp_path, 1, ["Yes"])
    queued = wait_for_state(tmp_path, "slot")
    assert (queued["step"], queued["ask"], queued["questions"]) == (progress.SLOT_STEP, 1, [])
    threading.Event().wait(0.05)
    assert worker.is_alive()  # no agent runs again until the server gives it a slot
    progress.grant(tmp_path, 1)
    worker.join(5)
    assert got["answers"] == ["Yes"]
    found = progress.read(tmp_path)
    assert (found["state"], found["step"]) == ("running", "Tailoring your resume")


def test_a_timed_out_round_also_waits_for_a_slot(tmp_path):
    progress.lend(tmp_path)
    now = [0.0]
    seen = []

    def sleep(_):
        seen.append(progress.read(tmp_path)["state"])
        if seen[-1] == "waiting":
            now[0] += 100  # past the answer wait: nobody answered
        else:
            progress.grant(tmp_path, 1)

    files = progress.FileProgress(tmp_path, wait=50, clock=lambda: now[0], sleep=sleep)
    assert files.ask(12, "letter", ["Why Acme?"]) is None
    assert seen == ["waiting", "slot"]
    assert progress.read(tmp_path)["state"] == "running"


def test_a_run_nobody_lends_a_slot_goes_straight_on(tmp_path):
    """A run from the terminal (or a server that doesn't lend slots) never waits for a grant."""
    files = progress.FileProgress(tmp_path, poll=0.01)
    worker, got = ask_in_thread(files, ["Did you lead the team?"])
    wait_for_waiting(tmp_path)
    progress.answer(tmp_path, 1, ["Yes"])
    worker.join(5)
    assert got["answers"] == ["Yes"]


def answering_sleep(folder, now, step, grants=None):
    """A sleep that answers round 1 and, while the run waits for a slot, moves the fake clock on
    step seconds; grants(n), when given, writes the server's nth look at the run."""
    looks = [0]

    def sleep(_):
        if progress.read(folder)["state"] == "waiting":
            progress.answer(folder, 1, ["Yes"])
            return
        now[0] += step
        looks[0] += 1
        if grants:
            grants(looks[0])

    return sleep


def test_a_slot_that_stays_queued_for_a_live_server_ends_after_the_slot_wait(tmp_path):
    """A server that beats but never has a slot (a long queue) is waited for, up to slot_wait."""
    progress.lend(tmp_path)
    now = [0.0]
    sleep = answering_sleep(tmp_path, now, 10, lambda n: progress.grant(tmp_path, 0, n))
    files = progress.FileProgress(
        tmp_path, slot_wait=500, beat_wait=90, clock=lambda: now[0], sleep=sleep
    )
    assert files.ask(12, "resume", ["Q?"]) == ["Yes"]
    assert now[0] >= 500
    assert progress.read(tmp_path)["state"] == "running"


def test_a_server_that_stops_beating_ends_the_wait_for_a_grant_within_the_beat_wait(tmp_path):
    progress.lend(tmp_path)
    now = [0.0]

    def beats_then_stops(n):
        if n <= 3:  # the server is there for the first 30 seconds
            progress.grant(tmp_path, 0, n)

    sleep = answering_sleep(tmp_path, now, 10, beats_then_stops)
    files = progress.FileProgress(
        tmp_path, slot_wait=4 * 3600, beat_wait=90, clock=lambda: now[0], sleep=sleep
    )
    files.step(12, "Tailoring your resume")
    with pytest.raises(progress.ServerGone):
        files.ask(12, "resume", ["Q?"])
    assert 120 <= now[0] <= 140  # the last beat at 30s, plus the 90s without one
    found = progress.read(tmp_path)
    assert (found["state"], found["step"]) == ("running", "Tailoring your resume")


def test_a_grant_still_ends_the_wait_when_the_server_has_stopped_beating(tmp_path):
    progress.lend(tmp_path)
    now = [0.0]
    sleep = answering_sleep(
        tmp_path, now, 10, lambda n: progress.grant(tmp_path, 1, 0) if n == 5 else None
    )
    files = progress.FileProgress(tmp_path, beat_wait=90, clock=lambda: now[0], sleep=sleep)
    assert files.ask(12, "resume", ["Q?"]) == ["Yes"]


def test_a_run_that_lost_its_server_asks_no_more_questions(tmp_path):
    progress.lend(tmp_path)
    now = [0.0]
    files = progress.FileProgress(
        tmp_path, beat_wait=90, clock=lambda: now[0], sleep=answering_sleep(tmp_path, now, 100)
    )
    with pytest.raises(progress.ServerGone):
        files.ask(12, "resume", ["Q?"])
    assert files.server_gone
    before = now[0]
    with pytest.raises(progress.ServerGone):
        files.ask(14, "resume", ["Another?"])
    assert now[0] == before  # it didn't wait again
    assert progress.read(tmp_path)["questions"] == []


def test_the_questions_asked_are_kept_to_a_readable_number_and_length(tmp_path):
    seen = []
    clock = iter([0.0, 0.0, 100.0])
    files = progress.FileProgress(
        tmp_path,
        wait=50,
        clock=lambda: next(clock),
        sleep=lambda _: seen.append(progress.read(tmp_path)),
    )
    files.ask(12, "resume", ["x" * 5000, *[f"Q{i}?" for i in range(30)]])
    asked = seen[0]["questions"]  # as the page saw them while the run waited
    assert len(asked) == progress.MAX_QUESTIONS
    assert len(asked[0]) == progress.MAX_QUESTION


class RetryClock:
    """Stands in for the time module in file_retry: only its own sleeps pass time, so how many
    tries fit in file_retry.WAIT doesn't depend on how loaded this PC is, and none is waited out."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def failing_replace(monkeypatch, times: int):
    """os.replace refused times times first, as Windows refuses to replace a file the page is
    reading at that moment. The retries run on a RetryClock."""
    real = progress.os.replace
    left = [times]

    def replace(src, dst):
        if left[0]:
            left[0] -= 1
            raise PermissionError("in use")
        return real(src, dst)

    monkeypatch.setattr(progress.os, "replace", replace)
    monkeypatch.setattr(file_retry, "time", RetryClock())


def test_a_status_file_being_read_is_written_once_it_is_free(tmp_path, monkeypatch):
    failing_replace(monkeypatch, 3)
    progress.FileProgress(tmp_path).step(12, "Tailoring your resume")
    assert progress.read(tmp_path)["step"] == "Tailoring your resume"
    assert [p.name for p in tmp_path.iterdir()] == [progress.STATUS]  # no temp file left


def test_a_replace_refused_for_good_raises(tmp_path, monkeypatch):
    failing_replace(monkeypatch, 10**9)
    with pytest.raises(PermissionError):
        progress.grant(tmp_path, 1)
    assert list(tmp_path.iterdir()) == []  # no temp file left


def test_a_status_being_replaced_is_read_once_it_can_be_opened(tmp_path, monkeypatch):
    # The ui reads status.json while the run replaces it; Windows refuses the open meanwhile.
    progress.FileProgress(tmp_path).step(12, "Tailoring your resume")
    real, refused = Path.read_text, []

    def busy_once(self, *args, **kwargs):
        if self.name == progress.STATUS and not refused:
            refused.append(self)
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(file_retry, "POLL", 0)
    monkeypatch.setattr(Path, "read_text", busy_once)
    assert progress.read(tmp_path)["step"] == "Tailoring your resume" and refused


def test_a_status_that_cant_be_written_never_stops_the_build(tmp_path, monkeypatch):
    failing_replace(monkeypatch, 10**9)
    files = progress.FileProgress(tmp_path)
    files.step(12, "Tailoring your resume")  # no error: the page just misses this step
    files.finished(12, "built")
    assert progress.read(tmp_path) == {}
    assert list(tmp_path.iterdir()) == []
