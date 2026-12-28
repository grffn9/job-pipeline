import threading

import pytest
import yaml

from job_pipeline import boards, file_lock
from job_pipeline.companies import (
    attach_sources,
    merge_checklist,
    merge_sources,
    parse_checklist,
    tick,
)

CHECKLIST = """# Companies

### Defense
- [ ] Anduril
- [x] MITRE

### AI/ML Startup

#### AI Coding / Agents
- [ ] Anysphere (Cursor)
"""


def test_parse_checklist_reads_items_and_nested_categories():
    cos = parse_checklist(CHECKLIST)
    assert [(c.name, c.category, c.checked) for c in cos] == [
        ("Anduril", "Defense", False),
        ("MITRE", "Defense", True),
        ("Anysphere (Cursor)", "AI/ML Startup / AI Coding / Agents", False),
    ]


def test_attach_sources_reports_missing():
    cos = parse_checklist(CHECKLIST)
    missing = attach_sources(
        cos,
        {
            "anduril": {"source": "greenhouse", "board": "andurilindustries"},
            "Anysphere (Cursor)": {"source": "ashby", "org": "cursor", "ai_native": True},
        },
    )
    assert missing == ["MITRE"]
    assert cos[0].source == "greenhouse" and cos[0].params == {"board": "andurilindustries"}
    assert cos[2].ai_native is True


def test_tick_marks_one_company(tmp_path):
    p = tmp_path / "companies.md"
    p.write_text(CHECKLIST, encoding="utf-8")
    assert tick(p, "anysphere (cursor)")
    assert not tick(p, "MITRE")  # already ticked
    text = p.read_text(encoding="utf-8")
    assert "- [x] Anysphere (Cursor)" in text
    assert "- [ ] Anduril" in text


def test_a_tick_keeps_what_another_writer_saves_meanwhile(tmp_path):
    p = tmp_path / "companies.md"
    p.write_text(CHECKLIST, encoding="utf-8")
    ticking = threading.Thread(target=tick, args=(p, "Anduril"), daemon=True)
    with file_lock.locked(p):  # Setup is saving a company it found
        ticking.start()
        ticking.join(0.3)
        assert ticking.is_alive()  # waits for the lock
        boards.write_file(p, CHECKLIST + "- [ ] Orbit\n")
    ticking.join(30)
    assert not ticking.is_alive()
    text = p.read_text(encoding="utf-8")
    assert "- [x] Anduril" in text and "- [ ] Orbit" in text


def test_a_tick_that_cant_replace_the_checklist_leaves_it_whole(tmp_path, monkeypatch):
    p = tmp_path / "companies.md"
    p.write_text(CHECKLIST, encoding="utf-8")

    def refuse(src, dst):
        raise OSError("disk trouble")

    monkeypatch.setattr(boards.os, "replace", refuse)
    with pytest.raises(OSError, match="disk trouble"):
        tick(p, "Anduril")
    assert p.read_text(encoding="utf-8") == CHECKLIST
    assert not list(tmp_path.glob("*.tmp"))


def test_a_tick_changes_only_its_own_line(tmp_path):
    p = tmp_path / "companies.md"
    p.write_bytes(CHECKLIST.replace("\n", "\r\n").encode("utf-8"))
    assert tick(p, "Anduril")
    expected = CHECKLIST.replace("[ ] Anduril", "[x] Anduril").replace("\n", "\r\n")
    assert p.read_bytes() == expected.encode("utf-8")


def test_nothing_to_tick_takes_no_lock(tmp_path):
    p = tmp_path / "companies.md"
    assert not tick(p, "MITRE")  # no checklist at all
    p.write_text(CHECKLIST, encoding="utf-8")
    assert not tick(p, "MITRE") and not tick(p, "Missing Co")
    assert not file_lock.lock_path(p).exists()


def test_job_boards_are_told_apart_from_company_careers_sites():
    from job_pipeline.companies import is_job_board

    for board in (
        "https://www.linkedin.com/jobs/view/123",
        "https://linkedin.com/company/acme",
        "http://uk.indeed.com/viewjob?jk=1",
        "https://www.glassdoor.com/job-listing/x",
        "//ziprecruiter.com/c/acme",
    ):
        assert is_job_board(board), board
    for site in (
        "https://careers.acme.com/jobs/1",
        "https://boards.greenhouse.io/acme/jobs/1",
        "https://acme.wd5.myworkdayjobs.com/en-US/careers",
        "https://notlinkedin.com/jobs",
        "https://linkedin.com.evil.example/jobs",
        "",
    ):
        assert not is_job_board(site), site


VOLUME_SOURCES = """# How job-pipeline fetches each company's postings.

# Kept from the first seed.
Acme:
  source: greenhouse
  board: acme

# Found in Setup: its careers page links Lever
Zeta:
  source: lever
  company: zeta
"""

REPO_SOURCES = """# How job-pipeline fetches each company's postings.

# Kept from the first seed.
Acme:
  source: greenhouse
  board: acme

# Probed OK: 40 postings.
Nova:
  source: ashby
  org: nova

zeta:
  source: greenhouse
  board: zeta
# No careers site found.
Orbit:
  source: none
"""


def test_merge_sources_appends_repo_entries_the_copy_lacks_with_their_comments():
    merged, added, conflicts = merge_sources(VOLUME_SOURCES, REPO_SOURCES)
    assert merged.startswith(VOLUME_SOURCES)  # the copy's comments and found boards kept
    assert added == ["Nova", "Orbit"]
    assert conflicts == ["Zeta"]  # differs in the repo (as "zeta"): the copy's mapping stays
    assert "# Probed OK: 40 postings.\nNova:\n  source: ashby\n" in merged
    assert "# No careers site found.\nOrbit:\n  source: none\n" in merged
    data = yaml.safe_load(merged)
    assert list(data) == ["Acme", "Zeta", "Nova", "Orbit"]
    assert data["Zeta"] == {"source": "lever", "company": "zeta"}


