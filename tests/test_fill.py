"""`apply --fill`'s decisions, without a browser: what goes into which field, what is left for
the person, and what stops the fill. The browser half is in test_fill_browser.py."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_pipeline import fill
from job_pipeline.applicant import Applicant
from job_pipeline.fill import Step
from job_pipeline.forms import Field

RESUME = Path("p/1_Acme_Engineer_Resume.docx")
LETTER = Path("p/1_Acme_Engineer_Cover_Letter.docx")
ADA = Applicant(
    first_name="Ada",
    last_name="Lovelace",
    email="ada@example.com",
    phone="+1 802 555 0100",
    links={"linkedin": "https://linkedin.com/in/ada", "github": "https://github.com/ada"},
    authorized=True,
    sponsorship=False,
)
SILENT = Applicant("Ada", "Lovelace", "ada@example.com")  # states nothing optional

# The shapes the spike saw on each board's hosted form (labels and keys from real postings).
GREENHOUSE = [
    Field("First Name", "short", True, "first_name"),
    Field("Last Name", "short", True, "last_name"),
    Field("Email", "short", True, "email"),
    Field("Phone", "short", False, "phone"),
    Field("Resume/CV", "file", True, "resume"),
    Field("Cover Letter", "file", False, "cover_letter"),
    Field("Website", "short", False, "question_1"),
    Field("LinkedIn Profile", "short", False, "question_2"),
    Field("Why Anthropic?", "long", True, "question_3"),
    Field("Do you require visa sponsorship?", "choice", True, "question_4"),
    Field("AI Policy for Application", "choice", True, "question_5"),
    Field("Agreement to Arbitrate", "choice", True, "question_6"),
    Field("Are you legally authorized to work in the United States?", "choice", True, "question_7"),
    Field("Gender", "choice", False, "gender"),
]
LEVER = [
    Field("Resume", "file", True, "resume"),
    Field(
        "Are you legally authorized to work in the country for which you are applying?",
        "choice",
        True,
        "cards[c][field0]",
    ),
    Field(
        "Will you now or in the future require sponsorship for employment visa status?",
        "choice",
        True,
        "cards[c][field1]",
    ),
    Field("Why Palantir?", "long", True, "cards[d][field0]"),
]
ASHBY = [
    Field("Legal Name", "short", True, "_systemfield_name"),
    Field("Preferred Name (if applicable)", "short", False, "uuid-preferred"),
    Field("Email", "other", True, "_systemfield_email"),
    Field("Resume", "file", True, "_systemfield_resume"),
    Field("Phone Number", "other", True, "uuid-phone"),
    Field("Where are you currently located?", "other", True, "_systemfield_location"),
    Field("Applicant Arbitration Agreement Acknowledgement", "choice", True, "uuid-arb"),
    Field("I hereby certify that I have not knowingly withheld anything", "choice", True, "uuid-c"),
    Field("Veteran Status", "choice", True, "uuid-veteran"),
    Field("Cover Letter", "file", False, "uuid-letter"),
]
WORKABLE = [
    Field("First name", "short", True, "firstname"),
    Field("Last name", "short", True, "lastname"),
    Field("Email", "other", True, "email"),
    Field("Resume", "file", True, "resume"),
    Field("Github profile", "long", True, "CA_47143"),
    Field("Linkedin", "long", True, "CA_47383"),
    Field("Cover letter", "long", False, "cover_letter"),
    Field("Are you eligible to work in the country you are applying for?", "choice", False, "CA_1"),
    Field("Can you confirm that everything in this application is true?", "choice", True, "QA_1"),
]


def keys(plan):
    return {s.key: s.value for s in plan.steps}


def test_greenhouse_fills_contact_fields_uploads_and_stated_answers_by_board_key():
    p = fill.plan("greenhouse", GREENHOUSE, ADA, RESUME, LETTER)
    assert p.steps == [
        Step("first_name", "First Name", "text", "Ada"),
        Step("last_name", "Last Name", "text", "Lovelace"),
        Step("email", "Email", "text", "ada@example.com"),
        Step("phone", "Phone", "text", "+1 802 555 0100"),
        Step("resume", "Resume/CV", "file", str(RESUME)),
        Step("cover_letter", "Cover Letter", "file", str(LETTER)),
        Step("question_2", "LinkedIn Profile", "text", "https://linkedin.com/in/ada"),
        Step("question_4", "Do you require visa sponsorship?", "choice", "No"),
        Step(
            "question_7",
            "Are you legally authorized to work in the United States?",
            "choice",
            "Yes",
        ),
    ]
    left = dict(p.left)
    assert set(left) == {"Why Anthropic?", "AI Policy for Application", "Agreement to Arbitrate"}
    assert "legal" in left["Agreement to Arbitrate"]


def test_eeo_and_self_identification_questions_are_never_touched_or_listed():
    p = fill.plan("ashby", ASHBY, ADA, RESUME, LETTER)
    assert "uuid-veteran" not in keys(p)
    assert all("Veteran" not in label for label, _ in p.left)


def test_legal_and_attestation_questions_are_left_for_the_person():
    p = fill.plan("ashby", ASHBY, ADA, RESUME, LETTER)
    assert {"uuid-arb", "uuid-c"}.isdisjoint(keys(p))
    left = dict(p.left)
    assert "legal" in left["Applicant Arbitration Agreement Acknowledgement"]
    assert "legal" in left["I hereby certify that I have not knowingly withheld anything"]


def test_lever_fills_its_standard_inputs_by_name_even_though_the_form_omits_them():
    p = fill.plan("lever", LEVER, ADA, RESUME, LETTER)
    assert keys(p) == {
        "name": "Ada Lovelace",
        "email": "ada@example.com",
        "phone": "+1 802 555 0100",
        "urls[LinkedIn]": "https://linkedin.com/in/ada",
        "urls[GitHub]": "https://github.com/ada",
        "resume": str(RESUME),
        "cards[c][field0]": "Yes",
        "cards[c][field1]": "No",
    }
    assert dict(p.left) == {"Why Palantir?": "yours to answer"}


def test_ashby_fills_its_system_fields_and_finds_phone_and_letter_by_label():
    p = fill.plan("ashby", ASHBY, ADA, RESUME, LETTER)
    assert keys(p) == {
        "_systemfield_name": "Ada Lovelace",
        "_systemfield_email": "ada@example.com",
        "_systemfield_resume": str(RESUME),
        "uuid-phone": "+1 802 555 0100",
        "uuid-letter": str(LETTER),
    }
    assert dict(p.left)["Where are you currently located?"] == "not in your profile"


def test_a_preferred_name_is_filled_only_when_the_profile_gives_one():
    ada = Applicant("Ada", "Lovelace", "a@b.co", preferred_name="Countess")
    assert keys(fill.plan("ashby", ASHBY, ada, RESUME, None))["uuid-preferred"] == "Countess"
    assert "uuid-preferred" not in keys(fill.plan("ashby", ASHBY, SILENT, RESUME, None))


def test_workable_fills_links_typed_into_text_boxes_and_leaves_a_typed_letter():
    p = fill.plan("workable", WORKABLE, ADA, RESUME, LETTER)
    assert keys(p) == {
        "firstname": "Ada",
        "lastname": "Lovelace",
        "email": "ada@example.com",
        "resume": str(RESUME),
        "CA_47143": "https://github.com/ada",
        "CA_47383": "https://linkedin.com/in/ada",
        "CA_1": "Yes",
    }
    assert "Can you confirm that everything in this application is true?" in dict(p.left)


def test_without_a_letter_in_the_packet_a_required_letter_upload_is_left():
    fields = [Field("Cover Letter", "file", True, "cover_letter")]
    p = fill.plan("greenhouse", fields, ADA, RESUME, None)
    assert "cover_letter" not in keys(p)
    assert "no cover letter in the packet" in dict(p.left)["Cover Letter"]


def test_unstated_answers_and_links_are_left_blank():
    p = fill.plan("greenhouse", GREENHOUSE, SILENT, RESUME, None)
    assert {"phone", "question_2", "question_4", "question_7"}.isdisjoint(keys(p))
    left = dict(p.left)
    assert "not in your profile" in left["Do you require visa sponsorship?"]
    assert "LinkedIn Profile" not in left  # optional


def test_a_question_asking_authorization_and_sponsorship_in_two_parts_is_left():
    label = "Are you legally authorized to work in the US and will you require sponsorship?"
    p = fill.plan("greenhouse", [Field(label, "choice", True, "question_9")], ADA, RESUME, None)
    assert "question_9" not in keys(p)
    assert "two questions in one" in dict(p.left)[label]


@pytest.mark.parametrize(
    "label",
    [
        "Are you authorized to work in the US without the need for sponsorship?",
        "Are you legally authorized to work in the United States without visa sponsorship?",
        "Are you eligible to work in Canada without requiring sponsorship now or in the future?",
        "Are you authorized to work in the UK with no need for sponsorship?",
        "Can you work in the US without sponsorship?",
        "Are you authorized to work in the U.S. without sponsorship?",
        "Can you legally work in the U.S. without the need for sponsorship?",
        "Are you able to work in the United States without visa sponsorship?",
        "Will you be able to work without employer sponsorship now and in the future?",
        "Are you authorized to work in the US without requiring sponsorship for a work permit?",
    ],
)
@pytest.mark.parametrize(
    ("authorized", "sponsorship", "answer"),
    [(True, False, "Yes"), (True, True, "No"), (False, False, "No"), (False, True, "No")],
)
def test_authorized_without_sponsorship_is_answered_from_both_answers(
    label, authorized, sponsorship, answer
):
    person = Applicant("A", "B", "a@b.co", authorized=authorized, sponsorship=sponsorship)
    p = fill.plan("greenhouse", [Field(label, "choice", True, "q")], person, RESUME, None)
    assert p.steps == [Step("q", label, "choice", answer)]


@pytest.mark.parametrize(("authorized", "sponsorship"), [(True, None), (None, False), (None, None)])
def test_authorized_without_sponsorship_is_left_when_either_answer_is_unstated(
    authorized, sponsorship
):
    label = "Are you authorized to work in the US without the need for sponsorship?"
    person = Applicant("A", "B", "a@b.co", authorized=authorized, sponsorship=sponsorship)
    p = fill.plan("greenhouse", [Field(label, "choice", True, "q")], person, RESUME, None)
    assert p.steps == []
    assert dict(p.left)[label] == "work authorization: not in your profile"


@pytest.mark.parametrize(
    "label",
    [
        "Do you need work authorization to work in the US?",
        "Do you require a work permit to work in the UK?",
        "Will you need to obtain a work permit?",
        "Would you be required to get a work permit?",
        "Do you need a visa to be eligible to work in the US?",
        "Is a work permit required for you to work in the UK?",
        "Are you authorized to work in the UK, or do you need a work permit?",
        "Are you authorized to work in the US without needing a work permit?",
        "Are you unable to work in the US without sponsorship?",
        "Are you not able to work in the US without sponsorship?",
        "Are you not authorized to work in the US without sponsorship?",
        "Can you work in the US without sponsorship, or will you require sponsorship?",
        "Can you work onsite without sponsorship?",
        "Would you accept this job without sponsorship?",
    ],
)
@pytest.mark.parametrize("stated", [True, False])
def test_needing_a_permit_and_unclear_sponsorship_questions_are_left(label, stated):
    person = Applicant("A", "B", "a@b.co", authorized=stated, sponsorship=not stated)
    p = fill.plan("greenhouse", [Field(label, "choice", True, "q")], person, RESUME, None)
    assert p.steps == []
    assert "yours to answer" in dict(p.left)[label]


@pytest.mark.parametrize(
    ("label", "answer"),
    [
        ("Do you have a valid work permit?", "Yes"),
        ("Do you have the required work authorization?", "Yes"),
        ("This role requires work authorization. Are you authorized to work in the US?", "Yes"),
        ("Do you require sponsorship?", "No"),
        ("Will you need visa sponsorship to work in the US?", "No"),
        ("Are you legally authorized to work in the United States?", "Yes"),
        ("Are you currently eligible to legally work in the U.S.? *", "Yes"),
        ("Are you authorized to work in the country where this role is based?", "Yes"),
        ("Do you have the legal right to work in the United Kingdom?", "Yes"),
        ("Work Authorization: Are you authorized to work in Canada? Please select one.", "Yes"),
        ("Acme does not offer sponsorship. Are you authorized to work in the US?", "Yes"),
        ("Will you require sponsorship?", "No"),
        ("Will you now or in the future require visa sponsorship?", "No"),
        ("Do you now, or will you in the future, require sponsorship to work in the US?", "No"),
        ("Will you require sponsorship now or at any time in the future?", "No"),
        (
            "Will you now or in the future require sponsorship for employment visa status "
            "(e.g., H-1B visa status)?",
            "No",
        ),
        ("Do you need sponsorship (e.g. H-1B)? If yes, please tell us more.", "No"),
        ("Do you currently require sponsorship?", "No"),
        ("Do you require sponsorship now or will you in the future?", "No"),
        ("Will you require sponsorship by an employer to continue working in the US?", "No"),
        ("Will you in the future need sponsorship for an employment-based visa?", "No"),
    ],
)
def test_having_authorization_or_needing_sponsorship_gets_the_stated_answer(label, answer):
    p = fill.plan("greenhouse", [Field(label, "choice", True, "q")], ADA, RESUME, None)
    assert p.steps == [Step("q", label, "choice", answer)]


@pytest.mark.parametrize(
    "label",
    [
        "Do you hold temporary work authorization (e.g. OPT or CPT)?",
        "Is your work authorization tied to a specific employer?",
        "Does your work authorization have an expiration date?",
        "Are there any restrictions on your right to work in the US?",
        "I am not authorized to work in the United States",
        "Are you unable to relocate?",
        "This role does not offer sponsorship. Is that OK?",
        "I do not require visa sponsorship",
        # near variants
        "Are you not authorized to work in the US?",
        "Aren't you authorized to work in the US?",
        "Do you lack work authorization?",
        "Are you currently authorized to work in the US on a visa?",
        "Are you currently on a visa that requires sponsorship?",
        "Are you authorized to work in the US as a US citizen or green card holder?",
        "Are you authorized to work in the US for any employer?",
        "Are you authorized to work in the US indefinitely?",
        "Are you authorized to work in the US until your OPT ends?",
        "Do you have unrestricted work authorization?",
        "Do you have a work permit that expires within a year?",
        "Are you authorized to work in the country where you live?",
        "Are you authorized to work in the US? If you are on OPT, select No.",
        "Are you authorized to work in the US? Will you require sponsorship?",
        "Will you not require sponsorship?",
        "Do you no longer require sponsorship?",
        "Have you ever required visa sponsorship?",
        "Does your current employer sponsor your visa?",
        "Are you okay with us not offering sponsorship?",
        "Will you require sponsorship within the next two years?",
        "I am not willing to relocate",
        "Are you not open to relocation?",
        "Are you willing to relocate at your own expense?",
        "Are you willing to relocate to New York within 30 days?",
        "Have you relocated in the past year?",
        "Would relocating be a problem for you?",
    ],
)
@pytest.mark.parametrize("stated", [True, False])
def test_questions_the_profile_does_not_plainly_answer_are_left(label, stated):
    person = Applicant(
        "A", "B", "a@b.co", authorized=stated, sponsorship=not stated, relocate=stated
    )
    p = fill.plan("greenhouse", [Field(label, "choice", True, "q")], person, RESUME, None)
    assert p.steps == []
    assert "yours to answer" in dict(p.left)[label]


@pytest.mark.parametrize(
    "label",
    [
        "Do you currently require sponsorship?",
        "Can you currently work in the US without sponsorship?",
    ],
)
def test_needing_sponsorship_today_is_left_when_it_may_only_be_needed_later(label):
    person = Applicant("A", "B", "a@b.co", authorized=True, sponsorship=True)
    p = fill.plan("greenhouse", [Field(label, "choice", True, "q")], person, RESUME, None)
    assert p.steps == []
    assert "yours to answer" in dict(p.left)[label]


def test_a_sponsorship_question_about_now_or_later_is_yes_for_someone_who_will_need_it():
    label = "Will you now or in the future require visa sponsorship?"
    person = Applicant("A", "B", "a@b.co", authorized=True, sponsorship=True)
    p = fill.plan("greenhouse", [Field(label, "choice", True, "q")], person, RESUME, None)
    assert p.steps == [Step("q", label, "choice", "Yes")]


def test_portfolio_and_website_questions_use_either_link():
    site = Applicant("A", "B", "a@b.co", links={"website": "https://ada.dev"})
    fields = [
        Field("Portfolio", "url", False, "k1"),
        Field("Personal website", "short", False, "k2"),
        Field("Twitter", "short", False, "k3"),
    ]
    assert keys(fill.plan("ashby", fields, site, RESUME, None)) == {
        "k1": "https://ada.dev",
        "k2": "https://ada.dev",
    }


LINKED = Applicant(
    "Ada",
    "Lovelace",
    "ada@example.com",
    links={
        "linkedin": "https://linkedin.com/in/ada",
        "github": "https://github.com/ada",
        "twitter": "https://x.com/ada",
        "website": "https://ada.example",
    },
)


@pytest.mark.parametrize(
    "label",
    [
        "Current employer website",
        "Reference's LinkedIn profile",
        "Link to GitHub project you admire",
        # near variants
        "Company website",
        "Website of your current company",
        "Personal or company website",
        "LinkedIn company page",
        "LinkedIn (linkedin.com/company/...)",
        "Business website URL",
        "Work website",
        "School website",
        "Reference 1 - LinkedIn URL",
        "LinkedIn URL of your manager",
        "Your manager\u2019s LinkedIn",
        "Referrer LinkedIn",
        "Their LinkedIn profile",
        "Where can we find your employer's website?",
        "Favorite blog",
        "Example website",
        "A website you like",
        "Link to a blog post",
        "Portfolio password",
        "Portfolio company",
        "How did you find our website?",
        "Did you find us on LinkedIn?",
        "Website: your current employer's",
        "LinkedIn profile. Please give a reference's.",
    ],
)
@pytest.mark.parametrize("kind", ["short", "url", "long", "other"])
def test_a_link_question_that_may_be_about_someone_else_is_left(label, kind):
    p = fill.plan("greenhouse", [Field(label, kind, True, "q")], LINKED, RESUME, None)
    assert p.steps == []
    assert p.left == [(label, "may not ask for your own link: yours to answer")]


@pytest.mark.parametrize(
    ("label", "link"),
    [
        ("LinkedIn profile", "linkedin"),
        ("Your website", "website"),
        ("LinkedIn", "linkedin"),
        ("LinkedIn URL", "linkedin"),
        ("LinkedIn Profile URL *", "linkedin"),
        ("LinkedIn Profile (required)", "linkedin"),
        ("LinkedIn URL (if applicable)", "linkedin"),
        ("LinkedIn (https://www.linkedin.com/in/your-name)", "linkedin"),
        ("LinkedIn URL (e.g. linkedin.com/in/jane-doe)", "linkedin"),
        ("Linked In Profile Link", "linkedin"),
        ("LinkedIn-Profil", "linkedin"),
        ("LinkedIn/GitHub/Portfolio", "linkedin"),
        ("Candidate's LinkedIn", "linkedin"),
        ("What is your LinkedIn URL?", "linkedin"),
        ("What\u2019s your LinkedIn?", "linkedin"),
        ("Please provide your LinkedIn profile", "linkedin"),
        ("Where can we find you on LinkedIn?", "linkedin"),
        ("LinkedIn Profile: please make sure it is public", "linkedin"),
        ("GitHub", "github"),
        ("Github profile/username", "github"),
        ("GitHub or other link", "github"),
        ("GitHub, GitLab or Bitbucket", "github"),
        ("Link to your GitHub repositories", "github"),
        ("Do you have a GitHub?", "github"),
        ("GitHub (optional)", "github"),
        ("Twitter/X", "twitter"),
        ("X (Twitter) handle", "twitter"),
        ("Website", "website"),
        ("Other Website", "website"),
        ("Portfolio / personal website", "website"),
        ("Personal website or blog", "website"),
        ("Portfolio URL", "website"),
        ("Portfolio (PDF or link)", "website"),
        ("Portfolio/Work Samples", "website"),
        ("Design portfolio (Behance, Dribbble, etc.)", "website"),
        ("Website, Blog, or Portfolio", "website"),
        ("Portfolio link, if you have one", "website"),
        ("Online portfolio of your work", "website"),
        ("Where can we see your portfolio?", "website"),
        ("Personal site", "website"),
        ("Homepage", "website"),
    ],
)
def test_ordinary_requests_for_the_applicants_link_are_filled(label, link):
    p = fill.plan("greenhouse", [Field(label, "short", True, "q")], LINKED, RESUME, None)
    assert p.steps == [Step("q", label, "text", LINKED.links[link])]


def test_an_unread_form_gets_each_boards_standard_fields():
    assert keys(fill.plan("greenhouse", None, ADA, RESUME, LETTER)) == {
        "first_name": "Ada",
        "last_name": "Lovelace",
        "email": "ada@example.com",
        "phone": "+1 802 555 0100",
        "resume": str(RESUME),
    }
    assert set(keys(fill.plan("workable", None, SILENT, RESUME, None))) == {
        "firstname",
        "lastname",
        "email",
        "resume",
    }


def test_a_read_form_gets_only_the_standard_fields_it_has():
    fields = [Field("Email", "short", True, "email")]
    assert set(keys(fill.plan("greenhouse", fields, ADA, RESUME, None))) == {"email"}


# --- what stops the fill ---


def snapshot(**kw):
    return {"title": "Apply", "text": "", "frames": [], "passwords": 0, "codes": 0, **kw}


@pytest.mark.parametrize(
    "page",
    [
        snapshot(),
        # The invisible reCAPTCHA and hCaptcha every board loads: not a challenge to hand over.
        snapshot(frames=["https://www.recaptcha.net/recaptcha/enterprise/anchor?size=invisible"]),
        snapshot(text="Sign up for job alerts. Submit application"),
    ],
)
def test_an_ordinary_form_has_no_blocker(page):
    assert fill.blocker(page) is None


@pytest.mark.parametrize(
    ("page", "what"),
    [
        (snapshot(frames=["https://www.google.com/recaptcha/api2/anchor?k=x"]), "CAPTCHA"),
        (snapshot(frames=["https://newassets.hcaptcha.com/x#frame=challenge"]), "CAPTCHA"),
        (snapshot(frames=["https://challenges.cloudflare.com/cdn-cgi/x"]), "CAPTCHA"),
        (snapshot(title="Just a moment..."), "bot check"),
        (snapshot(text="Verify you are human by completing the action below."), "bot check"),
        (snapshot(passwords=1), "sign-in"),
        (snapshot(text="Please sign in to apply for this job."), "sign-in"),
        (snapshot(text="Create an account to continue your application"), "sign-in"),
        (snapshot(codes=1), "verification code"),
        (snapshot(text="Enter the 8-character code we sent to a@b.co"), "verification code"),
        (snapshot(text="Please enter your verification code"), "verification code"),
    ],
)  # fmt: skip
def test_a_challenge_sign_in_or_code_is_a_blocker(page, what):
    assert what in fill.blocker(page)


@pytest.mark.parametrize(
    ("option", "answer", "matches"),
    [
        ("Yes", "Yes", True),
        (" yes ", "Yes", True),
        ("Yes, I am authorized", "Yes", True),
        ("Yes - I will need sponsorship", "Yes", True),
        ("No", "Yes", False),
        ("Yesterday", "Yes", False),
        ("No, I do not consent", "No", True),
        ("Not sure", "No", False),
        ("I prefer not to say", "No", False),
    ],
)
def test_an_option_matches_its_answer_word(option, answer, matches):
    assert fill.option_matches(option, answer) is matches


@pytest.mark.parametrize(
    ("place", "options", "pick"),
    [
        ("Burlington, VT", ["South Burlington, VT, USA", "Burlington, VT, USA"], 1),
        (
            "Burlington, VT",
            ["Burlington, Ontario, Canada", "Burlington, Vermont, United States"],
            1,
        ),
        ("burlington, vt", ["Burlington, Vermont, United States"], 0),
        ("Burlington,VT", ["Burlington, Vermont, United States"], 0),
        ("Washington, DC", ["Washington, District of Columbia, United States"], 0),
        ("Charleston, VA", ["Charleston, West Virginia, United States"], None),
        ("Burlington, VT", ["Burlington, Ontario, Canada"], None),  # only the city: not picked
        ("Burlington, Vermont", ["Burlington, Vermont, United States"], 0),
        ("Leeds, UK", ["Leeds, England, United Kingdom"], None),
        ("Lisbon", ["Lisbon, Portugal"], 0),
        ("Burlington, VT", [], None),
    ],
)
def test_a_location_suggestion_may_spell_the_state_out(place, options, pick):
    assert fill.place_option(options, place) == pick


# --- Playwright stays optional ---


def test_playwright_is_an_optional_extra_not_a_core_dependency():
    import tomllib

    project = tomllib.loads(
        (Path(__file__).parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]
    assert not [d for d in project["dependencies"] if d.startswith("playwright")]
    assert [d for d in project["optional-dependencies"]["fill"] if d.startswith("playwright")]


def test_job_pipeline_runs_without_playwright():
    import subprocess
    import sys

    code = (
        "import sys; sys.modules['playwright'] = None; sys.modules['playwright.sync_api'] = None\n"
        "from job_pipeline import cli, fill\n"
        "try:\n    fill.check()\nexcept fill.FillError as e:\n    print(e)\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert "--fill needs Playwright: run `uv sync --extra fill`" in out.stdout


def test_an_unknown_browser_name_is_a_fill_error(tmp_path):
    with pytest.raises(fill.FillError, match="chrome, msedge or chromium, not firefox"):
        fill._launch(None, tmp_path, "firefox", True)


def test_an_eeo_question_is_known_by_its_key_too():
    fields = [Field("Please select", "choice", True, "veteran_status")]
    p = fill.plan("greenhouse", fields, ADA, RESUME, None)
    assert p.steps == [] and p.left == []


class FakePage:
    def __init__(self, pages):
        self.pages = pages

    def wait_for_event(self, event, timeout):
        assert (event, timeout) == ("close", 0)
        self.pages.remove(self)  # the person closed this tab


def test_the_hand_over_waits_until_every_tab_is_closed():
    pages: list = []
    pages += [FakePage(pages), FakePage(pages)]
    context = type("Context", (), {"pages": pages})()
    fill._wait_for_close(pages[0], context)
    assert pages == []


def test_the_hand_over_ends_when_the_browser_goes_away():
    class Gone:
        pages = [None]

    class Dead:
        def wait_for_event(self, event, timeout):
            raise RuntimeError("Target page, context or browser has been closed")

    Gone.pages = [Dead()]
    fill._wait_for_close(Gone.pages[0], Gone())  # returns instead of raising


GONE = "Target page, context or browser has been closed"


class FormPage:
    """A tab showing a form with first_name and email, which raises as Playwright does once it is
    closed. The person closes it (or, with navigates, it goes to another page) at the first call
    of kind at: "goto", "count" (the wait for the form), "guard" or "fill"."""

    def __init__(self, at=None, *, navigates=False, told=True):
        self.at, self.navigates, self.told = at, navigates, told
        self.closed = False
        self.guarded = False
        self.next_guarded = False  # whether a page this one goes on to starts out guarded
        self.moves = False  # goes on to another page once something is typed
        self.typed = {}

    def call(self, kind):
        if kind == self.at:
            self.at = None
            if self.navigates:
                raise RuntimeError("Execution context was destroyed")
            self.closed = True
        if self.closed:
            raise RuntimeError(f"Page.{kind}: {GONE}")

    def is_closed(self):
        return self.closed and self.told

    def goto(self, url, **kw):
        self.call("goto")

    def wait_for_load_state(self, state, **kw):
        self.call("load")

    def wait_for_timeout(self, ms):
        self.call("wait")

    def add_init_script(self, script):
        assert script == fill._GUARD_NEXT
        self.next_guarded = True
        return SimpleNamespace(close=lambda: setattr(self, "next_guarded", False))

    def evaluate(self, script, on=None):
        if script == fill._GUARD:
            self.call("guard")
            self.guarded = on
            return None
        self.call("look")
        return {"title": "Apply", "text": "", "frames": [], "passwords": 0, "codes": 0}

    def locator(self, selector):
        return FormField(self, selector)


class FormField:
    """What FormPage.locator finds: a plain text box for each of its fields' ids."""

    def __init__(self, page, selector):
        self.page, self.selector = page, selector
        self.first = self

    def count(self):
        self.page.call("count")
        return int("id=" in self.selector and "type=file" not in self.selector)

    def evaluate(self, script):
        return "INPUT"

    def fill(self, value, **kw):
        self.page.call("fill")
        assert self.page.guarded  # nothing is typed while the page could submit
        self.page.typed[self.selector] = value
        if self.page.moves:
            self.page.guarded = self.page.next_guarded


