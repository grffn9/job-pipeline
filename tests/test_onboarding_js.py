"""The setup survey's page script (ui_files/onboarding.js), run in Node against a fake DOM.

Skipped when Node isn't installed: the harness in tests/js/ stands in for a browser.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from job_pipeline import onboarding, ui

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js")

HARNESS = Path(__file__).parent / "js" / "survey_harness.js"
SCRIPT = Path(ui.__file__).parent / "ui_files" / "onboarding.js"


def run_survey(
    views: dict,
    actions: list[str],
    fake_timers: bool = False,
    connected: bool = False,
    confirm: bool = False,
) -> dict:
    """Show the survey with each API path answering views[path] (views["*"] otherwise). With
    fake_timers each "wait" action runs one round of the page's pending timers, and each
    "timer" action only the oldest; with
    connected the page's nodes know they are on the page (isConnected); confirm: what every
    window.confirm answers."""
    setup = {
        "script": SCRIPT.read_text(encoding="utf-8"),
        "views": views,
        "actions": actions,
        "fake_timers": fake_timers,
        "connected": connected,
        "confirm": confirm,
    }
    done = subprocess.run(
        [NODE, str(HARNESS)],
        input=json.dumps(setup),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


IDS = [s["id"] for s in onboarding.STEPS]
RESUME = {"name": "General_ML_Resume.docx", "file": "resume.docx", "size": 765_000}


def survey_view(answers: dict, at: str, complete: bool = False) -> dict:
    return {
        "steps": json.loads(json.dumps(onboarding.STEPS)),
        "answers": answers,
        "suggested": None,
        "complete": complete,
        "next": at,
    }


def question(step_id: str) -> str:
    return next(s["question"] for s in onboarding.STEPS if s["id"] == step_id)


def test_next_on_an_uploaded_resume_moves_on_without_an_error():
    # The file is saved when it is uploaded, so Next has nothing more to send.
    answers = {i: ["x"] for i in IDS[: IDS.index("resume")]} | {"resume": RESUME}
    shown = run_survey({"*": survey_view(answers, at="resume")}, ["submit"])
    assert shown["error"] == ""
    assert shown["question"] == question("cover_letter")
    assert [c["path"] for c in shown["calls"]] == ["/api/onboarding"]
    assert shown["scans"] == 0


def test_an_upload_that_completes_the_survey_starts_the_scan_on_next():
    before = {i: ["x"] for i in IDS if i != "resume"}
    after = survey_view(before | {"resume": RESUME}, at=None, complete=True)
    shown = run_survey(
        {
            "/api/onboarding": survey_view(before, at="resume"),
            "/api/onboarding/files/resume": after,
        },
        ["upload", "submit"],
    )
    assert shown["question"] == "Your profile"  # set up: on to the profile page, no error
    assert shown["scans"] == 1


DRAFTED = "Skipped: every letter follows the style drafted for you"
DROP_DRAFT = "Use a standard style instead"


@pytest.mark.parametrize(
    ("drafted", "shown"),
    [
        (False, "Skipped: we'll use a standard style"),
        (True, f"{DRAFTED} Download cover_letter.docx {DROP_DRAFT}"),
    ],
)
def test_the_summary_says_when_the_skipped_cover_letter_was_written(drafted, shown):
    view = survey_view({"resume": RESUME, "cover_letter": None}, at=None)
    view["letter_drafted"] = drafted
    shown_page = run_survey({"*": view, "/api/onboarding/pull": {"state": "idle"}}, [])
    summary = shown_page["summary"]
    assert summary["Cover letter style"] == shown
    assert summary["Resume style"].startswith("General_ML_Resume.docx")
    link = {"text": "Download cover_letter.docx", "href": "/api/onboarding/letter-draft",
            "download": "cover_letter.docx"}  # fmt: skip
    drafts = [x for x in shown_page["links"] if x["href"] == link["href"]]
    assert drafts == ([link] if drafted else [])


def titles_profile(variants: dict, drafting: bool = False) -> dict:
    """The Profile page's answers with two job titles and the other ways they are written."""
    view = survey_view({"titles": ["Accountant", "Auditor"]}, at=None)
    view |= {"title_variants": variants, "variants_drafting": drafting}
    return {"*": view, "/api/onboarding/pull": {"state": "idle"}}


def test_the_profile_shows_the_other_ways_each_title_is_written():
    said = "<b>Staff</b> Accountant"  # only ever set as text
    shown = run_survey(titles_profile({"accountant": [said], "Auditor": []}), [])
    parts = shown["summaryParts"]["Job titles"]
    assert said in parts and "None" in parts
    assert shown["summaryTags"]["Job titles"] == ["Accountant", "Auditor"]  # the answer itself
    assert "Not drafted yet" in run_survey(titles_profile({}), [])["summaryParts"]["Job titles"]


def test_a_variant_is_removed_or_added_on_the_profile():
    path = "/api/onboarding/variants"
    after = {"title_variants": {"Accountant": ["Bookkeeper"]}, "variants_drafting": False}
    page = titles_profile({"Accountant": ["Staff Accountant"]})
    page |= {f"{path}/remove": after, f"{path}/add": after}
    shown = run_survey(page, ["click:Remove Staff Accountant from Accountant"])
    assert shown["posted"] == [
        {"path": f"{path}/remove", "body": {"title": "Accountant", "variant": "Staff Accountant"}}
    ]
    parts = shown["summaryParts"]["Job titles"]
    assert "Bookkeeper" in parts and "Staff Accountant" not in parts
    add = ["click:Add another way to write Accountant", "set:variant-new=Bookkeeper", "submit"]
    shown = run_survey(page, add)
    assert shown["posted"] == [
        {"path": f"{path}/add", "body": {"title": "Accountant", "variant": "Bookkeeper"}}
    ]
    assert "variant-new" not in shown["inputs"]  # saved: the box closes


def test_a_refused_variant_says_why_and_keeps_what_was_typed():
    page = titles_profile({}) | {"/api/onboarding/variants/add": {"fails": "no level"}}
    shown = run_survey(page, ["click:Add another way to write Auditor",
                              "set:variant-new=Senior Auditor", "submit"])  # fmt: skip
    assert "Couldn't change this list: no level" in shown["summaryParts"]["Job titles"]
    assert shown["inputs"]["variant-new"] == "Senior Auditor"


ADD_AUDITOR = "click:Add another way to write Auditor"
TYPE_VARIANT = "set:variant-new=Senior Aud"


@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize(
    ("action", "path"),
    [
        ("click:Remove Staff Accountant from Accountant", "remove"),
        ("click:Draft other ways to write Accountant again", "draft"),
    ],
)
def test_changing_one_titles_variants_keeps_the_one_being_typed(action, path, refused):
    after = {"title_variants": {"Accountant": []}, "variants_drafting": False}
    page = titles_profile({"Accountant": ["Staff Accountant"]})
    page[f"/api/onboarding/variants/{path}"] = {"fails": "busy"} if refused else after
    shown = run_survey(page, [ADD_AUDITOR, TYPE_VARIANT, action])
    assert len(shown["posted"]) == 1
    assert shown["inputs"]["variant-new"] == "Senior Aud"
    # and it is that title it is then saved for
    page["/api/onboarding/variants/add"] = after
    shown = run_survey(page, [ADD_AUDITOR, TYPE_VARIANT, action, "submit"])
    assert shown["posted"][-1]["body"] == {"title": "Auditor", "variant": "Senior Aud"}
    assert "variant-new" not in shown["inputs"]


@pytest.mark.parametrize("agrees", [False, True])
def test_typing_a_variant_for_another_title_asks_before_dropping_the_first(agrees):
    other = "click:Add another way to write Accountant"
    actions = [ADD_AUDITOR, TYPE_VARIANT, other]
    shown = run_survey(titles_profile({}), actions, confirm=agrees)
    assert shown["confirms"] == ["Discard “Senior Aud”, typed for Auditor?"]
    assert shown["inputs"]["variant-new"] == ("" if agrees else "Senior Aud")
    assert run_survey(titles_profile({}), [ADD_AUDITOR, other])["confirms"] == []


def test_opening_an_answer_keeps_the_variant_being_typed():
    shown = run_survey(titles_profile({}), [ADD_AUDITOR, TYPE_VARIANT, "click:Answer About you"])
    assert any(b["label"] == "Save About you" for b in shown["buttons"])
    assert shown["inputs"]["variant-new"] == "Senior Aud"


def test_draft_again_asks_for_one_titles_variants():
    path = "/api/onboarding/variants/draft"
    after = {"title_variants": {"Accountant": ["Bookkeeper"]}, "variants_drafting": False}
    page = titles_profile({"Accountant": ["Staff Accountant"]}) | {path: after}
    shown = run_survey(page, ["click:Draft other ways to write Accountant again"])
    assert shown["posted"] == [{"path": path, "body": {"title": "Accountant"}}]
    assert "Bookkeeper" in shown["summaryParts"]["Job titles"]


def test_variants_drafted_in_the_background_show_once_they_are_ready():
    ready = {"title_variants": {"Accountant": ["Bookkeeper"], "Auditor": []},
             "variants_drafting": False}  # fmt: skip
    page = titles_profile({}, drafting=True) | {"/api/onboarding/variants": ready}
    shown = run_survey(page, [], fake_timers=True, connected=True)
    assert "Drafting…" in shown["summaryParts"]["Job titles"]
    shown = run_survey(page, ["wait", "wait"], fake_timers=True, connected=True)
    parts = shown["summaryParts"]["Job titles"]
    assert "Bookkeeper" in parts and "Drafting…" not in parts
    assert [c["path"] for c in shown["calls"]].count("/api/onboarding/variants") == 1


def test_the_summary_links_each_upload_to_its_file():
    view = survey_view({"resume": RESUME, "cover_letter": None}, at=None)
    shown = run_survey({"*": view, "/api/onboarding/pull": {"state": "idle"}}, [])
    uploads = [x for x in shown["links"] if x["href"].startswith("/api/onboarding/files/")]
    assert uploads == [
        {"text": "Download", "href": "/api/onboarding/files/resume", "download": RESUME["name"]}
    ]


def test_the_drafted_cover_letter_can_be_dropped_from_the_summary():
    view = survey_view({"resume": RESUME, "cover_letter": None}, at=None)
    after = json.loads(json.dumps(view))
    view["letter_drafted"] = True
    shown = run_survey(
        {
            "*": view,
            "/api/onboarding/pull": {"state": "idle"},
            "/api/onboarding/letter-draft/remove": after,
        },
        [f"click:{DROP_DRAFT}"],
    )
    assert [p["path"] for p in shown["posted"]] == ["/api/onboarding/letter-draft/remove"]
    assert shown["summary"]["Cover letter style"] == "Skipped: we'll use a standard style"
    assert shown["error"] in ("", None)


