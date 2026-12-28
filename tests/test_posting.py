"""posting.read: one stored job's full text and application form, re-read at apply time.

Every board call and page fetch is a fake; nothing here touches the network.
"""

import pytest

from job_pipeline import posting
from job_pipeline.forms import Field
from job_pipeline.models import Job
from job_pipeline.posting import Posting
from job_pipeline.sources import Link, Source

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


def test_still_listed_asks_the_board_for_the_one_posting(monkeypatch):
    board = use(monkeypatch, Board(one=(listed("fake:acme:42", LONG), None)))
    assert posting.still_listed(stored(), ENTRY)
    [(name, job, params, form)] = board.calls  # no board download, no form
    assert (name, job.job_id, params, form) == (
        "read_one",
        "fake:acme:42",
        {"board": "acme"},
        False,
    )
    board.one = (None, None)
    assert not posting.still_listed(stored(), ENTRY)


def test_still_listed_takes_a_described_posting_as_still_there(monkeypatch):
    board = use(monkeypatch, Board())
    assert posting.still_listed(stored(), ENTRY)
    board.text = ""  # describe() answers nothing for a posting it no longer has
    assert not posting.still_listed(stored(), ENTRY)


def test_still_listed_finds_the_posting_in_the_boards_listing_once_per_batch(monkeypatch):
    board = use(monkeypatch, Board(describe=False, jobs=[listed("fake:acme:42", LONG)]))
    listings = posting.Listings()
    assert posting.still_listed(stored(), ENTRY, listings)
    assert not posting.still_listed(stored(id=8, job_id="fake:acme:43"), ENTRY, listings)
    assert [c[0] for c in board.calls] == ["fetch"]  # the board was downloaded once


@pytest.mark.parametrize(
    ("board", "says"),
    [
        (Board(one=(None, None)), False),  # it no longer has the posting
        (Board(one=RuntimeError("boom")), None),
        (Board(text=RuntimeError("boom")), None),
        (Board(describe=False, jobs=RuntimeError("boom")), None),
    ],
)
def test_still_listed_tells_a_lost_posting_from_a_board_that_couldnt_be_asked(
    monkeypatch, board, says
):
    use(monkeypatch, board)
    listings = posting.Listings()
    assert posting.still_listed(stored(), ENTRY, listings) is says
    assert posting.still_listed(stored(), ENTRY, listings) is says  # the same from a kept listing


def test_a_job_with_no_board_is_not_listed(monkeypatch):
    board = use(monkeypatch, Board())
    assert not posting.still_listed(stored(source="llm", job_id="llm:1"), None)
    assert board.calls == []


def test_page_text_skips_aggregator_urls(monkeypatch):
    monkeypatch.setattr(posting, "get_text", lambda _u: pytest.fail("must not fetch aggregator"))
    assert posting.page_text("https://www.linkedin.com/jobs/view/123") == ""


def test_extract_canonical_links_prioritizes_ats_and_skips_gated_pages():
    html_body = (
        '<html><head><link rel="canonical" href="https://www.indeed.com/viewjob?jk=1"></head>'
        '<body><a href="https://careers.acme.example/about">About</a>'
        '<a href="https://boards.greenhouse.io/acme/jobs/123">Apply</a></body></html>'
    )
    assert posting.extract_canonical_links(html_body) == [
        "https://boards.greenhouse.io/acme/jobs/123",
        "https://careers.acme.example/about",
    ]
    assert posting.is_gated('<div class="g-recaptcha"></div>')
    assert (
        posting.extract_canonical_links(
            '<div class="g-recaptcha"><a href="https://acme.example">x</a></div>'
        )
        == []
    )


def test_extract_canonical_links_ignores_policy_social_and_same_host_links():
    html_body = (
        "<html><body>"
        '<a href="https://example.org/privacy">Privacy Policy</a>'
        '<a href="https://acme.example/terms-of-service">Terms</a>'
        '<a href="https://twitter.com/acme">Twitter</a>'
        '<a href="https://customboard.example/jobs/other">Other</a>'
        '<a href="https://acme.example/blog">Blog</a>'
        '<a href="https://careers.acme.example/jobs/42">Apply on company site</a>'
        "</body></html>"
    )
    assert posting.extract_canonical_links(
        html_body, base_url="https://customboard.example/jobs/1"
    ) == ["https://careers.acme.example/jobs/42"]


