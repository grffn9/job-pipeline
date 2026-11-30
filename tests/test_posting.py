"""posting.read: one stored job's full text and application form, re-read at apply time.

Every board call and page fetch is a fake; nothing here touches the network.
"""

import pytest

from job_pipeline import posting
from job_pipeline.forms import Field
from job_pipeline.models import Job
from job_pipeline.posting import Posting
from job_pipeline.sources import Source

LONG = " ".join(["Build agents with customers."] * 20)  # past posting.MIN_TEXT
ENTRY = {"source": "fake", "board": "acme", "ai_native": True, "notes": "Probed in November."}


def test_lookup_matches_the_company_name_case_insensitively():
    sources = {"Acme AI": ENTRY, "Other": {"source": "lever", "site": "other"}}
    assert posting.lookup(sources, "acme ai") is ENTRY
    assert posting.lookup(sources, "ACME AI") is ENTRY
    assert posting.lookup(sources, "Nobody") is None


def stored(**kw):
    """A decoded DB row as JobDB returns it."""
    row = {
        "id": 7,
        "company": "Acme AI",
        "title": "Forward Deployed Engineer",
        "url": "https://boards.example/acme/jobs/42",
        "source": "fake",
        "job_id": "fake:acme:42",
        "locations": ["New York, NY", "Remote"],
        "status": "new",
    }
    row.update(kw)
    return row


class Board:
    """A fake Source's hooks: canned replies (an Exception is raised) and every call made."""

    def __init__(self, *, text=LONG, fields=(), jobs=(), searchable=False, describe=True, one=None):
        self.text, self.fields, self.jobs, self.one, self.calls = text, fields, jobs, one, []
        self.source = Source(
            "fake",
            self.fetch,
            ("board",),
            describe=self.describe if describe else None,
            searchable=searchable,
            form=self.form if fields != () else None,
            read_one=self.read_one if one is not None else None,
        )

    def _reply(self, name, reply, *args):
        self.calls.append((name, *args))
        if isinstance(reply, Exception):
            raise reply
        return reply

    def describe(self, job, params):
        return self._reply("describe", self.text, job, params)

    def form(self, job, params):
        return self._reply("form", self.fields, job, params)

    def fetch(self, params, queries):
        return self._reply("fetch", self.jobs, params, queries)

    def read_one(self, job, params, form):
        return self._reply("read_one", self.one, job, params, form)


class Page:
    """Stands in for http.get_text."""

    def __init__(self, reply=""):
        self.reply, self.calls = reply, []

    def __call__(self, url, params=None, headers=None):
        self.calls.append(url)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.fixture
def page(monkeypatch):
    fake = Page()
    monkeypatch.setattr(posting, "get_text", fake)
    return fake


def use(monkeypatch, board):
    monkeypatch.setattr(posting, "registry", lambda: {"fake": board.source})
    return board


FIELDS = [Field("Resume", "file", True, "resume"), Field("Why Acme?", "long", True, "q1")]


def test_read_takes_the_form_and_the_described_text(monkeypatch, page):
    board = use(monkeypatch, Board(fields=FIELDS))
    assert posting.read(stored(), ENTRY) == Posting(LONG, FIELDS, "describe")
    [(form, job, params), (describe, described, same)] = board.calls
    assert (form, describe) == ("form", "describe")
    assert params == same == {"board": "acme"}  # source, ai_native and notes left out
    assert (
        job
        == described
        == Job(
            "Acme AI",
            "Forward Deployed Engineer",
            "https://boards.example/acme/jobs/42",
            location="New York, NY",
            source="fake",
            job_id="fake:acme:42",
        )
    )
    assert page.calls == []  # the board's text was long enough


def listed(job_id, description):
    return Job("", "Forward Deployed Engineer", "u", description=description, job_id=job_id)


@pytest.mark.parametrize(
    ("searchable", "queries"), [(False, []), (True, ["Forward Deployed Engineer"])]
)
def test_read_finds_the_posting_on_the_board_without_describe(
    monkeypatch, page, searchable, queries
):
    jobs = [listed("fake:acme:41", "Another role. " * 30), listed("fake:acme:42", LONG)]
    board = use(monkeypatch, Board(describe=False, jobs=jobs, searchable=searchable))
    assert posting.read(stored(), ENTRY) == Posting(LONG, None, "board")
    assert board.calls == [("fetch", {"board": "acme"}, queries)]


def test_read_asks_the_board_for_the_one_posting_and_its_form_when_it_can(monkeypatch, page):
    found = listed("fake:acme:42", LONG)
    board = use(monkeypatch, Board(fields=FIELDS, jobs=[found], one=(found, FIELDS)))
    got = posting.read(stored(), ENTRY)
    assert got == Posting(LONG, FIELDS, "board") and got.listed is found
    [(name, job, params, form)] = board.calls  # no board download, describe or second form read
    assert (name, job.job_id, params, form) == ("read_one", "fake:acme:42", {"board": "acme"}, True)
    assert page.calls == []


