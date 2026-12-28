"""References: the survey's answer, which form fields ask for them, and the pick for one job."""

import json

import pytest
from test_apply_build import FakeRunner, Run, env  # noqa: F401 - env is a fixture
from test_fill import ADA, LETTER, RESUME

from job_pipeline import agent_fill, apply, fill, forms, onboarding, previews, references, ui
from job_pipeline.db import JobDB
from job_pipeline.forms import Field
from job_pipeline.onboarding import Onboarding, SurveyError
from job_pipeline.posting import Posting

DANA = {
    "name": "Dana Reyes",
    "relation": "Former manager",
    "email": "dana@example.com",
    "phone": "555-0100",
    "role": "Engineering Manager",
    "company": "Acme Robotics",
    "closeness": "very_well",
    "notes": "Oversaw my grasp-planning project.",
}
LEE = {"name": "Lee Park", "relation": "Professor", "email": "lee@example.edu"}

# --- the survey's answer ---


def test_references_are_optional_and_never_hold_a_finished_survey_open():
    spec = onboarding.step("references")
    assert spec["kind"] == "references" and spec["min"] == 0 and spec["needed"] is False


def test_a_reference_is_kept_tidied_with_only_what_was_given():
    given = [DANA | {"name": "  Dana   Reyes "}, LEE | {"phone": " ", "notes": ""}]
    assert onboarding.validate("references", given) == [DANA, LEE]
    assert onboarding.validate("references", []) == []


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ("Dana", "list"),
        (["Dana"], "name"),
        ([DANA | {"name": " "}], "name"),
        ([DANA | {"relation": ""}], "how you know them"),
        ([{"name": "Dana", "relation": "Manager"}], "email or a phone"),
        ([DANA | {"email": "dana"}], "email address"),
        ([DANA | {"closeness": "best friends"}], "how well"),
        ([DANA | {"notes": "x" * (onboarding.REFERENCE_NOTES + 1)}], "too long"),
        ([DANA | {"notes": 3}], "must be text"),
        ([DANA | {"surprise": 1}], "unknown"),
        ([DANA] * (onboarding.REFERENCE_LIMIT + 1), "at most"),
    ],
)
def test_a_reference_the_survey_cant_take_is_refused(value, problem):
    with pytest.raises(SurveyError, match=problem):
        onboarding.validate("references", value)


# --- which fields ask for references ---


@pytest.mark.parametrize(
    ("label", "kind"),
    [
        ("References", "long"),
        ("References", "file"),
        ("Please list three professional references with their contact information.", "long"),
        ("Can you provide two references?", "long"),
        ("Reference 1 Name", "short"),
        ("Reference #2 - Email", "other"),
        ("Professional reference: phone number", "short"),
        ("Name of reference", "short"),
        ("Referee contact details", "long"),
    ],
)
def test_a_field_asking_for_references_is_seen(label, kind):
    field = Field(label, kind, True)
    assert forms.asks_references(field)
    assert not forms.is_essay(field)  # nothing for the essay writer to make up
    assert "References" in forms.summarize([field]).materials


@pytest.mark.parametrize(
    ("label", "kind"),
    [
        ("Job reference number", "short"),
        ("Reference code", "short"),
        ("May we contact your references?", "short"),
        ("Do you have references available?", "short"),
        ("Do you have references?", "choice"),
        ("Letter of reference", "file"),
        ("Describe a paper you wrote, with references", "long"),
        ("Share your work and include references to any papers", "long"),
        ("What is your experience with reference data?", "long"),
        ("Who referred you? Referral name", "short"),
        ("Work location preferences", "long"),
    ],
)
def test_other_uses_of_the_word_are_not_a_request_for_references(label, kind):
    assert not forms.asks_references(Field(label, kind, True))


# --- the pick for one job ---

ASKS = Field("Please list two professional references", "long", True, "refs", "Name and email")
PICK = {"references": [{"number": 2, "why": "Knows your research."},
                       {"number": 1, "why": "Managed your robotics work."}]}  # fmt: skip


@pytest.fixture
def asked(env):  # noqa: F811
    env.posting = Posting(env.posting.text, [Field("Resume", "file", True), ASKS], "describe")
    return env


