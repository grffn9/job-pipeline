import threading
import time
from pathlib import Path

import pytest

from job_pipeline import boards, file_retry, llm
from job_pipeline.companies import load_sources, parse_checklist
from job_pipeline.models import Job
from job_pipeline.sources import Source

SOURCES = """# How job-pipeline fetches each company's postings.

# Probe OK 12 postings.
Fidelity:
  source: workday
  host: fmr.wd1.myworkdayjobs.com
  tenant: fmr
  site: FidelityCareers

Epic:
  source: none
"""

COMPANIES = """# Companies

### General
- [x] Fidelity
- [ ] Epic
"""


class FakeBoard:
    """A job board: answers with its postings, or raises its error; records each ask."""

    def __init__(self, postings=2, error=None, searchable=False):
        self.postings, self.error, self.asked = postings, error, []
        self.source = Source("fakeboard", self.fetch, ("slug",), searchable=searchable)

    def fetch(self, params, queries):
        self.asked.append((dict(params), list(queries)))
        if self.error:
            raise self.error
        return [
            Job("Globex", f"ML Engineer {n}", f"https://x.test/{n}") for n in range(self.postings)
        ]


class FakeAgent:
    """The AI agent: answers each company with its proposal, or raises its error."""

    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.asked = answer, error, []
        self._lock = threading.Lock()

    def __call__(self, company, careers):
        with self._lock:
            self.asked.append((company, careers))
        if self.error:
            raise self.error
        return self.answer


@pytest.fixture
def files(tmp_path):
    sources, companies = tmp_path / "sources.yaml", tmp_path / "companies.md"
    sources.write_text(SOURCES, encoding="utf-8")
    companies.write_text(COMPANIES, encoding="utf-8")
    return sources, companies


def finder(files, agent, board=None, careers=None):
    sources, companies = files
    board = board or FakeBoard()
    return boards.Finder(sources, companies, agent, boards={"fakeboard": board.source},
                         careers=careers)  # fmt: skip


def unchanged(files):
    sources, companies = files
    return (sources.read_text(encoding="utf-8"), companies.read_text(encoding="utf-8")) == (
        SOURCES,
        COMPANIES,
    )


# --- a company already in sources.yaml: no AI ---


def test_a_company_on_file_is_answered_from_sources_yaml_without_the_agent(files):
    agent = FakeAgent()
    find = finder(files, agent)
    assert find("fidelity") == {
        "state": "done", "source": "workday", "jobs": None,
        "message": "workday job board found: ready to scan",
    }  # fmt: skip
    assert find("Epic")["state"] == "skipped"  # source: none is a choice someone made
    assert agent.asked == [] and unchanged(files)


def test_without_an_agent_a_missing_company_is_only_reported(files):
    find = finder(files, None)
    assert find("Globex") == {
        "state": "skipped", "source": None, "jobs": None, "message": "no job board on file yet",
    }  # fmt: skip
    assert unchanged(files)


def test_an_account_that_may_not_use_ai_now_is_only_reported(files):
    sources, companies = files
    agent, allowed = FakeAgent({"source": "fakeboard", "params": {"slug": "g"}}), []
    find = boards.Finder(sources, companies, agent, boards={"fakeboard": FakeBoard().source},
                         can_propose=lambda: bool(allowed))  # fmt: skip
    assert find("Globex")["message"] == "no job board on file yet"
    assert agent.asked == [] and unchanged(files)
    allowed.append(True)  # say the account saved its own AI key since
    assert find("Globex")["state"] == "done" and agent.asked == [("Globex", "")]


# --- found: a supported board that answers ---


