import pytest

from job_pipeline import stability


@pytest.mark.parametrize(
    "title, text",
    [
        ("ML Engineer (Contract)", ""),
        ("Contractor - AI Engineer", ""),
        ("Temporary Data Scientist", ""),
        ("AI Engineer, Fixed-Term", ""),
        ("AI Engineer", "This is a 6-month contract role."),
        ("AI Engineer", "This is a temporary position with possible extension."),
        ("AI Engineer", "Hired on a contract basis through our staffing partner."),
        ("AI Engineer", "Employment type: Contract"),
        ("AI Engineer", "A 12 month assignment at our Boston office."),
        ("AI Engineer", "Contract-to-hire for the right candidate."),
        ("AI Engineer", "Fixed term contract until June 2027."),
        ("AI Engineer", "Seasonal role supporting tax season."),
    ],
)
def test_contract_temporary_or_fixed_term_roles_count_against_job_security(title, text):
    assert stability.score(title, text) == stability.TEMPORARY == -1


@pytest.mark.parametrize(
    "title, text, company",
    [
        ("AI Engineer", "This is a permanent, full-time position.", "Acme"),
        ("AI Engineer", "Job type: Full-time, Permanent", "Acme"),
        ("Assistant Professor of AI", "A tenure-track appointment.", "Acme"),
        ("AI Engineer", "Eligible for Public Service Loan Forgiveness.", "Acme"),
        ("AI Engineer", "A civil service position.", "Acme"),
        ("ML Engineer", "", "Boston University"),
        ("ML Engineer", "", "Massachusetts Department of Revenue"),
        ("ML Engineer", "", "City of Boston"),
        ("ML Engineer", "", "Lawrence Livermore National Laboratory"),
    ],
)
def test_permanent_roles_and_public_employers_count_for_job_security(title, text, company):
    assert stability.score(title, text, company) == stability.STABLE == 1


@pytest.mark.parametrize(
    "title, text",
    [
        ("AI Engineer", ""),
        ("Smart Contract Engineer", "Write Solidity smart contracts."),
        ("Contract Manager", "Negotiate vendor contracts."),
        ("AI Engineer", "We support government contracts across the DoD."),
        ("AI Engineer", "Our contract work with NASA spans a decade."),
        ("AI Engineer", "Full-time role. This is not a contract role."),
        ("AI Engineer", "Temperature sensors and temporal models."),
        ("AI Engineer", "Build permanent storage for model checkpoints."),
    ],
)
def test_text_that_only_mentions_the_words_is_no_signal(title, text):
    assert stability.score(title, text, "Acme") == stability.NO_SIGNAL == 0


def test_a_temporary_role_at_a_public_employer_still_counts_as_temporary():
    assert stability.score("Temporary Research Assistant", "", "Boston University") == -1


def test_score_accepts_missing_text():
    assert stability.score(None, None, None) == 0


def test_labels_name_each_signal():
    assert stability.label(1) == "Stable"
    assert stability.label(-1) == "Temporary"
    assert stability.label(0) == ""


@pytest.mark.parametrize(
    "stored, read", [(1, 1), (-1, -1), (0, 0), (5, 1), (-9, -1), ("1", 1), ("-1", -1),
                     ("lots", 0), (None, 0), (True, 0), (1.5, 0)]
)  # fmt: skip
def test_read_takes_a_stored_value_as_its_sign_or_no_signal(stored, read):
    assert stability.read(stored) == read
    assert stability.label(stored) == {1: "Stable", -1: "Temporary", 0: ""}[read]


@pytest.mark.parametrize(
    "text",
    [
        "Supports a 5-year contract with the Navy.",
        "Supporting a new 5 year contract with the Navy.",
        "We have no contract positions.",
        "No contract or temporary roles.",
        "This is not a contract-to-hire role.",
        "This is not a 6-month contract.",
        "No corp-to-corp.",
    ],
)
def test_negated_contract_wording_and_a_customers_contract_are_no_signal(text):
    assert stability.score("AI Engineer", text, "Acme") == stability.NO_SIGNAL


@pytest.mark.parametrize(
    "text",
    [
        "6-month contract role",
        "temp-to-hire",
        "A 12-month contract with possible extension.",
        "Supports a 6-month contract role on the data team.",
        "Supporting our team on a 6-month contract.",
        "Not only a contract role but a chance to learn.",
        "No remote work; contract role.",
        "No visa sponsorship, 6-month contract.",
        "Sponsorship: No\nContract position",
        "No contract positions at other sites. This is a temporary position.",
    ],
)
def test_a_temporary_role_counts_whatever_else_is_negated(text):
    assert stability.score("AI Engineer", text, "Acme") == stability.TEMPORARY


@pytest.mark.parametrize(
    "title, text",
    [
        ("AI Engineer", "This is not a permanent position."),
        ("AI Engineer", "This isn't a permanent, full-time role."),
        ("AI Engineer", "A non-permanent position."),
        ("AI Engineer", "This role is not eligible for PSLF."),
        ("AI Engineer", "We just won a 5-year contract with the Army."),
        ("AI Engineer", "We were awarded a new $40M 5-year contract."),
        ("AI Engineer", "You will manage contract workers."),
        ("AI Engineer", "Managing a team of temporary employees."),
        ("AI Engineer", "Oversee contract workers on site."),
        ("Software Engineer, Contract Intelligence", ""),
        ("Contract Intelligence - Software Engineer", ""),
    ],
)
def test_denied_permanence_and_the_employers_own_contracts_are_no_signal(title, text):
    assert stability.score(title, text, "Acme") == stability.NO_SIGNAL


@pytest.mark.parametrize(
    "title, text",
    [
        ("AI Engineer", "This is a contract position."),
        ("AI Engineer", "This is not a permanent position. It is a 6-month contract."),
        ("AI Engineer", "We just won a 5-year contract. This is a contract position."),
        ("AI Engineer", "We won an award. This is a 6-month contract."),
        ("AI Engineer", "You will be awarded a 12-month contract."),
        ("AI Engineer", "Manage contract workers in a temporary position."),
        ("AI Engineer", "Seasonal employees work in our lab."),
        ("Software Engineer, Contract", ""),
        ("Contract Software Engineer", ""),
        ("Contract Intelligence Analyst", ""),
        ("Software Engineer, Contract Intelligence (Contract)", ""),
    ],
)
def test_a_temporary_role_still_counts_beside_that_wording(title, text):
    assert stability.score(title, text, "Acme") == stability.TEMPORARY


@pytest.mark.parametrize(
    "text",
    [
        "This is not a contract role but a permanent position.",
        "No contract work: a permanent position.",
        "No travel, permanent position.",
    ],
)
def test_a_permanent_role_counts_whatever_else_is_negated(text):
    assert stability.score("AI Engineer", text, "Acme") == stability.STABLE