def test_editing_a_drafted_cover_letter_offers_to_keep_the_draft_not_lose_it():
    answers = {i: ["x"] for i in IDS} | {"resume": RESUME, "cover_letter": None}
    view = survey_view(answers, at=None, complete=True)
    view["letter_drafted"] = True
    pull = {"/api/onboarding/pull": {"state": "idle"}}
    shown = run_survey({"*": view, **pull}, ["click:Edit Cover letter style"])
    assert f"{DRAFTED} (cover_letter.docx)" in shown["text"]
    shown = run_survey(
        {"*": view, **pull}, ["click:Edit Cover letter style", "click:Skip: keep the drafted style"]
    )
    assert [p["path"] for p in shown["posted"]] == ["/api/onboarding/skip"]


def test_the_resume_style_question_can_be_skipped_and_says_so_once_skipped():
    before = {i: ["x"] for i in IDS[: IDS.index("resume")]}
    shown = run_survey(
        {"*": survey_view(before, at="resume")}, ["click:Skip: use a standard style"]
    )
    assert [p["path"] for p in shown["posted"]] == ["/api/onboarding/skip"]
    skipped = run_survey({"*": survey_view(before | {"resume": None}, at="resume")}, [])
    assert "Skipped: we'll use a standard style. Upload a resume here" in skipped["text"]
    assert "Upload a letter" not in skipped["text"]


def test_the_summary_says_a_skipped_resume_uses_a_standard_style():
    view = survey_view({"resume": None, "cover_letter": None}, at=None)
    summary = run_survey({"*": view, "/api/onboarding/pull": {"state": "idle"}}, [])["summary"]
    assert summary["Resume style"] == "Skipped: we'll use a standard style"


IDLE_PULL = {"state": "idle", "companies": []}


def test_the_summary_says_what_your_own_settings_kept_and_what_doesnt_rank_jobs_yet():
    answers = {i: ["x"] for i in IDS if i != "priorities"}
    done = survey_view(answers | {"priorities": ["pay"]}, at=None, complete=True) | {
        "unused_priorities": ["Benefits", "Career growth"],
        "profile_sync": {
            "written": ["applicant.yaml"], "held": ["prefs.yaml"], "notes": [], "unused": [],
            "error": "",
            "changes": [{"file": "prefs.yaml", "key": "home", "old": "Arden, ME",
                         "new": "Boston, MA", "conflict": True}],
        },
    }  # fmt: skip
    shown = run_survey(
        {
            "/api/onboarding": survey_view(answers, at="priorities"),
            "/api/onboarding/answer": done,
            "/api/onboarding/pull": IDLE_PULL,
        },  # fmt: skip
        ["submit"],
    )
    assert shown["question"] == "Your profile"  # the profile page
    assert any("home (Arden, ME → Boston, MA)" in n for n in shown["notes"])
    assert any("Benefits, Career growth" in n for n in shown["notes"])


KEPT_HOME = {"file": "prefs.yaml", "key": "home", "old": "Arden, ME", "new": "Boston, MA",
             "conflict": True}  # fmt: skip


def test_kept_values_can_be_replaced_with_the_answers_from_the_summary():
    done = survey_view({i: ["x"] for i in IDS}, at=None, complete=True)

    def synced(written: list, held: list) -> dict:
        return {"written": written, "held": held, "notes": [], "unused": [], "error": "",
                "changes": [KEPT_HOME]}  # fmt: skip

    held = done | {"profile_sync": synced([], ["prefs.yaml"])}
    replaced = done | {"profile_sync": synced(["prefs.yaml"], [])}
    first = survey_view({i: ["x"] for i in IDS if i != "priorities"}, at="priorities")
    views = {
        "/api/onboarding": first,
        "/api/onboarding/answer": held,
        "/api/onboarding/use-answers": replaced,
        "/api/onboarding/pull": IDLE_PULL,
    }
    offered = run_survey(views, ["submit"])
    assert any("home (Arden, ME → Boston, MA)" in n for n in offered["notes"])
    assert "Use my answers instead" in offered["notes"]  # the button, in the note

    shown = run_survey(views, ["submit", "click:Use my answers instead"])
    assert {"path": "/api/onboarding/use-answers", "method": "POST"} in shown["calls"]
    assert "Use my answers instead" not in shown["notes"]  # nothing held any more
    assert not any("were kept" in n for n in shown["notes"])
    assert shown["notes"] == []  # the answers are used: nothing left to say
    assert offered["reloads"] == 1  # finishing reads the jobs view again
    assert shown["reloads"] == 2  # and the jobs table is ranked again by the new values


def test_reloading_a_finished_survey_shows_the_kept_values_and_the_button():
    # GET /api/onboarding reports the held files itself, so no save is needed to see them.
    loaded = survey_view({i: ["x"] for i in IDS}, at=None, complete=True) | {
        "profile_sync": {"written": [], "held": ["prefs.yaml"], "notes": [], "unused": [],
                         "error": "", "changes": [KEPT_HOME]},
    }  # fmt: skip
    shown = run_survey({"*": loaded, "/api/onboarding/pull": IDLE_PULL}, [])
    assert shown["question"] == "Your profile"
    assert [c["path"] for c in shown["calls"] if c["method"] == "POST"] == []  # nothing saved
    assert any("home (Arden, ME → Boston, MA)" in n for n in shown["notes"])
    assert "Use my answers instead" in shown["notes"]


def test_the_summary_has_no_settings_note_when_everything_was_used():
    answers = {i: ["x"] for i in IDS}
    shown = run_survey(
        {"*": survey_view(answers, at=None, complete=True), "/api/onboarding/pull": IDLE_PULL}, []
    )
    assert shown["notes"] == []


def test_the_profile_page_does_not_name_the_files_the_answers_fill_in():
    # prefs.yaml and applicant.yaml are the server's files, not something the person handles.
    view = survey_view({i: ["x"] for i in IDS}, at=None, complete=True) | {
        "profile_sync": {
            "written": ["prefs.yaml"], "held": [], "changes": [], "unused": [], "error": "",
            "notes": ["applicant.yaml not filled in: last_name is required"],
        },
    }  # fmt: skip
    shown = run_survey({"*": view, "/api/onboarding/pull": IDLE_PULL}, [])
    assert shown["question"] == "Your profile"
    assert shown["notes"] == []
    assert ".yaml" not in shown["text"]


LAST_NAME_HINT = "Add your last name too"


def test_the_basics_ask_for_a_last_name_before_moving_on():
    view = survey_view({}, at="personal")
    filled = ["set:survey-personal-email=ada@example.com", "set:survey-personal-city=Boston",
              "set:survey-personal-state=MA"]  # fmt: skip
    one = run_survey({"*": view}, [*filled, "set:survey-personal-name=Ada", "submit"])
    assert LAST_NAME_HINT in one["text"]  # said in plain words, by the field
    assert posts_to(one, "/api/onboarding/answer") == []  # Next waits for it

    both = run_survey({"*": view}, [*filled, "set:survey-personal-name=Ada Lovelace", "submit"])
    assert LAST_NAME_HINT not in both["text"]
    assert [p["value"]["name"] for p in posts_to(both, "/api/onboarding/answer")] == [
        "Ada Lovelace"
    ]


def test_a_profile_with_one_name_is_asked_for_the_last_name():
    answers = {i: ["x"] for i in IDS} | {"personal": {**ALL_ANSWERED["personal"], "name": "Ada"}}
    view = survey_view(answers, at=None, complete=True) | {"needs_last_name": True}
    shown = run_survey({"*": view, "/api/onboarding/pull": IDLE_PULL}, [])
    assert shown["question"] == "Your profile"
    assert any("last name" in n for n in shown["notes"])
    assert ".yaml" not in shown["text"] and "last_name" not in shown["text"]

    editing = run_survey({"*": view, "/api/onboarding/pull": IDLE_PULL}, ["click:Add my last name"])
    assert any(b["label"] == "Save About you" for b in editing["buttons"])  # About you is open

    fixed = survey_view(answers, at=None, complete=True) | {"needs_last_name": False}
    assert not any(
        "last name" in n
        for n in run_survey({"*": fixed, "/api/onboarding/pull": IDLE_PULL}, [])["notes"]
    )


def test_the_summary_does_not_show_the_servers_folder():
    view = survey_view({i: ["x"] for i in IDS if i != "resume"} | {"resume": RESUME}, at=None,
                       complete=True) | {"folder": "/data/profiles/abc123/onboarding"}  # fmt: skip
    shown = run_survey({"*": view, "/api/onboarding/pull": IDLE_PULL}, [])
    assert shown["question"] == "Your profile"
    assert "/data/" not in shown["text"]


# --- how the summary lays out each answer ---

ALL_ANSWERED = {
    "personal": {"name": "Ada Lovelace", "email": "ada@example.com", "city": "Boston",
                 "state": "MA", "zip": ""},
    "education": {"college": "Analytical College", "degree": "B.S."},
    "fields": ["Software Engineering", "AI / Machine Learning", "Research"],
    "titles": ["Machine Learning Engineer", "AI Engineer"],
    "company_types": ["startup", "large"],
    "companies": [{"name": f"Co {n}", "selected": n <= 15} for n in range(1, 21)],
    "experiences": [{"title": "ML intern, Acme Robotics", "description": "Built a grasp model.",
                     "links": ["https://github.com/ada/grasp"],
                     "files": [{"name": "Poster.pdf", "file": "attachment-1.pdf", "size": 2048}]}],
    "resume": RESUME,
    "cover_letter": None,
    "references": [{"name": "Dana Reyes", "relation": "Former manager",
                    "email": "dana@example.com"}],
    "links": {},
    "location": {"relocate": True},
    "workplace": ["Remote", "Hybrid"],
    "experience": "entry",
    "authorization": {"authorized": True, "sponsorship": False},
    "extra": "",
    "causes": "climate and clean energy",
    "priorities": ["pay", "location"],
}  # fmt: skip


def summary_of(answers: dict, steps: list | None = None) -> dict:
    view = survey_view(answers, at=None, complete=len(answers) == len(IDS))
    if steps is not None:
        view["steps"] = steps
    return run_survey({"*": view, "/api/onboarding/pull": IDLE_PULL}, [])


def test_the_summary_groups_every_answer_under_a_heading_in_survey_order():
    shown = summary_of(ALL_ANSWERED)
    assert [(s["title"], s["rows"]) for s in shown["sections"]] == [
        ("You", ["About you", "Education", "Links"]),
        ("The work", ["Field", "Job titles", "Experience", "Workplace", "Relocation"]),
        ("Employers", ["Company types", "Companies"]),
        (
            "Experiences and style guides",
            ["Experiences", "Resume style", "Cover letter style", "References"],
        ),
        (
            "Eligibility and priorities",
            ["Work authorization", "Priorities", "Causes", "Anything else"],
        ),
    ]


def test_a_question_no_heading_names_still_shows_under_more():
    steps = json.loads(json.dumps(onboarding.STEPS)) + [
        {"id": "pets", "kind": "text", "label": "Pets", "question": "Pets?"}
    ]
    shown = summary_of(ALL_ANSWERED | {"pets": "A cat"}, steps)
    assert shown["sections"][-1]["title"] == "More"
    assert shown["sections"][-1]["rows"] == ["Pets"]
    assert shown["summary"]["Pets"] == "A cat"