class FormBrowser:
    """A browser context whose new tabs are pages, in order; "closed" in their place is the
    person having closed the browser by then."""

    def __init__(self, pages):
        self.coming, self.opened = list(pages), []

    @property
    def pages(self):
        return [p for p in self.opened if not p.closed]

    def new_page(self):
        page = self.coming.pop(0)
        if page == "closed":
            for p in self.opened:
                p.closed = True
            raise RuntimeError(f"BrowserContext.new_page: {GONE}")
        self.opened.append(page)
        return page

    def close(self):
        pass


FORM_PLAN = fill.Plan(
    [
        Step("first_name", "First name", "text", "Ada"),
        Step("email", "Email", "text", "ada@example.com"),
    ],
    [("Why Acme?", "yours to answer")],
)


@pytest.fixture
def fill_pages(monkeypatch, tmp_path):
    """Run fill.run over pages, one form each, with Playwright and the browser faked: its
    results, what it said under each form's heading, and the tabs open at each hand-over."""
    from contextlib import nullcontext
    from types import ModuleType

    package, sync_api = ModuleType("playwright"), ModuleType("playwright.sync_api")
    package.sync_api = sync_api
    sync_api.sync_playwright = nullcontext
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)

    def go(*pages):
        browser = FormBrowser(pages)
        monkeypatch.setattr(fill, "_launch", lambda *a, **kw: browser)
        said, handed = [], []
        results = fill.run(
            [fill.Tab(f"https://x/{i}", FORM_PLAN, heading=f"#{i}") for i in range(len(pages))],
            profile_dir=tmp_path,
            say=said.append,
            hand_over=lambda opened, context: handed.append(context.pages),
        )
        reports = "\n".join(said).split("#")[1:]
        return results, reports, handed

    return go