@pytest.mark.parametrize(
    "url",
    [
        "https://careers.acme.example/careers/privacy-engineer",
        "https://careers.acme.example/jobs/privacy-policy-manager",
        "https://careers.acme.example/jobs/terms-analyst.html",
        "https://careers.acme.example/jobs/cookie-decorator",
        "https://acme.wd1.myworkdayjobs.com/en-US/Careers/job/Boston/Privacy-Engineer_R1",
        "https://acme.wd1.myworkdayjobs.com/Careers/job/Boston/Data-Engineer_R1",
        # A posting on a board counts whatever its folders are called.
        "https://acme.wd1.myworkdayjobs.com/Careers/job/Privacy/Counsel_R2",
        # The careers pages of the social and web-service companies themselves.
        "https://www.cloudflare.com/careers/jobs/",
        "https://www.cloudflare.com/en-gb/careers",
        "https://www.reddit.com/careers",
        "https://discord.com/jobs/123",
        "https://careers.tiktok.com/position/123/detail",
        "https://careers.x.com/en",
    ],
)
def test_job_links_and_the_social_hosts_own_careers_pages_are_career_urls(url):
    assert not posting.is_non_career_url(url)
    assert posting.resolve_canonical_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "https://acme.example/privacy",
        "https://acme.example/privacy-policy",
        "https://acme.example/privacy-policy.html",
        "https://acme.example/careers/privacy-notice-for-applicants",
        "https://acme.example/privacy-notice-california",
        "https://acme.example/terms-of-use",
        "https://acme.example/terms-and-conditions",
        "https://acme.example/cookie-settings",
        "https://careers.acme.example/login",
        # Social posts, invites, member names, communities, customers and short links.
        "https://www.reddit.com/r/jobs/comments/abc/hiring",
        "https://jobs.reddit.com/",
        "https://discord.com/invite/jobs",
        "https://discord.gg/careers",
        "https://x.com/jobs",
        "https://x.com/acme/status/1",
        "https://www.facebook.com/jobs/123",
        "https://www.facebook.com/acme/jobs",
        "https://www.instagram.com/careers",
        "https://careers.sentry.io/issues/1",
        "https://community.cloudflare.com/careers",
        "https://www.cloudflare.com/products",
        "https://www.cloudflare.com/careers/privacy-policy",
        "https://bit.ly/careers",
    ],
)
def test_policy_social_and_short_links_are_not_career_urls(url):
    assert posting.is_non_career_url(url)
    assert posting.resolve_canonical_url(url) is None


def test_resolve_canonical_url_rejects_unverified_redirect_params():
    privacy_redir = "https://www.indeed.com/rc/clk?jk=abc&url=https%3A%2F%2Fexample.org%2Fprivacy"
    assert posting.resolve_canonical_url(privacy_redir) is None
    ats_redir = (
        "https://www.indeed.com/rc/clk?jk=abc&url="
        "https%3A%2F%2Fboards.greenhouse.io%2Facme%2Fjobs%2F42"
    )
    assert posting.resolve_canonical_url(ats_redir) == "https://boards.greenhouse.io/acme/jobs/42"


def test_a_company_matches_its_own_domain_not_a_subdomain_of_someone_elses():
    assert posting.company_matches_host("Acme", "careers.acme.example")
    assert posting.company_matches_host("Acme Robotics, Inc.", "www.acme.com")
    assert posting.company_matches_host("Acme", "jobs.us.acme.co.uk")
    assert not posting.company_matches_host("Acme", "acme.hiringfeed.example")
    assert not posting.company_matches_host("Acme", "careers.acme.hiringfeed.example")
    assert not posting.company_matches_host("Acme", "careers.globex.example")
    # The name with a corporate word counts; inside a longer, unrelated name it doesn't.
    assert posting.company_matches_host("Acme", "acmecareers.example")
    assert posting.company_matches_host("Acme", "getacme.example")
    assert not posting.company_matches_host("Acme", "acmejobboard.example")
    assert not posting.company_matches_host("Acme Robotics", "robo.example")