def build(env, runner, saved=(DANA, LEE), **opts):  # noqa: F811
    return env.build(runner, references=saved, **opts)


def test_the_ai_picks_by_number_and_never_sees_contact_details(asked):
    out, runner = build(asked, FakeRunner([Run(), Run(answers=PICK)]))
    assert out.status == "built"
    prompt = runner.prompts[1]
    assert "Dana Reyes" in prompt and "Former manager" in prompt and "Very well" in prompt
    assert "Oversaw my grasp-planning project." in prompt
    assert ASKS.label in prompt and ASKS.description in prompt
    for private in (DANA["email"], DANA["phone"], LEE["email"]):
        assert not any(private in p for p in runner.prompts)
    assert "Dana Reyes" not in runner.prompts[0]  # the resume run has no use for them


def test_the_pick_is_written_best_first_with_the_contact_details_as_saved(asked):
    out, _ = build(asked, FakeRunner([Run(), Run(answers=PICK)]))
    text = (asked.folder() / apply.REFERENCES).read_text(encoding="utf-8")
    assert text.index("Lee Park") < text.index("Dana Reyes")
    assert "Phone: 555-0100" in text and "Why: Managed your robotics work." in text
    pasted = references.paste_text(text)
    assert pasted.startswith("Name: Lee Park") and "Email: dana@example.com" in pasted
    assert "Why:" not in pasted and "```" not in pasted
    assert any("ask each" in f.lower() for f in out.flags)
    assert apply.REFERENCES in (asked.folder() / apply.NOTES).read_text(encoding="utf-8")


def test_a_form_that_asks_for_none_runs_nothing_more(env):  # noqa: F811
    out, runner = build(env, FakeRunner())
    assert len(runner.prompts) == 1 and not (env.folder() / apply.REFERENCES).exists()


def test_with_none_saved_the_build_says_where_to_add_them(asked):
    out, runner = build(asked, FakeRunner(), saved=())
    assert out.status == "built" and len(runner.prompts) == 1
    assert any("Profile" in f and "references" in f for f in out.flags)


@pytest.mark.parametrize(
    "run",
    [
        Run(save=False),
        Run(answers="not json"),
        Run(answers={"references": [{"number": 9}]}),
        Run(returncode=1),
    ],
)
def test_a_pick_that_fails_is_flagged_and_keeps_the_documents(asked, run):
    out, _ = build(asked, FakeRunner([Run(), run]))
    assert out.status == "built"
    assert any("couldn't pick your references" in f for f in out.flags)
    assert not (asked.folder() / apply.REFERENCES).exists()


def test_invalid_and_repeated_numbers_are_dropped_and_a_shortfall_is_told():
    text = json.dumps({
        "references": [{"number": 2, "why": "a\nb"}, {"number": 2}, {"number": 0}, {"number": True},
                       "x", {"number": 1}],
        "note": "The form asks for three.",
    })  # fmt: skip
    assert references.parse(text, 2) == ([(2, "a b"), (1, "")], "The form asks for three.")


def test_a_rebuild_moves_the_last_pick_aside(asked):
    build(asked, FakeRunner([Run(), Run(answers=PICK)]))
    build(asked, FakeRunner(), saved=(), rebuild=True)
    assert not (asked.folder() / apply.REFERENCES).exists()
    assert (asked.folder() / "old-1" / apply.REFERENCES).is_file()


def review(env, action, *args, runner=None, saved=(DANA, LEE)):  # noqa: F811
    from datetime import date

    from job_pipeline.agent import AgentSpec
    from job_pipeline.prefs import Prefs

    with JobDB(env.db_path, create=False) as db:
        return action(
            db, db.get(1), "references", *args,
            prefs=Prefs(), applications=env.apps, resume_dir=env.resume, prompts_dir=None,
            opts=apply.Options(AgentSpec("claude")), runner=runner, references=saved,
            today=date(2026, 11, 21),
        )  # fmt: skip