@pytest.mark.parametrize("told", [True, False], ids=["marked-closed", "error-first"])
@pytest.mark.parametrize("at", ["goto", "count", "guard", "fill"])
def test_closing_one_tab_leaves_the_others_filled_and_handed_over(fill_pages, at, told):
    good, closed, also_good = FormPage(), FormPage(at, told=told), FormPage()
    results, reports, handed = fill_pages(good, closed, also_good)
    assert [r.stopped for r in results] == [None, "the tab was closed", None]
    assert [r.closed for r in results] == [False, True, False]
    assert [len(r.filled) for r in results] == [2, 0, 2]
    assert handed == [[good, also_good]]  # once, with both filled forms still open
    assert not good.guarded and not also_good.guarded  # the person can submit them
    assert "The tab was closed, so this form isn't filled." in reports[1]
    assert "in the browser" not in reports[1] and "Left for you" not in reports[1]
    assert "Filled 2 of 2 fields" in reports[0] and "Filled 2 of 2 fields" in reports[2]


def test_closing_the_browser_ends_the_fill_with_a_result_for_every_form(fill_pages):
    results, reports, handed = fill_pages(FormPage(), FormPage("count"), "closed", "closed")
    assert [r.closed for r in results] == [False, True, True, True]
    assert all("The browser closed before this form opened" in r for r in reports[2:])
    assert handed == [[]]  # no tab left to wait for


