"""`job-pipeline add` on a job board's own link: the board's form is read at apply, with no
sources.yaml entry. HTTP is faked at job_pipeline.http._request, the agent is a FakeRunner and
everything lives in tmp_path."""

import html
import json
from datetime import date
from types import SimpleNamespace

import pytest
from test_apply_build import FakeRunner, write_docx

from job_pipeline import agent, apply, cli, http, llm, manual, posting, sources
from job_pipeline.agent import AgentSpec
from job_pipeline.db import ENTERED_MANUAL, ENTERED_SCAN, JobDB
from job_pipeline.http import FetchError
from job_pipeline.models import Job
from job_pipeline.prefs import Prefs
from job_pipeline.sources import Link, Source, amazon, parse_link, workable

UUID = "c8e7cb17-1934-499d-8f0b-7a5976a8ffd2"
POSTING = " ".join(["Build and ship production machine learning systems."] * 8)
ESSAY = "Why do you want to work here?"
STUB_PAGE = "<p>Enable JavaScript to view this job.</p>"


@pytest.mark.parametrize(
    ("url", "source", "params", "job_id"),
    [
        (
            "https://boards.greenhouse.io/acme/jobs/123",
            "greenhouse",
            {"board": "acme"},
            "gh:acme:123",
        ),
        (
            "https://job-boards.greenhouse.io/acme/jobs/123/?gh_src=x#app",
            "greenhouse",
            {"board": "acme"},
            "gh:acme:123",
        ),
        (
            "https://boards.greenhouse.io/embed/job_app?for=acme&token=123",
            "greenhouse",
            {"board": "acme"},
            "gh:acme:123",
        ),
        (
            f"https://jobs.lever.co/acme/{UUID}",
            "lever",
            {"site": "acme"},
            f"lever:acme:{UUID}",
        ),
        (
            f"https://jobs.lever.co/acme/{UUID.upper()}/apply?lever-source=x",
            "lever",
            {"site": "acme"},
            f"lever:acme:{UUID}",
        ),
        (
            f"https://jobs.eu.lever.co/acme/{UUID}",
            "lever",
            {"site": "acme", "region": "eu"},
            f"lever:acme:{UUID}",
        ),
        (
            f"https://jobs.ashbyhq.com/acme/{UUID}",
            "ashby",
            {"org": "acme"},
            f"ashby:acme:{UUID}",
        ),
        (
            f"https://jobs.ashbyhq.com/Acme%20AI/{UUID}/application",
            "ashby",
            {"org": "Acme%20AI"},
            f"ashby:Acme%20AI:{UUID}",
        ),
        (
            "https://apply.workable.com/acme/j/ABC123DEF/",
            "workable",
            {"account": "acme"},
            "workable:acme:ABC123DEF",
        ),
        (
            "https://apply.workable.com/acme/j/ABC123DEF/apply/",
            "workable",
            {"account": "acme"},
            "workable:acme:ABC123DEF",
        ),
        (
            "https://acme.workable.com/j/ABC123DEF",
            "workable",
            {"account": "acme"},
            "workable:acme:ABC123DEF",
        ),
    ],
)
def test_a_board_link_names_its_board_and_job(url, source, params, job_id):
    assert parse_link(url) == Link(source, params, job_id)


WORKDAY = "https://acme.wd5.myworkdayjobs.com"


@pytest.mark.parametrize("site", ["Careers", "en-US/Careers"])
@pytest.mark.parametrize("posting_path", ["job/Boston/ML-Engineer_R1", "details/ML-Engineer_R1"])
@pytest.mark.parametrize("tail", ["", "/", "/apply", "/apply/", "/apply/applyManually?source=x"])
def test_a_workday_apply_page_names_its_posting(site, posting_path, tail):
    assert parse_link(f"{WORKDAY}/{site}/{posting_path}{tail}") == Link(
        "workday",
        {"host": "acme.wd5.myworkdayjobs.com", "tenant": "acme", "site": "Careers"},
        f"wd:acme:/{posting_path}",
    )