def test_each_heading_says_how_many_of_its_questions_are_answered():
    answers = {k: v for k, v in ALL_ANSWERED.items() if k not in ("links", "education")}
    status = {s["title"]: s["status"] for s in summary_of(answers)["sections"]}
    assert status["You"] == "1 of 3 answered"
    assert status["Employers"] == "All answered"


def test_picked_options_show_as_one_tag_each():
    tags = summary_of(ALL_ANSWERED)["summaryTags"]
    assert tags["Job titles"] == ["Machine Learning Engineer", "AI Engineer"]
    assert tags["Workplace"] == ["Remote", "Hybrid"]
    assert tags["Experience"] == ["Entry level (0-2 years)"]


def test_ranked_answers_list_in_order_and_set_apart_what_was_left_out():
    parts = summary_of(ALL_ANSWERED)["summaryParts"]
    left = ["Mid-size companies (500 to 10,000)", "Scale-ups (fast-growing, late-stage)",
            "Small businesses (under 500)", "Government, nonprofits and universities"]  # fmt: skip
    assert parts["Company types"] == [
        "1", "Startups (early-stage)", "2", "Large enterprises (10,000+ employees)",
        "Not interested", *left,
    ]  # fmt: skip
    assert parts["Priorities"] == ["1", "Pay", "2", "Location and commute"]  # no "Not interested"


def test_field_answers_pair_each_label_with_its_value_and_leave_out_blank_ones():
    parts = summary_of(ALL_ANSWERED)["summaryParts"]
    assert parts["About you"] == [
        "Full name", "Ada Lovelace", "Contact email", "ada@example.com",
        "City", "Boston", "State", "MA",
    ]  # fmt: skip
    assert parts["Work authorization"] == [
        "Legally authorized to work in the job's country?", "Yes",
        "Will you need visa sponsorship, now or later?", "No",
    ]  # fmt: skip
    assert parts["Links"] == ["Left blank"]
    assert parts["Anything else"] == ["Nothing added"]


def described(text: str) -> dict:
    return ALL_ANSWERED | {"experiences": [{"title": "ML intern", "description": text}]}


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("a" * 200, "a" * 200),  # fits, so nothing is cut
        ("word " * 800, ("word " * 40).rstrip() + "..."),
        ("a" * 198 + " bcdef", "a" * 198 + "..."),  # never half a word
        ("a" * 4000, "a" * 200 + "..."),  # unless one word is the whole text
        ("\U0001f916" * 300, "\U0001f916" * 200 + "..."),  # nor half an emoji
    ],
)
def test_the_summary_cuts_a_long_experience_short(text, shown):
    assert summary_of(described(text))["summaryParts"]["Experiences"] == ["ML intern", shown]


def test_editing_a_shortened_experience_has_its_whole_description():
    text = "word " * 799 + "end"
    view = survey_view(described(text), at=None, complete=True)
    shown = run_survey(
        {"*": view, "/api/onboarding/pull": IDLE_PULL}, ["click:Edit Experiences", "submit"]
    )
    assert sent_answer(shown)["value"][0]["description"] == text


def test_companies_show_how_many_were_picked_and_name_the_first_dozen():
    shown = summary_of(ALL_ANSWERED)
    assert shown["summaryParts"]["Companies"][0] == "15 selected"
    assert shown["summaryTags"]["Companies"] == [f"Co {n}" for n in range(1, 13)] + ["+3 more"]


def test_the_summary_opens_with_an_overview_of_the_search():
    shown = summary_of(ALL_ANSWERED)
    assert shown["overview"] == ["15 companies", "2 job titles", "3 fields", "Pay top priority"]


def test_the_overview_leaves_out_what_isnt_answered_yet():
    answers = {k: v for k, v in ALL_ANSWERED.items() if k not in ("companies", "priorities")}
    assert summary_of(answers)["overview"] == ["2 job titles", "3 fields"]
    assert summary_of({})["overview"] == []


def test_an_unanswered_question_says_so_and_offers_to_answer_it():
    answers = {k: v for k, v in ALL_ANSWERED.items() if k != "titles"}
    shown = summary_of(answers)
    assert shown["summary"]["Job titles"] == "Not answered yet"
    assert {"label": "Answer Job titles", "disabled": False} in shown["buttons"]


# --- a finished profile is a page of answers edited in place, not the questions again ---

DONE = {"*": survey_view(ALL_ANSWERED, at=None, complete=True), "/api/onboarding/pull": IDLE_PULL}


def test_a_finished_profile_is_a_page_to_edit_not_the_questions_or_their_progress():
    shown = run_survey(DONE, [])
    assert shown["question"] == "Your profile"
    assert "Question " not in shown["text"]  # no "Question n of 16" walk
    labels = {b["label"] for b in shown["buttons"]}
    assert "Edit Job titles" in labels and "Back" not in shown["text"].split(" | ")
    assert shown["progress_hidden"] is True  # no "16 of 16 answered" bar


def test_edit_on_the_profile_opens_that_answer_in_place_on_the_same_page():
    shown = run_survey(DONE, ["click:Edit Job titles"])
    assert shown["question"] == "Your profile"  # still the profile page
    assert question("titles") in shown["text"]  # the answer's editor, in its row
    assert "Ada Lovelace" in shown["summary"]["About you"]  # the other answers stay
    labels = {b["label"] for b in shown["buttons"]}
    assert {"Save Job titles", "Cancel editing Job titles"} <= labels
    assert "Back to summary" not in shown["text"] and "Question " not in shown["text"]


def test_saving_an_edit_saves_that_answer_and_closes_its_editor():
    shown = run_survey(DONE, ["click:Edit Job titles", "submit"])
    posted = [json.loads(p["body"]) if isinstance(p["body"], str) else p["body"]
              for p in shown["posted"] if p["path"] == "/api/onboarding/answer"]  # fmt: skip
    assert [p["step"] for p in posted] == ["titles"]
    assert question("titles") not in shown["text"]  # the editor closed
    assert shown["question"] == "Your profile"
    assert shown["scans"] == 0  # an edit is not finishing the profile


def test_cancel_closes_the_editor_without_saving():
    shown = run_survey(DONE, ["click:Edit Job titles", "click:Cancel editing Job titles"])
    assert not [p for p in shown["posted"] if p["path"] == "/api/onboarding/answer"]
    assert question("titles") not in shown["text"]
    assert shown["question"] == "Your profile"


def test_a_skippable_answer_can_be_skipped_from_its_editor():
    shown = run_survey(DONE, ["click:Edit Cover letter style", "click:Skip: use a standard style"])
    assert [p["path"] for p in shown["posted"]] == ["/api/onboarding/skip"]
    assert question("cover_letter") not in shown["text"]


TYPE_TITLE = ["click:Edit Job titles", "set:survey-custom=Bookkeeper"]


@pytest.mark.parametrize("agrees", [False, True])
def test_opening_another_answer_asks_before_dropping_what_was_typed(agrees):
    shown = run_survey(DONE, [*TYPE_TITLE, "click:Edit Causes"], confirm=agrees)
    assert shown["confirms"] == ["Discard your unsaved changes to Job titles?"]
    opened = {b["label"] for b in shown["buttons"] if b["label"].startswith("Save ")}
    assert opened == ({"Save Causes"} if agrees else {"Save Job titles"})
    if not agrees:
        assert shown["inputs"]["survey-custom"] == "Bookkeeper"


def test_opening_another_answer_asks_nothing_when_nothing_was_changed():
    shown = run_survey(DONE, ["click:Edit Job titles", "click:Edit Causes"])
    assert shown["confirms"] == []
    assert any(b["label"] == "Save Causes" for b in shown["buttons"])


@pytest.mark.parametrize("refused", [False, True])
def test_using_my_answers_keeps_the_open_editors_typed_text(refused):
    done = DONE["*"]
    sync = {"written": [], "held": ["prefs.yaml"], "notes": [], "unused": [], "error": "",
            "changes": [KEPT_HOME]}  # fmt: skip
    used = done | {"profile_sync": sync | {"held": []}}
    views = DONE | {
        "/api/onboarding": done | {"profile_sync": sync},
        "/api/onboarding/use-answers": {"fails": "disk full"} if refused else used,
    }
    use = "click:Use my answers instead"
    shown = run_survey(views, [*TYPE_TITLE, use])
    assert shown["inputs"]["survey-custom"] == "Bookkeeper"
    assert ("Use my answers instead" in shown["notes"]) is refused
    assert ("Couldn't use your answers: disk full" in shown["notes"]) is refused
    shown = run_survey(views, [*TYPE_TITLE, use, "submit"])  # and it can still be saved
    assert "Bookkeeper" in shown["posted"][-1]["body"]["value"]


SAVE_TITLES = ["click:Edit Job titles", "submit"]
SKIP_LETTER = ["click:Edit Cover letter style", "click:Skip: use a standard style"]


@pytest.mark.parametrize("actions", [SAVE_TITLES, SKIP_LETTER])
def test_an_answer_changed_on_the_profile_reloads_the_jobs_table(actions):
    assert run_survey(DONE, actions[:1])["reloads"] == 0  # opening the editor changes nothing
    shown = run_survey(DONE, actions)
    assert shown["reloads"] == 1  # ranked again by the new answers
    assert shown["scans"] == 0


@pytest.mark.parametrize(("actions", "path"), [(SAVE_TITLES, "answer"), (SKIP_LETTER, "skip")])
def test_a_change_the_server_refused_leaves_the_jobs_table_alone(actions, path):
    refused = {f"POST /api/onboarding/{path}": {"fails": "try later"}}
    shown = run_survey(DONE | refused, actions)
    assert "try later" in shown["error"]
    assert shown["reloads"] == 0


def test_an_answer_saved_or_skipped_during_setup_does_not_reload_the_jobs_table():
    before = {i: ["x"] for i in IDS[: IDS.index("cover_letter")]}
    views = {"*": survey_view(before, at="cover_letter")}
    assert run_survey(views, [SKIP_LETTER[1]])["reloads"] == 0
    assert run_survey({"*": survey_view({}, at="titles")}, ["submit"])["reloads"] == 0


def test_an_unneeded_question_left_unanswered_is_answered_in_place():
    answers = {k: v for k, v in ALL_ANSWERED.items() if k != "causes"}
    view = survey_view(answers, at=None, complete=True)
    shown = run_survey({"*": view, "/api/onboarding/pull": IDLE_PULL}, ["click:Answer Causes"])
    assert question("causes") in shown["text"] and shown["question"] == "Your profile"


def test_the_setup_walks_the_questions_with_their_progress_until_it_is_done():
    answers = {i: ["x"] for i in IDS[:2]}
    shown = run_survey({"*": survey_view(answers, at=IDS[2])}, [])
    assert shown["question"] == question(IDS[2])
    assert f"Question 3 of {len(IDS)}" in shown["text"]
    assert shown["progress_hidden"] is False


def test_the_last_question_with_one_still_needed_goes_back_to_it_not_to_a_summary():
    # e.g. a question added after the person had started: the setup asks it before it ends.
    answers = {i: ["x"] for i in IDS if i not in ("fields", "priorities")}
    after = survey_view(answers | {"priorities": ["pay"]}, at="fields")
    shown = run_survey(
        {"/api/onboarding": survey_view(answers, at="priorities"), "/api/onboarding/answer": after},
        ["submit"],
    )
    assert shown["question"] == question("fields")


