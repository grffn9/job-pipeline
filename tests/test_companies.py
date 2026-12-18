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


def test_add_toggle_map_and_remove_companies(tmp_path):
    from job_pipeline.companies import (
        add_company,
        company_name_from_url,
        map_source,
        remove_company,
        set_checked,
        toggle,
    )

    companies_md = tmp_path / "companies.md"
    sources_yaml = tmp_path / "sources.yaml"

    # Add by ATS board URL alone -> derives name and maps ATS board automatically
    c1 = add_company(
        companies_md,
        sources_yaml,
        url="https://boards.greenhouse.io/beacon-builders",
    )
    assert c1.name == "Beacon Builders"
    assert c1.source == "greenhouse"
    assert c1.params == {"board": "beacon-builders"}

    # Add by name and career URL -> maps browsable career site (`source: llm`)
    c2 = add_company(
        companies_md,
        sources_yaml,
        name="Civic Arts",
        url="https://civicarts.example.com/careers",
        checked=True,
    )
    assert c2.name == "Civic Arts"
    assert c2.source == "llm"
    assert c2.params == {"careers_url": "https://civicarts.example.com/careers"}
    assert c2.checked is True

    # Map/remap source explicitly to a different ATS board
    mapped = map_source(sources_yaml, "Civic Arts", url="https://jobs.lever.co/civicarts")
    assert mapped == {"source": "lever", "site": "civicarts"}

    # Toggle and set_checked flip `- [ ]` <-> `- [x]`
    assert toggle(companies_md, "Beacon Builders") is True
    assert toggle(companies_md, "Beacon Builders") is False
    assert set_checked(companies_md, "Civic Arts", False) is True
    assert toggle(companies_md, "Missing Co") is None

    # Aggregator URLs are rejected
    with pytest.raises(ValueError, match="aggregator"):
        add_company(companies_md, sources_yaml, url="https://www.linkedin.com/company/acme/jobs")
    with pytest.raises(ValueError, match="aggregator"):
        company_name_from_url("https://www.indeed.co.uk/cmp/acme")

    # Remove drops from both companies.md and sources.yaml
    assert remove_company(companies_md, sources_yaml, "Civic Arts") is True
    assert [c.name for c in parse_checklist(companies_md.read_text(encoding="utf-8"))] == [
        "Beacon Builders"
    ]
    assert "Civic Arts" not in yaml.safe_load(sources_yaml.read_text(encoding="utf-8"))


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
    ],
)
def test_company_name_from_a_board_url_is_the_company_not_the_board_site(url, name):
    from job_pipeline.companies import company_name_from_url

    assert company_name_from_url(url) == name


def test_two_workday_companies_with_the_same_site_name_get_their_own_names_and_boards(tmp_path):
    from job_pipeline.companies import add_company

    companies_md, sources_yaml = tmp_path / "companies.md", tmp_path / "sources.yaml"
    acme = add_company(
        companies_md, sources_yaml, url="https://acme.wd5.myworkdayjobs.com/en-US/Careers"
    )
    globex = add_company(
        companies_md, sources_yaml, url="https://globex.wd1.myworkdayjobs.com/Careers"
    )
    jpmc = add_company(
        companies_md,
        sources_yaml,
        url="https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001",
    )
    assert (acme.name, globex.name, jpmc.name) == ("Acme", "Globex", "Jpmc")
    saved = yaml.safe_load(sources_yaml.read_text(encoding="utf-8"))
    assert saved["Acme"] == {
        "source": "workday",
        "host": "acme.wd5.myworkdayjobs.com",
        "tenant": "acme",
        "site": "Careers",
    }
    assert saved["Globex"]["tenant"] == "globex"
    assert saved["Jpmc"] == {
        "source": "oracle_hcm",
        "host": "jpmc.fa.oraclecloud.com",
        "site": "CX_1001",
    }
    assert [c.name for c in parse_checklist(companies_md.read_text(encoding="utf-8"))] == [
        "Acme",
        "Globex",
        "Jpmc",
    ]


def test_a_name_read_from_a_url_never_overwrites_another_companys_board(tmp_path):
    from job_pipeline.companies import add_company

    companies_md, sources_yaml = tmp_path / "companies.md", tmp_path / "sources.yaml"
    add_company(companies_md, sources_yaml, url="https://boards.greenhouse.io/acme")
    before = sources_yaml.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="already mapped"):
        add_company(
            companies_md, sources_yaml, url="https://acme.wd5.myworkdayjobs.com/en-US/Careers"
        )
    assert sources_yaml.read_text(encoding="utf-8") == before
    # The same board again is fine, and a name given on purpose may remap it.
    assert add_company(companies_md, sources_yaml, url="https://boards.greenhouse.io/acme")
    remapped = add_company(
        companies_md,
        sources_yaml,
        name="Acme",
        url="https://acme.wd5.myworkdayjobs.com/en-US/Careers",
    )
    assert remapped.source == "workday"


SOURCES_WITH_COMMENTS = """# How job-pipeline fetches each company's postings; edit freely.

# Probed OK: 40 postings.
Fidelity:
  source: workday
  host: fmr.wd1.myworkdayjobs.com
  tenant: fmr
  site: FidelityCareers

# Avature (not supported): the AI reads its search page.
Epic:
  source: llm
  careers_url: https://epic.avature.net/Careers/SearchJobs
  hint: Epic Systems uses Avature.

# Hand-checked board.
Acme:
  source: greenhouse
  board: acme
"""