def test_a_workday_place_named_apply_is_kept():
    link = parse_link(f"{WORKDAY}/Careers/job/Apply/ML-Engineer_R1/apply")
    assert link.job_id == "wd:acme:/job/Apply/ML-Engineer_R1"


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a link",
        "https://[bad",
        "ftp://boards.greenhouse.io/acme/jobs/123",
        "https://example.com/acme/jobs/123",
        "https://boards.greenhouse.io.evil.example/acme/jobs/123",
        "https://boards.greenhouse.io@evil.example/acme/jobs/123",
        "https://boards.greenhouse.io/acme",
        "https://boards.greenhouse.io/acme/jobs/not-a-number",
        "https://boards.greenhouse.io/embed/job_board?for=acme",
        "https://boards.greenhouse.io/embed/jobs/123",
        "https://boards.greenhouse.io/..%2F..%2Fother/jobs/123",
        "https://jobs.lever.co/acme",
        "https://jobs.lever.co/acme/not-a-uuid",
        f"https://jobs.lever.co/acme/{UUID}/other",
        f"https://jobs.lever.co/..%2Fother/{UUID}",
        "https://jobs.ashbyhq.com/acme",
        f"https://jobs.ashbyhq.com/..%2Fother/{UUID}",
        f"https://jobs.ashbyhq.com/acme/{UUID}/other",
        "https://apply.workable.com/acme",
        "https://apply.workable.com/acme/j/",
        "https://apply.workable.com/j/ABC123DEF",
        "https://www.workable.com/j/ABC123DEF",
        "https://jobs.workable.com/view/ABC123DEF",
    ],
)
def test_any_other_link_names_no_board(url):
    assert parse_link(url) is None


def _greenhouse_form() -> dict:
    return {
        "questions": [
            {
                "label": "Resume/CV",
                "required": True,
                "fields": [{"name": "resume", "type": "input_file"}],
            },
            {
                "label": ESSAY,
                "required": True,
                "fields": [{"name": "question_1", "type": "textarea"}],
            },
        ]
    }


def _lever_form() -> str:
    card = {"fields": [{"id": "q1", "text": ESSAY, "type": "textarea", "required": True}]}
    value = html.escape(json.dumps(card), quote=True)
    return (
        '<input name="resume" type="file">'
        f'<input type="hidden" value="{value}" name="cards[abc][baseTemplate]">'
    )


def _ashby_posting() -> dict:
    """ApiJobPosting's reply: the posting and its form, from one query."""
    fields = [
        {"isRequired": True, "field": {"title": "Resume", "type": "File", "path": "resume"}},
        {"isRequired": True, "field": {"title": ESSAY, "type": "LongText", "path": "q1"}},
    ]
    sections = [{"fieldEntries": fields}]
    return {
        "data": {
            "jobPosting": {
                "id": UUID,
                "title": "ML Engineer",
                "locationName": "Boston, MA",
                "descriptionHtml": f"<p>{POSTING}</p>",
                "applicationForm": {"sections": sections},
            }
        }
    }


def _workable_form() -> list:
    return [
        {
            "fields": [
                {"id": "resume", "label": "Resume", "type": "file", "required": True},
                {"id": "q1", "label": ESSAY, "type": "paragraph", "required": True},
            ]
        }
    ]


GREENHOUSE = "https://boards.greenhouse.io/acme/jobs/123"
LEVER = f"https://jobs.lever.co/acme/{UUID}"
ASHBY = f"https://jobs.ashbyhq.com/Acme%20AI/{UUID}"
WORKABLE = "https://apply.workable.com/acme/j/ABC123DEF/"
BOARDS = {
    # Greenhouse, Lever and Ashby are read one posting at a time: their whole boards are never
    # here.
    GREENHOUSE: {
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs/123"
        "?questions=true&pay_transparency=true": {
            "id": 123, "title": "ML Engineer", "absolute_url": GREENHOUSE,
            "location": {"name": "Boston, MA"}, "content": f"<p>{POSTING}</p>",
            **_greenhouse_form(),
        },
    },
    LEVER: {
        f"https://api.lever.co/v0/postings/acme/{UUID}?mode=json": {
            "id": UUID, "text": "ML Engineer", "hostedUrl": LEVER, "descriptionPlain": POSTING,
            "categories": {"location": "Boston, MA"},
        },
        f"{LEVER}/apply": _lever_form(),
    },
    ASHBY: {"https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobPosting": _ashby_posting()},
    WORKABLE: {
        "https://apply.workable.com/api/v2/accounts/acme/jobs/ABC123DEF": {
            "title": "ML Engineer",
            "location": {"city": "Boston, MA"},
            "description": f"<p>{POSTING}</p>",
        },
        "https://apply.workable.com/api/v1/jobs/ABC123DEF/form": _workable_form(),
    },
}  # fmt: skip