def test_a_board_the_agent_finds_is_probed_then_saved_with_its_note(files):
    agent = FakeAgent({"source": "FakeBoard", "params": {"slug": "globex", "extra": "dropped"},
                       "notes": "Careers page links\nto fakeboard 'globex'."})  # fmt: skip
    board = FakeBoard(postings=7)
    find = finder(files, agent, board, careers=lambda name: "https://globex.com/careers")
    assert find("Globex") == {
        "state": "done", "source": "fakeboard", "jobs": None,
        "message": "found its fakeboard job board (7 postings): ready to scan",
        "found": "found its fakeboard job board (7 postings)",
    }  # fmt: skip
    assert agent.asked == [("Globex", "https://globex.com/careers")]
    assert board.asked == [({"slug": "globex"}, [])]  # the way probe asks it
    sources, companies = files
    text = sources.read_text(encoding="utf-8")
    assert text.startswith(SOURCES)  # comments and entries kept as they were
    assert "# Found in Setup: Careers page links to fakeboard 'globex'.\nGlobex:\n" in text
    assert load_sources(sources)["Globex"] == {"source": "fakeboard", "slug": "globex"}
    listed = parse_checklist(companies.read_text(encoding="utf-8"))
    assert [(c.name, c.category, c.checked) for c in listed][-1] == (
        "Globex", boards.SURVEY_HEADING, False,
    )  # fmt: skip
    assert companies.read_text(encoding="utf-8").startswith(COMPANIES)


def test_a_searchable_board_is_probed_with_the_first_search_queries(files):
    board = FakeBoard(searchable=True)
    finder(files, FakeAgent({"source": "fakeboard", "params": {"slug": "globex"}}), board)("Globex")
    assert board.asked[0][1] == boards.SEARCH_QUERIES[:3]


def test_a_second_company_joins_the_survey_heading_and_nothing_is_added_twice(files):
    sources, companies = files
    agent = FakeAgent({"source": "fakeboard", "params": {"slug": "x"}})
    find = finder(files, agent)
    find("Globex")
    find("Initech")
    assert find("globex")["message"] == "fakeboard job board found: ready to scan"  # on file now
    assert [name for name, _ in agent.asked] == ["Globex", "Initech"]
    text = companies.read_text(encoding="utf-8")
    assert text.count(f"### {boards.SURVEY_HEADING}\n") == 1
    listed = parse_checklist(text)
    assert [c.name for c in listed if c.category == boards.SURVEY_HEADING] == ["Globex", "Initech"]
    assert list(load_sources(sources)) == ["Fidelity", "Epic", "Globex", "Initech"]


def test_a_company_already_on_the_checklist_is_not_listed_again(files):
    sources, companies = files
    sources.write_text("# only comments\n", encoding="utf-8")
    find = finder(files, FakeAgent({"source": "fakeboard", "params": {"slug": "fmr"}}))
    assert find("Fidelity")["state"] == "done"
    assert companies.read_text(encoding="utf-8") == COMPANIES
    assert load_sources(sources) == {"Fidelity": {"source": "fakeboard", "slug": "fmr"}}


def test_missing_files_are_started(tmp_path):
    sources, companies = tmp_path / "sources.yaml", tmp_path / "companies.md"
    find = finder((sources, companies), FakeAgent({"source": "fakeboard", "params": {"slug": "g"}}))
    assert find("Globex")["state"] == "done"
    assert load_sources(sources) == {"Globex": {"source": "fakeboard", "slug": "g"}}
    assert [c.name for c in parse_checklist(companies.read_text(encoding="utf-8"))] == ["Globex"]


def test_a_name_yaml_would_misread_is_quoted(files):
    sources, _ = files
    finder(files, FakeAgent({"source": "fakeboard", "params": {"slug": "yes"}}))("Yes: Inc #1")
    assert load_sources(sources)["Yes: Inc #1"] == {"source": "fakeboard", "slug": "yes"}


def test_a_careers_site_read_by_ai_is_saved_with_its_hint(files):
    agent = FakeAgent({"source": "llm", "careers_url": "https://jobs.globex.com/search?q=ml",
                       "hint": "Server-rendered list; job links are /job/<id>.",
                       "notes": "Custom site."})  # fmt: skip
    board = FakeBoard()
    assert finder(files, agent, board)("Globex") == {
        "state": "done", "source": "llm", "jobs": None,
        "message": "found its careers site, which the AI reads: ready to scan",
        "found": "found its careers site, which the AI reads",
    }  # fmt: skip
    assert board.asked == []
    assert load_sources(files[0])["Globex"] == {
        "source": "llm", "careers_url": "https://jobs.globex.com/search?q=ml",
        "hint": "Server-rendered list; job links are /job/<id>.",
    }  # fmt: skip


# --- not found ---