@pytest.mark.parametrize("at", ["count", "guard"])
def test_a_page_that_navigates_away_stops_only_its_own_tab(fill_pages, at):
    moved = FormPage(at, navigates=True)
    results, reports, handed = fill_pages(FormPage(), moved, FormPage())
    assert results[0].stopped is results[2].stopped is None
    assert not any(r.closed for r in results)
    assert len(handed) == 1 and moved in handed[0]
    assert not moved.guarded and not moved.next_guarded  # the person can submit what it shows
    if at == "guard":  # submitting couldn't be blocked, so nothing was typed
        assert "navigated away" in results[1].stopped and moved.typed == {}


def test_a_form_that_goes_on_to_another_page_is_guarded_there_and_released(fill_pages):
    moves = FormPage()
    moves.moves = True
    results, _, _ = fill_pages(moves)
    assert len(results[0].filled) == 2 and results[0].stopped is None
    assert not moves.guarded and not moves.next_guarded  # the person can submit it


MOVER = Applicant("Ada", "Lovelace", "ada@example.com", relocate=True)
STAYER = Applicant("Ada", "Lovelace", "ada@example.com", relocate=False)


@pytest.mark.parametrize(
    "label",
    [
        "Are you willing to relocate?",
        "Would you be open to relocating for this role?",
        "Are you open to relocation?",
        "Are you willing to relocate to San Francisco, CA?",
        "Are you able to relocate for this role if needed?",
        "Would you be willing to relocate to the Bay Area for this position?",
    ],
)
def test_a_willing_to_relocate_question_gets_the_stated_answer(label):
    field = [Field(label, "choice", True, "question_9")]
    assert fill.plan("greenhouse", field, MOVER, RESUME, None).steps == [
        Step("question_9", label, "choice", "Yes")
    ]
    assert fill.plan("greenhouse", field, STAYER, RESUME, None).steps == [
        Step("question_9", label, "choice", "No")
    ]


