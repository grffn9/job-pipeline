import os
import re
from pathlib import Path

import pytest

from job_pipeline import prompts
from job_pipeline.prompts import Argument, PromptError, find, load, render

BUNDLED = (
    "cover-letter",
    "interview-prep",
    "pick-references",
    "profile-cover-letter",
    "profile-resume",
    "resume-bullets",
    "tailor-resume",
)
USED_ONLY = ("resume-bullets", "interview-prep")  # not run by apply
# Your prompt library, read before the autouse fixtures clear the variables: set it to check the
# bundled prompts against it (`JOB_PIPELINE_PROMPTS_DIR=... uv run pytest tests/test_prompts.py`).
LIBRARY = prompts.prompts_dir(Path(__file__).resolve().parents[1], os.environ)


def write(folder, name, text, bom=False):
    """A prompt file written as raw bytes, so tests control BOMs and line endings."""
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
    return path


def test_render_strips_frontmatter_and_fills_placeholders(tmp_path):
    path = write(
        tmp_path,
        "greet.md",
        "---\ndescription: Say hi\n---\n\n  Hello {{name}}, meet {{ friend }}.\n\n",
        bom=True,
    )
    prompt = load(path)
    assert prompt.name == "greet"
    assert prompt.path == path
    assert prompt.body == "Hello {{name}}, meet {{ friend }}."
    assert render(prompt, {"name": "Ada", "friend": "Grace"}) == "Hello Ada, meet Grace."
    assert issubclass(PromptError, ValueError)


def test_render_blanks_unknown_placeholders_and_keeps_crlf(tmp_path):
    # no frontmatter: the whole file (minus its BOM) is the body; Windows line endings stay
    path = write(tmp_path, "note.md", "Dear {{who}},\r\n\r\nFrom {{me}} {{ nobody }}\r\n", bom=True)
    prompt = load(path)
    assert prompt.body == "Dear {{who}},\r\n\r\nFrom {{me}} {{ nobody }}"
    assert render(prompt, {"who": "Ada"}) == "Dear Ada,\r\n\r\nFrom  "
    assert render(prompt) == "Dear ,\r\n\r\nFrom  "
    # a CRLF frontmatter is recognised too
    crlf = write(tmp_path, "crlf.md", "---\r\nname: crlf-named\r\n---\r\nBody\r\n")
    assert (load(crlf).name, load(crlf).body) == ("crlf-named", "Body")


ARGS = """\
---
arguments:
  - name: company
    description: Who it's for
    required: true
  - name: role
    required: true
  - name: tone
---
Write to {{company}} about {{ role }} in a {{tone}} way, signed {{me}} and {{company}}.
"""


def test_arguments_are_declared_ones_then_placeholders(tmp_path):
    prompt = load(write(tmp_path, "letter.md", ARGS))
    assert prompt.arguments == (
        Argument("company", required=True, description="Who it's for"),
        Argument("role", required=True),
        Argument("tone"),
        Argument("me"),  # undeclared placeholders are optional, once each
    )


def test_render_requires_required_arguments(tmp_path):
    prompt = load(write(tmp_path, "letter.md", ARGS))
    with pytest.raises(PromptError, match=r"^Missing required argument\(s\): company, role$"):
        render(prompt, {"company": "  ", "tone": "warm"})  # blank counts as missing
    with pytest.raises(PromptError, match=r"argument\(s\): role$"):
        render(prompt, {"company": "Acme"})
    assert render(prompt, {"company": "Acme", "role": "FDE"}) == (
        "Write to Acme about FDE in a  way, signed  and Acme."
    )


def test_scan_names_and_skips_like_the_prompt_server(tmp_path):
    write(tmp_path, "plain.md", "Plain body")
    write(tmp_path, "renamed.md", "---\nname: '  My  Cover\tLetter '\n---\nBody")
    write(tmp_path, "deep/er/nested.md", "Nested")
    write(tmp_path, "_drafts/kept.md", "Only file names starting with _ are skipped")
    write(tmp_path, "_ignored.md", "Ignored")
    write(tmp_path, "Shout.MD", "Any case of .md counts")
    write(tmp_path, "notes.txt", "Not a prompt")
    write(tmp_path, "broken.md", "---\nname: [unclosed\n---\nBody")
    (tmp_path / "latin1.md").write_bytes(b"Caf\xe9")  # not UTF-8: decoded with U+FFFD, as node does
    found = prompts.scan(tmp_path)
    assert sorted(found) == ["My-Cover-Letter", "Shout.MD", "kept", "latin1", "nested", "plain"]
    assert found["nested"].path == tmp_path / "deep" / "er" / "nested.md"
    assert found["latin1"].body == "Caf�"
    assert not any(p.bundled for p in found.values())