def test_no_board_found_is_reported_with_the_agents_reason_and_nothing_saved(files):
    agent = FakeAgent({"source": "none", "notes": "No careers page;\nhires by referral."})
    assert finder(files, agent)("Globex") == {
        "state": "skipped", "source": None, "jobs": None,
        "message": "no job board found: No careers page; hires by referral.",
    }  # fmt: skip
    assert unchanged(files)


def test_the_agent_failing_is_reported_and_nothing_saved(files):
    find = finder(files, FakeAgent(error=llm.LLMError("no backend can browse the web")))
    assert find("Globex") == {
        "state": "failed", "source": None, "jobs": None,
        "message": "couldn't look for its job board: no backend can browse the web",
    }  # fmt: skip
    assert unchanged(files)


# --- failed probe: reported on the row, never saved ---


@pytest.mark.parametrize(
    ("board", "message"),
    [
        (FakeBoard(error=RuntimeError("HTTP 404")),
         "the fakeboard job board it found didn't answer (RuntimeError: HTTP 404): not saved"),
        (FakeBoard(postings=0),
         "the fakeboard job board it found lists no postings: not saved"),
    ],
)  # fmt: skip
def test_a_board_that_fails_its_probe_is_reported_and_not_saved(files, board, message):
    agent = FakeAgent({"source": "fakeboard", "params": {"slug": "globex"}})
    assert finder(files, agent, board)("Globex") == {
        "state": "failed", "source": None, "jobs": None, "message": message,
    }  # fmt: skip
    assert unchanged(files)


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ("not an object", "its answer wasn't a board"),
        ({"source": "taleo", "params": {}}, "taleo isn't a board job-pipeline reads"),
        ({"source": "fakeboard", "params": {}}, "fakeboard needs slug"),
        ({"source": "fakeboard", "params": {"slug": "../admin"}}, "slug '../admin' isn't one"),
        ({"source": "fakeboard", "params": {"slug": "a b"}}, "slug 'a b' isn't one"),
        ({"source": "fakeboard", "params": "slug=x"}, "fakeboard needs slug"),
        ({"source": "llm", "careers_url": "ftp://globex.com"}, "careers_url"),
        ({"source": "llm", "careers_url": "https://www.linkedin.com/company/globex/jobs"},
         "job board"),
        ({"source": "llm"}, "careers_url"),
    ],
)  # fmt: skip
def test_an_unusable_answer_is_reported_and_not_saved(files, answer, why):
    result = finder(files, FakeAgent(answer))("Globex")
    assert result["state"] == "failed"
    assert result["message"].startswith("the AI's answer wasn't usable: ")
    assert why in result["message"] and result["message"].endswith(": not saved")
    assert unchanged(files)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("host", "127.0.0.1"),
        ("host", "localhost"),
        ("host", "metadata.google.internal"),
        ("host", "169.254.169.254"),
        ("host", "fmr.wd1.myworkdayjobs.com/evil"),
        ("base", "http://searchjobs.globex.com"),
        ("base", "https://10.0.0.1"),
        ("base", "https://searchjobs.globex.com/path"),
    ],
)
def test_a_board_is_only_ever_asked_at_a_public_address(files, key, value):
    board = FakeBoard()
    board.source.required = (key,)
    result = finder(files, FakeAgent({"source": "fakeboard", "params": {key: value}}), board)("G")
    assert result["state"] == "failed" and "wasn't usable" in result["message"]
    assert board.asked == [] and unchanged(files)


def test_public_board_addresses_pass(files):
    board = FakeBoard()
    board.source.required = ("host", "base", "org")
    params = {"host": "fmr.wd1.myworkdayjobs.com", "base": "https://searchjobs.globex.com/",
              "org": "Hippocratic%20AI"}  # fmt: skip
    assert (
        finder(files, FakeAgent({"source": "fakeboard", "params": params}), board)("G")["state"]
        == "done"
    )
    assert board.asked[0][0] == params | {"base": "https://searchjobs.globex.com"}


def test_a_save_that_fails_is_reported(files, monkeypatch):
    sources, _ = files

    def refuse(*a, **kw):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(boards, "write_file", refuse)
    result = finder(files, FakeAgent({"source": "fakeboard", "params": {"slug": "g"}}))("Globex")
    assert result == {
        "state": "failed", "source": None, "jobs": None,
        "message": "found its fakeboard job board but couldn't save it: read-only file system",
    }  # fmt: skip
    assert unchanged(files)