def test_ats_links_belong_to_the_company_whose_board_they_name():
    own, other = (
        "https://boards.greenhouse.io/acme/jobs/1",
        "https://boards.greenhouse.io/globex/jobs/7",
    )
    assert posting.ats_matches_company(own, "Acme")
    assert posting.ats_matches_company("https://jobs.lever.co/acme-robotics", "Acme Robotics Inc")
    assert not posting.ats_matches_company(other, "Acme")
    assert not posting.ats_matches_company("https://example.org/privacy", "Acme")
    # A board whose name isn't the company's counts when its sources.yaml entry names it.
    mapped = {"source": "greenhouse", "board": "globex"}
    assert posting.ats_matches_company(other, "Acme", mapped)
    assert not posting.ats_matches_company(other, "Acme", mapped | {"board": "initech"})
    # A company named for the ATS doesn't own every board on it.
    assert not posting.ats_matches_company(other, "Greenhouse Software")


def test_an_eightfold_link_is_its_domains_company_without_an_entry():
    def link(host, domain):
        return f"https://{host}/careers?pid=42&domain={domain}"

    assert posting.ats_matches_company(link("acme.eightfold.ai", "acme.com"), "Acme")
    assert posting.ats_matches_company(link("jobs.acme.com", "acme.com"), "Acme Robotics")
    assert not posting.ats_matches_company(link("globex.eightfold.ai", "globex.com"), "Acme")
    # The domain in the link isn't enough on another employer's site.
    assert not posting.ats_matches_company(link("globex.eightfold.ai", "acme.com"), "Acme")
    assert not posting.ats_matches_company(link("jobs.globex.com", "acme.com"), "Acme")
    mapped = {"source": "eightfold", "base": "https://jobs.globex.com", "domain": "globex.com"}
    assert posting.ats_matches_company(link("jobs.globex.com", "globex.com"), "Acme", mapped)


def test_a_board_named_for_part_of_a_word_is_another_companys():
    meta = "https://boards.greenhouse.io/meta/jobs/1"
    assert not posting.ats_matches_company(meta, "Metaphysic AI")
    assert not posting.company_matches_host("Metaphysic AI", "careers.meta.com")
    assert posting.ats_matches_company(meta, "Meta Platforms")
    two_words = "https://boards.greenhouse.io/summitcity/jobs/1"
    assert posting.ats_matches_company(two_words, "Summit City Robotics")


def test_a_company_site_link_counts_only_on_the_companys_own_site():
    entry = {"source": "greenhouse", "board": "acmehq"}

    def ours(url):
        return posting.ats_matches_company(url, "Acme", entry)

    assert ours("https://careers.acme.com/jobs?gh_jid=123")
    assert not ours("https://careers.globex.com/jobs?gh_jid=123")
    assert not ours("https://boards.greenhouse.io/embed/job_board?for=globex&gh_jid=123")
    # A site named like the mapped board is the company's, whatever the company is called.
    assert posting.ats_matches_company("https://acmehq.com/jobs?gh_jid=123", "Zenith", entry)


def test_extract_canonical_links_for_a_company_drops_other_employers_boards():
    html_body = (
        "<html><body>"
        '<a href="https://boards.greenhouse.io/globex/jobs/7">Related jobs</a>'
        '<a href="https://careers.acme.example/jobs/42">Apply</a>'
        '<a href="https://boards.greenhouse.io/acme/jobs/9">Another opening</a>'
        "</body></html>"
    )
    assert posting.extract_canonical_links(html_body, company="Acme") == [
        "https://boards.greenhouse.io/acme/jobs/9",
        "https://careers.acme.example/jobs/42",
    ]
    assert posting.extract_canonical_links(html_body)[0].endswith("/globex/jobs/7")