def test_scan_keeps_the_first_file_by_path_on_a_duplicate_name(tmp_path):
    write(tmp_path, "b/dup.md", "From b")
    write(tmp_path, "a/dup.md", "From a")
    write(tmp_path, "c.md", "---\nname: dup\n---\nFrom c")
    assert prompts.scan(tmp_path)["dup"].body == "From a"


def test_load_a_bad_file_is_a_prompt_error(tmp_path):
    with pytest.raises(PromptError, match="broken.md"):
        load(write(tmp_path, "broken.md", "---\nname: [unclosed\n---\nBody"))
    with pytest.raises(PromptError, match="missing.md"):
        load(tmp_path / "missing.md")
    # PyYAML raises a bare ValueError for an impossible date; one such file mustn't sink a scan
    write(tmp_path, "dated.md", "---\nupdated: 2026-02-30\n---\nBody")
    with pytest.raises(PromptError, match="dated.md"):
        load(tmp_path / "dated.md")
    assert "dated" not in prompts.scan(tmp_path)


def test_prompts_dir_from_the_environment(tmp_path):
    root = tmp_path / "project"
    elsewhere = tmp_path / "library"
    assert prompts.prompts_dir(root, {}) is None
    assert prompts.prompts_dir(root, {"JOB_PIPELINE_PROMPTS_DIR": " ", "PROMPTS_DIR": ""}) is None
    # job-pipeline's own variable wins over the prompt server's
    env = {"JOB_PIPELINE_PROMPTS_DIR": str(elsewhere), "PROMPTS_DIR": "ignored"}
    assert prompts.prompts_dir(root, env) == elsewhere
    assert prompts.prompts_dir(root, {"PROMPTS_DIR": f" {elsewhere} "}) == elsewhere
    # relative is from the project; ~ is your home folder
    assert prompts.prompts_dir(root, {"PROMPTS_DIR": "my/prompts"}) == root / "my" / "prompts"
    home = prompts.prompts_dir(root, {"JOB_PIPELINE_PROMPTS_DIR": "~/prompts"})
    assert home == Path.home() / "prompts"


def test_prompts_dir_reads_os_environ_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("JOB_PIPELINE_PROMPTS_DIR", raising=False)
    monkeypatch.setenv("PROMPTS_DIR", "lib")
    assert prompts.prompts_dir(tmp_path) == tmp_path / "lib"


def test_find_prefers_your_folder(tmp_path):
    write(tmp_path, "tailor-resume.md", "My own resume prompt")
    prompt = find("tailor-resume", tmp_path)
    assert (prompt.body, prompt.bundled) == ("My own resume prompt", False)


@pytest.mark.parametrize("where", ["none", "without the name"])
def test_find_falls_back_to_the_bundled_prompts(tmp_path, where):
    write(tmp_path, "other.md", "Not the one")
    write(tmp_path, "broken-other.md", "---\nname: [unclosed\n---\nBody")  # not these names
    folder = {"none": None, "without the name": tmp_path}[where]
    for name in BUNDLED:
        prompt = find(name, folder)
        assert prompt.bundled is True
        assert prompt.name == name
        assert prompt.path.name == f"{name}.md"


def test_find_refuses_a_prompts_folder_that_is_set_but_missing(tmp_path):
    # a typo in JOB_PIPELINE_PROMPTS_DIR must not quietly swap in the generic bundled prompts
    missing = tmp_path / "nope"
    expected = (
        f"the prompts folder {re.escape(str(missing))} doesn't exist "
        r"\(JOB_PIPELINE_PROMPTS_DIR or PROMPTS_DIR\)"
    )
    for name in BUNDLED:
        with pytest.raises(PromptError, match=f"^{expected}$"):
            find(name, missing)
    not_a_folder = write(tmp_path, "file.md", "A file")
    with pytest.raises(PromptError, match="isn't a folder"):
        find("tailor-resume", not_a_folder)