def test_read_without_the_form_asks_the_one_posting_for_no_form(monkeypatch, page):
    found = listed("fake:acme:42", LONG)
    board = use(monkeypatch, Board(fields=FIELDS, one=(found, None)))
    assert posting.read(stored(), ENTRY, form=False) == Posting(LONG, None, "board")
    assert [c[-1] for c in board.calls] == [False]


def test_a_posting_the_board_no_longer_has_is_read_from_its_page(monkeypatch, page):
    board = use(monkeypatch, Board(jobs=[listed("fake:acme:42", LONG)], one=(None, None)))
    page.reply = PAGE
    got = posting.read(stored(), ENTRY)
    assert (got.via, got.fields, got.listed) == ("page", None, None)
    assert [c[0] for c in board.calls] == ["read_one"]  # the whole board isn't downloaded


def test_a_one_posting_read_that_fails_still_reads_the_form(monkeypatch, page):
    board = use(monkeypatch, Board(fields=FIELDS, one=KeyError("changed")))
    page.reply = PAGE
    got = posting.read(stored(), ENTRY)
    assert (got.via, got.fields) == ("page", FIELDS)
    assert [c[0] for c in board.calls] == ["read_one", "form"]


PAGE = (
    "<html><head><style>p { color: red }</style><script>track()</script></head><body>"
    "<h1>Forward Deployed Engineer</h1><p>You will build agents with our customers &amp; ship "
    "them to production.</p>"
    + "<p>Work closely with research and product.</p>" * 10
    + "</body></html>"
)


def test_read_falls_back_to_the_page_without_its_html_when_the_board_text_is_short(
    monkeypatch, page
):
    use(monkeypatch, Board(text="Apply on our site."))
    page.reply = PAGE
    got = posting.read(stored(), ENTRY)
    assert page.calls == ["https://boards.example/acme/jobs/42"]
    assert got.via == "page"
    assert got.text.startswith(
        "Forward Deployed Engineer\nYou will build agents with our customers & ship"
    )
    assert not any(s in got.text for s in ("<", "track()", "color: red"))


def test_read_keeps_the_short_board_text_when_the_page_has_less(monkeypatch, page):
    use(monkeypatch, Board(text="A short but real description."))
    page.reply = "<html><p>Loading…</p></html>"
    assert posting.read(stored(), ENTRY) == Posting(
        "A short but real description.", None, "describe"
    )


def test_read_skips_the_page_when_the_row_has_no_url(monkeypatch, page):
    use(monkeypatch, Board(text="Short."))
    assert posting.read(stored(url=""), ENTRY) == Posting("Short.", None, "describe")
    assert page.calls == []


def test_a_form_that_fails_still_leaves_the_text(monkeypatch, page):
    use(monkeypatch, Board(fields=RuntimeError("unexpected shape")))
    assert posting.read(stored(), ENTRY) == Posting(LONG, None, "describe")


@pytest.mark.parametrize(
    "board",
    [
        pytest.param(lambda: Board(text=KeyError("board")), id="describe raises"),
        pytest.param(lambda: Board(describe=False, jobs=ValueError("bad json")), id="fetch raises"),
        pytest.param(
            lambda: Board(describe=False, jobs=[listed("fake:acme:41", LONG)]), id="not listed"
        ),
    ],
)
def test_a_board_that_fails_falls_back_to_the_page(monkeypatch, page, board):
    use(monkeypatch, board())
    page.reply = PAGE
    got = posting.read(stored(), ENTRY)
    assert (got.via, got.fields) == ("page", None)
    assert got.text.startswith("Forward Deployed Engineer")


def test_a_page_that_fails_keeps_what_the_board_gave(monkeypatch, page):
    use(monkeypatch, Board(text="Short.", fields=FIELDS))
    page.reply = OSError("connection reset")
    assert posting.read(stored(), ENTRY) == Posting("Short.", FIELDS, "describe")


@pytest.mark.parametrize(
    ("row", "entry"),
    [
        pytest.param(
            stored(source="llm", job_id=""), {"source": "llm", "careers_url": "x"}, id="llm"
        ),
        pytest.param(stored(source="none"), {"source": "none"}, id="none"),
        pytest.param(stored(source="smoke-signals"), ENTRY, id="unknown source"),
        pytest.param(stored(), None, id="no sources.yaml entry"),
        pytest.param(stored(), {"source": "fake", "site": "acme"}, id="params missing"),
        pytest.param(stored(job_id=""), ENTRY, id="no board id"),
    ],
)
def test_rows_the_board_cannot_serve_read_only_the_page(monkeypatch, page, row, entry):
    board = use(monkeypatch, Board(fields=FIELDS))
    page.reply = PAGE
    got = posting.read(row, entry)
    assert (got.via, got.fields, board.calls) == ("page", None, [])
    assert page.calls == ["https://boards.example/acme/jobs/42"]