def test_resolve_canonical_url_needs_an_established_employer_or_board():
    agg = "https://www.indeed.com/viewjob?jk=abc"

    def page(*links):
        return lambda _u: "<html><body>" + "".join(links) + "</body></html>"

    newsletter = '<a href="https://example.org/newsletter">Get job alerts</a>'
    jobs_link = '<a href="https://example.org/jobs">Jobs</a>'
    ours = '<a href="https://boards.greenhouse.io/acme/jobs/9">Apply</a>'
    related = '<a href="https://boards.greenhouse.io/globex/jobs/7">Related jobs</a>'
    site = '<a href="https://careers.acme.example/jobs/42">Apply on company site</a>'

    # Without a company only an ATS board is established, and only when the page names one.
    assert posting.resolve_canonical_url(agg, fetch_html=page(newsletter)) is None
    assert posting.resolve_canonical_url(agg, fetch_html=page(jobs_link)) is None
    assert posting.resolve_canonical_url(agg, fetch_html=page(site)) is None
    assert posting.resolve_canonical_url(agg, fetch_html=page(newsletter, ours)) == (
        "https://boards.greenhouse.io/acme/jobs/9"
    )
    assert posting.resolve_canonical_url(agg, fetch_html=page(related, ours)) is None
    # With one, the page must link to that company's own board or site.
    assert posting.resolve_canonical_url(agg, fetch_html=page(related, ours), company="Acme") == (
        "https://boards.greenhouse.io/acme/jobs/9"
    )
    assert posting.resolve_canonical_url(agg, fetch_html=page(related, site), company="Acme") == (
        "https://careers.acme.example/jobs/42"
    )
    assert (
        posting.resolve_canonical_url(agg, fetch_html=page(newsletter, related), company="Acme")
        is None
    )
    redirect = (
        "https://www.indeed.com/rc/clk?url=https%3A%2F%2Fboards.greenhouse.io%2Fglobex%2Fjobs%2F7"
    )
    assert posting.resolve_canonical_url(redirect, company="Acme") is None
    assert posting.resolve_canonical_url(redirect) == "https://boards.greenhouse.io/globex/jobs/7"


# --- a job applied to somewhere other than its posting's page (its apply link) ---

OUTSIDE = "https://forms.example.com/apply/1"


def test_a_job_applied_to_elsewhere_never_shows_its_boards_form(monkeypatch, page):
    board = use(monkeypatch, Board(fields=FIELDS))
    row = stored(apply_url=OUTSIDE)
    assert posting.apply_url(row, ENTRY) == OUTSIDE
    assert posting.read_form(row, ENTRY) is None
    assert posting.form_board(row, ENTRY) is None
    got = posting.read(row, ENTRY)
    assert (got.text, got.fields) == (LONG, None)  # the posting is still its board's
    assert "form" not in [c[0] for c in board.calls]


def test_an_apply_link_on_a_known_board_is_read_from_that_board(monkeypatch, page):
    board = use(monkeypatch, Board(fields=FIELDS))
    asked = []
    monkeypatch.setattr(
        posting, "parse_link",
        lambda url, entry=None: asked.append(url) or Link("fake", {"board": "other"}, "9"),
    )  # fmt: skip
    row = stored(apply_url="https://boards.example/other/jobs/9")
    assert posting.read(row, ENTRY).fields == FIELDS
    assert posting.read_form(row, None) == FIELDS
    forms_asked = [(c[1].job_id, c[2]) for c in board.calls if c[0] == "form"]
    assert forms_asked == [("9", {"board": "other"})] * 2


def test_an_apply_link_that_is_the_jobs_own_link_changes_nothing(monkeypatch, page):
    use(monkeypatch, Board(fields=FIELDS))
    row = stored()
    row["apply_url"] = row["url"]
    assert posting.apply_link(row) == ""
    assert posting.read_form(row, ENTRY) == FIELDS