def test_find_names_a_prompt_file_that_failed_to_load(tmp_path):
    # the server skips a broken file, but falling back to the bundled prompt would hide it
    write(tmp_path, "deep/cover-letter.md", "---\nname: [unclosed\n---\nBody")
    with pytest.raises(PromptError, match=r"'cover-letter'.*Can't read prompt .*cover-letter\.md"):
        find("cover-letter", tmp_path)
    write(tmp_path, "my  letter.md", "---\nupdated: 2026-02-30\n---\nBody")  # named my-letter
    with pytest.raises(PromptError, match=r"my  letter\.md"):
        find("my-letter", tmp_path)
    # a readable file of that name still wins, as on the server
    write(tmp_path, "z/cover-letter.md", "Mine")
    assert find("cover-letter", tmp_path).body == "Mine"


def test_find_names_where_it_looked(tmp_path):
    with pytest.raises(PromptError, match="'resume'.*no prompts folder set") as e:
        find("resume", None)
    assert ", ".join(BUNDLED) in str(e.value)
    with pytest.raises(PromptError, match=f"'resume'.*{re.escape(str(tmp_path))}"):
        find("resume", tmp_path)
    with pytest.raises(PromptError, match="doesn't exist"):
        find("resume", tmp_path / "nope")


def test_bundled_prompts_render_without_a_prompt_library():
    shipped = prompts.bundled_prompts()
    assert tuple(sorted(shipped)) == BUNDLED
    for prompt in shipped.values():
        assert prompt.bundled is True
        assert not any(a.required for a in prompt.arguments)
        text = render(prompt, {"name": "X"})
        assert "{{" not in text and "}}" not in text
        if prompt.name not in USED_ONLY:  # run by the apply command, whose note may
            assert "run note" in text  # override names and paths
    assert "X_Resume.docx" in render(shipped["tailor-resume"], {"name": "X"})
    assert [a.name for a in shipped["tailor-resume"].arguments] == ["name"]
    assert "_Cover_Letter.docx" in render(shipped["cover-letter"])
    assert "X_Resume.docx" in render(shipped["profile-resume"], {"name": "X"})
    assert [a.name for a in shipped["profile-resume"].arguments] == ["name"]


def test_the_profile_resume_prompt_writes_from_experiences_and_keeps_the_upload_for_style():
    text = render(prompts.bundled_prompts()["profile-resume"], {"name": "X"})
    # where #204 puts the experiences, and their evidence
    assert "resume/experiences.json" in text and "resume/setup-answers.json" in text
    assert "links" in text and "files" in text
    # the upload is a style guide: layout, fonts, section order, tone and length
    for word in ("layout", "fonts", "section order", "tone", "length"):
        assert word in text, word
    assert "template.docx" in text and "standard layout" in text
    # a profile finished before experiences were asked falls back to the upload's content
    assert "## With no experiences" in text
    assert "## Fitting to one page" in text


def test_the_bundled_letter_prompt_has_a_questions_mode_for_apply_essays():
    letter = render(prompts.bundled_prompts()["cover-letter"])
    assert "## Questions mode" in letter
    assert "word or character limit" in letter and "placeholder" in letter


def test_the_profile_letter_prompt_writes_from_experiences_with_the_upload_as_style_only():
    letter = render(prompts.bundled_prompts()["profile-cover-letter"], {"name": "X"})
    assert "resume/setup-answers.json" in letter and '"experiences"' in letter
    assert "two or three experiences" in letter  # chosen for this job, not all of them
    assert "style guide" in letter and "layout, tone and length" in letter
    assert "standard style" in letter  # with no upload
    assert "No experiences saved" in letter  # falls back to writing from the resume
    assert "_Cover_Letter.docx" in letter


def test_the_profile_letter_prompt_drafts_essays_from_a_different_experience_each():
    letter = render(prompts.bundled_prompts()["profile-cover-letter"], {"name": "X"})
    assert "## Questions mode" in letter
    questions = letter.split("## Questions mode", 1)[1]
    assert '"experiences"' in questions and "attached files" in questions
    assert "a different experience for each question" in questions
    assert "word or character limit" in questions and "placeholder" in questions
    # with no experiences saved, the stories come from the resume, as the letter's do
    assert "No experiences saved" in questions and "resume being sent" in questions


# --- prompts that use other prompts (frontmatter `uses:`) ---


