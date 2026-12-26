"""The usage ledger's record of ui runs, and the per-account report `job-pipeline usage` prints."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from job_pipeline import ai_usage, cli, file_lock, file_retry, ui

DAY = 86400


def at(text: str) -> float:
    """A local time, "2026-11-26 09:00", as an epoch."""
    return time.mktime(time.strptime(text, "%Y-%m-%d %H:%M"))


class Clock:
    def __init__(self, text: str):
        self.now = at(text)

    def __call__(self) -> float:
        return self.now


def record(ledger, clock, when, account, what, code=0, **fields):
    """One whole run: its start at when and its end a minute later with code."""
    clock.now = at(when)
    started = ledger.run(account, what, "start", **fields)["t"]
    clock.now += 60
    ledger.run(account, what, "end", started=started, code=code)


@pytest.fixture
def ledger(tmp_path):
    clock = Clock("2026-11-27 12:00")
    return ai_usage.Ledger(tmp_path / "ai-usage.jsonl", clock), clock


def test_runs_pair_each_start_with_its_end(ledger):
    book, clock = ledger
    record(book, clock, "2026-11-27 09:00", "a@example.com", "apply", jobs=[1, 2])
    record(book, clock, "2026-11-27 10:00", "a@example.com", "scan", 1, companies=["Acme"])
    clock.now = at("2026-11-27 11:00")
    book.run("b@example.com", "apply", "start", jobs=[7])  # still running
    clock.now = at("2026-11-27 12:00")
    runs = book.runs(since=at("2026-11-27 00:00"))
    assert [(r.account, r.what, r.code, r.ended is not None) for r in runs] == [
        ("a@example.com", "apply", 0, True),
        ("a@example.com", "scan", 1, True),
        ("b@example.com", "apply", None, False),
    ]
    assert runs[0].jobs == [1, 2] and runs[1].companies == ["Acme"]
    assert [r.failed for r in runs] == [False, True, False]
    assert runs[2].unfinished and not runs[0].unfinished


def test_a_run_that_ended_with_no_exit_code_failed(ledger):
    book, clock = ledger
    record(book, clock, "2026-11-27 09:00", "a@example.com", "apply", None, jobs=[1])
    (run,) = book.runs(since=0)
    assert run.code is None and run.failed and not run.unfinished


def test_runs_since_leaves_out_older_runs_and_other_entries(ledger):
    book, clock = ledger
    record(book, clock, "2026-11-20 09:00", "a@example.com", "apply", jobs=[1])
    record(book, clock, "2026-11-27 09:00", "a@example.com", "apply", jobs=[2])
    book.spend("a", "claude-api", 0.5)
    book.pause("a", 60, "limit")
    assert [r.jobs for r in book.runs(since=at("2026-11-26 00:00"))] == [[2]]


@pytest.mark.parametrize("seconds", [0, 0.0, -5])
def test_a_limit_that_has_already_reset_pauses_nothing(ledger, seconds):
    book, clock = ledger
    assert book.pause("a", seconds, "limit") == clock()
    assert book.paused("a") is None


def test_a_limit_that_has_already_reset_keeps_a_pause_still_running(ledger):
    book, clock = ledger
    until = book.pause("a", 600, "limit")
    book.pause("a", 0, "limit")
    assert book.paused("a")["until"] == until


def test_a_shorter_limit_hit_later_does_not_replace_a_longer_pause(ledger):
    book, clock = ledger
    until = book.pause("a", 7 * DAY, "weekly limit")
    clock.now += 60
    book.pause("a", 5, "too many requests")
    assert book.paused("a")["until"] == until and book.paused("a")["reason"] == "weekly limit"
    clock.now += 60  # the short one has ended, the long one hasn't
    assert book.paused("a")["until"] == until
    longer = book.pause("a", 8 * DAY, "longer")
    assert book.paused("a")["until"] == longer
    clock.now = longer
    assert book.paused("a") is None


def test_a_limit_with_no_reset_time_pauses_for_the_default(ledger):
    book, clock = ledger
    assert book.pause("a", None, "limit") == clock() + ai_usage.DEFAULT_PAUSE


def test_counts_tally_apply_runs_packets_revisions_scans_and_failures(ledger):
    book, clock = ledger
    record(book, clock, "2026-11-27 09:00", "a@example.com", "apply", jobs=[1, 2, 3])
    record(book, clock, "2026-11-27 09:10", "a@example.com", "apply", 2, jobs=[4])
    record(book, clock, "2026-11-27 09:20", "a@example.com", "revise", jobs=[1])
    record(book, clock, "2026-11-27 09:30", "a@example.com", "scan", companies=["Acme"])
    counts = ai_usage.RunCounts.of(book.runs(since=0))
    assert (counts.apply, counts.packets, counts.revise, counts.scan) == (2, 4, 1, 1)
    assert (counts.failed, counts.unfinished) == (1, 0)


def test_the_report_counts_each_account_today_this_week_and_this_month(ledger):
    book, clock = ledger
    record(book, clock, "2026-10-20 09:00", "a@example.com", "apply", jobs=[9])  # too old
    record(book, clock, "2026-11-05 09:00", "a@example.com", "apply", jobs=[1, 2])  # 30 days
    record(book, clock, "2026-11-24 09:00", "a@example.com", "scan", companies=["Acme"])  # 7 days
    record(book, clock, "2026-11-27 08:00", "a@example.com", "apply", 1, jobs=[3])  # today
    record(book, clock, "2026-11-26 23:30", "b@example.com", "apply", jobs=[4, 5])  # yesterday
    clock.now = at("2026-11-27 12:00")
    caps = ui.DailyCaps(default=10, accounts={"b@example.com": 3})
    out = "\n".join(cli._usage_lines(book, caps))
    a = out[out.index("a@example.com") : out.index("b@example.com")]
    b = out[out.index("b@example.com") : out.index("Failed")]
    assert "today: 1 apply run (1 packet of 10), 0 scans, 1 failed" in a
    assert "last 7 days: 1 apply run (1 packet), 1 scan, 1 failed" in a
    assert "last 30 days: 2 apply runs (3 packets), 1 scan, 1 failed" in a
    assert "today: 0 apply runs (0 packets of 3), 0 scans" in b
    assert "last 7 days: 1 apply run (2 packets), 0 scans" in b
    failed = out[out.index("Failed") :]
    assert "a@example.com" in failed and "apply" in failed and "exit code 1" in failed
    assert "jobs 3" in failed and "b@example.com" not in failed


def test_the_report_names_failed_runs_with_no_exit_code_and_unfinished_ones(ledger):
    book, clock = ledger
    record(book, clock, "2026-11-27 09:00", "a@example.com", "scan", None, companies=["Acme"])
    clock.now = at("2026-11-27 10:00")
    book.run("a@example.com", "apply", "start", jobs=[5])
    clock.now = at("2026-11-27 12:00")
    out = "\n".join(cli._usage_lines(book, ui.DailyCaps()))
    assert "no exit code" in out and "Acme" in out
    assert "1 unfinished" in out and "jobs 5" in out


def test_the_report_says_when_there_are_no_runs(ledger):
    book, _ = ledger
    book.spend("a", "claude-api", 0.5)
    out = "\n".join(cli._usage_lines(book, ui.DailyCaps()))
    assert "No ui apply or scan runs in the last 30 days" in out


def test_usage_command_prints_the_servers_ledger(capsys):
    book = ai_usage.Ledger(cli._ai_ledger())
    started = book.run("friend@example.com", "apply", "start", jobs=[1, 2])["t"]
    book.run("friend@example.com", "apply", "end", started=started, code=0)
    assert cli.main(["usage"]) == 0
    out = capsys.readouterr().out
    assert "friend@example.com" in out and "2 packets" in out
    assert str(cli._ai_ledger()) in out


def test_usage_command_refuses_a_bad_daily_cap(monkeypatch, capsys):
    monkeypatch.setenv("JOB_PIPELINE_DAILY_APPLY_LIMIT", "10,friend@example.com=lots")
    assert cli.main(["usage"]) == 2
    assert "JOB_PIPELINE_DAILY_APPLY_LIMIT" in capsys.readouterr().out


# --- per-account daily caps


def test_a_cap_list_gives_each_account_its_own_cap_and_the_rest_the_default():
    caps = ui.DailyCaps.parse("10, Friend@Example.com=3 ,bot-token=0", "VAR")
    assert caps.for_account("friend@example.com") == 3
    assert caps.for_account("FRIEND@example.com") == 3
    assert caps.for_account("bot-token") == 0
    assert caps.for_account("someone@example.com") == 10


def test_a_cap_list_without_a_default_leaves_other_accounts_uncapped():
    caps = ui.DailyCaps.parse("friend@example.com=3", "VAR")
    assert caps.for_account("friend@example.com") == 3
    assert caps.for_account("me@example.com") is None
    assert ui.DailyCaps.parse("", "VAR") == ui.DailyCaps()
    assert ui.DailyCaps.parse("  ", "VAR").for_account("me@example.com") is None


@pytest.mark.parametrize(
    "value",
    ["0", "-1", "two", "10,5", "10,,a@x.com=3", "a@x.com=3,A@x.com=4", "=3", "a@x.com=",
     "a@x.com=-1", "a@x.com=1.5", "a@x.com", "a@x.com=²"],
)  # fmt: skip
def test_a_bad_cap_list_is_refused_naming_the_setting(value):
    with pytest.raises(ValueError, match="VAR"):
        ui.DailyCaps.parse(value, "VAR")


def test_an_account_capped_at_zero_is_told_apply_is_off_for_it(tmp_path):
    usage = ui.Usage(ai_usage.Ledger(), "bot-token", daily_jobs=0)
    with pytest.raises(ui.OverLimit, match="can't build application packets"):
        usage.check(1, 0)


def test_frees_is_when_the_oldest_spends_over_a_cap_leave_its_window(ledger):
    book, clock = ledger
    cap = ai_usage.Limit("month", 10)
    for when, usd in (("2026-11-01 09:00", 4), ("2026-11-10 09:00", 5), ("2026-11-20 09:00", 3)):
        clock.now = at(when)
        book.spend("claude-api", "claude-code-agent", usd)
    book.spend("openrouter", "x", 50)  # another account's spend isn't this one's
    clock.now = at("2026-11-27 12:00")
    assert book.spent("claude-api", cap.seconds) == 12
    # Dropping the $4 leaves $8, under $10: free once it is 30 days old.
    assert book.frees("claude-api", cap) == at("2026-11-01 09:00") + cap.seconds
    assert book.frees("claude-api", ai_usage.Limit("month", 3)) == at("2026-11-20 09:00") + (
        cap.seconds
    )  # every spend has to go
    assert book.frees("claude-api", ai_usage.Limit("month", 20)) is None  # under it already


# --- the ui server and the runs it starts share one file ---

SPENDS = """
import sys, time
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from job_pipeline import ai_usage, file_lock
file_lock.WAIT = 60.0
ai_usage.PRUNE_BYTES = 1
ledger = ai_usage.Ledger(Path(sys.argv[2]))
print("ready", flush=True)
sys.stdin.readline()
for i in range(int(sys.argv[3])):
    ledger.spend("child", f"call {i}", 1)
    time.sleep(0.002)