def test_an_unstated_relocate_answer_is_left_for_the_person():
    label = "Are you willing to relocate?"
    p = fill.plan("greenhouse", [Field(label, "choice", True, "question_9")], SILENT, RESUME, None)
    assert p.steps == []
    assert dict(p.left)[label] == "relocation: not in your profile"


@pytest.mark.parametrize(
    "label",
    [
        "Will you require relocation assistance?",
        "Do you need a relocation package?",
        "Are you currently located in, or willing to relocate to, New York?",
        "Are you willing to relocate and authorized to work in the US?",
    ],
)
def test_relocation_help_location_and_two_in_one_questions_are_left(label):
    p = fill.plan("greenhouse", [Field(label, "choice", True, "question_9")], MOVER, RESUME, None)
    assert p.steps == []
    assert "yours to answer" in dict(p.left)[label]


PLACED = Applicant(
    "Ada", "Lovelace", "ada@example.com", location="Burlington, VT", current_company="Acme"
)


def test_lever_fills_location_as_an_autocomplete_and_org_as_current_company():
    p = fill.plan("lever", LEVER, PLACED, RESUME, LETTER)
    steps = {s.key: s for s in p.steps}
    assert steps["location"] == Step("location", "Current location", "place", "Burlington, VT")
    assert steps["org"] == Step("org", "Current company", "text", "Acme")
    silent = keys(fill.plan("lever", LEVER, SILENT, RESUME, LETTER))
    assert {"location", "org"}.isdisjoint(silent)