def test_the_setup_screens_never_mention_the_jobs_tab():
    answers = {i: ["x"] for i in IDS if i != "priorities"}
    pulling = pull_view(("Anthropic", "running", None))
    views = {"*": survey_view(answers, at="priorities"), "/api/onboarding/pull": pulling}
    shown = run_survey(views, [], fake_timers=True)
    assert "Pulling jobs" in shown["text"]
    assert "Jobs tab" not in shown["text"] and "Go to Jobs" not in shown["text"]


PULL = "/api/onboarding/pull"


def test_the_priorities_question_starts_the_pull_while_setting_up():
    answers = {i: ["x"] for i in IDS if i != "priorities"}
    shown = run_survey({"*": survey_view(answers, at="priorities"), PULL: IDLE_PULL}, [])
    assert PULL in [p["path"] for p in shown["posted"]]


@pytest.mark.parametrize("label", ["Priorities", "Work authorization", "Causes", "Anything else"])
@pytest.mark.parametrize("actions", [[], ["submit"]])
def test_editing_eligibility_or_priorities_on_the_profile_never_pulls_again(label, actions):
    shown = run_survey(DONE, [f"click:Edit {label}", *actions])
    assert PULL not in [p["path"] for p in shown["posted"]]


def test_priorities_never_answered_still_start_the_pull_from_the_profile():
    answers = {k: v for k, v in ALL_ANSWERED.items() if k != "priorities"}
    view = survey_view(answers, at=None)
    shown = run_survey({"*": view, PULL: IDLE_PULL}, ["click:Answer Priorities"])
    assert PULL in [p["path"] for p in shown["posted"]]


def test_a_finished_profile_with_no_pull_points_at_the_companies_tab():
    shown = run_survey(DONE, [])
    assert "while you rank your priorities" not in shown["text"]
    assert "scan them from the Companies tab" in shown["text"]


# --- the job pull feeding the Jobs tab as each company finishes ---


def pull_view(*companies: tuple[str, str, int | None], running: bool = True) -> dict:
    return {
        "state": "running" if running else "done",
        "companies": [
            {"name": n, "state": state, "jobs": jobs, "source": None, "message": ""}
            for n, state, jobs in companies
        ],
    }


PULLING = [
    pull_view(("Anthropic", "running", None), ("OpenAI", "queued", None)),
    pull_view(("Anthropic", "done", 2), ("OpenAI", "running", None)),
    pull_view(("Anthropic", "done", 2), ("OpenAI", "running", None)),
    pull_view(("Anthropic", "done", 2), ("OpenAI", "done", 3), running=False),
]


def pulling(sequence: list[dict], actions: list[str]) -> dict:
    view = survey_view({i: ["x"] for i in IDS}, at=None, complete=True)
    views = {"*": view, "/api/onboarding/pull": {"sequence": sequence}}
    return run_survey(views, actions, fake_timers=True)


@pytest.mark.parametrize("polls, reloads", [(0, 0), (1, 1), (2, 1), (3, 2)])
def test_the_jobs_table_reloads_each_time_a_company_in_the_pull_adds_jobs(polls, reloads):
    # The summary shows the first snapshot; each poll after it that finds more jobs reloads.
    shown = pulling(PULLING, ["wait"] * polls)
    assert shown["reloads"] == reloads


def test_a_company_that_adds_no_jobs_leaves_the_jobs_table_alone():
    sequence = [
        pull_view(("Suno", "running", None)),
        pull_view(("Suno", "done", 0), running=False),
    ]
    shown = pulling(sequence, ["wait", "wait"])
    assert shown["reloads"] == 0


def test_jobs_the_pull_already_found_before_the_page_opened_are_not_reloaded_again():
    # The Jobs tab loads them itself when the page opens.
    sequence = [pull_view(("Anthropic", "done", 4), ("OpenAI", "running", None))]
    shown = pulling(sequence, ["wait", "wait"])
    assert shown["reloads"] == 0


def test_the_pull_keeps_filling_the_jobs_table_after_its_panel_leaves_the_screen():
    # Started on the priorities question while setting up; Back leaves its panel behind.
    view = survey_view({i: ["x"] for i in IDS if i != "priorities"}, at="priorities")
    views = {"*": view, "/api/onboarding/pull": {"sequence": PULLING[:2]}}
    shown = run_survey(views, ["click:Back", "wait"], fake_timers=True)
    assert shown["question"] == question(IDS[-2])  # no pull panel on this screen
    assert shown["reloads"] == 1


@pytest.mark.parametrize(
    "polls, progress",
    [
        (0, {"done": 0, "total": 2, "jobs": 0}),
        (1, {"done": 1, "total": 2, "jobs": 2}),
        (3, None),  # the pull is over: the Jobs tab's progress line goes
    ],
)
def test_the_jobs_tab_is_told_how_far_the_pull_has_got(polls, progress):
    shown = pulling(PULLING, ["wait"] * polls)
    assert shown["progress"][-1] == progress


def test_a_pull_that_could_not_start_shows_no_progress_on_the_jobs_tab():
    shown = pulling([{"state": "error", "error": "no companies", "companies": []}], [])
    assert shown["progress"] == [None]


def test_an_idle_pull_shows_no_progress_on_the_jobs_tab():
    shown = pulling([{"state": "idle"}], [])
    assert shown["progress"] == [None]


# --- the commute tiers drafted around the home ---

BASICS = {"name": "Ada Lovelace", "email": "ada@example.com", "city": "Boston", "state": "MA"}


def commute(state: str, **extra) -> dict:
    return {"state": state, "home": "Boston, MA", "sizes": {}, "error": ""} | extra


def test_the_basics_screen_says_a_commute_draft_failed_and_try_again_redrafts_it():
    shown = run_survey(
        {
            "*": survey_view({"personal": BASICS}, at="personal"),
            "/api/onboarding/commute": commute("failed", error="no AI here can browse the web"),
            "POST /api/onboarding/commute": commute("ready", sizes={"A": 4, "B": 1, "C": 0}),
        },
        [],
    )
    assert shown["question"] == question("personal")
    assert (
        "Couldn't draft commute tiers around Boston, MA: no AI here can browse the web"
        in (shown["text"])
    )
    assert "only Boston, MA counts as nearby" in shown["text"]
    shown = run_survey(
        {
            "*": survey_view({"personal": BASICS}, at="personal"),
            "/api/onboarding/commute": commute("failed", error="no AI here can browse the web"),
            "POST /api/onboarding/commute": commute("ready", sizes={"A": 4, "B": 1, "C": 0}),
        },
        ["click:Try again"],
    )
    posts = [c for c in shown["calls"] if c["method"] == "POST"]
    assert posts == [{"path": "/api/onboarding/commute", "method": "POST"}]  # no answer saved
    assert "Couldn't draft" not in shown["text"]
    assert "tier A: 4 places, tier B: 1 place, tier C: none" in shown["text"]


def test_the_summary_says_the_commute_tiers_are_ready_with_their_sizes():
    answers = {i: ["x"] for i in IDS} | {"personal": BASICS}
    shown = run_survey(
        {
            "*": survey_view(answers, at=None),
            "/api/onboarding/pull": IDLE_PULL,
            "/api/onboarding/commute": commute("ready", sizes={"A": 1, "B": 2}),
        },
        [],
    )
    assert (
        "Commute tiers around Boston, MA are ready: tier A: 1 place, tier B: 2 places"
        in (shown["text"])
    )


def test_the_summary_says_commute_tiers_are_being_drafted():
    answers = {i: ["x"] for i in IDS} | {"personal": BASICS}
    shown = run_survey(
        {
            "*": survey_view(answers, at=None),
            "/api/onboarding/pull": IDLE_PULL,
            "/api/onboarding/commute": commute("drafting"),
        },
        [],
        fake_timers=True,  # the page's next commute poll is 3 s off: don't wait for it to end
    )
    assert "Drafting commute tiers around Boston, MA" in shown["text"]
    assert "Try again" not in shown["text"]


def test_no_commute_status_shows_before_there_is_a_home():
    shown = run_survey(
        {"*": survey_view({}, at="personal"), "/api/onboarding/commute": commute("none", home="")},
        [],
    )
    assert "ommute tiers" not in shown["text"]


# --- work that changes the ranking after the answer was saved ---

COMMUTE = "/api/onboarding/commute"
MISSIONS = "/api/onboarding/missions"
READY = commute("ready", sizes={"A": 4})


def asked(shown: dict, path: str) -> int:
    return [c["path"] for c in shown["calls"]].count(path)


def drafting_tiers(*sequence: dict, actions: list[str]) -> dict:
    views = DONE | {COMMUTE: {"sequence": list(sequence)}}
    return run_survey(views, actions, fake_timers=True, connected=True)


def test_the_jobs_table_reloads_once_when_the_commute_tiers_are_drafted():
    drafts = [commute("drafting"), commute("drafting"), READY]
    assert drafting_tiers(*drafts, actions=["wait"])["reloads"] == 0  # still drafting
    shown = drafting_tiers(*drafts, actions=["wait"] * 5)
    assert shown["reloads"] == 1
    assert asked(shown, COMMUTE) == 3  # nothing left to wait for: no more polls


def test_tiers_drafted_before_the_page_opened_are_neither_reloaded_nor_polled():
    shown = drafting_tiers(READY, actions=["wait"] * 3)
    assert (shown["reloads"], asked(shown, COMMUTE)) == (0, 1)


def test_a_failed_commute_draft_ends_the_polling_without_a_reload():
    failed = commute("failed", error="over quota")
    shown = drafting_tiers(commute("drafting"), failed, actions=["wait"] * 3)
    assert (shown["reloads"], asked(shown, COMMUTE)) == (0, 2)
    assert "over quota" in shown["text"]


def test_a_failed_redraft_says_why_and_that_the_earlier_tiers_are_used_without_a_reload():
    kept = READY | {"error": "over quota"}
    views = DONE | {
        COMMUTE: {"sequence": [READY, kept]},
        f"POST {COMMUTE}": commute("drafting", sizes={"A": 4}),
    }
    run = {"fake_timers": True, "connected": True}
    shown = run_survey(views, ["click:Draft again"], **run)
    assert "Until they're ready, the earlier tiers are still used" in shown["text"]
    shown = run_survey(views, ["click:Draft again", "wait", "wait"], **run)
    assert "Couldn't draft commute tiers around Boston, MA again: over quota" in shown["text"]
    assert "The earlier tiers are still used: tier A: 4 places." in shown["text"]
    assert "counts as nearby" not in shown["text"]
    assert shown["reloads"] == 0


def test_a_redraft_that_works_reloads_the_jobs():
    views = DONE | {
        COMMUTE: {"sequence": [READY | {"error": "over quota"}, READY]},
        f"POST {COMMUTE}": commute("drafting", sizes={"A": 4}),
    }
    shown = run_survey(views, ["click:Try again", "wait"], fake_timers=True, connected=True)
    assert shown["reloads"] == 1
    assert "over quota" not in shown["text"]