def test_merge_sources_takes_a_board_the_repo_now_reads_in_place_of_ai_browsing():
    site = "https://acme.example/careers"
    old = f"# Browsed.\nAcme:\n  source: llm\n  careers_url: {site}\n  hint: Use the search.\n"
    rest = "\n# Mine.\nZeta:\n  source: lever\n  site: zeta\n"
    new = f"# Probed OK.\nAcme:\n  source: ibm\n  careers_url: {site}\n"
    assert merge_sources(old + rest, new) == (new + rest, ["Acme"], [])
    assert merge_sources(new + rest, new) == (new + rest, [], [])  # the next start: no change
    elsewhere = old.replace(site, "https://jobs.acme.example")
    assert merge_sources(elsewhere, new) == (elsewhere, [], ["Acme"])  # the owner's own site


def test_merge_sources_with_nothing_new_leaves_the_copy_unchanged():
    assert merge_sources(VOLUME_SOURCES, VOLUME_SOURCES) == (VOLUME_SOURCES, [], [])
    assert merge_sources("", "") == ("", [], [])


def test_merge_sources_dumps_an_entry_whose_text_cant_be_cut_out():
    repo = "Acme:\n  source: greenhouse\n  board: acme\nNova: {source: ashby, org: nova}\n"
    merged, added, _ = merge_sources("Acme:\n  source: greenhouse\n  board: acme\n", repo)
    assert added == ["Nova"]
    assert yaml.safe_load(merged)["Nova"] == {"source": "ashby", "org": "nova"}


def test_merge_sources_refuses_a_file_that_isnt_a_list_of_companies():
    with pytest.raises(ValueError):
        merge_sources("- not\n- a mapping\n", REPO_SOURCES)
    with pytest.raises(ValueError):
        merge_sources(VOLUME_SOURCES, "just text\n")


VOLUME_CHECKLIST = """# Companies

### General
- [x] Fidelity
- [ ] IBM

### Defense
- [x] Anduril

### Added in Setup
- [ ] Zeta
"""

REPO_CHECKLIST = """# Companies

### General
- [ ] Fidelity
- [x] IBM
- [x] Epic

### Defense
- [x] Anduril
- [x] MITRE
- [x] zeta

### AI/ML Startup

#### AI Coding / Agents
- [x] Anysphere (Cursor)
"""


def test_merge_checklist_adds_new_companies_under_their_heading_unticked():
    merged, added = merge_checklist(VOLUME_CHECKLIST, REPO_CHECKLIST)
    assert added == ["Epic", "MITRE", "Anysphere (Cursor)"]  # Zeta is listed already
    assert (
        merged
        == """# Companies

### General
- [x] Fidelity
- [ ] IBM
- [ ] Epic

### Defense
- [x] Anduril
- [ ] MITRE

### Added in Setup
- [ ] Zeta

### AI/ML Startup

#### AI Coding / Agents
- [ ] Anysphere (Cursor)
"""
    )
    assert parse_checklist(merged)[-1].category == "AI/ML Startup / AI Coding / Agents"
    cos = {c.name: c for c in parse_checklist(merged)}
    assert cos["Fidelity"].checked and not cos["IBM"].checked  # existing ticks kept


def test_merge_checklist_with_nothing_new_leaves_the_copy_unchanged():
    assert merge_checklist(VOLUME_CHECKLIST, VOLUME_CHECKLIST) == (VOLUME_CHECKLIST, [])


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://acme.wd5.myworkdayjobs.com/en-US/Careers", "Acme"),
        ("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite", "Nvidia"),
        ("https://fmr.wd1.myworkdayjobs.com/FidelityCareers/job/Boston/Analyst_123", "Fmr"),
        ("https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001", "Jpmc"),
        (
            "https://eeho.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_45001",
            "Eeho",
        ),
        ("https://jobs.lever.co/civic-arts", "Civic Arts"),
        ("https://boards.greenhouse.io/summithvac", "Summithvac"),
        # A hosted board Jobvite serves is named by its path, not by Jobvite.
        ("https://jobs.jobvite.com/acme", "Acme"),
        ("https://jobs.jobvite.com/acme-robotics/job/oAbC123", "Acme Robotics"),
        ("https://jobs.jobvite.com/careers/acme/jobs", "Acme"),
        ("https://www.jobvite.com/careers", "Jobvite"),
        # A region in front of the company's domain isn't its name.
        ("https://jobs.eu.acme.com", "Acme"),
        ("https://eu.jobs.acme.co.uk/openings", "Acme"),
        ("https://jobs.uk.com", "Uk"),
        ("https://acme.bamboohr.com/careers", "Acme"),
        ("https://jobs.apple.com/en-us/search?search=ai", "Apple"),
        ("https://careers.ibm.com/careers/JobDetail?jobId=149655", "IBM"),
        ("https://www.ibm.com/careers/search", "IBM"),
        ("https://www.metacareers.com/jobs/700077/", "Meta"),
        ("https://www.google.com/about/careers/applications/jobs/results/", "Google"),
        ("https://apply.careers.microsoft.com/careers?query=ai", "Microsoft"),
    ],
)
def test_company_name_from_a_board_url_is_the_company_not_the_board_site(url, name):
    from job_pipeline.companies import company_name_from_url

    assert company_name_from_url(url) == name


def test_a_job_boards_link_names_no_company():
    from job_pipeline.companies import company_name_from_url

    with pytest.raises(ValueError, match="aggregator"):
        company_name_from_url("https://www.indeed.co.uk/cmp/acme")
