from job_pipeline.companies import attach_sources, parse_checklist, tick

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