def test_a_redraft_the_server_refuses_leaves_the_earlier_tiers_shown():
    views = DONE | {COMMUTE: READY, f"POST {COMMUTE}": {"fails": "sign in again"}}
    shown = run_survey(views, ["click:Draft again"], fake_timers=True, connected=True)
    assert "again: sign in again" in shown["text"]
    assert "The earlier tiers are still used: tier A: 4 places." in shown["text"]
    assert shown["reloads"] == 0


def test_a_commute_draft_is_followed_after_its_screen_is_left():
    before = {i: ["x"] for i in IDS[: IDS.index("personal")]} | {"personal": BASICS}
    views = {
        "*": survey_view(before, at="personal"),
        COMMUTE: {"sequence": [commute("drafting"), READY]},
    }
    shown = run_survey(views, ["submit", "wait", "wait"], fake_timers=True, connected=True)
    assert shown["question"] != question("personal")
    assert (shown["reloads"], asked(shown, COMMUTE)) == (1, 2)


def test_a_late_answer_about_the_old_home_does_not_end_the_wait_for_the_new_one():
    denver = {"home": "Denver, CO"}
    shown = drafting_tiers(
        commute("drafting"),
        {"held": commute("failed", error="too slow")},  # asked before the new home was saved
        commute("drafting", **denver),
        commute("ready", **denver),
        actions=["wait", *SAVE_TITLES, "release", "wait"],
    )
    assert "too slow" not in shown["text"]
    assert shown["reloads"] == 2  # the save's own, and the new home's tiers


SAVE_CAUSES = ["click:Edit Causes", "submit"]


def rating(state: str, rated: int = 0) -> dict:
    return {"mission_rating": {"state": state, "rated": rated}}


def saving_causes(*sequence: dict, actions: list[str]) -> dict:
    views = DONE | {
        "POST /api/onboarding/answer": DONE["*"] | rating("running"),
        MISSIONS: {"sequence": list(sequence)},
    }
    return run_survey(views, [*SAVE_CAUSES, *actions], fake_timers=True, connected=True)


def test_the_jobs_table_reloads_once_when_the_jobs_are_rated_against_new_causes():
    ratings = [rating("running"), rating("done", 3)]
    assert saving_causes(*ratings, actions=["wait"])["reloads"] == 1  # the save's own reload
    shown = saving_causes(*ratings, actions=["wait"] * 4)
    assert (shown["reloads"], asked(shown, MISSIONS)) == (2, 2)


@pytest.mark.parametrize("ended", [rating("failed"), rating("done", 0), rating("idle")])
def test_a_rating_that_changed_nothing_ends_the_polling_without_a_reload(ended):
    shown = saving_causes(ended, actions=["wait"] * 3)
    assert (shown["reloads"], asked(shown, MISSIONS)) == (1, 1)


def test_a_rating_still_running_when_the_page_opens_is_followed_to_its_end():
    views = DONE | {"/api/onboarding": DONE["*"] | rating("running"), MISSIONS: rating("done", 1)}
    shown = run_survey(views, ["wait", "wait"], fake_timers=True)
    assert (shown["reloads"], asked(shown, MISSIONS)) == (1, 1)


def test_ratings_are_not_polled_when_none_is_running():
    views = DONE | {"/api/onboarding": DONE["*"] | rating("done", 2)}
    shown = run_survey(views, ["wait", "wait"], fake_timers=True)
    assert (shown["reloads"], asked(shown, MISSIONS)) == (0, 0)


def test_a_late_rating_answer_does_not_end_the_wait_for_newer_causes():
    shown = saving_causes(
        {"held": rating("failed")},
        rating("done", 2),
        actions=["wait", *SAVE_CAUSES, "release", "wait"],
    )
    assert shown["reloads"] == 3  # each save's own, and the newer causes' ratings


TYPE_LABELS = dict(onboarding.COMPANY_TYPES)
TYPE_ORDER = [value for value, _ in onboarding.COMPANY_TYPES]
BEFORE_TYPES = {i: ["x"] for i in IDS[: IDS.index("company_types")]}


def sent_answer(shown: dict) -> dict:
    (call,) = [c for c in shown["posted"] if c["path"] == "/api/onboarding/answer"]
    return call["body"]


def test_a_company_type_switched_off_is_left_out_of_the_answer():
    off = f"Not interested in {TYPE_LABELS['public']}"
    shown = run_survey(
        {"*": survey_view(BEFORE_TYPES, at="company_types")}, [f"click:{off}", "submit"]
    )
    assert shown["error"] == ""
    assert sent_answer(shown) == {
        "step": "company_types",
        "value": [t for t in TYPE_ORDER if t != "public"],
    }


def test_the_last_company_type_left_on_cant_be_switched_off():
    answers = BEFORE_TYPES | {"company_types": ["startup"]}  # the others were switched off
    shown = run_survey({"*": survey_view(answers, at="company_types")}, [])
    toggles = {b["label"]: b["disabled"] for b in shown["buttons"]}
    assert toggles[f"Not interested in {TYPE_LABELS['startup']}"] is True
    assert toggles[f"Include {TYPE_LABELS['large']}"] is False


def test_a_switched_off_company_type_can_be_switched_back_on():
    answers = BEFORE_TYPES | {"company_types": ["startup", "large"]}
    back_on = f"Include {TYPE_LABELS['public']}"
    shown = run_survey(
        {"*": survey_view(answers, at="company_types")}, [f"click:{back_on}", "submit"]
    )
    assert sent_answer(shown)["value"] == ["startup", "large", "public"]


def test_an_older_full_company_type_ranking_shows_every_type_on():
    answers = BEFORE_TYPES | {"company_types": TYPE_ORDER[::-1]}
    shown = run_survey({"*": survey_view(answers, at="company_types")}, ["submit"])
    assert not any(b["label"].startswith("Include ") for b in shown["buttons"])
    assert sent_answer(shown)["value"] == TYPE_ORDER[::-1]


def test_priorities_have_no_not_interested_switch():
    answers = {i: ["x"] for i in IDS[: IDS.index("priorities")]}
    shown = run_survey(
        {"*": survey_view(answers, at="priorities"), "/api/onboarding/pull": IDLE_PULL}, []
    )
    assert any(b["label"].startswith("Move ") for b in shown["buttons"])
    assert not any(b["label"].startswith("Not interested") for b in shown["buttons"])


BEFORE_COMPANIES = {i: ["x"] for i in IDS[: IDS.index("companies")]}


def company(n: int, selected: bool = True, custom: bool = False) -> dict:
    return {"name": f"Co{n}", "why": "", "type": "", "careers": "", "selected": selected,
            "custom": custom}  # fmt: skip


def companies_view(suggested: int, answer: list[dict] | None = None) -> dict:
    view = survey_view(
        BEFORE_COMPANIES | ({"companies": answer} if answer is not None else {}), at="companies"
    )
    drafted = [{k: v for k, v in company(n).items() if k in ("name", "why", "type", "careers")}
               for n in range(suggested)]  # fmt: skip
    view["suggested"] = {"basis": {}, "companies": drafted}
    return view


def test_the_company_slider_starts_at_how_many_suggestions_are_ticked():
    answer = [company(n, selected=n < 4) for n in range(10)]
    shown = run_survey({"*": companies_view(10, answer)}, [])
    assert shown["sliders"] == [{"label": "Companies to search", "value": 4, "min": 0, "max": 10}]
    assert "Companies to search: 4" in shown["text"].replace(" | ", "")


def test_the_company_slider_ticks_the_top_suggestions_and_keeps_your_own():
    answer = [company(n, selected=n % 2 == 0) for n in range(10)]
    answer.append(company(99, selected=True, custom=True))
    shown = run_survey({"*": companies_view(10, answer)}, ["slide:3", "submit"])
    sent = sent_answer(shown)["value"]
    assert [c["name"] for c in sent if c["selected"]] == ["Co0", "Co1", "Co2", "Co99"]
    assert len(sent) == 11


def test_the_company_list_is_alphabetical_and_the_slider_still_ticks_the_best_matches():
    ranked = ["Zeta", "acme", "Globex", "Beta"]  # the AI's best match first
    answer = [company(n) | {"name": name} for n, name in enumerate(ranked)]
    answer.append(company(9, custom=True) | {"name": "Delta"})
    view = {"*": companies_view(4, answer)}
    shown = run_survey(view, ["slide:2"])
    order = sorted([*ranked, "Delta"], key=shown["text"].index)
    assert order == ["acme", "Beta", "Delta", "Globex", "Zeta"]
    sent = sent_answer(run_survey(view, ["slide:2", "submit"]))["value"]
    assert [c["name"] for c in sent] == [*ranked, "Delta"]  # saved best first, for the slider
    assert {c["name"] for c in sent if c["selected"]} == {"Zeta", "acme", "Delta"}


def test_a_list_shorter_than_asked_for_says_so():
    short = run_survey({"*": counted_view(42, count=50, drafted_for=50)}, [])
    assert "found 42 of the 50 companies you asked for" in short["text"]
    full = run_survey({"*": counted_view(50, count=50, drafted_for=50)}, [])
    assert "you asked for" not in full["text"]


def test_the_company_slider_stops_at_100():
    shown = run_survey({"*": companies_view(120)}, [])
    (slider,) = shown["sliders"]
    assert slider["max"] == 100
    assert slider["value"] == 100


def test_the_company_slider_follows_a_ticked_box():
    answer = [company(n) for n in range(10)]
    shown = run_survey({"*": companies_view(10, answer)}, ["toggle:2", "toggle:5"])
    assert shown["sliders"][0]["value"] == 8
    assert "8 of 10 selected" in shown["text"]


def test_there_is_no_company_slider_without_suggestions():
    answer = [company(n, custom=True) for n in range(3)]
    view = companies_view(0, answer)
    view["suggested"] = None
    shown = run_survey({"*": view}, [])
    assert shown["sliders"] == []


BASIS = {"fields": ["x"], "titles": ["x"], "company_types": [], "home": "", "count": 100}


def counted_view(suggested: int, count: int = 100, drafted_for: int = 100) -> dict:
    """The Companies screen with count chosen now and the list drafted for drafted_for."""
    view = companies_view(suggested)
    view["basis"] = BASIS | {"count": count}
    if view["suggested"]["companies"]:
        view["suggested"]["basis"] = BASIS | {"count": drafted_for}
    else:
        view["suggested"] = None
    return view


def suggested_job(n: int, count: int) -> dict:
    view = companies_view(n)
    return {"state": "done", "error": "", "suggested": view["suggested"] | {
        "basis": BASIS | {"count": count}}}  # fmt: skip


def posts_to(shown: dict, path: str) -> list:
    return [p["body"] for p in shown["posted"] if p["path"] == path]


def test_the_first_visit_asks_how_many_companies_before_suggesting():
    shown = run_survey({"*": counted_view(0)}, [])
    assert shown["numbers"] == [{"label": "Companies to suggest", "value": 100, "min": 1,
                                 "max": 100}]  # fmt: skip
    assert posts_to(shown, "/api/onboarding/companies") == []  # nothing asked of the AI yet
    assert "Suggest companies" in shown["text"]