def test_accounts_finding_at_once_never_lose_or_repeat_an_entry(files):
    sources, companies = files
    find = finder(files, FakeAgent({"source": "fakeboard", "params": {"slug": "g"}}))
    names = [f"Company {n}" for n in range(12)] * 2
    raised = []

    def pull(name):  # as a Pull runs each company: one that raises is only that one failing
        try:
            find(name)
        except Exception as e:  # noqa: BLE001 - kept to show if an entry goes missing
            raised.append(e)

    threads = [threading.Thread(target=pull, args=(name,)) for name in names]
    for t in threads:
        t.start()
    # One deadline for them all, then checked: the finds save one at a time, so on a busy
    # machine a thread can wait its turn longer than any fixed wait on it, and the files must
    # not be read while one is still saving (or left saving into the next test).
    deadline = time.monotonic() + 120
    for t in threads:
        t.join(max(0, deadline - time.monotonic()))
    assert not any(t.is_alive() for t in threads), "finds still saving after 2 minutes"
    saved = load_sources(sources)
    assert sorted(n for n in saved if n.startswith("Company")) == sorted(set(names)), raised
    text = sources.read_text(encoding="utf-8")
    assert all(text.count(f"\n{name}:\n") == 1 for name in set(names))  # no key twice
    listed = [c.name for c in parse_checklist(companies.read_text(encoding="utf-8"))]
    assert sorted(n for n in listed if n.startswith("Company")) == sorted(set(names)), raised


@pytest.mark.parametrize("refused", ["sources.yaml", "companies.md"])
def test_a_save_windows_refuses_partway_is_completed_by_the_next_find(files, monkeypatch, refused):
    """Windows can refuse a file past the tries (a virus scan holding it, on a busy machine).
    The next find, another account's or the next pull, must still save both files once."""
    sources, companies = files
    real, refusals, held = boards.os.replace, [], [True]

    def busy(src, dst):
        if Path(dst).name == refused and held[0]:
            refusals.append(dst)
            raise PermissionError(13, "Access is denied", str(dst))
        return real(src, dst)

    monkeypatch.setattr(file_retry, "WAIT", 0.05)
    monkeypatch.setattr(file_retry, "POLL", 0)
    monkeypatch.setattr(boards.os, "replace", busy)
    find = finder(files, FakeAgent({"source": "fakeboard", "params": {"slug": "g"}}))
    assert find("Globex")["state"] == "failed"
    assert refusals  # refused past the tries
    held[0] = False  # the file is let go
    assert find("Globex")["state"] == "done"
    assert sources.read_text(encoding="utf-8").count("\nGlobex:\n") == 1
    assert load_sources(sources)["Globex"] == {"source": "fakeboard", "slug": "g"}
    listed = [c.name for c in parse_checklist(companies.read_text(encoding="utf-8"))]
    assert listed.count("Globex") == 1


def test_a_read_windows_refuses_once_is_tried_again(files, monkeypatch):
    # On Windows, opening sources.yaml while another thread replaces it raises PermissionError.
    real, refused = boards.load_sources, []

    def busy_once(path):
        if not refused:
            refused.append(path)
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr(file_retry, "POLL", 0)
    monkeypatch.setattr(boards, "load_sources", busy_once)
    agent = FakeAgent({"source": "fakeboard", "params": {"slug": "g"}})
    assert finder(files, agent)("Fidelity")["source"] == "workday"
    assert refused and agent.asked == []


def test_a_read_windows_keeps_refusing_raises(files, monkeypatch):
    calls = []

    def busy(path):
        calls.append(path)
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(file_retry, "WAIT", 0.05)
    monkeypatch.setattr(file_retry, "POLL", 0)
    monkeypatch.setattr(boards, "load_sources", busy)
    with pytest.raises(PermissionError):
        finder(files, FakeAgent())("Fidelity")
    assert len(calls) > 1  # tried again until the wait ran out


def test_a_replace_windows_refuses_once_is_tried_again(tmp_path, monkeypatch):
    real, refused = boards.os.replace, []

    def busy_once(src, dst):
        if not refused:
            refused.append(dst)
            raise PermissionError(13, "Access is denied", str(dst))
        return real(src, dst)

    monkeypatch.setattr(file_retry, "POLL", 0)
    monkeypatch.setattr(boards.os, "replace", busy_once)
    target = tmp_path / "sources.yaml"
    target.write_text("old\n", encoding="utf-8")
    boards.write_file(target, "new\n")
    assert refused and target.read_text(encoding="utf-8") == "new\n"
    assert [p.name for p in tmp_path.iterdir()] == ["sources.yaml"]  # no temp file left