def test_remapping_and_removing_keep_every_other_companys_comments(tmp_path):
    from job_pipeline.companies import map_source, remove_company

    companies_md, sources_yaml = tmp_path / "companies.md", tmp_path / "sources.yaml"
    companies_md.write_text("# Companies\n\n- [ ] Fidelity\n- [ ] Epic\n- [ ] Acme\n")
    sources_yaml.write_text(SOURCES_WITH_COMMENTS, encoding="utf-8")

    map_source(sources_yaml, "epic", url="https://jobs.lever.co/epic")
    text = sources_yaml.read_text(encoding="utf-8")
    assert text == SOURCES_WITH_COMMENTS.replace(
        "Epic:\n  source: llm\n  careers_url: https://epic.avature.net/Careers/SearchJobs\n"
        "  hint: Epic Systems uses Avature.\n",
        "Epic:\n  source: lever\n  site: epic\n",
    )

    assert remove_company(companies_md, sources_yaml, "Fidelity") is True
    text = sources_yaml.read_text(encoding="utf-8")
    assert "Fidelity" not in text and "Probed OK" not in text
    assert text.startswith("# How job-pipeline fetches each company's postings; edit freely.\n\n")
    assert "# Avature (not supported): the AI reads its search page.\nEpic:" in text
    assert "# Hand-checked board.\nAcme:\n  source: greenhouse\n  board: acme\n" in text
    assert "\n\n\n" not in text
    assert yaml.safe_load(text) == {
        "Epic": {"source": "lever", "site": "epic"},
        "Acme": {"source": "greenhouse", "board": "acme"},
    }

    assert remove_company(companies_md, sources_yaml, "Acme") is True
    text = sources_yaml.read_text(encoding="utf-8")
    assert "Hand-checked" not in text
    assert text.endswith("Epic:\n  source: lever\n  site: epic\n")
    assert "# How job-pipeline fetches" in text and "# Avature (not supported)" in text


@pytest.mark.parametrize(
    "bad_sources",
    ["- just\n- a list\n", "Acme: [unclosed\n", "Acme:\n  source: greenhouse\n bad: indent\n"],
)
def test_remove_company_with_a_malformed_sources_file_changes_nothing(tmp_path, bad_sources):
    from job_pipeline.companies import remove_company

    companies_md, sources_yaml = tmp_path / "companies.md", tmp_path / "sources.yaml"
    checklist = "# Companies\n\n- [x] Acme\n- [ ] Globex\n"
    companies_md.write_text(checklist, encoding="utf-8")
    sources_yaml.write_text(bad_sources, encoding="utf-8")

    with pytest.raises((ValueError, yaml.YAMLError)):
        remove_company(companies_md, sources_yaml, "Acme")
    assert companies_md.read_text(encoding="utf-8") == checklist
    assert sources_yaml.read_text(encoding="utf-8") == bad_sources
    # With a readable file again, the same removal goes through.
    sources_yaml.write_text("Acme:\n  source: greenhouse\n  board: acme\n", encoding="utf-8")
    assert remove_company(companies_md, sources_yaml, "Acme") is True
    assert "Acme" not in companies_md.read_text(encoding="utf-8")
    assert "Acme" not in sources_yaml.read_text(encoding="utf-8")


def test_map_source_and_add_company_accept_flat_and_nested_entries(tmp_path):
    from job_pipeline.companies import add_company, map_source

    companies_md, sources_yaml = tmp_path / "companies.md", tmp_path / "sources.yaml"
    c = add_company(
        companies_md,
        sources_yaml,
        name="Orbit Co",
        entry={"source": "greenhouse", "board": "orbitco"},
    )
    assert c.source == "greenhouse"
    assert c.params == {"board": "orbitco"}

    mapped = map_source(
        sources_yaml,
        "Orbit Co",
        entry={"source": "ashby", "params": {"org": "orbit-co"}},
    )
    assert mapped == {"source": "ashby", "org": "orbit-co"}


def test_failed_add_company_does_not_leave_company_in_checklist_or_sources(tmp_path):
    from job_pipeline.companies import add_company

    companies_md, sources_yaml = tmp_path / "companies.md", tmp_path / "sources.yaml"
    companies_md.write_text("# Companies\n\n### General\n- [x] Existing Co\n", encoding="utf-8")
    sources_yaml.write_text(
        "Existing Co:\n  source: greenhouse\n  board: existing\n", encoding="utf-8"
    )
    before_md = companies_md.read_text(encoding="utf-8")
    before_yaml = sources_yaml.read_text(encoding="utf-8")

    for bad_url in (
        "not-a-url",
        "http://127.0.0.1/careers",
        "https://www.linkedin.com/company/acme",
    ):
        with pytest.raises(ValueError):
            add_company(companies_md, sources_yaml, name="Bad Co", url=bad_url, checked=True)
        assert companies_md.read_text(encoding="utf-8") == before_md
        assert sources_yaml.read_text(encoding="utf-8") == before_yaml

    with pytest.raises(ValueError):
        add_company(companies_md, None, name="Bad No Sources", url="http://127.0.0.1/careers")
    assert companies_md.read_text(encoding="utf-8") == before_md

    with pytest.raises(ValueError):
        add_company(companies_md, sources_yaml, name="Bad Entry", entry={"source": "taleo"})
    assert companies_md.read_text(encoding="utf-8") == before_md
    assert sources_yaml.read_text(encoding="utf-8") == before_yaml