def test_suggesting_asks_the_ai_for_the_number_chosen():
    views = {"*": counted_view(0), "POST /api/onboarding/companies": suggested_job(20, 20)}
    shown = run_survey(
        views, ["set:survey-suggest-count=20", "click:Suggest companies"], connected=True
    )
    assert posts_to(shown, "/api/onboarding/company-count") == [{"count": 20}]  # kept on reload
    assert posts_to(shown, "/api/onboarding/companies") == [{"count": 20}]
    assert "20 of 20 selected" in shown["text"]
    assert shown["sliders"][0]["max"] == 20  # the slider still ticks the top of the list


def test_a_number_past_100_or_below_1_stops_at_the_edge():
    views = {"*": counted_view(0), "POST /api/onboarding/companies": suggested_job(3, 1)}
    shown = run_survey(views, ["set:survey-suggest-count=250", "set:survey-suggest-count=0",
                               "click:Suggest companies"])  # fmt: skip
    assert posts_to(shown, "/api/onboarding/company-count") == [{"count": 1}]  # 100: no change
    assert posts_to(shown, "/api/onboarding/companies") == [{"count": 1}]


def test_the_saved_number_is_shown_and_used_again():
    view = counted_view(30, count=30, drafted_for=30)
    shown = run_survey({"*": view}, [])
    assert shown["numbers"][0]["value"] == 30
    assert "changed since" not in shown["text"]
    shown = run_survey({"*": view}, ["click:Suggest again"])
    assert posts_to(shown, "/api/onboarding/companies") == [{"count": 30}]


def test_changing_the_number_marks_the_list_stale():
    view = counted_view(10)
    assert "changed since" not in run_survey({"*": view}, [])["text"]
    shown = run_survey({"*": view}, ["set:survey-suggest-count=40"])
    assert "number of companies changed since these were suggested" in shown["text"]
    assert run_survey({"*": counted_view(10, count=40)}, [])["text"].count("changed since") == 1


def test_coming_back_to_a_suggestion_still_running_picks_it_up():
    views = {"*": counted_view(0), "/api/onboarding/companies": {"state": "running", "error": "",
                                                                 "suggested": None}}  # fmt: skip
    shown = run_survey(views, [], fake_timers=True)
    assert "Asking an AI for about 100 companies" in shown["text"]
    assert posts_to(shown, "/api/onboarding/companies") == []  # followed, not started again


# --- the job titles: picked, then put in priority order ---

BEFORE_TITLES = {"personal": {"name": "Ada"}, "education": {}, "fields": ["AI / Machine Learning"]}
TITLE_PICKS = ["Machine Learning Engineer", "AI Engineer", "Research Scientist"]


def test_picked_titles_are_listed_in_priority_order_with_move_buttons():
    answers = BEFORE_TITLES | {"titles": TITLE_PICKS}
    shown = run_survey({"*": survey_view(answers, at="titles")}, [])
    moves = {b["label"]: b["disabled"] for b in shown["buttons"]}
    assert moves["Move Machine Learning Engineer up"] is True  # already first
    assert moves["Move Research Scientist down"] is True  # already last
    assert moves["Move AI Engineer up"] is False
    assert "Your order" in shown["text"]


def test_moving_a_title_up_saves_the_new_priority_order():
    answers = BEFORE_TITLES | {"titles": TITLE_PICKS}
    shown = run_survey(
        {"*": survey_view(answers, at="titles")}, ["click:Move Research Scientist up", "submit"]
    )
    assert sent_answer(shown) == {
        "step": "titles",
        "value": ["Machine Learning Engineer", "Research Scientist", "AI Engineer"],
    }


def test_a_newly_picked_title_joins_the_order_last_and_an_unpicked_one_leaves_it():
    answers = BEFORE_TITLES | {"titles": TITLE_PICKS}
    view = {"*": survey_view(answers, at="titles")}
    picks = ["click:AI Engineer", "click:Applied Scientist"]
    labels = [b["label"] for b in run_survey(view, picks)["buttons"]]
    assert "Move Applied Scientist down" in labels and "Move AI Engineer down" not in labels
    assert sent_answer(run_survey(view, [*picks, "submit"]))["value"] == [
        "Machine Learning Engineer", "Research Scientist", "Applied Scientist",
    ]  # fmt: skip


def test_an_older_priorities_answer_keeps_its_order_and_adds_a_newer_one_last():
    older = [p for p, _ in onboarding.PRIORITIES if p != "fit"][::-1]
    answers = {i: ["x"] for i in IDS[: IDS.index("priorities")]} | {"priorities": older}
    shown = run_survey(
        {"*": survey_view(answers, at="priorities"), "/api/onboarding/pull": IDLE_PULL},
        ["submit"],
    )
    assert sent_answer(shown) == {"step": "priorities", "value": [*older, "fit"]}


def test_an_older_priorities_answer_adds_company_size_then_fit_last():
    older = [p for p, _ in onboarding.PRIORITIES if p not in ("size", "fit")]
    answers = {i: ["x"] for i in IDS[: IDS.index("priorities")]} | {"priorities": older}
    shown = run_survey(
        {"*": survey_view(answers, at="priorities"), "/api/onboarding/pull": IDLE_PULL},
        ["submit"],
    )
    assert sent_answer(shown) == {"step": "priorities", "value": [*older, "size", "fit"]}


# --- experiences: a title, a description, and links and files that show it ---

BEFORE_EXPERIENCES = {i: ["x"] for i in IDS[: IDS.index("experiences")]}
ATTACHED = {"name": "My CV.docx", "file": "attachment-" + "a" * 32 + ".docx", "size": 1000}


def experiences(actions: list[str], answer=None) -> dict:
    answers = BEFORE_EXPERIENCES | ({"experiences": answer} if answer is not None else {})
    view = survey_view(answers, at="experiences")
    return run_survey({"*": view, "/api/onboarding/attachments": ATTACHED}, actions)


def labels(shown: dict) -> set[str]:
    return {b["label"] for b in shown["buttons"]}


def test_experiences_start_with_one_and_more_can_be_added():
    shown = experiences([])
    assert shown["question"] == question("experiences")
    assert "Experience 1" in shown["text"] and "Experience 2" not in shown["text"]
    assert "Remove experience 1" not in labels(shown)  # the only one stays
    shown = experiences(["click:Add another experience"])
    assert "Experience 2" in shown["text"]
    assert {"Remove experience 1", "Remove experience 2"} <= labels(shown)


def test_an_experience_is_saved_with_its_title_description_and_links():
    shown = experiences([
        "set:exp-0-title=ML intern",
        "set:exp-0-description=Built a grasp classifier.",
        "set:exp-0-link=https://github.com/ada/grasp",
        "click:Add link to experience 1",
        "submit",
    ])  # fmt: skip
    assert sent_answer(shown) == {"step": "experiences", "value": [
        {"title": "ML intern", "description": "Built a grasp classifier.",
         "links": ["https://github.com/ada/grasp"], "files": []}]}  # fmt: skip


FILLED = ["set:exp-0-title=ML intern", "set:exp-0-description=Built it."]
DATED = {"title": "ML intern", "description": "Built it.", "links": [], "files": [],
         "company": "Acme Robotics", "start": "2024-06", "end": "2025-01"}  # fmt: skip


def test_an_experience_is_saved_with_its_company_and_dates():
    shown = experiences([
        *FILLED, "set:exp-0-company= Acme Robotics ",
        "set:exp-0-start-month=06", "set:exp-0-start-year=2024",
        "set:exp-0-end-month=01", "set:exp-0-end-year=2025", "submit",
    ])  # fmt: skip
    assert sent_answer(shown)["value"] == [DATED]


def test_an_experience_still_going_on_ends_at_present():
    shown = experiences([
        *FILLED, "set:exp-0-start-year=2024", "set:exp-0-end-year=2025",
        "check:exp-0-present", "submit",
    ])  # fmt: skip
    (sent,) = sent_answer(shown)["value"]
    assert (sent["start"], sent["end"]) == ("2024", "present")
    ticks = ["set:exp-0-end-year=2025", "check:exp-0-present"]
    assert experiences(ticks)["inputs"]["exp-0-end-year"] == ""  # no end date beside Present
    unticked = experiences([*ticks, "check:exp-0-present"])
    assert unticked["inputs"]["exp-0-end-year"] == "2025"  # what was typed comes back


def test_a_saved_company_and_dates_are_shown_again_and_kept():
    current = DATED | {"start": "2024", "end": "present"}
    assert sent_answer(experiences(["submit"], [DATED, current]))["value"] == [DATED, current]
    shown = experiences(["check:exp-0-present", "submit"], [current])  # no longer there
    assert "end" not in sent_answer(shown)["value"][0]
    shown = experiences([], [DATED])
    assert shown["inputs"]["exp-0-company"] == "Acme Robotics"
    assert shown["inputs"]["exp-0-start-year"] == "2024"


def test_a_month_without_its_year_is_sent_for_the_server_to_refuse():
    shown = experiences([*FILLED, "set:exp-0-start-month=06", "submit"])
    assert sent_answer(shown)["value"][0]["start"] == "-06"  # never dropped unsaid


def test_a_card_with_only_a_company_is_not_left_out_as_empty():
    shown = experiences(["set:exp-0-company=Acme", "submit"])
    assert not [p for p in shown["posted"] if p["path"] == "/api/onboarding/answer"]


@pytest.mark.parametrize(
    ("given", "said"),
    [
        ({}, "Acme Robotics · Jun 2024 to Jan 2025"),
        ({"end": "present"}, "Acme Robotics · Jun 2024 to Present"),
        ({"company": None, "end": None}, "From Jun 2024"),
        ({"company": None, "start": None}, "Until Jan 2025"),
        ({"end": "2024-06"}, "Acme Robotics · Jun 2024"),
        ({"start": None, "end": None}, "Acme Robotics"),
    ],
)
def test_the_summary_shows_an_experiences_company_and_dates(given, said):
    job = {k: v for k, v in (DATED | given).items() if v is not None}
    shown = summary_of(ALL_ANSWERED | {"experiences": [job]})["summaryParts"]["Experiences"]
    assert said in shown


def test_an_experience_needs_a_title_and_a_description_before_next():
    shown = experiences(["set:exp-0-title=ML intern", "submit"])
    assert not [p for p in shown["posted"] if p["path"] == "/api/onboarding/answer"]


def references(actions: list[str], answer=None) -> dict:
    answers = {i: ["x"] for i in IDS[: IDS.index("references")]}
    answers |= {"references": answer} if answer is not None else {}
    return run_survey({"*": survey_view(answers, at="references")}, actions)


REFERENCE = ["set:ref-0-name= Dana Reyes ", "set:ref-0-relation=Former manager"]