def test_the_settings_the_agent_is_told_about_are_the_readable_boards():
    settings = boards.board_settings()
    assert settings["greenhouse"] == ("board",)
    assert settings["workday"] == ("host", "tenant", "site")
    assert "llm" not in settings and "none" not in settings


def test_from_url_maps_ats_boards_and_career_sites_and_rejects_aggregators():
    assert boards.from_url("https://boards.greenhouse.io/acme") == {
        "source": "greenhouse",
        "board": "acme",
    }
    assert boards.from_url("https://acme.wd5.myworkdayjobs.com/en-US/Careers") == {
        "source": "workday",
        "host": "acme.wd5.myworkdayjobs.com",
        "tenant": "acme",
        "site": "Careers",
    }
    assert boards.from_url("https://jobs.smartrecruiters.com/Acme") == {
        "source": "smartrecruiters",
        "company": "Acme",
    }
    assert boards.from_url("https://careers.acme.example/jobs") == {
        "source": "llm",
        "careers_url": "https://careers.acme.example/jobs",
    }
    assert boards.from_url("https://careers.acme.example/jobs", allow_llm=False) is None
    assert boards.from_url("https://www.linkedin.com/jobs/view/123") is None
    assert boards.from_url("http://127.0.0.1/careers") is None


def test_resolve_url_requires_ats_or_verified_employer_career_site():
    assert (
        boards.resolve_url(
            "https://customboard.example/jobs/123",
            company="Acme",
        )
        is None
    )
    assert (
        boards.resolve_url(
            "https://careers.acme.example/privacy",
            company="Acme",
        )
        is None
    )
    assert (
        boards.resolve_url(
            "https://careers.acme.example/jobs/42",
            company="Acme",
            blocked_hosts=("acme.example",),
        )
        is None
    )
    res = boards.resolve_url(
        "https://careers.acme.example/jobs/42",
        company="Acme",
    )
    assert res is not None and res.kind == "career_site"
    mapped = boards.resolve_url(
        "https://jobs.otherbrand.example/openings/9",
        company="Acme",
        sources={"Acme": {"source": "llm", "careers_url": "https://jobs.otherbrand.example"}},
    )
    assert mapped is not None and mapped.kind == "career_site"


def test_resolve_url_rejects_another_employers_ats_board_and_reads_the_right_page_link():
    other = "https://boards.greenhouse.io/globex/jobs/7"
    assert boards.resolve_url(other, company="Acme") is None
    res = boards.resolve_url("https://boards.greenhouse.io/acme/jobs/7", company="Acme")
    assert res is not None and res.kind == "ats_posting"
    # An ATS link that isn't the company's own is fine when sources.yaml maps that board to it.
    mapped = boards.resolve_url(
        other, company="Acme", sources={"Acme": {"source": "greenhouse", "board": "globex"}}
    )
    assert mapped is not None and mapped.source == "greenhouse"

    page = (
        '<html><body><a href="https://boards.greenhouse.io/globex/jobs/7">Related jobs</a>'
        '<a href="https://careers.acme.example/jobs/42">Apply</a></body></html>'
    )
    res = boards.resolve_url(
        "https://www.indeed.com/viewjob?jk=abc", company="Acme", fetch_page=lambda _u: page
    )
    assert res is not None and res.url == "https://careers.acme.example/jobs/42"
    res = boards.resolve_url(
        "https://www.indeed.com/viewjob?jk=abc", company="Initech", fetch_page=lambda _u: page
    )
    assert res is None


def test_read_sources_is_empty_without_a_file_and_reads_the_boards_otherwise(tmp_path):
    path = tmp_path / "sources.yaml"
    assert boards.read_sources(path) == {}
    path.write_text("Acme Analytics:\n  source: greenhouse\n  board: acme\n", encoding="utf-8")
    assert boards.read_sources(path) == {
        "Acme Analytics": {"source": "greenhouse", "board": "acme"}
    }