def test_ashby_fills_its_location_system_field_as_an_autocomplete():
    p = fill.plan("ashby", ASHBY, PLACED, RESUME, LETTER)
    assert (
        Step("_systemfield_location", "Where are you currently located?", "place", "Burlington, VT")
        in p.steps
    )
    assert "Where are you currently located?" not in dict(p.left)


@pytest.mark.parametrize(
    ("label", "kind"),
    [
        ("Location", "short"),
        ("Location (City)", "short"),
        ("Current location", "other"),
        ("Where are you currently located?", "short"),
        ("Where are you based?", "short"),
        ("Where do you currently live?", "short"),
        ("What is the address from which you plan on working?", "short"),
        ("City and state", "short"),
    ],
)
def test_a_current_location_question_is_typed_from_the_profile(label, kind):
    field = [Field(label, kind, True, "question_9")]
    assert fill.plan("greenhouse", field, PLACED, RESUME, None).steps == [
        Step("question_9", label, "place", "Burlington, VT")
    ]
    left = fill.plan("greenhouse", field, SILENT, RESUME, None).left
    assert left == [(label, "not in your profile")]


@pytest.mark.parametrize(
    "label",
    [
        "Preferred office location",
        "Which location are you applying for?",
        "Desired work location",
        "Where are you willing to relocate to?",
        "Describe where you see yourself located in five years",
    ],
)
def test_other_location_questions_are_left(label):
    p = fill.plan("greenhouse", [Field(label, "short", True, "q")], PLACED, RESUME, None)
    assert p.steps == []
    assert dict(p.left)[label] == "yours to answer"


@pytest.mark.parametrize("label", ["Current company", "Current employer", "Current Company Name"])
def test_a_current_company_question_is_typed_from_the_profile(label):
    field = [Field(label, "short", False, "q")]
    assert fill.plan("greenhouse", field, PLACED, RESUME, None).steps == [
        Step("q", label, "text", "Acme")
    ]


def test_the_debugging_address_is_read_once_the_browser_has_written_it_whole():
    assert fill._debug_endpoint("9222\n/devtools/browser/ab-1\n") == (
        "ws://127.0.0.1:9222/devtools/browser/ab-1"
    )
    assert [fill._debug_endpoint(t) for t in ("", "9222", "9222\n", "x\n/a")] == [None] * 4