def test_the_review_adds_changes_undoes_and_removes_references(env):  # noqa: F811
    build(env, FakeRunner())
    runner = FakeRunner([Run(answers=PICK)])
    out = review(env, apply.add, "Two references", runner=runner)
    assert out.status == "added", out.message
    assert "Two references" in runner.prompts[0]
    assert apply.was_added(env.folder(), "references")

    runner = FakeRunner([Run(answers={"references": [{"number": 1, "why": "Asked for."}]})])
    out = review(env, apply.revise, "Only Dana", runner=runner)
    assert out.status == "revised", out.message
    assert "Only Dana" in runner.prompts[0] and "2, 1" in runner.prompts[0]
    path = env.folder() / apply.REFERENCES
    assert "Lee Park" not in path.read_text(encoding="utf-8")

    assert apply.undo(env.row(), "references", applications=env.apps).status == "undone"
    assert "Lee Park" in path.read_text(encoding="utf-8")
    assert apply.remove(env.row(), "references", applications=env.apps).status == "removed"
    assert not path.exists()


def test_adding_with_none_saved_says_where_to_add_them(env):  # noqa: F811
    build(env, FakeRunner())
    runner = FakeRunner()
    out = review(env, apply.add, "", runner=runner, saved=())
    assert out.status == "failed" and "Profile" in out.message and not runner.prompts


def test_a_failed_change_keeps_the_pick_there_was(asked):
    build(asked, FakeRunner([Run(), Run(answers=PICK)]))
    path = asked.folder() / apply.REFERENCES
    before = path.read_bytes()
    out = review(asked, apply.revise, "Only Dana", runner=FakeRunner([Run(save=False)]))
    assert out.status == "failed" and path.read_bytes() == before


def test_the_saved_references_come_from_the_survey_folder(tmp_path):
    environ = {apply.SURVEY_VAR: str(tmp_path)}
    assert apply.saved_references(environ) == () and apply.saved_references({}) == ()
    Onboarding(tmp_path).answer("references", [DANA, LEE])
    assert apply.saved_references(environ) == (DANA, LEE)


# --- the review, its approval and the form fills ---


def test_the_review_shows_the_references_and_the_approval_covers_them(asked, tmp_path):
    build(asked, FakeRunner([Run(), Run(answers=PICK)]))
    folder = asked.folder()
    piece = next(p for p in ui.review_pieces(folder) if p["piece"] == "references")
    assert piece["label"] == "References" and "Lee Park" in piece["text"] and piece["page"] is None
    cache = previews.Previews(tmp_path / "previews")
    shown = cache.preview(folder)
    assert "Lee Park" in shown["references"]["text"]
    cache.approve(folder, shown=shown["digest"])
    assert apply.REFERENCES in cache.approved_files(folder)
    (folder / apply.REFERENCES).write_text("changed", encoding="utf-8")
    assert not cache.approval(folder)["approved"]


def test_the_form_check_marks_references_the_packet_lacks():
    (found,) = ui.form_check([ASKS], [{"piece": "resume"}])["missing"]
    assert found["piece"] == "references"
    assert ASKS.label in found["details"] and "Name and email" in found["details"]
    assert ui.form_check([ASKS], [{"piece": "resume"}, {"piece": "references"}])["missing"] == []


def test_fill_types_the_pick_into_one_box_and_leaves_single_fields():
    single = Field("Reference 1 Name", "short", True, "r1")
    plan = fill.plan("ashby", [ASKS, single], ADA, RESUME, LETTER, references="Name: Lee Park")
    assert [(s.key, s.value) for s in plan.steps if s.key == "refs"] == [("refs", "Name: Lee Park")]
    assert [label for label, why in plan.left if "references.md" in why] == ["Reference 1 Name"]
    plan = fill.plan("ashby", [ASKS], ADA, RESUME, LETTER)
    assert "refs" not in [s.key for s in plan.steps]


def test_the_browser_agent_is_given_the_pick_for_reference_fields_only():
    prompt = agent_fill.fill_form_prompt("https://x.example/a", ADA, RESUME, references="Lee Park")
    assert "Lee Park" in prompt and "ask for references" in prompt
    assert "### References" not in agent_fill.fill_form_prompt("https://x.example/a", ADA, RESUME)