def test_references_are_saved_with_what_was_given_and_more_can_be_added():
    shown = references([
        *REFERENCE, "set:ref-0-email=dana@example.com", "set:ref-0-closeness=very_well",
        "set:ref-0-notes=Led my team.", "click:Add another reference",
        "set:ref-1-name=Lee Park", "set:ref-1-relation=Professor", "set:ref-1-phone=555-0101",
        "submit",
    ])  # fmt: skip
    assert sent_answer(shown) == {"step": "references", "value": [
        {"name": "Dana Reyes", "relation": "Former manager", "email": "dana@example.com",
         "closeness": "very_well", "notes": "Led my team."},
        {"name": "Lee Park", "relation": "Professor", "phone": "555-0101"}]}  # fmt: skip


def test_an_empty_references_card_is_none_and_one_nobody_can_reach_is_not_sent():
    assert sent_answer(references(["submit"]))["value"] == []
    shown = references([*REFERENCE, "submit"])
    assert not [p for p in shown["posted"] if p["path"] == "/api/onboarding/answer"]


def test_saved_references_are_shown_again_and_in_the_summary():
    saved = [{"name": "Dana Reyes", "relation": "Former manager", "closeness": "well",
              "email": "dana@example.com"}]  # fmt: skip
    assert sent_answer(references(["submit"], saved))["value"] == [
        {"name": "Dana Reyes", "relation": "Former manager", "email": "dana@example.com",
         "closeness": "well"}]  # fmt: skip
    assert "Dana Reyes" in summary_of(ALL_ANSWERED)["summaryParts"]["References"]


def test_a_link_that_isnt_a_web_link_is_not_added():
    shown = experiences(["set:exp-0-link=github.com/ada", "click:Add link to experience 1"])
    assert "Start the link with https://" in shown["text"]
    assert "Remove link github.com/ada" not in labels(shown)


def test_a_file_attached_to_an_experience_is_uploaded_and_saved_with_it():
    shown = experiences([
        "upload",
        "set:exp-0-title=ML intern",
        "set:exp-0-description=Built it.",
        "submit",
    ])  # fmt: skip
    assert "/api/onboarding/attachments" in [p["path"] for p in shown["posted"]]
    assert sent_answer(shown)["value"][0]["files"] == [ATTACHED]


def test_a_saved_experience_is_shown_again_and_its_parts_can_be_removed():
    saved = [{"title": "ML intern", "description": "Built it.",
              "links": ["https://github.com/ada/grasp"], "files": [ATTACHED]},
             {"title": "Robotics club", "description": "Led it.",
              "links": [], "files": []}]  # fmt: skip
    shown = experiences(
        ["click:Remove link https://github.com/ada/grasp", "click:Remove file My CV.docx",
         "click:Remove experience 2", "submit"],
        saved,
    )  # fmt: skip
    assert sent_answer(shown)["value"] == [
        {"title": "ML intern", "description": "Built it.", "links": [], "files": []}
    ]


TRADE = {"title": "Site estimator", "description": "Priced framing jobs.", "links": [], "files": []}


def test_a_saved_skill_with_a_comma_stays_one_skill_when_only_the_description_is_edited():
    saved = [{**TRADE, "skills": ["Planning, scheduling and estimating", "Blueprint reading"]}]
    shown = experiences(
        ["set:exp-0-description=Priced and scheduled framing jobs.", "submit"], saved
    )
    assert sent_answer(shown)["value"] == [
        {**TRADE, "description": "Priced and scheduled framing jobs.",
         "skills": ["Planning, scheduling and estimating", "Blueprint reading"]}
    ]  # fmt: skip
    shown = experiences([], saved)  # reopened, it is listed as the one skill it is
    assert "Remove skill Planning, scheduling and estimating" in labels(shown)
    assert "Remove skill Planning" not in labels(shown)


def test_skills_typed_in_are_split_at_commas_added_and_removed_one_by_one():
    shown = experiences([
        "set:exp-0-title=Site estimator",
        "set:exp-0-description=Priced framing jobs.",
        "set:exp-0-skills=Welding, Blueprint reading, welding",
        "click:Add skill to experience 1",
        "click:Remove skill Welding",
        "submit",
    ])  # fmt: skip
    assert sent_answer(shown)["value"] == [{**TRADE, "skills": ["Blueprint reading"]}]


def test_a_skill_typed_but_not_added_is_still_saved_with_the_experience():
    saved = [{**TRADE, "skills": ["Estimating"]}]
    shown = experiences(["set:exp-0-skills=Conduit bending", "submit"], saved)
    assert sent_answer(shown)["value"][0]["skills"] == ["Estimating", "Conduit bending"]


def test_a_link_typed_but_not_added_is_still_saved_with_the_experience():
    saved = [{**TRADE, "links": ["https://ada.example.com"]}]
    link = "https://github.com/ada/grasp"
    shown = experiences([f"set:exp-0-link={link}", "submit"], saved)
    assert sent_answer(shown)["value"] == [{**TRADE, "links": ["https://ada.example.com", link]}]
    again = experiences(["set:exp-0-link=https://ADA.example.com", "submit"], saved)
    assert sent_answer(again)["value"] == saved  # there already: not saved twice


@pytest.mark.parametrize("saved", [[TRADE], None])
def test_a_bad_link_typed_but_not_added_stops_next_with_its_error_and_stays(saved):
    shown = experiences(["set:exp-0-link=github.com/ada", "submit"], saved)
    assert not posts_to(shown, "/api/onboarding/answer")
    assert "Start the link with https://" in shown["text"]
    assert shown["inputs"]["exp-0-link"] == "github.com/ada"


def test_a_link_typed_on_an_untouched_card_is_not_dropped_as_an_empty_card():
    link = "set:exp-1-link=https://github.com/ada"
    shown = experiences(["click:Add another experience", link, "submit"], [TRADE])
    assert not posts_to(shown, "/api/onboarding/answer")  # it still needs a title
    assert shown["inputs"]["exp-1-link"] == "https://github.com/ada"


def test_a_redraw_of_the_card_keeps_the_link_being_typed_and_its_error():
    typed = ["set:exp-0-link=github.com/ada", "set:exp-0-skills=Welding"]
    skill = "click:Add skill to experience 1"
    shown = experiences([*typed, skill], [TRADE])
    assert shown["inputs"]["exp-0-link"] == "github.com/ada"
    assert "Start the link with https://" not in shown["text"]  # not asked to add it yet
    shown = experiences([*typed, "click:Add link to experience 1", skill], [TRADE])
    assert shown["inputs"]["exp-0-link"] == "github.com/ada"
    assert "Start the link with https://" in shown["text"]
    added = ["set:exp-0-link=https://github.com/ada", "click:Add link to experience 1"]
    assert experiences(added, [TRADE])["inputs"]["exp-0-link"] == ""  # added: the box empties


@pytest.mark.parametrize("picked", [TITLE_PICKS, []])
def test_a_title_typed_but_not_added_is_saved_last_in_the_order(picked):
    view = {"*": survey_view(BEFORE_TITLES | {"titles": picked}, at="titles")}
    shown = run_survey(view, ["set:survey-custom=  Robot   Trainer ", "submit"])
    assert sent_answer(shown)["value"] == [*picked, "Robot Trainer"]


def test_a_typed_title_already_picked_is_saved_once():
    view = {"*": survey_view(BEFORE_TITLES | {"titles": TITLE_PICKS}, at="titles")}
    shown = run_survey(view, ["set:survey-custom=ai engineer", "submit"])
    assert sent_answer(shown)["value"] == TITLE_PICKS


def test_showing_more_titles_keeps_the_title_being_typed():
    view = {"*": survey_view(BEFORE_TITLES | {"titles": TITLE_PICKS}, at="titles")}
    shown = run_survey(view, ["set:survey-custom=Robot Trainer", "click:Show more titles"])
    assert shown["inputs"]["survey-custom"] == "Robot Trainer"


def test_a_company_typed_but_not_added_is_saved_as_the_persons_own():
    view = {"*": companies_view(0, [company(1)])}
    shown = run_survey(view, ["set:survey-company=Acme  Robotics", "submit"])
    assert sent_answer(shown)["value"] == [
        company(1), {"name": "Acme Robotics", "why": "", "selected": True, "custom": True},
    ]  # fmt: skip
    alone = run_survey({"*": counted_view(0)}, ["set:survey-company=Acme", "submit"])
    assert [c["name"] for c in sent_answer(alone)["value"]] == ["Acme"]


def test_a_typed_company_already_listed_is_ticked_not_listed_twice():
    view = {"*": companies_view(0, [company(1), company(2, selected=False)])}
    shown = run_survey(view, ["set:survey-company=co2", "submit"])
    assert sent_answer(shown)["value"] == [company(1), company(2)]


def test_a_companies_save_sends_the_list_as_it_was_shown_without_the_names_typed_in():
    listed = [company(1), company(2, selected=False), company(3)]
    typed = ["set:survey-company=Acme", "click:Add", "set:survey-company=co2"]
    shown = run_survey({"*": companies_view(0, listed)}, ["toggle:0", *typed, "submit"])
    sent = sent_answer(shown)
    assert [c["name"] for c in sent["value"] if c["selected"]] == ["Co2", "Co3", "Acme"]
    assert sent["base"] == [company(1), company(3)]  # as first shown: Co1 still ticked


def profile_with(*companies: dict) -> dict:
    return survey_view(ALL_ANSWERED | {"companies": list(companies)}, at=None, complete=True)


def test_editing_companies_starts_from_the_list_as_it_is_now():
    now = [company(2), company(3, custom=True)]
    views = {"sequence": [profile_with(company(1), company(2)), profile_with(*now)]}
    shown = run_survey(DONE | {"/api/onboarding": views}, ["click:Edit Companies", "submit"])
    assert sent_answer(shown) == {"step": "companies", "value": now, "base": now}


def test_companies_are_still_edited_when_the_list_cant_be_read_again():
    views = {"sequence": [profile_with(company(1)), {"fails": "restarting"}]}
    shown = run_survey(DONE | {"/api/onboarding": views}, ["click:Edit Companies", "submit"])
    assert sent_answer(shown)["base"] == [company(1)]


def test_opening_the_profile_again_shows_the_companies_as_they_are_now():
    views = {"sequence": [profile_with(company(1)), profile_with(company(2), company(3))]}
    shown = run_survey(DONE | {"/api/onboarding": views}, ["profile"])
    assert shown["summaryTags"]["Companies"] == ["Co2", "Co3"]


def test_opening_the_profile_again_leaves_an_answer_being_edited_alone():
    views = {"sequence": [profile_with(company(1)), profile_with(company(1)), profile_with()]}
    actions = ["click:Edit Companies", "set:survey-company=Acme", "profile"]
    shown = run_survey(DONE | {"/api/onboarding": views}, actions)
    assert shown["inputs"]["survey-company"] == "Acme"


def test_a_redraw_of_the_companies_keeps_the_name_being_typed():
    view = {"*": companies_view(0, [company(1)])}
    shown = run_survey(view, ["set:survey-company=Acme", "click:Select none"])
    assert shown["inputs"]["survey-company"] == "Acme"


def test_a_refused_save_shows_why_and_keeps_the_typed_company():
    refused = {"fails": "at most 300"}
    view = {"*": companies_view(0, [company(1)]), "/api/onboarding/answer": refused}
    shown = run_survey(view, ["set:survey-company=Acme", "submit"])
    assert shown["error"] == "Couldn't save this answer: at most 300"
    assert shown["inputs"]["survey-company"] == "Acme"