"""


def refuse(*args, **kwargs):
    raise PermissionError(13, "Access is denied")


def test_two_processes_appending_and_pruning_at_once_lose_no_line(tmp_path, monkeypatch):
    monkeypatch.setattr(file_lock, "WAIT", 60.0)  # a loaded machine is slow, not stuck
    monkeypatch.setattr(ai_usage, "PRUNE_BYTES", 1)  # every append prunes
    times = 60
    src = Path(ai_usage.__file__).resolve().parent.parent
    ledger = ai_usage.Ledger(tmp_path / "ai-usage.jsonl")
    child = subprocess.Popen(
        [sys.executable, "-c", SPENDS, str(src), str(ledger.path), str(times)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        child.stdin.write("go\n")
        child.stdin.flush()
        for i in range(times):
            ledger.spend("parent", f"call {i}", 1)
            time.sleep(0.002)
        assert child.wait(120) == 0
    finally:
        child.kill()
        child.wait()
        child.stdin.close()
        child.stdout.close()
    kept = [(e["account"], e["backend"]) for e in ledger.entries()]
    calls = [f"call {i}" for i in range(times)]
    assert [b for a, b in kept if a == "parent"] == calls
    assert [b for a, b in kept if a == "child"] == calls


def test_every_append_waits_for_the_files_lock_and_a_read_does_not(ledger, monkeypatch):
    monkeypatch.setattr(file_lock, "WAIT", 0.05)
    book, _ = ledger
    book.spend("a", "x", 1)
    before = book.path.read_bytes()
    with file_lock.locked(book.path):
        for append in (
            lambda: book.spend("a", "x", 2),
            lambda: book.pause("a", 60, "limit"),
            lambda: book.run("a@example.com", "apply", "start"),
        ):
            with pytest.raises(TimeoutError):
                append()
        assert book.spent("a", 60) == 1
        assert ai_usage.Ledger(book.path, book.clock).spent("a", 60) == 1
    assert book.path.read_bytes() == before
    book.spend("a", "x", 2)  # it let go of the lock
    assert book.spent("a", 60) == 3


def test_a_refused_read_while_pruning_leaves_the_file_as_it_is(ledger, monkeypatch, caplog):
    monkeypatch.setattr(file_retry, "WAIT", 0)
    book, _ = ledger
    book.spend("a", "x", 1)
    monkeypatch.setattr(ai_usage, "PRUNE_BYTES", 1)
    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", refuse)
        book.spend("a", "x", 2)  # kept, though the prune after it couldn't read the file
    assert "couldn't prune" in caplog.text
    assert book.spent("a", 60) == 3


def test_a_refused_replace_while_pruning_loses_nothing(ledger, monkeypatch, caplog):
    monkeypatch.setattr(file_retry, "WAIT", 0)
    book, _ = ledger
    monkeypatch.setattr(ai_usage, "PRUNE_BYTES", 1)
    with monkeypatch.context() as m:
        m.setattr(os, "replace", refuse)
        book.spend("a", "x", 1)
    assert "couldn't prune" in caplog.text
    assert book.spent("a", 60) == 1
    assert {p.name for p in book.path.parent.iterdir()} == {
        book.path.name,
        file_lock.lock_path(book.path).name,
    }  # no temp file left


def test_a_brief_refusal_is_waited_out(ledger, monkeypatch, caplog):
    book, clock = ledger
    book.spend("a", "old", 1)
    clock.now += ai_usage.KEEP_SECONDS + 10
    monkeypatch.setattr(ai_usage, "PRUNE_BYTES", 1)
    refusals = {"open": 1, "read_text": 1, "replace": 1}

    def once(name, real):
        def step(*args, **kwargs):
            if refusals[name]:
                refusals[name] -= 1
                refuse()
            return real(*args, **kwargs)

        return step

    with monkeypatch.context() as m:
        m.setattr(Path, "open", once("open", Path.open))
        m.setattr(Path, "read_text", once("read_text", Path.read_text))
        m.setattr(os, "replace", once("replace", os.replace))
        book.spend("a", "new", 2)
    assert set(refusals.values()) == {0} and caplog.text == ""
    assert [e["backend"] for e in book.entries()] == ["new"]


def test_a_refused_read_keeps_what_was_last_read(ledger, monkeypatch, caplog):
    monkeypatch.setattr(file_retry, "WAIT", 0)
    book, _ = ledger
    book.spend("a", "x", 1)
    assert book.spent("a", 60) == 1
    book.spend("a", "x", 2)
    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", refuse)
        assert book.spent("a", 60) == 1  # not nothing, which would lift every cap and pause
    assert "couldn't read" in caplog.text
    assert book.spent("a", 60) == 3
    book.path.unlink()
    assert book.entries() == []
