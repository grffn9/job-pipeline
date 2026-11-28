import pytest
import yaml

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