@pytest.fixture
def web(monkeypatch):
    """The web as a dict of URL -> reply: anything else is a 404, and every request is logged."""
    ns = SimpleNamespace(replies={}, asked=[], bodies=[])

    def fake_request(url, data=None, headers=None, method=None, retries=3):
        ns.asked.append(url)
        if data:
            ns.bodies.append(json.loads(data))
        if url not in ns.replies:
            raise FetchError(f"HTTP 404 for {url}")
        reply = ns.replies[url]
        return (reply if isinstance(reply, str) else json.dumps(reply)).encode()

    monkeypatch.setattr(http, "_request", fake_request)
    return ns


@pytest.fixture
def adding(tmp_path, monkeypatch, web):
    """`job-pipeline add` with nobody at the terminal, an empty sources.yaml and a résumé folder."""
    monkeypatch.setattr(agent.shutil, "which", lambda name: str(tmp_path / "bin" / name))
    resume = tmp_path / "resume"
    resume.mkdir()
    (resume / "profile.md").write_text("Jane Doe, ML engineer.", encoding="utf-8")
    write_docx(resume / "template.docx", ["Jane Doe"])
    monkeypatch.setenv("JOB_PIPELINE_RESUME_DIR", str(resume))
    monkeypatch.setenv("JOB_PIPELINE_APPLICATIONS", str(tmp_path / "apps"))
    (tmp_path / "sources.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(manual, "interactive", lambda: False)
    return SimpleNamespace(tmp=tmp_path, db=tmp_path / "jobs.db", apps=tmp_path / "apps", web=web)


def add(ns, link, *argv):
    return cli.main(
        ["add", link, "--company", "Acme", "--title", "ML Engineer", "--no-apply",
         "--llm", "none", *argv, "--db", str(ns.db), "--sources", str(ns.tmp / "sources.yaml")]
    )  # fmt: skip


def only_row(ns):
    with JobDB(ns.db, create=False) as db:
        (row,) = db.list()
    return row


def build(ns, row, entry=None):
    runner = FakeRunner()
    with JobDB(ns.db, create=False) as db:
        out = apply.build(
            db,
            row,
            entry,
            prefs=Prefs(),
            applications=ns.apps,
            resume_dir=ns.tmp / "resume",
            prompts_dir=None,
            opts=apply.Options(AgentSpec("claude")),
            runner=runner,
            today=date(2026, 11, 22),
        )
    return out


@pytest.mark.parametrize("link", list(BOARDS))
def test_an_added_board_job_reaches_apply_with_its_form_read(adding, link):
    adding.web.replies = {link: STUB_PAGE, **BOARDS[link]}
    assert add(adding, link) == 0
    row = only_row(adding)
    found = parse_link(link)
    assert (row["source"], row["job_id"]) == (found.source, found.job_id)
    assert (row["entered"], row["learned_via"]) == (ENTERED_MANUAL, "")

    out = build(adding, row)

    assert out.status == "built", out.message
    assert not any("application form not read" in flag for flag in out.flags)
    assert any("1 required essay" in flag for flag in out.flags)
    notes = (adding.apps / out.packet / apply.NOTES).read_text(encoding="utf-8")
    assert ESSAY in notes


def test_ashby_gets_the_org_name_decoded_for_its_form(web):
    web.replies = BOARDS[ASHBY]
    fields = posting.read({"url": ASHBY, "entered": ENTERED_MANUAL}, None).fields
    assert [f.label for f in fields] == ["Resume", ESSAY]
    assert web.bodies[0]["variables"]["organizationHostedJobsPageName"] == "Acme AI"


@pytest.mark.parametrize("link", list(BOARDS))
def test_a_page_that_needs_javascript_is_read_from_its_board(web, link):
    web.replies = {link: STUB_PAGE, **BOARDS[link]}
    assert manual.read_link(link).text == POSTING


def test_reading_a_link_for_add_does_not_fetch_its_form(web):
    web.replies = {LEVER: STUB_PAGE, **BOARDS[LEVER]}
    manual.read_link(LEVER)
    assert f"{LEVER}/apply" not in web.asked


def test_a_pasted_posting_stays_while_the_board_form_is_read(adding):
    pasted = " ".join(["This is the posting exactly as I pasted it for this role."] * 6)
    path = adding.tmp / "posting.txt"
    path.write_text(pasted, encoding="utf-8")
    adding.web.replies = {GREENHOUSE: STUB_PAGE, **BOARDS[GREENHOUSE]}
    assert add(adding, GREENHOUSE, "--posting-file", str(path)) == 0

    out = build(adding, only_row(adding))

    assert out.status == "built", out.message
    assert not any("application form not read" in flag for flag in out.flags)
    saved = (adding.apps / out.packet / apply.DESCRIPTION).read_text(encoding="utf-8")
    assert pasted in saved
    assert POSTING not in saved


def test_the_link_beats_a_sources_entry_for_another_board(web):
    web.replies = BOARDS[GREENHOUSE]
    row = {"url": GREENHOUSE, "entered": ENTERED_MANUAL, "source": "greenhouse"}
    read = posting.read(row, {"source": "greenhouse", "board": "someone-else"})
    assert read.fields
    assert not any("someone-else" in url for url in web.asked)


def test_a_job_added_before_links_were_recognized_gets_its_form(web):
    web.replies = BOARDS[WORKABLE]
    row = {"url": WORKABLE, "entered": ENTERED_MANUAL, "source": "manual", "job_id": ""}
    assert posting.read(row, None).fields


def test_a_scanned_job_still_uses_its_sources_entry(web):
    web.replies = BOARDS[GREENHOUSE]
    row = {
        "url": "https://boards.greenhouse.io/other/jobs/123",
        "entered": ENTERED_SCAN,
        "source": "greenhouse",
        "job_id": "gh:acme:123",
    }
    assert posting.read(row, {"source": "greenhouse", "board": "acme"}).fields
    assert not any("/boards/other/" in url for url in web.asked)


def test_an_unknown_link_stays_a_manual_job_read_from_its_page(adding):
    link = "https://example.com/careers/1"
    adding.web.replies = {link: f"<p>{POSTING}</p>"}
    assert add(adding, link) == 0
    row = only_row(adding)
    assert (row["source"], row["job_id"], row["entered"]) == ("manual", "", ENTERED_MANUAL)

    out = build(adding, row)

    assert out.status == "built", out.message
    assert "application form not read: AI rule and essay questions not checked" in out.flags


@pytest.mark.parametrize("link", list(BOARDS))
def test_a_board_that_cannot_be_read_falls_back_to_the_page(adding, link):
    adding.web.replies = {link: f"<p>{POSTING}</p>"}  # every board API call is a 404
    assert add(adding, link) == 0

    out = build(adding, only_row(adding))

    assert out.status == "built", out.message
    assert "application form not read: AI rule and essay questions not checked" in out.flags


COMPANY_SITE = "https://careers.acme.example/jobs/123?gh_jid=123"
ACME_ENTRY = {"source": "greenhouse", "board": "acme"}


def test_a_company_site_link_uses_the_board_in_sources():
    assert parse_link(COMPANY_SITE, ACME_ENTRY) == Link(
        "greenhouse", {"board": "acme"}, "gh:acme:123"
    )


@pytest.mark.parametrize(
    ("url", "entry"),
    [
        (COMPANY_SITE, None),
        (COMPANY_SITE, {}),
        (COMPANY_SITE, {"source": "lever", "site": "acme"}),
        (COMPANY_SITE, {"source": "greenhouse"}),
        (COMPANY_SITE, {"source": "greenhouse", "board": "../other"}),
        ("https://careers.acme.example/jobs/123", ACME_ENTRY),
        ("https://careers.acme.example/?gh_jid=abc", ACME_ENTRY),
        ("https://careers.acme.example/?gh_jid=1&gh_jid=2", ACME_ENTRY),
        ("ftp://careers.acme.example/?gh_jid=123", ACME_ENTRY),
    ],
)
def test_a_company_site_link_needs_one_job_id_and_a_greenhouse_entry(url, entry):
    assert parse_link(url, entry) is None


ASHBY_SITE = f"https://www.acme.example/careers/roles?ashby_jid={UUID}"
ASHBY_ENTRY = {"source": "ashby", "org": "Acme%20AI"}
JOB_LINK = "https://www.acme.example/careers/roles?ashby_jid={id}"


@pytest.mark.parametrize("url", [ASHBY_SITE, ASHBY_SITE.replace(UUID, UUID.upper())])
def test_a_company_site_link_uses_the_ashby_org_in_sources(url):
    assert parse_link(url, ASHBY_ENTRY) == Link(
        "ashby", {"org": "Acme%20AI"}, f"ashby:Acme%20AI:{UUID}"
    )


def test_a_hand_added_ashby_site_link_opens_the_form_the_companys_site_embeds():
    """With job_link the board's hosted pages are off, so the plain form page is a 404."""
    row = {"entered": ENTERED_MANUAL, "url": ASHBY_SITE, "company": "Acme"}
    page = f"https://jobs.ashbyhq.com/acme/{UUID}/application"
    entry = {"source": "ashby", "org": "acme"}
    assert posting.apply_url(row, entry) == page
    assert posting.apply_url(row, entry | {"job_link": JOB_LINK}) == f"{page}?embed=js"


@pytest.mark.parametrize(
    ("url", "entry"),
    [
        (ASHBY_SITE, None),
        (ASHBY_SITE, ACME_ENTRY),
        (ASHBY_SITE, {"source": "ashby"}),
        (ASHBY_SITE, {"source": "ashby", "org": ""}),
        (ASHBY_SITE, {"source": "ashby", "org": "../other"}),
        (ASHBY_SITE, {"source": "ashby", "org": "acme%2Fother"}),
        ("https://www.acme.example/careers/roles", ASHBY_ENTRY),
        ("https://www.acme.example/careers/roles?ashby_jid=123", ASHBY_ENTRY),
        (f"{ASHBY_SITE}x", ASHBY_ENTRY),
        (f"{ASHBY_SITE}&ashby_jid={UUID}", ASHBY_ENTRY),
    ],
)
def test_a_company_site_link_needs_one_posting_id_and_an_ashby_org(url, entry):
    assert parse_link(url, entry) is None


def test_a_boards_own_link_wins_over_the_board_in_sources():
    found = parse_link(GREENHOUSE, {"source": "greenhouse", "board": "someone-else"})
    assert found.params == {"board": "acme"}


def test_a_company_site_job_reaches_apply_with_its_form_read(adding, monkeypatch):
    (adding.tmp / "sources.yaml").write_text(
        "Acme:\n  source: greenhouse\n  board: acme\n", encoding="utf-8"
    )
    adding.web.replies = {COMPANY_SITE: f"<p>{POSTING}</p>", **BOARDS[GREENHOUSE]}
    monkeypatch.setattr(apply, "Runner", lambda private=(), spend=None: FakeRunner())

    code = cli.main(
        ["add", COMPANY_SITE, "--company", "Acme", "--title", "ML Engineer", "--apply",
         "--llm", "none", "--db", str(adding.db), "--sources", str(adding.tmp / "sources.yaml")]
    )  # fmt: skip

    assert code == 0
    row = only_row(adding)
    assert (row["status"], row["entered"]) == ("ready", ENTERED_MANUAL)
    notes = (adding.apps / row["packet"] / apply.NOTES).read_text(encoding="utf-8")
    assert ESSAY in notes
    assert "application form not read" not in notes


@pytest.mark.parametrize("entry", [None, ACME_ENTRY])
def test_a_company_site_job_without_a_readable_board_uses_its_page(adding, entry):
    adding.web.replies = {COMPANY_SITE: f"<p>{POSTING}</p>"}  # the board's API is a 404
    assert add(adding, COMPANY_SITE) == 0

    out = build(adding, only_row(adding), entry)

    assert out.status == "built", out.message
    assert "application form not read: AI rule and essay questions not checked" in out.flags


class Drafts:
    """Plays llm.Chain for read_posting: the next canned answer, then the last one again."""

    def __init__(self, *replies):
        self.replies = list(replies)

    def run(self, prompt, web=False, task=None):
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return json.dumps(reply)


UUID_2 = "0b6f3f5e-58a1-4c39-a2c4-9d2c7a1e5f00"
LISTED = f"https://jobs.listed.example/acme/{UUID}"
LISTED_2 = f"https://jobs.listed.example/acme/{UUID_2}"
LISTED_JOBS = "https://api.listed.example/acme/jobs"


@pytest.fixture
def listed_board(monkeypatch):
    """A board read only through its whole listing (no describe() or read_one()), as Listings
    is for (Amazon, of the real ones)."""

    def fetch(params, queries):
        return [
            Job("", j["title"], j["url"], location=j["location"], description=POSTING,
                source="listed", job_id=f"listed:{params['org']}:{j['id']}")
            for j in http.get_json(f"https://api.listed.example/{params['org']}/jobs")
        ]  # fmt: skip

    def link(host, path, query):
        if host != "jobs.listed.example" or len(path) != 2:
            return None
        return {"org": path[0]}, f"listed:{path[0]}:{path[1]}"

    board = Source("listed", fetch, ("org",), link=link)
    real = sources.registry
    monkeypatch.setattr(sources, "registry", lambda: {**real(), "listed": board})
    monkeypatch.setattr(posting, "registry", sources.registry)


def add_batch(ns, monkeypatch, links, *replies):
    monkeypatch.setattr(
        llm, "posting_chain", lambda spec, model=None, ledger=None: Drafts(*replies)
    )
    path = ns.tmp / "links.txt"
    path.write_text("\n".join(links), encoding="utf-8")
    return cli.main(
        ["add", "--file", str(path), "--db", str(ns.db), "--sources", str(ns.tmp / "sources.yaml")]
    )


def test_a_batch_downloads_each_board_once(adding, monkeypatch, listed_board):
    adding.web.replies = {
        LISTED_JOBS: [
            {"id": UUID, "title": "ML Engineer", "url": LISTED, "location": "Boston, MA"},
            {"id": UUID_2, "title": "AI Engineer", "url": LISTED_2, "location": "Remote"},
        ]
    }

    assert add_batch(adding, monkeypatch, [LISTED, LISTED_2], {"company": "Acme"}) == 0

    assert adding.web.asked.count(LISTED_JOBS) == 1
    with JobDB(adding.db, create=False) as db:
        saved = {(r["title"], r["locations"][0]) for r in db.list()}
    assert saved == {("ML Engineer", "Boston, MA"), ("AI Engineer", "Remote")}


def test_amazon_is_the_board_read_through_its_listing():
    """The board Listings' docstring names; one that joins or leaves it changes that too."""
    boards = sources.registry().values()
    assert [s.name for s in boards if not (s.read_one or s.describe)] == ["amazon"]


def test_a_batch_of_amazon_links_searches_once(adding, monkeypatch):
    searches = []

    def search(url, params=None):
        searches.append(url)
        jobs = [(1234567, "ML Engineer"), (7654321, "AI Engineer")]
        return {
            "jobs": [
                {"id_icims": n, "title": t, "job_path": f"/en/jobs/{n}/x", "location": "US, NY",
                 "description": POSTING}
                for n, t in jobs
            ]
        }  # fmt: skip

    monkeypatch.setattr(amazon, "get_json", search)
    links = [f"https://www.amazon.jobs/en/jobs/{n}/x" for n in (1234567, 7654321)]
    assert add_batch(adding, monkeypatch, links, {"company": "Amazon"}) == 0
    assert searches == ["https://www.amazon.jobs/en/search.json"]
    with JobDB(adding.db, create=False) as db:
        assert {r["title"] for r in db.list()} == {"ML Engineer", "AI Engineer"}


def test_a_board_that_fails_is_tried_once_in_a_batch(adding, monkeypatch, listed_board):
    adding.web.replies = {LISTED: f"<p>{POSTING}</p>", LISTED_2: f"<p>{POSTING}</p>"}
    one, two = {"company": "Acme", "title": "One"}, {"company": "Acme", "title": "Two"}

    assert add_batch(adding, monkeypatch, [LISTED, LISTED_2], one, two) == 0

    assert adding.web.asked.count(LISTED_JOBS) == 1
    with JobDB(adding.db, create=False) as db:
        assert {r["title"] for r in db.list()} == {"One", "Two"}


@pytest.mark.parametrize(
    ("link", "asked"),
    [
        (
            GREENHOUSE,
            ["https://boards-api.greenhouse.io/v1/boards/acme/jobs/123"
             "?questions=true&pay_transparency=true"],
        ),
        (LEVER, [f"https://api.lever.co/v0/postings/acme/{UUID}?mode=json", f"{LEVER}/apply"]),
        (ASHBY, ["https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobPosting"]),
    ],
)  # fmt: skip
def test_apply_reads_one_posting_and_its_form_without_the_whole_board(web, link, asked):
    web.replies = BOARDS[link]
    got = posting.read({"url": link, "entered": ENTERED_MANUAL}, None)
    assert (got.text, got.via, got.fields[-1].label) == (POSTING, "board", ESSAY)
    assert sorted(web.asked) == sorted(asked)  # one request for Greenhouse's or Ashby's


@pytest.mark.parametrize("link", list(BOARDS))
def test_the_boards_title_and_location_fill_what_the_ai_left_out(web, link):
    web.replies = {link: STUB_PAGE, **BOARDS[link]}
    entry = manual.from_link(link, Drafts({"company": "Acme"}))
    assert (entry.job.title, entry.job.location) == ("ML Engineer", "Boston, MA")


def test_the_boards_title_and_location_beat_the_ais_reading(web):
    web.replies = {GREENHOUSE: STUB_PAGE, **BOARDS[GREENHOUSE]}
    ai = Drafts({"company": "Acme", "title": "Engineer", "location": "Somewhere"})
    entry = manual.from_link(GREENHOUSE, ai)
    assert (entry.job.title, entry.job.location) == ("ML Engineer", "Boston, MA")


def test_a_title_you_give_beats_the_boards(adding):
    adding.web.replies = {GREENHOUSE: STUB_PAGE, **BOARDS[GREENHOUSE]}
    code = cli.main(
        ["add", GREENHOUSE, "--company", "Acme", "--title", "My Title", "--no-apply",
         "--llm", "none", "--db", str(adding.db), "--sources", str(adding.tmp / "sources.yaml")]
    )  # fmt: skip
    assert code == 0
    row = only_row(adding)
    assert (row["title"], row["locations"]) == ("My Title", ["Boston, MA"])


def test_a_pasted_posting_is_drafted_without_the_boards_fields(adding, monkeypatch):
    path = adding.tmp / "posting.txt"
    path.write_text(POSTING, encoding="utf-8")
    adding.web.replies = {GREENHOUSE: STUB_PAGE, **BOARDS[GREENHOUSE]}
    reply = {"company": "Acme", "title": "From The Paste", "location": "Paste City"}
    monkeypatch.setattr(llm, "posting_chain", lambda spec, model=None, ledger=None: Drafts(reply))
    code = cli.main(
        ["add", GREENHOUSE, "--posting-file", str(path), "--no-apply",
         "--db", str(adding.db), "--sources", str(adding.tmp / "sources.yaml")]
    )  # fmt: skip
    assert code == 0
    row = only_row(adding)
    assert (row["title"], row["locations"]) == ("From The Paste", ["Paste City"])
    assert not [url for url in adding.web.asked if url.startswith("https://boards-api.")]


def test_a_boards_title_cannot_reach_the_terminals_escape_codes():
    listed = Job("", "ML\x1b[31m Engineer\nNext", GREENHOUSE, location="Boston\x07, MA")
    job, _ = manual.draft(GREENHOUSE, POSTING, None, listed)
    assert (job.title, job.location) == ("ML[31m Engineer Next", "Boston, MA")


def test_workable_fills_only_what_a_job_lacks(web):
    url = "https://apply.workable.com/api/v2/accounts/acme/jobs/ABC123DEF"
    web.replies = {url: BOARDS[WORKABLE][url]}
    scanned = Job("", "Scanned Title", WORKABLE, "Scanned Place", job_id="workable:acme:ABC123DEF")
    workable.describe(scanned, {"account": "acme"})
    assert (scanned.title, scanned.location) == ("Scanned Title", "Scanned Place")


def test_a_draft_records_the_board_only_for_its_own_link():
    job, _ = manual.draft(GREENHOUSE, POSTING, None)
    assert (job.source, job.job_id) == ("greenhouse", "gh:acme:123")
    other, _ = manual.draft("https://example.com/1", POSTING, None)
    assert (other.source, other.job_id) == ("", "")


def test_add_manual_keeps_the_manual_source_without_a_board(tmp_path):
    with JobDB(tmp_path / "jobs.db") as db:
        plain, _ = db.add_manual(Job("Acme", "One", "https://example.com/1"), "2026-11-22")
        board, _ = db.add_manual(
            Job("Acme", "Two", GREENHOUSE, source="greenhouse", job_id="gh:acme:123"),
            "2026-11-22",
        )
        assert db.get(plain)["source"] == "manual"
        assert (db.get(board)["source"], db.get(board)["entered"]) == (
            "greenhouse",
            ENTERED_MANUAL,
        )