def test_removing_the_last_saved_skill_saves_the_experience_without_skills():
    saved = [{**TRADE, "skills": ["Estimating"]}]
    shown = experiences(["click:Remove skill Estimating", "submit"], saved)
    assert sent_answer(shown)["value"] == [TRADE]


def test_the_summary_shows_each_experience_with_its_links_and_files():
    shown = summary_of(ALL_ANSWERED)["summary"]["Experiences"]
    assert "ML intern, Acme Robotics" in shown and "Built a grasp model." in shown
    assert "github.com" in shown and "Poster.pdf" in shown


def test_the_style_guide_uploads_say_so():
    view = survey_view(BEFORE_EXPERIENCES | {"experiences": []}, at="resume")
    shown = run_survey({"*": view}, [])
    assert "style guide" in shown["text"].lower()


def _education_shown(fields: list[str], answer=None) -> dict:
    before = {i: ["x"] for i in IDS[: IDS.index("education")]}
    answers = before | {"fields": fields} | ({"education": answer} if answer else {})
    return run_survey({"*": survey_view(answers, at="education")}, [])


def _links_shown(fields: list[str], answer=None) -> dict:
    before = {i: ["x"] for i in IDS[: IDS.index("links")]}
    answers = before | {"fields": fields} | ({"links": answer} if answer else {})
    return run_survey({"*": survey_view(answers, at="links")}, [])


def test_an_electrician_sees_license_and_apprenticeship_fields_but_no_portfolio():
    edu = _education_shown(["Skilled Trades & Construction"])["text"]
    assert "Trade licenses or certifications" in edu and "Apprenticeships" in edu
    assert "Skills, tools, or mediums" in edu
    links = _links_shown(["Skilled Trades & Construction"])["text"]
    assert "Portfolio" not in links and "Exhibitions" not in links


def test_an_artist_sees_portfolio_and_exhibitions_but_no_trade_licenses():
    links = _links_shown(["Creative, Arts & Media"])["text"]
    assert "Portfolio" in links and "Exhibitions or shows" in links
    edu = _education_shown(["Creative, Arts & Media"])["text"]
    assert "Trade licenses or certifications" not in edu and "Skills, tools" in edu


def test_a_computer_scientist_sees_neither_and_a_saved_value_stays_editable():
    assert "Portfolio" not in _links_shown(["Software Engineering"])["text"]
    assert "Apprenticeships" not in _education_shown(["Software Engineering"])["text"]
    saved = _education_shown(["Software Engineering"], {"licenses": "AWS SA"})["text"]
    assert "Trade licenses or certifications" in saved


def test_the_survey_can_be_finished_with_no_work_history():
    shown = experiences(["submit"])
    assert sent_answer(shown) == {"step": "experiences", "value": []}


ENTRY, MID = "click:Entry level (0-2 years)", "click:Mid level (2-5 years)"
LEVELS = {
    o["label"]: o["value"]
    for s in onboarding.STEPS
    if s["id"] == "experience"
    for o in s["options"]
}


def pick_experience(*actions: str, **views: dict) -> dict:
    """The experience question, whose pick submits itself after a moment, under fake timers."""
    before = {i: ["x"] for i in IDS[: IDS.index("experience")]}
    page = {"*": survey_view(before, at="experience")} | views
    return run_survey(page, list(actions), fake_timers=True)


def experience_saved(label: str) -> dict:
    return {
        "path": "/api/onboarding/answer",
        "body": {"step": "experience", "value": LEVELS[label.removeprefix("click:")]},
    }


@pytest.mark.parametrize(
    ("actions", "saved"),
    [
        ([ENTRY, "timer"], ENTRY),
        ([ENTRY, ENTRY, "timer", "timer"], ENTRY),  # a double-click
        ([ENTRY, MID, "timer", "timer"], MID),  # the last choice counts
        ([ENTRY, "submit", "timer"], ENTRY),  # Next before the pick submits itself
    ],
)
def test_picking_an_experience_level_saves_that_question_only(actions, saved):
    shown = pick_experience(*actions)
    assert shown["posted"] == [experience_saved(saved)]
    assert shown["question"] == question("authorization")  # shown, and left for the person


def test_back_right_after_a_pick_submits_nothing():
    shown = pick_experience(ENTRY, "click:Back", "timer")
    assert shown["posted"] == []
    assert shown["question"] == question("workplace")


def test_a_failed_save_is_not_sent_again_by_the_pick_before_it():
    refused = {"POST /api/onboarding/answer": {"fails": "try later"}}
    shown = pick_experience(ENTRY, "submit", "timer", **refused)
    assert shown["posted"] == [experience_saved(ENTRY)]
    assert "try later" in shown["error"]


def test_cancel_right_after_a_pick_on_the_profile_saves_nothing():
    shown = run_survey(DONE, ["click:Edit Experience", MID, "click:Cancel", "timer"], True)
    assert shown["posted"] == []


def test_cancel_during_a_save_starts_no_scan_and_shows_what_was_saved():
    after = survey_view({i: ["x"] for i in IDS} | {"education": {"college": "Elm"}}, None, True)
    views = DONE | {"POST /api/onboarding/answer": {"held": after}}
    actions = ["click:Edit Education", "submit", "click:Cancel editing Education", "release"]
    shown = run_survey(views, actions)
    assert [p["path"] for p in shown["posted"]] == ["/api/onboarding/answer"]
    assert shown["scans"] == 0
    assert shown["question"] == "Your profile"
    assert "Elm" in shown["summary"]["Education"]


def test_a_new_choice_is_off_while_the_last_one_is_saving():
    after = survey_view({i: ["x"] for i in IDS[: IDS.index("authorization")]}, "authorization")
    held = {"POST /api/onboarding/answer": {"held": after}}
    saving = pick_experience(ENTRY, "timer", MID, "timer", **held)
    assert saving["picked"] == ENTRY.removeprefix("click:")  # what is being saved, not Mid level
    saved = pick_experience(ENTRY, "timer", MID, "timer", "release", **held)
    assert saved["posted"] == [experience_saved(ENTRY)]
    assert saved["question"] == question("authorization")


def test_choices_are_on_again_after_a_refused_save():
    refused = {"POST /api/onboarding/answer": {"held": {"fails": "try later"}}}
    shown = pick_experience(ENTRY, "timer", "release", MID, "timer", **refused)
    assert shown["posted"] == [experience_saved(ENTRY), experience_saved(MID)]


@pytest.mark.parametrize("answer", ["saved", "refused"])
def test_back_during_a_save_stays_on_the_question_gone_back_to(answer):
    after = survey_view({i: ["x"] for i in IDS[: IDS.index("authorization")]}, "authorization")
    reply = after if answer == "saved" else {"fails": "try later"}
    held = {"POST /api/onboarding/answer": {"held": reply}}
    shown = pick_experience(ENTRY, "timer", "click:Back", "release", **held)
    assert shown["question"] == question("workplace")
    assert shown["error"] == ""


def test_back_during_the_save_that_sets_the_profile_up_still_starts_the_scan():
    before = {i: ["x"] for i in IDS if i != "experience"}
    done = survey_view(before | {"experience": "entry"}, None, complete=True)
    shown = pick_experience(
        ENTRY, "timer", "click:Back", "release",
        **{"*": survey_view(before, "experience"), "POST /api/onboarding/answer": {"held": done},
           "/api/onboarding/pull": IDLE_PULL},
    )  # fmt: skip
    assert shown["scans"] == 1
    assert shown["question"] == "Your profile"


def refused_upload(step_id: str, path: str, *actions: str) -> dict:
    """An upload on the step's question, refused only at a "release" action."""
    before = {i: ["x"] for i in IDS[: IDS.index(step_id)]}
    before["companies"] = [{"name": "Elm Works", "selected": True}]
    views = {
        "*": survey_view(before, at=step_id),
        "POST /api/onboarding/answer": survey_view(before, at=step_id),
        f"POST /api/onboarding/{path}": {"held": {"fails": "too big"}},
    }
    return run_survey(views, ["upload", *actions])


@pytest.mark.parametrize(
    ("step_id", "path"), [("resume", "files/resume"), ("experiences", "attachments")]
)
def test_an_uploads_error_shows_only_on_its_own_question(step_id, path):
    shown = refused_upload(step_id, path, "release")
    assert "too big" in shown["error"]
    # Left and come back to (the save in between answers with new step objects): shown there.
    shown = refused_upload(step_id, path, "click:Back", "submit", "release")
    assert shown["question"] == question(step_id)
    assert "too big" in shown["error"]
    shown = refused_upload(step_id, path, "click:Back", "release")
    assert shown["question"] == question(IDS[IDS.index(step_id) - 1])
    assert shown["error"] == ""


def _screen(step_id: str, fields: list[str], saved=None, actions=()) -> dict:
    before = {i: ["x"] for i in IDS[: IDS.index(step_id)]}
    answers = before | {"fields": fields} | ({step_id: saved} if saved else {})
    return run_survey({"*": survey_view(answers, at=step_id)}, list(actions))


# Each persona: field, step, input ids with what is typed, and the one edited afterwards.
WALKS = {
    "artist": (
        "Creative, Arts & Media",
        "links",
        {"portfolio": "https://maya.art", "exhibitions": "https://gallery.example/maya"},
        ("portfolio", "https://maya.art/new"),
    ),
    "electrician": (
        "Skilled Trades & Construction",
        "education",
        {
            "licenses": "Journeyman Electrician #4821",
            "apprenticeships": "IBEW apprenticeship",
            "skills": "conduit bending",
        },
        ("licenses", "Journeyman Electrician #4821, OSHA-30"),
    ),
    "scientist": (
        "Software Engineering",
        "education",
        {"skills": "Python, Rust"},
        ("skills", "Python, Rust, Go"),
    ),
}


@pytest.mark.parametrize("who", WALKS)
def test_each_occupation_fills_saves_reopens_and_edits_through_the_survey(who):
    field, step_id, typed, (edit_key, edit_value) = WALKS[who]
    ids = {k: f"survey-{step_id}-{k}" for k in typed}
    # Fill in the occupation's fields and submit.
    shown = _screen(
        step_id, [field], actions=[f"set:{ids[k]}={v}" for k, v in typed.items()] + ["submit"]
    )
    assert shown["error"] == ""
    saved = sent_answer(shown)
    assert saved["step"] == step_id
    for key, text in typed.items():
        assert saved["value"][key] == text
    # Reopen with what was saved: the values are in the inputs, ready to edit.
    reopened = _screen(step_id, [field], saved["value"])
    for key, text in typed.items():
        assert reopened["inputs"][ids[key]] == text
    # Change one and submit again: the rest are kept.
    edited = _screen(
        step_id, [field], saved["value"], [f"set:{ids[edit_key]}={edit_value}", "submit"]
    )
    again = sent_answer(edited)["value"]
    assert again[edit_key] == edit_value
    for key, text in typed.items():
        if key != edit_key:
            assert again[key] == text