def test_uses_lists_the_prompts_a_prompt_draws_on_with_their_arguments(tmp_path):
    path = write(
        tmp_path,
        "resume.md",
        "---\nuses:\n  bullets:\n    details: each experience\n    job: the posting\n"
        "  skills:\n---\nBody",
    )
    prompt = load(path)
    assert prompt.uses == (
        ("bullets", (("details", "each experience"), ("job", "the posting"))),
        ("skills", ()),
    )
    listed = write(tmp_path, "letter.md", "---\nuses: [bullets, skills]\n---\nBody")
    assert load(listed).uses == (("bullets", ()), ("skills", ()))
    assert load(write(tmp_path, "plain.md", "Body")).uses == ()


@pytest.mark.parametrize(
    "uses",
    ["just-a-name", "\n  bullets: some text", "\n  - {bullets: x}", "\n  bullets:\n    n: [1]"],
)
def test_a_malformed_uses_is_a_prompt_error(tmp_path, uses):
    # a typo would otherwise drop the prompt it names without a word
    path = write(tmp_path, "resume.md", f"---\nuses: {uses}\n---\nBody")
    with pytest.raises(PromptError, match="uses"):
        load(path)


def test_compose_adds_each_used_prompt_filled_in_after_the_body(tmp_path):
    write(
        tmp_path, "resume.md", "---\nuses:\n  bullets:\n    details: each one\n---\nResume {{name}}"
    )
    write(tmp_path, "bullets.md", "Bullets for {{details}} at {{job}}")
    prompt = find("resume", tmp_path)
    text, used = prompts.compose(prompt, {"name": "X"}, tmp_path)
    assert text == (
        "Resume X\n\n## The bullets prompt\n\n"
        "The prompt above uses this one; where the two differ, the prompt above wins.\n\n"
        "<bullets_prompt>\nBullets for each one at \n</bullets_prompt>"
    )
    assert [p.name for p in used] == ["bullets"]
    plain = find("bullets", tmp_path)
    assert prompts.compose(plain, {"details": "d"}, tmp_path) == (
        render(plain, {"details": "d"}),
        [],
    )


def test_compose_finds_a_used_prompt_like_any_other(tmp_path):
    # your folder first, else the bundled one; one that's nowhere stops the run
    write(tmp_path, "resume.md", "---\nuses: [profile-resume]\n---\nMine")
    _, used = prompts.compose(find("resume", tmp_path), {}, tmp_path)
    assert used[0].bundled is True
    write(tmp_path, "profile-resume.md", "My profile resume")
    text, used = prompts.compose(find("resume", tmp_path), {}, tmp_path)
    assert "My profile resume" in text and used[0].bundled is False
    write(tmp_path, "other.md", "---\nuses: [nowhere]\n---\nMine")
    with pytest.raises(PromptError, match="'nowhere'"):
        prompts.compose(find("other", tmp_path), {}, tmp_path)


def test_the_profile_resume_prompt_writes_its_bullets_with_resume_bullets():
    shipped = prompts.bundled_prompts()
    uses = dict(shipped["profile-resume"].uses)
    assert set(uses) == {"resume-bullets"}
    assert {k for k, _ in uses["resume-bullets"]} == {"details", "job_description"}
    assert "resume-bullets" in render(shipped["profile-resume"], {"name": "X"})
    bullets = shipped["resume-bullets"]
    assert [a.name for a in bullets.arguments] == ["details", "job_description"]
    text, used = prompts.compose(shipped["profile-resume"], {"name": "X"}, None)
    assert [p.name for p in used] == ["resume-bullets"]
    text = text.replace("\r\n", "\n")  # a Windows checkout's prompt files can be CRLF
    assert "<job_description>\njob_description.md" in text
    assert "{{" not in text


@pytest.mark.parametrize("name", ["profile-resume", "tailor-resume"])
def test_the_resume_prompts_keep_bullets_about_the_same_work_together(name):
    # ordered by strength alone, an entry went grader, office hours, then the grader again
    text, _ = prompts.compose(prompts.bundled_prompts()[name], {"name": "X"}, None)
    assert "keep every bullet about the same project or duty together" in text
    assert "finish one group before starting the next" in text
    assert "STAR" in text
    assert "Order bullets by relevance, strongest first" not in text
    assert "Order by impact, strongest first" not in text


def shipped_from(folder, files):
    """Bundled prompts read from a folder of their own, so a test controls what ships."""
    for name, text in files.items():
        write(folder, name, text)
    return prompts.scan(folder, bundled=True)


