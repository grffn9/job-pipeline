"""The usage ledger's record of ui runs, and the per-account report `job-pipeline usage` prints."""

import time

import pytest

from job_pipeline import ai_usage, cli, ui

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