def test_nothing_to_read_gives_an_empty_posting(monkeypatch, page):
    use(monkeypatch, Board())
    assert posting.read(stored(source="llm", url=""), None) == Posting()


def test_the_entry_names_the_source_when_the_row_does_not(monkeypatch, page):
    board = use(monkeypatch, Board())
    assert posting.read(stored(source=""), ENTRY).via == "describe"
    assert board.calls[0][1].source == "fake"


# --- board: which board a stored job's form is on, for `apply --fill` ---


def test_board_names_the_jobs_source_params_and_id():
    b = posting.board(stored(source="greenhouse", job_id="gh:acme:42"), {
        "source": "greenhouse", "board": "acme", "ai_native": True,
    })  # fmt: skip
    assert (b.source.name, b.params, b.job.job_id) == (
        "greenhouse",
        {"board": "acme"},
        "gh:acme:42",
    )


def test_board_follows_the_link_of_a_job_entered_by_hand():
    row = stored(
        source="manual",
        job_id="",
        url="https://jobs.lever.co/acme/c8e7cb17-1934-499d-8f0b-7a5976a8ffd2",
        entered="manual",
    )
    b = posting.board(row, None)
    assert (b.source.name, b.params) == ("lever", {"site": "acme"})
    assert b.job.job_id == "lever:acme:c8e7cb17-1934-499d-8f0b-7a5976a8ffd2"


@pytest.mark.parametrize(
    ("row", "entry"),
    [
        (stored(source="llm", job_id="x"), {"source": "llm"}),
        (stored(source="greenhouse", job_id=""), {"source": "greenhouse", "board": "acme"}),
        (stored(source="greenhouse", job_id="gh:acme:1"), None),
        (stored(source="greenhouse", job_id="gh:acme:1"), {"source": "greenhouse"}),
    ],
)
def test_board_is_none_when_the_row_or_entry_cannot_say(row, entry):
    assert posting.board(row, entry) is None


def test_form_reads_the_boards_form_and_never_raises(monkeypatch):
    fields = [Field("Resume", "file", True, "resume")]
    board = Board(fields=fields)
    monkeypatch.setattr(posting, "registry", lambda: {"fake": board.source})
    b = posting.board(stored(), ENTRY)
    assert posting.form(b) == fields
    board.fields = RuntimeError("board changed")
    assert posting.form(b) is None


def test_read_form_asks_the_board_for_its_form_alone(monkeypatch, page):
    found = listed("fake:acme:42", LONG)
    board = use(monkeypatch, Board(fields=FIELDS, one=(found, FIELDS)))
    assert posting.read_form(stored(), ENTRY) == FIELDS
    assert [c[0] for c in board.calls] == ["form"]  # no posting text, no board download
    assert page.calls == []


def test_read_form_through_the_one_posting_read_when_the_board_has_no_form_hook(monkeypatch, page):
    found = listed("fake:acme:42", LONG)
    board = use(monkeypatch, Board(one=(found, FIELDS)))
    assert posting.read_form(stored(), ENTRY) == FIELDS
    assert [(c[0], c[-1]) for c in board.calls] == [("read_one", True)]


@pytest.mark.parametrize(
    ("row", "entry", "board"),
    [
        (stored(), None, Board(fields=FIELDS)),  # no sources.yaml entry
        (stored(source="llm", job_id="x"), {"source": "llm"}, Board(fields=FIELDS)),
        (stored(), ENTRY, Board()),  # a board that serves no form
        (stored(), ENTRY, Board(fields=RuntimeError("board changed"))),
    ],
)
def test_read_form_is_none_when_the_form_cannot_be_read(monkeypatch, page, row, entry, board):
    use(monkeypatch, board)
    assert posting.read_form(row, entry) is None
    assert page.calls == []


def test_apply_url_is_the_boards_form_page_else_the_jobs_link(monkeypatch):
    board = use(monkeypatch, Board())
    assert posting.apply_url(stored(), ENTRY) == "https://boards.example/acme/jobs/42"
    board.source = Source(
        "fake", board.fetch, ("board",),
        apply_page=lambda params, job_id: f"https://apply.example/{params['board']}/{job_id}",
    )  # fmt: skip
    assert posting.apply_url(stored(), ENTRY) == "https://apply.example/acme/fake:acme:42"
    assert posting.apply_url(stored(), None) == "https://boards.example/acme/jobs/42"
    assert posting.apply_url(stored(url=None), None) == ""