def by_name(results):
    return {r.name: r for r in results}


def test_compare_bundled_reports_which_copies_differ_from_your_folder(tmp_path):
    shipped = shipped_from(
        tmp_path / "shipped",
        {"same.md": "---\nname: same\n---\nBody\n", "drift.md": "One\nTwo\nThree\n"},
    )
    library = tmp_path / "library"
    # the same text with a BOM, Windows line endings and no final newline is still the same
    write(library, "same.md", "---\r\nname: same\r\n---\r\nBody", bom=True)
    write(library, "drift.md", "One\nTwo, edited\nThree\n")
    found = by_name(prompts.compare_bundled(library, shipped, adapted={}))
    assert (found["same"].state, found["same"].ok) == ("same", True)
    assert found["same"].library == library / "same.md"
    drift = found["drift"]
    assert (drift.state, drift.ok, drift.library) == ("differs", False, library / "drift.md")
    assert "line 2" in drift.detail
    diff = prompts.bundled_diff(drift)
    assert "-Two\n" in diff and "+Two, edited\n" in diff


def test_compare_bundled_matches_your_prompts_by_name_like_find(tmp_path):
    text = "---\nname: letter\n---\nBody"
    shipped = shipped_from(tmp_path / "shipped", {"letter.md": text})
    library = tmp_path / "library"
    write(library, "deep/My Letter.md", text)
    (only,) = prompts.compare_bundled(library, shipped, adapted={})
    assert (only.name, only.state, only.library) == (
        "letter",
        "same",
        library / "deep/My Letter.md",
    )


def test_compare_bundled_notes_prompts_your_folder_lacks_or_cant_load(tmp_path):
    shipped = shipped_from(tmp_path / "shipped", {"gone.md": "Body", "broken.md": "Body"})
    library = tmp_path / "library"
    write(library, "broken.md", "---\nname: [unclosed\n---\nBody")
    found = by_name(prompts.compare_bundled(library, shipped, adapted={}))
    # a folder without the prompt just falls back to the bundled one, so nothing drifts
    assert (found["gone"].state, found["gone"].ok, found["gone"].library) == (
        "not in folder",
        True,
        None,
    )
    assert (found["broken"].state, found["broken"].ok) == ("unreadable", False)
    assert "broken.md" in found["broken"].detail


def test_compare_bundled_checks_an_adaptation_against_the_library_copy_it_came_from(tmp_path):
    shipped = shipped_from(tmp_path / "shipped", {"tailor.md": "job-pipeline's own version"})
    library = tmp_path / "library"
    source = write(library, "tailor.md", "The library's version\n")
    synced = {"tailor": prompts.text_digest(source)}
    (adapted,) = prompts.compare_bundled(library, shipped, adapted=synced)
    assert (adapted.state, adapted.ok) == ("adapted", True)
    write(library, "tailor.md", "The library's version, edited since\n")
    (changed,) = prompts.compare_bundled(library, shipped, adapted=synced)
    assert (changed.state, changed.ok) == ("source changed", False)
    assert prompts.text_digest(source) in changed.detail  # the digest to record once ported
    # line endings and a BOM don't count as a change
    write(library, "tailor.md", "The library's version\r\n", bom=True)
    assert prompts.compare_bundled(library, shipped, adapted=synced)[0].state == "adapted"


def test_compare_bundled_needs_an_existing_folder(tmp_path):
    with pytest.raises(PromptError, match="doesn't exist"):
        prompts.compare_bundled(tmp_path / "nope")


def test_every_adapted_prompt_is_bundled():
    assert set(prompts.ADAPTED) <= set(prompts.bundled_prompts())
    assert all(re.fullmatch(r"[0-9a-f]{64}", d) for d in prompts.ADAPTED.values())


@pytest.mark.skipif(
    LIBRARY is None, reason="no prompts folder set (JOB_PIPELINE_PROMPTS_DIR or PROMPTS_DIR)"
)
def test_bundled_prompts_match_your_prompt_library():
    out_of_step = [
        f"{r.name}: {r.state}" + (f" ({r.detail})" if r.detail else "")
        for r in prompts.compare_bundled(LIBRARY)
        if not r.ok
    ]
    assert not out_of_step, f"bundled prompts out of step with {LIBRARY}: {out_of_step}"
